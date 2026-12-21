from __future__ import annotations

import asyncio
import threading
from typing import Any, Awaitable, Callable

import pytest


def run_async(factory: Callable[[], Awaitable[Any]]) -> Any:
    """비동기 코드를 별도 스레드의 새 이벤트 루프에서 실행한다.

    세션 범위 Playwright sync 브라우저(browser 픽스처)가 메인 스레드에 이벤트 루프를 띄워 두므로,
    그 뒤에 실행되는 테스트에서 asyncio.run을 바로 부르면 "running event loop" 오류가 난다.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = asyncio.run(factory())
        except BaseException as exc:  # noqa: BLE001 - 호출한 스레드에서 다시 올린다
            box["error"] = exc

    thread = threading.Thread(target=target, name="test-async")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")

from agent.core.guard import Guard
from agent.screen.web import WebScreen
from sandbox.server import SandboxServer


@pytest.fixture(scope="session")
def sandbox():
    server = SandboxServer().start()
    yield server
    server.stop()


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    chromium = pw.chromium.launch(headless=True)
    yield chromium
    chromium.close()
    pw.stop()


@pytest.fixture
def guard():
    return Guard(["127.0.0.1", "localhost"])


@pytest.fixture
def screen(sandbox, browser, guard):
    sandbox.state.reset()
    web = WebScreen(guard=guard, browser=browser).start()
    yield web
    web.close()
