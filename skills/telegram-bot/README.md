# Telegram Bot 0.21.2

A public Telegram bot connector for private-chat, group and channel places,
separate from the built-in owner-control Telegram bridge. It keeps incoming
events and outgoing delivery receipts in its durable inbox/outbox.

On an Ouroboros that offers it (`telegram_group_feed: 1`), groups can also talk
to Ouroboros through your own Telegram bot, with no second token, or through a
separate `TELEGRAM_PUBLIC_BOT_TOKEN` bot beside it. Your private chat with your
own bot stays with the built-in bridge. See [Your own bot in groups](SKILL.md#your-own-bot-in-groups-0140).
This release needs Ouroboros 7.11.0 or newer. If automatic grants are off, use
**Skills → Grant access** after each **Update**. See [Earlier upgrades](SKILL.md#earlier-upgrades)
for rollout checks when coming from 0.13.0 or 0.13.1.

## Let only selected people reach Ouroboros

Open the **telegram-bot** settings in **Extensions**. Under **Whose messages to
accept**, choose **Only the people listed below**, enter one numeric Telegram
user ID per line (including yours), then **Save allowed senders**. Check the
saved list before opening a group to the connector. The same
list covers DMs and groups across the extension, including the owner's group
feed. Place rules still govern replies, and group replies are visible to the
group. See [Sender filter](SKILL.md#sender-filter-0160) for what is admitted
and how queued replies are handled. Read [Earlier upgrades](SKILL.md#earlier-upgrades)
before rolling back to a version earlier than 0.16.0: those versions do not enforce a saved list.

## When Ouroboros stops hearing somebody

Ouroboros itself can stop hearing a person in their private chat with the separate bot, but not an account you confirmed
as yours for this bot. One line in Main tells you who and why (on an older Ouroboros only the settings do). In the
connector's settings, **People Ouroboros stopped hearing** lists them, and **Hear again** brings one back; what they wrote
meanwhile is gone. See [Not hearing a person](SKILL.md#not-hearing-a-person-0210).

## Using the connector

Send a Telegram article to a connected chat and Ouroboros can read its text and stage its embedded media,
such as the photos in a recipe. When you quote a passage in a reply, Ouroboros sees the quote too.
**Words to notice** checks the article's quotable text, including formula source and link labels. A word found
only in a link's destination doesn't count. See [Telegram articles](SKILL.md#telegram-articles-0170) for limits.

The separate bot can repost messages it knows (it received them, or sent them itself) with Telegram's own
forward, files above a bot's 20 MiB download limit included, or copy them when asked: see
[Reposting](SKILL.md#reposting-0150).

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
replies and writes; admitted bot messages still require the bot wake choice.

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

A send answers with what became of its message when that is known within ten seconds; on a
compatible Ouroboros a message that fails later goes back to the work that sent it. See
[What a send answers](SKILL.md#what-a-send-answers-0180).
A send whose connection broke off before the request was complete is tried
again, up to five attempts in all. One whose outcome is unknown, such as a lost
answer or a restart during the call, ends `uncertain` and is never made again. A
file is copied when queued and goes out as those bytes, streamed in pieces with
the receipt showing the last saved lower bound of local bytes written, not proof
of delivery. See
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
