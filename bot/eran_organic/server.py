"""MCP tools for Eran Organic. Stdio server, same shape as the iHerb module."""

from __future__ import annotations

import asyncio
import json

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .client import EranClient, EranError, assert_place_args, redact

server: Server = Server("eran-organic")


def _text(payload: object) -> list[TextContent]:
    if isinstance(payload, str):
        body = payload
    else:
        body = json.dumps(payload, ensure_ascii=False)
    return [TextContent(type="text", text=body)]


def _client() -> EranClient:
    return EranClient()


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="eran_search",
            description=(
                "Search Eran Organic (eranorgani.co.il) for a product. Hebrew "
                "queries work best. Prices are the shop's listed prices. "
                "estimate true means the line is sold by weight and the charge "
                "can change after packing. Does not add to the cart and does not pay."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_product",
            description=(
                "Read one Eran Organic product page: price, sku, unit, and "
                "whether it is sold by weight. Does not add to the cart."
            ),
            inputSchema={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_cart_add",
            description=(
                "Add one product URL from eran_search to the logged-in cart. "
                "Does not pay. quantity follows the product step (1 or 0.5)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "quantity": {"type": "number"},
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_cart_view",
            description="Show the Eran Organic cart. Does not pay.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        Tool(
            name="eran_cart_set_quantity",
            description=(
                "Set the quantity of a product_id already in the cart. "
                "Does not pay."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "product_id": {"type": "string"},
                    "quantity": {"type": "number"},
                },
                "required": ["product_id", "quantity"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_cart_remove",
            description="Remove a product_id from the Eran Organic cart. Does not pay.",
            inputSchema={
                "type": "object",
                "properties": {"product_id": {"type": "string"}},
                "required": ["product_id"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_delivery",
            description=(
                "Delivery weekdays for one settlement, plus the order cutoff "
                "printed on the shop's info page. Does not include the shipping "
                "price or the minimum. Those come from eran_checkout_review."
            ),
            inputSchema={
                "type": "object",
                "properties": {"settlement": {"type": "string"}},
                "required": ["settlement"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="eran_checkout_review",
            description=(
                "Read the live checkout: lines, shipping, minimum, and the total "
                "to pay. Weight lines are marked estimate. Does not pay. Show "
                "this whole summary and wait for a yes to that exact total "
                "before eran_place_order."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        Tool(
            name="eran_place_order",
            description=(
                "Pay the current cart with the card already saved on the Eran "
                "Organic account. Refuses unless confirm is true AND "
                "confirm_total_ils equals the live checkout total. Never pass "
                "a card number. This tool does not accept one."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "confirm": {"type": "boolean"},
                    "confirm_total_ils": {"type": "number"},
                },
                "required": ["confirm", "confirm_total_ils"],
                "additionalProperties": False,
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    arguments = arguments or {}
    try:
        if name == "eran_search":
            limit = int(arguments.get("limit") or 8)
            return _text(_client().search(str(arguments.get("query") or ""), limit=limit))
        if name == "eran_product":
            return _text(_client().product(str(arguments.get("url") or "")))
        if name == "eran_cart_add":
            qty = arguments.get("quantity", 1)
            return _text(_client().add_to_cart(str(arguments.get("url") or ""), qty))
        if name == "eran_cart_view":
            return _text(_client().view_cart())
        if name == "eran_cart_set_quantity":
            return _text(
                _client().set_quantity(
                    str(arguments.get("product_id") or ""),
                    arguments.get("quantity"),
                )
            )
        if name == "eran_cart_remove":
            return _text(_client().remove(str(arguments.get("product_id") or "")))
        if name == "eran_delivery":
            return _text(_client().delivery(str(arguments.get("settlement") or "")))
        if name == "eran_checkout_review":
            return _text(_client().checkout_review())
        if name == "eran_place_order":
            extra = [key for key in arguments if key not in {"confirm", "confirm_total_ils"}]
            assert_place_args(
                confirm=arguments.get("confirm"),
                confirm_total_ils=arguments.get("confirm_total_ils"),
                extra_keys=extra,
            )
            return _text(
                _client().place_order(
                    confirm=arguments.get("confirm") is True,
                    confirm_total_ils=arguments.get("confirm_total_ils"),
                )
            )
    except EranError as exc:
        return _text(f"Eran Organic: {exc}")
    except Exception as exc:  # noqa: BLE001
        return _text("Eran Organic failed: " + redact(f"{type(exc).__name__}: {exc}"))
    return _text(f"Unknown tool: {name}")


async def _main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(_main())
