import json
import logging

from bdh_sdk import is_admin
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import cloud, service

log = logging.getLogger(__name__)

SIGNED_OUT = "Sign in to see the shopping list."
NOT_SET_UP = "The shopping list isn't set up yet. An admin can add the OurGroceries account in Settings."
LOGIN_REFUSED = "OurGroceries didn't accept the saved email or password. Check them in Settings."
CANT_REACH = "Can't reach OurGroceries right now."
REJECTED = "OurGroceries didn't take that change. Nothing was changed."
UNKNOWN = "OurGroceries didn't answer, so it isn't clear whether that happened. Check the list before trying again."


def _error(code, msg, status):
    return JsonResponse({"error": code, "message": msg}, status=status)


def _api(fn):
    """Admin only; the service's errors as JSON."""
    def wrapper(request, *args, **kwargs):
        if not is_admin(request):
            return _error("signed_out", SIGNED_OUT, 403)
        try:
            return fn(request, *args, **kwargs)
        except cloud.NotConfigured:
            return _error("not_set_up", NOT_SET_UP, 409)
        except cloud.LoginRefused:
            return _error("login_refused", LOGIN_REFUSED, 409)
        except service.NotFound as exc:
            return _error("not_found", str(exc), 404)
        except service.Invalid as exc:
            return _error("invalid", str(exc), 400)
        except service.MoveFailed:
            return _error("move_failed", CANT_REACH, 502)
        except cloud.Unknown:
            return _error("unknown", UNKNOWN, 504)
        except cloud.Throttled:
            return _error("cant_reach", "OurGroceries is busy. Try again in a minute.", 503)
        except cloud.Rejected as exc:
            log.warning("OurGroceries refused a change: %s", exc)
            return _error("rejected", REJECTED, 502)
        except cloud.CloudError as exc:
            log.warning("OurGroceries error: %s", exc)
            return _error("cant_reach", CANT_REACH, 502)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        raise service.Invalid("Send a JSON object.")
    return data


@never_cache
@require_GET
def index(request):
    # Admin only. Anyone else gets the sign-in panel (200, no names or counts).
    admin = is_admin(request)
    return render(request, "groceries/index.html", {"admin": admin, "configured": admin and cloud.configured()})


@never_cache
@require_GET
@_api
def state(request):
    return JsonResponse(service.page(request.GET.get("list") or None, request.GET.get("limit") or 12))


@never_cache
@require_GET
@_api
def suggest(request):
    q = (request.GET.get("q") or "")[:100]
    return JsonResponse({"rows": service.suggestions(request.GET.get("list") or "", q)})


@never_cache
@require_POST
@_api
def act(request):
    """One change: ``{op, list, ...}``. Undo is the opposite op, sent by the page."""
    data = _body(request)
    op, list_id = data.get("op"), str(data.get("list") or "")
    if op == "add":
        return JsonResponse(service.add(list_id, data.get("value"), data.get("cat") or None))
    if op in ("cross", "uncross"):
        return JsonResponse(service.cross(list_id, str(data.get("item") or ""), op == "cross"))
    if op == "remove":
        return JsonResponse(service.remove(list_id, str(data.get("item") or "")))
    if op == "restore":
        return JsonResponse(service.restore(list_id, data.get("value"), data.get("cat") or None,
                                            bool(data.get("crossed"))))
    if op == "move":
        return JsonResponse(service.move(str(data.get("item") or ""), list_id, str(data.get("to") or "")))
    if op == "unmove":
        undo = data.get("undo")
        if not isinstance(undo, dict):
            raise service.Invalid("Nothing to undo.")
        return JsonResponse(service.unmove(undo))
    raise service.Invalid("Unknown change.")


# ------------------------------------------------------------------ settings

def _settings_state():
    out = {"configured": cloud.configured(), "lists": [], "shown": [], "primary": None, "primary_missing": ""}
    level, note = service.check_account()
    out["note"] = {"level": level, "text": note,
                   "code": "login_refused" if note == service.LOGIN_REFUSED_NOTE else ""}
    if level != "ok":
        return out
    try:
        view = service.lists()
    except cloud.CloudError:
        return out
    choice = view["choice"]
    known = {l["id"] for l in view["all"]}
    out["lists"] = [{"id": l["id"], "name": l["name"], "count": l["count"]} for l in service.counted(view["all"])]
    out["shown"] = [i for i in choice["shown"] if i in known]
    out["primary"] = choice["primary"] if choice["primary"] in known else None
    out["primary_missing"] = view["primary_missing"]
    out["stand_in"] = view["primary"]["name"] if view["primary_missing"] and view["primary"] else ""
    return out


@never_cache
@require_GET
def settings_page(request):
    if not is_admin(request):
        raise Http404
    return render(request, "groceries/settings.html", {"active": "groceries", "state": _settings_state()})


@never_cache
@require_POST
@_api
def settings_save(request):
    data = _body(request)
    all_lists, stale = service.overview()
    if stale is not None:
        raise cloud.CloudError("stale")
    shown = data.get("shown")
    if not isinstance(shown, list):
        raise service.Invalid("Send the shown lists.")
    saved = service.save_choice(shown, data.get("primary") or None, all_lists)
    return JsonResponse({"shown": saved["shown"], "primary": saved["primary"]})
