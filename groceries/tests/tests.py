"""Shopping List tests, run inside the hub (app-ci) against an in-memory OurGroceries.

Every name here is invented fixture data.
"""
import asyncio
import json
import threading
import time
import types
from unittest.mock import patch

from bdh_sdk import ADMIN, ADMIN_ONLY, GUEST, INFO, WARN
from bdh_sdk.testing import FakeBroker, assert_plugin_importable
from bdh_sdk.tools import ToolError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from ourgroceries.exceptions import InvalidLoginException

from groceries import assistant, cloud, homepage, model, service
from groceries.plugin import spec

LONG_URL = ("https://www.example-shop.com/products/stainless-steel-mixing-bowl-set-of-three/"
            "item/1234567890?ref=abcdefghijklmnopqrstuvwxyz0123456789&utm_source=list&utm_medium=app")


def raw(iid, value, cat=None, crossed=None):
    out = {"id": iid, "value": value, "crossedOff": False}
    if cat:
        out["categoryId"] = cat
    if crossed is not None:
        out["crossedOffAt"] = crossed
    return out


class FakeOG:
    """An in-memory OurGroceries account with three lists."""

    def __init__(self):
        self.lists = {
            "L1": {"name": "Groceries", "items": [
                raw("i1", "apples", "c1"), raw("i2", "oat milk", "c2"), raw("i3", "sourdough", "c3"),
                raw("i4", "Jalape\ufffdo peppers", "c1"), raw("i5", LONG_URL),
                raw("x1", "yogurt", "c2", 1000), raw("x2", "bananas", "c1", 3000), raw("x3", "basil", "c1", 2000)]},
            "L2": {"name": "Hardware Store", "items": [raw("h1", "wood screws"), raw("h2", "sandpaper")]},
            "L3": {"name": "Camping Trip", "items": []},
        }
        self.version = 1
        self.cats = [{"id": "c1", "value": "Produce"}, {"id": "c2", "value": "Dairy"},
                     {"id": "c3", "value": "Bakery"}, {"id": "c4", "value": "Pantry"}]
        self.master = [
            {"id": "m1", "value": "bagels", "categoryId": "c3", "addedCount": 3, "lastAddedAt": 10},
            {"id": "m2", "value": "baking soda", "categoryId": "c4", "addedCount": 9, "lastAddedAt": 5},
            {"id": "m3", "value": "bananas", "categoryId": "c1", "addedCount": 40, "lastAddedAt": 50},
            {"id": "m4", "value": "barley", "categoryId": "c4", "addedCount": 1, "lastAddedAt": 1},
            {"id": "m5", "value": "bay leaves", "categoryId": "c4", "addedCount": 2, "lastAddedAt": 2},
            {"id": "m6", "value": "black beans", "categoryId": "c4", "addedCount": 6, "lastAddedAt": 6},
        ]
        self.writes = []
        self.reads = 0
        # op ("add", "remove", "cross", "uncross", "read") -> how it fails, once per entry:
        # "reject" (refused, nothing changed), "lost" (done, then the answer is lost),
        # "timeout" (not done, no answer), "error" (a JSON answer naming an error).
        self.fail = {}
        self.next_id = 100
        self.read_delay = 0
        self.id_in_answer = True

    async def _failing(self, op, change):
        mode = self.fail.get(op)
        if isinstance(mode, list):
            mode = mode.pop(0) if mode else None
        else:
            self.fail.pop(op, None)
        if mode == "reject":
            raise cloud.HttpStatus(400)
        if mode == "timeout":
            raise asyncio.TimeoutError()
        if mode == "error":
            return {"error": "Refused"}
        if mode == "negative":
            return {"success": False}  # a "no" that names no error; nothing changed
        if mode == "empty":
            return {}
        if mode == "phantom":
            return {"command": "insertItem", "itemId": "ghost"}  # says yes, nothing changed
        answer = change()
        if mode == "lost":
            raise asyncio.TimeoutError()
        return answer

    def _bump(self):
        self.version += 1

    def _list(self, list_id):
        return self.lists[list_id]["items"]

    async def get_my_lists(self):
        self.reads += 1
        if self.read_delay:
            await asyncio.sleep(self.read_delay)
        return {"shoppingLists": [
            {"id": k, "name": v["name"], "versionId": f"v{self.version}",
             # Like the real service, activeCount can't be trusted (it counts crossed-off items here).
             "activeCount": len(v["items"]) + 7} for k, v in self.lists.items()]}

    async def get_list_items(self, list_id):
        self.reads += 1
        if self.fail.get("read"):
            self.fail.pop("read")
            raise cloud.HttpStatus(503)
        return {"list": {"id": list_id, "items": [dict(i) for i in self._list(list_id)]}}

    async def get_category_items(self):
        return {"list": {"items": [dict(c) for c in self.cats]}}

    async def get_master_list(self):
        return {"list": {"items": [dict(m) for m in self.master]}}

    async def add_item_to_list(self, list_id, value, category="uncategorized", auto_category=False, note=None):
        self.writes.append(("add", list_id, value, None if auto_category else category))

        def change():
            self.next_id += 1
            cat = category if not auto_category else next(
                (m.get("categoryId") for m in self.master if m["value"] == value), None)
            # Like OurGroceries: "uncategorized" (the library's default) files it under no category.
            self._list(list_id).append(raw(f"n{self.next_id}", value, None if cat == "uncategorized" else cat))
            self._bump()
            return {"command": "insertItem", **({"itemId": f"n{self.next_id}"} if self.id_in_answer else {})}
        return await self._failing("add", change)

    async def remove_item_from_list(self, list_id, item_id):
        self.writes.append(("remove", list_id, item_id))

        def change():
            self.lists[list_id]["items"] = [i for i in self._list(list_id) if i["id"] != item_id]
            self._bump()
            return {"command": "deleteItem"}
        return await self._failing("remove", change)

    async def toggle_item_crossed_off(self, list_id, item_id, cross_off=False):
        op = "cross" if cross_off else "uncross"
        self.writes.append((op, list_id, item_id))

        def change():
            for i in self._list(list_id):
                if i["id"] == item_id:
                    if cross_off:
                        i["crossedOffAt"] = 9000
                    else:
                        i.pop("crossedOffAt", None)
            self._bump()
            return {"command": "setItemCrossedOff"}
        return await self._failing(op, change)

    def values(self, list_id, crossed=False):
        return [i["value"] for i in self._list(list_id) if ("crossedOffAt" in i) == crossed]

    def find(self, list_id, value):
        return [i for i in self._list(list_id) if i["value"] == value]


def rewire_host():
    """Put back the host's SDK backends after a FakeBroker install.

    ``rpc.uninstall`` resets the SDK to its in-process defaults, which in the
    hub's test process drops the hub's own settings store and vault, so later
    hub-side tests (the guest tool catalog) would read nothing. The hub wires
    them in ``hub_settings``' ``ready()``, which is idempotent; in the app
    runtime there is nothing to put back.
    """
    from django.apps import apps

    if apps.is_installed("hub_settings"):
        apps.get_app_config("hub_settings").ready()


class Fresh:
    def setUp(self):
        self.addCleanup(rewire_host)  # runs last, after broker.stop
        self.broker = FakeBroker(install=True, app_id="groceries").start()
        self.addCleanup(self.broker.stop)
        self.broker.settings[("groceries", "email")] = "family@example.com"
        self.broker.secrets[("groceries", "password")] = "pw"
        self.fake = FakeOG()
        self.logins = []
        self.refuse = False

        self.login_delay = 0

        async def factory(email, password):
            self.logins.append(email)
            if self.login_delay:
                await asyncio.sleep(self.login_delay)
            if self.refuse:
                raise InvalidLoginException("bad")
            return self.fake

        patch.object(cloud, "client_factory", factory).start()
        self.addCleanup(patch.stopall)
        cloud.reset()
        self.addCleanup(cloud.reset)

    def admin(self):
        p = patch("groceries.views.is_admin", return_value=True)
        p.start()
        return p


# ------------------------------------------------------------------ pure logic

class ModelTests(SimpleTestCase):
    CATS = [{"id": "c1", "name": "Produce"}, {"id": "c2", "name": "Dairy"}, {"id": "c3", "name": "Bakery"}]

    def test_crossed_off_means_crossed_off_at_not_the_flag(self):
        its = model.items({"list": {"items": [raw("a", "tea"), raw("b", "jam", crossed=5),
                                               {**raw("c", "rice"), "crossedOff": True}]}})
        self.assertEqual([i["value"] for i in model.active(its)], ["tea", "rice"])
        self.assertEqual([i["value"] for i in model.crossed(its)], ["jam"])

    def test_crossed_newest_first(self):
        its = model.items({"list": {"items": [raw("a", "a", crossed=1), raw("b", "b", crossed=3),
                                               raw("c", "c", crossed=2)]}})
        self.assertEqual([i["id"] for i in model.crossed(its)], ["b", "c", "a"])

    def test_sections_follow_category_order_with_uncategorized_last(self):
        its = model.items({"list": {"items": [raw("1", "cheese", "c2"), raw("2", "mystery"),
                                               raw("3", "kale", "c1"), raw("4", "gone cat", "zz"),
                                               raw("5", "old", "c3", crossed=1)]}})
        secs = model.sections(its, self.CATS)
        self.assertEqual([s["name"] for s in secs], ["Produce", "Dairy", model.UNCATEGORIZED])
        self.assertEqual([i["value"] for i in secs[-1]["items"]], ["mystery", "gone cat"])
        self.assertEqual(model.UNCATEGORIZED, "Uncategorized")

    def test_no_known_categories_means_one_headerless_section(self):
        its = model.items({"list": {"items": [raw("1", "a"), raw("2", "b", "zz")]}})
        self.assertEqual(model.sections(its, self.CATS), [{"id": None, "name": None, "items": its}])
        self.assertEqual(model.sections([], self.CATS), [])

    def test_replacement_characters_and_controls_are_dropped(self):
        it = model.item(raw("1", "Jalape\ufffdo\x07  peppers "))
        self.assertEqual(it["text"], "Jalapeo peppers")
        self.assertEqual(it["value"], "Jalape\ufffdo\x07  peppers ")  # sent back untouched

    def test_long_url_shows_host_and_slug(self):
        it = model.item(raw("1", LONG_URL))
        self.assertEqual(it["url"], LONG_URL)
        self.assertEqual(it["host"], "example-shop.com")
        self.assertEqual(it["slug"], "stainless steel mixing bowl set of three")
        self.assertEqual(model.label(it), "example-shop.com stainless steel mixing bowl set of three")
        self.assertIsNone(model.link("milk"))
        self.assertIsNone(model.link("see https://x.com later"))

    def test_slug_skips_ids(self):
        self.assertEqual(model.link("https://shop.example/123/blue-mixing-bowl.html")[2], "blue mixing bowl")

    def test_suggest_ranks_crossed_then_on_list_then_master(self):
        its = model.items({"list": {"items": [raw("1", "bagels", "c3"), raw("2", "basil", "c1", crossed=2),
                                               raw("3", "bananas", "c1", crossed=5)]}})
        master = [{"id": "m", "value": "baking soda", "addedCount": 9}, {"id": "n", "value": "bananas", "addedCount": 40},
                  {"id": "o", "value": "bagels", "addedCount": 1}, {"id": "p", "value": "barley", "addedCount": 1}]
        rows = model.suggest("ba", its, master, self.CATS)
        self.assertEqual([(r["kind"], r["text"]) for r in rows],
                         [("crossed", "bananas"), ("crossed", "basil"), ("on", "bagels"), ("master", "baking soda")])

    def test_suggest_has_no_duplicates_and_matches_word_starts(self):
        its = model.items({"list": {"items": [raw("1", "Oat milk"), raw("2", "oat milk", crossed=1)]}})
        rows = model.suggest("mil", its, [{"id": "m", "value": "OAT MILK"}, {"id": "n", "value": "almond"}], [])
        self.assertEqual([(r["kind"], r["text"]) for r in rows], [("on", "Oat milk")])
        self.assertEqual(model.suggest("lk", its, [], []), [])
        self.assertEqual(model.suggest("  ", its, [], []), [])

    def test_find_and_fuzzy(self):
        its = model.items({"list": {"items": [raw("1", "Eggs"), raw("2", "milk", crossed=1)]}})
        on, off = model.find(its, "eggs")
        self.assertEqual((on["id"], off), ("1", None))
        self.assertEqual(model.find(its, "MILK")[1]["id"], "2")
        self.assertEqual(model.fuzzy(its, "egg")["id"], "1")
        self.assertIsNone(model.fuzzy(its, "milk"))  # crossed off already

    def test_fuzzy_prefers_exact_and_refuses_to_guess(self):
        its = model.items({"list": {"items": [raw("1", "milk"), raw("2", "oat milk"), raw("3", "milk chocolate"),
                                               raw("4", "cheddar"), raw("5", "cheddar crackers")]}})
        self.assertEqual(model.fuzzy(its, "Milk")["id"], "1")  # exact beats the partial matches
        self.assertEqual(model.fuzzy(its, "cheddar")["id"], "4")
        self.assertIsNone(model.fuzzy(its, "butter"))
        with self.assertRaises(model.Ambiguous) as caught:
            model.fuzzy(its, "ched")
        self.assertEqual(caught.exception.names, ["cheddar", "cheddar crackers"])

    def test_default_primary(self):
        lists = [{"id": "a", "name": "Hardware", "count": 9}, {"id": "b", "name": "groceries", "count": 1}]
        self.assertEqual(model.pick_default_primary(lists), "b")
        lists = [{"id": "a", "name": "Hardware", "count": 9}, {"id": "c", "name": "Food", "count": 1}]
        self.assertEqual(model.pick_default_primary(lists, {"c": 50, "a": 2}), "c")
        self.assertIsNone(model.pick_default_primary([]))

    def test_split_spoken(self):
        self.assertEqual(model.split_spoken("milk, mac and cheese; Milk\neggs"), ["milk", "mac and cheese", "eggs"])


class ProxyTests(SimpleTestCase):
    def test_library_sessions_trust_the_proxy_environment(self):
        made = []

        class Real:
            def ClientSession(self, *a, **kw):  # noqa: N802
                made.append(kw)
            ClientTimeout = object

        module = types.SimpleNamespace(aiohttp=Real())
        cloud.use_proxy_env(module)
        cloud.use_proxy_env(module)  # idempotent
        module.aiohttp.ClientSession()
        module.aiohttp.ClientSession(trust_env=False)
        self.assertEqual(made, [{"trust_env": True, "raise_for_status": cloud._check_status},
                                {"trust_env": False, "raise_for_status": cloud._check_status}])
        self.assertIs(module.aiohttp.ClientTimeout, object)

    def test_the_real_library_uses_aiohttp_from_its_module(self):
        import ourgroceries as og

        real = og.aiohttp
        self.addCleanup(setattr, og, "aiohttp", real)
        cloud.use_proxy_env(og)
        self.assertIsInstance(og.aiohttp, cloud._ProxyAiohttp)
        self.assertIs(og.aiohttp.ClientTimeout, real.ClientTimeout)


# ------------------------------------------------------------------ service

class ServiceTests(Fresh, TestCase):
    def test_first_sign_in_defaults_to_the_groceries_list_only(self):
        view = service.lists()
        self.assertEqual(view["primary"]["name"], "Groceries")
        self.assertEqual([l["name"] for l in view["shown"]], ["Groceries"])

    def test_tabs_are_primary_first_then_by_name(self):
        service.save_choice(["L1", "L2", "L3"], "L2", service.overview()[0])
        self.assertEqual([l["name"] for l in service.lists()["shown"]], ["Hardware Store", "Camping Trip", "Groceries"])

    def test_primary_always_shown(self):
        saved = service.save_choice(["L1"], "L3", service.overview()[0])
        self.assertEqual(saved["shown"], ["L3", "L1"])
        with self.assertRaises(service.Invalid):
            service.save_choice(["L1"], None, service.overview()[0])

    def test_deleted_primary_falls_back_to_first_shown(self):
        service.save_choice(["L1", "L2", "L3"], "L1", service.overview()[0])
        del self.fake.lists["L1"]
        cloud.forget()
        view = service.lists()
        self.assertEqual(view["primary"]["name"], "Camping Trip")
        self.assertEqual(view["primary_missing"], "Groceries")

    def test_page_groups_and_caps_crossed_off(self):
        page = service.page(None, limit=2)
        lst = page["list"]
        self.assertEqual([s["name"] for s in lst["sections"]], ["Produce", "Dairy", "Bakery", "Uncategorized"])
        self.assertEqual([i["value"] for i in lst["crossed"]], ["bananas", "basil"])
        self.assertEqual(lst["crossed_total"], 3)
        self.assertEqual(page["lists"][0]["count"], 5)
        self.assertEqual(lst["count"], 5)
        self.assertIn("Jalapeo peppers", [i["text"] for s in lst["sections"] for i in s["items"]])

    def test_counts_come_from_the_items_not_active_count(self):
        service.save_choice(["L1", "L2", "L3"], "L1", service.overview()[0])
        page = service.page("L1")  # the fake's activeCount is deliberately wrong
        self.assertEqual({l["name"]: l["count"] for l in page["lists"]},
                         {"Groceries": 5, "Hardware Store": 2, "Camping Trip": 0})

    def test_a_list_that_cant_be_read_has_no_count_rather_than_zero(self):
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        service.overview()
        real = self.fake.get_list_items

        async def flaky(list_id):
            if list_id == "L2":
                raise cloud.HttpStatus(503)
            return await real(list_id)

        self.fake.get_list_items = flaky
        page = service.page("L1")
        self.assertEqual({l["name"]: l["count"] for l in page["lists"]}, {"Groceries": 5, "Hardware Store": None})

    def test_add_puts_back_crossed_and_ignores_duplicates(self):
        self.assertEqual(service.add("L1", "Bananas")["result"], "put_back")
        self.assertIn("bananas", self.fake.values("L1"))
        self.assertEqual(service.add("L1", "APPLES")["result"], "already")
        done = service.add("L1", "bagels")
        self.assertEqual(done["result"], "added")
        self.assertEqual(done["item"]["id"], "n101")
        self.assertEqual(self.fake.writes[-1], ("add", "L1", "bagels", None))  # OurGroceries picks the category
        self.assertEqual(self.fake.values("L1").count("bagels"), 1)

    def test_add_with_a_category_from_autocomplete(self):
        service.add("L1", "bay leaves", "c4")
        self.assertEqual(self.fake.writes[-1], ("add", "L1", "bay leaves", "c4"))

    def test_add_rejects_lists_not_shown(self):
        with self.assertRaises(service.NotFound):
            service.add("L2", "nails")  # only Groceries is shown by default
        self.assertEqual(self.fake.writes, [])

    def test_move_adds_to_target_then_removes(self):
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        done = service.move("i1", "L1", "L2")
        self.assertEqual(done["result"], "moved")
        self.assertNotIn("apples", self.fake.values("L1"))
        self.assertIn("apples", self.fake.values("L2"))
        self.assertEqual(self.fake.writes, [("add", "L2", "apples", "c1"), ("remove", "L1", "i1")])
        self.assertEqual(done["undo"], {"source": {"list": "L1", "id": "i1", "value": "apples", "cat": "c1",
                                                   "crossed": False},
                                        "target": {"list": "L2", "id": "n101"}})

    def test_move_keeps_an_uncategorized_item_uncategorized(self):
        service.save_choice(["L1", "L2"], "L2", service.overview()[0])
        service.move("h1", "L2", "L1")
        self.assertEqual(self.fake.writes[0], ("add", "L1", "wood screws", service.NO_CATEGORY))
        self.assertNotIn("categoryId", self.fake.find("L1", "wood screws")[0])

    def _two(self):
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])

    def test_move_with_a_refused_add_changes_nothing(self):
        self._two()
        for mode in ("reject", "error"):
            self.fake.fail["add"] = mode
            with self.assertRaises(service.MoveFailed):
                service.move("i1", "L1", "L2")
        self.assertIn("apples", self.fake.values("L1"))
        self.assertNotIn("apples", self.fake.values("L2"))
        self.assertEqual([w[0] for w in self.fake.writes], ["add", "add"])

    def test_move_never_deletes_the_source_without_seeing_the_target_row(self):
        # A "no" with no error, an empty answer, a "yes" naming an id that never
        # appears, no answer at all: the source is left alone every time.
        self._two()
        for mode in ("negative", "empty", "phantom", "timeout"):
            self.fake.writes.clear()
            self.fake.fail["add"] = mode
            with self.assertRaises(cloud.Unknown, msg=mode):
                service.move("i1", "L1", "L2")
            self.assertIn("apples", self.fake.values("L1"), mode)
            self.assertNotIn("apples", self.fake.values("L2"), mode)
            self.assertEqual([w[0] for w in self.fake.writes], ["add"], mode)

    def test_move_whose_target_id_holds_another_value_leaves_the_source(self):
        # OurGroceries names a new id that's active on the target but holds something else.
        self._two()
        real_add = self.fake.add_item_to_list

        async def wrong_row(list_id, value, **kw):
            self.fake.writes.append(("add", list_id, value, kw.get("category")))
            self.fake._list(list_id).append(raw("ghost", "paint thinner"))
            return {"command": "insertItem", "itemId": "ghost"}

        self.fake.add_item_to_list = wrong_row
        self.addCleanup(setattr, self.fake, "add_item_to_list", real_add)
        with self.assertRaises(cloud.Unknown):
            service.move("i1", "L1", "L2")
        self.assertIn("apples", self.fake.values("L1"))
        self.assertNotIn("remove", [w[0] for w in self.fake.writes])

    def test_move_whose_target_cant_be_read_back_leaves_the_source(self):
        self._two()
        real = self.fake.get_list_items

        async def blind_after_add(list_id):
            if list_id == "L2" and any(w[0] == "add" for w in self.fake.writes):
                raise cloud.HttpStatus(503)
            return await real(list_id)

        self.fake.get_list_items = blind_after_add
        with self.assertRaises(cloud.Unknown):
            service.move("i1", "L1", "L2")
        self.assertIn("apples", self.fake.values("L1"))
        self.assertNotIn("remove", [w[0] for w in self.fake.writes])

    def test_move_whose_uncross_doesnt_show_leaves_the_source(self):
        self._two()
        self.fake.lists["L2"]["items"].append(raw("h9", "apples", "c1", 500))
        self.fake.fail["uncross"] = "negative"
        with self.assertRaises(cloud.Unknown):
            service.move("i1", "L1", "L2")
        self.assertIn("apples", self.fake.values("L1"))
        self.assertIn("apples", self.fake.values("L2", crossed=True))

    def test_move_add_done_but_answer_lost_moves_without_undo(self):
        self._two()
        self.fake.fail["add"] = "lost"
        done = service.move("i1", "L1", "L2")
        self.assertEqual(done["result"], "moved")
        self.assertIsNone(done["undo"])  # the row is there, but nothing says it's ours

    def test_move_with_no_id_in_the_answer_moves_without_undo(self):
        self._two()
        self.fake.id_in_answer = False
        done = service.move("i1", "L1", "L2")
        self.assertEqual(done["result"], "moved")
        self.assertIsNone(done["undo"])

    def test_move_with_a_refused_delete_is_partial(self):
        self._two()
        for mode in ("reject", "error", "timeout", "negative"):
            self.fake.lists["L2"]["items"] = []
            self.fake.fail["remove"] = mode
            done = service.move("i1", "L1", "L2")
            self.assertEqual(done["result"], "partial", mode)
            self.assertIsNone(done["undo"], mode)
            self.assertEqual(done["from"]["name"], "Groceries")
            self.assertIn("apples", self.fake.values("L1"))
            self.assertIn("apples", self.fake.values("L2"))

    def test_move_delete_done_but_answer_lost_is_moved(self):
        self._two()
        self.fake.fail["remove"] = "lost"
        self.assertEqual(service.move("i1", "L1", "L2")["result"], "moved")
        self.assertNotIn("apples", self.fake.values("L1"))

    def test_move_delete_unanswered_and_unreadable_is_unsure(self):
        self._two()
        self.fake.fail["remove"] = "timeout"
        real = self.fake.get_list_items

        async def after_delete(list_id):
            if ("remove", "L1", "i1") in self.fake.writes:
                raise cloud.HttpStatus(503)
            return await real(list_id)

        self.fake.get_list_items = after_delete
        self.assertEqual(service.move("i1", "L1", "L2")["result"], "unsure")

    def test_move_to_a_list_where_it_is_already_active_has_no_undo(self):
        self._two()
        self.fake.lists["L2"]["items"].append(raw("h9", "Apples", "c9"))
        done = service.move("i1", "L1", "L2")
        self.assertEqual(done["result"], "moved")
        self.assertEqual([w[0] for w in self.fake.writes], ["remove"])
        self.assertEqual(self.fake.find("L2", "Apples")[0]["categoryId"], "c9")  # keeps its own
        self.assertIsNone(done["undo"])

    def test_move_to_a_list_where_it_is_crossed_off_puts_it_back_with_no_undo(self):
        self._two()
        self.fake.lists["L2"]["items"].append(raw("h9", "apples", "c1", 500))
        done = service.move("i1", "L1", "L2")
        self.assertEqual([w[:3] for w in self.fake.writes], [("uncross", "L2", "h9"), ("remove", "L1", "i1")])
        self.assertEqual(self.fake.values("L2").count("apples"), 1)
        self.assertIsNone(done["undo"])

    def test_undo_restores_the_source_row_as_it_was_and_deletes_only_the_created_row(self):
        self._two()
        done = service.move("x2", "L1", "L2")  # bananas, crossed off, Produce
        created = done["undo"]["target"]["id"]
        self.fake.writes.clear()
        back = service.unmove(done["undo"])
        self.assertEqual(back["result"], "undone")
        self.assertNotIn("bananas", self.fake.values("L2") + self.fake.values("L2", crossed=True))
        restored = self.fake.find("L1", "bananas")
        self.assertEqual(len(restored), 1)
        self.assertIn("crossedOffAt", restored[0])  # crossed off, as it was
        self.assertEqual(restored[0]["categoryId"], "c1")
        self.assertEqual([w for w in self.fake.writes if w[0] == "remove"], [("remove", "L2", created)])

    def test_undo_never_takes_a_same_text_sibling_on_the_source_for_the_moved_row(self):
        self._two()
        done = service.move("x2", "L1", "L2")  # crossed-off bananas in Produce
        self.fake.lists["L1"]["items"].append(raw("s1", "bananas", "c4"))  # someone adds an active one
        self.assertEqual(service.unmove(done["undo"])["result"], "undone")
        rows = self.fake.find("L1", "bananas")
        self.assertEqual(len(rows), 2)
        mine = [r for r in rows if r["id"] != "s1"][0]
        self.assertIn("crossedOffAt", mine)
        self.assertEqual(mine["categoryId"], "c1")
        sib = [r for r in rows if r["id"] == "s1"][0]
        self.assertNotIn("crossedOffAt", sib)  # the sibling is untouched
        self.assertEqual(sib["categoryId"], "c4")

    def test_undo_never_deletes_an_independent_same_text_row_on_the_target(self):
        self._two()
        done = service.move("i1", "L1", "L2")
        created = done["undo"]["target"]["id"]
        self.fake.lists["L2"]["items"] = [i for i in self.fake._list("L2") if i["id"] != created]
        self.fake.lists["L2"]["items"].append(raw("h77", "apples"))  # re-added by someone: not ours
        self.assertEqual(service.unmove(done["undo"])["result"], "undone")
        self.assertEqual(self.fake.find("L2", "apples")[0]["id"], "h77")
        self.assertNotIn(("remove", "L2", "h77"), self.fake.writes)

    def test_undo_whose_source_row_cant_be_identified_leaves_the_target(self):
        self._two()
        done = service.move("i1", "L1", "L2")
        for setup in ("no-id", "negative", "timeout"):
            self.fake.lists["L1"]["items"] = [i for i in self.fake._list("L1") if i["value"] != "apples"]
            self.fake.writes.clear()
            self.fake.id_in_answer = setup != "no-id"
            if setup != "no-id":
                self.fake.fail["add"] = setup
            with self.assertRaises(cloud.Unknown, msg=setup):
                service.unmove(done["undo"])
            self.assertIn("apples", self.fake.values("L2"), setup)  # the target is left alone
            self.assertNotIn("remove", [w[0] for w in self.fake.writes], setup)

    def test_undo_whose_source_put_back_is_refused_says_so(self):
        self._two()
        done = service.move("i1", "L1", "L2")
        self.fake.fail["add"] = "reject"
        with self.assertRaises(cloud.Rejected):
            service.unmove(done["undo"])
        self.assertIn("apples", self.fake.values("L2"))  # the target is left alone too

    def test_undo_with_a_refused_or_lost_target_delete(self):
        self._two()
        for mode, result in (("reject", "partial"), ("timeout", "partial"), ("negative", "partial"),
                             ("lost", "undone")):
            self.fake.lists["L2"]["items"] = []
            self.fake.lists["L1"]["items"] = [i for i in self.fake._list("L1") if i["value"] != "apples"]
            self.fake.lists["L1"]["items"].append(raw("i1", "apples", "c1"))
            done = service.move("i1", "L1", "L2")
            self.fake.fail["remove"] = mode
            back = service.unmove(done["undo"])
            self.assertEqual(back["result"], result, mode)
            self.assertEqual(self.fake.values("L1").count("apples"), 1, mode)

    def test_undo_after_a_source_delete_that_never_happened_adds_nothing(self):
        self._two()
        done = service.move("i1", "L1", "L2")
        token = done["undo"]
        self.fake.lists["L1"]["items"].append(raw("i1", "apples", "c1"))  # the original row is still there
        self.fake.writes.clear()
        self.assertEqual(service.unmove(token)["result"], "undone")
        self.assertEqual(self.fake.values("L1").count("apples"), 1)
        self.assertNotIn("add", [w[0] for w in self.fake.writes])

    def test_undo_rejects_a_bad_token(self):
        for bad in (None, {}, {"source": {}, "target": {}},
                    {"source": {"list": "L1", "value": "x"}, "target": {"list": "L2", "id": "n1"}},
                    {"source": {"list": "L1", "id": "i1", "value": "x"}, "target": {"list": "L2"}}):
            with self.assertRaises(service.Invalid):
                service.unmove(bad)

    def test_remove_and_restore(self):
        gone = service.remove("L1", "x1")["item"]
        self.assertNotIn("yogurt", self.fake.values("L1", crossed=True))
        service.restore("L1", gone["value"], gone["cat"], gone["crossed_at"] is not None)
        self.assertIn("yogurt", self.fake.values("L1", crossed=True))

    def test_a_failed_read_is_an_error_not_a_retry(self):
        service.lists()
        self.fake.fail["read"] = True
        with self.assertRaises(cloud.CloudError):
            service.items("L1", "v-new")
        self.assertEqual(len(self.logins), 1)

    def test_writes_are_never_retried(self):
        service.lists()
        for mode, exc in (("reject", cloud.Rejected), ("error", cloud.Rejected), ("timeout", cloud.Unknown)):
            self.fake.writes.clear()
            self.fake.fail["add"] = mode
            with self.assertRaises(exc, msg=mode):
                service.add("L1", "kiwi")
            self.assertEqual([w for w in self.fake.writes if w[0] == "add"], [("add", "L1", "kiwi", None)])

    def test_add_done_but_answer_lost_counts_as_added(self):
        self.fake.fail["add"] = "lost"
        self.assertEqual(service.add("L1", "kiwi")["result"], "added")
        self.assertEqual(self.fake.values("L1").count("kiwi"), 1)

    def test_cross_and_remove_check_their_answers(self):
        self.fake.fail["cross"] = "lost"
        service.cross("L1", "i1")
        self.assertIn("apples", self.fake.values("L1", crossed=True))
        self.fake.fail["uncross"] = "timeout"
        with self.assertRaises(cloud.Unknown):
            service.cross("L1", "i1", False)
        self.fake.fail["remove"] = "error"
        with self.assertRaises(cloud.Rejected):
            service.remove("L1", "i2")
        self.assertIn("oat milk", self.fake.values("L1"))

    def test_unreadable_answer_is_unknown_not_success(self):

        async def garbled(list_id, item_id):
            return "<html>oops</html>"  # nothing changed, and the answer isn't JSON

        self.fake.remove_item_from_list = garbled
        with self.assertRaises(cloud.Unknown):
            service.remove("L1", "i2")

    def test_restore_never_duplicates_and_keeps_uncategorized(self):
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        gone = service.remove("L2", "h1")["item"]
        service.restore("L2", gone["value"], gone["cat"], False)
        service.restore("L2", gone["value"], gone["cat"], False)
        self.assertEqual(self.fake.values("L2").count("wood screws"), 1)
        self.assertNotIn("categoryId", self.fake.find("L2", "wood screws")[0])

    def test_concurrent_cold_reads_sign_in_once(self):
        self.login_delay = 0.2
        out, errors = [], []

        def go():
            try:
                out.append(service.overview()[0])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=go) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(out), 5)
        self.assertEqual(len(self.logins), 1)
        self.assertEqual(self.fake.reads, 1)  # one shared request too

    def test_an_old_accounts_read_is_not_kept_for_the_new_account(self):
        self.fake.read_delay = 0.3
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("v", cloud.read("overview", 60, lambda c: c.get_my_lists())))
        t.start()
        time.sleep(0.1)
        with patch.object(cloud, "credentials", return_value=("other@example.com", "pw2")):
            cloud._generation()
            t.join(5)
            self.assertIn("v", box)
            self.assertEqual(cloud.cache_size(), 0)
            self.assertIsNone(cloud.last("overview"))

    def test_a_new_list_version_replaces_the_old_one(self):
        service.items("L1", "v1")
        service.items("L1", "v2")
        service.items("L2", "v1")
        self.assertEqual(sorted(k for k in cloud._cache if k.startswith("list:")), ["list:L1:v2", "list:L2:v1"])

    def test_429_backs_off_without_sending(self):
        service.lists()

        async def busy(list_id):
            raise cloud.HttpStatus(429, retry_after=30)

        self.fake.get_list_items = busy
        with self.assertRaises(cloud.Throttled):
            service.items("L1", "v9")
        self.assertGreater(cloud._bridge.cooling(), 20)
        writes = list(self.fake.writes)
        with self.assertRaises(cloud.Throttled):
            cloud.write(lambda c: c.add_item_to_list("L1", "kiwi"))
        self.assertEqual(self.fake.writes, writes)

    def test_login_refused_on_a_write_is_not_unknown(self):
        self.refuse = True
        with self.assertRaises(cloud.LoginRefused):
            cloud.write(lambda c: c.add_item_to_list("L1", "kiwi"))

        async def down(email, password):
            raise OSError("no route")

        cloud.reset()
        with patch.object(cloud, "client_factory", down):
            with self.assertRaises(cloud.Rejected):  # never signed in, so never sent
                cloud.write(lambda c: c.add_item_to_list("L1", "kiwi"))
        self.assertEqual(self.fake.writes, [])

    def test_login_refused(self):
        self.refuse = True
        with self.assertRaises(cloud.LoginRefused):
            service.lists()
        self.assertEqual(service.check_account()[0], "bad")

    def test_not_configured(self):
        self.broker.secrets.pop(("groceries", "password"))
        with self.assertRaises(cloud.NotConfigured):
            service.lists()
        self.assertEqual(self.logins, [])

    def test_stale_list_is_served_while_unreachable(self):
        service.page()

        async def down(email, password):
            raise OSError("no route")

        cloud.forget()
        cloud._bridge.reset()
        with patch.object(cloud, "client_factory", down):
            page = service.page()
        self.assertTrue(page["stale"])
        self.assertEqual(page["list"]["name"], "Groceries")

    def test_credentials_change_drops_the_cache(self):
        service.lists()
        reads = self.fake.reads
        self.broker.settings[("groceries", "email")] = "other@example.com"
        with patch.object(cloud, "credentials", return_value=("other@example.com", "pw")):
            service.lists()
        self.assertGreater(self.fake.reads, reads)


# ------------------------------------------------------------------ views

class ViewTests(Fresh, TestCase):
    def test_non_admin_gets_the_sign_in_panel_without_names(self):
        r = self.client.get(reverse("groceries_index"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Sign in to see the shopping list")
        self.assertContains(r, "/accounts/login/?next=/apps/groceries/")
        self.assertNotContains(r, "Groceries</")
        self.assertNotContains(r, "apples")
        self.assertEqual(self.fake.reads, 0)

    def test_api_is_admin_only(self):
        self.assertEqual(self.client.get(reverse("groceries_state")).status_code, 403)
        self.assertEqual(self.client.get(reverse("groceries_suggest"), {"q": "a", "list": "L1"}).status_code, 403)
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "add", "list": "L1", "value": "x"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"], "signed_out")
        self.assertEqual(self.client.get(reverse("groceries_settings")).status_code, 404)
        self.assertEqual(self.fake.writes, [])

    def test_admin_state_suggest_and_act(self):
        self.admin()
        self.assertContains(self.client.get(reverse("groceries_index")), 'id="gl"')
        state = self.client.get(reverse("groceries_state")).json()
        self.assertEqual(state["list"]["id"], "L1")
        rows = self.client.get(reverse("groceries_suggest"), {"q": "ba", "list": "L1"}).json()["rows"]
        self.assertEqual(rows[0]["kind"], "crossed")
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "cross", "list": "L1", "item": "i1"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertIn(("cross", "L1", "i1"), self.fake.writes)

    def test_errors_are_words_not_traces(self):
        self.admin()
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        self.fake.fail["add"] = "reject"
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "move", "list": "L1", "item": "i1", "to": "L2"}),
                             content_type="application/json")
        self.assertEqual((r.status_code, r.json()["error"]), (502, "move_failed"))
        self.assertNotIn("Error", r.json()["message"])
        self.fake.fail["add"] = "timeout"
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "add", "list": "L1", "value": "kiwi"}),
                             content_type="application/json")
        self.assertEqual((r.status_code, r.json()["error"]), (504, "unknown"))
        self.fake.fail["remove"] = "reject"
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "remove", "list": "L1", "item": "i2"}),
                             content_type="application/json")
        self.assertEqual((r.status_code, r.json()["error"]), (502, "rejected"))
        r = self.client.post(reverse("groceries_act"), json.dumps({"op": "nope", "list": "L1"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.refuse = True
        cloud.reset()
        r = self.client.get(reverse("groceries_state"))
        self.assertEqual((r.status_code, r.json()["error"]), (409, "login_refused"))

    def test_settings_page_and_save(self):
        self.admin()
        r = self.client.get(reverse("groceries_settings"))
        self.assertContains(r, "Found 3 lists")
        self.assertContains(r, "Hardware Store")
        r = self.client.post(reverse("groceries_settings_save"), json.dumps({"shown": ["L2"], "primary": "L3"}),
                             content_type="application/json")
        self.assertEqual(r.json(), {"shown": ["L3", "L2"], "primary": "L3"})
        self.assertEqual(service.lists()["primary"]["name"], "Camping Trip")

    def test_settings_explains_a_deleted_primary(self):
        self.admin()
        service.save_choice(["L1", "L3"], "L1", service.overview()[0])
        del self.fake.lists["L1"]
        cloud.forget()
        r = self.client.get(reverse("groceries_settings"))
        self.assertContains(r, "was deleted in OurGroceries")
        self.assertContains(r, "Camping Trip opens first")


# ------------------------------------------------------------------ tile and voice

class TileTests(Fresh, TestCase):
    def test_summary_in_aisle_order(self):
        s = homepage.status()
        self.assertEqual(s.level, INFO)
        self.assertTrue(s.text.startswith("5 items: apples, Jalapeo peppers, oat milk, sourdough, example-shop.com"))
        self.assertNotIn("bananas", s.text)  # crossed off

    def test_long_summary_is_cut(self):
        self.fake.lists["L1"]["items"] = [raw(f"i{n}", f"item number {n}") for n in range(40)]
        self.assertLessEqual(len(homepage.status().text), homepage.MAX_TEXT)
        self.assertTrue(homepage.status().text.endswith("…"))
        self.assertTrue(homepage.summary([{"text": "x" * 400}]).endswith("…"))
        self.assertNotIn(": ,", homepage.summary([{"text": "x" * 400}]))

    def test_states(self):
        self.fake.lists["L1"]["items"] = []
        self.assertEqual(homepage.status().text, "Nothing on the list")
        self.refuse = True
        cloud.reset()
        self.assertEqual(homepage.status().level, WARN)
        with patch.object(cloud, "credentials", return_value=("", "")):
            self.assertTrue(homepage.status().text.startswith("Not set up"))

    def test_tile_is_admin_only(self):
        self.assertEqual(spec.tiles[0].modes, ADMIN_ONLY)
        assert_plugin_importable("groceries.plugin")


class VoiceTests(Fresh, TestCase):
    def test_every_tool_is_admin_only(self):
        tools = assistant.tools()
        self.assertEqual({t.id for t in tools}, {"add_items", "cross_off", "whats_on_list"})
        for t in tools:
            self.assertEqual(t.modes, ADMIN_ONLY, t.id)
            self.assertNotIn(GUEST, t.modes)

    def test_run_tool_refuses_anyone_but_an_admin(self):
        for mode in (GUEST, None, "signed_out"):
            with self.assertRaises(ToolError):
                assistant.run_tool("add_items", {"items": "milk"}, mode=mode)
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(self.logins, [])

    def test_add_lines(self):
        said = assistant.run_tool("add_items", {"items": "kiwi, bananas, apples"}, mode=ADMIN)
        self.assertEqual(said, "Added kiwi to Groceries. Bananas was crossed off; I've put it back on Groceries. "
                               "Apples is already on Groceries.")

    def test_named_list_and_unknown_list(self):
        service.save_choice(["L1", "L2"], "L1", service.overview()[0])
        said = assistant.run_tool("add_items", {"items": "nails", "list": "the hardware store list"}, mode=ADMIN)
        self.assertEqual(said, "Added nails to Hardware Store.")
        with self.assertRaises(ToolError) as caught:
            assistant.run_tool("add_items", {"items": "x", "list": "pharmacy"}, mode=ADMIN)
        self.assertIn("Groceries or Hardware Store", str(caught.exception))

    def test_cross_off_and_read(self):
        self.assertEqual(assistant.run_tool("cross_off", {"item": "apple"}, mode=ADMIN), "Crossed off apples.")
        said = assistant.run_tool("whats_on_list", {}, mode=ADMIN)
        self.assertTrue(said.startswith("Groceries has 4 items: Jalapeo peppers, oat milk, sourdough"))

    def test_unreachable_is_said_in_words(self):
        self.refuse = False

        async def down(email, password):
            raise OSError("no route")

        with patch.object(cloud, "client_factory", down):
            with self.assertRaises(ToolError) as caught:
                assistant.run_tool("add_items", {"items": "kiwi"}, mode=ADMIN)
        self.assertIn("OurGroceries", str(caught.exception))
        self.assertEqual(self.fake.writes, [])

    def test_an_unanswered_add_is_not_claimed(self):
        self.fake.fail["add"] = "timeout"
        said = ""
        try:
            said = assistant.run_tool("add_items", {"items": "kiwi"}, mode=ADMIN)
        except ToolError as exc:
            said = str(exc)
        self.assertIn("can't tell", said)
        self.assertNotIn("Added kiwi", said)

    def test_reserved_names_mean_the_primary_even_with_a_list_called_groceries(self):
        # Primary is Hardware Store; a shown list is literally named "Groceries".
        service.save_choice(["L1", "L2"], "L2", service.overview()[0])
        for spoken in ("groceries", "Groceries", "the groceries list", "shopping list", "the list", "my list", None):
            self.fake.writes.clear()
            args = {"items": "kiwi"} if spoken is None else {"items": "kiwi", "list": spoken}
            said = assistant.run_tool("add_items", args, mode=ADMIN)
            self.assertIn("Hardware Store", said, spoken)
            self.assertEqual([w[1] for w in self.fake.writes if w[0] == "add"], ["L2"], spoken)
            self.fake.lists["L2"]["items"] = [i for i in self.fake._list("L2") if i["value"] != "kiwi"]
        self.assertNotIn("kiwi", self.fake.values("L1"))
        # Other names still match normally.
        self.assertEqual(assistant.run_tool("add_items", {"items": "nails", "list": "hardware store"}, mode=ADMIN),
                         "Added nails to Hardware Store.")

    def test_ambiguous_list_asks_and_changes_nothing(self):
        self.fake.lists["L4"] = {"name": "Hardware Extras", "items": []}
        service.save_choice(["L1", "L2", "L4"], "L1", service.overview()[0])
        with self.assertRaises(ToolError) as caught:
            assistant.run_tool("add_items", {"items": "nails", "list": "hardware"}, mode=ADMIN)
        self.assertIn("Which list", str(caught.exception))
        self.assertEqual(self.fake.writes, [])
        said = assistant.run_tool("add_items", {"items": "nails", "list": "Hardware Store"}, mode=ADMIN)
        self.assertEqual(said, "Added nails to Hardware Store.")  # an exact name wins

    def test_ambiguous_item_asks_and_changes_nothing(self):
        self.fake.lists["L1"]["items"] += [raw("i8", "cheddar"), raw("i9", "cheddar crackers")]
        with self.assertRaises(ToolError) as caught:
            assistant.run_tool("cross_off", {"item": "ched"}, mode=ADMIN)
        self.assertIn("cheddar or cheddar crackers", str(caught.exception))
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(assistant.run_tool("cross_off", {"item": "cheddar"}, mode=ADMIN), "Crossed off cheddar.")


class GuestCatalogTests(TestCase):
    """The hub's tool catalog never offers the app's tools to a guest or
    signed-out session, and a guest session can't call them by name."""

    def setUp(self):
        try:
            from django.core.cache import cache
            from hub import tools as hub_tools
            from hub_settings import store as hub_store
            from hub_settings.models import AppSetting
        except ImportError:  # pragma: no cover - outside the hub
            self.skipTest("needs the hub")
        self.hub_tools = hub_tools
        for clear in (cache.clear, hub_store.clear, hub_tools.forget):
            clear()
            self.addCleanup(clear)
        AppSetting.objects.update_or_create(app_id="hub", key="assistant_apps", defaults={"value": ["groceries"]})
        hub_store.clear()
        cache.clear()
        self.fake = FakeOG()

        async def factory(email, password):
            return self.fake

        patch.object(cloud, "client_factory", factory).start()
        self.addCleanup(patch.stopall)
        cloud.reset()
        self.addCleanup(cloud.reset)
        plugins = override_settings(HUB_PLUGINS=(spec,))
        plugins.enable()
        self.addCleanup(plugins.disable)

    def names(self, mode):
        return {n for n in self.hub_tools.catalog(mode) if n.startswith("groceries__")}

    def test_guests_never_see_the_tools(self):
        self.assertEqual(self.names(GUEST), set())
        self.assertEqual(self.names(ADMIN), {"groceries__add_items", "groceries__cross_off", "groceries__whats_on_list"})

    def test_guest_session_cannot_call_them(self):
        t = self.hub_tools
        session = t.load_session(t.open_session("voice", "voice")["token"], "voice")
        answer = t.call(session, "groceries__add_items", {"items": "milk"})
        self.assertFalse(answer["ok"])
        self.assertEqual(self.fake.writes, [])
