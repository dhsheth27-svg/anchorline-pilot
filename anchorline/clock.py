"""Market calendar and time helpers. All decisions use ET; the dashboard also shows IST.

Trading days come from Alpaca's market calendar, so holidays and half-days are handled by the broker's own data.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from .config import ET, IST


def now_et() -> datetime:
    return datetime.now(timezone.utc).astimezone(ET)


def et(dt: datetime) -> datetime:
    return dt.astimezone(ET)


def both(dt: datetime | None) -> str:
    """'09:35 ET / 20:05 IST' for display."""
    if not dt:
        return ""
    return f"{dt.astimezone(ET):%a %d %b %H:%M} ET / {dt.astimezone(IST):%H:%M} IST"


class Calendar:
    """Trading sessions from Alpaca: {date: (open_dt, close_dt)} in ET."""

    def __init__(self, sessions: dict[date, tuple[datetime, datetime]]):
        self.sessions = dict(sorted(sessions.items()))
        self.days = list(self.sessions)

    @classmethod
    def from_alpaca(cls, client, start: date, end: date) -> "Calendar":
        from alpaca.trading.requests import GetCalendarRequest

        rows = client.get_calendar(GetCalendarRequest(start=start, end=end))
        s = {}
        for r in rows:
            d = r.date if isinstance(r.date, date) else date.fromisoformat(str(r.date))
            o, c = r.open, r.close  # alpaca-py returns naive ET datetimes
            o = o.replace(tzinfo=ET) if o.tzinfo is None else o.astimezone(ET)
            c = c.replace(tzinfo=ET) if c.tzinfo is None else c.astimezone(ET)
            s[d] = (o, c)
        return cls(s)

    @classmethod
    def weekdays(cls, start: date, end: date) -> "Calendar":
        """Test/offline stand-in: every weekday is a 9:30-16:00 session."""
        s, d = {}, start
        while d <= end:
            if d.weekday() < 5:
                s[d] = (datetime.combine(d, time(9, 30), ET), datetime.combine(d, time(16), ET))
            d += timedelta(days=1)
        return cls(s)

    def is_trading_day(self, d: date) -> bool:
        return d in self.sessions

    def is_open(self, t: datetime) -> bool:
        s = self.sessions.get(et(t).date())
        return bool(s and s[0] <= et(t) < s[1])

    def close_of(self, d: date) -> datetime | None:
        s = self.sessions.get(d)
        return s[1] if s else None

    def previous_close(self, t: datetime) -> datetime:
        """The last regular-session close strictly before t (news after this is 'fresh')."""
        t = et(t)
        for d in reversed(self.days):
            c = self.sessions[d][1]
            if c <= t:
                return c
        raise ValueError("calendar does not reach back far enough")

    def nth_trading_day(self, start: date, n: int) -> date:
        """start counted as day 1 (hard rule 2): nth_trading_day(Mon, 3) == Wed."""
        days = [d for d in self.days if d >= start]
        if len(days) < n:
            raise ValueError("calendar does not reach far enough")
        return days[n - 1]

    def trading_days_between(self, a: date, b: date) -> int:
        """Holding days with a counted as day 1: same day = 1."""
        return len([d for d in self.days if a <= d <= b])


def load_calendar(client, around: date | None = None) -> Calendar:
    around = around or now_et().date()
    return Calendar.from_alpaca(client, around - timedelta(days=21), around + timedelta(days=21))
