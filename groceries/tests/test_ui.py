"""The page in a real browser: changes go to the list on screen, stale answers
are dropped, touch targets are big enough. Invented fixture data only.

Run with GROCERIES_BROWSER_TESTS=1 and Playwright's Chromium installed.
"""
import json
import os
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from groceries import cloud, service

from .tests import Fresh


class Gate:
    """Holds a server answer until the test lets it go."""

    def __init__(self):
        self.event = threading.Event()
        self.waiting = threading.Event()

    def hold(self):
        self.waiting.set()
        self.event.wait(15)

    def release(self):
        self.event.set()


@tag("browser")
@skipUnless(os.environ.get("GROCERIES_BROWSER_TESTS") == "1", "Run in the browser test image.")
class BrowserTests(Fresh, StaticLiveServerTestCase):
    def setUp(self):
        super().setUp()
        p = patch("groceries.views.is_admin", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.page = None
        self.acts = []
        self.errors = []

    def open(self, width=1280, height=800, touch=False, timing=None, timezone=None):
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, has_touch=touch,
                                       timezone_id=timezone)
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        if timing:
            self.page.add_init_script(f"window.GL_TIMING = {json.dumps(timing)};")
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("request", lambda r: self.acts.append(json.loads(r.post_data))
                     if r.method == "POST" and r.url.endswith("/api/act/") else None)
        self.page.goto(self.live_server_url + reverse("groceries_index") + "?theme=day")
        self.page.wait_for_selector('.gl-item[data-id="i1"]')

    def held(self, when):
        """Patch ``service.page`` so answers for which ``when(list_id)`` is true wait on a gate."""
        gate = Gate()
        real = service.page

        def slow(list_id=None, limit=12):
            if when(list_id):
                gate.hold()
            return real(list_id, limit)

        p = patch.object(service, "page", slow)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(gate.release)
        return gate

    def switch_to_l2_slowly(self):
        gate = self.held(lambda list_id: list_id == "L2")
        self.page.click('.gl-tab[data-list="L2"]')
        self.assertTrue(gate.waiting.wait(10))
        return gate

    def test_nothing_changes_while_a_switch_is_loading(self):
        self.open()
        gate = self.switch_to_l2_slowly()
        self.assertTrue(self.page.evaluate("document.getElementById('gl').classList.contains('switching')"))
        self.assertTrue(self.page.is_disabled("#gl-input"))
        self.assertTrue(self.page.is_disabled("#gl-addbtn"))
        # Taps that slip through to the old list's rows (the CSS blocks them) are ignored by the page too.
        self.page.dispatch_event('.gl-item[data-id="i1"] [data-check]', "click")
        self.page.dispatch_event('.gl-item[data-id="i2"] .t', "click")
        self.page.evaluate("document.getElementById('gl-addbtn').click()")
        self.assertTrue(self.page.is_hidden("#gl-pop"))
        gate.release()
        self.page.wait_for_selector('.gl-item[data-id="h1"]')
        self.page.wait_for_function("!document.getElementById('gl').classList.contains('switching')")
        self.assertEqual(self.acts, [])
        self.page.click('.gl-item[data-id="h1"] [data-check]')
        self.page.wait_for_selector("#gl-snack:not([hidden])")
        self.assertEqual(self.acts, [{"op": "cross", "list": "L2", "item": "h1"}])
        self.assertIn("wood screws", self.fake.values("L2", crossed=True))
        self.assertIn("apples", self.fake.values("L1"))
        self.assertEqual(self.errors, [])

    def test_add_goes_to_the_list_on_screen(self):
        self.open()
        self.page.click('.gl-tab[data-list="L2"]')
        self.page.wait_for_selector('.gl-item[data-id="h1"]')
        self.page.fill("#gl-input", "drill bits")
        self.page.press("#gl-input", "Enter")
        self.page.wait_for_selector("#gl-snack:not([hidden])")
        self.assertEqual(self.acts[-1]["list"], "L2")
        self.assertIn("drill bits", self.fake.values("L2"))
        self.assertNotIn("drill bits", self.fake.values("L1"))

    def test_suggestions_for_the_old_list_are_dropped(self):
        self.open()
        gate = Gate()
        real = service.suggestions

        def slow(list_id, q):
            gate.hold()
            return real(list_id, q)

        p = patch.object(service, "suggestions", slow)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(gate.release)
        self.page.fill("#gl-input", "ba")
        self.assertTrue(gate.waiting.wait(10))
        self.page.click('.gl-tab[data-list="L2"]')
        self.page.wait_for_selector('.gl-item[data-id="h1"]')
        gate.release()
        self.page.wait_for_timeout(600)
        self.assertTrue(self.page.is_hidden("#gl-sug"))
        self.assertEqual(self.acts, [])

    def test_an_answer_that_lands_after_a_switch_keeps_its_own_list(self):
        self.open()
        gate = Gate()
        real = service.cross

        def slow(list_id, item_id, crossed_off=True):
            if crossed_off:
                gate.hold()
            return real(list_id, item_id, crossed_off)

        p = patch.object(service, "cross", slow)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(gate.release)
        self.page.click('.gl-item[data-id="i1"] [data-check]')
        self.assertTrue(gate.waiting.wait(10))
        self.page.click('.gl-tab[data-list="L2"]')
        self.page.wait_for_selector('.gl-item[data-id="h1"]')
        gate.release()
        self.page.wait_for_selector("#gl-snack:not([hidden]) button")
        self.page.click("#gl-snack button")  # Undo
        self.page.wait_for_function("document.querySelectorAll('#gl-snack:not([hidden])').length === 0")
        self.page.wait_for_timeout(500)
        self.assertEqual(self.acts, [{"op": "cross", "list": "L1", "item": "i1"},
                                     {"op": "uncross", "list": "L1", "item": "i1"}])
        self.assertIn("apples", self.fake.values("L1"))
        # The screen shows Hardware Store throughout.
        self.assertTrue(self.page.is_visible('.gl-tab.on[data-list="L2"]'))

    def test_a_menu_left_open_is_closed_to_recheck_the_sign_in(self):
        self.open(timing={"refresh": 200, "auth": 700})
        self.page.click('.gl-item[data-id="i2"] .t')
        self.page.wait_for_selector("#gl-pop:not([hidden])")
        self.page.wait_for_selector("#gl-pop", state="hidden", timeout=5000)
        self.page.focus("#gl-input")
        self.page.wait_for_function("document.activeElement !== document.getElementById('gl-input')", timeout=5000)

    def test_stale_list_shows_the_time_it_was_read(self):
        real = service.page
        since = 1767252300  # 2026-01-01 07:25 UTC

        def stale(list_id=None, limit=12):
            return {**real(list_id, limit), "stale": since}

        self.open(timezone="UTC")
        p = patch.object(service, "page", stale)
        p.start()
        self.addCleanup(p.stop)
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.wait_for_selector("#gl-stale:not([hidden])")
        text = self.page.inner_text("#gl-notes")
        self.assertIn("as of 7:25 AM", text)
        self.assertTrue(self.page.is_disabled("#gl-input"))

    def test_a_pending_suggestion_never_covers_the_add_result(self):
        self.open()
        gate = Gate()
        real = service.suggestions

        def slow(list_id, q):
            gate.hold()
            return real(list_id, q)

        p = patch.object(service, "suggestions", slow)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(gate.release)
        self.fake.fail = {"add": "reject"}
        self.page.fill("#gl-input", "paper plates")
        self.assertTrue(gate.waiting.wait(10))
        self.page.press("#gl-input", "Enter")
        self.page.wait_for_selector(".gl-note.red")
        gate.release()
        self.page.wait_for_timeout(600)
        self.assertTrue(self.page.is_hidden("#gl-sug"))
        self.assertEqual(self.page.input_value("#gl-input"), "paper plates")

    def test_a_failed_action_far_down_a_phone_is_scrolled_into_view(self):
        self.open(390, 360, touch=True)
        self.fake.fail = {"cross": "reject"}
        self.page.evaluate("document.querySelector('.gl-item[data-id=\"i5\"]').scrollIntoView({block: 'end'})")
        self.page.wait_for_function("window.scrollY > 150")
        self.page.click('.gl-item[data-id="i5"] [data-check]')
        self.page.wait_for_selector(".gl-note.red")
        self.page.wait_for_function(
            "(() => { const r = document.querySelector('.gl-note.red').getBoundingClientRect();"
            " return r.top >= 0 && r.bottom <= innerHeight; })()", timeout=5000)

    def _sizes(self, selector):
        return self.page.evaluate(
            "s => Array.from(document.querySelectorAll(s)).filter(e => e.offsetParent)"
            ".map(e => { const r = e.getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; })",
            selector)

    def _check_hits(self, least):
        targets = ["[data-check]", ".gl-x [data-check]", ".gl-tab", "#gl-addbtn"]
        for sel in targets:
            sizes = self._sizes(sel)
            self.assertTrue(sizes, sel)
            for w, h in sizes:
                self.assertGreaterEqual(min(w, h), least, f"{sel} is {w}x{h}")
        self.page.fill("#gl-input", "ba")
        self.page.wait_for_selector("#gl-sug .r")
        for w, h in self._sizes("#gl-sug .r"):
            self.assertGreaterEqual(h, least, "suggestion row")
        self.page.press("#gl-input", "Escape")
        self.page.click('.gl-item[data-id="i2"] .t')
        self.page.wait_for_selector("#gl-pop:not([hidden])")
        for w, h in self._sizes("#gl-pop .mi"):
            self.assertGreaterEqual(h, least, "menu item")
        self.page.keyboard.press("Escape")
        self.page.click('.gl-item[data-id="i1"] [data-check]')
        self.page.wait_for_selector("#gl-snack:not([hidden]) button")
        for w, h in self._sizes("#gl-snack button"):
            self.assertGreaterEqual(h, least, "Undo")

    def test_touch_targets_phone(self):
        for width in (390, 360):
            self.open(width=width, height=844, touch=True)
            self._check_hits(48)
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)

    def test_touch_targets_wall(self):
        self.open(width=1920, height=1080, touch=True)
        self._check_hits(64)
