import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.sqlite3"))
    with TestClient(app) as c:
        yield c


def setup_households(client, spec):
    for hid, share in spec.items():
        r = client.put(f"/households/{hid}", json={"share": share, "name": f"H{hid}"})
        assert r.status_code == 200, r.text


def make_meter(client, label, household_id, start="2026-01-01"):
    r = client.post("/meters", json={"label": label})
    assert r.status_code == 201, r.text
    meter_id = r.json()["id"]
    if household_id is not None:
        t = client.post(
            f"/meters/{meter_id}/transfer",
            json={"household_id": household_id, "effective_date": start},
        )
        assert t.status_code == 200, t.text
    return meter_id


def fill_days(client, meter_id, days, usage):
    for day in days:
        r = client.put(f"/meters/{meter_id}/readings/{day}", json={"usage": usage})
        assert r.status_code == 200, r.text


def issue(client, month, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(f"/months/{month}/issue", json={}, headers=headers)


def test_gap_blocks_settlement_and_zero_is_a_reading(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    client.put("/generation/2026-03-01", json={"generation": 5})
    # no reading at all -> missing
    gaps = client.get("/months/2026-03/gaps").json()
    assert gaps["settleable"] is False
    assert gaps["gaps"][0]["day"] == "2026-03-01"
    assert gaps["gaps"][0]["missing_readings"][0]["meter_id"] == m
    resp = issue(client, "2026-03")
    assert resp.status_code == 409
    assert resp.json()["error"] == "month_not_settleable"

    # a zero reading is present and settles the day
    client.put("/meters/%d/readings/2026-03-01" % m, json={"usage": 0})
    days = client.get("/months/2026-03/gaps").json()["gaps"]
    assert all(g["day"] != "2026-03-01" for g in days)


def test_full_month_base_issue(client):
    setup_households(client, {1: 1, 2: 2})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-03-{d:02d}" for d in range(1, 32)]
    fill_days(client, m1, days, 10)
    fill_days(client, m2, days, 10)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 9})

    preview = client.get("/months/2026-03/preview").json()
    assert preview["settleable"] is True
    day1 = preview["days"][0]
    quotas = {h["household_id"]: h["kwh"] for h in day1["households"]}
    assert quotas == {1: 3, 2: 6}

    resp = issue(client, "2026-03")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "base"
    doc = body["document"]
    assert doc["kind"] == "base"
    assert doc["total_kwh"] == 31 * 9
    lines = {line["household_id"]: line for line in doc["lines"]}
    assert lines[1]["kwh"] == 31 * 3
    assert lines[2]["kwh"] == 31 * 6

    # idempotent base is not reissued
    again = client.post("/months/2026-03/issue", json={}).json()
    assert again["result"] == "no_change"


def test_base_document_is_immutable(client):
    import sqlite3

    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    fill_days(client, m, [f"2026-04-{d:02d}" for d in range(1, 31)], 5)
    for d in range(1, 31):
        client.put(f"/generation/2026-04-{d:02d}", json={"generation": 5})
    doc = issue(client, "2026-04").json()["document"]

    conn = sqlite3.connect(client.app.state.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE documents SET total_kwh = 0 WHERE id = ?", (doc["id"],))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM document_lines WHERE document_id = ?", (doc["id"],))
    finally:
        conn.close()


def test_reading_correction_produces_adjustment_not_new_base(client):
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-05-{d:02d}" for d in range(1, 32)]
    fill_days(client, m1, days, 4)
    fill_days(client, m2, days, 4)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 6})

    base = issue(client, "2026-05").json()["document"]
    base_lines = {line["household_id"]: line["kwh"] for line in base["lines"]}
    assert base_lines == {1: 31 * 3, 2: 31 * 3}

    # Correct one day: household 1 used nothing that day, so household 2 takes
    # that day's whole generation -- but only up to its own consumption of 4.
    client.put(f"/meters/{m1}/readings/2026-05-10", json={"usage": 0})
    adj = issue(client, "2026-05").json()
    assert adj["result"] == "adjustment"
    doc = adj["document"]
    lines = {line["household_id"]: line for line in doc["lines"]}
    assert lines[1]["kwh"] == -3
    assert lines[1]["posted_total_before"] == 93
    assert lines[1]["current_total"] == 90
    assert lines[2]["kwh"] == +1
    assert lines[2]["current_total"] == 94
    assert doc["total_kwh"] == -2  # net difference, not a restated month

    # the original base is untouched
    base_again = client.get(f"/documents/{base['id']}").json()
    assert base_again["lines"][0]["kwh"] == base_lines[base_again["lines"][0]["household_id"]]

    detail = client.get(f"/documents/{doc['id']}").json()
    assert len(detail["days"]) == 2
    day_rows = {(d["household_id"], d["day"]): d for d in detail["days"]}
    one = day_rows[(1, "2026-05-10")]
    assert one["base_kwh"] == 3
    assert one["prior_adjustment_kwh"] == 0
    assert one["previous_kwh"] == 3
    assert one["new_kwh"] == 0
    assert one["delta_kwh"] == -3
    assert one["meters_used"][0]["meter_id"] == m1
    assert one["ownership_now"][0]["household_id_now"] == 1

    two = day_rows[(2, "2026-05-10")]
    assert two["new_kwh"] == 4 and two["delta_kwh"] == 1

    # Idempotent replay of the adjustment
    adj_id = doc["id"]
    replay = issue(client, "2026-05").json()
    assert replay["result"] == "no_change"
    assert client.get(f"/documents/{adj_id}").json()["id"] == adj_id


def test_reverting_correction_does_not_double_compensate(client):
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-06-{d:02d}" for d in range(1, 31)]
    fill_days(client, m1, days, 4)
    fill_days(client, m2, days, 4)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 6})
    issue(client, "2026-06")

    # correct, then revert the same reading
    client.put(f"/meters/{m1}/readings/2026-06-05", json={"usage": 0})
    first = issue(client, "2026-06").json()
    assert first["result"] == "adjustment"
    assert {l["household_id"]: l["kwh"] for l in first["document"]["lines"]} == {
        1: -3, 2: 1
    }

    client.put(f"/meters/{m1}/readings/2026-06-05", json={"usage": 4})
    second = issue(client, "2026-06").json()
    assert second["result"] == "adjustment"
    lines = {l["household_id"]: l for l in second["document"]["lines"]}
    assert lines[1]["kwh"] == 3
    assert lines[2]["kwh"] == -1
    # The second statement's prior-adjustment column includes the first one,
    # so the household's net is back to the base value.
    detail = client.get(f"/documents/{second['document']['id']}").json()
    row = [d for d in detail["days"] if d["household_id"] == 1][0]
    assert row["base_kwh"] == 3
    assert row["prior_adjustment_kwh"] == -3
    assert row["previous_kwh"] == 0
    assert row["new_kwh"] == 3
    assert row["delta_kwh"] == 3

    stmt = client.get("/households/1/statements/2026-06").json()
    assert stmt["base_kwh"] == 90  # 30 days * 3 per day
    assert stmt["adjustment_kwh"] == 0
    assert stmt["net_kwh"] == 90

    # nothing left to adjust
    assert issue(client, "2026-06").json()["result"] == "no_change"


def test_ownership_correction_moves_quota_and_previous_owner_keeps_adjustment(client):
    setup_households(client, {1: 1, 2: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-07-{d:02d}" for d in range(1, 32)]
    fill_days(client, m, days, 5)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 5})
    base = issue(client, "2026-07").json()["document"]
    assert base["lines"][0]["household_id"] == 1
    assert base["lines"][0]["kwh"] == 155

    # household 1 moves out on the 20th; household 2 takes the meter
    client.post(
        f"/meters/{m}/transfer",
        json={"household_id": 2, "effective_date": "2026-07-20"},
    )
    adj = issue(client, "2026-07").json()
    assert adj["result"] == "adjustment"
    lines = {l["household_id"]: l for l in adj["document"]["lines"]}
    assert lines[1]["kwh"] == -60  # days 20..31 = 12 days * 5
    assert lines[2]["kwh"] == 60

    # The departed household still has its own adjustment document
    stmt1 = client.get("/households/1/statements/2026-07").json()
    assert stmt1["base_kwh"] == 155
    assert stmt1["adjustment_kwh"] == -60
    assert stmt1["net_kwh"] == 95
    stmt2 = client.get("/households/2/statements/2026-07").json()
    assert stmt2["base_kwh"] == 0
    assert stmt2["adjustment_kwh"] == 60

    # Retroactive correction of who owned a settled day
    client.post(
        f"/meters/{m}/ownership-correction",
        json={"day": "2026-07-19", "household_id": 2},
    )
    second = issue(client, "2026-07").json()
    assert second["result"] == "adjustment"
    detail = client.get(f"/documents/{second['document']['id']}").json()
    assert len(detail["days"]) == 2
    for row in detail["days"]:
        assert row["day"] == "2026-07-19"
        assert abs(row["delta_kwh"]) == 5

    # day 19 originally belonged to household 1, now to household 2
    row = [d for d in detail["days"] if d["household_id"] == 1][0]
    assert row["meters_used"][0]["household_id"] == 1
    assert row["ownership_now"][0]["household_id_now"] == 2


def test_idempotency_key_retry_returns_same_document(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    fill_days(client, m, [f"2026-08-{d:02d}" for d in range(1, 32)], 5)
    for d in range(1, 32):
        client.put(f"/generation/2026-08-{d:02d}", json={"generation": 5})

    first = issue(client, "2026-08", key="k-1")
    assert first.status_code == 200
    second = issue(client, "2026-08", key="k-1")
    assert second.status_code == 200
    assert second.json()["replayed"] is True
    assert second.json()["document"]["id"] == first.json()["document"]["id"]

    # a key bound to one month cannot be used for another
    other = issue(client, "2026-09", key="k-1")
    assert other.status_code == 409


def test_concurrent_corrections_and_issuance_never_lose_a_change(client):
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-10-{d:02d}" for d in range(1, 32)]
    fill_days(client, m1, days, 4)
    fill_days(client, m2, days, 4)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 6})

    errors = []

    def correct(day_index):
        try:
            r = client.put(
                f"/meters/{m1}/readings/2026-10-{day_index:02d}",
                json={"usage": 0},
            )
            assert r.status_code == 200
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def issue_loop():
        try:
            for _ in range(3):
                r = issue(client, "2026-10")
                assert r.status_code == 200, r.text
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=issue_loop)]
    threads += [threading.Thread(target=correct, args=(d,)) for d in (5, 6, 7, 8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    issue(client, "2026-10")

    # Every correction must be reflected in the posted totals: household 1's
    # net must equal the sum over the month recomputed from current inputs.
    stmt = client.get("/households/1/statements/2026-10").json()
    preview = client.get("/months/2026-10/preview").json()
    expected = sum(
        h["kwh"]
        for day in preview["days"]
        for h in day["households"]
        if h["household_id"] == 1
    )
    assert stmt["net_kwh"] == expected
    assert stmt["net_kwh"] == 31 * 3 - 4 * 3


def test_concurrent_issue_with_same_key_issues_once(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    fill_days(client, m, [f"2026-11-{d:02d}" for d in range(1, 31)], 5)
    for d in range(1, 31):
        client.put(f"/generation/2026-11-{d:02d}", json={"generation": 5})

    results = []
    errors = []

    def go():
        try:
            results.append(issue(client, "2026-11", key="same").json())
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    ids = {r["document"]["id"] for r in results if r["document"]}
    assert len(ids) == 1
    docs = client.get("/months/2026-11/documents").json()
    assert len(docs) == 1


def test_unowned_meter_missing_reading_does_not_block(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    orphan = make_meter(client, "ORPHAN", None)
    fill_days(client, m, [f"2026-12-{d:02d}" for d in range(1, 32)], 5)
    for d in range(1, 32):
        client.put(f"/generation/2026-12-{d:02d}", json={"generation": 5})
    resp = issue(client, "2026-12")
    assert resp.status_code == 200, resp.text
    assert client.get(f"/meters/{orphan}/readings?start=2026-12-01&end=2026-12-31").json() == []


def test_transfer_effective_day_belongs_to_new_household(client):
    setup_households(client, {1: 1, 2: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-02-{d:02d}" for d in range(1, 29)]
    fill_days(client, m, days, 5)
    client.post(f"/meters/{m}/transfer", json={"household_id": 2, "effective_date": "2026-02-10"})

    history = client.get(f"/meters/{m}/ownership").json()
    assert history[0]["household_id"] == 1
    assert history[0]["end_date"] == "2026-02-10"
    assert history[1]["household_id"] == 2
    assert history[1]["start_date"] == "2026-02-10"

    for d in days:
        client.put(f"/generation/{d}", json={"generation": 5})
    doc = issue(client, "2026-02").json()["document"]
    lines = {l["household_id"]: l["kwh"] for l in doc["lines"]}
    assert lines[1] == 9 * 5
    assert lines[2] == 19 * 5


def test_multiple_meters_same_household_aggregate(client):
    setup_households(client, {1: 1, 2: 1})
    a = make_meter(client, "A", 1)
    b = make_meter(client, "B", 1)
    c = make_meter(client, "C", 2)
    fill_days(client, a, ["2026-01-01"], 2)
    fill_days(client, b, ["2026-01-01"], 3)
    fill_days(client, c, ["2026-01-01"], 5)
    client.put("/generation/2026-01-01", json={"generation": 6})
    preview = client.get("/months/2026-01/preview").json()
    quotas = {h["household_id"]: h["kwh"] for h in preview["days"][0]["households"]}
    assert quotas == {1: 3, 2: 3}

    # duplicate meter label rejected
    assert client.post("/meters", json={"label": "A"}).status_code == 409


def test_share_change_affects_next_issuance(client):
    setup_households(client, {1: 1, 2: 1})
    a = make_meter(client, "A", 1)
    b = make_meter(client, "B", 2)
    days = [f"2026-01-{d:02d}" for d in range(1, 32)]
    fill_days(client, a, days, 100)
    fill_days(client, b, days, 100)
    for d in days:
        client.put(f"/generation/{d}", json={"generation": 10})
    issue(client, "2026-01")

    client.patch("/households/2", json={"share": 3})
    adj = issue(client, "2026-01").json()
    assert adj["result"] == "adjustment"
    lines = {l["household_id"]: l["kwh"] for l in adj["document"]["lines"]}
    # was 5/5 per day, now 2.5 -> 2 and 7.5 -> 8 per day (7 or 8 anyway:
    # floor 2/7 with residual 1 to share 3)
    assert lines[1] < 0 and lines[2] > 0


def test_adjustment_catalogue_lists_source_days_and_base(client):
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-02-{d:02d}" for d in range(1, 29)]
    fill_days(client, m1, days, 4)
    fill_days(client, m2, days, 4)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 6})
    base = issue(client, "2026-02").json()["document"]

    client.put(f"/meters/{m1}/readings/2026-02-03", json={"usage": 1})
    adj = issue(client, "2026-02").json()["document"]

    catalogue = client.get("/households/1/adjustments").json()
    assert len(catalogue) == 1
    entry = catalogue[0]
    assert entry["document_id"] == adj["id"]
    assert entry["base_document_id"] == base["id"]
    assert entry["month"] == "2026-02"
    assert [d["day"] for d in entry["days"]] == ["2026-02-03"]
    day = entry["days"][0]
    assert day["base_kwh"] == 3
    assert day["previous_kwh"] == 3
    assert day["new_kwh"] >= 0
    assert day["delta_kwh"] == day["new_kwh"] - day["previous_kwh"]

    # Detail query exposes both the settlement that was used and current owner.
    detail = client.get(f"/documents/{adj['id']}").json()
    row = [d for d in detail["days"] if d["household_id"] == 1][0]
    assert row["meters_used"][0]["meter_id"] == m1
    assert row["ownership_now"][0]["household_id_now"] == 1
    assert detail["day_snapshots"]["2026-02-03"]["generation"] == 6


def test_cancelling_days_across_month_still_show_source_days(client):
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-03-{d:02d}" for d in range(1, 32)]
    fill_days(client, m1, days, 10)
    fill_days(client, m2, days, 10)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 10})
    issue(client, "2026-03")

    # Two corrections whose per-day effects cancel over the month: on the 10th
    # household 1 consumes less, on the 11th household 2 does.  Each household
    # nets to zero, but the source days must still be listed.
    client.put(f"/meters/{m1}/readings/2026-03-10", json={"usage": 2})
    client.put(f"/meters/{m2}/readings/2026-03-11", json={"usage": 2})
    adj = issue(client, "2026-03").json()
    assert adj["result"] == "adjustment"
    lines = {l["household_id"]: l for l in adj["document"]["lines"]}
    assert lines[1]["kwh"] == 0
    assert lines[2]["kwh"] == 0
    detail = client.get(f"/documents/{adj['document']['id']}").json()
    assert len(detail["days"]) == 4
    days = {(d["household_id"], d["day"]): d for d in detail["days"]}
    assert days[(1, "2026-03-10")]["previous_kwh"] == 5
    assert days[(1, "2026-03-10")]["new_kwh"] == 2
    assert days[(1, "2026-03-10")]["delta_kwh"] == -3
    assert days[(2, "2026-03-10")]["new_kwh"] == 8
    assert days[(2, "2026-03-10")]["delta_kwh"] == 3
    assert days[(1, "2026-03-11")]["new_kwh"] == 8
    assert days[(1, "2026-03-11")]["delta_kwh"] == 3
    assert days[(2, "2026-03-11")]["new_kwh"] == 2
    assert days[(2, "2026-03-11")]["delta_kwh"] == -3


def test_correction_that_creates_a_gap_blocks_issuance(client):
    setup_households(client, {1: 1, 2: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-04-{d:02d}" for d in range(1, 31)]
    fill_days(client, m, days, 5)
    # the reading for the 15th is deliberately absent
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(client.app.state.db_path)
    conn.execute("DELETE FROM readings WHERE meter_id = ? AND day = '2026-04-15'", (m,))
    conn.commit()
    conn.close()
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 5})

    gaps = client.get("/months/2026-04/gaps").json()
    assert gaps["settleable"] is False
    assert [g["day"] for g in gaps["gaps"]] == ["2026-04-15"]
    assert client.post("/months/2026-04/issue", json={}).status_code == 409

    # the missing reading is filled in later, then the month settles
    client.put(f"/meters/{m}/readings/2026-04-15", json={"usage": 5})
    assert client.get("/months/2026-04/gaps").json()["settleable"] is True
    assert issue(client, "2026-04").json()["result"] == "base"


def test_new_household_entering_after_base_gets_its_own_line(client):
    setup_households(client, {1: 1, 2: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-05-{d:02d}" for d in range(1, 32)]
    fill_days(client, m, days, 100)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 100})
    issue(client, "2026-05")

    # household 2 is retroactively made owner of days 25..31; a brand new
    # household 3 takes over from the 29th.
    setup_households(client, {3: 1})
    client.post(
        f"/meters/{m}/transfer",
        json={"household_id": 2, "effective_date": "2026-05-25"},
    )
    client.post(
        f"/meters/{m}/transfer",
        json={"household_id": 3, "effective_date": "2026-05-29"},
    )
    adj = issue(client, "2026-05").json()
    lines = {l["household_id"]: l for l in adj["document"]["lines"]}
    assert set(lines) == {1, 2, 3}
    assert lines[1]["kwh"] == -7 * 100
    assert lines[2]["kwh"] == 4 * 100
    assert lines[3]["kwh"] == 3 * 100
    assert lines[1]["current_total"] == 24 * 100
    assert lines[3]["posted_total_before"] == 0
    assert lines[3]["current_total"] == 3 * 100


def test_missing_generation_blocks_a_settleable_day(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-06-{d:02d}" for d in range(1, 31)]
    fill_days(client, m, days, 5)
    for day in days[:-1]:
        client.put(f"/generation/{day}", json={"generation": 5})

    gaps = client.get("/months/2026-06/gaps").json()
    assert gaps["settleable"] is False
    assert len(gaps["gaps"]) == 1
    gap = gaps["gaps"][0]
    assert gap["day"] == days[-1]
    assert gap["missing_generation"] is True
    assert gap["missing_readings"] == []
    assert client.post("/months/2026-06/issue", json={}).status_code == 409

    client.put(f"/generation/{days[-1]}", json={"generation": 0})
    assert client.get("/months/2026-06/gaps").json()["settleable"] is True
    assert issue(client, "2026-06").json()["result"] == "base"


def test_month_with_no_meters_settles_without_generation(client):
    resp = issue(client, "2026-07")
    assert resp.status_code == 200
    assert resp.json()["result"] == "base"
    assert resp.json()["document"]["total_kwh"] == 0


def test_double_correction_only_compensates_once(client):
    setup_households(client, {1: 1})
    m = make_meter(client, "M1", 1)
    days = [f"2026-08-{d:02d}" for d in range(1, 32)]
    fill_days(client, m, days, 5)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 5})
    issue(client, "2026-08")

    client.put(f"/meters/{m}/readings/2026-08-01", json={"usage": 2})
    client.put(f"/meters/{m}/readings/2026-08-02", json={"usage": 3})
    adj = issue(client, "2026-08").json()
    assert adj["result"] == "adjustment"
    assert adj["document"]["total_kwh"] == -5

    # Issuing again with identical inputs produces nothing further.
    again = issue(client, "2026-08").json()
    assert again["result"] == "no_change"
    stmt = client.get("/households/1/statements/2026-08").json()
    assert stmt["base_kwh"] == 155
    assert stmt["adjustment_kwh"] == -5
    assert stmt["net_kwh"] == 150


def test_retroactive_ownership_change_when_new_household_joined_later(client):
    """A backward correction on a settled day recomputes every household."""
    setup_households(client, {1: 1, 2: 1})
    m1 = make_meter(client, "M1", 1)
    m2 = make_meter(client, "M2", 2)
    days = [f"2026-09-{d:02d}" for d in range(1, 31)]
    fill_days(client, m1, days, 6)
    fill_days(client, m2, days, 6)
    for day in days:
        client.put(f"/generation/{day}", json={"generation": 6})
    base = issue(client, "2026-09").json()["document"]
    assert {l["household_id"]: l["kwh"] for l in base["lines"]} == {1: 90, 2: 90}

    # Historically the 15th belonged to household 2; move it back.
    client.post(
        f"/meters/{m1}/ownership-correction",
        json={"day": "2026-09-15", "household_id": 2},
    )
    preview = client.get("/months/2026-09/preview").json()
    day15 = [d for d in preview["days"] if d["day"] == "2026-09-15"][0]
    # household 1 has no meter on that day any more, so it is absent entirely
    assert {h["household_id"]: h["consumption"] for h in day15["households"]} == {2: 12}
    assert {h["household_id"]: h["kwh"] for h in day15["households"]} == {2: 6}

    adj = issue(client, "2026-09").json()
    lines = {l["household_id"]: l["kwh"] for l in adj["document"]["lines"]}
    assert lines == {1: -3, 2: 3}

    # Vacating the 15th changes nothing: household 2 was already capped at its
    # own consumption, so the recomputed day is identical.  No spurious
    # zero-document is created toward the month's posting.
    client.post(
        f"/meters/{m1}/ownership-correction",
        json={"day": "2026-09-15", "household_id": None},
    )
    assert issue(client, "2026-09").json()["result"] == "no_change"
    stmt = client.get("/households/2/statements/2026-09").json()
    assert stmt["net_kwh"] == 93

    # Putting the day back with household 1 undoes the first adjustment.
    client.post(
        f"/meters/{m1}/ownership-correction",
        json={"day": "2026-09-15", "household_id": 1},
    )
    back = issue(client, "2026-09").json()
    assert back["result"] == "adjustment"
    lines = {l["household_id"]: l["kwh"] for l in back["document"]["lines"]}
    assert lines == {1: 3, 2: -3}
    assert client.get("/households/1/statements/2026-09").json()["net_kwh"] == 90
    assert client.get("/households/2/statements/2026-09").json()["net_kwh"] == 90
