"""Coordinator clean-up logic, run against minimal Home Assistant stubs (no HA install needed)."""
import asyncio, sys, types
from dataclasses import dataclass
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
def mod(name, **kw):
    if name in sys.modules and not name.startswith("homeassistant"):
        return sys.modules[name]
    m = types.ModuleType(name); m.__dict__.update(kw); sys.modules[name] = m; return m
class HAErr(Exception): pass
class DUC:
    def __class_getitem__(cls, item): return cls
    def __init__(self, hass, logger, config_entry=None, name=None, update_interval=None):
        self.hass, self.config_entry, self.data = hass, config_entry, None
    async def async_refresh(self): self.data = await self._async_update_data()
    def async_set_updated_data(self, d): self.data = d
class Store:
    def __class_getitem__(cls, item): return cls
    def __init__(self, *a): pass
    def async_delay_save(self, fn, delay): fn()
@dataclass
class RegEntry:
    entity_id: str; domain: str; platform: str; config_entry_id: str; unique_id: str; disabled_by: object = None
class Registry:
    def __init__(self, entries): self.entries = {e.entity_id: e for e in entries}
    def async_get(self, eid): return self.entries.get(eid)
REG = Registry([])
er = types.SimpleNamespace(async_get=lambda hass: REG,
    async_entries_for_config_entry=lambda reg, ceid: [e for e in reg.entries.values() if e.config_entry_id == ceid])
from datetime import datetime
for n in ["homeassistant","homeassistant.components","homeassistant.helpers","homeassistant.util"]: mod(n)
mod("homeassistant.components.todo", TodoListEntityFeature=types.SimpleNamespace(CREATE_TODO_ITEM=1, DELETE_TODO_ITEM=2))
mod("homeassistant.config_entries", ConfigEntry=object)
mod("homeassistant.const", ATTR_SUPPORTED_FEATURES="supported_features", STATE_UNAVAILABLE="unavailable", STATE_UNKNOWN="unknown")
mod("homeassistant.core", HomeAssistant=object)
mod("homeassistant.exceptions", HomeAssistantError=HAErr)
sys.modules["homeassistant.helpers"].entity_registry = er
mod("homeassistant.helpers.entity_registry", **er.__dict__)
mod("homeassistant.helpers.storage", Store=Store)
mod("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=DUC)
dtu = types.SimpleNamespace(now=lambda: datetime(2026,10,25,10), utcnow=lambda: datetime(2026,10,25,9))
mod("homeassistant.util.dt", **dtu.__dict__); sys.modules["homeassistant.util"].dt = dtu
from custom_components.shopping_helper.coordinator import ShoppingHelperCoordinator

class State:
    def __init__(self, state, name, features=0): self.state, self.name, self.attributes = state, name, {"supported_features": features}
class Hass:
    def __init__(self, lists, states):
        self.lists, self.st, self.calls = lists, states, []
        self.states = types.SimpleNamespace(get=lambda eid: self.st.get(eid))
        self.services = types.SimpleNamespace(async_call=self.call)
    def sync_states(self):
        for eid, items in self.lists.items():
            self.st[eid].state = str(sum(1 for i in items if i["status"] == "needs_action"))
    async def call(self, domain, service, data=None, blocking=False, target=None, return_response=False):
        eid = target["entity_id"]; self.calls.append((domain, service, eid, data))
        if service == "get_items": return {eid: {"items": [dict(i) for i in self.lists[eid]]}}
        if service == "remove_item":
            if not self.st[eid].attributes["supported_features"] & 2: raise HAErr("not supported")
            self.lists[eid] = [i for i in self.lists[eid] if i["uid"] not in data["item"]]
        if service == "update_item":
            for i in self.lists[eid]:
                if i["uid"] == data["item"]:
                    i["status"] = data["status"]
        if service == "press":
            for e in ("todo.ck_list", "todo.ck_extra"): self.lists[e] = []
        self.sync_states()

class FakeCookidoo:
    def __init__(self, recipes):
        self.recipes, self.calls = recipes, 0

    async def get_shopping_list_recipes(self):
        self.calls += 1
        if isinstance(self.recipes, Exception):
            raise self.recipes
        return self.recipes


def setup(ck_list, ck_extra, own, button_disabled=None, recipes=None):
    global REG
    REG.entries.clear()
    for e in [RegEntry("todo.ck_list","todo","cookidoo","ck","acc_ingredients"), RegEntry("todo.ck_extra","todo","cookidoo","ck","acc_additional_items"),
              RegEntry("button.ck_clear","button","cookidoo","ck","acc_todo_clear", button_disabled)]: REG.entries[e.entity_id] = e
    hass = Hass({"todo.ck_list": ck_list, "todo.ck_extra": ck_extra, "todo.own": own},
                {"todo.ck_list": State("0","Cookidoo",4), "todo.ck_extra": State("0","Zusätzlich",7), "todo.own": State("0","Einkauf",7), "button.ck_clear": State("unknown","Leeren")})
    hass.sync_states()
    entry = types.SimpleNamespace(data={"cookidoo_lists": ["todo.ck_list","todo.ck_extra"], "own_lists": ["todo.own"]}, options={})
    client = FakeCookidoo(recipes if recipes is not None else [])
    ck_entry = types.SimpleNamespace(runtime_data=types.SimpleNamespace(cookidoo=client))
    hass.config_entries = types.SimpleNamespace(async_get_entry=lambda eid: ck_entry if eid == "ck" else None)
    hass.cookidoo = client
    return hass, ShoppingHelperCoordinator(hass, entry)
it = lambda uid, s, st="completed": {"uid": uid, "summary": s, "status": st}

async def main():
    # 1) all Cookidoo done -> button pressed, own done deleted
    hass, c = setup([it("a","Mehl"), it("b","Zwiebeln")], [], [it("x","Milch"), it("y","Brot","needs_action")])
    r = await c.async_clear_completed(); print("all done:", r, [x[1:3] for x in hass.calls if x[1] in ("press","remove_item")])
    assert r["cookidoo_cleared"] and r["removed"] == 3 and hass.lists["todo.own"] == [it("y","Brot","needs_action")]
    # 2) Cookidoo partially open -> hide, hint open_items, no press
    hass, c = setup([it("a","Mehl"), it("b","Zwiebeln","needs_action")], [], [])
    r = await c.async_clear_completed(); print("partial:", r)
    assert not r["cookidoo_cleared"] and r["hidden"] == 1 and r["cookidoo_hint"] == "open_items"
    assert c.data["stats"]["hidden"] == 1 and not any(x[1] == "press" for x in hass.calls)
    # 2b) later everything checked -> previously hidden also counted, button pressed
    hass.lists["todo.ck_list"][1]["status"] = "completed"; hass.sync_states()
    r = await c.async_clear_completed(); print("later:", r); assert r["cookidoo_cleared"] and r["removed"] == 2 and not c.hidden
    # 3) open item in extra list -> must not press
    hass, c = setup([it("a","Mehl")], [it("e","Alufolie","needs_action")], [])
    r = await c.async_clear_completed(); print("extra open:", r); assert not r["cookidoo_cleared"]
    # 4) button disabled
    hass, c = setup([it("a","Mehl")], [], [], button_disabled="integration")
    r = await c.async_clear_completed(); print("disabled:", r); assert r["cookidoo_hint"] == "button_disabled"
    # 5) option off
    hass, c = setup([it("a","Mehl")], [], []); c.config_entry.options = {"clear_cookidoo": False}
    r = await c.async_clear_completed(); print("option off:", r); assert not r["cookidoo_cleared"] and r["cookidoo_hint"] == "disabled_option"


async def have_flow():
    hass, c = setup([it("a", "Salz", "needs_action")], [], [it("x", "Milch", "needs_action")])
    await c.async_refresh()
    await c.async_set_have("salz", True)
    item = next(i for cat in c.data["categories"] for i in cat["items"] if i["key"] == "salz")
    assert item["have"] and hass.lists["todo.ck_list"][0]["status"] == "completed"
    assert "salz" not in c.history.purchases  # at home, not bought
    await c.async_set_checked("milch", True)
    assert c.history.purchases["milch"]["count"] == 1
    await c.async_set_have("salz", False)
    assert hass.lists["todo.ck_list"][0]["status"] == "needs_action" and not c.have


async def have_after_bought_flow():
    hass, c = setup([it("a", "Butter", "needs_action")], [], [])
    await c.async_refresh()
    await c.async_set_checked("butter", True)  # tapped by mistake
    assert c.history.purchases["butter"]["count"] == 1
    await c.async_set_have("butter", True)  # actually at home
    assert "butter" not in c.history.purchases
    assert c.data["statistics"]["kpis"]["total_purchases"] == 0
    await c.async_set_checked("butter", True)  # bought after all
    assert c.history.purchases["butter"]["count"] == 1


async def have_race_flow():
    """A refresh that still sees the old open state must not drop the marking."""
    hass, c = setup([it("a", "Salz", "needs_action")], [], [])
    await c.async_refresh()
    real_call = hass.call

    async def slow_call(domain, service, data=None, blocking=False, target=None, return_response=False):
        if service == "update_item":
            await c.async_refresh()  # stale refresh runs before the list is updated
        return await real_call(domain, service, data, blocking, target, return_response)

    hass.services.async_call = slow_call
    await c.async_set_have("salz", True)
    assert "salz" not in c.history.purchases and c.have


def test_have_after_bought():
    asyncio.run(have_after_bought_flow())


def test_have_race():
    asyncio.run(have_race_flow())


def _recipe(rid, name, ingredients):
    ns = types.SimpleNamespace
    return ns(id=rid, name=name, url=f"https://cookidoo.de/{rid}", thumbnail=None,
              ingredients=[ns(name=n, description=d) for n, d in ingredients])


async def recipes_flow():
    recipes = [_recipe("r1", "Pasta", [("Spaghetti", "500 g"), ("Salz", "1 Prise")])]
    items = [dict(it("a", "Spaghetti", "needs_action"), description="500 g"),
             dict(it("b", "Salz", "needs_action"), description="1 Prise")]
    hass, c = setup(items, [], [], recipes=recipes)
    await c.async_refresh()
    card = c.data["recipes"]["items"][0]
    assert c.data["recipes"]["status"] == "ok" and card["missing"] == 2
    await c.async_set_have("salz", True)
    await c.async_set_checked("spaghetti", True)
    card = c.data["recipes"]["items"][0]
    assert card["complete"] and {i["state"] for i in card["ingredients"]} == {"have", "bought"}
    calls = hass.cookidoo.calls
    await c.async_refresh()
    assert hass.cookidoo.calls == calls  # list unchanged → no new request


async def recipes_unavailable_flow():
    hass, c = setup([it("a", "Mehl", "needs_action")], [], [], recipes=RuntimeError("down"))
    await c.async_refresh()
    assert c.data["recipes"] == {"status": "unavailable", "items": []}
    assert c.data["stats"]["total"] == 1  # the list itself still works


def test_recipes():
    asyncio.run(recipes_flow())


def test_recipes_unavailable():
    asyncio.run(recipes_unavailable_flow())


async def forget_flow():
    hass, c = setup([it("a", "Senf", "needs_action")], [], [])
    await c.async_refresh()
    await c.async_set_checked("senf", True)
    assert c.data["statistics"]["kpis"]["total_purchases"] == 1
    await c.async_forget("senf")
    assert c.data["statistics"]["kpis"]["total_purchases"] == 0


def test_forget():
    asyncio.run(forget_flow())


async def unavailable_flow():
    """Marking "at home" survives the list being unreachable for a while."""
    hass, c = setup([it("w", "Wasser", "needs_action")], [], [])
    await c.async_refresh()
    await c.async_set_have("wasser", True)
    hass.st["todo.ck_list"].state = "unavailable"
    await c.async_refresh()
    hass.sync_states()  # back online
    await c.async_refresh()
    assert c.have and "wasser" not in c.history.purchases
    item = next(i for cat in c.data["categories"] for i in cat["items"] if i["key"] == "wasser")
    assert item["have"]


def test_unavailable_keeps_have():
    asyncio.run(unavailable_flow())


def test_have():
    asyncio.run(have_flow())


def test_clear_completed():
    asyncio.run(main())
