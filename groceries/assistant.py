"""Voice tools: add to, cross off and read out the hub's shopping lists.

Admin-only: the tools are declared for admin sessions alone and the tile is
admin-only, so the hub never offers them to a guest or signed-out session
(the assistant doesn't learn the app exists). ``run_tool`` refuses anything
but an admin session too, without calling OurGroceries.

There is no voice remove or move: both are easy to mishear and easy to do on
screen.
"""
from __future__ import annotations

import re

from bdh_sdk import ADMIN, ADMIN_ONLY
from bdh_sdk.tools import Tool, ToolError

from . import cloud, model, service

NOT_ADMIN = "The shopping list needs someone signed in on this screen."
NOT_SET_UP = "The shopping list isn't set up yet."
NO_LISTS = "No shopping lists are chosen for this hub yet."
READ_MAX = 8

LIST_PARAM = {"type": "string", "maxLength": 80,
              "description": "The list's name if the user named one; leave out for the shopping list."}
PRIMARY_WORDS = {"", "list", "the list", "shopping", "shopping list", "the shopping list", "groceries",
                 "grocery", "grocery list", "the grocery list", "groceries list", "my list", "my shopping list"}
PRIMARY_NORMS = {_n for _n in (re.sub(r"[^\w]", "", re.sub(r"\s+list$", "", re.sub(r"^(the|my|our)\s+", "", w)))
                               for w in PRIMARY_WORDS) if _n}


def tools(mode=None):
    return [
        Tool("add_items", "Add to the shopping list",
             "Add items to a shopping list. Items crossed off before are put back. "
             "Separate several items with commas.",
             params={"properties": {"items": {"type": "string", "minLength": 1, "maxLength": 500,
                                              "description": "Comma-separated, e.g. \"milk, eggs, mac and cheese\""},
                                    "list": LIST_PARAM},
                     "required": ["items"]},
             modes=ADMIN_ONLY),
        Tool("cross_off", "Cross off the shopping list",
             "Cross one item off a shopping list (the user bought it or doesn't need it).",
             params={"properties": {"item": {"type": "string", "minLength": 1, "maxLength": 200},
                                    "list": LIST_PARAM},
                     "required": ["item"]},
             modes=ADMIN_ONLY),
        Tool("whats_on_list", "What's on the shopping list",
             "Read what's on a shopping list, in aisle order.",
             params={"properties": {"list": LIST_PARAM}},
             modes=ADMIN_ONLY, readonly=True),
    ]


def _cap(text):
    return text[:1].upper() + text[1:]


def _norm(name):
    t = model.key(name)
    t = re.sub(r"^(the|my|our)\s+", "", t)
    t = re.sub(r"\s+list$", "", t)
    return re.sub(r"[^\w]", "", t)


def _or(names):
    names = [model.clean(n) for n in names][:4]
    return ", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else "".join(names)


def _which(view, spoken):
    """The shown list ``spoken`` names.

    The primary's reserved names ("the list", "groceries", "shopping list",
    ...) always mean the primary, even when another list is literally called
    "Groceries". Then a list's own name; then a partial name, which must fit
    one list only.
    """
    if not view["shown"]:
        raise ToolError(NO_LISTS)
    said = model.key(spoken or "")
    want = _norm(said)
    if said in PRIMARY_WORDS or want in PRIMARY_NORMS or not want:
        return view["primary"]
    try:
        hit = model.unique(view["shown"], (lambda n: model.key(n) == said or (want and _norm(n) == want),),
                           lambda l: l["name"])
        if hit is not None:
            return hit
        hit = model.unique(view["shown"], (lambda n: bool(_norm(n)) and (want in _norm(n) or _norm(n) in want),),
                           lambda l: l["name"])
    except model.Ambiguous as many:
        raise ToolError(f"Which list: {_or(many.names)}?") from None
    if hit is not None:
        return hit
    names = _or([l["name"] for l in view["shown"][:3]])
    raise ToolError(f"I can't find a list called {model.clean(spoken)} on this hub. You can use {names}.")


def _add(view, args):
    target = _which(view, args.get("list"))
    wanted = model.split_spoken(args.get("items"))
    if not wanted:
        raise ToolError("Which items should I add?")
    added, back, already = [], [], []
    for i, text in enumerate(wanted):
        try:
            done = service.add(target["id"], text)
        except service.Invalid as exc:
            raise ToolError(str(exc)) from None
        except cloud.Unknown:
            lead = f"Added {model.join_words(added)} to {target['name']}. " if added else ""
            raise ToolError(f"{lead}OurGroceries didn't answer, so I can't tell whether {text} was added. "
                            f"Check {target['name']} before adding it again.") from None
        except (cloud.NotConfigured, cloud.LoginRefused):
            raise
        except cloud.CloudError:
            rest = model.join_words(wanted[i:])
            lead = f"Added {model.join_words(added)} to {target['name']}, but " if added else ""
            raise ToolError(f"{lead}I can't reach OurGroceries right now, so {rest} "
                            f"{'wasn' if len(wanted) - i == 1 else 'weren'}'t added. Try again in a few minutes.")
        {"added": added, "put_back": back, "already": already}[done["result"]].append(done["item"]["text"])
    lines = []
    if added:
        lines.append(f"Added {model.join_words(added)} to {target['name']}.")
    if back:
        were = "was" if len(back) == 1 else "were"
        lines.append(f"{_cap(model.join_words(back))} {were} crossed off; I've put "
                     f"{'it' if len(back) == 1 else 'them'} back on {target['name']}.")
    if already:
        lines.append(f"{_cap(model.join_words(already))} {'is' if len(already) == 1 else 'are'} "
                     f"already on {target['name']}.")
    return " ".join(lines)


def _cross(view, args):
    target = _which(view, args.get("list"))
    its, _ = service.items(target["id"], target["version"])
    try:
        hit = model.fuzzy(its, args.get("item"))
    except model.Ambiguous as many:
        raise ToolError(f"Which one: {_or(many.names)}?") from None
    if hit is None:
        raise ToolError(f"I don't see {model.clean(args.get('item'))} on {target['name']}.")
    try:
        service.cross(target["id"], hit["id"], True)
    except cloud.Unknown:
        raise ToolError(f"OurGroceries didn't answer, so I can't tell whether {hit['text']} was crossed off.") from None
    return f"Crossed off {hit['text']}."


def _read(view, args):
    target = _which(view, args.get("list"))
    its, _ = service.items(target["id"], target["version"])
    active = model.aisle_order(its, service.categories())
    if not active:
        return f"Nothing's on {target['name']}."
    names = [model.label(i) for i in active[:READ_MAX]]
    more = len(active) - len(names)
    if more:
        listed = ", ".join(names) + f" and {more} more"
    else:
        listed = model.join_words(names)
    return f"{target['name']} has {len(active)} item{'' if len(active) == 1 else 's'}: {listed}."


RUN = {"add_items": _add, "cross_off": _cross, "whats_on_list": _read}


def run_tool(tool_id, args, mode=None):
    if mode != ADMIN:
        raise ToolError(NOT_ADMIN)
    fn = RUN.get(tool_id)
    if fn is None:
        raise ToolError("That isn't something the shopping list can do.")
    try:
        return fn(service.lists(), args or {})
    except cloud.NotConfigured:
        raise ToolError(NOT_SET_UP) from None
    except cloud.LoginRefused:
        raise ToolError("OurGroceries didn't accept the saved sign-in. An admin can fix it in Settings.") from None
    except cloud.CloudError:
        raise ToolError("I can't reach OurGroceries right now. Try again in a few minutes.") from None
