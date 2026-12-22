import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from modules.activity.cog import ActivityCog


def request(name="user", admin=False, uid=7, channel=123):
    return NS(guild_id=1,channel_id=channel,channel=None,command=NS(name=name),
              response=AsyncMock(),followup=AsyncMock(),edit_original_response=AsyncMock(),
              permissions=NS(administrator=admin,send_messages=True),
              user=NS(id=uid,roles=[],bot=False,joined_at=None,display_name="Alan",
                      display_avatar=NS(url="https://example.org/a.png")))


class SharingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.bot=NS(root=Path(td.name),guild_id=1,config={},is_ready=lambda:False)
        self.cog=ActivityCog(self.bot)
        self.addCleanup(lambda:self.cog.db.close())

    async def test_access(self):
        for name in ("server","top","inactive","export","forget","settings","online","import"):
            cmd=self.cog.__cog_app_commands_group__.get_command(name)
            self.assertFalse(await cmd._check_can_run(request(name)))
            self.assertTrue(await cmd._check_can_run(request(name,True)))
        for name in ("user","preferences"):
            self.assertTrue(await self.cog.interaction_check(request(name)))
        i=request()
        await self.cog.user.callback(self.cog,i,request(uid=8).user,public=True)
        self.assertNotIn("embed",i.response.send_message.call_args.kwargs)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])

    async def test_publish_once(self):
        i=request()
        await self.cog.user.callback(self.cog,i)
        preview=i.response.send_message.call_args.kwargs
        self.assertTrue(preview["ephemeral"])
        view=preview["view"]
        self.assertFalse(await view.interaction_check(request(uid=8)))
        self.assertFalse(await view.interaction_check(request(channel=321)))
        click=request()
        self.assertTrue(await view.interaction_check(click))
        await view.children[0].callback(click)
        sent=click.response.send_message.call_args.kwargs
        self.assertFalse(sent["ephemeral"])
        self.assertIs(sent["embed"],preview["embed"])
        self.assertFalse(sent["allowed_mentions"].users)
        await view.children[0].callback(click)
        self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])

    async def test_preferences_persist_and_scope(self):
        i=request("preferences")
        await self.cog.preferences.callback(self.cog,i)
        view=i.response.send_message.call_args.kwargs["view"]
        self.assertEqual(len(view.children),1)
        await view.children[0].callback(i)
        self.cog.db.close()
        self.cog=ActivityCog(self.bot)
        for i,override,private in [(request(),None,False),(request(),False,True),
                (request(channel=555),None,True),(request(uid=8),None,True),
                (request(uid=8),True,False)]:
            await self.cog.user.callback(self.cog,i,public=override)
            self.assertEqual(i.response.send_message.call_args.kwargs["ephemeral"],private)
        a=request(admin=True)
        await self.cog.user.callback(self.cog,a,request(uid=8).user)
        self.assertTrue(a.response.send_message.call_args.kwargs["ephemeral"])
        self.cog.db.forget(7)
        self.assertFalse(self.cog.db.sharing(7,123))

    async def test_reports_and_revocation(self):
        self.cog.settings["admin_channel_ids"] = [123]
        for name in ("top","server","inactive"):
            cmd=getattr(self.cog,name)
            for public in (True,False):
                i=request(name,True)
                await cmd.callback(self.cog,i,public=public)
                self.assertEqual(i.response.defer.call_args.kwargs["ephemeral"],not public)
                result=i.followup.send.call_args.kwargs
                self.assertEqual(result["ephemeral"],not public)
                if not public:
                    click=request(name,False)
                    await result["view"].children[0].callback(click)
                    self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])

    async def test_read_only(self):
        i=request()
        i.permissions.send_messages=False
        await self.cog.user.callback(self.cog,i)
        self.assertNotIn("view",i.response.send_message.call_args.kwargs)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])

    async def test_admin_only_default_and_saved_preferences(self):
        for name in ("top", "server", "inactive"):
            self.cog.db.set_sharing(7,123,name,True)
            for public in (None,True,False):
                i=request(name,True)
                await getattr(self.cog,name).callback(self.cog,i,public=public)
                self.assertTrue(i.response.defer.call_args.kwargs["ephemeral"])
                self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
                self.assertNotIn("view",i.followup.send.call_args.kwargs)
        i=request("preferences",True)
        await self.cog.preferences.callback(self.cog,i)
        self.assertEqual(len(i.response.send_message.call_args.kwargs["view"].children),1)
        # With one explicitly configured channel, other channels stay blocked.
        self.cog.settings["admin_channel_ids"]=[123]
        for channel in (123,456):
            i=request("top",True,channel=channel)
            await self.cog.top.callback(self.cog,i,public=True)
            self.assertEqual(i.followup.send.call_args.kwargs["ephemeral"],channel!=123)
        # Personal and other-user cards preserve the existing access rules.
        i=request(admin=True)
        await self.cog.user.callback(self.cog,i,request(uid=8).user,public=True)
        self.assertFalse(i.response.send_message.call_args.kwargs["ephemeral"])

    async def test_channel_revoked_after_preview(self):
        self.cog.settings["admin_channel_ids"]=[123]
        i=request("top",True)
        await self.cog.top.callback(self.cog,i,public=False)
        view=i.followup.send.call_args.kwargs["view"]
        self.cog.settings["admin_channel_ids"]=[]
        click=request("top",True)
        await view.children[0].callback(click)
        self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])
        self.assertFalse(view.sent)

    async def test_custom_restricted_reports(self):
        self.cog.settings["admin_only_public_reports"]=["inactive","other_user"]
        i=request("top",True)
        await self.cog.top.callback(self.cog,i,public=True)
        self.assertFalse(i.followup.send.call_args.kwargs["ephemeral"])
        i=request(admin=True)
        await self.cog.user.callback(self.cog,i,request(uid=8).user,public=True)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        self.assertNotIn("view",i.response.send_message.call_args.kwargs)
        i=request()
        await self.cog.user.callback(self.cog,i,public=True)
        self.assertFalse(i.response.send_message.call_args.kwargs["ephemeral"])
