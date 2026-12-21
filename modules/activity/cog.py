import asyncio
import csv
import io
import logging
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands, tasks
from core.permissions import can_view_activity, is_admin
from .database import Database, now, DAY, ALONE, AFK, MUTED, DEAF, STREAM, VIDEO
from .voice import VoiceTracker
from .reactions import emoji_key
from .sharing import Preferences, auto_public, deliver, permitted, can_post
from .importer import import_history

log = logging.getLogger("activity")

def date(ts, style="f"):
    return f"<t:{int(ts)}:{style}>" if ts else "Нет данных"

def hours(seconds):
    seconds = int(seconds or 0)
    return f"{seconds//3600} ч {(seconds%3600)//60} мин"

def period(days):
    return "за всё время наблюдения" if not days else f"за {days} дн."

@app_commands.guild_only()
class ActivityCog(commands.GroupCog, group_name="activity", group_description="Статистика участников"):
    def __init__(self, bot):
        self.bot = bot
        self.settings = bot.config.get("activity", {})
        path = Path(self.settings.get("database", "data/activity.db")).expanduser()
        self.db = Database(bot.root / path, bot.guild_id)
        self.voice = VoiceTracker(self.db, max_gap=max(15,int(self.settings.get('checkpoint_seconds',30))*3))
        self.enabled = True
        self.connected = False
        self.sync_task = None
        self.import_task = None
        self.import_again = False
        self.progress = dict(running=False, scanned=0, imported=0, skipped=0, error="",
                             total=0, full=False, days=0, details=[], examined=0)
        self.checkpoint.change_interval(seconds=max(5,int(self.settings.get("checkpoint_seconds",30))))

    async def interaction_check(self, i):
        if self.enabled and i.guild_id == self.bot.guild_id:
            if i.command.name in ("user", "preferences") or can_view_activity(i, self.bot):
                return True
        await i.response.send_message("Доступ только администрации.", ephemeral=True)
        return False

    async def cog_load(self):
        self.checkpoint.start()
        if self.bot.is_ready():
            self.schedule_ready()

    async def cog_unload(self):
        self.enabled = False
        if self.connected and self.bot.is_ready():
            self.voice.checkpoint(now())
        self.connected = False
        self.voice.disconnect()
        jobs = [self.checkpoint.get_task(), self.sync_task, self.import_task]
        self.checkpoint.cancel()
        for job in jobs:
            if job: job.cancel()
        await asyncio.gather(*(j for j in jobs if j), return_exceptions=True)
        self.db.close()

    def schedule_ready(self):
        if self.enabled and (not self.sync_task or self.sync_task.done()):
            self.sync_task = asyncio.create_task(self.ready())

    async def ready(self):
        guild = self.bot.get_guild(self.bot.guild_id)
        if guild is None or guild.unavailable:
            return
        try:
            if not guild.chunked:
                await guild.chunk(cache=True)
            if not self.enabled or not self.bot.is_ready() or guild.unavailable:
                return
            members = [(m.id,int(m.joined_at.timestamp()) if m.joined_at else None)
                       for m in guild.members if not m.bot]
            if guild.chunked:
                self.db.reconcile(members, now())
            else:
                for uid,joined in members:
                    self.db.member(uid, joined)
                log.warning("Incomplete member cache; absence reconciliation skipped")
            self.connected = True
            self.voice.update(self.snapshot(guild), now())
            if self.settings.get("history_import", True):
                self.start_import(guild, catchup=True)
        except Exception:
            log.exception("Activity initial reconciliation failed")

    def start_import(self, guild, catchup=False, full=False):
        if self.import_task and not self.import_task.done():
            if catchup:
                self.import_again = True
            return False
        if full:
            self.db.begin_full_history_scan()
        self.progress["running"] = True
        self.import_task = asyncio.create_task(self.import_worker(guild))
        return True

    async def import_worker(self, guild):
        while self.enabled:
            self.import_again = False
            await import_history(guild, self.db, self.settings, self.progress)
            if not self.import_again:
                break

    def snapshot(self, guild):
        result = {}
        for channel in [*guild.voice_channels,*guild.stage_channels]:
            humans = [m for m in channel.members if not m.bot]
            for m in humans:
                state = m.voice
                if state is None or state.channel is None or state.channel.id != channel.id:
                    continue
                flags = ((ALONE if len(humans)==1 else 0)
                         | (AFK if guild.afk_channel and channel.id==guild.afk_channel.id else 0)
                         | (MUTED if state.self_mute or state.mute else 0)
                         | (DEAF if state.self_deaf or state.deaf else 0)
                         | (STREAM if state.self_stream else 0)
                         | (VIDEO if state.self_video else 0))
                result[m.id] = (channel.id,flags)
        return result

    @commands.Cog.listener()
    async def on_ready(self):
        self.schedule_ready()

    @commands.Cog.listener()
    async def on_resumed(self):
        self.schedule_ready()

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.connected = False
        self.voice.disconnect()
        if self.sync_task and not self.sync_task.done():
            self.sync_task.cancel()
            self.sync_task = None

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild):
        if guild.id == self.bot.guild_id:
            await self.on_disconnect()

    @commands.Cog.listener()
    async def on_guild_available(self, guild):
        if guild.id == self.bot.guild_id:
            self.schedule_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if self.enabled and member.guild.id == self.bot.guild_id and not member.bot:
            self.db.member(member.id, int(member.joined_at.timestamp()) if member.joined_at else now())

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if self.enabled and member.guild.id == self.bot.guild_id and not member.bot:
            self.db.leave(member.id, now())
            if self.connected:
                self.voice.checkpoint(now())
            self.voice.active.pop(member.id,None)

    @commands.Cog.listener()
    async def on_message(self, message):
        if (self.enabled and message.guild and message.guild.id == self.bot.guild_id
                and not message.author.bot and not message.webhook_id and not message.is_system()):
            joined = getattr(message.author, "joined_at", None)
            if joined:
                self.db.member(message.author.id, int(joined.timestamp()))
            self.db.messages([(message.id,message.author.id,int(message.created_at.timestamp()))])

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if not self.enabled or payload.guild_id != self.bot.guild_id:
            return
        ts = now()
        member = payload.member
        if member is None:
            guild = self.bot.get_guild(payload.guild_id)
            if guild is None:
                return
            member = guild.get_member(payload.user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(payload.user_id)
                except discord.HTTPException as exc:
                    log.warning("Reaction author unavailable: %s", exc)
                    return
        if not self.enabled or member.bot or member.id in self.db.excluded:
            return
        kind = int(getattr(payload, "burst", False))
        self.db.add_reactions(payload.message_id, emoji_key(payload.emoji), kind, [member.id], ts)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # Bot joins/leaves can affect channels; counts deliberately include humans only.
        if self.enabled and self.connected and member.guild.id == self.bot.guild_id:
            self.voice.update(self.snapshot(member.guild), now())

    @tasks.loop(seconds=30)
    async def checkpoint(self):
        if self.enabled and self.connected and self.bot.is_ready():
            guild = self.bot.get_guild(self.bot.guild_id)
            if guild and not guild.unavailable:
                self.voice.update(self.snapshot(guild), now())

    def bounds(self, days):
        t = now()
        if self.connected and self.bot.is_ready():
            self.voice.checkpoint(t)
        return (t - days*DAY if days else 0, t+1)

    def report(self, days, uid=None, current=True):
        since,until = self.bounds(days)
        return self.db.stats(since,until,uid,current),since,until

    def footer(self):
        return "ГС — время присутствия. Реакции без даты входят только в итог за всё время."

    @app_commands.command(name="preferences", description="Личные настройки публикации в этом канале")
    async def preferences(self, i: discord.Interaction):
        if i.user.id in self.db.excluded:
            return await i.response.send_message("Аккаунт исключён из сбора.", ephemeral=True)
        await i.response.send_message(
            f"**Видимость отчётов в <#{i.channel_id}>**\n"
            "Нажми на отчёт, чтобы сменить режим. Зелёный — сразу в канал, серый — только тебе. "
            "Выбор сохранится для следующих запросов здесь. Чужие карточки всегда открываются лично по умолчанию.",
            view=Preferences(self,i),ephemeral=True)

    @app_commands.command(name="user", description="Моя статистика или карточка участника для администрации")
    @app_commands.describe(member="Оставь пустым для своей карточки", public="Разово отправить в канал (Да) или только себе (Нет)")
    async def user(self, i: discord.Interaction, member: discord.Member | None=None, days: app_commands.Range[int,0,3650]=30, public: bool | None=None):
        member = member or i.user
        if member.id != i.user.id and not can_view_activity(i,self.bot):
            return await i.response.send_message("Можно посмотреть только свою карточку.",ephemeral=True)
        if member.bot or member.id in self.db.excluded:
            return await i.response.send_message("Этот аккаунт не отслеживается.", ephemeral=True)
        self.db.member(member.id, int(member.joined_at.timestamp()) if member.joined_at else None)
        rows,since,until = self.report(days,member.id,False)
        if not rows:
            return await i.response.send_message("Нет данных.", ephemeral=True)
        row=rows[0]
        e=discord.Embed(title=f"Активность: {member.display_name}"[:250], description=period(days), color=0x8b5cf6)
        e.set_thumbnail(url=member.display_avatar.url)
        fields = [
            ("Аккаунт создан",date(row["created"])),("На сервере с",date(row["joined"])),
            ("Последняя активность",date(row["last"],"R")),("Сообщения",str(row["messages"])),
            ("Реакции",str(row["reactions"])),
            ("Реакции без даты за всё время",str(row["undated_reactions"])),
            ("В ГС",hours(row["voice"])),("Наблюдаемые сессии",str(row["sessions"])),
            ("Среднее время в периоде",hours(row["voice"]//row["sessions"]) if row["sessions"] else "—"),
            ("Активные дни (UTC)",str(self.db.active_days(member.id,since,until))),
            ("В одиночестве",hours(row["alone"])),("С другими",hours(row["voice"]-row["alone"])),
            ("AFK",hours(row["afk"])),("Микрофон выключен",hours(row["muted"])),
            ("Звук выключен",hours(row["deaf"])),("Стрим",hours(row["stream"])),("Камера",hours(row["video"])),
        ]
        for name,value in fields:
            e.add_field(name=name,value=value)
        if member.id in self.voice.active:
            e.add_field(name="Сейчас",value="В голосовом канале")
        e.set_footer(text=self.footer())
        if public and not (permitted(self,i,"user",member.id) and can_post(i)):
            return await i.response.send_message("Публикация недоступна.",ephemeral=True)
        visible = auto_public(self,i,"user",public,member.id)
        await deliver(self,i,"user",visible,embed=e,subject=member.id,deferred=False)

    @app_commands.command(name="server", description="Сводная статистика сервера")
    @app_commands.describe(public="Разово отправить в канал (Да) или только себе (Нет)")
    async def server(self,i: discord.Interaction,days: app_commands.Range[int,0,3650]=30, public: bool | None=None):
        if public and not (permitted(self,i,"server") and can_post(i)):
            return await i.response.send_message("Публикация недоступна.",ephemeral=True)
        visible = auto_public(self,i,"server",public)
        await i.response.defer(ephemeral=not visible,thinking=True)
        if not self.enabled:
            return
        rows,since,until=self.report(days,current=False)
        current=sum(bool(r["present"]) for r in rows)
        counts=self.db.membership_counts(since,until)
        e=discord.Embed(title="Активность NEXVAR",description=period(days),color=0x8b5cf6)
        for label,value in [
            ("Текущие отслеживаемые участники",current),
            ("Активные участники (включая вышедших)",sum(bool(r["messages"] or r["reactions"] or r["voice"]) for r in rows)),
            ("Всего сообщений",sum(r["messages"] for r in rows)),
            ("Всего реакций",sum(r["reactions"] for r in rows)),
            ("Реакции без даты за всё время",sum(r["undated_reactions"] for r in rows)),
            ("Время в ГС",hours(sum(r["voice"] for r in rows))),
            ("Вступления (известные)",counts.get("join",0)),
            ("Выходы (зафиксированные)",counts.get("leave",0)),
            ("Отсутствие обнаружено при сверке",counts.get("absent_observed",0)),
        ]:
            e.add_field(name=label,value=str(value))
        e.set_footer(text=self.footer())
        await deliver(self,i,"server",visible,embed=e)

    @app_commands.command(name="top", description="Рейтинг по сообщениям, реакциям или голосу")
    @app_commands.choices(metric=[app_commands.Choice(name="Сообщения",value="messages"),
                                  app_commands.Choice(name="Реакции",value="reactions"),
                                  app_commands.Choice(name="Голосовые каналы",value="voice")])
    @app_commands.describe(public="Разово отправить в канал (Да) или только себе (Нет)")
    async def top(self,i: discord.Interaction,metric: str="messages",days: app_commands.Range[int,0,3650]=30, public: bool | None=None):
        if metric not in ("messages","reactions","voice"):
            return await i.response.send_message("Неизвестный показатель.",ephemeral=True)
        if public and not (permitted(self,i,"top") and can_post(i)):
            return await i.response.send_message("Публикация недоступна.",ephemeral=True)
        visible = auto_public(self,i,"top",public)
        await i.response.defer(ephemeral=not visible,thinking=True)
        if not self.enabled:
            return
        rows,_,_=self.report(days)
        ranked=sorted((r for r in rows if r[metric]>0),key=lambda r:r[metric],reverse=True)[:15]
        lines=[f"{n}. <@{r['user_id']}> — {hours(r[metric]) if metric=='voice' else r[metric]}" for n,r in enumerate(ranked,1)]
        label={"messages":"Сообщения","voice":"Голосовые каналы","reactions":"Реакции"}[metric]
        await deliver(self,i,"top",visible,content=f"**{label} · топ {period(days)}**\n"+("\n".join(lines) or "Нет активности."))

    @app_commands.command(name="inactive", description="Участники без зафиксированной активности")
    @app_commands.describe(public="Разово отправить в канал (Да) или только себе (Нет)")
    async def inactive(self,i: discord.Interaction,days: app_commands.Range[int,1,3650]=30, page: app_commands.Range[int,1,100000]=1, public: bool | None=None):
        if public and not (permitted(self,i,"inactive") and can_post(i)):
            return await i.response.send_message("Публикация недоступна.",ephemeral=True)
        visible = auto_public(self,i,"inactive",public)
        await i.response.defer(ephemeral=not visible,thinking=True)
        if not self.enabled:
            return
        rows,_,_=self.report(0)
        threshold=now()-days*DAY
        inactive=[r for r in rows if r["last"] and r["last"]<threshold and r["user_id"] not in self.voice.active]
        unknown=[r for r in rows if not r["last"] and r["user_id"] not in self.voice.active]
        inactive.sort(key=lambda r:r["last"])
        unknown.sort(key=lambda r:-r["undated_reactions"])
        lines=[]
        entries=inactive+unknown
        pages=max(1,(len(entries)+14)//15)
        page=min(page,pages)
        for r in entries[(page-1)*15:page*15]:
            label=date(r["last"],"R") if r["last"] else "нет даты активности"
            if r["undated_reactions"]:
                label+=f" · реакций без даты: {r['undated_reactions']}"
            lines.append(f"<@{r['user_id']}> — {label}")
        header=(f"**Нет датированной активности более {days} дн.**\n"
                f"Страница {page}/{pages} · известна дата: {len(inactive)} · нет даты: {len(unknown)}\n")
        footer="\nРеакции без даты могли быть недавними. Полный список — /activity export days:0."
        body=header
        for line in lines:
            if len(body)+len(line)+len(footer)+1>2000:
                break
            body+=line+"\n"
        await deliver(self,i,"inactive",visible,content=body+footer)

    @app_commands.command(name="online", description="Текущие наблюдаемые голосовые сессии")
    async def online(self,i: discord.Interaction):
        entries=list(self.voice.active.items())
        lines=[f"<@{uid}> — <#{a.channel}> · {hours(now()-a.started)}" for uid,a in entries[:25]]
        await i.response.send_message(f"Голосовых подключений: {len(entries)}\n"+("\n".join(lines) or "Нет данных / никто не подключён."),ephemeral=True)

    @app_commands.command(name="export", description="CSV отчёт, включая вышедших участников")
    async def export(self,i: discord.Interaction,days: app_commands.Range[int,0,3650]=30):
        await i.response.defer(ephemeral=True,thinking=True)
        if not self.enabled:
            return
        rows,_,_=self.report(days,current=False)
        output=io.StringIO()
        fields=["user_id","created","joined","left_at","present","last","messages","reactions","undated_reactions","voice","sessions","alone","afk","muted","deaf","stream","video"]
        writer=csv.DictWriter(output,fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
        data=io.BytesIO(output.getvalue().encode("utf-8-sig"))
        await i.followup.send("Время — Unix UTC; голосовые метрики — секунды. undated_reactions — за всё время, включены в reactions только при days=0.",
                              file=discord.File(data,filename=f"activity-{days or 'all'}.csv"),ephemeral=True)

    @app_commands.command(name="settings", description="Состояние сбора и импорта истории")
    async def settings_cmd(self,i: discord.Interaction):
        p=self.progress
        total, oldest = self.db.history_summary()
        last_status = {"complete":"без обнаруженных ошибок", "partial":"есть пропуски",
                       "error":"ошибка"}.get(self.db.get_meta("last_import_status"), "неизвестно")
        pending = self.db.get_meta("full_history_pending") == "1"
        days = max(0, int(self.settings.get("history_days", 0)))
        horizon = "вся доступная история" if not days or pending else f"{days} дн."
        text = (
            f"Сбор ГС начат: {date(int(self.db.get_meta('tracking_started')))}\n"
            f"История: {'импортируется' if p['running'] else 'не импортируется сейчас'}\n"
            f"Глубина поиска: {horizon}; полный повторный проход: {'ожидает завершения' if pending else 'нет'}\n"
            f"Каналов обработано: {p['scanned']}/{p['total']}; пропуски/ошибки: {p['skipped']}\n"
            f"Сообщений просмотрено: {p['examined']}; добавлено: {p['imported']}\n"
            f"Добавлено реакций при импорте: {p.get('reactions',0)}\n"
            f"Всего сообщений в базе: {total}; самое старое: {date(oldest)}\n"
            f"Последний проход: {date(int(self.db.get_meta('last_import') or 0))} — {last_status}\n"
            f"Автоимпорт: {self.settings.get('history_import',True)}\n"
            f"Ошибка: {p['error'] or '—'}"
        )
        if p["details"]:
            text += "\n**Пропуски текущего/последнего прохода:**\n" + "\n".join(
                f"• {entry[:160]}" for entry in p["details"][:5])
            if len(p["details"]) > 5:
                text += f"\nЕщё {len(p['details'])-5}; подробности в терминале."
        await i.response.send_message(text[:2000],ephemeral=True)

    @app_commands.command(name="import", description="Запустить или продолжить импорт истории")
    @app_commands.describe(full="Повторно проверить всю доступную историю с начала")
    async def import_cmd(self,i: discord.Interaction,full: bool=False):
        if full and not is_admin(i,self.bot.guild_id):
            return await i.response.send_message("Полный повторный импорт — только для администраторов.",ephemeral=True)
        started=self.start_import(i.guild, full=full)
        if not started:
            text="Импорт уже идёт. Дождись его завершения и повтори команду."
        elif full:
            text="Полный повторный импорт запущен. База и статистика ГС сохранены. Прогресс: /activity settings."
        else:
            text="Импорт запущен. Прогресс: /activity settings."
        await i.response.send_message(text,ephemeral=True)

    @app_commands.command(name="forget", description="Удалить статистику и исключить участника из сбора")
    async def forget(self,i: discord.Interaction,member: discord.Member,confirm: bool=False):
        if not is_admin(i,self.bot.guild_id) or not confirm:
            return await i.response.send_message("Нужны права администратора и confirm=True.",ephemeral=True)
        self.voice.active.pop(member.id,None)
        self.db.forget(member.id)
        await i.response.send_message("Статистика удалена; аккаунт исключён из дальнейшего сбора и импорта.",ephemeral=True)
