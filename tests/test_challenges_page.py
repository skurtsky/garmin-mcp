"""Offline tests for Challenges on Today and the /challenges See All page
(tools/challenges_page.py): pin persistence, Today selection, page ordering,
status lines and the routes."""
from datetime import date

import pytest

import db
from tools import challenges_page as cp

TODAY = date(2026, 12, 3)


def _c(id_, name, start, end, cur=None, tgt=None, kind="badge", **extra):
    pct = round(cur / tgt * 100, 1) if cur is not None and tgt else None
    return {"kind": kind, "id": id_, "uuid": None, "name": name, "key": extra.get("key"),
            "start_date": start, "end_date": end, "current_value": cur, "target_value": tgt,
            "progress_pct": pct}


A = _c(1, "A", "2026-12-01", "2026-12-31", 10, 100)
B = _c(2, "B", "2026-12-01", "2026-12-10", 50, 100)
C = _c(3, "C", "2026-12-01", "2026-12-20", 5, 10)
D = _c(4, "D", "2026-12-05", "2026-12-06")
E = _c(5, "E", "2026-12-01", "2026-12-15", 1, 2, kind="virtual")
OLD = _c(6, "Old", "2026-11-01", "2026-11-30", 1, 2)
ALL = [A, B, C, D, E, OLD]


@pytest.fixture
def store(monkeypatch):
    data = {}
    monkeypatch.setattr(db, "get_setting", lambda k: data.get(k))
    monkeypatch.setattr(db, "set_setting", lambda k, v: data.pop(k, None) if v is None else data.__setitem__(k, v))
    return data


def test_pin_round_trip(store):
    assert cp.get_pinned() == []
    cp.set_pinned("badge:1", True)
    cp.set_pinned("virtual:5", True)
    cp.set_pinned("badge:1", True)                 # no duplicate
    assert store[cp.SETTING_KEY] == ["virtual:5", "badge:1"] and cp.get_pinned() == ["virtual:5", "badge:1"]
    cp.set_pinned("badge:1", False)
    assert cp.get_pinned() == ["virtual:5"]
    cp.set_pinned("virtual:5", False)
    assert cp.SETTING_KEY not in store and cp.get_pinned() == []


def test_get_pinned_survives_a_broken_store(monkeypatch):
    def boom(k):
        raise RuntimeError("no db")
    monkeypatch.setattr(db, "get_setting", boom)
    assert cp.get_pinned() == []


def test_key_includes_kind_so_ids_cannot_collide():
    assert cp.challenge_key(_c(1, "x", None, None, kind="badge")) != cp.challenge_key(_c(1, "x", None, None, kind="virtual"))
    assert cp.challenge_key({"kind": "badge", "id": None, "uuid": "u-1"}) == "badge:u-1"


def test_today_defaults_to_three_soonest_ending_active():
    got = cp.select_for_today(ALL, [], TODAY)
    assert [c["id"] for c in got] == [4, 2, 5]      # D(12-06) B(12-10) E(12-15); Old ended, excluded


def test_today_pinned_win_and_max_three():
    assert [c["id"] for c in cp.select_for_today(ALL, ["badge:1"], TODAY)] == [1]
    pins = ["badge:1", "badge:2", "badge:3", "badge:4"]
    got = cp.select_for_today(ALL, pins, TODAY)
    assert len(got) == 3 and [c["id"] for c in got] == [4, 2, 3]


def test_stale_pin_falls_back_to_default():
    assert [c["id"] for c in cp.select_for_today(ALL, ["badge:6", "badge:99"], TODAY)] == [4, 2, 5]


def test_see_all_lists_every_active_challenge_pinned_first():
    got = cp.order_for_page(ALL, ["badge:1", "badge:3"], TODAY)
    assert [c["id"] for c in got] == [3, 1, 4, 2, 5]
    assert 6 not in [c["id"] for c in got]


def test_status_lines():
    s = lambda c: cp.status_info(c, TODAY)
    assert s(_c(1, "n", "2026-12-04", "2026-12-30"))["line"] == "Starts Tomorrow"
    assert s(_c(1, "n", "2026-12-06", "2026-12-30"))["line"] == "Starts Sunday"
    assert s(_c(1, "n", "2026-12-11", "2026-12-30"))["line"] == "Starts Dec 11"
    started = s(_c(1, "Daily Steps", "2026-12-01", "2026-12-10", 15285, 100000))
    assert started["progress"] == "15,285 of 100,000 steps" and started["started"]
    assert started["line"] == "7 days left" and started["pct"] == 15.3
    assert s(_c(1, "n", "2026-12-01", "2026-12-04"))["line"] == "1 day left"
    assert s(_c(1, "n", "2026-12-01", "2026-12-03"))["line"] == "Ends today"


def test_today_section_renders_cards_and_see_all():
    html = cp.render_today_section(ALL, [], "tok", TODAY)
    assert "Challenges" in html and 'href="/challenges?token=tok"' in html and "See All" in html
    assert html.count('class="ch-card"') == 3
    assert "Starts Saturday" in html and 'class="ch-bar"' in html
    assert cp.render_today_section([], [], None, TODAY) == ""


def test_today_panel_includes_the_section():
    from tools import dashboard
    from tests.test_dashboard import SAMPLE
    page = dashboard.render_dashboard_html(dict(SAMPLE, challenges=[A], pinned_challenges=[]), token=None)
    assert "ch-sec" in page and "A" in page
    assert "ch-sec" not in dashboard.render_dashboard_html(SAMPLE, token=None)


def test_page_orders_pinned_first_with_pin_buttons():
    body = cp.render_challenges_body(ALL, ["badge:1"], "tok", TODAY)
    assert body.index(">A<") < body.index(">D<")
    assert 'aria-label="Unpin challenge"' in body and 'aria-label="Pin challenge"' in body
    assert 'action="/challenges/pin?token=tok"' in body and 'value="badge:1"' in body


def _client(monkeypatch):
    import server
    from starlette.testclient import TestClient
    monkeypatch.delenv("BEARER_TOKEN", raising=False)
    monkeypatch.setattr(server, "BEARER_TOKEN", None, raising=False)
    return TestClient(server.build_asgi_app(), follow_redirects=False)


def test_challenges_route(monkeypatch, store):
    monkeypatch.setattr(cp, "load_challenges", lambda: [A, B])
    r = _client(monkeypatch).get("/challenges")
    assert r.status_code == 200 and "Challenges" in r.text and ">B<" in r.text


def test_pin_route_persists_and_redirects(monkeypatch, store):
    client = _client(monkeypatch)
    r = client.post("/challenges/pin?token=t", data={"key": "badge:2", "pinned": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/challenges?token=t"
    assert store[cp.SETTING_KEY] == ["badge:2"]
    client.post("/challenges/pin", data={"key": "badge:2", "pinned": "0"})
    assert cp.SETTING_KEY not in store
    assert client.post("/challenges/pin", data={}).status_code == 400
    assert client.get("/challenges/pin").status_code == 405
