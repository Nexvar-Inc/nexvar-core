import asyncio
import logging
import tomllib
from pathlib import Path
import discord

log = logging.getLogger("core.modules")

class ModuleManager:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.manifests = discover(bot.root)
        self.sync_pending = False

    @property
    def loaded(self):
        return {name for name in self.manifests if f"modules.{name}" in self.bot.extensions}

    async def load(self, name):
        if name not in self.manifests:
            raise ValueError(f"Модуль {name} ещё не реализован или не найден.")
        missing = [key for key in self.manifests[name].get("intents", []) if not getattr(self.bot.intents, key)]
        if missing:
            raise ValueError("Нужен перезапуск с Gateway intents: " + ", ".join(missing))
        await self.bot.load_extension(f"modules.{name}")

    async def sync(self):
        # Cogs own their commands in the local global tree. Only the configured
        # guild receives the exact desired set; globals are never published.
        self.sync_pending = True
        guild = self.bot.guild_object
        self.bot.tree.clear_commands(guild=guild)
        self.bot.tree.copy_global_to(guild=guild)
        result = await self.bot.tree.sync(guild=guild)
        self.sync_pending = False
        log.info("Synced guild %d: %s", guild.id, ", ".join(c.name for c in result))
        return result

    async def startup(self):
        for name, enabled in self.bot.config.get("modules", {}).items():
            if enabled:
                await self.load(name)
        await self.sync()

    async def cleanup_panels(self):
        # Disabled module code is not imported. The manifest declares its
        # persistent panel so the generic core can remove outdated controls.
        for name, manifest in self.manifests.items():
            if name in self.loaded or "panel_file" not in manifest:
                continue
            path = self.bot.root / manifest["panel_file"]
            if not path.exists():
                continue
            try:
                channel_id = self.bot.config
                for part in manifest["panel_channel"].split("."):
                    channel_id = channel_id[part]
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if getattr(getattr(channel, "guild", None), "id", None) != self.bot.guild_id:
                    raise RuntimeError("Panel guild mismatch")
                await channel.get_partial_message(int(path.read_text().strip())).edit(
                    content=f"Модуль {name} отключён.", embed=None, view=None)
            except discord.NotFound:
                path.unlink(missing_ok=True)
            except Exception:
                log.exception("Could not remove disabled panel %s", name)

    async def change(self, name, operation):
        async with self.lock:
            if operation == "enable":
                if name in self.loaded:
                    return "Модуль уже включён."
                await self.load(name)
            else:
                if name not in self.loaded:
                    return "Модуль не включён."
                extension = self.bot.extensions[f"modules.{name}"]
                guard = getattr(extension, "can_unload", None)
                if guard:
                    reason = await guard(self.bot)
                    if reason:
                        return reason
                if operation == "disable":
                    await self.bot.unload_extension(f"modules.{name}")
                elif operation == "reload":
                    await self.bot.reload_extension(f"modules.{name}")
                else:
                    raise ValueError("Unknown operation")
            try:
                await self.sync()
            except Exception:
                log.exception("Command sync failed")
                return "Состояние модуля изменено, но Discord не принял синхронизацию. Повтори /core sync."
            finally:
                await self.cleanup_panels()
            return "Готово. Изменение действует до перезапуска; для постоянного режима измени config.toml."

    async def shutdown(self):
        async with self.lock:
            for name in list(self.loaded):
                try:
                    await self.bot.unload_extension(f"modules.{name}")
                except Exception:
                    log.exception("Unload failed: %s", name)

def discover(root: Path):
    result = {}
    for manifest in sorted((root / "modules").glob("*/manifest.toml")):
        name = manifest.parent.name
        if name.isidentifier() and (manifest.parent / "__init__.py").is_file():
            result[name] = tomllib.loads(manifest.read_text())
    return result
