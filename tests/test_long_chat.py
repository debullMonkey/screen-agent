"""긴 대화 5건(오프라인)과 세션 저장소 규칙."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from agent.session.compressor import identifiers, verify_identifiers
from agent.session.state import SessionState, StateUpdate
from agent.session.store import SessionStore
from evals.long_chat.suite import LONG_CHAT, Harness, reply, run_long_chat


@pytest.mark.parametrize("name", list(LONG_CHAT))
def test_long_chat_case(name, tmp_path):
    outcome = run_long_chat(name, tmp_path)
    assert outcome.passed, {k: v for k, v in outcome.checks.items() if not v} | {"details": outcome.details}


def test_events_table_is_append_only(tmp_path):
    store = SessionStore(tmp_path / "s.db")
    sid = store.create_session()
    store.append_event(sid, None, "x", {"a": 1})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._x("UPDATE events SET kind='y'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._x("DELETE FROM events")
    store.close()


def test_state_json_is_sorted_and_constraints_are_never_removed():
    state = SessionState(goal="g", constraints=["결제 금지"], decisions={"b": "2", "a": "1"})
    assert state.to_json().index('"constraints"') < state.to_json().index('"decisions"') < state.to_json().index('"goal"')
    assert state.to_json().index('"a":"1"') < state.to_json().index('"b":"2"')
    state.apply(StateUpdate(add_constraints=[], decisions={"a": "3"}))
    assert state.constraints == ["결제 금지"] and state.decisions["a"] == "3"


def test_identifier_check_restores_missing_ids_verbatim():
    source = "사용자: 주문 ORD-2026-1207, 금액 1,250,000원, 주소 https://ex.com/a?b=1 , 메일 kim@example.com"
    fixed, missing = verify_identifiers(source, "주문 하나와 금액이 있었다.", SessionState())
    assert set(missing) == {"ORD-2026-1207", "1,250,000", "https://ex.com/a?b=1", "kim@example.com"}
    assert all(m in fixed for m in missing)
    assert identifiers("artifact:a12 참고") == ["artifact:a12"]


def test_session_lock_serializes_requests_in_order(tmp_path):
    h = Harness(tmp_path)
    sid = h.service.create_session()
    for i in range(5):
        h.script.push(reply(f"답 {i}"))
    futures = []
    barrier = threading.Barrier(5)

    def send(i: int) -> None:
        barrier.wait()
        futures.append((i, h.service.submit(sid, f"질문 {i}")))

    threads = [threading.Thread(target=send, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results = [f.result() for _, f in futures]
    turns = h.service.store.turns(sid, include_compacted=True)
    assert len(results) == 5 and len(turns) == 10
    assert [t.role for t in turns] == ["user", "assistant"] * 5  # 요청이 겹치지 않고 하나씩 처리됨
    h.close()
