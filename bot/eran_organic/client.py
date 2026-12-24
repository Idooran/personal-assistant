"""HTTP client for the Eran Organic shop.

Talks only to www.eranorgani.co.il. Login is a form POST. The password comes
from the environment and is never a tool argument. Cookies are written to a
file outside the repo, mode 600. Checkout pays with the card already saved
on the account. A raw card number is refused.
"""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx

ORIGIN = "https://www.eranorgani.co.il"
ALLOWED_HOST = "www.eranorgani.co.il"
DEFAULT_COOKIE_FILE = "/srv/secure/bot/eran-organic/cookies.json"
AREAS_PATH = "/אזורי-חלוקה-ומשלוחים"
HOW_PATH = "/איך-עובדים-איתנו"
_UA = "personal-assistant/eran-organic"
_CENT = Decimal("0.01")
_PER_KG = re.compile(r"~\s*ק[\"״']?\s*ג")
_CARD_NAME = re.compile(
    r"(card.?num|cc[-_]?num|ccnumber|cvv|cvc|\bpan\b|credit.?card|cc-number)",
    re.I,
)
_PAN = re.compile(r"\b\d{13,19}\b")
_MIN_ORDER = re.compile(r"מינימום(?:\s+הזמנה)?\D{0,12}(\d+(?:\.\d+)?)")
_CUTOFF = re.compile(
    r"(ניתן להזמין לכל המאוחר עד שעה\s*(\d{1,2}:\d{2})[^.]{0,40})"
)
_MONEY = re.compile(r"\d+(?:\.\d+)?")
_THANKS = ("הזמנה התקבלה", "ההזמנה התקבלה", "תודה על הזמנת")


class EranError(RuntimeError):
    pass


def configured() -> bool:
    return bool(
        os.environ.get("ERAN_ORGANIC_EMAIL", "").strip()
        and os.environ.get("ERAN_ORGANIC_PASSWORD", "").strip()
    )


def assert_place_args(*, confirm: object, confirm_total_ils: object, extra_keys: list[str]) -> None:
    """Refuse payment unless the caller passed an explicit yes and a total.

    Extra keys are rejected so a card number cannot ride along on the call.
    """
    if extra_keys:
        raise EranError("place_order does not take card data")
    if confirm is not True:
        raise EranError("need an explicit yes before paying")
    if isinstance(confirm_total_ils, bool) or confirm_total_ils is None or confirm_total_ils == "":
        raise EranError("need the exact total")


def redact(text: str) -> str:
    cleaned = text or ""
    secret = os.environ.get("ERAN_ORGANIC_PASSWORD", "")
    if secret and secret in cleaned:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _PAN.sub("[redacted]", cleaned)
    cleaned = re.sub(r"(?i)(PHPSESSID=)[^;\s]+", r"\1[redacted]", cleaned)
    cleaned = re.sub(r"(?i)(cookie:\s*)\S+", r"\1[redacted]", cleaned)
    return cleaned


def money(value: object) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise EranError("need a price")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, str):
        match = _MONEY.search(value.replace(",", "").replace("₪", ""))
        if not match:
            raise EranError("need a price")
        amount = Decimal(match.group(0))
    else:
        amount = Decimal(str(value))
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def money_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        return format(money(value), "f")
    except EranError:
        return None


def _attrs(tag: str) -> dict[str, str]:
    found = {
        key.lower(): val
        for key, val in re.findall(r"([:\w.-]+)\s*=\s*\"([^\"]*)\"", tag)
    }
    if re.search(r"\bchecked\b", tag, re.I):
        found["checked"] = "checked"
    if re.search(r"\bselected\b", tag, re.I):
        found["selected"] = "selected"
    return found


def _plain(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = text.replace("&nbsp;", " ").replace("&#8362;", "₪")
    return re.sub(r"\s+", " ", text).strip()


def _is_card_field(attrs: dict[str, str]) -> bool:
    blob = " ".join(
        attrs.get(key, "")
        for key in ("name", "id", "autocomplete", "class", "type")
    )
    return bool(_CARD_NAME.search(blob) or "cc-" in attrs.get("autocomplete", "").lower())


def _per_kg(text: str) -> bool:
    return bool(_PER_KG.search(text or ""))


def _estimate(text: str) -> bool:
    return "יעודכן" in (text or "") or _per_kg(text)


def _qty_str(quantity: Decimal) -> str:
    rendered = format(quantity, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _abs_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise EranError("empty product url")
    if raw.startswith("/"):
        raw = ORIGIN + raw
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host != ALLOWED_HOST:
        raise EranError("refusing a URL outside the shop")
    if parsed.username or parsed.password:
        raise EranError("refusing a URL with credentials")
    return f"https://{ALLOWED_HOST}{parsed.path or '/'}"


def parse_product_boxes(html: str) -> list[dict]:
    boxes: list[dict] = []
    for chunk in re.split(r'<div class="product-box\b', html)[1:]:
        chunk = chunk[:5000]
        href_match = re.search(r'<a href="([^"]+)"', chunk)
        name_match = re.search(r"<h4>(.*?)</h4>", chunk, re.S)
        price_match = re.search(r'class="price-box">\s*(?:<p>)?(.*?)</', chunk, re.S)
        detail_match = re.search(r'class="product-detail">\s*(?:<p>)?(.*?)</', chunk, re.S)
        input_match = re.search(r"<input\b[^>]*>", chunk, re.I)
        name = _plain(name_match.group(1) if name_match else "")
        price_html = price_match.group(1) if price_match else ""
        price_text = _plain(price_html)
        detail = _plain(detail_match.group(1) if detail_match else "")
        attrs = _attrs(input_match.group(0)) if input_match else {}
        blob = " ".join((name, price_text, detail))
        boxes.append(
            {
                "name": name,
                "url": href_match.group(1) if href_match else "",
                "price_ils": money_text(price_text),
                "unit": "kg" if _per_kg(price_text) else ("unit" if "יחידה" in price_text else ""),
                "sold_by_weight": _per_kg(price_text) or "יעודכן" in blob,
                "estimate": _estimate(blob),
                "product_id": attrs.get("attr-p-id", ""),
                "step": attrs.get("step") or "1",
                "_opaque": attrs.get("attr-product-id", ""),
                "_max": attrs.get("max") or "1000",
            }
        )
    return boxes


def parse_jsonld_product(html: str) -> dict | None:
    for match in re.finditer(
        r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
        html,
        re.I | re.S,
    ):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        nodes = data.get("@graph") if isinstance(data, dict) else None
        candidates = nodes if isinstance(nodes, list) else [data]
        for node in candidates:
            if isinstance(node, dict) and node.get("@type") == "Product":
                return node
    return None


def _offer(node: dict) -> dict:
    offers = node.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    return offers if isinstance(offers, dict) else {}


def parse_lines(html: str) -> list[dict]:
    lines: list[dict] = []
    for match in re.finditer(r"<li\b([^>]*)>([\s\S]*?)</li>", html, re.I):
        attrs = _attrs("<li " + match.group(1) + ">")
        body = match.group(2)
        product_id = attrs.get("attr-id", "")
        input_match = re.search(r"<input\b[^>]*>", body, re.I)
        input_attrs = _attrs(input_match.group(0)) if input_match else {}
        if not product_id:
            product_id = input_attrs.get("attr-p-id", "")
        if not product_id:
            continue
        name_match = re.search(r'class="name"[^>]*>([\s\S]*?)<', body)
        total_match = re.search(r'class="product_total_price"[^>]*>([\s\S]*?)<', body)
        text = _plain(body)
        name = _plain(name_match.group(1) if name_match else "") or text[:80]
        lines.append(
            {
                "product_id": product_id,
                "name": name,
                "quantity": input_attrs.get("value", ""),
                "line_total_ils": money_text(total_match.group(1) if total_match else ""),
                "estimate": _estimate(text),
                "_opaque": input_attrs.get("attr-product-id", ""),
                "_step": input_attrs.get("step") or "1",
                "_unique": input_attrs.get("attr-unique", ""),
            }
        )
    return lines


def _public_line(line: dict) -> dict:
    return {key: value for key, value in line.items() if not key.startswith("_")}


def parse_area_days(html: str, settlement: str) -> list[dict]:
    rows = re.findall(r"<tr[\s\S]*?</tr>", html, re.I)
    headers: list[str] | None = None
    found: list[dict] = []
    needle = settlement.strip()
    for row in rows:
        cells = re.findall(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>", row, re.I)
        labels = [_plain(cell) for cell in cells]
        if not labels:
            continue
        if labels[0] in {"יישוב", "ישוב"}:
            headers = labels
            continue
        if not headers or needle not in labels[0]:
            continue
        days = [
            headers[index]
            for index, cell in enumerate(cells[1:], start=1)
            if index < len(headers) and "truck" in cell.lower()
        ]
        found.append({"settlement": labels[0], "days": days})
        if len(found) >= 8:
            break
    return found


def parse_area_hours(html: str, settlement: str) -> dict | None:
    needle = settlement.strip()
    for row in re.findall(r"<tr[\s\S]*?</tr>", html, re.I):
        cells = [_plain(cell) for cell in re.findall(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>", row, re.I)]
        if len(cells) >= 3 and needle in cells[0] and cells[0] not in {"יישוב", "ישוב"}:
            hours = cells[2]
            if not re.search(r"\d{1,2}:\d{2}", hours):
                continue
            return {"settlement": cells[0], "days_text": cells[1], "hours": hours}
    return None


def parse_cutoff(html: str) -> dict:
    plain = _plain(html)
    match = _CUTOFF.search(plain)
    if not match:
        return {"cutoff": None, "cutoff_text": None}
    return {"cutoff": match.group(2), "cutoff_text": match.group(1).strip()}


class EranClient:
    def __init__(
        self,
        *,
        http: httpx.Client | None = None,
        cookie_file: Path | None = None,
        email: str | None = None,
        password: str | None = None,
    ) -> None:
        self.email = (email if email is not None else os.environ.get("ERAN_ORGANIC_EMAIL", "")).strip()
        self._password = password if password is not None else os.environ.get("ERAN_ORGANIC_PASSWORD", "")
        self.cookie_file = Path(
            cookie_file
            or os.environ.get("ERAN_ORGANIC_COOKIE_FILE", DEFAULT_COOKIE_FILE)
        )
        self.http = http or httpx.Client(
            base_url=ORIGIN,
            follow_redirects=True,
            timeout=30,
            headers={"User-Agent": _UA},
        )
        self._load_cookies()

    def redact(self, text: str) -> str:
        cleaned = redact(text)
        secret = self._password or ""
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
        for cookie in self.http.cookies.jar:
            value = cookie.value or ""
            if len(value) >= 8 and value in cleaned:
                cleaned = cleaned.replace(value, "[redacted]")
        return cleaned

    def search(self, query: str, limit: int = 8) -> dict:
        text = re.sub(r"\s+", " ", (query or "").strip())
        if not text:
            raise EranError("empty search")
        limit = max(1, min(int(limit or 8), 20))
        response = self._request("GET", "/search/results", params={"q": text})
        boxes = [
            _public_line(box)
            for box in parse_product_boxes(response.text)
            if box.get("name") and box.get("url")
        ][:limit]
        for box in boxes:
            box["url"] = _abs_url(box["url"])
        return {"query": text, "count": len(boxes), "products": boxes}

    def product(self, url: str) -> dict:
        target = _abs_url(url)
        response = self._request("GET", target)
        return _public_line(self._product_from_html(response.text, target))

    def login(self) -> dict:
        if not self.email or not str(self._password or "").strip():
            raise EranError("Eran Organic login is not configured")
        self._request("GET", "/home/login")
        response = self._request(
            "POST",
            "/home/login",
            data={"username": self.email, "password": self._password},
            headers={"Referer": ORIGIN + "/home/login"},
        )
        if self._is_login(response):
            raise EranError("login failed")
        self._save_cookies(required=True)
        return {"signed_in": True}

    def add_to_cart(self, url: str, quantity: object = 1) -> dict:
        target = _abs_url(url)
        page = self._request("GET", target)
        item = self._product_from_html(page.text, target)
        if not item.get("_opaque"):
            raise EranError("the product page had no cart id")
        qty = self._check_qty(quantity, item.get("step") or "1", item.get("_max") or "1000", allow_zero=False)
        self._post_add(item["_opaque"], qty, unique="")
        cart = self.view_cart()
        cart["added"] = {"product_id": item.get("product_id"), "quantity": _qty_str(qty)}
        return cart

    def view_cart(self) -> dict:
        response = self._authed("GET", "/Cart")
        return self._cart_from_html(response.text)

    def set_quantity(self, product_id: str, quantity: object) -> dict:
        line = self._line(product_id)
        qty = self._check_qty(quantity, line.get("_step") or "1", "1000", allow_zero=True)
        self._post_add(line["_opaque"], qty, unique=line.get("_unique") or "")
        return self.view_cart()

    def remove(self, product_id: str) -> dict:
        return self.set_quantity(product_id, 0)

    def delivery(self, settlement: str) -> dict:
        name = re.sub(r"\s+", " ", (settlement or "").strip())
        if len(name) < 2:
            raise EranError("need a settlement name")
        areas = self._request("GET", AREAS_PATH)
        how = self._request("GET", HOW_PATH)
        days = parse_area_days(areas.text, name)
        hours = parse_area_hours(how.text, name)
        cutoff = parse_cutoff(how.text)
        if not days and hours:
            days = [{"settlement": hours["settlement"], "days": []}]
        return {
            "query": name,
            "matches": [
                {
                    "settlement": row["settlement"],
                    "days": row["days"],
                    "hours": hours["hours"] if hours and hours["settlement"] == row["settlement"] else (
                        hours["hours"] if hours and len(days) == 1 else None
                    ),
                }
                for row in days
            ],
            "cutoff": cutoff["cutoff"],
            "cutoff_text": cutoff["cutoff_text"],
            "note": "Shipping and the order minimum come from checkout, not from this page.",
        }

    def checkout_review(self) -> dict:
        page = self._checkout_page()
        review = self._review_from_html(page)
        return {key: value for key, value in review.items() if not key.startswith("_")}

    def place_order(self, *, confirm: bool, confirm_total_ils: object) -> dict:
        assert_place_args(confirm=confirm, confirm_total_ils=confirm_total_ils, extra_keys=[])
        page = self._checkout_page()
        review = self._review_from_html(page)
        if review["card_form"]:
            raise EranError("the checkout is asking for a card number; refusing")
        agreed = money(confirm_total_ils)
        live = money(review["total_ils"])
        if agreed != live:
            raise EranError(
                f"refusing to pay: live total is {live} and confirm_total_ils was {agreed}"
            )
        if review["below_minimum"]:
            raise EranError(
                f"refusing to pay: the cart is under the minimum of {review['minimum_ils']}"
            )
        response = self._request(
            "POST",
            review["_action"],
            data=dict(review["_fields"]),
            follow_redirects=False,
            headers={"Referer": ORIGIN + "/Cart"},
        )
        return self._order_from_response(response, review)

    def _product_from_html(self, html: str, url: str) -> dict:
        head = html.split("מוצרים דומים")[0]
        node = parse_jsonld_product(head) or parse_jsonld_product(html) or {}
        offer = _offer(node)
        boxes = parse_product_boxes(head)
        box = boxes[0] if boxes else {}
        price_match = re.search(r'class="price-box">\s*(?:<p>)?(.*?)</', head, re.S)
        price_text = _plain(price_match.group(1) if price_match else "")
        input_match = re.search(r"<input\b[^>]*attr-p-id=\"[^\"]+\"[^>]*>", head, re.I)
        attrs = _attrs(input_match.group(0)) if input_match else {}
        name = _plain(str(node.get("name") or box.get("name") or ""))
        blob = " ".join((name, price_text, box.get("name") or ""))
        price = money_text(offer.get("price")) or money_text(price_text)
        availability = str(offer.get("availability") or "")
        return {
            "name": name,
            "url": url,
            "sku": str(node.get("sku") or ""),
            "price_ils": price,
            "unit": "kg" if _per_kg(price_text) else ("unit" if "יחידה" in price_text else box.get("unit") or ""),
            "sold_by_weight": _per_kg(price_text) or "יעודכן" in blob,
            "estimate": _estimate(blob),
            "product_id": attrs.get("attr-p-id") or box.get("product_id") or "",
            "step": attrs.get("step") or box.get("step") or "1",
            "in_stock": None if not availability else "OutOfStock" not in availability,
            "_opaque": attrs.get("attr-product-id") or box.get("_opaque") or "",
            "_max": attrs.get("max") or "1000",
        }

    def _cart_from_html(self, html: str) -> dict:
        lines = parse_lines(html)
        total_match = re.search(r'id="total_cart_price"[^>]*>([\s\S]*?)<', html)
        total = money_text(total_match.group(1) if total_match else "")
        if total is None and not lines:
            total = "0.00"
        return {
            "lines": [_public_line(line) for line in lines],
            "total_ils": total,
            "empty": not lines,
        }

    def _checkout_page(self) -> str:
        cart = self._authed("GET", "/Cart")
        html = cart.text
        if "checkout_total" in html or "calc_checkout_price_shipping" in html:
            return html
        for href, inner in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S | re.I):
            label = _plain(inner)
            if any(word in label for word in ("תשלום", "הזמנ", "checkout", "סיום")):
                page = self._authed("GET", href)
                return page.text
        for action in re.findall(r'<form[^>]*class="[^"]*\bfajax\b[^"]*"[^>]*action="([^"]+)"', html, re.I):
            if "login" in action:
                continue
            page = self._authed("GET", action)
            if "checkout_total" in page.text:
                return page.text
        raise EranError("checkout page was not on the cart")

    def _review_from_html(self, html: str) -> dict:
        form = self._form_html(html)
        action_match = re.search(r'<form\b[^>]*action="([^"]*)"', form, re.I)
        if not action_match or not action_match.group(1):
            raise EranError("checkout form was not found")
        action = self._shop_path(action_match.group(1))
        lines = parse_lines(html)
        subtotal = self._subtotal(html)
        shipping = self._shipping(html)
        total = (subtotal + shipping).quantize(_CENT)
        minimum = self._minimum(html)
        below = bool(minimum is not None and subtotal < minimum)
        fields, card_form = self._form_fields(form)
        for name, value in self._class_fields(html, "calc_checkout_price_shipping"):
            if name not in {existing for existing, _value in fields}:
                fields.append((name, value))
        delivery = self._delivery_choice(html)
        payment = "card form on the page" if card_form else self._payment_label(html)
        return {
            "lines": [_public_line(line) for line in lines],
            "subtotal_ils": format(subtotal, "f"),
            "shipping_ils": format(shipping, "f"),
            "total_ils": format(total, "f"),
            "minimum_ils": format(minimum, "f") if minimum is not None else None,
            "below_minimum": below,
            "delivery": delivery,
            "payment": payment,
            "estimates": any(line["estimate"] for line in lines),
            "card_form": card_form,
            "_action": action,
            "_fields": fields,
        }

    def _form_html(self, html: str) -> str:
        match = re.search(
            r'(<form\b[^>]*class="[^"]*\bfajax\b[^"]*"[^>]*>[\s\S]*?</form>)',
            html,
            re.I,
        )
        if match:
            return match.group(1)
        for candidate in re.findall(r"(<form\b[^>]*>[\s\S]*?</form>)", html, re.I):
            if "checkout" in candidate.lower() or "payment" in candidate.lower() or "אשראי" in candidate:
                return candidate
        raise EranError("checkout form was not found")

    def _form_fields(self, form: str) -> tuple[list[tuple[str, str]], bool]:
        fields: list[tuple[str, str]] = []
        card_form = False
        submit_added = False
        for tag in re.findall(r"<input\b[^>]*>", form, re.I):
            attrs = _attrs(tag)
            if _is_card_field(attrs):
                card_form = True
                continue
            name = attrs.get("name")
            if not name:
                continue
            kind = attrs.get("type", "text").lower()
            if kind in {"radio", "checkbox"} and "checked" not in attrs:
                continue
            if kind in {"submit", "button", "image"}:
                if submit_added:
                    continue
                submit_added = True
            value = attrs.get("value", "")
            if _PAN.search(value):
                raise EranError("refusing to send card data")
            fields.append((name, value))
        for block in re.findall(r"<select\b[^>]*>[\s\S]*?</select>", form, re.I):
            open_tag = re.match(r"<select\b[^>]*>", block, re.I)
            name = _attrs(open_tag.group(0)).get("name") if open_tag else None
            if not name:
                continue
            chosen = None
            for option in re.findall(r"<option\b[^>]*>", block, re.I):
                if "selected" in _attrs(option):
                    chosen = option
                    break
            if not chosen:
                continue
            value = _attrs(chosen).get("value", "")
            if _PAN.search(value):
                raise EranError("refusing to send card data")
            fields.append((name, value))
        return fields, card_form

    def _class_fields(self, html: str, class_name: str) -> list[tuple[str, str]]:
        fields: list[tuple[str, str]] = []
        for tag in re.findall(r"<input\b[^>]*>", html, re.I):
            attrs = _attrs(tag)
            if class_name not in attrs.get("class", "").split():
                continue
            if "checked" not in attrs:
                continue
            name = attrs.get("name")
            if name and not _is_card_field(attrs):
                fields.append((name, attrs.get("value", "")))
        return fields

    def _subtotal(self, html: str) -> Decimal:
        match = re.search(
            r'id="checkout_total"[^>]*>[\s\S]{0,400}?attr-total="([^"]+)"',
            html,
            re.I,
        )
        if not match:
            match = re.search(r'attr-total="([^"]+)"', html)
        if not match:
            raise EranError("checkout total was not on the page")
        return money(match.group(1))

    def _shipping(self, html: str) -> Decimal:
        tags = [
            _attrs(tag)
            for tag in re.findall(r"<input\b[^>]*>", html, re.I)
            if "calc_checkout_price_shipping" in _attrs(tag).get("class", "")
        ]
        if not tags:
            return Decimal("0.00")
        chosen = [tag for tag in tags if "checked" in tag]
        if len(chosen) != 1 or "attr-price" not in chosen[0]:
            raise EranError("shipping price was not selected")
        return money(chosen[0]["attr-price"])

    def _minimum(self, html: str) -> Decimal | None:
        match = _MIN_ORDER.search(_plain(html))
        if not match:
            return None
        return money(match.group(1))

    def _delivery_choice(self, html: str) -> str | None:
        block = re.search(r'id="choose_day"[^>]*>([\s\S]*?)</div>', html, re.I)
        if not block:
            return None
        inner = block.group(1)
        for tag in re.findall(r"<input\b[^>]*>", inner, re.I):
            attrs = _attrs(tag)
            if attrs.get("type", "text").lower() == "radio" and "checked" not in attrs:
                continue
            label = _plain(inner)
            return label or attrs.get("value") or None
        text = _plain(inner)
        return text or None

    def _payment_label(self, html: str) -> str:
        if "כרטיס אשראי שמור" in html or re.search(r"payment_method[^>]{0,80}saved", html, re.I):
            return "saved card on the account"
        return "account default"

    def _order_from_response(self, response: httpx.Response, review: dict) -> dict:
        payload = self._maybe_json(response)
        result = {
            "ordered": False,
            "total_ils": review["total_ils"],
            "payment": review["payment"],
            "estimates": review["estimates"],
        }
        if isinstance(payload, dict):
            callbacks = payload.get("callbacks") or []
            if "credit_redirect" in callbacks:
                raise EranError(
                    "the shop opened a card page; no card number was sent and the order was not confirmed"
                )
            redirect = payload.get("redirect")
            if redirect and not self._on_shop(str(redirect)):
                raise EranError(
                    "the shop opened a card page; no card number was sent and the order was not confirmed"
                )
            if payload.get("status"):
                result["ordered"] = True
                return result
            vars_ = payload.get("vars") if isinstance(payload.get("vars"), dict) else {}
            raise EranError(self.redact(str(vars_.get("errors") or "the shop did not confirm the order")))
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location", "")
            if location and not self._on_shop(location):
                raise EranError(
                    "the shop opened a card page; no card number was sent and the order was not confirmed"
                )
        if any(phrase in response.text for phrase in _THANKS):
            result["ordered"] = True
            return result
        raise EranError("the shop did not confirm the order")

    def _post_add(self, opaque: str, quantity: Decimal, unique: str) -> None:
        response = self._authed(
            "POST",
            "/Cart/add/",
            data={
                "id": opaque,
                "parent": "",
                "params": "",
                "unique": unique,
                "source": "cart",
                "code": "",
                "quantity": _qty_str(quantity),
            },
            headers={"X-Requested-With": "XMLHttpRequest", "Referer": ORIGIN + "/Cart"},
        )
        payload = self._maybe_json(response)
        if isinstance(payload, dict) and not payload.get("status", True):
            vars_ = payload.get("vars") if isinstance(payload.get("vars"), dict) else {}
            raise EranError(self.redact(str(vars_.get("errors") or "could not update the cart")))

    def _line(self, product_id: str) -> dict:
        wanted = str(product_id or "").strip()
        if not wanted:
            raise EranError("need a product id")
        response = self._authed("GET", "/Cart")
        for line in parse_lines(response.text):
            if line["product_id"] == wanted:
                if not line.get("_opaque"):
                    raise EranError("cart line has no id")
                return line
        raise EranError("that product is not in the cart")

    def _check_qty(self, quantity: object, step: str, maximum: str, *, allow_zero: bool) -> Decimal:
        if isinstance(quantity, bool) or quantity is None:
            raise EranError("need a quantity")
        qty = Decimal(str(quantity))
        if qty < 0 or (qty == 0 and not allow_zero):
            raise EranError("need a quantity")
        step_amount = Decimal(step or "1")
        if step_amount > 0 and qty % step_amount != 0:
            raise EranError("quantity does not match the product step")
        if qty > Decimal(maximum or "1000"):
            raise EranError("quantity is too large")
        return qty

    def _authed(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        response = self._request(method, path, **kwargs)
        if not self._is_login(response):
            return response
        self.login()
        response = self._request(method, path, **kwargs)
        if self._is_login(response):
            raise EranError("not logged in")
        return response

    def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        follow = kwargs.pop("follow_redirects", True)
        target = self._shop_path(path)
        response = self.http.request(method, target, follow_redirects=follow, **kwargs)
        self._save_cookies(required=False)
        return response

    def _shop_path(self, path: str) -> str:
        raw = (path or "").strip()
        if not raw:
            raise EranError("empty shop path")
        if raw.startswith("/"):
            return raw
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc:
            if not self._on_shop(raw):
                raise EranError("refusing a URL outside the shop")
            return parsed.path or "/"
        return urljoin("/", raw)

    def _on_shop(self, url: str) -> bool:
        parsed = urlsplit(urljoin(ORIGIN + "/", url))
        return (parsed.hostname or "").lower() in {"", ALLOWED_HOST}

    def _is_login(self, response: httpx.Response) -> bool:
        path = unquote(urlsplit(str(response.url)).path).rstrip("/")
        if path.endswith("/home/login"):
            return True
        location = unquote(response.headers.get("location", ""))
        return "/home/login" in location

    def _maybe_json(self, response: httpx.Response) -> object | None:
        ctype = response.headers.get("content-type", "")
        text = response.text.lstrip()
        if "json" not in ctype and not text.startswith(("{", "[")):
            return None
        try:
            return response.json()
        except json.JSONDecodeError:
            return None

    def _load_cookies(self) -> None:
        path = self.cookie_file
        if not path.exists():
            return
        try:
            rows = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise EranError("could not read the session file") from exc
        if not isinstance(rows, list):
            raise EranError("could not read the session file")
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            value = row.get("value")
            if not name or value is None:
                continue
            self.http.cookies.set(
                str(name),
                str(value),
                domain=str(row.get("domain") or ALLOWED_HOST),
                path=str(row.get("path") or "/"),
            )

    def _save_cookies(self, *, required: bool) -> None:
        rows = [
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain or ALLOWED_HOST,
                "path": cookie.path or "/",
            }
            for cookie in self.http.cookies.jar
            if cookie.name and cookie.value
        ]
        if not rows:
            return
        path = self.cookie_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rows))
            os.chmod(path, 0o600)
        except OSError as exc:
            if required:
                raise EranError("could not store the session") from exc
