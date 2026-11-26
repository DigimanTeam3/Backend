from tests.conftest import PREFIX, VENUE, days, login, make_event


def _join(client, event_id, headers):
    return client.post(f"{PREFIX}/events/{event_id}/participation", headers=headers)


def test_participation_is_idempotent(client, db):
    event = make_event(db)
    headers = login(client)
    first = _join(client, event.id, headers)
    second = _join(client, event.id, headers)
    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["status"] == "joined"
    assert client.get(f"{PREFIX}/events/{event.id}/participation", headers=headers).json()["id"] == first.json()["id"]


def test_verify_success_issues_participation_badge(client, db):
    event = make_event(db)
    headers = login(client)
    pid = _join(client, event.id, headers).json()["id"]

    res = client.post(
        f"{PREFIX}/participations/{pid}/verify",
        json={"latitude": VENUE[0] + 0.001, "longitude": VENUE[1], "accuracy": 15},  # 약 111m
        headers=headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["participation"]["status"] == "verified"
    assert body["participation"]["verification_method"] == "gps"
    assert 100 < body["distance_m"] < 120
    assert body["badge"]["badge_type"] == "participation"

    badges = client.get(f"{PREFIX}/me/badges", headers=headers).json()
    assert badges["total"] == 1

    again = client.post(
        f"{PREFIX}/participations/{pid}/verify", json={"latitude": VENUE[0], "longitude": VENUE[1]}, headers=headers
    )
    assert again.status_code == 409
    assert again.json()["code"] == "ALREADY_VERIFIED"

    detail = client.get(f"{PREFIX}/events/{event.id}", headers=headers).json()
    assert detail["my_participation"]["status"] == "verified"


def test_verify_out_of_range(client, db):
    event = make_event(db)
    headers = login(client)
    pid = _join(client, event.id, headers).json()["id"]
    res = client.post(
        f"{PREFIX}/participations/{pid}/verify",
        json={"latitude": 37.5115, "longitude": 127.0595},  # 코엑스
        headers=headers,
    )
    assert res.status_code == 400
    assert res.json()["code"] == "OUT_OF_RANGE"
    assert res.json()["detail"]["radius_m"] == 300
    assert res.json()["detail"]["distance_m"] > 5000


def test_verify_low_accuracy(client, db):
    event = make_event(db)
    headers = login(client)
    pid = _join(client, event.id, headers).json()["id"]
    res = client.post(
        f"{PREFIX}/participations/{pid}/verify",
        json={"latitude": VENUE[0], "longitude": VENUE[1], "accuracy": 1500},
        headers=headers,
    )
    assert res.json()["code"] == "LOW_ACCURACY"


def test_verify_before_start(client, db):
    event = make_event(db, start_datetime=days(2), end_datetime=days(3))
    headers = login(client)
    pid = _join(client, event.id, headers).json()["id"]
    res = client.post(
        f"{PREFIX}/participations/{pid}/verify", json={"latitude": VENUE[0], "longitude": VENUE[1]}, headers=headers
    )
    assert res.json()["code"] == "EVENT_NOT_STARTED"


def test_cannot_join_ended_event(client, db):
    event = make_event(db, start_datetime=days(-5), end_datetime=days(-1))
    assert _join(client, event.id, login(client)).json()["code"] == "EVENT_ENDED"


def test_cannot_verify_others_participation(client, db):
    event = make_event(db)
    pid = _join(client, event.id, login(client)).json()["id"]
    res = client.post(
        f"{PREFIX}/participations/{pid}/verify", json={"latitude": VENUE[0], "longitude": VENUE[1]}, headers=login(client)
    )
    assert res.status_code == 403
