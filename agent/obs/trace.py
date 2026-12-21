"""관측: Run 단위 트레이스(JSONL)와 Prometheus 텍스트 지표.

- 트레이스: Run 하나 = trace 하나, 스텝마다 span, 종료 사유·시나리오를 tag로 단다(Langfuse의 trace/span/tag 구조와 같음).
  Langfuse 전송은 이 저장소에서 검증하지 않았다(Docker·Langfuse 서버 없음). JSONL을 나중에 옮겨 넣을 수 있게 필드를 맞춰 둔다.
- 지표: run_total{stop_reason}, step_total, tool_error_total, parse_error_total, need_human_total{category},
  run_seconds(sum/count), llm_tokens_total{kind}. parse_error가 생기면 alert 줄을 남긴다.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="milliseconds")


class JsonlTracer:
    def __init__(self, path: Path, tags: list[str] | None = None) -> None:
        self.path = path
        self.tags = list(tags or [])
        self._lock = threading.Lock()
        self._open: dict[str, dict[str, Any]] = {}
        path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: dict[str, Any]) -> None:
        with self._lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        run_id = payload.get("run_id")
        if not run_id:
            return
        if kind in ("run_started", "run_resumed"):
            self._open[run_id] = {"start": _now()}
            self._write({"type": "trace", "event": kind, "trace_id": run_id, "name": "run", "ts": _now(),
                         "input": payload.get("task"), "tags": self.tags})
        elif kind == "step":
            self._write({"type": "span", "trace_id": run_id, "name": f"step {payload.get('step')}: {payload.get('tool')}",
                         "ts": _now(), "input": payload.get("input"), "output": str(payload.get("observation", ""))[:2000],
                         "level": "ERROR" if payload.get("is_error") else "DEFAULT"})
        elif kind in ("need_human", "verifying", "verified", "parse_error", "nudge", "artifact_saved", "llm_call"):
            self._write({"type": "event", "trace_id": run_id, "name": kind, "ts": _now(), "metadata": payload})
        elif kind == "run_finished":
            start = self._open.pop(run_id, {}).get("start")
            self._write({"type": "trace_end", "trace_id": run_id, "ts": _now(), "start": start,
                         "tags": self.tags + [f"stop:{payload.get('stop_reason')}"], "output": payload})


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self.alerts: list[str] = []

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        with self._lock:
            self.counters[(name, tuple(sorted(labels.items())))] += value

    def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "step":
            self.inc("screen_agent_step_total")
            if payload.get("is_error"):
                self.inc("screen_agent_tool_error_total")
        elif kind == "parse_error":
            self.inc("screen_agent_parse_error_total")
            self.alerts.append(f"ALERT parse_error run={payload.get('run_id')} recovered={payload.get('recovered')}")
        elif kind == "need_human":
            self.inc("screen_agent_need_human_total", category=str(payload.get("category")))
        elif kind == "llm_call":
            for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                self.inc("screen_agent_llm_tokens_total", float(payload.get(key, 0)), kind=key)
        elif kind == "run_finished":
            self.inc("screen_agent_run_total", stop_reason=str(payload.get("stop_reason")))
            self.inc("screen_agent_run_seconds_sum", float(payload.get("seconds", 0)))
            self.inc("screen_agent_run_seconds_count")

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            for (name, labels), value in sorted(self.counters.items()):
                label_text = ",".join(f'{k}="{v}"' for k, v in labels)
                lines.append(f"{name}{{{label_text}}} {value:g}" if label_text else f"{name} {value:g}")
        return "\n".join(lines) + "\n"
