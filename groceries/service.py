"""What the page, the tile and voice do with OurGroceries.

Which lists this hub shows, and its primary list, are stored by OurGroceries
list id in the app's state, so renames carry through. Everything here is
admin-only; callers check that first.
"""
from __future__ import annotations

import logging
import threading

from bdh_sdk.storage import app_state

from . import cloud, model

log = logging.getLogger(__name__)
APP = "groceries"
state = app_state(APP)
CHOICE_KEY = "lists"

OVERVIEW_TTL = 20
LIST_TTL = 3600  # keyed by versionId, which changes on every edit
CATEGORIES_TTL = 3600
MASTER_TTL = 6 * 3600
MAX_VALUE = 1000

_choice_lock = threading.Lock()


class NotFound(LookupError):
    """No such list (or not shown on this hub) or item."""


class Invalid(ValueError):
    """A request the app can't act on."""


class MoveFailed(cloud.CloudError):
    """Adding to the target list failed: nothing moved."""


# ------------------------------------------------------------------ reads

def _read(key, ttl, fn, last_key=None):
    """A cached read, falling back to the last good answer while OurGroceries is
    down: ``(value, stale_since or None)``."""
    try:
        return cloud.read(key, ttl, fn, last_key=last_key), None
    except (cloud.NotConfigured, cloud.LoginRefused):
        raise
    except cloud.CloudError:
        prev = cloud.last(last_key or key)
        if prev is None:
            raise
        return prev[1], prev[0]


def overview():
    """``([{id, name, count, version}], stale_since)`` for every list in the account."""
    data, stale = _read("overview", OVERVIEW_TTL, lambda c: c.get_my_lists())
    lists = []
    for raw in (data or {}).get("shoppingLists") or ():
        if isinstance(raw, dict) and raw.get("id"):
            lists.append({"id": str(raw["id"]), "name": model.clean(raw.get("name")) or "Untitled",
                          "count": int(raw.get("activeCount") or 0), "version": str(raw.get("versionId") or "")})
    return lists, stale


def _optional(key, ttl, fn):
    try:
        data, _ = _read(key, ttl, fn)
    except (cloud.NotConfigured, cloud.LoginRefused):
        raise
    except cloud.CloudError:
        return None
    return data


def categories():
    """``[{id, name}]`` in the user's order; empty when unavailable (a list without headers beats none)."""
    return model.categories(_optional("categories", CATEGORIES_TTL, lambda c: c.get_category_items()))


def master():
    """The master list's raw items (for autocomplete); empty when unavailable."""
    data = _optional("master", MASTER_TTL, lambda c: c.get_master_list())
    try:
        return [m for m in data["list"]["items"] if isinstance(m, dict)]
    except (KeyError, TypeError):
        return []


def items(list_id, version=""):
    """``(items, stale_since)`` of one list, cached per versionId."""
    data, stale = _read(f"list:{list_id}:{version}", LIST_TTL, lambda c: c.get_list_items(list_id),
                        last_key=f"list:{list_id}")
    return model.items(data), stale


def _fresh_items(list_id):
    cloud.forget(f"list:{list_id}:", "overview")
    data = cloud.read(f"list:{list_id}:", 0, lambda c: c.get_list_items(list_id), last_key=f"list:{list_id}")
    return model.items(data)


# ------------------------------------------------------------------ the hub's lists

def saved_choice():
    raw = state.get(CHOICE_KEY) or {}
    shown = [str(i) for i in raw.get("shown") or () if i]
    return {"shown": list(dict.fromkeys(shown)), "primary": str(raw.get("primary") or "") or None,
            "primary_name": str(raw.get("primary_name") or ""), "saved": bool(raw)}


def save_choice(shown, primary, all_lists):
    """Store the shown lists and the primary (by id). The primary is always shown."""
    known = {l["id"]: l for l in all_lists}
    shown = [str(i) for i in shown or () if str(i) in known]
    if primary:
        primary = str(primary)
        if primary not in known:
            raise Invalid("Choose a primary list that exists.")
        if primary not in shown:
            shown.insert(0, primary)
    elif shown:
        raise Invalid("Choose a primary list.")
    else:
        primary = None
    value = {"shown": list(dict.fromkeys(shown)), "primary": primary,
             "primary_name": known[primary]["name"] if primary else ""}
    state.set(CHOICE_KEY, value)
    return value


def _defaults(all_lists):
    """First sign-in: primary "Shopping List"/"Groceries", else the most used list; only it shown."""
    counts = None
    if not any(model.key(l["name"]) in ("shopping list", "groceries") for l in all_lists):
        counts = {}
        for l in all_lists:
            try:
                its, _ = items(l["id"], l["version"])
            except cloud.CloudError:
                continue
            counts[l["id"]] = len(model.crossed(its))
    primary = model.pick_default_primary(all_lists, counts)
    return save_choice([primary] if primary else [], primary, all_lists)


def lists():
    """The hub's view of the account: ``{all, shown, primary, primary_missing, stale}``.

    ``shown`` is in tab order (the primary first, then the others by name).
    When the saved primary is gone, the first shown list stands in and
    ``primary_missing`` holds the old name.
    """
    all_lists, stale = overview()
    with _choice_lock:
        choice = saved_choice()
        if not choice["saved"] and all_lists and stale is None:
            choice = {**_defaults(all_lists), "saved": True}
    by_id = {l["id"]: l for l in all_lists}
    shown = [by_id[i] for i in choice["shown"] if i in by_id]
    primary = by_id.get(choice["primary"]) if choice["primary"] in {l["id"] for l in shown} else None
    others = sorted((l for l in shown if primary is None or l["id"] != primary["id"]),
                    key=lambda l: model.key(l["name"]))
    missing = ""
    if primary is None and choice["primary"] and choice["primary"] not in by_id:
        missing = choice["primary_name"] or "Your primary list"
    if primary is None and others:
        primary = others.pop(0)
    tabs = ([primary] if primary else []) + others
    return {"all": all_lists, "shown": tabs, "primary": primary, "primary_missing": missing,
            "choice": choice, "stale": stale}


def shown_list(list_id, view=None):
    view = view or lists()
    for l in view["shown"]:
        if l["id"] == str(list_id):
            return l
    raise NotFound("That list isn't shown on this hub.")


# ------------------------------------------------------------------ the page

def page(list_id=None, limit=12):
    """Everything the page draws for one list."""
    view = lists()
    out = {"lists": [{"id": l["id"], "name": l["name"], "count": l["count"]} for l in view["shown"]],
           "primary": view["primary"]["id"] if view["primary"] else None,
           "primary_missing": view["primary_missing"], "stale": view["stale"], "list": None}
    if not view["shown"]:
        return out
    current = next((l for l in view["shown"] if l["id"] == str(list_id)), None) if list_id else None
    current = current or view["primary"]
    its, stale = items(current["id"], current["version"])
    done = model.crossed(its)
    act = model.active(its)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 12
    limit = max(1, min(limit, model.CROSSED_MAX))
    out["list"] = {"id": current["id"], "name": current["name"], "count": len(act),
                   "sections": model.sections(its, categories()),
                   "crossed": done[:limit], "crossed_total": len(done)}
    for tab in out["lists"]:
        if tab["id"] == current["id"]:
            tab["count"] = len(act)  # the live count for the open list
    out["stale"] = out["stale"] or stale
    return out


def suggestions(list_id, q):
    l = shown_list(list_id)
    its, _ = items(l["id"], l["version"])
    return model.suggest(q, its, master(), categories())


# ------------------------------------------------------------------ writes

def _clean_value(value):
    text = model.clean(value)
    if not text:
        raise Invalid("Type something to add.")
    if len(text) > MAX_VALUE:
        raise Invalid("That's too long for one item.")
    return text


def _new_id(answer):
    if isinstance(answer, dict):
        for k in ("itemId", "id"):
            if answer.get(k):
                return str(answer[k])
        inner = answer.get("item")
        if isinstance(inner, dict) and inner.get("id"):
            return str(inner["id"])
    return None


def _touch(list_id):
    return ("overview", f"list:{list_id}:")


def _insert(list_id, value, category):
    """Add ``value``; with no ``category`` OurGroceries picks one (from its master list)."""
    if category:
        answer = cloud.write(lambda c: c.add_item_to_list(list_id, value, category=category),
                             invalidate=_touch(list_id))
    else:
        answer = cloud.write(lambda c: c.add_item_to_list(list_id, value, auto_category=True),
                             invalidate=_touch(list_id))
    return _new_id(answer)


def _find_added(list_id, value, before_ids, new_id):
    guess = {"id": new_id or "", "value": value, "text": model.clean(value), "cat": None, "crossed_at": None}
    try:
        its = _fresh_items(list_id)
    except cloud.CloudError:
        return guess
    if new_id:
        hit = next((i for i in its if i["id"] == new_id), None)
        if hit:
            return hit
    k = model.key(value)
    hit = next((i for i in model.active(its) if model.key(i["value"]) == k and i["id"] not in before_ids), None)
    return hit or guess


def _uncross(list_id, item_id):
    cloud.write(lambda c: c.toggle_item_crossed_off(list_id, item_id, cross_off=False), invalidate=_touch(list_id))


def add(list_id, value, category=None):
    """Add to a list, the same rule everywhere: already on it -> nothing; crossed
    off -> put back; else a new item. ``{result, item, list}`` with result
    ``"already"``, ``"put_back"`` or ``"added"``."""
    l = shown_list(list_id)
    value = _clean_value(value)
    its = _fresh_items(l["id"])
    on, off = model.find(its, value)
    if on:
        return {"result": "already", "item": on, "list": l["name"]}
    if off:
        _uncross(l["id"], off["id"])
        return {"result": "put_back", "item": {**off, "crossed_at": None}, "list": l["name"]}
    before = {i["id"] for i in its}
    new_id = _insert(l["id"], value, category)
    return {"result": "added", "item": _find_added(l["id"], value, before, new_id), "list": l["name"]}


def cross(list_id, item_id, crossed_off=True):
    l = shown_list(list_id)
    cloud.write(lambda c: c.toggle_item_crossed_off(l["id"], str(item_id), cross_off=bool(crossed_off)),
                invalidate=_touch(l["id"]))
    return {"result": "crossed" if crossed_off else "put_back"}


def _item(list_id, item_id):
    for it in _fresh_items(list_id):
        if it["id"] == str(item_id):
            return it
    raise NotFound("That item isn't on the list any more.")


def remove(list_id, item_id):
    """Delete an item; the answer carries what Undo needs to add it back."""
    l = shown_list(list_id)
    it = _item(l["id"], item_id)
    cloud.write(lambda c: c.remove_item_from_list(l["id"], it["id"]), invalidate=_touch(l["id"]))
    return {"result": "removed", "item": it}


def restore(list_id, value, category=None, crossed_off=False):
    """Undo a remove: add the text back (in its category), crossed off if it was."""
    l = shown_list(list_id)
    value = _clean_value(value)
    before = {i["id"] for i in _fresh_items(l["id"])}
    new_id = _insert(l["id"], value, category)
    it = _find_added(l["id"], value, before, new_id)
    if crossed_off and it.get("id"):
        cloud.write(lambda c: c.toggle_item_crossed_off(l["id"], it["id"], cross_off=True), invalidate=_touch(l["id"]))
    return {"result": "restored", "item": it}


def move(item_id, source_id, target_id):
    """Move = add to the target (same text and category), then delete from the
    source; OurGroceries has no move. If the add fails nothing changed
    (:class:`MoveFailed`). If the delete fails the item is on both lists and
    the answer says ``"partial"`` so the page can offer to retry the delete."""
    view = lists()
    src, dst = shown_list(source_id, view), shown_list(target_id, view)
    if src["id"] == dst["id"]:
        raise Invalid("Pick another list.")
    it = _item(src["id"], item_id)
    try:
        dst_items = _fresh_items(dst["id"])
        on, off = model.find(dst_items, it["value"])
        if on:
            new = on
        elif off:
            _uncross(dst["id"], off["id"])
            new = {**off, "crossed_at": None}
        else:
            before = {i["id"] for i in dst_items}
            new = _find_added(dst["id"], it["value"], before, _insert(dst["id"], it["value"], it["cat"]))
    except cloud.CloudError as exc:
        raise MoveFailed(str(exc)) from exc
    out = {"item": it, "new": new, "from": {"id": src["id"], "name": src["name"]},
           "to": {"id": dst["id"], "name": dst["name"]}}
    try:
        cloud.write(lambda c: c.remove_item_from_list(src["id"], it["id"]), invalidate=_touch(src["id"]))
    except cloud.CloudError:
        log.warning("move: added to the target but the delete from the source failed")
        return {**out, "result": "partial"}
    return {**out, "result": "moved"}


# ------------------------------------------------------------------ settings

def check_account():
    """The settings page's account note: ``(level, text)``."""
    if not cloud.configured():
        return "info", "Enter the email and password you use for OurGroceries in the settings above."
    cloud.forget("overview")
    try:
        all_lists, stale = overview()
    except cloud.LoginRefused:
        return "bad", "OurGroceries didn't accept that email or password."
    except cloud.CloudError:
        stale = True
        all_lists = []
    if stale is not None:
        return "bad", "Can't reach OurGroceries right now; your details are saved and will be tried again."
    n = len(all_lists)
    return "ok", f"Signed in to OurGroceries. Found {n} list{'' if n == 1 else 's'}."
