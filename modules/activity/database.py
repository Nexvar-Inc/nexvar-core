"""Only metadata: no message text, audio, attachments or presence history."""
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timezone

DAY = 86400
ALONE, AFK, MUTED, DEAF, STREAM, VIDEO = 1, 2, 4, 8, 16, 32

def now():
    return int(time.time())

def created_at(user_id):
    return int(((int(user_id) >> 22) + 1420070400000) / 1000)

class Database:
    def __init__(self, path, guild_id):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS members(
            user_id INTEGER PRIMARY KEY, created INTEGER NOT NULL,
            joined INTEGER, left_at INTEGER, present INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS membership(
            user_id INTEGER, event TEXT, ts INTEGER,
            PRIMARY KEY(user_id,event,ts));
        CREATE TABLE IF NOT EXISTS messages(
            message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, ts INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS messages_user_ts ON messages(user_id, ts);
        CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
        CREATE TABLE IF NOT EXISTS reactions(
            message_id INTEGER NOT NULL, emoji TEXT NOT NULL, kind INTEGER NOT NULL,
            user_id INTEGER NOT NULL, ts INTEGER,
            PRIMARY KEY(message_id,emoji,kind,user_id));
        CREATE INDEX IF NOT EXISTS reactions_user_ts ON reactions(user_id,ts);
        CREATE TABLE IF NOT EXISTS voice_sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            started INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS voice_spans(
            session_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            started INTEGER NOT NULL, ended INTEGER NOT NULL, flags INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS voice_user_ts ON voice_spans(user_id, started, ended);
        CREATE INDEX IF NOT EXISTS voice_end ON voice_spans(ended);
        CREATE TABLE IF NOT EXISTS cursors(channel_id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS public_reports(
            user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY(user_id,channel_id,kind));
        CREATE TABLE IF NOT EXISTS excluded(user_id INTEGER PRIMARY KEY);
        """)
        old = self.get_meta("guild_id")
        if old is not None and old != str(guild_id):
            self.conn.close()
            raise ValueError("Activity DB принадлежит другому Discord-серверу.")
        self.set_meta("guild_id", guild_id)
        if self.get_meta("tracking_started") is None:
            self.set_meta("tracking_started", now())
        self.excluded = {r[0] for r in self.conn.execute("SELECT user_id FROM excluded")}
        self.conn.commit()

    def get_meta(self, key):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))
        self.conn.commit()

    def member(self, uid, joined=None):
        if uid in self.excluded:
            return
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO members(user_id,created) VALUES (?,?)",
                              (uid, created_at(uid)))
            if joined is not None:
                self.conn.execute("UPDATE members SET joined=?,present=1,left_at=NULL WHERE user_id=?", (joined, uid))
                self.conn.execute("INSERT OR IGNORE INTO membership VALUES (?,'join',?)", (uid, joined))

    def leave(self, uid, ts, observed=True):
        if uid in self.excluded:
            return
        with self.conn:
            self.conn.execute("UPDATE members SET present=0,left_at=? WHERE user_id=?", (ts, uid))
            self.conn.execute("INSERT OR IGNORE INTO membership VALUES (?,?,?)",
                              (uid, "leave" if observed else "absent_observed", ts))

    def reconcile(self, members, ts):
        current = set()
        for uid, joined in members:
            current.add(uid)
            self.member(uid, joined)
            if joined is None and uid not in self.excluded:
                with self.conn:
                    self.conn.execute("UPDATE members SET present=1,left_at=NULL WHERE user_id=?", (uid,))
        for row in self.conn.execute("SELECT user_id FROM members WHERE present=1").fetchall():
            if row[0] not in current:
                self.leave(row[0], ts, observed=False)

    def cursor(self, channel_id):
        row = self.conn.execute("SELECT last_id FROM cursors WHERE channel_id=?", (channel_id,)).fetchone()
        return row[0] if row else None

    def begin_full_history_scan(self):
        # Reset only the history checkpoints, never the existing observations.
        # The marker survives a restart and forces an unlimited lookback until
        # all accessible channels have been processed without reported errors.
        with self.conn:
            self.conn.execute("DELETE FROM cursors")
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('full_history_pending','1')")

    def history_summary(self):
        return tuple(self.conn.execute("SELECT COUNT(*), MIN(ts) FROM messages").fetchone())

    def messages(self, rows, cursor=None):
        valid = [(mid, uid, ts) for mid, uid, ts in rows if uid not in self.excluded]
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO members(user_id,created) VALUES (?,?)",
                                  ((uid, created_at(uid)) for uid in {r[1] for r in valid}))
            before = self.conn.total_changes
            self.conn.executemany("INSERT OR IGNORE INTO messages VALUES (?,?,?)", valid)
            added = self.conn.total_changes - before
            if cursor:
                self.conn.execute("INSERT INTO cursors VALUES (?,?) ON CONFLICT(channel_id) DO UPDATE SET last_id=max(last_id,excluded.last_id)", cursor)
        return added

    def add_reactions(self, mid, emoji, kind, users, ts=None):
        users = set(users) - self.excluded
        if not users:
            return 0
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO members(user_id,created) VALUES (?,?)",
                                  ((uid, created_at(uid)) for uid in users))
            before = self.conn.total_changes
            self.conn.executemany("INSERT OR IGNORE INTO reactions VALUES (?,?,?,?,?)",
                                  ((mid, emoji, kind, uid, ts) for uid in users))
            added = self.conn.total_changes - before
            # A live event can race a historical fetch for the same key.
            if ts is not None:
                self.conn.executemany("""UPDATE reactions SET ts=? WHERE message_id=?
                    AND emoji=? AND kind=? AND user_id=? AND ts IS NULL""",
                    ((ts, mid, emoji, kind, uid) for uid in users))
        return added

    def open_session(self, uid, ts):
        if uid in self.excluded:
            return None
        self.member(uid)
        with self.conn:
            return self.conn.execute("INSERT INTO voice_sessions(user_id,started) VALUES (?,?)", (uid, ts)).lastrowid

    def spans(self, rows):
        with self.conn:
            self.conn.executemany("INSERT INTO voice_spans VALUES (?,?,?,?,?)",
                                  (r for r in rows if r[1] not in self.excluded and r[3] > r[2]))

    def sharing(self, uid, channel):
        return {r[0] for r in self.conn.execute(
            "SELECT kind FROM public_reports WHERE user_id=? AND channel_id=?", (uid,channel))}

    def set_sharing(self, uid, channel, kind, enabled):
        if uid in self.excluded:
            return
        with self.conn:
            sql = ("INSERT OR IGNORE INTO public_reports VALUES (?,?,?)" if enabled else
                   "DELETE FROM public_reports WHERE user_id=? AND channel_id=? AND kind=?")
            self.conn.execute(sql, (uid,channel,kind))

    def forget(self, uid):
        with self.conn:
            for table in ("public_reports","members","membership","messages","reactions","voice_sessions","voice_spans"):
                self.conn.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))
            self.conn.execute("INSERT OR IGNORE INTO excluded VALUES (?)", (uid,))
        self.excluded.add(uid)

    def stats(self, since, until, uid=None, current_only=True):
        filt = "WHERE present=1" if current_only else "WHERE 1=1"
        args = []
        if uid is not None:
            filt += " AND user_id=?"
            args.append(uid)
        members = {r["user_id"]: dict(r) for r in self.conn.execute("SELECT * FROM members "+filt, args)}
        for row in members.values():
            row.update(messages=0, reactions=0, undated_reactions=0, voice=0, sessions=0, alone=0, afk=0, muted=0,
                       deaf=0, stream=0, video=0, last=None)
        user_where = " WHERE user_id=?" if uid is not None else ""
        user_args = (uid,) if uid is not None else ()
        for r in self.conn.execute("""
            SELECT user_id, SUM(CASE WHEN ts>=? AND ts<? THEN 1 ELSE 0 END) AS n,
            MAX(ts) AS last FROM messages """ + user_where + " GROUP BY user_id",
            (since, until, *user_args)):
            if r["user_id"] in members:
                members[r["user_id"]].update(messages=r["n"], last=r["last"])
        for r in self.conn.execute("""
            SELECT user_id, SUM(CASE WHEN (ts>=? AND ts<?) OR (ts IS NULL AND ?=0)
                THEN 1 ELSE 0 END) AS n, SUM(ts IS NULL) AS undated, MAX(ts) AS last
            FROM reactions """ + user_where + " GROUP BY user_id", (since,until,since,*user_args)):
            row = members.get(r["user_id"])
            if row is not None:
                row.update(reactions=r["n"], undated_reactions=r["undated"])
                if r["last"] is not None:
                    row["last"] = max(row["last"] or 0, r["last"])
        for r in self.conn.execute("SELECT user_id, MAX(ended) AS last FROM voice_spans" + user_where + " GROUP BY user_id", user_args):
            if r["user_id"] in members:
                row = members[r["user_id"]]
                row["last"] = max(row["last"] or 0, r["last"])
        sql = """WITH clipped AS (
            SELECT user_id,session_id,flags,min(ended,?)-max(started,?) AS sec
            FROM voice_spans WHERE ended>? AND started<?""" + (" AND user_id=?" if uid is not None else "") + """)
            SELECT user_id,sum(sec) AS voice,count(DISTINCT session_id) AS sessions,
        """
        metrics = {"alone":ALONE,"afk":AFK,"muted":MUTED,"deaf":DEAF,"stream":STREAM,"video":VIDEO}
        sql += ",".join(f"sum(CASE WHEN flags & {flag} THEN sec ELSE 0 END) AS {key}" for key,flag in metrics.items())
        sql += " FROM clipped WHERE sec>0 GROUP BY user_id"
        for r in self.conn.execute(sql, (until,since,since,until,*user_args)):
            if r["user_id"] in members:
                members[r["user_id"]].update({k:r[k] for k in ("voice","sessions",*metrics)})
        return list(members.values())

    def active_days(self, uid, since, until):
        dates = {r[0] for r in self.conn.execute("SELECT DISTINCT ts/86400 FROM messages WHERE user_id=? AND ts>=? AND ts<?", (uid,since,until))}
        dates.update(r[0] for r in self.conn.execute(
            "SELECT DISTINCT ts/86400 FROM reactions WHERE user_id=? AND ts>=? AND ts<?",
            (uid, since, until)))
        for start,end in self.conn.execute("SELECT max(started,?),min(ended,?) FROM voice_spans WHERE user_id=? AND ended>? AND started<?", (since,until,uid,since,until)):
            if end > start:
                dates.update(range(start//DAY,(end-1)//DAY+1))
        return len(dates)

    def membership_counts(self, since, until):
        rows = self.conn.execute("SELECT event,count(*) FROM membership WHERE ts>=? AND ts<? GROUP BY event", (since,until))
        return dict(rows)

    def close(self):
        self.conn.close()
