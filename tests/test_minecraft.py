import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from modules.minecraft.server import Manager

class MinecraftTest(unittest.IsolatedAsyncioTestCase):
    async def test_process_lifecycle_with_simulated_server(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            mc=root/"mc.py"
            mc.write_text("import sys\nfor line in sys.stdin:\n if line.strip()=='stop': break\n")
            ph=root/"porthole"
            ph.write_text("#!/usr/bin/env python3\nimport json,sys\nfor e in [{'event':'steam_id','steam_id':'123'},{'event':'static_code','code':'ABC'},{'event':'lobby_ready','lobby_id':1234}]: print(json.dumps(e),flush=True)\nfor line in sys.stdin:\n if line.strip()=='quit': break\n")
            ph.chmod(0o700)
            import sys
            conf={"minecraft":{"directory":td,"command":[sys.executable,str(mc)],"host":"127.0.0.1","port":25565,"idle_minutes":30,"startup_timeout":5},
                  "porthole":{"binary":str(ph),"visibility":"friends","max_peers":100,"game_name":"Minecraft"}}
            manager=Manager(root,conf)
            async def ping():
                if not manager.alive(manager.mc):
                    raise OSError("offline")
                return SimpleNamespace(players=SimpleNamespace(online=0,max=20))
            manager.ping=ping
            try:
                self.assertIn("запущены",await manager.start())
                self.assertEqual(manager.code,"ABC")
                self.assertEqual(manager.lobby,1234)
                await manager.poll()
                self.assertEqual(manager.state,"IDLE")
            finally:
                await manager.stop()
            self.assertEqual(manager.state,"OFFLINE")
            self.assertIsNone(manager.mc)
            self.assertIsNone(manager.ph)

if __name__=="__main__":
    unittest.main()
