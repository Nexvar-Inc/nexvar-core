from dataclasses import dataclass

@dataclass
class Active:
    session: int
    since: int
    flags: int
    channel: int
    started: int

class VoiceTracker:
    """Persist only confirmed spans; discard the uncheckpointed tail on disconnect."""
    def __init__(self, db, max_gap=120):
        self.db = db
        self.max_gap = max_gap
        self.active = {}

    def checkpoint(self, ts):
        self.db.spans((a.session, uid, a.since, ts, a.flags) for uid,a in self.active.items() if 0 < ts-a.since <= self.max_gap)
        for a in self.active.values():
            a.since = max(a.since, ts)

    def update(self, snapshot, ts):
        # Snapshot: user_id -> (channel_id, flags). Channel changes are not new sessions.
        self.checkpoint(ts)
        for uid in list(self.active):
            if uid not in snapshot or uid in self.db.excluded:
                self.active.pop(uid, None)
        for uid,(channel,flags) in snapshot.items():
            if uid in self.db.excluded:
                continue
            if uid in self.active:
                a = self.active[uid]
                a.channel, a.flags = channel, flags
            else:
                session = self.db.open_session(uid, ts)
                if session is not None:
                    self.active[uid] = Active(session, ts, flags, channel, ts)

    def disconnect(self):
        self.active.clear()
