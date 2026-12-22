import asyncio
import copy
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from bot import NexvarCore, ROOT
from core.commands import CoreCog

class CoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        config=tomllib.loads((ROOT/"config.example.toml").read_text())
        config["activity"]["database"]=str(Path(self.temp.name)/"test.db")
        config["activity"]["history_import"]=False
        config["core"]["clear_global_commands"]=False
        self.bot=NexvarCore(config)
        await self.bot._async_setup_hook()
        self.bot.tree.sync=AsyncMock(side_effect=lambda *,guild=None: self.bot.tree.get_commands(guild=guild))
        await self.bot.add_cog(CoreCog(self.bot))
        self.bot.modules.cleanup_panels=AsyncMock()
        await self.bot.modules.startup()

    async def asyncTearDown(self):
        await self.bot.modules.shutdown()
        await self.bot.close()
        self.temp.cleanup()

    def names(self):
        return {x.name for x in self.bot.tree.get_commands(guild=self.bot.guild_object)}

    async def test_real_extension_registration_and_removal(self):
        self.assertEqual(self.names(),{"core","mc","activity"})
        self.assertEqual({c.name for c in self.bot.tree.get_command("mc",guild=self.bot.guild_object).commands},
                         {"start","stop","restart","status","link","players"})
        self.assertTrue(self.bot.extra_events.get("on_voice_state_update"))
        await self.bot.modules.change("activity","disable")
        self.assertEqual(self.names(),{"core","mc"})
        self.assertFalse(self.bot.extra_events.get("on_voice_state_update"))
        await self.bot.modules.change("activity","enable")
        self.assertEqual(self.names(),{"core","mc","activity"})
        await self.bot.modules.change("activity","reload")
        self.assertEqual(self.names(),{"core","mc","activity"})
        await self.bot.modules.change("minecraft","disable")
        self.assertEqual(self.names(),{"core","activity"})
        self.assertFalse(self.bot.persistent_views)

    async def test_voice_router_module_lifecycle(self):
        with self.assertRaisesRegex(ValueError, "presences"):
            await self.bot.modules.load("voice_router")
        self.bot._connection._intents.presences = True  # Simulate a reserved gateway intent.
        await self.bot.modules.change("voice_router", "enable")
        cog = self.bot.get_cog("VoiceRouterCog")
        self.assertIn("voice_router", self.names())
        self.assertIn(cog.on_presence_update, self.bot.extra_events["on_presence_update"])
        await self.bot.modules.change("voice_router", "disable")
        self.assertNotIn("voice_router", self.names())
        self.assertFalse(self.bot.extra_events.get("on_presence_update"))
        self.assertFalse(cog.scan.is_running())

    async def test_running_minecraft_cannot_unload(self):
        cog=self.bot.get_cog("MinecraftCog")
        async with cog.operation:
            result=await self.bot.modules.change("minecraft","disable")
        self.assertIn("Сначала",result)
        self.assertIn("mc",self.names())

    async def test_disabled_startup(self):
        await self.bot.modules.shutdown()
        self.bot.config["modules"]={"minecraft":False,"activity":False}
        await self.bot.modules.startup()
        self.assertEqual(self.names(),{"core"})

if __name__=="__main__":
    unittest.main()
