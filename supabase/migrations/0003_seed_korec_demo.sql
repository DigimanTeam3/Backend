-- =====================================================================
-- DigimanTeam3 — Mandatory Indoor Demo Event Seed (KOREC Shinchon)
-- Supports Frontend Test Plan #25 & 11/29 Finals Hands-On Demo
-- Safe to run multiple times (idempotent upsert / conditional insert)
-- =====================================================================

INSERT INTO events (
    source, external_id, title, title_ja, category, raw_category,
    area, region, start_date, end_date,
    venue_name, venue_name_ja, address, address_ja,
    hours, hours_ja, is_free, fee, fee_ja, reservation_required,
    how_to_join, how_to_join_ja, description, description_ja,
    lat, lng, verification_radius, organizer
)
VALUES (
    'seed',
    'demo-korec-shinchon-2026',
    '신촌 한일 컬처 데모 페스타',
    '新村・日韓カルチャー体験フェスタ',
    'festival',
    '한일교류',
    'mapo-seodaemun',
    '서대문구',
    '2026-11-26T00:00:00+09:00',
    '2026-12-05T23:59:00+09:00',
    'KOREC 신촌',
    'KOREC 新村',
    '서울특별시 서대문구 명물길 46, 4·5층',
    'ソウル特別市 西大門区 名物キル 46, 4・5階',
    '매일 09:30 – 20:00',
    '毎日 09:30 – 20:00',
    TRUE,
    NULL,
    NULL,
    FALSE,
    '현장 방문 후 개찰 인증을 눌러 참여하세요',
    '会場に着いたら「改札できます」を押して参加してください',
    'KOREC 신촌에서 진행되는 한일 청년 문화 교류 및 해커톤 현장 체험 데모 행사입니다.',
    'KOREC新村で開催される日韓カルチャー交流＆ハッカソン現地体験デモイベントです。',
    37.558514,
    126.939060,
    500,
    'KOREC / DigiMan Team 3'
)
ON CONFLICT (source, external_id) WHERE external_id IS NOT NULL
DO UPDATE SET
    title_ja = EXCLUDED.title_ja,
    start_date = EXCLUDED.start_date,
    end_date = EXCLUDED.end_date,
    lat = EXCLUDED.lat,
    lng = EXCLUDED.lng,
    verification_radius = EXCLUDED.verification_radius,
    updated_at = NOW();

INSERT INTO missions (
    event_id, title, title_ja, description, description_ja,
    difficulty, verification_method, required, is_published, source, sort_order
)
SELECT e.id, '행사장 포토존 인증샷', '会場のフォトスポットを撮ろう',
       '행사장 분위기를 담은 사진 1장을 올려주세요.', '会場の雰囲気が伝わる写真を1枚アップしよう！',
       'easy', 'photo', TRUE, TRUE, 'manual', 1
FROM events e
WHERE e.source = 'seed' AND e.external_id = 'demo-korec-shinchon-2026'
  AND NOT EXISTS (
      SELECT 1 FROM missions m WHERE m.event_id = e.id AND m.sort_order = 1
  );

INSERT INTO missions (
    event_id, title, title_ja, description, description_ja,
    difficulty, verification_method, required, is_published, source, sort_order
)
SELECT e.id, '오늘의 한 줄 소감 남기기', '今日のひとこと感想を書こう',
       '행사에 참여한 소감을 200자 이내로 남겨주세요.', '参加した感想を200文字以内で残そう！',
       'easy', 'text', TRUE, TRUE, 'manual', 2
FROM events e
WHERE e.source = 'seed' AND e.external_id = 'demo-korec-shinchon-2026'
  AND NOT EXISTS (
      SELECT 1 FROM missions m WHERE m.event_id = e.id AND m.sort_order = 2
  );
