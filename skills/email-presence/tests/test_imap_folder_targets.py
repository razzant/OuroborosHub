"""Check each registered IMAP operation through the Host guard before dispatch and retry."""
import base64
import imaplib
import re
from contextlib import contextmanager

import pytest

from lib.client import MailClient, _IMAP4
from lib.service import MailService
from test_declared_target_preparation import published_targets
from test_write_targets import host_guard, tools_for


class RecordingBox:
    capabilities = (b"IMAP4rev1", b"MOVE")

    def __init__(self, delimiter=b'"/"'):
        self.delimiter = delimiter
        self.sessions = []
        self.list_calls = []
        self.writes = []

    @contextmanager
    def open(self, folder=None, *, readonly=True):
        self.sessions.append((folder, readonly))
        self.untagged_responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"5"]} if folder else {}
        yield self

    def list(self, *args):
        self.list_calls.append(args)
        if not args:
            return "OK", [b'() "/" Legal']
        if args[1] == '""':
            return "OK", [b'(\\Noselect) ' + self.delimiter + b' ""']
        return "OK", [b'() ' + self.delimiter + b' ' + args[1].encode("ascii")]

    # Use the stdlib's consuming reads against the simulated SELECT or EXAMINE replies.
    debug = 0
    response = imaplib.IMAP4.response
    _untagged_response = imaplib.IMAP4._untagged_response

    def uid(self, *args):
        if args[0] == "FETCH":  # identity peek before a prepared write; never a write itself
            return "OK", [(args[1].encode() + b" (BODY[HEADER.FIELDS (MESSAGE-ID)] {35}",
                           b"Message-ID: <imap-fixture@example.invalid>\r\n\r\n"), b")"]
        self.writes.append(args)
        return "OK", [b"done"]

    def create(self, name):
        self.writes.append(("CREATE", name))
        return "OK", [b"done"]


_MESSAGE_WRITES = [
    ("move", {"destination": "Archive"}, ("MOVE", "4", '"Archive"')),
    ("copy", {"destination": "Archive"}, ("COPY", "4", '"Archive"')),
    ("flags", {"flags": [r"\Seen"]}, ("STORE", "4", "+FLAGS.SILENT", r"(\Seen)")),
]


@pytest.mark.parametrize("prepared", [False, True], ids=["direct", "prepared"])
@pytest.mark.parametrize(("action", "options", "command"), _MESSAGE_WRITES)
def test_mailbox_write_consumes_selected_metadata_once(action, options, command, prepared):
    box = RecordingBox()
    client = MailClient({})
    client.imap = box.open
    targets = []

    assert client.mailbox(action=action, uid=4, uidvalidity=7, **options,
                          prepare_targets=targets.append if prepared else None) == {
        "ok": True, "uid": 4, "uidvalidity": 7,
    }
    assert box.sessions == [("INBOX", action == "copy")]
    assert box.untagged_responses == {}
    assert len(targets) == int(prepared)
    assert box.writes == [command]


class _ReadBox(RecordingBox):
    """SELECT announces two UIDVALIDITY values; FETCH returns a full message."""
    raw = b"Subject: Fixture\r\nMessage-ID: <imap-fixture@example.invalid>\r\n\r\nBody"

    @contextmanager
    def open(self, folder=None, *, readonly=True):
        with super().open(folder, readonly=readonly):
            if folder:
                self.untagged_responses["UIDVALIDITY"] = [b"7", b"8"]
            yield self

    def uid(self, *args):
        if args[0] == "FETCH":
            return "OK", [(args[1].encode() + b' (INTERNALDATE "02-Jan-2025 03:04:05 +0000" BODY.PEEK[] {%d}'
                           % len(self.raw), self.raw), b")"]
        if args[0] == "SEARCH":
            return "OK", [b"4"]
        return super().uid(*args)


def test_selection_metadata_takes_the_latest_reported_uidvalidity():
    box, client = _ReadBox(), MailClient({})
    client.imap = box.open
    with pytest.raises(ValueError, match="UIDVALIDITY 8"):
        client.read(uid=4, uidvalidity=7)
    assert client.read(uid=4, uidvalidity=8)["uidvalidity"] == 8
    assert not box.writes


@pytest.mark.parametrize("call", ["read", "search"])
@pytest.mark.parametrize(("announced", "allowed"), [(b"8", True), (b"9", False)], ids=["unchanged", "changed"])
def test_reads_refuse_a_folder_reannounced_during_fetch(call, announced, allowed):
    class Box(_ReadBox):
        def uid(self, *args):
            if args[0] == "FETCH":  # what the parser records after SELECT metadata was consumed
                self.untagged_responses["UIDVALIDITY"] = [announced]
            return super().uid(*args)

    def run(client):
        return client.read(uid=4, uidvalidity=8) if call == "read" else client.search(limit=1)

    box, client = Box(), MailClient({})
    client.imap = box.open
    if allowed:
        assert run(client)["uidvalidity"] == 8
    else:
        with pytest.raises(ValueError, match="UIDVALIDITY"):
            run(client)
    assert not [write for write in box.writes if write[0] != "SEARCH"]


def test_message_link_never_rounds_a_fraction_into_an_identity():
    account = {"id": "imap:fixture", "provider": "imap"}

    def link(uid):
        body = '{"account_id": "imap:fixture", "ref": {"uid": %s, "uidvalidity": 7, "folder": "INBOX"}}' % uid
        return "mail:" + base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")

    assert MailService.unwrap_ref(account, link("4")) == {"uid": 4, "uidvalidity": 7, "folder": "INBOX"}
    assert MailService.unwrap_ref(account, link("4.0")) == {"uid": 4, "uidvalidity": 7, "folder": "INBOX"}
    for uid in ("4.0000000000000001", "4.5"):
        with pytest.raises(ValueError):
            MailService.unwrap_ref(account, link(uid))


class FetchValidityBox(RecordingBox, _IMAP4):
    """Inject status lines during FETCH, letting the stdlib parse and consume them."""

    def __init__(self, updates, *, code=b"UIDVALIDITY", report_on=1, tagged=False):
        super().__init__()
        self._mode_ascii()
        self.tagre = re.compile(rb"(?P<tag>T1) (?P<type>OK) (?P<data>.*)")
        self.tagged_commands = {b"T1": None}
        self.updates = updates
        self.code = code
        self.report_on = report_on
        self.status_prefix = b"T1 OK " if tagged else b"* OK "
        self.fetches = []

    def uid(self, *args):
        if args[0] == "FETCH":
            self.fetches.append(args)
            if len(self.fetches) == self.report_on:
                for value in self.updates:
                    status = self.status_prefix + b"[" + self.code + b" " + value + b"] Selected mailbox identity"
                    self._get_line = lambda: status
                    self._get_response()
            if self.report_on == 2:
                # Without Message-ID or ancestry, identity_root has to fetch the full source.
                section = b"BODY[HEADER]" if len(self.fetches) == 1 else b"BODY[]"
                raw = b"Subject: Fixture\r\n\r\n" + (b"Body" if section == b"BODY[]" else b"")
                return "OK", [(b"4 (" + section + b" {%d}" % len(raw), raw), b")"]
        return super().uid(*args)


@pytest.mark.parametrize(("updates", "allowed"), [
    ((), True), ((b"7",), True), ((b"8",), False), ((b"8", b"7"), False),
], ids=["absent", "unchanged", "changed", "changed-then-repeated"])
@pytest.mark.parametrize(("action", "options", "command"), [
    *_MESSAGE_WRITES, ("mark_read", {}, _MESSAGE_WRITES[-1][2]),
])
def test_prepared_write_checks_uidvalidity_from_fetch(action, options, command, updates, allowed):
    box = FetchValidityBox(updates)
    client = MailClient({})
    client.imap = box.open
    targets = []
    kwargs = {"uid": 4, "uidvalidity": 7, "prepare_targets": targets.append}

    def write():
        if action == "mark_read":
            return client.mark_read(**kwargs)
        return client.mailbox(action=action, **options, **kwargs)

    if allowed:
        assert write() == {"ok": True, "uid": 4, "uidvalidity": 7}
        assert len(targets) == 1
        assert box.writes == [command]
    else:
        with pytest.raises(ValueError, match="UIDVALIDITY"):
            write()
        assert not targets and not box.writes
    assert box.fetches == [("FETCH", "4", "(BODY.PEEK[HEADER])")]
    assert "UIDVALIDITY" not in box.untagged_responses


@pytest.mark.parametrize('code', [b'UIDVALIDITY', b'uidvalidity', b'UidValidity'])
@pytest.mark.parametrize('tagged', [False, True], ids=['untagged', 'tagged'])
@pytest.mark.parametrize('report_on', [1, 2], ids=['headers', 'full-source'])
@pytest.mark.parametrize('value', [b'7', b'8'], ids=['same', 'stale'])
def test_identity_read_checks_case_insensitive_response_code(code, tagged, report_on, value):
    client = MailClient({})
    box = FetchValidityBox((value,), code=code, report_on=report_on, tagged=tagged)
    with box.open('INBOX'):
        validity, _ = client.metadata(box)
        if value == b'7':
            assert client.identity_root(box, 'INBOX', 4, validity)
        else:
            with pytest.raises(ValueError, match='UIDVALIDITY'):
                client.identity_root(box, 'INBOX', 4, validity)
    assert len(box.fetches) == report_on
    assert 'UIDVALIDITY' not in box.untagged_responses


@pytest.mark.parametrize("prepared", [False, True], ids=["direct", "prepared"])
@pytest.mark.parametrize(("uid", "uidvalidity"), [
    (4, 6), (None, 7), (0, 7), (-1, 7), ("bad", 7), (4.5, 7), (4, 7.5),
    (True, 7), (4, False), ("4.0", 7), (4, " 7"), (float("inf"), 7), (4, float("nan")),
    (2 ** 32, 7), (4, 2 ** 32),
])
def test_mailbox_refuses_invalid_message_identity_before_preparation_or_write(uid, uidvalidity, prepared):
    box = RecordingBox()
    client = MailClient({})
    client.imap = box.open

    def unexpected(*args):
        pytest.fail(f"Unexpected command or preparation: {args!r}")

    box.uid = unexpected
    with pytest.raises(ValueError):
        client.mailbox(action="move", destination="Archive", uid=uid, uidvalidity=uidvalidity,
                       prepare_targets=unexpected if prepared else None)
    if (uid, uidvalidity) != (4, 6):  # A valid-looking but stale identity needs selection to compare it.
        assert not box.sessions


@pytest.mark.parametrize(("uid", "uidvalidity"), [("4", "7"), (4, 7), (4.0, 7.0)])
def test_prepared_mailbox_write_accepts_exact_integer_representations(uid, uidvalidity):
    box = RecordingBox()
    client = MailClient({})
    client.imap = box.open
    account = {"id": "imap:fixture", "provider": "imap"}
    identity = {"folder": "INBOX", "uid": uid, "uidvalidity": uidvalidity}
    ref = MailService.wrap_ref(account, identity)
    normalized = MailService.unwrap_ref(account, ref)
    assert type(normalized["uid"]) is type(normalized["uidvalidity"]) is int
    result = client.mailbox(action="move", destination="Archive", **identity,
                            prepare_targets=lambda targets: None)
    assert result == {"ok": True, "uid": 4, "uidvalidity": 7}
    assert box.writes == [("MOVE", "4", '"Archive"')]


@pytest.mark.parametrize(("uid", "uidvalidity"), [(4.5, 7), (4, 7.5), (True, 7), (4, "-7")])
def test_unwrap_ref_refuses_malformed_imap_identity(uid, uidvalidity):
    account = {"id": "imap:fixture", "provider": "imap"}
    ref = MailService.wrap_ref(account, {"folder": "INBOX", "uid": uid, "uidvalidity": uidvalidity})
    with pytest.raises(ValueError, match="Use the complete message_ref"):
        MailService.unwrap_ref(account, ref)


def test_mailbox_preparation_can_return_needs_arguments_before_move():
    box = RecordingBox()
    client = MailClient({})
    client.imap = box.open
    needed = {"status": "needs_arguments"}

    def prepare(targets):
        assert targets == {
            "destination": "Archive", "folder_names": ["INBOX"],
            "message_conversation_id": "<imap-fixture@example.invalid>",
            "message_thread_id": "<imap-fixture@example.invalid>",
        }
        assert not box.writes
        return needed

    assert client.mailbox(action="move", destination="Archive", uid=4, uidvalidity=7,
                          prepare_targets=prepare) is needed
    assert not box.writes


def guarded_calls(tmp_path, monkeypatch, tool, scopes, *, delimiter=b'"/"', box=None):
    box = box or RecordingBox(delimiter)
    client = MailClient({})
    client.imap = box.open
    account, call = tools_for(tmp_path, "imap", client)
    bindings = [("", "active"), *scopes] if scopes is not None else []
    guard = host_guard(tmp_path, monkeypatch, tool, account, bindings)

    def run(args):
        args = {"account_id": account, **args}
        for _ in range(2):
            if refusal := guard(args):
                return args, refusal
            result = call(tool, args)
            if result.get("status") != "needs_arguments":
                assert not result.get("error") and result.get("ok", True)
                return args, None
            assert not box.writes
            args = result["retry_arguments"]
        pytest.fail("Canonical arguments should be complete on the first retry")

    return account, box, run


@pytest.mark.parametrize("reference", [False, True], ids=["legacy", "mail-ref"])
@pytest.mark.parametrize(("action", "restricted", "must_deny"), [
    ("copy", "Legal", False), ("copy", "Archive", True), ("copy", "", False),
    ("move", "Legal", True), ("move", "Archive", True), ("move", "", False),
    ("flags", "Legal", True), ("flags", "", False),
    ("mark_read", "Legal", True), ("mark_read", "", False),
])
def test_imap_only_changed_folders_go_to_the_host(tmp_path, monkeypatch, reference, action, restricted, must_deny):
    tool = "email_mark_read" if action == "mark_read" else "email_mailbox"
    account, box, run = guarded_calls(tmp_path, monkeypatch, tool,
        [(restricted, "silent" if restricted == "Archive" else "paused")] if restricted else [])
    native = {"uid": 4, "uidvalidity": 7, "folder": "Legal"}
    args = {"message_ref": MailService.wrap_ref({"id": account}, native), "folder": "Decoy"} if reference else native
    if action != "mark_read":
        args = {**args, "action": action}
    if action in {"copy", "move"}:
        args["destination"] = "Archive"
    if action == "flags":
        args.update(flags=[r"\Deleted"], remove_flags=True)
    used, refusal = run(args)
    assert bool(refusal) == must_deny
    visible = published_targets(tool, used)
    assert "folder" not in visible
    if must_deny:
        assert ("Silent" if restricted == "Archive" else "Paused") in refusal
        assert restricted in {v for values in visible.values() for v in values}
        assert box.writes == []
        return
    if reference:
        assert used["message_ref"] == args["message_ref"]
    assert visible.get("folder_names", []) == ([] if action == "copy" else ["Legal"])
    # The first call peeks the message's conversation in its folder and prepares; the canonical retry writes there.
    assert box.sessions == [("Legal", action == "copy")] * 2
    assert used["message_conversation_id"] == used["message_thread_id"] == "<imap-fixture@example.invalid>"
    expected = (action.upper(), "4", '"Archive"') if action in {"copy", "move"} else (
        "STORE", "4", "-FLAGS.SILENT", r"(\Deleted)") if action == "flags" else (
        "STORE", "4", "+FLAGS.SILENT", r"(\Seen)")
    assert box.writes == [expected]


@pytest.mark.parametrize(("delimiter", "child", "held", "denied"), [
    (b'"."', "Legal.2026", "Legal", True), (b'"."', "Legal.2026", "Legal.2026", True),
    (b'"."', "Legal.2026", "", False), (b"NIL", "Legal/2026", "Legal", False),
    (b'"/"', "inbox/Receipts", "INBOX", True), (b'"/"', "inbox/Receipts", "", False),
])
def test_create_declares_parent_only_in_the_reported_hierarchy(tmp_path, monkeypatch, delimiter, child, held, denied):
    _, box, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [(held, "paused")] if held else [], delimiter=delimiter)
    used, refusal = run({"action": "create", "destination": child, "folder": "Irrelevant"})
    assert bool(refusal) == denied
    assert box.writes == ([] if denied else [("CREATE", MailClient.folder_name(child))])
    if held != child:
        lookups = {(MailClient.folder_name(child), '""')}
        if delimiter != b"NIL":
            parent = child.rsplit(delimiter[1:2].decode("ascii"), 1)[0]
            lookups.add(('""', MailClient.folder_name(parent)))
        assert set(box.list_calls) == lookups
    if delimiter == b"NIL":
        assert not used.get("folder_names")


class HierarchyBox(RecordingBox):
    def __init__(self, responses, delimiter=b'"/"'):
        super().__init__(delimiter)
        self.responses = responses

    def list(self, reference, pattern):
        if pattern == '""':
            return super().list(reference, pattern)
        assert reference == '""'
        self.list_calls.append((reference, pattern))
        return self.responses.get(pattern, ("OK", [None]))


@pytest.mark.parametrize(("scopes", "parent_exists", "denied"), [
    ([("Legal", "paused")], False, True),
    ([("Legal", "paused"), ("Legal/2026", "active")], True, False),
    ([("Legal/2026", "paused")], True, True),
    ([("Legal/2026", "silent")], False, True),
    (None, False, False),
])
def test_create_checks_only_materialized_names_and_their_parent(tmp_path, monkeypatch, scopes, parent_exists, denied):
    # RFC 3501 6.3.3: one CREATE can add every missing intermediate name.
    box = HierarchyBox({'"Legal/2026"': ("OK", [b'() "/" Legal/2026'])} if parent_exists else {})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", scopes, box=box)
    used, refusal = run({"action": "create", "destination": "Legal/2026/Q4"})
    assert bool(refusal) == denied
    assert used["folder_names"] == (["Legal/2026"] if parent_exists else ["Legal", "Legal/2026"])
    assert box.writes == ([] if denied else [("CREATE", '"Legal/2026/Q4"')])


def test_create_stops_at_first_existing_ancestor_with_provider_delimiter(tmp_path, monkeypatch):
    box = HierarchyBox({'"Projects.2026"': ("OK", [b'() "." "Projects.2026"'])}, b'"."')
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [("Projects", "paused")], box=box)
    child = "Projects.2026.Q4.Week1."
    used, refusal = run({"action": "create", "destination": child})
    assert not refusal and used["folder_names"] == ["Projects.2026", "Projects.2026.Q4", child[:-1]]
    assert box.writes == [("CREATE", MailClient.folder_name(child))]


@pytest.mark.parametrize(("parent", "rows", "exists"), [
    ("Legal/20%", [b'() "/" "Legal/2026"'], False),  # LIST patterns can match another mailbox.
    ("Legal/20*", [b'() "/" Legal/2026', b'() "/" "Legal/20*"'], True),
    ("Legal/2026", [b'(\\Noselect) "/" Legal/2026'], True),  # Existing hierarchy node can have children.
    ("Legal/2026", [b'(\\Noselect \\NonExistent) "/" "Legal/2026"'], False),
    ('Legal/台北 & "Q"\\R', [(b'() "/" {23}', b'Legal/&U,BTFw- &- "Q"\\R'), b''], True),
    ('Legal/台北 & "Q"\\R', [b'() "/" "Legal/&U,BTFw- &- \\"Q\\"\\\\R"'], True),
])
def test_exact_parent_identity_in_list_replies(tmp_path, monkeypatch, parent, rows, exists):
    box = HierarchyBox({MailClient.folder_name(parent): ("OK", rows)})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [("Legal", "paused")], box=box)
    child = parent + "/Q4"
    used, refusal = run({"action": "create", "destination": child})
    assert bool(refusal) != exists
    assert ("Legal" in used["folder_names"]) != exists
    assert box.writes == ([("CREATE", MailClient.folder_name(child))] if exists else [])


@pytest.mark.parametrize("status", ["NO", "BAD"])
def test_failed_parent_list_is_not_an_absent_mailbox(tmp_path, monkeypatch, status):
    box = HierarchyBox({'"Legal/2026"': (status, [b"cannot list this parent"])})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", None, box=box)
    with pytest.raises(RuntimeError, match=f"parent lookup failed \\({status}\\)"):
        run({"action": "create", "destination": "Legal/2026/Q4"})
    assert not box.writes


def test_inconsistent_parent_delimiter_cannot_hide_the_affected_parent(tmp_path, monkeypatch):
    box = HierarchyBox({'"Legal/2026"': ("OK", [b'() NIL "Legal/2026"'])})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", None, box=box)
    with pytest.raises(RuntimeError, match="inconsistent hierarchy delimiters"):
        run({"action": "create", "destination": "Legal/2026/Q4"})
    assert not box.writes


def test_retry_checks_again_if_parent_was_removed(tmp_path, monkeypatch):
    box = HierarchyBox({'"Legal/2026"': ("OK", [b'() "/" Legal/2026'])})
    client = MailClient({})
    client.imap = box.open
    account, call = tools_for(tmp_path, "imap", client)
    tool = "email_mailbox"
    guard = host_guard(tmp_path, monkeypatch, tool, account, [("", "active"), ("Legal", "paused")])
    args = {"account_id": account, "action": "create", "destination": "Legal/2026/Q4"}
    assert not guard(args)
    args = call(tool, args)["retry_arguments"]
    assert args["folder_names"] == ["Legal/2026"] and not box.writes
    box.responses.clear()
    assert not guard(args)
    args = call(tool, args)["retry_arguments"]
    assert args["folder_names"] == ["Legal", "Legal/2026"] and "Paused" in guard(args)
    assert not box.writes


@pytest.mark.parametrize(("requested", "parent", "actual", "held"), [
    ("Team/OPS/March", "Team/OPS", "Team/Ops", "Team/OPS"),
    ("TEAM/OPS/2026/March", "TEAM/OPS", "Team/Ops", "TEAM/OPS/2026"),
    ("TEAM/OPS/2026/March", "TEAM/OPS", "Team/Ops", "Team/Ops"),
    ("TEAM/OPS/2026/March", "TEAM/OPS", "Team/Ops", "Team/Ops/2026"),
    ("TEAM/OPS/2026/March", "TEAM/OPS", "Team/Ops", "Team/Ops/2026/March"),
    ("TEAM/OPS/2026/March", "TEAM/OPS", "Team/Ops", "Team"),
    ("team/2026/", "team", "Team", "Team"),
    ("team/2026/", "team", "Team", "Team/2026"),
    ("team/2026/", "team", "Team", "Elsewhere"),
])
def test_create_uses_provider_spelling_for_existing_parent_and_new_paths(
        tmp_path, monkeypatch, requested, parent, actual, held):
    row = ("OK", [b'() "/" ' + actual.encode()])
    box = HierarchyBox({MailClient.folder_name(n): row for n in (parent, actual)})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [(held, "paused")], box=box)
    used, refusal = run({"action": "create", "destination": requested})
    destination = actual + requested[len(parent):]
    assert used["destination"] == requested
    affected = {parent, actual, requested.rstrip("/"), destination.rstrip("/")}
    if "/2026/" in requested[len(parent):]:
        affected.update((parent + "/2026", actual + "/2026"))
    assert set(used["folder_names"]) == affected - {requested}
    denied = held in affected
    assert bool(refusal) == denied
    assert box.writes == ([] if denied else [("CREATE", MailClient.folder_name(requested))])


@pytest.mark.parametrize("parent,other", [("A", "a"), ("a", "A")])
def test_case_sensitive_server_keeps_distinct_existing_folders(tmp_path, monkeypatch, parent, other):
    box = HierarchyBox({MailClient.folder_name(p): ("OK", [b'() "/" ' + p.encode()]) for p in ("A", "a")})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [(other, "paused")], box=box)
    used, refusal = run({"action": "create", "destination": parent + "/New"})
    assert not refusal and used["folder_names"] == [parent]
    assert box.writes == [("CREATE", MailClient.folder_name(parent + "/New"))]


def test_wildcard_response_uses_the_literal_name_and_decodes_its_server_spelling(tmp_path, monkeypatch):
    parent, actual = 'Legal/台北 & OP*%"', 'Legal/台北 & Op*%"'
    wire = b'Legal/&U,BTFw- &- Op*%"'
    rows = ("OK", [b'() "/" "Legal/anything"', (b'(\\Noselect) "/" {%d}' % len(wire), wire), b''])
    box = HierarchyBox({MailClient.folder_name(n): rows for n in (parent, actual)})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [("Legal", "paused")], box=box)
    used, refusal = run({"action": "create", "destination": parent + "/New"})
    assert not refusal and set(used["folder_names"]) == {parent, actual, actual + "/New"}
    assert used["destination"] == parent + "/New" and box.writes == [("CREATE", MailClient.folder_name(parent + "/New"))]


@pytest.mark.parametrize(("insensitive", "held", "denied"), [
    (True, "отчёты/счета 10%", True), (True, "отчёты/счета 10%/Q4", True),
    (True, "отчёты", False), (False, "отчёты/счета 10%", False),
])
def test_wildcard_parent_uses_case_of_decoded_provider_names(tmp_path, monkeypatch, insensitive, held, denied):
    requested, actual = "Отчёты/Счета 10%", "отчёты/счета 10%"
    assert MailClient.folder_name(requested) == '"&BB4EQgRHBFEEQgRL-/&BCEERwQ1BEIEMA- 10%"'
    assert MailClient.folder_name(actual) == '"&BD4EQgRHBFEEQgRL-/&BEEERwQ1BEIEMA- 10%"'
    names = ["отчёты", actual[:-1] + "1", actual]
    if not insensitive:
        names += ["Отчёты", requested]
    key = str.casefold if insensitive else str
    created = []

    class UnicodeMailboxes(RecordingBox):
        def list(self, ref, pattern):
            if pattern == '""':
                return super().list(ref, pattern)
            query = key(MailClient.decode_folder(pattern[1:-1]))
            # In this fixture the only wildcard is a trailing %, within the final component.
            if query.endswith("%"):
                prefix = query[:-1]
                found = [n for n in names if key(n).startswith(prefix) and "/" not in key(n)[len(prefix):]]
            else:
                found = [n for n in names if key(n) == query]
            return "OK", [b'() "/" ' + MailClient.folder_name(n).encode("ascii") for n in found] or [None]

        def create(self, wire):
            parent, _, child = MailClient.decode_folder(wire[1:-1]).rpartition("/")
            created.append(next(n for n in names if key(n) == key(parent)) + "/" + child)
            return super().create(wire)

    box = UnicodeMailboxes()
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [(held, "paused")], box=box)
    used, refusal = run({"action": "create", "destination": requested + "/Q4"})
    print("IMAP_UNICODE_CREATE", insensitive, held, used.get("folder_names"), box.writes, created)
    assert bool(refusal) == denied
    assert created == ([] if denied else [(actual if insensitive else requested) + "/Q4"])
    assert box.writes == ([] if denied else [("CREATE", MailClient.folder_name(requested + "/Q4"))])


@pytest.mark.parametrize("row", [b'', b'not a LIST row', b'() "/" ""', b'() "/" "unclosed', (b'() "/" {9}', b'bad')])
def test_malformed_parent_list_refuses_before_create(tmp_path, monkeypatch, row):
    box = HierarchyBox({'"Legal/2026"': ("OK", [row])})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", None, box=box)
    with pytest.raises(RuntimeError, match="malformed"):
        run({"action": "create", "destination": "Legal/2026/Q4"})
    assert not box.writes


def test_ambiguous_wildcard_case_variants_do_not_choose_a_sibling(tmp_path, monkeypatch):
    box = HierarchyBox({'"Team/OPS%"': ("OK", [b'() "/" "Team/Ops%"', b'() "/" "Team/ops%"'])})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", None, box=box)
    with pytest.raises(RuntimeError, match="ambiguous"):
        run({"action": "create", "destination": "Team/OPS%/New"})
    assert not box.writes


@pytest.mark.parametrize("state", ["paused", "active"])
def test_nonexistent_branch_with_children_does_not_prove_a_materialized_parent(tmp_path, monkeypatch, state):
    row = ("OK", [b'(\\NonExistent \\Noselect \\HasChildren) "/" "Team/Ops"'])
    box = HierarchyBox({'"Team/OPS"': row, '"Team/Ops"': row, '"Team"': ("OK", [b'() "/" Team'])})
    _, _, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [("Team", state)], box=box)
    used, refusal = run({"action": "create", "destination": "Team/OPS/March"})
    assert used["folder_names"] == ["Team", "Team/OPS", "Team/Ops", "Team/Ops/March"]
    assert used["destination"] == "Team/OPS/March"
    assert bool(refusal) == (state == "paused")
    assert box.writes == ([] if refusal else [("CREATE", '"Team/OPS/March"')])


@pytest.mark.parametrize(("source", "restricted", "deny"), [
    ("iNbOx", "INBOX", True), ("iNbOx", "", False), ("Projects", "PROJECTS", False)])
def test_flags_canonicalize_only_the_distinguished_inbox(tmp_path, monkeypatch, source, restricted, deny):
    _, box, run = guarded_calls(tmp_path, monkeypatch, "email_mark_read", [(restricted, "silent")] if restricted else [])
    used, refusal = run({"uid": 4, "uidvalidity": 7, "folder": source})
    assert bool(refusal) == deny
    assert used["folder_names"] == (["INBOX"] if source == "iNbOx" else [source])
    assert len(box.writes) == (0 if deny else 1)


def test_copy_checks_destination_inbox_spelling_and_validity(tmp_path, monkeypatch):
    _, box, run = guarded_calls(tmp_path, monkeypatch, "email_mailbox", [("INBOX", "paused")])
    used, refusal = run({"action": "copy", "folder": "Legal", "uid": 4, "uidvalidity": 7, "destination": "Inbox"})
    assert used["destination"] == "INBOX" and "Paused" in refusal and not box.writes
    with pytest.raises(ValueError, match="UIDVALIDITY"):
        run({"action": "copy", "folder": "Legal", "uid": 4, "uidvalidity": 6, "destination": "Archive"})
    # One session prepared the first copy (its identity peek); the second refused the stale UIDVALIDITY before any read.
    assert box.sessions == [("Legal", True), ("Legal", True)] and not box.writes


@pytest.mark.parametrize("tool", ["email_folders", "email_mailbox"])
def test_folder_listing_keeps_provider_read_only(tmp_path, monkeypatch, tool):
    _, box, run = guarded_calls(tmp_path, monkeypatch, tool, [("Legal", "paused")])
    _, refusal = run({"action": "list"} if tool == "email_mailbox" else {})
    assert not refusal and box.sessions == [(None, True)] and box.list_calls == [()] and not box.writes
