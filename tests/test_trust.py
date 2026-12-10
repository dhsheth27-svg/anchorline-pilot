from anchorline.config import Rules
from anchorline.db import init_db, make_engine
from anchorline.trust import record_outcome, trust

R = Rules()


def test_trust_starts_at_half_learns_and_stays_in_bounds(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    with e.connect() as c:
        assert trust(c, "benzinga", "earnings_beat", R) == 0.5
    for i in range(30):
        t = record_outcome(e, "benzinga", "earnings_beat", f"T{i}", False, R)
    assert t == R.trust_floor  # a source that keeps being wrong bottoms out at the floor
    for i in range(60):
        t = record_outcome(e, "prnewswire", "contract_win", f"W{i}", True, R)
    assert t == R.trust_ceiling


def test_pair_blends_with_source_overall(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    for i in range(4):
        record_outcome(e, "benzinga", "analyst_upgrade", f"L{i}", False, R)
        record_outcome(e, "benzinga", "earnings_beat", f"W{i}", True, R)
    with e.connect() as c:
        bad, good, new = (trust(c, "benzinga", et, R) for et in ("analyst_upgrade", "earnings_beat", "buyback"))
    assert bad < new == 0.5 < good  # each pair learns its own record; an untried pair uses the source overall
    assert 0.3 < bad  # 4 trades are not yet enough to override the source's overall record
