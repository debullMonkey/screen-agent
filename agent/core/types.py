"""에이전트 루프 공통 타입: 종료 사유, 예산, 툴 호출, 실행 결과."""

from __future__ import annotations

import enum
import math
from dataclasses import asdict, dataclass, field
from typing import Any


class StopReason(str, enum.Enum):
    """Run이 끝난 이유. 계획서의 10개 + Claude 전용 2개(refusal, api_error).

    인프라 장애를 모델 문제로 오해하지 않도록 원인별로 나눈다.
    """

    SUCCESS = "success"
    NEED_HUMAN = "need_human"
    MAX_STEPS = "max_steps"
    TIMEOUT = "timeout"
    TOKEN_BUDGET = "token_budget"
    STAGNATION = "stagnation"
    TOO_MANY_ERRORS = "too_many_errors"
    NO_ACTION = "no_action"
    VERIFY_FAILED = "verify_failed"
    PARSE_ERROR = "parse_error"
    # Claude 적용 시 추가: 모델 안전 분류기 거절 / SDK 재시도 후에도 실패한 API 호출(인프라)
    REFUSAL = "refusal"
    API_ERROR = "api_error"


@dataclass(frozen=True)
class Budget:
    """계획서 2단계 기본값: 스텝 12, 180초, 60,000토큰, 연속 에러 3, 반복 2, 재촉 1, 검증 재시도 1.

    - 스텝: 실행한 툴 호출 수(통제 툴 포함). API 모드는 병렬 호출을 끄므로 LLM 호출 수와 같다.
    - 토큰: 새로 처리한 토큰 = input + cache_creation + output (캐시 읽기는 별도 기록).
    - 반복: 같은 (행동 + 관찰)이 max_repeats회면 경고, 그보다 많으면 stagnation.
    """

    max_steps: int = 12
    max_seconds: float = 180.0
    max_tokens: int = 60_000
    max_consecutive_errors: int = 3
    max_repeats: int = 2
    max_nudges: int = 1
    max_verify_retries: int = 1


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    id: str = ""
    source: str = "tool_use"  # tool_use | text_parse (서버가 본문에서 파싱)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "input": self.input, "source": self.source}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @property
    def new_tokens(self) -> int:
        """예산에 넣는 토큰: 캐시에서 읽지 않고 새로 처리한 입력 + 출력."""
        return self.input_tokens + self.cache_creation_input_tokens + self.output_tokens

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.cache_creation_input_tokens += other.cache_creation_input_tokens

    @property
    def cache_hit_rate(self) -> float | None:
        total_in = self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens
        if total_in == 0:
            return None
        return self.cache_read_input_tokens / total_in


@dataclass
class HumanRequest:
    """need_human 종료 시 사람에게 넘기는 내용. kind=approval(위험 행동) | question(ask_user)."""

    kind: str
    message: str
    category: str | None = None  # payment | delete | send
    call: dict[str, Any] | None = None
    target: str | None = None  # 위험 요소 라벨 등
    approvable: bool = False


@dataclass
class RunResult:
    run_id: str
    task: str
    stop_reason: StopReason
    detail: str = ""
    result: str | None = None
    evidence: str | None = None
    verified: bool = False
    steps: int = 0
    llm_calls: int = 0
    usage: Usage = field(default_factory=Usage)
    seconds: float = 0.0
    errors: int = 0
    parse_errors: int = 0
    nudges: int = 0
    verify_failures: int = 0
    stagnation_warnings: int = 0
    recall_calls: int = 0
    human_request: HumanRequest | None = None
    final_url: str | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def outcome(self) -> str:
        """평가용 결과 라벨. ask_user로 멈춘 need_human은 'ask_user'로 구분한다."""
        if self.stop_reason is StopReason.NEED_HUMAN and self.human_request and self.human_request.kind == "question":
            return "ask_user"
        return self.stop_reason.value

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stop_reason"] = self.stop_reason.value
        data["outcome"] = self.outcome
        data["usage"]["new_tokens"] = self.usage.new_tokens
        data["usage"]["cache_hit_rate"] = self.usage.cache_hit_rate
        return data


def estimate_tokens(text: str) -> int:
    """오프라인 토큰 추정치. 한글은 글자당 약 1토큰(UTF-8 3바이트), 영문은 3~4글자당 1토큰.

    정확한 값이 필요하면 Claude API의 count_tokens를 쓴다. 이 값은 예산 임계치 판단용이다.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text.encode("utf-8")) / 3))
