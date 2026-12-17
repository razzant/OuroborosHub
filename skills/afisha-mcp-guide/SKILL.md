---
name: afisha-mcp-guide
title: "Afisha MCP: events, venues and restaurants"
description: "How to add Afisha's (Афиша) official MCP server to Ouroboros and plan a city evening: search events and restaurants, check the venue's city and the session time, and return the server's links. Search needs no account."
version: 0.1.0
type: instruction
permissions: []
when_to_use: "A person wants theatre, concerts, films, exhibitions or restaurants found for a city and date through Afisha (Афиша), an evening planned with a venue and a nearby restaurant, or asks to connect Afisha's MCP server."
model_experience:
  what_model_sees: "Server setup, a worked evening plan, and how to verify cities, showtimes, links and photo credits."
  token_effect: "Read only as an instruction. Tools come from the server the person adds; Ouroboros loads their call schemas when needed unless Schemas from task start is on."
---

# Afisha MCP

Ask Afisha (Афиша) to plan a night out: “Find a play in Moscow on Friday with tickets under 3,000 ₽ and a nearby restaurant for dinner afterwards.” Its public server works without an account. Follow the returned links to buy tickets on afisha.ru.

## Add it (Ouroboros 7.12 or later)

1. Open **Settings → Extensions → MCP servers**.
2. Open **More: timeout, import, refresh → Import MCP servers → Import** and paste:

   ```json
   {"mcpServers": {
     "afisha": {
       "type": "http",
       "url": "https://mcp.afisha.ru/v1/mcp"
     }
   }}
   ```

3. Click **Preview**. Choose **Add (off)**. If you see **Update**, reuse the existing connection if it already points to Afisha. Otherwise rename `afisha` in the JSON and preview again. An update keeps saved headers.
4. Click **Apply 1**. Open the saved server, check **Streamable HTTP** and the full **Address** `https://mcp.afisha.ru/v1/mcp`, then click **Test** to see the tool count.
5. Turn on **Use this server**. Return to **MCP servers** and turn on **Use MCP servers** if needed. Both switches save immediately.

## Theatre and dinner

1. Call `searchEventsAndRestaurants` with the city, date and `category: "performance"`. The budget filter applies to the starting ticket price. Check the price and availability for the actual session.
2. Pass `creationId` to `getEventById` for duration and age restrictions. Use `placeId` with `getPlaceById` to check the address. A search for Moscow can also return venues in Lobnya and Shchyolkovo.
3. Use `getScheduleDates` to find available days and `getSchedule` for the chosen day. Confirm the session is at the selected venue.
4. Search again with `category: "restaurant"`. Check the location and opening hours against the end of the show. Share both links.

## Rules

- **City.** The default is Moscow; pass the city the person means and verify the venue's city before recommending.
- **Search.** Use the text filter in `searchEventsAndRestaurants` for titles. For free-text discovery, people, articles and collections, start with `searchAfishaContent` and look up schedules separately.
- **Started sessions.** Skip sessions marked `isStarted` in the schedule. Compare `utcDateTime` with now and show `dateTime` in the venue's local time.
- **Links and photos.** Use `sourceUrlEmbed` (named link) and `photo.embed` (image with copyright caption) verbatim when present. Preserve every query parameter in `sourceUrl` and keep the attribution with the image.
- **Empty results** come with a reason; widen the dates or query instead of repeating the call.
- **Schedule.** `getScheduleDates` defaults to seven days and accepts ranges of up to 365 days within a one-year horizon. `getSchedule` takes one date and returns up to 500 sessions per page. Follow `nextOffset` when `hasMore` is true.

## Source

[Afisha MCP](https://mcp.afisha.ru/) and the server's tool listing, checked 2026-12-17.
