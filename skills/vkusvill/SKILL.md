---
name: vkusvill
title: "VkusVill: grocery search, recipes and direct MCP"
description: >-
  Connect VkusVill (ВкусВилл) directly for grocery search, recipes (рецепты),
  barcode lookup, store search and cart links. The public MCP needs no sign-in.
  Keep the extension for existing grocery search, product details and cart workflows.
version: "1.0.2"
type: extension
runtime: python3
entry: plugin.py
plugin_api: "2.0"
timeout_sec: 60
permissions:
  - net
  - tool
tools:
  - name: vkusvill_check
    description: "Check the VkusVill connection with a sample search."
  - name: vkusvill_search
    description: "Find VkusVill groceries by keyword and get their prices, ratings and IDs."
  - name: vkusvill_product
    description: "Look up a VkusVill product by ID for ingredients, nutrition, price and rating."
  - name: vkusvill_cart
    description: "Build a VkusVill cart link from the IDs returned by product search."
trigger: "The user wants to find VkusVill groceries, check ingredients or prices, or get a cart link."
when_to_use: >-
  Choose the direct MCP for new connections, recipes, barcode lookup and store search.
  Keep the extension for existing product and cart workflows.
---

# VkusVill: grocery search, recipes and direct MCP

**For a new connection, use the direct MCP.** Its public tools cover groceries, recipes, barcode lookup, similar products, discounts, store hours and cart links. Connect in Settings without installing the extension.

## Connect VkusVill MCP without installing the extension

```json
{
  "mcpServers": {
    "vkusvill-direct": {
      "type": "http",
      "url": "https://mcp.vkusvill.ru/mcp"
    }
  }
}
```

1. In Ouroboros 7.12 or later, open **Settings → Extensions → MCP servers**. If you already have an entry for `https://mcp.vkusvill.ru/mcp`, open it and go to step 3.
2. Open **More: timeout, import, refresh**. Under **Import MCP servers**, click **Import**, paste the JSON and click **Preview**. If you see **Update**, rename `vkusvill-direct` in the JSON and preview again. An update keeps saved headers. Select **Add (off)** and click **Apply 1**.
3. Open the server. Verify the full **Address** against the JSON and the **Streamable HTTP** transport. Leave **HTTP headers** empty for public tools. Click **Test** to see the tool count. Turn on **Use this server**, return to the server list and turn on **Use MCP servers** if needed.
4. Try “Find a syrniki recipe on VkusVill and compare two kinds of cottage cheese for it.” Use `vkusvill_recipes` with `сырники`, then `vkusvill_products_search` with `творог`. Search defaults to the house brand; set `vvonly` to `0` to include other brands.

For a cart link, call `vkusvill_cart_link_create` using the `id` and `unit` from product search. If the unit is missing, search with `mode: "custom"` and `fields: ["id", "name", "unit", "weight"]`. Pass `q` from 0.01 to 40 in the product's unit. For 350 g of bananas sold by the kilogram, use `{"products":[{"id":12345,"q":0.35}]}` with the actual product ID. For “two bananas”, ask what weight the shopper wants. The shopper can review the basket in VkusVill before checkout.

### Account tools

Order history, your favorite product, personal discounts and local stock require [VkusVill sign-in](https://mcp.vkusvill.ru/) (OAuth with PKCE). Set a delivery address in VkusVill for local stock.

If an account call returns HTTP 401 and Ouroboros offers **Sign in**, click it. If prompted to [register a client](https://vkusvill.ru/oauth/registration/), use the return address shown by Ouroboros. Under **Details** on the server's Settings page, enter the **Client ID** and **Client secret** and choose **Sign in** again. Keep the secret out of chat.

## Use the installed extension

- `vkusvill_check` performs a sample public product search.
- `vkusvill_search` searches by keyword with sorting and pagination.
- `vkusvill_product` looks up a result by product ID for ingredients, nutrition, price and rating.
- `vkusvill_cart` creates a cart link for 1–100 product lines. Pass the numeric `id` from search as a string in `xml_id`. Set `quantity` to a number from 0.01 to 40 in the product's unit, for example `0.35` for 350 g sold by the kilogram. Omitting it uses 1 in that unit. Check the unit and use an explicit quantity for weighted items.

The extension uses VkusVill's public MCP endpoint.
