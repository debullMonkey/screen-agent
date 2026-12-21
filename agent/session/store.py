"""세션 저장소(SQLite): sessions, turns, runs, events(덧붙이기 전용), artifacts, checkpoints.

events 테이블은 트리거로 UPDATE·DELETE를 막는다. 턴 원문도 고치지 않는다: 압축은 compacted 표시와
cleaned(정리된 표시용 문구)만 쓰고, 원문은 Artifact로 다시 읽을 수 있다.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.types import estimate_tokens
from .state import SessionState

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, created_at TEXT NOT NULL, state_json TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
  identifier_corrections INTEGER NOT NULL DEFAULT 0, compactions INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS turns(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
  run_id TEXT, created_at TEXT NOT NULL, compacted INTEGER NOT NULL DEFAULT 0, cleaned TEXT);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL, request TEXT NOT NULL, stop_reason TEXT NOT NULL,
  summary_json TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, run_id TEXT, ts TEXT NOT NULL, kind TEXT NOT NULL,
  payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TABLE IF NOT EXISTS artifacts(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, session_id TEXT, run_id TEXT, kind TEXT NOT NULL,
  content TEXT NOT NULL, tokens INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoints(session_id TEXT PRIMARY KEY, data TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="milliseconds")


@dataclass
class Turn:
    seq: int
    role: str  # user | assistant
    content: str
    run_id: str | None
    compacted: bool
    cleaned: str | None

    @property
    def text(self) -> str:
        return self.cleaned if self.cleaned is not None else self.content


class SessionStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).lastrowid or 0

    # ---------------- 세션 ----------------
    def create_session(self, state: SessionState | None = None, session_id: str | None = None) -> str:
        sid = session_id or f"s-{uuid.uuid4().hex[:10]}"
        self._x("INSERT INTO sessions(id, created_at, state_json) VALUES (?,?,?)", (sid, _now(), (state or SessionState()).to_json()))
        return sid

    def exists(self, session_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM sessions WHERE id=?", (session_id,)))

    def session(self, session_id: str) -> dict[str, Any]:
        rows = self._q("SELECT * FROM sessions WHERE id=?", (session_id,))
        if not rows:
            raise KeyError(session_id)
        row = dict(rows[0])
        row["state"] = SessionState.from_json(row.pop("state_json"))
        return row

    def save_state(self, session_id: str, state: SessionState, summary: str | None = None) -> None:
        if summary is None:
            self._x("UPDATE sessions SET state_json=? WHERE id=?", (state.to_json(), session_id))
        else:
            self._x("UPDATE sessions SET state_json=?, summary=? WHERE id=?", (state.to_json(), summary, session_id))

    def bump(self, session_id: str, *, corrections: int = 0, compactions: int = 0) -> None:
        self._x("UPDATE sessions SET identifier_corrections=identifier_corrections+?, compactions=compactions+? WHERE id=?",
                (corrections, compactions, session_id))

    # ---------------- 턴 ----------------
    def add_turn(self, session_id: str, role: str, content: str, run_id: str | None = None) -> int:
        return self._x("INSERT INTO turns(session_id, role, content, run_id, created_at) VALUES (?,?,?,?,?)",
                       (session_id, role, content, run_id, _now()))

    def turns(self, session_id: str, include_compacted: bool = False) -> list[Turn]:
        sql = "SELECT * FROM turns WHERE session_id=?" + ("" if include_compacted else " AND compacted=0") + " ORDER BY seq"
        return [Turn(r["seq"], r["role"], r["content"], r["run_id"], bool(r["compacted"]), r["cleaned"])
                for r in self._q(sql, (session_id,))]

    def mark_compacted(self, session_id: str, seqs: list[int]) -> None:
        with self._lock:
            self._db.executemany("UPDATE turns SET compacted=1 WHERE session_id=? AND seq=?", [(session_id, s) for s in seqs])

    def set_cleaned(self, seq: int, cleaned: str) -> None:
        self._x("UPDATE turns SET cleaned=? WHERE seq=?", (cleaned, seq))

    # ---------------- Run ----------------
    def save_run(self, session_id: str, run_id: str, request: str, stop_reason: str, summary: dict[str, Any],
                 result: dict[str, Any]) -> None:
        self._x("INSERT OR REPLACE INTO runs(id, session_id, request, stop_reason, summary_json, result_json, created_at) "
                "VALUES (?,?,?,?,?,?,?)", (run_id, session_id, request, stop_reason,
                                          json.dumps(summary, ensure_ascii=False), json.dumps(result, ensure_ascii=False, default=str), _now()))

    def runs(self, session_id: str) -> list[dict[str, Any]]:
        return [{**dict(r), "summary": json.loads(r["summary_json"]), "result": json.loads(r["result_json"])}
                for r in self._q("SELECT * FROM runs WHERE session_id=? ORDER BY created_at", (session_id,))]

    # ---------------- 이벤트 (덧붙이기 전용) ----------------
    def append_event(self, session_id: str, run_id: str | None, kind: str, payload: dict[str, Any]) -> int:
        return self._x("INSERT INTO events(session_id, run_id, ts, kind, payload) VALUES (?,?,?,?,?)",
                       (session_id, run_id, _now(), kind, json.dumps(payload, ensure_ascii=False, default=str)))

    def events(self, session_id: str, run_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM events WHERE session_id=?", (session_id,)
        if run_id:
            sql, args = sql + " AND run_id=?", (session_id, run_id)
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in self._q(sql + " ORDER BY seq", args)]

    # ---------------- Artifact ----------------
    def put_artifact(self, session_id: str | None, kind: str, content: str, run_id: str | None = None) -> str:
        with self._lock:
            seq = self._db.execute("INSERT INTO artifacts(session_id, run_id, kind, content, tokens, created_at) VALUES (?,?,?,?,?,?)",
                                   (session_id, run_id, kind, content, estimate_tokens(content), _now())).lastrowid
            artifact_id = f"a{seq}"
            self._db.execute("UPDATE artifacts SET id=? WHERE seq=?", (artifact_id, seq))
        return artifact_id

    def get_artifact(self, artifact_id: str, session_id: str | None = None) -> str | None:
        sql, args = "SELECT content FROM artifacts WHERE id=?", (artifact_id,)
        if session_id is not None:
            sql, args = sql + " AND session_id=?", (artifact_id, session_id)
        rows = self._q(sql, args)
        return rows[0]["content"] if rows else None

    # ---------------- 체크포인트 ----------------
    def save_checkpoint(self, session_id: str, data: dict[str, Any]) -> None:
        self._x("INSERT OR REPLACE INTO checkpoints(session_id, data, created_at) VALUES (?,?,?)",
                (session_id, json.dumps(data, ensure_ascii=False, default=str), _now()))

    def load_checkpoint(self, session_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT data FROM checkpoints WHERE session_id=?", (session_id,))
        return json.loads(rows[0]["data"]) if rows else None

    def clear_checkpoint(self, session_id: str) -> None:
        self._x("DELETE FROM checkpoints WHERE session_id=?", (session_id,))


class SessionArtifacts:
    """AgentLoop용 ArtifactStore 어댑터(세션 범위)."""

    def __init__(self, store: SessionStore, session_id: str) -> None:
        self.store, self.session_id = store, session_id

    def put(self, kind: str, content: str, run_id: str | None = None) -> str:
        return self.store.put_artifact(self.session_id, kind, content, run_id)

    def get(self, artifact_id: str) -> str | None:
        return self.store.get_artifact(artifact_id, self.session_id)
