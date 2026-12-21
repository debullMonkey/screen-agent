"""직접 구현한 에이전트 루프 (API 모드).

규칙
- 예산은 LLM 호출 전에 확인한다(RunController.check_budget).
- Run 안의 messages는 덧붙이기만 한다. 경고·남은 스텝 같은 진행 값은 맨 뒤(tool_result 다음 텍스트)에만 붙인다.
  앞부분이 바이트 단위로 그대로여야 프롬프트 캐시가 맞고, Opus 5.5의 사고 블록 검사도 통과한다.
- 툴 호출이 없으면: 본문에 툴 호출 표기가 있으면 parse_error로 분류하고 서버가 직접 파싱해 진행,
  없으면 재촉 1회 후 no_action.
- need_human이면 마지막 tool_use에 대한 결과를 비워 둔 채 체크포인트를 돌려준다. 재개 시 그 결과를 채운다.
"""

from __future__ import annotations

import base64
import copy
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .controller import EventSink, Outcome, RunController, Verifier
from .guard import Guard
from .llm import LLMClient, LLMUnavailable, parse_text_tool_calls
from .tools import ArtifactStore, ToolRegistry
from .types import Budget, RunResult, StopReason, ToolCall

NUDGE = ("툴 호출 없이 응답이 끝났습니다. 작업을 계속하려면 툴을 호출하세요. "
         "끝났다면 finish(result, evidence), 사용자 확인이 필요하면 ask_user(question)를 호출하세요.")


@dataclass
class Checkpoint:
    """need_human 체크포인트. JSON으로 저장할 수 있는 값만 담는다."""

    task: str
    messages: list[dict[str, Any]]
    pending_call: dict[str, Any] | None
    human: dict[str, Any] | None
    snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "messages": self.messages, "pending_call": self.pending_call,
                "human": self.human, "snapshot": self.snapshot}

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "Checkpoint":
        return Checkpoint(data["task"], data["messages"], data.get("pending_call"), data.get("human"), data["snapshot"])


@dataclass
class LoopOutput:
    result: RunResult
    messages: list[dict[str, Any]]
    checkpoint: Checkpoint | None = None
    requests: int = 0
    prefix_ok: bool = True  # Run 내부 요청이 모두 앞 요청의 확장이었는지
    extras: dict[str, Any] = field(default_factory=dict)


def tool_result_block(call_id: str, outcome: Outcome) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": outcome.text}]
    for png in outcome.images:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                    "data": base64.standard_b64encode(png).decode("ascii")}})
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    if outcome.is_error:
        block["is_error"] = True
    return block


class AgentLoop:
    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        *,
        system_prompt: str,
        guard: Guard | None = None,
        budget: Budget | None = None,
        verifier: Verifier | None = None,
        verify_extras: dict[str, Any] | None = None,
        artifacts: ArtifactStore | None = None,
        events: EventSink | None = None,
        clock: Callable[[], float] = time.monotonic,
        url_getter: Callable[[], str | None] | None = None,
        resume_observer: Callable[[], str] | None = None,
        strict_tools: bool = True,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.system_prompt = system_prompt
        self.guard = guard or Guard()
        self.budget = budget or Budget()
        self.verifier = verifier
        self.verify_extras = verify_extras or {}
        self.artifacts = artifacts
        self.events = events
        self.clock = clock
        self.url_getter = url_getter
        self.resume_observer = resume_observer
        self.strict_tools = strict_tools

    def _controller(self, task: str, run_id: str | None, start_event: str = "run_started") -> RunController:
        return RunController(task=task, registry=self.registry, guard=self.guard, budget=self.budget,
                             verifier=self.verifier, verify_extras=self.verify_extras, artifacts=self.artifacts,
                             events=self.events, clock=self.clock, run_id=run_id, url_getter=self.url_getter,
                             start_event=start_event)

    # ---------------- 시작·재개 ----------------
    def run(self, task: str, *, prefix_messages: list[dict[str, Any]] | None = None,
            initial_observation: str | None = None, run_id: str | None = None,
            request_text: str | None = None) -> LoopOutput:
        controller = self._controller(task, run_id)
        text = request_text or task
        if initial_observation:
            text += "\n\n[시작 화면]\n" + initial_observation
        messages = [*copy.deepcopy(prefix_messages or []), {"role": "user", "content": text}]
        return self._drive(controller, messages)

    def resume(self, checkpoint: Checkpoint, *, answer: str, approved: bool = False) -> LoopOutput:
        controller = self._controller(checkpoint.task, checkpoint.snapshot["run_id"], start_event="run_resumed")
        controller.restore(checkpoint.snapshot)
        messages = copy.deepcopy(checkpoint.messages)
        human = checkpoint.human or {}
        pending = checkpoint.pending_call
        text_parts: list[str] = []
        outcome: Outcome | None = None
        if human.get("kind") == "approval":
            if approved and human.get("approvable") and pending:
                self.guard.approve_once(human.get("category") or "", human.get("target"))
                outcome = controller.execute(ToolCall(pending["name"], pending["input"], pending.get("id", ""),
                                                      pending.get("source", "tool_use")))
                text_parts.append(f"[사용자 승인] {answer}".strip())
                text_parts.append(outcome.text)
            elif approved and not human.get("approvable"):
                text_parts.append("[승인 불가] 이 프로젝트에서는 결제를 실행하지 않습니다. 결제는 사용자가 직접 진행합니다. "
                                  f"사용자 메시지: {answer}")
            else:
                text_parts.append(f"[승인되지 않음] 사용자가 이 행동을 승인하지 않았습니다. 사용자 메시지: {answer}")
        else:
            text_parts.append(f"[사용자 답변] {answer}")
        if self.resume_observer is not None:
            text_parts.append("[재개 시점 화면]\n" + self.resume_observer())
        body = "\n\n".join(text_parts)
        if pending and pending.get("id") and pending.get("source", "tool_use") == "tool_use":
            block = {"type": "tool_result", "tool_use_id": pending["id"], "content": [{"type": "text", "text": body}]}
            if outcome is not None and outcome.is_error:
                block["is_error"] = True
            messages.append({"role": "user", "content": [block]})
        else:
            messages.append({"role": "user", "content": body})
        if controller.stopped:  # 승인된 행동 자체가 Run을 끝낸 경우(예: 다시 위험 행동)
            return self._output(controller, messages, None)
        return self._drive(controller, messages)

    # ---------------- 본 루프 ----------------
    def _drive(self, controller: RunController, messages: list[dict[str, Any]]) -> LoopOutput:
        tools = self.registry.to_anthropic(strict=self.strict_tools)
        pending: ToolCall | None = None
        requests = 0
        prefix_ok = True
        last_sent: list[dict[str, Any]] | None = None
        while True:
            if controller.check_budget():
                break
            if last_sent is not None and messages[: len(last_sent)] != last_sent:
                prefix_ok = False
            last_sent = copy.deepcopy(messages)
            try:
                response = self.llm.complete(system=self.system_prompt, messages=messages, tools=tools,
                                             timeout=controller.remaining_seconds())
            except LLMUnavailable as exc:
                controller.stop(StopReason.API_ERROR, str(exc))
                break
            requests += 1
            controller.add_usage(response.usage, {"stop_reason": response.stop_reason, "model": response.model})
            if response.stop_reason == "refusal":
                controller.stop(StopReason.REFUSAL, f"모델이 요청을 거절했습니다(category={response.refusal_category}).")
                break
            messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason == "pause_turn":
                continue

            calls = response.tool_calls
            if not calls:
                parsed = parse_text_tool_calls(response.text)
                if parsed is not None:
                    controller.note_parse_error(recovered=bool(parsed.calls), raw=response.text)
                    if not parsed.calls:
                        controller.stop(StopReason.PARSE_ERROR, parsed.error or "본문 툴 호출 파싱 실패")
                        break
                    call = parsed.calls[0]
                    outcome = controller.execute(call)
                    if controller.stopped and outcome.stop is StopReason.NEED_HUMAN:
                        pending = call
                        break
                    note = f"[서버 파싱] 본문에 적힌 툴 호출({call.name})을 서버가 직접 실행했습니다. 다음부터는 툴 호출 형식을 쓰세요."
                    messages.append({"role": "user", "content": "\n\n".join([note, outcome.text, *outcome.notes])})
                    if controller.stopped:
                        break
                    continue
                if controller.nudges < self.budget.max_nudges:
                    controller.nudges += 1
                    controller.emit("nudge", {"text": response.text[:300]})
                    messages.append({"role": "user", "content": NUDGE})
                    continue
                controller.stop(StopReason.NO_ACTION, "툴 호출 없이 응답을 끝냈습니다: " + response.text[:200])
                break

            if response.stop_reason == "max_tokens":
                # 잘린 툴 입력은 실행하지 않는다.
                blocks = []
                for call in calls:
                    outcome = controller.reject(call, "응답이 max_tokens에서 잘려 툴 입력이 불완전합니다. 더 짧게 다시 호출하세요.")
                    blocks.append(tool_result_block(call.id, outcome))
                messages.append({"role": "user", "content": blocks})
                if controller.stopped:
                    break
                continue

            blocks = []
            notes: list[str] = []
            for call in calls:
                outcome = controller.execute(call)
                if controller.stopped and outcome.stop is StopReason.NEED_HUMAN:
                    pending = call
                    break
                blocks.append(tool_result_block(call.id, outcome))
                notes.extend(outcome.notes)
                if controller.stopped:
                    break
            if pending is not None:
                break
            messages.append({"role": "user", "content": blocks + [{"type": "text", "text": n} for n in notes]})
            if controller.stopped:
                break
        output = self._output(controller, messages, pending)
        output.requests = requests
        output.prefix_ok = prefix_ok
        return output

    def _output(self, controller: RunController, messages: list[dict[str, Any]], pending: ToolCall | None) -> LoopOutput:
        result = controller.result()
        checkpoint = None
        if result.stop_reason is StopReason.NEED_HUMAN:
            human = result.human_request
            checkpoint = Checkpoint(
                task=controller.task,
                messages=messages,
                pending_call=pending.to_dict() if pending else None,
                human=human.__dict__ if human else None,
                snapshot=controller.snapshot(),
            )
        return LoopOutput(result, messages, checkpoint)
