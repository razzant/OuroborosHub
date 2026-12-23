# Inbound continuation lease boundary

An inbox claim has a 2,100-second budget. The companion splits inbound work
into input and observation claims. An input claim covers staging and
submission. Once the Host reference is durable, it queues any speech the
envelope already carries and releases the row. An observation claim then
gets its own budget for the finite queue-observation/poll phase. A worker
constructed without a role, as direct callers and older fixtures use it,
still does both in one claim. Such a worker refreshes the budget once, after
persisting a continuing reference, with the same row/token check used for
inbox checkpoints. A retry already obtains a fresh claim and does not renew
again. Initial output still enters the outbox before either HTTP poll. Staged
files, source identity, Host references and output identities are unchanged.

The regression used 297 logical seconds of file staging, 1,790 of submit, and
5 of GET. The legacy deferred consumer released its row at 2,092 seconds. The
continuing consumer's additional 9-second queue report pushed it to 2,101,
allowing another worker to claim the row before its next checkpoint. In the
companion the input claim now ends at 2,087 seconds, and the observer's claim
starts a new budget for the remaining 14 seconds. The single-claim worker
instead refreshes its budget at the durable reference boundary. Neither path
adds a timer, an extra queue or a change to author lifetime.

Inbox checkpoint, terminal and retry token mismatches raise `InboxLeaseLost`.
The inbound attempt contains only this typed condition, including when it arises
inside the existing failure or retry handlers. A stale checkpoint does not enter
the generic retry handler. The obsolete attempt ends without another write using
its token; the newer owner's row and companion workers remain active. SQLite or
programming errors are not converted to lease loss. Existing handling of ordinary
Host/transport failures is retained, and unrelated errors raised by the failure
or retry handlers still propagate. Outbound lease handling is unchanged.

Cancellation neither releases nor retries a row. Every claim's token names the
process that made it. Right before its workers begin, a starting companion
returns the inbox claims of dead processes to the queue. A companion that ends
in order marks its own with PID 0, nobody's, once its workers have stopped, so
the next start returns them whoever has the old PID by then. The claim of a
process that still runs stays until it expires: a crash of the app can leave the
old companion working beside the new one. So does a claim without proof that its
process is gone: the OS gave no answer, another process has since got the PID,
or it was made before 1.13.3 and names nobody. A returned row changes nothing
but its claim: event, order, attempts, times, staged files and Host reference
stay. Outbound claims keep their own expiry.

`test_inbound_lease.py` checks current/stale ownership, mutation preservation,
handler boundaries and genuine-error propagation for the single-claim worker, and
whose claims a start returns.
`test_inbound_lease_runtime.py` uses the actual store, adapter, Slack client and
the companion's four input, four observation and two outbound loops, with
synthetic HTTP transports and a logical store clock. It checks the
finite-overhead case: the input claim never reports the queue or polls, and the
early output is durable before the observer claims the row. It also checks
immediate output, an observer takeover after a lease expires inside a GET, a
companion stopped inside a submit or a poll whose successor continues that row
without waiting for the claim to expire, and a start beside a real process that
holds an event: one that has ended and one that still runs.
The stale observer's checkpoint is contained while an input loop still admits a
new conversation. Existing continuation tests cover independent author/child
polls, replay, corrections, reporting modes and delivery identity.

The poll is finite: one author and at most two distinct child GETs per iterator,
plus the queue-observation POST. A pending result releases the inbox for a later
fresh claim. The author's total lifetime is not the lifetime of one inbox lease.
HTTP timeouts are inactivity/phase settings, not an aggregate wall-clock bound.
The synthetic elapsed times do not represent a physical network endurance test.

This change does not prevent an active owner from being displaced after long
staging, a suspended process, a clock step or a sufficiently long finite request.
It neither repairs staging's lack of an aggregate deadline nor provides a
live-owner guarantee. Those broader inbound ownership questions remain with
Hub105; outbound ownership (Hub123), unknown-send recovery, malformed Settings
POST and widget metrics are separate from this repair. No automatic author
restart, resend of an unknown provider effect, parked-author cap, or mandatory
poll/delivery ordering is introduced.
