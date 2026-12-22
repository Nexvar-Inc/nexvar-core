from collections import defaultdict
from dataclasses import dataclass
import discord


def game_key(name):
    return " ".join(name.split()).casefold()


def activity_names(member):
    if member.bot or getattr(member, "status", None) == discord.Status.offline:
        return set()
    return {a.name for a in member.activities
            if a.type == discord.ActivityType.playing and a.name and game_key(a.name)}


def playing(member, aliases=None):
    aliases = aliases or {}
    # Distinct simultaneous games are ambiguous; never guess which is primary.
    games = {aliases.get(game_key(name), game_key(name)) for name in activity_names(member)}
    return next(iter(games)) if len(games) == 1 else None


@dataclass(frozen=True)
class Route:
    source: int
    game: str
    members: tuple[int, ...]


class Settings:
    def __init__(self, config):
        def ids(key):
            value = config.get(key, [])
            if not isinstance(value, list) or any(type(i) is not int or i <= 0 for i in value):
                raise ValueError(f"voice_router.{key}: expected a list of positive IDs")
            return tuple(dict.fromkeys(value))

        self.sources = ids("source_channel_ids")
        self.source_categories = ids("source_category_ids")
        self.fallback = ids("fallback_channel_ids")
        self.fallback_categories = ids("fallback_category_ids")
        self.excluded = ids("excluded_channel_ids")
        self.excluded_categories = ids("excluded_category_ids")
        self.scope = config.get("scope", "listed")
        if self.scope not in ("listed", "all"):
            raise ValueError("voice_router.scope: listed or all")
        self.delay = config.get("settle_seconds", 30)
        if type(self.delay) is not int or self.delay < 0:
            raise ValueError("voice_router.settle_seconds: expected a non-negative integer")
        self.interval = config.get("scan_seconds", 5)
        if type(self.interval) is not int or self.interval < 2:
            raise ValueError("voice_router.scan_seconds: expected an integer >= 2")
        raw = config.get("game_channels", {})
        if not isinstance(raw, dict):
            raise ValueError("voice_router.game_channels: expected a table")
        self.games = {}
        for name, channels in raw.items():
            key = game_key(name)
            if type(channels) is int:
                channels = [channels]
            if (not key or key in self.games or not isinstance(channels, list) or not channels
                    or any(type(i) is not int or i <= 0 for i in channels)):
                raise ValueError("voice_router.game_channels: invalid or duplicate game/channel")
            self.games[key] = tuple(dict.fromkeys(channels))
        self.mapped_channels = {i for channels in self.games.values() for i in channels}

        raw = config.get("game_aliases", {})
        if not isinstance(raw, dict):
            raise ValueError("voice_router.game_aliases: expected a table")
        self.aliases = {}
        for alias, game in raw.items():
            key = game_key(alias)
            if not key or key in self.aliases or not isinstance(game, str) or not game_key(game):
                raise ValueError("voice_router.game_aliases: invalid or duplicate alias")
            canonical = game_key(game)
            if key != canonical:
                self.aliases[key] = canonical
        if any(name in self.games or game in self.aliases for name, game in self.aliases.items()):
            raise ValueError("voice_router.game_aliases: use canonical names in game_channels; no alias chains")

    def game_for(self, member):
        return playing(member, self.aliases)

    def included(self, channel):
        return (channel.id not in self.excluded and
                getattr(channel, "category_id", None) not in self.excluded_categories)

    def source_allowed(self, channel):
        return self.included(channel) and (
            self.scope == "all" or channel.id in self.sources or
            getattr(channel, "category_id", None) in self.source_categories)

    def fallback_allowed(self, channel):
        return (self.included(channel) and channel.id not in self.mapped_channels and
                (channel.id in self.fallback or getattr(channel, "category_id", None) in self.fallback_categories))

    def fallback_ids(self, channels):
        result = [i for i in self.fallback if i in channels and self.fallback_allowed(channels[i])]
        # Respect configured category priority and Discord's room order.
        for category in self.fallback_categories:
            result.extend(c.id for c in sorted(channels.values(), key=lambda c: (getattr(c, "position", 0), c.id))
                          if getattr(c, "category_id", None) == category and self.fallback_allowed(c))
        return tuple(dict.fromkeys(result))


def groups(channels, settings):
    result = []
    for channel_id, channel in channels.items():
        if not settings.source_allowed(channel):
            continue
        by_game = defaultdict(list)
        for member in channel.members:
            game = settings.game_for(member)
            if game:
                by_game[game].append(member.id)
        for game, members in by_game.items():
            # A lone player is never assigned a room. A group in any of its
            # configured game rooms is already placed and can stay there.
            if len(members) >= 2 and channel_id not in settings.games.get(game, ()):
                result.append(Route(channel_id, game, tuple(sorted(members))))
    return sorted(result, key=lambda route: (route.source, route.game, route.members))


def destination(route, channels, settings, reserved=()):
    source = channels.get(route.source)
    if source is None or not settings.source_allowed(source):
        return None
    members = {m.id: m for m in source.members}
    party = [members.get(i) for i in route.members]
    if len(party) < 2 or any(m is None or settings.game_for(m) != route.game for m in party):
        return None
    mapped = settings.games.get(route.game, ())
    if route.source in mapped:
        return None
    # Explicit game rooms (in order) first, an empty common room second.
    # Do not displace unrelated users in a mapped room either.
    for channel_id in (*mapped, *settings.fallback_ids(channels)):
        if channel_id == route.source or channel_id in reserved:
            continue
        channel = channels.get(channel_id)
        if channel is None or not settings.included(channel):
            continue
        occupants = channel.members
        if occupants and (channel_id not in mapped or any(settings.game_for(m) != route.game for m in occupants)):
            continue
        if channel.user_limit and len(occupants) + len(party) > channel.user_limit:
            continue
        if any(not channel.permissions_for(m).view_channel or not channel.permissions_for(m).connect for m in party):
            continue
        if channel_id not in mapped and settings.fallback_allowed(source):
            # A game party already alone in a common room need not bounce between rooms.
            if set(members) == set(route.members):
                continue
        return channel
    return None
