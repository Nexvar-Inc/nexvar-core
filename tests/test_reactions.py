import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path
from types import SimpleNamespace as NS
from modules.activity.cog import ActivityCog
from modules.activity.reactions import scan_reactions, emoji_key
from modules.activity.importer import import_history
from modules.activity.database import DAY


class Reaction:
    count = 3
    burst_count = 1
    emoji = "👍"

    async def users(self, *, limit, type):
        yield NS(id=7, bot=False)
        if not type.value:
            yield NS(id=9, bot=True)


class ReactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.cog = ActivityCog(NS(root=Path(td.name), config={}, guild_id=1,
                                  is_ready=lambda: False))
        self.db = self.cog.db
        self.addCleanup(self.db.close)
        self.db.member(7, 10)
        self.payload = NS(guild_id=1, member=NS(id=7,bot=False), message_id=500,
                          emoji=NS(id=None,name="👍"),burst=False)

    def stats(self, since=0):
        return self.db.stats(since, DAY*5, 7)[0]

    async def test_live_distinct_dedup_and_forget(self):
        with patch.dict(ActivityCog.on_raw_reaction_add.__globals__,now=lambda: DAY*2):
            await self.cog.on_raw_reaction_add(self.payload)
            await self.cog.on_raw_reaction_add(self.payload)
            self.payload.emoji = NS(id=456,name="old")
            await self.cog.on_raw_reaction_add(self.payload)
            self.payload.emoji.name="new"
            await self.cog.on_raw_reaction_add(self.payload)
        self.assertEqual(self.stats(DAY)["reactions"],2)
        self.assertEqual(self.stats()["messages"],0)
        self.assertEqual(self.stats()["last"],DAY*2)
        self.assertEqual(self.db.active_days(7,DAY,DAY*5),1)
        self.db.forget(7)
        await self.cog.on_raw_reaction_add(self.payload)
        self.assertEqual(self.db.add_reactions(10,"x",0,[7]),0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM reactions").fetchone()[0],0)

    async def test_undated_and_live_overlap(self):
        progress={"reactions":0}
        for _ in range(2):
            await scan_reactions(NS(id=500,reactions=[Reaction()]),self.db,progress,None,None)
        self.assertEqual(progress["reactions"],2)
        self.assertEqual(self.stats()["reactions"],2)
        self.assertEqual(self.stats(DAY)["reactions"],0)
        self.assertIsNone(self.stats()["last"])
        self.assertEqual(self.db.active_days(7,0,DAY*5),0)
        self.assertEqual(self.db.stats(0,DAY*5,9,False),[])
        with patch.dict(ActivityCog.on_raw_reaction_add.__globals__,now=lambda: DAY*3):
            await self.cog.on_raw_reaction_add(self.payload)
        self.assertEqual(self.stats()["reactions"],2)
        self.assertEqual(self.stats()["undated_reactions"],1)
        self.assertEqual(self.stats(DAY)["reactions"],1)
        self.assertEqual(self.stats()["last"],DAY*3)

    async def test_import_on_bot_post(self):
        async def history(**kwargs):
            yield NS(id=500, author=NS(bot=True), reactions=[Reaction()])
        ch=NS(id=21,history=history,permissions_for=lambda _:NS(view_channel=True,read_message_history=True))
        g=NS(text_channels=[ch],voice_channels=[],stage_channels=[],me=None)
        progress={}
        await import_history(g,self.db,{"include_threads":False},progress)
        self.assertEqual(progress["reactions"],2)
        self.assertEqual(progress["imported"],0)
        self.assertEqual(self.stats()["reactions"],2)

    async def test_bot_and_other_guild_ignored(self):
        self.payload.guild_id=2
        await self.cog.on_raw_reaction_add(self.payload)
        self.payload.guild_id=1
        self.payload.member.bot=True
        await self.cog.on_raw_reaction_add(self.payload)
        self.assertEqual(self.stats()["reactions"],0)

    async def test_reports(self):
        self.db.add_reactions(41,"test",0,[7])
        i=NS(response=AsyncMock(),followup=AsyncMock(),guild_id=1,user=NS(id=7),channel_id=3,channel=None,permissions=NS(administrator=True,send_messages=True))
        await self.cog.inactive.callback(self.cog,i)
        self.assertIn("реакций без даты: 1", i.followup.send.call_args.args[0])
        await self.cog.top.callback(self.cog,i,"reactions",0)
        self.assertIn("<@7> — 1",i.followup.send.call_args.args[0])
        await self.cog.export.callback(self.cog,i,0)
        csv=i.followup.send.call_args.kwargs["file"].fp.read().decode("utf-8-sig")
        self.assertIn("messages,reactions,undated_reactions",csv)
