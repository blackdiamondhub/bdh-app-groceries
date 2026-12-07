"""What the page, the tile and voice do with OurGroceries.

Which lists this hub shows, and its primary list, are stored by OurGroceries
list id in the app's state, so renames carry through. Everything here is
admin-only; callers check that first.

Every change is checked: :class:`cloud.Rejected` means it definitely didn't
happen. When the answer was lost (:class:`cloud.Unknown`) the list is read
again; if the change shows, it counts as done, otherwise the caller hears it's
unknown. Nothing here claims a change it hasn't seen acknowledged.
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
#: The category the library sends by default; OurGroceries files it under no category.
NO_CATEGORY = "uncategorized"

_choice_lock = threading.Lock()


class NotFound(LookupError):
    """No such list (or not shown on this hub) or item."""


class Invalid(ValueError):
    """A request the app can't act on."""


class MoveFailed(cloud.Rejected):
    """Adding to the target list was refused: nothing moved."""


# ------------------------------------------------------------------ reads

def _read(key, ttl, fn, last_key=None, replaces=None):
    """A cached read, falling back to the last good answer while OurGroceries is
    down: ``(value, stale_since or None)``."""
    try:
        return cloud.read(key, ttl, fn, last_key=last_key, replaces=replaces), None
    except (cloud.NotConfigured, cloud.LoginRefused):
        raise
    except cloud.CloudError:
        prev = cloud.last(last_key or key)
        if prev is None:
            raise
        return prev[1], prev[0]


def overview():
    """``([{id, name, count, version}], stale_since)`` for every list in the account.

    ``count`` is None here: OurGroceries' ``activeCount`` isn't reliable, so
    counts come from the items (:func:`counted`).
    """
    data, stale = _read("overview", OVERVIEW_TTL, lambda c: c.get_my_lists())
    lists = []
    for raw in (data or {}).get("shoppingLists") or ():
        if isinstance(raw, dict) and raw.get("id"):
            lists.append({"id": str(raw["id"]), "name": model.clean(raw.get("name")) or "Untitled",
                          "count": None, "version": str(raw.get("versionId") or "")})
    return lists, stale


def counted(lists_):
    """``lists_`` with ``count`` = active items, read from each list (cached per
    version). A list that can't be read keeps None: unknown, not empty."""
    out = []
    for l in lists_:
        try:
            its, _ = items(l["id"], l["version"])
            n = len(model.active(its))
        except (cloud.NotConfigured, cloud.LoginRefused):
            raise
        except cloud.CloudError:
            n = None
        out.append({**l, "count": n})
    return out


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
    """``(items, stale_since)`` of one list, cached per versionId (older versions dropped)."""
    data, stale = _read(f"list:{list_id}:{version}", LIST_TTL, lambda c: c.get_list_items(list_id),
                        last_key=f"list:{list_id}", replaces=f"list:{list_id}:")
    return model.items(data), stale


def _fresh_items(list_id):
    cloud.forget(f"list:{list_id}:", "overview")
    data = cloud.read(f"list:{list_id}:", 0, lambda c: c.get_list_items(list_id), last_key=f"list:{list_id}",
                      replaces=f"list:{list_id}:")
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
    current = None
    if view["shown"]:
        current = next((l for l in view["shown"] if l["id"] == str(list_id)), None) if list_id else None
        current = current or view["primary"]
        # The open list first: if it can't be read at all, that's the page's error.
        its, stale = items(current["id"], current["version"])
    tabs = counted(view["shown"])
    out = {"lists": [{"id": l["id"], "name": l["name"], "count": l["count"]} for l in tabs],
           "primary": view["primary"]["id"] if view["primary"] else None,
           "primary_missing": view["primary_missing"], "stale": view["stale"], "list": None}
    if current is None:
        return out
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
            tab["count"] = len(act)  # the open list's own items, even when stale
    out["stale"] = out["stale"] or stale
    return out


def suggestions(list_id, q):
    l = shown_list(list_id)
    its, _ = items(l["id"], l["version"])
    return model.suggest(q, its, master(), categories())


# ------------------------------------------------------------------ checked writes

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


def _by_id(its, item_id):
    return next((i for i in its if i["id"] == str(item_id)), None)


def _checked(list_id, fn, done):
    """Run the write ``fn``; when its answer is lost, read the list again and
    accept it only if ``done(items)`` shows it happened. Raises
    :class:`cloud.Rejected` (didn't happen) or :class:`cloud.Unknown`."""
    try:
        return cloud.write(fn, invalidate=_touch(list_id))
    except cloud.Unknown:
        try:
            its = _fresh_items(list_id)
        except cloud.CloudError:
            raise cloud.Unknown("OurGroceries didn't answer, and the list can't be read to check") from None
        if done(its):
            log.info("a write's answer was lost but the list shows it happened")
            return None
        raise


def _set_crossed(list_id, item_id, crossed_off):
    def done(its):
        it = _by_id(its, item_id)
        return it is not None and model.crossed_off(it) == bool(crossed_off)
    _checked(list_id, lambda c: c.toggle_item_crossed_off(list_id, str(item_id), cross_off=bool(crossed_off)), done)


def _delete(list_id, item_id):
    _checked(list_id, lambda c: c.remove_item_from_list(list_id, str(item_id)),
             lambda its: _by_id(its, item_id) is None)


def _guess(value, category):
    return {"id": "", "value": value, "text": model.clean(value),
            "cat": None if category in (None, NO_CATEGORY) else category, "crossed_at": None}


def _insert(list_id, value, category, before):
    """Add ``value`` as a new item: ``(item, created_id)``.

    ``category`` None lets OurGroceries pick one (typed adds); otherwise it's
    kept as given (:data:`NO_CATEGORY` for none).

    ``item["id"]`` is set only when a fresh read shows the new row. ``created_id``
    is set only when OurGroceries' answer named the id and the fresh read shows
    that id as a new row: the only entry an Undo may ever delete or change.
    A same-text row is never taken as proof of which entry is ours.
    """
    k = model.key(value)
    if category is None:
        fn = lambda c: c.add_item_to_list(list_id, value, auto_category=True)  # noqa: E731
    else:
        fn = lambda c: c.add_item_to_list(list_id, value, category=category)  # noqa: E731
    before_ids = {i["id"] for i in before}
    lost = False
    try:
        new_id = _new_id(cloud.write(fn, invalidate=_touch(list_id)))
    except cloud.Unknown:
        lost, new_id = True, None
    try:
        its = _fresh_items(list_id)
    except cloud.CloudError:
        if lost:
            raise cloud.Unknown("OurGroceries didn't answer, and the list can't be read to check") from None
        return _guess(value, category), None
    new_rows = [i for i in model.active(its) if i["id"] not in before_ids]
    hit = _by_id(new_rows, new_id) if new_id else None
    if hit is not None:
        return hit, hit["id"]
    fresh = [i for i in new_rows if model.key(i["value"]) == k]
    if fresh:
        return fresh[0], None  # it's on the list, but which entry is ours isn't certain
    if lost:
        raise cloud.Unknown("OurGroceries didn't answer and the item isn't on the list")
    return _guess(value, category), None


# ------------------------------------------------------------------ writes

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
        _set_crossed(l["id"], off["id"], False)
        return {"result": "put_back", "item": {**off, "crossed_at": None}, "list": l["name"]}
    it, _ = _insert(l["id"], value, category, its)
    return {"result": "added", "item": it, "list": l["name"]}


def cross(list_id, item_id, crossed_off=True):
    l = shown_list(list_id)
    _set_crossed(l["id"], item_id, crossed_off)
    return {"result": "crossed" if crossed_off else "put_back"}


def _item(list_id, item_id):
    it = _by_id(_fresh_items(list_id), item_id)
    if it is None:
        raise NotFound("That item isn't on the list any more.")
    return it


def remove(list_id, item_id):
    """Delete an item; the answer carries what Undo needs to add it back."""
    l = shown_list(list_id)
    it = _item(l["id"], item_id)
    _delete(l["id"], it["id"])
    return {"result": "removed", "item": it}


def _put_back(list_id, value, category, crossed_off):
    """Make ``value`` be on the list again as it was (Undo): active or crossed
    off, in ``category`` (None = no category). Never adds a duplicate and never
    crosses off an item that's on the list."""
    its = _fresh_items(list_id)
    on, off = model.find(its, value)
    if on:
        return on
    if off:
        if not crossed_off:
            _set_crossed(list_id, off["id"], False)
            return {**off, "crossed_at": None}
        return off
    it, _ = _insert(list_id, value, category or NO_CATEGORY, its)
    if crossed_off:
        if not it.get("id"):
            raise cloud.Unknown("Put back, but couldn't find it to cross it off")
        _set_crossed(list_id, it["id"], True)
    return it


def restore(list_id, value, category=None, crossed_off=False):
    """Undo a remove: the text back in its category, crossed off if it was."""
    l = shown_list(list_id)
    it = _put_back(l["id"], _clean_value(value), category, bool(crossed_off))
    return {"result": "restored", "item": it}


def _on_target(list_id, item_id, value):
    """Positive evidence: a fresh read shows row ``item_id`` active on the list,
    still holding ``value``."""
    if not item_id:
        return False
    try:
        row = _by_id(_fresh_items(list_id), item_id)
    except cloud.CloudError:
        return False
    return row is not None and not model.crossed_off(row) and model.key(row["value"]) == model.key(value)


def move(item_id, source_id, target_id):
    """Move = make it active on the target, then delete it from the source;
    OurGroceries has no move.

    On the target: already active -> left as it is (it keeps its own
    category); crossed off -> put back; absent -> added in the source item's
    category. If that's refused nothing changed (:class:`MoveFailed`).

    The source is deleted only after a fresh read of the target shows that
    row, by id, active. Anything less (an unclear answer, a "yes" with nothing
    on the target, a read that fails) is :class:`cloud.Unknown` and the source
    is left alone.

    The delete from the source is checked the same way: result ``"moved"``,
    ``"partial"`` (refused, or not done: the item is on both lists) or
    ``"unsure"`` (the source can't be checked).

    ``undo`` is offered only when this move created the target row and
    OurGroceries named its id; otherwise None (no Undo).
    """
    view = lists()
    src, dst = shown_list(source_id, view), shown_list(target_id, view)
    if src["id"] == dst["id"]:
        raise Invalid("Pick another list.")
    it = _item(src["id"], item_id)
    created = None
    try:
        dst_items = _fresh_items(dst["id"])
        on, off = model.find(dst_items, it["value"])
        if on:
            new = on
        elif off:
            _set_crossed(dst["id"], off["id"], False)
            new = {**off, "crossed_at": None}
        else:
            new, created = _insert(dst["id"], it["value"], it["cat"] or NO_CATEGORY, dst_items)
    except (cloud.Unknown, cloud.NotConfigured, cloud.LoginRefused):
        raise
    except cloud.CloudError as exc:
        # Refused, or reading the target failed before anything was sent.
        raise MoveFailed(str(exc)) from exc
    if not _on_target(dst["id"], new.get("id"), it["value"]):
        log.warning("move: the target doesn't show the item; the source is left alone")
        raise cloud.Unknown("OurGroceries didn't confirm it's on the other list")
    undo = None
    if created:
        undo = {"source": {"list": src["id"], "id": it["id"], "value": it["value"], "cat": it["cat"],
                           "crossed": model.crossed_off(it)},
                "target": {"list": dst["id"], "id": created}}
    out = {"item": it, "new": new, "from": {"id": src["id"], "name": src["name"]},
           "to": {"id": dst["id"], "name": dst["name"]}, "undo": undo}
    try:
        cloud.write(lambda c: c.remove_item_from_list(src["id"], it["id"]), invalidate=_touch(src["id"]))
    except cloud.Unknown:
        try:
            still = _by_id(_fresh_items(src["id"]), it["id"]) is not None
        except cloud.CloudError:
            log.warning("move: added to the target; whether the source delete took is unknown")
            return {**out, "result": "unsure", "undo": None}
        if still:
            log.warning("move: added to the target but the delete from the source didn't take")
            return {**out, "result": "partial", "undo": None}
    except cloud.CloudError:
        log.warning("move: added to the target but the delete from the source failed")
        return {**out, "result": "partial", "undo": None}
    return {**out, "result": "moved"}


def unmove(token):
    """Undo a move from its ``undo`` token. Everything is by id, never by text.

    1. The source item comes back as a new row with its original value,
       category and crossed-off state (unless the original row, by id, is still
       there). OurGroceries must name the new row's id and a read-back must
       show it as it was; otherwise :class:`cloud.Unknown` and the target is
       left alone, so the item is never on neither list.
    2. Then the exact target row the move created is deleted, if it's still
       there with the same text, and a read-back checks it's gone.

    Result ``"undone"``, or ``"partial"`` when the source is back but the
    target row couldn't be deleted.
    """
    try:
        s, t = token["source"], token["target"]
        src_id, dst_id = str(s["list"]), str(t["list"])
        orig_id, made_id = str(s.get("id") or ""), str(t.get("id") or "")
        value = _clean_value(s["value"])
    except (KeyError, TypeError, AttributeError):
        raise Invalid("Nothing to undo.") from None
    if not orig_id or not made_id:
        raise Invalid("Nothing to undo.")
    cat, crossed = s.get("cat") or None, bool(s.get("crossed"))
    view = lists()
    src, dst = shown_list(src_id, view), shown_list(dst_id, view)
    out = {"from": {"id": src["id"], "name": src["name"]}, "to": {"id": dst["id"], "name": dst["name"]}}

    src_items = _fresh_items(src["id"])
    if _by_id(src_items, orig_id) is None:
        _, back_id = _insert(src["id"], value, cat or NO_CATEGORY, src_items)
        if not back_id:
            raise cloud.Unknown("Put back on the list, but OurGroceries didn't say which entry it is")
        if crossed:
            _set_crossed(src["id"], back_id, True)
        try:
            back = _by_id(_fresh_items(src["id"]), back_id)
        except cloud.CloudError:
            back = None
        if (back is None or model.crossed_off(back) != crossed or (back.get("cat") or None) != cat
                or model.key(back["value"]) != model.key(value)):
            raise cloud.Unknown("The list doesn't show it back as it was")

    try:
        mine = _by_id(_fresh_items(dst["id"]), made_id)
        if mine is not None and model.key(mine["value"]) == model.key(value):
            _delete(dst["id"], made_id)
            if _by_id(_fresh_items(dst["id"]), made_id) is not None:
                raise cloud.Rejected("still there")
    except (cloud.NotConfigured, cloud.LoginRefused):
        raise
    except cloud.CloudError:
        log.warning("unmove: the source is back but the target couldn't be put back")
        return {**out, "result": "partial"}
    return {**out, "result": "undone"}


# ------------------------------------------------------------------ settings

LOGIN_REFUSED_NOTE = "OurGroceries didn't accept that email or password."


def check_account():
    """The settings page's account note: ``(level, text)``."""
    if not cloud.configured():
        return "info", "Enter the email and password you use for OurGroceries in the settings above."
    cloud.forget("overview")
    try:
        all_lists, stale = overview()
    except cloud.LoginRefused:
        return "bad", LOGIN_REFUSED_NOTE
    except cloud.CloudError:
        stale = True
        all_lists = []
    if stale is not None:
        return "bad", "Can't reach OurGroceries right now; your details are saved and will be tried again."
    n = len(all_lists)
    return "ok", f"Signed in to OurGroceries. Found {n} list{'' if n == 1 else 's'}."
