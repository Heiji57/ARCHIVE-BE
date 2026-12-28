# 메신저(chat) 모듈 컨벤션

이 디렉토리(`src/app/chat/`)에서 작업할 때 적용되는 컨벤션. 설계: ARCHIVE-FE `docs/superpowers/specs/2026-12-28-chat-integration-design.md`.

- **provider 경계는 `MessengerPort` 하나**: 응용 계층은 중립 메시지(`application/dtos/message.py`)만 만들고, Discord 모양·서명·REST 는 `infrastructure/discord/` 에 둔다. `slack` 은 응답에만 있고(`available: false`) 구현 코드를 두지 않는다. 남이 쓸 수 있는 글은 모두 `messenger.escape` 를 거친다(멘션 비움·링크 끊기).
- **설정이 없어도 서버는 뜬다**: `DISCORD_APPLICATION_ID`·`PUBLIC_KEY`·`BOT_TOKEN`·`CLIENT_SECRET`·`REDIRECT_URI` 가 모두 있어야 `available`. `DISCORD_GUILD_ID` 는 선택 — 있을 때만 `guilds.join` 을 요청하고, 가입 실패는 연결을 막지 않는다. Discord 토큰은 저장하지 않고 secret 은 로그에 남기지 않는다.
- **최대 한 번(at-most-once)**: 선점(조건부 UPDATE·유일 키 `chat_reminder_claims`)과 `chat_deliveries` 행을 **커밋한 뒤** 보낸다. 보내기 실패(429·5xx·네트워크)는 다시 보내지 않고, DM 이 막힌 것(50007·50278)만 `status: blocked`.
- **일정 알림**: 시작 N분 전 ~ 시작 전(N=0 은 방금 2분 안에 시작한 것). (연결, 할 일 키, 시작 시각)마다 한 번 — 반복 회차 키는 `series_id:원래 날짜`. 시각을 옮기면 새 시각에 다시. 같은 시각은 한 메시지. 방해 금지면 선점만 하고 버린다.
- **빈 시간 추천**: 일하는 시간 안에서 30분 이상 빈 구간이 막 시작됐을 때(5분 안), 하루 2번·2시간 간격. 기존 추천(`GetSuggestionsUseCase(show=)`)을 쓰되 **보여 준 하나만** 저장·학습한다. 그 빈 구간 안에 들어가는 칸만 보여 준다(기본 길이가 구간보다 길면 `overdue`, 그것도 없으면 침묵). 지난 칸을 누르면 같은 길이로 지금부터, 겹치거나 일하는 시간을 넘으면 거절.
- **회고 알림**: 하루 한 번(`retro_sent_date` = **대상 날짜**). 방해 금지면 끝난 뒤 보내고 자정을 넘겨도 원래 날짜. 직접 추가의 빈 날짜는 누른 때의 내일. AI 차례는 `ai_tasks` 큐에서 고정 프롬프트 + `allowed_tools=RETRO_TOOLS`(`unattended=True`). 실패·한도 초과·작업 유실(10분 pending)은 짧은 메시지.
- **버튼 한 번 적용**(`domain/services/approval.py`): 읽은 외부 데이터가 본인 커밋뿐이고 가린 지시문·작성자 미확인 커밋이 없으며 내용이 메시지에 다 보일 때만. 그 밖은 `[확인하고 적용]` 한 번 더. 출처를 모르면 확인. 앱의 apply 규칙은 바꾸지 않는다 — 어댑터가 `confirm_untrusted=True` 로 부르는 곳은 이 판정 뒤 한 곳뿐.
- **interactions**: 원문 바이트로 Ed25519 검증(5분 넘은 timestamp 거절) → 받은 사람 확인 → `custom_id` 는 `chat:{동작}:{배달 id}[:{순번}]`(사용자 id·내용 없음) → 배달 행 잠금 + 처리한 interaction id 로 한 번만. 3초 안에 답해야 하므로 처리 경로에 외부 호출을 넣지 않는다(원 메시지 수정은 응답 뒤 `BackgroundTasks`). 화면 갱신 이벤트(`resource: "changed"`, `id` 없음)는 커밋 뒤.
