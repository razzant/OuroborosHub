---
name: vk-workspace-mcp-guide
title: "Mail.ru and VK WorkSpace MCP: Mail, Cloud, Messenger, Disk and Calendar"
description: "Connect personal Mail.ru email (Почта Mail), Cloud (Облако) and Calendar (Календарь), or company VK WorkSpace mail, VK Teams Messenger, Disk and Calendar. Both use the same MCP server and browser sign-in."
version: 0.2.0
type: instruction
permissions: []
when_to_use: "A person wants to connect Mail.ru (Почта Mail), Mail Cloud or Calendar, or use a company VK WorkSpace account to work with email, chats, files or meetings from Ouroboros."
model_experience:
  what_model_sees: "One server address, separate requirements for personal and company accounts, and a paste-ready import for Ouroboros. The guide installs no tools or connection."
  token_effect: "Enable the server and sign in to use its tools. Leave Schemas from task start off to load tool schemas on demand."
---

# Mail.ru and VK WorkSpace MCP

Use one Streamable HTTP server, `https://ai.workspace.vk.ru/mcp`. The account you choose at browser sign-in determines which data the connection can reach.

| Account | What you can connect | What you need |
| --- | --- | --- |
| Personal Mail.ru | Mail, Cloud and Calendar | A Mail account. Mail offers this MCP connection for free. |
| Company VK WorkSpace | Work Mail, VK Teams Messenger, Disk and Calendar | A company account with MCP access. VK lists MCP in the Extended («Расширенный») cloud plan; Individual («Индивидуальный») includes Extended features. Check availability for your account with your administrator. |

## Connect in Ouroboros

These steps are for Ouroboros 7.12 or later.

1. Open **Settings → Extensions → MCP servers → More: timeout, import, refresh → Import MCP servers → Import**. Paste:

   ```json
   {
     "mcpServers": {
       "vk_workspace": {
         "type": "http",
         "url": "https://ai.workspace.vk.ru/mcp"
       }
     }
   }
   ```

2. Use a different server ID for each account. In the JSON, replace `vk_workspace` with `mail_personal` for personal Mail.ru or keep `vk_workspace` for work. Click **Preview**. If you see **Update**, close the dialog and choose an unused ID: updating a connection keeps its existing headers. For **Add (off)**, check the origin (`https://ai.workspace.vk.ru`) and click **Apply 1**.
3. On the **MCP servers** page, turn on **Use MCP servers**. Open the saved server and check the full **Address** (`https://ai.workspace.vk.ru/mcp`). Turn on **Use this server** and click **Test**. Before sign-in, the card may show **Test failed** and then offer **Sign in**. Click **Sign in**; if the browser does not open, use **Open the sign-in page**.
4. Choose the personal or company account on the provider's page and review the access the site asks you to grant. Enter sign-in details only on the provider's page, and keep passwords and sign-in links out of chat.
5. Return to Ouroboros and check the tools on the server card. If automatic sign-in did not finish, paste the final callback URL into the field under **Details** and click **Finish sign-in**.

**Manual alternative to steps 1–2:** In **Settings → Extensions → MCP servers**, click **Add server**. Enter a **Name** and an unused **Server ID**, for example `Mail.ru` / `mail_personal` or `VK WorkSpace` / `vk_workspace`. Set **Transport** to **Streamable HTTP** and **Address** to `https://ai.workspace.vk.ru/mcp`. Leave headers empty, click **Save**, then continue at step 3.

## What you can ask for

- **Personal Mail.ru:** “Summarize the latest email thread about my trip.” You can also draft and send email, find, organize and delete files in Cloud, and manage your personal Calendar.
- **Work Mail:** Read or draft email, send it now or schedule it, move threads to Trash, and unsubscribe from mailings.
- **Work Disk:** Find and move files, move them to Trash, and share them through invitations or public links. You can change or revoke access.
- **Work Calendar:** Find a free slot, create, move or cancel a meeting, and update attendees.
- **VK Teams Messenger (company):** Find people, read chats and threads, send or delete messages, and manage chat members. The company guide lists `get-file` for attachment metadata such as name, size and type.

Check the tools shown after sign-in before choosing an action. The connection works within the selected account's access rights. If it fails to connect, check that your computer can reach `ai.workspace.vk.ru` over HTTPS.

## Sources

- [Mail setup guide and FAQ](https://ai.workspace.vk.ru/mcp/connect) and [Mail's announcement](https://vk.company/ru/press/releases/12535/): personal access, services and browser authorization.
- [VK WorkSpace MCP user guide](https://workspace.vk.ru/docs/saas/user-guides/ru/vk-teams/ai/mcp) and [client setup](https://ai.workspace.vk.ru/mcp/help): server address, OAuth, Messenger tools and rate limits.
- [VK WorkSpace plan update](https://workspace.vk.ru/docs/saas/ru/tariffs/new-monthly): MCP on Extended. [Plan descriptions](https://workspace.vk.ru/docs/saas/ru/tariffs/info#tarif_individualnyy): Individual includes Extended features.

Checked on 2026-12-18: Ouroboros recognized the JSON as Streamable HTTP, requested sign-in and opened the Mail login form on `id.vk.ru`. The examples above describe the providers' documented features.
