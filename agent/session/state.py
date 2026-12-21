"""세션 상태(SessionState)와 Run 요약(RunSummary).

- Session과 Run을 나눈다. Run의 툴 기록 원문은 남기지 않고 요약(결과·사실·실패한 시도·남은 일)만 세션에 남긴다.
- 확정된 제약은 지우지 않는다(추가만). 결정은 키별로 덮어쓴다(번복 시 최신 값만 현재 결정).
- 직렬화는 키 정렬 JSON으로 고정해 같은 상태면 같은 바이트가 되게 한다(프롬프트 캐시).
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SessionState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = ""
    constraints: list[str] = Field(default_factory=list)
    decisions: dict[str, str] = Field(default_factory=dict)
    entities: dict[str, str] = Field(default_factory=dict)
    open_items: list[str] = Field(default_factory=list)
    failed_attempts: list[str] = Field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def from_json(text: str | None) -> "SessionState":
        return SessionState.model_validate_json(text) if text else SessionState()

    def apply(self, update: "StateUpdate") -> list[str]:
        """갱신을 반영하고 변경 내역을 돌려준다. 제약 삭제 요청은 받지 않는다(StateUpdate에 삭제 필드가 없음)."""
        changes: list[str] = []
        if update.goal and update.goal != self.goal:
            changes.append(f"goal: {self.goal!r} → {update.goal!r}")
            self.goal = update.goal
        for item in update.add_constraints:
            item = item.strip()
            if item and item not in self.constraints:
                self.constraints.append(item)
                changes.append(f"+constraint {item!r}")
        for key, value in update.decisions.items():
            key, value = key.strip(), value.strip()
            if key and self.decisions.get(key) != value:
                before = self.decisions.get(key)
                self.decisions[key] = value
                changes.append(f"decision {key}: {before!r} → {value!r}")
        for key, value in update.entities.items():
            if key.strip() and self.entities.get(key) != value:
                self.entities[key.strip()] = value
                changes.append(f"entity {key}")
        if update.open_items is not None and update.open_items != self.open_items:
            self.open_items = list(dict.fromkeys(i for i in update.open_items if i.strip()))
            changes.append("open_items 교체")
        for item in update.add_failed_attempts:
            if item and item not in self.failed_attempts:
                self.failed_attempts.append(item)
                changes.append(f"+failed {item[:40]!r}")
        self.failed_attempts = self.failed_attempts[-20:]
        return changes


class StateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str | None = None
    add_constraints: list[str] = Field(default_factory=list)
    decisions: dict[str, str] = Field(default_factory=dict)
    entities: dict[str, str] = Field(default_factory=dict)
    open_items: list[str] | None = None
    add_failed_attempts: list[str] = Field(default_factory=list)


class RunSummary(BaseModel):
    """세션에 남기는 Run의 전부: 결과, 확인한 사실, 실패한 시도, 남은 일."""

    run_id: str
    request: str
    stop_reason: str
    result: str | None = None
    facts: list[str] = Field(default_factory=list)
    failed_attempts: list[str] = Field(default_factory=list)
    remaining: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)  # Run 중 저장한 긴 관찰값 (recall_artifact로 다시 읽음)

    def to_text(self, message: str) -> str:
        """세션 대화에 남기는 에이전트 턴: 사용자에게 한 말 + Run 요약. 툴 기록 원문은 남기지 않는다."""
        lines = [message]
        if self.artifacts:
            lines.append("자료: " + ", ".join(self.artifacts))
        if self.facts:
            lines.append("근거: " + " / ".join(self.facts))
        if self.failed_attempts:
            lines.append("실패한 시도: " + " / ".join(self.failed_attempts))
        if self.remaining:
            lines.append("남은 일: " + " / ".join(self.remaining))
        return "\n".join(lines)

    @staticmethod
    def from_result(result: Any, request: str, artifacts: list[str] | None = None) -> "RunSummary":
        facts = [f for f in (result.evidence, f"마지막 주소 {result.final_url}" if result.final_url else None) if f]
        failed = [f"{a['tool']}({json.dumps(a.get('input', {}), ensure_ascii=False)[:80]}) 실패"
                  for a in result.actions if a.get("is_error")]
        if result.verify_failures:
            failed.append(f"검증 실패 {result.verify_failures}회")
        remaining: list[str] = []
        if result.stop_reason.value != "success":
            human = result.human_request
            remaining.append(f"{request} — {result.outcome}: {human.message if human else result.detail}"[:200])
        return RunSummary(run_id=result.run_id, request=request, stop_reason=result.outcome, result=result.result,
                          facts=facts, failed_attempts=failed[:5], remaining=remaining, artifacts=list(artifacts or []))
