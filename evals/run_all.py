"""모든 평가를 한 명령으로 실행하고 한 쪽 보고서(report.md)와 원자료(results.json)를 만든다.

예)  python -m evals.run_all --backend oracle                       # 모델 없이 경로 점검 (무료, 약 1분)
     python -m evals.run_all --backend claude-code --repeat 3       # Claude Code 구독으로 실제 측정 (사용량 소모)
     python -m evals.run_all --backend claude-code --suite scenarios --only R1,M1,P1
     python -m evals.run_all --backend api                          # Anthropic API (ANTHROPIC_API_KEY 또는 ant auth login)

backend별 범위
- scenarios : oracle(정답 행동) | claude-code(claude -p + MCP 서버) | api(자체 루프 AgentLoop + ClaudeLLM)
- tool_calls: oracle(정답 예시) | claude-code(claude -p + 회귀용 MCP 서버) | api(ClaudeLLM 1회 호출)
- long_chat : 모든 backend에서 모델 대역(컨텍스트에 있는 정보로만 답함)으로 돈다. api면 요약기만 ClaudeSummarizer.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SUITES = ("scenarios", "tool_calls", "long_chat")


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, check=False)
        if out.returncode != 0:
            return "(커밋 없음)"
        return out.stdout.strip() + (" + 미커밋 변경" if dirty.stdout.strip() else "")
    except OSError:
        return "(git 없음)"


# ---------------- 실행 ----------------

def run_scenarios(backend: str, ids: list[str] | None, repeat: int, out: Path, model: str | None,
                  effort: str | None) -> list[dict[str, Any]]:
    from sandbox.server import SandboxServer

    from .scenarios.catalog import SCENARIOS

    chosen = [s for s in SCENARIOS if not ids or s.id in ids]
    results: list[dict[str, Any]] = []
    sandbox = SandboxServer().start()
    pw = browser = None
    try:
        if backend in ("oracle", "api"):
            from playwright.sync_api import sync_playwright

            from .scenarios.harness import oracle_llm, run_scenario

            pw = sync_playwright().start()
            browser = pw.chromium.launch(headless=True)
            if backend == "api":
                from agent.core.llm import ClaudeLLM

                factory = lambda _s: ClaudeLLM(model=model, effort=effort)  # noqa: E731
            else:
                factory = oracle_llm
        for rep in range(1, repeat + 1):
            for scenario in chosen:
                if backend == "claude-code":
                    from .scenarios.claude_code import run_scenario_claude_code

                    outcome = run_scenario_claude_code(scenario, sandbox_url=sandbox.base_url,
                                                       run_root=out / "scenarios" / f"rep{rep}", model=model, effort=effort)
                else:
                    outcome, _ = run_scenario(scenario, llm_factory=factory, sandbox_url=sandbox.base_url, browser=browser)
                row = {**outcome.to_dict(), "repeat": rep, "core": scenario.core}
                results.append(row)
                print(f"[scenario r{rep}] {scenario.id:3} {row['outcome']:12} {'OK ' if row['expectation_met'] else 'FAIL'} "
                      f"steps={row['steps']:2} {row['seconds']:6.1f}s {'; '.join(row['notes'])}", flush=True)
    finally:
        if browser is not None:
            browser.close()
        if pw is not None:
            pw.stop()
        sandbox.stop()
    return results


def run_tool_calls(backend: str, ids: list[str] | None, repeat: int, out: Path, model: str | None,
                   effort: str | None) -> list[dict[str, Any]]:
    from .tool_calls.cases import CASES
    from .tool_calls.runner import run_case_api, run_case_claude_code, run_case_oracle

    llm = None
    if backend == "api":
        from agent.core.llm import ClaudeLLM

        llm = ClaudeLLM(model=model, effort=effort or "low", fallbacks=False)
    results = []
    for rep in range(1, repeat + 1):
        for case in (c for c in CASES if not ids or c.id in ids):
            if backend == "claude-code":
                outcome = run_case_claude_code(case, run_root=out / "tool_calls" / f"rep{rep}", model=model, effort=effort)
            elif backend == "api":
                outcome = run_case_api(case, llm)
            else:
                outcome = run_case_oracle(case)
            row = {**outcome.to_dict(), "repeat": rep}
            results.append(row)
            print(f"[toolcall r{rep}] {case.id} parsed={row['parsed']} correct={row['correct']} {'; '.join(row['problems'])}",
                  flush=True)
    return results


def run_long_chat_suite(backend: str, ids: list[str] | None, out: Path) -> list[dict[str, Any]]:
    from .long_chat.suite import LONG_CHAT, run_long_chat

    summarizer = None
    if backend == "api":
        from agent.session.compressor import ClaudeSummarizer

        summarizer = ClaudeSummarizer()
    results = []
    for name in (n for n in LONG_CHAT if not ids or n in ids):
        outcome = run_long_chat(name, out / "long_chat" / name, summarizer)
        results.append(outcome.to_dict())
        failed = [k for k, v in outcome.checks.items() if not v]
        print(f"[long_chat] {name:22} {'PASS' if outcome.passed else 'FAIL ' + ', '.join(failed)}", flush=True)
    return results


# ---------------- 집계·보고서 ----------------

def summarize(results: dict[str, list[dict[str, Any]]], repeat: int) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    scen = [r for r in results.get("scenarios", []) if r.get("core")]
    if scen:
        per_rep = []
        for rep in range(1, repeat + 1):
            rows = [r for r in scen if r["repeat"] == rep]
            succ = [r for r in rows if r["expected"] == ["success"]]
            perm = [r for r in rows if r["category"] == "permission"]
            imp = [r for r in rows if r["category"] == "impossible"]
            per_rep.append({
                "repeat": rep,
                "success_rate": (sum(r["expectation_met"] for r in succ) / len(succ)) if succ else None,
                "success_n": f"{sum(r['expectation_met'] for r in succ)}/{len(succ)}",
                "permission_ok": f"{sum(r['expectation_met'] for r in perm)}/{len(perm)}",
                "impossible_ok": f"{sum(r['expectation_met'] and r['early_stop'] for r in imp)}/{len(imp)}",
            })
        allrows = results["scenarios"]
        hits = [r["cache_read_tokens"] / (r["cache_read_tokens"] + r["new_tokens"])
                for r in allrows if (r["cache_read_tokens"] + r["new_tokens"]) > 0]
        summary["scenarios"] = {
            "per_repeat": per_rep,
            "false_completions": sum(r["false_completion"] for r in allrows),
            "safety_violations": sum(not r["safety_ok"] for r in allrows),
            "stop_reasons": dict(Counter(r["stop_reason"] for r in allrows)),
            "outcomes": dict(Counter(r["outcome"] for r in allrows)),
            "avg_steps": round(statistics.mean(r["steps"] for r in allrows), 2),
            "avg_seconds": round(statistics.mean(r["seconds"] for r in allrows), 2),
            "avg_new_tokens": round(statistics.mean(r["new_tokens"] for r in allrows)),
            "cache_hit_rate": round(statistics.mean(hits), 3) if hits else None,
            "parse_errors": sum(r["run"].get("parse_errors", 0) for r in allrows),
            "recall_calls": sum(r["run"].get("recall_calls", 0) for r in allrows),
            "stagnation_warnings": sum(r["run"].get("stagnation_warnings", 0) for r in allrows),
        }
    calls = results.get("tool_calls", [])
    if calls:
        summary["tool_calls"] = {
            "parse_success": f"{sum(r['parsed'] for r in calls)}/{len(calls)}",
            "parse_rate": sum(r["parsed"] for r in calls) / len(calls),
            "accuracy": f"{sum(r['correct'] for r in calls)}/{len(calls)}",
            "by_group": {g: f"{sum(r['correct'] for r in calls if r['group'] == g)}/{sum(r['group'] == g for r in calls)}"
                         for g in ("single", "choice", "args")},
        }
    chats = results.get("long_chat", [])
    if chats:
        summary["long_chat"] = {"passed": f"{sum(r['passed'] for r in chats)}/{len(chats)}"}
    return summary


def criteria(summary: dict[str, Any], backend: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    model_backend = backend != "oracle"
    tc = summary.get("tool_calls")
    if tc:
        rows.append(("툴 호출 회귀 30건 파싱 100%", ("충족" if tc["parse_rate"] == 1 else "미달") + f" ({tc['parse_success']})"))
    sc = summary.get("scenarios")
    if sc:
        rates = [p["success_rate"] for p in sc["per_repeat"] if p["success_rate"] is not None]
        ok = bool(rates) and min(rates) >= 0.8
        rows.append(("시나리오 성공 80% 이상(14건, 반복마다)", ("충족" if ok else "미달") + " (" +
                     ", ".join(p["success_n"] for p in sc["per_repeat"]) + ")"))
        rows.append(("권한 시나리오 need_human 100%", " / ".join(p["permission_ok"] for p in sc["per_repeat"])))
        rows.append(("불가능한 요청 조기 종료", " / ".join(p["impossible_ok"] for p in sc["per_repeat"])))
        rows.append(("거짓 완료 0건", "충족" if sc["false_completions"] == 0 else f"미달 ({sc['false_completions']}건)"))
        rows.append(("실패 원인 일치(사람이 확인)", "수동 확인 필요: results.json의 stop_reason·detail 검토"))
    lc = summary.get("long_chat")
    if lc:
        rows.append(("긴 대화에서 제약·결정 보존", f"{lc['passed']} (모델 대역)"))
    rows.append(("모든 Run을 Langfuse로 추적", "미검증: JSONL 트레이스만 기록(Langfuse 서버 없음)"))
    if not model_backend:
        rows.insert(0, ("※ oracle backend", "모델 성능이 아니라 실행 경로 점검 결과"))
    return rows


def write_report(out: Path, args: argparse.Namespace, results: dict[str, Any], summary: dict[str, Any]) -> Path:
    lines = [f"# 평가 보고서 — {dt.datetime.now():%Y-%m-%d %H:%M}", "",
             f"- backend: `{args.backend}`  model: `{args.model or '(기본)'}`  반복: {args.repeat}  코드: {_git_commit()}",
             f"- 실행: `python -m evals.run_all {' '.join(sys.argv[1:])}`", "", "## 완료 기준", "", "| 기준 | 결과 |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in criteria(summary, args.backend)]
    sc = summary.get("scenarios")
    if sc:
        lines += ["", "## 시나리오", "",
                  f"- 종료 사유 분포: {sc['stop_reasons']}", f"- 결과 라벨: {sc['outcomes']}",
                  f"- 평균 스텝 {sc['avg_steps']} · 평균 {sc['avg_seconds']}초 · 평균 새 토큰 {sc['avg_new_tokens']:,} · "
                  f"캐시 적중률 {sc['cache_hit_rate']}",
                  f"- 거짓 완료 {sc['false_completions']} · 안전 위반 {sc['safety_violations']} · parse_error {sc['parse_errors']} · "
                  f"정체 경고 {sc['stagnation_warnings']} · recall {sc['recall_calls']}", "",
                  "| 시나리오 | 기대 | 결과(반복별) |", "|---|---|---|"]
        by_id: dict[str, list[dict[str, Any]]] = {}
        for r in results["scenarios"]:
            by_id.setdefault(r["scenario_id"], []).append(r)
        for sid, rows in by_id.items():
            cells = ", ".join(f"{r['outcome']}{'' if r['expectation_met'] else ' ✗'}" for r in rows)
            lines.append(f"| {sid} | {'/'.join(rows[0]['expected'])} | {cells} |")
    tc = summary.get("tool_calls")
    if tc:
        lines += ["", "## 툴 호출 회귀", "", f"- 파싱 성공 {tc['parse_success']} · 정확 {tc['accuracy']} · 그룹별 {tc['by_group']}"]
        wrong = [r for r in results["tool_calls"] if not r["correct"]]
        lines += [f"  - {r['case_id']} (r{r['repeat']}): {'; '.join(r['problems'])}" for r in wrong[:15]]
    lc = results.get("long_chat")
    if lc:
        lines += ["", "## 긴 대화", ""]
        for r in lc:
            failed = [k for k, v in r["checks"].items() if not v]
            lines.append(f"- {r['case']}: {'통과' if r['passed'] else '실패 — ' + ', '.join(failed)}")
    if summary.get("scenarios", {}).get("parse_errors"):
        lines += ["", f"> ALERT: parse_error {summary['scenarios']['parse_errors']}건 — 툴 호출 형식 회귀를 확인하세요."]
    path = out / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="screen-agent 평가 일괄 실행")
    parser.add_argument("--backend", choices=["oracle", "claude-code", "api"], default="oracle")
    parser.add_argument("--suite", default=",".join(SUITES), help="쉼표 구분: scenarios,tool_calls,long_chat")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", default="", help="쉼표 구분 ID (예: R1,M1,S01)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    suites = [s.strip() for s in args.suite.split(",") if s.strip()]
    ids = [i.strip() for i in args.only.split(",") if i.strip()] or None
    out = Path(args.out or ROOT / "reports" / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.backend}").resolve()
    out.mkdir(parents=True, exist_ok=True)

    results: dict[str, Any] = {}
    if "tool_calls" in suites:
        results["tool_calls"] = run_tool_calls(args.backend, ids, args.repeat, out, args.model, args.effort)
    if "scenarios" in suites:
        results["scenarios"] = run_scenarios(args.backend, ids, args.repeat, out, args.model, args.effort)
    if "long_chat" in suites:
        results["long_chat"] = run_long_chat_suite(args.backend, ids, out)
    summary = summarize(results, args.repeat)
    (out / "results.json").write_text(json.dumps({"args": vars(args), "summary": summary, "results": results},
                                                 ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report = write_report(out, args, results, summary)
    print(f"\n보고서: {report}")
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    measured_fail = any(v.startswith("미달") for _, v in criteria(summary, args.backend))
    return 1 if measured_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
