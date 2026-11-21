import pytest

from uploadarr import create_app
from uploadarr.config import Config


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


def as_user(user, groups="users"):
    return {"Remote-User": user, "Remote-Groups": groups}


def post(client, user, name, data):
    return client.post("/upload", query_string={"name": name}, data=data, headers=as_user(user),
                       content_type="application/octet-stream")


def test_valid_upload_listed_for_owner_only(secured, video):
    client = create_app(secured).test_client()
    resp = post(client, "alice", "sample.mp4", video.read_bytes())
    assert resp.status_code == 201 and resp.get_json()["ok"] is True
    assert "sample.mp4" in client.get("/mine", headers=as_user("alice")).get_data(as_text=True)
    assert "sample.mp4" not in client.get("/mine", headers=as_user("bob")).get_data(as_text=True)


def test_invalid_upload_gets_message_and_is_not_listed(secured):
    client = create_app(secured).test_client()
    resp = post(client, "alice", "a.mp4", b"not media at all")
    assert resp.status_code == 422
    assert "not a valid media file" in resp.get_json()["error"]
    assert "a.mp4" not in client.get("/mine", headers=as_user("alice")).get_data(as_text=True)


def test_hostile_name_is_safe(secured, video):
    client = create_app(secured).test_client()
    resp = post(client, "alice", "../../etc/evil.mp4", video.read_bytes())
    assert resp.status_code == 201
    files = [p for p in secured.staging_dir.rglob("*") if p.is_file()]
    assert files and all(secured.staging_dir in p.resolve().parents for p in files)


def test_over_cap_is_413(secured):
    small = Config(**{**secured.__dict__, "max_upload_bytes": 10})
    resp = post(create_app(small).test_client(), "alice", "a.mp4", b"x" * 100)
    assert resp.status_code == 413


def test_missing_name_is_422(secured):
    resp = create_app(secured).test_client().post("/upload", data=b"x", headers=as_user("alice"))
    assert resp.status_code == 422


def test_index_redirects_by_role(secured):
    client = create_app(secured).test_client()
    assert client.get("/", headers=as_user("alice")).headers["Location"].endswith("/upload")
    assert client.get("/", headers=as_user("root", "admins")).headers["Location"].endswith("/queue")


def test_upload_page_renders(secured):
    resp = create_app(secured).test_client().get("/upload", headers=as_user("alice"))
    assert resp.status_code == 200 and b"upload.js" in resp.data


def test_stats_counts_only(secured, video):
    client = create_app(secured).test_client()
    post(client, "alice", "sample.mp4", video.read_bytes())
    assert client.get("/stats").get_json() == {"queue": 1, "filed": 0}
