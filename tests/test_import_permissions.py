import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from modules.activity.database import Database
from modules.activity.importer import import_history
from core.permissions import can_view_activity, is_admin

class FakeChannel:
    id=100
    def __init__(self):
        self.items=[NS(id=mid,author=NS(id=uid,bot=bot),webhook_id=None,
                       is_system=lambda:False,created_at=datetime(2026,1,1,tzinfo=timezone.utc))
                    for mid,uid,bot in ((1000,123,False),(1001,456,True),(1002,123,False))]
    def permissions_for(self,member):
        return NS(view_channel=True,read_message_history=True)
    async def history(self,limit,oldest_first,after,before):
        for item in self.items:
            if after.id<item.id<before.id:
                yield item

class ImportTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_importer_cursor(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(Path(td)/"test.db",1)
            try:
                channel=FakeChannel()
                guild=NS(text_channels=[channel],voice_channels=[],stage_channels=[],me=object())
                progress={}
                await import_history(guild,db,{"include_threads":False},progress)
                self.assertEqual(progress["imported"],2)
                self.assertEqual(db.cursor(channel.id),1002)
                await import_history(guild,db,{"include_threads":False},progress)
                self.assertEqual(progress["imported"],0)
                self.assertEqual(db.stats(0,2000000000,123,False)[0]["messages"],2)
                self.assertEqual(db.stats(0,2000000000,456,False),[])
            finally:
                db.close()

class PermissionTest(unittest.TestCase):
    def test_scoped_permissions(self):
        bot=NS(guild_id=1,config={"activity":{"allowed_role_ids":[10]}})
        def i(guild,admin,roles):
            return NS(guild_id=guild,permissions=NS(administrator=admin),user=NS(roles=[NS(id=r) for r in roles]))
        self.assertTrue(can_view_activity(i(1,True,[]),bot))
        self.assertFalse(can_view_activity(i(2,True,[]),bot))
        self.assertFalse(can_view_activity(i(1,False,[20]),bot))
        self.assertTrue(can_view_activity(i(1,False,[10]),bot))
        self.assertFalse(is_admin(i(1,False,[10]),1))
