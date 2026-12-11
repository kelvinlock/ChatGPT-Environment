"""個人慣用語檔案（SQLite）。

- 記錄每位使用者每個詞「被偵測幾次、被接受幾次、被拒絕幾次」。
- 接受率高的詞，語意分數往上調；常被拒絕的詞往下調 → 個人化。
- 使用者也可以自行加入專屬口頭禪（例如「對不對」「OK」）。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .config import DB_PATH, FILLER_LEXICON

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS term_stats (
    user TEXT, term TEXT, seen INTEGER DEFAULT 0, accepted INTEGER DEFAULT 0, rejected INTEGER DEFAULT 0,
    custom INTEGER DEFAULT 0, kind TEXT DEFAULT 'lexical',
    PRIMARY KEY (user, term)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, user TEXT, filename TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP,
    p_index REAL, l_index REAL, filler_count INTEGER, duration REAL
);
"""


class ProfileStore:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._conn() as c:
            c.executescript(SCHEMA)
            # 舊資料庫升級：加入 V1 評分欄位（既有紀錄這三欄維持 NULL，表示舊版 V0、沒有場景）
            have = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
            for col, typ in (("q_score", "REAL"), ("usecase", "TEXT"), ("scoring_version", "TEXT")):
                if col not in have:
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")

    def _conn(self):
        return sqlite3.connect(self.path)

    def ensure_user(self, user: str) -> None:
        with _lock, self._conn() as c:
            c.execute("INSERT OR IGNORE INTO users(name) VALUES (?)", (user,))

    def users(self) -> list[str]:
        with self._conn() as c:
            return [r[0] for r in c.execute("SELECT name FROM users ORDER BY name")]

    def add_custom_term(self, user: str, term: str, kind: str = "lexical") -> None:
        term = term.strip()
        if not term:
            return
        self.ensure_user(user)
        with _lock, self._conn() as c:
            c.execute("""INSERT INTO term_stats(user, term, custom, kind) VALUES (?, ?, 1, ?)
                         ON CONFLICT(user, term) DO UPDATE SET custom=1, kind=excluded.kind""", (user, term, kind))

    def remove_custom_term(self, user: str, term: str) -> None:
        with _lock, self._conn() as c:
            c.execute("UPDATE term_stats SET custom=0 WHERE user=? AND term=?", (user, term))

    def record_seen(self, user: str, terms: list[str]) -> None:
        self.ensure_user(user)
        with _lock, self._conn() as c:
            for t in terms:
                c.execute("""INSERT INTO term_stats(user, term, seen) VALUES (?, ?, 1)
                             ON CONFLICT(user, term) DO UPDATE SET seen = seen + 1""", (user, t))

    def record_decisions(self, user: str, decisions: list[tuple[str, bool]]) -> None:
        self.ensure_user(user)
        with _lock, self._conn() as c:
            for term, accepted in decisions:
                col = "accepted" if accepted else "rejected"
                c.execute(f"""INSERT INTO term_stats(user, term, {col}) VALUES (?, ?, 1)
                              ON CONFLICT(user, term) DO UPDATE SET {col} = {col} + 1""", (user, term))

    def record_job(self, job_id: str, user: str, filename: str, p: float, l: float, n: int, dur: float,
                   q: float | None = None, usecase: str | None = None, scoring_version: str | None = None) -> None:
        """p、l 是舊版（V0）的 P、L；q、usecase、scoring_version 是 V1 的綜合分數（無法評分時 q 為 None）。"""
        created = datetime.now().strftime("%Y-%m-%d %H:%M")   # 本地時間（SQLite 預設是 UTC）
        with _lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO jobs(id, user, filename, created, p_index, l_index, filler_count, duration, "
                      "q_score, usecase, scoring_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (job_id, user, filename, created, p, l, n, dur, q, usecase, scoring_version))

    def has_job(self, job_id: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is not None

    def delete_job(self, job_id: str) -> None:
        """只刪這筆任務的歷次分數；個人慣用語統計（term_stats）屬共用資料，保留。"""
        with _lock, self._conn() as c:
            c.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def stats(self, user: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT term, seen, accepted, rejected, custom, kind FROM term_stats WHERE user=? "
                             "ORDER BY seen DESC, term", (user,)).fetchall()
        return [{"term": r[0], "seen": r[1], "accepted": r[2], "rejected": r[3], "custom": bool(r[4]),
                 "kind": r[5], "accept_rate": acceptance(r[2], r[3])} for r in rows]

    def history(self, user: str) -> list[dict]:
        keys = ["id", "filename", "created", "p_index", "l_index", "filler_count", "duration",
                "q_score", "usecase", "scoring_version"]
        with self._conn() as c:
            rows = c.execute(f"SELECT {', '.join(keys)} FROM jobs WHERE user=? ORDER BY created", (user,)).fetchall()
        return [dict(zip(keys, r)) for r in rows]

    def score_stats(self, usecase: str, user: str | None = None, version: str = "V1") -> dict:
        """同一場景、同一版評分的實際分數統計（平均、中位數、標準差）。

        只讀 jobs 表裡真實分析過的任務；沒有資料時 n = 0、各統計量為 None，絕不生成虛構的數字。
        注意：資料庫也包含測試用的任務，正式實驗請用 user 篩選或先清理測試資料。"""
        from .scoring import summarize_scores

        sql = "SELECT q_score FROM jobs WHERE usecase=? AND scoring_version=? AND q_score IS NOT NULL"
        args: list = [usecase, version]
        if user is not None:
            sql += " AND user=?"
            args.append(user)
        with self._conn() as c:
            vals = [r[0] for r in c.execute(sql, args)]
        return {"usecase": usecase, "version": version, "user": user} | summarize_scores(vals)

    def lexicon_for(self, user: str, min_count: int = 3) -> tuple[dict[str, dict], dict[str, float], set[str]]:
        """回傳 (此使用者的詞庫, 各詞個人接受率, 個人專屬詞集合)。"""
        lex = {k: dict(v) for k, v in FILLER_LEXICON.items()}
        rates: dict[str, float] = {}
        personal: set[str] = set()
        for s in self.stats(user):
            decided = s["accepted"] + s["rejected"]
            if decided >= min_count or s["custom"]:
                rates[s["term"]] = s["accept_rate"]
            if s["custom"] and s["term"] not in lex:
                lex[s["term"]] = {"kind": s["kind"], "base": 0.70, "delay": None}
                personal.add(s["term"])
            elif s["custom"]:
                personal.add(s["term"])
            # 常被接受的詞也算個人慣用語
            if decided >= min_count and s["accept_rate"] >= 0.7:
                personal.add(s["term"])
        return lex, rates, personal


def acceptance(accepted: int, rejected: int) -> float:
    """拉普拉斯平滑的接受率。"""
    return (accepted + 1) / (accepted + rejected + 2)
