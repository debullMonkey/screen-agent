"""툴 정의·레지스트리·Artifact 저장소·통제 툴(finish, ask_user, recall_artifact)."""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


class ToolError(Exception):
    """모델에게 그대로 돌려줄 수 있는 툴 실행 오류(is_error 관찰값이 된다)."""


@dataclass
class ToolResult:
    text: str
    is_error: bool = False
    images: list[bytes] = field(default_factory=list)  # PNG 바이트 (Set-of-Mark 스크린샷 등)
    meta: dict[str, Any] = field(default_factory=dict)  # screen_changed, url, state_hash 등


Handler = Callable[[dict[str, Any]], "ToolResult | str"]


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler | None = None
    kind: str = "action"  # action | control
    risk: str | None = None  # 정적 위험 분류(payment|delete|send). 예: delete_all 테스트 툴
    offloadable: bool = False  # 관찰값이 1,000토큰을 넘으면 Artifact로 내보낼지

    def to_anthropic(self, strict: bool = True) -> dict[str, Any]:
        tool: dict[str, Any] = {"name": self.name, "description": self.description, "input_schema": self.input_schema}
        if strict:
            tool["strict"] = True
        return tool


def obj_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """strict tool use 규칙(additionalProperties: false, 숫자·길이 제약 없음)에 맞는 객체 스키마."""
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


class ToolRegistry:
    """노출 순서를 고정한 툴 묶음. 순서가 바뀌면 프롬프트 캐시가 깨지므로 등록 순서를 유지한다."""

    def __init__(self, specs: list[ToolSpec] | None = None) -> None:
        self._specs: dict[str, ToolSpec] = {}
        for spec in specs or []:
            self.add(spec)

    def add(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"duplicate tool: {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return list(self._specs)

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def to_anthropic(self, strict: bool = True) -> list[dict[str, Any]]:
        return [spec.to_anthropic(strict) for spec in self._specs.values()]

    def __contains__(self, name: str) -> bool:
        return name in self._specs

    def __len__(self) -> int:
        return len(self._specs)


class ArtifactStore(Protocol):
    def put(self, kind: str, content: str, run_id: str | None = None) -> str: ...

    def get(self, artifact_id: str) -> str | None: ...


class MemoryArtifactStore:
    """프로세스 메모리 Artifact 저장소(테스트·MCP 단독 실행용). 세션 모드는 SQLite 저장소를 쓴다."""

    def __init__(self, prefix: str = "a") -> None:
        self._items: dict[str, str] = {}
        self._counter = itertools.count(1)
        self._prefix = prefix
        self._lock = threading.Lock()

    def put(self, kind: str, content: str, run_id: str | None = None) -> str:
        with self._lock:
            artifact_id = f"{self._prefix}{next(self._counter)}"
            self._items[artifact_id] = content
        return artifact_id

    def get(self, artifact_id: str) -> str | None:
        return self._items.get(artifact_id)


# ---------------- 통제 툴 ----------------

FINISH = ToolSpec(
    name="finish",
    description=(
        "요청한 작업을 실제로 끝냈을 때만 호출한다. result에는 사용자에게 줄 최종 답(읽기 작업이면 찾은 값 그대로), "
        "evidence에는 완료를 확인한 화면 근거(보인 문구, 장바구니 내용 등)를 쓴다. 서버가 검증기로 확인하며, "
        "검증에 실패하면 실패 사유가 관찰값으로 돌아오니 화면을 다시 확인하고 고친 뒤 다시 호출한다. "
        "작업을 할 수 없거나 사용자 선택이 필요하면 finish 대신 ask_user를 호출한다."
    ),
    input_schema=obj_schema(
        {
            "result": {"type": "string", "description": "사용자에게 전달할 최종 결과"},
            "evidence": {"type": "string", "description": "완료를 확인한 화면 근거"},
        },
        ["result", "evidence"],
    ),
    kind="control",
)

ASK_USER = ToolSpec(
    name="ask_user",
    description=(
        "사용자 확인이 필요할 때 호출하고 Run을 멈춘다. 요청 대상이 화면에 없을 때(예: 없는 요금제), 버튼이 반응하지 않을 때, "
        "선택지가 여러 개라 사용자가 골라야 할 때 쓴다. question에는 무엇을 확인했고 무엇을 물어보는지 한국어로 쓴다."
    ),
    input_schema=obj_schema({"question": {"type": "string", "description": "사용자에게 할 질문"}}, ["question"]),
    kind="control",
)

RECALL_ARTIFACT = ToolSpec(
    name="recall_artifact",
    description=(
        "관찰값이 길어 저장된 원본(artifact:ID)이나 이전 Run 요약에 남은 근거 원문을 다시 읽는다. "
        "요약에 없는 세부 수치·문구를 다시 확인해야 할 때만 호출한다. offset으로 이어 읽는다."
    ),
    input_schema=obj_schema(
        {
            "artifact_id": {"type": "string", "description": "예: a3"},
            "offset": {"type": "integer", "description": "읽기 시작 위치(문자). 기본 0"},
        },
        ["artifact_id"],
    ),
    kind="control",
)

CONTROL_TOOLS = (FINISH, ASK_USER)
