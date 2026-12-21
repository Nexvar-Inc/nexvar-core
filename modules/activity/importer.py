import asyncio
import logging
from datetime import timedelta
import discord
from .reactions import scan_reactions

log = logging.getLogger("activity.import")


async def import_history(guild, db, settings, progress):
    """High-water mark per channel; live and historical delivery dedup by ID."""
    cutoff = discord.utils.utcnow()
    before = discord.Object(id=discord.utils.time_snowflake(cutoff, high=True))
    full = db.get_meta("full_history_pending") == "1"
    days = 0 if full else max(0, int(settings.get("history_days", 0)))
    initial = discord.utils.time_snowflake(cutoff - timedelta(days=days)) if days else 1
    channels = {c.id: c for c in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels]
                if hasattr(c, "history")}
    progress.update(running=True, scanned=0, imported=0, skipped=0, error="",
                    total=0, full=full, days=days, details=[], examined=0, reactions=0)

    def skipped(channel, detail):
        progress["skipped"] += 1
        label = f"{getattr(channel, 'name', 'сервер')} ({channel.id})" if channel else "сервер"
        entry = f"{label}: {detail}"
        progress["details"].append(entry)
        log.warning("History: %s", entry)

    try:
        if settings.get("include_threads", True):
            channels.update({t.id: t for t in guild.threads})
            # Refresh the active-thread list instead of relying exclusively on
            # the gateway cache. The endpoint only returns accessible threads.
            try:
                channels.update({t.id: t for t in await guild.active_threads()})
            except discord.HTTPException as exc:
                skipped(None, f"активные ветки: {exc}")
            for parent in [*guild.text_channels, *guild.forums]:
                perms = parent.permissions_for(guild.me)
                if not (perms.view_channel and perms.read_message_history):
                    skipped(parent, "архивные ветки недоступны")
                    continue
                try:
                    async for thread in parent.archived_threads(limit=None):
                        channels[thread.id] = thread
                except discord.HTTPException as exc:
                    skipped(parent, f"публичные архивные ветки: {exc}")
                if isinstance(parent, discord.TextChannel):
                    # Only use the broader private archive endpoint if the
                    # bot already has Manage Threads; never change permissions.
                    manage = perms.manage_threads
                    try:
                        async for thread in parent.archived_threads(
                                limit=None, private=True, joined=not manage):
                            channels[thread.id] = thread
                    except discord.HTTPException as exc:
                        skipped(parent, f"доступные приватные архивные ветки: {exc}")
        progress["total"] = len(channels)
        for channel in channels.values():
            try:
                perms = channel.permissions_for(guild.me)
            except discord.ClientException as exc:
                # A thread can outlive its cached parent (e.g. gateway changes).
                # Do not let one unresolved thread abort the rest of the scan.
                skipped(channel, f"невозможно проверить права: {exc}")
                continue
            if not (perms.view_channel and perms.read_message_history):
                skipped(channel, "нет доступа или права чтения истории")
                continue
            last = db.cursor(channel.id) or initial
            batch = []
            seen = 0
            try:
                async for msg in channel.history(limit=None, oldest_first=True,
                                                after=discord.Object(id=last), before=before):
                    last = msg.id
                    seen += 1
                    progress["examined"] += 1
                    if not msg.author.bot and not msg.webhook_id and not msg.is_system():
                        batch.append((msg.id, msg.author.id, int(msg.created_at.timestamp())))
                    await scan_reactions(msg, db, progress, skipped, channel)
                    if seen >= 200:
                        progress["imported"] += db.messages(batch, (channel.id,last))
                        batch,seen = [],0
                        await asyncio.sleep(0)
                # Record only scanned IDs. A deleted/empty channel does not
                # advance past messages that were never observed.
                progress["imported"] += db.messages(batch, (channel.id,last))
                progress["scanned"] += 1
            except discord.HTTPException as exc:
                # The yielded prefix was received successfully; retain it and
                # resume after it on the next pass.
                if seen:
                    progress["imported"] += db.messages(batch, (channel.id,last))
                skipped(channel, f"чтение прервано: {exc}")
        status = "partial" if progress["skipped"] else "complete"
        db.set_meta("last_import", int(cutoff.timestamp()))
        db.set_meta("last_import_status", status)
        if full and status == "complete":
            db.set_meta("full_history_pending", "0")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("History import failed")
        progress["error"] = str(exc)[:300]
        db.set_meta("last_import_status", "error")
    finally:
        progress["running"] = False
