"""Unique reactions given by people. Historical timestamps are unknown."""
import discord


def emoji_key(emoji):
    eid = getattr(emoji, "id", None)
    if eid is not None:
        return f"id:{eid}"
    return "unicode:" + (getattr(emoji, "name", None) or str(emoji))


async def scan_reactions(message, db, progress, skipped, channel):
    for reaction in getattr(message, "reactions", ()):
        burst = getattr(reaction, "burst_count", 0) or 0
        counts = ((discord.ReactionType.normal, reaction.count - burst),
                  (discord.ReactionType.burst, burst))
        for kind, count in counts:
            if count <= 0:
                continue
            users = set()
            try:
                async for user in reaction.users(limit=count, type=kind):
                    if not user.bot:
                        users.add(user.id)
            except discord.HTTPException as exc:
                skipped(channel, f"реакции на {message.id}: {exc}")
            progress["reactions"] += db.add_reactions(
                message.id, emoji_key(reaction.emoji), kind.value, users)
