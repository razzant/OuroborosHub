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

1. In **Settings → Extensions → MCP servers**, open **More: timeout, import, refresh**. Under **Import MCP servers**, click **Import**, paste the JSON and click **Preview**.
2. If Preview shows **Update**, rename `vkusvill-direct` in the JSON to an unused server ID and preview again. An update keeps saved headers. Select **Add (off)** and click **Apply 1**.
3. Open the new server and check that **Address** is `https://mcp.vkusvill.ru/mcp` and **Transport** is **Streamable HTTP**. Leave **HTTP headers** empty for public tools. Click **Test** to list tools. Turn on **Use this server** and the page-wide **Use MCP servers**. Both switches save immediately.
4. Try: “Find a syrniki recipe using VkusVill and compare two kinds of cottage cheese for it.” Use `vkusvill_recipes` with `сырники`, then `vkusvill_products_search` with `творог`. Search defaults to the house brand. To include other brands, set `vvonly` to `0` on the direct server.

For a cart link, give `vkusvill_cart_link_create` the product IDs from search and the quantities you want, for example `{"products":[{"id":12345,"q":2}]}`. The direct server accepts fractional quantities (`q` from 0.01 to 40). Check the product's unit first. Open the link in VkusVill to review the basket before checkout.

### Account tools

Order history, your favorite product, personal discounts and local stock require **OAuth 2.0 with PKCE** and a [registered VkusVill client](https://vkusvill.ru/oauth/registration/). Set a delivery address in your VkusVill account for local stock. See [VkusVill's MCP setup](https://mcp.vkusvill.ru/) for sign-in requirements.

## Use the installed extension

- `vkusvill_check` performs a sample public product search.
- `vkusvill_search` searches by keyword with sorting and pagination.
- `vkusvill_product` looks up a result by product ID for ingredients, nutrition, price and rating.
- `vkusvill_cart` creates a cart link for 1–100 product lines. Pass the numeric `id` from search as a string in `xml_id`. Set `quantity` to a whole number of pieces from 1 to 40, or omit it for one.

The extension uses VkusVill's public MCP endpoint.
