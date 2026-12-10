"""Source trust learning (brief section 7).

Each source, and each (source, event_type) pair, has a Beta(alpha, beta) record starting at Beta(2, 2) = 0.5.
A closed trade is a win if it beat SPY over the same holding period. trust = alpha / (alpha + beta), kept
between the floor and ceiling. With little data on a pair, it is blended with the source's overall trust.
"""
from __future__ import annotations

from sqlalchemy import insert, select, update

from .config import Rules
from .db import sources, trust_history

PAIR_WEIGHT_AT = 5  # after 5 closed trades on a pair, the pair's own record counts for half


def _key(source: str, event_type: str | None = None) -> str:
    return f"{source}|{event_type}" if event_type else source


def _get(conn, name: str, rules: Rules) -> tuple[float, float, bool]:
    r = conn.execute(select(sources.c.alpha, sources.c.beta).where(sources.c.name == name)).first()
    return (r.alpha, r.beta, True) if r else (rules.trust_prior_alpha, rules.trust_prior_beta, False)


def trust(conn, source: str, event_type: str, rules: Rules) -> float:
    a, b, _ = _get(conn, _key(source), rules)
    overall = a / (a + b)
    pa, pb, _ = _get(conn, _key(source, event_type), rules)
    n = (pa + pb) - (rules.trust_prior_alpha + rules.trust_prior_beta)
    w = n / (n + PAIR_WEIGHT_AT)
    t = w * (pa / (pa + pb)) + (1 - w) * overall
    return round(min(max(t, rules.trust_floor), rules.trust_ceiling), 4)


def record_outcome(eng, source: str, event_type: str, trade_id: str, win: bool, rules: Rules) -> float:
    with eng.begin() as c:
        for name in (_key(source), _key(source, event_type)):
            a, b, exists = _get(c, name, rules)
            a, b = (a + 1, b) if win else (a, b + 1)
            if exists:
                c.execute(update(sources).where(sources.c.name == name).values(alpha=a, beta=b))
            else:
                c.execute(insert(sources).values(name=name, alpha=a, beta=b))
            c.execute(insert(trust_history).values(source=name, trade_id=trade_id, alpha=a, beta=b,
                                                   trust=round(a / (a + b), 4), win=win))
        return trust(c, source, event_type, rules)
