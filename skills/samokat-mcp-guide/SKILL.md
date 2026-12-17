---
name: samokat-mcp-guide
title: "Samokat MCP: groceries through a supported assistant"
description: "Samokat (Самокат) grocery delivery: set up a supported client, manage a shared cart and confirm purchases. Samokat currently requires a different client to sign in."
version: 0.4.0
type: instruction
permissions: []
when_to_use: "A person uses one of Samokat's (Самокат) supported clients and wants to find groceries, change the shared cart or place an order, asks to connect Samokat's MCP server, or asks whether Ouroboros can order from Samokat."
model_experience:
  what_model_sees: "Setup in a supported client, permissions, checkout and what to do after an ambiguous order response."
  token_effect: "Ouroboros reads the guide on demand. Samokat's tools run in the authorized client."
---

# Samokat MCP

Samokat (Самокат) is a Russian quick-grocery service. Its MCP server lets a supported assistant search the storefront for the person's address, manage the shared cart and place a real order after the person confirms.

## Where it works

Choose a client on [Samokat's setup page](https://ai.samokat.ru/). It lists nine supported clients, including Cursor, Grok, Google Antigravity and Perplexity. Ouroboros is currently missing from that list. If your client's plugin catalog includes **Самокат**, choose **Подключить**, sign in and review the permissions. For manual setup:

- Claude Code: `claude mcp add --transport http samokat https://ai.samokat.ru/mcp`, then `claude` → `/mcp` → `samokat` → sign in.
- Codex: `codex mcp add samokat --url https://ai.samokat.ru/mcp`, then `codex mcp login samokat`.
- OpenCode: `opencode mcp add samokat --url https://ai.samokat.ru/mcp`, then `opencode mcp auth samokat`.
- [ChatGPT on the web](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt): Samokat lists Business and Enterprise. A workspace admin or owner (or an authorized Enterprise developer) opens **Plugins → + → Add custom MCP server**, enters the address below, selects OAuth, reviews the warning and creates the plugin. Install it and select it with `@` in a new chat. Mention it again for each new action, including order confirmation.

Address `https://ai.samokat.ru/mcp`; OAuth 2.1 (PKCE S256), Streamable HTTP, POST only, no API key. Sign-in opens Samokat's page; the person signs in and chooses what to allow. The assistant sees the card only as a bank and masked number; login, SMS code and full card data stay on Samokat's pages.

Samokat checks the client's identity using a Client ID Metadata Document URL. To request support for Ouroboros, write to **mcp@samokat.ru** or use the [feedback form](https://anketolog.ru/s/1079226/rMyCYcMO). Use only the selected client's own credentials.

## Access scopes

- `mcp.samokat.showcase:view` — products, addresses, payment methods.
- `mcp.samokat.address:update` — add, edit and select addresses.
- `mcp.samokat.cart:update` — view and change the cart.
- `mcp.samokat.cart:checkout` — orders, address comments, order status and cancel.

The person can untick boxes at sign-in. For checkout, keep `cart:update` and `showcase:view` too, so you can check the basket, address and payment method.

## Rules for the cart and orders

- The cart is shared with the app; every change is visible there. State item, quantity, sum.
- Consent for one item covers only that. Separate explicit consent to clear the cart, change an address, add an address comment or cancel an order. Leave other items alone.
- Cart, addresses, sums and order details go only to the confirmed owner in their private session. In a group give public help only; never look up someone's data by the initiator's name.
- Confirm the address each time ("Deliver here?"), even when only one address is saved.
- Order only after an explicit yes for this order: items and quantities, total, delivery and charges, exact address, payment method (bank and masked number), and that the linked card will be charged. In ChatGPT the person writes the confirmation themselves.
- Re-check the shown fields against the current cart right before checkout; if anything changed get a new yes; if you cannot re-check, do not order.
- On a timeout or unclear answer, stop. Check status by order ID if available. If the outcome is still unknown, ask the person to check the app. Repeating checkout could place a second order.
- Never ask for login, password, SMS code, cookie, full card number, CVV or 3-D Secure codes.
- To revoke access the server has a `logout` tool; asking the agent to disconnect revokes it per the page. Report only what the provider confirmed.

## Conditions

Samokat requires a Russian phone number and a card linked in the app. Connecting is free. Prices and delivery zones match the app. This beta supports up to three assistants per account; adding a fourth disconnects the least recently used one. Spasibo points, promo codes and order history are unavailable. To cancel before the handoff to the courier, use the assistant. After handoff, contact support in the app.

## A worked example

"Add bananas to the cart." In the person's own authorized client with `cart:update`: show the current cart privately, confirm the quantity, add the one item and report the change and new sum. Touch nothing else. If they then say "order it", show the full order and wait for an explicit yes before checkout.

## Source

[Samokat's page](https://ai.samokat.ru/): clients, commands, scopes, tools, security, limits and support. Checked 2026-12-17.
