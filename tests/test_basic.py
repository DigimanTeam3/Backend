from tests.conftest import PREFIX


def test_health(client):
    assert client.get(f"{PREFIX}/health").json() == {"status": "ok"}
    assert client.get(f"{PREFIX}/health/db").json() == {"status": "ok"}


def test_openapi_available(client):
    paths = client.get(f"{PREFIX}/openapi.json").json()["paths"]
    for path in [
        "/api/events",
        "/api/events/{event_id}",
        "/api/events/{event_id}/recruitments",
        "/api/recruitments/{recruitment_id}/comments",
        "/api/events/{event_id}/participation",
        "/api/participations/{participation_id}/verify",
        "/api/events/{event_id}/missions",
        "/api/missions/{mission_id}/submissions",
        "/api/me/badges",
        "/api/me/experience-cards",
        "/api/me",
    ]:
        assert path in paths, path


def test_exported_openapi_is_up_to_date():
    from scripts.export_openapi import OUTPUT, render

    assert OUTPUT.read_text(encoding="utf-8") == render(), "API가 바뀌었습니다: python -m scripts.export_openapi 실행"


def test_not_found_uses_common_error_format(client):
    res = client.get(f"{PREFIX}/does-not-exist")
    assert res.status_code == 404
    assert res.json()["code"] == "NOT_FOUND"


def test_validation_error_format(client):
    res = client.get(f"{PREFIX}/events", params={"size": 0})
    assert res.status_code == 422
    assert res.json()["code"] == "VALIDATION_ERROR"


def test_dev_page_and_static(client):
    assert client.get("/dev").status_code == 200
    assert client.get("/static/badges/badge-participation.svg").status_code == 200
