"""LLM 호출 계층.

- ClaudeLLM: Anthropic SDK로 Messages API를 호출한다(API 모드). 병렬 툴 호출을 끄고, 프롬프트 캐시·
  적응형 사고·effort·서버 측 거절 대체 모델(fallbacks)·서버 측 툴 결과 정리(L1)를 설정한다.
- ScriptedLLM: 정해진 응답을 순서대로 돌려준다. 루프·종료 조건 테스트와 오라클 시나리오에 쓴다.
- parse_text_tool_calls: 툴 호출이 tool_use 블록이 아니라 본문 텍스트로 나온 경우(파서 장애)를 찾아 파싱한다.
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .types import ToolCall, Usage

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"


@dataclass
class LLMResponse:
    content: list[dict[str, Any]]  # 그대로 다음 요청에 붙일 assistant 블록 (thinking 블록 포함, 수정 금지)
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    request_id: str | None = None
    refusal_category: str | None = None


class LLMUnavailable(Exception):
    """SDK 재시도 후에도 실패한 API 호출(인증·네트워크·요청 오류). 종료 사유 api_error로 기록한다."""


class LLMClient(Protocol):
    def complete(self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 timeout: float | None = None) -> LLMResponse: ...


# ---------------------------------------------------------------- Claude

class ClaudeLLM:
    """Messages API 클라이언트. 인증은 SDK 기본 순서(ANTHROPIC_API_KEY → `ant auth login` 프로필)를 따른다."""

    def __init__(
        self,
        model: str | None = None,
        effort: str | None = None,
        max_tokens: int = 16000,
        client: Any = None,
        fallbacks: bool = True,
        cache: bool = True,
        context_edit_trigger: int | None = None,
        keep_tool_uses: int = 3,
    ) -> None:
        import anthropic  # 지연 임포트: 오프라인 테스트는 SDK 없이도 돈다

        self._anthropic = anthropic
        self.model = model or os.environ.get("SCREEN_AGENT_MODEL", DEFAULT_MODEL)
        self.effort = effort or os.environ.get("SCREEN_AGENT_EFFORT", DEFAULT_EFFORT)
        self.max_tokens = max_tokens
        self.client = client or anthropic.Anthropic()
        self.fallbacks = fallbacks
        self.cache = cache
        self.context_edit_trigger = context_edit_trigger
        self.keep_tool_uses = keep_tool_uses

    def build_params(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            # 고정 영역: system·tools는 Run 동안 바뀌지 않는다(프리픽스 캐시·사고 블록 보존 조건).
            "system": [{"type": "text", "text": system}],
            "messages": messages,
            "tools": tools,
            # 한 응답에 툴 호출 하나: 화면이 바뀐 뒤 다음 행동을 고르게 한다. 강제 호출(any/tool)은 Opus 5.5에서 400.
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
        }
        if self.cache:
            params["cache_control"] = {"type": "ephemeral"}
        betas: list[str] = []
        if self.fallbacks:
            # 안전 분류기 거절 시 서버가 권장 모델로 같은 요청을 다시 돌린다.
            betas.append("server-side-fallback-2026-07-01")
            params["fallbacks"] = "default"
        if self.context_edit_trigger:
            # L1: 오래된 툴 결과를 서버 측에서 정리한다. 기록을 직접 고치지 않으므로 캐시·사고 블록 검사에 걸리지 않는다.
            betas.append("context-management-2025-06-27")
            params["context_management"] = {"edits": [{
                "type": "clear_tool_uses_20250919",
                "trigger": {"type": "input_tokens", "value": int(self.context_edit_trigger)},
                "keep": {"type": "tool_uses", "value": self.keep_tool_uses},
            }]}
        if betas:
            params["betas"] = betas
        return params

    def complete(self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 timeout: float | None = None) -> LLMResponse:
        anthropic = self._anthropic
        params = self.build_params(system, messages, tools)
        client = self.client.with_options(timeout=max(10.0, timeout)) if timeout else self.client
        try:
            if "betas" in params:
                message = client.beta.messages.create(**params)
            else:
                message = client.messages.create(**params)
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailable("인증 실패: `ant auth login`(또는 ANTHROPIC_API_KEY)을 확인하세요. " + str(exc)) from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMUnavailable(f"권한 없음: {exc}") from exc
        except anthropic.NotFoundError as exc:
            raise LLMUnavailable(f"모델 또는 엔드포인트 없음({self.model}): {exc}") from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailable(f"재시도 후에도 사용량 제한: {exc}") from exc
        except anthropic.BadRequestError as exc:
            raise LLMUnavailable(f"잘못된 요청(400): {exc}") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailable(f"API 오류({exc.status_code}): {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailable(f"네트워크 오류: {exc}") from exc
        return normalize_message(message)


def normalize_message(message: Any) -> LLMResponse:
    data = message.to_dict()
    content = data.get("content", [])
    calls = [ToolCall(id=b["id"], name=b["name"], input=b.get("input") or {})
             for b in content if b.get("type") == "tool_use"]
    text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    usage = data.get("usage") or {}
    details = data.get("stop_details") or {}
    return LLMResponse(
        content=content,
        tool_calls=calls,
        text=text,
        stop_reason=data.get("stop_reason") or "",
        usage=Usage(
            input_tokens=usage.get("input_tokens") or 0,
            output_tokens=usage.get("output_tokens") or 0,
            cache_read_input_tokens=usage.get("cache_read_input_tokens") or 0,
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens") or 0,
        ),
        model=data.get("model", ""),
        request_id=getattr(message, "_request_id", None),
        refusal_category=details.get("category") if isinstance(details, dict) else None,
    )


# ---------------------------------------------------------------- Scripted

Step = Any  # ("tool", name, input) | ("text", str) | LLMResponse | Callable[[list], Step]


class ScriptedLLM:
    """테스트용 LLM. steps를 순서대로 응답한다. 받은 요청을 requests에 그대로 남긴다."""

    def __init__(self, steps: list[Step], usage: Usage | None = None) -> None:
        self.steps = list(steps)
        self.usage = usage or Usage(input_tokens=400, output_tokens=40)
        self.requests: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        self._index = 0

    def complete(self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 timeout: float | None = None) -> LLMResponse:
        self.requests.append({"system": system, "messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)})
        if self._index >= len(self.steps):
            step: Step = ("text", "더 할 일이 없습니다.")
        else:
            step = self.steps[self._index]
            self._index += 1
        while callable(step) and not isinstance(step, LLMResponse):
            step = step(messages)
        if isinstance(step, LLMResponse):
            return step
        kind = step[0]
        if kind == "tool":
            call_id = f"toolu_s{next(self._ids)}"
            block = {"type": "tool_use", "id": call_id, "name": step[1], "input": step[2]}
            return LLMResponse([block], [ToolCall(step[1], step[2], call_id)], "", "tool_use", Usage(**self.usage.__dict__))
        if kind == "text":
            return LLMResponse([{"type": "text", "text": step[1]}], [], step[1], "end_turn", Usage(**self.usage.__dict__))
        if kind == "refusal":
            return LLMResponse([], [], "", "refusal", Usage(**self.usage.__dict__), refusal_category=step[1])
        if kind == "raise":
            raise LLMUnavailable(step[1])
        raise ValueError(f"unknown scripted step: {step!r}")


# ---------------------------------------------------------------- 본문 툴 호출 파서

@dataclass
class ParsedText:
    calls: list[ToolCall]
    error: str | None = None


_GEMMA = re.compile(r"<\|tool_call>\s*call:([\w.\-]+)\s*(\{.*?\})\s*<tool_call\|>", re.S)
_INVOKE = re.compile(r"<invoke\s+name=\"([\w.\-]+)\"\s*>(.*?)</invoke>", re.S)
_PARAM = re.compile(r"<parameter\s+name=\"([\w.\-]+)\"\s*>(.*?)</parameter>", re.S)
_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_MARKUP_HINT = re.compile(r"<\|tool_call>|<tool_call\|>|<invoke\s+name=|<function_calls>|\"(?:tool_name|name)\"\s*:\s*\"[\w.\-]+\"\s*,\s*\"(?:input|arguments|parameters)\"")


def _loose_json(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        fixed = body.replace('<|"|>', '"')
        fixed = re.sub(r'([{,]\s*)([A-Za-z_][\w]*)\s*:', r'\1"\2":', fixed)
        return json.loads(fixed)


def _param_value(raw: str) -> Any:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def parse_text_tool_calls(text: str) -> ParsedText | None:
    """본문에 툴 호출 표기가 있으면 파싱 결과를, 없으면 None을 돌려준다."""
    if not text or not _MARKUP_HINT.search(text):
        return None
    calls: list[ToolCall] = []
    try:
        for name, body in _GEMMA.findall(text):
            calls.append(ToolCall(name, _loose_json(body), source="text_parse"))
        for name, body in _INVOKE.findall(text):
            calls.append(ToolCall(name, {k: _param_value(v) for k, v in _PARAM.findall(body)}, source="text_parse"))
        if not calls:
            candidates = _JSON_BLOCK.findall(text) or re.findall(r"\{.*\}", text, re.S)
            for body in candidates:
                data = _loose_json(body)
                name = data.get("name") or data.get("tool_name")
                args = data.get("input") or data.get("arguments") or data.get("parameters") or {}
                if isinstance(args, str):
                    args = _loose_json(args)
                if name:
                    calls.append(ToolCall(str(name), dict(args), source="text_parse"))
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        return ParsedText([], f"본문 툴 호출을 파싱하지 못했습니다: {exc}")
    if not calls:
        return ParsedText([], "툴 호출 표기는 있지만 이름·인자를 찾지 못했습니다.")
    return ParsedText(calls)


ResponseHook = Callable[[LLMResponse], LLMResponse]


class InterceptingLLM:
    """응답을 가로채 바꾸는 래퍼. 파서 장애 재현 테스트(tool_calls를 비우고 원문을 본문에 넣기)에 쓴다."""

    def __init__(self, inner: LLMClient, hook: ResponseHook, times: int = 1) -> None:
        self.inner = inner
        self.hook = hook
        self.remaining = times

    def complete(self, **kwargs: Any) -> LLMResponse:
        response = self.inner.complete(**kwargs)
        if self.remaining > 0 and response.tool_calls:
            self.remaining -= 1
            return self.hook(response)
        return response


def tool_calls_to_text(response: LLMResponse) -> LLMResponse:
    """tool_use 블록을 지우고 Anthropic XML 표기 원문을 텍스트로 넣는다(파서 장애 재현)."""
    parts = []
    for call in response.tool_calls:
        params = "".join(f'<parameter name="{k}">{json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}</parameter>'
                         for k, v in call.input.items())
        parts.append(f'<function_calls><invoke name="{call.name}">{params}</invoke></function_calls>')
    text = "\n".join(parts)
    return LLMResponse([{"type": "text", "text": text}], [], text, "end_turn", response.usage, response.model)
