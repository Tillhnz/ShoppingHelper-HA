"""Coordinator: reads all selected to-do lists and builds the merged shopping list."""
from __future__ import annotations

from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CATEGORY_ORDER,
    CONF_CLEAR_COOKIDOO,
    CONF_COOKIDOO_LISTS,
    CONF_DEFAULT_LIST,
    CONF_OWN_LISTS,
    COOKIDOO_DOMAIN,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .logic.categories import CATEGORY_BY_ID, resolve_order
from .logic.history import HistoryTracker
from .logic.merge import STATUS_DONE, STATUS_OPEN, SourceItem, merge_items
from .logic.recipes import Recipe, RecipeIngredient, build_recipes

_LOGGER = logging.getLogger(__name__)
TODO = "todo"
RECIPES_MAX_AGE = 30 * 60  # seconds; recipes are also re-read whenever the ingredient list changes
RECIPES_RETRY = 5 * 60


class ShoppingHelperCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch, merge and track shopping list items."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=5),
        )
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.overrides: dict[str, str] = {}
        self.history = HistoryTracker()
        self._sources: list[SourceItem] = []
        # Items that can't be deleted at the source (Cookidoo ingredients) are hidden instead:
        # entity_id -> {uid: status at the time of hiding}. They come back when their status
        # changes (e.g. unchecked in Cookidoo) and are forgotten once they leave the list.
        self.hidden: dict[str, dict[str, str]] = {}
        # Items marked "already at home": entity_id -> {uid: status}. They are checked at the
        # source (Cookidoo: "vorhanden") but don't count as purchases.
        self.have: dict[str, dict[str, str]] = {}
        # (entity_id, uid) -> time it was marked; kept until the list confirms the check,
        # so a refresh that still sees the old "open" state doesn't drop the marking
        self._have_pending: dict[tuple[str, str], float] = {}
        self._unavailable: set[str] = set()
        # recipes on the Cookidoo shopping list (read through the Cookidoo integration)
        self._recipes: list[Recipe] = []
        self._recipes_entity: str | None = None
        self._recipes_status = "no_cookidoo"
        self._recipes_sig: tuple | None = None
        self._recipes_at = 0.0

    # ------------------------------------------------------------------ settings
    @property
    def settings(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    @property
    def list_entities(self) -> list[str]:
        s = self.settings
        lists = list(s.get(CONF_COOKIDOO_LISTS, [])) + list(s.get(CONF_OWN_LISTS, []))
        return list(dict.fromkeys(lists))

    @property
    def default_list(self) -> str | None:
        default = self.settings.get(CONF_DEFAULT_LIST)
        if default:
            return default
        own = self.settings.get(CONF_OWN_LISTS, [])
        return own[0] if own else (self.list_entities[0] if self.list_entities else None)

    def _is_cookidoo(self, entity_id: str) -> bool:
        if entity_id in self.settings.get(CONF_COOKIDOO_LISTS, []):
            return True
        entry = er.async_get(self.hass).async_get(entity_id)
        return bool(entry and entry.platform == COOKIDOO_DOMAIN)

    # ------------------------------------------------------------------ storage
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.overrides = dict(data.get("overrides", {}))
        self.history = HistoryTracker(data.get("history"))
        self.hidden = {k: dict(v) for k, v in data.get("hidden", {}).items()}
        self.have = {k: dict(v) for k, v in data.get("have", {}).items()}

    def _schedule_save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "overrides": self.overrides,
                "history": self.history.as_dict(),
                "hidden": self.hidden,
                "have": self.have,
            },
            10,
        )

    # ------------------------------------------------------------------ update
    async def _async_update_data(self) -> dict[str, Any]:
        sources: list[SourceItem] = []
        lists_meta: list[dict[str, Any]] = []
        for entity_id in self.list_entities:
            state = self.hass.states.get(entity_id)
            available = state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            meta = {
                "entity_id": entity_id,
                "name": state.name if state else entity_id,
                "cookidoo": self._is_cookidoo(entity_id),
                "available": available,
                "default": entity_id == self.default_list,
                "can_add": bool(
                    state
                    and int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
                    & TodoListEntityFeature.CREATE_TODO_ITEM
                ),
            }
            lists_meta.append(meta)
            if not available:
                continue
            try:
                response = await self.hass.services.async_call(
                    TODO,
                    "get_items",
                    {"status": [STATUS_OPEN, STATUS_DONE]},
                    target={"entity_id": entity_id},
                    blocking=True,
                    return_response=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not read %s: %s", entity_id, err)
                meta["available"] = False
                continue
            for item in (response or {}).get(entity_id, {}).get("items", []):
                sources.append(
                    SourceItem(
                        entity_id=entity_id,
                        list_name=meta["name"],
                        uid=item.get("uid", ""),
                        summary=item.get("summary", ""),
                        description=item.get("description"),
                        status=item.get("status", STATUS_OPEN),
                        is_cookidoo=meta["cookidoo"],
                    )
                )

        self._sources = sources
        # Lists that can't be read right now (restart, backup, cloud outage) keep everything
        # we know about them – their items did not leave the list, we just can't see them.
        self._unavailable = {m["entity_id"] for m in lists_meta if not m["available"]}
        await self._async_update_recipes()
        if self._prune_hidden() | self._prune_map(self.have, self._have_pending):
            self._schedule_save()
        today = dt_util.now().date().isoformat()
        not_bought = {f"{e}|{u}" for e, uids in self.have.items() for u in uids}
        if self.history.update(
            sources, today, self.overrides, not_bought, unavailable=self._unavailable
        ):
            self._schedule_save()
        return self._build(lists_meta)

    def _build(self, lists_meta: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        order = resolve_order(self.settings.get(CONF_CATEGORY_ORDER))
        visible = [s for s in self._sources if not self._is_hidden(s)]
        have = {(e, u) for e, uids in self.have.items() for u in uids}
        result = merge_items(visible, order, self.overrides, have)
        result["stats"]["hidden"] = len(self._sources) - len(visible)
        result["lists"] = lists_meta if lists_meta is not None else (self.data or {}).get("lists", [])
        today = dt_util.now().date().isoformat()
        open_keys = {
            item["key"]
            for category in result["categories"]
            for item in category["items"]
            if not item["checked"]
        }
        result["history"] = self.history.export(today)
        result["suggestions"] = self.history.suggestions(today, open_keys)
        result["statistics"] = self.history.statistics(today)
        result["known_names"] = self.history.names()
        result["recipes"] = self._recipe_cards(result)
        result["updated"] = dt_util.utcnow().isoformat()
        return result

    # ------------------------------------------------------------------ recipes
    def _cookidoo_ingredient_list(self) -> tuple[str, Any] | None:
        """The Cookidoo ingredient to-do entity and the Cookidoo client behind it."""
        registry = er.async_get(self.hass)
        for entity_id in self.list_entities:
            entry = registry.async_get(entity_id)
            if not (
                entry
                and entry.platform == COOKIDOO_DOMAIN
                and (entry.unique_id or "").endswith("_ingredients")
                and entry.config_entry_id
            ):
                continue
            config_entry = self.hass.config_entries.async_get_entry(entry.config_entry_id)
            client = getattr(getattr(config_entry, "runtime_data", None), "cookidoo", None)
            if client is not None and hasattr(client, "get_shopping_list_recipes"):
                return entity_id, client
            return entity_id, None
        return None

    async def _async_update_recipes(self) -> None:
        """Re-read the recipes when the ingredient list changed, otherwise now and then."""
        target = self._cookidoo_ingredient_list()
        if target is None:
            self._recipes, self._recipes_entity, self._recipes_status = [], None, "no_cookidoo"
            return
        entity_id, client = target
        self._recipes_entity = entity_id
        if client is None:
            self._recipes, self._recipes_status = [], "unavailable"
            return
        sig = tuple(s.uid for s in self._sources if s.entity_id == entity_id)
        age = time.monotonic() - self._recipes_at
        max_age = RECIPES_MAX_AGE if self._recipes_status == "ok" else RECIPES_RETRY
        if sig == self._recipes_sig and age < max_age:
            return
        self._recipes_sig, self._recipes_at = sig, time.monotonic()
        if not sig:
            self._recipes, self._recipes_status = [], "ok"
            return
        try:
            raw = await client.get_shopping_list_recipes()
        except Exception as err:  # noqa: BLE001 - optional feature, never break the list
            _LOGGER.debug("Reading the Cookidoo recipes failed: %s", err)
            self._recipes_status = "unavailable"
            return
        self._recipes = [
            Recipe(
                id=str(getattr(r, "id", "")),
                name=str(getattr(r, "name", "")),
                ingredients=[
                    RecipeIngredient(
                        name=str(getattr(i, "name", "")),
                        description=str(getattr(i, "description", "") or ""),
                    )
                    for i in getattr(r, "ingredients", []) or []
                ],
                url=getattr(r, "url", None) or None,
                thumbnail=getattr(r, "thumbnail", None) or None,
            )
            for r in raw or []
        ]
        self._recipes_status = "ok"

    def _recipe_cards(self, result: dict[str, Any]) -> dict[str, Any]:
        if self._recipes_status != "ok" or not self._recipes_entity:
            return {"status": self._recipes_status, "items": []}
        item_keys = {
            (src["entity_id"], src["uid"]): item["key"]
            for category in result["categories"]
            for item in category["items"]
            for src in item["sources"]
        }
        items = [s for s in self._sources if s.entity_id == self._recipes_entity]
        have = {(e, u) for e, uids in self.have.items() for u in uids}
        hidden = {(e, u) for e, uids in self.hidden.items() for u in uids}
        return {
            "status": "ok",
            "items": build_recipes(self._recipes, items, have, hidden, item_keys),
        }

    # ------------------------------------------------------------------ hidden items
    def _is_hidden(self, src: SourceItem) -> bool:
        return self.hidden.get(src.entity_id, {}).get(src.uid) == src.status

    def _hide(self, entity_id: str, uid: str, status: str) -> None:
        self.hidden.setdefault(entity_id, {})[uid] = status

    def _prune_hidden(self) -> bool:
        return self._prune_map(self.hidden)

    def _prune_map(
        self,
        mapping: dict[str, dict[str, str]],
        pending: dict[tuple[str, str], float] | None = None,
    ) -> bool:
        """Forget entries whose item left the list or whose status changed elsewhere."""
        current = {(s.entity_id, s.uid): s.status for s in self._sources}
        changed = False
        now = time.monotonic()
        for entity_id in list(mapping):
            if entity_id in self._unavailable:
                continue  # can't see the list right now – keep the markings
            uids = mapping[entity_id]
            for uid, status in list(uids.items()):
                ident = (entity_id, uid)
                if pending is not None and ident in pending:
                    if current.get(ident) == status:
                        del pending[ident]  # confirmed by the list
                        continue
                    if ident in current and now - pending[ident] < 600:
                        continue  # list hasn't caught up yet
                    del pending[ident]
                if current.get(ident) != status:
                    del uids[uid]
                    changed = True
            if not uids:
                del mapping[entity_id]
                changed = True
        return changed

    def _can_delete(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)) if state else 0
        return bool(features & TodoListEntityFeature.DELETE_TODO_ITEM)

    async def _delete_or_hide(self, entity_id: str, items: list[tuple[str, str]]) -> tuple[int, int]:
        """Delete (uid, status) pairs from a list; hide them where deleting is impossible."""
        if not items:
            return 0, 0
        if self._can_delete(entity_id):
            try:
                await self._call("remove_item", entity_id, {"item": [uid for uid, _ in items]})
                return len(items), 0
            except HomeAssistantError as err:
                _LOGGER.debug("Deleting from %s failed, hiding instead: %s", entity_id, err)
        for uid, status in items:
            self._hide(entity_id, uid, status)
        self._schedule_save()
        return 0, len(items)

    # ------------------------------------------------------------------ helpers
    def _find(self, key: str) -> dict[str, Any]:
        for category in (self.data or {}).get("categories", []):
            for item in category["items"]:
                if item["key"] == key:
                    return item
        raise HomeAssistantError(f"Artikel '{key}' nicht gefunden")

    async def _call(self, service: str, entity_id: str, data: dict[str, Any]) -> None:
        await self.hass.services.async_call(
            TODO, service, data, target={"entity_id": entity_id}, blocking=True
        )

    # ------------------------------------------------------------------ actions
    async def async_set_checked(self, key: str, checked: bool) -> None:
        """Check/uncheck a merged item on every list it came from."""
        item = self._find(key)
        status = STATUS_DONE if checked else STATUS_OPEN
        today = dt_util.now().date().isoformat()
        for src in item["sources"]:
            was_have = self.have.get(src["entity_id"], {}).pop(src["uid"], None) is not None
            self._have_pending.pop((src["entity_id"], src["uid"]), None)
            if src["status"] != status:
                await self._call(
                    "update_item", src["entity_id"], {"item": src["uid"], "status": status}
                )
            elif checked and was_have:
                # was "at home", now really bought – the list status doesn't change, so count it here
                self.history.record(self._source_item(src), today, self.overrides)
        self._schedule_save()
        await self.async_refresh()

    @staticmethod
    def _source_item(src: dict[str, Any]) -> SourceItem:
        return SourceItem(
            entity_id=src["entity_id"],
            list_name=src["list_name"],
            uid=src["uid"],
            summary=src["summary"],
            description=src.get("description"),
            status=src["status"],
            is_cookidoo=src["is_cookidoo"],
        )

    async def async_set_have(self, key: str, have: bool) -> None:
        """Mark an item as already at home (checked, but not bought) – or undo that."""
        item = self._find(key)
        status = STATUS_DONE if have else STATUS_OPEN
        for src in item["sources"]:
            entity_id, uid = src["entity_id"], src["uid"]
            if have:
                # record first so the history doesn't count the check as a purchase
                self.have.setdefault(entity_id, {})[uid] = STATUS_DONE
                if src["status"] != STATUS_DONE:
                    self._have_pending[(entity_id, uid)] = time.monotonic()
            else:
                self.have.get(entity_id, {}).pop(uid, None)
                self._have_pending.pop((entity_id, uid), None)
            if src["status"] != status:
                await self._call("update_item", entity_id, {"item": uid, "status": status})
        self.have = {e: u for e, u in self.have.items() if u}
        self._schedule_save()
        await self.async_refresh()

    async def async_add_item(
        self, name: str, entity_id: str | None = None, description: str | None = None
    ) -> None:
        target = entity_id or self.default_list
        if not target:
            raise HomeAssistantError("Keine Ziel-Liste konfiguriert")
        data: dict[str, Any] = {"item": name.strip()}
        if description:
            data["description"] = description
        await self._call("add_item", target, data)
        await self.async_refresh()

    async def async_remove(self, key: str) -> dict[str, int]:
        item = self._find(key)
        by_entity: dict[str, list[tuple[str, str]]] = {}
        for src in item["sources"]:
            by_entity.setdefault(src["entity_id"], []).append((src["uid"], src["status"]))
        removed = hidden = 0
        for entity_id, items in by_entity.items():
            r, h = await self._delete_or_hide(entity_id, items)
            removed, hidden = removed + r, hidden + h
        await self.async_refresh()
        return {"removed": removed, "hidden": hidden}

    async def async_snooze(self, key: str, days: int = 7) -> None:
        """Hide a suggestion for a while."""
        self.history.snooze(key, dt_util.now().date().isoformat(), days)
        self._schedule_save()
        self.async_set_updated_data(self._build())

    async def async_reset_statistics(self) -> None:
        """Delete all statistics and suggestions and start counting anew."""
        self.history.reset()
        self._schedule_save()
        self.async_set_updated_data(self._build())

    async def async_forget(self, key: str) -> None:
        """Remove a product from all statistics and suggestions."""
        self.history.forget(key)
        self._schedule_save()
        self.async_set_updated_data(self._build())

    async def async_set_category(self, key: str, category: str | None) -> None:
        if category and category not in CATEGORY_BY_ID:
            raise HomeAssistantError(f"Unbekannte Kategorie '{category}'")
        if category:
            self.overrides[key] = category
        else:
            self.overrides.pop(key, None)
        self._schedule_save()
        self.async_set_updated_data(self._build())

    # ------------------------------------------------------------------ cookidoo clear
    def _cookidoo_clear_target(self, cookidoo_entities: list[str]) -> tuple[str | None, str | None]:
        """Find the Cookidoo "clear shopping list" button and check it is safe to press.

        Returns (button_entity_id, None) when the list may be cleared, otherwise
        (None, reason): "disabled_option", "button_missing", "button_disabled",
        "button_unavailable" or "open_items".
        """
        if not self.settings.get(CONF_CLEAR_COOKIDOO, True):
            return None, "disabled_option"
        registry = er.async_get(self.hass)
        config_entry_ids = {
            entry.config_entry_id
            for eid in cookidoo_entities
            if (entry := registry.async_get(eid)) and entry.config_entry_id
        }
        reason = "button_missing"
        for config_entry_id in config_entry_ids:
            entries = er.async_entries_for_config_entry(registry, config_entry_id)
            button = next(
                (
                    e
                    for e in entries
                    if e.domain == "button"
                    and e.platform == COOKIDOO_DOMAIN
                    and (e.unique_id or "").endswith("_todo_clear")
                ),
                None,
            )
            if button is None:
                continue
            if button.disabled_by is not None:
                reason = "button_disabled"
                continue
            state = self.hass.states.get(button.entity_id)
            if state is None or state.state == STATE_UNAVAILABLE:
                reason = "button_unavailable"
                continue
            # The button empties *both* Cookidoo lists of this account – including lists
            # Shopping Helper doesn't show. Only press it when none of them has open items
            # (a to-do entity's state is its number of open items).
            for todo in (e for e in entries if e.domain == TODO):
                todo_state = self.hass.states.get(todo.entity_id)
                if todo_state is None or todo_state.state != "0":
                    reason = "open_items"
                    break
            else:
                return button.entity_id, None
        return None, reason

    async def async_clear_completed(self) -> dict[str, Any]:
        """Remove checked items everywhere.

        Own lists: checked items are deleted. Cookidoo: when everything is checked, the
        Cookidoo list is emptied via the integration's button; otherwise the checked
        ingredients are hidden (Cookidoo can't delete single ingredients).
        """
        await self.async_refresh()  # act on the current state of all lists
        cookidoo_entities = [e for e in self.list_entities if self._is_cookidoo(e)]
        by_entity: dict[str, list[tuple[str, str]]] = {}
        for src in self._sources:
            if src.done and not self._is_hidden(src):
                by_entity.setdefault(src.entity_id, []).append((src.uid, src.status))

        removed = hidden = 0
        cookidoo_cleared = False
        cookidoo_hint: str | None = None

        # also counts ingredients hidden by an earlier clean-up – they still sit in Cookidoo
        cookidoo_done = sum(
            1 for src in self._sources if src.entity_id in cookidoo_entities and src.done
        )
        if cookidoo_done:
            button, cookidoo_hint = self._cookidoo_clear_target(cookidoo_entities)
            if button:
                try:
                    await self.hass.services.async_call(
                        "button", "press", target={"entity_id": button}, blocking=True
                    )
                except HomeAssistantError as err:
                    _LOGGER.warning("Clearing the Cookidoo shopping list failed: %s", err)
                    cookidoo_hint = "press_failed"
                else:
                    cookidoo_cleared = True
                    removed += cookidoo_done
                    for entity_id in cookidoo_entities:
                        by_entity.pop(entity_id, None)
                        self.hidden.pop(entity_id, None)
                    self._schedule_save()

        for entity_id, items in by_entity.items():
            r, h = await self._delete_or_hide(entity_id, items)
            removed, hidden = removed + r, hidden + h
        await self.async_refresh()
        return {
            "removed": removed,
            "hidden": hidden,
            "cookidoo_cleared": cookidoo_cleared,
            "cookidoo_hint": None if cookidoo_cleared or not hidden else cookidoo_hint,
        }
