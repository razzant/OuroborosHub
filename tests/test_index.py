"""Canonical hub inputs, release bytes and old-client projection.

Set OUROBOROS_IDENTITY_CORE_ROOT to opt into digest and connector-contract parity with a core checkout.
"""
from __future__ import annotations

import ast
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

import pytest

from scripts import build_catalog as wrapper
from scripts import build_index as builder
from scripts import ci_checks, sync_mirror
from scripts.release_digest import (DIGEST_DOMAIN, PER_INSTALL_NOTE_FILENAMES, declaration_json,
                                    manifest_declaration, payload_digest, payload_files, release_declaration)

ROOT = Path(__file__).resolve().parents[1]


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='hub-index-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'entries').mkdir()
        (self.root / 'skills').mkdir()
        self.write('hub.json', {'schema_version': 2, 'name': 'OuroborosHub', 'maintainer': 'razzant'})
        self.write('categories.json', {'schema_version': 1, 'categories': [
            {'id': 'search', 'label': 'Search & research'}, {'id': 'writing', 'label': 'Writing & review'}]})
        self.write('official.json', {'schema_version': 1, 'maintainer': 'razzant', 'endorsements': []})
        self.entry = self.add('demo')

    def write(self, name, value):
        (self.root / name).write_bytes(builder.json_bytes(value))

    def add(self, name):
        directory = self.root / 'skills' / name
        directory.mkdir()
        (directory / 'SKILL.md').write_text(
            f'---\nname: {name}\nversion: "nightly blue"\ntype: instruction\n---\nSkill body\n', encoding='utf-8')
        entry = {'schema_version': 2, 'name': name, 'description': 'Curated card text', 'category': ['search'],
                 'owner': 'publisher', 'version': 'nightly blue', 'source': {'kind': 'hosted', 'path': f'skills/{name}'},
                 'digest': payload_digest(directory), 'withdrawn': None, 'when_to_use': 'When research is needed.'}
        self.write(f'entries/{name}.json', entry)
        return entry

    def test_deterministic_sorted_projection_and_compatible_cli(self):
        self.add('aaa')
        self.add('zzz')
        self.assertEqual(wrapper.main([], root=self.root), 0)
        path = self.root / 'catalog.json'
        before = path.read_bytes(), path.stat().st_mtime_ns
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(builder.main(['--check'], root=self.root), 0)
            self.assertEqual(wrapper.main(['--check'], root=self.root), 0)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(builder.json_bytes(builder.build_catalog(self.root)), before[0])
        catalog = builder.read_json(path)
        self.assertEqual([r['slug'] for r in catalog['skills']], ['aaa', 'demo', 'zzz'])
        self.assertEqual(catalog['skills'][1]['description'], self.entry['description'])
        self.assertEqual(catalog['skills'][1]['when_to_use'], self.entry['when_to_use'])
        self.assertNotIn('owner', catalog['skills'][1])
        builder.validate_catalog(self.root, catalog)

    def test_check_refuses_stale_missing_and_malformed_inputs_without_rewriting(self):
        builder.main([], root=self.root)
        path = self.root / 'catalog.json'
        for raw in (b'{}', path.read_bytes() + b'\n'):
            path.write_bytes(raw)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(builder.main(['--check'], root=self.root), 1)
            self.assertEqual(path.read_bytes(), raw)
        path.unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(builder.main(['--check'], root=self.root), 1)
        self.assertFalse(path.exists())
        for text in ('{', '[]', '{"schema_version":2,"schema_version":2}'):
            (self.root / 'hub.json').write_text(text, encoding='utf-8')
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(builder.main([], root=self.root), 1)
            self.assertFalse(path.exists())

    def test_schema_guards_accept_valid_shapes_and_refuse_invalid_ones(self):
        builder.validate_entry(self.entry, {'search', 'writing'})
        valid = copy.deepcopy(self.entry)
        valid.update(category=['search', 'writing'], withdrawn={'reason': 'Replaced', 'at': '2026-10-17'})
        builder.validate_entry(valid, {'search', 'writing'})
        mutations = [
            {'schema_version': True}, {'schema_version': 1}, {'owner': ''}, {'owner': 'two people'},
            {'category': []}, {'category': ['other']}, {'category': ['search'] * 2},
            {'category': ['search', 'writing', 'search']}, {'category': [{}]}, {'category': 'search'},
            {'name': '../escape'}, {'name': 'x' * 65}, {'description': ''}, {'version': 7},
            {'digest': 'a' * 63}, {'digest': 'sha256v2:' + 'a' * 64}, {'digest': 'G' * 64},
            {'when_to_use': 1}, {'type': 'unknown'}, {'withdrawn': True},
            {'withdrawn': {'reason': 'why', 'at': '2026-02-30'}},
            {'withdrawn': {'reason': '', 'at': '2026-01-01'}},
            {'withdrawn': {'reason': 'why', 'at': '20261017'}},
            {'withdrawn': {'reason': 'why', 'at': '2026-01-01', 'extra': True}},
            {'source': {'kind': 'hosted', 'path': 'skills/another'}},
            {'source': {'kind': 'hosted', 'path': '../demo'}}, {'source': {}},
            {'title': ''}, {'title': 7}, {'title': 'Two\nlines'}, {'title': ' Padded'},
            {'pitch': ''}, {'pitch': 7}, {'pitch': 'Two\nlines'}, {'needs': ' Padded'}, {'mark': 3},
        ]
        for changes in mutations:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                builder.validate_entry({**self.entry, **changes}, {'search', 'writing'})
        for key in self.entry:
            row = dict(self.entry)
            del row[key]
            if key != 'when_to_use':
                with self.subTest(missing=key), self.assertRaises(ValueError):
                    builder.validate_entry(row, {'search'})

    def test_category_and_entry_uniqueness(self):
        for rows in ([], [{'id': 'search', 'label': 'Search'}] * 2, [{'id': 'bad id', 'label': 'Search'}]):
            self.write('categories.json', {'schema_version': 1, 'categories': rows})
            with self.assertRaises(ValueError):
                builder.load_hub(self.root)
        self.write('categories.json', {'schema_version': 1, 'categories': [{'id': 'search', 'label': 'Search'}]})
        self.write('entries/duplicate.json', self.entry)
        with self.assertRaises(ValueError):
            builder.load_hub(self.root)

        (self.root / 'entries/duplicate.json').unlink()
        (self.root / 'entries/demo.json').rename(self.root / 'entries/wrong.json')
        with self.assertRaisesRegex(ValueError, 'filename'):
            builder.load_hub(self.root)

    def test_connector_metadata_refresh_validation_and_legacy_projection(self):
        manifest = self.root / 'skills/demo/SKILL.md'
        manifest.write_text('---\nversion: v2\nicon: ui/icon.svg\ncontributes:\n'
                            '  - {id: slack, provides: place, destination: "vendor:Slack"}\n'
                            '  - {id: mic, provides: stt, destination: "vendor:Speech"}\n---\n', encoding='utf-8')
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        entry = builder.read_json(self.root / 'entries/demo.json')
        self.assertEqual((entry['icon'], entry['connects']), ('ui/icon.svg', ['Slack']))
        builder.validate_entry(entry, {'search'})
        catalog = builder.build_catalog(self.root)
        self.assertEqual(catalog['schema_version'], 1)
        self.assertEqual(catalog['skills'][0]['connects'], ['Slack'])
        for changes in ({'icon': '../bad.svg'}, {'icon': 'https://bad/icon.svg'},
                        {'connects': 'Slack'}, {'connects': ['Slack', 'Slack']}, {'connects': [None]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                builder.validate_entry({**entry, **changes}, {'search'})
        self.write('entries/demo.json', {**entry, 'connects': ['Other']})
        with self.assertRaisesRegex(ValueError, 'must derive'):
            builder.build_catalog(self.root)
        # An old publisher may omit the new keys; consumers still get derived facts.
        self.write('entries/demo.json', {k: v for k, v in entry.items() if k not in {'connects', 'icon'}})
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['connects'], ['Slack'])
        manifest.write_text('---\nversion: v3\n---\n', encoding='utf-8')
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        self.assertNotIn('connects', builder.read_json(self.root / 'entries/demo.json'))
        self.assertNotIn('icon', builder.build_catalog(self.root)['skills'][0])

    def test_title_derives_from_the_manifest_into_entries_and_v1_rows(self):
        manifest = self.root / 'skills/demo/SKILL.md'
        manifest.write_text('---\nversion: v2\ntitle: Demo tools\n---\nBody\n', encoding='utf-8')
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        entry = builder.read_json(self.root / 'entries/demo.json')
        self.assertEqual(entry['title'], 'Demo tools')
        builder.validate_entry(entry, {'search'})
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['title'], 'Demo tools')
        # The entry's title is the catalog's own wording: it may differ, and a refresh keeps it.
        worded = {**entry, 'title': 'Something else', 'pitch': 'Does a thing', 'needs': '', 'mark': ''}
        self.write('entries/demo.json', worded)
        builder.validate_entry(worded, {'search'})
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['title'], 'Demo tools')
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        self.assertEqual(builder.read_json(self.root / 'entries/demo.json')['title'], 'Something else')
        self.assertEqual(builder.read_json(self.root / 'entries/demo.json')['pitch'], 'Does a thing')
        # An entry may omit the field; the manifest still names the v1 row.
        self.write('entries/demo.json', {k: v for k, v in entry.items() if k != 'title'})
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['title'], 'Demo tools')
        manifest.write_text('---\nversion: v3\n---\nBody\n', encoding='utf-8')
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        self.assertNotIn('title', builder.read_json(self.root / 'entries/demo.json'))
        self.assertNotIn('title', builder.build_catalog(self.root)['skills'][0])

        # A valid editorial title does not make a numeric manifest title valid for v1.
        manifest.write_text('---\nversion: v3\ntitle: 2026\n---\nBody\n', encoding='utf-8')
        self.write('entries/demo.json', {**worded, 'version': 'v3', 'digest': payload_digest(manifest.parent)})
        self.assertEqual(builder.load_hub(self.root)[1]['demo']['title'], 'Something else')
        with self.assertRaisesRegex(ValueError, 'demo: v1 title: must be a non-empty string'):
            builder.build_catalog(self.root)

    def test_endorsements_bind_exact_release_and_recommendations_are_boolean(self):
        endorsement = {'name': 'demo', 'digest': self.entry['digest'], 'recommended': True}
        def write(rows, maintainer='razzant'):
            self.write('official.json', {'schema_version': 1, 'maintainer': maintainer, 'endorsements': rows})
        write([endorsement])
        builder.build_catalog(self.root)
        for rows in ([endorsement] * 2, [{**endorsement, 'name': 'missing'}],
                     [{**endorsement, 'digest': '0' * 64}], [{**endorsement, 'recommended': 1}]):
            write(rows)
            with self.assertRaises(ValueError):
                builder.build_catalog(self.root)
        write([], 'different')
        with self.assertRaises(ValueError):
            builder.build_catalog(self.root)

    def test_payload_change_requires_digest_and_manifest_version_agrees(self):
        builder.main([], root=self.root)
        before = (self.root / 'catalog.json').read_bytes()
        payload = self.root / 'skills/demo/asset.bin'
        payload.write_bytes(b'\x00inert asset\xff')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(builder.main([], root=self.root), 1)
        self.assertEqual((self.root / 'catalog.json').read_bytes(), before)
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(builder.main(['--digest', 'demo'], root=self.root), 0)
        self.entry['digest'] = printed.getvalue().strip()
        self.write('entries/demo.json', self.entry)
        self.assertEqual(builder.main([], root=self.root), 0)
        self.entry['version'] = 'different'
        self.write('entries/demo.json', self.entry)
        with self.assertRaisesRegex(ValueError, 'version'):
            builder.build_catalog(self.root)

    def test_hosted_path_missing_and_escape(self):
        directory = self.root / 'skills/demo'
        directory.rename(self.root / 'hidden')
        with self.assertRaisesRegex(ValueError, 'hosted path'):
            builder.build_catalog(self.root)
        directory.symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'hosted path'):
            builder.build_catalog(self.root)

    def test_withdrawn_and_left_source_retain_legacy_delivery(self):
        self.entry['withdrawn'] = {'reason': 'Use another release', 'at': '2026-10-17'}
        self.write('entries/demo.json', self.entry)
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['slug'], 'demo')
        self.add('other')
        (self.root / 'entries/demo.json').unlink()
        self.assertEqual([r['slug'] for r in builder.build_catalog(self.root)['skills']], ['demo', 'other'])

    def test_per_version_withdrawals_remain_in_v2_entries_and_leave_v1_unchanged(self):
        self.assertEqual(builder.main([], root=self.root), 0)
        before = (self.root / 'catalog.json').read_bytes()
        releases = [{'digest': 'a' * 64, 'version': 'nightly red', 'reason': 'Incorrect results'},
                    {'digest': 'b' * 64, 'version': '', 'reason': 'Release label unknown'}]
        self.entry['withdrawn_releases'] = releases
        self.write('entries/demo.json', self.entry)
        self.assertEqual(builder.main([], root=self.root), 0)
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        self.assertEqual(builder.load_hub(self.root)[1]['demo']['withdrawn_releases'], releases)
        self.assertEqual(builder.read_json(self.root / 'entries/demo.json')['withdrawn_releases'], releases)
        self.assertEqual((self.root / 'catalog.json').read_bytes(), before)
        self.assertEqual(builder.main(['--check'], root=self.root), 0)

    def test_per_version_withdrawals_reject_invalid_digests_reasons_and_current_release(self):
        release = {'digest': 'a' * 64, 'version': 'v1', 'reason': 'Incorrect results'}
        for valid in ([], [release]):
            builder.validate_entry({**self.entry, 'withdrawn_releases': valid}, {'search'})
        malformed = [None, {}, '', [None], [release, release],
                     [{**release, 'digest': self.entry['digest']}]]
        for changes in ({'digest': 'A' * 64}, {'digest': 'a' * 63}, {'digest': 'g' * 64}, {'digest': 1},
                        {'version': 1}, {'reason': ''}, {'reason': ' \n\t'}, {'reason': None}, {'extra': 'unexpected'}):
            malformed.append([{**release, **changes}])
        malformed.extend([{k: v for k, v in release.items() if k != missing}] for missing in release)
        for releases in malformed:
            with self.subTest(releases=releases), self.assertRaises(ValueError):
                builder.validate_entry({**self.entry, 'withdrawn_releases': releases}, {'search'})

    def test_git_schema_exact_pin_and_digest_verification(self):
        source = {'kind': 'git', 'repo': 'https://github.com/author/repo', 'path': '', 'commit': 'a' * 40}
        self.entry['source'] = source
        builder.validate_entry(self.entry, {'search'})
        for changes in ({'commit': 'main'}, {'commit': 'a' * 39}, {'path': '/root'}, {'path': '../x'},
                        {'repo': 'https://secret@github.com/a/b'}, {'repo': 'file:///tmp/repo'}, {'path': 'a\\b'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                builder.validate_entry({**self.entry, 'source': {**source, **changes}}, {'search'})
        self.write('entries/demo.json', self.entry)
        # A pointer still checks fetched bytes; its old raw payload remains a v1 row.
        local = self.root / 'skills/demo'
        with patch.object(builder, 'source_directory', return_value=contextlib.nullcontext(local)):
            self.assertEqual(builder.build_catalog(self.root)['skills'][0]['slug'], 'demo')
        # With the same pinned release and no local payload, only v2 lists the skill.
        checkout = local.rename(self.root / 'checkout')
        with patch.object(builder, 'source_directory', return_value=contextlib.nullcontext(checkout)):
            self.assertIn('demo', builder.load_hub(self.root)[1])
            self.assertEqual(builder.build_catalog(self.root)['skills'], [])
            self.entry['digest'] = '0' * 64
            self.write('entries/demo.json', self.entry)
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                builder.build_catalog(self.root)

    def test_git_fetch_resolves_exact_commit_confines_path_and_releases_checkout(self):
        upstream = self.root / 'upstream'
        upstream.mkdir()
        def git(*args):
            return builder.run_git(['-c', 'user.name=Test', '-c', 'user.email=test@example.test', *args], upstream)
        git('init', '-q', '-b', 'main')
        (upstream / 'SKILL.md').write_text('original', encoding='utf-8')
        git('add', '.')
        git('commit', '-qm', 'first')
        commit = git('rev-parse', 'HEAD')
        (upstream / 'SKILL.md').write_text('later', encoding='utf-8')
        git('commit', '-qam', 'second')
        # The production schema requires HTTPS. Only this isolated transport test uses a local repo.
        entry = {**self.entry, 'source': {'kind': 'git', 'repo': str(upstream), 'path': '', 'commit': commit}}
        with builder.source_directory(self.root, entry) as checkout:
            self.assertEqual((checkout / 'SKILL.md').read_text(encoding='utf-8'), 'original')
        self.assertFalse(checkout.exists())
        with patch.object(builder, 'run_git', side_effect=['', '', commit, '']), \
                self.assertRaisesRegex(ValueError, '^digest mismatch$'), builder.source_directory(self.root, entry):
            raise ValueError('digest mismatch')  # what a caller finds wrong keeps its own words
        entry['source']['path'] = 'missing'
        with self.assertRaisesRegex(ValueError, f'^demo at {commit[:12]}: .*path missing'):
            with builder.source_directory(self.root, entry):
                self.fail('missing path accepted')
        with patch.object(builder, 'run_git', side_effect=['', '', '0' * 40]), \
                self.assertRaisesRegex(ValueError, f'^demo at {commit[:12]}: .*different commit'):
            with builder.source_directory(self.root, entry):
                self.fail('wrong commit accepted')
        entry['source']['commit'] = 'f' * 40
        self.write('entries/demo.json', entry)
        self.assertRegex(self.refused('--refresh', 'demo'), r'demo at f{12}: git fetch .*commit$')

    def refused(self, *argv):
        """The error of a CLI run that fails, prints nothing else and leaves the hub's files as they were."""
        def files():
            return {path: path.read_bytes() for path in [*self.root.glob('*.json'), *self.root.glob('entries/*')]}
        before, out, err = files(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(builder.main(argv, root=self.root), 1)
        self.assertEqual((out.getvalue(), files()), ('', before))
        return err.getvalue()

    def test_git_reason_finds_the_cause_anywhere_in_stderr_and_leaves_the_rest_unknown(self):
        access = "fatal: unable to access 'https://hub.invalid/author/repo/': "
        for stderr, reason in (
                ('fatal: remote error: upload-pack: not our ref ' + 'f' * 40 +
                 '\nfatal: the remote end hung up unexpectedly', 'commit$'),
                ('error: Server does not allow request for unadvertised object ' + 'f' * 40, 'commit$'),
                ("fatal: couldn't find remote ref 'refs/heads/gone'", 'branch'),
                ('error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n'
                 'fatal: early EOF', 'HTTP 502'),
                (access + 'The requested URL returned error: 403', 'HTTP 403'),
                ("fatal: rate limited by 'https://hub.invalid/author/repo/', please try again later", 'HTTP 429'),
                ("fatal: repository 'https://hub.invalid/author/repo/' not found", 'not found'),
                ("fatal: could not read Username for 'https://hub.invalid': terminal prompts disabled", 'login'),
                (access + 'Could not resolve host: hub.invalid', 'resolve host'),
                (access + 'SSL certificate problem: self signed certificate', 'certificate'),
                (access + "SSL: no alternative certificate subject name matches target host name 'hub.invalid'",
                 'certificate'),
                (access + 'error setting certificate verify locations:  CAfile: /etc/ssl/ca.crt CApath: none',
                 'certificate'),
                (access + 'server certificate verification failed. CAfile: none CRLfile: none', 'certificate'),
                (access + 'server verification failed: certificate signer not trusted.', 'certificate'),
                (access + 'OpenSSL/3.0.13: error:0A000086:SSL routines::certificate verify failed', 'certificate'),
                (access + 'Failed to connect to certificates.example.org port 443 after 75 ms: '
                          "Couldn't connect to server", 'connection'),
                (access + 'OpenSSL SSL_read: SSL_ERROR_SYSCALL, errno 104', 'connection'),
                (access + 'OpenSSL/3.0.13: error:0A00010B:SSL routines::wrong version number', 'connection'),
                (access + 'GnuTLS recv error (-54): Error in the pull function.', 'connection'),
                ('error: RPC failed; curl 18 transfer closed with 168700 bytes remaining to read\n'
                 'fatal: protocol error: bad pack header', 'connection'),
                ('fatal: the remote end hung up unexpectedly', 'connection'),
                ('fatal: Server does not support shallow clients\nfatal: the remote end hung up unexpectedly', '^$'),
                # The server's text, a URL, a file path and digits of another script are no reason.
                ('remote: not our ref\nfatal: remote error: try later', '^$'),
                ("fatal: unable to access 'https://hub.invalid/it's not our ref/': URL rejected", '^$'),
                (access + 'error adding trust anchors from file: /etc/ssl/ca.crt', '^$'),
                ('error: RPC failed; HTTP \u0665\u0660\u0662 curl 22', '^$'),
                ('', '^$')):
            with self.subTest(stderr=stderr):
                self.assertRegex(builder.git_reason(stderr.encode()), reason)

    def test_git_errors_name_the_step_and_never_repeat_stderr_arguments_or_an_unchecked_pin(self):
        token = 'synthetic-token'
        url = f'https://user:{token}@hub.invalid/author/repo'
        def failing(stderr):
            """No git runs: `init` works and any other command exits 128 with this stderr."""
            def popen(args, **_options):
                process = MagicMock(returncode=0 if 'init' in args else 128)
                process.__enter__.return_value = process
                process.communicate.return_value = b'', stderr.encode()
                return process
            return patch.object(subprocess, 'Popen', side_effect=popen)
        unknown = failing(f'remote: {token}\nfatal: remote error: {token} {url}')
        absent = patch.object(subprocess, 'Popen', side_effect=FileNotFoundError(2, token, url))
        # --digest and --refresh read an entry before validation, which would refuse these URLs and commits.
        for argv, repo, commit, git, expected in (
                ([], 'https://hub.invalid/author/repo', 'f' * 40,
                 failing(f'error: RPC failed; HTTP 502 {url}\nfatal: expected flush'),
                 r'demo at f{12}: git fetch .*128.*HTTP 502'),
                (['--digest', 'demo'], url, token, unknown,
                 r'demo: git fetch .*128.* git init .* git fetch --depth=1 .* git rev-parse FETCH_HEAD .*'
                 r' git checkout --detach FETCH_HEAD .*entries/demo\.json'),
                (['--refresh', 'demo'], url, token, absent, r'demo: git init .*errno 2'),
                (['--refresh', 'demo'], url, token, patch.object(subprocess, 'Popen', side_effect=OSError(token)),
                 r'demo: git init .*no error number'),
                # As text this number would look like a valid pin.
                (['--digest', 'demo'], url, int('1' * 40),
                 patch.object(subprocess, 'Popen', side_effect=AssertionError('git ran')),
                 r'demo: source\.commit must ')):
            with self.subTest(argv=argv), git:
                self.entry['source'] = {'kind': 'git', 'repo': repo, 'path': '', 'commit': commit}
                self.write('entries/demo.json', self.entry)
                error = self.refused(*argv)
                self.assertRegex(error, expected)
                self.assertNotRegex(error, 'synthetic|hub.invalid')
        with unknown as popen, self.assertRaisesRegex(ValueError, '^git push .*128') as push:
            sync_mirror.git(self.root, [*sync_mirror.AUTHOR, 'push', url, 'HEAD:refs/heads/main'], token)
        self.assertNotRegex(str(push.exception), 'synthetic|hub.invalid')
        self.assertEqual(popen.call_args.kwargs['env']['LC_ALL'], 'C')  # git_reason knows untranslated messages only

    @unittest.skipUnless(os.name == 'posix', 'the deadline kills a POSIX process group')
    def test_git_deadline_names_the_command_and_ends_its_transport_helpers(self):
        communicate, output = subprocess.Popen.communicate, []
        def deadline(process, timeout=None):
            if timeout is None:
                return output.extend(communicate(process))  # returns once no helper holds git's pipes
            process.stdout.readline()  # the helper runs now, however slow this machine is
            raise subprocess.TimeoutExpired(process.args, timeout)
        with patch.object(subprocess.Popen, 'communicate', deadline), \
                self.assertRaisesRegex(ValueError, '^git hang .*120') as error:
            self.git('-c', 'alias.hang=!(echo ready; sleep 5; echo alive) & wait', 'hang')
        self.assertNotIn('alias', str(error.exception))
        self.assertEqual(output[0], b'')  # no helper lived on to say "alive"

    def test_refresh_copies_raw_declaration_version_and_digest_without_renewing_endorsements(self):
        self.write('official.json', {'schema_version': 1, 'maintainer': 'razzant',
                                    'endorsements': [{'name': 'demo', 'digest': self.entry['digest']}]})
        pinned = (self.root / 'official.json').read_bytes()
        manifest = self.root / 'skills/demo/SKILL.md'
        manifest.write_text('---\nversion: v2\ndependencies:\n  manual: ["Install café"]\n---\nBody', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'raw manifest declaration'):
            builder.build_catalog(self.root)
        self.assertEqual(builder.main(['--refresh', 'demo'], root=self.root), 0)
        refreshed = builder.read_json(self.root / 'entries/demo.json')
        self.assertEqual(refreshed['install_specs'], {'manual': ['Install café']})
        self.assertEqual(refreshed['version'], 'v2')
        self.assertEqual(refreshed['digest'], payload_digest(manifest.parent))
        self.assertEqual((self.root / 'official.json').read_bytes(), pinned)
        with self.assertRaisesRegex(ValueError, 'endorsed release'):
            builder.build_catalog(self.root)
        self.write('official.json', {'schema_version': 1, 'maintainer': 'razzant', 'endorsements': []})
        self.assertEqual(builder.build_catalog(self.root)['skills'][0]['install_specs'], refreshed['install_specs'])
        manifest.write_text('body without dependencies', encoding='utf-8')
        builder.main(['--refresh', 'demo'], root=self.root)
        self.assertNotIn('install_specs', builder.read_json(self.root / 'entries/demo.json'))
        builder.build_catalog(self.root)

    def legacy_change(self):
        manifest = self.root / 'skills/demo/SKILL.md'
        manifest.write_text('---\nversion: v2\ndependencies:\n  manual: ["Install café"]\n---\nBody', encoding='utf-8')
        self.write('catalog.json', {'schema_version': 1, 'skills': [builder.catalog_row(manifest.parent)]})
        return {'catalog.json', 'skills/demo/SKILL.md'}

    def git(self, *args):
        return builder.run_git(['-c', 'user.name=Test', '-c', 'user.email=test@example.test', *args], self.root)

    def test_legacy_pr_refreshes_unchanged_entry_before_validation(self):
        builder.main([], root=self.root)
        self.git('init', '-q', '-b', 'main')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        base = self.git('rev-parse', 'HEAD')
        paths = self.legacy_change()
        self.git('commit', '-qam', 'legacy publisher')
        event = {'pull_request': {'base': {'sha': base}, 'head': {'sha': self.git('rev-parse', 'HEAD')}}}
        self.assertEqual(ci_checks.changed_paths(self.root, event), paths)
        with self.assertRaisesRegex(ValueError, 'raw manifest declaration'):
            builder.build_catalog(self.root)
        ci_checks.prepare(self.root, 'pull_request', event)
        refreshed = builder.read_json(self.root / 'entries/demo.json')
        self.assertEqual(refreshed['version'], 'v2')
        self.assertEqual(refreshed['install_specs'], {'manual': ['Install café']})
        self.assertEqual(refreshed['digest'], payload_digest(self.root / 'skills/demo'))
        self.assertEqual(refreshed['description'], self.entry['description'])
        self.assertEqual(builder.main([], root=self.root), 0)
        self.assertEqual(builder.main(['--check'], root=self.root), 0)

    def test_legacy_refresh_does_not_repair_canonical_prs_or_git_pointers(self):
        paths = self.legacy_change()
        before = (self.root / 'entries/demo.json').read_bytes()
        for changes in (paths | {'entries/demo.json'}, paths - {'catalog.json'}, {'catalog.json'}, set()):
            with self.subTest(paths=changes):
                self.assertEqual(builder.refresh_legacy_entries(self.root, changes), [])
                self.assertEqual((self.root / 'entries/demo.json').read_bytes(), before)
                with self.assertRaises(ValueError):
                    builder.build_catalog(self.root)
        self.entry['source'] = {'kind': 'git', 'repo': 'https://github.com/author/repo', 'path': '', 'commit': 'a' * 40}
        self.write('entries/demo.json', self.entry)
        with patch.object(builder, 'source_directory') as source:
            self.assertEqual(builder.refresh_legacy_entries(self.root, paths), [])
            self.assertEqual(builder.refresh_legacy_entries(self.root), [])
        source.assert_not_called()

    def test_legacy_official_change_still_requires_exact_reendorsement(self):
        self.write('official.json', {'schema_version': 1, 'maintainer': 'razzant',
                                    'endorsements': [{'name': 'demo', 'digest': self.entry['digest']}]})
        before = (self.root / 'official.json').read_bytes()
        paths = self.legacy_change()
        self.assertEqual(builder.refresh_legacy_entries(self.root, paths), ['entries/demo.json'])
        self.assertEqual((self.root / 'official.json').read_bytes(), before)
        with self.assertRaisesRegex(ValueError, 'mismatched endorsed release'):
            builder.build_catalog(self.root)
        refreshed = builder.read_json(self.root / 'entries/demo.json')
        self.write('official.json', {'schema_version': 1, 'maintainer': 'razzant',
                                    'endorsements': [{'name': 'demo', 'digest': refreshed['digest']}]})
        builder.build_catalog(self.root)

    def test_post_merge_publication_commits_refreshed_entry_and_catalog_together(self):
        builder.main([], root=self.root)
        self.git('init', '-q', '-b', 'main')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        self.legacy_change()
        self.git('commit', '-qam', 'merge legacy publisher')
        pushes = []
        def transport(root, args, token=None):
            if args[0] == 'push':
                pushes.append((args, token))
                return ''
            return builder.run_git(args, root)
        with patch.object(sync_mirror, 'git', side_effect=transport):
            sync_mirror.sync(self.root, 'synthetic-repo', 'synthetic-mirror')
            published = self.git('rev-parse', 'HEAD')
            self.assertEqual(self.git('diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD').splitlines(),
                             ['catalog.json', 'entries/demo.json'])
            self.assertEqual(builder.read_json(self.root / 'entries/demo.json')['version'], 'v2')
            self.assertEqual(builder.main(['--check'], root=self.root), 0)
            self.assertEqual(self.git('status', '--porcelain'), '')
            sync_mirror.sync(self.root, 'synthetic-repo', 'synthetic-mirror')
            self.assertEqual(self.git('rev-parse', 'HEAD'), published)
        self.assertEqual([token for _args, token in pushes], ['synthetic-repo', 'synthetic-mirror', 'synthetic-mirror'])

    def test_legacy_pin_tracks_committed_payload_and_survives_generated_commits(self):
        def git(*args):
            return builder.run_git(['-c', 'user.name=Test', '-c', 'user.email=test@example.test', *args], self.root)
        git('init', '-q', '-b', 'main')
        git('add', '.')
        git('commit', '-qm', 'initial payload')
        first = git('rev-parse', 'HEAD')
        self.assertTrue(builder.legacy_raw_base(self.root).endswith('/' + first))
        builder.main([], root=self.root)
        before = (self.root / 'catalog.json').read_bytes()
        git('add', 'catalog.json')
        git('commit', '-qm', 'generated catalog')
        self.assertEqual(builder.json_bytes(builder.build_catalog(self.root)), before)
        self.entry['description'] = 'New card text'
        self.write('entries/demo.json', self.entry)
        git('commit', '-qam', 'metadata update')
        self.assertTrue(builder.legacy_raw_base(self.root).endswith('/' + first))
        (self.root / 'skills/demo/asset.txt').write_text('new', encoding='utf-8')
        self.assertTrue(builder.legacy_raw_base(self.root).endswith('/main'))
        builder.main(['--refresh', 'demo'], root=self.root)
        git('add', 'skills', 'entries')
        git('commit', '-qm', 'new payload')
        latest = git('rev-parse', 'HEAD')
        self.assertNotEqual(first, latest)
        self.assertTrue(builder.build_catalog(self.root)['raw_base_url'].endswith('/' + latest))


class ReleaseIdentityTests(unittest.TestCase):
    def test_all_fifty_v1_rows_keep_every_original_key(self):
        original = json.loads(builder.run_git(['show', '6d604c9:catalog.json'], ROOT))
        previous = {row['slug']: row for row in original['skills']}
        generated = builder.build_catalog(ROOT)
        current = {row['slug']: row for row in generated['skills']}
        self.assertEqual(len(previous), 50)
        self.assertTrue(set(previous) <= set(current))
        self.assertTrue(original.keys() <= generated.keys())
        for name, row in previous.items():
            with self.subTest(skill=name):
                self.assertTrue(row.keys() <= current[name].keys())
                self.assertNotIn('withdrawn_releases', current[name])

    def test_walk_notes_cache_assets_declared_entries_and_dependency_identity(self):
        with tempfile.TemporaryDirectory(prefix='hub-digest-') as tmp:
            root = Path(tmp) / 'payload'
            root.mkdir()
            alias = Path(tmp) / 'linked-payload'
            alias.symlink_to(root, target_is_directory=True)
            (root / 'SKILL.md').write_text('payload', encoding='utf-8')
            initial = payload_digest(root)
            for name in PER_INSTALL_NOTE_FILENAMES:
                (root / name).write_text('machine note', encoding='utf-8')
            (root / '__pycache__').mkdir()
            (root / '__pycache__/ignored.pyc').write_bytes(b'cache')
            self.assertEqual(payload_digest(root), initial)
            (root / 'nested').mkdir()
            (root / 'nested/.clawhub.json').write_text('payload note', encoding='utf-8')
            self.assertNotEqual(payload_digest(root), initial)
            (root / 'data.wasm').write_bytes(b'\0asset')
            (root / '.env.example').write_text('example', encoding='utf-8')
            for directory in (root, alias):
                with self.subTest(directory=directory.name):
                    resolved = directory.resolve()
                    names = [p.relative_to(resolved).as_posix() for p in payload_files(directory)]
                    self.assertEqual(names, ['.env.example', 'SKILL.md', 'data.wasm', 'nested/.clawhub.json'])
                    self.assertIn('__pycache__/ignored.pyc', [p.relative_to(resolved).as_posix() for p in payload_files(
                        directory, manifest_entry='__pycache__/ignored.pyc')])
            base = payload_digest(root)
            (root / '.clawhub.json').write_text(json.dumps({'install_specs': {
                'raw': [{'kind': 'brew', 'package': 'x'}]}}), encoding='utf-8')
            # Manual declarations are part of the release too; nothing is normalized away.
            self.assertNotEqual(payload_digest(root), base)
            (root / '.env').write_text('synthetic', encoding='utf-8')
            with self.assertRaises(ValueError):
                payload_digest(root)

    def test_exact_raw_recipe_sorting_and_sidecar_precedence(self):
        with tempfile.TemporaryDirectory(prefix='hub-raw-digest-') as tmp:
            root = Path(tmp)
            (root / 'a').mkdir()
            (root / 'a/z.txt').write_text('nested', encoding='utf-8')
            (root / 'a.txt').write_text('sibling', encoding='utf-8')
            front = {'install_specs': [], 'install': {'manual': 'café'}, 'dependencies': ['ignored']}
            (root / 'SKILL.md').write_text('\ufeff' + json.dumps(front), encoding='utf-8')
            self.assertEqual(release_declaration(root), front['install'])
            expected = hashlib.sha256(DIGEST_DOMAIN)
            for path in sorted(('SKILL.md', 'a.txt', 'a/z.txt')):
                expected.update(path.encode() + b'\0' + hashlib.sha256((root / path).read_bytes()).digest())
            expected.update(b'\0install_specs\0' + hashlib.sha256(
                declaration_json(front['install']).encode()).hexdigest().encode())
            self.assertEqual(payload_digest(root), expected.hexdigest())
            for key in ('raw', 'auto'):
                for name in ('.clawhub.json', '.ouroboroshub.json'):
                    (root / name).write_text(json.dumps({'install_specs': {key: name}}), encoding='utf-8')
                    self.assertEqual(release_declaration(root), name)
                (root / '.ouroboroshub.json').unlink()
            (root / '.clawhub.json').write_text('{invalid', encoding='utf-8')
            self.assertEqual(release_declaration(root), front['install'])
            self.assertIsNone(manifest_declaration({'install_specs': {}, 'install': '', 'dependencies': None}))
            (root / 'SKILL.md').rename(root / 'skill.json')
            self.assertEqual(release_declaration(root), front['install'])

    def test_core_digest_check_skips_without_an_explicit_checkout(self):
        with patch.dict(os.environ), patch.object(subprocess, 'run') as run:
            os.environ.pop('OUROBOROS_IDENTITY_CORE_ROOT', None)
            with self.assertRaisesRegex(unittest.SkipTest, 'OUROBOROS_IDENTITY_CORE_ROOT'):
                self.test_all_hosted_releases_match_core_read_only()
            run.assert_not_called()

    def test_all_hosted_releases_match_core_read_only(self):
        configured = os.environ.get('OUROBOROS_IDENTITY_CORE_ROOT', '').strip()
        if not configured:
            self.skipTest('set OUROBOROS_IDENTITY_CORE_ROOT for the cross-repository digest check')
        core = Path(configured).resolve()
        rows = [builder.read_json(path) for path in sorted((ROOT / 'entries').glob('*.json'))]
        cases = [{'path': str(ROOT / r['source']['path']),
                  'front': builder.read_manifest(ROOT / r['source']['path'])} for r in rows if r['source']['kind'] == 'hosted']
        code = '''import json,sys
from pathlib import Path
from ouroboros.skill_identity import payload_digest
cases=json.load(sys.stdin)
print(json.dumps([payload_digest(Path(c['path']), manifest_entry=c['front'].get('entry',''),
    manifest_scripts=c['front'].get('scripts')) for c in cases]))
'''
        with tempfile.TemporaryDirectory(prefix='hub-core-identity-') as tmp:
            env = {'PATH': os.environ.get('PATH', ''), 'HOME': tmp, 'PYTHONPATH': str(core),
                   'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1',
                   'OUROBOROS_APP_ROOT': tmp, 'OUROBOROS_DATA_DIR': tmp + '/data',
                   'OUROBOROS_REPO_DIR': tmp + '/repo', 'OUROBOROS_SETTINGS_PATH': tmp + '/settings.json'}
            run = subprocess.run([sys.executable, '-B', '-c', code], input=json.dumps(cases),
                                 text=True, encoding='utf-8', capture_output=True, cwd=tmp, env=env, timeout=90)
        self.assertEqual(run.returncode, 0, run.stderr)
        expected = json.loads(run.stdout.strip().splitlines()[-1])
        actual = [payload_digest(Path(c['path']), manifest_entry=c['front'].get('entry', ''),
                  manifest_scripts=c['front'].get('scripts')) for c in cases]
        self.assertEqual(actual, expected)
        self.assertEqual(actual, [r['digest'] for r in rows if r['source']['kind'] == 'hosted'])

    def test_initial_membership_ownership_categories_and_official_split(self):
        membership = builder.read_json(ROOT / 'tests/fixtures/initial_membership.json')
        hub, entries, official = builder.load_hub(ROOT)
        self.assertEqual(len(membership), 50)
        self.assertTrue(set(membership) <= set(entries))
        for name, facts in membership.items():
            self.assertEqual(entries[name]['owner'], facts['owner'])
        categories = builder.read_json(ROOT / 'categories.json')['categories']
        self.assertEqual(len(categories), 12)
        expected = set('a2a adaptive-code-review anti-slop cache_efficiency_snapshot calendar chrome_browser '
                       'claudexor_quotas confluence context-lens duckduckgo email email-presence github '
                       'google-workspace keenable memory-atlas office_reader perplexity provider_keys slack-bridge '
                       'table_tools telegram-bot pdf_tools word_tools amberkeep'.split())
        self.assertEqual({r['name'] for r in official['endorsements']}, expected)
        self.assertEqual({r['name'] for r in official['endorsements'] if r.get('recommended')},
                         set('duckduckgo pdf_tools word_tools anti-slop memory-atlas chrome_browser '
                             'keenable office_reader table_tools'.split()))
        generated = builder.build_catalog(ROOT)
        # V1 lists locally deliverable payloads, including copies retained after a v2 change.
        local_slugs = {p.parent.name for p in (ROOT / 'skills').glob('*/SKILL.md') if p.is_file()}
        self.assertEqual({r['slug'] for r in generated['skills']}, local_slugs)
        for entry in entries.values():
            with builder.source_directory(ROOT, entry) as directory:
                self.assertEqual(declaration_json(entry.get('install_specs')),
                                 declaration_json(manifest_declaration(builder.read_manifest(directory))))


def place_contributions(manifest):
    return [row for row in manifest.get("contributes") or [] if isinstance(row, dict) and row.get("provides") == "place"]


# Every hosted payload that contributes a place is a connector: a new one cannot skip the checks below.
CONNECTORS = sorted(directory.name for directory in (ROOT / "skills").iterdir()
                    if (directory / "SKILL.md").is_file() and place_contributions(builder.read_manifest(directory)))
# Mirrors of the core contract, compared with a core checkout by the opt-in parity test below:
# ouroboros/places.py WAKE_FACTS, ouroboros/extension_ui_validation.py _validate_contribution (common and
# place keys) and ouroboros/icon_geometry.py (geometry and paint). The hub also refuses g and ellipse.
CORE_WAKE_FACTS = ("direct_message", "group_dm", "mention", "reply_to_me", "my_thread", "new_issue",
                   "new_pull_request", "review_requested", "assigned", "any_message", "from_bot")
CORE_SIGNAL = re.compile(r"signal\.[a-z0-9_-]{1,40}")  # ouroboros/places.py is_wake_signal
CORE_PLACE_KEYS = {"id", "label", "title", "icon", "order", "render",
                   "provides", "destination", "scope", "wakes", "source", "settings", "read_only", "facts"}
ICON_GEOMETRY = {"svg": {"viewBox", "width", "height"}, "path": {"d"}, "circle": {"cx", "cy", "r"},
                 "line": {"x1", "y1", "x2", "y2"}, "polyline": {"points"}, "polygon": {"points"},
                 "rect": {"x", "y", "width", "height", "rx", "ry"}}
ICON_PAINT = {"fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "fill-rule", "clip-rule"}
# Connectors whose plugin.py hands registration to a package module that builds tool names from an
# operation table. Reading plugin.py cannot see those names, so the hub records what plugin.register
# actually registers; their registration path imports only the standard library.
RECORDED_REGISTRATION = ("telegram-user-session",)


class RecordingApi:
    """Records the tool and route names a plugin registers; every other call does nothing."""

    def __init__(self, state_dir):
        self.state_dir, self.tools, self.routes = state_dir, set(), set()

    def get_state_dir(self):
        return self.state_dir

    def register_tool(self, name, *_args, **_kwargs):
        self.tools.add(name)

    def register_route(self, path, *_args, **_kwargs):
        self.routes.add(path)

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


def recorded_registration(directory):
    """Tool and route names from one plugin.register call, with the payload loaded as an isolated package."""
    package = "hub_connector_" + re.sub(r"\W", "_", directory.name)
    spec = importlib.util.spec_from_file_location(package, directory / "plugin.py",
                                                  submodule_search_locations=[str(directory)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[package] = module
    try:
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix="hub-connector-") as state:
            api = RecordingApi(state)
            module.register(api)
    finally:
        for key in [key for key in sys.modules if key == package or key.startswith(package + ".")]:
            del sys.modules[key]
    return api.tools, api.routes


def tool_prefix(names):
    """The `<service>_` prefix that dynamic registration tuples share, or None when the names share none."""
    heads = {name.partition("_")[0] for name in names}
    return heads.pop() + "_" if len(heads) == 1 and all("_" in name for name in names) else None


def plugin_calls(functions, paths):
    for path in paths:
        if path.is_file():
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    function = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                    if function in functions:
                        yield function, node
                elif isinstance(node, ast.Tuple):
                    yield "", node


def exported_names(directory, prefix):
    if directory.name in RECORDED_REGISTRATION:
        return recorded_registration(directory)[0]
    names = set()
    for function, node in plugin_calls({"tool", "register_tool", "register_json_tool"},
                                       [directory / "plugin.py", *directory.glob("lib/read_tools.py"),
                                        *directory.glob("lib/service.py")]):
        if function:
            index = 1 if function == "register_json_tool" else 0
            arg = node.args[index] if len(node.args) > index else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                names.add(arg.value)
        # Dynamic registration descriptors enumerate the same tool names.
        elif prefix and node.elts and isinstance(node.elts[0], ast.Constant):
            name = node.elts[0].value
            if isinstance(name, str) and name.startswith(prefix):
                names.add(name)
    return names


def registered_routes(directory):
    if directory.name in RECORDED_REGISTRATION:
        return recorded_registration(directory)[1]
    return {node.args[0].value for function, node in plugin_calls(
                {"register_route"}, [directory / "plugin.py", *sorted(directory.glob("lib/*.py"))])
            if function and node.args and isinstance(node.args[0], ast.Constant)}


def assert_target_selectors(target):
    # Core tool_effects._argument_names accepts nonblank strings; argument_value
    # traverses dotted mapping keys without restricting their case or spelling.
    assert isinstance(target, (str, list))
    for argument in ([target] if isinstance(target, str) else target):
        assert isinstance(argument, str) and argument.strip()


def place_wake_facts(place):
    """What a place may suggest as wakes, as the core decides it (extension_ui_validation._place_contribution): its own
    declared facts when it lists `facts`, each a core fact or a labelled core fact or signal; otherwise the core's."""
    if "facts" not in place:
        return set(CORE_WAKE_FACTS)
    assert isinstance(place["facts"], list), place
    declared = []
    for fact in place["facts"]:
        if isinstance(fact, dict):
            assert set(fact) == {"id", "label"}, fact
            assert fact["id"] in CORE_WAKE_FACTS or CORE_SIGNAL.fullmatch(str(fact["id"])), fact
            assert isinstance(fact["label"], str) and fact["label"].strip() and len(fact["label"]) <= 120, fact
            declared.append(fact["id"])
        else:
            assert isinstance(fact, str) and fact in CORE_WAKE_FACTS, fact
            declared.append(fact)
    assert len(declared) == len(set(declared)), declared
    return set(declared)


def assert_place_wakes(place):
    wakes = place["wakes"]
    assert isinstance(wakes, list) and set(wakes) <= place_wake_facts(place), place
    # The hub's publication convention, not the core's: the core keeps one of a repeated wake, a published place says
    # each once.
    assert len(wakes) == len(set(wakes)), place


@pytest.mark.parametrize("place", [
    {"wakes": ["direct_message", "mention"]},
    {"facts": ["mention", {"id": "signal.new_root", "label": "New top-level post"}], "wakes": ["mention", "signal.new_root"]},
    {"facts": [{"id": "direct_message", "label": "Mail addressed to you"}, "from_bot"], "wakes": ["direct_message"]},
    {"facts": [], "wakes": []},
])
def test_place_wakes_accept_core_facts_or_the_place_s_own_declared_facts(place):
    assert_place_wakes(place)


@pytest.mark.parametrize("place", [
    {"wakes": ["signal.new_root"]},                                             # a signal is declared before it wakes
    {"facts": ["mention"], "wakes": ["mention", "direct_message"]},             # the declared facts are the whole set
    {"facts": [{"id": "signal.New Root", "label": "x"}], "wakes": []},          # not a signal id
    {"facts": [{"id": "signal.new_root"}], "wakes": []},                         # a signal needs its label
    {"facts": [{"id": "signal.new_root", "label": " "}], "wakes": []},
    {"facts": ["signal.new_root"], "wakes": []},                                 # a bare name is a core fact only
    {"facts": ["mention", {"id": "mention", "label": "again"}], "wakes": []},    # ids are unique
    {"facts": "mention", "wakes": []},
])
def test_place_wakes_reject_what_the_core_refuses(place):
    with pytest.raises(AssertionError):
        assert_place_wakes(place)


def test_a_published_place_suggests_each_wake_once():
    # The core would accept the repetition and keep one; the hub refuses it in what it publishes.
    with pytest.raises(AssertionError):
        assert_place_wakes({"wakes": ["mention", "mention"]})
    assert_place_wakes({"wakes": ["mention"]})


@pytest.mark.parametrize("target", [
    "account_id", "replyToAddress", "values.replyToAddress", "body.X-Header",
    "items.0.id", ["account_id", "values.replyToAddress"],
])
def test_target_selectors_accept_core_argument_names(target):
    assert_target_selectors(target)


@pytest.mark.parametrize("target", [None, 7, {}, "", " \t\n", ["account_id", ""],
                                   ["account_id", " "], ["account_id", None], [["to"]]])
def test_target_selectors_reject_invalid_argument_names(target):
    with pytest.raises(AssertionError):
        assert_target_selectors(target)


@pytest.mark.parametrize("name", CONNECTORS)
def test_every_exported_tool_has_an_effect_and_destination(name):
    directory = ROOT / "skills" / name
    rows = builder.read_manifest(directory)["tools"]
    names = [row["name"] for row in rows]
    assert set(names) == exported_names(directory, tool_prefix(names))
    assert len(names) == len(set(names))
    for row in rows:
        assert row["effect"] in {"read", "message", "gesture", "write"}
        # A gesture acts on one message: the core fills that argument from the waking event. A change may name the one
        # message it edits or deletes, so the Host's Safety check is shown it.
        assert row.get("message") or row["effect"] != "gesture", row["name"]
        assert not row.get("message") or row["effect"] in {"gesture", "write"}, row["name"]
        assert_target_selectors(row["target"])


@pytest.mark.parametrize("name", CONNECTORS)
def test_place_contribution_meets_the_core_contract(name):
    directory = ROOT / "skills" / name
    manifest = builder.read_manifest(directory)
    places = place_contributions(manifest)
    assert len(places) == 1
    place = places[0]
    assert set(place) <= CORE_PLACE_KEYS
    service = place["destination"].removeprefix("vendor:")
    assert place["destination"].startswith("vendor:") and service.strip() and place["label"] == service
    assert place["scope"] == "account"
    assert_place_wakes(place)
    assert manifest["type"] == "extension"
    assert "presence" in manifest["permissions"] and "inject_chat" not in manifest["permissions"]
    if "source" in place:
        source = place["source"]
        assert set(source) <= {"route", "refresh_s"} and source["route"] in registered_routes(directory)
        assert type(source["refresh_s"]) is int and 15 <= source["refresh_s"] <= 3600


@pytest.mark.parametrize("name", CONNECTORS)
def test_connector_icon_is_bounded_monochrome_geometry(name):
    directory = ROOT / "skills" / name
    manifest = builder.read_manifest(directory)
    assert manifest["icon"] == place_contributions(manifest)[0]["icon"] == "ui/icon.svg"
    raw = (directory / "ui/icon.svg").read_bytes()
    # No comments, declarations or entities, and a small asset: what the core sanitizer accepts.
    assert len(raw) <= 8192 and b"<!" not in raw
    icon = ET.fromstring(raw)
    assert icon.tag.rsplit("}", 1)[-1] == "svg"
    assert icon.attrib["viewBox"] == "0 0 24 24" and "currentColor" in icon.attrib.values()
    for element in icon.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        # Geometry only: no script, style, link, image, use or event attribute can reach the host.
        assert tag in ICON_GEOMETRY and set(element.attrib) <= ICON_GEOMETRY[tag] | ICON_PAINT | {"transform"}
        assert all(element.attrib[key] in {"none", "currentColor"} for key in ("fill", "stroke") if key in element.attrib)
        assert not (element.text or "").strip() and not (element.tail or "").strip()


def test_connector_checks_cover_every_catalog_connector():
    _hub, entries, _official = builder.load_hub(ROOT)
    listed = {name for name, entry in entries.items() if entry["source"]["kind"] == "hosted" and entry.get("connects")}
    assert listed and listed <= set(CONNECTORS)


def test_recorded_registration_covers_only_connectors_and_sees_dynamic_tools():
    assert set(RECORDED_REGISTRATION) <= set(CONNECTORS)
    tools, routes = recorded_registration(ROOT / "skills" / "telegram-user-session")
    # The operation-table tools are absent from plugin.py; its retained legacy registrations are never called.
    assert {"tg_send_text", "tg_history", "tg_status", "tg_stage_asset"} <= tools
    assert not tools & {"send_text", "send_status", "action_status", "dossier_add"}
    assert "participant/status" in routes


def test_connectors_pass_the_core_validators_when_a_checkout_is_configured():
    configured = os.environ.get("OUROBOROS_IDENTITY_CORE_ROOT", "").strip()
    if not configured:
        pytest.skip("set OUROBOROS_IDENTITY_CORE_ROOT to run the connectors through the core validators")
    code = """import json,sys
from pathlib import Path
from ouroboros.contracts.skill_manifest import parse_skill_manifest_text
from ouroboros.extension_ui_validation import validate_contributions
from ouroboros.icon_geometry import sanitize_svg, validate_icon
from ouroboros.places import WAKE_FACTS
report = {"wake_facts": list(WAKE_FACTS), "skills": {}}
for path in json.load(sys.stdin):
    root = Path(path)
    manifest = parse_skill_manifest_text((root / "SKILL.md").read_text(encoding="utf-8"))
    entries, problems = validate_contributions(manifest, skill_dir=root)
    sanitize_svg((root / validate_icon(manifest.raw_extra.get("icon", ""))).read_bytes())
    report["skills"][root.name] = {"provides": [e.get("provides") for e in entries], "problems": problems}
print(json.dumps(report))
"""
    with tempfile.TemporaryDirectory(prefix="hub-core-connectors-") as tmp:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONPATH": str(Path(configured).resolve()),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
               "OUROBOROS_APP_ROOT": tmp, "OUROBOROS_DATA_DIR": tmp + "/data",
               "OUROBOROS_REPO_DIR": tmp + "/repo", "OUROBOROS_SETTINGS_PATH": tmp + "/settings.json"}
        run = subprocess.run([sys.executable, "-B", "-c", code], input=json.dumps([str(ROOT / "skills" / n) for n in CONNECTORS]),
                             text=True, encoding="utf-8", capture_output=True, cwd=tmp, env=env, timeout=90)
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout.strip().splitlines()[-1])
    assert tuple(report["wake_facts"]) == CORE_WAKE_FACTS
    assert report["skills"] == {name: {"provides": ["place"], "problems": []} for name in CONNECTORS}


def test_only_search_and_weather_are_declared_reads_in_the_ten_audited_skills():
    for skill, tool in (("duckduckgo", "search"), ("weather", "fetch")):
        directory = ROOT / "skills" / skill
        assert builder.read_manifest(directory)["tools"] == [{"name": tool, "effect": "read"}]
        assert tool in exported_names(directory, None)

    for skill in ("anime_studio", "backlog_manager", "check-in", "google-workspace",
                  "music_gen", "nanobanana", "perplexity", "video_studio"):
        manifest = builder.read_manifest(ROOT / "skills" / skill)
        assert not any(row.get("effect") == "read" for row in manifest.get("tools", [])), skill


def test_mixed_tools_remain_write_and_email_covers_all_recipients():
    manifests = {name: {row["name"]: row for row in builder.read_manifest(ROOT / "skills" / name)["tools"]} for name in CONNECTORS}
    for connector, name in [("slack-bridge", "slack_api"), ("email-presence", "email_mark_read"),
                            ("email-presence", "email_mailbox"), ("telegram-bot", "telegram_operation")]:
        assert manifests[connector][name]["effect"] == "write"
    # Reading mail only peeks, so a Silent or Advises place can read it.
    for connector, name in [("slack-bridge", "slack_history"), ("email-presence", "email_read")]:
        assert manifests[connector][name]["effect"] == "read"
    assert manifests["email-presence"]["email_send"]["effect"] == "message"
    assert manifests["email-presence"]["email_send"]["target"] == ["account_id", "to", "cc", "bcc"]
    # A mixed tool stays a write and declares which calls deliver words: an edit of the bot's message, not a reaction.
    sends = manifests["telegram-bot"]["telegram_operation"]["sends"]
    assert (sends["when"], sends["target"], sends["text"]) == (
        {"method": ["editMessageText", "editMessageCaption"]}, ["account_id", "chat_id"], "text")
    assert manifests["telegram-user-session"]["tg_edit"]["effect"] == "message"
    upload = manifests["slack-bridge"]["slack_file_upload"]
    assert (upload["effect"], upload["conversation"], upload["thread"], upload["text"]) == (
        "message", "channel_id", "thread_ts", "initial_comment")
    tools = {row["name"]: row for row in builder.read_manifest(ROOT / "skills" / "email")["tools"]}
    assert (tools["email_send"]["effect"], tools["email_send"]["target"], tools["email_send"]["text"]) == (
        "message", ["to", "cc", "bcc"], "body")
    assert "effect" not in tools["email_read"]  # the tools skill declares only its send


def test_gestures_are_reactions_on_one_message_of_the_declared_conversation():
    """A gesture door is what a gesture-aware core offers beside the send door: it must name the conversation and
    the message argument and aim nowhere else. An older core reads the unknown effect as an undeclared write."""
    manifests = {name: {row["name"]: row for row in builder.read_manifest(ROOT / "skills" / name)["tools"]} for name in CONNECTORS}
    gestures = {(connector, name): row for connector, rows in manifests.items() for name, row in rows.items()
                if row.get("effect") == "gesture"}
    assert set(gestures) == {("slack-bridge", "slack_reaction_add"), ("slack-bridge", "slack_reaction_remove"),
                             ("telegram-bot", "telegram_react"), ("telegram-user-session", "tg_react")}
    for key, row in gestures.items():
        targets = [row["target"]] if isinstance(row["target"], str) else row["target"]
        assert row.get("conversation") and row.get("message"), key
        assert set(targets) <= {"account_id", row["conversation"], row.get("thread", "")}, key
    assert gestures[("slack-bridge", "slack_reaction_add")]["message"] == "ts"
    assert gestures[("telegram-bot", "telegram_react")]["message"] == "message_id"
    assert gestures[("telegram-user-session", "tg_react")]["message"] == "message_id"
