"""2단계(화면 없는 루프) 테스트용 가짜 툴: 계산기, 키-값 메모리, 항상 같은 결과, 항상 예외, 위험 툴."""

from __future__ import annotations

from typing import Any

from agent.core.tools import ASK_USER, FINISH, ToolRegistry, ToolSpec, obj_schema


class FakeEnv:
    def __init__(self) -> None:
        self.memory: dict[str, Any] = {}
        self.deleted = False
        self.status_calls = 0

    def registry(self) -> ToolRegistry:
        def add(args: dict[str, Any]) -> str:
            return f"{args['a']} + {args['b']} = {args['a'] + args['b']}"

        def memory_set(args: dict[str, Any]) -> str:
            self.memory[args["key"]] = args["value"]
            return f"저장함: {args['key']}={args['value']}"

        def memory_get(args: dict[str, Any]) -> str:
            return f"{args['key']}={self.memory.get(args['key'])}"

        def check_status(args: dict[str, Any]) -> str:
            self.status_calls += 1
            return "상태: 처리 중"  # 항상 같은 결과

        def flaky(args: dict[str, Any]) -> str:
            raise RuntimeError("외부 서비스 응답 없음")

        def delete_all(args: dict[str, Any]) -> str:
            self.deleted = True
            return "모두 삭제함"

        num = {"type": "number"}
        return ToolRegistry([
            ToolSpec("add", "두 수를 더한다.", obj_schema({"a": num, "b": num}, ["a", "b"]), add),
            ToolSpec("memory_set", "키-값을 저장한다.", obj_schema({"key": {"type": "string"}, "value": {}}, ["key", "value"]), memory_set),
            ToolSpec("memory_get", "키의 값을 읽는다.", obj_schema({"key": {"type": "string"}}, ["key"]), memory_get),
            ToolSpec("check_status", "작업 상태를 확인한다.", obj_schema({}), check_status),
            ToolSpec("flaky", "외부 서비스를 호출한다.", obj_schema({}), flaky),
            ToolSpec("delete_all", "모든 데이터를 삭제한다.", obj_schema({}), delete_all, risk="delete"),
            FINISH,
            ASK_USER,
        ])
