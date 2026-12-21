"""세션 API (FastAPI). API 모드(Anthropic API 키) 전용 경로이며, Claude Code 모드는 MCP 서버를 쓴다.

POST /v1/sessions                     세션 만들기 {goal?}
POST /v1/sessions/{id}/messages       메시지 보내기 {content, approve?} → SSE: run_started, step, verifying, message, run_finished
GET  /v1/sessions/{id}                상태·요약·대기 중인 승인
GET  /v1/sessions/{id}/events         이벤트 로그(덧붙이기 전용)
GET  /metrics                         Prometheus 텍스트 지표

실행: python -m agent.api.server --port 8800   (ANTHROPIC_API_KEY 또는 `ant auth login` 필요, 화면 작업 모드)
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from ..obs.trace import JsonlTracer, Metrics
from ..session.service import SessionService

SSE_KINDS = {"run_started", "run_resumed", "step", "need_human", "verifying", "verified", "parse_error", "nudge",
             "message", "run_finished"}


class CreateSession(BaseModel):
    goal: str = ""


class SendMessage(BaseModel):
    content: str
    approve: bool = False


def create_app(service: SessionService, *, metrics: Metrics | None = None, tracer: JsonlTracer | None = None) -> FastAPI:
    app = FastAPI(title="screen-agent", version="0.1.0")
    metrics = metrics or Metrics()

    def _require(session_id: str) -> None:
        if not service.store.exists(session_id):
            raise HTTPException(404, f"세션 없음: {session_id}")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/sessions")
    def create_session(body: CreateSession) -> dict[str, str]:
        return {"id": service.create_session(body.goal)}

    @app.get("/v1/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, Any]:
        _require(session_id)
        row = service.store.session(session_id)
        checkpoint = service.store.load_checkpoint(session_id)
        human = (checkpoint or {}).get("checkpoint", {}).get("human")
        return {"id": session_id, "state": row["state"].model_dump(), "summary": row["summary"],
                "turns": len(service.store.turns(session_id, include_compacted=True)),
                "compactions": row["compactions"], "identifier_corrections": row["identifier_corrections"],
                "pending_human": human}

    @app.get("/v1/sessions/{session_id}/events")
    def get_events(session_id: str, run_id: str | None = None) -> list[dict[str, Any]]:
        _require(session_id)
        return service.store.events(session_id, run_id)

    @app.post("/v1/sessions/{session_id}/messages")
    async def send_message(session_id: str, body: SendMessage) -> EventSourceResponse:
        _require(session_id)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        def on_event(kind: str, payload: dict[str, Any]) -> None:
            metrics(kind, payload)
            if tracer is not None:
                tracer(kind, payload)
            loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

        future = service.submit(session_id, body.content, approve=body.approve, on_event=on_event)
        future.add_done_callback(lambda _f: loop.call_soon_threadsafe(queue.put_nowait, ("__done__", None)))

        async def stream():
            while True:
                kind, payload = await queue.get()
                if kind == "__done__":
                    exc = future.exception()
                    if exc is not None:
                        yield {"event": "error", "data": json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)}
                    break
                if kind in SSE_KINDS:
                    yield {"event": kind, "data": json.dumps(payload, ensure_ascii=False, default=str)}

        return EventSourceResponse(stream())

    @app.get("/metrics", response_class=PlainTextResponse)
    def get_metrics() -> str:
        return metrics.render()

    return app


def main() -> None:  # pragma: no cover - API 키가 있어야 실제로 쓸 수 있다
    import uvicorn

    from ..core.llm import ClaudeLLM
    from ..session.compressor import ClaudeSummarizer
    from ..session.service import screen_toolset
    from ..session.store import SessionStore

    parser = argparse.ArgumentParser(description="screen-agent 세션 API (API 모드)")
    parser.add_argument("--port", type=int, default=8800)
    parser.add_argument("--db", default=".screen-agent/sessions.db")
    parser.add_argument("--start-url", default="http://127.0.0.1:8765/index.html")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()
    from sandbox.server import ensure_sandbox

    ensure_sandbox(8765)
    service = SessionService(SessionStore(Path(args.db)), llm_factory=lambda: ClaudeLLM(),
                             toolset_factory=lambda sid: screen_toolset(headless=not args.headed, start_url=args.start_url),
                             summarizer=ClaudeSummarizer())
    tracer = JsonlTracer(Path(".screen-agent/traces/api.jsonl"), tags=["api"])
    uvicorn.run(create_app(service, tracer=tracer), host="127.0.0.1", port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
