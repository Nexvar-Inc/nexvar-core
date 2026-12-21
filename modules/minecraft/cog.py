import asyncio
import logging
import discord
from discord import app_commands
from discord.ext import commands, tasks
from .server import Manager
from core.permissions import is_admin

log = logging.getLogger("minecraft")

class Panel(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Запустить", style=discord.ButtonStyle.success, custom_id="mc:start")
    async def start_button(self, i, b):
        await self.cog.action(i, "start")

    @discord.ui.button(label="Остановить", style=discord.ButtonStyle.danger, custom_id="mc:stop")
    async def stop_button(self, i, b):
        await self.cog.action(i, "stop")

    @discord.ui.button(label="Перезапустить", style=discord.ButtonStyle.secondary, custom_id="mc:restart")
    async def restart_button(self, i, b):
        await self.cog.action(i, "restart")

    @discord.ui.button(label="Обновить / подключиться", style=discord.ButtonStyle.primary, custom_id="mc:status")
    async def status_button(self, i, b):
        await self.cog.action(i, "status")

class MinecraftCog(commands.GroupCog, group_name="mc", group_description="Управление Minecraft"):
    def __init__(self, bot):
        self.bot = bot
        self.manager = Manager(bot.root, bot.config)
        self.panel = Panel(self)
        self.operation = asyncio.Lock()
        self.accepting = True
        self.message = None
        self.channel = None
        self.latest_public_id = 0
        self.scan_tail = True
        self.reposition = False
        self.retired_file = bot.root / "dashboard.retired"
        self.retired_ids = {
            int(line) for line in self.retired_file.read_text().splitlines() if line.strip()
        } if self.retired_file.exists() else set()

    async def cog_load(self):
        self.bot.add_view(self.panel)
        self.monitor.start()
        self.dashboard.start()

    async def cog_unload(self):
        self.accepting = False
        self.panel.stop()
        jobs = [loop.get_task() for loop in (self.monitor, self.dashboard)]
        self.monitor.cancel()
        self.dashboard.cancel()
        await asyncio.gather(*(j for j in jobs if j), return_exceptions=True)
        async with self.operation:
            await self.manager.stop()

    async def action(self, i, op):
        if not self.accepting or i.guild_id != self.bot.guild_id or i.channel_id != self.bot.config["discord"]["channel_id"]:
            return await i.response.send_message("Модуль недоступен или выбран неверный канал.", ephemeral=True)
        if op in ("start", "stop", "restart") and not is_admin(i, self.bot.guild_id):
            return await i.response.send_message("Только для администраторов.", ephemeral=True)
        if op in ("status", "link", "players"):
            await i.response.send_message(embed=self.manager.embed(), ephemeral=True)
            self.reposition = True
            return
        if self.operation.locked():
            return await i.response.send_message("Другая операция уже выполняется.", ephemeral=True)
        async with self.operation:
            await i.response.defer(ephemeral=True, thinking=True)
            if op == "start":
                result = await self.manager.start()
            elif op == "stop":
                result = await self.manager.stop()
            else:
                await self.manager.stop()
                result = await self.manager.start()
            await i.followup.send(result, embed=self.manager.embed(), ephemeral=True)
            self.reposition = True

    @app_commands.command(name="start", description="Запустить сервер")
    async def start(self, i: discord.Interaction): await self.action(i, "start")

    @app_commands.command(name="stop", description="Остановить сервер")
    async def stop(self, i: discord.Interaction): await self.action(i, "stop")

    @app_commands.command(name="restart", description="Перезапустить сервер")
    async def restart(self, i: discord.Interaction): await self.action(i, "restart")

    @app_commands.command(name="status", description="Статус сервера")
    async def status(self, i: discord.Interaction): await self.action(i, "status")

    @app_commands.command(name="link", description="Код подключения Porthole")
    async def link(self, i: discord.Interaction): await self.action(i, "link")

    @app_commands.command(name="players", description="Игроки онлайн")
    async def players(self, i: discord.Interaction): await self.action(i, "players")

    @commands.Cog.listener()
    async def on_message(self, message):
        # No message content is required. Only public messages in the configured
        # channel can displace the dashboard. IDs order messages chronologically.
        if (self.accepting and message.guild is not None
                and message.guild.id == self.bot.guild_id
                and message.channel.id == self.bot.config["discord"]["channel_id"]
                and not message.flags.ephemeral):
            self.latest_public_id = max(self.latest_public_id, message.id)

    @commands.Cog.listener()
    async def on_ready(self):
        self.scan_tail = True

    @commands.Cog.listener()
    async def on_resumed(self):
        self.scan_tail = True

    @tasks.loop(seconds=15)
    async def monitor(self):
        if not self.accepting or self.operation.locked():
            return
        try:
            await self.manager.poll()
        except Exception:
            log.exception("Minecraft monitor")

    @tasks.loop(seconds=15)
    async def dashboard(self):
        if not self.bot.is_ready() or not self.accepting:
            return
        try:
            async with asyncio.timeout(15):
                await self.update_panel()
        except Exception as exc:
            log.warning("Dashboard unavailable: %s", exc)

    @staticmethod
    def atomic_write(path, text):
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(text)
        temporary.replace(path)

    def save_retired(self):
        if self.retired_ids:
            self.atomic_write(self.retired_file, "\n".join(map(str, sorted(self.retired_ids))) + "\n")
        else:
            self.retired_file.unlink(missing_ok=True)

    async def cleanup_retired(self):
        # Only known previous bot-owned dashboard IDs; never remove current one.
        for old_id in sorted(self.retired_ids):
            if self.message is not None and old_id == self.message.id:
                continue
            try:
                old = await self.channel.fetch_message(old_id)
                if old.author.id == self.bot.user.id:
                    try:
                        await old.delete()
                    except discord.HTTPException:
                        # If deletion is temporarily unavailable, make the stale
                        # panel inert and retry removal on the next cycle.
                        try:
                            await old.edit(content="Панель перенесена вниз.", embed=None, view=None)
                        except discord.HTTPException:
                            pass
                        raise
                else:
                    log.warning("Retired panel %s is not owned by bot; leaving untouched", old_id)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                log.warning("Could not remove previous panel %s: %s", old_id, exc)
                continue
            self.retired_ids.discard(old_id)
            self.save_retired()

    async def update_panel(self):
        channel_id = self.bot.config["discord"]["channel_id"]
        if self.channel is None:
            self.channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if self.channel.guild.id != self.bot.guild_id:
            raise RuntimeError("Wrong dashboard guild")
        file = self.bot.root / "dashboard.id"
        if self.message is None and file.exists():
            self.message = self.channel.get_partial_message(int(file.read_text().strip()))

        # One history query at startup/reconnect; later new messages are observed
        # through Gateway, avoiding an extra REST history request every 15 s.
        if self.scan_tail:
            self.scan_tail = False
            try:
                async for latest in self.channel.history(limit=1):
                    self.latest_public_id = max(self.latest_public_id, latest.id)
            except discord.HTTPException as exc:
                log.warning("Could not check dashboard position: %s", exc)

        move = self.reposition or (
            self.message is not None and self.latest_public_id > self.message.id
        )
        if self.message is not None and not move:
            try:
                self.message = await self.message.edit(content=None, embed=self.manager.embed(), view=self.panel)
                await self.cleanup_retired()
                return
            except discord.NotFound:
                self.message = None
                file.unlink(missing_ok=True)

        # Coalesce all requests within one dashboard tick. Publish the new panel
        # before retiring the old message, so a failed send keeps existing controls.
        old = self.message
        if old is not None:
            self.retired_ids.add(old.id)
            self.save_retired()
        self.reposition = False
        try:
            new = await self.channel.send(embed=self.manager.embed(), view=self.panel)
        except BaseException:
            self.reposition = self.reposition or move
            raise
        self.message = new
        self.atomic_write(file, str(new.id))
        self.latest_public_id = max(self.latest_public_id, new.id)
        self.retired_ids.discard(new.id)
        await self.cleanup_retired()
