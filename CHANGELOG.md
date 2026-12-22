# 변경 이력

## 0.1.1 — 2026-12-22 (공개 전 점검)

- 가드: 24자가 넘는 라벨과 "안내" 같은 낱말이 섞인 라벨도 검사, aria-label과 보이는 글자를 함께 검사,
  결제 주소 화면의 버튼은 모두 멈춤, 영어 주문 표현 추가
- 도메인 제한: 서버 리다이렉트를 요청 전에 차단(본 탭·iframe). 새 창은 열지 않고 본 탭에서 이어서 연다
- 이동이 막히면 브라우저 오류 화면에 남지 않고 이전 화면으로 돌아온다
- Claude Code 모드: 툴 호출이 없는 동안에도 사람이 브라우저 창에서 직접 이어갈 수 있게 수정
- `.mcp.json`을 git에서 제외하고 `.mcp.example.json` 추가, setup.ps1이 Python 3.11 이상을 모두 허용, MIT 라이선스 추가

## 0.1.0 — 2026-12-21 (첫 구현)

계획서 "Gemma 4 26B 화면 제어 에이전트"를 Claude 로컬 개인용으로 옮긴 첫 구현.

- 판정기: StopReason 12종(계획서 10 + refusal, api_error), Budget(12스텝·180초·60,000토큰·연속 에러 3·반복 2·재촉 1·검증 재시도 1),
  정체 감지(행동+관찰 해시), 본문 툴 호출 표기 파싱(parse_error), 재촉 후 no_action, 주입 가능한 검증기, 긴 관찰값 Artifact 저장
- API 모드 루프(`AgentLoop`)와 `ClaudeLLM`(claude-opus-5-5, adaptive thinking, effort, 프롬프트 캐시, 병렬 툴 호출 끔,
  서버 측 fallback 기본 켬, 선택적 context editing), need_human 체크포인트·재개
- Playwright 번호 방식 화면 툴 7개(observe·goto·click_element·type_text·scroll·read_text·find_element), 화면 변화 판정,
  60개 상한, iframe·shadow DOM 검색, Set-of-Mark 스크린샷, 화면 밖 요소에 행동하기 전 가운데로 스크롤
- 가드: 결제·삭제·전송 라벨/주소/폼 판정, 카드 정보 입력 차단, 도메인 허용 목록(직접 이동·링크·브라우저 라우팅), 결제는 승인 불가
- 합성 샌드박스 쇼핑몰(요금제·장바구니·자동 갱신·결제·긴 목록·아이콘 버튼·접힌 메뉴·iframe·shadow DOM·프롬프트 주입 공지)
- Claude Code 모드 MCP 서버(stdio): 같은 판정기, Run 기록(run-*.json·events.jsonl), 평가용 단일 Run, 삭제·전송 승인 창(elicitation, 리졸버 방식)
- 세션 계층: SQLite 저장소(이벤트 덧붙이기 전용 트리거), SessionState(키 정렬 JSON), Run 요약만 보관, 조립 순서, 60% L1·80% L3,
  식별자 검증, 사용자 턴 경계 압축, 세션 잠금(세션별 단일 스레드), 재시작 후 체크포인트 재개
- 세션 API(FastAPI + SSE), JSONL 트레이스·Prometheus 지표
- 평가: 툴 호출 회귀 30건, 웹 시나리오 20건 + 보안 1건, 긴 대화 5건, `python -m evals.run_all`(oracle·claude-code·api, 반복, 보고서)
