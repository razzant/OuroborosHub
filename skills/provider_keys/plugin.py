"""Demand-driven metadata, with bounded refresh wait and no on-disk cache."""
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import keys_adapters as adapters
from . import keys_management as management
from .keys_settings import inventory
from .keys_snapshot import assemble

INTERVAL, MANUAL, DEADLINE, PARALLEL = 900, 30, 10, 3
# A management key's /keys and /byok share one workspace listing and one Retry-After (management.Fence).
SHARED_LISTS = ("keys", "byok")


def endpoints(kind):
    return management.URLS if kind == "openrouter_mgmt" else adapters.URLS.get(kind, {})


class Board:
    def __init__(self, api):
        self.api = api
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="provider-metadata")
        self.creds, self.absent, self.settings = [], [], {}
        self.bundle = ""  # Bound with the keys; kept out of views.
        self.ids, self.records, self.pending, self.order = {}, {}, {}, {}
        self.sources = {}  # Management reading -> the management.Inventory of the refresh that read it.
        self.retries = {}  # Only unexpired deadlines, keyed by the opaque credential identity, not its row ID.
        self.serial = 0
        self.closed = self.running = False
        self.started = self.finished = None
        self.finished_mono = float("-inf")
        self.partial, self.dirty = False, True

    def sync(self):
        try:
            creds, absent, settings, keys, bundle = inventory(self.api)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, RecursionError):
            creds, absent, settings, keys, bundle = [], [], {
                "state": "settings_unreadable", "not_granted": [], "disabled": [],
            }, {}, ""
        if settings["state"] == "access_closed":
            self.retries.clear()
        else:
            now = time.time()
            self.retries = {k: until for k, until in self.retries.items() if until > now}
        if (self.creds, self.absent, self.settings, self.bundle) == (creds, absent, settings, bundle):
            return keys
        self.ids = {c.identity: self.ids.get(c.identity) or uuid.uuid4().hex for c in creds}
        valid = set(self.ids.values())
        self.records = {k: v for k, v in self.records.items() if k[0] in valid}
        self.sources = {k: v for k, v in self.sources.items() if k[0] in valid}
        self.order = {k: v for k, v in self.order.items() if k[0] in valid}
        for (identity, endpoint), until in self.retries.items():
            if (rid := self.ids.get(identity)) is not None:
                self.floor((rid, endpoint), adapters.timestamp(until))
        self.creds, self.absent, self.settings, self.bundle = creds, absent, settings, bundle
        self.dirty = True
        return keys

    def view(self, skipped=None):
        refreshing = self.running and self.settings.get("state") != "access_closed"
        refresh = dict(state="refreshing" if refreshing else "idle", last_started_at=self.started,
                       last_finished_at=self.finished, interval_s=INTERVAL, min_manual_s=MANUAL)
        return assemble(self.creds, self.absent, self.settings, self.ids, self.records,
                        time.time(), refresh, skipped or {})

    def snapshot(self):
        with self.lock:
            if not self.closed:
                self.sync()
                if not self.running:
                    self.reap({}, {})
            return self.view()

    def bound(self, identity, rid):
        """(key, its account's regular-key identities, their keys, CA path) while access is open and this row still
        holds the same key; None once access closed or the key was removed, rotated or no longer granted."""
        with self.lock:
            if self.closed:
                return None
            keys = self.sync()
            key = keys.get(identity)
            if not key or self.ids.get(identity) != rid:
                return None
            peers = next(c.peers for c in self.creds if c.identity == identity)
            return key, peers, tuple(keys.get(p) or "" for p in peers), self.bundle

    def fetch(self, cred, ident, deadline, workspaces=None):
        binding = self.bound(cred.identity, ident[0])
        remaining = deadline - time.monotonic()
        if binding is None or remaining <= 0:
            return None
        key, peers, peer_keys, bundle = binding

        def prepare():
            # File IO is off the lock. Recheck the same job after it, even on failure;
            # a refresh may have retired this row while the CA file was being read.
            try:
                trust = adapters.https_context(bundle)
            except adapters.BundleError as refused:
                trust = refused
            if self.bound(cred.identity, ident[0]) != binding:
                raise management.Unbound
            return trust

        if cred.kind != "openrouter_mgmt":
            try:
                trust = prepare()
            except management.Unbound:
                return None
            remaining = deadline - time.monotonic()
            return adapters.read(cred.kind, key, ident[1], time.time(), min(8, remaining), trust) if remaining > 0 else None
        # Prepare and recheck again for every page, workspace and workspace-list request.
        result = management.read(key, ident[1], time.time(), min(8, remaining), peers=peer_keys,
                                 inventory=workspaces, prepare=prepare)
        # Its "Used by Ouroboros" marks hold only for the regular keys they were matched against.
        return None if result is None else (result[0], result[1], peers)

    def respond(self, reason, counts=None, skipped=None):
        outcome = {"reason": reason, **(counts or dict(succeeded=0, failed=0, deferred=0, retry_wait=0, unfinished=0))}
        return {"accepted": reason in ("finished", "partial"), "outcome": outcome, "snapshot": self.view(skipped)}

    def refresh(self, manual=True):
        with self.lock:
            if self.closed:
                return self.respond("access_closed")
            self.sync()
            if self.settings["state"] in ("settings_unreadable", "access_closed"):
                return self.respond(self.settings["state"])
            if self.running:
                return self.respond("already_refreshing")
            jobs, skipped = [], {}
            now = time.time()
            self.reap({}, {})
            pending_keys = {(identity, ident[1]) for ident, identity, _ in self.pending.values()}
            for cred in self.creds:
                if cred.reason:
                    continue
                for ep in endpoints(cred.kind):
                    ident = self.ids[cred.identity], ep
                    old = self.records.get(ident, ({}, {}, None))[0]
                    retry = adapters.seconds(old.get("retry_at"))
                    if retry is not None and retry > now:
                        skipped[ident] = "retry_wait"
                    elif (cred.identity, ep) in pending_keys:
                        skipped[ident] = "unfinished"
                    else:
                        jobs.append((ident, cred, self.order.get(ident, 0)))
            if not jobs:
                reason = "waiting" if skipped else "no_readable_keys"
                return self.respond(reason, self.counts(skipped), skipped)
            due = MANUAL if manual or self.partial else INTERVAL
            if not self.dirty and time.monotonic() - self.finished_mono < due:
                return self.respond("too_soon", self.counts(skipped), skipped)
            # Never-attempted first, then least recently attempted. Keep only up to
            # PARALLEL physical requests in flight even if an OS call outlives the wait.
            jobs.sort(key=lambda job: job[2])
            self.running, self.dirty = True, False
            self.started = adapters.timestamp(now)
            # One workspace listing per refresh and management key, shared by its /keys and /byok reads.
            inventories = {c.identity: management.Inventory() for c in self.creds if c.kind == "openrouter_mgmt"}
        return self.collect(jobs, skipped, inventories)

    @staticmethod
    def counts(skipped):
        return {"succeeded": 0, "failed": 0, **{k: sum(v == k for v in skipped.values())
                for k in ("deferred", "retry_wait", "unfinished")}}

    def collect(self, jobs, skipped, inventories=None):
        deadline = time.monotonic() + DEADLINE
        queue = iter(jobs)
        active, results = {}, {}
        opened = {ident: (inventories or {}).get(cred.identity) for ident, cred, _ in jobs}
        try:
            while time.monotonic() < deadline:
                with self.lock:
                    if self.closed:
                        break
                    self.reap(active, results)
                    if len(results) == len(jobs):
                        break
                    for _ in range(PARALLEL - len(self.pending)):
                        job = next(queue, None)
                        if job is None:
                            break
                        ident, cred, _ = job
                        f = self.pool.submit(self.fetch, cred, ident, deadline, opened[ident])
                        self.pending[f] = ident, cred.identity, opened[ident]
                        active[f] = ident
                        self.serial += 1
                        self.order[ident] = self.serial
                    physical = tuple(self.pending)
                if not physical:
                    break
                # Wait off the host event loop. Even a socket stalled past its budget
                # holds its own slot until it actually returns; never queue more behind it.
                wait(physical, timeout=max(0, deadline-time.monotonic()), return_when=FIRST_COMPLETED)
        finally:
            with self.lock:
                self.reap(active, results)
                for f, ident in active.items():
                    skipped[ident] = "deferred" if f.cancel() else "unfinished"
                for ident, _, _ in jobs:
                    if ident not in results and ident not in skipped:
                        skipped[ident] = "deferred"
                self.running = False
                if not self.closed:
                    self.sync()  # Recheck latest grants and credentials before publishing facts.
                valid = set(self.ids.values())
                skipped = {i: v for i, v in skipped.items() if i[0] in valid}
                counts = self.counts(skipped)
                for ident, result in results.items():
                    if ident[0] not in valid:
                        continue
                    counts["failed" if result[0]["reason"] else "succeeded"] += 1
                    self.remember(ident, result, opened[ident])
                for identity, inventory in (inventories or {}).items():
                    # A 429 on either list read holds both until its Retry-After, into the next refresh.
                    if (until := inventory.fence.until) is not None:
                        self.hold(identity, SHARED_LISTS, until)
                    self.withdraw(identity, inventory)
                self.partial = bool(counts["unfinished"] or counts["deferred"])
                # Keep skipped states in cached GET/HEAD responses until a later attempt.
                for ident, phase in skipped.items():
                    meta, fields, account = self.records.get(ident, ({}, {}, None))
                    self.records[ident] = {**meta, "phase": phase}, fields, account
                if jobs:
                    self.finished_mono = time.monotonic()
                if counts["succeeded"] or counts["failed"]:
                    self.finished = adapters.timestamp(time.time())
                if self.closed:
                    reason = "access_closed"
                elif self.settings["state"] in ("settings_unreadable", "access_closed"):
                    reason = self.settings["state"]
                elif sum(counts.values()):
                    reason = "partial" if self.partial else "finished"
                else:
                    reason = "settings_changed"
                response = self.respond(reason, counts, skipped)
        return response

    def remember(self, ident, result, inventory=None):
        meta, fields, account = result
        previous = self.records.get(ident, ({}, {}, None))
        refused = meta["reason"] in adapters.ACCESS_REFUSALS
        # A transient failure (429, timeout, 5xx, transport) keeps the last dated reading. A rejected key or an
        # explicit 403 says this key may no longer see the data: its earlier figures and date are dropped.
        if meta["reason"] and not refused:
            _, fields, account = previous
            meta = {**meta, "ok_at": previous[0].get("ok_at"), "read_started_at": previous[0].get("read_started_at")}
        if inventory is not None:
            if not meta["reason"]:
                self.sources[ident] = inventory
            elif previous[0].get("withdrawn") or (refused and previous[0].get("ok_at")):
                meta = {**meta, "withdrawn": True}  # Until the next reading: it was read once, not never.
        self.records[ident] = meta, fields, account
        self.floor(ident, previous[0].get("retry_at"))

    def withdraw(self, identity, inventory):
        """Drop what this management key read before OpenRouter refused it something it had not refused then.

        Its access may have shrunk to one workspace or less, and an older list, balance or spend report would go on
        showing the whole account while its own read fails, waits for a Retry-After or has not ended. What the same
        refresh read, or a later read got after the refusal, stays (Inventory.refused_since). The attempt, its reason
        and its Retry-After stay with the empty reading."""
        rid = self.ids.get(identity)
        if rid is None or inventory is None or not inventory.refusals:
            return
        for endpoint in management.URLS:
            ident = rid, endpoint
            meta, _, _ = self.records.get(ident, ({}, {}, None))
            if meta.get("ok_at") and inventory.refused_since(endpoint, self.sources.get(ident)):
                self.records[ident] = {**meta, "ok_at": None, "read_started_at": None, "withdrawn": True}, {}, None

    def floor(self, ident, retry):
        """Keep the later of this reading's Retry-After and `retry` while it is still ahead: an earlier answer
        never lowers a provider's fence."""
        at = adapters.seconds(retry)
        if at is None or at <= time.time():
            return
        meta, fields, account = self.records.get(ident, ({}, {}, None))
        held = adapters.seconds(meta.get("retry_at"))
        if held is None or at > held:
            self.records[ident] = {**meta, "retry_at": retry}, fields, account

    def hold(self, identity, endpoints, until):
        if self.closed or self.settings.get("state") == "access_closed" or until <= time.time():
            return
        for endpoint in endpoints:
            key = identity, endpoint
            self.retries[key] = held = max(until, self.retries.get(key, until))
            if (rid := self.ids.get(identity)) is not None:
                self.floor((rid, endpoint), adapters.timestamp(held))

    def reap(self, active, results):
        for f, (ident, identity, inventory) in tuple(self.pending.items()):
            done, current = f.done(), f in active
            if not current:
                self.withdraw(identity, inventory)  # It may meet a refusal after its refresh ended, then hang on.
            if not done:
                continue
            del self.pending[f]
            active.pop(f, None)
            if f.cancelled() or (result := f.result()) is None:
                continue
            meta = result[0]
            if (until := adapters.seconds(meta.get("retry_at"))) is not None:
                endpoint = ident[1]
                self.hold(identity, SHARED_LISTS if endpoint in SHARED_LISTS else (endpoint,), until)
            if current:
                results[ident] = result
            elif self.ids.get(identity) == ident[0]:
                # Late figures do not take the place of a finished reading. An explicit access refusal
                # still withdraws it (or replaces it with only what is still readable); honor a late 429 as well.
                if (meta["reason"] in adapters.ACCESS_REFUSALS or management.scope_refuses_access(result[1], ident[1])
                        or (meta["status"] == 429 and until is not None and until > time.time())):
                    self.remember(ident, result, inventory)

    def close(self):
        with self.lock:
            self.closed = True
            self.creds, self.absent, self.ids, self.records, self.order, self.sources = [], [], {}, {}, {}, {}
            self.settings, self.bundle = {"state": "access_closed", "not_granted": [], "disabled": []}, ""
            self.retries.clear()
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pending.clear()


def register(api):
    board = Board(api)
    # The host dispatches synchronous extension handlers in its threadpool.
    # A compatible host handles HEAD automatically for GET routes.
    api.register_route("snapshot", lambda request: board.snapshot(), methods=("GET",))
    api.register_route("refresh", lambda request: board.refresh(manual=getattr(request, "query_params", {}).get("mode") != "auto"),
                       methods=("POST",))
    api.register_ui_tab("keys", "Provider keys", icon="⚿",
                        render=dict(kind="module", entry="widget.js", appearance="host", start="auto", span=2))
    api.on_unload(board.close)
