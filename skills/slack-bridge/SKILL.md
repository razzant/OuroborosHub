---
name: slack-bridge
description: Slack presence transport with durable delivery, directory discovery, provider updates, file transfer, message actions, and provider context.
version: 1.14.0
type: extension
entry: plugin.py
plugin_api: "2.0"
runtime: python3
permissions: [net, read_settings, widget, route, tool, companion_process, presence]
env_from_settings: [SLACK_BOT_TOKEN, SLACK_APP_TOKEN]
dependencies: [httpx, websockets]
when_to_use: User wants Ouroboros to receive Slack messages or files, reply in Slack conversations and threads, or send proactive Slack text messages.
timeout_sec: 30
companion_processes:
  - name: slack_socket_mode
    command: [python3, scripts/slack_daemon.py]
    runtime: python3
    restart_policy: on_failure
    max_restarts: 10
tools:
  - name: slack_send
    effect: message
    target: channel_or_user
    conversation: channel_or_user
    thread: thread_ts
    description: Queue a proactive Slack message or threaded reply with explicit Markdown, Slack mrkdwn, or plain text format, and answer with its outcome when that is known within ten seconds; a live call or a request_id used before is answered at once.
  - name: slack_user_info
    effect: read
    target: user_id
    description: Read one user's available Slack profile facts by exact user ID.
  - name: slack_conversation_info
    effect: read
    target: channel_id
    conversation: channel_id
    description: Read one conversation's provider metadata by exact channel ID.
  - name: slack_history
    effect: read
    target: channel_id
    conversation: channel_id
    description: Read one explicit page of conversation history without trimming message text.
  - name: slack_thread
    effect: read
    target: channel_id
    conversation: channel_id
    thread: thread_ts
    description: Read one explicit page of a thread using its root timestamp or a reply's.
  - name: slack_reactions
    effect: read
    target: channel_id
    conversation: channel_id
    description: Read one message's current reactions by exact channel and timestamp, with counts and possibly partial users.
  - name: slack_list_conversations
    effect: read
    target: []
    description: List one paginated conversation directory page with exact IDs and URLs.
  - name: slack_list_users
    effect: read
    target: []
    description: List one paginated user directory page with exact IDs and profile facts.
  - name: slack_lookup_user_email
    effect: read
    target: email
    description: Resolve one email to an exact Slack user ID when the provider permits it.
  - name: slack_members
    effect: read
    target: channel_id
    conversation: channel_id
    description: List one paginated member-ID page for an exact conversation.
  - name: slack_join
    effect: write
    target: channel_id
    conversation: channel_id
    description: Queue an explicit join of one public conversation by exact ID and keep its provider receipt.
  - name: slack_resolve
    effect: read
    target: query
    description: Return name/email/URL/ID directory candidates without guessing ambiguous matches.
  - name: slack_file_upload
    effect: message
    target: channel_id
    conversation: channel_id
    thread: thread_ts
    text: initial_comment
    description: Stage immutable bytes and queue Slack External Upload API delivery.
  - name: slack_file_download
    effect: read
    target: file_id
    description: Download one provider file into the skill state artifact directory.
  - name: slack_message_edit
    effect: message
    target: channel
    conversation: channel
    description: Queue an update of an own Slack message by exact channel and timestamp.
  - name: slack_message_delete
    effect: write
    target: channel
    conversation: channel
    description: Queue deletion of an own Slack message by exact channel and timestamp.
  - name: slack_reaction_add
    effect: gesture
    target: channel
    conversation: channel
    message: ts
    description: Queue adding this bot's reaction to an exact Slack message; a reaction is a gesture, not speech.
  - name: slack_reaction_remove
    effect: gesture
    target: channel
    conversation: channel
    message: ts
    description: Queue removing this bot's reaction from an exact Slack message; a gesture, not speech.
  - name: slack_pin_add
    effect: write
    target: channel
    conversation: channel
    description: Queue pinning an exact Slack message.
  - name: slack_pin_remove
    effect: write
    target: channel
    conversation: channel
    description: Queue unpinning an exact Slack message.
  - name: slack_bookmark_add
    effect: write
    target: channel
    conversation: channel
    description: Queue adding a bookmark to an exact Slack conversation.
  - name: slack_bookmark_remove
    effect: write
    target: channel
    conversation: channel
    description: Queue removing a bookmark by exact provider bookmark ID.
  - name: slack_api
    effect: write
    target: []
    sends:
      when:
        path: [chat.postMessage, chat.update, chat.postEphemeral, chat.scheduleMessage, chat.meMessage]
      target: body.channel
      conversation: body.channel
      thread: body.thread_ts
      text: body.text
    description: Call an actual Slack Web API method with a model-selected read or durable write effect; files.completeUploadExternal is refused, share files with slack_file_upload.
  - name: slack_receipt
    effect: read
    target: []
    description: Inspect provider outcome, uncertainty and Host history-report status by request ID.
icon: ui/icon.svg
contributes:
  - id: place
    provides: place
    label: Slack
    destination: vendor:Slack
    scope: account
    source: {route: status, refresh_s: 15}
    icon: ui/icon.svg
    settings: slack_presence
    facts:
      - any_message
      - direct_message
      - group_dm
      - mention
      - my_thread
      - from_bot
      - {id: signal.new_root, label: "New top-level post in a listed channel (connector setting)"}
    wakes: [direct_message, group_dm, mention, my_thread]
ui_tab:
  tab_id: slack_presence
  title: Slack Bridge
  icon: message
  render:
    kind: module
    entry: widget.js
    appearance: host
    start: auto
    span: 1
---

# Slack Bridge

Slack Bridge is a provider-neutral Slack transport. It receives Slack events
through Socket Mode, commits every acknowledged envelope to a local SQLite
queue, preserves exact Slack provenance, stages inbound private files with the
bot credential, and durably delivers text replies.

The skill does not decide who is an administrator, reinterpret slash commands,
or turn Slack messages into owner commands. It transports conversation events
and leaves identity, authority, memory, and turn policy to the host presence
runtime.

## Slack place

Connect Slack in Places using provider `slack` and the workspace Team ID shown
in the widget. The host selects the place by account and conversation. Suggested
wakes are direct messages, group DMs, mentions and my threads. A thread reply is
`my_thread` when this bot wrote the thread's root or any message of the captured
thread. A Slack thread is flat: every reply names the root's author as its
`parent_user_id`, and no message names a message it answers, so this bridge never
reports `reply_to_me`; whom a reply in a thread is for is the model's judgment,
with the [names](#people-an-event-names) it mentions and the thread's authors in
front of it. Up to 1.11.1 every reply under a root this bot wrote also carried
`reply_to_me`; a place that kept that wake without `my_thread` no longer wakes on
those replies until My threads is checked.
`signal.new_root` is an opt-in wake for an allowlist of channels; it is not
suggested. Every supported event reaches the host for capture; its typed facts
determine whether consciousness wakes. Bot messages carry `from_bot` and need an
explicit wake choice. `from_bot` follows the author's account (`users.info`
`is_bot`): a person who posts through an app, such as an AI assistant posting as
them, is that person and wakes like their typed message; the message then carries
`provider_facts.posted_via_app`. Only when Slack names no person, or the account
cannot be looked up, do the app or bot markers on the message make it `from_bot`.
Place notes supply behavior instructions.

### New top-level posts in listed channels

To wake on new top-level posts in chosen channels without waking
on their replies:

1. Under Settings › Slack Bridge, enter exact channel IDs in **New-root channel
   IDs** (`SLACK_NEW_ROOT_CHANNELS`), one per line. Commas and spaces also
   separate them. An ID such as `C0123456789` is at the bottom of the channel's
   About tab. Names, `#name` and other tokens are refused whole, and the list
   holds at most 100 IDs. Empty means none.
2. Save, then toggle the skill so the companion restarts with the new list.
3. In the Slack place's wakes, check **New top-level post in a listed channel**.

A `message` or `app_mention` event in a listed channel that posts a new message
(no subtype, `bot_message`, `file_share` or `me_message`) with no `thread_ts`
and no `edited` marker gets `new_root_signal: true` in
`message.provider_facts` and `signal.new_root` in the event's facts. Thread
replies, including those also sent to the channel, edits, deletes, reactions,
join or topic notices and posts in unlisted channels never get it. Only the
exact channel ID is compared, never a channel name or the message text. The
signal moves nothing: in a channel the post opens its own thread, where the
reply goes; in a listed direct or group chat it joins the chat's one
conversation, and the reply is a plain message there.

The list changes no admission. Every event is still captured and submitted, and
mentions, direct messages and my threads keep their own facts. A bot's post still
needs `from_bot` to wake. The fact is decided when the event arrives, so a changed
list applies to later events only. The bridge sends `signal.new_root` only to a
Host whose `/identity` advertises `presence_wake_signals: 1`, because an older
Host refuses an event naming an undeclared fact; there the provider fact remains
and the event's facts omit the signal. The status route reports
`new_root_channels`, the list the running companion uses, and
`new_root_channels_error` when it ignored an invalid hand-edited value.

The adapter negotiates `places_version >= 1` through `/identity`, omits
`binding_id`, and uses the dedicated `presence` permission. Older hosts still
receive an already-saved local binding ID and the legacy event shape. Existing
receipts and deferred work references remain valid. The injected Host Service
token is opaque and revealed only at authenticated loopback requests.

Queued sends re-read the place immediately before delivery. Silent or Paused
keeps the item held with its original identity and bytes; Active allows it to
resume. An unavailable policy lookup also holds until Ouroboros answers. When
Ouroboros refuses the skill itself (its grant, enablement, review or token), the
hold lasts until its access is fixed in Skills. Holds do not consume the
transport retry budget, and neither does stopping the bridge during the lookup.
A file upload repeats the lookup before its bytes and before completion, under
the same rule, and names its thread each time: a Silent or Paused thread holds
the file even where its channel is Active. A queued file also keeps the account
it was queued under and what Ouroboros then said about its place; see
[where a waiting file may go](#where-a-waiting-file-may-go).

## Slack app setup

1. Create a Slack app from `manifest.json` and enable Socket Mode.
2. Create an app-level token with `connections:write` and save it as
   `SLACK_APP_TOKEN`.
3. Install the app and save its bot token as `SLACK_BOT_TOKEN`.
4. Grant both settings to this reviewed skill, then enable it.
5. Connect the Slack place and choose its wakes and notes.
6. Invite the bot to channels where it should participate.
7. Optionally list channels for [new top-level posts](#new-top-level-posts-in-listed-channels).

Every DM, MPDM, public channel, and private channel event that the installed app
can receive is transported; the host place decides admission. Invite the bot where Slack requires explicit
membership; there is no second bridge-local admission allowlist. The new-root
channel list only adds a fact to some events.

Every file a Slack message declares becomes one entry of the event's
`message.attachments`: its Slack ID, name, type and size, the curated file facts
Slack supplied (such as `title`, `mode`, `external_type`, `external_url`,
`permalink`, `file_access`) and what staging observed. Bytes from Slack's
authenticated `url_private` locations are downloaded into the skill state
directory and submitted to the host (`content_available: true`; `staged_as` is
the staged file's basename, up to 180 characters after its ordinal; the host
derives its attachment label from it but may shorten or normalize that label, so
the two need not match exactly). A file this attempt could not stage is
described with `content_available: false`, `stage_error` and
`stage_error_details` while the message and its other files are still
delivered: no private URL, a URL outside the private-file host (for example a
Google Drive document), beyond ten files or 50 MiB of accepted bytes, a
redirect, or a completed HTTP answer other than 408, 429 or 5xx. That is a
fact about this attempt, not a promise the file stays unavailable. A 408, 429
or 5xx answer, a network failure or a local write failure keeps the message
queued and retried. `content_available` describes the bridge's staging; the
host attachment manifest decides what the model can open. Credentialed URLs
(`url_private*`, `permalink_public`) and previews are never placed in the
event, including the file lists of edited and deleted messages.

Rows queued by an earlier bridge version keep the file declarations they were
stored with: those versions dropped files without a private URL (such as
external or ID-only files) and their curated facts, and that is not recovered
from raw storage on upgrade. Such a row drains with what it kept, and a message
an earlier version ignored stays ignored.

`slack_file_download` exposes the same provider-authenticated path for a file
ID. Because those reads carry the bot credential, they are confined to Slack's
documented private-file host `files.slack.com`: another scheme, an embedded
userinfo component, a non-443 port, an IP literal or any other hostname is
refused before the request is built, and a redirect response is refused rather
than followed, so the credential is never replayed to another origin and a
login-page redirect is never staged as a file's bytes.

Outbound `slack_file_upload` copies immutable bytes into the skill state
directory at enqueue; the companion then runs Slack's three-phase External
Upload API. One physical upload allocates a fresh slot
(`files.getUploadURLExternal`), streams the staged bytes to that slot's upload
URL and completes it with `files.completeUploadExternal`, the only call that
shares the file. Slack discards a slot that is never completed. The body is
read from one open descriptor in 256 KiB writes, with the descriptor's length
as Content-Length; it is never chunked and never sent on to a redirect. The
client's 30-second timeout applies per write rather than to the whole file;
an individual chunk can still time out on a sufficiently slow link. Only HTTP 200 counts as accepted, and
an `OK - N` answer naming another length is refused before completion.

Until completion starts nothing has been shared. A failure that may change on
retry (a lost or malformed answer, a transport error, HTTP 408, 429 or 5xx,
`internal_error`, a length mismatch) is retried automatically with a new slot,
after any `Retry-After`. One request makes at most three physical uploads, and a
claim that ended without a record of why, as after a crash, counts as one even
before any request. An explicit
refusal (for example `invalid_auth`, HTTP 413 or a redirect) is final, as is a
staged copy that cannot be read.

The place is checked before the slot, before the bytes and before completion,
and a hold never counts as an upload. When the place is closed, Ouroboros does
not answer in time or the bridge is stopped during a check, the upload returns
to the queue. The next claim continues it: with a new slot if no byte had left,
or with completion of the same `file_id` if Slack had accepted the bytes and
the receipt shows that completion never began. The slot's upload URL is dropped
at a hold, so each hold between the slot and the bytes leaves one slot unused;
Slack discards it. The bridge then waits 5, 10, 20, 40 and from there on 60
seconds before the next claim, and counts those slots in `unused_slots`. Any
other hold asks again after 5 seconds and allocates nothing.

For a member ID the bridge opens the direct conversation first, checks that
conversation's place, and uploads and completes the file there.

### Where a waiting file may go

A file can wait through a new Slack sign-in or a reconnected place, so
`slack_file_upload` fixes the account and address at the call. It reads the
sign-in once and asks the Host about the exact conversation and thread. It
keeps the first confirmed place with the file. Completion uses the address
the last check asked about.

**The account** is the workspace and bot signed in at the call. A worker signed
in as another one holds the file; it goes out once the bridge is signed in as
the first one again. Before the first sign-in the tool queues nothing.

**The place** comes from the Host, when its `/identity` reports
`presence_place_binding_version: 1`:

- *A place covers the destination.* Every later check is about that connection
  only. A place that was disconnected, connected again or changed to exclude the
  destination holds the file, also when Slack already has its bytes.
- *Confirmed unbound*: a binding with an empty `place_id`, the Host's answer for
  a workspace without places. The file waits for an Active place covering the
  same address. If one is added while it waits, the file follows its current
  state.
- *Host temporarily unreachable*: the worker asks again about the same queued
  address before contacting Slack. It keeps the first binding it confirms, and
  only proceeds when the Host allows the write. Waiting uses no upload attempts.
- *Unresolved*: the Host says it cannot attribute the destination (a `null`
  binding), or its first answer cannot be read. The file is held with its bytes;
  the receipt explains what is needed to send it again.

If the Host did not answer, the place of the turn that called the tool still
counts for a file to that turn's own conversation and thread. The file then
waits, and goes when the Host names the same place and it was not connected
again since the turn began.

For a member ID the question is about the direct conversation Slack last named
for that person. Before the bridge knows one, it can only ask about the
workspace. A first file to a person who has a narrower place of their own is
then held, and the next one goes.

A Host without this version is asked for the place's current state, as before.
It cannot clear a file that already carries a binding.

For an unresolved file the tool returns `state: "held"` and the `reason`, and
`slack_receipt` shows the reason of every held file. A file held for its account
or its place connection keeps its row and bytes, is looked at again once a
minute and does not hold back later messages in its lane. Where the reason says
to send it again, use a new `request_id`. The held row never moves to another
connection, repeating its `request_id` returns the same held file, and it stays
listed.

Files queued before 1.13.2 carry none of this. On upgrade the bridge fills in
the workspace only from its own records: the sign-in in effect when the file was
queued, or the Slack event its author was answering. Without either the file is
held and has to be sent again. The bot is not compared, and the place is asked
about by its current state, because no record says which connection the file was
queued for. Holds that 1.13.1 counted as uploads are given back once; attempts
that ended any other way, or left no record, stay counted. Finished rows are not
changed.

### Completion and receipts

Immediately before completion, after a last Place check, the outbox marks the
send. From then on an unknown outcome (answer lost, HTTP 408/5xx, malformed,
`internal_error` or `fatal_error`, cancellation, a crash) stays `uncertain` and
is never repeated. An upload whose completion started is retried, with a new
slot, only after 429, a request that never left (connection failure) or
Slack's own answer `file_not_found`, which show that completion did not apply.
Slack documents `file_not_found` as "Could not find the file from the upload
ticket"; it may have discarded one that waited. Only that ticket is dropped: the
retry keeps the request, its account and its place binding. An old slot's
URL is never posted to again, no ticket is completed after an unknown outcome,
and bytes whose outcome is unknown are never completed.

While an upload runs, its claim's 120-second lease is extended every 30
seconds, through the body, a slow answer and completion, and the extension ends
with the upload. A worker whose claim expired or was replaced before the
completion marker stops there, without completing or removing the staged copy,
and never changes a row another claim has taken. A claim lost after the marker
(a process stalled past its lease) does not interrupt the started completion:
lease recovery settles the row `uncertain`, and the worker only logs its late
result.

`slack_receipt` lists each physical upload in `upload_attempts`: the attempt
number, the provider `file_id` once Slack returned one, the last phase entered,
`declared_length`, `bytes_sent` (handed to HTTP, an upper bound of what Slack
received), `acknowledged_length`, the byte outcome (`not_sent`, `sending`,
`accepted`, `rejected`, `length_mismatch`, `unknown`), the completion outcome
(`not_sent`, `started`, `completed`, `refused`, `not_applied`, `unknown`), the
attempt's outcome and a failure class with its provider error code. They are
observations, recorded before each next phase but not atomically with provider
answers: a delivered receipt can follow an attempt whose bytes are unknown, and
an attempt cut short by a crash shows its last recorded phase. An upload keeps
one entry through its holds: its outcome is `held` while it waits, and the claim
that continues it updates that entry. `unused_slots` is present once a hold left
a slot unused. When Slack
answers slot allocation or completion with `missing_scope`, that attempt's
`failure` also keeps the `needed` and `provided` scope lists Slack sent, under
the read tools' names, and a short `hint`. A list that is absent, or holds
anything but scope names, is omitted and never filled from the app manifest or
settings. Those three are the only fields this diagnostic adds to `failure`.
Retention outside it is separate and unchanged: a failed attempt can still keep
`file_id` and `acknowledged_length`, and a successful completion's whole Slack
JSON answer is stored as the part's `provider_result`. A failed upload's whole
answer is not stored. Outcomes and retries are the same, and earlier attempts
stay as recorded. The slot's upload URL is neither stored nor logged; the request
log masks any URL that is not a Slack Web API method. A recorded file can be
inspected with `slack_api` (`effect="read"`, `files.info`). The staged copy is
removed when its current worker records a terminal state, and the caller's
original file is never touched. A crash-recovered uncertain row can retain its
staged copy for inspection.
Completion without a requested channel keeps the file private at Slack;
`completed` describes that API outcome, not evidence of sharing into a conversation.
Each staged copy gets its own random file name: `request_id` stays an opaque
dedupe key, and a retry with the same ID keeps the first copy's bytes. The
bridge never claims a provider-side exactly-once mutation.

`slack_list_conversations` and `slack_list_users` remain one-page low-level tools:
follow `next_cursor` yourself and treat `complete=false` as incomplete.
`slack_resolve` handles directory pagination internally for names and returns
all matching candidates without choosing a person. Exact IDs, Slack mentions,
conversation/profile permalinks and user emails use direct provider lookups.
It never joins a channel or links identities as part of resolution.

Name scans share a credential-scoped directory cache in the existing bridge
database, reused across queries for up to five minutes. Results disclose
`observed_at`, `cache_hit`, `cache_age_sec`, `coverage`, `entries_scanned`,
`pages_fetched` and `complete`. `refresh=true` starts a new scan; omit `cursor`
then. Exact lookups always use the provider. A directory snapshot is not an
atomic Slack export and may change while being scanned. Private rooms that the
credential cannot see remain invisible; profile observations do not grant authority.

A scan fetches at most 50 pages and spends at most 45 seconds inside the
60-second tool call. `limit` is page size (default 200), not a result count.
Timeouts, missing/repeated cursors and rate limits return partial candidates,
`complete=false`, an error and the available `next_cursor`. Honor
`error.retry_after` before continuing with the same query/kind and cursor.
The cache retains traversed pages across continuation calls; an incomplete
empty result is never a cached proof that someone is absent. If no cursor is
available, retry with `refresh=true`. A caller-supplied cursor without a saved
prefix reports `coverage=from_supplied_cursor`, even at the provider's last page.
Very broad substring queries may still exceed the host's result-size limit;
refine the name or use an exact ID/email. The resolver does not silently prune
candidate matches to fit that limit.

`slack_lookup_user_email` uses Slack's exact `users.lookupByEmail` method.
`slack_members` lists member IDs,
while `slack_join` is an explicit provider mutation: it is queued in the same
durable mutation outbox as the other writes, returns a `request_id`, and its
provider result, terminal refusal (`already_in_channel`, `is_archived`, a
missing scope) or uncertainty is read with `slack_receipt`. It is never an
automatic fallback for a failed history read.

Message edits, deletes, reactions, pins, bookmarks and channel joins use the
durable mutation queue and retain the provider response or an explicit
failed/uncertain result. Every tool returns one JSON object encoded as text, so
a result is machine-readable exactly as documented here.
The app manifest must be reinstalled in a workspace after scope changes; an
edited public manifest does not grant scopes to an already-installed app.

## Provider context and on-demand reads

After the Socket envelope is durably accepted, the inbound worker looks up its
exact author with `users.info` and room with `conversations.info`. A message in
a thread, and a top-level channel message, which opens its own thread, also read
`conversations.replies` at that thread's root. A channel root with no replies
returns its one message; a queued root can already have later replies at
processing time. A top-level message of a direct or group chat reads no thread:
the chat's own conversation holds the exchange, and `slack_history` reads more.
Other event kinds read thread context when they carry a thread timestamp, except
reactions, which read at most [their target](#reactions). Cursor pages
share the same ten-second provider-I/O budget (page size 200). These
observations run concurrently outside the Socket acknowledgement handler. The
worker saves their results, sources and observation times in the existing inbox
before submitting to Host. A retry or restart reuses that event's snapshot;
a subsequent event gets a fresh snapshot. Existing submitted rows retain their
original Host reference.

`conversation.thread_history` carries the currently accessible thread, including
messages newer than the triggering event. It preserves full provider message text,
author IDs, creation/edit timestamps and blocks; files use the same curated facts
as live messages, without credentialed URLs or previews. `observed_at` and
`completed_at` date the scan, not the original speech. This is a current provider
view, not a reconstruction of past revisions or an atomic export. `complete=true`
means the provider returned no more pages, not that the credential could see every
message ever posted. A later-page failure preserves the received prefix as
`partial`, with the error and available cursor. A first-page refusal is
`unavailable`; neither is an empty complete history. `continuation` names an
explicit `slack_thread` read, or a timestamp range when Slack supplies no cursor.

History is context for this one event. It creates no extra inbox events, replies,
new work or obligation to answer; the model judges meaning and participation.
A Host that retains Presence context sources exposes this dated snapshot through
the incoming row's `memory_read(source_ref=...)` address for later turns. Older
Hosts still receive the full current-event context but do not supply that later
reader. Reading a retained source does not refresh Slack; `slack_thread` does.

The model sees available display/real names, Slack username, profile fields
(including email and title when returned), timezone, channel name/type/topic/
purpose, and the workspace name already supplied by `auth.test`. Exact actor,
workspace, channel and thread IDs remain unchanged. Missing scopes, rate limits
or failed lookups appear as explicit `unavailable` observations; the original
message still reaches Presence. Empty or absent fields are not invented. A
stored observation describes the recorded moment, not a claim that the profile
is still current. `slack_user_info` and `slack_conversation_info` can obtain fresh
provider data on demand. Provider profile facts do not link people, infer roles
or grant system ownership; those judgments stay with the model.

### People an event names

The same capture names the people the event names. `message.mentions` lists each
explicit mention of the message (`provider_facts.mentioned_user_ids`, in that
order) as `{"id", "name", "is_self"}`, and `conversation.thread_history.authors`
lists the captured thread's authors the same way, in the order they first wrote.
`name` is the profile's display name, else its real name, else `null`. `is_self`
is true only for this bot's own `self_user_id`, so it is never true while that ID
is unknown. A bot message without a user ID is not an author; its `bot_profile`
stays on the message. The raw `provider_facts` are unchanged. Both lists are
observations: neither says whom a message is for. A Host that does not read them
ignores them.

Each person is read at most once per event: the author's own `users.info` lookup
above, else a name this credential observed within a day (an earlier event's
`users.info` read, or the users.list scan `slack_resolve` keeps), else one
`users.info` read. At most four reads run at once and they share one ten-second
budget; once Slack limits the rate, the reads still waiting are not sent, because
later events' author lookups share that limit. A person still unread then, or
refused, keeps an older name when one is known and is `null` otherwise. The saved
snapshot keeps each name's source, time and error, so a retry resubmits the same
names; `slack_user_info` reads a person afresh. Events captured by an earlier
version carry neither list.

Names are kept as one row per person and credential in the bridge database's
directory cache, about 200 bytes each (ID, name, source, time). They grow with the
number of distinct people named, not with message volume: a workspace of 2,000
members holds at most about 0.4 MB, and a newer read replaces its row in place. A
rotated credential starts rows of its own; the old ones stay until the skill's
state is removed.

`slack_history` and `slack_thread` fetch one page per call and preserve full
provider message text, timestamps, author IDs and thread fields. These explicit
tools do not retrieve a directory, feed historical messages into Presence as new
events, or change the transport's intake cursor. The automatic thread observation
above uses the same provider reader across pages. Use `slack_user_info` to resolve
an author ID. `slack_thread` takes the root message's timestamp or a reply's,
and also returns the root when Slack includes it. Follow `next_cursor` with the same
filters until `complete=true`; `has_more=true` without a cursor remains explicitly
incomplete and requires an explicit timestamp-range continuation. `oldest`,
`latest`, and `inclusive` expose Slack's normal time filters. Requested page size
is not a completeness guarantee; Slack's app classification may reduce it.

The app manifest declares `users:read` for profiles, `users:read.email` for email,
and `channels:read`, `groups:read`, `im:read`, `mpim:read` for room metadata.
History uses the corresponding existing `*:history` scopes. Existing apps need
the corresponding granted scopes; merely editing this file does not grant them.
All reads use the existing bot token. Method-specific bot-token restrictions,
conversation membership, scopes and rate limits remain provider facts: a refusal
returns its error code, HTTP status, required scopes when supplied, and retry
delay instead of pretending the result was empty. No automatic account login or
HTTP retry is introduced.

## Inbound provider updates

The manifest subscribes to `app_mention` with the `app_mentions:read` scope as
well as the existing message subscriptions. An invitation via a mention may
arrive without a corresponding general message event; it is admitted with its
exact provider identity. If `message` and `app_mention` describe the same workspace, channel,
message timestamp, text and provider revision, both envelopes are durable but
only the first starts a turn (`duplicate_message_surface` on the second).
Original revisions use the message timestamp; edits use `edited.ts` or their
change-event timestamp. A later metadata update retaining an old edit stamp is
still a separate change. Ordinary messages without mentions, real edits,
deletes and reactions retain their existing admission. This adds no rule about
who should answer or who is an owner.

Every accepted event carries `message.sent_at`, Slack's own send time of its message as an ISO
time (a reaction's is when it was made), and `message.edited_at` says when the words were
last edited: Slack's `edited.ts`, or the change event's own time when a `message_changed`
changed the words without a newer stamp. An unfurl or a file change edits no words. Neither
is the bridge's receipt time, and an unreadable one is left out.
Accepted events expose the authenticated bot's `self_user_id`, when known, in
`message.provider_facts`. Current messages also retain `mentioned_user_ids`
from explicit Slack `<@ID>` tokens and rich-text user elements, plus the
provider's `parent_user_id` when supplied, and `new_root_signal` for a new
top-level post in a [listed channel](#new-top-level-posts-in-listed-channels). For edits these facts describe the
current nested message, not its previous revision; reactions and deletes do
not acquire current-message mention or parent facts. Missing fields remain
unknown, including in older persisted events. Mentions are occurrences, which
may be quoted, and the parent is the thread-root author; neither establishes
the intended addressee or an obligation to reply. The model decides whether
to participate. All otherwise admissible messages still reach Presence.

Message edits (`message_changed`) are normalized from Slack's nested
`message`/`previous_message` objects while both objects remain in provider
facts. When both snapshots identify the same message and contain matching
content, a revision that changes only what Slack keeps beside the words does not
start another Presence turn: `language`; the `edited` marker and the editor's
`source_team` and `user_team`; the state of the thread the message roots
(`reply_count`, `reply_users`, `reply_users_count`, `latest_reply`, `is_locked`,
this bot's own `subscribed` and `last_read` marks, and the root's own `thread_ts`);
and the `block_id` Slack generates again for unchanged blocks. Deleting a reply,
for one, re-sends its thread's root with only the bot's read mark gone; up to
1.11.1 that woke the bot as if the root's author had written again. The complete
envelope is still committed as `ignored` with reason `message_content_unchanged`
before acknowledgement. Every other field, including unknown fields, remains in
the comparison, so new words, files, attachments such as a link unfurl and a
deleted root's tombstone still reach the model; missing comparison facts do not
suppress an update. Real edits retain their original message timestamp and still
reach the model. Slack documents automatic language detection as one source of
[`message_changed`](https://docs.slack.dev/reference/events/message/message_changed/).
This snapshot comparison does not recover an original message missed while
disconnected: an unchanged revision remains ignored even if it arrives first.
The automatic thread observation can recover accessible earlier speech as context;
it does not replay that speech as new inbox work.
A delete's `message_id` is the deleted message (`deleted_ts`, else
`previous_message.ts`) and its `thread_id` is that message's conversation;
the deletion's own timestamp stays its `event_ts`, and `deleted_ts` and the
previous message remain provider facts. Deletes already queued by an earlier
version keep the identity they were stored with.
`reaction_added` and `reaction_removed` preserve the reacted message ID,
reaction name, actor and `item_user`; [Reactions](#reactions) describes what they
become. Blocks-only messages are accepted when `blocks` carry
content even if Slack's `text` field is empty. Other bot/app events remain
provider facts and can reach Presence; the bridge drops only its own bot/app
events using the authenticated identity, preserving self-deduplication and
avoiding reply loops. These updates use the existing ordered inbox, host
adapter, and LLM-selected silent/message outcomes; no keyword or semantic gate
is added by the transport.

## Reactions

A reaction can be the whole social response: it shows you understood, saw or
laughed without another message. It is optional, it is not speech, a read
receipt or agreement, and an early gesture does not replace a promised result.
This bridge has no emoji dictionary and no required sequence of gestures.

**As a response (1.12.0).** `slack_reaction_add` and `slack_reaction_remove`
declare `effect: gesture` with `message: ts`. A Host that knows gestures can offer
them beside `slack_send` for the message that woke a turn, with `channel` and that
message's `ts` filled in. The reaction stays an act on that message, never the
turn's words or evidence of finished work. A Host that predates gestures reads the
unknown effect as an undeclared write: Silent, Paused and Advises refuse it as
before, and it offers no reaction door. Arguments, queue and receipts are unchanged.

**Incoming.** With a Host whose `/identity` says `presence_reaction_context: 1`
(strictly that integer, read when the bridge meets the Host; a supported or
unsupported answer is kept until the bridge restarts, and only an unreachable Host is
asked again), each
`reaction_added`/`reaction_removed` on a message becomes an event with empty
`text`, no attachments and `event.message.reaction` (contract version 1):

- `change` is `add` or `remove`, with the one value this event names in `new` or
  `old` as `{"type": "name", "value": "thumbsup::skin-tone-2"}`. That is a delta:
  it says nothing about other reactions on the message.
- `target.message_id` is the exact reacted message. `target.resolution` says
  whether `event.thread_id` is proven. `resolved` comes from an exact
  team+channel+message record (this bridge's inbox, or the creation receipt of its
  own posted text) or from one narrow `conversations.replies` read of that
  timestamp when no record exists. A top-level channel message keeps its own
  timestamp as its conversation; a top-level message of a direct or group chat
  belongs to the chat's own conversation (a proven, empty `thread_id`); a reply
  names its proved root. No retry and no history scan follow. Refused,
  rate-limited or empty reads leave `unresolved` with an empty
  `thread_id`, never a thread named after the reacted message, and the read's
  error stays in `provider_facts.reaction.target_lookup`.
- `target.author` holds what is known (`item_user`, or the retained or read
  message's user, and `is_self`). `target.excerpt` holds up to 500 characters with
  `truncated: true` whenever words were cut; the full retained or read message
  stays in `target_lookup`. An own message's excerpt is the text this bridge sent,
  so a later edit of it is not reflected.
- `actor.kind` is `user`: one person or bot, not necessarily the owner.
  `message.sent_at` is the provider's `event_ts`. Other bots' reactions keep their
  `from_bot` fact and the bridge's own stay dropped.

The Host, not this bridge, decides that a reaction starts no focus. Reactions on
files and other non-message items have no message target and stay ignored.

**On an older or unknown Host.** A reaction is not delivered, not read from
Slack and not listed in transport queues, because that Host cannot promise not to
wake on it. It stays in this bridge's inbox as `ignored` with reason
`reaction_host_context_unavailable`, counted by `reactions_withheld`.
`status` shows `reaction_context_state: update_required`. It is never replayed
after an update, as a live arrival or as history. Ordinary messages are
unaffected. Reactions already submitted before this version keep their references.
One exception: a transport queue snapshot saved before this version may already list
a reaction. A retry repeats its saved observation unchanged, so that snapshot still
goes to the Host as it is. No snapshot taken from this version on lists one.

**Reading on demand.** `slack_reactions` reads one message's current reactions with
Slack's `reactions.get` (`full=true`), by exact channel and timestamp, a reply's
included. It is a declared read, so it stays available in Advises, Silent and Paused
places, with the bot credential and the existing `reactions:read` scope. Each row
keeps Slack's `name`, `count` and `users`. `count` covers everyone who reacted, and
`users` may list only some of them, as
[Slack documents](https://docs.slack.dev/reference/methods/reactions.get/). A message
without reactions gives `reactions: []`. A deleted or unknown message returns
`ok: false` with its provider code, such as `message_not_found`, not an empty list.
The read keeps no state and creates no event.

`slack_thread` with a reply's timestamp reads the message and its conversation.
Slack's `conversations.replies` page does not document a `reactions` array. When one
is present it is passed through whole, and its absence is not proof of no reactions.

**Outgoing.** `slack_reaction_add` and `slack_reaction_remove` use the durable
mutation queue with the bot's identity and return `queued`. Surrounding whitespace is
removed from `channel`, `ts` and `name` once, so the place check, the write, the
target lookup and the receipt all name the same message; a row queued earlier is read
the same way. `slack_receipt` then shows each outcome:

| Provider answer | Receipt | Meaning |
| --- | --- | --- |
| ok | `delivered`, `effect: applied` | This write took effect. |
| `already_reacted` | `delivered`, `effect: already_present` | This bot's reaction was already there. No new effect. |
| `no_reaction` | `delivered`, `effect: already_absent` | This bot had no such reaction. Others' reactions are not implied. No new effect. |
| Documented permanent refusal | `failed`, once | The next queued item proceeds at once. |
| Lost response, 408/5xx, `internal_error` | `uncertain`, once | Never sent again. |
| Rate limit | retried, bounded | No effect is claimed meanwhile. |

Silent and Paused hold the write as for any other mutation. Just before the write
the bridge re-reads the place in the thread that the target's retained record names,
the same thread its receipt names. So a reaction queued while active is held once
that thread's own place is Paused, even under an Active channel. A target with no
record is checked as the channel's, as before. The tool declares only the channel,
so the call-time guard sees the channel's place, and such a thread's hold comes at
this re-read. Reaction writes queue per reacted message, the same `channel` and `ts`.
A held reaction keeps its place only ahead of later reaction writes to that message,
which keep their queue order whatever name they carry. That holds even when the
message's record arrived after the first write was queued, and for rows an earlier
version queued. Top-level sends, edits, pins, uploads and reactions to other messages
in that Active channel go on meanwhile. In exchange, a reaction is no longer ordered
against those other writes in its channel. `slack_api` calls of `reactions.add` and
`reactions.remove` that name a `channel` and `timestamp` share that message's queue.
Their bytes and handling are unchanged. A Host advertising
`presence_explicit_completion: 1` also receives `/presence/delivery` with empty
text, `message.kind: "operation"` and a typed `message.reaction`
(`operation`, `new` or `old`, `target`, and `effect` when it took effect); other
Hosts keep only this local receipt, and `reaction_history_limitation` says so. A
report frozen for a Host that no longer advertises it stays pending and is not sent;
`history_report_error` says an update records it. Because the bridge keeps its last
`/identity` answer until it restarts, a Host's capability change reaches a running
bridge at its next restart, and the report is sent then if the Host advertises it.
`slack_api` writes to `reactions.add` remain generic operations.

Queued rows from an earlier version become this event shape when they are claimed.
Their target is looked up the same way unless a saved provider snapshot predates
it, in which case they are `unresolved`.

## Generic Slack Web API access

`slack_api` is the narrow provider escape hatch for methods that do not yet
have a dedicated convenience tool. The `path` is one actual Slack Web API
method name (for example, `conversations.list` or `chat.postMessage`), and
the existing bot credential is supplied by the client; callers never provide
or persist a token. The model selects the provider effect separately from the
HTTP transport method: `effect="read"` executes a read immediately, while
`effect="write"` (the default) queues either GET or POST in the durable
mutation outbox. Slack documents some writes over GET, so the HTTP verb cannot
establish read-only behavior. Writes use a stable `request_id` when the
caller supplies one, provider receipts on completion, and an explicit
`uncertain` result when the response may have been lost after acceptance.
Use `slack_receipt` with that request ID to inspect each durable part's provider
result, failure or uncertainty and the separate Host history-report state.
For `chat.postMessage`, confirmed provider message/channel/timestamp facts
create a speech delivery report through the existing Host history path. For
other provider methods, select `result_kind="message"` only when the write
creates speech; the report still requires those actual provider facts.
`result_kind="operation"` retains the operation receipt without creating
new speech. The method/path validator
rejects full URLs, traversal and malformed method names while leaving the
provider's own scopes, method validation and errors authoritative.

`slack_api` refuses exactly one method, `files.completeUploadExternal`, for every
effect, HTTP verb and spelling of its name, before any request or queue entry,
and also when an earlier version had queued it (`failed`, `uncertain: false`).
That method shares uploaded files, with a comment, into conversations, and the
generic tool did not declare such a share as a message. Since 1.12.2 two things
are no longer possible: completing an upload that was started outside
`slack_file_upload`, and sharing several such files with one call. Files are
shared with `slack_file_upload`; slot allocation (`files.getUploadURLExternal`)
and every other method remain available.

Profile, conversation, history and thread reads use GET query parameters because
Slack's read methods do not reliably consume JSON POST arguments; message sends
continue to use POST JSON.

References: [conversations.list](https://docs.slack.dev/reference/methods/conversations.list/),
[users.list](https://docs.slack.dev/reference/methods/users.list/),
[users.lookupByEmail](https://docs.slack.dev/reference/methods/users.lookupByEmail/),
[conversations.members](https://docs.slack.dev/reference/methods/conversations.members/),
[conversations.join](https://docs.slack.dev/reference/methods/conversations.join/),
[files External Upload](https://docs.slack.dev/messaging/working-with-files/),
[users.info](https://docs.slack.dev/reference/methods/users.info/),
[conversations.info](https://docs.slack.dev/reference/methods/conversations.info/),
[conversations.history](https://docs.slack.dev/reference/methods/conversations.history/),
[conversations.replies](https://docs.slack.dev/reference/methods/conversations.replies/).

## What a send answers (1.14.0)

`slack_send` waits up to ten seconds for its message and answers with what became of it.
A live call and a `request_id` used before are answered at once.

| `state` | Meaning |
| --- | --- |
| `delivered` | Slack accepted it. `channel` and `confirmed_message_ts` name the new messages, as the edit and reaction tools take them. |
| `failed`, `ok: false` | It did not arrive, for the reason in `error`, and is not tried again. A corrected message needs a new `request_id`. |
| `uncertain`, `ok: false` | Nobody can tell: it may already have reached the person. Nothing is sent again. Read that conversation before repeating it. |
| `queued`, or `held` with the `reason` | Still open: an earlier message of that conversation is not finished, Slack limits the rate, the place is Silent or Paused, or the bridge is not running. |
| `saved` | The message is saved, but whether it is still open or has ended could not be read just then. |

`note` stands right after `state`. A text over 3,900 characters goes as several messages,
its parts. If only some have arrived, `note` says how many Slack confirmed, and
`confirmed_message_ts` names them. The first part that ends badly ends the wait and is
the answer, and `note` says which it is. The other parts are tried all the same, so read
`slack_receipt` and send again only what is missing.

For an open message `note` says how its end becomes known. Either it gives the
`slack_receipt` call that reads it, or it promises that a bad end comes back to the work
that sent the message: to the work itself while it runs, later to its room or its result.
Of several parts, the first to end badly comes back. A delivered message is not
announced. The promise is made only when all of this holds:

- a work made the call, with a `request_id` not used before;
- when the message was queued, the bridge knew an Ouroboros whose `/identity` says
  `presence_delivery_version: 1` and `presence_undelivered_return: 1`;
- the last look could read the message and found no part that had ended badly.

A `request_id` used before queues nothing: the answer is the saved message's present
state, or `request_id_conflict` when that ID belongs to another conversation or thread,
an upload or another action. A blank one counts as none, and the answer names the new one.

Uploads, edits, deletes, reactions, pins, bookmarks, joins and `slack_api` writes answer
at once, as before. A bad end of any of them but a reaction, a `slack_api` message
included, is reported to nobody: `slack_receipt` shows it.

The last look of the first call marks the parts still open. The first of them to end
`failed` or `uncertain` has its report written, in the same step, with
`message.answered: true`, the cause in `message.error`, which part it is in
`message.part` ("2 of 3") and, in `text`, the words that did not arrive. The other parts'
reports, and that of an end the tool answered itself, never carry the mark.

The companion keeps what `/identity` advertises in the bridge's store
(`presence_undelivered_return`), where the tool reads it, and clears it whenever it starts
and stops. It asks only until Ouroboros has answered. Another version of Ouroboros is
known once the bridge starts again, which it does whenever Ouroboros restarts.

**Upgrade.** The outbox gains the column `answered`, 0 for every earlier row. After a
rollback 1.13.3 queues and sends from the same file and reports what is already written
there, the mark included; a message that it ends itself does not come back.

## Delivery behavior

- Socket envelopes are acknowledged only after their durable SQLite transaction
  commits.
- Slack retry envelopes and duplicate event IDs are deduplicated.
- An inbox lease names the process that works on the event. A starting companion
  returns the leases of processes that are gone to the queue, so a message in hand
  when the bridge stopped continues at once, in order and as the same event. A
  process that still runs keeps its leases; so does one that was killed and whose
  end the system does not confirm. Expired inbox leases and outbound leases that
  never began a provider write are reclaimed. An outbound write whose receipt was
  not durably recorded becomes `uncertain`, with no automatic resend.
- Admission is ordered per conversation while independent conversations run
  concurrently. A conversation is a thread, a top-level channel message's own
  thread, or the whole flow of a direct or group chat. Deferred and continuing
  work retain their durable reference and polling, but allow later messages of
  the same conversation after the initial acknowledgement.
- The companion runs two inbound pools, each of the configured inbound worker
  count. Input workers only submit events that have no Host reference yet. Once
  a reference is durable, the input worker queues any speech its envelope
  already carries and releases the row. Observation workers poll stored
  references. Output polling therefore never occupies an input worker, with
  any Host version.
- Retryable refusals and connection failures before sending have at most five
  attempts; a file upload makes at most three physical uploads. A text that Slack
  refuses for what the same request would meet again (the bot is not in the channel,
  the channel is archived or read-only, the person is unknown or deactivated, a scope
  or a valid token is missing) ends `failed` at once (1.14.0). An ambiguous
  write result ends `uncertain` on its first occurrence; failed and uncertain
  items no longer block later messages in the same lane.
- Outgoing writes keep queue order within one lane. For sends and most mutations,
  a lane is one thread, or a conversation's top level. For reaction writes, it is
  the reacted message. A held or in-flight item holds back only its own lane; a
  file whose [account or place connection](#where-a-waiting-file-may-go) changed
  or was never confirmed does not hold back even that one.
  A lane is named by the target as queued: a send to a user ID finds its DM
  channel only when it is sent, so it is not ordered against writes that name
  that DM's channel ID.
  Opening the store moves live reaction rows, including such `slack_api` calls,
  that an earlier version queued per channel into their message's lane. Each claim
  does the same, so a row an older process queues later is ordered too. Their
  lease, send marker and bytes stay the same.
- Long outbound text is split into Slack-safe chunks before it enters the
  durable outbox.
- The Widgets card says first whether the link works and what needs attention, then
  totals since install and folded details; it shows when the status was read and keeps
  refreshing. It never shows tokens or message contents.

Save settings before enabling the skill, or toggle it after a settings change.
An absent settings file simply means "not configured yet". A settings file that
exists but cannot be read, is not JSON, or is not a JSON object is reported as
`binding_state: "unreadable"` with `local_settings_error` in the status route,
the companion refuses to start on it, and saving settings returns HTTP 409
without overwriting the bytes nobody could parse. Opening the settings form
reads the saved Binding ID, worker counts and new-root channel IDs back without
writing anything, so changing one field keeps the others; an unreadable file
answers that read with 409 as well, which disables Save. Saving keeps fields the
form does not show, stores the channel IDs as a normalized list and refuses an
invalid list with HTTP 400, leaving the file unchanged.

Delivery is durable and retries are bounded. Immediately before a provider
write, the outbox persists an attempt marker under its current lease. For a
file upload that write is the completion: slot and bytes precede the marker
because they share nothing (see above). A lost
response, HTTP 408/5xx, malformed response or ambiguous Slack internal error
ends that item `uncertain` immediately. Cancellation after the marker does the
same; an expired marked lease is recovered as uncertain, never as permission
to resend. A 429 rate-limit refusal or a connection/pool failure before the
request can be sent clears the marker for a bounded retry. The marker precedes
the network call, so a crash in that small gap can leave an unsent item
uncertain. This is a deliberate unresolved result, not a delivery claim.
If the client rejects mutation arguments locally, or cannot obtain nonempty
bytes from a staged upload before any provider request, the receipt ends `failed`
with `uncertain: false`. No provider request was sent, and the same request ID
is not automatically retried. This applies only to those local refusals;
an unclassified error after dispatch remains `uncertain`. Every outbox write
under a claim checks that claim's token. A write from a claim that was replaced
or recovered raises a typed lease loss: that attempt ends without another write,
and the worker goes on with other rows.

On upgrade, pre-marker leased rows are treated conservatively as started.
Historical pending retries retain their queued identity; the new bridge cannot
recover whether an older version already repeated a send. Neither the marker
nor a stable outbox ID promises Slack-side exactly-once delivery.

Slack documents possible partial success for
[`internal_error` and `fatal_error`](https://docs.slack.dev/reference/methods/chat.postMessage/#errors)
and permits retry after the stated delay for
[HTTP 429](https://docs.slack.dev/apis/web-api/rate-limits/#responding-to-rate-limiting-conditions).

## Presence continuation

The same `/identity` answer may advertise `presence_continuation_version: 1`.
Only then does each new submission add `continuation_version: 1`, with either
delivery-reporting mode, unless version 2 is listed (see
[Timely intake](#timely-intake-version-2) below). Without either, no new field
is sent and the request waits for the turn's end exactly as before. Rows queued
by an earlier bridge version keep their original references.

A Host may then answer while the author's result still waits for review:
`status: "continuing"` with the author's `continuation_ref`, the initial
`outcome`/`text`/`output_ref`, and a promoted child's own `work_ref`. The bridge
stores that write-once envelope as the event's Host reference; a retried event
receives the identical stored envelope, never a rerun. Like deferred work, the
event then only polls, so later messages in its conversation are submitted meanwhile.
If promotion happens on a later reentry, a pending or terminal author poll (or
an older Host's `interrupted` one) can supply `child_work_ref`. The bridge
checkpoints each discovered reference beside the initial envelope before polling
it. After a restart, the child remains independently pollable even if the author
is unavailable.
The author and the child are polled concurrently through `/presence/work`.
The input worker that stored the envelope commits its initial selection and
releases the row. An observation worker commits that selection again (once,
by identity) before starting either poll, then commits each response's outputs
as it arrives. A child result can be sent while an author poll is still
awaiting HTTP, and vice versa. A later message can be submitted while these
polls are in flight. The observation worker owns and reaps both requests on
cancellation; no detached poll queue is added.
The event is finished when every polled reference is terminal.

Each released or terminal output is queued once under its Host `output_ref` and
the event's exact Slack destination. This includes a v1 turn completed within
the initial request, with no `continuation_ref`; its selection does not fall
back to a legacy reply index. The outbox key comes from those
identities, never from the text or a reply index: a repeated poll, a replayed
envelope or a companion restart cannot queue it again, while an identical
correction under a new `output_ref` is new speech. `silent` and
`tool_delivered` send nothing; without a send tool, late text arrives through
the poll. Released text is queued as soon as Host returns it; an unreadable poll
backs off without holding it back. An output whose Slack outcome was failed or
uncertain is never queued again by a later poll. With reporting enabled, each
physical part keeps the automatic origin (source event plus the author's or
child's task) and names the carried `output_ref` in the report's `message`.
Release to the bridge is not proof of Slack delivery; provider receipts keep
that role.

An author whose attempt ended without a canonical answer polls `failed`
(`cancelled` when recorded so) with `outcome: "silent"` and its reason facts on
the current Host. Its input is not resubmitted; real children remain
independently observed after the author's reference ends. Released outputs keep
their identities. Older Hosts may return `unresolved`, which stays observed, or
`interrupted`, which ends the row `failed` after its children finish, preserving
sent output.

Older persisted `refused:` references keep their original refusal and any
admitted child. New `rejected` responses retain their full receipt and end the
event; `blocked` refusals before admission keep retry custody for configuration
repair. An older Host's blocked/retry refusal with an admitted work reference
keeps the legacy `refused:` observation path instead of resubmitting that event.

With a continuation-capable Host, each submission also carries
`event.conversation.transport_queue`: a snapshot of this conversation's later events
that the bridge has durably received without a stored Host reference. It is read from the
existing inbox immediately before the event's first submission attempt and kept
with the event, so a retry resubmits the same observation, like the
provider-context snapshot. Its fields are
`schema_version: 1`, `source: "slack-bridge inbox"`, `observed_at`,
`conversation_key`, `after_source_event_id`, `pending_count`, `omitted_count`,
`complete`, `text_limit_chars`, a `note`, and `events`, each with
`source_event_id`, `event_type`, `subtype`, `actor`, `message_id`,
`thread_id`, `event_ts`, `received_at`, `inbox_state`, `text`, `text_chars`,
`text_truncated`, declared `files` (ID and name only, never private URLs),
`provider_facts` (the same blocks/edit/reaction facts and curated file projection
as a normal submission), and, when present, `change` or `reaction`. On a Host
without `presence_reaction_context: 1` a reaction is not listed.

Default snapshots carry every observed queued event and its full text:
`omitted_count: 0`, `text_limit_chars: null`, `text_truncated: false` and
`complete: true`. The Host can retain this exact event-bound observation for
its scoped source reader rather than forcing an author to rely on a clipped
preview or an unresolvable bridge URI. Explicit diagnostic limits report every
omitted event and mark `complete: false` if either rows or text were cut.
Older persisted snapshots are not silently replaced on retry: their cut
counters remain, and their older `complete` field covered rows only. Consumers
must also inspect `text_truncated` before claiming full coverage. This does increase request size with the observed
queue; no hidden event-count cap is introduced.

Each continuing-author poll also takes a fresh snapshot from the same inbox
and posts `{transport_queue}` to `/presence/work/{continuation_ref}` before its
GET (including the saved `binding_id` on legacy hosts). This uses the original event's `after_source_event_id` and exact
conversation. The pending report is saved separately from the immutable initial
event and retried byte-for-byte after a lost ACK or restart. A `recorded`,
`duplicate` or `stale` ACK permits a fresh observation on the next poll. The
child's poll runs independently; released output is queued before either poll
or observation report starts.

A leased row may already have a submission in flight: absence of a stored Host
reference is not proof of non-admission. These are observations of
correspondents' words, not owner directives, a second queue or a submission: every listed event still reaches Host later as its own
event. Host retains full refresh observations in the continuing task's source
store for its existing scoped reader. The observation is dated: arrivals after
that snapshot, including those racing reentry and delivery, remain unknown
until a later report or admission. The bridge makes no continuous-freshness
promise. A failed report is visible in the inbox error and retried; it cannot
turn unavailable facts into an empty queue.

### Timely intake (version 2)

When `/identity` lists 2 in `presence_continuation_versions`, new submissions
carry `continuation_version: 2`. Otherwise the scalar
`presence_continuation_version: 1` still selects version 1, and a Host
advertising neither gets no continuation field. The request is otherwise
unchanged, including the transport queue snapshot and its refresh before each
author poll.

- `status: "continuing"` with `outcome: "deferred"`, empty text and a
  `continuation_ref` is custody, not a reply. It arrives once the author's intake
  is open. The bridge stores it, which releases that conversation's queue, and an
  observation worker polls the reference. A replayed envelope keeps the version
  it was stored under: a version 1 envelope returned for a version 2 request is
  observed as version 1. Any other echoed version is refused and the event stays
  queued.
- `status: "completed"` with `outcome: "silent"` means the event was heard or
  delivered as context to the conversation's live author. The event is finished
  and nothing is sent; any reply arrives through that author's poll.
- HTTP 429 `presence_capacity_full` with `disposition: "retry"` (field
  `conversation` or `capacity`) means nothing ran. The same event stays first
  in its conversation and is resubmitted unchanged after max(hint, backoff). The hint
  is the Host's numeric `retry_after` and is never shortened. The backoff is the
  bridge's own: 1 second, doubling per refusal, capped at 30 seconds. It is used
  alone when the hint is missing or malformed. There is no attempt cap. Other
  conversations continue meanwhile. Nothing is dropped, merged or debounced.
- Author outputs and terminals may carry `reply_anchor: {source_event_id,
  message}`, which names the last input the author covered. A Slack reply goes to
  the event's own conversation: its thread, or, for a top-level message of a
  direct or group chat, the chat itself as a plain message. The anchor does not
  change the destination. This is the default only: `slack_send`, with or without
  `thread_ts`, places a message anywhere. Promoted children and retained views
  carry no anchor and keep that same destination. Each `output_ref` is queued
  once across the initial envelope, polls, the terminal, children and restarts.
- A stopped author's terminal is `cancelled` with `outcome: "silent"`. Nothing
  new is sent, the event ends `failed`, and it is never resubmitted.

Each arrival is still its own submission in arrival order. A reaction is queued
on its target message's own timestamp, so in a direct or group chat it may reach
Ouroboros before a waiting top-level message it names; it is context only. While
an author is live, arrivals in its conversation reach it as context without
waiting for its answer.
Older Hosts keep version 1 or plain turns: their conversation's queue is still held until
the author parks or ends, but polling stays off the input workers.
References stored as version 2 cannot be observed by an older bridge that is
rolled back. They keep their custody until this version runs again.

## Message formatting

New automatic replies and `slack_send` calls default to `text_format="markdown"`.
Standard Markdown such as `**bold**`, `*italic*`, fenced code, lists and
`[label](https://example.org)` is sent through Slack's native `markdown_text`
field. The skill does not rewrite markup or maintain a Markdown parser.

Choose `text_format="mrkdwn"` for Slack-native `*bold*` and `<url|label>` syntax,
or `text_format="plain"` to show punctuation/markup literally. These modes use
the ordinary `text` field with `mrkdwn=true` or `false`; Markdown sends never
combine `markdown_text` with `text` or `blocks`. The outbox stores the selected
format with each chunk. Existing rows keep their original Slack-native mrkdwn
interpretation; retries retain the same text, chunks, target, thread and format.
An ambiguous provider error never triggers a second send in another format;
it settles the item as uncertain. Known no-effect retries preserve the format.

The existing 3,900-character chunker stays in use. Very long code fences
or other markup spanning a chunk boundary may render separately; keep formatted
sections within a chunk or use plain text when exact literal presentation matters.
No message characters are silently dropped, but `slack_send` does not send a piece of
white space alone.

Reference: [chat.postMessage formatting fields](https://docs.slack.dev/reference/methods/chat.postMessage/).

## Receipt-backed conversation history

The companion discovers `presence_delivery_version` from the authenticated
loopback `/identity` endpoint. On a supporting Host, new Presence submissions
opt into delivery reporting. The actual mode echoed by the original turn is
kept with both its immediate and deferred results; an old cached turn or old
automatic outbox row stays in legacy mode even after an upgrade.

Each new explicit send or mutation captures only compact origin references from its tool
context, never the complete task or credentials. New sends opt into reporting
when Host capability discovery has succeeded. Older Hosts continue sending;
`status` exposes `history_reporting_state` and `history_reporting_limitation`
when receipt-backed history is unavailable. No unknown turn fields are sent to
an older Host, and no old terminal outbox rows are retroactively imported.

After Slack confirms a physical message chunk, the outbox commits its actual
resolved channel, provider timestamp and immutable report payload before any
history callback. The existing outbound workers submit that report through
`/presence/delivery`. Report ACK, lease and bounded-backoff retries live beside
the existing provider receipt in the same outbox. Each existing outbound worker
keeps at most one tracked report task in flight while continuing provider sends;
stopping the worker cancels and awaits that task. A slow or failed report never
requeues the provider send or holds later sends waiting for a report ACK. Reports
leave cleaned of credentials: their identity and routing (delivery, part, account,
conversation and thread IDs, state) are never changed, and their `text` stays exact
only for delivered or accepted parts, the ones the Host matches against the turn's
reply. A restart or lost ACK retries the same cleaned report, and the Host owns
idempotent history acceptance. A report queued by 1.12.x is dispatched again as a
cleaned copy; a 409 `presence_receipt_conflict` for that copy means the Host already
holds a receipt for the same part and state, so it counts as recorded. Any other
409 stays pending. The status route exposes pending/acknowledged report counts and
the last report error separately from provider delivery state.

Reports identify tool versus automatic origin explicitly. Successful chunks
are `delivered`; definitive terminal Slack errors are `failed`, and
ambiguous write failures are `uncertain`, never a delivered full logical message. An
unresolved user target is retained as requested with `target_resolved=false`;
it does not claim a resolved DM channel. Queued messages are not spoken history.
The first unknown provider effect stops automatic retries of that item.
Host report deduplication is separate from the provider effect and does not
establish provider-side exactly-once delivery.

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
is observed on its own. Older Hosts may still answer `unresolved`, which
stays observable. Canonical selected outputs keep their source and delivery
identity across repeated polls and restarts; a retained receipt itself is never
sent as speech. This does not claim exactly-once provider delivery after
ambiguous network acceptance.
`rejected` ends an event-specific refusal; before-admission `retry` and `blocked`
retain retry custody, including after account or binding repair. Missing or unknown typed
dispositions stay retryable, even on HTTP 403/404. Full queue recovery requires
both an updated Host and this transport; older Hosts may still return a
retry-only refusal. Existing completed delivery receipts remain unchanged.

The existing Host-reference envelope retains the receipt and each observed
reference. Upgrade through the normal payload review/enable lifecycle; old
references are not reinterpreted as new submissions.

## Identity (1.7.2)

When `/identity` advertises `presence_identity: 1`, the status route and every
turn event declare `identity.sends_as` with the bot's `user_id` and `user` name
from Slack `auth.test`, and `kind: bot`. This is the credential that speaks,
separate from the incoming message's actor. Older hosts receive no identity key.

## Conversation identity (1.11.0)

A direct or group chat is one conversation: its top-level messages carry an empty
`thread_id` (Host key `slack:<team>:<channel>:0`), the conversation Ouroboros's own
top-level sends there already use. A reply in a thread belongs to that thread, in a
chat too. That thread's conversation starts with its first reply; its root stays in
the chat's conversation, and `slack_thread` reads it.
A top-level channel message opens its own thread; the receipt of
Ouroboros's own top-level channel post names that thread once any received event has
stated the channel's type. Until then, and for a post sent in several parts, the
receipt stays at the channel's top level. Ouroboros's own reaction is held and
recorded in the conversation of the message it names, by the type Slack stated
there. A message or mention that carries no channel type keeps the earlier
per-message conversation.

Upgrade. Events received before the update keep the conversation they were stored
with, so their retries, replies and receipts are unchanged. Earlier per-message
conversations of a direct chat stay as they are: each is the conversation of the
thread under that message. The chat's own conversation starts with what Ouroboros
sent there at top level. Nothing is imported, renamed or resent. Rolling back to
1.10.1 or earlier while a top-level message that 1.11.0 stored for a direct or group
chat still waits makes a Host with continuation refuse that event, and the bridge
records it as failed, so roll back with no such message waiting.
