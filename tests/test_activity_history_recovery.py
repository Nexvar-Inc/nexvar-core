import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import discord
from modules.activity.database import Database, ALONE
from modules.activity.importer import import_history


def msg(mid, uid, ts):
    return NS(id=mid, author=NS(id=uid, bot=False), webhook_id=None,
              is_system=lambda: False, created_at=datetime.fromtimestamp(ts, timezone.utc))


class Channel:
    def __init__(self, cid, items=(), allowed=True):
        self.id = cid
        self.name = f"ch-{cid}"
        self.items = items
        self.allowed = allowed
        self.after = None

    def permissions_for(self, member):
        return NS(view_channel=self.allowed, read_message_history=self.allowed, manage_threads=False)

    async def history(self, *, limit, oldest_first, after, before):
        self.after = after.id
        for item in self.items:
            if after.id < item.id < before.id:
                yield item


class Parent(Channel):
    def __init__(self, cid, manage, public, private):
        super().__init__(cid)
        self.manage = manage
        self.public = public
        self.private = private
        self.archived_calls = []

    def permissions_for(self, member):
        perms = super().permissions_for(member)
        perms.manage_threads = self.manage
        return perms

    async def archived_threads(self, *, limit, private=False, joined=False):
        self.archived_calls.append((private, joined))
        for thread in self.private if private else self.public:
            yield thread


def guild(channels):
    return NS(text_channels=channels, voice_channels=[], stage_channels=[], me=object())


class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "activity.db"
        self.db = Database(self.path, 1)
        self.addCleanup(lambda: self.db.close())

    async def test_full_scan_recovers_messages_before_cursor_and_preserves_voice(self):
        self.db.member(123, 50)
        self.db.messages([(1002, 123, 200)], (100, 1002))
        session = self.db.open_session(123, 300)
        self.db.spans([(session, 123, 300, 360, ALONE)])
        self.db.forget(777)
        channel = Channel(100, [msg(1000, 123, 100), msg(1001, 777, 110), msg(1002, 123, 200)])
        progress = {}
        await import_history(guild([channel]), self.db, {"include_threads":False}, progress)
        self.assertEqual(progress["imported"], 0)

        self.db.begin_full_history_scan()
        self.db.close()
        self.db = Database(self.path, 1)
        self.assertEqual(self.db.get_meta("full_history_pending"), "1")
        await import_history(guild([channel]), self.db,
                             {"include_threads":False, "history_days":30}, progress)
        self.assertEqual(channel.after, 1)
        self.assertEqual(progress["examined"], 3)
        self.assertEqual(progress["imported"], 1)
        self.assertEqual(self.db.history_summary(), (2, 100))
        self.assertEqual(self.db.stats(0, 1000, 123, False)[0]["voice"], 60)
        self.assertEqual(self.db.stats(0, 1000, 777, False), [])
        self.assertEqual(self.db.get_meta("full_history_pending"), "0")
        self.assertEqual(self.db.get_meta("last_import_status"), "complete")

    async def test_partial_scan_resumes_when_permissions_recovered(self):
        self.db.begin_full_history_scan()
        good = Channel(100, [msg(1000,123,100)])
        denied = Channel(101, [msg(1001,456,110)], allowed=False)
        settings = {"include_threads":False, "history_days":30}
        progress = {}
        await import_history(guild([good, denied]), self.db, settings, progress)
        self.assertEqual(progress["scanned"], 1)
        self.assertEqual(progress["skipped"], 1)
        self.assertIn("ch-101", progress["details"][0])
        self.assertEqual(self.db.get_meta("last_import_status"), "partial")
        self.assertEqual(self.db.get_meta("full_history_pending"), "1")
        self.db.close()
        self.db = Database(self.path, 1)
        denied.allowed = True
        await import_history(guild([good, denied]), self.db, settings, progress)
        self.assertEqual(good.after, 1000)
        self.assertEqual(denied.after, 1)
        self.assertEqual(self.db.history_summary(), (2, 100))
        self.assertEqual(self.db.get_meta("full_history_pending"), "0")

    async def test_active_and_archived_thread_discovery(self):
        active = Channel(201, [msg(1001,123,100)])
        public = Channel(202, [msg(1002,123,200)])
        private = Channel(203, [msg(1003,123,300)])
        joined = Channel(204, [msg(1004,123,400)])
        admin_parent = Parent(100, True, [public], [private])
        normal_parent = Parent(101, False, [], [joined])
        g = guild([admin_parent, normal_parent])
        g.threads = [active]  # The refresh overlaps with the cache, import once.
        g.forums = []
        async def active_threads():
            return [active]
        g.active_threads = active_threads
        with patch("modules.activity.importer.discord.TextChannel", Parent):
            progress = {}
            await import_history(g, self.db, {"include_threads":True}, progress)
        self.assertEqual(admin_parent.archived_calls, [(False,False),(True,False)])
        self.assertEqual(normal_parent.archived_calls, [(False,False),(True,True)])
        self.assertEqual(progress["total"], 6)
        self.assertEqual(progress["scanned"], 6)
        self.assertEqual(self.db.history_summary(), (4, 100))

    async def test_http_failure_preserves_successfully_yielded_prefix(self):
        class Broken(Channel):
            async def history(self, **kw):
                async for item in super().history(**kw):
                    yield item
                raise discord.HTTPException(NS(status=503, reason="unavailable"), "network")

        self.db.begin_full_history_scan()
        broken = Broken(100, [msg(1000,123,100)])
        progress = {}
        await import_history(guild([broken]), self.db, {"include_threads":False}, progress)
        self.assertEqual(self.db.cursor(100), 1000)
        self.assertEqual(self.db.history_summary(), (1, 100))
        self.assertEqual(self.db.get_meta("full_history_pending"), "1")
        self.assertEqual(progress["skipped"], 1)


if __name__ == "__main__":
    unittest.main()
