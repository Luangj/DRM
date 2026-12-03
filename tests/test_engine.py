import os

import pytest

from app import fixtures
from app.engine import build_packet
from app.pdfgen import build_files
from app.stripe_adapter import MockStripe, StripeActionError


def packet_for(dispute_id, stripe=None):
    stripe = stripe or MockStripe()
    data = fixtures.build()
    d = stripe.get_dispute(dispute_id)
    ch = stripe.get_charge(d["charge"])
    hist = stripe.list_customer_charges(ch["customer"])
    activity = data["activity"][ch["billing_details"]["email"]]
    return stripe, d, build_packet(d, ch, hist, activity)


def test_deep_dream_is_contested_and_strong():
    _, _, p = packet_for("dp_dd_2")
    assert p.recommendation == "contest" and p.strength == "strong"
    r = p.evidence["cancellation_rebuttal"]
    assert r.startswith("The customer did not cancel before this charge.")
    assert "17 Jul 2026 and 17 Aug 2026" in r
    assert "10 days after this charge" in r          # 17 Aug -> 27 Aug
    assert "no email, support ticket or refund request" in r


def test_first_dispute_counts_days_correctly():
    _, _, p = packet_for("dp_dd_1")
    assert "41 days after this charge" in p.evidence["cancellation_rebuttal"]  # 17 Jul -> 27 Aug


def test_prior_payments_not_disputed_counts_only_undisputed():
    _, _, p = packet_for("dp_dd_2")
    # 4 charges on the card, 2 undisputed
    assert "paid 4 times" in p.evidence["uncategorized_text"]
    assert "2 other payments" in p.evidence["uncategorized_text"]


def test_real_cancellation_before_charge_means_accept():
    _, _, p = packet_for("dp_lo_1")
    assert p.recommendation == "accept"
    assert any("before the charge" in w for w in p.warnings)
    assert "did not cancel" not in p.evidence["cancellation_rebuttal"]


def test_visa_fraud_flags_ce3_and_ip_match():
    _, _, p = packet_for("dp_fr_1")
    assert p.recommendation == "contest"
    assert any("CE 3.0" in w for w in p.warnings)
    assert "198.51.100.23 matches" in p.evidence["uncategorized_text"]


def test_missing_activity_never_invents_evidence():
    stripe = MockStripe()
    d = stripe.get_dispute("dp_fr_1")
    ch = stripe.get_charge(d["charge"])
    p = build_packet(d, ch, stripe.list_customer_charges(ch["customer"]), {})
    assert p.recommendation == "review" and p.strength == "weak"
    assert "customer_purchase_ip" not in p.evidence
    assert any("No merchant activity" in w for w in p.warnings)


def test_stage_then_submit_rules():
    stripe, d, p = packet_for("dp_dd_2")
    with pytest.raises(StripeActionError):
        stripe.submit("dp_dd_2")                      # cannot submit unstaged
    stripe.stage_evidence("dp_dd_2", p.evidence)
    assert stripe.get_dispute("dp_dd_2")["status"] == "needs_response"  # staged, not final
    stripe.submit("dp_dd_2")
    assert stripe.get_dispute("dp_dd_2")["status"] == "under_review"
    with pytest.raises(StripeActionError):
        stripe.submit("dp_dd_2")                      # only once


def test_pdfs_are_generated(tmp_path):
    _, _, p = packet_for("dp_dd_2")
    files = build_files(p, "Example Co", "30 May 2026", str(tmp_path))
    assert set(files) == {"service_documentation", "cancellation_policy", "refund_policy"}
    for path in files.values():
        assert os.path.getsize(path) > 1000


def test_rebuttal_reads_as_a_proper_sentence():
    _, _, p = packet_for("dp_dd_2")
    assert ("Their first cancellation of any kind was on 27 Aug 2026 at 15:08 UTC, 10 days after this charge "
            "(deleted their own account; the subscription ended with it).") in p.evidence["cancellation_rebuttal"]


def test_activity_timestamps_need_a_timezone():
    from app import activity
    with pytest.raises(activity.ActivityError, match="timezone"):
        activity.validate({"events": [{"at": "2026-08-01T00:00:00", "type": "usage", "detail": "x"}]})
    ok = activity.validate({"events": [{"at": "2026-08-01T00:00:00+02:00", "type": "usage", "detail": "x"}]})
    assert ok["events"][0]["at"] == "2026-08-01T00:00:00+02:00"


def test_times_with_offsets_are_converted_to_utc_before_display():
    from app.engine import access_log, parse, TimelineEvent
    at = parse("2026-08-27T09:15:00-05:00")
    assert (at.hour, at.utcoffset().total_seconds()) == (14, 0)
    assert "2026-08-27 14:15" in access_log([TimelineEvent(at, "Cancelled", "merchant")])


def test_merchant_text_cannot_inject_pdf_markup(tmp_path, monkeypatch):
    from app import pdfgen
    seen = []
    real = pdfgen.Paragraph
    monkeypatch.setattr(pdfgen, "Paragraph", lambda text, style: (seen.append(text), real(text, style))[1])
    stripe = MockStripe()
    d = stripe.get_dispute("dp_dd_2")
    ch = stripe.get_charge(d["charge"])
    act = {"events": [{"at": "2026-08-20T10:00:00Z", "type": "usage", "detail": '<img src="/etc/passwd"/> & <b>x'}],
           "terms": {"version_date": "<font color=red>v1</font>", "cancellation_text": "<a href='x'>cancel</a>"}}
    p = build_packet(d, ch, stripe.list_customer_charges(ch["customer"]), act)
    build_files(p, "Shop <i>", act["terms"]["version_date"], str(tmp_path))
    joined = "\n".join(seen)
    for raw in ("<img", "<font", "<a href", "<i>", "<b>x"):
        assert raw not in joined
    assert "&lt;img src=" in joined and "&amp; &lt;b&gt;x" in joined


def test_pdfs_are_deterministic_and_unchanged_files_are_not_rewritten(tmp_path):
    _, _, p = packet_for("dp_dd_2")
    files = build_files(p, "Example Co", "30 May 2026", str(tmp_path))
    path = files["service_documentation"]
    before = (os.path.getmtime(path), open(path, "rb").read())
    os.utime(path, (1, 1))  # if it were rewritten, mtime would move off 1
    build_files(p, "Example Co", "30 May 2026", str(tmp_path))
    assert os.path.getmtime(path) == 1 and open(path, "rb").read() == before[1]
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


def test_concurrent_downloads_never_see_a_partial_pdf(tmp_path):
    import threading
    from app.pdfgen import write_atomic
    path = str(tmp_path / "x.pdf")
    versions = [b"%PDF-" + bytes([65 + i]) * (50_000 + i) for i in range(5)]
    write_atomic(path, versions[0])
    bad = []

    def reader():
        for _ in range(200):
            with open(path, "rb") as f:
                data = f.read()
            if data not in versions:
                bad.append(len(data))

    t = threading.Thread(target=reader)
    t.start()
    for i in range(60):
        write_atomic(path, versions[i % 5])
    t.join()
    assert not bad
