"""The app as the SDK runtime serves it (signed identity, CSRF, caching), and
the real ``ourgroceries`` library against a local fake OurGroceries reached
only through an HTTP proxy (real hubs have no DNS).

Every name, address and secret here is invented.
"""
import asyncio
import json
import logging
import os
import re
import socket
import threading
from unittest.mock import patch

from bdh_sdk.identity import signed_headers
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from groceries import cloud, service

from .tests import Fresh

PASSWORD = "PW-MARKER-7f3a"
COOKIE = "COOKIE-MARKER-91c2"
TOKEN = "test-app-token"

RUNTIME_MIDDLEWARE = [
    "bdh_sdk.identity.IdentityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]

GUEST = {"u": "visitor", "staff": False, "mode": "guest"}
ADMIN = {"u": "boss", "staff": True, "mode": "admin"}


def _meta(headers):
    return {"HTTP_" + k.upper().replace("-", "_"): v for k, v in headers.items()}


@override_settings(MIDDLEWARE=RUNTIME_MIDDLEWARE,
                   SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
                   CSRF_COOKIE_NAME="bdh_groceries_csrf", CSRF_COOKIE_HTTPONLY=True)
class RuntimeIdentityTests(Fresh, TestCase):
    """Who may see and change what, with the runtime's own identity middleware."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"BDH_APP_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.broker.secrets[("groceries", "password")] = PASSWORD
        self.c = Client(enforce_csrf_checks=True)

    def get(self, name, who, query=""):
        path = reverse(name) + query
        return self.c.get(path, **_meta(signed_headers(TOKEN, "GET", path, who)))

    def post(self, name, who, data, csrf=None):
        path = reverse(name)
        extra = _meta(signed_headers(TOKEN, "POST", path, who))
        if csrf:
            extra["HTTP_X_CSRFTOKEN"] = csrf
        return self.c.post(path, json.dumps(data), content_type="application/json", **extra)

    def csrf(self):
        page = self.get("groceries_index", ADMIN).content.decode()
        return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page)[1]

    def test_unsigned_requests_are_refused(self):
        self.assertEqual(self.c.get(reverse("groceries_state")).status_code, 403)
        self.assertEqual(self.fake.reads, 0)

    def test_signed_out_and_guests_see_nothing(self):
        for who in (None, GUEST, {"u": "kid", "staff": False, "mode": "admin"}):
            r = self.get("groceries_index", who)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "Sign in to see the shopping list")
            self.assertNotContains(r, "Groceries</")
            self.assertEqual(self.get("groceries_state", who).status_code, 403)
            self.assertEqual(self.get("groceries_suggest", who, "?q=ba&list=L1").status_code, 403)
            self.assertEqual(self.get("groceries_settings", who).status_code, 404)
        self.assertEqual(self.fake.reads, 0)
        self.assertEqual(self.logins, [])

    def test_guest_writes_are_refused_even_with_a_token(self):
        token = self.csrf()
        r = self.post("groceries_act", GUEST, {"op": "add", "list": "L1", "value": "kiwi"}, csrf=token)
        self.assertEqual(r.status_code, 403)
        r = self.post("groceries_settings_save", GUEST, {"shown": ["L2"], "primary": "L2"}, csrf=token)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.fake.writes, [])

    def test_admin_reads_and_writes_with_csrf(self):
        r = self.get("groceries_state", ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["list"]["name"], "Groceries")
        self.assertIn("no-store", r["Cache-Control"])
        r = self.post("groceries_act", ADMIN, {"op": "add", "list": "L1", "value": "kiwi"})
        self.assertEqual(r.status_code, 403)  # no CSRF token
        self.assertEqual(self.fake.writes, [])
        token = self.csrf()
        r = self.post("groceries_act", ADMIN, {"op": "add", "list": "L1", "value": "kiwi"}, csrf=token)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("no-store", r["Cache-Control"])
        r = self.post("groceries_settings_save", ADMIN, {"shown": ["L2"], "primary": "L2"}, csrf=token)
        self.assertEqual(r.json(), {"shown": ["L2"], "primary": "L2"})
        self.assertEqual(service.lists()["primary"]["name"], "Hardware Store")

    def test_private_pages_are_never_cached(self):
        for name in ("groceries_index", "groceries_state", "groceries_settings"):
            r = self.get(name, ADMIN)
            self.assertIn("no-store", r["Cache-Control"], name)
        self.assertIn("no-store", self.get("groceries_index", GUEST)["Cache-Control"])

    def test_secrets_never_reach_pages_or_errors(self):
        async def leaky(email, password):
            raise RuntimeError(f"login with {password} got cookie {COOKIE}")

        with patch.object(cloud, "client_factory", leaky):
            bodies = [self.get("groceries_state", ADMIN).content, self.get("groceries_settings", ADMIN).content,
                      self.get("groceries_index", ADMIN).content]
            token = self.csrf()
            bodies.append(self.post("groceries_act", ADMIN, {"op": "add", "list": "L1", "value": "x"},
                                    csrf=token).content)
        for body in bodies:
            self.assertNotIn(PASSWORD.encode(), body)
            self.assertNotIn(COOKIE.encode(), body)


# ------------------------------------------------------------------ the real library, through a proxy

class FakeOurGroceries:
    """A tiny OurGroceries (sign-in, the lists page, the JSON API) that's also
    the HTTP proxy, so ``og.invalid`` is only reachable through it."""

    def __init__(self):
        self.sign_ins = 0
        self.posts = []
        self.script = []  # per API call: a status, or a dict to answer with
        self.expire_next = False
        self.via_proxy = []
        self.items = [{"id": "a1", "value": "apples", "categoryId": "c1"}]

    async def handle(self, request):
        from aiohttp import web

        self.via_proxy.append(request.url.host)
        if request.path == "/sign-in" and request.method == "POST":
            form = await request.post()
            self.sign_ins += 1
            resp = web.Response(text="ok")
            if form.get("password") == PASSWORD:
                resp.set_cookie("ourgroceries-auth", f"{COOKIE}-{self.sign_ins}")
            return resp
        if request.path == "/your-lists/" and request.method == "GET":
            return web.Response(text=(
                'g_teamId = "team1";\n'
                'g_staticMetalist = [{"id": "cats", "listType": "CATEGORY"}];\n'
                'g_masterListUrl = "/your-lists/list/master1"\n'), content_type="text/html")
        if request.path == "/your-lists/" and request.method == "POST":
            body = await request.json()
            self.posts.append(body["command"])
            if request.cookies.get("ourgroceries-auth") != f"{COOKIE}-{self.sign_ins}":
                return web.Response(status=401)
            if self.expire_next:
                self.expire_next = False
                self.sign_ins += 1000  # the session the client holds is now stale
                return web.Response(status=401)
            step = self.script.pop(0) if self.script else None
            if isinstance(step, int):
                headers = {"Retry-After": "42"} if step == 429 else {}
                return web.Response(status=step, headers=headers)
            if isinstance(step, dict):
                return web.json_response(step)
            if body["command"] == "getOverview":
                return web.json_response({"shoppingLists": [{"id": "L1", "name": "Groceries", "versionId": "v1"}]})
            if body["command"] == "getList":
                return web.json_response({"list": {"id": body["listId"], "items": self.items}})
            return web.json_response({"command": body["command"], "itemId": "new1"})
        return web.Response(status=404)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LibraryTransportTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from aiohttp import web

        cls.og = FakeOurGroceries()
        cls.port = _free_port()
        cls.loop = asyncio.new_event_loop()
        started = threading.Event()

        async def serve():
            app = web.Application()
            app.router.add_route("*", "/{tail:.*}", cls.og.handle)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", cls.port).start()
            cls.runner = runner
            started.set()

        def run():
            asyncio.set_event_loop(cls.loop)
            cls.loop.run_until_complete(serve())
            cls.loop.run_forever()

        threading.Thread(target=run, daemon=True).start()
        assert started.wait(10)

    @classmethod
    def tearDownClass(cls):
        asyncio.run_coroutine_threadsafe(cls.runner.cleanup(), cls.loop).result(10)
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        super().tearDownClass()

    def setUp(self):
        import ourgroceries as og

        self.og.__init__()
        proxy = f"http://127.0.0.1:{self.port}"
        for p in (patch.dict(os.environ, {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "NO_PROXY": ""}),
                  patch.object(og, "BASE_URL", "http://og.invalid"),
                  patch.object(og, "SIGN_IN", "http://og.invalid/sign-in"),
                  patch.object(og, "YOUR_LISTS", "http://og.invalid/your-lists/"),
                  patch.object(cloud, "client_factory", None),
                  patch.object(cloud, "credentials", return_value=("family@example.com", PASSWORD))):
            p.start()
            self.addCleanup(p.stop)
        for k in ("http_proxy", "https_proxy", "no_proxy"):
            if k in os.environ:
                p = patch.dict(os.environ)
                p.start()
                self.addCleanup(p.stop)
                del os.environ[k]
        cloud.reset()
        self.addCleanup(cloud.reset)

    def overview(self):
        return cloud.read("overview", 0, lambda c: c.get_my_lists())

    def add(self):
        return cloud.write(lambda c: c.add_item_to_list("L1", "kiwi"))

    def test_signs_in_and_reads_through_the_proxy_only(self):
        self.assertEqual(self.overview()["shoppingLists"][0]["name"], "Groceries")
        self.assertEqual(self.og.sign_ins, 1)
        self.assertEqual(set(self.og.via_proxy), {"og.invalid"})

    def test_an_expired_session_signs_in_again(self):
        self.overview()
        self.og.expire_next = True
        self.assertEqual(self.overview()["shoppingLists"][0]["id"], "L1")
        self.assertEqual(self.og.posts, ["getOverview", "getOverview", "getOverview"])

    def test_a_wrong_password_is_login_refused(self):
        with patch.object(cloud, "credentials", return_value=("family@example.com", "nope")):
            with self.assertRaises(cloud.LoginRefused):
                self.overview()
            with self.assertRaises(cloud.LoginRefused):
                self.add()
        self.assertEqual(self.og.posts, [])

    def test_429_is_throttled_and_backs_off(self):
        self.overview()
        self.og.script = [429]
        with self.assertRaises(cloud.Throttled):
            self.overview()
        self.assertGreater(cloud._bridge.cooling(), 30)
        sent = len(self.og.posts)
        with self.assertRaises(cloud.Throttled):
            self.add()
        self.assertEqual(len(self.og.posts), sent)

    def test_write_answers(self):
        self.overview()
        self.assertEqual(self.add()["itemId"], "new1")
        for step, exc in ((400, cloud.Rejected), (403, cloud.Rejected), ({"error": "nope"}, cloud.Rejected),
                          (500, cloud.Unknown), (502, cloud.Unknown)):
            self.og.script = [step]
            with self.assertRaises(exc, msg=step):
                self.add()

    def test_a_5xx_read_is_an_error_not_unknown(self):
        self.overview()
        self.og.script = [503]
        with self.assertRaises(cloud.CloudError) as caught:
            self.overview()
        self.assertNotIsInstance(caught.exception, cloud.Unknown)

    def test_the_session_cookie_and_password_never_reach_the_logs(self):
        lib = logging.getLogger("ourgroceries")
        old = lib.level
        lib.setLevel(logging.DEBUG)  # even if someone turns the library's debug logging on
        self.addCleanup(lib.setLevel, old)
        records = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        h = Keep(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(h)
        old_root = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old_root)
        self.addCleanup(root.removeHandler, h)
        self.overview()
        self.og.expire_next = True
        self.overview()
        self.og.script = [500]
        with self.assertRaises(cloud.Unknown):
            self.add()
        text = "\n".join(records)
        self.assertNotIn(COOKIE, text)
        self.assertNotIn(PASSWORD, text)
