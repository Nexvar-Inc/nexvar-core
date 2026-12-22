import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from modules.voice_router.router import Settings, destination, groups, playing
from modules.voice_router.cog import VoiceRouterCog


def member(uid, game=None, *, status=discord.Status.online, bot=False):
    return NS(id=uid, bot=bot, status=status,
              activities=[NS(type=discord.ActivityType.playing, name=game)] if game else [],
              move_to=AsyncMock())


def channel(cid, *members, limit=0, deny=(), category=None, position=0):
    return NS(id=cid, category_id=category, position=position, members=list(members), user_limit=limit,
              permissions_for=lambda m: NS(view_channel=m.id not in deny,
                                            connect=m.id not in deny, move_members=True))


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = member(1, " Minecraft "), member(2, "MINECRAFT")
        self.c, self.d = member(3, "VRChat"), member(4, "VRChat")
        self.settings = Settings(dict(source_channel_ids=[10], fallback_channel_ids=[30,31],
                                      game_channels={"Minecraft":20}))
        self.channels = {10:channel(10,self.a,self.b,self.c,self.d,member(5)),
                         20:channel(20),30:channel(30),31:channel(31)}

    def test_two_games_separate_and_preferred(self):
        a,b = groups(self.channels,self.settings)
        self.assertEqual(a.members,(1,2))
        self.assertEqual(b.members,(3,4))
        self.assertEqual(destination(a,self.channels,self.settings).id,20)
        self.assertEqual(destination(b,self.channels,self.settings).id,30)

    def test_fallback_busy_denied_full_and_reserved(self):
        a = groups(self.channels,self.settings)[0]
        self.channels[20].members = [self.c]
        self.channels[30].members = [member(8)]
        self.assertEqual(destination(a,self.channels,self.settings).id,31)
        self.assertIsNone(destination(a,self.channels,self.settings,{31}))
        self.channels[31] = channel(31,limit=1)
        self.assertIsNone(destination(a,self.channels,self.settings))
        self.channels[31] = channel(31,deny=(2,))
        self.assertIsNone(destination(a,self.channels,self.settings))
        self.channels[20] = channel(20, member(6,"Minecraft"),limit=3)
        self.assertEqual(destination(a,self.channels,self.settings).id,20)

    def test_no_bots_offline_listening_or_ambiguous_games(self):
        self.assertIsNone(playing(member(1,"Minecraft",bot=True)))
        self.assertIsNone(playing(member(1,"Minecraft",status=discord.Status.offline)))
        self.a.activities.append(NS(type=discord.ActivityType.playing,name="Other"))
        self.b.activities = [NS(type=discord.ActivityType.listening,name="Minecraft")]
        self.assertEqual([r.game for r in groups(self.channels,self.settings)],["vrchat"])

    def test_no_split_cross_channel_or_bounce(self):
        settings = Settings(dict(scope="all", fallback_channel_ids=[30,31],excluded_channel_ids=[20]))
        channels = {10:channel(10,self.a),20:channel(20,self.b),30:channel(30),31:channel(31)}
        self.assertFalse(groups(channels,settings))
        channels[30].members = [self.a,self.b]
        route = groups(channels,settings)[0]
        self.assertIsNone(destination(route,channels,settings))

    def test_invalid_config_and_exclusions(self):
        with self.assertRaises(ValueError):
            Settings(dict(source_channel_ids=[True]))
        with self.assertRaises(ValueError):
            Settings(dict(game_channels={"A":2,"a":3}))
        settings = Settings(dict(scope="all",excluded_channel_ids=[10], fallback_channel_ids=[20]))
        self.assertFalse(groups(self.channels,settings))


    def test_category_routing_multiple_rooms_aliases_and_fallback_order(self):
        settings = Settings(dict(source_category_ids=[100], fallback_category_ids=[100],
                                 game_channels={"Derail Valley":[20,21]},
                                 game_aliases={"Derail-Valley":"Derail Valley"}))
        a,b = member(1,"Derail Valley"),member(2,"Derail-Valley")
        channels = {10:channel(10,a,b,member(5),category=100),
                    20:channel(20,member(9,"Different"),category=300),
                    21:channel(21,category=300),
                    30:channel(30,category=100,position=10),
                    31:channel(31,category=100,position=2),
                    40:channel(40,category=200,position=0)}
        route, = groups(channels,settings)
        self.assertEqual(route.members,(1,2))
        self.assertEqual(route.game,"derail valley")
        self.assertEqual(destination(route,channels,settings).id,21)
        channels[21].members = [member(8)]
        self.assertEqual(destination(route,channels,settings).id,31)
        channels[31].members = [member(7)]
        self.assertEqual(destination(route,channels,settings).id,30)
        channels[30].members = [member(6)]
        self.assertIsNone(destination(route,channels,settings))

    def test_single_player_free_and_other_game_rooms_not_sources(self):
        settings = Settings(dict(source_category_ids=[100], fallback_category_ids=[100],
                                 game_channels={"Minecraft":20,"Minecraft VR":21}))
        a,b = member(1,"Minecraft"),member(2,"Minecraft")
        channels = {10:channel(10,a,category=100),11:channel(11,category=100),
                    20:channel(20,b,category=200),21:channel(21,category=300)}
        self.assertEqual(groups(channels,settings),[])
        # Solo member chooses where to go. No tracking constraint is carried over.
        channels[10].members = []
        channels[11].members = [a]
        self.assertEqual(groups(channels,settings),[])
        channels[20].members = []
        channels[11].members = [a,b]
        route, = groups(channels,settings)
        self.assertEqual(destination(route,channels,settings).id,20)
        a.activities[0].name = b.activities[0].name = "Minecraft VR"
        route, = groups(channels,settings)
        self.assertEqual(destination(route,channels,settings).id,21)
        channels[11].members = []
        channels[20].members = [a,b]  # Game changed in a dedicated room; leave them alone for now.
        self.assertEqual(groups(channels,settings),[])

    def test_category_exclusions_and_game_rooms_never_fallback(self):
        settings = Settings(dict(scope="all",excluded_category_ids=[200],fallback_category_ids=[100],
                                 game_channels={"Minecraft":[20,21]}))
        channels = {10:channel(10,self.c,self.d,member(9),category=100),
                    20:channel(20,category=100),21:channel(21,category=100),
                    30:channel(30,category=200),31:channel(31,category=100)}
        route, = groups(channels,settings)
        self.assertEqual(destination(route,channels,settings).id,31)
        channels[31].members = [member(8)]
        self.assertIsNone(destination(route,channels,settings))
        channels[30].members = [self.a,self.b]
        self.assertEqual(len(groups(channels,settings)),1)

    def test_aliases_validation_and_presence_ambiguity(self):
        with self.assertRaises(ValueError):
            Settings(dict(game_aliases={"A":"B","B":"C"}))
        with self.assertRaises(ValueError):
            Settings(dict(game_channels={"A":[1,True]}))
        settings = Settings(dict(game_aliases={"MC":"Minecraft"}))
        self.a.activities.append(NS(type=discord.ActivityType.playing,name="MC"))
        self.assertEqual(settings.game_for(self.a),"minecraft")
        self.a.activities.append(NS(type=discord.ActivityType.playing,name="Minecraft VR"))
        self.assertIsNone(settings.game_for(self.a))


class CogTest(unittest.IsolatedAsyncioTestCase):
    async def test_stability_and_disable(self):
        bot = MagicMock()
        bot.config = {"voice_router": {"source_channel_ids":[10], "fallback_channel_ids":[20], "settle_seconds":30}}
        bot.is_ready.return_value = True
        guild = NS(me=member(99))
        a,b = member(1,"VRChat"),member(2,"VRChat")
        source,target = channel(10,a,b),channel(20)
        source.guild = target.guild = guild
        cog = VoiceRouterCog(bot)
        cog.channels = MagicMock(return_value={10:source,20:target})
        with patch("modules.voice_router.cog.time.monotonic",return_value=100):
            await cog.route_once()
        a.move_to.assert_not_awaited()
        with patch("modules.voice_router.cog.time.monotonic",return_value=129):
            await cog.route_once()
        a.move_to.assert_not_awaited()
        with patch("modules.voice_router.cog.time.monotonic",return_value=130):
            await cog.route_once()
        a.move_to.assert_awaited_once()
        b.move_to.assert_awaited_once()
        self.assertEqual(cog.moved,2)
        with patch("modules.voice_router.cog.time.monotonic",return_value=131):
            await cog.route_once()
        a.move_to.assert_awaited_once()
        await cog.cog_unload()
        await cog.route_once()
        a.move_to.assert_awaited_once()

    async def test_party_dissolves_during_moves(self):
        bot = MagicMock()
        bot.config = {"voice_router": {"source_category_ids":[100], "fallback_category_ids":[100], "settle_seconds":0}}
        bot.is_ready.return_value = True
        guild = NS(me=member(99))
        a,b = member(1,"VRChat"),member(2,"VRChat")
        source,target = channel(10,a,b,member(5),category=100),channel(20,category=100)
        source.guild = target.guild = guild
        cog = VoiceRouterCog(bot)
        cog.channels = MagicMock(return_value={10:source,20:target})

        async def first_leaves(*args, **kwargs):
            source.members.remove(a)
            # First member immediately left the destination too.
        a.move_to.side_effect = first_leaves
        await cog.route_once()
        a.move_to.assert_awaited_once()
        b.move_to.assert_not_awaited()
        self.assertEqual(cog.moved,1)

    async def test_single_player_can_reform_party_in_another_common_room(self):
        bot = MagicMock()
        bot.config = {"voice_router": {"source_category_ids":[100], "game_channels":{"VRChat":30}, "settle_seconds":30}}
        bot.is_ready.return_value = True
        guild = NS(me=member(99))
        a,b = member(1,"VRChat"),member(2,"VRChat")
        source,other,target = channel(10,a,b,category=100),channel(20,category=100),channel(30,category=300)
        source.guild = other.guild = target.guild = guild
        cog = VoiceRouterCog(bot)
        cog.channels = MagicMock(return_value={10:source,20:other,30:target})
        with patch("modules.voice_router.cog.time.monotonic",return_value=100):
            await cog.route_once()
        source.members = [a]
        cog.invalidate(b.id)
        with patch("modules.voice_router.cog.time.monotonic",return_value=135):
            await cog.route_once()
        a.move_to.assert_not_awaited()
        source.members = []
        other.members = [a]
        cog.invalidate(a.id)
        with patch("modules.voice_router.cog.time.monotonic",return_value=150):
            await cog.route_once()
        a.move_to.assert_not_awaited()
        other.members = [a,b]
        with patch("modules.voice_router.cog.time.monotonic",return_value=160):
            await cog.route_once()
        with patch("modules.voice_router.cog.time.monotonic",return_value=189):
            await cog.route_once()
        a.move_to.assert_not_awaited()
        with patch("modules.voice_router.cog.time.monotonic",return_value=190):
            await cog.route_once()
        a.move_to.assert_awaited_once()
        b.move_to.assert_awaited_once()
