# Backend

한국 거주 일본인을 위한 행사 탐색·참여 인증·경험 수집 서비스의 백엔드 (FastAPI).

- 서비스 기획: [docs/SERVICE_PLAN.md](docs/SERVICE_PLAN.md)
- API 명세: [docs/API_SPEC.md](docs/API_SPEC.md) (최종 기준은 서버의 `/api/openapi.json`)

| 영역 | 기술 |
|---|---|
| API | FastAPI (REST) |
| DB | PostgreSQL + SQLAlchemy 2.0 (sync) + psycopg 3 |
| Migration | Alembic |
| Auth | LINE Login (OAuth 2.1 / OIDC) + 데모 로그인 → 서비스 JWT |
| Image | EC2 로컬 디스크 (`media/`) |

## 실행

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   /  macOS·Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # DATABASE_URL 비밀번호 등 채우기

createdb -U postgres team3        # DB 만들기 (또는 docker compose up -d)
alembic upgrade head              # 테이블 생성
python -m scripts.seed            # 테스트 행사·미션 넣기
uvicorn app.main:app --reload     # http://localhost:8000
```

| 주소 | 용도 |
|---|---|
| `http://localhost:8000/api/docs` | Swagger (API 직접 호출) |
| `http://localhost:8000/api/openapi.json` | 프론트 타입 생성용 |
| `http://localhost:8000/dev` | 개발용 테스트 페이지 (`DEV_PAGE_ENABLED=true`) |
| `GET /api/health`, `GET /api/health/db` | 서버 / DB 상태 |

테스트: `pytest` (인메모리 SQLite로 돌아가서 PostgreSQL 없이 실행됨)

### 개발용 테스트 페이지 (`/dev`)

프론트 없이 백엔드 흐름을 확인하는 페이지입니다: 데모·LINE 로그인 → 행사 선택 → 참여·위치 인증(실제 GPS 또는 좌표 입력) → 사진·텍스트 미션 제출 → 뱃지·Experience Card 확인.

- PC에서 확인: "행사장 좌표 넣기" → "아래 좌표로 인증"
- 휴대폰 실제 GPS: 위치 API는 HTTPS(또는 localhost)에서만 동작 → 배포 서버나 HTTPS 터널에서 확인
- `[DEMO] 광화문 겨울 빛 축제`는 인증 반경 1.5km로 시연용

### 데이터

- `python -m scripts.seed` : 서울 행사 12개 + 미션 (실행일 기준으로 진행 중·예정·종료가 섞이게 생성, 여러 번 실행해도 중복 없음, `--reset`으로 다시 넣기)
- `python -m scripts.import_seoul_events` : 서울 열린데이터광장 문화행사(OA-15486) 가져오기 (`SEOUL_OPEN_API_KEY` 필요, 같은 행사는 갱신, 기본은 끝나지 않은 행사만 저장, `--key sample`로 5건 테스트)

## 폴더 구조

```
app/
  main.py            앱 생성, CORS, 에러 핸들러, 라우터·정적 파일 등록
  core/              config(환경변수), security(JWT), exceptions(공통 에러), enums(코드값), time(UTC/KST)
  db/                base(Base·Mixin·enum 컬럼), session(engine·get_db)
  models/            SQLAlchemy 모델 (user, event, recruitment, participation, mission, badge)
  schemas/           Pydantic 요청/응답
  services/          비즈니스 로직 (line_auth, events, geo, rewards, media)
  api/
    deps.py          DB 세션, 현재 사용자(CurrentUser / OptionalUser), 페이지네이션
    router.py        도메인 라우터 모음
    routes/          auth, me, events, recruitments, participations, missions, experience_cards, uploads, health
  static/badges/     기본 뱃지 이미지 (디자인 확정 시 같은 파일명으로 교체)
  dev/index.html     개발용 테스트 페이지
alembic/             마이그레이션
scripts/             seed, import_seoul_events
tests/
```

흐름: `routes`(요청·응답) → `services`(로직) → `models`(DB).

## API 규칙

- 모든 경로는 `/api` 아래. 프론트 `VITE_API_BASE_URL` = `https://<서버>/api`
- 필드는 snake_case, 모든 엔드포인트에 `response_model` 지정 (프론트가 OpenAPI로 타입 생성)
- API를 바꾸면 `python -m scripts.export_openapi`로 [docs/openapi.json](docs/openapi.json)을 갱신해 같이 커밋 (안 하면 테스트 실패)
- 목록: `?page=1&size=20` → `{ items, total, page, size }`
- 시각: 응답은 KST ISO 8601 (`2026-11-29T14:00:00+09:00`), DB는 UTC
- 인증: `Authorization: Bearer <JWT>`
- 에러: `{ "code": "EVENT_NOT_FOUND", "message": "...", "detail": null }` — 프론트는 `code`로 문구 선택
- 이미지: `POST /api/uploads/images`로 올리고 받은 URL을 다른 API의 이미지 필드에 넣음 (외부 URL은 거부)

## DB·마이그레이션

- 모델은 `app.db.base.Base` 상속, 코드값 컬럼은 `str_enum()` (VARCHAR 저장 → 값 추가 시 마이그레이션 단순)
- 모델 변경: `alembic revision --autogenerate -m "..."` → 생성 파일 검토 → `alembic upgrade head`
- 새 모델 파일은 `app/models/__init__.py`에서 import
- 마이그레이션 파일은 커밋. 머지 후 head가 2개면 `alembic merge heads`

## LINE 로그인 연동 (프론트)

1. `GET /api/auth/line/authorize-url?redirect_uri=<callback>` → `{url, state, nonce}` (또는 프론트가 직접 URL 조립)
2. `state`, `nonce`를 sessionStorage에 저장하고 `url`로 이동
3. LINE이 `<callback>?code=...&state=...`로 돌려보냄 → 저장한 `state`와 같은지 확인
4. `POST /api/auth/line {code, redirect_uri, nonce}` → `{access_token, user, is_new_user}`

`redirect_uri`는 `.env`의 `LINE_REDIRECT_URIS`와 LINE 콘솔 Callback URL 둘 다에 등록돼 있어야 합니다.

## 보안

- `.env` 커밋 금지. `JWT_SECRET_KEY`, DB 비밀번호, `LINE_CHANNEL_SECRET`, API 키는 서버 환경변수에만
- 위치 좌표는 인증 판정에만 쓰고 저장하지 않음 (기획서 8.9)
- 운영 배포 시 `DEBUG=false`, `DEV_PAGE_ENABLED=false`, `DEMO_LOGIN_ENABLED`는 심사 기간만 true
