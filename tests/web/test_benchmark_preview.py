# tests/web/test_benchmark_preview.py
# ---------------------------------------------------------------
# The preview of a basket that is not saved yet: each series with its
# conversion, and the index the converted prices chain into. The
# database reads are replaced by dictionaries; the arithmetic is the
# materialization's own.
# ---------------------------------------------------------------

import contextlib
import datetime as dt

import pytest

from web.api.services import benchmarks as svc

D = [dt.date(2026, 1, n) for n in (5, 6, 7, 8)]
PRICES = {
    1: {D[0]: 10.0, D[1]: 11.0, D[2]: 11.0, D[3]: 12.1},     # the asset
    2: {D[0]: 4.0, D[1]: 4.0, D[2]: 5.0, D[3]: 5.0},         # multiplier
    3: {D[0]: 2.0, D[1]: 2.0, D[2]: 2.0, D[3]: 2.5},         # divisor
    4: {D[1]: 50.0, D[2]: 55.0, D[3]: 55.0},                 # starts a day late
    5: {},                                                   # registered, no prices
}


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    @contextlib.contextmanager
    def connection():
        yield None

    monkeypatch.setattr(svc, "get_connection", connection)
    monkeypatch.setattr(svc, "_series_labels", lambda conn, ids: {
        i: {"series_id": i, "entity_id": i, "field": "PX_LAST", "source": "test",
            "procode": f"S{i}"} for i in ids if i in PRICES})
    monkeypatch.setattr(svc.materialize_module, "_prices", lambda conn, i: PRICES[i])
    monkeypatch.setattr(svc.materialize_module, "_factors", lambda conn, entity_id: {})


def _leg(series_id, weight=1, fx=None, div=None):
    return {"label": f"L{series_id}", "series_id": series_id, "weight": weight,
            "fx_series_id": fx, "fx_divisor_series_id": div}


def test_the_index_follows_the_converted_price():
    out = svc.preview({"constituents": [_leg(1, fx=2, div=3)]})
    rows = out["rows"][::-1]                                  # oldest first
    converted = [10 * 4 / 2, 11 * 4 / 2, 11 * 5 / 2, 12.1 * 5 / 2.5]
    assert [r["legs"][0]["converted"] for r in rows] == pytest.approx(converted)
    assert [r["legs"][0]["raw"] for r in rows] == [10.0, 11.0, 11.0, 12.1]
    assert rows[2]["legs"][0]["factor"] == pytest.approx(2.5)
    assert [r["level"] for r in rows] == pytest.approx([100 * c / converted[0] for c in converted])
    assert rows[0]["change"] is None
    assert rows[1]["change"] == pytest.approx(0.10)
    assert out["constituents"][0]["fx_procode"] == "S2"
    assert out["constituents"][0]["fx_divisor_procode"] == "S3"
    assert out["weights_ok"] and out["problem"] is None
    assert (out["start"], out["end"], out["dates"]) == (str(D[0]), str(D[3]), 4)


def test_the_window_starts_when_every_constituent_has_a_price():
    out = svc.preview({"constituents": [_leg(1, 60), _leg(4, 40)]})
    assert out["start"] == str(D[1]) and out["dates"] == 3
    first = out["rows"][-1]
    assert first["level"] == pytest.approx(100.0)
    assert [c["weight"] for c in first["legs"]] == pytest.approx([0.6, 0.4])
    # 60% flat, 40% up 10%: the index moves 4%.
    assert out["rows"][-2]["change"] == pytest.approx(0.04)


def test_daily_rebalancing_is_the_weighted_sum_of_the_constituents_changes():
    legs = [_leg(1, 60), _leg(4, 40)]
    held = svc.preview({"constituents": legs})["rows"][::-1]
    daily = svc.preview({"constituents": legs, "rebalance": "daily"})
    rows = daily["rows"][::-1]
    assert daily["rebalance"] == "daily" and held[0]["level"] == rows[0]["level"] == pytest.approx(100.0)
    # D1 -> D2: series 1 flat, series 4 up 10%. D2 -> D3: series 1 up 10%, series 4 flat.
    assert [r["change"] for r in rows[1:]] == pytest.approx([0.6 * 0.0 + 0.4 * 0.10, 0.6 * 0.10 + 0.4 * 0.0])
    # The weights are restored on every date; held, they drift. (The last
    # date shows the weights it arrived with: there is no next day yet for
    # which to restore them.)
    for r in rows[:-1]:
        assert [c["weight"] for c in r["legs"]] == pytest.approx([0.6, 0.4])
    assert [c["weight"] for c in held[1]["legs"]] == pytest.approx([0.6 / 1.04, 0.44 / 1.04])
    assert held[2]["change"] != pytest.approx(rows[2]["change"])
    assert svc.preview({"constituents": legs})["rebalance"] == "manual"


def test_rows_come_newest_first_and_are_limited():
    out = svc.preview({"constituents": [_leg(1)], "rows": 2})
    assert [r["date"] for r in out["rows"]] == [str(D[3]), str(D[2])]
    assert out["dates"] == 4


def test_a_half_typed_basket_shows_its_series_and_says_what_is_missing():
    out = svc.preview({"constituents": [_leg(1, weight=None)]})
    assert out["rows"] == [] and "weight" in out["problem"]
    assert out["constituents"][0]["converted_points"] == 4

    out = svc.preview({"constituents": [_leg(1, 30), _leg(4, 30)]})
    assert out["rows"] and out["weights_ok"] is False        # 60: previews, cannot be saved

    out = svc.preview({"constituents": [_leg(1), _leg(5)]})
    assert out["rows"] == [] and "L5" in out["problem"]
    assert svc.preview({"constituents": []})["constituents"] == []


def test_an_unknown_series_is_refused():
    with pytest.raises(ValueError, match="does not exist"):
        svc.preview({"constituents": [_leg(99)]})
