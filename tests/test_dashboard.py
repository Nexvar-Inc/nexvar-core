import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from modules.minecraft.cog import MinecraftCog


class FakeMessage:
    def __init__(self, channel, message_id, author):
        self.channel = channel
        self.guild = channel.guild
        self.id = message_id
        self.author = SimpleNamespace(id=author)
        self.flags = SimpleNamespace(ephemeral=False)
        self.edit = AsyncMock(return_value=self)
        self.delete = AsyncMock(side_effect=lambda: channel.messages.pop(self.id))


class FakeChannel:
    def __init__(self, guild, channel, bot_user):
        self.guild = SimpleNamespace(id=guild)
        self.id = channel
        self.bot_user = bot_user
        self.messages = {}
        self.sequence = 100
        self.history_calls = 0

    def append(self, author):
        self.sequence += 1
        message = FakeMessage(self, self.sequence, author)
        self.messages[message.id] = message
        return message

    async def history(self, *, limit):
        self.history_calls += 1
        if self.messages:
            yield self.messages[max(self.messages)]

    async def send(self, **kwargs):
        return self.append(self.bot_user)

    async def fetch_message(self, message_id):
        return self.messages[message_id]

    def get_partial_message(self, message_id):
        return self.messages[message_id]


class DashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = tomllib.loads((Path(__file__).resolve().parents[1] / "config.example.toml").read_text())
        guild = config["discord"]["guild_id"]
        channel = config["discord"]["channel_id"]
        self.channel = FakeChannel(guild, channel, 42)
        self.bot = SimpleNamespace(root=self.root, config=config, guild_id=guild,
                                   get_channel=lambda _: self.channel,
                                   user=SimpleNamespace(id=42))
        self.cog = self.make_cog()

    def make_cog(self):
        cog = MinecraftCog(self.bot)
        self.addCleanup(cog.panel.stop)
        return cog

    async def test_stays_last_and_does_not_loop(self):
        await self.cog.update_panel()
        first = self.cog.message
        await self.cog.on_message(first)
        await self.cog.update_panel()
        self.assertIs(self.cog.message, first)
        first.edit.assert_awaited_once()
        user_message = self.channel.append(23)
        await self.cog.on_message(user_message)
        await self.cog.update_panel()
        new = self.cog.message
        self.assertGreater(new.id, user_message.id)
        self.assertNotIn(first.id, self.channel.messages)
        self.assertIn(user_message.id, self.channel.messages)
        self.assertEqual((self.root / "dashboard.id").read_text(), str(new.id))
        await self.cog.on_message(new)
        await self.cog.update_panel()
        self.assertIs(self.cog.message, new)
        self.assertEqual(self.channel.history_calls, 1)

    async def test_restarts_with_existing_panel_and_new_history(self):
        await self.cog.update_panel()
        first = self.cog.message
        user_message = self.channel.append(23)
        restarted = self.make_cog()
        await restarted.update_panel()
        self.assertGreater(restarted.message.id, user_message.id)
        self.assertNotIn(first.id, self.channel.messages)
        self.assertIn(user_message.id, self.channel.messages)

    async def test_status_command_moves_panel_even_without_public_history(self):
        await self.cog.update_panel()
        first = self.cog.message
        interaction = SimpleNamespace(guild_id=self.bot.guild_id, channel_id=self.channel.id,
                                      response=SimpleNamespace(send_message=AsyncMock()))
        await self.cog.action(interaction, "status")
        self.assertTrue(interaction.response.send_message.call_args.kwargs["ephemeral"])
        await self.cog.update_panel()
        self.assertGreater(self.cog.message.id, first.id)
        self.assertNotIn(first.id, self.channel.messages)

    async def test_send_failure_keeps_previous_panel(self):
        await self.cog.update_panel()
        first = self.cog.message
        public = self.channel.append(23)
        await self.cog.on_message(public)
        send = self.channel.send
        self.channel.send = AsyncMock(side_effect=RuntimeError("network"))
        with self.assertRaises(RuntimeError):
            await self.cog.update_panel()
        self.assertIn(first.id, self.channel.messages)
        self.assertEqual((self.root / "dashboard.id").read_text(), str(first.id))
        self.channel.send = send
        await self.cog.update_panel()
        self.assertNotIn(first.id, self.channel.messages)
        self.assertGreater(self.cog.message.id, public.id)

    async def test_failed_delete_is_retried_without_reposting(self):
        await self.cog.update_panel()
        first = self.cog.message
        old_delete = first.delete
        first.delete = AsyncMock(side_effect=discord.HTTPException(
            SimpleNamespace(status=503, reason="unavailable"), "network"))
        self.cog.reposition = True
        await self.cog.update_panel()
        new = self.cog.message
        self.assertIn(first.id, self.channel.messages)
        self.assertIn(first.id, self.cog.retired_ids)
        self.assertEqual((self.root / "dashboard.retired").read_text().strip(), str(first.id))
        first.edit.assert_awaited_with(content="Панель перенесена вниз.", embed=None, view=None)
        first.delete = old_delete
        restarted = self.make_cog()
        await restarted.update_panel()
        self.assertEqual(restarted.message.id, new.id)
        self.assertNotIn(first.id, self.channel.messages)
        self.assertFalse((self.root / "dashboard.retired").exists())
