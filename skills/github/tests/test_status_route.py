"""Connect rows and access to retained data through the registered tools."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gh_presence.config import connection_account, validate, write_config
from gh_presence.outbox import Sender
from gh_presence.store import Store, dump, now
from test_transport import CONFIG, REPO, FakeHost, FakeProvider, event

REPOSITORIES = [{"id": 303, "full_name": "example/project"}]


class RecordingAPI:
    def __init__(self, state_dir):
        self.state_dir, self.routes, self.methods = state_dir, {}, {}
        self.settings, self.tabs, self.companions, self.tools = {}, [], [], {}

    def get_runtime_info(self):
        return {"state_dir": str(self.state_dir)}

    def register_route(self, path, handler, methods):
        self.routes[path] = handler
        self.methods[path] = methods

    def register_settings_section(self, section_id, **kwargs):
        self.settings[section_id] = kwargs

    def register_ui_tab(self, *args, **kwargs):
        self.tabs.append((args, kwargs))

    def register_companion_process(self, name):
        self.companions.append(name)

    def register_tool(self, name, **kwargs):
        self.tools[name] = kwargs


class StatusRouteTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="github-status-")
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name)
        spec = importlib.util.spec_from_file_location("github_status_plugin", ROOT / "plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        self.api = RecordingAPI(self.state)
        plugin.register(self.api)

    def status(self, **config):
        write_config(self.state, config)
        response = asyncio.run(self.api.routes["status"](SimpleNamespace(query_params={})))
        return json.loads(response.body)

    def call(self, tool, **args):
        return json.loads(self.api.tools["github_place_" + tool]["handler"](**args))

    def source(self, visibility="public"):
        store = Store(self.state)
        self.addCleanup(store.close)
        value = event(repo={**REPO, "visibility": visibility})  # some routes have only the name and ID
        with store.transaction() as db:
            db.execute("INSERT INTO inbox(id,event,created) VALUES(?,?,?)", ("event-1", dump(value), now()))
        self.address = {key: value[key] for key in ("account_id", "conversation_id")}
        self.request = {**self.address, "source_event_id": "event-1", "thread_id": "issue.1",
                        "request_id": "reply", "body": "private explanation"}
        return store

    def test_reconsideration_cannot_create_a_new_request(self):
        store = self.source()
        write_config(self.state, CONFIG)
        for tool, args in (("message", self.request), ("close", {**self.request, "state_reason": "completed"})):
            self.assertEqual(self.call(tool, **args, reconsider_fingerprint="stale"),
                             {"ok": False, "code": "reconsideration_observation_mismatch"})
            self.assertFalse(store.rows("SELECT id FROM outbox"))
            self.assertFalse(store.rows("SELECT delivery_id FROM parts"))
        self.assertEqual(self.call("message", **self.request)["state"], "queued")
        self.assertEqual(self.call("message", **self.request)["state"], "queued")
        self.assertEqual(len(store.rows("SELECT delivery_id FROM parts")), 1)

    def test_exact_lookup_and_close_replay_after_access_revocation_keep_only_confirmation(self):
        store = self.source("internal")
        config = write_config(self.state, {**CONFIG, "private_repository_ids": [321]})
        provider = FakeProvider()
        provider.repository = lambda _: {**REPO, "private": False, "visibility": "internal",
                                          "permissions": {"push": True}}
        sender = Sender(store, provider, FakeHost(), config)
        request = {**self.request, "state_reason": "completed"}
        self.call("close", **request)
        for _ in range(2):
            store.set_meta("last_mutation_at", 0)
            self.assertTrue(sender.tick())
        lookup = {**self.address, "delivery_id": "tool:reply"}
        source = {**self.address, "source_event_id": "event-1"}
        full = self.call("status", **lookup)
        self.assertIn("private explanation", full["detail"]["candidate_response"]["body"])
        self.assertEqual(self.call("status", **source), {"event": store.event("event-1")})
        for settings, code in ((CONFIG, "private_repository_not_selected"),
                               ({**CONFIG, "enabled": False, "repositories": []}, "repository_removed_from_selection")):
            write_config(self.state, settings)
            self.assertEqual(self.call("status", **source), {"id": "event-1", "state": "ready", "code": code})
            reduced = self.call("status", **lookup)
            self.assertEqual(reduced, {"id": "tool:reply", "state": "delivered", "code": code,
                                       "parts": [{"part": 0, "state": "delivered", "receipt": {"provider_id": 701}}],
                                       "detail": {"closure_receipt": {"provider_id": 101}}})
            self.assertEqual(self.call("close", **request), reduced)
            for tool, changed in (("message", self.request), ("close", {**request, "body": "changed"}),
                                  ("close", {**request, "state_reason": "not_planned"})):
                self.assertEqual(self.call(tool, **changed), {"ok": False, "code": "request_identity_conflict"})
            self.assertEqual(self.call("status", **{**lookup, "conversation_id": "repo.999"})["code"],
                             "source_address_mismatch")
        write_config(self.state, config)
        self.assertEqual(self.call("status", **lookup), full)
        self.assertEqual((len(provider.posts), provider.closures), (1, ["completed"]))

    def test_public_source_cannot_reveal_or_approve_restricted_history_on_replay(self):
        store = self.source()
        config = write_config(self.state, {**CONFIG, "private_repository_ids": [321]})
        provider = FakeProvider()
        provider.repository = lambda _: {**REPO, "private": True}
        provider.rows.append({"id": 2, "body": "private change"})
        self.call("message", **self.request)
        self.assertFalse(Sender(store, provider, FakeHost(), config).tick())
        lookup = {**self.address, "delivery_id": "tool:reply"}
        full = self.call("status", **lookup)
        fingerprint = full["detail"]["current_fingerprint"]
        self.assertEqual(full["detail"]["history"][-1]["body"], "private change")
        write_config(self.state, CONFIG)
        self.assertIn("event", self.call("status", **self.address, source_event_id="event-1"))
        reduced = self.call("status", **lookup)
        self.assertEqual(reduced, {"id": "tool:reply", "state": "needs_reconsideration",
                                   "code": "private_repository_not_selected",
                                   "parts": [{"part": 0, "state": "queued", "receipt": None}]})
        self.assertEqual(self.call("message", **self.request), reduced)
        self.assertEqual(self.call("message", **self.request, reconsider_fingerprint=fingerprint), reduced)
        write_config(self.state, config)
        self.assertEqual(self.call("status", **lookup), full)

    def test_incomplete_sources_stay_local_even_with_private_access(self):
        store = self.source()
        write_config(self.state, {**CONFIG, "private_repository_ids": [321]})
        for state, code in (("enriching", None), ("unverified", None),
                            ("ready", "repository_identity_mismatch"), ("ready", "private_repository_not_selected")):
            with store.transaction() as db:
                gaps = [{"scope": "history", "code": code}] if code else []
                db.execute("UPDATE inbox SET state=?,event=json_set(event,'$.message.coverage_gaps',json(?))",
                           (state, dump(gaps)))
            self.assertEqual(self.call("status", **self.address, source_event_id="event-1"),
                             {"id": "event-1", "state": state, "code": "retained_object_unverified"})
            self.assertEqual(self.call("message", **self.request)["code"], "retained_object_unverified")
            self.assertFalse(store.rows("SELECT id FROM outbox"))
            self.assertEqual(store.event("event-1")["message"]["raw"]["id"], 555)

    def test_only_public_discovery_can_be_read_outside_selection_and_never_used_to_reply(self):
        store = self.source()
        write_config(self.state, {**CONFIG, "enabled": False, "repositories": []})
        lookup = {**self.address, "source_event_id": "event-1"}
        self.assertEqual(self.call("status", **lookup)["code"], "repository_removed_from_selection")
        server = CONFIG["api_base_url"]
        notification = {"repository": {**REPO, "private": False},
                        "subject": {"type": "Issue", "url": server + "/repos/example/project/issues/1"}}
        with store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(event,'$.message.discovery_only',json('true'),"
                       "'$.message.reply_route.server',?,'$.message.notification',json(?))", (server, dump(notification)))
        self.assertEqual(self.call("status", **lookup), {"event": store.event("event-1")})
        self.assertEqual(self.call("message", **self.request)["code"], "notification_discovery_has_no_write_authority")
        original = store.event("event-1")
        for field, value, code in (("reply_route.number", 5, "notification_subject_origin_mismatch"),
                                   ("reply_route.thread_kind", "pr", "notification_subject_origin_mismatch"),
                                   ("notification.repository.id", 999, "repository_identity_mismatch"),
                                   ("notification.repository.full_name", "example/other", "repository_identity_mismatch")):
            with self.subTest(field=field):
                with store.transaction() as db:
                    db.execute("UPDATE inbox SET event=json_set(?,?,?)", (dump(original), "$.message." + field, value))
                self.assertEqual(self.call("status", **lookup), {"id": "event-1", "state": "ready", "code": code})
        with store.transaction() as db:
            db.execute("UPDATE inbox SET event=json_set(?,'$.message.notification.repository.visibility','internal')",
                       (dump(original),))
        self.assertEqual(self.call("status", **lookup), {"id": "event-1", "state": "ready",
                                                        "code": "notification_public_visibility_unproven"})

    def test_failed_page_in_summary_cannot_reveal_a_former_private_path(self):
        store = self.source()
        job = {"kind": "issues", "repo": {**REPO, "full_name": "example/old-hidden-name", "visibility": "private"},
               "path": "/repos/example/old-hidden-name/issues"}
        store.gap("page:1", "private_repository_not_selected", {"job": job})
        write_config(self.state, CONFIG)
        gap, = self.call("status")["gaps"]
        self.assertEqual(json.loads(gap["detail"]), {})
        self.assertEqual(gap["code"], "private_repository_not_selected")
        write_config(self.state, {**CONFIG, "private_repository_ids": [321]})
        self.assertEqual(json.loads(self.call("status")["gaps"][0]["detail"]), {"job": job})
        store.gap("page:1", "retained_object_unverified",
                  {"job": {"kind": "enrich", "repo": job["repo"], "event_id": "event-1"}})
        self.assertEqual(json.loads(self.call("status")["gaps"][0]["detail"]), {"event_id": "event-1"})

    def test_diagnostics_and_companion_survive_without_a_widget(self):
        self.assertEqual(self.api.tabs, [])
        self.assertEqual(self.api.companions, ["github_poller"])
        self.assertEqual(set(self.api.tools), {"github_place_message", "github_place_close", "github_place_status"})
        components = self.api.settings["github"]["schema"]["components"]
        self.assertTrue(any(c.get("route") == "settings" for c in components))
        self.assertTrue(any(c.get("route") == "probe" for c in components))
        self.assertFalse(any(c["type"] == "poll" for c in components))
        self.assertEqual(self.api.methods["status"], ("GET",))
        response = asyncio.run(self.api.routes["status"](SimpleNamespace(query_params={})))
        self.assertEqual(response.status_code, 200)
        self.assertIn("host_contract_ready", json.loads(response.body))
        tool_status = json.loads(self.api.tools["github_place_status"]["handler"]())
        self.assertIn("host_contract_ready", tool_status)

    def test_rows_wait_for_the_writer_and_never_carry_a_null_account(self):
        unknown = self.status(repositories=REPOSITORIES, notifications_user_id=202)
        self.assertIsNone(unknown["account_id"])
        self.assertEqual(unknown["connect"], [])

    def test_known_writer_offers_each_repository_and_account_wide_notifications(self):
        known = self.status(repositories=REPOSITORIES, notifications_user_id=202, expected_writer_id=101)
        account = connection_account(validate({"expected_writer_id": 101}))
        self.assertTrue(isinstance(account, str) and account)
        self.assertEqual(known["connect"], [
            {"account_id": account, "conversation_id": "repo.303", "label": "example/project"},
            {"account_id": account, "conversation_id": "", "label": "Account-wide notifications"}])
        without_notifications = self.status(repositories=REPOSITORIES, expected_writer_id=101)
        self.assertEqual([row["conversation_id"] for row in without_notifications["connect"]], ["repo.303"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
