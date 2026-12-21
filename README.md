# screen-agent — Claude 웹 화면 제어 에이전트 (로컬 개인용)

웹 화면을 번호로 읽고(`[번호] 종류 '라벨' @소속`) 클릭·입력·스크롤해서 요청을 처리하는 에이전트다.
결제·삭제·전송 단계에서는 실행 직전에 멈추고 사람에게 넘긴다. 계획서 대응과 해석은 [PLAN.md](PLAN.md),
검증 기록은 [docs/STATUS.md](docs/STATUS.md)에 있다.

- **Claude Code 모드 (지금 바로 사용)**: 현재 Claude Code 구독으로 쓴다. 이 폴더의 `.mcp.json`이 화면 MCP 서버를 띄운다.
- **API 모드 (API 키가 생기면)**: 자체 루프(StopReason·Budget)와 세션 API(FastAPI + SSE)를 Anthropic API로 돌린다.

## 설치 (PowerShell)

```powershell
cd C:\Users\user\DeskTop\screen-agent
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
.\.venv\Scripts\python.exe -m pytest          # 오프라인 점검 (모델 호출 없음)
```

## Claude Code에서 쓰기

```powershell
cd C:\Users\user\DeskTop\screen-agent
claude
```

1. 처음 한 번 `/mcp`에서 프로젝트 서버 `screen`을 승인한다.
2. "요금제 페이지에서 Plus를 연간 결제로 장바구니에 담아줘"처럼 요청한다. 기본 시작 주소는 로컬 샌드박스
   쇼핑몰(`http://127.0.0.1:8765`)이고, 서버가 자동으로 띄운다. 브라우저 창이 열려 진행 과정을 볼 수 있다.
3. 툴 호출마다 승인 창이 뜨는 것이 번거로우면 `/permissions`에서 `mcp__screen` 툴을 허용한다
   (위험 행동은 서버 가드가 따로 막는다).

동작 규칙
- 한 작업(Run)의 예산은 툴 호출 12회·180초다. 새 작업은 `start_task(goal)`로 시작하면 기록이 깔끔하다.
- 결제 버튼을 누르려 하면 Run이 `need_human`으로 멈춘다. 결제는 사람이 브라우저 창에서 직접 한다.
- 삭제·전송은 Claude Code가 MCP 승인 창(elicitation)을 지원하면 그 창에서 한 번 승인할 수 있다.
  지원하지 않으면 멈춘 상태로 두고 사람이 직접 한다. 모델이 스스로 승인할 수는 없다.
- 기록: `.screen-agent\runs\<날짜>\run-*.json`(종료 사유·스텝·검증), `events.jsonl`(스텝별 이벤트).

다른 사이트에서 쓰려면 `.mcp.json`의 `env`에 추가한다(허용 목록 밖으로는 이동하지 않는다).

```json
"SCREEN_AGENT_START_URL": "https://example.com/",
"SCREEN_AGENT_ALLOWED_DOMAINS": "example.com"
```

환경 변수 전체 목록은 `agent/mcp_server.py` 맨 위 설명에 있다.

## 평가

```powershell
# 모델 없이 경로 점검 (무료, 약 1분): 시나리오 21 + 툴 호출 30 + 긴 대화 5
.\.venv\Scripts\python.exe -m evals.run_all --backend oracle

# Claude Code 구독으로 실제 측정 (구독 사용량이 든다. 시나리오 1건 약 10~40초)
.\.venv\Scripts\python.exe -m evals.run_all --backend claude-code --repeat 3
.\.venv\Scripts\python.exe -m evals.run_all --backend claude-code --suite scenarios --only R1,M1,P1

# Anthropic API (키가 있을 때)
.\.venv\Scripts\python.exe -m evals.run_all --backend api
```

결과는 `reports\<시각>-<backend>\report.md`(한 쪽 보고서)와 `results.json`에 쌓인다.
VS Code에서는 `Ctrl+Shift+P → Tasks: Run Task`의 `screen-agent:` 작업으로 같은 명령을 돌릴 수 있다.

## API 모드 (키가 생기면)

```powershell
ant auth login                      # 또는: $env:ANTHROPIC_API_KEY = "sk-ant-..."
.\.venv\Scripts\python.exe -m agent.api.server --port 8800 --headed
```

- 기본 모델 `claude-opus-5-5`, effort `medium` (`$env:SCREEN_AGENT_MODEL`, `$env:SCREEN_AGENT_EFFORT`로 변경).
- 서버 측 fallback(안전 분류기 거절 시 권장 모델로 재시도)이 기본으로 켜져 있다. 끄려면 `ClaudeLLM(fallbacks=False)`.
- `POST /v1/sessions` → `POST /v1/sessions/{id}/messages` `{"content": "...", "approve": false}` (SSE 응답),
  `GET /v1/sessions/{id}`, `GET /v1/sessions/{id}/events`, `GET /metrics`.

참고: Claude Code의 `/login` 인증은 API 키가 아니어서 API 모드에 쓸 수 없다. 로그인이 만료되면 Claude Code 모드도
멈추므로 `claude`에서 `/login`을 다시 하면 된다.

## 구조

```
agent/
  core/      types.py(StopReason·Budget) controller.py(판정기) loop.py(API 모드 루프) llm.py(ClaudeLLM·대역)
             guard.py(위험 행동·도메인) tools.py prompts.py
  screen/    web.py·dom.js(Playwright 번호 방식) toolset.py verifier.py obsparse.py
  session/   state.py store.py(SQLite) context.py(조립·L1·L3) compressor.py(요약·식별자 검증) service.py
  api/       server.py(FastAPI + SSE)
  obs/       trace.py(JSONL 트레이스·Prometheus 지표)
  mcp_server.py (Claude Code 모드)
sandbox/     합성 쇼핑몰 "구름드라이브" (요금제·장바구니·자동 갱신·결제·긴 목록·아이콘 버튼·iframe·shadow DOM)
evals/       tool_calls/ scenarios/ long_chat/ run_all.py
tests/       오프라인 테스트 (모델 호출 없음)
```
