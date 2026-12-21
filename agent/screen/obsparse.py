"""관찰값 텍스트에서 요소 줄을 읽는 도우미 (오라클 시나리오·테스트·툴 호출 회귀 평가용)."""

from __future__ import annotations

import re
from dataclasses import dataclass

LINE = re.compile(r"^\[(\d+)\] (\S+) '(.*?)'(.*)$")


@dataclass
class ElementLine:
    id: int
    role: str
    label: str
    rest: str

    @property
    def context(self) -> str:
        match = re.search(r"@(.+?)(?: \(|$)", self.rest)
        return match.group(1).strip() if match else ""

    @property
    def checked(self) -> bool | None:
        if "(checked)" in self.rest:
            return True
        if "(unchecked)" in self.rest:
            return False
        return None


def parse_elements(text: str) -> list[ElementLine]:
    out = []
    for raw in text.splitlines():
        match = LINE.match(raw.strip())
        if match:
            out.append(ElementLine(int(match.group(1)), match.group(2), match.group(3), match.group(4)))
    return out


def pick(text: str, label: str, *, context: str | None = None, role: str | None = None, exact: bool = False) -> int:
    """라벨(부분 일치)·소속·종류로 요소 번호를 고른다. 없으면 LookupError."""
    for el in parse_elements(text):
        if role and el.role != role:
            continue
        if exact and el.label != label:
            continue
        if not exact and label not in el.label:
            continue
        if context and context not in el.context:
            continue
        return el.id
    raise LookupError(f"요소 없음: label={label!r} context={context!r} role={role!r}")
