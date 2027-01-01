"""Wire custody, room isolation and restart controls for next-author discovery."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_transport import Case, Collector, CONFIG, Host, Outbox, REPO, Response, Store, context_fingerprint, event
from gh_presence.host import wire_event


class HeldContextTests(Case):
    def assert_scoped_queue(self, queue, *, pending, held):
        self.assertIs(queue["complete"], True)
        self.assertEqual(queue["pending_count"], len(queue["events"]))
        self.assertEqual(queue["omitted_count"], 0)
        self.assertEqual(queue["out_of_scope"], {"pending": pending, "held": held})

    def held(self):
        self.send_tool()
        self.provider.rows.append({"id": 1555, "body": "Changed context"})
        self.advance()
        self.assertEqual(self.store.one("SELECT state FROM outbox")["state"], "needs_reconsideration")
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='accepted'")

    def dispatch(self, *, response=None):
        seen = []
        def request(method, path, payload):
            seen.append(copy.deepcopy(payload))
            return Response(200, response or {"status": "completed", "outcome": "silent"}, {})
        host = Host(SimpleNamespace(request=request), self.store, self.outbox)
        host.dispatch()
        host.close()
        return seen

    def test_overdue_private_retries_leave_room_for_another_repository(self):
        self.dispatch()  # settle the fixture event
        other = {"id": 432, "full_name": "example/other"}
        self.outbox.config = {**CONFIG, "repositories": [REPO, other]}
        with patch("test_transport.REPO", {**other, "visibility": "private"}):
            for i in range(4):
                self.add_event(event(f"private-{i}"))
        self.add_event(event("later"))
        with patch("gh_presence.host.time.time", return_value=100):
            self.assertEqual(self.dispatch(), [])
        with patch("gh_presence.host.time.time", return_value=161):
            sent, = self.dispatch()
        self.assertEqual(sent["event"]["source_event_id"], "later")
        self.assertEqual(len(self.store.rows("SELECT id FROM inbox WHERE state='blocked'")), 4)

    def test_late_output_survives_revocation_and_yields_to_a_new_reply(self):
        config = self.outbox.config = self.sender.config = {**CONFIG, "private_repository_ids": [321]}
        with patch("test_transport.REPO", {**REPO, "visibility": "private"}):
            self.add_event(event("private"))
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        host.accept("private", {"disposition": "retained", "work_ref": "late", "delivery_reporting_version": 1})
        config["private_repository_ids"] = []
        for _ in range(2):
            host.accept("private", {"status": "completed", "output_ref": "answer", "outcome": "message",
                                   "text": "private draft"}, ref="late")
        self.assertEqual(self.store.rows("SELECT state FROM outputs"), [{"state": "queued"}])
        with patch("gh_presence.outbox.time.time", return_value=100):
            self.assertFalse(self.sender.tick())
        self.assertEqual((self.host.lookups, self.provider.posts), (0, []))
        self.assertNotIn("private draft", json.dumps(self.outbox.inspect("output:answer")))
        self.send_tool()
        with patch("gh_presence.outbox.time.time", return_value=131):
            self.assertTrue(self.sender.tick())  # the older hold is due too
        self.assertTrue(self.provider.posts[0].startswith("An explanation"))
        self.provider.rows.pop()
        config["private_repository_ids"] = [321]
        with patch.object(self.provider, "repository", return_value={**REPO, "private": True}):
            self.assertTrue(self.advance())
        self.assertTrue(self.provider.posts[1].startswith("private draft"))
        self.assertEqual(self.outbox.inspect("output:answer")["parts"][0]["receipt"]["output_ref"], "answer")

    def test_only_accessible_enrichment_holds_a_later_change(self):
        config = self.outbox.config = {**CONFIG}
        for field in ("conversation", "route", "retry"):
            old = event()
            if field == "conversation":
                old["conversation"]["visibility"] = "private"
            elif field == "route":
                old["message"]["reply_route"]["repo"] = {**REPO, "visibility": "internal"}
            else:
                self.store.set_meta("enrich:event-1", {"kwargs": {"repo": {**REPO, "visibility": "private"}}})
            with self.store.transaction() as db:
                db.execute("UPDATE inbox SET state='enriching',event=? WHERE id='event-1'", (json.dumps(old),))
            change = event(field)
            change["message"]["action"] = "edited"
            self.add_event(change)
            config["private_repository_ids"] = [321]
            self.assertEqual(self.dispatch(), [])
            config["private_repository_ids"] = []
            sent, = self.dispatch()
            self.assertEqual(sent["event"]["source_event_id"], field)
            self.assertEqual(self.store.one("SELECT state FROM inbox WHERE id='event-1'")["state"], "enriching")

    def test_internal_repository_keeps_its_audience_from_collection_through_send(self):
        config = self.outbox.config = self.sender.config = {**CONFIG, "private_repository_ids": [321]}
        self.provider.repository = lambda _: {**REPO, "private": False, "visibility": "internal"}
        path = "/repos/example/project/issues"
        self.provider.pages[path] = Response(200, self.provider.rows, {})
        with self.store.transaction() as db:
            self.store.job(db, "repo:321:issues", {"kind": "issues", "repo": REPO, "path": path})
        self.assertTrue(Collector(self.store, self.provider, config).tick())
        source = self.store.one("SELECT id FROM inbox WHERE id!='event-1'")["id"]
        captured = self.store.event(source)
        self.assertEqual(captured["conversation"]["visibility"], "internal")
        self.assertEqual(captured["message"]["reply_route"]["repo"]["visibility"], "internal")
        self.outbox.enqueue("tool:internal", source, "internal reply", {"kind": "tool"})
        self.assertTrue(self.advance())
        self.assertEqual(self.outbox.inspect("tool:internal")["parts"][0]["receipt"]["visibility"], "internal")

    def test_renamed_private_reply_needs_a_fresh_decision_for_each_audience(self):
        # Legacy routes may carry just the name and ID; the source still records visibility.
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(event,'$.conversation.visibility','private',"
                       "'$.conversation.full_name','example/old','$.message.reply_route.repo.full_name','example/old',"
                       "'$.message.context_fingerprint',?)", (context_fingerprint(self.provider.rows),))
        config = self.sender.config = self.outbox.config = {**CONFIG, "private_repository_ids": [321]}
        close = {"operation": "close", "state_reason": "completed"}
        with patch("gh_presence.outbox.PART_CHARS", 10):
            self.send_tool(**close)
        config["private_repository_ids"] = []
        self.advance()
        self.assertFalse(self.provider.posts)
        config["private_repository_ids"] = [321]
        repo = self.provider.repository(REPO)
        previous = self.store.event("event-1")["message"]["context_fingerprint"]
        with patch.object(self.provider, "repository", return_value=repo):
            # Even "private" could mean internal in a legacy capture.
            for parts, visibility in enumerate(("private", "public", "internal")):
                repo.update(visibility=visibility, private=visibility == "private")
                self.advance()
                held = self.outbox.inspect("tool:request-1")
                self.assertEqual((len(self.provider.posts), self.provider.closures), (parts, []))
                self.assertEqual(held["state"], "needs_reconsideration")
                self.assertEqual(held["detail"]["history_repo"]["visibility"], visibility)
                with self.assertRaisesRegex(ValueError, "reconsideration_observation_mismatch"):
                    self.send_tool(**close, reconsider_fingerprint=previous)
                previous = held["detail"]["current_fingerprint"]
                self.send_tool(**close, reconsider_fingerprint=previous)
                self.assertTrue(self.advance())
        self.assertEqual((len(self.provider.posts), self.provider.closures), (2, ["completed"]))

    def test_old_automatic_draft_stays_held_while_a_new_tool_decision_can_use_its_source(self):
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(event,'$.message.reply_route.repo.visibility','public',"
                       "'$.message.context_fingerprint',?)",
                       (context_fingerprint(self.provider.rows),))
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        host.accept("event-1", {"status": "completed", "output_ref": "draft", "outcome": "message",
                                "text": "old automatic text", "delivery_reporting_version": 1})
        self.assertFalse(self.advance())
        self.assertEqual(self.outbox.inspect("output:draft")["state"], "needs_reconsideration")
        self.send_tool()
        self.assertFalse(self.advance())
        self.assertFalse(self.provider.posts)
        fresh = self.send_tool()
        self.send_tool(reconsider_fingerprint=fresh["detail"]["current_fingerprint"])
        self.assertTrue(self.advance())
        self.assertEqual([p.split("\n")[0] for p in self.provider.posts], ["An explanation"])
        self.assertEqual(self.outbox.inspect("output:draft")["state"], "needs_reconsideration")

    def test_public_turn_and_work_omit_restricted_history_read_after_public_event(self):
        config = self.outbox.config = self.sender.config = {**CONFIG, "private_repository_ids": [321]}
        with patch.object(self.provider, "repository", return_value={**REPO, "private": True}):
            self.held()
        config["private_repository_ids"] = []
        self.add_event(event("public"))
        posts = []
        host = Host(SimpleNamespace(request=lambda *a: posts.append(a[2]) or Response(200, {"status": "recorded"}, {})),
                    self.store, self.outbox)
        self.addCleanup(host.close)
        ref = {"ref": "work", "event_id": "public"}
        with patch.object(self.store, "event", side_effect=AssertionError("reread a full source history")):
            sent, = self.dispatch()
            snapshot = host.observe_queue(ref)
        self.assertEqual(sent["staged_files"], [])
        for queue in (sent["event"]["conversation"]["transport_queue"], snapshot):
            self.assert_scoped_queue(queue, pending=0, held=1)
            self.assertEqual((queue["events"], queue["held_intents"]), ([], []))
        self.assertNotIn("Changed context", json.dumps([sent, posts]))
        config["private_repository_ids"] = [321]
        restored, = host.observe_queue(ref)["held_intents"]
        self.assertEqual(restored["observation"]["history_repo"], {**REPO, "visibility": "private"})
        self.assertEqual(restored["observation"]["history"][-1]["body"], "Changed context")
        restored["observation"]["history_repo"]["id"] = 999
        self.assertEqual(host.queue_gap({"held_intents": [restored]}), "repository_identity_mismatch")

    def test_pending_source_visibility_and_legacy_unlabelled_history(self):
        self.held()
        self.add_event(event("public"))
        private = event("private")
        private["conversation"]["visibility"] = "private"  # no visibility on this older reply route
        private["text"] = "private pending text"
        self.add_event(private)
        sent, = self.dispatch()
        queue = sent["event"]["conversation"]["transport_queue"]
        self.assert_scoped_queue(queue, pending=1, held=0)
        self.assertEqual(queue["events"], [])
        self.assertNotIn(private["text"], Path(sent["staged_files"][0]).read_text())
        self.assertEqual(self.store.one("SELECT state FROM inbox WHERE id='private'")["state"], "blocked")
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET detail=json_remove(detail,'$.history_repo')")
        self.add_event(event("legacy"))
        legacy, = self.dispatch()
        self.assertEqual(legacy["staged_files"], [])
        self.assert_scoped_queue(legacy["event"]["conversation"]["transport_queue"], pending=0, held=1)
        self.assertNotIn("Changed context", json.dumps(legacy))

    def test_legacy_internal_discovery_stays_out_of_turns_and_frozen_queues(self):
        old = event("outside")
        old["message"].update(discovery_only=True, notification={
            "repository": {**REPO, "private": False, "visibility": "internal"}})
        self.add_event(old)
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        frozen = {"events": [{"source_event_id": "outside", "message": old["message"]}]}
        self.assertEqual(host.queue_gap(frozen), "notification_public_visibility_unproven")
        sent, = self.dispatch()
        self.assert_scoped_queue(sent["event"]["conversation"]["transport_queue"], pending=1, held=0)
        self.assertNotIn("internal", json.dumps(sent))
        self.assertEqual(self.store.one("SELECT state FROM inbox WHERE id='outside'")["state"], "blocked")

    def test_legacy_public_approval_requires_a_new_read_and_an_explicit_decision(self):
        self.send_tool()
        legacy = {"history": [{"body": "old restricted history"}],
                  "candidate_response": {"body": "old restricted response"},
                  "current_fingerprint": "old approval", "approved_fingerprint": "old approval"}
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET detail=?", (json.dumps(legacy),))
        prior = self.send_tool()
        self.assertEqual(prior["code"], "private_repository_not_selected")
        self.assertNotIn("old", json.dumps(prior))
        self.assertFalse(self.advance())
        self.assertFalse(self.provider.posts)
        refreshed = self.send_tool()
        self.assertEqual(refreshed["state"], "needs_reconsideration")
        detail = refreshed["detail"]
        self.assertEqual(detail["history"], self.provider.rows)
        self.assertEqual(detail["history_repo"], {**REPO, "visibility": "public"})
        self.assertNotIn("old", json.dumps(refreshed))
        self.assertIn("old restricted response", self.store.one("SELECT detail FROM outbox")["detail"])
        with self.assertRaisesRegex(ValueError, "reconsideration_observation_mismatch"):
            self.send_tool(reconsider_fingerprint="old approval")
        self.assertFalse(self.advance())
        self.assertFalse(self.provider.posts)
        self.send_tool(reconsider_fingerprint=detail["current_fingerprint"])
        self.assertTrue(self.advance())
        self.assertEqual(len(self.provider.posts), 1)

    def test_exact_replay_refreshes_legacy_hold_even_when_the_thread_reverted(self):
        self.held()
        self.provider.rows.pop()
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET detail=json_set(json_remove(detail,'$.history_repo'),"
                       "'$.current_fingerprint','legacy')")
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        self.outbox.config = {**CONFIG, "private_repository_ids": [321]}
        frozen = host.queue_snapshot("event-1")
        with self.assertRaisesRegex(ValueError, "reconsideration_observation_mismatch"):
            self.send_tool(reconsider_fingerprint="wrong")
        self.assertEqual(self.store.one("SELECT state FROM outbox")["state"], "needs_reconsideration")
        self.outbox.config = CONFIG
        self.assertIn("Changed context", json.dumps(frozen))
        self.assertNotIn("Changed context", json.dumps(self.send_tool(reconsider_fingerprint="legacy")))
        self.assertFalse(self.advance())
        fresh = self.outbox.inspect("tool:request-1")
        self.assertEqual(fresh["state"], "needs_reconsideration")
        self.assertEqual(fresh["detail"]["history"], self.provider.rows)
        self.assertEqual(host.queue_gap(frozen), "private_repository_not_selected")
        self.assertFalse(self.provider.posts)
        self.send_tool(reconsider_fingerprint=fresh["detail"]["current_fingerprint"])
        self.assertTrue(self.advance())

    def test_public_history_after_private_send_does_not_reveal_its_candidate_or_receipt(self):
        config = self.outbox.config = self.sender.config = {**CONFIG, "private_repository_ids": [321]}
        close = {"operation": "close", "state_reason": "completed"}
        self.send_tool(**close)
        with patch.object(self.provider, "repository", return_value={**REPO, "private": True}):
            self.advance()
            pending = self.send_tool(**close)
            self.send_tool(**close, reconsider_fingerprint=pending["detail"]["current_fingerprint"])
            self.assertTrue(self.advance())
        sent = self.send_tool(**close)
        self.assertIn("candidate_response", sent["detail"])
        self.provider.rows.pop()  # this comment isn't in today's public snapshot
        self.advance()
        config["private_repository_ids"] = []
        held = self.send_tool(**close)
        self.assertEqual(held["state"], "needs_reconsideration")
        self.assertEqual(held["detail"]["history_repo"]["visibility"], "public")
        self.assertNotIn("candidate_response", held["detail"])
        self.assertEqual(held["parts"][0]["receipt"], {"provider_id": 701})
        self.assertNotIn("An explanation", json.dumps(held))
        self.assertEqual((len(self.provider.posts), self.provider.closures), (1, []))

    def test_unverified_source_cannot_release_an_old_request_or_held_queue(self):
        self.held()
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        snapshot = host.queue_snapshot("event-1")
        self.assertEqual(len(snapshot["held_intents"]), 1)
        for state in ("enriching", "unverified"):
            with self.store.transaction() as db:
                db.execute("UPDATE inbox SET state=?", (state,))
            self.assertEqual(host.queue_gap(snapshot), "retained_object_unverified")
            self.assertEqual(host.queue_snapshot("event-1")["held_intents"], [])
            self.assertEqual(self.send_tool()["code"], "retained_object_unverified")
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET state='queued',detail='{}'")
        self.provider.rows.pop()
        self.assertFalse(self.advance())
        self.assertEqual(self.host.lookups, 1)  # only the initial hold
        self.assertFalse(self.provider.posts)

    def test_old_ready_scope_failures_stay_local_in_turns_and_held_retries(self):
        self.held()
        host = Host(None, self.store, self.outbox)
        self.addCleanup(host.close)
        frozen = host.queue_snapshot("event-1")
        self.add_event(event("next"))
        old = event("unchecked")
        old["message"]["coverage_gaps"].append({"scope": "history", "code": "private_repository_not_selected"})
        self.add_event(old)
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='ready',event=json_set(event,'$.message.coverage_gaps',json(?)) "
                       "WHERE id='event-1'", (json.dumps([{"scope": "history", "code": "repository_identity_mismatch"}]),))
        self.assertEqual(host.queue_gap(frozen), "retained_object_unverified")
        sent, = self.dispatch()
        self.assertEqual(sent["event"]["source_event_id"], "next")
        self.assert_scoped_queue(sent["event"]["conversation"]["transport_queue"], pending=1, held=1)
        self.assertNotIn("Changed context", json.dumps(sent))
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET state='queued',detail='{}'")
        self.provider.rows.pop()
        self.assertFalse(self.advance())
        self.assertEqual(self.host.lookups, 1)

    def test_upgrade_preserves_offered_turn_and_identifies_first_offer_after_access_returns(self):
        private = event("private")
        private["conversation"]["visibility"] = "private"
        private["text"] = "hidden pending text"
        self.add_event(private)
        offered, = self.dispatch(response={"disposition": "retry"})
        self.assert_scoped_queue(offered["event"]["conversation"]["transport_queue"], pending=1, held=0)
        self.assertNotIn(private["text"], json.dumps(offered))
        self.assertNotIn("identity", offered["event"])
        self.assertIsNone(self.store.meta("dispatch:private"))
        self.store.set_meta("host_capabilities", {"presence_identity": 1})
        self.store.set_meta("auth:writer", {"state": "valid", "id": 11, "login": "service-writer"})
        self.outbox.config = {**CONFIG, "private_repository_ids": [321]}
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET due=0")
        sent = {p["event"]["source_event_id"]: p for p in self.dispatch()}
        self.assertEqual(sent["event-1"], offered)
        self.assertEqual(sent["private"]["event"]["identity"]["sends_as"]["id"], "11")
        self.assertEqual(sent["private"]["event"]["text"], private["text"])

    def test_work_refresh_reports_changes_only_in_withheld_counts(self):
        posts = []
        host = Host(SimpleNamespace(request=lambda *a: posts.append(a[2]) or Response(200, {"status": "recorded"}, {})),
                    self.store, self.outbox)
        self.addCleanup(host.close)
        ref = {"ref": "work", "event_id": "event-1"}
        public = event("later-public")
        self.add_event(public)
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='blocked' WHERE id='later-public'")
        initial = host.observe_queue(ref)
        self.assertNotIn("out_of_scope", initial)
        self.assertEqual([e["source_event_id"] for e in initial["events"]], ["later-public"])
        private = event("later-private")
        private["conversation"]["visibility"] = "internal"
        self.add_event(private)
        update = host.observe_queue(ref)
        self.assert_scoped_queue(update, pending=1, held=0)
        self.assertNotEqual(update["source"], initial["source"])
        self.assertEqual(update["events"], initial["events"])
        self.assertEqual(host.observe_queue(ref), update)
        self.assertEqual(len(posts), 2)
        self.assertNotIn("later-private", json.dumps(posts))

    def test_frozen_turn_and_unacknowledged_report_wait_for_internal_access(self):
        config = self.outbox.config = self.sender.config = {**CONFIG, "private_repository_ids": [321]}
        with patch.object(self.provider, "repository", return_value={**REPO, "private": False, "visibility": "internal"}):
            self.held()
        self.add_event(event("public"))
        first, = self.dispatch(response={"disposition": "retry"})
        path = Path(first["staged_files"][0])
        body = path.read_bytes()
        posts, ref = [], {"ref": "work", "event_id": "public"}
        host = Host(SimpleNamespace(request=lambda *a: posts.append(a[2]) or Response(503, {}, {})), self.store, self.outbox)
        self.addCleanup(host.close)
        host.observe_queue(ref)
        frozen = self.store.meta("queue_report:work")
        config["private_repository_ids"] = []
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET state='delivered', detail='{}'")
            db.execute("UPDATE inbox SET due=0")
        self.add_event(event("later"))
        later, = self.dispatch()
        self.assertEqual(later["event"]["source_event_id"], "later")
        host.observe_queue(ref)
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.store.meta("queue_report:work"), frozen)
        self.assertEqual(self.store.meta("dispatch:public"), first)
        config["private_repository_ids"] = [321]
        self.store.set_meta("host_capabilities", {"presence_identity": 1})
        self.store.set_meta("auth:writer", {"state": "valid", "id": 11, "login": "service-writer"})
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET due=0")
        self.assertEqual(self.dispatch(), [first])
        self.assertEqual(path.read_bytes(), body)
        host.observe_queue(ref)
        self.assertEqual(posts, [posts[0], posts[0]])

    def test_renamed_repository_read_and_uncertain_recovery_use_selection_without_resend(self):
        self.send_tool(operation="close", state_reason="completed")
        original = self.store.one("SELECT intent FROM outbox")["intent"]
        renamed = {**REPO, "full_name": "example/renamed"}
        config = self.sender.config = self.outbox.config = {**CONFIG, "repositories": [renamed]}
        self.provider.fail_post = self.provider.store_post_before_failure = True
        with patch.object(self.provider, "repository", return_value={**renamed, "private": False}), \
                patch.object(self.provider, "thread_snapshot", wraps=self.provider.thread_snapshot) as read:
            self.advance()
            self.assertEqual(read.call_args.args[0]["repo"], renamed)
            config["repositories"] = []
            self.sender.reconcile_uncertain()
            self.assertEqual(read.call_count, 1)
        self.assertEqual(self.store.one("SELECT state FROM outbox")["state"], "uncertain")
        config.update(repositories=[renamed], private_repository_ids=[321])
        self.provider.rows[-1]["issue_url"] = self.provider.http.base + "/repos/example/renamed/issues/1"
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET due=0")
        with patch.object(self.provider, "repository", return_value={**renamed, "private": True}), \
                patch.object(self.provider, "thread_snapshot", wraps=self.provider.thread_snapshot) as read:
            self.sender.reconcile_uncertain()
            self.assertEqual(read.call_args.args[0]["repo"], renamed)
        result = self.outbox.inspect("tool:request-1")
        self.assertEqual(result["state"], "needs_reconsideration")
        self.assertEqual(result["detail"]["history_repo"], {**renamed, "visibility": "private"})
        self.assertEqual(result["parts"][0]["receipt"]["physical_route"]["repo"], renamed)
        self.assertEqual(self.store.one("SELECT intent FROM outbox")["intent"], original)
        self.advance()
        self.assertEqual((len(self.provider.posts), self.provider.closures), (1, []))

    def test_next_genuine_event_has_prior_held_intent_without_changing_provider_custody(self):
        self.held()
        next_event = event("next-provider-event")
        self.add_event(next_event)
        original = self.store.rows("SELECT id,event FROM inbox ORDER BY seq")
        sent, = self.dispatch()
        queue = sent["event"]["conversation"].pop("transport_queue")
        # The host gets the documented thread snapshot; every raw provider row stays in connector custody.
        self.assertEqual(sent["event"], wire_event(next_event))
        self.assertEqual(sent["event"]["conversation"]["history"]["retained_rows"], len(next_event["conversation"]["history"]["rows"]))
        self.assertNotIn("rows", sent["event"]["conversation"]["history"])
        self.assertEqual(sent["event"]["conversation"]["thread_history"], next_event["conversation"]["thread_history"])
        self.assertEqual(queue["after_source_event_id"], "next-provider-event")
        held, = queue["held_intents"]
        self.assertEqual((held["delivery_id"], held["source_event_id"]), ("tool:request-1", "event-1"))
        self.assertEqual(queue["events"], [])
        source = json.loads(Path(sent["staged_files"][0]).read_text())
        self.assertEqual(source["transport_queue"], queue)
        self.assertEqual(source["authority"], "context_only")
        self.assertEqual(source["attribution"], "unknown")
        self.assertEqual(self.store.rows("SELECT id,event FROM inbox ORDER BY seq"), original)
        self.assertFalse(self.provider.posts)

    def test_other_thread_repository_and_account_cannot_inherit_held_intent(self):
        self.held()
        for field, value in (("thread_id", "issue.2"), ("conversation_id", "repo.999"), ("account_id", "other-account")):
            other = event("other-" + field)
            other[field] = value
            other["conversation_key"] = ":".join(other[k] for k in ("provider", "account_id", "conversation_id", "thread_id"))
            self.add_event(other)
        for sent in self.dispatch():
            self.assertEqual(sent["staged_files"], [])
            self.assertNotIn("transport_queue", sent["event"]["conversation"])

    def test_retry_after_restart_freezes_wire_and_source_even_when_outbox_changes(self):
        self.held()
        self.add_event(event("next-provider-event"))
        first, = self.dispatch(response={"disposition": "retry", "code": "allowance_exhausted"})
        attachment = Path(first["staged_files"][0])
        raw = attachment.read_bytes()
        attachment.unlink()  # source is rebuilt from frozen bytes, never today's queue
        with self.store.transaction() as db:
            db.execute("UPDATE outbox SET state='delivered',detail='{}'")
            db.execute("UPDATE inbox SET state='submitting',due=0 WHERE id='next-provider-event'")
        self.store.close()
        self.store = Store(self.scratch.name)
        self.store.recover()
        self.outbox = Outbox(self.store, CONFIG)
        retry, = self.dispatch()
        self.assertEqual(retry, first)
        self.assertEqual(attachment.read_bytes(), raw)

    def test_empty_first_snapshot_and_legacy_response_stay_exact_on_retry(self):
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='accepted'")
        self.add_event(event("next-provider-event"))
        first, = self.dispatch(response={"disposition": "retry"})
        self.assertEqual(first["staged_files"], [])
        self.held()
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='ready',due=0 WHERE id='next-provider-event'")
        retry, = self.dispatch()
        self.assertEqual(retry, first)
        original = event("legacy-retry")
        self.add_event(original)
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET response='{}' WHERE id='legacy-retry'")
        legacy, = self.dispatch()
        self.assertEqual(legacy["staged_files"], [])
        self.assertEqual(legacy["event"], wire_event(original))

    def test_context_publication_closes_temporary_handle_before_replace(self):
        import os
        import tempfile
        self.held()
        self.add_event(event("next-provider-event"))
        opened = []
        create, replace = tempfile.NamedTemporaryFile, os.replace
        def tracked_file(*args, **kwargs):
            file = create(*args, **kwargs)
            opened.append(file)
            return file
        def replace_after_close(source, target):
            self.assertTrue(opened and all(file.closed for file in opened))
            return replace(source, target)
        with patch("gh_presence.host.tempfile.NamedTemporaryFile", tracked_file), patch("gh_presence.host.os.replace", replace_after_close):
            sent, = self.dispatch()
        self.assertTrue(Path(sent["staged_files"][0]).is_file())

    def test_unreadable_source_blocks_intake_instead_of_sending_without_context(self):
        self.held()
        self.add_event(event("next-provider-event"))
        with patch.object(Host, "stage_context", side_effect=OSError("fixture disk failure")):
            self.assertEqual(self.dispatch(), [])
        self.assertEqual(self.store.one("SELECT state FROM inbox WHERE id='next-provider-event'")["state"], "blocked")
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE scope='intake:next-provider-event'")["code"], "held_context_source_unavailable")
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET due=0 WHERE id='next-provider-event'")
        retried, = self.dispatch()
        self.assertTrue(retried["staged_files"])

    def test_next_author_queue_updates_include_old_source_intents(self):
        self.held()
        self.add_event(event("next-provider-event"))
        seen = []
        host = Host(SimpleNamespace(request=lambda *args: seen.append(args) or Response(200, {"status": "recorded"}, {})), self.store, self.outbox)
        self.addCleanup(host.close)
        host.observe_queue({"ref": "next-author", "event_id": "next-provider-event"})
        self.assertEqual(seen[0][1], "/presence/work/next-author")
        self.assertEqual(seen[0][2]["transport_queue"]["held_intents"][0]["source_event_id"], "event-1")
