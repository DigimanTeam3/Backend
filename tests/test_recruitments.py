from tests.conftest import PREFIX, login, make_event


def test_recruitment_crud_and_permissions(client, db):
    event = make_event(db)
    author = login(client)
    other = login(client)

    created = client.post(
        f"{PREFIX}/events/{event.id}/recruitments", json={"title": "토요일 같이 가요", "content": "2시 입구"}, headers=author
    )
    assert created.status_code == 201
    post = created.json()
    assert post["is_mine"] is True
    assert post["event_name"] == event.name

    listed = client.get(f"{PREFIX}/events/{event.id}/recruitments", headers=other).json()
    assert listed["total"] == 1
    assert listed["items"][0]["is_mine"] is False

    forbidden = client.patch(f"{PREFIX}/recruitments/{post['id']}", json={"title": "x"}, headers=other)
    assert forbidden.status_code == 403

    updated = client.patch(f"{PREFIX}/recruitments/{post['id']}", json={"title": "일요일로 변경"}, headers=author)
    assert updated.json()["title"] == "일요일로 변경"
    assert updated.json()["content"] == "2시 입구"

    assert client.delete(f"{PREFIX}/recruitments/{post['id']}", headers=other).status_code == 403
    assert client.delete(f"{PREFIX}/recruitments/{post['id']}", headers=author).status_code == 204
    assert client.get(f"{PREFIX}/recruitments/{post['id']}").json()["code"] == "RECRUITMENT_NOT_FOUND"


def test_create_requires_login_and_valid_body(client, db):
    event = make_event(db)
    assert client.post(f"{PREFIX}/events/{event.id}/recruitments", json={"title": "a", "content": "b"}).status_code == 401
    bad = client.post(f"{PREFIX}/events/{event.id}/recruitments", json={"title": "", "content": "b"}, headers=login(client))
    assert bad.status_code == 422


def test_comments(client, db):
    event = make_event(db)
    author = login(client)
    other = login(client)
    post = client.post(
        f"{PREFIX}/events/{event.id}/recruitments", json={"title": "t", "content": "c"}, headers=author
    ).json()

    c1 = client.post(f"{PREFIX}/recruitments/{post['id']}/comments", json={"content": "저도 갈래요!"}, headers=other)
    assert c1.status_code == 201
    client.post(f"{PREFIX}/recruitments/{post['id']}/comments", json={"content": "좋아요"}, headers=author)

    comments = client.get(f"{PREFIX}/recruitments/{post['id']}/comments").json()
    assert [c["content"] for c in comments["items"]] == ["저도 갈래요!", "좋아요"]
    assert client.get(f"{PREFIX}/recruitments/{post['id']}").json()["comment_count"] == 2

    assert client.delete(f"{PREFIX}/comments/{c1.json()['id']}", headers=author).status_code == 403
    assert client.delete(f"{PREFIX}/comments/{c1.json()['id']}", headers=other).status_code == 204

    # 모집글 삭제 시 댓글도 삭제
    assert client.delete(f"{PREFIX}/recruitments/{post['id']}", headers=author).status_code == 204


def test_my_recruitments(client, db):
    event = make_event(db)
    me = login(client)
    client.post(f"{PREFIX}/events/{event.id}/recruitments", json={"title": "t", "content": "c"}, headers=me)
    client.post(f"{PREFIX}/events/{event.id}/recruitments", json={"title": "t", "content": "c"}, headers=login(client))
    assert client.get(f"{PREFIX}/me/recruitments", headers=me).json()["total"] == 1
