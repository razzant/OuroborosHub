"""chrome_browser regression tests that need no browser, run through pytest like every other hosted suite.

Node's own runner (node:test) runs the files next to this module: the request guard's wire and fail-closed
behaviour, the trusted-input preparations and delivery verdicts, a click of unknown effect sent once through the
pinned Playwright's own pointer path, the pinned patch against the stock bundle, and the connection and server over
Playwright's own consumers with a stand-in Chrome. README.md says where they came from and what was left out.
The setup cases run `setup.mjs status` on a copy of the skill: the older-host import follows the manifest's one
`mcp_servers` declaration; unsupported helper inputs get a reason and nothing to import, not a host-validation verdict.

Node with --test-force-exit and --test-timeout must be on PATH (verified on 24, used in CI). The last three files need the npm files that
skills/chrome_browser/pins.json records (OUROBOROS_CHROME_NODE_MODULES; the hosted workflow installs it). Without it they
fail and say what to install. The Python setup cases also require PyYAML. Nothing here skips.
"""
from __future__ import annotations

from pathlib import Path
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = Path(__file__).resolve().parent
# Tests each file must still run. Node counts a file that registers none as one passing test, so an emptied file would pass.
MINIMUM_TESTS = {'unit_guard.test.mjs': 16, 'unit_input.test.mjs': 10, 'unit_highlight.test.mjs': 20, 'unit_click_once.test.mjs': 20, 'unit_patch_pinned.test.mjs': 9, 'unit_server.test.mjs': 62}
FILES = tuple(MINIMUM_TESTS)
ANSI = re.compile(r'\x1b\[[0-9;]*m')
# Node's spec reporter ends with "ℹ tests 29", "ℹ pass 29", ... (the symbol is a letter to \w, so it is matched as a word).
SUMMARY = re.compile(r'^(?:\S+\s+)?(tests|pass|fail|cancelled|skipped|todo)\s+(\d+)\s*$', re.M)


def test_every_node_test_file_is_scheduled():
    discovered = {path.name for path in HERE.glob('*.test.mjs')}
    assert discovered == set(FILES), 'Add new Node test files to MINIMUM_TESTS, and remove deleted ones'


@pytest.mark.parametrize('name', FILES)
def test_node_file_passes_without_skips(name):
    node = shutil.which('node')
    assert node, 'Node must be on PATH (CI uses 24); these tests are Node\'s own and do not skip without it'
    # --test-force-exit: a failed assertion can leave a mock server open; the run must end and say what failed.
    # --test-timeout: a test that never ends fails by name (the whole file gets 300 s) instead of hanging the job.
    try:
        run = subprocess.run([node, '--test', '--test-force-exit', '--test-timeout=60000', '--test-reporter=spec', str(HERE / name)],
                             capture_output=True, text=True, timeout=300, cwd=HERE)
    except subprocess.TimeoutExpired as hung:
        partial = hung.stdout.decode(errors='replace') if isinstance(hung.stdout, bytes) else (hung.stdout or '')
        pytest.fail(f'{name} did not finish within 300 s:\n{ANSI.sub("", partial)}')
    stdout = ANSI.sub('', run.stdout)
    shown = f'\n{stdout}\n{ANSI.sub("", run.stderr)}'
    assert run.returncode == 0, f'{name} failed (exit {run.returncode}):{shown}'
    found = {key: int(value) for key, value in SUMMARY.findall(stdout)}
    counts = {key: found.get(key, 0) for key in ('tests', 'pass', 'fail', 'cancelled', 'skipped', 'todo')}
    assert counts['tests'] >= MINIMUM_TESTS[name], \
        f'{name} ran {counts["tests"]} tests, at least {MINIMUM_TESTS[name]} expected (an emptied file, or a changed summary format):{shown}'
    # A skipped, todo or cancelled test is not a pass: this suite never skips.
    assert counts['pass'] == counts['tests'] and not (counts['fail'] or counts['cancelled'] or counts['skipped'] or counts['todo']), \
        f'{name}: {counts}{shown}'


@pytest.mark.parametrize('alternate', [False, True])
def test_setup_fallback_projects_manifest(tmp_path, alternate):
    """The old-host export and new-host declaration describe the same server."""
    import yaml

    source = HERE.parents[1] / 'skills' / 'chrome_browser'
    skill = tmp_path / 'chrome_browser'
    shutil.copytree(source, skill)
    manifest = skill / 'SKILL.md'
    text = manifest.read_text()
    data = yaml.safe_load(text.split('---', 2)[1])
    declaration = data['mcp_servers'][0]
    if alternate:
        changed = dict(declaration, id='another_chrome', title='Changed title',
                       entry='scripts/alternate.mjs', browser_policy=False)
        text = text.replace(json.dumps(data['mcp_servers'], separators=(',', ':')),
                            json.dumps([changed], separators=(',', ':')))
        manifest.write_text(text)
        # A declared entry must be a file in the skill, as a supporting host requires.
        (skill / changed['entry']).write_text('')
        declaration = changed
    node = shutil.which('node')
    assert node, 'Node is required'
    env = dict(os.environ, OUROBOROS_CHROME_NODE_MODULES=str(tmp_path / 'missing'))
    run = subprocess.run([node, str(skill / 'scripts' / 'setup.mjs'), 'status'],
                         cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    # No dependencies were installed in this isolated fixture: useful status, not readiness.
    assert run.returncode == 1, run.stderr
    report = json.loads(run.stdout)
    assert report['ready'] is False
    exported = report['mcp_import_document']['mcpServers']
    assert set(exported) == {declaration['id']}
    server = exported[declaration['id']]
    assert server['args'] == [str(skill / declaration['entry'])]
    assert server['task_session'] == declaration['task_session']
    assert server['browser_policy'] == declaration['browser_policy']
    assert report['mcp_server_entry']['name'] == declaration['title']
    assert 'Connect tools' in report['connection']['preferred']
    assert report['owner_steps'], 'Keep the older-host consumer field'
    # An imported row reads no skill state: its own Environment (JSON) is the way to switch the highlight off.
    assert any('OUROBOROS_CHROME_CLICK_HIGHLIGHT' in step for step in report['owner_steps'])
    assert 'Import mcp.json' in report['click_highlight']['applies_to']
    # The connection's tested extension and the click-highlight prototype's are named apart, neither replacing the other.
    pins = json.loads((skill / 'pins.json').read_text())['extension']
    assert report['extension']['tested_version'] == pins['tested_version']
    assert report['extension']['click_highlight_prototype_checked_with'] == pins['release_0_6_0_build']['version']
    assert f"connection was tested with version {pins['tested_version']}" in report['owner_steps'][0]
    assert f"prototype of its click highlight was checked in test VMs with version {pins['release_0_6_0_build']['version']}" in report['owner_steps'][0]


@pytest.mark.parametrize('change, problem', [
    ('[{id: chrome_browser, entry: scripts/server.mjs}]', 'one line of JSON'),
    ([{}, {'id': 'second_chrome'}], 'exactly one server'),
    ({'command': 'node'}, 'unknown keys command'),
    ({'id': 'Chrome-Browser'}, 'id "Chrome-Browser"'),
    ({'id': 'a' * 25}, 'at most 24 characters'),
    ({'entry': '../chrome_browser/scripts/server.mjs'}, 'entry "../chrome_browser/scripts/server.mjs"'),
    ({'entry': 'scripts/missing.mjs'}, 'entry "scripts/missing.mjs"'),
    ({'entry': '.ouroboros_env/node/server.mjs'}, 'outside dependency and cache folders'),
    ({'runtime': 'python3'}, 'node runtime'),
    ({'runtime': None}, 'node runtime'),
    ({'runtime': '"node"'}, 'node runtime'),
    ({'task_session': 'yes'}, 'true or false'),
    ({'task_session': False}, 'browser_policy without task_session'),
], ids=['not-json', 'two-servers', 'unknown-key', 'id', 'long-id', 'entry-escapes', 'entry-missing',
        'entry-in-dependencies', 'runtime', 'runtime-null', 'runtime-literal-quotes', 'flag-type', 'policy-without-session'])
def test_setup_reports_an_invalid_declaration_and_offers_no_import(tmp_path, change, problem):
    """Unsupported input gets a reason and no import; the helper does not validate general YAML."""
    import yaml

    skill = tmp_path / 'chrome_browser'
    shutil.copytree(HERE.parents[1] / 'skills' / 'chrome_browser', skill)
    manifest = skill / 'SKILL.md'
    text = manifest.read_text(encoding='utf-8')
    published = yaml.safe_load(text.split('---', 2)[1])['mcp_servers'][0]
    changes = change if isinstance(change, list) else [change]
    value = change if isinstance(change, str) else json.dumps([dict(published, **item) for item in changes])
    line = next(line for line in text.splitlines() if line.startswith('mcp_servers: '))
    manifest.write_text(text.replace(line, f'mcp_servers: {value}'), encoding='utf-8')
    # This file exists, so only the dependency-folder rule can refuse it.
    (skill / '.ouroboros_env' / 'node').mkdir(parents=True)
    (skill / '.ouroboros_env' / 'node' / 'server.mjs').write_text('')
    node = shutil.which('node')
    assert node, 'Node is required'
    env = dict(os.environ, OUROBOROS_CHROME_NODE_MODULES=str(tmp_path / 'missing'))
    run = subprocess.run([node, str(skill / 'scripts' / 'setup.mjs'), 'status'],
                         cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert run.returncode == 1, run.stderr
    report = json.loads(run.stdout)
    assert report['ready'] is False
    assert report['error']['code'] == 'CHROME_BROWSER_DECLARATION_INVALID'
    assert problem in report['error']['problem'], report['error']
    assert report['dependencies']['ok'] is False, 'the dependency status is still reported'
    assert not {'mcp_import_document', 'mcp_server_entry', 'owner_steps'} & report.keys()


def test_setup_highlight_toggle_and_passive_status(tmp_path):
    """setup.mjs status stays read-only; setup.mjs highlight status|off|on persists to OUROBOROS_SKILL_STATE_DIR."""
    skill = HERE.parents[1] / 'skills' / 'chrome_browser'
    setup = skill / 'scripts' / 'setup.mjs'
    node = shutil.which('node')
    assert node, 'Node is required'

    state_dir = tmp_path / 'skill_state'
    base_env = {k: v for k, v in os.environ.items() if k != 'OUROBOROS_CHROME_CLICK_HIGHLIGHT'}
    env = dict(base_env, OUROBOROS_SKILL_STATE_DIR=str(state_dir), OUROBOROS_CHROME_NODE_MODULES=str(tmp_path / 'missing'))

    # 1) setup.mjs status is read-only and reports default highlight state without creating state_dir
    status_run = subprocess.run([node, str(setup), 'status'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert status_run.returncode == 1, status_run.stderr
    status_report = json.loads(status_run.stdout)
    assert status_report['click_highlight']['enabled'] is True
    assert status_report['click_highlight']['source'] == 'default'
    assert not state_dir.exists(), 'setup.mjs status must write nothing'

    # 2) highlight status is read-only and defaults to enabled
    hl_status = subprocess.run([node, str(setup), 'highlight', 'status'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert hl_status.returncode == 0, hl_status.stderr
    assert json.loads(hl_status.stdout)['click_highlight']['enabled'] is True
    assert not state_dir.exists(), 'setup.mjs highlight status must write nothing'

    # 3) highlight off creates config.json and preserves unrelated keys
    state_dir.mkdir()
    config_file = state_dir / 'config.json'
    config_file.write_text(json.dumps({'other': 'kept'}) + '\n', encoding='utf-8')
    hl_off = subprocess.run([node, str(setup), 'highlight', 'off'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert hl_off.returncode == 0, hl_off.stderr
    off_report = json.loads(hl_off.stdout)
    assert off_report['ok'] is True and off_report['updated'] is True
    assert off_report['click_highlight']['enabled'] is False
    assert off_report['click_highlight']['source'] == 'config'
    assert 'OUROBOROS_CHROME_CLICK_HIGHLIGHT' in off_report['click_highlight']['applies_to']
    assert json.loads(config_file.read_text(encoding='utf-8')) == {'other': 'kept', 'clickHighlight': False}

    # 4) highlight on re-enables and preserves unrelated keys
    hl_on = subprocess.run([node, str(setup), 'highlight', 'on'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert hl_on.returncode == 0, hl_on.stderr
    on_report = json.loads(hl_on.stdout)
    assert on_report['click_highlight']['enabled'] is True
    assert on_report['click_highlight']['source'] == 'config'
    assert json.loads(config_file.read_text(encoding='utf-8')) == {'other': 'kept', 'clickHighlight': True}

    # 5) env override is reported and warns when disagreeing with saved toggle
    env_off = dict(env, OUROBOROS_CHROME_CLICK_HIGHLIGHT='0')
    hl_warn = subprocess.run([node, str(setup), 'highlight', 'on'], cwd=skill, env=env_off, capture_output=True, text=True, timeout=30)
    assert hl_warn.returncode == 0, hl_warn.stderr
    warn_report = json.loads(hl_warn.stdout)
    assert warn_report['click_highlight']['enabled'] is False
    assert warn_report['click_highlight']['source'] == 'env'
    assert 'warning' in warn_report

    # 6) missing OUROBOROS_SKILL_STATE_DIR fails cleanly on write
    no_state_env = {k: v for k, v in env.items() if k != 'OUROBOROS_SKILL_STATE_DIR'}
    no_state = subprocess.run([node, str(setup), 'highlight', 'off'], cwd=skill, env=no_state_env, capture_output=True, text=True, timeout=30)
    assert no_state.returncode == 1
    assert 'OUROBOROS_SKILL_STATE_DIR' in json.loads(no_state.stdout)['error']

    # 7) corrupt config.json is reported on status and refused on write
    config_file.write_text('{broken', encoding='utf-8')
    corrupt_status = subprocess.run([node, str(setup), 'highlight', 'status'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert corrupt_status.returncode == 1
    assert json.loads(corrupt_status.stdout)['ok'] is False
    corrupt_write = subprocess.run([node, str(setup), 'highlight', 'off'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert corrupt_write.returncode == 1
    assert config_file.read_text(encoding='utf-8') == '{broken'

    # 8) invalid subcommand exits 2 with usage on stderr
    bad_arg = subprocess.run([node, str(setup), 'highlight', 'maybe'], cwd=skill, env=env, capture_output=True, text=True, timeout=30)
    assert bad_arg.returncode == 2
    assert 'usage: setup.mjs' in bad_arg.stderr
