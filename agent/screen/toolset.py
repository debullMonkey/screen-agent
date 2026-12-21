"""화면 툴 정의. API 모드(AgentLoop)와 Claude Code 모드(MCP 서버)가 같은 정의를 쓴다.

화면 작업 중에는 화면 툴 7개와 통제 툴(finish, ask_user, 세션 모드면 recall_artifact)만 노출한다.
"""

from __future__ import annotations

from typing import Any

from ..core.tools import ASK_USER, FINISH, RECALL_ARTIFACT, ToolRegistry, ToolResult, ToolSpec, obj_schema
from .web import WebScreen

SCREEN_TOOL_DOCS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "observe": (
        "현재 화면에 보이는 상호작용 요소 목록을 번호와 함께 본다. 작업을 시작할 때, 또는 화면이 어떤지 다시 확인할 때 호출한다. "
        "요소 목록만으로 판단이 어려우면(아이콘만 있는 버튼 등) screenshot=true로 번호가 그려진 화면 이미지도 받는다.",
        {"screenshot": {"type": "boolean", "description": "번호를 그린 화면 이미지(Set-of-Mark)도 받을지. 기본 false"}},
        [],
    ),
    "goto": (
        "주소로 직접 이동한다. 허용 목록 안의 주소만 갈 수 있고, 상대 경로(예: cart.html)도 된다. 링크를 찾을 수 있으면 click_element를 우선 쓴다.",
        {"url": {"type": "string", "description": "이동할 주소"}},
        ["url"],
    ),
    "click_element": (
        "가장 최근 목록의 번호로 요소를 클릭한다(버튼, 링크, 체크박스, 라디오, 메뉴). 결과로 화면 변화 여부와 새 요소 목록을 받는다.",
        {"element": {"type": "integer", "description": "클릭할 요소 번호"}},
        ["element"],
    ),
    "type_text": (
        "번호로 고른 입력란에 글자를 입력한다(기존 내용은 지운다). select 요소면 보이는 옵션 이름을 text로 준다. "
        "submit=true면 입력 후 Enter를 누른다.",
        {
            "element": {"type": "integer", "description": "입력란 번호"},
            "text": {"type": "string", "description": "입력할 글자(그대로 입력됨)"},
            "submit": {"type": "boolean", "description": "입력 후 Enter. 기본 false"},
        },
        ["element", "text"],
    ),
    "scroll": (
        "화면을 스크롤한다. 찾는 요소가 목록에 없고 '화면 밖 요소: 아래 N개'가 보이면 down으로 내려 본다.",
        {"direction": {"type": "string", "enum": ["down", "up", "top", "bottom"], "description": "방향. 기본 down"}},
        [],
    ),
    "read_text": (
        "페이지(또는 번호로 고른 요소)의 보이는 글자를 읽는다. 가격·안내 문구·주문 번호처럼 내용을 확인해야 할 때 호출한다.",
        {"element": {"type": "integer", "description": "읽을 요소 번호. 생략하면 페이지 전체"}},
        [],
    ),
    "find_element": (
        "설명으로 요소를 찾는다. iframe과 shadow DOM 안까지, 목록 상한(60개)과 무관하게 전체를 검색해 번호를 붙여 준다. "
        "scroll과 메뉴 열기로도 목록에 안 보일 때 호출한다.",
        {"description": {"type": "string", "description": "찾을 요소 설명(예: '쿠폰 받기 버튼')"}},
        ["description"],
    ),
}

SCREEN_TOOL_NAMES = tuple(SCREEN_TOOL_DOCS)


def screen_handlers(screen: WebScreen) -> dict[str, Any]:
    def observe(args: dict[str, Any]) -> ToolResult:
        obs = screen.observe()
        images = [screen.screenshot_som()] if args.get("screenshot") else []
        return ToolResult(obs.text, images=images, meta={"url": obs.url})

    return {
        "observe": observe,
        "goto": lambda a: screen.goto(a["url"]),
        "click_element": lambda a: screen.click_element(int(a["element"])),
        "type_text": lambda a: screen.type_text(int(a["element"]), a["text"], bool(a.get("submit", False))),
        "scroll": lambda a: screen.scroll(a.get("direction", "down")),
        "read_text": lambda a: screen.read_text(a.get("element")),
        "find_element": lambda a: screen.find_element(a["description"]),
    }


def build_screen_registry(screen: WebScreen, include_recall: bool = False) -> ToolRegistry:
    handlers = screen_handlers(screen)
    specs = [
        ToolSpec(name, desc, obj_schema(props, required), handlers[name], offloadable=(name == "read_text"))
        for name, (desc, props, required) in SCREEN_TOOL_DOCS.items()
    ]
    specs.extend([FINISH, ASK_USER])
    if include_recall:
        specs.append(RECALL_ARTIFACT)
    return ToolRegistry(specs)
