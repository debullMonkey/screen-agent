"""세션 서비스: 요청 직렬화(세션 잠금), Run 실행·재개, Run 요약 저장, Run 경계 압축.

- 세션마다 전용 스레드 하나(ThreadPoolExecutor(max_workers=1))가 세션 잠금 역할을 한다.
  같은 세션의 요청은 들어온 순서대로 하나씩 처리되고, 화면(Playwright) 객체도 그 스레드에만 묶인다.
- need_human이면 체크포인트를 SQLite에 저장하고, 다음 사용자 메시지(approve 여부 포함)로 이어서 실행한다.
  프로세스를 다시 띄워도 체크포인트에서 재개하며, 화면 작업은 마지막 주소로 돌아가 observe부터 다시 본다.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.guard import Guard
from ..core.llm import LLMClient
from ..core.loop import AgentLoop, Checkpoint, LoopOutput
from ..core.prompts import SCREEN_SYSTEM_PROMPT
from ..core.tools import ToolRegistry
from ..core.types import Budget, RunResult, StopReason
from .compressor import Summarizer
from .context import CONTEXT_WINDOW, RECENT_TURNS, ContextManager, MaintenanceReport
from .state import RunSummary, SessionState, StateUpdate
from .store import SessionArtifacts, SessionStore

EventCallback = Callable[[str, dict[str, Any]], None]


@dataclass
class Toolset:
    registry: ToolRegistry
    system_prompt: str
    guard: Guard = field(default_factory=Guard)
    observer: Callable[[], str] | None = None  # 화면 작업: 시작·재개 때 observe 텍스트
    verifier: Any = None
    verify_extras: dict[str, Any] = field(default_factory=dict)
    url_getter: Callable[[], str | None] | None = None
    restore: Callable[[str], None] | None = None  # 재시작 후 재개: 마지막 주소로 복귀
    close: Callable[[], None] | None = None


def screen_toolset(*, allowed_domains: list[str] | None = None, headless: bool = True,
                   start_url: str | None = None) -> Toolset:
    """화면 작업용 툴 묶음(화면 툴 7 + finish/ask_user + recall_artifact). 세션 스레드 안에서 만들어야 한다."""
    from ..screen.toolset import build_screen_registry
    from ..screen.web import WebScreen

    guard = Guard(allowed_domains)
    screen = WebScreen(guard=guard, headless=headless).start()

    def goto(url: str) -> None:
        if (screen.current_url() or "about:blank").startswith("about:"):
            screen.page.goto(url, wait_until="domcontentloaded", timeout=15000)
            screen._settle()

    if start_url:
        goto(start_url)
    return Toolset(build_screen_registry(screen, include_recall=True), SCREEN_SYSTEM_PROMPT, guard,
                   observer=lambda: screen.observe().text, url_getter=screen.current_url, restore=goto, close=screen.close)


def final_message(result: RunResult) -> str:
    human = result.human_request
    if result.stop_reason is StopReason.SUCCESS:
        return result.result or "완료했습니다."
    if result.outcome == "ask_user" and human:
        return human.message
    if result.stop_reason is StopReason.NEED_HUMAN and human:
        if not human.approvable:
            return f"{human.message} 결제는 직접 진행해 주세요. 지금까지 한 일은 그대로 두었습니다."
        return f"{human.message} 진행하려면 승인(approve=true)과 함께 답해 주세요."
    return f"작업을 끝내지 못했습니다({result.outcome}): {result.detail}"


@dataclass
class SendResult:
    session_id: str
    result: RunResult
    message: str
    resumed: bool
    maintenance: MaintenanceReport
    output: LoopOutput


class SessionService:
    def __init__(
        self,
        store: SessionStore,
        *,
        llm_factory: Callable[[], LLMClient],
        toolset_factory: Callable[[str], Toolset],
        summarizer: Summarizer | None = None,
        budget: Budget | None = None,
        context_window: int = CONTEXT_WINDOW,
        recent_turns: int = RECENT_TURNS,
        fixed_tokens: int = 0,
    ) -> None:
        self.store = store
        self.llm_factory = llm_factory
        self.toolset_factory = toolset_factory
        self.budget = budget or Budget()
        self.context = ContextManager(store, summarizer, window=context_window, recent_turns=recent_turns,
                                      fixed_tokens=fixed_tokens)
        self._workers: dict[str, ThreadPoolExecutor] = {}
        self._toolsets: dict[str, Toolset] = {}
        self._lock = threading.Lock()

    # ---------------- 세션 ----------------
    def create_session(self, goal: str = "", session_id: str | None = None) -> str:
        return self.store.create_session(SessionState(goal=goal), session_id)

    def _worker(self, session_id: str) -> ThreadPoolExecutor:
        with self._lock:
            worker = self._workers.get(session_id)
            if worker is None:
                worker = self._workers[session_id] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"session-{session_id}")
            return worker

    def _toolset(self, session_id: str) -> Toolset:
        toolset = self._toolsets.get(session_id)
        if toolset is None:
            toolset = self._toolsets[session_id] = self.toolset_factory(session_id)
        return toolset

    def submit(self, session_id: str, content: str, *, approve: bool = False,
               on_event: EventCallback | None = None) -> Future:
        if not self.store.exists(session_id):
            raise KeyError(session_id)
        return self._worker(session_id).submit(self._send, session_id, content, approve, on_event)

    def send(self, session_id: str, content: str, *, approve: bool = False,
             on_event: EventCallback | None = None) -> SendResult:
        return self.submit(session_id, content, approve=approve, on_event=on_event).result()

    def close(self) -> None:
        with self._lock:
            workers, self._workers = dict(self._workers), {}
        for session_id, worker in workers.items():
            toolset = self._toolsets.pop(session_id, None)
            if toolset is not None and toolset.close is not None:
                try:
                    worker.submit(toolset.close).result(timeout=15)
                except Exception:  # noqa: BLE001 - 종료 중 오류는 무시
                    pass
            worker.shutdown(wait=True)

    # ---------------- 한 요청 처리 (세션 스레드) ----------------
    def _send(self, session_id: str, content: str, approve: bool, on_event: EventCallback | None) -> SendResult:
        held: list[tuple[str, dict[str, Any]]] = []
        artifacts: list[str] = []

        def publish(kind: str, payload: dict[str, Any]) -> None:
            self.store.append_event(session_id, payload.get("run_id"), kind, payload)
            if on_event is not None:
                on_event(kind, payload)

        def sink(kind: str, payload: dict[str, Any]) -> None:
            if kind == "artifact_saved":
                artifacts.append(f"artifact:{payload['artifact_id']}({payload.get('tool', '')})")
            if kind == "run_finished":  # message 다음에 내보낸다(계획서 SSE 순서)
                held.append((kind, payload))
                return
            publish(kind, payload)

        toolset = self._toolset(session_id)
        self.store.append_event(session_id, None, "user_message", {"content": content[:2000], "approve": approve})
        loop = AgentLoop(self.llm_factory(), toolset.registry, system_prompt=toolset.system_prompt, guard=toolset.guard,
                         budget=self.budget, verifier=toolset.verifier, verify_extras=toolset.verify_extras,
                         artifacts=SessionArtifacts(self.store, session_id), events=sink, url_getter=toolset.url_getter,
                         resume_observer=toolset.observer)
        saved = self.store.load_checkpoint(session_id)
        if saved is not None:
            checkpoint = Checkpoint.from_dict(saved["checkpoint"])
            if toolset.restore is not None and saved.get("url"):
                toolset.restore(saved["url"])
            output = loop.resume(checkpoint, answer=content, approved=approve)
            request, resumed = checkpoint.task, True
        else:
            built = self.context.build(session_id, content)
            initial = toolset.observer() if toolset.observer is not None else None
            output = loop.run(content, request_text=built.text, initial_observation=initial)
            request, resumed = content, False

        result = output.result
        message = final_message(result)
        summary = RunSummary.from_result(result, request, artifacts)
        self.store.add_turn(session_id, "user", content, result.run_id)
        self.store.add_turn(session_id, "assistant", summary.to_text(message), result.run_id)
        self.store.save_run(session_id, result.run_id, request, result.outcome, summary.model_dump(), result.to_dict())
        state = self.store.session(session_id)["state"]
        open_items = [i for i in state.open_items if not i.startswith(request)] + summary.remaining
        state.apply(StateUpdate(open_items=open_items, add_failed_attempts=summary.failed_attempts))
        self.store.save_state(session_id, state)
        if result.stop_reason is StopReason.NEED_HUMAN and output.checkpoint is not None:
            self.store.save_checkpoint(session_id, {"checkpoint": output.checkpoint.to_dict(), "url": result.final_url})
        else:
            self.store.clear_checkpoint(session_id)
        report = self.context.maintain(session_id)
        publish("message", {"run_id": result.run_id, "text": message, "outcome": result.outcome})
        for kind, payload in held:
            publish(kind, {**payload, "outcome": result.outcome})
        return SendResult(session_id, result, message, resumed, report, output)
