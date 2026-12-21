import logging
import discord
from discord import app_commands
from discord.ext import commands
from .permissions import is_admin

log = logging.getLogger("core")

@app_commands.default_permissions(administrator=True)
class CoreCog(commands.GroupCog, group_name="core", group_description="Управление NEXVAR Core"):
    def __init__(self, bot):
        self.bot = bot

    async def interaction_check(self, interaction):
        if is_admin(interaction, self.bot.guild_id):
            return True
        await interaction.response.send_message("Только для администраторов.", ephemeral=True)
        return False

    @app_commands.command(name="status", description="Состояние ядра")
    async def status(self, i: discord.Interaction):
        await i.response.send_message(
            f"NEXVAR Core v0.1.0\nМодулей: {len(self.bot.modules.loaded)}\n"
            f"Gateway: {self.bot.latency*1000:.0f} мс\n"
            f"Синхронизация: {'ожидается' if self.bot.modules.sync_pending else 'OK'}",
            ephemeral=True)

    @app_commands.command(name="modules", description="Список модулей")
    async def modules(self, i: discord.Interaction):
        configured = self.bot.config.get("modules", {})
        names = sorted(set(configured) | set(self.bot.modules.manifests))
        rows = [f"{n}: {'🟢 включён' if n in self.bot.modules.loaded else '⚪ выключен' if n in self.bot.modules.manifests else '⚪ не реализован'}"
                f" | при запуске: {configured.get(n, False)}" for n in names]
        await i.response.send_message("\n".join(rows) or "Нет модулей", ephemeral=True)

    async def change(self, i, name, op):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.bot.modules.change(name.strip(), op)
        except Exception as exc:
            log.exception("Module operation failed")
            result = f"Ошибка: {exc}"
        await i.followup.send(result[:1900], ephemeral=True)

    @app_commands.command(name="enable", description="Включить модуль до перезапуска")
    async def enable(self, i: discord.Interaction, module: str):
        await self.change(i, module, "enable")

    @app_commands.command(name="disable", description="Выключить модуль до перезапуска")
    async def disable(self, i: discord.Interaction, module: str):
        await self.change(i, module, "disable")

    @app_commands.command(name="reload", description="Перезагрузить модуль")
    async def reload(self, i: discord.Interaction, module: str):
        await self.change(i, module, "reload")

    @app_commands.command(name="sync", description="Повторить синхронизацию команд")
    async def sync(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.bot.modules.lock:
                count = len(await self.bot.modules.sync())
                await self.bot.modules.cleanup_panels()
            await i.followup.send(f"Синхронизировано групп: {count}", ephemeral=True)
        except Exception:
            log.exception("Manual sync failed")
            await i.followup.send("Ошибка синхронизации, см. журнал.", ephemeral=True)
