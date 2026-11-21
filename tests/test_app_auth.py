import pytest

from uploadarr import create_app
from uploadarr.auth import identify
from uploadarr.config import Config


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


def headers(user="alice", groups="users"):
    return {"Remote-User": user, "Remote-Groups": groups}


def test_identify_trusted_user(secured):
    who = identify(secured, "127.0.0.1", headers())
    assert who.user == "alice" and who.is_admin is False


def test_identify_admin(secured):
    assert identify(secured, "127.0.0.1", headers(groups="users, admins")).is_admin is True


def test_identify_untrusted_source_is_refused(secured):
    assert identify(secured, "10.9.9.9", headers(groups="admins")) is None


def test_identify_requires_user_header_and_group(secured):
    assert identify(secured, "127.0.0.1", {"Remote-Groups": "users"}) is None
    assert identify(secured, "127.0.0.1", headers(groups="guests")) is None


def test_auth_disabled_is_dev_admin(cfg):
    who = identify(cfg, "203.0.113.5", {})
    assert who.user == "dev" and who.is_admin is True


def test_forged_headers_from_untrusted_address_get_403(secured):
    client = create_app(secured).test_client()
    resp = client.get("/mine", headers=headers(groups="admins"), environ_overrides={"REMOTE_ADDR": "10.9.9.9"})
    assert resp.status_code == 403


def test_missing_headers_get_403(secured):
    assert create_app(secured).test_client().get("/mine").status_code == 403


def test_healthz_needs_no_auth(secured):
    resp = create_app(secured).test_client().get("/healthz", environ_overrides={"REMOTE_ADDR": "10.9.9.9"})
    assert resp.status_code == 200 and resp.get_json() == {"status": "ok"}


def test_healthz_degraded_when_folder_missing(secured):
    secured.books_dir.rmdir()
    resp = create_app(secured).test_client().get("/healthz")
    assert resp.status_code == 503 and "books" in resp.get_json()["missing"]


def test_cross_site_post_is_refused(secured):
    client = create_app(secured).test_client()
    resp = client.post("/upload?name=a.mp4", data=b"x", headers={**headers(), "Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403


def test_app_refuses_to_start_unconfigured(cfg):
    with pytest.raises(RuntimeError):
        create_app(Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ()}))


def test_can_zip_for_trusted_and_admins_only(secured):
    assert identify(secured, "127.0.0.1", headers(groups="users")).can_zip is False
    assert identify(secured, "127.0.0.1", headers(groups="users,trusted")).can_zip is True
    assert identify(secured, "127.0.0.1", headers(groups="users,admins")).can_zip is True
    assert identify(secured, "127.0.0.1", headers(groups="trusted")) is None  # trusted alone is not enough
