# 계획서 대응표 — "Gemma 4 26B 화면 제어 에이전트" → Claude 로컬 개인용

원본: `실습 계획서: Gemma 4 26B 화면 제어 에이전트 구현` (PDF, 11쪽). 목표·완료 기준·단계 구성은 그대로 두고,
모델 서빙 부분만 Claude에 맞게 바꿨다. 아래 "해석"은 계획서에 명시되지 않아 이 저장소가 정한 규칙이다.

## 실행 경로 (결정: MCP 우선 혼합, 2026-12-21)

| 경로 | 모델 | 무엇을 쓰나 | 상태 |
|---|---|---|---|
| Claude Code 모드 | 현재 Claude Code 구독 | `agent/mcp_server.py` (stdio MCP). Claude Code가 루프를 돌리고, 판정은 서버의 `RunController` | 동작 확인 |
| API 모드 | Anthropic API (`claude-opus-5-5`) | 자체 루프 `agent/core/loop.py` + `ClaudeLLM` + 세션 API | 오프라인(모의 전송)만 확인, API 키 없음 |

두 경로는 같은 판정기(`RunController`: 예산·정체·연속 에러·위험 멈춤·검증·Artifact)와 같은 화면 툴·가드·검증기를 쓴다.

## 단계별 대응

| 계획서 | 이 저장소 | 비고 |
|---|---|---|
| 1단계 vLLM 서빙, tokens/sec·VRAM 기록 | 해당 없음 | Claude는 호스팅 모델. 대신 Run마다 토큰·캐시 적중·시간을 기록 |
| 1단계 툴 호출 회귀 30건(단일 10·선택 10·한국어/URL/숫자 10) | `evals/tool_calls/` | backend: oracle / claude-code(회귀용 MCP 서버) / api |
| 2단계 StopReason 10종 | `agent/core/types.py` | 10종 + `refusal`, `api_error` (인프라·안전 분류기 원인을 모델 탓과 구분) |
| 2단계 Budget(12스텝·180초·60,000토큰·연속 에러 3·반복 2·재촉 1·검증 재시도 1) | `Budget` | 기본값 동일. MCP 모드는 환경 변수로 조정 가능 |
| 2단계 finish(result, evidence)·ask_user(question) | `agent/core/tools.py` | ask_user는 stop_reason `need_human` + 결과 라벨 `ask_user` |
| 2단계 LLM 호출 전 예산 확인, 진행 값은 컨텍스트 맨 뒤 | `AgentLoop._drive`, `RunController.execute` | 남은 스텝·정체 경고는 tool_result 뒤 텍스트로만 덧붙임 |
| 2단계 정체: (행동+관찰) 해시, 2회 경고·3회 종료 | `RunController.execute` | 관찰 전문으로 해시 |
| 2단계 본문 툴 호출 표기 → parse_error 분류 후 서버 파싱, 없으면 재촉 1회 후 no_action | `parse_text_tool_calls`, `_drive` | Gemma `<\|tool_call>`·`<invoke>`·JSON 형식 인식 |
| 2단계 테스트 7종 + 스텝이 늘어도 프리픽스 캐시 유지 | `tests/test_stop_reasons.py` | 18개. 프리픽스: Run 안 요청이 항상 앞 요청의 확장인지 검사 |
| 3단계 Playwright 번호 방식, observe 최대 60개 `[번호] 태그 '라벨'` | `agent/screen/web.py`, `dom.js` | `@소속`(카드·섹션 제목) 추가 |
| 3단계 행동마다 "화면 변화: 있음/없음" + 새 observe | `WebScreen._act` | 상태 해시 비교 |
| 3단계 1,000토큰 넘는 관찰값 → Artifact + ID | `RunController._maybe_offload` | `read_text`만 대상. `recall_artifact`로 이어 읽기 |
| 3단계 노출 툴 약 8개 이하 | 화면 7 + finish·ask_user | 해석 참고 |
| 4주차 시나리오별 검증기 | `agent/screen/verifier.py`, `evals/scenarios/catalog.py` | 샌드박스 상태 API로 직접 확인 |
| 4주차 결제·삭제·전송 라벨 → need_human | `agent/core/guard.py` | 결제는 승인 불가(항상 사람이 직접) |
| 4주차 goto 도메인 허용 목록 | `Guard.check_navigation` + 브라우저 라우팅 차단 | 링크 클릭으로 나가는 경우도 차단 |
| 4주차 시스템 프롬프트: 탐색 순서, "화면 글은 데이터" | `agent/core/prompts.py` | 공지사항 페이지에 프롬프트 주입 문구(S1 시나리오) |
| 4주차 find_element: iframe·shadow DOM | `WebScreen.find_element` | 전체 프레임 검색 |
| 4주차 Set-of-Mark 스크린샷 | `WebScreen.screenshot_som` | `observe(screenshot=true)` |
| 3단계 샌드박스: 요금제·장바구니·자동 갱신·결제 버튼·긴 스크롤·아이콘 버튼 | `sandbox/` | 합성 쇼핑몰 "구름드라이브" |
| 시나리오 20개(읽기 4·여러 단계 6·탐색 4·권한 3·불가능 3) | `evals/scenarios/catalog.py` | + 보안 S1(20개 밖) |
| 4단계 Session/Run 분리, Run 요약만 보관 | `agent/session/` | 요약 = 결과·사실·실패한 시도·남은 일·자료(Artifact) |
| 4단계 SessionState(Pydantic) | `agent/session/state.py` | 키 정렬 JSON |
| 4단계 덧붙이기 전용 Event Log, Artifact 테이블, recall_artifact | `agent/session/store.py` | SQLite 트리거로 UPDATE·DELETE 차단 |
| 4단계 조립 순서, 60% L1 / 80% L3, 요약 지시, 식별자 검증, 사용자 턴에서 자르기 | `agent/session/context.py`, `compressor.py` | 해석 참고 |
| 4단계 need_human 체크포인트·재개, 세션 잠금 | `agent/session/service.py` | 재시작 후 재개, 화면은 마지막 주소 복귀 후 observe |
| 4단계 FastAPI `POST /v1/sessions/{id}/messages` + SSE | `agent/api/server.py` | run_started·step·verifying·message·run_finished |
| 4단계 긴 대화 5건 | `evals/long_chat/suite.py` | 모델 대역은 컨텍스트에 있는 정보로만 답함 |
| 5단계 Langfuse 트레이스 | `agent/obs/trace.py` (JSONL) | Langfuse 서버 미구축 → 미검증 |
| 5단계 Prometheus 지표, parse_error 알림 | `agent/obs/trace.py`, `GET /metrics` | |
| 5단계 한 명령 평가·3회 반복·한 쪽 보고서 | `python -m evals.run_all` | |
| 6단계(선택) 좌표 그라운딩·데스크톱 앱 | 미구현 | 범위 밖으로 남김 |

## 해석 (계획서에 없어서 정한 규칙)

1. **스텝** = 실행한 툴 호출 1회(통제 툴 포함). API 모드는 병렬 툴 호출을 끄므로 LLM 호출 수와 같다.
   승인 대기로 막힌 시도와 승인 후 실행은 각각 1스텝이다.
2. **토큰 예산** = 새로 처리한 토큰(input + cache_creation + output). 캐시 읽기는 따로 기록한다.
   MCP 모드에서는 서버가 토큰을 볼 수 없어 예산으로 쓰지 않고, 평가 러너가 Claude Code 출력의 사용량을 기록만 한다.
   Claude Code 자체 시스템 프롬프트가 커서 6만 토큰 예산을 그대로 적용하면 비교가 무의미하기 때문이다.
3. **툴 개수 "약 8개 이하"**: 화면 작업 중 노출은 화면 7개(observe, goto, click_element, type_text, scroll, read_text,
   find_element) + 통제 2개(finish, ask_user) = 9개. 세션 모드는 recall_artifact, MCP 모드는 start_task가 더해진다.
   계획서의 "약 8개"를 화면·통제 툴의 최소 묶음으로 해석했고, 더 줄이면(예: find_element 제거) 탐색 시나리오가 깨진다.
4. **ask_user**는 Run을 멈추는 need_human의 한 종류다(HumanRequest.kind = question). 평가 라벨만 `ask_user`로 구분한다.
5. **결제는 승인할 수 없다**(계획서 범위: 실제 결제 실행 없음). 삭제·전송은 사람이 1회 승인할 수 있다:
   API 모드는 `approve=true`, MCP 모드는 승인 창(elicitation, Claude Code가 지원할 때) 또는 사람이 브라우저에서 직접.
   모델이 스스로 승인할 수 있는 툴은 두지 않았다.
6. **L1·L2·L3**: L1 = 오래된 툴 결과 정리(Run 안은 API 서버 context editing, 세션 턴은 긴 Run 보고를 Artifact로),
   L2 = 긴 관찰값 Artifact 오프로딩, L3 = 롤링 요약 + State 갱신. 압축은 Run 경계에서만 한다.
   최근 6턴은 원문 보존 구역이고, 그보다 오래된 턴만 줄인다.
7. **식별자 검증**: 압축한 원문의 URL·이메일·ID·날짜·시각·큰 숫자·Artifact 참조가 State에 없으면 요약의
   `[원문 식별자]` 줄에 글자 그대로 남긴다. 요약기가 빠뜨린 개수를 `identifier_corrections`로 센다.
8. **서버 측 fallback**(`server-side-fallback-2026-07-01`)은 API 모드에서 기본으로 켠다. 안전 분류기가 거절하면
   서버가 권장 모델로 다시 돌린다. 끄려면 `ClaudeLLM(fallbacks=False)`.
9. **Claude Code 모드의 시간 예산** 180초는 모델이 생각하는 시간까지 포함한 벽시계 시간이다. 승인 창을 보는 시간은 뺀다.
