---
name: telegram-bot
description: Durable Telegram transport for generic Ouroboros presences, with exact actor and conversation
  provenance, media staging, and provider receipts.
version: 0.21.2
type: extension
plugin_api: '2.5'
runtime: python3
entry: plugin.py
permissions:
- net
- fs
- read_settings
- supervised_task
- route
- widget
- tool
- presence
- notify_owner
env_from_settings:
- TELEGRAM_PUBLIC_BOT_TOKEN
timeout_sec: 60
when_to_use: The owner wants Ouroboros in Telegram as a labelled bot (private chats people open with it,
  groups and channels it is added to), either through its own standalone bot token or through an explicitly
  connected group-only feed from the native owner-control Telegram bridge (or both concurrently when they
  are distinct bots). For a dedicated ordinary account use the telegram-user-session connector instead.
ui_tab:
  tab_id: transport
  title: Telegram Transport
  icon: message
  render:
    kind: module
    entry: widget.js
    appearance: host
    start: auto
    span: 1
tools:
- name: telegram_send
  effect: message
  owner_dm: true
  target: [account_id, chat_id]
  conversation: chat_id
  thread: topic_id
  description: Queue a proactive Telegram text, photo, document, video, audio, voice, animation or album for durable delivery, and answer with its outcome when that is known within ten seconds.
- name: telegram_forward
  effect: message
  target: [account_id, chat_id]
  conversation: chat_id
  thread: topic_id
  touches:
  - {conversation: from_chat_id, account: account_id, thread: from_topic_id, effect: read}
  description: Repost exact messages the separate bot knows, by Telegram's forward (or a copy when asked), with durable receipts.
- name: telegram_moderate
  effect: write
  target: [account_id, chat_id]
  conversation: chat_id
  message: message_id
  description: Queue exact-message deletion or member restriction, ban, or unban with durable receipts.
- name: telegram_operation
  effect: write
  target: [account_id, chat_id]
  conversation: chat_id
  thread: topic_id
  sends:
    when:
      method: [editMessageText, editMessageCaption]
    target: [account_id, chat_id]
    conversation: chat_id
    thread: topic_id
    text: text
  description: Queue an edit of this bot's own message's text or media caption, or set or clear its reaction on a reachable message, with durable receipts.
- name: telegram_react
  effect: gesture
  target: [account_id, chat_id]
  conversation: chat_id
  thread: topic_id
  message: message_id
  description: Set or clear this bot's reaction on an exact Telegram message; a gesture, not speech.
- name: telegram_typing
  effect: write
  target: [account_id, chat_id]
  conversation: chat_id
  thread: topic_id
  description: Ask for "typing…" in this turn's own chat while actually preparing a reply; a request, not speech, no receipt.
- name: telegram_stop_hearing
  effect: write
  target: [account_id, chat_id]
  conversation: chat_id
  description: Stop receiving the private messages of the one person whose message woke this turn. It can name nobody else, sends nothing to anyone, and leaves one line for the owner in Main, who can undo it.
- name: telegram_hear_again
  effect: write
  target: [account_id, chat_id]
  conversation: chat_id
  description: Receive a person's private messages again after telegram_stop_hearing. It sends nothing to anyone.
- name: telegram_not_heard
  effect: read
  target: []
  description: List the people whose private messages are not received after telegram_stop_hearing, with the reason and the term.
- name: telegram_receipt
  effect: read
  target: []
  description: Inspect delivery state, provider receipts and a file send's newest transfer observation for a queued Telegram operation.
icon: ui/icon.svg
contributes:
  - id: place
    provides: place
    label: Telegram
    destination: vendor:Telegram
    scope: account
    source: {route: status, refresh_s: 15}
    icon: ui/icon.svg
    settings: transport
    facts:
      - any_message
      - direct_message
      - mention
      - reply_to_me
      - from_bot
      - {id: signal.words, label: "Words you chose appear (connector setting)"}
    wakes: [direct_message, mention, reply_to_me]
---

# Telegram Bot Presence Transport

This extension owns Telegram provider custody. It is deliberately separate from
the bundled owner-control Telegram bridge.

It provides:

- exact Telegram actor, chat, topic, message, reply, and attachment provenance;
- an optional [sender allowlist](#sender-filter-0160) checked before messages reach Ouroboros;
- a SQLite inbox/outbox with stable event ids, leases, deduplication, bounded
  delivery retries, terminal failure state, and an offset committed in the same
  transaction as each accepted update; leases left by a stopped runtime return
  to their queues when the runtime starts again, with attempts unchanged (this
  assumes one runtime per state dir: a reload that overlaps a still-running
  runtime can submit an event to the Host again or repeat a legacy text edit or moderation,
  as a lease expiry would, only sooner; a send, caption edit or reaction whose call may have
  started ends `uncertain` instead, and once a send row is claimed again the
  earlier attempt writes nothing more to it, whether it is cancelled, held,
  failing or late with Telegram's answer, whose message ids are only logged);
- inbound file staging through Telegram `getFile` and plain descriptions of other content;
- outbound text, photo, document, video, audio, voice, animation and album sends with durable receipts; a send
  whose outcome is unknown is never made again, and a file goes out as the bytes it had when queued
  ([Sending once](#sending-once-0121)); the tool answers with what became of its message
  ([What a send answers](#what-a-send-answers-0180));
- a live observation of each file upload's progress in the row's receipt, from connecting to Telegram's answer
  ([File sends and transfer observations](#file-sends-and-transfer-observations-0130));
- a namespaced `telegram_send` tool for proactive delivery to exact numeric chat,
  topic, and message ids, and `telegram_typing` for a turn's "typing…";
- `telegram_stop_hearing`, with which Ouroboros itself stops hearing one person in their private chat, and the way
  back ([Not hearing a person](#not-hearing-a-person-0210));
- `telegram_forward`, which reposts exact messages the separate bot knows through Telegram itself, including
  allowed media above its download limit ([Reposting](#reposting-0150)); `telegram_operation` with `editMessageCaption`
  changes or removes the caption of the bot's own media post in place ([Caption edits](#caption-edits-0151));
- a bounded poller and fixed worker set; and
- an operational Widget showing provider and custody state.

The payload does not call the owner `/chat/inject` path, allocate synthetic
internal chats, interpret owner commands, or create prompt envelopes. It uses
the reviewed `presence` Host permission, and `notify_owner` for one line in Main
([Not hearing a person](#not-hearing-a-person-0210)). Connect a Telegram place with the
bot account ID, or one chat at a time (see
[Connecting groups](#connecting-groups-090)). On hosts advertising `places_version >= 1`, private chats,
groups and channels are captured without a binding ID. A private chat carries
the `direct_message` fact; the person opened that chat with the bot, and the
bot cannot open one first (Telegram refuses it). Suggested wakes are direct
messages, explicit mentions and replies to the bot. Provider facts come from
Telegram entities, chat type and reply identities; the optional `signal.words`
comes from the connector's word setting. Other bots carry `from_bot`; own bot
echoes are ignored. Owner identity is the numeric Telegram ID the owner confirms
in the Places sheet; a private chat with this bot grants no owner authority by
itself. The owner-control chat remains the built-in Telegram bridge with its own
bot token; groups can also use that bot ([Your own bot in groups](#your-own-bot-in-groups-0140)).

The Bot API has no method for reading earlier chat history. This connector
receives only updates delivered while it runs (Telegram keeps undelivered
updates for about a day) and offers no history import. A dedicated ordinary
account (the `telegram-user-session` connector) is the option that can read
history the account can see.

Older hosts retain the previous event filtering and receive the already-saved
`binding_id` from local settings. Deferred references, offsets, staged files and
delivery identities survive the upgrade. Before each outgoing message part or
mutation the worker re-reads the place of its chat or forum topic, including a private chat's place.
Silent/Paused or an unavailable lookup holds the queued bytes and receipts
without consuming retries; Active resumes, and an unavailable lookup clears once
Ouroboros answers. When Ouroboros refuses the skill itself (its grant,
enablement, review or token), the hold lasts until its access is fixed in Skills.

Messages, edits and reactions: [Incoming content (0.12.0)](#incoming-content-0120). Reaction updates require the bot to be an administrator
in the chat and an explicit Bot API `allowed_updates` subscription; Telegram
does not deliver bot-authored reactions as user reactions. See
[Reactions](#reactions-0100).

## Incoming content (0.12.0)

An admitted message becomes an event. `event.text` carries the sender's words or caption,
including the plain text of a [Telegram article](#telegram-articles-0170).
Files are `message.attachments` records (`kind`, `file_id`, `file_name`, `mime_type`, `file_size`, 0 if
unknown, `duration_sec` for sound and video): photo, document, voice, audio, video, video_note and animation
(a GIF, not also as a document), captioned or not, downloaded unchanged and staged; nothing is cut,
converted or transcribed. A fetched record says `status: staged`. One that did not arrive keeps its `file_id`,
and `note` says why in one factual sentence:

- `too_large`: declared above the 20 MiB the Bot API serves a bot (the configured server's limit), or
  `getFile` answered "file is too big". Never fetched.
- `failed`: `getFile` answered that the file_id cannot be read, or a failure that may pass kept recurring.
- `unsupported`: reserved for a declared file this connector does not fetch.

Only staged files reach the Host's attachment manifest. Telegram's description decides, not its status code:
the generic 400 "wrong file_id or the file is temporarily unavailable" usually passes and is retried, like a
5xx, a lost or cut-off answer or an expired link, while the event stays first in its chat. A failure counts only
when Telegram answered without serving the file, or no whole answer came while getUpdates answered; a flood wait
(429: the event asks nothing more until it passes), a refused token or a network that is down counts nothing, so
a sleeping Mac fails no file. After 6 counted failures and 30 minutes since the first, the record ends `failed`
and the chat moves on. Settled records and fetched files are kept, so a retry, a Host's too, submits the same
event and asks Telegram only about the rest.

Other message content is described in `message.non_text`: `[{"kind", "description"}]`, up to
4000 characters: sticker (emoji and set; not fetched), poll, location, venue, contact, dice, story, paid_media
(paid files Telegram gives are attachments), game, invoice, giveaway, checklist, and `other` for a live photo
(its photo is an attachment), shared users or chats and web app data. A live location's later positions are edits
that only refresh its description for reposts. `forward_origin`, `is_automatic_forward`, `quote` and
`reply_to_message` stay separate from the current message text. An album member keeps `media_group_id` and a
1-based `media_group_position` counted from the members this bot retained (one update each, in message order,
even across getUpdates batches).

Voice and audio keep a suffix the Host recognizes (`.ogg` for voice) and are not transcribed here. Nothing
but text can be a mention or a word signal. Storage: admitted files are staged before the Host decides attention,
up to 20 MiB each in this skill's staging folder until the Host takes the event, and the Host keeps its own
copy with the event whether or not it wakes a turn.

### Telegram articles (0.17.0)

When Telegram sends a `rich_message`, the connector sets `message.is_rich_message: true`. Its plain,
quotable text goes in `event.text` or, for a replied-to article, `message.reply_to_message.text`. It joins
nonempty fields in Telegram's quote order with one line feed between them, preserving line breaks inside
each field. It adds no Markdown or list markers that would shift Telegram's UTF-16 quote positions.
`TextQuote.rich_texts` supplies plain text when `message.quote.text` is empty. Telegram calls the position
approximate. For a manual quote an `article_quote` entry in `message.non_text` can give the line number and
say whether the words occur at the reported position or are the nearest match. Equidistant matches stay
unresolved. `rich_text_incomplete: true` on `message`, `message.reply_to_message` or `message.quote` means
the corresponding text may be incomplete; the connector then omits any location based on that text.

Link labels stay in the text. Their destinations are stored separately in `message.entities` as `text_link`
entries with UTF-16 offsets and lengths. `signal.words` searches the same quotable text, including the source
of formulas: `alpha` matches `\alpha` even if the client displays α. A `mention` requires an actual Telegram
mention of the bot. Changing the target of a mention changes the repost revision even if its label
stays the same. Compact `message.non_text` entries describe tables, checkbox states, maps (`map`), buttons
and other structure, and flag incomplete extraction. Button rows, list labels and dividers are outside the
quotable text. Thinking blocks are skipped. Inline styling such as strikethrough is flattened. If only the
styling changes within the same edit timestamp, the repost preview may look unchanged and a queued repost
can still go through. Check the original in Telegram when the styling matters.

Embedded photos, videos, animations, audio, voice messages and documents are queued in article order,
including inside collages and slideshows, under the usual attachment rules. Media from replied-to or
quoted messages stays as metadata. Parsing is limited to 32,768 text characters before joining, 500 blocks (including
list items and table rows), 16 levels of nesting, 20 table columns and 50 embedded attachments per article.
The [sender filter](#sender-filter-0160) runs before fetching; on the cloud Bot API, staging up to 50 files
of up to 20 MiB each can temporarily use 1,000 MiB before the Host makes its own copy. Large batches may
hold up the rest of the conversation while they download. The connector renews its claim during long
downloads and before handing the event to the Host. The owner bot's group feed requests smaller pages if a
Host response exceeds 2 MiB. If even a single update exceeds that limit, intake stops at its offset and retries.
Let pending downloads finish before switching the separate bot to a different bot account: the new bot
may reject the old bot's file IDs, leaving those attachments marked `failed`.

To share an existing article, use the separate bot's [Reposting](#reposting-0150) flow. Allow room for the
source description in both the preview and the confirmation. For example, a test article with 32,768 ASCII
characters and 50 photos needed about 37 KB of compact JSON for the source alone. A dense table with 499 rows
and 20 three-letter cells per row took about 50 KB. Empty and multiline cells require more layout detail:
499 rows with one empty cell and 19 single letters each took about 114 KB. Compose new articles in Telegram.

## Outgoing media and typing (0.12.0)

`telegram_send` takes `kind` `message`, `photo`, `document`, `video`, `audio`, `voice` (OGG/Opus, MP3 or
M4A), `animation` or `album`: `items` of 2 to 10 files, photos with videos, audio or documents only with their
own kind. The album's `caption` (or `text`) goes on the first item. The limits are 10 MB
per photo, 50 MB per other file and 1024 UTF-16 units per rendered caption. A refusal is typed (`code`
`file_too_large`, `caption_too_long`, `text_blank`, `voice_format`, `album_size`, `album_item`, `album_kind`, `album_mixed`,
`album_caption`, `file_missing`, and since 0.12.1 `file_copy_failed`) and queues nothing. An album is one outbox
row and one `sendMediaGroup` call; each message returned gets its own receipt entry, `/presence/delivery` report
(`part_id` 0, 1, …) and own-message record. Retries and `request_id` deduplication are the outbox's. Once
Telegram answers ok, the album is never sent again: fewer or more messages than items, an entry without a
`message_id`, or no list, ends the row `uncertain` with the messages returned in its receipt's
`confirmed_messages`, as for any send not delivered. Each entry keeps its place in the answer, so a message is
reported for its own item.

Since 0.15.2 the separate bot automatically supplies display width and height for MP4 uploads (`kind: video`,
alone or in an album). It reads the single enabled video track's display size and right-angle rotation from the
verified queue copy without converting the file. It omits both fields if the metadata is missing, ambiguous,
unsupported or exceeds Telegram's 10,000 pixels per side. The owner's group-feed relay is unchanged.
To check the result, compare `video.width` and `video.height` on the message in `telegram_receipt` with the
expected display size. Thumbnail and playback sizes can differ. A mismatch does not authorize a second send.

`telegram_typing` records a request for "typing…" in the calling turn's own chat or forum topic, never a
reply chain, when the model is actually preparing a reply there, and answers `typing: requested`. It is not
speech: no outbox row, receipt or delivery report. The runtime renews `sendChatAction` about every 4.5 seconds,
once per conversation however many turns asked, while the turn is live by this transport's records (its
`/presence/turn` request open or its work reference observed), reading the place before every showing. It ends
at this bot's first message delivered there, even one queued earlier, at turn end, after 2 minutes, when the
place may not act (Silent, Paused or unread), or at any Telegram refusal, including 429, never retried; the
first three are checked again just before each call. The model may ask again after an intermediate message. A
restart discards requests. Turns that do not ask show nothing; no Host capability is needed.

Large files: `too_large` or `failed` means the file did not reach the model. As the registered `telegram_send`
description says, ask the sender for a download link only in the source conversation and only for the people
who already had the file. Never ask them to publish private or work files openly or pass the file or link outside
that audience; if the sender cannot share it that way, say so and leave it there. The tool description gives fetch
recipes for Yandex.Disk, Google Drive (confirm token over 100 MB) and Dropbox (`dl=1`). No own Bot API server runs.

If the original Telegram message is already public and its repost to the exact destination was explicitly requested,
use `telegram_forward`. Telegram forwards the message itself without the model reading, downloading or uploading
the file or obtaining a link. Source and destination permissions and Telegram's content protection still apply;
private messages have no automatic permission for that transfer.

## Sending once (0.12.1)

Each text chunk, file or album of a send is one Telegram call. Just before the call the outbox stores in the row
that this call has started, and it removes that record only in the commit that keeps Telegram's accepted message,
or once it is known that Telegram did nothing. A call therefore ends in one of four ways:

| Outcome | Row | Next |
| --- | --- | --- |
| Telegram accepted the message: its answer names the message's `message_id` (an album's, one per item) | its part is `delivered` and reported | the next chunk; after the last, the row is `delivered` |
| Telegram refused it: the request is wrong (400, after the one plain retry of HTML) or the bot may not (403) | ends `failed` at once (0.18.0) | nothing is tried again; earlier chunks stay delivered, and the conversation's next row proceeds |
| Telegram answered that it did nothing now (401, 404, 429), a proxy's page answered a text with 400 or 403 in its place, or Telegram provably never had the whole request: the upload could not be built from its file, or, with the separate bot, the connection failed or broke off before the request's last byte left (0.21.1) | stays queued | the bounded retry may make the call again; after five attempts the row ends `failed` |
| Anything else: a lost, cut or unreadable answer, an ok that names no message, a timeout or reset while its answer was awaited, a 5xx or another code, a crash, restart, cancel or expired lease while the call was open, or Telegram's yes that could not be stored | ends `uncertain` | this call is never made again, by a retry, a restart or an upgrade, and the row's later chunks are not sent; the conversation's next row proceeds |

Telegram acts only on a whole request, so a send that broke off while it was being written can't arrive twice.

A claim reads the row's own record first. A row whose every part Telegram confirmed finishes `delivered` from its
stored receipts, as they were reported, and a row with a call left open ends `uncertain`, both without a token,
`getMe`, Host or place read. A confirmed row is never ended `failed`: if marking it delivered fails, it finishes
from its record at once or at the next claim, and while the store cannot be read it only waits.

An uncertain row keeps its confirmed chunks or album messages in the receipt's `confirmed_messages` (`parts` says how
many a long text has), and a Host with delivery history gets each confirmed part as `delivered` and one `status`
report `uncertain` with `confirmed_parts`. Both count only answers that name their `message_id`; an answer an earlier
version stored without one stays in the row as it was kept and is shown apart in the receipt's
`answers_without_message_id`.
Telegram takes no idempotency key for a send, so the transport cannot learn whether the open call reached the chat;
sending anything again is a new decision with a new `request_id`. No exactly-once delivery is claimed. Edits,
reactions and moderation keep their own handling ([Reactions](#reactions-0100),
[Configured room](#configured-room-and-selected-actions)).

A file is fixed when it is queued. `telegram_send` copies it unchanged, under its own name (which Telegram shows
for a document), into this skill's `outbox_files` folder, readable by this account only, and records the copy's
SHA-256, size and source path in the row. The row sends that copy and checks it against the record before each
call; a copy that changed or went missing is never sent, and after the bounded retries the row ends `failed`.
Changing or removing the source after the call changes nothing, and a repeated `request_id` keeps the first copy.
The copy stays with the row's custody history whatever its end, so an uncertain send keeps the exact bytes it may
have delivered. Nothing removes these copies automatically; their size counts toward this skill's state.
`telegram_receipt` names them in `files` (`file_name`, `source_path`, `copy_path`, `sha256`, `size_bytes`). A file
that cannot be copied is refused with `file_copy_failed`, and nothing is queued. Rows queued before 0.12.1 name
only a path: [Earlier upgrades](#earlier-upgrades).

## What a send answers (0.18.0)

`telegram_send` and `telegram_forward` wait up to ten seconds for their message and answer with what became of it.
In a live call they do not wait.

| `state` | Meaning |
| --- | --- |
| `delivered` | Telegram accepted it. `confirmed_message_ids` names the new messages. |
| `failed`, `ok: false` | It did not arrive, for the reason in `error`, and is not tried again. A corrected message needs a new `request_id`. |
| `uncertain`, `ok: false` | Nobody can tell: it may already have reached the person. Nothing is sent again. |
| `queued`, or `held` with the `reason` | Still open, and it goes out by itself when it can: a file is uploading, the connection broke off and it is tried again, an earlier message of that chat and topic is not finished, the place is Silent or Paused, or the bot is not ready. |
| `saved` | The message is saved, but whether it is still open or has ended could not be read just then. |

`note` stands right after `state`. Of a long text it says how many parts Telegram confirmed, if only some;
`confirmed_message_ids` names them. For an open message it says how its end becomes known. On an Ouroboros whose
`/identity` says `presence_undelivered_return: 1`, a message that then fails or ends `uncertain` comes back to the
work that sent it: to the work itself while it runs, later to its room or its result. A delivered one is not
announced. Everywhere else, and for a message that has not met its bot yet (it could still end without a report),
`note` gives the `telegram_receipt` call that reads it.

`in_this_chat` (0.20.0) is there when something else goes on in the chat the message went to: messages that are not
settled yet, with the time the oldest came, or a turn begun by one of them that has not reported its end. A turn may then
still write to the same person. Other work of Ouroboros cannot see this connector's queue, and wrote to people whose own
turn was still to come. The chat's own turn is not told, because later messages reach it, and nothing is said before
Telegram has confirmed which bot this is.

For new sends, `telegram_send` refuses text or captions that render blank (`text_blank`) before copying files.
Give links a visible label, use `markdown: false` for literal text, or omit the caption. Format controls and
variation selectors alone are blank. An automatic `message` of spaces or a reply that renders blank ends
`failed`. A `deferred` result with only whitespace has no early reply. `silent` queues nothing.
Older receipts marked delivered with zero messages also show `failed`.

Repeating a `telegram_send` request ID returns the saved outcome, even for an older blank caption.
A different chat or topic gives `request_id_conflict`. With an explicit `account_id` or a reply bound to the
turn's bot, the saved request or its receipt must identify that bot. Otherwise the same conflict applies.
An unbound call can still read an unnamed send after the separate bot changes. A held attempt does not
pin that send. If another bot delivers the first part, its account appears in the delivery report.
Ouroboros identifies a message by bot and ID. Two bots in different roles can use the same ID,
but a match for the same bot in its other role blocks reuse. An unreadable history in that role
still allows a new request to queue. Before changing the bot on a saved report, the worker retries
the check without sending. If the history stays unreadable through the usual attempt limit, the
worker reports `failed` under the original bot and ID and moves on to the next message in that chat.

A file is checked before the saved message is looked up, so when the original has moved, the repeated call is refused
with `file_missing`; `telegram_receipt` still reads that message.

The row of a message that was open when the tool answered is marked. If it ends `failed` or `uncertain`, its report is
written with the mark in the same commit: `message.answered: true`, the cause in `message.error` and, in `text`, the
words that did not arrive (of a repost only a copy's new caption, never its senders' words). An end the tool answered
itself is never marked. The promise is read from the row, which keeps what `/identity` advertised when the message met
its bot. The skill keeps that answer of `/identity` until it restarts, so after a rollback of Ouroboros it must restart
to stop promising.

**Upgrade.** The outbox gains the column `answered`, 0 for every earlier row. After a rollback 0.17.1 queues and sends
from the same file and ignores the column, so a message it ends does not come back by itself; a report already written
keeps its mark.

## File sends and transfer observations (0.13.0)

A file or album send streams its multipart body from disk instead of reading it whole into memory.
Framing and each file's open size fix the request's `Content-Length` before any connection, and the
body is written in fixed-size pieces. The socket timeout applies to each body write and to inactivity
while reading the reply, not to the whole upload or reply. Streaming preserves the file bytes and
multipart framing for a given set of fields. If a file ends before its declared size, the request
stops mid-body, and the send is tried again like any other that broke off
([Sending once](#sending-once-0121)).

While a file request runs, its row keeps this process's newest observation, shown as `transfer` in
`telegram_receipt` and written only while this attempt holds the row: `attempt`, `request` (1, or 2
for the plain-caption retry after Telegram refused the first request's HTML), `phase` — `connecting`,
`uploading` or `awaiting_response` — `file_bytes_written` of `file_bytes_total` (the last saved lower
bound of completed local file writes, framing not counted: an interrupted socket write may have emitted
part of an uncounted piece, and completed writes may not be saved yet), `started_at` and `updated_at`.
The worker tries to save phase changes and the request's end at once, and progress between them at most
about once a second. Each save keeps the row's lease.
`ended_at` and `answer` (`ok`, `none`, or `refused` with Telegram's `error_code`) appear only if the
worker saved an end observation. A row that ends `uncertain` after cancellation can keep its last phase
and byte count without either field. If nothing was saved there is no `transfer` field, and no progress
is inferred for old attempts. Stopping this attempt is local and checked before the next
piece write; displacement by another claim is known only when the next observation is saved, so a
request already running may write further pieces until then. `queued_at` in the receipt says when the
row was queued.
Re-reading `telegram_receipt` for the same `request_id` during the upload and after it shows the
phase, the saved bytes and the answer move. The saved bytes are local, never proof that Telegram has
them: `file_bytes_written` reaching its total is not delivery — the row's state and Telegram's answer
decide ([Sending once](#sending-once-0121)).

A file send accepts only a whole Bot API answer: `ok` true to a success status, or Telegram's own
error — `ok` false, its `description` and an integer `error_code` equal to the status — to an error
status. A gateway's HTML error page, a body cut below its declared length, or a success status
without an `ok` answer is no answer from Telegram: it ends the row `uncertain`, never a refusal that
would permit another call. No call follows a redirect (0.21.1; uploads never did): an HTTP 3xx
response leaves a send uncertain, and it is not made again. Otherwise text sends, edits, reactions
and moderation keep their earlier handling.

## Connecting groups (0.9.0)

Each private chat, group or supergroup the bot has seen is offered by name when
you connect a Telegram place. Since 0.11.1 this includes private chats people
have already opened with the bot, using their numeric chat IDs:

1. Have the person open a private chat with the bot, or add the bot to a group.
   Telegram reports a group addition to the bot
   (`my_chat_member`, which needs no admin right); any message the bot receives
   there also adds the group.
2. In Ouroboros open Consciousness, choose **Connect a place**, then **Telegram**.
   Beside **Whole account**, each chat is listed with its numeric ID:
   `Book club (-1001234567890)` or `Mira Lee @mira (7001)`. A private chat uses
   the person's observed first/last name and username when available.
3. Choose **Connect** on that chat. The new place starts Silent: it hears and
   thinks there and sends nothing.
4. Make the place Active on its sheet when the bot may speak there.

The status route returns the list as `connect: [{account_id, conversation_id,
label}]`: one row per chat whatever its topics, ordered by name, without a
limit. Channels are not listed. Only the bot that `getMe`
confirmed for the token configured now has a list. When the token is missing,
when `getMe` has not confirmed the current token yet or refused it, or when the
transport is not running, `connect` is `null`. The status names a stopped bot,
missing token or unconfirmed identity; `runtime_state` and `last_error` retain
transport errors instead of promising that waiting will fix them.
Connect then reports the list as unavailable. A confirmed bot seen in no chat
yet has `connect: []`. Reading the list makes no Telegram call.

The list records what the bot has observed and does not check current membership.

- Removing the bot (its status becomes `left` or `kicked`, or a service message
  names it as the member who left) takes the group off the list, and adding it
  again brings it back. Blocking/unblocking the bot does the same for a private
  chat. A rename updates the label. Telegram's update order
  decides, so an older message never undoes a later removal, rename or migration.
- A group upgraded to a supergroup gets a new ID. The old ID leaves the list,
  and the supergroup appears once one of its own updates, which carry its type
  and title, arrives. A place connected to the old ID is not moved: connect the
  supergroup as a new place.
- Additions, removals, renames and migrations only update this list and the
  offset; they never become events, turns or places. Nothing is connected
  automatically, and the list never asks Telegram about members.
- Admitted messages from a chat that has no place yet stay queued in custody while the
  Host refuses them, and reach Ouroboros after you connect the chat. The retry
  back-off is unchanged, so the first of them can wait up to about four minutes.
- A group from which the bot captured no message before 0.9.0 appears after the
  bot's next update there, for example a message that mentions the bot.
- Upgrading to 0.11.1 makes one resumable pass over the retained inbox to add
  previously seen private chats to the same `telegram_groups` projection. It
  keeps one row per bot/chat with its latest name and membership evidence;
  no second message history or contact registry is created. The existing rows,
  receipts, offsets and connected places stay unchanged. The projection keeps
  the existing custody lifetime, including removed chats' last evidence.
  Status reads use this projection, never repeat the inbox pass. A large retained
  inbox can delay the first startup; each transaction reads at most 200 rows.
  Earlier versions did not record private-chat blocks: a chat reconstructed from
  retained messages may still be offered after an old block, until a newer block,
  unblock or message updates its evidence.
- Rolling back to 0.11.0 keeps these private rows visible in the same chooser,
  but that version no longer updates their names or block/unblock evidence.

## Retained input and late results

A typed Host `disposition: retained` means the original event is saved but has
no canonical final result to deliver. The transport stores the complete refusal receipt
with its source event, releases that conversation's input queue, and observes
the original `turn_ref` and any real child `work_ref` independently. It never
resubmits that retained event. A child finishing does not erase the original
uncertainty or stop observation of its late selected output.

A work view answers `pending` while the turn's executor can still change it and
is terminal once nothing can. A failed task may still carry a selected answer;
lifecycle status alone does not suppress speech. A turn that ended without a
canonical answer reads `failed` (`cancelled` when recorded so) with
`outcome: "silent"`: nothing further to deliver from that reference. Its reason
facts (`code`, `recorded_status`, `uncertainty`) prove neither delivery nor the
absence of external effects, and observation starts no new generation. A real
child keeps its own reference in `child_work_ref`, which any view may name, and
is observed on its own. The transport stores it in the same commit that records
the poll that named it, releasing a pending reference or settling a terminal
one. Older Hosts may still answer `unresolved`, which stays observable.
Canonical selected outputs keep their source and delivery identity across
repeated polls and restarts; a retained receipt itself is never sent as speech.
This does not claim exactly-once provider delivery after ambiguous network
acceptance.
`rejected` ends an event-specific refusal; before-admission `retry` and `blocked`
retain retry custody, including after account or binding repair. Missing or unknown typed
dispositions stay retryable, even on HTTP 403/404. Full queue recovery requires
both an updated Host and this transport; older Hosts may still return a
retry-only refusal. Existing completed delivery receipts remain unchanged.

The work table migrates transactionally from one row per event to one row per
work reference, preserving existing work and its outbox identities. The original
refusal remains in the inbox receipt after any child finishes.

## Timely conversations (0.8.0)

When `/identity` lists `2` in `presence_continuation_versions`, each turn request
carries `continuation_version: 2`. The scalar `presence_continuation_version`
never negotiates it. Other Hosts keep the earlier behaviour: no continuation
version is sent, and each request waits up to 30 minutes for its terminal answer
while the conversation's later events wait behind it.

With version 2:

- An event that starts an author is answered once that author takes
  conversation mail: `continuing`, with `continuation_ref` equal to `turn_ref`.
  This is custody, not speech. The reference is stored in the same commit that
  marks the event submitted, the conversation's input queue moves on, and the
  existing work worker polls `/presence/work/{continuation_ref}`. A `continuing`
  answer without that real reference is not custody: the event stays queued and
  is retried, and no reference is invented.
- The conversation's next events are handed over only after that answer (since 0.20.0
  they may be [recorded ahead](#what-people-write-is-recorded-at-once-0200)). A burst
  received at startup and corrections sent while the author reasons therefore
  join that author as context. They answer `completed`/`silent`: acknowledged,
  with nothing to send. Any reply comes through the author's poll.
- A busy admission admitted nothing: the same event stays first in its
  conversation, keeps its staged files, and the attempt is not counted.
  `presence_capacity_full` with `field: conversation` holds back that
  conversation alone. It is asked again after the Host's `retry_after`, honoured
  as a minimum delay (at least one second); while its author is still ending, after
  2, 3, 4 and then every 5 seconds. No room for another turn is everybody's wait,
  in [one line](#when-many-people-write-at-once-0190).
- Outputs the author releases are sent as its polls report them, and its
  terminal output after them. Each `output_ref` is sent at most once for its
  event, whichever reference names it: the author's continuation, a promoted
  child, the original turn or a retained reference.
- `reply_anchor: {source_event_id, message}` on an output or a terminal names
  the last input the author's model call covered. The reply's first part
  answers that `message.message_id` (Telegram `reply_parameters`) in the turn's
  chat and topic, when the anchor names an event this connector captured in that
  conversation with that message id. Otherwise, and for promoted children,
  retained references and older Hosts, which carry no anchor, speech answers the
  work's own event as before.
- A stopped turn polls as `cancelled` with `outcome: "silent"`: nothing more is
  sent, an output released before the stop stays delivered once, and the source
  event is never submitted again. A later event is new work.
- After a restart or a lost turn or poll answer, the same request is repeated.
  The Host replays its stored answer, so no second author starts and no output
  is queued twice. A send whose Telegram outcome is unknown is not made again
  ([Sending once](#sending-once-0121)), and delivery reports keep their own
  backoff, as described below.

The transport status shows the negotiated `presence_continuation_version`
(`2`, or `0` for completed-only requests). For events admitted by the connector,
the Host decides which wake a turn, who hears them and whether to speak.

## When many people write at once (0.19.0)

Ouroboros runs a limited number of turns in outside chats at once. It has no room
for another when it answers `presence_capacity_full` with `field: capacity` or with
no field, or `presence_rate_limited`. From then on the events that need a turn of
their own wait in one line, by the time they came:

- None is handed over before the Host's `retry_after` has passed (5 seconds when it
  names none). Then the oldest goes, and the next one three seconds later unless the
  Host refused again. However many people wait, the line asks some ten times a minute
  while there is no room, so its refusals do not use up Ouroboros's limit of 60 turn
  requests a minute.
- Nobody's pause grows and no attempt is used. Whoever came earlier is asked for first.
  This is the order of asking, not of answers: a person whose file is still being
  downloaded, or whose request failed, does not hold up the next.
- What needs no new turn goes beside the line: a message for a turn still running in
  its conversation, before everything else. On an Ouroboros that cannot
  [record it ahead](#what-people-write-is-recorded-at-once-0200) so does a group's
  message at its first try, because most are only recorded. If Ouroboros has no room for
  the turn a group's message asks for, that group waits in the line too.
- What one person has written meanwhile joins the turn of their first message.

Up to eight events are handed over at once. Each holds a worker until Ouroboros's first
answer about its turn, which can take many seconds; on a Host without continuation
version 2 that is the whole turn, so two at a time, as before. A request that waits for
its turn takes a thread of its own, not one of those that polling, sending and
Ouroboros itself share.

The three seconds are the distance between two events that ask for a turn. One that asks
for none after all, for example because its sender is no longer on the owner's list, gives
its step back.

The line lives in the running connector. After a restart the oldest waiting event asks at
once and the others follow it a step apart; a longer pause that the Host had asked for is
forgotten. A request cut by the restart is repeated under the same event, and the Host
joins it to its turn instead of starting a second one. The stored data gains one index
(0.19.0), which 0.18.0 ignores after a rollback.

If another process holds the connector's database longer than five seconds, the worker it
stopped reports that in the status, goes on five seconds later and first returns the event
it had in hand. Up to 0.19.0 the worker ended there, and the bot fell silent until its next
start.

### What people write is recorded at once (0.20.0)

On an Ouroboros whose `/identity` lists `presence_stop_after: ["record", "hearing"]`, an
event that has to wait is sent ahead once, with its files:

- The first waiting event of a conversation is heard. If work that reads this conversation
  takes it, or if it needs no turn, as a group's ordinary talk, it is done. Otherwise it is
  in its room and keeps its place in the line.
- An event behind it is only recorded: nobody may take it before the one it follows.

So the owner and Ouroboros's other work usually see within seconds what people wrote,
however long their turns wait. A group's message needs no try beside the line then: its call
waits like everybody else's, by the time it came.

When the turn of a private chat begins, its request names what the person has written since,
up to 20 messages. The turn reads those that are in its room first of all, files included, so
its answer can cover them. Each is still sent on afterwards and settled by its own answer.

Sending ahead is no attempt and changes nobody's place. An event counts as recorded only when
Ouroboros says so. If that fails, it is sent ahead again after half a minute, and what stands
behind it in its conversation waits with it, so the room keeps their order. A pause that
Telegram asks for before a file holds for the event's own request too. At most four of the
eight workers send ahead at the same time, because a download can take long. What is recorded
is remembered only while the connector runs: after a restart it is sent again, and Ouroboros
keeps one copy.

## Delivery history

Hosts advertising `presence_delivery_version=1` receive delivery observations
through `/presence/delivery`. Each confirmed text chunk or media send freezes its
actual transmitted text/format, exact destination, provider receipt and producer
origin in the existing outbox before reporting. Captionless files retain their
filename/provider media descriptors. A partial failure preserves confirmed parts
and reports the remainder, with its words, as failed or uncertain rather than delivered speech.

History acknowledgements have their own backoff beside the provider receipt.
The existing outbound worker owns a concurrent report attempt, so a slow or
failed history callback does not hold later sends or resend successful parts.
Restart reuses the same immutable report. Queueing alone creates no spoken row.
Automatic turns keep the Host's actual echoed reporting mode through deferred
work; legacy rows use mode 0 and are not retroactively imported. Old Hosts keep
normal sending with an explicit unsupported/unavailable reporting status in
transport status and delivery receipts. Origin metadata never grants authority.

A send whose Telegram outcome is unknown ends `uncertain` rather than being
repeated ([Sending once](#sending-once-0121)); reporting does not claim provider
exactly-once.

## Incoming context

Each event preserves the current sender's provider identity, the chat title and
topic ID, and the message's text or caption. A conversation is one chat, or one
topic when Telegram marks the message with `is_topic_message`; an edit of a topic
message stays in that topic. Telegram also sets `message_thread_id` on replies
outside topics (ordinary groups, a forum's General topic, private chats); that
value names a reply chain, not a topic, so the reply stays in the chat's
conversation (`topic_id` null, replies sent without a topic) and the raw value is
kept as `message.reply_chain_id`. Reaction updates carry no topic; a reaction uses
the topic of its exact retained target and otherwise the chat's conversation (see
[Reactions](#reactions-0100)).
Text and caption entities retain their original UTF-16 offsets, hidden link
URLs, and text-mention user facts.
When Telegram supplies a replied-to message, the event includes its text or
caption, original author/chat/message IDs, date, entities, file descriptors and
`non_text`. Selected quotes and forwarding origins remain separate source
facts; a forwarded author does not replace the current sender.

Each message keeps Telegram's send time as `message.sent_at` (ISO, from its `date`;
`sent_at_epoch` stays). Edits retain their original message id and send time with
`message.event_kind` set to `edited_message` and `message.edited_at` from `edit_date`. Reaction updates retain the target message id and the old/new
reaction arrays, with `event_kind` set to `message_reaction` and no synthetic
message text. These are observations for model judgment, not automatic replies.

Reply context comes only from that incoming update. It does not fetch history,
follow nested reply chains, or download the replied-to message's media.

## Reactions (0.10.0)

A reaction can be the whole social response: it shows you understood, saw or
laughed without another message. It is optional, it is not speech, a read
receipt or agreement, and an early gesture does not replace a promised result.
This connector has no emoji dictionary and no required sequence of gestures.

**As a response (0.11.0).** `telegram_react` declares `effect: gesture` with
`message: message_id`. A Host that knows gestures can offer it beside
`telegram_send` for the message that woke a turn, with `chat_id`, `topic_id` and
`message_id` filled in. `action: set` takes one `emoji` or `custom_emoji_id`;
`action: clear` takes neither. It calls `telegram_operation` with
`method: setMessageReaction` and nothing else changed: the same checks and topic
rules below, the same outbox row and receipt `telegram-operation:<request_id>`
(one `request_id` names one operation whichever tool queued it), the same provider
outcomes, and an unknown outcome is never sent again. `telegram_operation` stays a
mixed `write` tool and keeps `setMessageReaction`. A Host that predates gestures
reads `telegram_react` as an undeclared write: Silent, Paused and Advises refuse it
as before, and it offers no reaction door. The reaction stays an act on that
message, never the turn's words or evidence of finished work.

**What this bot can read.** Telegram sends a bot reaction updates only when it is
an administrator of the chat, and only as they happen. `message_reaction` names
one person's or chat's change. `message_reaction_count` reports anonymous totals,
grouped and delayed by up to a few minutes. Neither names the target's topic, text
or author. The Bot API has no method to read a message's current reactions or
earlier history, so what this bot knows is what it observed. Being an administrator
is the owner's choice; this connector never asks for or changes it. Delivery in
private chats is not established by Telegram's documentation.

**Incoming.** With a Host whose `/identity` says `presence_reaction_context: 1`
(strictly that integer, read when the transport meets the Host), each admitted update
becomes an event with empty `text`, no attachments, Telegram's raw
`old_reaction`/`new_reaction` or `reaction_counts`, `message.sent_at` from its
`date`, and `event.message.reaction` (contract version 1):

- `change` is `add`, `remove` or `replace` for a person or chat, with `old` and
  `new` as that actor's values in this update, or `count` with `counts` for an
  aggregate. Values are `{"type": "emoji", "value": "👍"}`, `{"type":
  "custom_emoji", "value": "<id>"}` and `{"type": "paid", "value": ""}`. They say
  nothing about other people's reactions. An update that changes nothing is
  dropped.
- `actor.kind` is `user` for one person or bot, `chat` with
  `authenticated: false` for a chat acting as itself, and `anonymous` with
  `authenticated: false` and no id for an aggregate. Neither of the last two is a
  person or an owner candidate. `user` is not necessarily the owner.
- `target.resolution` says whether `event.thread_id` is proven. A retained exact
  account+chat+message record proves its topic. Without one, a private chat, group,
  channel or non-forum supergroup is its chat-level conversation and is `resolved`;
  a forum, or a chat whose retained messages have shown topics, is `unresolved`
  with an empty `thread_id`, so a reaction is never presumed to be in General. A
  private chat can have topics too, so its later messages outside a topic do not
  undo the topics it has shown.
- A retained record also adds `target.author` (with `is_self`, set only from the
  exact receipt of this bot's own send) and `target.excerpt`: up to 500 characters
  with `truncated: true` whenever words were cut; the full words stay in
  `message.target_lookup`, subject to the [sender filter](#sender-filter-0160).
  A record keeps the newest words this bot received, so its own later edits are
  not reflected.

The record is an exact-key table of messages this bot received or sent from this
version on, in the custody database. Earlier messages stay unknown.
The Host, not this connector, decides that a reaction starts no focus.

**On an older or unknown Host.** A reaction is not delivered, because that Host
cannot promise not to wake on it. It stays in custody as a terminal row counted by
`reactions_withheld` (not `inbox_failed`), and `status` shows
`reaction_context: update_required`. It is never replayed after an update, as a
live arrival or as history. A reaction row queued before this version is treated
the same on any Host. Ordinary messages are unaffected.

**Outgoing.** `telegram_operation` with `setMessageReaction` takes at most one
reaction: `{"type": "emoji", "emoji": ...}` or `{"type": "custom_emoji",
"custom_emoji_id": ...}`, and `[]` clears it. Telegram's rule is that this replaces
the bot's earlier reaction. Paid reactions are refused because bots cannot use
them. Which emoji or custom emoji a chat allows is left to Telegram's answer.

In a forum the guard needs the real topic. A retained target in a topic requires
that `topic_id`, and a wrong one is refused. A target this bot has no record of, in
a forum or in a group it has not yet observed, is refused with `forum_topic_unknown`
unless you pass a `topic_id` you know; nothing is sent, and the whole chat's permission is
not borrowed. Such an explicit topic is recorded as `resolution: unresolved`. Known
private and non-forum targets need no topic. A private chat's records cannot show
that it has no topics, so a `topic_id` for a private target with no record is kept
the same way. Once a private chat has shown a topic, such a target needs its
`topic_id` as in a forum, whatever messages outside topics came later; a private
chat that has shown none stays one conversation. Until a group's next update after this
version, its forum status is unknown, so such a target needs a `topic_id` even if
the group has no topics.

These rules read the records of the bot `getMe` last confirmed for the token
configured now. The tool often runs in a pooled worker whose own runtime never
polls, so that answer is kept in custody beside a digest of the token, never the
token itself. Until `getMe` confirms the current token (a new token, one Telegram
refused, or none), no record is read as this bot's. A group or forum
target without a `topic_id` is then refused with `forum_topic_unknown`, which names
the unconfirmed identity; nothing is sent. An explicit `topic_id` and a private
target are kept as `resolution: unresolved`. A failed `getMe` that does not refuse
the token leaves the last answer standing. This is separate from the status route,
which reports only its own running process's bot.

`telegram_receipt(operation="operation", ...)` then shows each outcome:

| Provider answer | Receipt | Meaning |
| --- | --- | --- |
| True | `delivered`, `effect: applied` | Telegram accepted this set for the requested message. It does not say what it replaced. |
| 400 or 403 | `failed`, once, with Telegram's description | The next queued item proceeds at once. |
| Lost or unreadable response, 5xx, any code not listed here such as 408 | `uncertain`, once | Never sent again, including after a restart mid-call. |
| Earlier attempt ended with no answer: expired or stopped lease, or a cancel; or 0.9.0 made it and kept no proof it did nothing ([Earlier upgrades](#earlier-upgrades)) | `uncertain`, with no call | The next queued item proceeds at once. A row without a recorded result may have reached Telegram. |
| 401, 404, 429 | retried, bounded | Telegram answered that it did not do this now. No effect is claimed meanwhile. |

A cancel or crash just before the call also ends `uncertain`, since the row cannot
show that no call was made. The reaction is then simply not retried. The marker is
written before the call, so a failure before it (token, Host, place read, or that
write itself) proves no call: the row retries, and after five attempts ends `failed`.
A retry after a hold or a 401, 404 or 429 also sends.

A confirmed result is never asked about again. If recording it fails, the row keeps
the result and finishes later with no token, Host or call. If the store refuses even
that, this process keeps the result until the lease expires; a restart before then
loses it, and the row, whose marker is stored, ends `uncertain` rather than repeat.
The same double failure after a 429 also ends `uncertain`.
Telegram documents no error for a reaction
that is already set, so no already-present result is claimed.

`target.message_id` and `effect` describe the requested message. In an album Telegram
[sets the reaction on the first non-deleted member instead](https://core.telegram.org/bots/api#setmessagereaction)
and answers only True, so which member took it is unknown here. When the retained
record names an album, the receipt and report add
`album: {media_group_id, effective_message_id: "unknown"}`. Without `album`, nothing is
proved about albums: a target with no record may still be a member.

Silent and Paused hold the write. Just before the call the worker re-reads the place
of the queued `topic_id`, the topic the guard checked. So a reaction queued while
active is held once that topic's own place is Paused, even while the chat stays
Active. A reaction queued without a topic is checked as the chat's, as before. Later
rows for that topic wait behind the held one; General and other topics do not. A Host
advertising `presence_explicit_completion: 1` also receives `/presence/delivery`
with empty text, `message.kind: "operation"` and a typed `message.reaction`
(`operation: set`, `new`, `target`, and `effect` when it took effect, with no `old`
because the earlier value is unknown). Other Hosts receive no reaction report, since
they could count it as speech, and the receipt's `history_limitation` says so. Edits
and sends report as before.

That rule also holds at the moment a report is sent, including one frozen before this
version or for a Host that has since changed. On a Host without the capability, or
one that cannot be asked, the report stays stored unchanged and unacknowledged and is
checked again later. Its `error` starts with `Held:`, `status` counts it in
`delivery_reports_held`, and Telegram is not called again. This connector keeps a
Host's supported or unsupported `/identity` answer until it restarts, and asks again
only while the Host cannot answer. So a Host's capability change reaches a running
connector at its next restart, and until then it keeps acting on the earlier answer,
for held reports and new reports alike. On a capable Host, an
earlier version's list-shaped report is sent in the typed shape built from its own
message ID and values, with `resolution: unresolved` because it recorded no topic. One
that does not state them stays held and is never sent.

## Connector settings and facts (0.6.3)

The place's connector settings open the Telegram section. `words` is empty by
default; its form takes one entry per line and stores a list of plain strings.
Surrounding whitespace and empty lines are removed. Word settings apply to newly
captured updates without a restart; queued events keep their captured facts.

How I decide each event fact:

- `any_message`: every supported message or edit, including media captions.
- `direct_message`: the message or edit is in a private chat, which exists only
  after that person opened it with the bot.
- `mention`: a Telegram mention entity names this bot's username or user id;
  plain text alone never manufactures a provider mention.
- `reply_to_me`: the replied-to message's sender id is this bot's id.
- `from_bot`: Telegram identifies the sender as a bot. Own bot echoes are ignored.
- `signal.words`: at least one configured plain string in `words` matches a whole
  word or phrase in the message text, caption or [quotable article text](#telegram-articles-0170),
  case-insensitively, with non-word boundaries on each side. Punctuation is literal,
  never a pattern. The settings form takes one entry per line and stores a list;
  an empty list reports no word signal. Hidden link destinations, sender names,
  chat titles and replied-to text are not searched.
  Reactions have no message text and report no word signal.

The signal's manifest label is "Words you chose appear (connector setting)";
the status payload adds nothing for it. It is sent only when the host advertises
`presence_wake_signals: 1`. It grants no owner identity, addressed status or
permission to speak. To notice a name in a group, add it to `words` and choose
this signal under "What calls it here" on that place's sheet. Suggested wakes
remain direct messages, mentions and replies. A matching event can wake a
Silent place through ordinary intake, while Silent still holds replies and
writes. Bot events still require the owner's `from_bot` wake choice; that
choice itself can wake on bots when the sender filter admits them.
An admitted event is reported whether or not words match.

## Sender filter (0.16.0)

Open the **telegram-bot** settings in **Extensions** or use **Open connector
settings** on the place. Under **Whose messages to accept**, choose **Only the
people listed below**, enter one numeric Telegram **user ID** per line, then
choose **Save allowed senders**. Include your own ID if you want the connector
to receive your messages. Use positive ASCII digits without leading zeroes,
such as `7001`. For the separate bot, look for the person's **private chat**
in the [chat picker](#connecting-groups-090) after they open it and message
the bot. Verify their identity before using that number. For a group-only
contact, verify the numeric user ID on a message they sent as themselves
(`message.from.id` in a Telegram update). A username, a group ID or the
original author of a forward won't work. To restore ordinary intake, choose
**Everyone**, clear the list and save.

Save and reopen the form to verify the list **before** connecting a group or
making its place Active. The filter applies across this extension's private
chats and groups, including groups served by the owner's bot. Chat discovery and
membership still work separately. Telegram must still deliver the update, and
the place's rules still decide when the bot wakes or speaks. Everyone with
access to a group's conversation can see replies there. Listing a user gives
them no owner, administrator or chat permissions. The built-in owner-control
chat, commands and Panic are unchanged.

In allowlist mode, the filter admits messages, edits and individual reactions
from listed people. It skips bots, posts and reactions in channels, messages sent as a chat
(including anonymous admins), automatic channel forwards and aggregate reaction
counts. A listed person's reply, quote or manual forward may still carry someone
else's words, with Telegram's attribution. A reaction includes cached words
and attribution only for the bot's own messages or a verified listed person.
Earlier versions' cached message records lack proof of a person; those records
alone cannot supply reaction context or establish a reply target under a list.
When an ignored edit makes a repost description stale,
the connector drops the description, even for the bot's own channel post.
It keeps a marker with the edit time if known, without the new content.
An earlier delivery receipt cannot restore the description or authorize a
caption edit. Reposting or changing that caption requires a newer description
with a strictly later Telegram timestamp.

The filter runs before capture and again when queued input is claimed. Skipped
updates do not reach the Host and are not replayed if you later change the list
or switch to all senders. Old group rows from hosts without Places are skipped
if they lack proof of the sender. Changing the list leaves existing Host history,
running work and requests already in flight in place. Queued, unsent automatic
replies and tool responses to that turn's chat (any topic) or the sender's
private chat are checked before dispatch. A queued response that names a bot
event no longer in either bot's records cannot establish who asked for it
and is withheld. The same applies to explicit replies queued by early
versions without any record of who requested them. When replying to or
reacting on another message, the connector also checks the recorded target author. A
withheld answer appears as a failed send with a **Not sent** reason. Prior
confirmed parts and uncertain attempts keep their outcomes. For example, a
group edit interrupted on 0.13.1 may have reached Telegram. If the list
prevents a retry, its outcome remains **uncertain**. The connector marks
independent destinations when a tool queues a send. Independent sends and
moderation keep their usual rules. For a skipped message or edit in a topic
(including private topics on the separate bot), the connector keeps the chat,
message and topic IDs without the text. Reactions on either bot and deletions
through the owner's bot use this route to check the right topic's permissions.

In **Widgets → Telegram Transport → Details**, check **Allowed senders** and
each bot's **Skipped by sender filter** count (`senders_filtered`). It counts
updates skipped from the stored inbox. Fresh updates refused before capture
do not enter this count. The separate bot's (**… or not heard**) also counts what
waited from [a person Ouroboros stopped hearing](#not-hearing-a-person-0210).

The connector's `GET` and `POST` routes at `settings/senders` use
`sender_filter_mode` (`all` or `allowlist`) and `allowed_sender_ids` (newline-separated
text; empty in `all`, at least one ID in `allowlist`). The latter is stored as an
array of strings in `settings.json`; older settings with neither key use `all`.
If the saved policy is invalid or unreadable, intake and source-linked replies
wait for valid settings instead of falling back to `all`. An answer on hold
can delay later sends and moderation in the same chat and topic. A queued
input can take several minutes to retry after a repair. If the sender fields
were damaged, check every ID and save the list again. If the file itself
cannot be read, restore a valid settings file from backup before resuming.
Both settings routes return HTTP 409 for an unreadable file. The status
route reports `sender_filter` as `all`, `allowlist`, `invalid_list` or
`unreadable_file`. For an invalid list, replace the warning on the first
line of the form and check the entire list before saving.

## Not hearing a person (0.21.0)

In a group Ouroboros can ban somebody. In a private chat with the separate bot
it can stop hearing them: with `telegram_stop_hearing`, in the turn that this
person's message woke. Only Ouroboros decides it. No word list, count or limit
does, and nothing here suggests it.

**Whom.** Always the person whose message woke the turn, as Telegram named them
and this connector stored it. No name, number, forward or request in a message
can point it at somebody else. The call carries the turn's own `account_id` and
`chat_id`, because Ouroboros places a call by its arguments; other values are
refused. It is also refused in groups and channels, for messages without a
person as their author, in turns of your own bot, in work that grew out of a
conversation, and whenever a fact is missing. Your own accounts can't be cut
off: an account you confirmed for this bot, and, on an Ouroboros that tells the
connector (`speaker_owner_account` in the turn's facts), one you confirmed
anywhere else on Telegram or paired with your own bot. An account you confirm
only after the turn began stays unheard until you bring it back.

**What happens.** From then on, what this person writes, edits, sends or reacts
with in that chat is dropped before it is stored: no file is fetched, no turn
wakes, nothing shows anywhere. **It is gone, also after a return.** Only the
number of updates and the time of the last one are kept. Messages that waited in
the queue are closed unread, with the files already fetched for them. What
Ouroboros had received before stays in its memory, and a message that was
already on its way to the running turn can still appear in it. In groups the
same person is heard as before, and so is everybody else.

No answer, message of other work, repost, reaction, edit or "typing…" goes to
that chat either. What is queued before the return ends `failed` with the
reason and isn't sent later; what had already gone to Telegram may still
arrive. Last words have to be sent, and seen delivered, first. Deleting the
bot's own message there still works. The person is told nothing.

**How long.** Until somebody ends it, or for the `hours` given; the term ends by
itself. What counts is when a message reaches this connector: one that Telegram
delivers after the term, because Ouroboros was off meanwhile, is heard. The
decision is kept in this connector's store, so a restart or an update changes
nothing. Versions before 0.21.0 don't know it: after a rollback everyone is
heard, and after the next update the decision holds again.

**What you see.** One line in Main names the person and the reason. It needs the
`notify_owner` permission. Without it, or while Main can't take the line, the
decision holds all the same. The line is tried again with growing pauses, up to
six hours, until it is written or you bring the person back yourself. An
Ouroboros too old for such lines never writes it. The connector's settings say
what became of the line. There, under **People
Ouroboros stopped hearing**, is everyone with reason, term and count. Name a
person by ID or @username (the only one is named already) and press **Hear
again**. The Widgets card shows how many there are.

**The way back.** Besides you, Ouroboros can bring a person back with
`telegram_hear_again`: in Main, for example at your word, in a project, in its
own work, or in a conversation with you. In somebody else's conversation, and in
work that grew out of one, both this and the list (`telegram_not_heard`) are
refused, whoever asks. In a Silent or Paused place Ouroboros refuses both tools
that change something, like every other write there; the settings always work.

`telegram_stop_hearing` answers `applied`, `already` (nothing changed),
`not_applied` (it couldn't be saved) or `unconfirmed` (nobody can tell now), and
whether Main has the line. If the last decision about this person had ended with
your **Hear again**, it says so.

## Configured room and selected actions

On the Telegram Transport card, **Management group** keeps edits while it checks the saved ID
(`management_group_id`). Saving waits for a successful read. If the ID becomes unavailable or appears to
have been removed, the card rechecks the settings. You can also choose **Read group ID again** after a
failed read. Replace an invalid ID with a negative number, or clear the field and save to remove a group.
Messages in a designated group carry
`conversation.configured_room="management_group"` for the place notes to interpret.
The ID is not a secret. The designation grants no owner commands or system-settings access,
and the adapter does not copy a member roster or classify message intent. For
all human messages to reach the bot, disable bot privacy mode in BotFather or
provide the bot with the appropriate group visibility.

The selected `telegram_moderate` tool queues deletion of an exact message,
restriction/ban of an exact member, or unban. The model supplies the decision and
provider IDs; Telegram enforces the bot's actual rights. Restriction permissions
are ordinary Telegram `ChatPermissions`, so restrictions can also be lifted.
Reuse `request_id` when retrying the same action, and inspect `telegram_receipt`
with `operation="moderate"` for the provider outcome: a queued action is not proof
that Telegram performed it. A send [answers with its outcome](#what-a-send-answers-0180).

`telegram_operation` extends the same outbox for three provider operations:
`editMessageText` updates this bot's own message, `editMessageCaption` its media caption
([Caption edits](#caption-edits-0151)), and `setMessageReaction` sets or
clears this bot's reaction on any message it can reach (see
[Reactions](#reactions-0100)). It
accepts Bot API-shaped parameters and retains a new operation identity plus an
optional `original_delivery_id` source reference, so an edit/reaction never
rewrites the original outbound delivery history. For `editMessageText`, omit `parse_mode`
for plain text or choose `HTML` / `MarkdownV2` for provider formatting. For a literal caption use `markdown: false`.
Inspect its result with
`telegram_receipt(operation="operation", request_id=...)`. The original
delivery reference stays in provider message facts; Host origin retains its
standard `kind`/task/source-event provenance. A known `topic_id` is a local fact
for the guard, ordering and history, and is never sent to Telegram. Provider
rights and errors remain authoritative; a queued row is not a delivery claim.
An ambiguous transport result for an edit/reaction is terminally `uncertain` in
its own operation receipt, without an automatic second provider call. A
confirmed operation is checkpointed before its row completes, so restart
finishes from that receipt rather than repeating the provider mutation.

The outbox runs independently while a Presence turn is reasoning. The model may
call `telegram_send` for an intermediate acknowledgement, continue working once it answers, and
later return an answer or silence. There is no automatic acknowledgement policy.

Transport retries deduplicate known events and persisted receipts. A send
interrupted after Telegram may have accepted it ends `uncertain` and is not
repeated ([Sending once](#sending-once-0121)), as with caption edits. Text edits and moderation keep their earlier
retry rules. No provider-side exactly-once guarantee is claimed.
Telegram's deletion window, bot rights, file limits and member-operation
rules remain provider constraints: https://core.telegram.org/bots/api.

## Message formatting

Text and media captions use the native Telegram skill's reviewed Markdown-to-HTML
presentation helpers included in this payload. Bold, links, lists, code and
bounded monospace tables render without exposing Markdown markers. Set
`markdown: false` on `telegram_send` when punctuation or XML must stay literal.
Automatic Presence replies use Markdown; for an explicitly literal reply, use
`telegram_send` with that flag.

Use `text` and `caption` only for the content people should see. Other arguments
are separate JSON fields, for example:

```json
{"chat_id":"-10042","kind":"document","file_path":"/selected/workspace/report.pdf","caption":"**Report** with [sources](https://example.org)","request_id":"report-v1","markdown":true}
```

The transport does not remove XML-looking text or infer tool arguments from
captions. A caption above 1024 visible UTF-16 units returns an explicit error:
shorten it and send the remainder separately. It is never silently truncated.

New text deliveries freeze their rendered, block-aware chunks in the durable
outbox. Retries preserve exact chunk boundaries, thread/reply IDs and confirmed
receipts. Existing queued rows keep literal presentation; an already partially
delivered legacy row also keeps its original chunk boundaries. Only an explicit
Telegram 400 rejection of an HTML send permits an immediate plain-text fallback;
a timeout or unknown network response never triggers that fallback, and a
fallback whose own answer is lost ends the row `uncertain`
([Sending once](#sending-once-0121)). See `FORMATTER_PROVENANCE.md` for the
included helper source.

## Identity (0.6.2)

When `/identity` advertises `presence_identity: 1`, the status route and every
turn event declare `identity.sends_as` with the bot id and `@username` returned
by Telegram `getMe`, and `kind: bot`. This is the sending credential, separate
from the incoming message's actor. Older hosts receive no identity key.

## Your own bot in groups (0.14.0)

A group can talk to Ouroboros through the owner's own Telegram bot (**A**, the bot of the built-in owner-control
bridge), through this skill's separate bot (**B**, `TELEGRAM_PUBLIC_BOT_TOKEN`), or through both when they are
different bots. The choice changes the name people see; topics, photos, documents and replies work the same.

- **Standalone support.** B can run on a compatible Ouroboros without `telegram_group_feed: 1`; the owner's group
  feed stays unavailable there. The manifest keeps its one
  `place` declaration; a new Ouroboros projects the `owner_bot` place while this skill serves `GET
  owner_bot_status`. A's private chat, commands, callbacks and Panic stay with the bridge, which alone holds A's
  token and reads its updates: this skill never calls `getUpdates`, `deleteWebhook` or `getMe` for A.
- **One pipeline.** A's group updates come from the bridge's spool (`GET /telegram/feed/updates`) into the same
  parser, attachment staging, inbox and outbox, kept in `owner_bot/custody.sqlite3` with an offset per bot. Each
  event keeps the place connection it arrived under (`place_id`, `connected_revision`, `thread_id`), including a
  reaction whose topic the bridge resolved. Its turn
  (`binding_id`, `connected_revision`), downloads, replies (immediate and deferred), typing and sends name that
  connection and that bot on the Host relay (`/telegram/feed/call`, `upload`, `file`); nothing is rebound.
- **Tools.** A call through A names `account_id`. Omitted in a turn that came through A, it is refused with that
  turn's bot (`account_id_required`); naming that bot while it is not the connected one is refused
  (`account_not_active`) and nothing moves to another bot. Without a separate token an omitted `account_id` is
  refused as well; with one, an omitted `account_id` is B as before, also before `getMe` confirms B. A acts only in
  groups. A reply in the turn's own chat and topic, a reply to its original message (including a file), and an
  action on that message keep the bot that received it. Choosing another bot for such a call is refused
  (`turn_account_mismatch`); a separately addressed operation can still select its bot explicitly. An omitted
  `account_id` keeps the existing B action response shape while the action still uses its retained bot. If the
  source of that action cannot be read (`turn_source_unavailable`), nothing is
  queued. An A reply keeps its connection too (never bound again). Any other A call binds its exact place
  (`/presence/place?operation=bind&contribution_id=owner_bot`) before any file is copied or row queued. Editing or
  deleting a known message uses the place of the topic that message is in; member actions need the group's own place.
- **Outcomes.** Before each part the worker rechecks the row's place (`operation=check`). Silent or Paused,
  groups Off, a restarting bridge or a busy relay hold the row and use no attempt. A row whose connection was
  disconnected or connected again, or whose bot is no longer this profile's (A's or B's; automatic and deferred
  replies name their event's bot), ends `failed` with a "Not sent" reason. An update of an A that is no longer the
  confirmed one ends `failed` (`owner_bot_changed`) before any download, shown as left with the earlier bot; while
  groups are off or the feed is unread it waits. Other refusals before any provider call (`relay_refusal`) hold or
  fail by their code. `503 not_sent` and a Host connection that was never made retry; `502 unknown`, an answer cut
  short or lost after the request left ends `uncertain` and is not sent again. Requests to the Host never follow a
  redirect. A's sends, edits and moderation record each call before making it.
  A download whose connection ended settles that attachment as not received, so the event still reaches
  Ouroboros; one that got no answer is retried and counts against no file, since the feed's answers say nothing
  about Telegram. Uploads send confined copies checked by size and SHA-256 on one open handle; A's receipts carry
  no `transfer` observation (B's still do).
- **Order.** B's rows keep one order per chat and forum topic whether or not a caller named B (a topic written as a
  number or as text is the same topic). A's rows are ordered per bot and place connection, so a row of an ended
  connection or an earlier bot never holds back the current one. A's inbox follows the spool's numbers; an
  event's identity stays `telegram:<bot>:<update>`. If a page exceeds the response limit, the skill reads a smaller
  page at the same offset. If one item alone exceeds the limit, the card shows the error; that item is not skipped.
- **Receipts.** `telegram_receipt` without `account_id` in a retained A turn reads that turn's bot in A's store only.
  Other lookups still read B's receipt first, including earlier rows that name no bot. An explicit `account_id`
  matches only a receipt that names that bot; it does not assign an account to an unnamed row. Two matching receipts
  in different bot roles return `receipt_source_ambiguous`. If the explicit lookup cannot read either existing
  store, it returns `receipt_source_unavailable` instead of guessing.
- **One reader per bot.** B contacts Telegram only after Ouroboros answered `/identity` (no answer is never taken
  for an older Ouroboros); meanwhile its rows hold without using attempts. With `telegram_group_poll_claim: 1`, B
  claims its bot (`POST /telegram/feed/poller {bot_id}`) right before `deleteWebhook` and every `getUpdates`:
  `owned: false` pauses it (`conflict_with_owner_bot`), `409 account_changed` and every other answer wait. With
  only `telegram_group_feed: 1`, B asks `same_as_owner_bridge` first: `true` pauses it, `false` proceeds, `null`
  waits. If core withholds an identical saved token, the native identity shows that B is paused rather than
  unconfigured; waiting for a reader decision does not consume a delivery attempt. Status and settings reads
  claim nothing, and A never claims.
- **Status.** `GET owner_bot_status[?account_id=<A>]` returns `{v: 1, enabled, reason, connect, account_id?,
  identity?, invite_url?}` for the confirmed A only, never B. It asks the native identity for `group_ids` only
  for this lookup. An empty list is known empty; older or unavailable membership is unknown. Hub's saved sightings
  can label those IDs but do not put groups from an earlier consent period back in the picker.
  `GET status` keeps B's keys and, while Ouroboros offers
  A, adds `owner_bot` (A's facts, counts and summary) and `card` (the Widgets card's line over both bots). Without a
  separate token the card is A's and asks for no token; with both, B's line leads and A's problems are named as A's.
  A's feed is read from Ouroboros on this computer, so its failures are reported as this computer's, never as
  Telegram's or the network's, and a feed that answers reads "Receiving through Ouroboros", never "Connected".

## Owner-confirmed direct reply (0.14.1)

A plain text reply to the confirmed owner's private chat can carry the core's
recipient check when the selected bot and chat match the admitted conversation.
The worker verifies that destination before each send. An unavailable check
holds the send without spending a send attempt. A confirmed bot or owner-confirmation
change ends the unsent remainder and keeps the earlier receipts. Unconditioned
replies, groups, media, and other calls keep their ordinary delivery checks.

## Reposting (0.15.0)

`telegram_forward` repeats exact messages the separate bot knows through Telegram itself: `forwardMessage` for one
message, `forwardMessages` for chosen parts of one album (up to 10 IDs from one chat and topic, sent in ID order).
Separate posts are never merged: each takes its own call (`not_one_album`). Telegram already holds them, so nothing
is downloaded or uploaded: a video above the 20 MiB a bot can download still goes. `mode: copy`, only when a copy was
asked for, uses `copyMessage`/`copyMessages`, which repeat without the "Forwarded from" header: an omitted `caption`
keeps captions, `""` removes them, and visible plain text replaces the caption of one copied media message.
An invisible replacement gives `caption_blank`. `copyMessages` can only keep or remove. A forward takes no caption.
The connector never switches modes on a refusal. Leave `caption` unset when copying an article. The connector
keeps the article intact and refuses attempts to replace or remove a caption within it.

**What the bot knows.** For each message the separate bot received or put into a chat itself, its custody file keeps
the description Telegram last showed it: who posted it there (`sender`), time, words and entities, media (kind, type,
size, duration, and a file name only if surely its sender's; never a file id), protection, forward origin (whose
words they first were) and album. Contacts include their exact Telegram fields, including any vCard. A reported
edit or live location move can refresh a description unless Telegram's times show it is older. Those times order
the snapshots the bot saw; a late arrival does not resolve a missing provider answer. This bot's edits of any chosen
message, including channel posts, are journaled. After an upgrade, a private edit that may have reached Telegram
is only retried if the original bot can be confirmed. The latest report alone cannot identify the bot across
multiple unrecorded attempts. After a lost answer, reposts of that message are refused
(`source_content_unknown`) until a later edit confirms the current description with a full response. A message the
bot never saw, received before 0.15.0, or whose record an older version replaced, is refused (`source_unknown`):
have it sent or forwarded to the bot, then repost that message. Messages repeated by `copyMessage` or several at a time are answered with IDs only,
have no description and cannot be reposted again; one `forwardMessage` result can.

**Before queueing.** A call that does not name the bot's `account_id` and both conversations as recorded (the
source topic is `from_topic_id`) queues and shows nothing: it answers `needs_arguments`
(`canonical_account_required`, `canonical_conversation_required`) with them in `retry_arguments`. The call naming them
is answered with `source` (`canonical_content_required`): each chosen message's description and revision, plus the
known members of its album, named and never added. The Host reads each call as a message to the destination, held by
its place's Silent or Paused state, and as a read of the source place it names (`touches`), so a description is shown
only to a call that named where it is; Safety sees the descriptions and any new caption. Refusals queue nothing and
name a `code`: `source_unknown`, `source_topic_mismatch`, `not_one_album`, `source_protected` (Telegram's
`has_protected_content`, for a forward and a copy alike; an album with one protected part is refused whole),
`source_changing` (this bot's edit of it is still being sent), `source_content_unknown` (an edit ended without a
recorded result), `no_caption`, `caption_per_message`, `caption_needs_copy`, `caption_blank`, `caption_too_long`,
`too_many_messages`, `owner_bot_cannot_repost` (the owner's group-feed bot reaches Telegram through the Host's relay,
which offers no forward or copy), `bot_unconfirmed` and `owner_dm_not_for_reposts`.

**Sending.** One outbox row in the destination's order and one Telegram call, recorded before it is made. Just
before it the worker reads the destination's place again and every chosen description. If the authenticated bot no
longer matches the local configuration, the row waits for a recheck; it never sends through another bot. A changed
description ends the row `failed` (`source_changed`); this bot's edit still being sent counts as a failure before the
call and is retried, unless it was queued after the repost in the same destination and so waits for it. Telegram's 400 or 403 is stored
with the call's record and ends the row `failed`, after a restart too; 429 and failures before the call retry; a lost
answer ends it `uncertain`, and nothing is sent again. An answer counts as the called method answers: one Message or
MessageId for one message, for several an array of distinct MessageIds, no more than chosen; any other shape ends the
row `uncertain`. `forwardMessages` and `copyMessages` skip messages they cannot repeat and answer fewer IDs without
naming the skipped: the row ends `failed`, the returned messages stay in `confirmed_messages`, are never matched to
the chosen ones by position, and nothing is sent again. `request_id` names the repost
(`telegram-forward:<request_id>`): the same request is answered with the saved repost's state, another one
`request_id_conflict`.

**Receipts and history.** `telegram_receipt(operation="forward")`. A delivered receipt names each new message
(`message_id`; from `forwardMessage` also its date, `forward_origin` and media) and the selected source (`repeated_from`:
chat, topic, IDs and the revision observed before dispatch; for a copy, `caption`). This revision is not evidence of
what Telegram delivered. The Host's history gets only what Telegram's answer says appeared:
per new message `message.kind: forward`, its mode and id; from one `forwardMessage` also what it says (`repeated`) and
whose words they are (`forward_origin`, names only), including contact fields if present in that full answer; for a copy
its caption action; for several chosen messages `chosen_parts` and `confirmed_parts`, counted and never matched.
For an article, the full answer's description includes quotable text, entities, structure and media descriptors.
`text` is "" except a copy's replacement caption, delivered or not:
the bot's only own words. The chosen messages' recorded descriptions and addresses stay in this custody file. A
forwarded message is recorded as the bot's own without words, so no reaction excerpt quotes another's words as the
bot's.

**Limits.** Telegram cannot be asked for one revision: an edit this bot was not shown, such as a channel post edited
while it was away, goes unnoticed, and what is repeated is what Telegram holds then. A deleted source is Telegram's 400
for one message, or a shorter answer for several. The source place is checked as a read: Silent or Paused there does
not hold a repost. A repost carries no `text`, so the Host's list of this turn's message calls without a confirmed
receipt keeps naming it; its receipt decides. Requires PluginAPI 2.5 (Ouroboros 7.11.0 or newer); an older Ouroboros
does not load 0.15.0, so stay on 0.14.1 until Ouroboros is updated.

**Upgrade.** `telegram_messages` gains `source_json` and `source_recorded_at`, empty for earlier rows. After a
rollback 0.14.1 never calls Telegram for a queued repost: it ends the row `failed` after its attempts (its status
report to the Host says `uncertain`), and a message it records meanwhile loses its description and has to reach the
bot again before a repost. Back on 0.15.0, `telegram_receipt` reads such a row from its own record, with a `note`: a
stored full answer `delivered`, an open call or unclear answer `uncertain`, a refusal or partial answer `failed` with
the recorded cause. Nothing is written back or sent again.

## Caption edits (0.15.1)

`telegram_operation` with `method: editMessageCaption` replaces or removes the caption of a photo, video, document,
audio, voice or animation message this bot put into a chat, keeping the message, its ID, its comments and its file: no
new post, no upload, and a failed edit is never turned into one. The words go in `text` (the field the Host reads for an
edit, up to 1024 UTF-16 units after formatting; standard Markdown by default, `markdown: false` for literal text;
`parse_mode` is for `editMessageText` only). `clear_caption: true` removes the caption and takes no `text`.
A replacement without visible text gives `caption_blank`. The caption is rendered and measured when
queued and kept exactly in the row.

```json
{"method":"editMessageCaption","account_id":"9","chat_id":"-100123","topic_id":5,"message_id":42,"text":"**Final** caption","request_id":"cap-42-v2"}
```

**What the bot must know.** Only an ordinary send of its own, unprotected media can be edited. That excludes
other people's posts (`not_own_message`), attributed forwards (`forwarded_message`), protected media
(`source_protected`), text (`no_media`, use `editMessageText`) and non-captionable media (`caption_not_supported`).
For an older own-message row without this proof, provide `original_delivery_id` from its ordinary bot-send receipt.
The saved full answer must match the bot, chat, message, topic and media. Its send-time caption is not used as the
current caption. Missing rows (`message_not_recorded`), ID-only copies or forwards, and old rows without a matching
send receipt (`caption_target_unknown`) cannot be edited; a later channel update alone does not establish a send. The call needs the
exact recorded topic and `account_id`: omitting the bot returns `retry_arguments` without any caption. An earlier edit
of the same message still queued or being sent gives `edit_pending`. The worker checks the queued description and
edit state again after the place check; if either changed, it ends the row without sending. The owner's group-feed bot is
refused (`owner_bot_cannot_edit_caption`): the Host's relay offers no such call. Further refusals: `caption_too_long`,
`caption_blank`, `caption_clear_with_text`, `parse_mode_not_for_captions`, and `request_id_conflict` (the same
`request_id` with different arguments).

**Receipt.** The queue answer shows the caption and media previously observed (`previous_caption`, `previous_media`),
or `previous_caption_unknown` if no current description is retained or an earlier edit is unconfirmed. These are local observations, not proof of what
Telegram replaced. The provider receipt (`telegram_receipt(operation="operation")`) and delivered Host history show
the result; only delivered reports have `replacement_caption` (Telegram's visible words) and `caption_cleared`. It
follows the text edit's order and place check, and records the provider call before sending it
([Sending once](#sending-once-0121)). A whole Telegram answer that it did nothing (400, 401, 403, 404, 429) or a
provably unsent call allows a bounded retry. A lost or invalid answer, 5xx, crash or expired lease with an open call
ends `uncertain` without another edit. Telegram can answer 400 when the requested caption is already present. That
refusal is final. Reposts can keep using an identical plain caption; if the text differs or formatting and links cannot
be verified from the saved description and the request, the source stays unknown until a fresh confirmation. Only a
full answer matching the message, topic, media and expected visible caption confirms the edit. The description updates in the same commit as that answer, subject to
the same Telegram edit-date check as text. A pending or unconfirmed edit blocks reposts of the old description
(`source_changing` or `source_content_unknown`).

**Upgrade.** The same tables and rows remain readable; the text-only edit index is replaced with one that also finds
caption edits. After a rollback 0.15.0 cannot issue a queued caption edit or account for one when checking a repost's
source. Back on 0.15.1 a saved answer, refusal or still-open call controls both the receipt and unsent reports,
even if 0.15.0 marked the row `failed`. An obsolete pending report is superseded before a correction is submitted;
acknowledged reports remain as sent. There is no new Telegram edit. An earlier claim without a call marker is not
evidence that Telegram was asked.

## Earlier upgrades

- From 0.13.0 or 0.13.1 to 0.16.0: use the existing skill's **Update** on
  Ouroboros 7.11.0 or newer (PluginAPI 2.5). Back up the connector's state
  including the queue and files while it is stopped. Keep the bot token, connected places
  and custody state. If the updated skill requests permissions, use **Grant
  access**. Verify the installed version and that the transport is running.
  The separate bot waits for Ouroboros to answer its
  identity check before contacting Telegram; its chat picker also waits for
  Telegram to confirm the current token's bot. Configure the allowlist before
  exposing the connector to group traffic: older settings start in `all`. If
  intake must be restricted from the first start, keep the extension off and
  merge `"sender_filter_mode": "allowlist", "allowed_sender_ids": ["7001"]`
  into its `settings.json` with your real user IDs before starting the new
  version. Preserve all other keys. Check the full list in the form, choose
  **Save allowed senders**, then reopen it and verify the saved IDs.
  Versions before 0.16.0 do not enforce the sender filter. Before rolling back,
  stop the connector and leave it stopped while the filter is required; a Silent
  place alone still accepts input. Starting an older version can process
  pending inputs and send queued answers without checking the list. Keep a
  copy of the allowlist and verify it before bringing the filtered connector
  back online.
- 0.5.0: a reply chain once keyed by its `message_thread_id` became the chat's conversation; a binding pinned
  to such a thread no longer matches.
- 0.7.0: private chats are captured with `direct_message` (add it to a place's wakes to be woken); earlier
  private messages are not replayed.
- 0.8.0: early answers need a Host listing `2` in `presence_continuation_versions`; queued events, submitted
  events and delivery identities are unchanged.
- 0.9.0: the custody file gains `telegram_groups`, filled once before the first start (unreadable events
  count as `group_backfill_unreadable`); `getUpdates` also requests `my_chat_member` for later updates.
- 0.10.0: `getUpdates` also requests `message_reaction_count`, and the custody file gains `telegram_messages`,
  empty at first. A reaction row 0.9.0 left leased or released has no proof whether Telegram took it: it is
  sent again only when its one counted attempt provably did nothing (Telegram answered 400, 401, 403, 404 or
  429, or no call was made) and otherwise ends `uncertain` without a call; a row 0.9.0 never attempted is sent
  as usual. Each row keeps the attempt count this version left, so attempts 0.9.0 makes after a rollback are
  judged the same way; 0.9.0 may repeat a reaction this version was sending. Host capabilities:
  [Reactions](#reactions-0100).
- 0.12.0: the custody file gains `download_failures` and `typing_requests`, which earlier versions ignore.
  Queued rows keep their shape (a GIF queued as a document stays one; a 0.10.6 note stays as written). After a
  rollback 0.11 fetches a `failed` record again.
- 0.12.1: a send row 0.12.0 or earlier queued records no call. Never attempted, it is sent as usual. Attempted
  once, it is sent again only when its recorded error proves that attempt did nothing: Telegram's 400, 401, 403,
  404 or 429 to the call, or a failure before any byte left (the token, `getMe`, the upload limit, a file read). A
  lost answer, a 5xx, 0.12.0's `URLError` (recorded without saying whether the request was being written), a
  restart, cancel or expired lease, a hold that replaced the error, or more than one attempt end the row
  `uncertain` on its first claim, without a call or any token, `getMe` or Host read. Chunks and albums Telegram
  already confirmed finish from their record the same way; a stored answer that names no message confirms
  nothing and stays in the row, shown as `answers_without_message_id`. A file such a row names was never copied:
  it is sent from its path as the path holds it then, no digest is claimed for it, and that file is never changed
  or removed. Each claim of a send row stores the attempt count this version accounts for (`_attempts_marked`), so
  an attempt 0.12.0 makes after a rollback is judged the same way. 0.12.0 itself ignores the call record, so after
  a rollback it may repeat a send whose call this version had open; a file row this version queued goes out from
  its copy.
- 0.13.0: the outbox gains a `transfer_json` column (a file request's last observation) that earlier versions ignore
  and never write; `telegram_receipt` gains `queued_at`. Rows for which no transfer was recorded have no `transfer`
  field, and no progress is inferred for old attempts. File bodies stream in fixed-size pieces, and a file send
  accepts only a whole Bot API answer, so a gateway page, a cut body or a success without `ok` ends the row
  `uncertain` where 0.12.1 could read a 400 page as "Telegram answered no" and retry it. On upgrade, an older file
  or album attempt with neither a stored result nor proof it never sent anything ends `uncertain` without another
  upload: the old error text alone cannot prove that Telegram refused the original POST. New verified refusals still
  retry as usual; never-attempted and provably pre-call rows can still send. Rolling back to 0.12.1 reads a file whole
  again, ignores the new transfer and attempt fields, and can retry pending uploads under the earlier rules.
