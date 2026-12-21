import asyncio
import logging
import os
import signal
import tomllib
from pathlib import Path
import discord
from discord.ext import commands
from dotenv import load_dotenv
from core.module_manager import ModuleManager, discover
from core.commands import CoreCog

ROOT = Path(__file__).resolve().parent

class NexvarCore(commands.Bot):
    def __init__(self, config, root=ROOT):
        self.root = root
        self.config = config
        self.guild_id = int(config["discord"]["guild_id"])
        self.guild_object = discord.Object(id=self.guild_id)
        intents = discord.Intents.none()
        intents.guilds = True
        intents.dm_messages = False
        for key in config.get("core", {}).get("reserve_intents", []):
            if not hasattr(intents, key):
                raise ValueError(f"Unknown intent: {key}")
            setattr(intents, key, True)
        manifests = discover(root)
        for name, enabled in config.get("modules", {}).items():
            if enabled:
                if name not in manifests:
                    raise ValueError(f"Unknown enabled module: {name}")
                for key in manifests[name].get("intents", []):
                    setattr(intents, key, True)
        super().__init__(command_prefix=commands.when_mentioned, intents=intents,
                         allowed_mentions=discord.AllowedMentions.none())
        self.modules = ModuleManager(self)

    async def setup_hook(self):
        # Clear obsolete global commands once per boot before local registration.
        # This application is dedicated to NEXVAR Core; do not enable on a shared app.
        if self.config.get("core", {}).get("clear_global_commands", False):
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
        await self.add_cog(CoreCog(self))
        await self.modules.startup()

    async def on_ready(self):
        logging.getLogger("core").info("Ready: %s guild=%s", self.user, self.guild_id)
        await self.modules.cleanup_panels()

    async def on_message(self, message):
        # Slash-only core. Cog listeners receive events independently.
        return

async def main():
    load_dotenv(ROOT / ".env")
    config = tomllib.loads((ROOT / "config.toml").read_text())
    logging.basicConfig(level=config.get("core", {}).get("log_level", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.environ.get("DISCORD_TOKEN")
    if not token or token == "PASTE_TOKEN_HERE":
        raise RuntimeError("Укажи DISCORD_TOKEN в .env")
    bot = NexvarCore(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with bot:
        connection = asyncio.create_task(bot.start(token))
        waiter = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait((connection, waiter), return_when=asyncio.FIRST_COMPLETED)
            if connection in done:
                await connection
        finally:
            waiter.cancel()
            await bot.modules.shutdown()
            await bot.close()
            connection.cancel()
            await asyncio.gather(connection, waiter, return_exceptions=True)

if __name__ == "__main__":
    asyncio.run(main())
