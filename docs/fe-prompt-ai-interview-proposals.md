# FE 작업 지시서 — AI 회고 인터뷰 카드 + 새 제안 종류 연결

> 이 문서 전체를 FE 저장소(`ARCHIVE-FE`)의 에이전트에게 그대로 준다.

너는 ARCHIVE 프론트엔드(`my-app`, React + TypeScript, FSD, pnpm)에서 일한다. 백엔드가 AI 비서에 (1) 회고 인터뷰와
(2) 새 제안 종류 6개를 더했다. 이미 만들고 있는 디자인을 이 계약에 **연결**하는 것이 네 일이다. 모양(색·간격·배치)은
그 디자인을 따르고, 데이터와 동작은 이 문서를 따른다. 디자인에 없는 상태(답 보냄, 오류, 되돌릴 수 없음 등)는 가장 가까운
기존 컴포넌트 모양으로 채우고 끝에 목록으로 보고한다.

먼저 `CLAUDE.md`, `my-app/CLAUDE.md`(있으면), `docs/design.md` 를 읽는다. 아래 파일 이름은 2026-12-22 에
`Heiji57/legal-pages` 브랜치에서 본 것이다. 네 브랜치와 다르면 심볼 이름으로 찾는다.

## 0. 지킬 것

- 계약의 기준은 `api.yaml` 이다. 없는 필드를 지어내지 않는다. 이 문서와 `api.yaml` 이 다르면 멈추고 보고한다.
- AI 가 쓴 글 중 질문, 보기, 제안 항목 제목, 저장소·폴더·태그 이름, `toolCalls`, 회고 전후 비교는 `PlainText` 로 그린다.
  답, 제안 요약, 회고 본문은 기본 서식(굵게·기울임·코드·제목·목록·인용·구분선·표)만 살려 그린다.
  어느 쪽이든 이미지·링크·HTML 은 그리지 않고 `dangerouslySetInnerHTML`·링크 자동 변환을 쓰지 않는다(프롬프트 주입 방어).
- `confirmUntrusted: true` 는 사용자가 경고 창에서 직접 확인했을 때만 보낸다. 409 를 받았다고 자동으로 붙여 다시 보내지 않는다.
- 런타임 라이브러리를 추가하지 않는다. diff 도 직접 쓴다.
- 모든 문구는 i18n(ko/en) 키로 둔다: `integrationKeys.ts` + `locales/integration/{ko,en}.ts`.
- 데모 모드(대본)는 바꾸지 않는다.

## 1. 계약 가져오기

1. 백엔드의 `api.yaml` 을 `my-app/api.yaml` 로 복사한다.
   위치: `/home/minsu/orca/workspaces/ARCHIVE-BE/sturgeon/api.yaml` (백엔드 브랜치 `Heiji57/ai-retro-interview`).
   FE 사본은 이전 백엔드 변경 일부도 빠져 있어 AI 밖의 차이도 조금 나온다. 정상이다.
2. `pnpm gen:api` 로 `schema.d.ts` 를 다시 만들고, 타입 오류가 나는 곳을 고친다.

## 2. 계약 요약

### 2.1 회고 인터뷰

회고를 **쓰거나 고쳐 달라고 하면 AI 는 항상 먼저 질문한다**(서버가 강제). 그 차례에는 제안이 없고 질문만 온다.
사용자가 대답하거나 건너뛰면 다음 차례에 제안(`retro_draft`/`retro_edit`)이 온다.

SSE 에 이벤트가 하나 늘었다. 순서는 `step…` → `delta…` → `questions` → `done`.

```jsonc
{ "type": "questions", "replyTo": "<보낸 메시지 id>", "interview": {
    "id": "intv_…", "round": 1,                       // 2 = 추가 질문(최대 2개)
    "retros": [ { "date": "2026-12-21", "type": "daily", "mode": "create" } ],   // type daily|weekly, mode create|edit
    "questions": [
      { "id": "q1", "date": "2026-12-21", "type": "daily", "section": "배운 것",
        "question": "캐시 버그를 고치면서 새로 알게 된 게 있나요?", "kind": "text", "options": [] },
      { "id": "q2", "date": "2026-12-21", "type": "daily", "section": "느낀 점",
        "question": "오늘 하루는 어땠나요?", "kind": "choice", "options": ["뿌듯함", "지침", "답답함"] },
      { "id": "q3", "date": "2026-12-21", "type": "daily", "section": "만족도",
        "question": "만족도를 점수로 매기면?", "kind": "scale", "options": [] } ] } }   // scale = 1~5 정수
```

- `retros` 는 최대 7개, `questions` 는 최대 6개. **`retros` 에만 있고 질문이 없는 날짜도 있다**(질문 없이 함께 쓸 회고).
- 주간의 `date` 는 그 주의 시작일이다.
- 같은 질문이 글로도 온다(`delta`, 메시지 `content`). 카드를 그리면 그 글은 숨긴다.
- `GET …/messages` 의 메시지에 `interview`(assistant)와 `retroInterview`(user)가 붙는다(없으면 null). 다시 열었을 때 이것으로 카드를 되살린다.

대답은 기존 `POST …/messages` 로 보낸다. 새 엔드포인트는 없다.

```jsonc
// 대답
{ "text": "답변을 보냈어요", "context": { "retroInterview": {
    "id": "intv_…", "answers": { "q1": "TTL 이 문제였다", "q2": "뿌듯함", "q3": 4 }, "skip": false } } }
// 전부 건너뛰기
{ "text": "건너뛰기", "context": { "retroInterview": { "id": "intv_…", "answers": {}, "skip": true } } }
```

- `text` 는 필수(1~4000자)다. 사용자 말풍선에 그대로 보이므로 i18n 문구를 넣는다.
- 답하지 않은 질문은 `answers` 에서 뺀다. AI 가 지어내지 않고 "(직접 채워 주세요)" 로 비워 둔다.
- 답은 하나에 1000자까지(넘으면 `422 VALIDATION_ERROR`). `scale` 은 **숫자**로 보낸다.
- 카드를 쓰지 않고 입력창에 그냥 적어 보내도 된다("건너뛰기" 라고 쓰는 것도). 입력창을 막지 않는다.
- 질문과 대답은 각각 사용량 1회다.
- 같은 회고를 또 고쳐 달라고 하거나, 질문을 두고 다른 얘기를 한 뒤 다시 부탁하면 **새 질문 카드**가 온다. 한 대화에 카드가 여러 개일 수 있다. **카드로 보낸 답은 꼭 `context.retroInterview` 에 실어야 한다** — 서버가 이것으로 "답했다"를 안다.

### 2.2 제안

`AiProposalResponse` 에 `undoable: boolean` 이 생겼고 `kind` 가 9개가 됐다.
`before`/`after` 의 키는 snake_case, 시각은 UTC ISO 다.

| kind | before | after | 화면에 보일 것 |
|---|---|---|---|
| `add` | null | `{date_key, start_time?, end_time?, timezone?}` | 지금과 같음 |
| `move` | `{date_key, start_time, end_time}` | 위와 같음 | 지금과 같음 |
| `todo_update` | **바뀌는 키만** `{title?, status?, due_date_key?, tags?}` | 같은 키 | 필드별 "이전 → 이후". null 은 "없음", 태그는 칩으로 뺀 것·더한 것 |
| `todo_delete` | `{date_key, title, status}` | **null** | 지울 할 일 목록 + "휴지통에 30일 동안 있어요" |
| `retro_draft` | null | `{date_key, retro_type, content}` | 초안 본문. `retro_type` daily/weekly 표시 |
| `retro_edit` | `{date_key, retro_type, content}` | 같은 키 + `sections: string[]` | 바뀐 섹션 이름 + 줄 단위 diff |
| `tag_rename` | `{name, count}` | `{name, merge}` | "#이전 → #이후 · 할 일 N개". `merge` 면 "이미 있는 태그와 합쳐져요. 되돌릴 수 없어요" |
| `folder_move` | `{folder_id, folder_name}` | `{retro_type, folder_id, folder_name}` | "이전 폴더 → 새 폴더". before null = 폴더 없음, after `folder_id` null = 새로 만들 폴더 |
| `retro_push` | `{date_key, retro_type, content}` | `{repository, private}` | 보낼 본문 + 저장소 + 공개 여부. 항목은 늘 1개 |

`status` 값은 할 일 API 와 같다(`not-start` 등). 이미 있는 상태 이름 번역을 쓴다. `folder_move` 의 `retro_type` 은 monthly/annual 도 온다.

항목에 붙을 수 있는 값:
- `entryId` 대상 회고 id
- `effects: ["google_calendar"]` 연결된 Google 일정도 함께 바뀌거나 지워진다. 적용 전에 보여 준다.
- `undoable: false` 이 항목은 되돌릴 수 없다(없으면 true)

`provenance.sources` 에 `ai_derived`(AI 가 쓴 요약·주제 정리), `notification`(알림 글)이 늘었다.

적용·되돌리기:
- 적용하면 `applied` 에 항목별 결과가 온다. `retro_push` 는 `applied.i1.html_url`(보낸 파일 주소)이 있다.
- `undoable: false` 인 제안을 되돌리면 409 `AI_PROPOSAL_STATE_INVALID`. 버튼을 두지 않는다.
- `AI_PROPOSAL_STALE` 의 details 는 `[{key, todoId, entryId?}]`. 이제 add·retro_draft 밖의 모든 종류에서 난다.
- 적용이 낼 수 있는 새 코드: `JOURNAL_ENTRY_NOT_FOUND`, `TODO_NOT_FOUND`, `TAG_NOT_FOUND`, `FOLDER_NOT_FOUND`, `FOLDER_NAME_DUPLICATED`,
  `GITHUB_CONNECTION_NOT_FOUND`, `GITHUB_TOKEN_INVALID`, `GITHUB_PUSH_TARGET_NOT_SET`, `GITHUB_REPOSITORY_NOT_LINKED`,
  `GITHUB_PUSH_FAILED`, `GITHUB_API_UNAVAILABLE`.

## 3. 할 일

### 3.1 타입·API (`entities/ai/model/types.ts`, `shared/api/ai.ts`)
- `AiProposalKind` 9개, `AiProvenanceSource` 6개, `AiProposalItem.after` 를 `| null` 로, `entryId`·`effects`·`undoable` 추가.
- `AiProposal.undoable`, `AiMessage.interview`·`retroInterview` 추가. `toProposal` 의 `after ?? {}` 를 없애 null 을 그대로 둔다.
- `applied` 에서 `html_url` 을 꺼내 둔다. **`https://github.com/` 로 시작할 때만** 링크로 만들고 `rel="noopener noreferrer"` 를 붙인다.
- `parseStreamEvent` 에 `questions` 를 더한다. `interview` 모양이 틀리면 null 을 돌려줘 글로만 보이게 한다.

### 3.2 대화 상태 (`widgets/ai-workspace/model/useAiChat.ts`)
- `send(text, context?)` 로 넓혀 `apiSendAiMessage` 의 `context` 에 넘긴다.
- `AiTurn` 에 `interview: AiRetroInterview | null` 을 두고 `questions` 이벤트로 채운다. `done` 뒤에는 다시 읽은 메시지의 `interview` 로 이어진다. 이때 카드가 사라졌다 다시 생기거나 **적던 답이 지워지지 않게** 답 초안은 `interview.id` 를 키로 카드 밖(훅이나 상위)에 둔다.

### 3.3 질문 카드 (새 `widgets/ai-workspace/ui/InterviewCard.tsx`, 계산은 `model/interview.ts`)
AI 탭(`AiWorkspace`)과 빗금이(`PetSlot`) **두 곳 모두**에서 assistant 글 대신 그린다. 좁은 빗금이 카드에서도 넘치지 않아야 한다.

- 날짜·종류별로 묶는다. 제목은 "12월 21일 일간 회고", 주간은 "12월 15일 주 주간 회고". `mode: edit` 이면 "고치기" 표시. 질문 없는 `retros` 는 "질문 없이 기록으로 쓸게요: 12/19, 12/20" 한 줄로.
- 질문마다 `section` 을 작게, `question` 을 크게.
  - `text`: 여러 줄 입력, 1000자 제한
  - `choice`: 보기 하나 고르기 + "직접 입력"(고른 보기 대신 적은 글을 보낸다)
  - `scale`: 1~5 라디오. 화살표 키로 움직이고 다시 누르면 해제
  - 질문마다 "이 질문 건너뛰기" → 답에서 빠짐. 다시 누르면 되돌아옴
- 아래에 "답변 보내기"(답이 하나도 없으면 비활성)와 "전부 건너뛰고 쓰기"(`skip: true`, 확인 창 없이).
- 카드 상태는 메시지에서 계산한다(순수 함수 + 테스트):
  - 뒤에 `retroInterview.id` 가 같은 사용자 메시지가 있으면 **답함**: 읽기 전용으로 질문과 답을 보여 주고, `skip` 이면 "건너뛰었어요"
  - 뒤에 다른 사용자 메시지가 있으면 **지나감**: 읽기 전용, 버튼 없음
  - 마지막이면 **답할 수 있음**. 차례 진행 중(`busy`)이나 보내는 중에는 버튼 비활성
- 답함 상태의 사용자 말풍선("답변을 보냈어요")은 카드와 내용이 겹치니 짧게 보여도 된다.
- 보내기가 실패하면(429 사용량, 422, 네트워크) 카드에 적은 답을 **그대로 두고** 카드 안에 오류를 보인다. 입력창 글로 옮기지 않는다.
- 접근성: 묶음은 `fieldset/legend`, 오류는 `role="alert"`, 카드가 나타날 때 포커스를 빼앗지 않는다.

### 3.4 제안 카드 (`ui/ProposalCard.tsx`, `table`·`card` 두 모양 모두)
- 종류별 본문을 작은 컴포넌트로 나눠 `ui/proposal/` 에 두고 `ProposalCard` 는 공통 틀(경고, 고르기, 적용, 되돌리기, 오류)만 맡는다.
- 지금 `slotted` 조건은 `kind !== "retro_draft"` 다. **`add`·`move` 일 때만**으로 바꾼다. 안 그러면 `todo_delete` 가 "끼워 넣을 일정"으로 그려진다.
- 버튼·결과 문구를 종류마다 둔다: "N개 바꾸기", "N개 휴지통으로", "회고 고치기", "태그 바꾸기/합치기", "폴더로 옮기기", "GitHub 로 보내기".
- **모르는 `kind` 를 "추가" 로 보여 주지 않는다.** 요약 글과 "이 제안을 보려면 새로고침해 주세요" 만 보이고 적용 버튼을 두지 않는다.
- `todo_delete` 의 적용 버튼은 기존 위험 버튼 모양.
- `effects` 에 `google_calendar` 가 있으면 그 항목에 "Google 일정도 바뀌어요" / 삭제면 "Google 일정도 지워져요. 되돌리면 새 일정으로 만들어져 초대한 사람은 이어지지 않아요".
- `retro_edit`: 줄 단위 diff(LCS). 바뀐 줄 앞뒤 2줄만 보이고 나머지는 "N줄 같음" 으로 접는다. 색만으로 구분하지 않고 `+`/`−` 를 붙인다. 순수 함수 `model/lineDiff.ts` 로 두고, 양쪽 줄 수의 곱이 100만을 넘으면 diff 대신 이전/이후 본문을 접어서 보인다.
- `retro_push`: 적용을 누르면 **항상** 확인 창을 띄운다: 저장소 이름, 공개 여부, "보낸 뒤에는 여기서 되돌릴 수 없어요". `private: false` 면 "**공개 저장소예요. 누구나 이 회고를 볼 수 있어요**" 를 강조한다. `provenance.tainted` 도 true 면 창을 두 번 띄우지 말고 한 창에 외부 데이터 경고를 함께 보이고, 확인하면 `confirmUntrusted: true` 로 보낸다.
- `tag_rename` 에 `merge: true` 가 섞여 있으면 같은 방식으로 확인 창을 띄운다.
- 되돌리기 버튼은 `status === "applied" && undoable` 일 때만. 아니면 "되돌릴 수 없어요" 글. 일부만 되돌릴 수 있는 태그 제안은 버튼을 두고, 응답 `skipped` 항목 이름을 보여 준다.
- `retro_push` 적용 뒤에는 "GitHub 에서 보기" 링크.
- `AI_PROPOSAL_STALE` 문구가 지금 "그사이 **할 일이** 바뀌었어요" 다. 회고·태그·폴더에도 맞게 "그사이 내용이 바뀌었어요" 로.

### 3.5 적용·되돌리기 뒤 새로고침
| kind | 다시 읽을 것 |
|---|---|
| add, move, todo_update, todo_delete | `refreshTodos` (todo_update 는 날짜 키가 없어 `todoIds` 로) |
| retro_draft, retro_edit | 그 날짜의 회고. **지금 `refreshDailyEntries` 는 일간만** 한다. `retro_type` 이 weekly 면 주간 회고도 다시 읽게 넓힌다 |
| tag_rename | 할 일의 태그와 태그 목록. 이미 있는 `applyTagChange(from, to)` 를 쓰고, 되돌리면 `skipped` 가 아닌 항목만 반대로 |
| folder_move | 폴더 목록(새 폴더가 생길 수 있음)과 회고 목록·폴더 내용 |
| retro_push | 그 회고의 `githubPush` 표시 |

회고 편집기에 그 회고가 열려 있고 저장하지 않은 글이 있으면, 새로 읽은 내용으로 **덮지 않는다**. 기존 충돌 처리 방식이 있으면 그것을 따르고, 없으면 편집 중인 글을 지키고 안내만 띄운다.

### 3.6 오류·출처 문구
- `shared/api/errors.ts` 의 `MAPPED_CODES` 에 2.2 의 새 코드를 넣고 ko/en 문구를 더한다. `GITHUB_PUSH_TARGET_NOT_SET` 은 "설정에서 회고를 보낼 저장소를 먼저 골라 주세요" 처럼 할 일을 알려 준다.
- `SOURCE_KEY` 에 `ai_derived` "AI 가 쓴 요약", `notification` "알림" 추가.
- 경고 문구 `ai.provenance.tainted` 가 "다른 사람이 쓴 데이터" 만 말하면 AI 요약에도 맞게 다듬는다. 커밋을 읽고 쓴 회고 초안에는 거의 항상 이 경고가 뜬다. 겁주지 말고 "내용을 확인해 주세요" 투로.

## 4. 테스트 (vitest)
- `interview.ts`: 카드 상태 셋(답할 수 있음/답함/지나감), 답 만들기(빈 답 제외, scale 은 숫자, 직접 입력, 건너뛴 질문 제외, skip)
- `parseStreamEvent`: `questions` 정상·깨진 모양
- `toProposal`: `after: null`, `undoable`, 옛 모양(새 필드 없음)에서도 죽지 않음
- `lineDiff`: 추가·삭제·바꿈·같음·빈 글·큰 글 폴백
- `slots`: `todo_delete`·`todo_update` 가 끼워 넣기로 그려지지 않음

## 5. 끝내기 전 확인
`pnpm lint`, `pnpm test`, `pnpm build` 를 통과시킨다. 그리고 실제 백엔드나 목으로 직접 눌러 본다:
1. "어제 회고 써줘" → 카드 → 답 두 개만 하고 보내기 → 초안 → 적용 → 되돌리기
2. 같은 흐름에서 "전부 건너뛰고 쓰기", 그리고 카드 대신 입력창에 "건너뛰기"
3. 질문이 떠 있을 때 새로고침 → 카드가 되살아남. 답한 뒤 새로고침 → 읽기 전용
4. "그 회고에 배운 점 더 넣어줘" → 카드 → diff
5. "이 할 일 지워줘" → 휴지통 문구, 적용, 되돌리기
6. 공개 저장소로 GitHub 보내기 → 강조 경고, 되돌리기 버튼 없음, 링크
7. 위를 빗금이(좁은 카드)와 다크 모드에서도

**배포 순서**: 이 FE 를 백엔드와 같이 또는 먼저 내보낸다. 지금 운영 FE 는 모르는 제안을 "N개 추가" 로 보여 줘서, 백엔드만 먼저 나가면 삭제 제안이 추가로 보인다. 새 필드가 없는 옛 백엔드에서도 이 FE 가 동작해야 한다(`undoable` 이 없으면 true, `interview` 가 없으면 null).

끝나면 바꾼 파일, 디자인에 없어서 네가 정한 상태, 확인하지 못한 것을 보고한다. 커밋·푸시는 사용자가 시킬 때만 한다.
