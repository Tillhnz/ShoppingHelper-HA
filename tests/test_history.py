from custom_components.shopping_helper.logic.history import HistoryTracker
from custom_components.shopping_helper.logic.merge import SourceItem


def src(uid, summary, status="needs_action", cookidoo=False, entity="todo.list"):
    return SourceItem(entity, "Liste", uid, summary, None, status, cookidoo)


def _buy(tracker, uid, name, day, cookidoo=False):
    """Item appears open, then is checked off on the same day."""
    tracker.update([src(uid, name, cookidoo=cookidoo)], day)
    tracker.update([src(uid, name, "completed", cookidoo)], day)
    tracker.update([], day)  # removed from the list afterwards


def _tracker():
    t = HistoryTracker()
    t.update([], "2026-07-01")  # first run only seeds
    return t


def test_purchases_and_interval():
    t = _tracker()
    for i, day in enumerate(["2026-09-01", "2026-09-08", "2026-09-15", "2026-09-22"]):
        _buy(t, f"m{i}", "Milch", day)
    p = t.purchases["milch"]
    assert p["count"] == 4 and p["category"] == "dairy"
    assert t._interval(p["dates"]) == 7


def test_suggestion_due_and_not_on_list():
    t = _tracker()
    for i, day in enumerate(["2026-09-01", "2026-09-08", "2026-09-15"]):
        _buy(t, f"m{i}", "Milch", day)
    assert t.suggestions("2026-09-18", set()) == []  # 3 of 7 days – not due yet
    due = t.suggestions("2026-09-23", set())
    assert due[0]["name"] == "Milch" and due[0]["reason"] == "fällig"
    assert t.suggestions("2026-09-23", {"milch"}) == []  # already on the list
    t.snooze("milch", "2026-09-23", 7)
    assert t.suggestions("2026-09-25", set()) == []


def test_uncheck_same_day_takes_purchase_back():
    t = _tracker()
    t.update([src("a", "Brot")], "2026-09-01")
    t.update([src("a", "Brot", "completed")], "2026-09-01")
    t.update([src("a", "Brot")], "2026-09-01")
    assert "brot" not in t.purchases
    assert t.daily["2026-09-01"]["done"] == 0


def test_statistics():
    t = _tracker()
    _buy(t, "1", "Milch", "2026-10-19", cookidoo=False)  # Monday
    _buy(t, "2", "Mehl", "2026-10-19", cookidoo=True)
    _buy(t, "3", "Milch", "2026-10-24")  # Saturday
    stats = t.statistics("2026-10-25")
    k = stats["kpis"]
    assert k["bought_30d"] == 3 and k["trips_30d"] == 2 and k["avg_per_trip"] == 1.5
    assert k["cookidoo_share"] == 33 and k["favorite_weekday"] == "Mo"
    assert stats["weekly"][-1]["bought"] == 3
    assert stats["categories"] == {"dairy": 2, "baking": 1}
    assert stats["top"][0]["name"] == "Milch"
    assert "Milch" in t.names()


def test_old_storage_format_still_loads():
    t = HistoryTracker({"seen": {}, "daily": {}, "frequency": {"ei": {"name": "Eier", "count": 4}}, "initialized": True})
    assert t.purchases == {} and t.suggestions("2026-10-25", set())[0]["reason"] == "oft auf der Liste"


def test_items_at_home_are_not_purchases():
    t = _tracker()
    t.update([src("a", "Salz")], "2026-09-01")
    t.update([src("a", "Salz", "completed")], "2026-09-01", not_bought={"todo.list|a"})
    assert "salz" not in t.purchases and t.daily["2026-09-01"]["done"] == 0
    # a second "Salz" on another list is really bought ...
    nb = {"todo.list|a"}
    t.update([src("a", "Salz", "completed"), src("b", "Salz")], "2026-09-01", not_bought=nb)
    t.update([src("a", "Salz", "completed"), src("b", "Salz", "completed")], "2026-09-01", not_bought=nb)
    assert t.purchases["salz"]["count"] == 1
    # ... and putting the "at home" one back on the list must not undo that purchase
    t.update([src("a", "Salz"), src("b", "Salz", "completed")], "2026-09-01")
    assert t.purchases["salz"]["count"] == 1


def test_marked_at_home_after_checking_is_taken_back():
    t = _tracker()
    t.update([src("a", "Butter")], "2026-10-30")
    t.update([src("a", "Butter", "completed")], "2026-10-30")  # tapped: bought
    assert t.purchases["butter"]["count"] == 1
    # two days later it turns out it was at home: same status, now marked "at home"
    t.update([src("a", "Butter", "completed")], "2026-11-01", not_bought={"todo.list|a"})
    assert "butter" not in t.purchases
    assert t.daily["2026-10-30"]["done"] == 0
    assert t.statistics("2026-11-02")["kpis"]["total_purchases"] == 0


def test_record_counts_at_home_item_as_bought_once():
    t = _tracker()
    item = src("a", "Butter", "completed")
    t.update([src("a", "Butter")], "2026-10-30")
    t.update([item], "2026-10-30", not_bought={"todo.list|a"})
    assert "butter" not in t.purchases
    t.record(item, "2026-10-31")
    t.record(item, "2026-10-31")
    assert t.purchases["butter"]["count"] == 1 and t.daily["2026-10-31"]["done"] == 1


def test_at_home_items_count_nowhere():
    """Marked "at home": not bought, not added, not "often on the list", not suggested."""
    t = _tracker()
    for i, day in enumerate(["2026-11-01", "2026-11-08", "2026-11-15", "2026-11-22"]):
        ident = f"todo.list|s{i}"
        t.update([src(f"s{i}", "Salz")], day)  # shows up on the list ...
        t.update([src(f"s{i}", "Salz", "completed")], day, not_bought={ident})  # ... marked at home
        t.update([], day)
    assert "salz" not in t.purchases and "salz" not in t.frequency
    assert all(v["added"] == 0 and v["done"] == 0 for v in t.daily.values())
    assert t.suggestions("2026-11-30", set()) == []
    assert "Salz" not in t.names()
    assert t.export("2026-11-30")["top"] == []


def test_checked_first_then_at_home_is_removed_everywhere():
    t = _tracker()
    t.update([src("a", "Pfeffer")], "2026-11-01")
    t.update([src("a", "Pfeffer", "completed")], "2026-11-01")  # tapped as bought by mistake
    t.update([src("a", "Pfeffer", "completed")], "2026-11-02", not_bought={"todo.list|a"})
    assert "pfeffer" not in t.purchases and "pfeffer" not in t.frequency
    assert t.daily["2026-11-01"] == {"added": 0, "done": 0}


def test_undo_at_home_counts_again():
    t = _tracker()
    t.update([src("a", "Öl")], "2026-11-01")
    t.update([src("a", "Öl", "completed")], "2026-11-01", not_bought={"todo.list|a"})
    assert "öl" not in t.frequency
    t.update([src("a", "Öl")], "2026-11-01")  # "doch einkaufen"
    assert t.frequency["öl"]["count"] == 1
    t.update([src("a", "Öl", "completed")], "2026-11-02")  # really bought
    assert t.purchases["öl"]["count"] == 1


def test_items_already_at_home_before_tracking_are_cleaned_up():
    """Storage from an older version: on the list, counted, no tracking info yet."""
    t = HistoryTracker({
        "seen": {"todo.list|a": "completed"},
        "daily": {"2026-11-01": {"added": 1, "done": 0}},
        "frequency": {"zucker": {"name": "Zucker", "count": 4}},
        "initialized": True,
    })
    t.update([src("a", "Zucker", "completed")], "2026-11-03", not_bought={"todo.list|a"})
    assert t.frequency["zucker"]["count"] == 3


def test_forget_removes_a_product_from_old_history():
    t = _tracker()
    for i, day in enumerate(["2026-10-01", "2026-10-08", "2026-10-15"]):
        _buy(t, f"m{i}", "Senf", day)
    _buy(t, "x", "Milch", "2026-10-15")
    assert t.forget("senf")
    assert "senf" not in t.purchases and "senf" not in t.frequency
    assert t.daily["2026-10-15"]["done"] == 1  # Milch stays
    stats = t.statistics("2026-10-20")
    assert [x["name"] for x in stats["top"]] == ["Milch"] and stats["kpis"]["total_purchases"] == 1
    assert not t.forget("senf")
    # survives a restart
    assert "senf" not in HistoryTracker(t.as_dict()).purchases


def test_unreachable_list_does_not_recount_checked_items():
    """Nightly the list is briefly unavailable; afterwards nothing may count again."""
    t = _tracker()
    t.update([src("w", "Wasser")], "2026-11-28")
    t.update([src("w", "Wasser", "completed")], "2026-11-28", not_bought={"todo.list|w"})
    t.update([src("b", "Brot"), src("w", "Wasser", "completed")], "2026-11-28", not_bought={"todo.list|w"})
    t.update([src("b", "Brot", "completed"), src("w", "Wasser", "completed")], "2026-11-28",
             not_bought={"todo.list|w"})
    assert t.purchases["brot"]["count"] == 1
    for day in ["2026-11-29", "2026-11-30", "2026-12-01"]:
        t.update([], day, unavailable={"todo.list"})  # 02:21 list unavailable
        t.update([src("b", "Brot", "completed"), src("w", "Wasser", "completed")], day,
                 not_bought={"todo.list|w"})  # back again
    assert "wasser" not in t.purchases and "wasser" not in t.frequency
    assert t.purchases["brot"]["count"] == 1
    assert sum(v["done"] for v in t.daily.values()) == 1


def test_items_first_seen_checked_are_not_purchases():
    """Even if a list was gone for longer (state lost), a checked item that reappears
    was not seen being bought."""
    t = _tracker()
    t.update([src("p", "Pfeffer", "completed")], "2026-12-01")
    assert "pfeffer" not in t.purchases and t.daily["2026-12-01"] == {"added": 0, "done": 0}


def test_reset_starts_fresh_without_recounting_current_items():
    t = _tracker()
    _buy(t, "a", "Milch", "2026-11-01")
    t.update([src("b", "Brot")], "2026-11-02")
    t.reset()
    assert t.purchases == {} and t.frequency == {} and t.daily == {}
    t.update([src("b", "Brot")], "2026-11-03")  # still on the list: not added again
    assert t.frequency == {}
    t.update([src("b", "Brot", "completed")], "2026-11-03")  # bought after the reset
    assert t.purchases["brot"]["count"] == 1
