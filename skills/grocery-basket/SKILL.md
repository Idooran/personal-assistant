---
description: Compare a grocery list on Wolt and Shufersal. Use for וולט, ירקנייה, סופר, a 30 minute delivery, or a basket of several products.
---

# Grocery basket

Wolt is for something needed soon. Shufersal is for dry goods that can wait (cleaning products, pantry) and has a later delivery window.

## Wolt

Call `mcp_call` with server `wolt` and tool `wolt_basket`.

- `products`: the list, in Hebrew
- `max_minutes`: slow end of the range. Use 30 unless they name another limit
- `places`: `both` unless they ask for one kind. `both` returns the cheapest greengrocer and the cheapest supermarket. `greengrocer` or `supermarket` keeps one

A store is included only when it has every product inside the time limit. Say which list that was. If `partial` is set, say no store had all of them and name what was missing.

Reply with the result first. For each kind: store, each item and its price, items total, delivery, service fee, and the sum. `per_kg` is one kilo, say so. If `below_minimum` is true, say the basket does not reach that store's minimum. Send the store link. Do not invent a store or a price.

Ordering uses the same `wolt` server. Never ask for a Google password. Wolt has no login link the bot can send. When they are not logged in, ask them to paste the `__wrtoken` from a logged-in wolt.com tab (DevTools console snippet is in the wolt-mcp README). They should paste it in the User-only chat. Call `wolt_set_session` with that value. The reply must not contain the token, only whether the session was saved. The card stays in the Wolt account.

After they agree to one store and one exact total, call `wolt_place_order` with `confirm_total_ils` set to that total and `checkout_url` set to that store's checkout. If they have not agreed to that number, do not call it. Do not claim an order was placed unless the tool says `ordered` true.

## Shufersal

For dry goods, or when they ask to compare with Shufersal, call `mcp_call` on server `shufersal`, tool `search_products`, once per product. Say that this is Shufersal's price and that delivery is a scheduled window, not half an hour. Add to the Shufersal cart only after they pick the items. Do not check out unless they just agreed to that total.

## Eran Organic

Organic produce from ערן אורגני uses the `eran-organic` server. Follow `skills/eran-organic/SKILL.md`. Show the checkout review and wait for a yes to that exact total before `eran_place_order`.
