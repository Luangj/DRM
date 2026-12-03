"""Settings are read once at import, so each case runs the app in its own Python process."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PW, KEY = "correct-horse-battery", "k" * 40
CLEAR = ("STRIPE_API_KEY", "DASHBOARD_PASSWORD", "SECRET_KEY", "ALLOW_LIVE_MODE", "STRIPE_WEBHOOK_SECRET",
         "ACTIVITY_URL", "ACTIVITY_SECRET", "COOKIE_SECURE", "DB_PATH")


def run(code: str, tmp_path, **env):
    e = {k: v for k, v in os.environ.items() if k not in CLEAR}
    e.update({k: "" for k in CLEAR if k not in env})  # block .env from refilling them
    e.update(env, DATA_DIR=str(tmp_path))
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=e,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("env,needle", [
    ({"STRIPE_API_KEY": "sk_live_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": KEY}, "LIVE Stripe key"),
    ({"STRIPE_API_KEY": "rk_live_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": KEY}, "LIVE Stripe key"),
    ({"STRIPE_API_KEY": "pk_test_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": KEY}, "must start with"),
    ({"STRIPE_API_KEY": "sk_test_x"}, "DASHBOARD_PASSWORD"),
    ({"STRIPE_API_KEY": "sk_test_x", "DASHBOARD_PASSWORD": "short", "SECRET_KEY": KEY}, "DASHBOARD_PASSWORD"),
    ({"STRIPE_API_KEY": "sk_test_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": "short"}, "SECRET_KEY"),
    ({"DASHBOARD_PASSWORD": PW}, "SECRET_KEY"),
])
def test_unsafe_configs_refuse_to_start(tmp_path, env, needle):
    r = run("import app.main", tmp_path, **env)
    assert r.returncode != 0 and needle in r.stderr


@pytest.mark.parametrize("env", [
    {},
    {"STRIPE_API_KEY": "sk_test_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": KEY},
    {"STRIPE_API_KEY": "sk_live_x", "DASHBOARD_PASSWORD": PW, "SECRET_KEY": KEY, "ALLOW_LIVE_MODE": "1"},
])
def test_safe_configs_start(tmp_path, env):
    r = run("import app.main as m; print(m.MODE)", tmp_path, **env)
    assert r.returncode == 0, r.stderr


LOGIN_FLOW = """
    import json, re
    from fastapi.testclient import TestClient
    from app.main import app
    tok = lambda c: re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)
    out = {}
    c = TestClient(app, base_url="https://testserver")
    out["anon_index"] = c.get("/", follow_redirects=False).status_code
    out["anon_results"] = c.get("/results", follow_redirects=False).status_code
    out["anon_file"] = c.get("/files/dp_dd_1/x.pdf", follow_redirects=False).status_code
    out["no_csrf_login"] = c.post("/login", data={"password": PW}).status_code
    out["wrong"] = [c.post("/login", data={"password": "nope", "csrf": tok(c)}).status_code for _ in range(5)]
    out["locked_even_with_right_pw"] = c.post("/login", data={"password": PW, "csrf": tok(c)}).status_code
    import app.main as m; m._fails.clear()
    before = c.cookies.get("dd_session")
    r = c.post("/login", data={"password": PW, "csrf": tok(c)}, follow_redirects=False)
    out["right"] = r.status_code
    out["cookie_flags"] = r.headers.get("set-cookie", "")
    out["session_rotated"] = c.cookies.get("dd_session") != before
    out["index_after"] = c.get("/").status_code
    out["hsts"] = "strict-transport-security" in c.get("/").headers
    out["logout"] = c.post("/logout", data={"csrf": tok(c)}, follow_redirects=False).status_code
    out["index_after_logout"] = c.get("/", follow_redirects=False).status_code
    print(json.dumps(out))
"""


def test_login_flow_with_password(tmp_path):
    r = run(f"PW = {PW!r}\n" + textwrap.dedent(LOGIN_FLOW), tmp_path, DASHBOARD_PASSWORD=PW, SECRET_KEY=KEY,
            COOKIE_SECURE="1")
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout.strip().splitlines()[-1])
    assert o["anon_index"] == o["anon_results"] == o["anon_file"] == 303   # -> /login
    assert o["no_csrf_login"] == 403
    assert o["wrong"] == [401] * 5
    assert o["locked_even_with_right_pw"] == 429
    assert o["right"] == 303 and o["session_rotated"]
    flags = o["cookie_flags"].lower()
    assert "httponly" in flags and "secure" in flags and "samesite=strict" in flags
    assert o["index_after"] == 200 and o["hsts"]
    assert o["logout"] == 303 and o["index_after_logout"] == 303


def test_activity_url_needs_a_secret_and_a_public_https_url(tmp_path):
    r = run("import app.main", tmp_path, ACTIVITY_URL="https://example.com/x")
    assert r.returncode != 0 and "ACTIVITY_SECRET" in r.stderr
    r = run("import app.main", tmp_path, ACTIVITY_URL="http://127.0.0.1/x", ACTIVITY_SECRET="s" * 20)
    assert r.returncode != 0 and "https" in r.stderr


def test_azure_defaults_put_data_outside_the_app_and_avoid_wal(tmp_path):
    code = "import app.db as d; print(d.DATA_DIR.as_posix(), d.JOURNAL_MODE, d.ON_AZURE)"
    e = {k: v for k, v in os.environ.items() if k not in ("DATA_DIR", "DB_PATH", "DB_JOURNAL_MODE")}
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**e, "WEBSITE_SITE_NAME": "dd-app"},
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["/home/data", "DELETE", "True"], r.stderr
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**e, "WEBSITE_SITE_NAME": ""},
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.split()[1:] == ["WAL", "False"]
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**e, "DB_JOURNAL_MODE": "bogus"},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "DB_JOURNAL_MODE" in r.stderr


def test_check_config_fails_on_fly_without_a_volume(tmp_path):
    e = {k: v for k, v in os.environ.items() if k not in CLEAR}
    e.update({k: "" for k in CLEAR}, DATA_DIR=str(tmp_path), FLY_APP_NAME="dd-test")
    r = subprocess.run([sys.executable, "scripts/check_config.py"], cwd=ROOT, env=e,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "No Fly volume mounted" in r.stdout
    e.pop("FLY_APP_NAME")
    r = subprocess.run([sys.executable, "scripts/check_config.py"], cwd=ROOT, env=e,
                       capture_output=True, text=True, timeout=60)
    assert "Fly volume" not in r.stdout


def test_alert_webhook_must_be_https(tmp_path):
    r = run("import app.main", tmp_path, ALERT_WEBHOOK_URL="http://hooks.example.com/x")
    assert r.returncode != 0 and "ALERT_WEBHOOK_URL" in r.stderr
