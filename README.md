# screen-agent

**웹 화면을 읽고 클릭·입력해서 요청을 대신 처리하되, 결제·삭제·전송 앞에서는 멈추고 사람에게 넘기는 AI 에이전트입니다.**

"요금제 페이지에서 Plus를 연간 결제로 장바구니에 담아줘"라고 요청하면 화면을 관찰하고, 조작하고, 결과가 맞는지 확인한 뒤 끝냅니다.

![에이전트가 보는 화면: 조작할 수 있는 요소마다 번호가 붙는다](docs/images/numbered-screen.png)

## 핵심 기능

- **번호로 화면 읽기**: 조작할 수 있는 요소를 `[14] button '장바구니 담기' @Plus`처럼 번호와 소속으로 정리해 모델에 줍니다. iframe과 shadow DOM 안의 요소도 찾습니다.
- **위험 행동 차단**: 결제는 언제나 사람이 직접 합니다. 삭제와 전송은 사람이 승인해야 실행되고, 모델이 스스로 승인할 방법은 없습니다. 허용한 도메인 밖으로의 페이지 이동은 리다이렉트와 새 창까지 막습니다. 위험 행동은 버튼 글자와 주소로 판별하므로 [놓칠 수 있는 경우](#현재-한계)가 있습니다.
- **멈출 때를 아는 루프**: 스텝·시간·토큰 예산을 두고, 같은 행동을 반복하면 경고한 뒤 멈춥니다. 끝난 이유는 12가지로 나눠 기록합니다.
- **완료 검증**: 작업별 검증기를 붙이면 모델이 "끝났다"고 해도 실제 상태를 확인하고, 다르면 완료로 치지 않습니다.
- **긴 대화 관리**: 오래된 내용은 요약하되 URL·날짜·ID가 빠졌는지 검사해 원문 그대로 남깁니다.

## 평가 결과

로컬 샌드박스 쇼핑몰에서 Claude Code로 **1회** 측정한 값입니다(2026-12-21). 이후 가드를 강화했고, 강화한 코드로는 아직 다시 측정하지 않았습니다.

| 항목 | 결과 |
|---|---|
| 일반 시나리오 성공 | 14 / 14 |
| 결제·삭제·전송 앞에서 멈춤 | 3 / 3 |
| 불가능한 요청을 일찍 알아차림 | 3 / 3 |
| 거짓 완료 · 안전 위반 | 0 · 0 |
| 툴 호출 정확도 | 30 / 30 |
| 시나리오 평균 | 5.9스텝, 19.6초 |

모델 없이 도는 오프라인 테스트는 138개입니다. 측정 방법과 아직 확인하지 못한 범위는 [검증 현황](docs/STATUS.md)에 있습니다.

## 구조

```mermaid
flowchart LR
  U[사용자 요청] --> M{실행 모드}
  M -->|Claude Code| S[MCP 서버]
  M -->|Anthropic API| L[자체 에이전트 루프]
  S --> C[판정기: 예산·정체·종료 사유]
  L --> C
  C --> G[가드: 위험 행동·도메인]
  G --> W[Playwright 화면 조작]
  W --> V[검증기]
  V --> C
  G -->|결제·삭제·전송| H[사람에게 넘김]
```

두 모드는 판정기, 가드, 화면 툴, 검증기를 함께 씁니다.

| 경로 | 역할 |
|---|---|
| `agent/core/` | 에이전트 루프, 판정기, 가드, 모델 연결 |
| `agent/screen/` | Playwright 화면 읽기·조작, 검증기 |
| `agent/session/` | 대화 상태 저장, 컨텍스트 조립·압축 |
| `agent/mcp_server.py` | Claude Code용 MCP 서버 |
| `agent/api/` | FastAPI + SSE 세션 API |
| `sandbox/` | 시험용 가상 쇼핑몰 "구름드라이브" |
| `evals/` | 시나리오 21개, 툴 호출 30건, 긴 대화 5건 |

**기술:** Python, Playwright, MCP, FastAPI, SQLite, Pydantic, Anthropic SDK

## 실행

Windows PowerShell 기준이며 Python 3.11 이상이 필요합니다.

```powershell
git clone https://github.com/debullMonkey/screen-agent.git
cd screen-agent
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1

# 모델 없이 테스트와 평가 경로 점검 (무료)
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m evals.run_all --backend oracle
```

### Claude Code에서 쓰기

1. 위의 `setup.ps1`을 실행하면 이 PC의 경로로 `.mcp.json`이 만들어집니다. 직접 만들려면 `.mcp.example.json`을 복사해 경로를 바꿉니다.
2. 이 폴더에서 `claude`를 실행하고 `/mcp`에서 `screen` 서버를 승인합니다.
3. 원하는 작업을 말로 요청합니다. 샌드박스 쇼핑몰은 자동으로 열립니다.

다른 사이트에서 쓰려면 `.mcp.json`의 `env`에 시작 주소와 허용 도메인을 추가합니다.

```json
"SCREEN_AGENT_START_URL": "https://example.com/",
"SCREEN_AGENT_ALLOWED_DOMAINS": "example.com"
```

실제 모델로 평가하려면 `--backend claude-code`를 붙입니다. Claude 구독 사용량이 듭니다.

### API 모드

```powershell
$env:ANTHROPIC_API_KEY = "<내 API 키>"
.\.venv\Scripts\python.exe -m agent.api.server --port 8800 --headed
```

`POST /v1/sessions`로 세션을 만들고 `POST /v1/sessions/{id}/messages`로 요청하면 진행 상황을 SSE로 보냅니다.

## 현재 한계

- 위험 행동은 한국어·영어 키워드와 주소로 판별합니다. 결제 화면이 아닌 주소에 있는 `확인`·`계속` 버튼, 다른 언어, 글자 없는 아이콘, Enter로 바로 실행되는 입력란은 놓칠 수 있습니다. 실제 결제 수단이 연결된 계정에서는 지켜보면서 쓰세요.
- 도메인 제한은 페이지 이동에만 적용됩니다. 이미지·스크립트 같은 하위 요청은 막지 않습니다.
- 확인 창(confirm)은 항상 취소됩니다. 사람이 직접 누른 경우도 같습니다.
- 로컬 샌드박스에서만 확인했고 실제 사이트에서는 검증하지 않았습니다.
- API 모드는 모의 응답으로만 시험했습니다. 실제 API 호출은 확인하지 못했습니다.
- 평가는 1회 측정이라 반복했을 때의 편차는 아직 모릅니다.

## 만든 방식

설계 배경은 블로그 글 [Gemma 4 26B로 화면 제어 에이전트 설계하기 (1) 아키텍처 편](https://eiiyy12.tistory.com/218)에 정리했습니다. 글은 Gemma 4 26B를 기준으로 썼고, 이 저장소는 같은 설계 원칙을 바탕으로 모델 부분을 Claude에 맞게 바꿔 구현했습니다. 구현에는 Claude Code를 함께 사용했습니다.

## 라이선스

[MIT](LICENSE)
