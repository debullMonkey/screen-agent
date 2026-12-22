"""가드 우회 회귀 테스트: 긴 라벨·정보성 낱말·aria-label·새 창·서버 리다이렉트."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent.core.guard import ApprovalRequired, ElementFacts, Guard, classify_label
from agent.core.tools import ToolError
from agent.screen.obsparse import pick


@pytest.mark.parametrize("label, expected", [
    ("결제하기", "payment"),
    ("Plus 연간 요금제 588,000원 지금 바로 결제하기", "payment"),
    ("약관 안내 확인하고 결제하기", "payment"),
    ("결제하시겠습니까?", "payment"),
    ("Order now", "payment"),
    ("Place your order", "payment"),
    ("선택한 파일 12개를 휴지통에서 완전히 삭제", "delete"),
    ("해지 방법", None),
    ("환불 규정", None),
    ("결제 내역 보기", None),
    ("결제 수단은 무엇인가요?", None),
    ("장바구니 담기", None),
])
def test_label_classification(label, expected):
    assert classify_label(label, "button") == expected


def test_value_controls_are_not_actions():
    assert classify_label("연간 결제 (20% 할인)", "radio") is None


def test_visible_text_is_checked_even_if_aria_label_differs():
    decision = Guard().check_click(ElementFacts(role="button", label="계속", visible_text="삭제"))
    assert not decision.allowed and decision.category == "delete" and decision.target == "삭제"


def test_any_button_on_checkout_page_requires_human():
    el = ElementFacts(role="button", label="확인", page_url="http://127.0.0.1/checkout.html")
    assert Guard().check_click(el).category == "payment"


@pytest.fixture
def hop():
    """127.0.0.1은 허용, localhost는 허용 목록 밖. 밖으로 간 요청이 실제로 도착했는지 기록한다."""
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            host = self.headers["Host"].split(":")[0]
            hits.append(host + self.path)
            port = self.server.server_address[1]
            location = {"/out": f"http://localhost:{port}/leak", "/two": "/out", "/in": "/done"}.get(self.path)
            if location:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            links = "".join(f'<a href="{href}" {extra}>{name}</a> ' for name, href, extra in (
                ("밖", "/out", ""), ("두번", "/two", ""), ("안", "/in", ""), ("프레임", "/frame", ""),
                ("새창밖", "/out", "target=_blank"), ("새창안", "/done", "target=_blank"),
                ("새창계산", "/checkout", "target=_blank")))
            body = ('<iframe src="/out"></iframe>' if self.path == "/frame" else f"<h1>{self.path}</h1>{links}").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()
    server.server_close()


@pytest.fixture
def strict_screen(browser):
    from agent.screen.web import WebScreen

    web = WebScreen(guard=Guard(["127.0.0.1"]), browser=browser).start()
    yield web
    web.close()


@pytest.mark.browser
@pytest.mark.parametrize("label", ["밖", "두번", "새창밖"])
def test_redirect_outside_is_blocked_before_request(strict_screen, hop, label):
    base, hits = hop
    text = strict_screen.goto(base + "/").text
    with pytest.raises(ToolError, match="막았습니다"):
        strict_screen.click_element(pick(text, label))
    assert not any(h.startswith("localhost") for h in hits)
    assert strict_screen.current_url() == base + "/"  # 오류 화면에 남지 않고 원래 화면으로 돌아온다


@pytest.mark.browser
def test_goto_and_iframe_redirects_are_blocked(strict_screen, hop):
    base, hits = hop
    text = strict_screen.goto(base + "/").text
    with pytest.raises(ToolError, match="막았습니다"):
        strict_screen.goto(base + "/two")
    text = strict_screen.observe().text
    strict_screen.click_element(pick(text, "프레임"))
    assert not any(h.startswith("localhost") for h in hits)


@pytest.mark.browser
def test_allowed_redirect_and_new_window_still_work(strict_screen, hop):
    base, _hits = hop
    text = strict_screen.goto(base + "/").text
    strict_screen.click_element(pick(text, "안"))
    assert strict_screen.current_url() == base + "/done"
    text = strict_screen.goto(base + "/").text
    strict_screen.click_element(pick(text, "새창안"))
    assert strict_screen.current_url() == base + "/done"  # 새 창 대신 본 탭에서 열린다


@pytest.mark.browser
def test_checkout_in_new_window_requires_human(strict_screen, hop):
    base, hits = hop
    text = strict_screen.goto(base + "/").text
    with pytest.raises(ApprovalRequired):
        strict_screen.click_element(pick(text, "새창계산"))
    assert "127.0.0.1/checkout" not in hits


def test_human_can_continue_in_browser_between_tool_calls():
    """툴 호출이 없는 동안에도 창에서 일어난 이동이 처리된다(결제를 사람이 이어받는 상황)."""
    import asyncio
    import time

    from agent.mcp_server import HostBridge, McpConfig, ScreenHost
    from sandbox.server import SandboxServer
    from tests.conftest import run_async

    sandbox = SandboxServer().start()
    config = McpConfig(start_url=sandbox.url("/index.html"), headless=True, run_dir=None)
    bridge = HostBridge(lambda: ScreenHost(config))

    async def scenario():
        await bridge.submit(lambda h: h.start_task("시험"))
        await bridge.submit(lambda h: h.screen.page.evaluate(
            "() => { setTimeout(() => { location.href = '/checkout.html' }, 300) }"))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and "/checkout.html" not in sandbox.state.snapshot()["visits"]:
            await asyncio.sleep(0.1)

    try:
        run_async(scenario)
        assert "/checkout.html" in sandbox.state.snapshot()["visits"]
    finally:
        bridge.close()
        sandbox.stop()
