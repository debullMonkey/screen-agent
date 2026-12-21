"""모델과 무관한 Run 판정기.

같은 판정 로직을 두 실행 경로가 공유한다.
- API 모드(자체 루프, agent.core.loop): LLM 호출 전 check_budget → 응답의 툴 호출을 execute
- Claude Code 모드(MCP 서버, agent.mcp_server): 툴 호출이 들어올 때마다 check_budget → execute

종료 사유(StopReason), 예산, 정체 감지, 연속 에러, 위험 행동 멈춤, 검증, Artifact 오프로딩을 여기서 정한다.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .guard import ApprovalRequired, Guard, validate_input
from .tools import ArtifactStore, ToolError, ToolRegistry, ToolResult
from .types import Budget, HumanRequest, RunResult, StopReason, ToolCall, Usage, estimate_tokens

OFFLOAD_THRESHOLD_TOKENS = 1000
OFFLOAD_HEAD_CHARS = 1200
RECALL_CHUNK_CHARS = 4000

EventSink = Callable[[str, dict[str, Any]], None]


@dataclass
class VerifyContext:
    result: str
    evidence: str
    run: "RunController"
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerifyResult:
    ok: bool
    message: str = ""


class Verifier(Protocol):
    def __call__(self, ctx: VerifyContext) -> VerifyResult: ...


@dataclass
class Outcome:
    """툴 호출 하나의 처리 결과. text는 모델에게 돌려줄 관찰값."""

    call: ToolCall
    text: str
    is_error: bool = False
    images: list[bytes] = field(default_factory=list)
    stop: StopReason | None = None
    notes: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class RunController:
    def __init__(
        self,
        *,
        task: str,
        registry: ToolRegistry,
        guard: Guard | None = None,
        budget: Budget | None = None,
        verifier: Verifier | None = None,
        verify_extras: dict[str, Any] | None = None,
        artifacts: ArtifactStore | None = None,
        events: EventSink | None = None,
        clock: Callable[[], float] = time.monotonic,
        run_id: str | None = None,
        offload_threshold: int = OFFLOAD_THRESHOLD_TOKENS,
        url_getter: Callable[[], str | None] | None = None,
        start_event: str = "run_started",
    ) -> None:
        self.run_id = run_id or f"run-{uuid.uuid4().hex[:10]}"
        self.task = task
        self.registry = registry
        self.guard = guard or Guard()
        self.budget = budget or Budget()
        self.verifier = verifier
        self.verify_extras = verify_extras or {}
        self.artifacts = artifacts
        self._events = events
        self._clock = clock
        self.offload_threshold = offload_threshold
        self._url_getter = url_getter

        self.started = clock()
        self.steps = 0
        self.llm_calls = 0
        self.usage = Usage()
        self.errors_streak = 0
        self.total_errors = 0
        self.nudges = 0
        self.verify_failures = 0
        self.parse_errors = 0
        self.stagnation_warnings = 0
        self.recall_calls = 0
        self.repeat_counts: dict[str, int] = {}
        self.actions: list[dict[str, Any]] = []

        self.stop_reason: StopReason | None = None
        self.detail = ""
        self.human_request: HumanRequest | None = None
        self.final_result: str | None = None
        self.evidence: str | None = None
        self.verified = False
        self.finished_at: float | None = None
        self.emit(start_event, {"task": task, "budget": self.budget.__dict__})

    # ---------------- 공통 ----------------
    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self._events:
            self._events(kind, {"run_id": self.run_id, **payload})

    @property
    def stopped(self) -> bool:
        return self.stop_reason is not None

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else self._clock()
        return end - self.started

    def remaining_seconds(self) -> float:
        return max(0.0, self.budget.max_seconds - self.elapsed())

    def stop(self, reason: StopReason, detail: str = "", human: HumanRequest | None = None) -> StopReason:
        if self.stopped:
            return self.stop_reason  # type: ignore[return-value]
        self.stop_reason = reason
        self.detail = detail
        self.human_request = human
        self.finished_at = self._clock()
        self.emit("run_finished", {"stop_reason": reason.value, "detail": detail, "steps": self.steps,
                                   "new_tokens": self.usage.new_tokens, "seconds": round(self.elapsed(), 3)})
        return reason

    def check_budget(self) -> StopReason | None:
        """LLM 호출(또는 MCP 툴 호출) 직전에 부른다. 예산을 넘었으면 종료 사유를 확정해 돌려준다."""
        if self.stopped:
            return self.stop_reason
        b = self.budget
        if self.steps >= b.max_steps:
            return self.stop(StopReason.MAX_STEPS, f"스텝 상한 {b.max_steps}회에 도달했습니다.")
        if self.elapsed() >= b.max_seconds:
            return self.stop(StopReason.TIMEOUT, f"시간 상한 {b.max_seconds:.0f}초를 넘었습니다.")
        if self.usage.new_tokens >= b.max_tokens:
            return self.stop(StopReason.TOKEN_BUDGET, f"토큰 상한 {b.max_tokens:,}을 넘었습니다({self.usage.new_tokens:,}).")
        return None

    def add_usage(self, usage: Usage, meta: dict[str, Any] | None = None) -> None:
        self.usage.add(usage)
        self.llm_calls += 1
        self.emit("llm_call", {"call": self.llm_calls, "input_tokens": usage.input_tokens,
                               "output_tokens": usage.output_tokens,
                               "cache_read_input_tokens": usage.cache_read_input_tokens,
                               "cache_creation_input_tokens": usage.cache_creation_input_tokens, **(meta or {})})

    def note_parse_error(self, recovered: bool, raw: str) -> None:
        self.parse_errors += 1
        self.emit("parse_error", {"recovered": recovered, "raw": raw[:500]})

    # ---------------- 툴 실행 ----------------
    def execute(self, call: ToolCall) -> Outcome:
        if self.stopped:
            return Outcome(call, f"이 Run은 이미 종료되었습니다({self.stop_reason.value}). 더 이상 툴을 호출하지 마세요.",  # type: ignore[union-attr]
                           is_error=True, stop=self.stop_reason)
        self.steps += 1
        step = self.steps
        spec = self.registry.get(call.name)
        if spec is None:
            return self._error(call, f"알 수 없는 툴입니다: {call.name}. 사용 가능: {', '.join(self.registry.names())}")
        problems = validate_input(spec.input_schema, call.input)
        if problems:
            return self._error(call, "입력이 스키마와 맞지 않습니다: " + "; ".join(problems))

        if spec.name == "finish":
            return self._finish(call)
        if spec.name == "ask_user":
            question = str(call.input.get("question", "")).strip()
            self._record(call, False, {"question": question})
            self.stop(StopReason.NEED_HUMAN, "ask_user", HumanRequest(kind="question", message=question))
            return Outcome(call, "질문을 사용자에게 전달했습니다. 답을 받을 때까지 이 Run은 멈춥니다.", stop=self.stop_reason)
        if spec.name == "recall_artifact":
            return self._recall(call)

        static = self.guard.check_static(spec.name, spec.risk)
        if not static.allowed:
            return self._need_human(call, static)
        if spec.handler is None:
            return self._error(call, f"{spec.name} 툴에 실행기가 없습니다.")

        self.emit("step_started", {"step": step, "tool": call.name, "input": call.input, "source": call.source})
        try:
            raw = spec.handler(call.input)
        except ApprovalRequired as exc:
            return self._need_human(call, exc.decision)
        except ToolError as exc:
            return self._error(call, str(exc))
        except Exception as exc:  # noqa: BLE001 - 툴 내부 예외도 관찰값으로 돌려 모델이 대응하게 한다
            return self._error(call, f"{type(exc).__name__}: {exc}")

        result = raw if isinstance(raw, ToolResult) else ToolResult(str(raw))
        if result.is_error:
            return self._error(call, result.text, meta=result.meta)

        self.errors_streak = 0
        full_text = result.text
        text = self._maybe_offload(spec.offloadable, call.name, full_text)
        outcome = Outcome(call, text, images=result.images, meta=result.meta)
        self._record(call, False, result.meta)

        # 정체 감지: 같은 (행동 + 관찰)이 반복되는지 센다.
        key = hashlib.sha256((call.name + _canonical(call.input) + "\n" + full_text).encode("utf-8")).hexdigest()
        count = self.repeat_counts.get(key, 0) + 1
        self.repeat_counts[key] = count
        if count > self.budget.max_repeats:
            self.stop(StopReason.STAGNATION, f"같은 행동({call.name})과 같은 결과가 {count}회 반복되었습니다.")
            outcome.stop = self.stop_reason
            return outcome
        if count == self.budget.max_repeats:
            self.stagnation_warnings += 1
            outcome.notes.append(
                f"[경고] 같은 행동과 같은 결과가 {count}회 반복되었습니다. 한 번 더 반복하면 Run이 정체(stagnation)로 종료됩니다. "
                "scroll, 메뉴 열기, find_element 같은 다른 방법을 쓰거나, 진행할 수 없으면 ask_user로 확인하세요."
            )
        remaining = self.budget.max_steps - self.steps
        if 0 < remaining <= 2:
            outcome.notes.append(f"[예산] 남은 스텝 {remaining}회. 끝낼 수 있으면 finish, 막혔으면 ask_user를 호출하세요.")
        self.emit("step", {"step": step, "tool": call.name, "input": call.input, "is_error": False,
                           "observation": text[:2000], "meta": result.meta})
        return outcome

    def reject(self, call: ToolCall, message: str) -> Outcome:
        """툴을 실행하지 않고 오류 관찰값으로 돌려준다(예: max_tokens로 잘린 입력). 스텝과 연속 에러에 포함된다."""
        if self.stopped:
            return Outcome(call, message, is_error=True, stop=self.stop_reason)
        self.steps += 1
        return self._error(call, message)

    # ---------------- 내부 ----------------
    def _record(self, call: ToolCall, is_error: bool, meta: dict[str, Any] | None = None) -> None:
        entry = {"step": self.steps, "tool": call.name, "input": call.input, "is_error": is_error}
        if meta:
            entry.update({k: v for k, v in meta.items() if k in ("screen_changed", "url", "question", "category")})
        self.actions.append(entry)

    def _error(self, call: ToolCall, message: str, meta: dict[str, Any] | None = None) -> Outcome:
        self.errors_streak += 1
        self.total_errors += 1
        self._record(call, True, meta)
        self.emit("step", {"step": self.steps, "tool": call.name, "input": call.input, "is_error": True,
                           "observation": message[:2000]})
        outcome = Outcome(call, message, is_error=True, meta=meta or {})
        if self.errors_streak >= self.budget.max_consecutive_errors:
            self.stop(StopReason.TOO_MANY_ERRORS, f"툴 에러가 연속 {self.errors_streak}회 발생했습니다. 마지막: {message[:200]}")
            outcome.stop = self.stop_reason
        return outcome

    def _need_human(self, call: ToolCall, decision: Any) -> Outcome:
        human = HumanRequest(
            kind="approval",
            message=decision.reason,
            category=decision.category,
            call=call.to_dict(),
            target=decision.target,
            approvable=bool(decision.approvable),
        )
        self._record(call, False, {"category": decision.category})
        self.emit("need_human", {"step": self.steps, "tool": call.name, "category": decision.category,
                                 "target": decision.target, "reason": decision.reason})
        self.stop(StopReason.NEED_HUMAN, decision.reason, human)
        text = (f"[멈춤] {decision.reason} 이 행동은 실행하지 않았습니다. 사용자 승인이 필요하므로 Run을 멈춥니다. "
                "지금까지 한 일과 승인할 내용을 사용자에게 알리세요.")
        return Outcome(call, text, stop=self.stop_reason, meta={"category": decision.category})

    def _finish(self, call: ToolCall) -> Outcome:
        result = str(call.input.get("result", ""))
        evidence = str(call.input.get("evidence", ""))
        if self.verifier is None:
            self.final_result, self.evidence, self.verified = result, evidence, False
            self._record(call, False)
            self.stop(StopReason.SUCCESS, "검증기 없이 완료 선언(미검증)")
            return Outcome(call, "완료로 기록했습니다(검증기 없음).", stop=self.stop_reason)
        self.emit("verifying", {"step": self.steps, "result": result[:500]})
        try:
            verdict = self.verifier(VerifyContext(result, evidence, self, self.verify_extras))
        except Exception as exc:  # noqa: BLE001 - 검증기 오류는 검증 실패로 본다
            verdict = VerifyResult(False, f"검증기 오류: {type(exc).__name__}: {exc}")
        self.emit("verified", {"ok": verdict.ok, "message": verdict.message})
        if verdict.ok:
            self.final_result, self.evidence, self.verified = result, evidence, True
            self._record(call, False)
            self.stop(StopReason.SUCCESS, verdict.message or "검증 통과")
            return Outcome(call, f"검증 통과: {verdict.message}".strip(), stop=self.stop_reason)
        self.verify_failures += 1
        self._record(call, True)
        if self.verify_failures > self.budget.max_verify_retries:
            self.final_result, self.evidence = result, evidence
            self.stop(StopReason.VERIFY_FAILED, verdict.message)
            return Outcome(call, f"검증 실패: {verdict.message}", is_error=True, stop=self.stop_reason)
        return Outcome(
            call,
            f"검증 실패: {verdict.message} 화면을 다시 확인해 문제를 고친 뒤 finish를 다시 호출하세요. "
            f"(남은 검증 기회 {self.budget.max_verify_retries - self.verify_failures + 1}회)",
            is_error=True,
        )

    def _recall(self, call: ToolCall) -> Outcome:
        self.recall_calls += 1
        artifact_id = str(call.input.get("artifact_id", "")).strip().removeprefix("artifact:")
        offset = int(call.input.get("offset") or 0)
        content = self.artifacts.get(artifact_id) if self.artifacts else None
        if content is None:
            return self._error(call, f"artifact:{artifact_id}를 찾을 수 없습니다.")
        self.errors_streak = 0
        chunk = content[offset: offset + RECALL_CHUNK_CHARS]
        tail = ""
        if offset + RECALL_CHUNK_CHARS < len(content):
            tail = f"\n…(이어 읽기: recall_artifact('{artifact_id}', offset={offset + RECALL_CHUNK_CHARS}))"
        self._record(call, False)
        self.emit("step", {"step": self.steps, "tool": call.name, "input": call.input, "is_error": False,
                           "observation": chunk[:500]})
        return Outcome(call, f"[artifact:{artifact_id} {offset}~{offset + len(chunk)}자]\n{chunk}{tail}")

    def _maybe_offload(self, offloadable: bool, tool: str, text: str) -> str:
        tokens = estimate_tokens(text)
        if not offloadable or tokens <= self.offload_threshold:
            return text
        head = text[:OFFLOAD_HEAD_CHARS]
        if self.artifacts is None:
            return head + f"\n…(관찰값 약 {tokens:,}토큰 중 앞부분만 표시)"
        artifact_id = self.artifacts.put(tool, text, self.run_id)
        self.emit("artifact_saved", {"artifact_id": artifact_id, "tool": tool, "tokens": tokens})
        return (head + f"\n…(관찰값 약 {tokens:,}토큰 중 앞부분만 표시. 원문은 artifact:{artifact_id}에 저장됨. "
                f"필요하면 recall_artifact('{artifact_id}')로 이어 읽으세요.)")

    # ---------------- 결과·체크포인트 ----------------
    def result(self) -> RunResult:
        return RunResult(
            run_id=self.run_id,
            task=self.task,
            stop_reason=self.stop_reason or StopReason.NO_ACTION,
            detail=self.detail,
            result=self.final_result,
            evidence=self.evidence,
            verified=self.verified,
            steps=self.steps,
            llm_calls=self.llm_calls,
            usage=Usage(**self.usage.__dict__),
            seconds=round(self.elapsed(), 3),
            errors=self.total_errors,
            parse_errors=self.parse_errors,
            nudges=self.nudges,
            verify_failures=self.verify_failures,
            stagnation_warnings=self.stagnation_warnings,
            recall_calls=self.recall_calls,
            human_request=self.human_request,
            final_url=self._url_getter() if self._url_getter else None,
            actions=list(self.actions),
        )

    def snapshot(self) -> dict[str, Any]:
        """need_human 체크포인트용 카운터 상태. 사람을 기다린 시간은 예산에 넣지 않는다."""
        return {
            "run_id": self.run_id, "task": self.task, "steps": self.steps, "llm_calls": self.llm_calls,
            "usage": self.usage.__dict__, "seconds_used": round(self.elapsed(), 3),
            "errors_streak": self.errors_streak, "total_errors": self.total_errors, "nudges": self.nudges,
            "verify_failures": self.verify_failures, "parse_errors": self.parse_errors,
            "stagnation_warnings": self.stagnation_warnings, "recall_calls": self.recall_calls,
            "repeat_counts": self.repeat_counts, "actions": self.actions,
        }

    def restore(self, snap: dict[str, Any]) -> None:
        self.run_id = snap["run_id"]
        self.steps = snap["steps"]
        self.llm_calls = snap["llm_calls"]
        self.usage = Usage(**snap["usage"])
        self.started = self._clock() - float(snap["seconds_used"])
        for key in ("errors_streak", "total_errors", "nudges", "verify_failures", "parse_errors",
                    "stagnation_warnings", "recall_calls"):
            setattr(self, key, snap[key])
        self.repeat_counts = dict(snap["repeat_counts"])
        self.actions = list(snap["actions"])
