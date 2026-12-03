"""Property-based tests: Hypothesis generates thousands of random disputes, histories and merchant logs
and checks rules that must hold for every one of them, not just the hand-written fixtures."""
import re
from datetime import datetime, timedelta, timezone

from hypothesis import HealthCheck, given, settings, strategies as st

from app import activity, stats
from app.engine import CANCEL_TYPES, build_packet, d_long, parse
from app.pdfgen import build_files
from app.stripe_adapter import TEXT_FIELDS

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
REASONS = ["subscription_canceled", "fraudulent", "unrecognized", "product_not_received", "duplicate", "general"]
EVENT_TYPES = sorted(activity.TYPES)
# Free text as a merchant system might produce it, including characters that break naive PDF/HTML code.
TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), min_size=1, max_size=60).filter(str.strip)

when = st.integers(min_value=0, max_value=400 * 24 * 60).map(lambda m: BASE + timedelta(minutes=m))
iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731

# timestamps in the formats merchants really send: Z, offsets, and (engine-only) no timezone at all
stamp = st.one_of(when.map(iso), when.map(lambda dt: dt.isoformat()),
                  when.map(lambda dt: dt.astimezone(timezone(timedelta(hours=-5))).isoformat()),
                  when.map(lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%S")))
event = st.builds(lambda at, t, d, ip: {"at": at, "type": t, "detail": d, "ip": ip},
                  stamp, st.sampled_from(EVENT_TYPES), TEXT, st.one_of(st.none(), st.just("203.0.113.5")))
charge_st = st.builds(
    lambda i, at, amount, reason, disputed, brand, cvc: {
        "id": f"ch_{i}", "created": int(at.timestamp()), "amount": amount, "currency": "usd", "customer": "cus_1",
        "billing_reason": reason, "description": None, "disputed": disputed,
        "billing_details": {"name": "A", "email": "a@example.com", "address": {"country": "GB"}},
        "payment_method_details": {"card": {"brand": brand, "last4": "4242",
                                            "checks": {"cvc_check": cvc, "address_postal_code_check": cvc}}}},
    st.integers(0, 10**6), when, st.integers(50, 10**6),
    st.sampled_from([None, "subscription_create", "subscription_cycle"]), st.booleans(),
    st.sampled_from(["visa", "mastercard", "amex"]), st.sampled_from(["pass", "fail", None]))
activity_st = st.fixed_dictionaries({
    "events": st.lists(event, max_size=12),
    "contacts": st.fixed_dictionaries({"emails": st.integers(0, 3), "tickets": st.integers(0, 3),
                                       "refund_requests": st.integers(0, 2)}),
}, optional={
    "purchase_ip": st.just("203.0.113.5"),
    "product": st.fixed_dictionaries({"description": TEXT}),
    "terms": st.fixed_dictionaries({"version_date": TEXT}, optional={"cancellation_text": TEXT, "refund_text": TEXT}),
})


@st.composite
def case(draw):
    hist = draw(st.lists(charge_st, min_size=1, max_size=6, unique_by=lambda c: c["id"]))
    ch = draw(st.sampled_from(hist))
    ch["disputed"] = True
    d = {"id": "dp_x", "charge": ch["id"], "reason": draw(st.sampled_from(REASONS)), "amount": ch["amount"],
         "currency": "usd", "status": "needs_response"}
    return d, ch, hist, draw(st.one_of(st.just({}), activity_st))


SETTINGS = settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(case())
def test_engine_never_crashes_and_output_is_valid(c):
    d, ch, hist, act = c
    p = build_packet(d, ch, hist, act)
    assert p.recommendation in ("contest", "review", "accept")
    assert p.strength in ("strong", "moderate", "weak")
    assert set(p.evidence) <= TEXT_FIELDS          # Stripe would reject anything else
    assert all(isinstance(v, str) and v.strip() for v in p.evidence.values())
    assert sum(map(len, p.evidence.values())) < 150_000


@SETTINGS
@given(case())
def test_never_contests_a_real_cancellation_before_the_charge(c):
    d, ch, hist, act = c
    d["reason"] = "subscription_canceled"
    p = build_packet(d, ch, hist, act)
    charged = datetime.fromtimestamp(ch["created"], tz=timezone.utc)
    cancelled_before = any(e["type"] in CANCEL_TYPES and parse(e["at"]) < charged
                           for e in act.get("events", []))
    if cancelled_before:
        assert p.recommendation == "accept" and p.strength == "weak"
        assert "did not cancel" not in p.evidence["cancellation_rebuttal"]
        assert "No cancellation of any kind" not in p.evidence["cancellation_rebuttal"]
    else:
        assert p.recommendation != "accept"


@SETTINGS
@given(case())
def test_every_date_in_the_rebuttal_comes_from_the_data(c):
    """Never invent facts: each date the rebuttal states must be a real charge or event date."""
    d, ch, hist, act = c
    d["reason"] = "subscription_canceled"
    p = build_packet(d, ch, hist, act)
    real = {d_long(datetime.fromtimestamp(h["created"], tz=timezone.utc)) for h in hist}
    real |= {d_long(parse(e["at"]).astimezone(timezone.utc)) for e in act.get("events", [])}
    for date in re.findall(r"\b\d{1,2} [A-Z][a-z]{2} \d{4}\b", p.evidence["cancellation_rebuttal"]):
        assert date in real


@SETTINGS
@given(case())
def test_claims_need_supporting_data(c):
    d, ch, hist, act = c
    p = build_packet(d, ch, hist, act)
    if not act.get("purchase_ip"):
        assert "customer_purchase_ip" not in p.evidence
    if not (act.get("terms") or {}).get("cancellation_text"):
        assert "cancellation_policy_disclosure" not in p.evidence
    if not (act.get("terms") or {}).get("refund_text"):
        assert "refund_policy_disclosure" not in p.evidence
    contacts = act.get("contacts") or {}
    if any(contacts.get(k) for k in ("emails", "tickets", "refund_requests")):
        assert all("We received no email" not in v for v in p.evidence.values())


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow,
                                                                    HealthCheck.function_scoped_fixture])
@given(case())
def test_pdfs_build_for_any_text(tmp_path, c):
    """Merchant text like '<b', '&' or '<para>' must not crash or inject markup into the PDFs."""
    d, ch, hist, act = c
    p = build_packet(d, ch, hist, act)
    files = build_files(p, "Shop <b>&amp;</b>", "<para>v1", str(tmp_path))
    for path in files.values():
        assert open(path, "rb").read(4) == b"%PDF"


json_value = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=20)),
    lambda inner: st.one_of(st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=10), inner, max_size=4)),
    max_leaves=20)


@settings(max_examples=500, deadline=None)
@given(st.one_of(json_value, st.fixed_dictionaries({"events": st.lists(json_value, max_size=4)}, optional={
    "contacts": json_value, "terms": json_value, "product": json_value, "purchase_ip": json_value})))
def test_merchant_responses_are_validated_or_rejected_cleanly(data):
    """Whatever a merchant endpoint returns, we either get clean data or an ActivityError, never a crash."""
    try:
        out = activity.validate(data)
    except activity.ActivityError:
        return
    assert isinstance(out["events"], list)
    assert all(isinstance(v, int) and v >= 0 for v in out["contacts"].values())


@settings(max_examples=300, deadline=None)
@given(st.lists(st.fixed_dictionaries({
    "id": st.sampled_from([f"dp_{i}" for i in range(15)]),
    "status": st.sampled_from(["won", "lost", "needs_response", "under_review", "warning_closed", "prevented"]),
    "reason": st.sampled_from(REASONS), "amount": st.integers(0, 10**6), "currency": st.sampled_from(["usd", "gbp"])}),
    max_size=30, unique_by=lambda d: d["id"]),
    st.dictionaries(st.sampled_from([f"dp_{i}" for i in range(15)]),
                    st.sampled_from(["submitted", "accepted"]), max_size=15))
def test_stats_add_up(disputes, actions):
    responses = {k: {"dispute_id": k, "action": a, "strength": "strong", "reason": "x"} for k, a in actions.items()}
    s = stats.compute(disputes, responses, {})
    assert s.handled.total + s.baseline.total + s.accepted.total == s.total == len(disputes)
    assert sum(g.total for g in s.by_strength.values()) == s.handled.total
    for g in (s.handled, s.baseline):
        if g.decided:
            lo, hi = g.interval
            assert 0 <= lo <= g.win_rate <= hi <= 1
    won = sum(d["amount"] for d in disputes if d["status"] == "won" and actions.get(d["id"]) == "submitted"
              and d["currency"] == "usd")
    assert s.handled.recovered.get("usd", 0) == won
