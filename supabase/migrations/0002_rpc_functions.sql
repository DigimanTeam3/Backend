-- =====================================================================
-- DigimanTeam3 — Atomic RPC Functions (3)
-- verify_participation_and_grant_badge / submit_mission_and_unlock_reward
-- / accept_companion_request. Safe to re-run (CREATE OR REPLACE).
-- =====================================================================

CREATE OR REPLACE FUNCTION verify_participation_and_grant_badge(
    p_participation_id BIGINT,
    p_user_id BIGINT,
    p_method VARCHAR DEFAULT 'gps'
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_event_id BIGINT;
    v_status VARCHAR;
    v_badge_id BIGINT;
BEGIN
    SELECT event_id, status INTO v_event_id, v_status
    FROM participations
    WHERE id = p_participation_id AND user_id = p_user_id
    FOR UPDATE;

    IF v_event_id IS NULL THEN
        RAISE EXCEPTION 'PARTICIPATION_NOT_FOUND';
    END IF;
    IF v_status IN ('verified', 'completed') THEN
        RAISE EXCEPTION 'ALREADY_VERIFIED';
    END IF;

    UPDATE participations
    SET status = 'verified', verification_method = p_method, verified_at = NOW()
    WHERE id = p_participation_id;

    INSERT INTO badges (user_id, event_id, badge_type, badge_name, badge_name_ja, badge_image)
    VALUES (p_user_id, v_event_id, 'participation', '참여 뱃지', '参加バッジ', '/static/badges/badge-participation.svg')
    ON CONFLICT (user_id, event_id, badge_type) DO NOTHING;

    SELECT id INTO v_badge_id
    FROM badges
    WHERE user_id = p_user_id AND event_id = v_event_id AND badge_type = 'participation';

    RETURN jsonb_build_object(
        'participation_id', p_participation_id,
        'event_id', v_event_id,
        'status', 'verified',
        'participation_badge_id', v_badge_id
    );
END;
$$;

CREATE OR REPLACE FUNCTION submit_mission_and_unlock_reward(
    p_user_id BIGINT,
    p_mission_id BIGINT,
    p_submission_type VARCHAR,
    p_text_content VARCHAR DEFAULT NULL,
    p_image_url TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_event_id BIGINT;
    v_part_status VARCHAR;
    v_submission_id BIGINT;
    v_total_required INT;
    v_completed_required INT;
    v_part_badge_id BIGINT;
    v_comp_badge_id BIGINT;
    v_card_id BIGINT;
    v_event_image TEXT;
    v_event_date TIMESTAMPTZ;
    v_venue VARCHAR;
    v_venue_ja VARCHAR;
    v_first_photo TEXT;
    v_is_all_completed BOOLEAN := FALSE;
BEGIN
    SELECT event_id INTO v_event_id
    FROM missions
    WHERE id = p_mission_id AND is_published = TRUE;

    IF v_event_id IS NULL THEN
        RAISE EXCEPTION 'MISSION_NOT_FOUND';
    END IF;

    SELECT status INTO v_part_status
    FROM participations
    WHERE user_id = p_user_id AND event_id = v_event_id;

    IF v_part_status IS NULL OR v_part_status NOT IN ('verified', 'completed') THEN
        RAISE EXCEPTION 'NOT_VERIFIED';
    END IF;

    IF EXISTS (SELECT 1 FROM mission_submissions WHERE user_id = p_user_id AND mission_id = p_mission_id) THEN
        RAISE EXCEPTION 'ALREADY_SUBMITTED';
    END IF;

    INSERT INTO mission_submissions (
        mission_id, user_id, submission_type, text_content, image_url, verification_status
    )
    VALUES (
        p_mission_id, p_user_id, p_submission_type, p_text_content, p_image_url, 'approved'
    )
    RETURNING id INTO v_submission_id;

    SELECT COUNT(*) INTO v_total_required
    FROM missions
    WHERE event_id = v_event_id AND required = TRUE AND is_published = TRUE;

    SELECT COUNT(*) INTO v_completed_required
    FROM mission_submissions ms
    JOIN missions m ON m.id = ms.mission_id
    WHERE ms.user_id = p_user_id
      AND m.event_id = v_event_id
      AND m.required = TRUE
      AND m.is_published = TRUE
      AND ms.verification_status = 'approved';

    IF v_total_required > 0 AND v_completed_required >= v_total_required THEN
        v_is_all_completed := TRUE;

        UPDATE participations
        SET status = 'completed'
        WHERE user_id = p_user_id AND event_id = v_event_id;

        INSERT INTO badges (user_id, event_id, badge_type, badge_name, badge_name_ja, badge_image)
        VALUES (p_user_id, v_event_id, 'complete', '완전 정복 뱃지', '完全制覇バッジ', '/static/badges/badge-complete.svg')
        ON CONFLICT (user_id, event_id, badge_type) DO NOTHING;

        SELECT id INTO v_comp_badge_id
        FROM badges WHERE user_id = p_user_id AND event_id = v_event_id AND badge_type = 'complete';

        SELECT id INTO v_part_badge_id
        FROM badges WHERE user_id = p_user_id AND event_id = v_event_id AND badge_type = 'participation';

        SELECT image_url, start_date, venue_name, venue_name_ja
        INTO v_event_image, v_event_date, v_venue, v_venue_ja
        FROM events WHERE id = v_event_id;

        SELECT ms.image_url INTO v_first_photo
        FROM mission_submissions ms
        JOIN missions m ON m.id = ms.mission_id
        WHERE ms.user_id = p_user_id AND m.event_id = v_event_id AND ms.image_url IS NOT NULL
        ORDER BY ms.submitted_at ASC
        LIMIT 1;

        INSERT INTO experience_cards (
            user_id, event_id, participation_badge_id, complete_badge_id,
            event_image, user_image, event_date, venue, venue_ja
        )
        VALUES (
            p_user_id, v_event_id, v_part_badge_id, v_comp_badge_id,
            v_event_image, v_first_photo, v_event_date, v_venue, v_venue_ja
        )
        ON CONFLICT (user_id, event_id) DO NOTHING;

        SELECT id INTO v_card_id
        FROM experience_cards WHERE user_id = p_user_id AND event_id = v_event_id;
    END IF;

    RETURN jsonb_build_object(
        'submission_id', v_submission_id,
        'event_id', v_event_id,
        'completed_required', v_completed_required,
        'total_required', v_total_required,
        'is_all_completed', v_is_all_completed,
        'complete_badge_id', v_comp_badge_id,
        'experience_card_id', v_card_id
    );
END;
$$;

CREATE OR REPLACE FUNCTION accept_companion_request(
    p_post_id BIGINT,
    p_request_id BIGINT,
    p_author_id BIGINT
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_post_author BIGINT;
    v_capacity INT;
    v_meet_at TIMESTAMPTZ;
    v_req_user BIGINT;
    v_req_status VARCHAR;
    v_member_count INT;
    v_next_seat VARCHAR;
    v_seats VARCHAR[] := ARRAY['1A', '1B', '1C', '1D'];
BEGIN
    SELECT author_id, capacity, meet_at
    INTO v_post_author, v_capacity, v_meet_at
    FROM companion_posts WHERE id = p_post_id FOR UPDATE;

    IF v_post_author IS NULL THEN RAISE EXCEPTION 'POST_NOT_FOUND'; END IF;
    IF v_post_author <> p_author_id THEN RAISE EXCEPTION 'NOT_AUTHOR'; END IF;
    IF v_meet_at <= NOW() THEN RAISE EXCEPTION 'POST_CLOSED'; END IF;

    SELECT user_id, status INTO v_req_user, v_req_status
    FROM companion_requests WHERE id = p_request_id AND post_id = p_post_id FOR UPDATE;

    IF v_req_user IS NULL THEN RAISE EXCEPTION 'REQUEST_NOT_FOUND'; END IF;
    IF v_req_status <> 'PENDING' THEN RAISE EXCEPTION 'REQUEST_NOT_PENDING'; END IF;

    SELECT COUNT(*) INTO v_member_count FROM companion_members WHERE post_id = p_post_id;
    IF v_member_count >= v_capacity THEN RAISE EXCEPTION 'POST_FULL'; END IF;

    v_next_seat := v_seats[v_member_count + 1];

    INSERT INTO companion_members (post_id, user_id, seat)
    VALUES (p_post_id, v_req_user, v_next_seat);

    UPDATE companion_requests
    SET status = 'ACCEPTED', decided_at = NOW()
    WHERE id = p_request_id;

    -- 정원이 다 차면 남은 PENDING 신청 자동 REJECTED 처리
    IF v_member_count + 1 >= v_capacity THEN
        UPDATE companion_requests
        SET status = 'REJECTED', decided_at = NOW()
        WHERE post_id = p_post_id AND status = 'PENDING';
    END IF;

    RETURN jsonb_build_object(
        'post_id', p_post_id,
        'request_id', p_request_id,
        'assigned_seat', v_next_seat,
        'member_count', v_member_count + 1
    );
END;
$$;
