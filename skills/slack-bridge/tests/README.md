# Slack bridge continuation tests

The normal bridge suite exercises production parser, adapter, SQLite queues,
workers and Slack client against deterministic HTTP fixtures:

```sh
python3 -I -S "$CORE_ROOT/scripts/safe_test.py" --temp-parent /tmp -- \
  "$TEST_PYTHON" -m pytest -q "$BRIDGE_ROOT/skills/slack-bridge/tests"
```

Set these variables to an isolated core candidate, this bridge checkout and a
dependency-only Python environment. The launcher prints disposable state roots
and changes its working directory to core, so the bridge test path is absolute.
It is not an OS sandbox. Test state is retained for diagnosis.

The repository's `tests/test_slack_conversation_core_consumer.py` and
`tests/test_reaction_core_consumer.py` run this bridge through a real core's Presence
routes when `OUROBOROS_PRESENCE_CORE_ROOT` names a core checkout. An unset core
root reports SKIP, not consumer evidence.

The [inbound lease boundary](INBOUND_LEASE.md) documents the finite first-poll
budget regression, typed lease-loss containment, tests and remaining ownership
limits.

`test_presence_continuation.py` separately controls blocked author/child HTTP
polls, promoted child plus parent tail, equal-text selection identities,
replay/disconnect, legacy delivery, interrupted-author projection and observation
ACK loss. Those Host answers are scripted; they are not additional real-author
process scenarios. These cases use one worker without a role, which submits and
polls in a single claim.

`test_presence_v2_intake.py` runs the companion's split workers (input and
observation roles, plus `BridgeRuntime` loops for the flood case) against
scripted version 2 Host answers. It covers negotiation by
`presence_continuation_versions`. It covers the startup FIFO until the custody
ACK, and an input worker that ends at the ACK without polling. A slow or blocked
author GET must not hold input of its own or other threads, including a flood
of twelve arrivals in arrival order. A continuous-inflow witness on the
`BridgeRuntime` loops keeps new events arriving faster than they can be
submitted. The author's reply must still be posted while input is queued, and
every arrival must still reach Host once, in order. Typed 429
`presence_capacity_full` refusals keep the same head byte for byte, with exact
retry schedules, while other threads proceed. The Host's `retry_after` is a
floor that is never shortened; only the bridge's own backoff is capped (hint
45 s stays 45 s). Further cases cover `output_ref` deduplication across
polls, terminal, child and restart, a lost ACK replayed once, an unknown Slack
send never repeated, and Stop/retained cancellation without speech or
resubmission. The rest cover a late child, anchored outputs replying in the
event's own thread, version 1 fallback and version-echo mismatches. These are
consumer tests against a synthetic Host, not the Host's own v2 implementation.

Late promotion cases discover `child_work_ref` on pending and interrupted polls,
then reopen the store and adapter with the parent slow, unavailable or dead. The
child finishes independently, including cancellation before its first reply and
an uncertain Slack send that must not repeat. `test_host_refusals.py` covers typed
turn refusals with admitted work, retained refusal facts across restart, child
selection identity, same-thread progress and explicit retries without an attempt
cap. These tests run the actual adapter, SQLite store and inbound/outbound workers
against scripted Host HTTP responses.

`test_send_custody.py` uses production outbound code and a synthetic provider.
Its crash case exits a separate child after provider acceptance and before the
local receipt checkpoint. Recovery settles the marked row as uncertain without
resending. Other cases cover cancellation, migration, stale leases and known
no-effect retries. Local argument refusals and unreadable/empty upload input
exercise the real client and worker: zero provider requests, a failed receipt,
and no retry after restart or duplicate enqueue. OSError and lost-response
controls at generic dispatch and at upload completion stay uncertain without
resending; the same faults at upload slot allocation or the byte POST, where
nothing is shared yet, retry once with a fresh slot. This establishes the
bridge's attempt boundary, not Slack exactly-once delivery.

`test_send_outcome.py` drives `slack_send` to its answer. The registered tool runs in a
thread of its own with the test's clock, while the real worker, client and Host adapter
act on scripted Slack and Host HTTP. It covers each end seen during the wait and at the
last look, texts sent as several messages, what is marked, the one report that carries
the mark through lost acknowledgements and restarts, the refusals that end a text at once
and the failures that stay retried, what the real companion records of the Host's
advertisement from its start to its stop, and stores before and after a rollback. For
every other test `conftest.py` sets the tool's wait to 0.

`test_upload_completion.py` owns completion response loss, 429, connection failure,
an upload Slack no longer has and explicit refusal, including fresh slot identities,
phase facts and Retry-After.
Its `missing_scope` cases go from the registered upload tool to `slack_receipt`:
slot and completion refusals, a completion left unknown, and an attempt stored
before the scope facts existed. Direct calls cover which scope-list values are
kept or dropped.
`test_upload_recovery.py` sends `slack_file_upload` through the store, the
outbound worker and the real client to a real local upload host
(`slack_upload_host.py`). The host's small socket buffers and paced reads make
the client wait on actual backpressure; the Web API is scripted and records
each shared file. Cases cover 5 B, 300 KiB and 48 MiB byte for byte, a failure
before completion at every phase (each retried on a fresh slot, at most three
uploads), unknown completions that stay uncertain, explicit refusals, failed
checkpoints, cancellation, a child process killed mid-body, before the
completion marker and after the share, and rows from 1.12.1. Place cases cover
more unanswered checks than the upload limit, before the bytes and before
completion, through the real Host adapter; a closed place and a stop at every
check; a completion after a hold that is lost, refused or answered
`file_not_found`; two claims of one held upload; the growing pause after unused
slots; and rows 1.13.1 left: held ones with their whole provider budget, mixed
ones that keep every attempt not known to be a hold, and finished ones.
Two workers share one store whose clock only the test moves. A 6 MiB upload
stops at a gate in its slot request, mid-body, before the answer and in
completion; at each the clock passes more than two leases, the first worker's
claim is extended under the same token, the second claims nothing, and the file
is shared once. With the extension disabled, the second takes over and the first
never begins completion.

`test_upload_destination.py` queues through the tool and sends through the real
worker and Host adapter. Its `RECORDED` table holds answers the Host's own
`outbox_binding_facts` returned at Ouroboros commit fb7d4d9795bb: bound,
confirmed unbound and unattributable at the call, and what a later check says
about a paused place or thread, a reconnected place, and an unbound destination
that gained a place. Longer cases use a stand-in for `/identity` and
`/presence/place` that answers in the same shapes: a closed thread in an active
channel or a slow Host at every phase and on a resumed completion, a place
disconnected, connected again or replaced while the file waits, a file whose
place nobody named and the card's words for it, the calling turn's own place, a
person's conversation before and after Slack named it, another workspace or bot,
a Host without place bindings, answers that cannot be read, and which records
name an older row's workspace. It never contacts a running Host.
`test_generic_completion_refusal.py` checks that `slack_api` refuses
`files.completeUploadExternal` in every spelling, verb and effect, queued rows
included, without a provider request, and that other methods are unchanged. The
providers are synthetic: these cases establish the bridge's attempt and
ownership boundaries, not Slack's behavior or the network cause of a field
failure.

Proactive initiation, explicit manual author continuation, Stop/Panic,
cancellation during core reacquisition and a Host process restart remain core
test obligations. Full application bootstrap, configured review qualification,
platform/native behavior and live adoption require their own evidence. Run logs
and dated pass counts belong in the source-bound handoff, not in this maintained
test description.

`test_retained_custody.py` covers retained parent and real child observations,
FIFO release, restart and late-output deduplication with real adapter/store/workers.
It also checks typed blocked/retry/rejected and untyped HTTP failures. The Host
responses in this module are scripted; cross-repository Host composition is a
separate verification, not implied by these fixtures.

`test_reactions.py` runs reaction facts and writes through the actual parser, store,
workers, Slack client and adapter against scripted Slack and Host HTTP. It covers
exact target lookup, the one narrow read on a miss, capability gating, withheld
observations that are never replayed, applied, no-op, refused, uncertain and held
writes, frozen reports at the moment they would be sent, and the read-only
`slack_reactions` and `slack_thread` consumers. The per-message write lane is
covered too. A held reaction holds back only later writes to its own message.
The cases include rows an earlier version queued per channel (pending, held, leased,
started and expired), a lease taken before the move, a row an older process queues
after the store opened, a target recorded after enqueue, cancellation, and
concurrent claimers. `slack_api` calls of `reactions.add` and `reactions.remove`
are covered through the registered tool (POST and GET), and as older rows, live
or leased, that share the dedicated tools' message lane. When the importable `ouroboros` carries the reaction validators, each fact and
receipt also passes them; otherwise those checks are skipped. The repository's
`tests/test_reaction_core_consumer.py` is the opt-in run through a real core's routes.
