from app.core.enums import MissionVerificationMethod
from tests.conftest import PNG_BYTES, PREFIX, VENUE, login, make_event, make_mission

PHOTO = MissionVerificationMethod.photo
TEXT = MissionVerificationMethod.text


def _verified_user(client, event):
    headers = login(client)
    pid = client.post(f"{PREFIX}/events/{event.id}/participation", headers=headers).json()["id"]
    res = client.post(
        f"{PREFIX}/participations/{pid}/verify", json={"latitude": VENUE[0], "longitude": VENUE[1]}, headers=headers
    )
    assert res.status_code == 200, res.text
    return headers


def _upload(client, headers):
    res = client.post(f"{PREFIX}/uploads/images", files={"file": ("a.png", PNG_BYTES, "image/png")}, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["url"]


def test_full_flow_to_experience_card(client, db):
    """MVP 성공 기준 (기획서 12.6): 인증 → 미션 → 완료 뱃지 → Experience Card."""
    event = make_event(db, thumbnail_image="http://testserver/media/thumb.png")
    photo = make_mission(db, event, PHOTO, title="사진 미션", sort_order=0)
    text = make_mission(db, event, TEXT, title="후기", sort_order=1)
    optional = make_mission(db, event, TEXT, required=False, title="선택 미션", sort_order=2)
    headers = _verified_user(client, event)

    missions = client.get(f"{PREFIX}/events/{event.id}/missions", headers=headers).json()
    assert missions["required_count"] == 2
    assert missions["is_verified"] is True
    assert [m["title"] for m in missions["items"]] == ["사진 미션", "후기", "선택 미션"]

    url = _upload(client, headers)
    first = client.post(f"{PREFIX}/missions/{photo.id}/submissions", json={"image": url}, headers=headers)
    assert first.status_code == 201, first.text
    assert first.json()["complete_badge"] is None

    # 선택 미션은 완료 조건에 들어가지 않음
    client.post(f"{PREFIX}/missions/{optional.id}/submissions", json={"text": "선택"}, headers=headers)

    last = client.post(f"{PREFIX}/missions/{text.id}/submissions", json={"text": "최고였어요"}, headers=headers)
    body = last.json()
    assert body["complete_badge"]["badge_type"] == "complete"
    card = body["experience_card"]
    assert card["user_image"] == url
    assert card["event_image"] == event.thumbnail_image
    assert card["venue"] == event.venue_name
    assert card["participation_badge"]["badge_type"] == "participation"

    summary = client.get(f"{PREFIX}/me/summary", headers=headers).json()
    assert summary["participation_badge_count"] == 1
    assert summary["complete_badge_count"] == 1
    assert summary["experience_card_count"] == 1

    cards = client.get(f"{PREFIX}/me/experience-cards", headers=headers).json()
    assert cards["total"] == 1

    patched = client.patch(f"{PREFIX}/experience-cards/{card['id']}", json={"memo": "추억"}, headers=headers)
    assert patched.json()["memo"] == "추억"
    # 다른 사람 카드는 보이지 않음
    assert client.get(f"{PREFIX}/experience-cards/{card['id']}", headers=login(client)).status_code == 404


def test_submission_requires_verification(client, db):
    event = make_event(db)
    mission = make_mission(db, event, TEXT)
    res = client.post(f"{PREFIX}/missions/{mission.id}/submissions", json={"text": "hi"}, headers=login(client))
    assert res.status_code == 403
    assert res.json()["code"] == "NOT_VERIFIED"


def test_submission_validation_and_duplicates(client, db):
    event = make_event(db)
    photo = make_mission(db, event, PHOTO)
    text = make_mission(db, event, TEXT)
    headers = _verified_user(client, event)

    assert client.post(f"{PREFIX}/missions/{photo.id}/submissions", json={}, headers=headers).json()["code"] == "IMAGE_REQUIRED"
    external = client.post(
        f"{PREFIX}/missions/{photo.id}/submissions", json={"image": "https://evil.example/a.png"}, headers=headers
    )
    assert external.json()["code"] == "INVALID_IMAGE_URL"
    assert client.post(f"{PREFIX}/missions/{text.id}/submissions", json={"text": "  "}, headers=headers).json()["code"] == "TEXT_REQUIRED"

    assert client.post(f"{PREFIX}/missions/{text.id}/submissions", json={"text": "ok"}, headers=headers).status_code == 201
    dup = client.post(f"{PREFIX}/missions/{text.id}/submissions", json={"text": "ok"}, headers=headers)
    assert dup.status_code == 409
    assert dup.json()["code"] == "ALREADY_SUBMITTED"


def test_unpublished_mission_hidden(client, db):
    event = make_event(db)
    hidden = make_mission(db, event, TEXT, is_published=False)
    assert client.get(f"{PREFIX}/events/{event.id}/missions").json()["items"] == []
    headers = _verified_user(client, event)
    assert client.post(f"{PREFIX}/missions/{hidden.id}/submissions", json={"text": "x"}, headers=headers).status_code == 404


def test_upload_rejects_non_image(client, db):
    headers = login(client)
    res = client.post(f"{PREFIX}/uploads/images", files={"file": ("a.png", b"not an image", "image/png")}, headers=headers)
    assert res.status_code == 400
    assert res.json()["code"] == "UNSUPPORTED_IMAGE_TYPE"
    assert client.post(f"{PREFIX}/uploads/images", files={"file": ("a.png", PNG_BYTES, "image/png")}).status_code == 401


def test_uploaded_image_is_served(client, db):
    url = _upload(client, login(client))
    path = url.removeprefix("http://testserver")
    res = client.get(path)
    assert res.status_code == 200
    assert res.content == PNG_BYTES
