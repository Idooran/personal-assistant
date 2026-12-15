"""Eran Organic client tests. HTTP is mocked. No live shop, no real account."""

from __future__ import annotations

import ast
import json
import os
import stat
import tempfile
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit
from unittest import TestCase, main

import httpx

from bot.eran_organic.client import (
    ALLOWED_HOST,
    ORIGIN,
    EranClient,
    EranError,
    assert_place_args,
)
from bot.mcp_setup import _WORK_ONLY_ALLOWED, ensure_mcps

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "eran_organic"
PASSWORD = "fixture-password"
EMAIL = "user@example.com"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class Shop:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self.checkout = "checkout.html"
        self.fail_login = False
        self.cart_error: str | None = None
        self.pay_mode = "ok"
        self.checkout_html: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        parsed = urlsplit(str(request.url))
        path = unquote(parsed.path)
        body = request.content.decode()
        self.calls.append((request.method, parsed.netloc, path, body))
        authed = "PHPSESSID=fake-session" in request.headers.get("cookie", "")
        if path == "/search/results":
            return httpx.Response(200, text=_read("search.html"))
        if path in {"/עגבניה-לב-השור", "/שעועית-ירוקה-אורגנית"}:
            return httpx.Response(200, text=_read("product.html"))
        if path == "/home/login" and request.method == "GET":
            return httpx.Response(200, text=_read("login.html"))
        if path == "/home/login" and request.method == "POST":
            if self.fail_login or PASSWORD not in unquote(body) or EMAIL not in unquote(body):
                return httpx.Response(200, text=_read("login.html") + PASSWORD)
            return httpx.Response(
                302,
                headers={
                    "location": "/user/profile",
                    "set-cookie": "PHPSESSID=fake-session; Path=/; HttpOnly",
                },
            )
        if path == "/user/profile":
            return httpx.Response(200, text="שלום")
        if path == "/Cart" and request.method == "GET":
            if not authed:
                return httpx.Response(302, headers={"location": "/home/login"})
            return httpx.Response(200, text=_read("cart.html"))
        if path == "/checkout":
            if not authed:
                return httpx.Response(302, headers={"location": "/home/login"})
            html = self.checkout_html if self.checkout_html is not None else _read(self.checkout)
            return httpx.Response(200, text=html)
        if path == "/Cart/add/":
            if self.cart_error:
                return httpx.Response(
                    200,
                    json={"status": False, "vars": {"errors": self.cart_error}},
                )
            return httpx.Response(
                200,
                json={"status": True, "vars": {"product_id": "326", "product_quantity": 1, "cart_total_price": 18.5}},
            )
        if path == "/Cart/complete":
            if self.pay_mode == "card-page":
                return httpx.Response(
                    200,
                    json={
                        "status": True,
                        "callbacks": ["credit_redirect"],
                        "redirect": "https://pay.example/card",
                    },
                )
            return httpx.Response(200, json={"status": True, "redirect": "/user/profile"})
        if path.startswith("/אזורי-חלוקה"):
            return httpx.Response(200, text=_read("areas.html"))
        if path.startswith("/איך-עובדים"):
            return httpx.Response(200, text=_read("how.html"))
        return httpx.Response(404, text="missing " + path)


class ClientTest(TestCase):
    def setUp(self) -> None:
        self._env = {
            key: os.environ.get(key)
            for key in ("ERAN_ORGANIC_EMAIL", "ERAN_ORGANIC_PASSWORD", "ERAN_ORGANIC_COOKIE_FILE", "WORK_ONLY_MODE")
        }
        os.environ["ERAN_ORGANIC_EMAIL"] = EMAIL
        os.environ["ERAN_ORGANIC_PASSWORD"] = PASSWORD
        self.shop = Shop()
        self._tmp = tempfile.TemporaryDirectory()
        self.cookie = Path(self._tmp.name) / "cookies.json"
        self.client = self._client()

    def tearDown(self) -> None:
        self.client.http.close()
        self._tmp.cleanup()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _client(self) -> EranClient:
        http = httpx.Client(
            transport=httpx.MockTransport(self.shop.handler),
            base_url=ORIGIN,
            follow_redirects=True,
        )
        return EranClient(http=http, cookie_file=self.cookie)

    def test_search_parses_weight_flag(self) -> None:
        found = self.client.search("עגבניה")
        self.assertEqual(found["count"], 2)
        tomato, paste = found["products"]
        self.assertEqual(tomato["price_ils"], "23.50")
        self.assertEqual(tomato["product_id"], "2354")
        self.assertTrue(tomato["sold_by_weight"])
        self.assertTrue(tomato["estimate"])
        self.assertFalse(paste["estimate"])
        self.assertNotIn("_opaque", tomato)
        self.assertNotIn(PASSWORD, json.dumps(found))
        self.assertTrue(all(call[0] == "GET" for call in self.shop.calls))

    def test_product_uses_jsonld_and_ignores_similar_items(self) -> None:
        item = self.client.product(ORIGIN + "/שעועית-ירוקה-אורגנית")
        self.assertEqual(item["sku"], "1069")
        self.assertEqual(item["price_ils"], "18.50")
        self.assertEqual(item["unit"], "unit")
        self.assertFalse(item["estimate"])
        self.assertTrue(item["in_stock"])
        self.assertNotIn("_opaque", item)

    def test_refuses_off_site_url(self) -> None:
        with self.assertRaises(EranError):
            self.client.product("https://evil.example/item")
        self.assertEqual(self.shop.calls, [])

    def test_login_failure_does_not_echo_the_password(self) -> None:
        self.shop.fail_login = True
        with self.assertRaises(EranError) as caught:
            self.client.login()
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_cart_add_and_session_file_mode(self) -> None:
        cart = self.client.add_to_cart(ORIGIN + "/שעועית-ירוקה-אורגנית", 1)
        self.assertEqual(cart["lines"][0]["product_id"], "326")
        self.assertEqual(cart["added"]["quantity"], "1")
        self.assertTrue(self.cookie.exists())
        self.assertEqual(stat.S_IMODE(self.cookie.stat().st_mode), 0o600)
        stored = self.cookie.read_text(encoding="utf-8")
        self.assertNotIn(PASSWORD, stored)
        posts = [call for call in self.shop.calls if call[0] == "POST" and call[2] == "/Cart/add/"]
        self.assertEqual(len(posts), 1)
        self.assertIn("opaque-326", unquote(posts[0][3]))
        self.assertNotIn(PASSWORD, posts[0][3])
        hosts = {call[1] for call in self.shop.calls}
        self.assertEqual(hosts, {ALLOWED_HOST})

    def test_saved_session_skips_login(self) -> None:
        self.client.view_cart()
        self.client.http.close()
        second = self._client()
        try:
            second.view_cart()
        finally:
            second.http.close()
        logins = [call for call in self.shop.calls if call[2] == "/home/login" and call[0] == "POST"]
        self.assertEqual(len(logins), 1)

    def test_set_quantity_and_remove(self) -> None:
        self.client.set_quantity("326", 2)
        self.client.remove("326")
        bodies = [unquote(call[3]) for call in self.shop.calls if call[2] == "/Cart/add/"]
        self.assertEqual(len(bodies), 2)
        self.assertIn("quantity=2", bodies[0])
        self.assertIn("quantity=0", bodies[1])

    def test_bad_step_does_not_post(self) -> None:
        with self.assertRaises(EranError):
            self.client.add_to_cart(ORIGIN + "/שעועית-ירוקה-אורגנית", Decimal("0.3"))
        self.assertFalse(any(call[2] == "/Cart/add/" for call in self.shop.calls))

    def test_cart_error_redacts_password(self) -> None:
        self.shop.cart_error = "rejected " + PASSWORD
        with self.assertRaises(EranError) as caught:
            self.client.add_to_cart(ORIGIN + "/שעועית-ירוקה-אורגנית", 1)
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))

    def test_delivery_reads_days_and_cutoff_not_the_marketing_minimum(self) -> None:
        info = self.client.delivery("אבן יהודה")
        self.assertEqual(info["matches"][0]["days"], ["חמישי"])
        self.assertEqual(info["matches"][0]["hours"], "15:00-22:30")
        self.assertEqual(info["cutoff"], "10:00")
        self.assertNotIn("999", json.dumps(info, ensure_ascii=False))

    def test_checkout_review_adds_live_shipping(self) -> None:
        review = self.client.checkout_review()
        self.assertEqual(review["subtotal_ils"], "42.00")
        self.assertEqual(review["shipping_ils"], "29.50")
        self.assertEqual(review["total_ils"], "71.50")
        self.assertEqual(review["minimum_ils"], "30.00")
        self.assertFalse(review["below_minimum"])
        self.assertTrue(review["lines"][1]["estimate"])
        self.assertFalse(review["lines"][0]["estimate"])
        self.assertEqual(review["payment"], "saved card on the account")
        self.assertIn("חמישי", review["delivery"])
        self.shop.checkout_html = _read("checkout.html").replace('attr-price="29.5"', 'attr-price="10"')
        again = self.client.checkout_review()
        self.assertEqual(again["total_ils"], "52.00")

    def test_place_order_refuses_without_confirm_and_does_not_call(self) -> None:
        with self.assertRaises(EranError):
            self.client.place_order(confirm=False, confirm_total_ils="71.50")
        self.assertEqual(self.shop.calls, [])

    def test_place_order_refuses_a_different_total(self) -> None:
        with self.assertRaises(EranError) as caught:
            self.client.place_order(confirm=True, confirm_total_ils="42.00")
        self.assertIn("71.50", str(caught.exception))
        self.assertFalse(any(call[2] == "/Cart/complete" for call in self.shop.calls))

    def test_place_order_pays_saved_card_only_when_the_total_matches(self) -> None:
        result = self.client.place_order(confirm=True, confirm_total_ils=71.5)
        self.assertTrue(result["ordered"])
        self.assertEqual(result["total_ils"], "71.50")
        pay = [call for call in self.shop.calls if call[2] == "/Cart/complete"]
        self.assertEqual(len(pay), 1)
        body = unquote(pay[0][3])
        self.assertIn("payment_method=saved", body)
        self.assertIn("shipping_id=zone", body)
        self.assertNotIn("card_number", body)
        self.assertNotIn(PASSWORD, body)
        self.assertTrue(all(call[1] == ALLOWED_HOST for call in self.shop.calls))

    def test_place_order_refuses_a_card_form(self) -> None:
        self.shop.checkout = "checkout_card.html"
        with self.assertRaises(EranError) as caught:
            self.client.place_order(confirm=True, confirm_total_ils="18.50")
        self.assertIn("card", str(caught.exception))
        self.assertFalse(any(call[2] == "/Cart/complete" for call in self.shop.calls))

    def test_place_order_does_not_follow_an_external_card_page(self) -> None:
        self.shop.pay_mode = "card-page"
        with self.assertRaises(EranError) as caught:
            self.client.place_order(confirm=True, confirm_total_ils="71.50")
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertTrue(all(call[1] == ALLOWED_HOST for call in self.shop.calls))
        self.assertFalse(any(call[0] == "GET" and call[2] == "/card" for call in self.shop.calls))

    def test_place_order_refuses_under_minimum(self) -> None:
        self.shop.checkout_html = _read("checkout.html").replace("מינימום הזמנה 30", "מינימום הזמנה 100")
        with self.assertRaises(EranError):
            self.client.place_order(confirm=True, confirm_total_ils="71.50")
        self.assertFalse(any(call[2] == "/Cart/complete" for call in self.shop.calls))

    def test_place_args_reject_card_fields(self) -> None:
        with self.assertRaises(EranError):
            assert_place_args(confirm=True, confirm_total_ils=1, extra_keys=["card_number"])

    def test_redact_hides_password_and_session(self) -> None:
        from bot.eran_organic.client import redact

        cleaned = redact(f"fail {PASSWORD} Cookie: PHPSESSID=fake-session-value")
        self.assertNotIn(PASSWORD, cleaned)
        self.assertNotIn("fake-session-value", cleaned)

    def test_source_does_not_hardcode_shipping_tiers(self) -> None:
        source = Path("bot/eran_organic/client.py").read_text(encoding="utf-8")
        self.assertNotIn("31.5", source)
        self.assertNotIn("29.5", source)
        self.assertNotIn("225", source)

    def test_server_uses_the_same_mcp_decorators_as_the_other_modules(self) -> None:
        text = Path("bot/eran_organic/server.py").read_text(encoding="utf-8")
        ast.parse(text)
        self.assertIn("@server.list_tools()", text)
        self.assertIn("@server.call_tool()", text)
        self.assertIn("assert_place_args", text)
        self.assertIn("confirm_total_ils", text)


class CatalogTest(TestCase):
    def setUp(self) -> None:
        self._env = os.environ.copy()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)

    def _catalog(self, workspace: Path) -> dict:
        raw = (workspace / ".cursor" / "mcp-catalog.json").read_text(encoding="utf-8")
        return json.loads(raw)["servers"]

    def test_registered_only_when_configured_and_not_in_work_only(self) -> None:
        self.assertNotIn("eran-organic", _WORK_ONLY_ALLOWED)
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            module = workspace / "bot" / "eran_organic"
            module.mkdir(parents=True)
            (module / "__main__.py").write_text("# fixture\n", encoding="utf-8")
            os.environ.pop("ERAN_ORGANIC_EMAIL", None)
            os.environ.pop("ERAN_ORGANIC_PASSWORD", None)
            os.environ["WORK_ONLY_MODE"] = ""
            ensure_mcps(workspace)
            self.assertNotIn("eran-organic", self._catalog(workspace))

            os.environ["ERAN_ORGANIC_EMAIL"] = EMAIL
            os.environ["ERAN_ORGANIC_PASSWORD"] = PASSWORD
            ensure_mcps(workspace)
            spec = self._catalog(workspace)["eran-organic"]
            self.assertEqual(spec["args"], ["-m", "bot.eran_organic"])
            self.assertEqual(spec["env"]["ERAN_ORGANIC_EMAIL"], EMAIL)
            self.assertEqual(spec["env"]["ERAN_ORGANIC_PASSWORD"], PASSWORD)
            self.assertEqual(spec.get("blurb"), "Eran Organic produce")
            mode = stat.S_IMODE((workspace / ".cursor" / "mcp-catalog.json").stat().st_mode)
            self.assertEqual(mode, 0o600)

            os.environ["WORK_ONLY_MODE"] = "1"
            ensure_mcps(workspace)
            self.assertNotIn("eran-organic", self._catalog(workspace))


if __name__ == "__main__":
    main()
