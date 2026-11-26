-- =====================================================================
-- DigimanTeam3 — Supabase Canonical Schema (2026-11-27)
-- Aligned 100% with DigimanTeam3/Frontend (S01~S18) & Seoul OA-15486
-- =====================================================================

-- 1. users (LINE OIDC + Demo Guest Login)
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    provider      VARCHAR(20)  NOT NULL DEFAULT 'demo',     -- 'line' | 'demo'
    line_user_id  VARCHAR(128) UNIQUE,                      -- LINE id_token sub (demo is NULL)
    email         VARCHAR(255) UNIQUE,                      -- optional
    display_name  VARCHAR(50)  NOT NULL,                    -- Frontend AuthUser.displayName / UserSummary.nickname
    picture_url   TEXT,                                     -- Frontend AuthUser.pictureUrl
    bio           VARCHAR(300) NOT NULL DEFAULT '',
    language      VARCHAR(10)  NOT NULL DEFAULT 'ja',       -- 'ja' | 'ko'
    is_admin      BOOLEAN      NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 2. events (서울 열린데이터광장 OA-15486 / OA-2269 / 시드 통합)
CREATE TABLE IF NOT EXISTS events (
    id                   BIGSERIAL PRIMARY KEY,
    source               VARCHAR(30)  NOT NULL DEFAULT 'seed',  -- 'seed' | 'seoul_culture' | 'seoul_reservation' | 'manual'
    external_id          VARCHAR(128),                          -- 멱등 수집 키
    title                VARCHAR(255) NOT NULL,                 -- 한국어 원문
    title_ja             VARCHAR(255),                          -- 일본어 번역 (없으면 NULL → FE fallback to title)
    category             VARCHAR(20)  NOT NULL DEFAULT 'festival'
                         CHECK (category IN ('festival', 'exhibition', 'performance')),
    raw_category         VARCHAR(60)  NOT NULL DEFAULT '',      -- 서울시 원본 CODENAME 보관
    area                 VARCHAR(30)  NOT NULL DEFAULT 'jongno-jung'
                         CHECK (area IN ('jongno-jung', 'mapo-seodaemun', 'yongsan-yeouido', 'gangnam-songpa')),
    region               VARCHAR(40)  NOT NULL DEFAULT '종로구', -- 서울 25개 자치구 원본
    start_date           TIMESTAMPTZ  NOT NULL,                 -- Frontend startDate
    end_date             TIMESTAMPTZ  NOT NULL,                 -- Frontend endDate
    venue_name           VARCHAR(255) NOT NULL,
    venue_name_ja        VARCHAR(255),
    address              VARCHAR(500) NOT NULL DEFAULT '',
    address_ja           VARCHAR(500),
    hours                VARCHAR(200),
    hours_ja             VARCHAR(200),
    is_free              BOOLEAN      NOT NULL DEFAULT TRUE,
    fee                  VARCHAR(150),
    fee_ja               VARCHAR(150),
    reservation_required BOOLEAN      NOT NULL DEFAULT FALSE,
    how_to_join          TEXT,
    how_to_join_ja       TEXT,
    description          TEXT         NOT NULL DEFAULT '',
    description_ja       TEXT,
    lat                  DOUBLE PRECISION,                      -- WGS84 (NULL이면 3D 지도 마커 제외)
    lng                  DOUBLE PRECISION,                      -- WGS84
    verification_radius  INTEGER      NOT NULL DEFAULT 300,     -- 기본 300m (데모 실내 행사 500m)
    image_url            TEXT,
    organizer            VARCHAR(255) NOT NULL DEFAULT '',
    official_url         TEXT,
    source_data          JSONB,                                 -- 원본 API JSON (API 응답 제외, AI 입력용)
    synced_at            TIMESTAMPTZ,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_events_source_external
    ON events (source, external_id)
    WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_dates ON events (start_date, end_date);
CREATE INDEX IF NOT EXISTS idx_events_cat_area ON events (category, area);
CREATE INDEX IF NOT EXISTS idx_events_coords ON events (lat, lng) WHERE lat IS NOT NULL AND lng IS NOT NULL;

-- 3. companion_posts (S06~S08 동행 모집 — Frontend CompanionPostSummary/Detail 100% 정렬)
CREATE TABLE IF NOT EXISTS companion_posts (
    id          BIGSERIAL PRIMARY KEY,
    event_id    BIGINT      NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    author_id   BIGINT      NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    intro       VARCHAR(60) NOT NULL,                           -- 1~60자 한 줄 소개
    meet_at     TIMESTAMPTZ NOT NULL,                           -- 만남 시각
    capacity    INTEGER     NOT NULL CHECK (capacity BETWEEN 2 AND 4),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_companion_posts_event ON companion_posts (event_id, meet_at ASC);

-- 4. companion_members (티켓 좌석 1A=작성자, 1B~1D=수락된 동행자)
CREATE TABLE IF NOT EXISTS companion_members (
    id         BIGSERIAL PRIMARY KEY,
    post_id    BIGINT      NOT NULL REFERENCES companion_posts(id) ON DELETE CASCADE,
    user_id    BIGINT      NOT NULL REFERENCES users(id)           ON DELETE CASCADE,
    seat       VARCHAR(4)  NOT NULL CHECK (seat IN ('1A', '1B', '1C', '1D')),
    joined_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_companion_member_user UNIQUE (post_id, user_id),
    CONSTRAINT uq_companion_member_seat UNIQUE (post_id, seat)
);

-- 5. companion_requests (S08 동행 신청 & 수락/거절)
CREATE TABLE IF NOT EXISTS companion_requests (
    id          BIGSERIAL PRIMARY KEY,
    post_id     BIGINT      NOT NULL REFERENCES companion_posts(id) ON DELETE CASCADE,
    user_id     BIGINT      NOT NULL REFERENCES users(id)           ON DELETE CASCADE,
    status      VARCHAR(20) NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'ACCEPTED', 'REJECTED')),
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_companion_request_user UNIQUE (post_id, user_id)
);

-- 6. participations (S09~S10 도착 인증 결과 — 사용자 원시 GPS 좌표 미저장)
CREATE TABLE IF NOT EXISTS participations (
    id                  BIGSERIAL PRIMARY KEY,
    user_id             BIGINT      NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    event_id            BIGINT      NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    status              VARCHAR(20) NOT NULL DEFAULT 'joined'
                        CHECK (status IN ('joined', 'verified', 'completed')),
    verification_method VARCHAR(20),                            -- 'gps'
    verified_at         TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_participations_user_event UNIQUE (user_id, event_id)
);

-- 7. missions (S11 행사별 미션)
CREATE TABLE IF NOT EXISTS missions (
    id                  BIGSERIAL PRIMARY KEY,
    event_id            BIGINT       NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    title               VARCHAR(150) NOT NULL,
    title_ja            VARCHAR(150),
    description         TEXT         NOT NULL DEFAULT '',
    description_ja      TEXT,
    difficulty          VARCHAR(20)  NOT NULL DEFAULT 'easy'
                        CHECK (difficulty IN ('easy', 'normal', 'hard')),
    verification_method VARCHAR(20)  NOT NULL CHECK (verification_method IN ('photo', 'text')),
    required            BOOLEAN      NOT NULL DEFAULT TRUE,
    is_published        BOOLEAN      NOT NULL DEFAULT TRUE,     -- AI 후보는 검수 전 FALSE
    source              VARCHAR(20)  NOT NULL DEFAULT 'manual', -- 'manual' | 'ai_generated'
    sort_order          INTEGER      NOT NULL DEFAULT 1,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_missions_event_pub ON missions (event_id, is_published, sort_order);

-- 8. mission_submissions (S12 미션 제출 — 텍스트 최대 200자)
CREATE TABLE IF NOT EXISTS mission_submissions (
    id                  BIGSERIAL PRIMARY KEY,
    mission_id          BIGINT      NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    user_id             BIGINT      NOT NULL REFERENCES users(id)    ON DELETE CASCADE,
    submission_type     VARCHAR(20) NOT NULL CHECK (submission_type IN ('photo', 'text')),
    text_content        VARCHAR(200),
    image_url           TEXT,                                   -- Supabase Storage Public URL
    verification_status VARCHAR(20) NOT NULL DEFAULT 'approved'
                        CHECK (verification_status IN ('approved', 'pending', 'rejected')),
    submitted_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_submission_user_mission UNIQUE (user_id, mission_id)
);

-- 9. badges (S10 참여 뱃지, S13 완료 뱃지)
CREATE TABLE IF NOT EXISTS badges (
    id            BIGSERIAL PRIMARY KEY,
    user_id       BIGINT       NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    event_id      BIGINT       NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    badge_type    VARCHAR(20)  NOT NULL CHECK (badge_type IN ('participation', 'complete')),
    badge_name    VARCHAR(100) NOT NULL DEFAULT '',
    badge_name_ja VARCHAR(100) NOT NULL DEFAULT '',
    badge_image   TEXT,
    acquired_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_badges_user_event_type UNIQUE (user_id, event_id, badge_type)
);

-- 10. experience_cards (S13~S15 Experience Card)
CREATE TABLE IF NOT EXISTS experience_cards (
    id                     BIGSERIAL PRIMARY KEY,
    user_id                BIGINT NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    event_id               BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    participation_badge_id BIGINT REFERENCES badges(id) ON DELETE SET NULL,
    complete_badge_id      BIGINT REFERENCES badges(id) ON DELETE SET NULL,
    event_image            TEXT,
    user_image             TEXT,                                -- 첫 사진 미션 제출 사진
    event_date             TIMESTAMPTZ,
    venue                  VARCHAR(255) NOT NULL DEFAULT '',
    venue_ja               VARCHAR(255),
    memo                   VARCHAR(500) NOT NULL DEFAULT '',
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_cards_user_event UNIQUE (user_id, event_id)
);

-- 11. saved_conditions (S17 予約券 — AI 창구 검색 조건 저장)
CREATE TABLE IF NOT EXISTS saved_conditions (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label_ja    VARCHAR(120) NOT NULL DEFAULT '',
    date_from   DATE,
    date_to     DATE,
    area        VARCHAR(30),
    category    VARCHAR(20),
    companion   VARCHAR(20),                                    -- 'alone' | 'together' | NULL
    keywords    JSONB       NOT NULL DEFAULT '[]'::jsonb,
    notify_line BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 12. notifications (S18 LINE 신규 행사 알림) & chat_messages (Tier 3 선택)
CREATE TABLE IF NOT EXISTS notifications (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT      NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    event_id     BIGINT      NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    condition_id BIGINT      REFERENCES saved_conditions(id) ON DELETE SET NULL,
    channel      VARCHAR(20) NOT NULL DEFAULT 'line',
    message_ja   TEXT        NOT NULL DEFAULT '',
    sent_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          BIGSERIAL PRIMARY KEY,
    post_id     BIGINT      NOT NULL REFERENCES companion_posts(id) ON DELETE CASCADE,
    sender_id   BIGINT      NOT NULL REFERENCES users(id)           ON DELETE CASCADE,
    content     VARCHAR(500) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
