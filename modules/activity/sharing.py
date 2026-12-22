"""Private previews, explicit sharing and per-channel opt-in."""
import asyncio
import discord
from core.permissions import is_admin

LABELS = {"user": "Моя активность", "server": "Сервер", "top": "Топ", "inactive": "Неактивные"}


DEFAULT_ADMIN_ONLY = ("server", "top", "inactive")


def channel_allows(cog, i, kind, subject=None):
    """Only explicitly configured channel IDs may receive restricted reports."""
    settings = cog.settings
    restricted = settings.get("admin_only_public_reports", DEFAULT_ADMIN_ONLY)
    if not isinstance(restricted, (list, tuple)):
        restricted = DEFAULT_ADMIN_ONLY
    if kind not in restricted and not (
            kind == "user" and subject != i.user.id and "other_user" in restricted):
        return True
    channels = settings.get("admin_channel_ids", [])
    if not isinstance(channels, (list, tuple)):
        return False
    return i.channel_id is not None and any(
        type(channel_id) is int and channel_id == i.channel_id for channel_id in channels)


def permitted(cog, i, kind, subject=None):
    if not cog.enabled or i.guild_id != cog.bot.guild_id or kind not in LABELS:
        return False
    if not channel_allows(cog, i, kind, subject):
        return False
    if kind == "user":
        if subject in cog.db.excluded:
            return False
        if subject == i.user.id:
            return True
    return is_admin(i, cog.bot.guild_id)


def can_post(i):
    if isinstance(i.channel, discord.Thread):
        return i.permissions.send_messages_in_threads
    return i.permissions.send_messages


def auto_public(cog, i, kind, public, subject=None):
    if not permitted(cog, i, kind, subject) or not can_post(i):
        return False
    if public is not None:
        return public
    if kind == "user" and subject != i.user.id:
        return False
    return kind in cog.db.sharing(i.user.id, i.channel_id)


class OwnerView(discord.ui.View):
    def __init__(self, cog, i):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner = i.user.id
        self.channel = i.channel_id
        self.lock = asyncio.Lock()

    async def interaction_check(self, i):
        if (self.cog.enabled and i.guild_id == self.cog.bot.guild_id and
                self.owner == i.user.id and self.channel == i.channel_id):
            return True
        await i.response.send_message("Открой команду заново в своём канале.", ephemeral=True)
        return False


class ShareView(OwnerView):
    def __init__(self, cog, i, kind, subject, data):
        super().__init__(cog, i)
        self.kind, self.subject, self.data = kind, subject, data
        self.sent = False

    @discord.ui.button(label="Показать в этом канале", style=discord.ButtonStyle.primary)
    async def publish(self, i, button):
        async with self.lock:
            if self.sent:
                return await i.response.send_message("Уже опубликовано.", ephemeral=True)
            if not permitted(self.cog, i, self.kind, self.subject) or not can_post(i):
                return await i.response.send_message("Публикация недоступна.", ephemeral=True)
            await i.response.send_message(**self.data, ephemeral=False,
                                          allowed_mentions=discord.AllowedMentions.none())
            self.sent = True
            button.disabled = True
            button.label = "Опубликовано"
            try:
                await self.original.edit_original_response(view=self)
            except discord.HTTPException:
                pass
            self.stop()


async def deliver(cog, i, kind, public, *, content=None, embed=None, subject=None, deferred=True):
    data = {"embed": embed} if embed is not None else {"content": content}
    allowed = permitted(cog, i, kind, subject) and can_post(i)
    # Deferred Discord responses inherit the visibility of the original defer.
    # If permission changes during a public report, do not send its contents.
    if public and not allowed and deferred:
        await i.edit_original_response(content="Публикация недоступна.", embed=None, view=None)
        return
    public = bool(public and allowed)
    opts = dict(ephemeral=not public, allowed_mentions=discord.AllowedMentions.none())
    if not public and allowed:
        view = ShareView(cog, i, kind, subject, data)
        view.original = i
        opts["view"] = view
    send = i.followup.send if deferred else i.response.send_message
    if embed is not None:
        await send(embed=embed, **opts)
    else:
        await send(content, **opts)


class Preferences(OwnerView):
    def __init__(self, cog, i):
        super().__init__(cog, i)
        self.render(i)

    def render(self, i):
        self.clear_items()
        selected = self.cog.db.sharing(self.owner, self.channel)
        for key, label in LABELS.items():
            if not permitted(self.cog, i, key, self.owner) or not can_post(i):
                continue
            active = key in selected
            button = discord.ui.Button(label=label + (" · в канал" if active else " · лично"),
                style=discord.ButtonStyle.success if active else discord.ButtonStyle.secondary)
            async def toggle(interaction, kind=key, target=not active):
                async with self.lock:
                    if not permitted(self.cog, interaction, kind, self.owner) or not can_post(interaction):
                        return await interaction.response.send_message("Нет доступа.", ephemeral=True)
                    self.cog.db.set_sharing(self.owner, self.channel, kind, target)
                    self.render(interaction)
                    await interaction.response.edit_message(view=self)
            button.callback = toggle
            self.add_item(button)
