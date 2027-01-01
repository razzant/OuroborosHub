"""Selected GitHub pages over synthetic HTTP, including a GHES base path."""
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_transport import CONFIG, REPO, WRITER, FakeHost, issue
from gh_presence.collector import Collector, ENRICH_ATTEMPTS, ENRICH_RECORD_ATTEMPTS
from gh_presence.host import Host
from gh_presence.http import HTTP, Response, TransportError
from gh_presence.outbox import Outbox, Sender
from gh_presence.provider import GitHub
from gh_presence.store import Store, digest

BASE = "https://fixture.invalid/api/v3"
NAME = "new/project"
ROOT = "/repos/" + NAME
NUMERIC = "/repositories/321"
QUERY = "?page=2&since=a%2Bb&x=1&x=2"
OLD = "/repos/example/project"
PAGE = {"kind": "issues", "repo": REPO, "path": BASE + OLD + "/issues" + QUERY}
DISC = {"id": "D1", "number": 7, "repository": {"databaseId": 321, "visibility": "PUBLIC"}}


def discussion(node, **extra):
    return Response(200, {"data": {"repository": {**DISC["repository"], "discussion": node}}, **extra}, {})


class RetainedScope(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.store = Store(scratch.name)
        self.addCleanup(self.store.close)
        self.repo = {**REPO, "full_name": NAME, "private": False}
        self.config = {**CONFIG, "repositories": [{**REPO, "full_name": NAME}], "api_base_url": BASE,
                       "private_repository_ids": []}
        http = HTTP(BASE, "synthetic")
        self.calls, self.pages, self.metadata = [], {}, []
        def request(method, path, data=None, headers=None):
            path = http.url(path).removeprefix(BASE)
            self.calls.append((path, headers, data))
            if path == ROOT:
                if self.metadata:
                    return self.metadata.pop(0)
                if headers and headers.get("If-None-Match") == '"same"':
                    return Response(304, None, {})
                return Response(200, self.repo, {"etag": '"same"'})
            result = self.pages.get(path, Response(404, {}, {}))
            return result.pop(0) if isinstance(result, list) else result
        http.request = request
        self.provider = GitHub(http, self.store, config=self.config)
        self.collector = Collector(self.store, self.provider, self.config)

    def queue(self, spec, stream="repo:321:issues"):
        with self.store.transaction() as db:
            self.store.job(db, stream, spec)

    def retry(self):
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=0")
        return self.collector.tick()

    def held(self, code):
        self.assertFalse(self.collector.tick())
        job = self.store.one("SELECT * FROM jobs WHERE state='pending' ORDER BY due")
        self.assertGreater(job["due"], time.time())
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE scope=?", ("page:" + str(job["id"]),))["code"], code)
        self.assertFalse(self.collector.tick())

    def test_reused_name_holds_then_corrected_settings_resume_same_page(self):
        self.config["repositories"] = [REPO]
        self.pages[OLD] = Response(200, {**REPO, "id": 999, "private": False}, {})
        self.pages[PAGE["path"][len(BASE):]] = Response(200, [issue(99)], {})
        self.queue(PAGE)
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        self.held("repository_identity_mismatch")
        self.assertEqual([p for p, *_ in self.calls], [OLD])
        self.assertEqual(json.loads(self.store.one("SELECT spec FROM jobs")["spec"]), PAGE)
        self.assertFalse(self.store.rows("SELECT * FROM snapshots"))
        self.config["repositories"] = [{**REPO, "full_name": NAME}]
        path = ROOT + "/issues" + QUERY
        self.pages[path] = Response(200, [issue()], {"link": f'<{BASE}/repositories/321/issues?page=3>; rel="next"'})
        self.assertTrue(self.retry())
        self.pages[NUMERIC + "/issues?page=3"] = Response(200, [issue()], {})
        self.assertTrue(self.collector.tick())
        self.assertEqual([p for p, *_ in self.calls], [OLD, ROOT, path, ROOT, ROOT, NUMERIC + "/issues?page=3", ROOT])
        for i in (3, 4, 6):
            self.assertEqual(self.calls[i][1], {"If-None-Match": '"same"'})
        self.assertEqual(self.store.rows("SELECT state FROM inbox"), [{"state": "baseline"}])
        self.assertEqual(self.store.one("SELECT json_extract(event,'$.conversation.full_name') name FROM inbox")["name"], NAME)

    def test_private_and_internal_hold_before_unchanged_or_child_read(self):
        self.repo["visibility"] = "internal"
        self.queue({"kind": "reviews", "number": 3, "repo": REPO, "path": OLD + "/pulls/3/reviews"})
        self.held("private_repository_not_selected")
        self.assertEqual([p for p, *_ in self.calls], [ROOT])

    def test_internal_is_distinct_from_private_at_both_page_boundaries(self):
        self.config["private_repository_ids"] = [321]
        private = {**self.repo, "private": True, "visibility": "private"}
        internal = {**private, "visibility": "internal"}
        self.queue(PAGE)
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [], {"etag": "unverified"})
        self.metadata = [Response(200, private, {}), Response(200, internal, {})]
        self.held("repository_visibility_changed")
        self.assertFalse(self.store.rows("SELECT * FROM http_cache"))
        self.assertIsNone(self.store.meta("scan:repo:321:issues"))
        self.metadata = [Response(200, internal, {})]
        self.queue({"kind": "discussions", "repo": REPO})
        project = {"databaseId": 321, "visibility": "PRIVATE", "discussions": {
            "nodes": [], "pageInfo": {"hasNextPage": False}}}
        self.pages["/graphql"] = Response(200, {"data": {"repository": project}}, {})
        self.assertFalse(self.collector.tick())
        self.assertEqual(self.store.rows("SELECT code FROM gaps WHERE resolved IS NULL"), [{"code": "repository_visibility_changed"}] * 2)
        self.assertEqual(len(self.store.rows("SELECT * FROM jobs WHERE state='pending'")), 2)

    def test_collected_internal_reply_and_private_to_internal_change(self):
        self.config["private_repository_ids"] = [321]
        self.pages["/user"] = Response(200, WRITER, {})
        outbox = Outbox(self.store, self.config)
        sender = Sender(self.store, self.provider, FakeHost(), self.config)
        for number, visibility in enumerate(("private", "internal"), 1):
            path = ROOT + "/issues/" + str(number)
            item = {**issue(number), "url": BASE + path}
            self.pages[path] = Response(200, item, {})
            self.pages[path + "/comments?per_page=100"] = Response(200, [], {})
            feed = ROOT + "/issues?page=" + str(number)
            self.pages[feed] = Response(200, [item], {})
            self.metadata = [Response(200, {**self.repo, "private": True, "visibility": visibility}, {})] * 2
            self.queue({**PAGE, "path": feed})
            self.assertTrue(self.collector.tick())
            event = json.loads(self.store.one("SELECT event FROM inbox ORDER BY seq DESC LIMIT 1")["event"])
            self.assertEqual(event["conversation"]["visibility"], visibility)
            self.assertEqual(event["message"]["reply_route"]["repo"]["visibility"], visibility)
            outbox.enqueue(visibility, event["source_event_id"], "reply", {})
        self.repo["visibility"] = "internal"  # the REST private flag can also be false
        self.assertFalse(sender.tick())
        self.assertEqual(outbox.inspect("private")["state"], "needs_reconsideration")
        self.assertFalse(any(p.endswith("/comments") for p, *_ in self.calls))
        body = self.store.one("SELECT body FROM parts WHERE delivery_id='internal'")["body"]
        comment = {"id": 44, "user": WRITER, "body": body, "issue_url": BASE + path}
        self.pages[path + "/comments"] = Response(201, comment, {})
        self.pages[ROOT + "/issues/comments/44"] = Response(200, comment, {})
        self.assertTrue(sender.tick())
        self.assertEqual(outbox.inspect("internal")["parts"][0]["receipt"]["visibility"], "internal")
        self.assertEqual([p for p, *_ in self.calls if p.endswith("/comments")], [path + "/comments"])

    def test_page_and_history_share_one_final_conditional_check_before_commit(self):
        self.queue(PAGE)
        first = ROOT + "/issues" + QUERY
        self.pages[first] = Response(200, [issue(1), issue(2)], {"etag": '"rows"', "link": f'<{ROOT}/issues?page=3>; rel="next"'})
        for n in (1, 2):
            path = ROOT + "/issues/" + str(n)
            self.pages[path] = Response(200, {**issue(n), "url": BASE + path}, {})
            self.pages[path + "/comments?per_page=100"] = Response(200, [{"id": 42, "body": "restricted"}], {"etag": '"text"'})
        self.metadata = [Response(200, self.repo, {"etag": '"before"'}), Response(200, {**self.repo, "id": 999}, {})]
        self.held("repository_identity_mismatch")
        self.assertEqual([p for p, *_ in self.calls if p == ROOT], [ROOT, ROOT])
        self.assertEqual(self.calls[-1][:2], (ROOT, {"If-None-Match": '"before"'}))
        self.assertNotIn("restricted", str(self.store.rows("SELECT value FROM http_cache")))
        self.assertEqual(self.store.rows("SELECT state FROM jobs"), [{"state": "pending"}])
        self.assertFalse(self.store.rows("SELECT * FROM snapshots"))
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))
        self.assertIsNone(self.store.meta("thread_root:321:1"))
        self.assertIsNone(self.store.meta("scan:repo:321:issues"))
        # Selected private access does not permit mixing two visibilities in one observation.
        self.config["private_repository_ids"] = [321]
        self.metadata = [Response(200, self.repo, {}), Response(200, {**self.repo, "private": True}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "repository_visibility_changed")
        self.assertTrue(self.retry())
        self.assertEqual(len(self.store.rows("SELECT * FROM snapshots")), 2)
        self.assertIn("restricted", str(self.store.rows("SELECT value FROM http_cache")))

    def test_304_reuses_the_checked_body_and_link_without_staging_another_copy(self):
        repo = {**self.config["repositories"][0], "visibility": "public"}
        path = ROOT + "/issues"
        scope = (repo, "/issues")
        first = Response(200, [issue()], {"etag": "same", "link": f'<{path}?page=2>; rel="next"'})
        self.pages[path] = [first, Response(304, None, {})]
        with self.provider.rest_reads(repo):
            self.provider.get(path, scope=scope)
        with self.provider.rest_reads(repo), patch("gh_presence.provider.dump", side_effect=AssertionError("recopied a 304")):
            self.assertEqual(self.provider.get(path, scope=scope), first)

    def test_final_check_respects_the_collection_quota_reserve(self):
        self.queue(PAGE)
        reset = time.time() + 180
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [], {
            "x-ratelimit-remaining": str(self.config["quota_reserve"]), "x-ratelimit-reset": str(reset)})
        with self.provider.collection():
            self.held("provider_quota_reserve")
        self.assertEqual(self.store.one("SELECT due FROM jobs")["due"], reset)
        self.assertEqual([p for p, *_ in self.calls], [ROOT, ROOT + "/issues" + QUERY])

    def test_optional_history_leaves_the_last_request_for_the_page_check(self):
        self.queue(PAGE)
        path = ROOT + "/issues/1"
        quota = {"x-ratelimit-remaining": str(self.config["quota_reserve"] + 1),
                 "x-ratelimit-reset": str(time.time() + 180)}
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [issue()], {})
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, quota)
        self.pages[path + "/comments?per_page=100"] = Response(200, [], {
            **quota, "x-ratelimit-remaining": str(self.config["quota_reserve"])})
        with self.provider.collection():
            self.assertTrue(self.collector.tick())
        self.assertEqual([p for p, *_ in self.calls], [ROOT, ROOT + "/issues" + QUERY, path, ROOT])
        event = json.loads(self.store.one("SELECT event FROM inbox WHERE state='ready'")["event"])
        self.assertEqual(event["conversation"]["thread_history"]["error"], "provider_quota_reserve")
        self.assertIn("watermark", self.store.meta("scan:repo:321:issues"))

    def test_an_old_opening_cannot_name_another_projects_thread_or_its_author(self):
        for number, kind in ((1, "pr"), (2, "issue")):
            self.store.set_meta(f"thread_kind:321:{number}", "issue")
            self.store.set_meta(f"thread_root:321:{number}", {"id": 999, "kind": "issue", "actor_id": "11"})
            path = ROOT + "/issues/" + str(number)
            item = {**issue(number), "url": BASE + path, "user": {"id": 33}}
            if kind == "pr":
                item["pull_request"] = {}
            self.pages[path] = Response(200, item, {})
            self.pages[path + "/comments?per_page=100"] = Response(200, [], {})
            feed = ROOT + "/issues/comments?page=" + str(number)
            self.pages[feed] = Response(200, [{"id": 500 + number, "body": "reply", "issue_url": BASE + path}], {})
            self.queue({"kind": "comments", "repo": REPO, "path": feed})
            self.assertTrue(self.collector.tick())
            event = json.loads(self.store.one("SELECT event FROM inbox ORDER BY seq DESC LIMIT 1")["event"])
            self.assertEqual(event["thread_id"], f"{kind}.{number}")
            self.assertNotIn("my_thread", event["facts"])
            self.assertEqual(sum(p == path for p, *_ in self.calls), 1)

    def test_old_review_job_uses_the_verified_pull_creation_time(self):
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        for number, expected in ((1, "ready"), (2, "baseline")):
            path = ROOT + "/issues/" + str(number)
            stamp = "2026-04-01T00:00:00Z" if number == 1 else issue()["created_at"]
            self.pages[path] = Response(200, {**issue(number), "url": BASE + path, "created_at": stamp, "pull_request": {}}, {})
            child = f"/pulls/{number}/requested_reviewers"
            self.pages[ROOT + child] = Response(200, {"users": [WRITER], "teams": []}, {})
            self.queue({"kind": "requests", "repo": REPO, "number": number, "path": OLD + child,
                        "created_at": issue()["created_at"] if number == 1 else "2026-04-01T00:00:00Z"})
            self.assertTrue(self.collector.tick())
            row = self.store.one("SELECT state,event FROM inbox ORDER BY seq DESC LIMIT 1")
            self.assertEqual(row["state"], expected)
            self.assertEqual(json.loads(row["event"])["message"]["raw"]["created_at"], stamp)
            self.assertEqual(sum(p == path for p, *_ in self.calls), 1)

    def test_standalone_snapshot_discards_history_when_repository_changes(self):
        self.config["private_repository_ids"] = [321]
        route = {"number": 1, "kind": "comment", "thread_kind": "issue", "repo": self.config["repositories"][0]}
        path = ROOT + "/issues/1"
        comments = path + "/comments?per_page=100"
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {"etag": '"opening"'})
        self.pages[comments] = Response(200, [{"id": 2, "body": "restricted"}], {"etag": '"text"'})
        for change, code in (({"private": True}, "repository_visibility_changed"),
                             ({"id": 999}, "repository_identity_mismatch")):
            with self.subTest(change=change):
                self.calls.clear()
                self.metadata = [Response(200, self.repo, {"etag": '"before"'}), Response(200, {**self.repo, **change}, {})]
                with self.assertRaisesRegex(TransportError, code):
                    self.provider.thread_snapshot(route)
                self.assertEqual([p for p, *_ in self.calls], [ROOT, path, comments, ROOT])
                self.assertEqual(self.calls[-1][1], {"If-None-Match": '"before"'})
                self.assertEqual(len(self.store.rows("SELECT * FROM http_cache")), 1)  # repository only

    def test_public_snapshot_preserves_raw_repository_permissions_and_target(self):
        self.repo["permissions"] = {"push": True}
        route = {"number": 1, "kind": "comment", "thread_kind": "issue", "repo": self.config["repositories"][0]}
        path = ROOT + "/issues/1"
        target = {**issue(), "url": BASE + path}
        self.pages[path] = Response(200, target, {})
        self.pages[path + "/comments?per_page=100"] = Response(200, [], {"link": f'<{BASE}{NUMERIC}/issues/1/comments?page=2>; rel="next"'})
        self.pages[NUMERIC + "/issues/1/comments?page=2"] = Response(200, [{"id": 2}], {})
        self.assertEqual(self.provider.thread_snapshot(route), (self.repo, target, [target, {"id": 2}]))
        self.assertEqual([p for p, *_ in self.calls if p == ROOT], [ROOT, ROOT])
        route.update(kind="discussion", thread_kind="discussion", discussion_id="D1", number=7, reply_to="C1")
        target = {**DISC, "body": "opening"}
        comment, reply = {"id": "C1", "body": "comment"}, {"id": "R1", "body": "reply", "replyTo": {"id": "C1"}}
        end = {"hasNextPage": False}
        node = {"id": "C1", "discussion": DISC, "replies": {"nodes": [reply], "pageInfo": end}}
        self.pages["/graphql"] = [discussion(target), discussion({**DISC, "comments": {"nodes": [comment], "pageInfo": end}}),
                                  Response(200, {"data": {"node": node}}, {})]
        self.assertEqual(self.provider.thread_snapshot(route), (self.repo, target, [target, comment, reply]))
        self.assertEqual([call[2]["variables"] for call in self.calls[-3:]], [
            {"owner": "new", "name": "project", "number": 7},
            {"owner": "new", "name": "project", "number": 7, "after": None}, {"id": "C1", "after": None}])

    def test_redirect_and_history_failure_leave_no_thread_or_cursor_facts(self):
        self.queue(PAGE)
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [issue(), issue(2)], {})
        for n in (1, 2):
            path = ROOT + "/issues/" + str(n)
            self.pages[path] = Response(200, {**issue(n), "url": BASE + path}, {})
            self.pages[path + "/comments?per_page=100"] = Response(200, [], {})
        self.pages[ROOT + "/issues/2"] = Response(302, {}, {"location": BASE + "/repositories/999/issues/2"})
        self.held("issue_transferred")
        self.assertFalse(any("999" in p for p, *_ in self.calls))
        self.assertFalse(self.store.rows("SELECT * FROM meta WHERE key LIKE 'thread_%' OR key LIKE 'scan:%'"))
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))
        self.assertEqual(sum(p == ROOT for p, *_ in self.calls), 1)

    def test_discussion_children_require_the_same_parent_and_public_visibility(self):
        self.queue({"kind": "discussion_replies", "repo": REPO, "number": 7, "node_id": "C1", "discussion_id": "D1"})
        node = {"id": "C1", "discussion": {**DISC, "id": "D2"},
                "replies": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        self.pages["/graphql"] = Response(200, {"data": {"node": node}}, {})
        self.held("discussion_moved_or_identity_mismatch")
        proof = self.calls[-1][2]
        self.assertEqual(proof["variables"], {"id": "C1"})
        self.assertIn("DiscussionComment", proof["query"])
        self.assertNotRegex(proof["query"], "body|title|author|replies")
        node["discussion"] = {**DISC, "repository": {"databaseId": 321, "visibility": "INTERNAL"}}
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "private_repository_not_selected")
        node["discussion"] = DISC
        self.assertTrue(self.retry())
        query = self.calls[-1][2]["query"]
        self.assertIn("discussion {", query)
        self.assertIn("databaseId visibility", query)
        self.assertIn("replies(first:", query)

    def test_moved_between_proof_and_text_null_rows_and_partial_errors_leave_cursor_untouched(self):
        spec = {"kind": "discussion_replies", "repo": REPO, "number": 7, "node_id": "C1",
                "discussion_id": "D1", "cursor": "kept"}
        self.queue(spec)
        parent = {"id": "C1", "discussion": DISC}
        proof = Response(200, {"data": {"node": parent}}, {})
        reply = {"id": "R1", "body": "restricted", "replyTo": {"id": "C1"}}
        node = {**parent, "replies": {"nodes": [reply], "pageInfo": {"hasNextPage": False}}}
        moved = {**node, "discussion": {**DISC, "repository": {"databaseId": 999, "visibility": "PUBLIC"}}}
        self.pages["/graphql"] = [proof, Response(200, {"data": {"node": moved}}, {})]
        self.held("repository_identity_mismatch")
        self.assertNotRegex(self.calls[1][2]["query"], "body|title|author|replies")
        self.assertEqual(self.calls[2][2]["variables"]["after"], "kept")
        partial = {"data": {"node": moved, "rateLimit": None}, "errors": [{"message": "restricted"}]}
        self.pages["/graphql"] = [proof, Response(200, partial, {})]
        self.assertFalse(self.retry())
        gap = self.store.one("SELECT code,detail FROM gaps")
        self.assertEqual(gap["code"], "graphql_partial_errors")
        evidence = self.store.meta(json.loads(gap["detail"])["partial_evidence_key"])
        self.assertEqual((evidence["digest"], evidence["error_count"]), (digest(partial), 1))
        self.assertNotIn("restricted", str(self.store.rows("SELECT * FROM meta")))
        node["replies"]["nodes"] = [None]
        self.pages["/graphql"] = [proof, Response(200, {"data": {"node": node}}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "provider_shape_invalid")
        self.assertEqual(json.loads(self.store.one("SELECT spec FROM jobs")["spec"]), spec)
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))

    def test_dispatch_waits_for_private_reselection(self):
        self.repo["private"] = True
        self.config["private_repository_ids"] = [321]
        self.queue({**PAGE, "path": ROOT + "/issues"})
        self.pages[ROOT + "/issues"] = Response(200, [issue()], {})
        self.assertTrue(self.collector.tick())
        sent = []
        host = Host(SimpleNamespace(request=lambda *a: sent.append(a) or Response(200, {}, {})),
                    self.store, Outbox(self.store, self.config))
        self.addCleanup(host.close)
        self.config["private_repository_ids"] = []
        host.dispatch()
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "blocked")
        self.assertFalse(sent)
        self.config["private_repository_ids"] = [321]
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET due=0")
        host.dispatch()
        for future in host.inflight:
            future.result()
        self.assertEqual(len(sent), 1)

    def scan(self, rows, page, kind="issues"):
        path = ROOT + ("/issues/comments" if kind == "comments" else "/issues") + f"?page={page}"
        self.pages[path] = Response(200, rows, {})
        self.queue({"kind": kind, "repo": REPO, "path": path})
        return self.collector.tick()

    def test_unoffered_comment_blocked_by_legacy_gap_gets_one_fresh_private_notice(self):
        path = ROOT + "/issues/1"
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {})
        comment = {"id": 92, "body": "Hello", "user": WRITER, "issue_url": BASE + path}
        # 0.2.0 accepted a history scope failure as a gap on an otherwise ready event.
        with patch.object(self.collector, "history", return_value=([], "private_repository_not_selected", False, None)):
            self.assertTrue(self.scan([{**comment, "html_url": "https://fixture.invalid/old-only"}], 1, "comments"))
        old = self.store.one("SELECT id,event FROM inbox")
        snapshot = self.store.one("SELECT * FROM snapshots")
        sent = []
        host = Host(SimpleNamespace(request=lambda m, p, data: sent.append(data["event"]) or Response(
            200, {"status": "completed"}, {})), self.store, Outbox(self.store, self.config))
        self.addCleanup(host.close)
        host.dispatch()
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "blocked")
        self.assertIsNone(self.store.meta("dispatch:" + old["id"]))
        self.repo["private"] = True
        self.metadata = [Response(200, self.repo, {})] * 3
        self.pages[path + "/comments?per_page=100"] = Response(200, [comment], {})
        self.assertFalse(self.scan([comment], 2, "comments"))
        self.assertEqual(self.store.one("SELECT * FROM snapshots"), snapshot)
        self.config["private_repository_ids"] = [321]
        self.assertTrue(self.retry())
        self.assertTrue(self.scan([comment], 3, "comments"))
        self.assertEqual(self.store.one("SELECT id,event FROM inbox WHERE state='unverified'"), old)
        self.assertEqual(self.store.meta("unverified_snapshot:" + old["id"]), snapshot)
        host.dispatch()
        host.close()
        fresh, = sent
        self.assertNotIn("old-only", json.dumps(fresh))
        self.assertEqual(fresh["conversation"]["visibility"], "private")
        self.assertEqual(fresh["message"]["reply_route"]["repo"]["visibility"], "private")
        self.assertEqual((fresh["message"]["revision"], fresh["message"]["action"], fresh["text"]), (2, "observed", "Hello"))
        self.assertIsNone(fresh["message"]["previous_source_event_id"])

    def test_ready_legacy_conflict_recovers_first_notice_but_keeps_an_edit_a_change(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        self.assertTrue(self.scan([issue(2)], 1))
        rows = [issue(), {**issue(2), "title": "Revised @service-writer"}]
        with patch.object(self.collector, "history", return_value=([], "repository_identity_mismatch", False, None)):
            self.assertTrue(self.scan(rows, 2))
        with self.store.transaction() as db:
            gap = {"scope": "revision", "code": "edit_record_unavailable", "error": "repository_identity_mismatch"}
            db.execute("UPDATE inbox SET event=json_set(event,'$.message.coverage_gaps',json(?)) "
                       "WHERE json_extract(event,'$.message.raw.number')=1", (json.dumps([gap]),))
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        self.assertTrue(self.scan(rows, 3))
        self.assertTrue(self.scan(rows, 4))
        states = self.store.rows("SELECT state,event FROM inbox ORDER BY seq")
        self.assertEqual([r["state"] for r in states], ["ready", "unverified", "unverified", "ready", "ready"])
        first, change = [json.loads(r["event"]) for r in states[-2:]]
        self.assertIn("new_issue", first["facts"])
        self.assertEqual((change["facts"], change["text"]), ([], ""))
        self.assertIn({"scope": "revision", "code": "prior_revision_unavailable"}, change["message"]["coverage_gaps"])

    def test_legacy_gap_does_not_replay_an_offer_response_work_or_reply(self):
        rows = [issue(n) for n in range(1, 6)]
        with patch.object(self.collector, "history", return_value=([], "repository_identity_mismatch", False, None)):
            self.assertTrue(self.scan(rows, 1))
        frozen, answered, work, reply, racing = [r["id"] for r in self.store.rows("SELECT id FROM inbox ORDER BY seq")]
        self.store.set_meta("dispatch:" + frozen, {})
        with self.store.transaction() as db:
            db.execute("UPDATE inbox SET state='blocked',response='{}' WHERE id=?", (answered,))
            db.execute("INSERT INTO refs(ref,event_id,kind) VALUES('work',?,'work')", (work,))
            db.execute("INSERT INTO outbox(id,event_id,intent,created) VALUES('reply',?,'{}','')", (reply,))
        before = self.store.rows("SELECT * FROM inbox ORDER BY seq")
        # Another lane freezes the last event while the provider read is in flight.
        def freeze(*args, **kwargs):
            self.store.set_meta("dispatch:" + racing, {})
            return [], None, False, None
        with patch.object(self.collector, "history", side_effect=freeze) as read:
            self.assertFalse(self.scan(rows, 2))
            read.assert_called_once()
        self.assertTrue(self.retry())
        self.assertEqual(self.store.rows("SELECT * FROM inbox ORDER BY seq"), before)
        self.assertFalse(self.store.rows("SELECT key FROM meta WHERE key LIKE 'unverified_snapshot:%'"))

    def unavailable_comments(self):
        path = ROOT + "/issues/1"
        self.pages[path] = Response(200, {**issue(), "user": {"id": 88}, "url": BASE + path}, {})
        self.pages[path + "/comments?per_page=100"] = Response(503, {}, {})
        return path

    def test_enrichment_holds_even_past_deadline_and_keeps_original_observation(self):
        self.unavailable_comments()
        row = {"id": 22, "body": "reply", "issue_url": BASE + ROOT + "/issues/1",
               "user": {"id": 88}, "created_at": "2026-04-02T00:00:00Z"}
        self.pages[ROOT + "/issues/comments"] = Response(200, [row], {})
        self.queue({"kind": "comments", "repo": REPO, "path": OLD + "/issues/comments"})
        self.assertTrue(self.collector.tick())
        waiting = self.store.one("SELECT * FROM inbox")
        self.assertEqual(waiting["state"], "enriching")
        key = "enrich:" + waiting["id"]
        saved = {**self.store.meta(key), "first_at": 0}
        self.store.set_meta(key, saved)
        self.pages[ROOT + "/issues/1"] = Response(200, {**issue(), "url": BASE + OLD + "/issues/1"}, {})
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT * FROM inbox"), waiting)
        self.assertEqual(self.store.meta(key), saved)
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE resolved IS NULL")["code"],
                         "issue_moved_or_identity_mismatch")
        # A retry while private can have retained private evidence even after the repo becomes public.
        saved["kwargs"]["repo"]["visibility"] = "private"
        self.store.set_meta(key, saved)
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE resolved IS NULL")["code"],
                         "private_repository_not_selected")
        self.config["private_repository_ids"] = [321]
        self.pages[ROOT + "/issues/1"].data["url"] = BASE + ROOT + "/issues/1"
        self.pages[ROOT + "/issues/1/comments?per_page=100"] = Response(200, [dict(row)], {})
        self.metadata = [Response(200, self.repo, {}), Response(200, {**self.repo, "id": 999}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT * FROM inbox"), waiting)
        self.assertEqual(self.store.meta(key), saved)
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE resolved IS NULL")["code"],
                         "repository_identity_mismatch")
        self.assertTrue(self.retry())
        self.assertEqual(self.store.rows("SELECT state,id FROM inbox"), [{"state": "ready", "id": waiting["id"]}])
        self.assertEqual(self.store.event(waiting["id"])["message"]["raw"], row)
        self.assertEqual(self.store.event(waiting["id"])["conversation"]["visibility"], "private")

    def test_public_revision_never_repeats_a_formerly_private_title_or_assignee(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        self.config["private_repository_ids"] = [321]
        self.metadata = [Response(200, {**self.repo, "private": True}, {})] * 2
        private = {**issue(), "title": "restricted", "assignees": [{"id": 99901, "login": "secret-assignee"}]}
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [private], {})
        self.queue(PAGE)
        self.assertTrue(self.collector.tick())
        self.assertEqual(json.loads(self.store.one("SELECT value FROM snapshots")["value"])["visibility"], "private")
        self.config["private_repository_ids"] = []
        self.pages[ROOT + "/issues?page=3"] = Response(200, [{**issue(), "assignees": [issue()["user"]]}], {})
        self.queue({**PAGE, "path": ROOT + "/issues?page=3"})
        self.assertTrue(self.collector.tick())
        event = json.loads(self.store.one("SELECT event FROM inbox ORDER BY seq DESC LIMIT 1")["event"])
        self.assertEqual(event["conversation"]["visibility"], "public")
        self.assertNotRegex(json.dumps(event), 'restricted|secret-assignee|"99901"')
        self.assertIn("assigned", event["facts"])
        self.assertTrue(any(item["kind"] == "state_change" and issue()["title"] in item["description"]
                            for item in event["message"]["non_text"]))

    def test_public_reviewer_changes_use_only_public_names_even_when_the_ids_stayed_the_same(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        self.config["private_repository_ids"] = [321]
        self.metadata = [Response(200, {**self.repo, "private": True}, {})] * 2
        for i, teams in enumerate(([{"id": 91, "slug": "secret-team"}], [{"id": 91, "slug": "new-team"}], [])):
            path = ROOT + "/pulls/1/requested_reviewers?page=" + str(i)
            self.queue({"kind": "requests", "repo": REPO, "number": 1, "path": path})
            self.pages[path] = Response(200, {"users": [], "teams": teams}, {})
            self.assertTrue(self.collector.tick())
            self.config["private_repository_ids"] = []
        events = self.store.rows("SELECT event FROM inbox ORDER BY seq")
        self.assertEqual(len(events), 2)
        self.assertNotIn("secret-team", events[-1]["event"])
        self.assertIn("new-team", events[-1]["event"])

    def mixed_issues(self):
        path = ROOT + "/issues/1"
        pull = {**issue(), "pull_request": {}, "url": BASE + path, "updated_at": "2026-04-02T00:00:00Z"}
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [pull, issue(2)], {})
        self.queue(PAGE)
        self.pages[path] = Response(200, pull, {})
        self.pages[path + "/comments?per_page=100"] = Response(200, [{"body": "incomplete-history"}], {})
        self.pages[ROOT + "/pulls/1/comments?per_page=100"] = Response(403, {}, {})
        denial = {"type": "FORBIDDEN", "path": ["repository"]}
        item = {"__typename": "PullRequest", "number": 1, "pullTimeline": {"nodes": [
            {"__typename": "RenamedTitleEvent", "actor": {"login": "partial-editor", "databaseId": 91}}]}}
        project = {**DISC["repository"], "issueOrPullRequest": item}
        self.pages["/graphql"] = Response(200, {"errors": [denial], "data": {"repository": project}}, {})
        return denial, project

    def test_mixed_page_holds_on_parent_denial_but_not_on_missing_pull_or_team_permissions(self):
        denial, project = self.mixed_issues()
        with patch.dict(self.pages, {ROOT + "/issues/1": Response(403, {}, {})}):
            self.held("provider_http_403")
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "graphql_access_denied")
        denial["path"] += ["issueOrPullRequest", "pullTimeline", "nodes", 0, "requestedReviewer"]
        with patch.dict(project, issueOrPullRequest=None):
            self.assertFalse(self.retry())  # a denied subfield cannot explain a missing parent
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "graphql_access_denied")
        project["databaseId"] = 999
        self.assertFalse(self.retry())
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))
        project["databaseId"] = 321
        self.assertTrue(self.retry())
        self.assertEqual(self.store.rows("SELECT state FROM inbox ORDER BY seq"), [{"state": "enriching"}, {"state": "ready"}])
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=9999999999 WHERE stream LIKE '%:children'")
        for attempt in range(2, ENRICH_ATTEMPTS + 1):
            self.assertEqual(self.retry_author(), attempt == ENRICH_ATTEMPTS)
        event = self.store.one("SELECT event FROM inbox ORDER BY seq LIMIT 1")["event"]
        self.assertNotRegex(event, "partial-editor|incomplete-history")
        gaps = json.loads(event)["message"]["coverage_gaps"]
        self.assertIn({"scope": "history", "code": "pull_history_access_denied"}, gaps)
        self.assertIn({"scope": "revision", "code": "edit_record_unavailable", "error": "graphql_partial_errors"}, gaps)

    def test_pr_record_denial_does_not_block_the_verified_issues_feed(self):
        denial, project = self.mixed_issues()
        denial.update(path=["repository", "issueOrPullRequest"], message="hidden")
        for conflict in ({"databaseId": 999}, {"visibility": "INTERNAL"},
                         {"issueOrPullRequest": {"__typename": "PullRequest", "number": 9}}):
            with patch.dict(project, conflict):
                self.assertFalse(self.retry())
                self.assertFalse(self.store.rows("SELECT * FROM inbox"))
        project["issueOrPullRequest"] = None
        self.assertTrue(self.retry())
        first, second = self.store.rows("SELECT id,state FROM inbox ORDER BY seq")
        self.assertEqual((first["state"], second["state"]), ("ready", "ready"))
        event = self.store.event(first["id"])
        self.assertNotRegex(json.dumps(event), "hidden|partial-editor|incomplete-history")
        self.assertIn({"scope": "history", "code": "pull_history_access_denied"}, event["message"]["coverage_gaps"])
        self.assertIn({"scope": "revision", "code": "edit_record_unavailable", "error": "pull_record_access_denied"},
                      event["message"]["coverage_gaps"])

    def test_a_denied_legacy_pull_history_counts_only_after_the_repository_check(self):
        denial, _ = self.mixed_issues()
        denial["path"] += ["issueOrPullRequest", "pullTimeline"]
        self.assertTrue(self.collector.tick())
        old = self.old_job()
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET state='removed' WHERE stream LIKE '%:children'")
        self.metadata = [Response(200, self.repo, {}), Response(200, {**self.repo, "id": 999}, {})]
        self.assertFalse(self.retry())
        self.assertNotIn("misses", json.loads(self.store.one("SELECT spec FROM jobs WHERE state='pending'")["spec"]))
        self.assert_unverified(old)

    def test_a_verified_general_pr_comment_survives_denial_of_its_optional_edit_record(self):
        path = ROOT + "/issues/1"
        self.pages[path] = Response(200, {**issue(), "url": BASE + path, "pull_request": {}}, {})
        self.pages[path + "/comments?per_page=100"] = Response(200, [], {})
        self.pages[ROOT + "/pulls/1/comments?per_page=100"] = Response(403, {}, {})
        feed = ROOT + "/issues/comments"
        row = {"id": 20, "node_id": "IC20", "body": "edited", "issue_url": BASE + path,
               "user": {"id": 33}, "created_at": issue()["created_at"], "updated_at": "2026-04-02T00:00:00Z"}
        self.pages[feed] = Response(200, [row], {})
        self.queue({"kind": "comments", "repo": REPO, "path": feed})
        parent = {"number": 1, "repository": {**DISC["repository"], "databaseId": 999}}
        data = {"node": {"id": "IC20", "__typename": "IssueComment", "issue": parent}}
        error = {"type": "FORBIDDEN", "path": ["node"]}
        self.pages["/graphql"] = Response(200, {"data": data, "errors": [error]}, {})
        self.assertFalse(self.collector.tick())
        parent["repository"]["databaseId"] = 321
        data["node"]["id"] = "IC21"
        self.assertFalse(self.retry())
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))
        data["node"] = None
        self.assertTrue(self.retry())
        event = json.loads(self.store.one("SELECT event FROM inbox WHERE state='ready'")["event"])
        self.assertEqual(event["text"], "edited")
        self.assertIn("pull_record_access_denied", str(event["message"]["coverage_gaps"]))

    def old_job(self):
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET spec=json_remove(spec,'$.checked_thread') WHERE stream='repo:321:enrich'")
        return self.store.one("SELECT id,event FROM inbox WHERE state='enriching'")

    def assert_unverified(self, old, attempts=ENRICH_RECORD_ATTEMPTS):
        for n in range(attempts):
            self.assertEqual(self.retry(), n == attempts - 1)
        self.assertEqual(self.store.one("SELECT id,event FROM inbox WHERE state='unverified'"), old)
        self.assertIsNone(self.store.meta("enrich:" + old["id"]))
        self.assertEqual(self.store.one("SELECT state FROM jobs WHERE stream='repo:321:enrich'")["state"], "done")
        gap, = self.store.rows("SELECT code,detail FROM gaps WHERE resolved IS NULL")
        self.assertEqual((gap["code"], json.loads(gap["detail"])["event_id"]), ("retained_object_unverified", old["id"]))

    def waiting_request(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        path = ROOT + "/pulls/1/requested_reviewers"
        self.pages[path] = Response(200, {"users": [{"id": 22, "login": "old-name"}], "teams": []}, {})
        self.pages["/graphql"] = Response(503, {}, {})
        self.queue({"kind": "requests", "repo": REPO, "number": 1, "path": path})
        self.assertTrue(self.collector.tick())
        self.calls.clear()
        return path

    def test_old_request_stays_local_and_an_equal_verified_list_is_observed_once(self):
        path = self.waiting_request()
        old = self.old_job()
        retry = self.store.meta("enrich:" + old["id"])
        snapshot = self.store.one("SELECT * FROM snapshots")
        self.assertEqual(self.collector.release_waiting(), [])
        self.assertFalse(self.calls)
        self.metadata = [Response(200, {**self.repo, "id": 999}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.meta("enrich:" + old["id"]), retry)
        self.assert_unverified(old, 1)
        self.assertEqual([p for p, *_ in self.calls], [ROOT, ROOT])
        self.assertEqual(self.store.meta("unverified:" + old["id"]), retry)
        self.assertEqual(self.collector.release_waiting(), [])
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        self.pages["/graphql"] = Response(404, {}, {})
        for page in ("?i=1", "?i=2"):
            self.pages[path + page] = Response(200, {"users": [issue()["user"]], "teams": []}, {})
            self.queue({"kind": "requests", "repo": REPO, "number": 1, "path": path + page})
            self.assertTrue(self.collector.tick())
        fresh, = self.store.rows("SELECT event FROM inbox WHERE state='ready'")
        self.assertEqual(self.store.meta("unverified_snapshot:" + old["id"]), snapshot)
        self.assertNotIn("old-name", fresh["event"])
        event = json.loads(fresh["event"])
        self.assertEqual(event["facts"], ["review_requested"])
        self.assertIsNone(event["message"]["previous_source_event_id"])
        self.assertEqual(event["message"]["revision"], 2)

    def test_wrong_timeline_cannot_revoke_a_checked_request_page(self):
        self.waiting_request()
        key = self.store.one("SELECT key FROM meta WHERE key LIKE 'enrich:%'")["key"]
        saved = self.store.meta(key)
        self.store.set_meta(key, {**saved, "kwargs": {**saved["kwargs"], "repo": {**REPO, "id": 999}}})
        self.assertEqual(self.collector.release_waiting(), [])
        self.store.set_meta(key, saved)
        item = {"__typename": "PullRequest", "number": 2}
        project = {**DISC["repository"], "issueOrPullRequest": item}
        self.pages["/graphql"] = Response(200, {"data": {"repository": project}}, {})
        self.assertFalse(self.retry())
        job = self.store.one("SELECT spec FROM jobs WHERE state='pending'")
        self.assertEqual(json.loads(job["spec"])["checked_thread"], [321, "pr", 1, None])
        item["number"] = 1
        self.assertFalse(self.retry())  # PR confirmed, timeline record still missing
        self.assertTrue(self.retry())
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "ready")

    def test_new_request_page_can_arrive_before_the_old_job(self):
        path = self.waiting_request() + "?new=1"
        old = self.old_job()
        self.pages["/graphql"] = Response(404, {}, {})
        self.pages[path] = Response(200, {"users": [{"id": 11}], "teams": []}, {})
        self.queue({"kind": "requests", "repo": REPO, "number": 1, "path": path})
        self.assertTrue(self.collector.tick())
        newer = self.store.one("SELECT * FROM snapshots")
        self.assert_unverified(old, 1)
        self.assertEqual(self.store.one("SELECT * FROM snapshots"), newer)
        self.assertNotIn("old-name", self.store.one("SELECT event FROM inbox WHERE state='ready'")["event"])

    def test_unchecked_comment_requires_its_own_id_even_after_retry_metadata_is_lost(self):
        path = self.unavailable_comments()
        row = {"id": 101, "body": "original", "issue_url": BASE + OLD + "/issues/1", "user": {"id": 88}}
        self.pages[ROOT + "/issues/comments"] = Response(200, [row], {})
        self.queue({"kind": "comments", "repo": REPO, "path": OLD + "/issues/comments"})
        self.assertTrue(self.collector.tick())
        waiting = self.store.one("SELECT * FROM inbox")
        key = "enrich:" + waiting["id"]
        saved = {**self.store.meta(key), "first_at": 0}
        self.store.set_meta(key, saved)
        self.old_job()
        self.assertEqual(self.collector.release_waiting(), [])
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {})  # same number, even the same numeric ID
        comments = path + "/comments?per_page=100"
        self.pages[comments] = Response(200, [{**row, "id": 102}], {})
        self.assertFalse(self.retry())
        self.assertEqual(self.store.meta(key), saved)
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "retained_object_unverified")
        with self.store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", (key,))
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT * FROM inbox"), waiting)
        self.pages[comments] = Response(200, [{**row, "body": "edited", "issue_url": BASE + path}], {})
        self.assertTrue(self.retry())
        self.assertEqual(self.store.event(waiting["id"])["message"]["raw"], row)
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "unverified")
        self.assertEqual(self.calls[-1][0], ROOT)

    def missing_comment(self):
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        path = self.unavailable_comments()
        raw = {"id": 31, "body": "original", "issue_url": BASE + path, "created_at": "2026-04-01T00:00:00Z"}
        later = {**raw, "id": 32, "body": "later", "created_at": "2026-01-01T00:00:00Z", "updated_at": raw["created_at"]}
        self.pages[ROOT + "/issues/comments"] = Response(200, [raw, later], {})
        self.queue({"kind": "comments", "repo": REPO, "path": OLD + "/issues/comments"})
        self.assertTrue(self.collector.tick())
        return self.old_job(), path, later

    def test_missing_old_comment_holds_changes_only_for_successful_rereads(self):
        old, path, later = self.missing_comment()
        sent = []
        host = Host(SimpleNamespace(request=lambda m, p, data: sent.append(data["event"]) or Response(
            200, {"status": "completed"}, {})), self.store, Outbox(self.store, self.config))
        self.addCleanup(host.close)
        host.dispatch()
        self.assertFalse(host.inflight)
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {})
        comments = path + "/comments?per_page=100"
        for response in (Response(403, {}, {}), Response(503, {}, {}), Response(200, [], {
                "link": f'<{BASE}{comments}>; rel="next"'})):
            self.pages[comments] = response
            self.assertFalse(self.retry())
        self.pages[comments] = Response(200, [later], {})
        self.assert_unverified(old)
        host.dispatch()
        host.close()
        self.assertEqual([value["text"] for value in sent], ["later"])
        # A late equal comment must also survive the unchanged-comment shortcut.
        feed = ROOT + "/issues/comments?late"
        self.queue({"kind": "comments", "repo": REPO, "path": feed})
        self.pages[feed] = self.pages[comments] = self.pages[ROOT + "/issues/comments"]
        self.assertTrue(self.collector.tick())
        fresh, = self.store.rows("SELECT event FROM inbox WHERE state='ready'")
        self.assertEqual(json.loads(fresh["event"])["text"], "original")

    def test_unchecked_transfer_waits_for_the_source_check_even_with_no_retry_record(self):
        old, path, _ = self.missing_comment()
        with self.store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", ("enrich:" + old["id"],))
        self.pages[path] = Response(301, {}, {"location": BASE + "/repositories/999/issues/5"})
        self.metadata = [Response(200, self.repo, {}), Response(200, {**self.repo, "id": 999}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.one("SELECT code FROM gaps")["code"], "repository_identity_mismatch")
        self.assert_unverified(old)
        self.assertFalse(any("999" in p for p, *_ in self.calls))

    def test_unchecked_missing_or_changed_parent_counts_only_confirmed_repository_reads(self):
        old, path, _ = self.missing_comment()
        self.pages[path] = Response(404, {}, {})
        for before, after in ((self.repo, {**self.repo, "private": True}), (self.repo, {**self.repo, "id": 999})):
            self.metadata = [Response(200, before, {}), Response(200, after, {})]
            self.assertFalse(self.retry())
        self.metadata = [Response(404, {}, {})]
        self.assertFalse(self.retry())
        self.assertFalse(self.retry())
        self.pages[path] = Response(200, {**issue(), "url": BASE + path, "pull_request": {}}, {})
        self.assert_unverified(old, ENRICH_RECORD_ATTEMPTS - 1)

    def test_prior_closed_audience_survives_a_public_retry(self):
        self.config["private_repository_ids"] = [321]
        self.metadata = [Response(200, {**self.repo, "visibility": "internal"}, {})] * 2
        old, path, _ = self.missing_comment()
        raw = json.loads(old["event"])["message"]["raw"]
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {})
        self.pages[path + "/comments?per_page=100"] = Response(200, [dict(raw)], {})
        self.config["private_repository_ids"] = []
        self.assertFalse(self.retry())
        self.assertEqual(self.calls[-1][0], ROOT)
        self.config["private_repository_ids"] = [321]
        self.assertTrue(self.retry())
        value = self.store.event(old["id"])
        self.assertEqual(value["conversation"]["visibility"], "internal")
        self.assertEqual(value["message"]["reply_route"]["repo"]["visibility"], "internal")

    def test_new_verified_page_cannot_quote_an_unchecked_title(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        raw = {**issue(), "node_id": "N1", "title": "hidden title", "updated_at": "2026-04-02T00:00:00Z"}
        self.queue(PAGE)
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [raw], {})
        self.pages["/graphql"] = Response(503, {}, {})
        self.assertTrue(self.collector.tick())
        old = self.old_job()
        path = ROOT + "/issues/1"
        new = {**raw, "title": "new title", "url": BASE + path}
        self.pages[path] = Response(200, new, {})
        self.pages[path + "/comments?per_page=100"] = Response(200, [], {})
        self.assertFalse(self.retry())
        self.pages["/graphql"] = Response(404, {}, {})
        feed = ROOT + "/issues?new=1"
        self.queue({**PAGE, "path": feed})
        self.pages[feed] = Response(200, [dict(new)], {})
        self.assertTrue(self.collector.tick())
        fresh, = self.store.rows("SELECT event FROM inbox WHERE state='ready'")
        self.assertNotIn("hidden title", fresh["event"])
        self.assertIn("new title", fresh["event"])
        self.assertIn("new_issue", json.loads(fresh["event"])["facts"])
        self.assertIsNone(json.loads(fresh["event"])["message"]["previous_source_event_id"])
        self.assert_unverified(old, ENRICH_RECORD_ATTEMPTS - 1)

    def test_old_metadata_and_conflicting_history_cannot_be_proven_by_an_equal_id(self):
        old, path, _ = self.missing_comment()
        value = json.loads(old["event"])
        self.pages[path] = Response(200, {**issue(), "url": BASE + path}, {})
        raw = dict(value["message"]["raw"])
        self.pages[path + "/comments?per_page=100"] = Response(200, [{**raw, "html_url": "https://fixture.invalid/new"}], {})
        self.assertFalse(self.retry())  # identical fingerprint, different metadata
        value["message"]["coverage_gaps"].append({"scope": "history", "code": "repository_identity_mismatch"})
        old["event"] = json.dumps(value)
        with self.store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", ("enrich:" + old["id"],))
            db.execute("UPDATE inbox SET event=? WHERE id=?", (old["event"], old["id"]))
        self.pages[path + "/comments?per_page=100"] = Response(200, [raw], {})
        self.assert_unverified(old, ENRICH_RECORD_ATTEMPTS - 1)

    def test_only_a_checked_capture_settles_after_an_issue_transfer(self):
        path = self.unavailable_comments()
        row = {"id": 22, "body": "retained", "issue_url": BASE + path, "user": {"id": 88}}
        self.pages[ROOT + "/issues/comments"] = Response(200, [row], {})
        self.queue({"kind": "comments", "repo": REPO, "path": OLD + "/issues/comments"})
        self.assertTrue(self.collector.tick())
        waiting = self.store.one("SELECT * FROM inbox WHERE state='enriching'")
        key = "enrich:" + waiting["id"]
        self.pages[path] = Response(301, {}, {"location": BASE + "/repositories/999/issues/5"})
        self.assertFalse(self.retry())
        saved = self.store.meta(key)
        self.assertEqual((saved["attempts"], saved["needs"]), (2, [{"need": "history", "code": "issue_transferred"}]))
        saved["attempts"] = ENRICH_ATTEMPTS - 1
        self.store.set_meta(key, saved)
        # Even at the limit, losing the source repository during the read holds the event and retry count.
        self.metadata = [Response(200, self.repo, {}), Response(200, {**self.repo, "id": 999}, {})]
        self.assertFalse(self.retry())
        self.assertEqual(self.store.meta(key), saved)
        self.assertEqual(self.store.one("SELECT * FROM inbox"), waiting)
        self.assertTrue(self.retry())
        self.assertFalse(any("999" in path for path, *_ in self.calls))
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "ready")
        value = self.store.event(waiting["id"])
        self.assertEqual(value["message"]["raw"], row)
        self.assertIn({"scope": "history", "code": "issue_transferred"}, value["message"]["coverage_gaps"])
        self.assertFalse(self.store.rows("SELECT key FROM meta WHERE key LIKE 'enrich:%'"))

    def test_only_a_checked_comment_can_settle_without_a_transferred_edit_record(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        self.pages[ROOT + "/issues/1"] = Response(200, {**issue(), "url": BASE + ROOT + "/issues/1"}, {})
        row = {"id": 22, "node_id": "IC22", "user": {"id": 88}, "issue_url": BASE + ROOT + "/issues/1",
               "created_at": "2026-04-02T00:00:00Z", "updated_at": "2026-04-03T00:00:00Z"}
        moved = {"id": "IC22", "__typename": "IssueComment",
                 "issue": {"number": 8, "repository": {"databaseId": 999, "visibility": "PRIVATE"}},
                 "userContentEdits": {"nodes": [{"editor": {"databaseId": 44, "login": "other-project"}}]}}
        self.pages["/graphql"] = Response(200, {"data": {"node": moved}}, {})
        route = {"repo": self.repo, "number": 1, "thread_kind": "issue", "kind": "comment"}
        with self.assertRaisesRegex(TransportError, "repository_identity_mismatch"):
            self.collector.first_origin(route, "issue_comment", row, {"platform_actor_id": "88"})
        for need in ("origin", "attribution"):
            path = ROOT + "/issues/comments?attempt=" + need
            self.pages[path] = Response(200, [{**row, "body": need}], {})
            self.queue({"kind": "comments", "repo": REPO, "path": path})
            self.assertTrue(self.collector.tick())
            key = "enrich:" + self.store.one("SELECT id FROM inbox WHERE state='enriching'")["id"]
            saved = self.store.meta(key)
            self.assertIn({"need": need, "code": "issue_transferred"}, saved["needs"])
            self.store.set_meta(key, {**saved, "first_at": 0})
            self.assertTrue(self.retry())
            event = self.store.event(key.removeprefix("enrich:"))
            self.assertEqual(event["text"], need)
            self.assertIn("issue_transferred", str(event["message"]["coverage_gaps"]))
            self.assertNotIn("other-project", json.dumps(event))

    def test_cycle_after_rename_rolls_back_only_the_new_page(self):
        self.queue(PAGE)
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [issue()], {"link": '</api/v3/repositories/321/issues?page=3>; rel="next"'})
        self.assertTrue(self.collector.tick())
        prior = self.store.rows("SELECT * FROM snapshots")
        self.pages[NUMERIC + "/issues?page=3"] = Response(200, [issue(2)], {"link": f'<{BASE}{ROOT}/issues{QUERY}>; rel="next"'})
        self.held("pagination_cycle")
        self.assertEqual(self.store.rows("SELECT * FROM snapshots"), prior)
        self.assertIsNone(self.store.meta("thread_root:321:2"))
        self.assertIsNone(self.store.meta("thread_kind:321:2"))
        self.assertIsNone(self.store.meta("scan:repo:321"))

    def test_cycle_lookup_does_not_scan_completed_pages(self):
        def steps(kind, count):
            # Count SQLite work, independent of machine speed and filesystem delays.
            with self.store.transaction() as db:
                db.execute("DELETE FROM jobs")
                db.execute("DELETE FROM inbox")
                db.executemany("INSERT INTO inbox(id,event,state,created) VALUES(?,'{}','enriching','')",
                               ((str(i),) for i in range(count)))
                for i in range(count + 1):
                    page = {"cursor": str(i)} if kind == "discussions" else {"path": OLD + "/issues?page=" + str(i)}
                    self.store.job(db, "repo:321:" + kind, {"repo": REPO, "kind": kind, **page})
                db.execute("UPDATE jobs SET state='done' WHERE id < (SELECT MAX(id) FROM jobs)")
            graph = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
            self.pages["/graphql"] = Response(200, {"data": {"repository": {**DISC["repository"], "discussions": graph}}}, {})
            self.pages[ROOT + "/issues?page=" + str(count)] = Response(200, [], {"link": f'<{ROOT}/issues?page=next>; rel="next"'})
            ticks = []
            self.store.db.set_progress_handler(lambda: ticks.append(1), 10)
            try:
                self.assertTrue(self.collector.tick())
            finally:
                self.store.db.set_progress_handler(None, 0)
            return len(ticks)

        for kind in ("issues", "discussions"):
            short = steps(kind, 8)
            self.assertLess(steps(kind, 512), 3 * short)

    def test_renamed_parent_cannot_start_another_backed_off_review_family(self):
        self.queue(PAGE)
        self.store.set_meta("bootstrap:repo:321", "2026-03-01T00:00:00Z")
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [{**issue(), "pull_request": {}}], {})
        self.queue({"repo": {**REPO, "visibility": "private"}, "number": 1, "kind": "reviews",
                    "created_at": "2020-01-01T00:00:00Z", "path": OLD + "/pulls/1/reviews?page=2"},
                   "repo:321:issues:children")
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=9999999999 WHERE stream LIKE '%:children'")
        reviews = "SELECT * FROM jobs WHERE json_extract(spec,'$.kind')='reviews'"
        prior = self.store.rows(reviews)
        self.assertTrue(self.collector.tick())
        self.assertEqual(self.store.rows(reviews), prior)

    def test_header_and_nested_history_validate_graph_repository(self):
        self.queue({"repo": REPO, "kind": "discussions", "cursor": "kept"})
        page = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        root = {"databaseId": 999, "visibility": "PUBLIC", "discussions": page}
        self.pages["/graphql"] = Response(200, {"data": {"repository": root}}, {})
        self.held("repository_identity_mismatch")
        self.assertEqual(self.calls[-1][2]["variables"], {"owner": "new", "name": "project", "after": "kept"})
        root["databaseId"] = 321
        self.assertTrue(self.retry())
        route = {"repo": self.config["repositories"][0], "kind": "discussion", "number": 7, "discussion_id": "D1"}
        with patch.object(self.provider, "graphql", side_effect=[
                discussion(DISC).data["data"], discussion({**DISC, "repository": {
                    "databaseId": 999, "visibility": "PUBLIC"}, "comments": page}).data["data"]]) as graph:
            with self.assertRaisesRegex(TransportError, "repository_identity_mismatch"):
                self.collector.history(route)
        self.assertEqual(graph.call_count, 2)
        self.assertIn("discussion(number:", graph.call_args_list[0].args[0])
        self.assertIn("comments(first:", graph.call_args_list[-1].args[0])

    def test_valid_numeric_redirect_preserves_query_and_wrong_numeric_link_holds(self):
        self.queue(PAGE)
        self.pages[ROOT + "/issues" + QUERY] = Response(301, {}, {"location": "/api/v3/repositories/321/issues"})
        path = "/repositories/321/issues" + QUERY
        self.pages[path] = Response(200, [], {"link": f'<{BASE}/repositories/999/issues?page=3>; rel="next"'})
        self.held("repository_identity_mismatch")
        self.assertEqual([p for p, *_ in self.calls], [ROOT, ROOT + "/issues" + QUERY, path])
        self.assertIsNone(self.store.meta("scan:repo:321"))

    def waiting_for_author(self, history_error=None):
        spec = {"kind": "discussion_comments", "number": 7, "node_id": "D1", "discussion_id": "D1", "repo": REPO}
        self.queue(spec, "repo:321:discussions:children")
        row = {"id": "C1", "body": "comment", "author": {"login": "visitor", "__typename": "User"},
               "createdAt": "2026-04-02T00:00:00Z", "lastEditedAt": None}
        page = {"nodes": [row], "pageInfo": {"hasNextPage": False}}
        self.pages["/users/visitor"] = Response(503, {}, {})
        self.pages["/graphql"] = discussion({**DISC, "comments": page})
        with patch.object(self.provider, "thread_snapshot", return_value=(self.repo, DISC, [DISC]), side_effect=history_error):
            self.assertTrue(self.collector.tick())
        self.calls.clear()
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=0 WHERE stream='repo:321:enrich'")
            db.execute("UPDATE jobs SET due=9999999999 WHERE stream LIKE '%:children' AND state='pending'")
        return json.loads(self.store.one("SELECT event FROM inbox WHERE state='enriching'")["event"])

    def retry_author(self):
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET due=0 WHERE stream='repo:321:enrich'")
        return self.collector.tick()

    def restored_discussion(self, comment):
        page = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        parent = {"id": "C1", "discussion": DISC, "replies": page}
        self.pages["/graphql"] = [discussion(DISC), discussion({**DISC, "comments": {**page, "nodes": [dict(comment)]}}),
                                  Response(200, {"data": {"node": parent}}, {})]

    def test_discussion_author_retry_checks_parent_before_reading_user(self):
        event = self.waiting_for_author()
        key = "enrich:" + event["source_event_id"]
        self.store.set_meta(key, {**self.store.meta(key), "first_at": 0})
        self.pages["/graphql"] = discussion({**DISC, "number": 8})
        self.held("discussion_moved_or_identity_mismatch")
        self.assertEqual([p for p, *_ in self.calls], [ROOT, "/graphql"])
        self.pages["/graphql"] = Response(503, {}, {})
        self.assertFalse(self.retry_author())
        self.pages["/graphql"] = discussion(None)
        self.assertFalse(self.retry_author())
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "enriching")
        self.assertEqual(self.store.event(event["source_event_id"]), event)
        self.restored_discussion(event["message"]["raw"])
        self.pages["/users/visitor"] = Response(200, {"login": "visitor", "id": 33, "type": "User"}, {})
        self.assertTrue(self.retry_author())
        self.assertEqual(self.store.event(event["source_event_id"])["actor"]["platform_actor_id"], "33")

    def test_missing_then_unavailable_parent_releases_only_the_verified_capture(self):
        event = self.waiting_for_author()
        self.pages["/graphql"] = discussion(None)
        self.assertFalse(self.retry_author())
        self.assertEqual(self.store.meta("enrich:" + event["source_event_id"])["attempts"], 2)
        self.pages["/graphql"] = Response(503, {}, {})
        for attempt in range(3, ENRICH_ATTEMPTS + 1):
            self.assertEqual(self.retry_author(), attempt == ENRICH_ATTEMPTS)
        self.assertNotIn("/users/visitor", [p for p, *_ in self.calls])
        event["message"]["coverage_gaps"].append({"scope": "actor", "code": "graphql_http_503"})
        self.assertEqual(self.store.event(event["source_event_id"]), event)
        self.assertEqual(self.store.one("SELECT state FROM inbox")["state"], "ready")
        self.assertIsNone(self.store.meta("enrich:" + event["source_event_id"]))

    def test_absent_parent_at_deadline_does_not_resolve_author_from_an_unverified_history(self):
        event = self.waiting_for_author(TransportError("read_unavailable"))
        key = "enrich:" + event["source_event_id"]
        self.store.set_meta(key, {**self.store.meta(key), "first_at": 0})
        self.pages["/graphql"] = discussion(None, errors=[{"type": "FORBIDDEN", "message": "restricted"}])
        self.assertFalse(self.retry_author())
        self.assertEqual(self.store.one("SELECT code FROM gaps WHERE resolved IS NULL")["code"], "graphql_access_denied")
        self.assertEqual(self.store.event(event["source_event_id"]), event)
        self.calls.clear()
        self.pages["/graphql"] = discussion(None)
        self.assertTrue(self.retry_author())
        self.assertEqual([p for p, *_ in self.calls], [ROOT, "/graphql"])
        value = self.store.event(event["source_event_id"])
        self.assertEqual(value["actor"], event["actor"])
        self.assertIn({"scope": "actor", "code": "no_longer_visible"}, value["message"]["coverage_gaps"])
        self.assertIn({"scope": "history", "code": "no_longer_visible"}, value["message"]["coverage_gaps"])
        self.assertEqual(value["conversation"]["thread_history"]["error"], "no_longer_visible")

    def test_missing_retry_metadata_requires_parent_proof_and_keeps_the_original(self):
        event = self.waiting_for_author()
        event["message"]["notification"] = [{"title": "old metadata"}]
        with self.store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", ("enrich:" + event["source_event_id"],))
            db.execute("UPDATE inbox SET event=?", (json.dumps(event),))
        self.pages["/graphql"] = discussion({**DISC, "number": 8})
        self.held("discussion_moved_or_identity_mismatch")
        self.assertEqual(self.store.event(event["source_event_id"]), event)
        self.pages["/graphql"] = Response(503, {}, {})
        self.assertFalse(self.retry_author())
        self.pages["/graphql"] = discussion({**DISC, "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}}})
        self.assertFalse(self.retry_author())  # parent restored, original comment still unverified
        self.assertNotIn("/users/visitor", [p for p, *_ in self.calls])
        self.restored_discussion({"id": "C1"})  # a node alone cannot prove the words
        self.assertFalse(self.retry_author())
        self.restored_discussion(event["message"]["raw"])
        self.assertTrue(self.retry_author())
        rebuilt = self.store.event(event["source_event_id"])
        self.assertNotIn("old metadata", json.dumps(rebuilt))
        self.assertEqual(rebuilt["message"]["raw"], event["message"]["raw"])
        self.assertEqual(rebuilt["message"]["observed_at"], event["message"]["observed_at"])
        self.assertIn({"scope": "enrichment", "code": "enrichment_metadata_missing"}, rebuilt["message"]["coverage_gaps"])
        self.assertEqual(self.store.meta("unchecked_capture:" + event["source_event_id"])["event"], event)

    def test_lost_retry_record_and_missing_parent_preserve_the_checked_capture_with_gaps(self):
        event = self.waiting_for_author()
        with self.store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key=?", ("enrich:" + event["source_event_id"],))
        self.pages["/graphql"] = discussion(None)
        self.assertTrue(self.retry_author())
        self.assertEqual([p for p, *_ in self.calls], [ROOT, "/graphql"])
        event["message"]["coverage_gaps"] += [{"scope": "enrichment", "code": "no_longer_visible"},
                                              {"scope": "enrichment", "code": "enrichment_metadata_missing"}]
        self.assertEqual(self.store.event(event["source_event_id"]), event)

    def test_thread_changes_hold_the_entire_page_on_a_move(self):
        self.store.set_meta("host_capabilities", {"presence_change_context": 1})
        self.queue(PAGE)
        self.pages[ROOT + "/issues" + QUERY] = Response(200, [issue()], {"link": f'<{ROOT}/issues?page=3>; rel="next"'})
        self.assertTrue(self.collector.tick())
        prior = self.store.rows("SELECT * FROM inbox")
        self.pages[ROOT + "/issues?page=3"] = Response(200, [{**issue(), "state": "closed",
                                                              "updated_at": "2026-04-02T00:00:00Z"}], {})
        thread = {"__typename": "Issue", "number": 1}
        root = {"databaseId": 999, "visibility": "PUBLIC", "issueOrPullRequest": thread}
        self.pages["/graphql"] = Response(200, {"data": {"repository": root}}, {})
        self.held("repository_identity_mismatch")
        root.update(databaseId=321, visibility="PRIVATE")
        self.assertFalse(self.retry())
        root["visibility"] = "PUBLIC"
        thread["__typename"] = "PullRequest"
        self.assertFalse(self.retry())
        self.assertEqual(self.store.rows("SELECT * FROM inbox"), prior)
        self.assertEqual(self.store.one("SELECT revision FROM snapshots")["revision"], 1)
        self.assertIsNone(self.store.meta("scan:repo:321:issues"))
        thread["__typename"] = "Issue"
        self.assertTrue(self.retry())
        self.assertEqual(self.store.one("SELECT revision FROM snapshots")["revision"], 2)

    def test_comment_and_review_edits_require_the_requested_node_in_the_same_thread(self):
        for kind, thread in (("IssueComment", "issue"), ("IssueComment", "pr"),
                             ("PullRequestReview", "pr"), ("PullRequestReviewComment", "pr")):
            with self.subTest(kind=kind, thread=thread):
                route = {"repo": self.config["repositories"][0], "number": 1, "thread_kind": thread, "kind": "comment"}
                parent = {"number": 1, "repository": dict(DISC["repository"])}
                item = {"id": "N1", "__typename": kind, ("issue" if kind == "IssueComment" else "pullRequest"): parent}
                self.pages["/graphql"] = Response(200, {"data": {"node": item}}, {})
                self.assertEqual(self.provider.change_record(route, node="N1")["typename"], kind)
                with self.assertRaisesRegex(TransportError, "issue_moved_or_identity_mismatch"):
                    self.provider.change_record(route, node="N2")
                parent["number"] = 2
                with self.assertRaisesRegex(TransportError, "issue_moved_or_identity_mismatch"):
                    self.provider.change_record(route, node="N1")
                parent["number"] = 1
                parent["repository"]["databaseId"] = 999
                with self.assertRaisesRegex(TransportError, "repository_identity_mismatch"):
                    self.collector.first_origin(route, "review", {"node_id": "N1"}, {"platform_actor_id": "11"})
                parent["repository"].update(databaseId=321, visibility="INTERNAL")
                with self.assertRaisesRegex(TransportError, "private_repository_not_selected"):
                    self.provider.change_record(route, node="N1")
