# FE 작업 지시서 — AI 제안 3종 추가(회고 삭제·태그 삭제·AI 요약 만들기) + 경고 창 줄이기

> 이 문서 전체를 FE 저장소(`ARCHIVE-FE`)의 에이전트에게 그대로 준다.
> `docs/fe-prompt-ai-interview-proposals.md`(이하 "앞 문서") **다음에** 하는 일이다. 앞 문서를 아직 안 했으면 그것부터 한다.
> 둘이 다르면 이 문서가 맞다. 앞 문서의 0번(지킬 것)은 여기서도 그대로 지킨다.

너는 ARCHIVE 프론트엔드(`my-app`, React + TypeScript, FSD, pnpm)에서 일한다. 백엔드의 AI 제안이 이렇게 바뀌었다.

1. 제안 종류 3개 추가: `retro_delete`, `tag_delete`, `summary_generate`
2. 적용 전 경고 창이 필요한지를 서버가 알려 준다: `provenance.confirmRequired`
3. 방금 받은 회고를 이어서 다듬을 때는 질문 카드가 다시 오지 않는다

## 1. 계약 가져오기

백엔드의 `api.yaml` 을 `my-app/api.yaml` 로 다시 복사하고 `pnpm gen:api` 를 돌린다.
위치: `/home/minsu/orca/workspaces/ARCHIVE-BE/sturgeon/api.yaml` (백엔드 브랜치 `Heiji57/ai-retro-interview`).
이 문서와 `api.yaml` 이 다르면 멈추고 보고한다.

## 2. 새 제안 종류

| kind | before | after | 항목 수 | 되돌리기 |
|---|---|---|---|---|
| `retro_delete` | `{date_key, retro_type, content}` | **null** | 여러 개 | 됨 |
| `tag_delete` | `{name, count}` | **null** | 여러 개 | 됨 |
| `summary_generate` | null(처음) 또는 `{summary_id, content, edited}` | `{summary_type, from, to, ongoing, remaining}` | 늘 1개 | **안 됨** |

- `retro_delete` 의 `retro_type` 은 daily/weekly/monthly/**yearly**, `summary_type` 은 weekly/monthly/**annual** 이다. 이름이 다르니 번역 키를 섞지 않는다.
- `retro_delete` 에는 `entryId` 가 있다.

### 2.1 `retro_delete` — 회고를 휴지통으로
- 날짜, 종류, 제목(`title`)과 본문 앞부분(3줄쯤)을 보인다. 제목은 `PlainText`, 본문은 앞 문서 0번의 기본 서식 규칙으로 그린다. 본문은 펼쳐 볼 수 있게 한다.
- 안내: "휴지통에 30일 동안 있어요". 버튼: "N개 휴지통으로"(기존 위험 버튼 모양, `todo_delete` 와 같게).
- 그 회고를 GitHub 로 보낸 적이 있으면(이미 가진 회고 데이터의 `githubPush`) "GitHub 에 보낸 글은 그대로 남아요" 를 덧붙인다. 그 값을 모르면 문구를 넣지 않는다. 이것 때문에 새로 조회하지 않는다.
- 되돌렸는데 `skipped` 에 들어오면 "그 날짜에 새 회고가 있거나 휴지통에서 이미 비워져 되돌리지 못했어요".
- 적용·되돌리기 뒤 다시 읽을 것: 그 날짜의 회고(종류에 맞게), 회고 목록·폴더 내용, 휴지통. 지운 회고가 편집기에 열려 있으면 기존 회고 삭제와 같은 방식으로 닫는다. 저장하지 않은 글이 있으면 말없이 버리지 않는다. **지운 id 로 자동 저장이 나가 회고가 되살아나거나 404 가 나지 않게** 대기 중인 자동 저장을 취소한다.

### 2.2 `tag_delete` — 모든 할 일에서 태그 빼기
- "#이름 · 할 일 N개에서 빠져요" + "할 일은 지워지지 않아요". 버튼: "태그 지우기"(위험 버튼 모양).
- `count` 가 0 이면 "쓰는 할 일이 없어요".
- 적용 뒤에는 할 일의 태그와 태그 목록을 갱신한다. 설정에서 태그를 지울 때 쓰는 코드가 있으면 그것을 쓴다. 그 태그로 목록을 거르고 있었으면 필터에서도 뺀다.
- 되돌리면 태그와 색, 태그 목록의 순서가 돌아온다(할 일 안에서는 맨 뒤에 붙는다. 그사이 태그가 10개로 찬 할 일에는 붙지 않는다). 어느 할 일에 붙어 있었는지 FE 는 모르므로 할 일과 태그 목록을 **서버에서 다시 읽는다**.

### 2.3 `summary_generate` — AI 요약 만들기
- "12월 7일 ~ 13일 주간 요약 만들기" 처럼 기간과 종류를 보인다. 아래에 "이번 7일 동안 N번 더 만들 수 있어요"(`remaining`, 이 제안을 쓰기 **전** 횟수).
- `before` 가 있으면 **다시 만들기**다. 제목과 버튼을 "다시 만들기"로 바꾸고 지금 글을 접어서 보여 준다(앞 문서 0번의 기본 서식 규칙). 적용을 누르면 확인 창을 띄운다: "지금 요약은 사라지고 되돌릴 수 없어요". `edited: true` 면 "**직접 고친 내용도 사라져요**" 를 강조한다.
- `ongoing: true` 면 카드에 "아직 끝나지 않은 기간이에요. 지금까지의 기록만 담기고, 기간이 끝나도 자동으로 다시 만들지 않아요".
- `provenance.confirmRequired` 도 true 면 창을 두 번 띄우지 말고 한 창에 외부 데이터 안내를 함께 보인다.
- 적용 응답은 **생성을 시작했다**는 뜻이지 끝난 것이 아니다. `applied.i1.summary_id` 로 기존 요약 생성 화면과 같은 방법(`GET /summaries/{id}/stream`)을 써서 진행을 보인다.
  - 만드는 중: "요약을 만들고 있어요"
  - 완료: "요약이 준비됐어요" + 그 요약으로 가는 링크, 요약 목록·회고 목록 새로고침
  - 실패(`failed`): "요약을 만들지 못했어요. 요약 화면에서 다시 시도해 주세요"
  - `timeout`(5분)은 실패가 아니다: "아직 만들고 있어요. 끝나면 알려 드릴게요"
  - 새로고침으로 스트림을 놓쳤으면 `GET /summaries/{id}` 로 지금 상태를 보고 정한다. 카드가 화면에서 사라지면 스트림을 닫는다.
  - 완료 알림은 서버가 원래 하던 대로 보낸다. 토스트가 두 번 뜨지 않게 한다.
- 요약 생성은 적용하고 3초쯤 뒤에 시작된다. 그 사이 상태가 `pending` 인 것은 정상이다.
- 적용 직후 3초 안에 스트림이 `completed` 나 `error` 를 주면 아직 저장되기 전의 옛 상태를 본 것일 수 있다. 바로 믿지 말고 3초 뒤 `GET /summaries/{id}` 로 다시 보고, 아직 `pending`·`in_progress` 면 스트림을 다시 연다.
- 되돌리기 버튼은 없다(`undoable: false`).

## 3. 경고 창 줄이기 — `provenance.confirmRequired`

앞 문서에서는 `provenance.tainted` 가 true 면 경고 창을 띄우고 `confirmUntrusted: true` 를 보내라고 했다. 이제 이렇게 한다.

| `tainted` | `confirmRequired` | 화면 | 적용 요청 |
|---|---|---|---|
| false | false | 아무 표시 없음 | 그대로 |
| true | **false** | 카드 안에 한 줄 안내만: "커밋 내용을 읽고 쓴 회고예요. 내용을 확인해 주세요". **창은 띄우지 않는다** | `confirmUntrusted` 를 보내지 않는다 |
| true | true | 지금처럼 경고 창 | 사용자가 확인하면 `confirmUntrusted: true` |

- 필드가 없으면(옛 백엔드) `tainted` 값을 그대로 쓴다: `confirmRequired ?? tainted`.
- 창을 띄울지는 이 값으로만 정한다. `sources` 를 보고 FE 가 다시 판단하지 않는다.
- 이 값과 별개인 확인 창(GitHub 보내기, 태그 합치기, 요약 다시 만들기)은 그대로 띄운다.
- 409 `AI_PROPOSAL_CONFIRM_REQUIRED` 처리는 남겨 둔다. 받으면 경고 창을 띄운다(자동으로 붙여 다시 보내지 않는다).
- `sources` 에 `ai_commit` 이 늘었다: "커밋을 읽고 AI 가 쓴 회고". `SOURCE_KEY` 에 더한다.

## 4. 질문 카드

- 회고 제안을 받은 뒤 "더 짧게", "배운 점 한 줄 더" 처럼 이어서 말하면 **질문 없이 바로** 새 제안이 온다. AI 에게 다른 일을 시킨 뒤나 새 대화에서 부탁하면 다시 카드가 온다. 서버가 정하므로 FE 가 할 일은 없다. 회고 부탁 뒤에 늘 카드가 온다고 가정한 코드가 있으면 고친다.
- 카드로 답한 차례에 AI 는 회고만 쓴다. 카드 답(`context.retroInterview`)을 보낼 때 입력창에 적던 다른 부탁을 `text` 에 합쳐 보내지 않는다.

## 5. 고칠 곳

- `AiProposalKind` 12개, `AiProvenanceSource` 7개(`ai_commit` 추가), `AiProvenance.confirmRequired`. `applied` 에서 `summary_id` 를 꺼내 둔다.
- `ui/proposal/` 에 종류별 본문 3개. `slotted`(끼워 넣을 일정으로 그리기)는 앞 문서대로 `add`·`move` 만이다.
- `MAPPED_CODES` 에 `RETRO_SUMMARY_RATE_LIMIT_EXCEEDED`(429)가 없으면 더한다: "요약을 만들 수 있는 횟수를 다 썼어요". `details[0].retryAfterSeconds` 로 언제 다시 되는지 보인다. AI 사용량 초과(`AI_USAGE_LIMIT_EXCEEDED`, 역시 429)와 **다른 문구**여야 하니 상태 코드가 아니라 `code` 로 가른다.
- `AI_PROPOSAL_STALE` 은 새 종류 3개에서도 난다(회고를 고침, 태그를 쓰는 할 일 수가 바뀜, 요약이 그사이 만들어지거나 고쳐짐). 앞 문서의 문구를 그대로 쓴다.
- 문구는 모두 ko/en i18n 키로 둔다.

## 6. 테스트 (vitest)
- `toProposal`: 새 종류 3개, `after: null`, `confirmRequired` 가 없을 때 `tainted` 로 대신
- 경고 창 판단: 위 표의 세 줄 + 필드 없음
- `summary_generate`: 처음/다시 만들기/`edited`/`ongoing` 문구, 진행 상태 셋(만드는 중·완료·실패)
- `retro_delete`·`tag_delete` 가 끼워 넣기로 그려지지 않음

## 7. 끝내기 전 확인
`pnpm lint`, `pnpm test`, `pnpm build` 통과 후 직접 눌러 본다:
1. "어제 회고 지워줘" → 적용 → 회고 사라짐 → 되돌리기 → 돌아옴
2. 지운 뒤 같은 날 회고를 새로 쓰고 되돌리기 → "되돌리지 못했어요"
3. "운동 태그 지워줘" → 적용 → 되돌리기 → 할 일의 태그와 색이 돌아옴
4. "지난주 요약 만들어줘" → 적용 → 만드는 중 → 완료 → 링크. 다시 부탁 → "다시 만들기" 확인 창
5. 커밋이 있는 날 회고 쓰기 → 카드 안 안내만 있고 창 없이 적용됨
6. 이어서 "더 짧게" → 질문 없이 새 제안
7. 위를 빗금이(좁은 카드)와 다크 모드에서도

**배포 순서**: 앞 문서와 같다. 이 FE 를 백엔드와 같이 또는 먼저 내보낸다.

끝나면 바꾼 파일, 디자인에 없어서 네가 정한 상태, 확인하지 못한 것을 보고한다. 커밋·푸시는 사용자가 시킬 때만 한다.
