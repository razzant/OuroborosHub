"""Returning to an earlier release (SETUP.md): the release step leaves nothing that release cannot read.

0.1.6 reads this state in two places, pinned below from its published source (``gh_presence/host.py`` dispatch and
``gh_presence/collector.py`` tick of the hub's 0.1.6 payload). It has no ``enriching`` inbox state and no ``enrich``
job: left as they are, a waiting event is never offered and its job fails every minute. Synthetic data only.
"""
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_attention_repair import OTHER, OutsideCase, comment, issue, pull
from test_audit_recovery import companion_module
from test_transport import CONFIG, REPO, WRITER, event
from gh_presence.collector import Collector
from gh_presence.config import write_config
from gh_presence.http import Response, TransportError
from gh_presence.locking import CompanionLock
from gh_presence.store import Store

ROOT = Path(__file__).resolve().parents[1]
# 0.1.6 host.py: "SELECT * FROM inbox WHERE state IN ('ready','blocked') AND due<=? ORDER BY seq LIMIT ?"
OFFERED_BY_0_1_6 = "SELECT id FROM inbox WHERE state IN ('ready','blocked') AND due<=? ORDER BY seq"
# Every inbox state 0.1.6 writes or reads (store.py recover/status, host.py accept, collector baseline/echo).
STATES_0_1_6 = {"ready", "blocked", "submitting", "accepted", "retained", "rejected", "baseline", "echo"}
KINDS_0_1_6 = {"issues", "comments", "inline", "discussions", "discussion_comments", "discussion_replies", "reviews",
               "requests", "pull", "notifications", "notification_discovery"}


def read_by_0_1_6(spec):
    """0.1.6 collector.py tick: a job is a notification discovery, a GraphQL discussion page, or a REST page it reads
    from ``spec["path"]``; any other spec raises there and is retried every minute."""
    kind = spec.get("kind")
    return kind in KINDS_0_1_6 and (kind == "notification_discovery" or kind.startswith("discussion") or "path" in spec)


def unavailable(status=503):
    return TransportError("provider_http_" + str(status), Response(status, {}, {}))


class ReleaseCase(OutsideCase):
    def setUp(self):
        super().setUp()
        self.collector = Collector(self.store, self.provider, CONFIG, {11: self.reader, 22: self.reader})
        self.capable()

    def wait_for_three_reads(self):
        """One waiting event of each form: new words whose thread and author were not read, a change whose record was
        not read, and an outside notification whose timeline was not read."""
        self.provider.rows = [issue(user=OTHER), comment(500, WRITER, "Earlier answer", created="2026-02-01T01:00:00Z")]
        self.page("issues", [issue(user=OTHER)])
        self.provider.pages["/users/lookup-user"] = unavailable()
        self.provider.snapshot_errors = [TransportError("read_unavailable")]
        words = self.page("comments", [{**comment(600, None, "A follow-up"), "user": {"login": "lookup-user", "type": "User"}}])
        closed = issue(user=OTHER, state="closed", updated_at="2026-02-02T00:00:00Z")
        self.provider.rows = [closed]
        self.provider.records[("thread", 1)] = [unavailable(502)]
        change = self.page("issues", [closed])
        self.provider.rows = [pull(), {"id": 909, "node_id": "IC_909", "body": "@contributor could you look?", "user": OTHER,
                                       "created_at": "2026-02-02T00:00:00Z", "updated_at": "2026-02-02T00:00:00Z",
                                       "issue_url": "https://api.github.com/repos/example/project/issues/2"}]
        self.provider.records[("thread", 2)] = [unavailable(502)]
        notification = self.discover()
        for value in (words, change, notification):
            self.assertEqual(value["_state"], "enriching")
        return words, change, notification

    def states(self):
        return {row["id"]: row["state"] for row in self.store.rows("SELECT id,state FROM inbox")}

    def pending_jobs(self):
        return [json.loads(row["spec"]) for row in self.store.rows("SELECT spec FROM jobs WHERE state='pending'")]

    def offered(self):
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET due=0")
        return [row["id"] for row in self.store.rows(OFFERED_BY_0_1_6, (10 ** 12,))]


class ReleaseTests(ReleaseCase):
    def offline_release(self, config=CONFIG):
        write_config(self.scratch.name, config)
        with redirect_stdout(io.StringIO()) as output:
            code = companion_module().release(self.scratch.name)
        return code, json.loads(output.getvalue())

    def test_release_checks_all_pending_states_even_before_their_due_time(self):
        self.wait_for_three_reads()
        for state in ("ready", "blocked", "submitting"):
            self.add_event(event(state, repo={**REPO, "visibility": "internal"}))
            with self.store.transaction() as db:
                db.execute("UPDATE inbox SET state=?,due=1e12 WHERE id=?", (state, state))
        before = self.states()
        code, report = self.offline_release()
        self.assertEqual((code, report["withheld_events"]), (1, 3))
        self.assertEqual(report["released"], [])
        self.assertEqual(self.states(), before)
        code, report = self.offline_release({**CONFIG, "private_repository_ids": [321]})
        self.assertEqual((code, report["withheld_events"]), (0, 0))
        self.assertEqual(len(report["released"]), 3)

    def test_private_waiting_events_without_access_leave_accessible_reads_waiting(self):
        self.wait_for_three_reads()
        selected = self.collector.config = {**CONFIG, "private_repository_ids": [321]}

        def refused(count):
            custody = ["SELECT * FROM " + table for table in ("inbox", "jobs", "meta", "gaps")]
            before = [self.store.rows(sql) for sql in custody]
            code, report = self.offline_release()
            self.assertEqual((code, report["withheld_events"], report["released"]), (1, count, []))
            self.assertEqual([self.store.rows(sql) for sql in custody], before)

        self.provider.rows = [issue(user=OTHER)]
        with patch.object(self.provider, "repository", return_value={**REPO, "private": True}):
            self.page("issues", [issue(id=103, node_id="I_103", number=3, user={"login": "lookup-user", "type": "User"})])
            refused(1)
            # A retry reads the first event's thread as private. Its inbox row keeps the public capture.
            self.assertFalse(self.tick_only("repo:321:enrich"))
            refused(2)
        code, report = self.offline_release(selected)
        self.assertEqual((code, report["withheld_events"], report["still_enriching"], report["enrich_jobs_pending"]), (0, 0, 0, 0))
        self.assertEqual(len(report["released"]), 4)

    def test_an_unproven_waiting_notification_stays_local_without_blocking_release(self):
        words, change, notification = self.wait_for_three_reads()
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(event,'$.message.notification.repository.visibility','internal') "
                       "WHERE id=?", (notification["source_event_id"],))
        code, report = self.offline_release()
        self.assertEqual((code, report["withheld_events"], report["still_enriching"], report["enrich_jobs_pending"]), (0, 0, 0, 0))
        self.assertEqual(report["released"], [words["source_event_id"], change["source_event_id"]])
        self.assertEqual(self.states()[notification["source_event_id"]], "unverified")

    def test_release_rechecks_frozen_turn_and_unacknowledged_work_after_original_settled(self):
        self.wait_for_three_reads()
        self.add_event(event("public"))
        snapshot = {"held_intents": [{"source_event_id": "event-1", "intent": {"route": {"repo": REPO}},
                                      "observation": {"history": [{"body": "legacy unlabelled history"}]}}]}
        self.store.set_meta("dispatch:public", {"event": {"conversation": {"transport_queue": snapshot}}})
        self.store.set_meta("queue_report:work", {"snapshot": snapshot, "acknowledged": False})
        code, report = self.offline_release()
        self.assertEqual((code, report["unsafe_frozen_contexts"]), (1, 2))
        self.assertEqual(report["released"], [])
        self.assertNotIn("legacy unlabelled history", json.dumps(report))
        self.store.set_meta("queue_report:work", {"snapshot": snapshot, "acknowledged": True})
        code, report = self.offline_release()
        self.assertEqual((code, report["unsafe_frozen_contexts"]), (1, 1))
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='accepted' WHERE id='public'")
        code, report = self.offline_release()
        self.assertEqual((code, report["unsafe_frozen_contexts"]), (0, 0))
        self.assertEqual(len(report["released"]), 3)

    def test_pending_sends_block_release_before_unrelated_reads_are_completed(self):
        self.wait_for_three_reads()
        # The source was already accepted when private access was withdrawn.
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(event,'$.conversation.visibility','private') WHERE id='event-1'")
        self.outbox.config = {**CONFIG, "private_repository_ids": [321]}
        self.send_tool(operation="close", state_reason="completed")
        before = self.pending_jobs()
        for state in ("queued", "held", "closing", "sending", "uncertain"):
            with self.subTest(state=state):
                with self.store.transaction() as db:
                    db.execute("UPDATE outbox SET state=?,due=1e12", (state,))
                code, report = self.offline_release()
                self.assertEqual((code, report["pending_sends"], report["withheld_events"]), (1, 1, 0))
                self.assertEqual((report["released"], report["still_enriching"]), ([], 3))
                self.assertEqual(self.pending_jobs(), before)
        for state in ("delivered", "failed"):
            with self.store.transaction() as db:
                db.execute("UPDATE outbox SET state=?", (state,))
            code, report = self.offline_release()
            self.assertEqual((code, report["pending_sends"]), (0, 0))

    def test_public_request_with_no_history_is_pending_even_before_an_access_change(self):
        self.send_tool()
        code, report = self.offline_release()
        self.assertEqual((code, report["pending_sends"], report["withheld_replies"]), (1, 1, 0))

    def test_release_checks_held_history_an_older_companion_would_add_to_a_new_queue(self):
        self.send_tool()
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET state='needs_reconsideration',detail=json_object('history',json('[]'))")
        code, report = self.offline_release()
        self.assertEqual((code, report["withheld_replies"]), (1, 1))

    def test_without_the_release_step_an_earlier_release_cannot_read_waiting_custody(self):
        waiting = self.wait_for_three_reads()
        offered = self.offered()
        for value in waiting:
            self.assertNotIn(value["source_event_id"], offered)  # 0.1.6 would never offer them
        self.assertTrue(set(self.states().values()) - STATES_0_1_6)
        unread = [spec for spec in self.pending_jobs() if not read_by_0_1_6(spec)]
        self.assertEqual(sorted(spec["kind"] for spec in unread), ["enrich", "enrich", "enrich"])  # and would fail on these

    def test_the_release_step_completes_every_waiting_event_with_its_open_reads_as_gaps(self):
        words, change, notification = self.wait_for_three_reads()
        mention, = self.mention_events()  # proven and sent before the timeline failed: never rewritten
        reads = (len(self.provider.record_calls), len(self.provider.snapshot_errors))
        self.provider.pages["/users/lookup-user"] = AssertionError("the release step reads nothing")
        released = self.collector.release_waiting()
        self.assertEqual(sorted(released), sorted(value["source_event_id"] for value in (words, change, notification)))
        self.assertEqual((len(self.provider.record_calls), len(self.provider.snapshot_errors)), reads)
        # Nothing is left in a form 0.1.6 does not read.
        self.assertTrue(set(self.states().values()) <= STATES_0_1_6)
        self.assertEqual([spec for spec in self.pending_jobs() if not read_by_0_1_6(spec)], [])
        self.assertFalse(self.store.rows("SELECT key FROM meta WHERE key LIKE 'enrich:%'"))
        offered = self.offered()
        events = {value["source_event_id"]: value for value in self.events()}
        for value in (words, change, notification):
            self.assertIn(value["source_event_id"], offered)
        done = events[words["source_event_id"]]
        gaps = done["message"]["coverage_gaps"]
        self.assertEqual(done["message"]["raw"], words["message"]["raw"])
        self.assertEqual(done["message"]["observed_at"], words["message"]["observed_at"])
        self.assertIn({"scope": "history", "code": "read_unavailable"}, gaps)
        self.assertIn({"scope": "actor", "code": "provider_http_503"}, gaps)
        self.assertIn({"scope": "enrichment", "code": "released_before_retries_finished", "needs": ["author", "history"]}, gaps)
        self.assertNotIn("my_thread", done["facts"])  # never claimed from a thread that was not read
        done = events[change["source_event_id"]]
        self.assertEqual((done["text"], done["actor"]), ("", {"platform": "github", "attribution": "unknown"}))
        self.assertIn({"scope": "actor", "code": "provider_http_502"}, done["message"]["coverage_gaps"])
        self.assertIn({"scope": "enrichment", "code": "released_before_retries_finished", "needs": ["attribution"]},
                      done["message"]["coverage_gaps"])
        done = events[notification["source_event_id"]]
        self.assertEqual(done["message"]["fact_evidence"]["items"], [mention["source_event_id"]])
        self.assertIn({"scope": "notification", "code": "addressed_action_unverified", "need": "thread_record",
                       "error": "provider_http_502"}, done["message"]["coverage_gaps"])  # its last real failure
        self.assertIn({"scope": "enrichment", "code": "released_before_retries_finished", "needs": ["thread_record"]},
                      done["message"]["coverage_gaps"])
        self.assertEqual(json.dumps(events[mention["source_event_id"]], sort_keys=True), json.dumps(mention, sort_keys=True))
        self.assertEqual(self.collector.release_waiting(), [])  # nothing left to release

    def test_a_released_event_keeps_what_its_retries_already_read(self):
        self.provider.rows = [issue(user=OTHER), comment(500, WRITER, "Earlier answer", created="2026-02-01T01:00:00Z")]
        self.page("issues", [issue(user=OTHER)])
        self.provider.pages["/users/lookup-user"] = unavailable()
        self.provider.snapshot_errors = [TransportError("read_unavailable")]
        new = {**comment(600, None, "A follow-up"), "user": {"login": "lookup-user", "type": "User"}}
        self.provider.rows.append(new)
        waiting = self.page("comments", [new])
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=0 WHERE stream='repo:321:enrich'")
        self.assertFalse(self.tick_only("repo:321:enrich"))  # the thread is read; the author still is not
        self.collector.release_waiting()
        done = next(value for value in self.events() if value["source_event_id"] == waiting["source_event_id"])
        self.assertEqual(done["_state"], "ready")
        self.assertIn("my_thread", done["facts"])
        self.assertIn({"scope": "enrichment", "code": "released_before_retries_finished", "needs": ["author"]},
                      done["message"]["coverage_gaps"])

    def test_the_release_command_runs_only_while_no_companion_holds_the_state(self):
        self.wait_for_three_reads()
        write_config(self.scratch.name, CONFIG)
        self.store.close()
        env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
               "OUROBOROS_SKILL_STATE_DIR": self.scratch.name}
        if os.name == "nt":
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        command = [sys.executable, "-B", str(ROOT / "scripts" / "companion.py"), "--release-waiting"]
        with CompanionLock(Path(self.scratch.name) / "companion.lock"):  # a companion still runs: refused, nothing changed
            held = subprocess.run(command, capture_output=True, text=True, env=env, cwd=self.scratch.name, timeout=60)
        self.assertNotEqual(held.returncode, 0)
        self.assertIn("another github companion holds this state", held.stderr)
        done = subprocess.run(command, capture_output=True, text=True, env=env, cwd=self.scratch.name, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((len(report["released"]), report["still_enriching"], report["enrich_jobs_pending"]), (3, 0, 0))
        self.assertGreaterEqual(report["undelivered_change_observations"], 2)  # the change and the notification itself
        self.store = Store(self.scratch.name)
        self.assertTrue(set(self.states().values()) <= STATES_0_1_6)
        self.assertEqual([spec for spec in self.pending_jobs() if not read_by_0_1_6(spec)], [])
        unknown = subprocess.run(command[:-1] + ["--else"], capture_output=True, text=True, env=env, cwd=self.scratch.name, timeout=60)
        self.assertNotEqual(unknown.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
