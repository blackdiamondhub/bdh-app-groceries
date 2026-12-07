"""Pure list logic: no Django, no network.

OurGroceries quirks handled here:

- ``crossedOff`` is always false in ``getList``; an item is crossed off when it
  has ``crossedOffAt`` (epoch ms).
- Categories have no sort field: the user's aisle order is the order of the
  category list's items.
- Crossed-off items come back unsorted.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

UNCATEGORIZED = "Uncategorized"
SUGGEST_ROWS = 4
CROSSED_MAX = 100

_BAD = re.compile("[\ufffd\x00-\x08\x0b-\x1f\x7f]")
_SPACES = re.compile(r"\s+")
_URL = re.compile(r"^https?://\S+$", re.I)
_SLUG_SPLIT = re.compile(r"[-_+]+")


def clean(text) -> str:
    """Display text: replacement characters and control characters dropped, spaces collapsed."""
    return _SPACES.sub(" ", _BAD.sub("", str(text or ""))).strip()


def key(text) -> str:
    """The comparison key for an item's text."""
    return clean(text).casefold()


def link(value):
    """``(url, host, slug)`` when the item is a bare web address, else None.

    The slug is the first readable path segment with dashes as spaces, so
    ``https://www.shop.com/p/blue-mixing-bowl/123`` shows "shop.com · blue mixing bowl".
    """
    text = clean(value)
    if not _URL.match(text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    slug = ""
    for seg in parts.path.split("/"):
        seg = unquote(seg)
        if len(seg) > 2 and not seg.isdigit() and re.search(r"[a-zA-Z]{2}", seg):
            words = clean(_SLUG_SPLIT.sub(" ", seg.rsplit(".", 1)[0] if seg.endswith((".html", ".htm")) else seg))
            if len(words) > len(slug):  # the longest readable segment is usually the product name
                slug = words
    return text, host, slug


def item(raw: dict) -> dict:
    """One list item in the app's own shape."""
    value = str(raw.get("value") or raw.get("name") or "")
    at = raw.get("crossedOffAt")
    try:
        at = int(at) if at not in (None, "", False) else None
    except (TypeError, ValueError):
        at = None
    out = {"id": str(raw.get("id") or ""), "value": value, "text": clean(value),
           "cat": raw.get("categoryId") or None, "crossed_at": at}
    found = link(value)
    if found:
        out["url"], out["host"], out["slug"] = found
    return out


def label(it: dict) -> str:
    """Short text for the tile and voice: a web address reads as "shop.com blue mixing bowl"."""
    if it.get("url"):
        return f"{it['host']} {it['slug']}".strip()
    return it["text"]


def crossed_off(it: dict) -> bool:
    return it.get("crossed_at") is not None


def items(payload) -> list[dict]:
    """The items of a ``getList`` answer."""
    try:
        raw = payload["list"]["items"]
    except (KeyError, TypeError):
        return []
    return [item(r) for r in raw or () if isinstance(r, dict) and r.get("id")]


def categories(payload) -> list[dict]:
    """``[{id, name}]`` from the category list, in the user's order."""
    out = []
    for r in items(payload):
        name = r["text"]
        if r["id"] and name:
            out.append({"id": r["id"], "name": name})
    return out


def active(all_items) -> list[dict]:
    return [i for i in all_items if not crossed_off(i)]


def crossed(all_items) -> list[dict]:
    """Crossed-off items, newest first."""
    return sorted((i for i in all_items if crossed_off(i)), key=lambda i: -i["crossed_at"])


def sections(all_items, cats) -> list[dict]:
    """Active items grouped by category in the user's order, only non-empty
    sections, with "Uncategorized" last. When no item has a known category the
    list is one section without a name (no headers)."""
    act = active(all_items)
    names = {c["id"]: c["name"] for c in cats}
    if not act:
        return []
    if all(i["cat"] not in names for i in act):
        return [{"id": None, "name": None, "items": act}]
    out = []
    for c in cats:
        group = [i for i in act if i["cat"] == c["id"]]
        if group:
            out.append({"id": c["id"], "name": c["name"], "items": group})
    rest = [i for i in act if i["cat"] not in names]
    if rest:
        out.append({"id": None, "name": UNCATEGORIZED, "items": rest})
    return out


def aisle_order(all_items, cats) -> list[dict]:
    """Active items in the page's order (for the tile and voice)."""
    return [i for s in sections(all_items, cats) for i in s["items"]]


def _matcher(q):
    q = key(q)
    if not q:
        return None
    pat = re.compile(r"(?:^|[^\w])" + re.escape(q))
    return lambda text: bool(pat.search(key(text)))


def suggest(q, list_items, master_items, cats, limit=SUGGEST_ROWS) -> list[dict]:
    """Autocomplete rows for ``q`` (word-prefix match, from one character):

    1. this list's crossed-off items, newest first (``kind="crossed"``: picking puts it back);
    2. items already on the list (``kind="on"``: picking only points at it);
    3. the master list, most-added first (``kind="master"``: adds it with its category).

    At most ``limit`` rows, one per text. The "+ Add" row is the caller's.
    """
    match = _matcher(q)
    if match is None:
        return []
    names = {c["id"]: c["name"] for c in cats}
    seen = set()
    out = []

    def push(it, kind):
        k = key(it["value"])
        if not k or k in seen:
            return
        seen.add(k)
        out.append({"kind": kind, "id": it["id"], "text": it["text"], "value": it["value"],
                    "cat": it.get("cat"), "cat_name": names.get(it.get("cat"), "")})

    on = [i for i in active(list_items) if match(i["value"])]
    on_keys = {key(i["value"]) for i in on}
    for it in crossed(list_items):
        # An item both on the list and crossed off (a duplicate) is "on the list".
        if match(it["value"]) and key(it["value"]) not in on_keys:
            push(it, "crossed")
    for it in on:
        push(it, "on")
    ranked = sorted((m for m in master_items if match(m.get("value") or m.get("name") or "")),
                    key=lambda m: (-int(m.get("addedCount") or 0), -int(m.get("lastAddedAt") or 0)))
    for m in ranked:
        if len(out) >= limit:
            break
        push(item(m), "master")
    return out[:limit]


def find(all_items, text):
    """``(active match, newest crossed-off match)`` for ``text`` (exact, ignoring case)."""
    k = key(text)
    on = next((i for i in active(all_items) if key(i["value"]) == k), None)
    off = next((i for i in crossed(all_items) if key(i["value"]) == k), None)
    return on, off


class Ambiguous(LookupError):
    """More than one thing matches; ``names`` are the candidates' texts."""

    def __init__(self, names):
        super().__init__(", ".join(names))
        self.names = list(names)


def unique(candidates, tests, name_of):
    """The candidate the first matching test picks, or None.

    Tests run from strictest to loosest. The first test with any hits decides:
    one hit (or several with the same text) is the answer; hits with different
    texts raise :class:`Ambiguous` rather than guessing.
    """
    for test in tests:
        hits = [c for c in candidates if test(name_of(c))]
        if hits:
            texts = list(dict.fromkeys(key(name_of(h)) for h in hits))
            if len(texts) == 1:
                return hits[0]
            raise Ambiguous(list(dict.fromkeys(clean(name_of(h)) for h in hits)))
    return None


def fuzzy(items_, text):
    """The active item that matches spoken ``text``, or None; :class:`Ambiguous`
    when the best kind of match fits more than one item."""
    k = key(text)
    if not k:
        return None
    return unique(active(items_),
                  (lambda v: key(v) == k,
                   lambda v: key(v).rstrip("s") == k.rstrip("s"),
                   lambda v: re.search(r"(?:^|\W)" + re.escape(k), key(v)) is not None,
                   lambda v: k in key(v)),
                  lambda i: i["value"])


def pick_default_primary(lists, crossed_counts=None):
    """The list a new setup opens first: one named "Shopping List" or
    "Groceries", else the one with the most crossed-off history."""
    for want in ("shopping list", "groceries"):
        hit = next((l for l in lists if key(l["name"]) == want), None)
        if hit:
            return hit["id"]
    if not lists:
        return None
    counts = crossed_counts or {}
    return max(lists, key=lambda l: (counts.get(l["id"], 0), l.get("count") or 0))["id"]


def join_words(words) -> str:
    words = list(words)
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def split_spoken(text) -> list[str]:
    """``"milk, eggs, bread"`` -> ``["milk", "eggs", "bread"]``.

    Only commas, semicolons and new lines separate items, so "mac and cheese"
    stays one item (the tool tells the model to use commas)."""
    parts = re.split(r"[,;\n]", str(text or ""))
    out, seen = [], set()
    for p in parts:
        p = clean(p)
        if p and key(p) not in seen:
            seen.add(key(p))
            out.append(p)
    return out
