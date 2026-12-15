---
description: Order produce from Eran Organic (ערן אורגני). Use for ערן אורגני, organic vegetables or fruit from that shop, or a delivery from eranorgani.co.il.
---

# Eran Organic

The tools are on the `eran-organic` server. Call `mcp_call` with `server` `eran-organic`. `mcp_call` starts that server. If the server is not in the catalog, the email and password are not configured. Do not invent a login.

This server does not call the chat model. The WhatsApp reply still gets the normal token-cost footer for this turn. Keep the reply short. Do not paste the whole delivery table.

The shop charges the card already saved on the account. Never ask for a card number, a CVV, or a password in the chat. Never put a card number in a tool argument.

The weekly SMS basket is not this server. If they want that basket, say this tool cannot send that text.

## Search and cart

Call `eran_search` with a Hebrew product name. Then `eran_product` on the URL they pick. Say the price, the unit, and when `estimate` is true that the charge can change after weighing.

`eran_cart_add` takes that URL and a quantity. `eran_cart_view`, `eran_cart_set_quantity`, and `eran_cart_remove` change the cart. They do not pay.

## Delivery

Call `eran_delivery` with the settlement name. Tell them the weekdays, the hours when the tool has them, and the cutoff it returns. An order after that cutoff misses that day's route. Do not state a shipping price or a minimum from memory. Those come from checkout.

## Pay

Call `eran_checkout_review` when they want to buy. Send every line, and say which lines are estimates. Send the subtotal, the shipping, the minimum, and the total. Stop there.

Call `eran_place_order` only after they say yes to that exact total in this chat. Set `confirm` to true and `confirm_total_ils` to that total. If they have not agreed to that number, do not call it. If a weighed line is an estimate, say so again before the yes.

If the tool refuses, do not retry with a different number unless they just agreed to the new total from a fresh `eran_checkout_review`. Do not say the order was placed unless `ordered` is true.
