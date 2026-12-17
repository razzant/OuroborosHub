"""CFWS tokens cannot redirect intake, mutation, or replies; retained identities stay independent."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace

import pytest

from lib.client import MailClient
from lib.mime import _message_ids, conversation_root, emitted_conversation, parse_message, reply_authority, reply_chain
from lib.runtime import EmailRuntime
from lib.service import MailService
from lib.store import EmailStore, _physical_source, _read_source_key
from test_binding_core import DeliveryClient, release_hold
from test_imap_folder_targets import RecordingBox
from test_reply_identity_compatibility import configure_host, invoke
from test_reply_source_authority import service_for
from test_write_targets import host_guard, tools_for

pytest_plugins = ['test_binding_core']
ROOT, DECOY, MID = '<paused-root@example.invalid>', '<decoy@example.invalid>', '<message@example.invalid>'


def raw_message():
    return (f'From: peer@example.invalid\r\nTo: owner@example.invalid\r\nMessage-ID: {MID}\r\n'
            f'References: (cfws {DECOY}) {ROOT}\r\nSubject: Source\r\n\r\nBody').encode()


@pytest.mark.parametrize(('header', 'expected'), [
    (f'(cfws {DECOY}) {ROOT}', [ROOT]), (f'{ROOT} (tail {DECOY})', [ROOT]),
    (f'(nested ({DECOY}) \\) escaped) {ROOT}', [ROOT]),
    (f'(version 1 < 2) {ROOT} {MID}', [ROOT, MID]),
    (f'(unclosed {DECOY} {ROOT}', []),
    (f'"phrase {DECOY}" {ROOT}', [ROOT]),
    ('<тест@почта.рф> <local-token> <"old local"@example.invalid>',
     ['<тест@почта.рф>', '<local-token>', '<"old local"@example.invalid>']),
])
def test_grammar_tokens(header, expected):
    assert _message_ids(header) == expected


def test_incoming_and_full_emitted_chain_use_only_actual_ids():
    message = parse_message(raw_message(), folder='INBOX', uid=1)
    assert message['references'] == [ROOT]
    assert conversation_root(references=message['references'], message_id=MID) == ROOT
    assert emitted_conversation(MID, [f'(cfws {DECOY}) {ROOT}']) == ROOT


def old_capture():
    message = parse_message(raw_message(), folder='INBOX', uid=1, include_attachment_data=True)
    message.pop('thread_headers', None)
    message.update(uidvalidity=1, references=[DECOY, ROOT])  # the old parser's projection
    return message


@pytest.mark.parametrize(('old_state', 'actual_state'), [('paused', 'active'), ('active', 'paused'), ('active', 'active')])
def test_retained_reply_checks_historical_and_actual_scopes(tmp_path, monkeypatch, core_host, old_state, actual_state):
    account, call, store, _ = service_for(tmp_path, 'imap', captured=[old_capture()])
    drive, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, old_state), (ROOT, actual_state)])
    guard = host_guard(tmp_path, monkeypatch, 'email_send', account, [], drive=drive)
    args, result = invoke(call, 'email_send', dict(account_id=account, to='peer@example.invalid', body='Answer',
                        reply_to_message_id=MID, request_id='new-reply'), guard)
    assert store.inbox_event('INBOX', 1, 1).thread_key == DECOY
    if old_state == 'paused':
        assert 'Paused' in result['refusal'] and store.queued_message('new-reply') is None
        return
    assert args['conversation_id'] == DECOY and args['emitted_conversation_id'] == ROOT
    queued = store.queued_message('new-reply')
    if actual_state == 'paused':
        # The emitted group's own thread is checked at dispatch, before anything is queued.
        assert 'Paused' in result['refusal'] and queued is None
        assert store.inbox_event('INBOX', 1, 1).references == (DECOY, ROOT)
        return
    assert queued.references == (ROOT,)
    delivery = DeliveryClient({'EMAIL_USER': 'owner@example.invalid'})
    runtime = EmailRuntime(store, delivery, adapter, account=account, account_loader=lambda: {'sending': 'on'})
    release_hold(store)
    assert runtime.process_outbox()
    assert bool(delivery.sent) == (actual_state == 'active')
    assert store.inbox_event('INBOX', 1, 1).references == (DECOY, ROOT)


def test_accepted_bad_chain_is_held_without_rewriting(tmp_path):
    store = EmailStore(tmp_path)
    store.ingest(old_capture())
    store.enqueue_outbox(request_id='accepted', recipients=['peer@example.invalid'], subject='s', body='b',
                         in_reply_to=MID, references=[DECOY, ROOT])
    before = store.queued_message('accepted')
    delivery = DeliveryClient({'EMAIL_USER': 'owner@example.invalid'})
    runtime = EmailRuntime(store, delivery, object(), account='a', account_loader=lambda: {'sending': 'on'})
    assert runtime.process_outbox() and not delivery.sent
    after = store.queued_message('accepted')
    assert (after.request_id, after.message_id, after.references, after.recipients, after.body) == (
        before.request_id, before.message_id, before.references, before.recipients, before.body)
    assert store.receipt('accepted')['state'] == 'held' and store.receipt('accepted')['attempts'] == 0


def test_old_pending_intake_does_not_submit_into_paused_actual_ancestry(tmp_path, monkeypatch, core_host):
    account, _, store, _ = service_for(tmp_path, 'imap', captured=[old_capture()])
    _, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, 'active'), (ROOT, 'paused')])
    async def discover():
        adapter.available = True
    async def forbidden(*_):
        pytest.fail('old decoy scope submitted despite paused actual ancestry')
    runtime = EmailRuntime(store, object(), adapter, account=account)
    monkeypatch.setattr(runtime, 'discover_support', discover)
    monkeypatch.setattr(adapter, 'submit', forbidden)
    assert asyncio.run(runtime.process_inbox())
    assert store.inbox_event('INBOX', 1, 1).thread_key == DECOY


def test_mutation_keeps_historical_hold_after_fresh_read(tmp_path, monkeypatch, core_host):
    account, _, store, _ = service_for(tmp_path, 'imap', captured=[old_capture()])
    _, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    service = MailService.__new__(MailService)
    service._presence_host = lambda: nullcontext(adapter)
    selection = {'folder': 'INBOX', 'uidvalidity': 1, 'uid': 1}
    held = service._historical_mutation_hold({'id': account}, store, selection)
    assert held['code'] == 'historical_source_held'
    # Same physical read keeps the old cached source as well as an unchanged inbox key.
    old = old_capture(); old.pop('_raw_source'); old['headers'] = {'references': [f'(cfws {DECOY}) {ROOT}']}
    store.remember_read(old)
    new = parse_message(raw_message(), folder='INBOX', uid=1); new['uidvalidity'] = 1
    store.remember_read(new)
    assert DECOY in store.historical_message_roots(selection)


def test_explicit_folder_reread_keeps_historical_reply_scope(tmp_path, monkeypatch, core_host):
    fresh = parse_message(raw_message(), folder='INBOX', uid=1)
    fresh['uidvalidity'] = 1
    account, call, store, _ = service_for(tmp_path, 'imap', captured=[old_capture()], known=[fresh])
    store.remember_read(fresh)  # forces an ambiguity between the old and fresh projections
    drive, _ = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    guard = host_guard(tmp_path, monkeypatch, 'email_send', account, [], drive=drive)
    args, result = invoke(call, 'email_send', dict(account_id=account, to='peer@example.invalid', body='Answer',
                         reply_to_message_id=MID, reply_folder='INBOX', request_id='reread'), guard)
    assert args['conversation_id'] == DECOY and args['emitted_conversation_id'] == ROOT
    assert 'Paused' in result['refusal'] and store.queued_message('reread') is None


@pytest.mark.parametrize('refresh', [False, True], ids=['retain-other-source', 'refresh-own-source'])
def test_replacing_a_read_source_preserves_its_reference_projection(tmp_path, refresh):
    store = EmailStore(tmp_path)
    coordinates = {'folder': 'INBOX', 'uidvalidity': 7, 'uid': 1}
    displaced = {**coordinates, 'message_id': MID, 'references': [DECOY, ROOT],
                 'headers': {'references': [f'(cfws {DECOY}) {ROOT}']}}
    current = {**coordinates, 'folder': 'inbox', 'message_id': MID, 'references': [ROOT],
               'reply_to': ['primary@example.invalid']}
    another = {**current, 'folder': 'Archive', 'reply_to': ['archive@example.invalid']}
    slot = _read_source_key(MID, _physical_source(displaced))
    store.put(slot, displaced)
    store.put('read_message:' + MID, another if refresh else current)

    store.remember_read(current if refresh else another)

    assert store.get(slot) == current
    assert store.historical_message_roots(coordinates) == [DECOY]
    assert store.historical_message_roots({**coordinates, 'folder': 'Archive'}) == []


def test_reread_refreshes_a_source_slot_kept_under_an_older_spelling(tmp_path):
    """A release before 0.11.1 keyed a read's source slot by the spellings its record carried."""
    store = EmailStore(tmp_path)
    stale = {'folder': 'iNbOx', 'uidvalidity': 7, 'uid': 1, 'message_id': MID, 'references': [DECOY, ROOT],
             'headers': {'references': [f'(cfws {DECOY}) {ROOT}']}}  # the old parser kept the comment token
    # The reread names the folder as the client spells it now: the old slot was written under another one.
    fresh = {**stale, 'folder': 'INBOX', 'references': [ROOT]}
    old_slot = _read_source_key(MID, ["imap", 'iNbOx', '7', '1'])
    store.put(old_slot, stale)

    store.remember_read(fresh)

    assert store.get(old_slot) == {**fresh, 'folder': 'iNbOx'}  # the copy keeps the spelling of its key
    assert store.historical_message_roots({'folder': 'INBOX', 'uidvalidity': 7, 'uid': 1}) == [ROOT, DECOY]


def test_reread_refreshes_an_older_spelling_beside_the_current_slot(tmp_path):
    """The same message may sit in two slots: one written under old number spellings and the current one."""
    store = EmailStore(tmp_path)
    stale = {'folder': 'INBOX', 'uidvalidity': '007', 'uid': 1, 'message_id': MID, 'references': [DECOY, ROOT],
             'headers': {'references': [f'(cfws {DECOY}) {ROOT}']}}
    current = {**stale, 'uidvalidity': 7, 'references': [ROOT]}
    old_slot = _read_source_key(MID, ["imap", 'INBOX', '007', '1'])
    store.put(old_slot, stale)
    store.put(_read_source_key(MID, ["imap", 'INBOX', '7', '1']), current)

    store.remember_read(current)

    assert store.get(old_slot) == {**current, 'uidvalidity': '007'}  # the copy keeps the spelling of its key
    assert store.historical_message_roots({'folder': 'inbox', 'uidvalidity': 7, 'uid': 1}) == [ROOT, DECOY]


def test_reread_keeps_refreshing_a_slot_kept_under_an_older_spelling(tmp_path):
    """After its first refresh the old slot must still be found by the spelling of its key."""
    store = EmailStore(tmp_path)
    stale = {'folder': 'iNbOx', 'uidvalidity': 7, 'uid': 1, 'message_id': MID, 'references': [DECOY, ROOT],
             'headers': {'references': [f'(cfws {DECOY}) {ROOT}']}}
    old_slot = _read_source_key(MID, ["imap", 'iNbOx', '7', '1'])
    store.put(old_slot, stale)

    store.remember_read({**stale, 'folder': 'INBOX', 'references': [ROOT]})
    later = {**stale, 'folder': 'INBOX', 'references': [ROOT], 'reply_to': ['moved@example.invalid']}
    store.remember_read(later)

    assert store.get(old_slot) == {**later, 'folder': 'iNbOx'}


def test_copy_with_equal_reply_authority_keeps_the_displaced_hold(tmp_path):
    store = EmailStore(tmp_path)
    coordinates = {'folder': 'INBOX', 'uidvalidity': 7, 'uid': 1}
    displaced = {**coordinates, 'message_id': MID, 'references': [DECOY, ROOT],
                  'headers': {'references': [f'(cfws {DECOY}) {ROOT}']}}  # the old parser kept the comment token
    copy = {**displaced, 'folder': 'Archive', 'uid': 2}
    assert reply_authority(displaced) == reply_authority(copy)
    store.remember_read(displaced)

    store.remember_read(copy)

    assert store.historical_message_roots(coordinates) == [DECOY]
    assert store.historical_message_roots({'folder': 'Archive', 'uidvalidity': 7, 'uid': 2}) == [DECOY]
    assert store.message_by_id(MID) is not None  # equal authority: interchangeable for a reply


def test_unsigned_gmail_id_cannot_skip_a_signed_record(tmp_path):
    store = EmailStore(tmp_path)
    signed = 17293822569102704641 - 2 ** 64
    legacy = {'message_id': MID, 'references': [DECOY, ROOT], 'headers': {'references': [f'(cfws {DECOY}) {ROOT}']},
              'folder': 'Gmail', 'uid': signed, 'uidvalidity': 1, 'provider_id': 'gmail:fixture',
              'message_ref': {'folder': 'Gmail', 'uid': signed, 'uidvalidity': 1}}
    store.remember_read(legacy)
    unsigned = {'folder': 'Gmail', 'uid': signed + 2 ** 64, 'uidvalidity': 1}  # the spelling Gmail's own API prints
    for selection in ({'message_ref': legacy['message_ref']}, {'folder': 'Gmail', 'uid': signed, 'uidvalidity': 1}, unsigned):
        assert store.historical_message_roots(selection) == [DECOY]
    assert store.message_by_id(MID) is not None  # one record: the hold is found without an ambiguous reply


def test_gmail_id_is_matched_in_its_whole_range_and_without_a_folder(tmp_path):
    store = EmailStore(tmp_path)
    signed = 17293822569102704641 - 2 ** 64
    record = {'message_id': MID, 'references': [DECOY, ROOT], 'headers': {'references': [f'(cfws {DECOY}) {ROOT}']},
              'folder': 'Gmail', 'uid': signed, 'uidvalidity': 1, 'provider_id': 'deadbeef', 'message_ref': 'gmail:deadbeef'}
    store.remember_read(record)
    # Gmail's own spelling, a caller who adds the identifier's range, and a caller who names no folder.
    for selection in ({'uid': signed + 2 ** 64, 'uidvalidity': 1}, {'uid': signed + 3 * 2 ** 64, 'uidvalidity': 1},
                      {'uid': signed + 2 ** 64, 'uidvalidity': 1, 'folder': 'INBOX'}):
        assert store.historical_message_roots(selection) == [DECOY]


def test_reread_keeps_the_hold_of_an_envelope_accepted_against_the_old_projection(tmp_path):
    store = EmailStore(tmp_path)
    old = parse_message(raw_message(), folder='INBOX', uid=1, include_attachment_data=True)
    old.update(uidvalidity=1, references=[DECOY, ROOT])  # retained syntax, the old comment-derived projection
    fresh = parse_message(raw_message(), folder='INBOX', uid=1, include_attachment_data=True)
    fresh.update(uidvalidity=1)
    assert reply_chain(old) == [ROOT]
    store.remember_read(old)
    store.enqueue_outbox(request_id='accepted', recipients=['peer@example.invalid'], subject='Re: Source',
                         body='Answer', in_reply_to=MID, references=[DECOY, ROOT])
    item = store.queued_message('accepted')
    assert store.retained_outbox_hold(item).startswith('Held:')

    store.remember_read(fresh)

    assert store.retained_outbox_hold(item).startswith('Held: Accepted reply used comment-derived ancestry')
    assert store.message_by_id(MID) is not None


def test_record_without_retained_syntax_is_checked_against_the_fresh_projection(tmp_path, monkeypatch, core_host):
    account, _, store, _ = service_for(tmp_path, 'imap')
    fresh = parse_message(raw_message(), folder='INBOX', uid=1, include_attachment_data=True)
    fresh.update(uidvalidity=1)
    selection = {'folder': 'INBOX', 'uidvalidity': 1, 'uid': 1}
    legacy = old_capture()
    legacy.pop('source_artifact', None)  # a cache from before the syntax was retained or staged
    store.remember_read(legacy)
    assert store.historical_message_roots(selection) == []  # alone, its projection may be the real chain
    assert store.historical_message_roots(selection, fresh=fresh) == [DECOY]

    store.remember_read(fresh)

    assert store.historical_message_roots(selection, fresh=fresh) == [DECOY]  # the reread kept it as history
    _, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    service = MailService.__new__(MailService)
    service._presence_host = lambda: nullcontext(adapter)
    held_account = {'id': account, 'provider': 'imap'}
    assert service._historical_mutation_hold(held_account, store, selection) is None
    assert service._historical_mutation_hold(held_account, store, selection, fresh=fresh)['code'] == 'historical_source_held'


def test_mixed_case_status_line_announces_its_uidvalidity():
    """Real imaplib sessions over an in-process socket pair: the library's own parser, nothing substituted."""
    from unittest.mock import patch
    from lib import client
    import imaplib
    import socket
    import threading
    header = b'Subject: x\r\n\r\n'
    fetch = (b'* 4 FETCH (BODY[HEADER] {' + str(len(header)).encode() + b'}\r\n' + header
              + b')\r\n* Ok [UidValidity 8] changed\r\n')
    bodies = [b'* CAPABILITY IMAP4rev1\r\n', b'* 3 EXISTS\r\n* OK [UIDVALIDITY 7] selected\r\n', fetch, b'* BYE\r\n']

    def session(transport):
        local, remote = socket.socketpair()

        def serve():
            with remote, remote.makefile('rb') as commands:
                remote.sendall(b'* OK ready\r\n')
                for body in bodies:
                    tag = commands.readline().split(b' ', 1)[0]
                    remote.sendall(body + tag + b' OK done\r\n')

        def open(self, host='', port=None, timeout=None):
            self.host, self.port = host, port
            self.sock, self.file = local, local.makefile('rb')

        threading.Thread(target=serve, daemon=True).start()
        with patch.object(transport, 'open', open):
            box = transport('localhost')
        box.state = 'AUTH'  # the session is authenticated for this dialogue; the parser is untouched
        return box

    # The library alone drops the code of a mixed-case status line: that is why the transport below reads it.
    plain = session(imaplib.IMAP4)
    plain.select('INBOX')
    plain.uid('FETCH', '4', '(BODY.PEEK[HEADER])')
    assert [v for v in plain.response('UIDVALIDITY')[1] if v] == [b'7']
    plain.logout()

    box = session(client._IMAP4)
    box.select('INBOX')
    assert [v for v in box.response('UIDVALIDITY')[1] if v] == [b'7']
    box.uid('FETCH', '4', '(BODY.PEEK[HEADER])')
    # Read back before any command: the folder was reannounced while this message was fetched.
    assert [v for v in box.response('UIDVALIDITY')[1] if v] == [b'8']
    box.logout()

    # The TLS transport normalizes the status word on the library's own pattern, as the plaintext one does on the wire.
    for transport in (client._IMAP4, client._IMAP4_SSL):
        box = transport.__new__(transport)
        box.debug, box.mo = 0, None
        assert transport._match(box, imaplib.Untagged_response, b'* Ok [UidValidity 8] changed')
        assert (box.mo['type'], box.mo['data']) == (b'OK', b'[UidValidity 8] changed')
        data = box.mo['data']
        assert transport._match(box, imaplib.Response_code, data) and box.mo['type'] == b'UIDVALIDITY'


def _wire_session(transport, bodies):
    """A real imaplib session over an in-process socket pair; only the network open is substituted."""
    from unittest.mock import patch
    import socket
    import threading
    local, remote = socket.socketpair()

    def serve():
        try:
            with remote, remote.makefile('rb') as commands:
                remote.sendall(b'* OK ready\r\n')
                for body in bodies:
                    tag = commands.readline().split(b' ', 1)[0]
                    remote.sendall(body + tag + b' OK done\r\n')
        except OSError:
            pass  # the session closed before its last command

    def open(self, host='', port=None, timeout=None):
        self.host, self.port = host, port
        local.settimeout(5)
        self.sock, self.file = local, local.makefile('rb')

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    with patch.object(transport, 'open', open):
        box = transport('localhost')
    box.state = 'AUTH'  # authenticated for this dialogue; the library's own parser does the reading
    box._serving = serving
    return box


def _close_session(box):
    """End the dialogue, so the serving thread exits before the interpreter does."""
    try:
        box.logout()
    except Exception:
        pass
    box._serving.join(5)


@pytest.mark.parametrize('line, trailer, refused', [
    (b'* OK [UIDVALIDITY 7] unchanged [server]', b'', False),
    (b'* Ok [UidValidity 8] changed {0}', b'* 3 EXISTS\r\n', True),
    (b'* OK [UIDVALIDITY2] extension', b'', False),
    (b'* OK [UIDVALIDITY 7x] damaged', b'', True),
    (b'* OK [UIDVALIDITY 7x] damaged {0}', b'* 3 EXISTS\r\n', True),
], ids=['bracketed-text-same-folder', 'literal-hides-a-new-code', 'another-code-name', 'damaged-code-value',
        'damaged-code-value-before-a-literal'])
def test_validity_check_reads_the_code_from_the_status_line_itself(line, trailer, refused):
    """The check may not depend on how imaplib files the line: text in brackets or a literal can hide the code."""
    from lib import client
    header = b'Subject: x\r\n\r\n'
    fetch = (b'* 4 FETCH (BODY[HEADER] {' + str(len(header)).encode() + b'}\r\n' + header
              + b')\r\n' + line + b'\r\n' + trailer)
    bodies = [b'* CAPABILITY IMAP4rev1\r\n',
              b'* 3 EXISTS\r\n* OK [UIDVALIDITY 7] selected\r\n* OK [UIDNEXT 9] ready\r\n', fetch, b'* BYE\r\n']
    box = _wire_session(client._IMAP4, bodies)
    box.select('INBOX')
    validity, _ = client.MailClient.metadata(box)  # consumed, as a read or a change does
    try:
        box.uid('FETCH', '4', '(BODY.PEEK[HEADER])')
        if refused:
            with pytest.raises(ValueError, match='current UID'):
                client.MailClient._check_validity(box, validity)
        else:
            client.MailClient._check_validity(box, validity)
    finally:
        _close_session(box)


def test_imap_change_checks_a_cached_old_projection_against_the_fresh_one():
    seen = []

    class Box:
        def uid(self, command, *args):
            seen.append(command)
            return 'OK', [(b'1 (BODY.PEEK[HEADER] {123}', raw_message()), b')']

        def response(self, name):
            return 'OK', []

    client = MailClient()
    client.retained_source_check = lambda message: seen.append(message['references'])
    assert client.identity_root(Box(), 'INBOX', 1, 7) == ROOT
    assert seen == ['FETCH', [ROOT]]  # the fresh projection is checked as soon as it is read


def test_link_with_an_unreadable_number_is_refused_like_any_other_bad_link():
    import base64
    from lib.service import MailService
    encoded = base64.urlsafe_b64encode(
        b'{"account_id":"a","ref":{"uid":4e1000000000000000000,"uidvalidity":1,"folder":"INBOX"}}').decode()
    with pytest.raises(ValueError, match='complete message_ref'):
        MailService.unwrap_ref({'id': 'a', 'provider': 'imap'}, 'mail:' + encoded)


@pytest.mark.parametrize('action', ['flags', 'delete_draft', 'replace_draft'])
def test_gmail_mutations_check_old_and_actual_sources(tmp_path, monkeypatch, core_host, action):
    from types import SimpleNamespace
    from test_write_targets import gmail_for
    monkeypatch.setattr("test_write_targets.tools_for", lambda path, provider, client: (client,))
    account = {'id': 'gmail:fixture', 'address': 'owner@example.invalid', 'provider': 'gmail',
               'senders': ['owner@example.invalid']}
    client, writes = gmail_for(tmp_path, drafts={'draft-one': (['DRAFT'], {'Message-ID': MID,
                                    'References': f'(cfws {DECOY}) {ROOT}'})})
    client._owns_http = False  # the fixture supplies transport methods directly
    store = EmailStore(tmp_path / 'email')
    source = old_capture()
    source.update(message_ref='gmail:d1', provider_id='d1', provider_event_key='gmail:d1')
    store.ingest(source)
    _, adapter = configure_host(monkeypatch, core_host, account['id'], [(DECOY, 'paused'), (ROOT, 'active')])
    accounts = SimpleNamespace(resolve=lambda _: account, mail_dir=lambda _: tmp_path / 'email')
    monkeypatch.setattr(MailService, 'accounts', property(lambda _: accounts))
    monkeypatch.setattr('lib.service.account_client', lambda *a, **kw: client)
    service = MailService(SimpleNamespace(get_state_dir=lambda: tmp_path, get_settings=lambda _: {}))
    service._presence_host = lambda: nullcontext(adapter)
    if action == 'flags':
        result = service.mailbox(account_id=account['id'], message_ref=service.wrap_ref(account, source),
                                 action='flags', add_flags=['\\Seen'])
        assert result['code'] == 'historical_source_held'
    else:
        with pytest.raises(ValueError, match='[Pp]aused'):
            if action == 'delete_draft':
                service.mailbox(account_id=account['id'], action='delete_draft', draft_id='draft-one')
            else:
                service.draft(account_id=account['id'], to='peer@example.invalid', body='b', draft_id='draft-one')
    assert not writes


@pytest.mark.parametrize('state', ['paused', 'active'])
def test_fresh_gmail_flags_targets_actual_reference_root(tmp_path, monkeypatch, state):
    from test_write_targets import gmail_for
    headers = {'Message-ID': MID, 'References': f'(cfws {DECOY}) {ROOT}'}
    account, call, writes = gmail_for(tmp_path, message_headers=headers)
    guard = host_guard(tmp_path, monkeypatch, 'email_mailbox', account, [('', 'active'), (ROOT, state), (DECOY, 'active')])
    args = dict(account_id=account, action='flags', uid=123, uidvalidity=1, flags=['\\Seen'])
    for _ in range(3):
        refusal = guard(args)
        if refusal:
            assert state == 'paused' and 'Paused' in refusal and not writes
            return
        result = call('email_mailbox', args)
        if result.get('status') == 'needs_arguments':
            args = result['retry_arguments']
            assert args['message_conversation_id'] == ROOT
        else:
            assert state == 'active' and len(writes) == 1
            assert writes[0] == ('POST', '/messages/7b/modify', {'addLabelIds': [], 'removeLabelIds': ['UNREAD']})
            return
    pytest.fail('canonical mutation did not settle')


@pytest.mark.parametrize('folder', [None, 'inbox', 'INBOX'])
def test_imap_cached_historical_scope_survives_default_and_casefolded_folder(tmp_path, monkeypatch, core_host, folder):
    account, call, store, client = service_for(tmp_path, 'imap')
    message = old_capture()
    store.stage_inbound_attachments(message)  # the real email_read stages raw MIME before caching
    store.remember_read(message)  # only an explicit read cache, no inbox capture
    _, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    monkeypatch.setattr(MailService, '_presence_host', lambda _: nullcontext(adapter))
    def no_write(**kwargs):
        pytest.fail('provider reached despite retained historical scope')
    client.mailbox = no_write
    args = dict(account_id=account, action='flags', uid=1, uidvalidity=1, flags=['\\Seen'])
    if folder is not None:
        args['folder'] = folder
    held = call('email_mailbox', args)
    assert held['code'] == 'historical_source_held' and 'paused' in held['error']


@pytest.mark.parametrize('form', ['float', 'digit-string', 'cached-inbox-ref', 'captured-inbox-ref', 'reread'])
@pytest.mark.parametrize('prepared', [False, True], ids=['direct', 'prepared'])
@pytest.mark.parametrize('action', ['move', 'copy', 'flags', 'mark_read'])
def test_imap_mutations_hold_the_same_physical_source(tmp_path, monkeypatch, core_host, action, prepared, form):
    class ThreadBox(RecordingBox):
        def uid(self, *args):
            if args[0] == 'FETCH':
                return 'OK', [(args[1].encode() + b' (INTERNALDATE "02-Jan-2025 03:04:05 +0000"', raw_message()), b')']
            return super().uid(*args)

    box = ThreadBox()
    client = MailClient({})
    client.imap = box.open
    account, call = tools_for(tmp_path, 'imap', client)
    store = EmailStore(tmp_path / 'email')
    old = old_capture()
    old.update(uidvalidity=7, folder='iNbOx' if form.endswith('-ref') or form == 'reread' else 'INBOX')
    if form == 'captured-inbox-ref':
        store.ingest(old)
    else:
        store.stage_inbound_attachments(old)
        store.remember_read(old)
    if form == 'reread':
        # Start with only a legacy cached projection of A. Reading the copy B displaces A from the latest slot.
        for folder in ('Archive', 'inbox'):
            result = call('email_read', dict(account_id=account, folder=folder, uid=1, uidvalidity=7))
            assert result['message_id'] == MID and result['references'] == [ROOT]
        assert box.sessions == [('Archive', True), ('inbox', True)] and not box.writes
        box.sessions.clear()
        assert store.historical_message_roots({'folder': 'Archive', 'uidvalidity': 7, 'uid': 1}) == []
    drive, _ = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    tool = 'email_mark_read' if action == 'mark_read' else 'email_mailbox'
    guard = host_guard(tmp_path, monkeypatch, tool, account, [], drive=drive)
    args = dict(account_id=account)
    if action != 'mark_read':
        args['action'] = action
    if action in ('move', 'copy'):
        args['destination'] = 'Archive'
    elif action == 'flags':
        args['flags'] = [r'\Seen']
    if not prepared:
        args.update(message_conversation_id=ROOT, message_thread_id=ROOT)
        if action != 'copy':
            args['folder_names'] = ['INBOX']

    def selection(uid):
        if form.endswith('-ref'):
            return {'message_ref': MailService.wrap_ref({'id': account},
                    {'folder': 'InBoX', 'uid': uid, 'uidvalidity': 7})}
        if form == 'float':
            return dict(uid=float(uid), uidvalidity=7.0)
        return dict(uid=f'{uid:03}', uidvalidity='007')

    held_args = {**args, **selection(1)}
    assert not guard(held_args)
    held = call(tool, held_args)
    assert (held.get('code'), box.sessions, box.writes) == ('historical_source_held', [], [])

    active_args = {**args, **selection(2)}
    if prepared:
        assert not guard(active_args)
        first = call(tool, active_args)
        assert first.get('status') == 'needs_arguments' and not box.writes
        active_args = first['retry_arguments']
    assert not guard(active_args)
    assert call(tool, active_args)['ok']
    expected = (action.upper(), '2', '"Archive"') if action in ('move', 'copy') else (
        'STORE', '2', '+FLAGS.SILENT', r'(\Seen)')
    assert box.writes == [expected]
    if form == 'reread':
        box.writes.clear()
        copy_args = dict(active_args, folder='Archive', uid=1, uidvalidity=7)
        if 'folder_names' in copy_args:
            copy_args['folder_names'] = ['Filed'] if action == 'copy' else ['Archive']
        if action in ('move', 'copy'):
            copy_args['destination'] = 'Filed'
        assert not guard(copy_args)
        assert call(tool, copy_args)['ok']
        expected_copy = (action.upper(), '1', '"Filed"') if action in ('move', 'copy') else (
            'STORE', '1', '+FLAGS.SILENT', r'(\Seen)')
        assert box.writes == [expected_copy]


@pytest.mark.parametrize('cached', [False, True], ids=['indexed-capture', 'legacy-read-cache'])
def test_signed_gmail_uid_preserves_the_historical_hold(tmp_path, monkeypatch, core_host, cached):
    from lib.gmail import GmailClient

    account, call, store, client = service_for(tmp_path, 'gmail')
    native = 'f000000000000001'
    uid = GmailClient._uid(native)
    assert uid < 0
    old = old_capture()
    old.update(folder='Gmail', uid=uid, provider_id=native, message_ref='gmail:' + native)
    if cached:
        old.pop('message_ref')  # a cached raw coordinate (no opaque provider ref)
        store.stage_inbound_attachments(old)
        store.remember_read(old)
    else:
        store.ingest(old)
    _, adapter = configure_host(monkeypatch, core_host, account, [(DECOY, 'paused'), (ROOT, 'active')])
    monkeypatch.setattr(MailService, '_presence_host', lambda _: nullcontext(adapter))
    provider_calls = []

    def provider(**options):
        provider_calls.append(options)
        return {'ok': False, 'code': 'fixture_provider_reached'}

    client.mark_read = provider
    held = call('email_mark_read', dict(account_id=account, folder='Gmail', uid=uid, uidvalidity=1))
    assert (held.get('code'), len(provider_calls)) == ('historical_source_held', 0)
