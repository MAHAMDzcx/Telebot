"""تخزين دائم بـ SQLite: المستخدمون، الإعدادات، الرصيد اليومي، VIP، الإحصائيات."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None


def make_tz(name: str):
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone(timedelta(hours=3))     # توقيت السعودية كاحتياط


class Store:
    def __init__(self, path: Path, tz_name: str = "Asia/Riyadh") -> None:
        self.tz = make_tz(tz_name)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,
                username TEXT, first_name TEXT,
                joined INTEGER, last_seen INTEGER,
                vip_until INTEGER DEFAULT 0,
                banned INTEGER DEFAULT 0,
                onboarded INTEGER DEFAULT 0,
                settings TEXT
            );
            CREATE TABLE IF NOT EXISTS usage(
                user_id INTEGER, day TEXT, files INTEGER DEFAULT 0,
                PRIMARY KEY(user_id, day)
            );
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, user_id INTEGER, file_name TEXT,
                pages INTEGER, parts INTEGER, mode TEXT, status TEXT,
                created INTEGER, seconds REAL
            );
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            """)
            self.db.commit()

    # ------------------------------------------------------------- مساعدات
    def _run(self, sql: str, args: tuple = ()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _one(self, sql: str, args: tuple = ()):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def today(self) -> str:
        return datetime.now(self.tz).date().isoformat()

    # ------------------------------------------------------------ المستخدمون
    def touch_user(self, uid: int, username: str | None, first_name: str | None) -> bool:
        """يسجّل المستخدم ويحدّث آخر ظهور. يرجع True إذا كان جديداً."""
        now = int(time.time())
        row = self._one("SELECT id FROM users WHERE id=?", (uid,))
        if row is None:
            self._run("INSERT INTO users(id, username, first_name, joined, last_seen) "
                      "VALUES(?,?,?,?,?)", (uid, username, first_name, now, now))
            return True
        self._run("UPDATE users SET username=?, first_name=?, last_seen=? WHERE id=?",
                  (username, first_name, now, uid))
        return False

    def is_banned(self, uid: int) -> bool:
        row = self._one("SELECT banned FROM users WHERE id=?", (uid,))
        return bool(row and row["banned"])

    def set_banned(self, uid: int, banned: bool) -> None:
        if self._one("SELECT id FROM users WHERE id=?", (uid,)) is None:
            now = int(time.time())
            self._run("INSERT INTO users(id, joined, last_seen) VALUES(?,?,?)", (uid, now, now))
        self._run("UPDATE users SET banned=? WHERE id=?", (1 if banned else 0, uid))

    def is_onboarded(self, uid: int) -> bool:
        row = self._one("SELECT onboarded FROM users WHERE id=?", (uid,))
        return bool(row and row["onboarded"])

    def set_onboarded(self, uid: int) -> None:
        self._run("UPDATE users SET onboarded=1 WHERE id=?", (uid,))

    def user_ids(self) -> list[int]:
        return [r["id"] for r in self._all("SELECT id FROM users WHERE banned=0")]

    # --------------------------------------------------------------- الإعدادات
    def get_settings(self, uid: int) -> dict | None:
        row = self._one("SELECT settings FROM users WHERE id=?", (uid,))
        if row and row["settings"]:
            try:
                return json.loads(row["settings"])
            except ValueError:
                return None
        return None

    def save_settings(self, uid: int, settings: dict) -> None:
        self._run("UPDATE users SET settings=? WHERE id=?",
                  (json.dumps(settings, ensure_ascii=False), uid))

    def clear_settings(self, uid: int) -> None:
        self._run("UPDATE users SET settings=NULL WHERE id=?", (uid,))

    # --------------------------------------------------------------------- VIP
    def vip_until(self, uid: int) -> int:
        row = self._one("SELECT vip_until FROM users WHERE id=?", (uid,))
        return int(row["vip_until"]) if row and row["vip_until"] else 0

    def is_vip(self, uid: int) -> bool:
        return self.vip_until(uid) > time.time()

    def add_vip(self, uid: int, days: int) -> int:
        base = max(self.vip_until(uid), int(time.time()))
        until = base + days * 86400
        if self._one("SELECT id FROM users WHERE id=?", (uid,)) is None:
            now = int(time.time())
            self._run("INSERT INTO users(id, joined, last_seen) VALUES(?,?,?)", (uid, now, now))
        self._run("UPDATE users SET vip_until=? WHERE id=?", (until, uid))
        return until

    def del_vip(self, uid: int) -> None:
        self._run("UPDATE users SET vip_until=0 WHERE id=?", (uid,))

    # ------------------------------------------------------------ الرصيد اليومي
    def used_today(self, uid: int) -> int:
        row = self._one("SELECT files FROM usage WHERE user_id=? AND day=?", (uid, self.today()))
        return int(row["files"]) if row else 0

    def consume(self, uid: int, n: int = 1) -> None:
        if n <= 0:
            return
        self._run("INSERT INTO usage(user_id, day, files) VALUES(?,?,?) "
                  "ON CONFLICT(user_id, day) DO UPDATE SET files = files + ?",
                  (uid, self.today(), n, n))

    def refund(self, uid: int, n: int = 1) -> None:
        if n <= 0:
            return
        self._run("UPDATE usage SET files = MAX(0, files - ?) WHERE user_id=? AND day=?",
                  (n, uid, self.today()))

    # ---------------------------------------------------------------- الوظائف
    def log_job(self, job_id: str, uid: int, file_name: str, pages: int, parts: int,
                mode: str, status: str, seconds: float) -> None:
        self._run("INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,?,?,?,?,?)",
                  (job_id, uid, file_name[:200], pages, parts, mode, status,
                   int(time.time()), seconds))

    def get_avg_sec_per_page(self, default: float = 5.0) -> float:
        row = self._one("SELECT value FROM meta WHERE key='avg_spp'")
        try:
            return float(row["value"]) if row else default
        except (TypeError, ValueError):
            return default

    def update_avg_sec_per_page(self, seconds: float, pages: int) -> None:
        if pages <= 0 or seconds <= 0:
            return
        spp = seconds / pages
        old = self.get_avg_sec_per_page(spp)
        new = 0.7 * old + 0.3 * spp
        self._run("INSERT OR REPLACE INTO meta VALUES('avg_spp', ?)", (f"{new:.3f}",))

    def stats(self) -> dict:
        day_start = int(datetime.now(self.tz).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp())
        now = int(time.time())
        one = lambda sql, a=(): self._one(sql, a)[0] or 0
        return {
            "users": one("SELECT COUNT(*) FROM users"),
            "new_today": one("SELECT COUNT(*) FROM users WHERE joined>=?", (day_start,)),
            "active_today": one("SELECT COUNT(*) FROM users WHERE last_seen>=?", (day_start,)),
            "vip": one("SELECT COUNT(*) FROM users WHERE vip_until>?", (now,)),
            "jobs_total": one("SELECT COUNT(*) FROM jobs WHERE status='done'"),
            "jobs_today": one("SELECT COUNT(*) FROM jobs WHERE status='done' AND created>=?", (day_start,)),
            "pages_total": one("SELECT SUM(pages) FROM jobs WHERE status='done'"),
            "failed_today": one("SELECT COUNT(*) FROM jobs WHERE status='failed' AND created>=?", (day_start,)),
        }
