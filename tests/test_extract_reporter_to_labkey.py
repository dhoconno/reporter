import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils" / "data-processors"))

import extract_reporter_to_labkey as sync  # noqa: E402


def award(appl_id, cfda="93.866", notice="2026-11-01T00:00:00"):
    return {"appl_id": appl_id, "award_notice_date": notice, "date_added": notice, "cfda_code": cfda}


class RejectedResponse:
    status_code = 400
    text = "Could not convert value"

    def json(self):
        return {"exception": self.text}


class FakeQuery:
    def __init__(self, existing, reject=()):
        self.rows = set(existing)
        self.reject = set(reject)

    def select_rows(self, schema, query, columns=None, filter_array=None, max_rows=None):
        wanted = {int(x) for x in filter_array[0].value.split(";")}
        return {"rows": [{"appl_id": i} for i in sorted(self.rows & wanted)]}

    def insert_rows(self, schema, query, rows):
        if any(r["appl_id"] in self.reject for r in rows):
            raise sync.RequestError(RejectedResponse())
        self.rows.update(r["appl_id"] for r in rows)
        return {"rows": rows}


class FakeApi:
    def __init__(self, existing=(), reject=()):
        self.query = FakeQuery(existing, reject)


def test_iter_skips_non_awards_and_walks_weekly_chunks(monkeypatch):
    calls = []

    def fake_fetch(field, a, b, offset):
        calls.append((a, b, offset))
        recs = [award(int(a.replace("-", "")), notice=f"{a}T00:00:00"),
                {"appl_id": 1, "award_notice_date": None, "date_added": f"{a}T00:00:00"}]
        return recs[offset:offset + 500], len(recs)

    monkeypatch.setattr(sync, "fetch_batch", fake_fetch)
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    recs = list(sync.iter_reporter_awards("date_added", date(2026, 11, 1), date(2026, 11, 10)))
    assert [r["appl_id"] for r in recs] == [20261101, 20261108]
    # Each query runs one day past its chunk because RePORTER's to_date is midnight.
    assert {(a, b) for a, b, _ in calls} == {("2026-11-01", "2026-11-08"), ("2026-11-08", "2026-11-11")}


def test_iter_keeps_timestamped_last_day_and_drops_next_day(monkeypatch):
    def fake_fetch(field, a, b, offset):
        recs = [award(1, notice="2026-09-28T15:31:58"), award(2, notice="2026-09-29T00:00:00")]
        return recs, len(recs)

    monkeypatch.setattr(sync, "fetch_batch", fake_fetch)
    recs = list(sync.iter_reporter_awards("award_notice_date", date(2026, 9, 22), date(2026, 9, 28)))
    assert [r["appl_id"] for r in recs] == [1]


def test_iter_splits_week_that_exceeds_offset_limit(monkeypatch):
    def fake_fetch(field, a, b, offset):
        if a != str(date.fromisoformat(b) - timedelta(days=1)):
            return [], sync.REPORTER_MAX_OFFSET + 1
        return [award(int(a.replace("-", "")), notice=f"{a}T00:00:00")], 1

    monkeypatch.setattr(sync, "fetch_batch", fake_fetch)
    recs = list(sync.iter_reporter_awards("award_notice_date", date(2026, 8, 1), date(2026, 8, 3)))
    assert [r["appl_id"] for r in recs] == [20260801, 20260802, 20260803]


def test_sync_inserts_only_missing_text_cfda_awards(monkeypatch):
    monkeypatch.setattr(sync, "iter_reporter_awards",
                        lambda f, s, e: iter([award(1), award(2, cfda="93.KRR"), award(2)]))
    api = FakeApi(existing={1})
    found, already, inserted, failed, missing = sync.sync_window(api, "date_added", date(2026, 1, 1), date(2026, 1, 2), False)
    assert (found, already, inserted, failed, missing) == (2, 1, 1, [], set())
    assert api.query.rows == {1, 2}


def test_rejected_rows_are_reported_as_missing(monkeypatch):
    monkeypatch.setattr(sync, "iter_reporter_awards", lambda f, s, e: iter([award(1), award(2)]))
    api = FakeApi(reject={2})
    found, already, inserted, failed, missing = sync.sync_window(api, "date_added", date(2026, 1, 1), date(2026, 1, 2), False)
    assert inserted == 1
    assert [r["appl_id"] for r in failed] == [2]
    assert missing == {2}
