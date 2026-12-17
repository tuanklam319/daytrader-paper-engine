import tomllib
from datetime import datetime, time, date
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


class NewsBlackouts:
    """Dated windows ([[window]]) and optional weekday-recurring windows ([[recurring]]), all ET."""

    def __init__(self, windows=None, recurring=None):
        self.windows = windows or []      # (start_dt_et, end_dt_et, label)
        self.recurring = recurring or []  # (weekdays set, start time, end time, label)

    @classmethod
    def load(cls, path) -> "NewsBlackouts":
        p = Path(path)
        if not p.exists():
            return cls()
        data = tomllib.loads(p.read_text())
        wins = []
        for w in data.get("window", []):
            d = date.fromisoformat(w["date"])
            wins.append((datetime.combine(d, _t(w["start"]), ET), datetime.combine(d, _t(w["end"]), ET), w.get("label", "news")))
        rec = []
        for r in data.get("recurring", []):
            rec.append((set(r.get("weekdays", [0, 1, 2, 3, 4])), _t(r["start"]), _t(r["end"]), r.get("label", "recurring")))
        return cls(wins, rec)

    def active(self, now_et: datetime) -> str | None:
        for s, e, label in self.windows:
            if s <= now_et < e:
                return label
        t = now_et.timetz().replace(tzinfo=None)
        for days, s, e, label in self.recurring:
            if now_et.weekday() in days and s <= t < e:
                return label
        return None

    def upcoming(self, now_et: datetime, n=5):
        return [(s.isoformat(), e.isoformat(), l) for s, e, l in sorted(self.windows) if e > now_et][:n]
