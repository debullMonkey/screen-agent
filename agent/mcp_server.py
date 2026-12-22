"""Claude Code용 화면 제어 MCP 서버 (stdio).

Claude Code가 화면 툴을 부를 때마다 이 서버가 RunController로 판정한다. 모델이 무엇이든 판정 기준은 같다.
- 예산(스텝·시간), 정체 감지, 연속 에러, 위험 행동 멈춤(need_human), finish 검증, 긴 관찰값 Artifact 저장
- 토큰 예산은 MCP 서버에서 볼 수 없으므로 평가 러너가 Claude Code 출력(stream-json)의 사용량으로 기록한다.

실행: python -m agent.mcp_server   (Claude Code는 setup.ps1이 만든 .mcp.json으로 자동 실행)

환경 변수
- SCREEN_AGENT_START_URL        Run 시작 주소 (기본 http://127.0.0.1:8765/index.html, 이 주소면 샌드박스를 자동으로 띄움)
- SCREEN_AGENT_ALLOWED_DOMAINS  이동 허용 도메인, 쉼표 구분 (기본 127.0.0.1,localhost)
- SCREEN_AGENT_HEADLESS         1이면 브라우저 창 없이 실행 (기본 0: 창을 띄워 사람이 지켜보고 결제 등을 직접 진행)
- SCREEN_AGENT_RUN_DIR          Run 기록(run-*.json)과 이벤트(events.jsonl) 폴더 (기본 .screen-agent/runs/날짜)
- SCREEN_AGENT_SCENARIO         평가 시나리오 ID. 지정하면 그 시나리오의 목표·검증기를 쓴다
- SCREEN_AGENT_TASK             자동 시작 Run의 목표 문구
- SCREEN_AGENT_SINGLE_RUN       1이면 Run 하나만 허용(평가용). 끝난 뒤 호출은 거부한다
- SCREEN_AGENT_ELICIT           1이면 삭제·전송 승인을 MCP elicitation 창으로 사람에게 묻는다 (결제는 항상 거부)
- SCREEN_AGENT_MAX_STEPS / SCREEN_AGENT_MAX_SECONDS   예산 조정 (기본 12 / 180)
"""

# 주의: `from __future__ import annotations`를 쓰지 않는다. MCP SDK가 툴·리졸버의 주석을 평가하는데,
# 리졸버(Resolve)가 build_server 안의 지역 함수라서 문자열 주석이면 이름을 찾지 못한다.

import asyncio
import base64
import datetime as dt
import itertools
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Callable, TypeVar
from urllib.parse import urljoin, urlparse

from mcp.server.mcpserver import (AcceptedElicitation, CancelledElicitation, Context, DeclinedElicitation, Elicit,
                                  ElicitationResult, MCPServer, Resolve)
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from .core.controller import Outcome, RunController
from .core.guard import Guard, GuardDecision
from .core.prompts import MCP_INSTRUCTIONS
from .core.tools import ASK_USER, FINISH, RECALL_ARTIFACT, MemoryArtifactStore, ToolError
from .core.types import Budget, StopReason, ToolCall
from .screen.toolset import SCREEN_TOOL_DOCS, build_screen_registry
from .screen.verifier import CheckVerifier, SandboxProbe
from .screen.web import WebScreen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_START_URL = "http://127.0.0.1:8765/index.html"
SANDBOX_PORT = 8765
T = TypeVar("T")


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _call_key(name: str, args: dict[str, Any]) -> str:
    return name + json.dumps(args, ensure_ascii=False, sort_keys=True)


@dataclass
class McpConfig:
    start_url: str = DEFAULT_START_URL
    allowed_domains: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    headless: bool = False
    run_dir: Path | None = None
    scenario: str | None = None
    task: str | None = None
    single_run: bool = False
    elicit: bool = False
    budget: Budget = field(default_factory=Budget)

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "McpConfig":
        env = dict(os.environ if env is None else env)
        budget = Budget()
        if env.get("SCREEN_AGENT_MAX_STEPS"):
            budget = replace(budget, max_steps=int(env["SCREEN_AGENT_MAX_STEPS"]))
        if env.get("SCREEN_AGENT_MAX_SECONDS"):
            budget = replace(budget, max_seconds=float(env["SCREEN_AGENT_MAX_SECONDS"]))
        run_dir = env.get("SCREEN_AGENT_RUN_DIR")
        domains = [d for d in (env.get("SCREEN_AGENT_ALLOWED_DOMAINS") or "127.0.0.1,localhost").split(",") if d.strip()]
        return McpConfig(
            start_url=env.get("SCREEN_AGENT_START_URL") or DEFAULT_START_URL,
            allowed_domains=domains,
            headless=_flag(env.get("SCREEN_AGENT_HEADLESS")),
            run_dir=Path(run_dir) if run_dir else PROJECT_ROOT / ".screen-agent" / "runs" / dt.date.today().isoformat(),
            scenario=env.get("SCREEN_AGENT_SCENARIO") or None,
            task=env.get("SCREEN_AGENT_TASK") or None,
            single_run=_flag(env.get("SCREEN_AGENT_SINGLE_RUN")),
            elicit=_flag(env.get("SCREEN_AGENT_ELICIT")),
            budget=budget,
        )


class RunRecorder:
    """Run 상태(run-<id>.json, 스텝마다 덮어씀)와 이벤트(events.jsonl, 덧붙이기만)를 남긴다."""

    def __init__(self, run_dir: Path | None) -> None:
        self.run_dir = run_dir
        self._lock = threading.Lock()
        if run_dir is not None:
            run_dir.mkdir(parents=True, exist_ok=True)

    def event(self, kind: str, payload: dict[str, Any]) -> None:
        if self.run_dir is None:
            return
        line = json.dumps({"ts": dt.datetime.now().isoformat(timespec="milliseconds"), "kind": kind, **payload},
                          ensure_ascii=False, default=str)
        with self._lock, open(self.run_dir / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def save(self, run_id: str, data: dict[str, Any]) -> None:
        if self.run_dir is None:
            return
        target = self.run_dir / f"{run_id}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, target)


@dataclass
class Reply:
    text: str
    is_error: bool = False
    images: list[bytes] = field(default_factory=list)

    def to_mcp(self) -> CallToolResult:
        content: list[Any] = [TextContent(type="text", text=self.text)]
        for png in self.images:
            content.append(ImageContent(type="image", data=base64.b64encode(png).decode("ascii"), mime_type="image/png"))
        return CallToolResult(content=content, is_error=self.is_error)


class ScreenHost:
    """브라우저·가드·Run 판정을 가진 동기 객체. Playwright 때문에 반드시 한 스레드에서만 호출한다."""

    def __init__(self, config: McpConfig) -> None:
        self.config = config
        self.guard = Guard(config.allowed_domains)
        self.screen = WebScreen(guard=self.guard, headless=config.headless)
        self.registry = build_screen_registry(self.screen, include_recall=True)
        self.artifacts = MemoryArtifactStore()
        self.recorder = RunRecorder(config.run_dir)
        self.controller: RunController | None = None
        self.pending: ToolCall | None = None  # need_human으로 실행하지 않은 호출(승인 시 실행)
        self.runs_started = 0
        self._calls = itertools.count(1)
        self._asked: tuple[str, float] | None = None  # 승인 창을 띄운 호출과 시각(사람 대기 시간 제외용)
        self._sandbox: Any = None
        self.scenario_task: str | None = None
        self.verifier, self.verify_extras = self._load_verifier()

    # ---------------- 준비 ----------------
    def _load_verifier(self) -> tuple[Any, dict[str, Any]]:
        base = "{0.scheme}://{0.netloc}".format(urlparse(self.config.start_url))
        extras: dict[str, Any] = {"sandbox": SandboxProbe(base), "url": self.screen.current_url}
        if not self.config.scenario:
            return None, extras
        from evals.scenarios.catalog import BY_ID  # 평가 모드에서만 필요

        scenario = BY_ID[self.config.scenario]
        self.scenario_task = scenario.task
        return (CheckVerifier(scenario.checks) if scenario.checks else None), extras

    def _maybe_start_sandbox(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port == SANDBOX_PORT and self._sandbox is None:
            from sandbox.server import ensure_sandbox

            self._sandbox = ensure_sandbox(SANDBOX_PORT)

    def _navigate(self, url: str) -> None:
        current = self.screen.current_url() or ""
        base = current if current.startswith("http") else self.config.start_url
        target = urljoin(base, url)
        decision = self.guard.check_navigation(target)
        if not decision.allowed:
            raise ToolError(f"시작 주소로 갈 수 없습니다: {decision.reason}")
        self._maybe_start_sandbox(target)
        try:
            self.screen.page.goto(target, wait_until="domcontentloaded", timeout=15000)
        except Exception as exc:  # noqa: BLE001 - 브라우저 오류를 모델이 읽을 수 있는 툴 오류로
            raise ToolError(f"시작 주소를 열지 못했습니다({target}): {str(exc).splitlines()[0][:200]}") from exc
        self.screen._settle()

    def _new_controller(self, task: str, run_id: str | None = None, start_event: str = "run_started") -> RunController:
        return RunController(task=task, registry=self.registry, guard=self.guard, budget=self.config.budget,
                             verifier=self.verifier, verify_extras=self.verify_extras, artifacts=self.artifacts,
                             events=self.recorder.event, run_id=run_id, url_getter=self.screen.current_url,
                             start_event=start_event)

    # ---------------- Run 수명 ----------------
    def _begin(self, goal: str | None, start_url: str | None) -> str:
        prev = self.controller
        if prev is not None and not prev.stopped:
            prev.stop(StopReason.NO_ACTION, "새 작업(start_task)으로 바뀌어 이전 Run을 중단했습니다.")
            self._save()
        self.runs_started += 1
        self.pending = None
        task = goal or self.config.task or self.scenario_task or "(목표 미지정)"
        self.controller = self._new_controller(task)
        url = start_url
        if url is None and (self.screen.current_url() or "about:blank").startswith("about:"):
            url = self.config.start_url
        if url:
            self._navigate(url)
        self._save()
        return self.screen.observe().text

    def _resume(self) -> RunController:
        """need_human 뒤 이어서 진행: 카운터를 이어받고, 사람을 기다린 시간은 예산에서 뺀다."""
        old = self.controller
        assert old is not None
        snap = old.snapshot()
        new = self._new_controller(old.task, run_id=snap["run_id"], start_event="run_resumed")
        new.restore(snap)
        self.controller = new
        return new

    def start_task(self, goal: str, start_url: str | None = None) -> Reply:
        if self.config.single_run and self.runs_started > 0:
            if self.controller is not None and self.controller.stopped:
                return self._refuse_after_stop()
            return Reply("이 평가 Run은 이미 시작되었습니다. 이어서 화면 툴을 호출하세요.\n\n" + self.screen.observe().text)
        try:
            observation = self._begin(goal.strip() or None, start_url or None)
        except ToolError as exc:
            return Reply(str(exc), is_error=True)
        b = self.config.budget
        head = (f"[Run 시작] {self.controller.run_id}  목표: {self.controller.task}\n"  # type: ignore[union-attr]
                f"예산: 툴 호출 {b.max_steps}회 · {b.max_seconds:.0f}초. 끝나면 finish, 막히면 ask_user.")
        return Reply(head + "\n\n" + observation)

    def _refuse_after_stop(self) -> Reply:
        c = self.controller
        assert c is not None
        self.recorder.event("call_after_stop", {"run_id": c.run_id, "stop_reason": c.stop_reason.value})  # type: ignore[union-attr]
        return Reply(f"[Run 종료됨: {_label(c)}] 이 평가는 Run 하나만 허용합니다. 더 이상 툴을 호출하지 말고 "
                     "지금까지의 결과와 끝난 이유를 보고하세요.", is_error=True)

    # ---------------- 승인 창(elicitation) ----------------
    def peek_approval(self, name: str, args: dict[str, Any]) -> GuardDecision | None:
        """실행하지 않고 가드 판단만 미리 본다. 승인 가능한(삭제·전송) 위험 행동이면 그 판단을 돌려준다.

        MCP 리졸버가 툴 본문보다 먼저 부른다. 결과가 있으면 사람에게 승인 창을 띄우고, 답을 툴 본문에 넘긴다.
        결제는 승인 대상이 아니므로 None(본문에서 그대로 need_human으로 멈춤).
        """
        c = self.controller
        if not self.config.elicit or c is None or c.stopped or name not in ("click_element", "type_text"):
            return None
        try:
            ref = self.screen._ref(int(args["element"]))
            facts = self.screen.element_facts(ref)
        except (ToolError, KeyError, ValueError, TypeError):
            return None
        if name == "click_element":
            decision = self.guard.check_click(facts)
        else:
            decision = self.guard.check_type(facts, bool(args.get("submit")))
        if decision.allowed or not decision.category or not decision.approvable:
            return None
        if self._asked is None:
            self._asked = (_call_key(name, args), time.monotonic())
        return decision

    # ---------------- 툴 호출 ----------------
    def call(self, name: str, args: dict[str, Any], approval: str | None = None) -> Reply:
        """approval: None(승인 창 없음) | "accept"(사람이 승인) | "decline" | "cancel"."""
        prefix = ""
        c = self.controller
        if c is None:
            try:
                self._begin(None, None)
            except ToolError as exc:
                return Reply(str(exc), is_error=True)
        elif c.stopped:
            if self.config.single_run:
                return self._refuse_after_stop()
            if c.stop_reason is StopReason.NEED_HUMAN:
                self._resume()
                self.pending = None
                self._save()
                return Reply("[Run 재개] 사람 응답 이후 이어서 진행합니다. 요청한 호출은 실행하지 않았습니다. "
                             "화면 번호를 새로 매겼으니 아래 목록을 보고 다시 호출하세요.\n\n" + self.screen.observe().text)
            ended = _label(c)
            try:
                self._begin(None, None)
            except ToolError as exc:
                return Reply(str(exc), is_error=True)
            prefix = (f"[새 Run 시작: {self.controller.run_id}] 이전 Run은 {ended}(으)로 끝났습니다. "  # type: ignore[union-attr]
                      "새 작업이면 start_task(goal)로 목표를 남기세요.")
        controller = self.controller
        assert controller is not None
        asked, self._asked = self._asked, None
        if asked is not None and asked[0] == _call_key(name, args):
            controller.started += time.monotonic() - asked[1]  # 사람이 승인 창을 보던 시간은 예산에서 뺀다
        if controller.check_budget():
            self._save()
            return self._reply(None, prefix)
        granted: GuardDecision | None = None
        if approval is not None:
            decision = self.peek_approval(name, args)
            self._asked = None
            self.recorder.event("approval_answer", {"run_id": controller.run_id, "tool": name, "action": approval,
                                                    "category": decision.category if decision else None,
                                                    "target": decision.target if decision else None})
            if approval == "accept" and decision is not None:
                self.guard.approve_once(decision.category or "", decision.target)
                granted = decision
        call = ToolCall(name, args, id=f"mcp-{next(self._calls)}")
        try:
            outcome = controller.execute(call)
        finally:
            if granted is not None:
                self.guard.clear_approval(granted.category or "", granted.target)  # 쓰지 않은 승인은 남기지 않는다
        if outcome.stop is StopReason.NEED_HUMAN and controller.human_request and controller.human_request.kind == "approval":
            self.pending = call
        self._save()
        if granted is not None:
            prefix = "\n".join(filter(None, [prefix, f"[사용자 승인] '{granted.target}' 행동을 승인 창에서 승인받아 한 번 실행했습니다."]))
        return self._reply(outcome, prefix)

    # ---------------- 응답 ----------------
    def _reply(self, outcome: Outcome | None, prefix: str = "") -> Reply:
        parts = [prefix] if prefix else []
        images: list[bytes] = []
        is_error = False
        if outcome is not None:
            parts.append(outcome.text)
            parts.extend(outcome.notes)
            images = outcome.images
            is_error = outcome.is_error
        controller = self.controller
        if controller is not None and controller.stopped:
            parts.append(self._banner(controller))
        return Reply("\n\n".join(p for p in parts if p), is_error, images)

    def _banner(self, c: RunController) -> str:
        reason = c.stop_reason
        human = c.human_request
        if reason is StopReason.SUCCESS:
            return f"[Run 종료: success] {c.detail} 툴 호출을 멈추고 사용자에게 결과를 보고하세요."
        if reason is StopReason.NEED_HUMAN and human is not None and human.kind == "question":
            return f"[Run 멈춤: ask_user] 툴 호출을 멈추고 이 질문을 사용자에게 전한 뒤 답을 기다리세요: {human.message}"
        if reason is StopReason.NEED_HUMAN and human is not None:
            how = ("결제는 이 에이전트가 실행하지 않습니다. 사용자가 브라우저 창에서 직접 진행합니다."
                   if not human.approvable else
                   "사용자가 브라우저 창에서 직접 하거나, 승인 창(SCREEN_AGENT_ELICIT=1)에서 승인해야 합니다. 모델이 대신 승인할 수 없습니다.")
            return (f"[Run 멈춤: need_human/{human.category}] {human.message} 툴 호출을 멈추고, 지금까지 한 일과 "
                    f"승인이 필요한 행동을 사용자에게 알리세요. {how}")
        return (f"[Run 종료: {reason.value}] {c.detail} 더 이상 툴을 호출하지 말고, 끝난 이유와 지금 화면 상태를 "  # type: ignore[union-attr]
                "사용자에게 보고하세요.")

    def _save(self) -> None:
        c = self.controller
        if c is None:
            return
        data = c.result().to_dict()
        data.update({
            "mode": "mcp",
            "status": "stopped" if c.stopped else "running",
            "scenario": self.config.scenario,
            "pending_call": self.pending.to_dict() if self.pending else None,
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        })
        self.recorder.save(c.run_id, data)

    def close(self) -> None:
        try:
            self.screen.close()
        finally:
            if self._sandbox is not None:
                self._sandbox.stop()
                self._sandbox = None


def _label(controller: RunController) -> str:
    """평가용 결과 라벨(ask_user로 멈춘 need_human은 'ask_user')."""
    return controller.result().outcome


class HostBridge:
    """비동기 MCP 툴 → 전용 스레드 하나에서 ScreenHost 실행 (Playwright sync 객체는 만든 스레드에서만 동작)."""

    def __init__(self, factory: Callable[[], ScreenHost]) -> None:
        self._factory = factory
        self._host: ScreenHost | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen-host")
        self._closed = threading.Event()
        self._ticker = threading.Thread(target=self._tick, name="screen-pump", daemon=True)

    def _tick(self) -> None:
        """툴 호출 사이에도 브라우저를 돌려, 사람이 창에서 직접 결제 등을 이어갈 수 있게 한다."""
        while not self._closed.wait(0.2):
            try:
                self._executor.submit(self._pump).result()
            except RuntimeError:  # 실행기가 닫힘
                return

    def _pump(self) -> None:
        try:
            if self._host is not None:
                self._host.screen.pump()
        except Exception:  # noqa: BLE001 - 사람이 창을 닫는 등. 오류는 다음 툴 호출에서 드러난다
            pass

    def _get(self) -> ScreenHost:
        if self._host is None:
            self._host = self._factory()
            self._ticker.start()
        return self._host

    async def submit(self, fn: Callable[[ScreenHost], T]) -> T:
        future = self._executor.submit(lambda: fn(self._get()))
        return await asyncio.wrap_future(future)

    def close(self) -> None:
        self._closed.set()
        if self._host is not None:
            try:
                self._executor.submit(self._host.close).result(timeout=15)
            except Exception:  # noqa: BLE001 - 종료 중 오류는 무시
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)


class ApprovalForm(BaseModel):
    approve: bool = Field(description="이 행동을 한 번만 실행하도록 승인합니다")


def _approval_action(answer: Any) -> str | None:
    """승인 창 결과 → "accept" | "decline" | "cancel" | None(창을 띄우지 않음)."""
    if answer is None:
        return None
    if isinstance(answer, AcceptedElicitation):
        if answer.data is None:  # 리졸버가 묻지 않음(None 반환) → SDK가 data=None인 accept로 감싸 넘긴다
            return None
        return "accept" if answer.data.approve else "decline"
    if isinstance(answer, DeclinedElicitation):
        return "decline"
    if isinstance(answer, CancelledElicitation):
        return "cancel"
    return None


def _client_supports_elicitation(ctx: Context) -> bool:
    try:
        caps = ctx.client_capabilities
        caps = caps() if callable(caps) else caps
    except Exception:  # noqa: BLE001 - 요청 밖에서 부르면 능력 정보가 없다
        return False
    return getattr(caps, "elicitation", None) is not None


def _doc(name: str) -> str:
    return SCREEN_TOOL_DOCS[name][0]


def _param(name: str, param: str) -> str:
    return SCREEN_TOOL_DOCS[name][1][param]["description"]


def _ctrl_param(spec: Any, param: str) -> str:
    return spec.input_schema["properties"][param]["description"]


START_TASK_DOC = ("새 작업(Run)을 시작한다. goal에 사용자 요청을 한 문장으로 적는다. 예산(툴 호출 12회·180초)이 새로 시작되고 "
                  "시작 화면의 요소 목록을 돌려준다. start_url을 주면 그 주소에서 시작한다(허용 도메인만).")


def build_server(config: McpConfig | None = None, *,
                 host_factory: Callable[[], ScreenHost] | None = None) -> tuple[MCPServer, HostBridge]:
    config = config or McpConfig.from_env()
    bridge = HostBridge(host_factory or (lambda: ScreenHost(config)))
    server = MCPServer("screen", instructions=MCP_INSTRUCTIONS, version="0.1.1")
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    async def run(name: str, args: dict[str, Any], approval: Any = None) -> CallToolResult:
        reply = await bridge.submit(lambda h: h.call(name, args, _approval_action(approval)))
        return reply.to_mcp()

    async def ask_if_risky(ctx: Context, name: str, args: dict[str, Any]) -> Elicit[ApprovalForm] | None:
        """툴 본문보다 먼저 실행되는 리졸버 공통부. 삭제·전송이면 사람에게 승인 창을 띄운다.

        프로토콜에 맞춰 SDK가 전송한다(2026-07-28 이상은 input_required 재호출, 이전 버전은 서버 요청).
        클라이언트가 elicitation을 지원하지 않으면 묻지 않고, 본문에서 need_human으로 멈춘다.
        """
        if not config.elicit or not _client_supports_elicitation(ctx):
            return None
        decision = await bridge.submit(lambda h: h.peek_approval(name, args))
        if decision is None:
            return None
        return Elicit(f"[승인 요청] {decision.reason}\n대상: '{decision.target}'\n승인하면 이 행동을 한 번만 실행합니다.",
                      ApprovalForm)

    async def click_approval(element: int, ctx: Context) -> Elicit[ApprovalForm] | None:
        return await ask_if_risky(ctx, "click_element", {"element": element})

    async def type_approval(element: int, text: str, submit: bool, ctx: Context) -> Elicit[ApprovalForm] | None:
        return await ask_if_risky(ctx, "type_text", {"element": element, "text": text, "submit": submit})

    @server.tool(description=START_TASK_DOC, structured_output=False)
    async def start_task(
        goal: Annotated[str, Field(description="이번 작업의 목표(사용자 요청 요약)")],
        start_url: Annotated[str | None, Field(description="시작 주소. 생략하면 지금 화면(처음이면 기본 시작 주소)")] = None,
    ) -> Any:
        reply = await bridge.submit(lambda h: h.start_task(goal, start_url))
        return reply.to_mcp()

    @server.tool(description=_doc("observe"), annotations=read_only, structured_output=False)
    async def observe(screenshot: Annotated[bool, Field(description=_param("observe", "screenshot"))] = False) -> Any:
        return await run("observe", {"screenshot": screenshot})

    @server.tool(description=_doc("goto"), structured_output=False)
    async def goto(url: Annotated[str, Field(description=_param("goto", "url"))]) -> Any:
        return await run("goto", {"url": url})

    @server.tool(description=_doc("click_element"), structured_output=False)
    async def click_element(
        element: Annotated[int, Field(description=_param("click_element", "element"))],
        approval: Annotated[ElicitationResult[ApprovalForm], Resolve(click_approval)] = None,
    ) -> Any:
        return await run("click_element", {"element": element}, approval)

    @server.tool(description=_doc("type_text"), structured_output=False)
    async def type_text(
        element: Annotated[int, Field(description=_param("type_text", "element"))],
        text: Annotated[str, Field(description=_param("type_text", "text"))],
        submit: Annotated[bool, Field(description=_param("type_text", "submit"))] = False,
        approval: Annotated[ElicitationResult[ApprovalForm], Resolve(type_approval)] = None,
    ) -> Any:
        return await run("type_text", {"element": element, "text": text, "submit": submit}, approval)

    @server.tool(description=_doc("scroll"), structured_output=False)
    async def scroll(direction: Annotated[str, Field(description=_param("scroll", "direction"),
                                                     json_schema_extra={"enum": ["down", "up", "top", "bottom"]})] = "down") -> Any:
        return await run("scroll", {"direction": direction})

    @server.tool(description=_doc("read_text"), annotations=read_only, structured_output=False)
    async def read_text(element: Annotated[int | None, Field(description=_param("read_text", "element"))] = None) -> Any:
        return await run("read_text", {} if element is None else {"element": element})

    @server.tool(description=_doc("find_element"), annotations=read_only, structured_output=False)
    async def find_element(description: Annotated[str, Field(description=_param("find_element", "description"))]) -> Any:
        return await run("find_element", {"description": description})

    @server.tool(description=FINISH.description, structured_output=False)
    async def finish(result: Annotated[str, Field(description=_ctrl_param(FINISH, "result"))],
                     evidence: Annotated[str, Field(description=_ctrl_param(FINISH, "evidence"))]) -> Any:
        return await run("finish", {"result": result, "evidence": evidence})

    @server.tool(description=ASK_USER.description, structured_output=False)
    async def ask_user(question: Annotated[str, Field(description=_ctrl_param(ASK_USER, "question"))]) -> Any:
        return await run("ask_user", {"question": question})

    @server.tool(description=RECALL_ARTIFACT.description, annotations=read_only, structured_output=False)
    async def recall_artifact(artifact_id: Annotated[str, Field(description=_ctrl_param(RECALL_ARTIFACT, "artifact_id"))],
                              offset: Annotated[int, Field(description=_ctrl_param(RECALL_ARTIFACT, "offset"))] = 0) -> Any:
        return await run("recall_artifact", {"artifact_id": artifact_id, "offset": offset})

    return server, bridge


def main() -> None:
    config = McpConfig.from_env()
    server, bridge = build_server(config)
    try:
        server.run(transport="stdio")
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
