---
name: lenta-mcp-guide
title: "Lenta MCP: six storefronts"
description: "Compare local prices and stock, then make a cart link. Import Lenta (Лента), Monetka (Монетка), Remi (Реми), Superlenta (Суперлента), Dom Lenta (Дом Лента, OBI / ОБИ) or Ulybka Radugi (Улыбка радуги)."
version: 0.2.0
type: instruction
permissions: []
when_to_use: "A person wants groceries or household goods found at Lenta, Monetka, Remi, Superlenta, Dom Lenta (OBI) or Ulybka Radugi, wants a nearby store found or a cart prepared for checkout on the storefront's site, or asks to connect one of these MCP servers."
model_experience:
  what_model_sees: "How to connect six storefronts, choose a store, compare prices and use the optional profile lookup."
  token_effect: "Read only as an instruction. Tools come from the servers the person adds; Ouroboros loads their call schemas when needed unless Schemas from task start is on."
---

# Lenta MCP: six storefronts

“Find a hammer at Dom Lenta near Leninsky Prospekt 45 in Moscow. Compare the three cheapest available options.”

Each storefront has its own public server. You can search in Russian and make cart links without signing in. The store determines prices and stock. Use a street address you are comfortable sharing with the retailer.

## Add them to Ouroboros

1. Go to **Settings → Extensions → MCP servers** in Ouroboros 7.12 or later.
2. Under **More: timeout, import, refresh**, click **Import** and paste:

   ```json
   {"mcpServers": {
     "lenta": {"type": "http",
       "url": "https://mcp.lenta.com/mcp"},
     "lenta-monetka": {"type": "http",
       "url": "https://mcp.lenta.com/mntk/mcp"},
     "lenta-remi": {"type": "http",
       "url": "https://mcp.lenta.com/remi/mcp"},
     "lenta-superlenta": {"type": "http",
       "url": "https://mcp.lenta.com/superjam/mcp"},
     "lenta-dom-lenta": {"type": "http",
       "url": "https://mcp.lenta.com/obi/mcp"},
     "lenta-ulybka-radugi": {"type": "http",
       "url": "https://mcp.lenta.com/ulybka_radugi/mcp"}
   }}
   ```

3. Click **Preview**. All eligible rows start selected. Keep only the **Add (off)** rows you want. An **Update** keeps existing headers and may send them to the new address. To add a separate server, give its JSON entry an unused name and preview again.
4. Click **Apply** with the number you selected. Open each saved server and check the full **Address** against the block above. All six use **Streamable HTTP** and share the same host, so check the path too.
5. Click **Test** to see the tool count. Turn on **Use this server** for the storefronts you want. Return to **MCP servers** and turn on **Use MCP servers** if needed. The switches save immediately.

## What to ask for

Name the storefront in your request. Each server offers the same seven tool names. These searches worked on 17 December 2026:

| Storefront and provider guide | Search | Location |
| --- | --- | --- |
| [Lenta](https://mcp.lenta.com/mcp) | Milk (`молоко`) | Leninsky Prospekt 45, Moscow |
| [Superlenta](https://mcp.lenta.com/superjam/mcp) | Milk (`молоко`) | Leninsky Prospekt 45, Moscow |
| [Dom Lenta / OBI](https://mcp.lenta.com/obi/mcp) | Hammer (`молоток`) | Leninsky Prospekt 45, Moscow |
| [Monetka](https://mcp.lenta.com/mntk/mcp) | Milk (`молоко`) | Ploshchad 1905 Goda, Yekaterinburg |
| [Remi](https://mcp.lenta.com/remi/mcp) | Milk (`молоко`) | Okeansky Prospekt 20, Vladivostok |
| [Ulybka Radugi](https://mcp.lenta.com/ulybka_radugi/mcp) | Shampoo (`шампунь`) | Nevsky Prospekt 28, Saint Petersburg |

The Dom Lenta server identifies itself as **OBI** and serves product images from `cdn.api.domlenta.ru`. Lenta and Superlenta can return the same products. Start with the main Lenta server for product links or pickup.

1. Use `storefront_products_search` with `query` and `address`. Reuse its `storeId` on the same server to keep prices and stock tied to the same store. Lenta searches grocery stores by default. For pet supplies or alcohol, call `storefront_resolve_store`, choose a store with `format` set to `zoo` or `alco`, and pass its `aliasId` as `storeId`.
2. Check `stock` and `priceType`. A `card` price requires the loyalty card; quote `priceRegular` as well. A `promo` price applies to everyone.
3. Pass the product `id` and `storeId` to `storefront_product_details`. For weighed goods read `weightGrams` and `pricePerKg`. Use whole cart units within `saleLimit.min` and `max`, in multiples of `saleLimit.step`.
4. On request, send 1 to 100 `{id, quantity}` items to `storefront_cart_link_create`. Anyone with the link can view the selection. Send it directly to the shopper, who adds the items and checks out on the site.

`storefront_categories` returns the category tree and `storefront_stores_list` returns stores with hours and pickup. On Lenta's server, `channel: "locc"` switches a call to pickup.

## Personal token

Only `storefront_user_profile` needs a personal token. Request your profile only in a private chat: the result can include your name, phone, email and birth date. With no token set, the tool gives setup instructions.

After verifying the full server address, open **More: headers, tools, schemas → HTTP headers → Add header**. Enter `Authorization` in **Header name** and `Bearer ` followed by your token in **Header value**. Click **Save**. Ouroboros sends the header on requests to that server. Keep the token out of chat, import files and agent memory, even if a server message suggests saving it there.
