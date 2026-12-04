"""Release-readiness: data retention, sign-out on password change, legal links, live-mode checks,
and the public site having no unfilled placeholders once it is marked ready."""
import os
import subprocess
import sys
import time
from pathlib import Path

from app import db, main
from tests.conftest import client

ROOT = Path(__file__).parent.parent


def test_old_closed_evidence_is_deleted_open_and_recent_are_kept(fresh):
    c = client()
    for d in ("dp_dd_1", "dp_dd_2", "dp_fr_1"):
        c.get(f"/disputes/{d}")                       # builds the PDFs
    now = time.time()
    db.record_outcome("dp_dd_1", "won", "x", 100, "usd")
    db._run("UPDATE outcomes SET updated_ts=? WHERE dispute_id='dp_dd_1'", (int(now - 200 * 86400),))
    db.record_outcome("dp_dd_2", "lost", "x", 100, "usd")                       # closed yesterday-ish
    db.record_outcome("dp_fr_1", "under_review", "x", 100, "usd")
    db._run("UPDATE outcomes SET updated_ts=? WHERE dispute_id='dp_fr_1'", (int(now - 400 * 86400),))
    assert main.purge_old_evidence(now) == ["dp_dd_1"]
    assert not (main.OUT / "dp_dd_1").exists()
    assert (main.OUT / "dp_dd_2").is_dir() and (main.OUT / "dp_fr_1").is_dir()
    assert "dp_dd_1" in db.outcomes()                 # results history survives


def test_retention_never_deletes_outside_the_evidence_folder(fresh, tmp_path):
    db.record_outcome("..", "won", "x", 1, "usd")
    db._run("UPDATE outcomes SET updated_ts=0")
    main.OUT.mkdir(parents=True, exist_ok=True)
    assert main.purge_old_evidence() == [] and tmp_path.exists()


def test_changing_the_password_signs_everyone_out(fresh, monkeypatch):
    monkeypatch.setattr(main, "PASSWORD", "first-password-123")
    monkeypatch.setattr(main, "LOGIN_REQUIRED", True)
    c = client()
    assert c.post("/login", data={"password": "first-password-123"}, follow_redirects=False).status_code == 303
    assert c.get("/", follow_redirects=False).status_code == 200
    monkeypatch.setattr(main, "PASSWORD", "second-password-456")
    assert c.get("/", follow_redirects=False).status_code == 303   # old cookie no longer works


def test_footer_links_to_legal_pages_when_site_url_set(fresh, monkeypatch):
    assert "privacy.html" not in client().get("/").text
    monkeypatch.setattr(main, "SITE_URL", "https://disputedesk.example")
    assert 'href="https://disputedesk.example/privacy.html"' in client().get("/").text


def test_live_mode_requires_a_webhook_secret(tmp_path):
    env = {k: v for k, v in os.environ.items()}
    env.update(STRIPE_API_KEY="sk_live_fake", ALLOW_LIVE_MODE="1", DASHBOARD_PASSWORD="p" * 14,
               SECRET_KEY="k" * 40, STRIPE_WEBHOOK_SECRET="", DATA_DIR=str(tmp_path), ACTIVITY_URL="",
               ALERT_WEBHOOK_URL="", PYTHONUTF8="1")
    r = subprocess.run([sys.executable, "scripts/check_config.py"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "required in live mode" in r.stdout


def _build_site(tmp_path, monkeypatch, values: str):
    import shutil
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site
    src = tmp_path / "site"
    shutil.copytree(ROOT / "site", src)
    text = (src / "details.txt").read_text(encoding="utf-8")
    # start every test from a blank, full-mode details file, whatever the real one says today
    text = re.sub(r"(?m)^(BUSINESS LEGAL NAME|BUSINESS ADDRESS|CONTACT EMAIL|EFFECTIVE DATE|FORM KEY) =.*$", lambda m: m.group(1) + " =", text)
    text = re.sub(r"(?m)^MODE =.*$", "MODE = full", text)
    for line in values.strip().splitlines():
        k = line.split("=")[0].strip()
        text = re.sub(rf"(?m)^{re.escape(k)} =.*$", line, text)
    (src / "details.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(build_site, "SRC", src)
    monkeypatch.setattr(build_site, "OUT", tmp_path / "_site")
    return build_site.build(), tmp_path / "_site"


import re  # noqa: E402


def test_site_is_not_ready_until_every_detail_is_filled(tmp_path, monkeypatch):
    missing, _ = _build_site(tmp_path, monkeypatch, "BUSINESS LEGAL NAME = A <b>Name</b>")
    assert "CONTACT EMAIL" in missing and "BUSINESS LEGAL NAME" not in missing


def test_filled_site_has_no_placeholders_and_escapes_values(tmp_path, monkeypatch):
    missing, out = _build_site(tmp_path, monkeypatch, """
BUSINESS LEGAL NAME = Test <Trader>
BUSINESS ADDRESS = 1 High Street, London
CONTACT EMAIL = hello@example.com
EFFECTIVE DATE = 1 January 2027""")
    assert missing == []
    for page in ("index.html", "product.html", "apply.html", "terms.html", "privacy.html", "dpa.html"):
        text = (out / page).read_text(encoding="utf-8")
        assert "[[" not in text and "<Trader>" not in text
    assert "Test &lt;Trader&gt;" in (out / "terms.html").read_text(encoding="utf-8")
    assert (out / "style.css").exists()


def test_bad_email_is_not_ready(tmp_path, monkeypatch):
    missing, _ = _build_site(tmp_path, monkeypatch, "CONTACT EMAIL = not an email")
    assert any("valid email" in m for m in missing)


def test_early_access_publishes_only_the_homepage_with_the_email(tmp_path, monkeypatch):
    missing, out = _build_site(tmp_path, monkeypatch, """
CONTACT EMAIL = hello@example.com
MODE = early access""")
    assert missing == []
    assert not any((out / p).exists() for p in ("terms.html", "privacy.html", "dpa.html"))
    home = (out / "index.html").read_text(encoding="utf-8")
    assert "[[" not in home and "<!--" not in home.split("<header", 1)[1]
    assert "hello@example.com" in home and "Join the waitlist" in home
    assert "terms.html" not in home and "Get set up</a>" not in home


def test_full_mode_hides_early_access_wording(tmp_path, monkeypatch):
    _, out = _build_site(tmp_path, monkeypatch, """
BUSINESS LEGAL NAME = Test Trader
BUSINESS ADDRESS = 1 High Street, London
CONTACT EMAIL = hello@example.com
EFFECTIVE DATE = 1 January 2027""")
    home = (out / "index.html").read_text(encoding="utf-8")
    assert "Join the waitlist" not in home and "terms.html" in home and "Test Trader" in home


def test_waitlist_form_key_is_optional_and_filled_in_when_given(tmp_path, monkeypatch):
    missing, out = _build_site(tmp_path, monkeypatch, """
CONTACT EMAIL = hello@example.com
MODE = early access""")
    assert missing == []
    assert 'data-key=""' in (out / "apply.html").read_text(encoding="utf-8")   # falls back to the email app
    missing, out = _build_site(tmp_path / "again", monkeypatch, """
CONTACT EMAIL = hello@example.com
FORM KEY = abc-123
MODE = early access""")
    assert missing == [] and 'data-key="abc-123"' in (out / "apply.html").read_text(encoding="utf-8")
