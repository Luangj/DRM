"""Test setup. Runs before app modules are imported:
  * every test run gets its own empty data folder (never touches out/ or a real database)
  * Stripe/merchant settings from the developer's shell or .env are cleared, so tests always run in demo mode
"""
import os
import re
import tempfile

_tmp = tempfile.mkdtemp(prefix="dd-test-")
os.environ["DATA_DIR"] = _tmp
os.environ.pop("DB_PATH", None)
for k in ("STRIPE_API_KEY", "DASHBOARD_PASSWORD", "SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "ACTIVITY_URL",
          "ACTIVITY_SECRET", "ALLOW_LIVE_MODE", "ALERT_WEBHOOK_URL", "CLIENT_IP_HEADER"):
    os.environ[k] = ""  # empty (not deleted) so config.load_env's setdefault can't refill them from .env
os.environ["RATE_LIMIT_PER_MINUTE"] = "0"  # the suite makes hundreds of requests a minute; tests turn it on

from fastapi.testclient import TestClient  # noqa: E402

TOKEN = re.compile(r'name="csrf" value="([^"]+)"')


class Client(TestClient):
    """TestClient that sends the CSRF token like the real forms do (pass csrf=None to leave it out)."""

    def token(self) -> str:
        return TOKEN.search(self.get("/login").text).group(1)

    def post(self, url, data=None, csrf="auto", **kw):
        if data is not None or csrf != "auto":
            data = dict(data or {})
            if csrf == "auto":
                data["csrf"] = self.token()
            elif csrf is not None:
                data["csrf"] = csrf
        return super().post(url, data=data, **kw)


def client():
    from app.main import app
    return Client(app)


import pytest  # noqa: E402


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """Isolated world for one test: new mock Stripe, empty database, empty files folder, empty caches."""
    from app import db, main
    from app.stripe_adapter import MockStripe
    backend = MockStripe()
    monkeypatch.setattr(main, "stripe", backend)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(main, "OUT", tmp_path / "evidence")
    main._cache.clear()
    main._fails.clear()
    main._fail_times.clear()
    main._alerted.clear()
    yield backend
    main._cache.clear()
    main._fails.clear()
    main._fail_times.clear()
    main._alerted.clear()
