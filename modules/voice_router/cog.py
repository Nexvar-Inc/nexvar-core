import asyncio
from collections import Counter
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.permissions import is_admin
from .router import Settings, activity_names, destination, game_key, groups

log = logging.getLogger("voice_router")


@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
class VoiceRouterCog(commands.GroupCog, group_name="voice_router",
                     group_description="Распределение игроков по голосовым каналам"):
    def __init__(self, bot):
        self.bot = bot
        self.settings = Settings(bot.config.get("voice_router", {}))
        self.connected = bot.is_ready()
        self.enabled = True
        self.observed = {}
        self.reserved = {}
        self.cooldown = {}
        self.last_error = ""
        self.moved = 0
        self.scan.change_interval(seconds=self.settings.interval)

    async def cog_load(self):
        self.scan.start()

    async def cog_unload(self):
        self.enabled = False
        self.connected = False
        job = self.scan.get_task()
        self.scan.cancel()
        if job:
            await asyncio.gather(job, return_exceptions=True)
        self.observed.clear()
        self.reserved.clear()
        self.cooldown.clear()

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.connected = False
        self.observed.clear()
        self.reserved.clear()
        self.cooldown.clear()

    @commands.Cog.listener()
    async def on_ready(self):
        self.connected = True
        self.observed.clear()

    @commands.Cog.listener()
    async def on_resumed(self):
        self.connected = True
        self.observed.clear()

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        if after.guild.id == self.bot.guild_id and self.settings.game_for(before) != self.settings.game_for(after):
            self.invalidate(after.id)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.guild.id == self.bot.guild_id and before.channel != after.channel:
            self.invalidate(member.id)

    def invalidate(self, member_id):
        self.observed = {route: since for route, since in self.observed.items()
                         if member_id not in route.members}

    def channels(self):
        guild = self.bot.get_guild(self.bot.guild_id)
        if not (self.enabled and self.connected and self.bot.is_ready() and guild and not guild.unavailable and guild.me):
            return {}
        return {c.id: c for c in guild.voice_channels
                if c != guild.afk_channel and self.settings.included(c)
                and c.permissions_for(guild.me).view_channel}

    def pick(self, route, channels, reserved):
        source = channels.get(route.source)
        if not source or not source.permissions_for(source.guild.me).move_members:
            return None
        # Filter destinations where the bot could not connect/move members.
        usable = {i: c for i, c in channels.items() if i == route.source or (
            c.permissions_for(c.guild.me).connect and c.permissions_for(c.guild.me).move_members)}
        return destination(route, usable, self.settings, reserved)

    @tasks.loop(seconds=5)
    async def scan(self):
        try:
            await self.route_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = type(exc).__name__
            log.exception("Voice routing scan failed")

    @scan.before_loop
    async def wait_ready(self):
        await self.bot.wait_until_ready()

    async def route_once(self):
        channels = self.channels()
        now = time.monotonic()
        self.cooldown = {i: until for i, until in self.cooldown.items() if until > now}
        self.reserved = {i: until for i, until in self.reserved.items() if until > now}
        candidates = groups(channels, self.settings)
        self.observed = {route: self.observed.get(route, now) for route in candidates}
        for route in candidates:
            if not self.enabled or not self.connected:
                return
            if route not in self.observed or now - self.observed[route] < self.settings.delay:
                continue
            if any(i in self.cooldown for i in route.members):
                continue
            # Refresh cache before each group, and reserve destinations while
            # Discord's voice state events are in flight.
            channels = self.channels()
            target = self.pick(route, channels, self.reserved)
            if not target:
                continue
            self.reserved[target.id] = now + max(20, self.settings.interval * 3)
            self.observed.pop(route, None)
            await self.move(route, target)

    async def move(self, route, target):
        for member_id in route.members:
            channels = self.channels()
            source = channels.get(route.source)
            current_target = channels.get(target.id)
            if source is None or current_target is None:
                break
            member = next((m for m in source.members if m.id == member_id), None)
            if member is None or self.settings.game_for(member) != route.game:
                continue
            # A party can dissolve while earlier Discord requests are in flight.
            # Never initiate a move for a player who no longer has a companion
            # from that party in either the source or the intended destination.
            present = {m.id for m in (*source.members, *current_target.members)
                       if m.id in route.members and self.settings.game_for(m) == route.game}
            if len(present) < 2:
                break
            if not (source.permissions_for(source.guild.me).move_members
                    and current_target.permissions_for(source.guild.me).move_members
                    and current_target.permissions_for(source.guild.me).connect
                    and current_target.permissions_for(member).view_channel
                    and current_target.permissions_for(member).connect):
                break
            if any(self.settings.game_for(m) != route.game for m in current_target.members):
                break
            if current_target.user_limit and len(current_target.members) >= current_target.user_limit:
                break
            self.cooldown[member_id] = time.monotonic() + max(20, self.settings.interval * 3)
            try:
                await member.move_to(current_target, reason="NEXVAR Core: shared game voice routing")
            except discord.HTTPException as exc:
                self.last_error = f"Discord HTTP {exc.status}"
                log.warning("Voice routing move failed: %s", self.last_error)
                break
            else:
                self.moved += 1
                self.last_error = ""

    async def interaction_check(self, i):
        if self.enabled and is_admin(i, self.bot.guild_id):
            return True
        await i.response.send_message("Только для администраторов.", ephemeral=True)
        return False

    @app_commands.command(name="status", description="Состояние распределения игроков")
    async def status(self, i: discord.Interaction):
        channels = self.channels()
        candidates = groups(channels, self.settings)
        await i.response.send_message(
            f"Голосовой роутер: {'готов' if self.connected and channels else 'нет доступных каналов'}\n"
            f"Проверяемых каналов: {sum(self.settings.source_allowed(c) for c in channels.values())}\n"
            f"Групп от двух игроков: {len(candidates)}\n"
            f"Успешных перемещений участников: {self.moved}\n"
            f"Задержка: {self.settings.delay} с; проверка: {self.settings.interval} с\n"
            f"Последняя ошибка: {self.last_error or '—'}", ephemeral=True)

    @app_commands.command(name="preview", description="Показать возможные перемещения без их выполнения")
    async def preview(self, i: discord.Interaction):
        channels = self.channels()
        reserved = set(self.reserved)
        rows = []
        for route in groups(channels, self.settings):
            target = self.pick(route, channels, reserved)
            if target:
                reserved.add(target.id)
            rows.append(f"<#{route.source}> → {f'<#{target.id}>' if target else 'нет подходящего свободного канала'}"
                        f" · {discord.utils.escape_markdown(route.game)} ({len(route.members)} чел.)")
        await i.response.send_message(("\n".join(rows) or "Подходящих групп нет.")[:1900],
                                      ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="games", description="Показать точные названия игр из Discord Presence")
    async def games(self, i: discord.Interaction):
        counts = Counter(name for c in self.channels().values() if self.settings.source_allowed(c)
                         for member in c.members for name in activity_names(member))
        rows = []
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold())):
            key = game_key(name)
            game = self.settings.aliases.get(key, key)
            targets = self.settings.games.get(game, ())
            rooms = ", ".join(f"<#{cid}>" for cid in targets) or "общие комнаты"
            rows.append(f"{discord.utils.escape_markdown(name)} — {count} · {rooms}")
        await i.response.send_message(("\n".join(rows) or "Нет открытых игровых статусов в наблюдаемых комнатах.")[:1900],
                                      ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
