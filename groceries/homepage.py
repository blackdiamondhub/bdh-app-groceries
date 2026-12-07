"""The home tile: what's on the primary list, in aisle order (admin-only tile)."""
from __future__ import annotations

import datetime as dt

from bdh_sdk import INFO, WARN, Status

from . import cloud, model, service

MAX_TEXT = 160


def _time(epoch):
    from django.utils import timezone

    t = timezone.localtime(dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc))
    return t.strftime("%I:%M %p").lstrip("0")


def summary(active):
    """"3 items: milk, eggs, bread" (cut with an ellipsis to fit the tile)."""
    n = len(active)
    if not n:
        return "Nothing on the list"
    head = f"{n} item{'' if n == 1 else 's'}: "
    names = [model.label(i) for i in active]
    text = head + ", ".join(names)
    if len(text) <= MAX_TEXT:
        return text
    out = head
    for i, name in enumerate(names):
        piece = name if i == 0 else ", " + name
        if len(out) + len(piece) + 3 > MAX_TEXT:
            if i == 0:
                return out + name[:MAX_TEXT - len(out) - 1].rstrip() + "…"
            break
        out += piece
    return out + ", …"


def status(mode=None):
    if not cloud.configured():
        return Status("Not set up · Settings → Shopping List", level=INFO)
    try:
        view = service.lists()
        primary = view["primary"]
        if primary is None:
            return Status("No lists chosen · Settings → Shopping List", level=INFO)
        its, stale = service.items(primary["id"], primary["version"])
        stale = stale or view["stale"]
        active = model.aisle_order(its, service.categories())
    except cloud.LoginRefused:
        return Status("OurGroceries sign-in failed · Settings → Shopping List", level=WARN, refresh=300)
    except cloud.CloudError:
        return Status("Can't reach OurGroceries", level=WARN, refresh=120, fresh=False)
    if stale:
        n = len(active)
        return Status(f"Can't reach OurGroceries · {n} item{'' if n == 1 else 's'} as of {_time(stale)}",
                      level=WARN, refresh=120, fresh=False)
    return Status(summary(active), level=INFO, refresh=120)
