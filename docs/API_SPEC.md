# API 명세 (v0.3)

> 기준: [SERVICE_PLAN.md](SERVICE_PLAN.md) 7장(데이터)·8.10(API). **현재 서버에 구현된 31개 API 전체**를 담았습니다.
> 필드 단위 최종 기준은 OpenAPI입니다: 서버 실행 시 `/api/openapi.json`(Swagger `/api/docs`), 서버 없이 쓸 때는 이 레포의 [openapi.json](openapi.json).
> 프론트 타입 생성 예: `npx openapi-typescript <openapi.json 경로 또는 URL> -o src/api/schema.d.ts`

담당: **B1** = Backend 1 (Auth·User·Event·Recruitment·Participation·위치 인증) / **B2** = Backend 2 (Mission·Badge·Experience Card)

---

## 0. 공통 규칙

| 항목 | 규칙 |
|---|---|
| Base URL | `https://<서버>/api` (로컬 `http://localhost:8000/api`) → 프론트 `VITE_API_BASE_URL` |
| 형식 | JSON, 필드명 snake_case |
| 인증 | `Authorization: Bearer <access_token>` — 아래 표의 🔒는 필수, 🔓는 선택(보내면 `is_mine`·`my_*` 필드가 채워짐) |
| 시각 | 응답은 KST ISO 8601 `2026-11-29T14:00:00+09:00` / 날짜 쿼리는 `2026-11-29`(KST) |
| 목록 | `?page=1&size=20`(최대 100) → `{ "items": [], "total": 0, "page": 1, "size": 20 }` |
| 이미지 | `POST /uploads/images`로 업로드 → 받은 `url`을 다른 API 이미지 필드에 넣음. 외부 URL은 `INVALID_IMAGE_URL` |

### 에러 형식

```json
{ "code": "OUT_OF_RANGE", "message": "행사장 인증 범위 밖입니다.", "detail": { "distance_m": 812.5, "radius_m": 300 } }
```

프론트는 **`code`로 locales 문구를 고르고** `message`는 그대로 노출하지 않습니다. 401이면 로그아웃 처리.

| HTTP | code | 상황 |
|---|---|---|
| 400 | `BAD_REQUEST` 외 도메인별 코드 | 아래 각 API 참고 |
| 401 | `UNAUTHORIZED` / `INVALID_TOKEN` | 토큰 없음 / 만료·위조 |
| 403 | `FORBIDDEN` | 작성자·본인이 아님 |
| 404 | `NOT_FOUND`, `EVENT_NOT_FOUND`, `RECRUITMENT_NOT_FOUND`, `COMMENT_NOT_FOUND`, `PARTICIPATION_NOT_FOUND`, `MISSION_NOT_FOUND`, `CARD_NOT_FOUND` | 없는 리소스 |
| 409 | `CONFLICT`, `ALREADY_VERIFIED`, `ALREADY_SUBMITTED` | 중복 |
| 413 | `FILE_TOO_LARGE` | 업로드 용량 초과 |
| 422 | `VALIDATION_ERROR` (detail: `[{loc, msg, type}]`), `LOCATION_REQUIRED`, `INVALID_BOUNDS`, `INVALID_IMAGE_URL`, `IMAGE_REQUIRED`, `TEXT_REQUIRED` | 요청 값 오류 |
| 502 | `LINE_UNAVAILABLE` | LINE 서버 통신 실패 |
| 503 | `DB_UNAVAILABLE`, `LINE_NOT_CONFIGURED`, `LINE_MISCONFIGURED` | 서버 설정·연결 문제 |

---

## 1. 전체 엔드포인트 (31개)

🔒 로그인 필수 · 🔓 로그인 선택 · 표기 없음 = 로그인 불필요. 요청 본문은 JSON(업로드만 multipart).
"8.10"은 기획서 8.10에 원래 있던 API. 스키마(`Event`, `Recruitment` …)는 2장 이후 참고.

### 인증

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/auth/line/authorize-url` | | query `redirect_uri` | `{url, state, nonce}` | 400 `INVALID_REDIRECT_URI`, 503 `LINE_NOT_CONFIGURED`·`LINE_MISCONFIGURED` | B1 |
| POST | `/auth/line` | | `{code, redirect_uri, nonce?}` | `TokenResponse` | 401 `LINE_AUTH_FAILED`, 502 `LINE_UNAVAILABLE` | B1 |
| POST | `/auth/demo-login` | | `{language?}` | 201 `TokenResponse` | 403 `DEMO_LOGIN_DISABLED` | B1 |

### 사용자 / My Page

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/me` (8.10) | 🔒 | | `User` | 401 | B1 |
| PATCH | `/me` | 🔒 | `{nickname?, bio?, profile_image?, language?}` | `User` | 422 `INVALID_IMAGE_URL` | B1 |
| GET | `/me/summary` | 🔒 | | `MySummary` | | B1 |
| GET | `/me/participations` | 🔒 | query `status?`, `page`, `size` | `Page<{participation, event}>` | | B1 |
| GET | `/me/recruitments` | 🔒 | query `page`, `size` | `Page<Recruitment>` | | B1 |
| GET | `/me/badges` (8.10) | 🔒 | query `badge_type?`, `page`, `size` | `Page<Badge>` | | B2 |
| GET | `/me/experience-cards` (8.10) | 🔒 | query `page`, `size` | `Page<ExperienceCard>` | | B2 |

### 행사

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/events` (8.10) | | query: 4장 표 | `Page<EventSummary>` | 422 `LOCATION_REQUIRED` | B1 |
| GET | `/events/map` | | query `sw_lat, sw_lng, ne_lat, ne_lng`, `category?`, `date_from?`, `date_to?` | `{items: EventSummary[]}` | 422 `INVALID_BOUNDS` | B1 |
| GET | `/events/{event_id}` (8.10) | 🔓 | | `EventDetail` | 404 `EVENT_NOT_FOUND` | B1 |

### 동행 모집 / 댓글

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/events/{event_id}/recruitments` (8.10) | 🔓 | query `page`, `size` | `Page<Recruitment>` (최신순) | 404 `EVENT_NOT_FOUND` | B1 |
| POST | `/events/{event_id}/recruitments` (8.10) | 🔒 | `{title, content, image?}` | 201 `Recruitment` | 404, 422 | B1 |
| GET | `/recruitments/{recruitment_id}` | 🔓 | | `Recruitment` | 404 `RECRUITMENT_NOT_FOUND` | B1 |
| PATCH | `/recruitments/{recruitment_id}` | 🔒 | `{title?, content?, image?}` | `Recruitment` | 403 `FORBIDDEN`, 404 | B1 |
| DELETE | `/recruitments/{recruitment_id}` | 🔒 | | 204 | 403, 404 | B1 |
| GET | `/recruitments/{recruitment_id}/comments` | 🔓 | query `page`, `size` | `Page<Comment>` (오래된 순) | 404 | B1 |
| POST | `/recruitments/{recruitment_id}/comments` (8.10) | 🔒 | `{content}` | 201 `Comment` | 404, 422 | B1 |
| DELETE | `/comments/{comment_id}` | 🔒 | | 204 | 403, 404 `COMMENT_NOT_FOUND` | B1 |

### 참여 / 위치 인증

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| POST | `/events/{event_id}/participation` (8.10) | 🔒 | | 201 새로 생성 / 200 기존 `Participation` | 400 `EVENT_ENDED`, 404 | B1 |
| GET | `/events/{event_id}/participation` | 🔒 | | `Participation` | 404 `PARTICIPATION_NOT_FOUND` | B1 |
| POST | `/participations/{participation_id}/verify` (8.10) | 🔒 | `{latitude, longitude, accuracy?}` | `{participation, distance_m, badge}` | 400 `OUT_OF_RANGE`·`LOW_ACCURACY`·`EVENT_NOT_STARTED`·`EVENT_ENDED`, 403, 409 `ALREADY_VERIFIED` | B1 |

### 미션 / Experience Card

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/events/{event_id}/missions` (8.10) | 🔓 | | `{items: Mission[], required_count, my_completed_required_count, is_verified}` | 404 | B2 |
| POST | `/missions/{mission_id}/submissions` (8.10) | 🔒 | photo `{image, text?}` / text `{text}` | 201 `{submission, complete_badge, experience_card}` | 403 `NOT_VERIFIED`, 409 `ALREADY_SUBMITTED`, 422 `IMAGE_REQUIRED`·`TEXT_REQUIRED`·`INVALID_IMAGE_URL` | B2 |
| GET | `/experience-cards/{card_id}` | 🔒 | | `ExperienceCard` | 404 `CARD_NOT_FOUND` | B2 |
| PATCH | `/experience-cards/{card_id}` | 🔒 | `{memo?, user_image?}` | `ExperienceCard` | 404, 422 | B2 |

### 공통

| Method | Endpoint | 인증 | 요청 | 응답 | 주요 에러 | 담당 |
| --- | --- | --- | --- | --- | --- | --- |
| POST | `/uploads/images` | 🔒 | multipart `file` | 201 `{url, content_type, size}` | 400 `UNSUPPORTED_IMAGE_TYPE`·`EMPTY_FILE`, 413 `FILE_TOO_LARGE` | 공통 |
| GET | `/health` | | | `{status: "ok"}` | | 공통 |
| GET | `/health/db` | | | `{status: "ok"}` | 503 `DB_UNAVAILABLE` | 공통 |

정적 파일(`/api` 밖): `/media/...` 업로드 이미지, `/static/badges/badge-{participation|complete}.svg` 기본 뱃지

---

## 2. Auth

### `TokenResponse` (로그인 공통 응답)
```json
{ "access_token": "eyJ...", "token_type": "bearer", "expires_in": 86400, "user": User, "is_new_user": true }
```

### LINE 로그인
1. `GET /auth/line/authorize-url?redirect_uri=<callback>` → `{ "url", "state", "nonce" }`
2. 프론트는 `state`·`nonce`를 sessionStorage에 저장하고 `url`로 이동
3. LINE이 `<callback>?code=&state=`로 돌려보냄 → 저장한 `state`와 비교 (다르면 중단)
4. `POST /auth/line` `{ "code", "redirect_uri", "nonce" }` → `TokenResponse` (처음이면 가입)

에러: `400 INVALID_REDIRECT_URI`(등록되지 않은 callback), `401 LINE_AUTH_FAILED`, `502 LINE_UNAVAILABLE`, `503 LINE_NOT_CONFIGURED`

### 데모 로그인
`POST /auth/demo-login` `{ "language": "ja" }`(선택) → 201 `TokenResponse`. **요청마다 새 게스트 계정**을 만듭니다(체험자끼리 기록이 섞이지 않음). 비활성화 시 `403 DEMO_LOGIN_DISABLED`.

---

## 3. User / My Page

### `User`
```json
{ "id": 1, "provider": "line", "nickname": "Hana", "email": null, "language": "ja",
  "profile_image": "https://profile.line-scdn.net/...", "bio": null, "is_admin": false, "created_at": "..." }
```

- `PATCH /me` `{ nickname?(1~30), bio?(~300), profile_image?(업로드 URL|null), language? }` — 보낸 필드만 수정
- `GET /me/summary` → `{ participated_event_count, verified_event_count, participation_badge_count, complete_badge_count, experience_card_count, recruitment_count }`
- `GET /me/participations?status=joined|verified` → `Page<{ participation: Participation, event: EventSummary }>` (여기서 `event.recruitment_count`는 0)
- `GET /me/recruitments` → `Page<Recruitment>`
- `GET /me/badges?badge_type=participation|complete` → `Page<Badge>`
- `GET /me/experience-cards` → `Page<ExperienceCard>`

---

## 4. Event

### `EventSummary` (목록·지도)
```json
{
  "id": 10, "name": "서울 청계천 등불 축제", "category": "festival", "thumbnail_image": null,
  "start_datetime": "2026-11-23T10:00:00+09:00", "end_datetime": "2026-12-11T23:59:00+09:00",
  "venue_name": "청계광장", "region": "jongno", "latitude": 37.5693, "longitude": 126.9784,
  "is_free": true, "fee_text": null,
  "status": "ongoing", "is_verifiable_now": true, "recruitment_count": 3, "distance_m": null
}
```

### `EventDetail` = `EventSummary` +
`description`, `address`, `verification_radius`(m), `participation_information`, `organizer`, `official_url`, `mission_count`, `my_participation`(로그인 시 `Participation | null`)

### `GET /events`
| Query | 설명 |
|---|---|
| `q` | 행사명·장소·주소·소개 검색 |
| `category` | 여러 개 가능 `?category=festival&category=exhibition` |
| `region` | 자치구 코드, 여러 개 가능 |
| `date_from`, `date_to` | 이 기간(KST)과 겹치는 행사 |
| `is_free` | `true` 무료만 / `false` 유료만 |
| `recruiting` | `true` 모집글 있는 행사만 |
| `verifiable` | `true` 지금 진행 중(인증 가능)인 행사만 |
| `include_ended` | 기본 `false` (종료 행사 제외) |
| `sort` | `start_asc`(기본) · `start_desc` · `distance` |
| `lat`, `lng` | 함께 보내면 `distance_m` 계산. `sort=distance`에는 필수 (저장하지 않음) |

### `GET /events/map?sw_lat=&sw_lng=&ne_lat=&ne_lng=`
카카오맵 `getBounds()` 범위의 행사 `{ "items": [EventSummary] }` (최대 300, `category`·`date_from`·`date_to`·`include_ended` 지원)

---

## 5. Recruitment / Comment

### `Recruitment`
```json
{ "id": 5, "event_id": 10, "event_name": "서울 청계천 등불 축제",
  "author": { "id": 1, "nickname": "Hana", "profile_image": null },
  "title": "토요일 같이 가실 분!", "content": "오후 6시 입구에서", "image": null,
  "comment_count": 2, "is_mine": false, "created_at": "...", "updated_at": "..." }
```
### `Comment`
```json
{ "id": 7, "recruitment_id": 5, "author": { ... }, "content": "저도 갈래요!", "is_mine": false, "created_at": "..." }
```

- 작성 `{ title(1~100), content(1~2000), image? }` / 수정은 보낸 필드만 / 댓글 `{ content(1~500) }`
- 모집글 목록은 최신순, 댓글은 오래된 순. 모집글 삭제 시 댓글도 삭제
- 매칭·참여자 확정 기능 없음 (기획서 6.6)

---

## 6. Participation / 위치 인증

### `Participation`
```json
{ "id": 3, "event_id": 10, "user_id": 1, "status": "verified", "verification_method": "gps",
  "verified_at": "2026-11-29T18:03:00+09:00", "created_at": "..." }
```

- `POST /events/{id}/participation` — 새로 만들면 201, **이미 있으면 기존 기록 200** / 종료된 행사는 `400 EVENT_ENDED`
- `POST /participations/{id}/verify` `{ latitude, longitude, accuracy? }` (Geolocation 값 그대로)
  - 성공 200 → `{ participation, distance_m, badge }` (참여 뱃지 발급)
  - 서버가 행사 좌표와의 거리(하버사인)를 계산해 `verification_radius` 이내면 성공. **좌표는 저장하지 않음**

| HTTP | code | detail |
|---|---|---|
| 400 | `OUT_OF_RANGE` | `{ distance_m, radius_m }` → "N m 더 가까이" 안내 가능 |
| 400 | `LOW_ACCURACY` | `{ accuracy, max_accuracy }` (기본 상한 200m) |
| 400 | `EVENT_NOT_STARTED` / `EVENT_ENDED` | `{ start_datetime, end_datetime }` |
| 409 | `ALREADY_VERIFIED` | `{ participation }` |
| 403 | `FORBIDDEN` | 본인 참여 기록이 아님 |

위치 권한 거부·GPS 실패·네트워크 오류는 프론트에서 처리합니다.

---

## 7. Mission / Badge / Experience Card

### `GET /events/{id}/missions` 🔓
```json
{
  "items": [
    { "id": 21, "event_id": 10, "title": "대표 등불 앞에서 사진 찍기", "description": "...",
      "difficulty": "easy", "verification_method": "photo", "required": true, "sort_order": 0,
      "my_submission": null }
  ],
  "required_count": 2, "my_completed_required_count": 0, "is_verified": false
}
```
`is_verified`: 내가 이 행사 위치 인증을 했는지 (= 제출 가능 여부)

### `POST /missions/{id}/submissions` 🔒
- photo 미션 `{ "image": "<업로드 URL>", "text"?: "..." }` / text 미션 `{ "text": "..." }`
- 위치 인증 전 `403 NOT_VERIFIED`, 중복 `409 ALREADY_SUBMITTED`, 값 누락 `422 IMAGE_REQUIRED`·`TEXT_REQUIRED`
- MVP는 **제출 즉시 승인**(`verification_status: "approved"`)
- 응답 201:
```json
{ "submission": Submission, "complete_badge": Badge | null, "experience_card": ExperienceCard | null }
```
공개된 **필수 미션을 모두 제출한 순간** 완료 뱃지와 Experience Card가 함께 내려옵니다 (선택 미션은 조건에 포함 안 됨).

### `Badge`
```json
{ "id": 8, "event_id": 10, "badge_type": "participation",
  "badge_image": "http://localhost:8000/static/badges/badge-participation.svg", "acquired_at": "...",
  "event": { "id": 10, "name": "...", "venue_name": "...", "thumbnail_image": null, "start_datetime": "...", "end_datetime": "..." } }
```

### `ExperienceCard`
```json
{ "id": 2, "event": EventBrief, "event_date": "2026-11-29", "venue": "청계광장",
  "event_image": null, "user_image": "http://localhost:8000/media/images/202611/abc.png", "memo": null,
  "participation_badge": Badge, "complete_badge": Badge, "created_at": "..." }
```
- `event_date`: 실제로 위치 인증한 날(KST) / `user_image`: 첫 사진 미션 제출 사진
- `PATCH /experience-cards/{id}` `{ memo?(~500), user_image?(업로드 URL) }`

---

## 8. 이미지 업로드

`POST /uploads/images` (multipart, 필드명 `file`) → 201 `{ "url", "content_type", "size" }`
- jpg·png·gif·webp (파일 내용으로 판별), 최대 10MB (`MAX_UPLOAD_MB`)
- 업로드 전 프론트에서 리사이즈·압축 권장
- 에러: `400 EMPTY_FILE`·`UNSUPPORTED_IMAGE_TYPE`, `413 FILE_TOO_LARGE`

---

## 9. 코드값

| 이름 | 값 |
|---|---|
| `category` | `festival` 축제, `exhibition` 전시, `performance` 공연, `sports` 스포츠, `traditional` 전통문화, `experience` 체험, `korea_japan` 한일교류, `etc` 기타 |
| `region` (서울 자치구) | `gangnam` `gangdong` `gangbuk` `gangseo` `gwanak` `gwangjin` `guro` `geumcheon` `nowon` `dobong` `dongdaemun` `dongjak` `mapo` `seodaemun` `seocho` `seongdong` `seongbuk` `songpa` `yangcheon` `yeongdeungpo` `yongsan` `eunpyeong` `jongno` `jung` `jungnang` `etc` |
| `event.status` | `upcoming` `ongoing` `ended` (일시로 서버 계산) |
| `participation.status` | `joined` `verified` |
| `verification_method` | 참여: `gps` / 미션: `photo` `text` |
| `verification_status` | `pending` `approved` `rejected` |
| `badge_type` | `participation` `complete` |
| `difficulty` | `easy` `normal` `hard` |
| `provider` | `line` `demo` |
| `language` | `ja` `ko` |

화면 문구는 프론트 locales에서 코드값 → 문구로 바꿉니다 (`category.festival` 등).

---

## 10. 구현 시 결정한 사항 (기획서 불일치 정리)

| 항목 | 결정 |
|---|---|
| 비용 필드 | Event에 `is_free`, `fee_text` 추가 (기획서 7.4 반영) |
| 인증 기록 | 별도 Verification 테이블 없이 Participation에 `status`·`verification_method`·`verified_at` |
| 행사 상태 | `status`를 저장하지 않고 시작·종료 일시로 계산 |
| 지역 | 핵심 타겟이 서울 거주자이므로 `region` = 서울 25개 자치구 |
| 미션 유형 | MVP는 사진·텍스트만 (위치·퀴즈·QR은 LATER) |
| 미션 검수 | 제출 즉시 승인. `Mission.is_published`는 AI 미션 승인(SHOULD)용으로 미리 둠 |
| 행사 저장(찜) | MVP 제외 (LATER) |
| 로그인 | LINE + 데모(게스트). 이메일·비밀번호 로그인 없음 |
| 행사 등록 | API 없이 시드 스크립트·서울시 Open API 가져오기 스크립트로 |
| 외부 원본 | 서울시 API 원본 한 건을 `events.source_data`(JSONB)에 그대로 보관. 출연자·테마·이용시간 등 AI 미션 생성 입력용이며 **API 응답에는 포함하지 않음** |

## 11. 다음 (SHOULD, 미구현)

| Method | Endpoint | 기능 |
| --- | --- | --- |
| POST | `/admin/events/{event_id}/mission-candidates` | AI 미션 후보 생성 (운영자) |
| PATCH | `/admin/missions/{mission_id}` | 미션 승인·게시 (운영자) |
| POST | `/ai/chat` | 행사 데이터 기반 AI 챗봇 |
| GET / POST | `/events/{event_id}/reviews` | 행사 리뷰 (인증한 사용자만 작성) |
