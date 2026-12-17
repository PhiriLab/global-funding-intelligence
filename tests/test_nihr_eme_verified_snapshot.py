from datetime import datetime, timezone

from observatory.sources.nihr_verified_snapshot import CHECKED_AT, RECHECK_BY, verified_nihr_rounds


def test_bounded_snapshot_adds_three_distinct_eme_rounds_without_replacing_existing_six():
    rows = verified_nihr_rounds(CHECKED_AT)
    assert len(rows) == len({r.primary_url for r in rows}) == 9
    eme = {r.primary_url.rsplit("/", 1)[-1]: r for r in rows if "EME" in r.title}
    assert set(eme) == {"2026533", "2026534", "2026535"}
    for row in eme.values():
        assert row.opening_at == datetime(2026, 11, 26, 13, tzinfo=timezone.utc)
        assert row.closing_at == datetime(2027, 3, 24, 13, tzinfo=timezone.utc)
        assert row.status == "open" and not row.rolling
    assert not verified_nihr_rounds(RECHECK_BY)
