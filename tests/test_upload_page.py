import re
import shutil
import subprocess
from pathlib import Path

import pytest

from uploadarr import create_app
from uploadarr.config import Config

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "build" / "uploadarr" / "static"


@pytest.fixture
def secured(cfg):
    return Config(**{**cfg.__dict__, "auth_disabled": False, "trusted_proxies": ("127.0.0.1/32",)})


def test_session_endpoint_needs_a_login_and_is_never_cached(secured):
    client = create_app(secured).test_client()
    ok = client.get("/session", headers={"Remote-User": "a", "Remote-Groups": "users"})
    assert ok.status_code == 200 and ok.get_json() == {"ok": True}
    assert ok.headers["Cache-Control"] == "no-store"
    assert client.get("/session").status_code == 403
    assert client.get("/session", headers={"Remote-User": "a", "Remote-Groups": "guests"}).status_code == 403


def test_upload_page_loads_the_messages_before_the_uploader(secured):
    page = create_app(secured).test_client().get("/upload", headers={"Remote-User": "a", "Remote-Groups": "users"})
    html = page.get_data(as_text=True)
    assert 'data-session-url="/session"' in html
    assert html.index("upload-messages.js") < html.index("upload.js")
    assert (STATIC / "upload-messages.js").is_file() and (STATIC / "upload.js").is_file()


def test_uploader_uses_the_session_check_and_the_messages():
    script = (STATIC / "upload.js").read_text()
    assert "checkSession" in script and 'redirect: "manual"' in script and "opaqueredirect" in script
    assert "explainStatus" in script and "explainSession" in script
    assert re.search(r"onerror", script)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_message_logic_in_node():
    done = subprocess.run(["node", "--test", str(ROOT / "tests" / "js" / "upload_messages.test.js")],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
