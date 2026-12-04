"""Shopping history: what was added, what was bought and when.

Used for the charts, the statistics tab and the suggestions of frequently bought items.
Everything is plain JSON so it can be stored with Home Assistant's Store helper.
"""
from __future__ import annotations

from datetime import date, timedelta
import math
from statistics import median

from .categories import categorize
from .icons import emoji_for
from .merge import SourceItem
from .parser import normalize_key, parse_entry

MAX_DAYS = 400  # daily counters (enough for a year of weekly / weekday charts)
MAX_FREQUENCY = 300
MAX_PURCHASE_DATES = 30
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def _d(value: str) -> date:
    return date.fromisoformat(value)


class HistoryTracker:
    """Keeps daily counters, list frequency and purchases, serializable to JSON."""

    def __init__(self, data: dict | None = None) -> None:
        data = data or {}
        self.seen: dict[str, str] = dict(data.get("seen", {}))  # "entity|uid" -> status
        self.daily: dict[str, dict[str, int]] = dict(data.get("daily", {}))
        self.frequency: dict[str, dict] = dict(data.get("frequency", {}))
        # key -> {"name", "category", "dates": [iso, ...], "count", "cookidoo", "own"}
        self.purchases: dict[str, dict] = {k: dict(v) for k, v in data.get("purchases", {}).items()}
        self.snoozed: dict[str, str] = dict(data.get("snoozed", {}))  # key -> iso date until
        self.counted: dict[str, str] = dict(data.get("counted", {}))  # ident -> purchase date
        # ident -> [day it was counted as added (or None), product key, counted in frequency]
        self.added: dict[str, list] = {k: list(v) for k, v in data.get("added", {}).items()}
        # idents marked "already at home" whose additions were taken out of the statistics
        self.excluded: set[str] = set(data.get("excluded", []))
        self.initialized: bool = bool(data.get("initialized", False))

    def as_dict(self) -> dict:
        return {
            "seen": self.seen,
            "daily": self.daily,
            "frequency": self.frequency,
            "purchases": self.purchases,
            "snoozed": self.snoozed,
            "counted": self.counted,
            "added": self.added,
            "excluded": sorted(self.excluded),
            "initialized": self.initialized,
        }

    # ------------------------------------------------------------------ tracking
    def update(
        self,
        sources: list[SourceItem],
        today: str,
        overrides: dict[str, str] | None = None,
        not_bought: set[str] | None = None,
        unavailable: set[str] | None = None,
    ) -> bool:
        """Compare with the last snapshot. Returns True when something changed.

        ``not_bought`` holds "entity|uid" idents checked as "already at home" – they
        are not counted as purchases. Items of the lists in ``unavailable`` (entity ids)
        can't be seen right now and are kept as they were.
        """
        unavailable = unavailable or set()
        overrides = overrides or {}
        not_bought = not_bought or set()
        changed = self._apply_at_home(sources, not_bought)
        current: dict[str, str] = {}
        day = self.daily.setdefault(today, {"added": 0, "done": 0})
        for src in sources:
            ident = f"{src.entity_id}|{src.uid}"
            current[ident] = src.status
            previous = self.seen.get(ident)
            if previous is None:
                if ident in not_bought or src.done:
                    # Already "at home", or already checked when it showed up: nobody was
                    # seen buying it (it typically comes back after the list was unreachable),
                    # so it is not part of any statistic.
                    if ident in not_bought:
                        self.excluded.add(ident)
                else:
                    if self.initialized:
                        day["added"] += 1
                    self._count(src)
                    self.added[ident] = [
                        today if self.initialized else None,
                        self._key_name(src)[0],
                        True,
                    ]
                changed = True
            elif previous != src.status:
                if self.initialized:
                    if src.done:
                        if ident not in not_bought:
                            day["done"] += 1
                            self._purchase(src, today, overrides, ident)
                    elif self.counted.get(ident) == today:
                        self.retract(src, ident)  # unchecked again the same day
                changed = True
        for ident, status in self.seen.items():
            if ident not in current and ident.split("|", 1)[0] in unavailable:
                current[ident] = status  # list not reachable: keep, don't treat as removed
        if set(current) != set(self.seen):
            changed = True
        self.seen = current
        self.counted = {i: d for i, d in self.counted.items() if i in current}
        self.added = {i: v for i, v in self.added.items() if i in current}
        self.excluded &= set(current)
        if not self.initialized:
            self.initialized = True
            changed = True
        self._prune(today)
        return changed

    @staticmethod
    def _key_name(src: SourceItem) -> tuple[str, str]:
        parsed = parse_entry(src.summary, src.description)
        return normalize_key(parsed.name), parsed.name

    def _apply_at_home(self, sources: list[SourceItem], not_bought: set[str]) -> bool:
        """Take items marked "already at home" out of every statistic – and put them back
        when the marking is undone."""
        changed = False
        for src in sources:
            ident = f"{src.entity_id}|{src.uid}"
            if ident in not_bought:
                if ident in self.counted:
                    self.retract(src, ident)  # counted as bought before it was marked
                    changed = True
                if ident not in self.excluded and ident in self.seen:
                    self._uncount_added(src, ident)
                    self.excluded.add(ident)
                    changed = True
            elif ident in self.excluded:
                # "doch einkaufen": it is a real list entry again
                self.excluded.discard(ident)
                self._count(src)
                self.added[ident] = [None, self._key_name(src)[0], True]
                changed = True
        return changed

    def _uncount_added(self, src: SourceItem, ident: str) -> None:
        info = self.added.pop(ident, None)
        if info is None:
            # on the list since before this was tracked: it was counted when it showed up
            key, counted_day, in_frequency = self._key_name(src)[0], None, True
        else:
            counted_day, key, in_frequency = info
        if counted_day and counted_day in self.daily:
            self.daily[counted_day]["added"] = max(0, self.daily[counted_day]["added"] - 1)
        if in_frequency and key in self.frequency:
            self.frequency[key]["count"] -= 1
            if self.frequency[key]["count"] <= 0:
                del self.frequency[key]

    def forget(self, key: str) -> bool:
        """Remove a product from all statistics (for history that can't be told apart)."""
        found = False
        purchase = self.purchases.pop(key, None)
        if purchase:
            found = True
            for day in purchase.get("dates", []):
                if day in self.daily:
                    self.daily[day]["done"] = max(0, self.daily[day]["done"] - 1)
        if self.frequency.pop(key, None):
            found = True
        self.snoozed.pop(key, None)
        # entries of this product still on the list are not counted again
        self.counted = {i: d for i, d in self.counted.items() if self._ident_key(i) != key}
        for ident, info in list(self.added.items()):
            if info[1] == key:
                self.added[ident] = [None, key, False]
        return found

    def reset(self) -> None:
        """Start the statistics from scratch; what is on the lists right now stays known,
        so it isn't counted again."""
        self.daily, self.frequency, self.purchases = {}, {}, {}
        self.snoozed, self.counted = {}, {}
        self.added = {i: [None, info[1], False] for i, info in self.added.items()}

    def _ident_key(self, ident: str) -> str | None:
        info = self.added.get(ident)
        return info[1] if info else None

    def _count(self, src: SourceItem) -> None:
        key, name = self._key_name(src)
        entry = self.frequency.setdefault(key, {"name": name, "count": 0})
        entry["count"] += 1
        entry["name"] = name
        if len(self.frequency) > MAX_FREQUENCY:
            keep = sorted(self.frequency.items(), key=lambda kv: -kv[1]["count"])[:MAX_FREQUENCY]
            self.frequency = dict(keep)

    def _purchase(
        self, src: SourceItem, today: str, overrides: dict[str, str], ident: str | None = None
    ) -> None:
        if ident:
            self.counted[ident] = today
        key, name = self._key_name(src)
        entry = self.purchases.setdefault(
            key, {"name": name, "category": "other", "dates": [], "count": 0, "cookidoo": 0, "own": 0}
        )
        entry["name"] = name
        entry["category"] = overrides.get(key) or categorize(name, key)
        entry["count"] += 1
        entry["cookidoo" if src.is_cookidoo else "own"] += 1
        entry["dates"] = (entry["dates"] + [today])[-MAX_PURCHASE_DATES:]
        self.snoozed.pop(key, None)

    def record(self, src: SourceItem, today: str, overrides: dict[str, str] | None = None) -> None:
        """Count an already checked item as bought now (it was "at home" before)."""
        ident = f"{src.entity_id}|{src.uid}"
        if ident in self.counted:
            return
        self.daily.setdefault(today, {"added": 0, "done": 0})["done"] += 1
        self._purchase(src, today, overrides or {}, ident)

    def retract(self, src: SourceItem, ident: str) -> bool:
        """Undo the purchase that was counted for this list entry."""
        day = self.counted.pop(ident, None)
        if day is None:
            return False
        key, _ = self._key_name(src)
        entry = self.purchases.get(key)
        if entry and day in entry["dates"]:  # otherwise already removed with forget()
            if day in self.daily:
                self.daily[day]["done"] = max(0, self.daily[day]["done"] - 1)
            dates = entry["dates"]
            del dates[len(dates) - 1 - dates[::-1].index(day)]
            entry["count"] = max(0, entry["count"] - 1)
            field = "cookidoo" if src.is_cookidoo else "own"
            entry[field] = max(0, entry[field] - 1)
            if entry["count"] == 0:
                del self.purchases[key]
        return True

    def _prune(self, today: str) -> None:
        cutoff = (_d(today) - timedelta(days=MAX_DAYS)).isoformat()
        self.daily = {d: v for d, v in self.daily.items() if d >= cutoff}
        self.snoozed = {k: v for k, v in self.snoozed.items() if v > today}

    def snooze(self, key: str, today: str, days: int = 7) -> None:
        self.snoozed[key] = (_d(today) + timedelta(days=days)).isoformat()

    # ------------------------------------------------------------------ analysis
    @staticmethod
    def _interval(dates: list[str]) -> float | None:
        """Typical number of days between two purchases (median, ignores same-day repeats)."""
        days = sorted({_d(d) for d in dates})
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        return float(median(gaps)) if gaps else None

    def suggestions(self, today: str, open_keys: set[str], limit: int = 8) -> list[dict]:
        """Frequently bought items that are not on the list – most overdue first."""
        now = _d(today)
        result: list[dict] = []
        for key, p in self.purchases.items():
            if key in open_keys or key in self.snoozed or p["count"] < 2:
                continue
            interval = self._interval(p["dates"])
            last = max(p["dates"])
            since = (now - _d(last)).days
            if since < 1:
                continue  # just bought
            if interval:
                ratio = since / max(interval, 1)
                if ratio < 0.75:
                    continue
                reason = "fällig" if ratio >= 1 else "bald fällig"
            else:
                ratio, reason = 0.6, "oft gekauft"
            result.append(
                {
                    "key": key,
                    "name": p["name"],
                    "category": p.get("category", "other"),
                    "count": p["count"],
                    "interval": round(interval) if interval else None,
                    "days_since": since,
                    "reason": reason,
                    "score": round(min(ratio, 3) * math.log2(p["count"] + 1), 3),
                }
            )
        # items that were often on the list but never checked off here (e.g. history before
        # the purchase tracking existed) still make good suggestions
        known = {s["key"] for s in result}
        for key, f in self.frequency.items():
            if key in known or key in open_keys or key in self.snoozed or key in self.purchases:
                continue
            if f["count"] >= 3:
                result.append(
                    {
                        "key": key, "name": f["name"], "category": categorize(f["name"], key),
                        "count": f["count"], "interval": None, "days_since": None,
                        "reason": "oft auf der Liste", "score": round(0.4 * math.log2(f["count"] + 1), 3),
                    }
                )
        result.sort(key=lambda s: (-s["score"], s["name"]))
        for s in result[:limit]:
            s["emoji"] = emoji_for(s["name"], s["key"], s["category"])
        return result[:limit]

    def names(self, limit: int = 150) -> list[str]:
        """Known product names for autocompletion, most used first."""
        scores: dict[str, tuple[int, str]] = {}
        for key, f in self.frequency.items():
            scores[key] = (f["count"], f["name"])
        for key, p in self.purchases.items():
            count = p["count"] + scores.get(key, (0, ""))[0]
            scores[key] = (count, p["name"])
        ordered = sorted(scores.values(), key=lambda v: (-v[0], v[1]))
        return [name for _, name in ordered[:limit]]

    def statistics(self, today: str, weeks: int = 12) -> dict:
        now = _d(today)
        # weekly bought / added
        monday = now - timedelta(days=now.weekday())
        weekly = []
        for w in range(weeks - 1, -1, -1):
            start = monday - timedelta(weeks=w)
            bought = added = 0
            for i in range(7):
                values = self.daily.get((start + timedelta(days=i)).isoformat())
                if values:
                    bought += values["done"]
                    added += values["added"]
            weekly.append({"week": start.isoformat(), "bought": bought, "added": added})

        # weekday pattern and trips (days with at least one purchase) – last 90 days
        cutoff90 = (now - timedelta(days=89)).isoformat()
        cutoff30 = (now - timedelta(days=29)).isoformat()
        weekday = [0] * 7
        trips90 = trips30 = bought30 = 0
        for d, values in self.daily.items():
            if d < cutoff90 or not values["done"]:
                continue
            weekday[_d(d).weekday()] += values["done"]
            trips90 += 1
            if d >= cutoff30:
                trips30 += 1
                bought30 += values["done"]

        # categories & sources from purchases of the last 90 days
        categories: dict[str, int] = {}
        cookidoo = own = 0
        top = []
        for key, p in self.purchases.items():
            recent = [d for d in p["dates"] if d >= cutoff90]
            if recent:
                cat = p.get("category", "other")
                categories[cat] = categories.get(cat, 0) + len(recent)
            cookidoo += p.get("cookidoo", 0)
            own += p.get("own", 0)
            interval = self._interval(p["dates"])
            top.append(
                {
                    "key": key, "name": p["name"], "count": p["count"],
                    "interval": round(interval) if interval else None,
                    "last": max(p["dates"]) if p["dates"] else None,
                    "category": p.get("category", "other"),
                }
            )
        top.sort(key=lambda t: (-t["count"], t["name"]))
        top = top[:12]
        for t in top:
            t["emoji"] = emoji_for(t["name"], t["key"], t["category"])

        total = cookidoo + own
        first = min(self.daily) if self.daily else today
        return {
            "kpis": {
                "bought_30d": bought30,
                "trips_30d": trips30,
                "avg_per_trip": round(bought30 / trips30, 1) if trips30 else 0,
                "cookidoo_share": round(cookidoo / total * 100) if total else 0,
                "total_purchases": total,
                "distinct_items": len(self.purchases),
                "tracking_since": first,
                "favorite_weekday": WEEKDAYS[weekday.index(max(weekday))] if any(weekday) else None,
            },
            "weekly": weekly,
            "weekday": [{"day": WEEKDAYS[i], "bought": weekday[i]} for i in range(7)],
            "categories": dict(sorted(categories.items(), key=lambda kv: -kv[1])),
            "sources": {"cookidoo": cookidoo, "own": own},
            "top": top[:12],
        }

    def export(self, today: str, days: int = 14, top: int = 10) -> dict:
        start = _d(today)
        series = []
        for offset in range(days - 1, -1, -1):
            d = (start - timedelta(days=offset)).isoformat()
            values = self.daily.get(d, {"added": 0, "done": 0})
            series.append({"date": d, "added": values["added"], "done": values["done"]})
        top_items = sorted(self.frequency.values(), key=lambda v: (-v["count"], v["name"]))[:top]
        return {"daily": series, "top": top_items}
