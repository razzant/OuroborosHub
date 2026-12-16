# Telegram Bot 0.15.2

A public Telegram bot connector for private-chat, group and channel places,
separate from the built-in owner-control Telegram bridge. It keeps incoming
events and outgoing delivery receipts in its durable inbox/outbox.

On an Ouroboros that offers it (`telegram_group_feed: 1`), groups can also talk
to Ouroboros through your own Telegram bot, with no second token, or through a
separate `TELEGRAM_PUBLIC_BOT_TOKEN` bot beside it. Your private chat with your
own bot stays with the built-in bridge. An older Ouroboros keeps the separate
bot exactly as before. See [Your own bot in groups](SKILL.md#your-own-bot-in-groups-0140).
If automatic grants are off, use **Skills → Grant access** after Update to confirm
the existing permissions for the new version; keep your tokens and connected groups.

The separate bot can repost messages it knows (it received them, or sent them itself) with Telegram's own
forward, files above a bot's 20 MiB download limit included, or copy them when asked: see
[Reposting](SKILL.md#reposting-0150). Telegram Bot 0.15.x needs Ouroboros 7.11.0 or newer.

The bot's own media post can get a new caption, or lose it, without a new post:
`telegram_operation` with `editMessageCaption`, see [Caption edits](SKILL.md#caption-edits-0151).

Private chats and groups the bot has seen are offered by name and numeric ID when you connect a Telegram place
(Consciousness, **Connect a place**, **Telegram**); each new place starts Silent
until you make it Active. See [Connecting groups](SKILL.md#connecting-groups-090).

On Hosts that offer Presence continuation version 2, messages sent while
Ouroboros is working on an answer reach that answer as context, a busy
conversation waits without holding up other chats, and the reply answers the
last message the answer took into account. See
[Timely conversations](SKILL.md#timely-conversations-080).

In the place's connector settings, add **Words to notice**, one word or phrase
per line. Matching is literal, case-insensitive, and requires non-word
boundaries on both sides. The list is empty by default. Choose **Words you
chose appear (connector setting)** under **What calls it here** on the place's
sheet to let matching events wake it. Silent places can wake but still hold
replies and writes; bot messages still require the bot wake choice.

A reaction on an album member is set by Telegram on the album's first non-deleted
message, and Telegram answers only True. Receipts therefore name the requested
message, and which member took the reaction stays unknown. A missing `album` field
does not prove that the message is outside an album. See
[Reactions](SKILL.md#reactions-0100).

Files up to Telegram's 20 MiB bot limit arrive staged, unchanged and never
transcribed; others say why, and stickers, polls or places arrive described. The
bot also sends video, audio, voice, GIFs and albums, and shows "typing…". See
[Incoming content](SKILL.md#incoming-content-0120).
The separate bot reads display dimensions from supported MP4 uploads, including videos in albums, without
converting the file or needing extra arguments. See [Outgoing media](SKILL.md#outgoing-media-and-typing-0120).

A send whose outcome is unknown, such as a lost answer or a restart during the
call, ends `uncertain` and is never made again. A file is copied when queued and
goes out as those bytes, streamed in pieces with the receipt showing the last
saved lower bound of local bytes written, not proof of delivery. See
[Sending once](SKILL.md#sending-once-0121) and
[File sends and transfer observations](SKILL.md#file-sends-and-transfer-observations-0130).

See [SKILL.md](SKILL.md#connector-settings-and-facts-063) for the fact rules,
setup, provider visibility and delivery behavior, and [CHANGELOG.md](CHANGELOG.md)
for release notes.

Offline tests from the Hub root:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q skills/telegram-bot/tests
```

The optional host intake tests run when the core checkout is on `PYTHONPATH`.
