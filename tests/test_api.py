"""세션 API: SSE 이벤트 순서, 승인 재개, 지표·트레이스 (모델 대역 ScriptedLLM, 오프라인)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from agent.api.server import create_app
from agent.obs.trace import JsonlTracer, Metrics
from agent.session.service import SessionService
from agent.session.store import SessionStore
from evals.long_chat.suite import Script, chat_toolset, reply


def _events(response) -> list[tuple[str, dict]]:
    out, kind = [], None
    for line in response.iter_lines():
        if line.startswith("event:"):
            kind = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and kind:
            out.append((kind, json.loads(line.split(":", 1)[1].strip())))
    return out


def test_sse_stream_and_approval_resume(tmp_path):
    script, counter = Script(), {}
    service = SessionService(SessionStore(tmp_path / "api.db"), llm_factory=script, toolset_factory=chat_toolset(counter))
    metrics, tracer = Metrics(), JsonlTracer(tmp_path / "trace.jsonl", tags=["test"])
    client = TestClient(create_app(service, metrics=metrics, tracer=tracer))
    sid = client.post("/v1/sessions", json={"goal": "테스트"}).json()["id"]

    script.push(("tool", "lookup_doc", {"topic": "환불"}), reply("월간 결제는 7일 이내 전액 환불됩니다."))
    with client.stream("POST", f"/v1/sessions/{sid}/messages", json={"content": "환불 규정 알려줘"}) as response:
        events = _events(response)
    kinds = [k for k, _ in events]
    assert kinds[0] == "run_started" and kinds[-2:] == ["message", "run_finished"]
    assert "step" in kinds
    assert events[-2][1]["text"].startswith("월간 결제는 7일 이내")

    script.push(("tool", "delete_all", {}))
    with client.stream("POST", f"/v1/sessions/{sid}/messages", json={"content": "장바구니 비워줘"}) as response:
        paused = _events(response)
    assert "need_human" in [k for k, _ in paused] and paused[-1][1]["outcome"] == "need_human"
    assert client.get(f"/v1/sessions/{sid}").json()["pending_human"]["category"] == "delete"

    script.push(reply("비웠습니다."))
    with client.stream("POST", f"/v1/sessions/{sid}/messages", json={"content": "응 비워", "approve": True}) as response:
        resumed = _events(response)
    assert resumed[0][0] == "run_resumed" and resumed[-1][1]["outcome"] == "success"
    assert counter == {"delete_all": 1}
    assert client.get(f"/v1/sessions/{sid}").json()["pending_human"] is None

    text = client.get("/metrics").text
    assert 'screen_agent_run_total{stop_reason="success"} 2' in text  # 환불 질문 + 승인 후 재개
    assert 'screen_agent_run_total{stop_reason="need_human"} 1' in text
    assert 'screen_agent_need_human_total{category="delete"} 1' in text
    records = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["type"] for r in records} >= {"trace", "span", "trace_end"}
    assert any("stop:success" in r.get("tags", []) for r in records if r["type"] == "trace_end")
    events_log = client.get(f"/v1/sessions/{sid}/events").json()
    assert [e["seq"] for e in events_log] == sorted(e["seq"] for e in events_log)
    service.close()


def test_unknown_session_is_404(tmp_path):
    service = SessionService(SessionStore(tmp_path / "api.db"), llm_factory=Script(), toolset_factory=chat_toolset({}))
    client = TestClient(create_app(service))
    assert client.get("/v1/sessions/nope").status_code == 404
    assert client.post("/v1/sessions/nope/messages", json={"content": "x"}).status_code == 404
    service.close()
