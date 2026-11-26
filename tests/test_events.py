from app.core.enums import EventCategory, SeoulRegion
from app.models import RecruitmentPost, User
from tests.conftest import PREFIX, VENUE, days, make_event, make_mission


def test_list_excludes_ended_by_default(client, db):
    make_event(db, name="진행중")
    make_event(db, name="종료", start_datetime=days(-10), end_datetime=days(-5))
    names = [e["name"] for e in client.get(f"{PREFIX}/events").json()["items"]]
    assert names == ["진행중"]
    all_names = [e["name"] for e in client.get(f"{PREFIX}/events", params={"include_ended": True}).json()["items"]]
    assert set(all_names) == {"진행중", "종료"}


def test_filters(client, db):
    make_event(db, name="무료 축제", category=EventCategory.festival, region=SeoulRegion.jongno, is_free=True)
    make_event(db, name="유료 전시", category=EventCategory.exhibition, region=SeoulRegion.jung, is_free=False)
    make_event(db, name="다음주 공연", category=EventCategory.performance, start_datetime=days(7), end_datetime=days(8))

    def names(**params):
        return {e["name"] for e in client.get(f"{PREFIX}/events", params=params).json()["items"]}

    assert names(category="exhibition") == {"유료 전시"}
    assert names(category=["exhibition", "festival"]) == {"유료 전시", "무료 축제"}
    assert names(region="jung") == {"유료 전시"}
    assert names(is_free=False) == {"유료 전시"}
    assert names(q="전시") == {"유료 전시"}
    assert names(verifiable=True) == {"무료 축제", "유료 전시"}
    assert names(date_from=days(6).date().isoformat()) == {"다음주 공연"}


def test_recruiting_filter_and_count(client, db):
    with_post = make_event(db, name="모집중")
    make_event(db, name="모집없음")
    user = User(provider="demo", nickname="u")
    db.add(user)
    db.flush()
    db.add(RecruitmentPost(event_id=with_post.id, user_id=user.id, title="같이 가요", content="..."))
    db.commit()
    items = client.get(f"{PREFIX}/events", params={"recruiting": True}).json()["items"]
    assert [(e["name"], e["recruitment_count"]) for e in items] == [("모집중", 1)]


def test_distance_sort(client, db):
    make_event(db, name="먼 곳", latitude=37.5115, longitude=127.0595)  # 코엑스
    make_event(db, name="가까운 곳")  # 경복궁
    res = client.get(f"{PREFIX}/events", params={"sort": "distance", "lat": VENUE[0], "lng": VENUE[1]})
    items = res.json()["items"]
    assert [e["name"] for e in items] == ["가까운 곳", "먼 곳"]
    assert items[0]["distance_m"] < 1
    assert client.get(f"{PREFIX}/events", params={"sort": "distance"}).json()["code"] == "LOCATION_REQUIRED"


def test_map_bounds(client, db):
    make_event(db, name="경복궁")
    make_event(db, name="부산", latitude=35.1, longitude=129.0)
    res = client.get(f"{PREFIX}/events/map", params={"sw_lat": 37.4, "sw_lng": 126.8, "ne_lat": 37.7, "ne_lng": 127.2})
    assert [e["name"] for e in res.json()["items"]] == ["경복궁"]


def test_detail(client, db):
    event = make_event(db, description="설명")
    make_mission(db, event)
    res = client.get(f"{PREFIX}/events/{event.id}")
    body = res.json()
    assert res.status_code == 200
    assert body["mission_count"] == 1
    assert body["status"] == "ongoing"
    assert body["is_verifiable_now"] is True
    assert body["my_participation"] is None
    assert body["start_datetime"].endswith("+09:00")
    assert client.get(f"{PREFIX}/events/9999").json()["code"] == "EVENT_NOT_FOUND"
