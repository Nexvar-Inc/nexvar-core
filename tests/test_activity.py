import tempfile
import unittest
from pathlib import Path
from modules.activity.database import Database, ALONE, MUTED, AFK, DAY
from modules.activity.voice import VoiceTracker

class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"test.db"
        self.db=Database(self.path,1)
        self.user=123456789012345678
        self.db.member(self.user,100)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def stats(self,since=0,until=999999):
        return self.db.stats(since,until,self.user,False)[0]

    def test_import_idempotence_and_period(self):
        self.assertEqual(self.db.messages([(10,self.user,100),(11,self.user,200)],(2,11)),2)
        self.assertEqual(self.db.messages([(11,self.user,200),(12,self.user,300)],(2,12)),1)
        self.assertEqual(self.db.cursor(2),12)
        self.assertEqual(self.stats(150,301)["messages"],2)
        self.assertEqual(self.stats()["messages"],3)
        self.assertEqual(self.stats()["last"],300)

    def test_voice_segments_period_and_disconnect(self):
        v=VoiceTracker(self.db)
        v.update({self.user:(1,ALONE)},100)
        v.update({self.user:(2,MUTED|AFK)},160)
        v.checkpoint(220)
        v.disconnect()
        v.update({self.user:(2,0)},500)
        v.update({},560)
        r=self.stats()
        self.assertEqual(r["voice"],180)
        self.assertEqual(r["sessions"],2)
        self.assertEqual(r["alone"],60)
        self.assertEqual(r["muted"],60)
        self.assertEqual(r["afk"],60)
        self.assertEqual(self.stats(150,200)["voice"],50)
        self.assertEqual(self.stats(220,500)["voice"],0)

    def test_active_days_and_persistence(self):
        self.db.messages([(11,self.user,100)])
        v=VoiceTracker(self.db)
        v.update({self.user:(1,0)},DAY-10)
        v.update({},DAY+10)
        self.assertEqual(self.db.active_days(self.user,0,2*DAY),2)
        self.db.close()
        self.db=Database(self.path,1)
        self.assertEqual(self.stats()["voice"],20)
        self.assertEqual(self.stats()["messages"],1)

    def test_membership_and_privacy_delete(self):
        self.db.leave(self.user,200)
        self.db.member(self.user,300)
        self.assertEqual(self.stats()["joined"],300)
        self.assertEqual(self.db.membership_counts(0,400),{"join":2,"leave":1})
        self.db.forget(self.user)
        self.db.messages([(11,self.user,301)])
        self.assertEqual(self.db.stats(0,400,self.user,False),[])
        self.assertIsNone(self.db.open_session(self.user,400))
        self.db.close()
        self.db=Database(self.path,1)
        self.assertIn(self.user,self.db.excluded)

if __name__=="__main__":
    unittest.main()
