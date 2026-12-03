from tests.conftest import client as make_client



c = make_client()


def test_index_lists_all_disputes():
    r = c.get("/")
    assert r.status_code == 200
    for d in ("dp_dd_1", "dp_dd_2", "dp_fr_1", "dp_lo_1"):
        assert d in r.text


def test_full_flow_stage_then_submit():
    r = c.get("/disputes/dp_dd_2")
    assert r.status_code == 200 and "did not cancel before this charge" in r.text
    # cannot submit before staging
    assert c.post("/disputes/dp_dd_2/submit", data={"confirm": "yes"}).status_code == 400
    r = c.post("/disputes/dp_dd_2/stage",
               data={"ev_cancellation_rebuttal": "The customer did not cancel before this charge."},
               follow_redirects=True)
    assert r.status_code == 200
    # confirmation box required
    assert c.post("/disputes/dp_dd_2/submit", data={}).status_code == 400
    r = c.post("/disputes/dp_dd_2/submit", data={"confirm": "yes"}, follow_redirects=True)
    assert r.status_code == 200 and "Submitted" in r.text
    assert c.post("/disputes/dp_dd_2/submit", data={"confirm": "yes"}).status_code == 409


def test_losing_case_shows_accept_warning():
    r = c.get("/disputes/dp_lo_1")
    assert "Consider accepting" in r.text


def test_no_path_traversal():
    assert c.get("/files/dp_dd_2/..%2F..%2Fapp%2Fmain.py").status_code == 404
