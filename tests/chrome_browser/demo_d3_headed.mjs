#!/usr/bin/env node
// Bounded two-window D3 demonstration, --preflight check, and optional --headless rehearsal harness
// for chrome_browser 0.5.2.
//
// NOT run by offline CI (not a *.test.mjs file). Default mode is HEADED.
// Touches no personal Chrome profile, no clipboard, no personal apps.
//
// Modes:
//   1. --preflight (no GUI, no sockets, no Chrome launch):
//      Checks Chrome binary, unpacked extension manifest.json (reports actual version vs pins.json),
//      all 8 pinned npm files + 3 package versions + exact patch postimage_sha256, and optional ffmpeg.
//   2. --headless (optional rehearsal before headed interval; default remains headed):
//      Uses the SAME real createServerCore + Playwright Extension relay + MCP tool sequence in disposable
//      Chrome (--headless=new). Cannot claim OS desktop visibility or human typing; fullD3Passed is ALWAYS
//      false in headless mode (rehearsalPassed is tracked separately).
//   3. Default (headed):
//      Launches two disposable Chrome windows (Window A owner typing canary with explicit READY gate,
//      Window B agent target) under a real <= 5 min bound (reserving 10 s for bounded cleanup).
//
// All screencast frames are preserved in <out-dir>/screencast-frames/ with durable timestamps in
// <out-dir>/screencast-manifest.json and <out-dir>/screencast.ffconcat for playable recording encoding.
import { spawn, spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import zlib from 'node:zlib';
import { createServerCore } from '../../skills/chrome_browser/lib/server.mjs';
import { loadPinnedPlaywright, verifyDependencies, describeProblems, PINS, SKILL_ROOT } from '../../skills/chrome_browser/lib/pinned.mjs';
import { applyUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import { GUARD_ENV, GUARD_TOKEN_ENV, GuardError, takeGuardEnvironment } from '../../skills/chrome_browser/lib/guard.mjs';
import { coreLikePolicy, startMockGuard } from './helpers/mock_guard.mjs';

export const MAX_RUN_MS = 5 * 60 * 1000;
export const CLEANUP_BUDGET_MS = 10_000;
export const PROCESS_TAIL_MAX_CHARS = 8192;
export const WINDOW_B_PLANNED_RECT = Object.freeze({ x: 540, y: 80, width: 820, height: 680 });

// Builds Chrome launch argv for Window B (agent target) using a fresh disposable profile.
// Uses Chromium's documented --use-mock-keychain test flag so macOS Keychain does not block
// startup in disposable-profile runs, while keeping the browser sandbox intact.
// In --headless=new or --auto-approve mode, passes ONLY ONE initial URL ('about:blank') and
// --remote-debugging-port=0 so:
//   1. Headless Chromium does not reject multiple initial URL arguments, and
//   2. connectOverCDP does not race an in-flight startup HTTP navigation whose
//      initial frameTree.frame.url === "" blocks CRPage._firstNonInitialNavigationCommittedPromise.
// Both targetUrl and connectUrl are then opened over CDP before real extension approval.
export function buildChromeLaunchArgs({ profileDir, extensionDir, headless = false, autoApprove = false, dpr = 0, targetUrl, connectUrl }) {
  const useCdpBootstrap = Boolean(headless || autoApprove);
  const argv = [
    `--user-data-dir=${profileDir}`,
    '--use-mock-keychain',
    '--no-first-run',
    '--no-default-browser-check',
    `--disable-extensions-except=${extensionDir}`,
    `--load-extension=${extensionDir}`,
    ...(headless ? ['--headless=new'] : []),
    ...(useCdpBootstrap ? ['--remote-debugging-port=0'] : []),
    ...(dpr > 0 ? [`--force-device-scale-factor=${dpr}`] : []),
    `--window-position=${WINDOW_B_PLANNED_RECT.x},${WINDOW_B_PLANNED_RECT.y}`,
    `--window-size=${WINDOW_B_PLANNED_RECT.width},${WINDOW_B_PLANNED_RECT.height}`,
  ];
  if (useCdpBootstrap) {
    argv.push('about:blank');
  } else {
    if (targetUrl)
      argv.push(targetUrl);
    if (connectUrl)
      argv.push(connectUrl);
  }
  return argv;
}

export function buildOwnerWindowLaunchArgs({ profileDir, ownerUrl }) {
  return [
    `--user-data-dir=${profileDir}`,
    '--use-mock-keychain',
    '--new-window',
    '--window-position=40,80',
    '--window-size=480,680',
    ownerUrl,
  ];
}

// Retains process stdout/stderr to durable files + bounded in-memory tails and tracks spawn errors / exits.
export function attachProcessDiagnostics(proc, { label, outDir, command, argv }) {
  const stdoutLogPath = outDir ? path.join(outDir, `${label}-stdout.log`) : null;
  const stderrLogPath = outDir ? path.join(outDir, `${label}-stderr.log`) : null;
  if (outDir)
    fs.mkdirSync(outDir, { recursive: true });
  const diag = {
    label,
    command,
    argv: [...(argv || [])],
    pid: proc?.pid ?? null,
    stdoutLogPath,
    stderrLogPath,
    stdoutBytes: 0,
    stderrBytes: 0,
    stdoutTail: '',
    stderrTail: '',
    spawnError: null,
    exited: false,
    exitCode: null,
    exitSignal: null,
    exitedAt: null,
    _exitListeners: [],
    onExit(fn) {
      if (this.exited || this.spawnError) {
        fn();
        return () => {};
      }
      this._exitListeners.push(fn);
      return () => {
        const idx = this._exitListeners.indexOf(fn);
        if (idx >= 0) this._exitListeners.splice(idx, 1);
      };
    },
    _notifyExit() {
      const fns = this._exitListeners.splice(0);
      for (const fn of fns) {
        try { fn(); } catch {}
      }
    },
    failureDetail() {
      const parts = [];
      if (this.spawnError)
        parts.push(`spawnError=${this.spawnError}`);
      if (this.exited)
        parts.push(`exitCode=${this.exitCode}, exitSignal=${this.exitSignal}`);
      if (this.stderrTail.trim())
        parts.push(`stderrTail=${JSON.stringify(this.stderrTail.trim().slice(-1000))}`);
      if (this.stderrLogPath)
        parts.push(`stderrLog=${this.stderrLogPath}`);
      return parts.join('; ') || 'process terminated unexpectedly';
    },
    summary() {
      return {
        label: this.label,
        command: this.command,
        argv: this.argv,
        pid: this.pid,
        stdoutLogPath: this.stdoutLogPath,
        stderrLogPath: this.stderrLogPath,
        stdoutBytes: this.stdoutBytes,
        stderrBytes: this.stderrBytes,
        stdoutTail: this.stdoutTail,
        stderrTail: this.stderrTail,
        spawnError: this.spawnError,
        exited: this.exited,
        exitCode: this.exitCode,
        exitSignal: this.exitSignal,
        exitedAt: this.exitedAt,
      };
    },
  };

  const appendChunk = (streamName, chunk) => {
    const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk ?? '');
    const byteLen = Buffer.byteLength(text, 'utf8');
    if (streamName === 'stdout') {
      diag.stdoutBytes += byteLen;
      diag.stdoutTail = (diag.stdoutTail + text).slice(-PROCESS_TAIL_MAX_CHARS);
      if (stdoutLogPath) {
        try { fs.appendFileSync(stdoutLogPath, text); } catch {}
      }
    } else {
      diag.stderrBytes += byteLen;
      diag.stderrTail = (diag.stderrTail + text).slice(-PROCESS_TAIL_MAX_CHARS);
      if (stderrLogPath) {
        try { fs.appendFileSync(stderrLogPath, text); } catch {}
      }
    }
  };

  proc?.stdout?.on?.('data', (chunk) => appendChunk('stdout', chunk));
  proc?.stderr?.on?.('data', (chunk) => appendChunk('stderr', chunk));
  proc?.on?.('error', (err) => {
    diag.spawnError = String(err?.message || err);
    diag._notifyExit();
  });
  proc?.on?.('exit', (code, signal) => {
    diag.exited = true;
    diag.exitCode = code;
    diag.exitSignal = signal;
    diag.exitedAt = new Date().toISOString();
    diag._notifyExit();
  });
  return diag;
}

// Waits for DevToolsActivePort to appear, failing IMMEDIATELY if Chrome exits or errors on spawn.
export async function waitForDevToolsPort(profileDir, chromeDiag, signal, { timeoutMs = 15_000, pollMs = 100 } = {}) {
  const portFile = path.join(profileDir, 'DevToolsActivePort');
  const waitEnd = Date.now() + timeoutMs;
  for (;;) {
    if (fs.existsSync(portFile)) {
      const lines = fs.readFileSync(portFile, 'utf8').trim().split('\n');
      const port = Number(lines[0]);
      if (!Number.isFinite(port) || port <= 0)
        throw new Error(`headless_extension_approval_failed: unreadable DevToolsActivePort (${lines[0]})`);
      return { port, wsPath: lines[1] || '' };
    }
    if (chromeDiag?.spawnError || chromeDiag?.exited)
      throw new Error(`headless_extension_approval_failed: Chrome exited before DevToolsActivePort appeared (${chromeDiag.failureDetail()})`);
    if (signal?.aborted)
      throw signal.reason;
    if (Date.now() > waitEnd)
      throw new Error(`headless_extension_approval_failed: DevToolsActivePort did not appear within ${timeoutMs}ms (${chromeDiag ? chromeDiag.failureDetail() : 'no diagnostics'})`);

    await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        unsubExit();
        signal?.removeEventListener?.('abort', finish);
        resolve();
      };
      const timer = setTimeout(finish, pollMs);
      const unsubExit = chromeDiag ? chromeDiag.onExit(finish) : () => {};
      signal?.addEventListener?.('abort', finish, { once: true });
    });
  }
}

export const DEMO_TOOL_CALL_SPEC = {
  browser_connect: {},
  browser_disconnect: {},
  browser_snapshot: {},
  browser_click: { element: 'Increment Counter', target: 'e1' },
  browser_take_screenshot: { type: 'png', scale: 'css' },
  browser_navigate: { url: 'http://127.0.0.1:1/strict-csp.html' },
  browser_tabs: { action: 'new', url: 'http://127.0.0.1:1/target.html' },
};

export function buildDemoGuardEnvironment(endpoint, token) {
  const env = takeGuardEnvironment({
    [GUARD_ENV]: endpoint,
    [GUARD_TOKEN_ENV]: token,
  });
  if (!env.configured)
    throw new GuardError(env.problem || 'BROWSER_GUARD_INVALID', env.detail || 'invalid demo guard environment');
  return env;
}

export function createDemoServerCore({ endpoint, token, runtime }) {
  const guardEnvironment = buildDemoGuardEnvironment(endpoint, token);
  const fullRuntime = { ...runtime, extension: runtime.extension ?? PINS.extension };
  if (!fullRuntime.extension?.id || !fullRuntime.extension?.tested_version)
    throw new Error('Demo runtime is missing PINS.extension metadata required by browser_connect');
  return createServerCore({
    loadRuntime: () => fullRuntime,
    guardEnvironment,
  });
}

// Pure offline (no sockets, no Chrome, no GUI) contract check verifying guardEnvironment,
// mock_guard policy shape, createServerCore wiring, and every MCP tool call argument shape.
export async function validateDemoContract(runtime) {
  const problems = [];
  const dummyToken = 'a'.repeat(64);
  const dummyEndpoint = '127.0.0.1:1';
  try {
    const ge = buildDemoGuardEnvironment(dummyEndpoint, dummyToken);
    if (!ge.configured || ge.endpoint?.kind !== 'tcp' || ge.endpoint?.port !== 1 || ge.token !== dummyToken)
      problems.push(`unexpected guardEnvironment shape: ${JSON.stringify(ge)}`);
  } catch (err) {
    problems.push(`buildDemoGuardEnvironment failed: ${err.message}`);
  }

  if (typeof startMockGuard !== 'function')
    problems.push('startMockGuard is not a function');
  const policy = coreLikePolicy();
  const armRes = policy({ armed: true, token: dummyToken });
  const navRes = policy({ url: 'http://127.0.0.1:1/target.html', method: 'GET', post_data: null, resource_type: 'document', body_present: false, token: dummyToken });
  const evalRes = policy({ action: 'evaluate', url: 'http://127.0.0.1:1/target.html', token: dummyToken });
  if (armRes?.armed !== true)
    problems.push(`coreLikePolicy arm response invalid: ${JSON.stringify(armRes)}`);
  if (navRes?.block !== '')
    problems.push(`coreLikePolicy navigation response invalid: ${JSON.stringify(navRes)}`);
  if (evalRes?.block !== '')
    problems.push(`coreLikePolicy evaluate response invalid: ${JSON.stringify(evalRes)}`);

  let core = null;
  const checkedTools = [];
  try {
    core = createDemoServerCore({ endpoint: dummyEndpoint, token: dummyToken, runtime });
    const { tools } = await core.listTools();
    const byName = new Map(tools.map((t) => [t.name, t]));
    for (const [toolName, sampleArgs] of Object.entries(DEMO_TOOL_CALL_SPEC)) {
      const tool = byName.get(toolName);
      if (!tool) {
        problems.push(`tool ${toolName} missing from core.listTools()`);
        continue;
      }
      const schema = tool.inputSchema || {};
      const props = schema.properties || {};
      const required = Array.isArray(schema.required) ? schema.required : [];
      for (const reqKey of required) {
        if (!(reqKey in sampleArgs))
          problems.push(`tool ${toolName} missing required arg "${reqKey}" in DEMO_TOOL_CALL_SPEC`);
      }
      for (const argKey of Object.keys(sampleArgs)) {
        if (!(argKey in props))
          problems.push(`tool ${toolName} passes unknown arg "${argKey}" not in schema properties [${Object.keys(props).join(', ')}]`);
      }
      checkedTools.push(toolName);
    }
    if (typeof core.cursor?.visualMark !== 'function' || typeof core.cursor?.visualsSince !== 'function')
      problems.push('core.cursor missing visualMark/visualsSince');
  } catch (err) {
    problems.push(`createDemoServerCore/listTools failed: ${err.message}`);
  } finally {
    await core?.shutdown?.().catch(() => {});
  }

  // Also verify launch argv contracts (headless = single initial URL; headed = both initial URLs).
  const headlessArgv = buildChromeLaunchArgs({
    profileDir: '/tmp/preflight-profile',
    extensionDir: '/tmp/preflight-ext',
    headless: true,
    dpr: 0,
    targetUrl: 'http://127.0.0.1:1/target.html',
    connectUrl: 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?mcpRelayUrl=ws://127.0.0.1:2',
  });
  const headlessUrls = headlessArgv.filter((a) => !a.startsWith('--'));
  if (!headlessArgv.includes('--use-mock-keychain'))
    problems.push('headless argv missing --use-mock-keychain');
  if (headlessArgv.includes('--no-sandbox'))
    problems.push('headless argv must not include --no-sandbox');
  if (!headlessArgv.includes('--headless=new') || !headlessArgv.includes('--remote-debugging-port=0'))
    problems.push('headless argv missing --headless=new or --remote-debugging-port=0');
  if (headlessUrls.length !== 1 || headlessUrls[0] !== 'about:blank')
    problems.push(`headless argv must pass exactly ONE initial URL ("about:blank"), got: ${JSON.stringify(headlessUrls)}`);

  const headedArgv = buildChromeLaunchArgs({
    profileDir: '/tmp/preflight-profile',
    extensionDir: '/tmp/preflight-ext',
    headless: false,
    dpr: 0,
    targetUrl: 'http://127.0.0.1:1/target.html',
    connectUrl: 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?mcpRelayUrl=ws://127.0.0.1:2',
  });
  const headedUrls = headedArgv.filter((a) => !a.startsWith('--'));
  if (!headedArgv.includes('--use-mock-keychain'))
    problems.push('headed argv missing --use-mock-keychain');
  if (headedArgv.includes('--no-sandbox'))
    problems.push('headed argv must not include --no-sandbox');
  if (headedArgv.includes('--headless=new'))
    problems.push('headed argv must not include --headless=new');
  if (headedUrls.length !== 2)
    problems.push(`headed argv must pass 2 initial URLs (targetUrl + connectUrl), got: ${JSON.stringify(headedUrls)}`);

  const autoApproveArgv = buildChromeLaunchArgs({
    profileDir: '/tmp/preflight-profile',
    extensionDir: '/tmp/preflight-ext',
    headless: false,
    autoApprove: true,
    dpr: 0,
    targetUrl: 'http://127.0.0.1:1/target.html',
    connectUrl: 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?mcpRelayUrl=ws://127.0.0.1:2',
  });
  const autoApproveUrls = autoApproveArgv.filter((a) => !a.startsWith('--'));
  if (!autoApproveArgv.includes('--use-mock-keychain') || !autoApproveArgv.includes('--remote-debugging-port=0'))
    problems.push('autoApprove argv missing --use-mock-keychain or --remote-debugging-port=0');
  if (autoApproveArgv.includes('--headless=new') || autoApproveArgv.includes('--no-sandbox'))
    problems.push('autoApprove argv must not include --headless=new or --no-sandbox');
  if (autoApproveUrls.length !== 1 || autoApproveUrls[0] !== 'about:blank')
    problems.push(`autoApprove argv must pass exactly ONE initial URL ("about:blank"), got: ${JSON.stringify(autoApproveUrls)}`);

  const ownerArgv = buildOwnerWindowLaunchArgs({
    profileDir: '/tmp/preflight-profile',
    ownerUrl: 'http://127.0.0.1:1/owner.html',
  });
  if (!ownerArgv.includes('--user-data-dir=/tmp/preflight-profile') || !ownerArgv.includes('--use-mock-keychain') || !ownerArgv.includes('--new-window'))
    problems.push('owner window argv missing disposable profileDir, --use-mock-keychain, or --new-window');
  if (ownerArgv.includes('--no-sandbox'))
    problems.push('owner window argv must not include --no-sandbox');

  return { ok: problems.length === 0, checkedTools, problems };
}

export function parseArgs(argv) {
  const out = {
    chromeBin: process.env.CHROME_FOR_TESTING_BIN || '',
    extensionDir: process.env.PLAYWRIGHT_EXTENSION_DIR || '',
    outDir: path.join(os.tmpdir(), `ouroboros-d3-evidence-${Date.now()}`),
    timeoutMs: 240_000,
    readyTimeoutMs: 120_000,
    pageScale: 1,
    dpr: 0,
    expectedOwnerText: '',
    readyFile: '',
    recordingDoneFile: '',
    recordingDoneTimeoutMs: 30_000,
    preflight: false,
    headless: false,
    autoApprove: false,
    demoClicks: 1,
    demoClickGapMs: 0,
  };
  for (let i = 2; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--chrome-bin') out.chromeBin = argv[++i] || '';
    else if (a === '--extension-dir') out.extensionDir = argv[++i] || '';
    else if (a === '--out-dir') out.outDir = argv[++i] || out.outDir;
    else if (a === '--timeout-ms') out.timeoutMs = Math.min(MAX_RUN_MS, Math.max(25_000, Number(argv[++i]) || 240_000));
    else if (a === '--ready-timeout-ms') out.readyTimeoutMs = Math.min(MAX_RUN_MS - CLEANUP_BUDGET_MS - 15_000, Math.max(5_000, Number(argv[++i]) || 120_000));
    else if (a === '--page-scale') out.pageScale = Number(argv[++i]) || 1;
    else if (a === '--dpr') out.dpr = Number(argv[++i]) || 0;
    else if (a === '--expected-owner-text') out.expectedOwnerText = argv[++i] || '';
    else if (a === '--ready-file') out.readyFile = argv[++i] || '';
    else if (a === '--recording-done-file') out.recordingDoneFile = argv[++i] || '';
    else if (a === '--recording-done-timeout-ms') out.recordingDoneTimeoutMs = Math.min(60_000, Math.max(1_000, Number(argv[++i]) || 30_000));
    else if (a === '--preflight') out.preflight = true;
    else if (a === '--headless') out.headless = true;
    else if (a === '--auto-approve') out.autoApprove = true;
    else if (a === '--demo-clicks') out.demoClicks = Math.min(6, Math.max(1, Math.floor(Number(argv[++i]) || 1)));
    else if (a === '--demo-click-gap-ms') out.demoClickGapMs = Math.min(1500, Math.max(0, Math.floor(Number(argv[++i]) || 0)));
    else if (a === '--help' || a === '-h') out.help = true;
  }
  return out;
}

export function readExtensionManifest(extensionDir) {
  const manifestPath = path.join(extensionDir, 'manifest.json');
  if (!fs.existsSync(manifestPath))
    return { ok: false, error: `manifest.json not found in ${extensionDir}`, manifestPath };
  try {
    const parsed = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    const actualVersion = String(parsed.version || '');
    return {
      ok: Boolean(actualVersion),
      manifestPath,
      name: String(parsed.name || ''),
      version: actualVersion,
      manifestVersion: parsed.manifest_version ?? null,
      pinsTestedVersion: PINS.extension.tested_version,
      versionMatchesPins: actualVersion === PINS.extension.tested_version,
      note: actualVersion !== PINS.extension.tested_version
        ? `Unpacked extension version is ${actualVersion} (pins.json tested_version is ${PINS.extension.tested_version}); ${actualVersion} consumer behavior is not yet verified until real run completes.`
        : 'Matches pins.json tested_version.',
    };
  } catch (err) {
    return { ok: false, error: `Failed to parse ${manifestPath}: ${err.message}`, manifestPath };
  }
}

export async function runPreflight(args) {
  const chromeExists = Boolean(args.chromeBin && fs.existsSync(args.chromeBin));
  let chromeExecutable = false;
  if (chromeExists) {
    try {
      fs.accessSync(args.chromeBin, fs.constants.X_OK);
      chromeExecutable = true;
    } catch {}
  }
  const extension = args.extensionDir
    ? readExtensionManifest(args.extensionDir)
    : { ok: false, error: 'missing --extension-dir' };

  const deps = verifyDependencies();
  let patchCheck = { ok: false, detail: 'not checked: dependencies not ok' };
  if (deps.ok) {
    try {
      const core = deps.files['playwright-core/lib/coreBundle.js'];
      const patchText = fs.readFileSync(path.join(SKILL_ROOT, PINS.patch.file), 'utf8');
      const patched = applyUnifiedDiff(core.bytes.toString('utf8'), patchText);
      const postSha = crypto.createHash('sha256').update(patched, 'utf8').digest('hex');
      const matched = postSha === PINS.patch.postimage_sha256;
      patchCheck = {
        ok: matched,
        expectedPostimageSha256: PINS.patch.postimage_sha256,
        actualPostimageSha256: postSha,
        detail: matched ? 'exact preimage -> postimage match' : 'postimage_sha256 mismatch',
      };
    } catch (err) {
      patchCheck = { ok: false, detail: String(err.message || err) };
    }
  }

  let contractCheck = { ok: false, checkedTools: [], problems: ['not checked: dependencies or patch not ok'] };
  if (deps.ok && patchCheck.ok) {
    try {
      contractCheck = await validateDemoContract(loadPinnedPlaywright());
    } catch (err) {
      contractCheck = { ok: false, checkedTools: [], problems: [String(err.message || err)] };
    }
  }

  const ffmpegProbe = spawnSync('ffmpeg', ['-version'], { encoding: 'utf8', timeout: 3000 });
  const ffmpegAvailable = ffmpegProbe.status === 0;

  const ok = chromeExists && chromeExecutable && extension.ok && deps.ok && patchCheck.ok && contractCheck.ok;
  return {
    mode: 'preflight',
    ok,
    checkedAt: new Date().toISOString(),
    chrome: { path: args.chromeBin || null, exists: chromeExists, executable: chromeExecutable },
    extension,
    dependencies: {
      ok: deps.ok,
      root: deps.root,
      problems: deps.ok ? '' : describeProblems(deps.problems),
      expected: {
        '@playwright/mcp': PINS.npm['@playwright/mcp'].version,
        'playwright-core': PINS.npm['playwright-core'].version,
      },
    },
    patch: patchCheck,
    fixtureContract: contractCheck,
    recordingTools: { ffmpegAvailable },
  };
}

// Races any promise against the overall run AbortSignal so no CDP/evaluate/wait call can outlast the <=5m bound.
export function withRunSignal(promise, signal, stage) {
  if (!signal)
    return promise;
  if (signal.aborted)
    return Promise.reject(signal.reason ?? new Error(`D3 run aborted during ${stage}`));
  let onAbort;
  return new Promise((resolve, reject) => {
    let settled = false;
    const done = (fn, val) => {
      if (settled) return;
      settled = true;
      signal.removeEventListener('abort', onAbort);
      fn(val);
    };
    onAbort = () => done(reject, signal.reason ?? new Error(`D3 run timed out during ${stage}`));
    signal.addEventListener('abort', onAbort, { once: true });
    Promise.resolve(promise).then((v) => done(resolve, v), (e) => done(reject, e));
  });
}

function boundedWait(promise, ms) {
  let timer;
  return Promise.race([
    Promise.resolve(promise).finally(() => clearTimeout(timer)),
    new Promise((resolve) => {
      timer = setTimeout(() => resolve({ timedOut: true }), ms);
      timer.unref?.();
    }),
  ]);
}

// Evaluates owner non-interference strictly: requires explicit expected canary, complete drained telemetry,
// keys typed during the agent action window, and zero blurs during that window.
export function evaluateOwnerNonInterference({ expectedOwnerText, telemetryComplete, ownerValue, keysDuringAgent, blursDuringAgent, headless = false, autoApprove = false }) {
  if (headless)
    return { passed: false, verified: false, reason: 'headless_rehearsal_has_no_real_human_typing' };
  if (autoApprove)
    return { passed: false, verified: false, reason: 'auto_approve_demo_has_no_owner_typing_canary' };
  if (!expectedOwnerText)
    return { passed: false, verified: false, reason: 'missing_expected_owner_text_canary' };
  if (!telemetryComplete)
    return { passed: false, verified: false, reason: 'owner_telemetry_not_drained' };
  const exactMatch = ownerValue === expectedOwnerText;
  const passed = exactMatch && keysDuringAgent > 0 && blursDuringAgent === 0;
  return {
    passed,
    verified: true,
    exactMatch,
    reason: passed ? 'ok' : !exactMatch ? 'owner_text_mismatch' : keysDuringAgent <= 0 ? 'no_keys_during_agent_window' : 'blur_during_agent_window',
  };
}

// CDP Page.ScreencastFrameMetadata.timestamp uses Network.TimeSinceEpoch (UTC seconds since
// Unix epoch, double-precision float). Multiplying by 1000 expresses it in UTC epoch ms alongside
// the page's pointerdown Date.now() and Node's receipt Date.now(). Browser/compositor, renderer,
// and Node clocks are separate process readings and are NOT asserted to be synchronized; no
// magic clock-skew margin is claimed as proof. Near-boundary frames carry cross-process clock
// uncertainty, so all frames and timestamps are preserved and the earliest beforePointerDown
// frame with >= minCrimsonPixels is exposed as the representative alongside the raw maximal-count
// pre-frame for parent inspection of earlier actual frames and counter state.
export const SCREENCAST_CLOCK_LIMITS = Object.freeze({
  minValidEpochMs: 1_577_836_800_000, // 2020-01-01T00:00:00Z (rejects monotonic uptime / epoch 0)
  maxValidEpochMs: 4_102_444_800_000, // 2100-01-01T00:00:00Z (rejects ms mistakenly treated as seconds)
  maxAheadOfReceiptMs: 2_000,         // tolerates sub-ms Date.now() truncation & minor clock jitter
  maxLagBehindReceiptMs: 60_000,      // tolerates heavy transport buffering within one run
  minCrimsonPixels: 20,               // minimum target-local crimson pixels to treat a frame as showing the cursor
});

// Classifies one screencast frame's renderer timestamp against the documented CDP TimeSinceEpoch
// clock, sanity-checked against Node receipt time, and compares ONLY valid renderer timestamps
// against page pointerDownAt (Date.now()). Missing or insane timestamps yield beforePointerDown=null
// (unknown) and never fall back to receipt time.
export function classifyScreencastFrameTiming(frame, { pointerDownAt } = {}) {
  const receivedAt = typeof frame?.receivedAt === 'number' && Number.isFinite(frame.receivedAt)
    ? frame.receivedAt
    : (typeof frame?.ts === 'number' && Number.isFinite(frame.ts) ? frame.ts : null);
  const validPointerDownAt = typeof pointerDownAt === 'number' && Number.isFinite(pointerDownAt) ? pointerDownAt : null;
  const receivedBeforePointerDown = receivedAt !== null && validPointerDownAt !== null
    ? receivedAt < validPointerDownAt
    : null;

  const hasRawSec = typeof frame?.rendererTimestampSec === 'number' && Number.isFinite(frame.rendererTimestampSec);
  const rendererTimestampSec = hasRawSec ? frame.rendererTimestampSec : null;
  const rendererTimestampMs = rendererTimestampSec !== null
    ? rendererTimestampSec * 1000
    : (typeof frame?.rendererTimestampMs === 'number' && Number.isFinite(frame.rendererTimestampMs)
      ? frame.rendererTimestampMs
      : null);

  let status = 'ok';
  if (rendererTimestampMs === null) {
    status = frame?.hasMetadataTimestamp ? 'invalid' : 'missing';
  } else if (
    rendererTimestampMs < SCREENCAST_CLOCK_LIMITS.minValidEpochMs ||
    rendererTimestampMs > SCREENCAST_CLOCK_LIMITS.maxValidEpochMs
  ) {
    status = 'epoch_out_of_range';
  } else if (receivedAt !== null) {
    const lagMs = receivedAt - rendererTimestampMs;
    if (lagMs < -SCREENCAST_CLOCK_LIMITS.maxAheadOfReceiptMs)
      status = 'ahead_of_receipt';
    else if (lagMs > SCREENCAST_CLOCK_LIMITS.maxLagBehindReceiptMs)
      status = 'lag_exceeds_window';
  }

  const validRenderer = status === 'ok';
  const deliveryLagMs = validRenderer && receivedAt !== null ? Number((receivedAt - rendererTimestampMs).toFixed(3)) : null;
  const deltaFromPointerDownMs = validRenderer && validPointerDownAt !== null
    ? Number((rendererTimestampMs - validPointerDownAt).toFixed(3))
    : null;
  const beforePointerDown = validRenderer && validPointerDownAt !== null
    ? rendererTimestampMs < validPointerDownAt
    : null;

  return {
    rendererTimestampSec,
    rendererTimestampMs: rendererTimestampMs !== null ? Number(rendererTimestampMs.toFixed(3)) : null,
    status,
    receivedAt,
    deliveryLagMs,
    deltaFromPointerDownMs,
    beforePointerDown,
    receivedBeforePointerDown,
  };
}

// Persists EVERY captured screencast frame + durable timestamp manifest + ffconcat file for parent recording encode.
export function writeScreencastArtifacts(outDir, frames, { pointerDownAt, dispatchPoint, viewportInfo } = {}) {
  const framesDir = path.join(outDir, 'screencast-frames');
  fs.mkdirSync(framesDir, { recursive: true });
  const validPointerDownAt = typeof pointerDownAt === 'number' && Number.isFinite(pointerDownAt) ? pointerDownAt : null;
  const timings = frames.map((f) => classifyScreencastFrameTiming(f, { pointerDownAt: validPointerDownAt }));
  const firstReceivedAt = timings.find((t) => t.receivedAt !== null)?.receivedAt ?? null;
  const firstRendererTimestampMs = timings.find((t) => t.status === 'ok')?.rendererTimestampMs ?? null;
  const playbackTs = (t) => (t.status === 'ok' ? t.rendererTimestampMs : t.receivedAt);

  const manifestFrames = [];
  const ffconcatLines = ['ffconcat version 1.0'];
  let earliestPreCount = 0;
  let earliestPreFile = null;
  let earliestPreDeltaMs = null;
  let rawBestPreCount = 0;
  let rawBestPreFile = null;
  let rawBestPreDeltaMs = null;
  let validRendererTimestamps = 0;
  let missingOrInvalidRendererTimestamps = 0;
  let nonMonotonicRendererTransitions = 0;
  let prevValidRendererMs = null;
  let minDeliveryLagMs = null;
  let maxDeliveryLagMs = null;

  for (let i = 0; i < frames.length; i += 1) {
    const f = frames[i];
    const t = timings[i];
    if (t.status === 'ok') {
      validRendererTimestamps += 1;
      if (prevValidRendererMs !== null && t.rendererTimestampMs < prevValidRendererMs)
        nonMonotonicRendererTransitions += 1;
      prevValidRendererMs = t.rendererTimestampMs;
      if (t.deliveryLagMs !== null) {
        minDeliveryLagMs = minDeliveryLagMs === null ? t.deliveryLagMs : Math.min(minDeliveryLagMs, t.deliveryLagMs);
        maxDeliveryLagMs = maxDeliveryLagMs === null ? t.deliveryLagMs : Math.max(maxDeliveryLagMs, t.deliveryLagMs);
      }
    } else {
      missingOrInvalidRendererTimestamps += 1;
    }

    const fileName = `frame-${String(i).padStart(4, '0')}.png`;
    const fullPath = path.join(framesDir, fileName);
    fs.writeFileSync(fullPath, f.buf);
    const dims = countCrimsonPixelsInPng(f.buf);
    const region = dispatchPoint && dims.ok
      ? targetLocalRegion(dispatchPoint, viewportInfo, { width: dims.width, height: dims.height })
      : null;
    const localScan = region ? countCrimsonPixelsInPng(f.buf, region) : { ok: false, count: 0 };
    if (t.beforePointerDown === true && localScan.ok) {
      if (localScan.count > rawBestPreCount) {
        rawBestPreCount = localScan.count;
        rawBestPreFile = fullPath;
        rawBestPreDeltaMs = t.deltaFromPointerDownMs;
      }
      if (
        localScan.count >= SCREENCAST_CLOCK_LIMITS.minCrimsonPixels &&
        (earliestPreFile === null ||
          (t.deltaFromPointerDownMs !== null &&
            earliestPreDeltaMs !== null &&
            t.deltaFromPointerDownMs < earliestPreDeltaMs))
      ) {
        earliestPreCount = localScan.count;
        earliestPreFile = fullPath;
        earliestPreDeltaMs = t.deltaFromPointerDownMs;
      }
    }

    const curPlayTs = playbackTs(t);
    const nextPlayTs = i + 1 < frames.length ? playbackTs(timings[i + 1]) : (curPlayTs !== null ? curPlayTs + 100 : null);
    const durationSec = curPlayTs !== null && nextPlayTs !== null
      ? Math.max(0.016, Math.min(2.0, (nextPlayTs - curPlayTs) / 1000))
      : 0.1;
    ffconcatLines.push(`file '${path.join('screencast-frames', fileName)}'`);
    ffconcatLines.push(`duration ${durationSec.toFixed(3)}`);
    manifestFrames.push({
      index: i,
      file: path.join('screencast-frames', fileName),
      rendererTimestampSec: t.rendererTimestampSec,
      rendererTimestampMs: t.rendererTimestampMs,
      rendererTimestampStatus: t.status,
      receivedAt: t.receivedAt,
      deliveryLagMs: t.deliveryLagMs,
      relRendererMs: t.status === 'ok' && firstRendererTimestampMs !== null
        ? Number((t.rendererTimestampMs - firstRendererTimestampMs).toFixed(3))
        : null,
      relReceivedMs: t.receivedAt !== null && firstReceivedAt !== null
        ? t.receivedAt - firstReceivedAt
        : null,
      deltaFromPointerDownMs: t.deltaFromPointerDownMs,
      beforePointerDown: t.beforePointerDown,
      receivedBeforePointerDown: t.receivedBeforePointerDown,
      width: dims.width || null,
      height: dims.height || null,
      targetLocalCrimson: localScan.ok ? localScan.count : null,
    });
  }
  if (frames.length) {
    const lastFile = `frame-${String(frames.length - 1).padStart(4, '0')}.png`;
    ffconcatLines.push(`file '${path.join('screencast-frames', lastFile)}'`);
  }

  // Representative pre-pointerdown frame: earliest frame with beforePointerDown === true and
  // >= minCrimsonPixels (20) target-local crimson pixels (no invented clock-skew margin gate).
  const bestPreCount = earliestPreFile !== null ? earliestPreCount : rawBestPreCount;
  const bestPreFile = earliestPreFile;
  const bestPreDeltaMs = earliestPreDeltaMs;

  const preFrameCount = manifestFrames.filter((m) => m.beforePointerDown === true).length;
  const unknownTimingCount = manifestFrames.filter((m) => m.beforePointerDown === null).length;
  const receivedBeforePointerDownCount = manifestFrames.filter((m) => m.receivedBeforePointerDown === true).length;
  const timingSummary = {
    clock: 'cdp_time_since_epoch_ms',
    clockSynchronizationAsserted: false,
    minCrimsonPixels: SCREENCAST_CLOCK_LIMITS.minCrimsonPixels,
    validRendererTimestamps,
    missingOrInvalidRendererTimestamps,
    nonMonotonicRendererTransitions,
    minDeliveryLagMs,
    maxDeliveryLagMs,
    beforePointerDownCount: preFrameCount,
    unknownTimingCount,
    receivedBeforePointerDownCount,
    bestPreDeltaMs,
    earliestPreDeltaMs,
    rawBestPreDeltaMs,
  };

  const manifestPath = path.join(outDir, 'screencast-manifest.json');
  const ffconcatPath = path.join(outDir, 'screencast.ffconcat');
  const manifest = {
    frameCount: frames.length,
    timestampClock: {
      rendererSource: 'CDP Page.ScreencastFrameMetadata.timestamp (Network.TimeSinceEpoch, UTC seconds since Unix epoch)',
      rendererUnit: 'ms (timestamp * 1000)',
      pageEventSource: 'window.__d3.pointerDownAt (page Date.now(), UTC ms since Unix epoch)',
      receiptSource: 'Node Date.now() on Page.screencastFrame receipt (diagnostic only; never used to prove beforePointerDown)',
      clockNote: 'Renderer and page timestamps are separate UTC epoch-ms readings, not asserted to be synchronized; no clock-skew margin is claimed as proof. Near-boundary frames carry cross-process clock uncertainty, so all frames and timestamps are preserved and the parent must inspect earlier actual frames and counter state.',
    },
    startedAt: firstReceivedAt,
    firstRendererTimestampMs,
    pointerDownAt: validPointerDownAt,
    timingSummary,
    framesDir,
    ffconcatPath,
    encodeCommand: `ffmpeg -y -f concat -safe 0 -i "${ffconcatPath}" -vsync vfr -pix_fmt yuv420p "${path.join(outDir, 'd3-recording.mp4')}"`,
    frames: manifestFrames,
  };
  fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2));
  fs.writeFileSync(ffconcatPath, `${ffconcatLines.join('\n')}\n`);
  return {
    manifestPath,
    ffconcatPath,
    framesDir,
    bestPreCount,
    bestPreFile,
    bestPreDeltaMs,
    earliestPreCount,
    earliestPreFile,
    earliestPreDeltaMs,
    rawBestPreCount,
    rawBestPreFile,
    rawBestPreDeltaMs,
    preFrameCount,
    unknownTimingCount,
    timingSummary,
  };
}

// Pure-JS 8-bit RGB/RGBA PNG scanner for #d32d43 / #c32a3f crimson pixels inside an optional target-local region.
export function countCrimsonPixelsInPng(pngBuffer, region = null) {
  if (!Buffer.isBuffer(pngBuffer) || pngBuffer.length < 33)
    return { ok: false, reason: 'invalid_png', count: 0 };
  const sig = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  if (!pngBuffer.subarray(0, 8).equals(sig))
    return { ok: false, reason: 'bad_signature', count: 0 };
  let offset = 8;
  let width = 0;
  let height = 0;
  let bitDepth = 0;
  let colorType = 0;
  const idatChunks = [];
  while (offset + 8 <= pngBuffer.length) {
    const len = pngBuffer.readUInt32BE(offset);
    const type = pngBuffer.toString('ascii', offset + 4, offset + 8);
    const data = pngBuffer.subarray(offset + 8, offset + 8 + len);
    if (type === 'IHDR') {
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
      bitDepth = data[8];
      colorType = data[9];
    } else if (type === 'IDAT') {
      idatChunks.push(data);
    } else if (type === 'IEND') {
      break;
    }
    offset += 12 + len;
  }
  if (bitDepth !== 8 || (colorType !== 2 && colorType !== 6) || !width || !height)
    return { ok: false, reason: `unsupported_png(depth=${bitDepth},colorType=${colorType})`, count: 0 };
  const bpp = colorType === 6 ? 4 : 3;
  const raw = zlib.inflateSync(Buffer.concat(idatChunks));
  const stride = width * bpp;
  const recon = Buffer.alloc(height * stride);
  const paeth = (a, b, c) => {
    const p = a + b - c;
    const pa = Math.abs(p - a);
    const pb = Math.abs(p - b);
    const pc = Math.abs(p - c);
    return pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
  };
  for (let y = 0; y < height; y += 1) {
    const filter = raw[y * (stride + 1)];
    const rowIn = y * (stride + 1) + 1;
    const rowOut = y * stride;
    for (let x = 0; x < stride; x += 1) {
      const val = raw[rowIn + x];
      const a = x >= bpp ? recon[rowOut + x - bpp] : 0;
      const b = y > 0 ? recon[rowOut - stride + x] : 0;
      const c = x >= bpp && y > 0 ? recon[rowOut - stride + x - bpp] : 0;
      let outByte = val;
      if (filter === 1) outByte = (val + a) & 0xff;
      else if (filter === 2) outByte = (val + b) & 0xff;
      else if (filter === 3) outByte = (val + ((a + b) >> 1)) & 0xff;
      else if (filter === 4) outByte = (val + paeth(a, b, c)) & 0xff;
      recon[rowOut + x] = outByte;
    }
  }
  const minX = region ? Math.max(0, Math.floor(region.x)) : 0;
  const minY = region ? Math.max(0, Math.floor(region.y)) : 0;
  const maxX = region ? Math.min(width, Math.ceil(region.x + region.width)) : width;
  const maxY = region ? Math.min(height, Math.ceil(region.y + region.height)) : height;
  let count = 0;
  for (let y = minY; y < maxY; y += 1) {
    const row = y * stride;
    for (let x = minX; x < maxX; x += 1) {
      const idx = row + x * bpp;
      const r = recon[idx];
      const g = recon[idx + 1];
      const b = recon[idx + 2];
      // Match #d32d43 (211,45,67) and press #c32a3f (195,42,63) with anti-aliasing tolerance.
      if (r >= 175 && r <= 230 && g >= 28 && g <= 72 && b >= 45 && b <= 92 && (r - g) >= 115)
        count += 1;
    }
  }
  return { ok: true, width, height, region: { x: minX, y: minY, width: maxX - minX, height: maxY - minY }, count };
}

export function targetLocalRegion(point, viewport, pngDims) {
  const scaleX = viewport?.width ? pngDims.width / viewport.width : 1;
  const scaleY = viewport?.height ? pngDims.height / viewport.height : 1;
  const px = point.x * scaleX;
  const py = point.y * scaleY;
  // Covers the 20x24 arrow + "Ouroboros" capsule (~120x36 CSS px) around the dispatch point.
  return {
    x: px - 24 * scaleX,
    y: py - 24 * scaleY,
    width: 170 * scaleX,
    height: 76 * scaleY,
  };
}

function startFixtureServer() {
  const ownerTelemetry = {
    ready: false,
    readyAt: null,
    lastReceivedAt: 0,
    latest: { value: '', keydownCount: 0, blurCount: 0, focused: false, reportedAt: 0 },
    allKeyTimestamps: [],
    allBlurTimestamps: [],
  };
  const pages = {
    '/owner.html': {
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
      body: `<!doctype html><html><head><title>D3 Owner Window A</title></head>
<body style="font-family:system-ui;padding:24px;background:#ffffff;color:#20232b">
  <h1>Window A — Owner Typing Canary</h1>
  <p>1) Arrange Window A and Window B side-by-side. 2) Click READY below, then focus the box and type the expected canary continuously.</p>
  <button id="ready-btn" style="padding:10px 18px;font-size:14px;font-weight:600;background:#176b49;color:#fff;border:0;border-radius:999px;margin-bottom:14px">READY — Start Agent Actions</button>
  <span id="ready-state" style="margin-left:10px;font-weight:600">WAITING</span>
  <br />
  <textarea id="owner-input" rows="5" cols="48" autofocus placeholder="Type expected canary here during agent clicks"></textarea>
  <pre id="owner-log"></pre>
  <script>
    const ta = document.getElementById('owner-input');
    const log = document.getElementById('owner-log');
    const state = { keydownCount: 0, blurCount: 0, events: [] };
    const post = () => {
      const payload = { value: ta.value, keydownCount: state.keydownCount, blurCount: state.blurCount, focused: document.activeElement === ta, reportedAt: Date.now(), events: state.events.splice(0) };
      log.textContent = 'len=' + ta.value.length + ' keys=' + state.keydownCount + ' blurs=' + state.blurCount + ' focused=' + payload.focused;
      fetch('/owner-telemetry', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }).catch(() => {});
    };
    document.getElementById('ready-btn').addEventListener('click', () => {
      document.getElementById('ready-state').textContent = 'READY';
      ta.focus();
      fetch('/owner-ready', { method: 'POST' }).catch(() => {});
      post();
    });
    ta.addEventListener('keydown', (e) => { state.keydownCount += 1; state.events.push({ kind: 'key', key: e.key, ts: Date.now() }); post(); });
    ta.addEventListener('input', post);
    window.addEventListener('blur', () => { state.blurCount += 1; state.events.push({ kind: 'blur', ts: Date.now() }); post(); });
    window.addEventListener('focus', post);
    setInterval(post, 150);
  </script>
</body></html>`,
    },
    '/target.html': {
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
      body: `<!doctype html><html><head><title>D3 Agent Target Window B</title></head>
<body style="font-family:system-ui;padding:24px;background:#fafbfc;color:#20232b">
  <h1>Window B — Agent Target</h1>
  <div style="display:flex;gap:16px;align-items:center;margin:20px 0">
    <button id="counter-btn" style="padding:12px 24px;font-size:16px;background:#20232b;color:#fff;border:0;border-radius:8px">Increment Counter</button>
    <span id="counter-val" style="font-size:20px;font-weight:600">0</span>
  </div>
  <div style="margin:24px 0">
    <button id="moving-btn" style="padding:10px 18px;background:#176b49;color:#fff;border:0;border-radius:8px;position:relative">Animated Target</button>
    <span id="moving-val">0</span>
  </div>
  <iframe id="child-frame" src="/iframe-child.html" width="340" height="90" style="border:1px solid #ccc;border-radius:8px"></iframe>
  <script>
    window.__d3 = { count: 0, pointerDownAt: null, pointerDownPoint: null, movingCount: 0, movingSettled: false, iframeCount: 0, dpr: window.devicePixelRatio };
    const btn = document.getElementById('counter-btn');
    btn.addEventListener('pointerdown', (e) => {
      window.__d3.pointerDownAt = Date.now();
      window.__d3.pointerDownPoint = { x: e.clientX, y: e.clientY, isTrusted: e.isTrusted };
    });
    btn.addEventListener('click', () => {
      window.__d3.count += 1;
      document.getElementById('counter-val').textContent = String(window.__d3.count);
    });
    // Bounded motion: oscillates for 900 ms after startMoving() (or page load), then settles cleanly at rest.
    const mbtn = document.getElementById('moving-btn');
    window.__startBoundedMotion = (durationMs = 900) => {
      window.__d3.movingSettled = false;
      const started = performance.now();
      const step = (now) => {
        const elapsed = now - started;
        if (elapsed >= durationMs) {
          mbtn.style.left = '0px';
          window.__d3.movingSettled = true;
          return;
        }
        mbtn.style.left = Math.round(Math.sin((elapsed / durationMs) * Math.PI * 2) * 16) + 'px';
        requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    };
    window.__startBoundedMotion(900);
    mbtn.addEventListener('click', () => {
      window.__d3.movingCount += 1;
      document.getElementById('moving-val').textContent = String(window.__d3.movingCount);
    });
    window.addEventListener('message', (e) => {
      if (e.data && e.data.type === 'iframe_clicked') window.__d3.iframeCount = e.data.count;
    });
  </script>
</body></html>`,
    },
    '/iframe-child.html': {
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
      body: `<!doctype html><html><body style="font-family:system-ui;padding:12px;background:#fff">
  <button id="iframe-btn" style="padding:8px 16px;background:#20232b;color:#fff;border:0;border-radius:6px">Iframe Click</button>
  <span id="iframe-val">0</span>
  <script>
    let n = 0;
    document.getElementById('iframe-btn').addEventListener('click', () => {
      n += 1;
      document.getElementById('iframe-val').textContent = String(n);
      parent.postMessage({ type: 'iframe_clicked', count: n }, '*');
    });
  </script>
</body></html>`,
    },
    '/strict-csp.html': {
      headers: {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'none'; script-src 'unsafe-inline'",
      },
      body: `<!doctype html><html><head><title>D3 Strict CSP</title></head>
<body>
  <h1>Strict CSP (style-src 'none')</h1>
  <button id="csp-btn">CSP Action</button>
  <span id="csp-val">0</span>
  <script>
    window.__cspCount = 0;
    document.getElementById('csp-btn').addEventListener('click', () => {
      window.__cspCount += 1;
      document.getElementById('csp-val').textContent = String(window.__cspCount);
    });
  </script>
</body></html>`,
    },
  };
  const requests = [];
  const recordRequest = (method, urlPath, status, bytes) => {
    requests.push({ ts: new Date().toISOString(), method, path: urlPath, status, bytes });
    if (requests.length > 100)
      requests.shift();
  };
  return new Promise((resolve) => {
    const srv = http.createServer((req, res) => {
      const urlPath = new URL(req.url, 'http://127.0.0.1').pathname;
      if (req.method === 'POST' && urlPath === '/owner-ready') {
        ownerTelemetry.ready = true;
        ownerTelemetry.readyAt = Date.now();
        recordRequest(req.method, urlPath, 200, 2);
        res.writeHead(200);
        res.end('ok');
        return;
      }
      if (req.method === 'POST' && urlPath === '/owner-telemetry') {
        const chunks = [];
        req.on('data', (c) => chunks.push(c));
        req.on('end', () => {
          try {
            const data = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            ownerTelemetry.lastReceivedAt = Date.now();
            ownerTelemetry.latest = {
              value: String(data.value ?? ''),
              keydownCount: Number(data.keydownCount ?? 0),
              blurCount: Number(data.blurCount ?? 0),
              focused: Boolean(data.focused),
              reportedAt: Number(data.reportedAt ?? Date.now()),
            };
            for (const ev of data.events || []) {
              if (ev.kind === 'key') ownerTelemetry.allKeyTimestamps.push(ev.ts);
              if (ev.kind === 'blur') ownerTelemetry.allBlurTimestamps.push(ev.ts);
            }
          } catch {}
          recordRequest(req.method, urlPath, 200, 2);
          res.writeHead(200);
          res.end('ok');
        });
        return;
      }
      const entry = pages[urlPath];
      if (!entry) {
        recordRequest(req.method, urlPath, 404, 9);
        res.writeHead(404);
        res.end('not found');
        return;
      }
      recordRequest(req.method, urlPath, 200, Buffer.byteLength(entry.body, 'utf8'));
      res.writeHead(200, entry.headers);
      res.end(entry.body);
    });
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      resolve({ server: srv, baseUrl: `http://127.0.0.1:${port}`, ownerTelemetry, requests });
    });
  });
}

async function stopProcessCleanly(proc, graceMs = 3000) {
  if (!proc)
    return { exited: true, code: null, signal: null };
  if (proc.exitCode !== null || proc.signalCode !== null)
    return { exited: true, code: proc.exitCode, signal: proc.signalCode };
  return await new Promise((resolve) => {
    let settled = false;
    const done = (exited, code, signal) => {
      if (settled) return;
      settled = true;
      clearTimeout(killTimer);
      clearTimeout(giveUpTimer);
      resolve({ exited, code, signal });
    };
    proc.once('exit', (code, signal) => done(true, code, signal));
    try { proc.kill('SIGTERM'); } catch {}
    const killTimer = setTimeout(() => {
      try { proc.kill('SIGKILL'); } catch {}
    }, graceMs);
    const giveUpTimer = setTimeout(() => done(false, null, null), graceMs + 1500);
    killTimer.unref();
    giveUpTimer.unref();
  });
}

async function drainOwnerTelemetry(ownerTelemetry, sinceMs, signal, maxWaitMs = 1500) {
  const end = Date.now() + maxWaitMs;
  while (Date.now() <= end) {
    if (ownerTelemetry.lastReceivedAt >= sinceMs && ownerTelemetry.latest.reportedAt >= sinceMs)
      return true;
    if (signal?.aborted)
      return false;
    await new Promise((r) => setTimeout(r, 80));
  }
  return ownerTelemetry.lastReceivedAt >= sinceMs && ownerTelemetry.latest.reportedAt >= sinceMs;
}

// Headless-only rehearsal helper: connects to the disposable Chrome's own DevToolsActivePort
// (with noDefaults: true so it does not mutate default context emulation), navigates tab 1 to
// targetUrl, opens connectUrl in tab 2, and clicks the real Playwright Extension's "Allow & select"
// button on connect.html. Fails immediately if Chrome exits or errors before DevToolsActivePort appears.
async function approveExtensionInHeadless(profileDir, playwright, connectUrl, targetUrl, chromeDiag, signal) {
  const { port } = await waitForDevToolsPort(profileDir, chromeDiag, signal, { timeoutMs: 15_000, pollMs: 100 });
  const browser = await withRunSignal(
    playwright.chromium.connectOverCDP(`http://127.0.0.1:${port}`, { isLocal: true, noDefaults: true }),
    signal,
    'headless_connect_cdp',
  );
  try {
    const context = browser.contexts()[0];
    if (!context)
      throw new Error('headless_extension_approval_failed: no default BrowserContext over CDP');

    // Ensure targetUrl is open and loaded in the first tab so it appears in the extension's tab list.
    let targetPage = context.pages().find((p) => p.url().startsWith(targetUrl));
    if (!targetPage) {
      targetPage = context.pages()[0] ?? await withRunSignal(context.newPage(), signal, 'headless_new_target_page');
      if (!targetPage.url().startsWith(targetUrl))
        await withRunSignal(targetPage.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 10_000 }), signal, 'headless_goto_target');
    }

    const connectPrefix = connectUrl.split('?')[0];
    const findConnectPage = () => browser.contexts().flatMap((c) => c.pages()).find((p) =>
      p.url().startsWith(connectPrefix) || (p.url().startsWith('chrome-extension://') && p.url().includes('/connect.html')));

    let connectPage = findConnectPage();
    if (!connectPage) {
      connectPage = await withRunSignal(context.newPage(), signal, 'headless_new_connect_page');
      await withRunSignal(connectPage.goto(connectUrl, { waitUntil: 'domcontentloaded', timeout: 10_000 }), signal, 'headless_goto_connect');
    }

    // Select the target tab item and click the extension's Allow/Connect button.
    const targetItem = connectPage.getByText('D3 Agent Target Window B', { exact: false }).first();
    await withRunSignal(targetItem.waitFor({ state: 'visible', timeout: 8000 }), signal, 'headless_wait_tab_list');
    await withRunSignal(targetItem.click(), signal, 'headless_select_tab');
    const allowBtn = connectPage.getByRole('button', { name: /allow|connect/i }).first();
    await withRunSignal(allowBtn.waitFor({ state: 'visible', timeout: 5000 }), signal, 'headless_wait_allow_btn');
    await withRunSignal(allowBtn.click(), signal, 'headless_click_allow');
  } finally {
    await browser.close().catch(() => {});
  }
}

// Inspects live pages after browser_disconnect to observe whether any [data-ouroboros-cursor] host remains.
// Never reports checked: true with zero pages, failed evaluate, or non-numeric/invalid counts.
export async function countLeftoverCursorHostsInPages(pages) {
  const list = Array.isArray(pages) ? pages : Array.from(pages || []);
  const perPage = [];
  let observedPages = 0;
  let failedPages = 0;
  let leftoverHosts = 0;
  for (const p of list) {
    const url = typeof p?.url === 'function' ? p.url() : '';
    if (typeof p?.evaluate !== 'function') {
      failedPages += 1;
      perPage.push({ url, ok: false, count: null, error: 'page has no evaluate function' });
      continue;
    }
    try {
      const rawCount = await p.evaluate(() => {
        const root = typeof document !== 'undefined' ? document.documentElement : null;
        return root ? root.querySelectorAll('[data-ouroboros-cursor]').length : null;
      });
      if (typeof rawCount !== 'number' || !Number.isInteger(rawCount) || rawCount < 0) {
        failedPages += 1;
        perPage.push({
          url,
          ok: false,
          count: null,
          error: `invalid_cursor_host_count(${rawCount === null ? 'null' : typeof rawCount}: ${String(rawCount)})`,
        });
        continue;
      }
      observedPages += 1;
      leftoverHosts += rawCount;
      perPage.push({ url, ok: true, count: rawCount });
    } catch (err) {
      failedPages += 1;
      perPage.push({ url, ok: false, count: null, error: String(err?.message || err) });
    }
  }
  const pageCount = perPage.length;
  const allObserved = pageCount > 0 && failedPages === 0 && observedPages === pageCount;
  return {
    checked: allObserved,
    allObserved,
    pageCount,
    observedPages,
    failedPages,
    leftoverHosts: allObserved ? leftoverHosts : null,
    observedLeftoverHosts: leftoverHosts,
    reason: pageCount === 0
      ? 'no_pages_observed'
      : failedPages > 0
        ? 'partial_or_failed_page_evaluation'
        : 'ok',
    perPage,
  };
}

async function observeDisconnectCleanupInHeadless(profileDir, playwright, chromeDiag, signal) {
  const { port } = await waitForDevToolsPort(profileDir, chromeDiag, signal, { timeoutMs: 5_000, pollMs: 100 });
  const browser = await withRunSignal(
    playwright.chromium.connectOverCDP(`http://127.0.0.1:${port}`, { isLocal: true, noDefaults: true }),
    signal,
    'headless_disconnect_check_cdp',
  );
  try {
    const pages = browser.contexts().flatMap((c) => c.pages());
    return await withRunSignal(countLeftoverCursorHostsInPages(pages), signal, 'headless_disconnect_check_eval');
  } finally {
    await browser.close().catch(() => {});
  }
}

// Resolves the tab's already-attached Playwright main-frame CRSession without calling
// browserContext.newCDPSession(page) (which issues Target.attachToBrowserTarget on the
// browser root session and is rejected by the Playwright Extension with "Not allowed").
export function resolveAttachedPageCdpSession(page) {
  if (!page || typeof page !== 'object')
    throw new Error('Connected session has no attached Playwright page');
  const impl = typeof page._connection?.toImpl === 'function' ? page._connection.toImpl(page) : page;
  const client = impl?.delegate?._mainFrameSession?._client;
  if (!client || typeof client.send !== 'function' || typeof client.on !== 'function')
    throw new Error('Attached Playwright page has no existing main-frame CDP session (_mainFrameSession._client)');
  return client;
}

// Starts a PNG CDP screencast on the tab's already-attached CRSession.
// Playwright's FrameSession._onScreencastFrame is already registered on _mainFrameSession._client
// and sends Page.screencastFrameAck for every frame; we only ack ourselves when no prior
// listener is present (e.g. standalone unit-test stand-ins).
export async function startAttachedPageScreencast(cdp, signal) {
  const frames = [];
  const hadExistingAckListener = typeof cdp.listenerCount === 'function' && cdp.listenerCount('Page.screencastFrame') > 0;
  const onScreencastFrame = async (ev) => {
    const receivedAt = Date.now();
    // Retain CDP Page.ScreencastFrameMetadata.timestamp (Network.TimeSinceEpoch, UTC seconds since
    // Unix epoch) separately from Node receipt time so buffered transport delivery cannot disguise
    // when the renderer actually swapped the frame.
    const hasMetadataTimestamp = ev?.metadata != null
      && Object.prototype.hasOwnProperty.call(ev.metadata, 'timestamp')
      && ev.metadata.timestamp !== undefined
      && ev.metadata.timestamp !== null;
    const rawTs = hasMetadataTimestamp ? ev.metadata.timestamp : null;
    const rendererTimestampSec = typeof rawTs === 'number' && Number.isFinite(rawTs) ? rawTs : null;
    const rendererTimestampMs = rendererTimestampSec !== null ? rendererTimestampSec * 1000 : null;
    frames.push({
      receivedAt,
      hasMetadataTimestamp,
      rendererTimestampSec,
      rendererTimestampMs,
      buf: Buffer.from(ev.data, 'base64'),
    });
    if (!hadExistingAckListener) {
      try { await cdp.send('Page.screencastFrameAck', { sessionId: ev.sessionId }); } catch {}
    }
  };
  const detach = () => {
    if (typeof cdp.off === 'function')
      cdp.off('Page.screencastFrame', onScreencastFrame);
    else if (typeof cdp.removeListener === 'function')
      cdp.removeListener('Page.screencastFrame', onScreencastFrame);
  };
  cdp.on('Page.screencastFrame', onScreencastFrame);
  try {
    await withRunSignal(cdp.send('Page.startScreencast', { format: 'png', everyNthFrame: 1 }), signal, 'start_screencast');
  } catch (err) {
    detach();
    throw err;
  }
  let stopped = false;
  const stop = async ({ suppressError = false } = {}) => {
    if (stopped)
      return;
    stopped = true;
    detach();
    const stopPromise = withRunSignal(cdp.send('Page.stopScreencast'), signal, 'stop_screencast');
    if (suppressError)
      await stopPromise.catch(() => {});
    else
      await stopPromise;
  };
  return { frames, stop };
}

function writeJsonAtomic(filePath, payload) {
  const tmpPath = `${filePath}.tmp-${process.pid}`;
  fs.writeFileSync(tmpPath, JSON.stringify(payload, null, 2));
  fs.renameSync(tmpPath, filePath);
}

// Publishes actual spawned Chrome PID + planned launch geometry + gate paths before agent actions start.
// Explicitly distinguishes planned launch geometry from OS-verified actual window bounds.
export function buildApprovedReadyMetadata({
  chromePid = null,
  outDir = '',
  readyFile = '',
  recordingDoneFile = '',
  targetUrl = '',
  autoApprove = false,
  plannedWindowRect = WINDOW_B_PLANNED_RECT,
} = {}) {
  const rect = {
    x: Number(plannedWindowRect?.x ?? WINDOW_B_PLANNED_RECT.x),
    y: Number(plannedWindowRect?.y ?? WINDOW_B_PLANNED_RECT.y),
    width: Number(plannedWindowRect?.width ?? WINDOW_B_PLANNED_RECT.width),
    height: Number(plannedWindowRect?.height ?? WINDOW_B_PLANNED_RECT.height),
  };
  return {
    approvedAt: new Date().toISOString(),
    chromePid: Number.isInteger(chromePid) && chromePid > 0 ? chromePid : null,
    plannedWindowRect: rect,
    plannedWindowRectString: `${rect.x},${rect.y},${rect.width},${rect.height}`,
    geometryVerifiedAtOs: false,
    geometryNote: 'plannedWindowRect reflects Chrome launch flags (--window-position/--window-size), not OS-verified actual window bounds; parent should query actual window bounds or window ID for chromePid.',
    autoApprove: Boolean(autoApprove),
    targetUrl: targetUrl || null,
    outDir: outDir || null,
    readyFile: readyFile || null,
    recordingDoneFile: recordingDoneFile || null,
    actionsStarted: false,
  };
}

// Runs a bounded repeat sequence of real MCP browser_click calls separate from original Step 1..5 invariants.
// Strictly asserts per-click !isError, !BROWSER_INPUT_UNCONFIRMED, and exact +1 counter increment.
export async function runVisibleDemoClickSequence({
  callTool,
  readCounts,
  visualMark,
  visualsSince,
  targets,
  totalClicks,
  gapMs = 0,
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  signal = null,
}) {
  const repeatClicks = Math.max(0, Math.floor(Number(totalClicks) || 1) - 1);
  const validTargets = Array.isArray(targets) ? targets.filter((t) => t && t.ref && t.element && t.counterKey) : [];
  if (repeatClicks === 0) {
    return {
      requestedTotalClicks: totalClicks,
      repeatClicksExecuted: 0,
      expectedRepeatClicks: 0,
      gapMs,
      targetsAvailable: validTargets.length > 0,
      passed: true,
      steps: [],
      initialCounts: null,
      finalCounts: null,
      visuals: [],
    };
  }
  if (validTargets.length === 0) {
    return {
      requestedTotalClicks: totalClicks,
      repeatClicksExecuted: 0,
      expectedRepeatClicks: repeatClicks,
      gapMs,
      targetsAvailable: false,
      passed: false,
      reason: 'no_valid_demo_targets',
      steps: [],
      initialCounts: null,
      finalCounts: null,
      visuals: [],
    };
  }
  const seqVisualMark = typeof visualMark === 'function' ? visualMark() : 0;
  const initialCounts = await withRunSignal(readCounts(), signal, 'demo_seq_initial_counts');
  const steps = [];
  for (let i = 0; i < repeatClicks; i += 1) {
    const t = validTargets[i % validTargets.length];
    if (gapMs > 0)
      await withRunSignal(sleep(gapMs), signal, `demo_seq_gap_${i}`);
    const beforeCounts = await withRunSignal(readCounts(), signal, `demo_seq_before_${i}`);
    const res = await withRunSignal(callTool('browser_click', { element: t.element, target: t.ref }), signal, `demo_seq_click_${i}`);
    const text = (res?.content || []).map((c) => c.text || '').join('\n');
    const isError = Boolean(res?.isError);
    const unconfirmed = text.includes('BROWSER_INPUT_UNCONFIRMED');
    const afterCounts = await withRunSignal(readCounts(), signal, `demo_seq_after_${i}`);
    const beforeCount = typeof beforeCounts?.[t.counterKey] === 'number' ? beforeCounts[t.counterKey] : null;
    const afterCount = typeof afterCounts?.[t.counterKey] === 'number' ? afterCounts[t.counterKey] : null;
    const delta = beforeCount !== null && afterCount !== null ? afterCount - beforeCount : null;
    const incremented = delta === 1;
    steps.push({
      index: i,
      element: t.element,
      counterKey: t.counterKey,
      isError,
      unconfirmed,
      beforeCount,
      afterCount,
      delta,
      incremented,
      passed: !isError && !unconfirmed && incremented,
    });
  }
  if (gapMs > 0)
    await withRunSignal(sleep(gapMs), signal, 'demo_seq_final_dwell');
  const finalCounts = await withRunSignal(readCounts(), signal, 'demo_seq_final_counts');
  const visuals = typeof visualsSince === 'function' ? visualsSince(seqVisualMark) : [];
  const passed = steps.length === repeatClicks && steps.every((s) => s.passed);
  return {
    requestedTotalClicks: totalClicks,
    repeatClicksExecuted: steps.length,
    expectedRepeatClicks: repeatClicks,
    gapMs,
    targetsAvailable: true,
    passed,
    steps,
    initialCounts,
    finalCounts,
    visuals,
  };
}

// Bounded pre-teardown gate allowing a parent OS recorder to finish recording Window B
// before Chrome closes (prevents region recording from capturing desktop content after Window B exits).
// Strictly bounded by timeoutMs, runAbort.signal, and Chrome exit — never leaves a permanent process.
export async function waitForRecordingFinishedGate({
  markerFile,
  timeoutMs = 30_000,
  signal = null,
  chromeDiag = null,
  pollMs = 150,
} = {}) {
  if (!markerFile)
    return { configured: false, waitedMs: 0, reason: 'not_configured', markerFile: null };
  const startedAt = Date.now();
  const boundedTimeoutMs = Math.max(0, Number(timeoutMs) || 0);
  const deadline = startedAt + boundedTimeoutMs;
  for (;;) {
    if (fs.existsSync(markerFile))
      return { configured: true, waitedMs: Date.now() - startedAt, reason: 'marker_seen', markerFile };
    if (chromeDiag?.spawnError || chromeDiag?.exited)
      return { configured: true, waitedMs: Date.now() - startedAt, reason: 'chrome_exited', markerFile };
    if (signal?.aborted)
      return { configured: true, waitedMs: Date.now() - startedAt, reason: 'aborted', markerFile };
    const remaining = deadline - Date.now();
    if (remaining <= 0)
      return { configured: true, waitedMs: Date.now() - startedAt, reason: 'timeout', markerFile };
    await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        unsubExit();
        signal?.removeEventListener?.('abort', finish);
        resolve();
      };
      const timer = setTimeout(finish, Math.min(pollMs, remaining));
      const unsubExit = chromeDiag ? chromeDiag.onExit(finish) : () => {};
      signal?.addEventListener?.('abort', finish, { once: true });
    });
  }
}

// Publishes actions-finished.json (including any error/timeout status) and runs the bounded
// recording-finished gate in finally BEFORE Chrome teardown on both success and post-READY error paths.
// Bounded by recordingDoneTimeoutMs, remaining active run budget, abort signal, and Chrome exit;
// any hold termination (timeout, abort, or Chrome exit) proceeds directly to Chrome teardown, so
// parent must stop its OS recorder promptly upon seeing actions-finished.json or hold expiry.
export async function finalizeRecordingHoldBeforeTeardown({
  headless = false,
  outDir = '',
  chromePid = null,
  approvedReadyPublished = false,
  error = null,
  timedOut = false,
  recordingDoneFile = '',
  recordingDoneTimeoutMs = 30_000,
  remainingActiveMs = 30_000,
  disconnectCleanup = null,
  signal = null,
  chromeDiag = null,
  writeJson = writeJsonAtomic,
  waitGate = waitForRecordingFinishedGate,
} = {}) {
  if (headless) {
    return {
      actionsFinishedMeta: null,
      recordingFinishedGate: { configured: false, waitedMs: 0, reason: 'not_configured', markerFile: null },
    };
  }
  const effectiveTimeoutMs = Math.max(0, Math.min(Number(recordingDoneTimeoutMs) || 0, Math.max(0, Number(remainingActiveMs) || 0)));
  const actionsFinishedMeta = {
    finishedAt: new Date().toISOString(),
    chromePid: Number.isInteger(chromePid) && chromePid > 0 ? chromePid : null,
    approvedReadyPublished: Boolean(approvedReadyPublished),
    error: error || null,
    timedOut: Boolean(timedOut),
    recordingDoneFile: recordingDoneFile || null,
    recordingDoneTimeoutMs: Number(recordingDoneTimeoutMs) || 0,
    effectiveHoldTimeoutMs: effectiveTimeoutMs,
    disconnectCleanupChecked: Boolean(disconnectCleanup?.checked),
    leftoverHosts: disconnectCleanup?.leftoverHosts ?? null,
    holdNote: 'Window B stays open only until recordingDoneFile appears, effectiveHoldTimeoutMs elapses, run abort fires, or Chrome exits; parent must stop its OS recorder promptly when actions-finished.json appears or any hold termination occurs.',
  };
  if (outDir) {
    try {
      writeJson(path.join(outDir, 'actions-finished.json'), actionsFinishedMeta);
    } catch {}
  }
  if (!recordingDoneFile) {
    return {
      actionsFinishedMeta,
      recordingFinishedGate: { configured: false, waitedMs: 0, reason: 'not_configured', markerFile: null },
    };
  }
  if (!approvedReadyPublished) {
    return {
      actionsFinishedMeta,
      recordingFinishedGate: {
        configured: true,
        waitedMs: 0,
        reason: 'not_ready_for_recording',
        markerFile: recordingDoneFile,
      },
    };
  }
  const recordingFinishedGate = await waitGate({
    markerFile: recordingDoneFile,
    timeoutMs: effectiveTimeoutMs,
    signal,
    chromeDiag,
  });
  return { actionsFinishedMeta, recordingFinishedGate };
}

async function main() {
  const args = parseArgs(process.argv);
  if (args.help) {
    console.log([
      'Usage: OUROBOROS_CHROME_NODE_MODULES=<dir>/node_modules node tests/chrome_browser/demo_d3_headed.mjs \\',
      '  --chrome-bin <path-to-chrome-for-testing> \\',
      '  --extension-dir <path-to-unpacked-playwright-extension> \\',
      '  [--preflight] [--headless] [--auto-approve] \\',
      '  [--demo-clicks <1..6>] [--demo-click-gap-ms <0..1500>] \\',
      '  [--expected-owner-text "<exact canary typed in Window A>"] \\',
      '  [--out-dir <dir>] [--timeout-ms <ms<=300000>] [--page-scale <factor>] [--dpr <factor>] \\',
      '  [--ready-file <path>] [--recording-done-file <path>] [--recording-done-timeout-ms <ms<=60000>]',
    ].join('\n'));
    process.exit(0);
  }

  if (args.preflight) {
    const pre = await runPreflight(args);
    if (args.outDir) {
      fs.mkdirSync(args.outDir, { recursive: true });
      fs.writeFileSync(path.join(args.outDir, 'preflight-report.json'), JSON.stringify(pre, null, 2));
    }
    console.log(JSON.stringify(pre, null, 2));
    process.exit(pre.ok ? 0 : 1);
  }

  if (!args.chromeBin || !args.extensionDir) {
    console.error('Error: --chrome-bin and --extension-dir are required (or run with --help).');
    process.exit(2);
  }
  const pre = await runPreflight(args);
  if (!pre.ok) {
    console.error('Preflight failed; refusing to launch Chrome:');
    console.error(JSON.stringify(pre, null, 2));
    process.exit(1);
  }

  fs.mkdirSync(args.outDir, { recursive: true });
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ouroboros-d3-profile-'));
  const fixture = await startFixtureServer();
  const guardToken = crypto.randomBytes(32).toString('hex');
  const guardPolicy = coreLikePolicy();
  const guard = await startMockGuard({
    token: guardToken,
    decide: (message) => {
      if ('armed' in message)
        return { armed: true, capabilities: { embedded_resources: true } };
      return guardPolicy(message);
    },
  });
  const loadedPw = loadPinnedPlaywright();
  const core = createDemoServerCore({
    endpoint: guard.endpoint,
    token: guardToken,
    runtime: loadedPw,
  });

  const runStartedAt = Date.now();
  const activeBudgetMs = Math.max(15_000, args.timeoutMs - CLEANUP_BUDGET_MS);
  const runAbort = new AbortController();
  const report = {
    startedAt: new Date().toISOString(),
    mode: args.headless ? 'headless_rehearsal' : (args.autoApprove ? 'headed_auto_approve_demo' : 'headed'),
    bounds: { totalTimeoutMs: args.timeoutMs, activeBudgetMs, reservedCleanupMs: CLEANUP_BUDGET_MS },
    pins: {
      mcp: PINS.npm['@playwright/mcp'].version,
      playwrightCore: PINS.npm['playwright-core'].version,
      extensionTested: PINS.extension.tested_version,
    },
    extension: pre.extension,
    args: {
      headless: args.headless,
      autoApprove: args.autoApprove,
      demoClicks: args.demoClicks,
      demoClickGapMs: args.demoClickGapMs,
      readyFile: args.readyFile || null,
      recordingDoneFile: args.recordingDoneFile || null,
      recordingDoneTimeoutMs: args.recordingDoneTimeoutMs,
      pageScaleEmulation: args.pageScale,
      dpr: args.dpr || 'system',
      expectedOwnerTextSupplied: Boolean(args.expectedOwnerText),
    },
    baseUrl: fixture.baseUrl,
    outDir: args.outDir,
    evidenceLayer: 'cdp_renderer_screencast_frame',
    desktopVisibilityNote: args.headless
      ? 'Headless rehearsal (--headless=new): proves renderer pixels and real extension relay flow only; does NOT prove OS desktop visibility or human typing non-interference.'
      : args.autoApprove
        ? 'Automated headed presentation (--auto-approve): proves real extension relay and composited renderer pixels in Window B; does NOT prove human typing non-interference (no Window A canary) or OS-level desktop visibility (must be verified separately by parent/operator OS desktop capture).'
        : 'CDP Page.startScreencast proves composited renderer pixels in Window B before pointerdown; OS-level desktop visibility/non-occlusion must be verified separately by parent/operator desktop recording.',
    timedOut: false,
    error: null,
    checks: {},
    diagnostics: {},
    criteria: {},
    rehearsalPassed: false,
    headedDemoPassed: false,
    headedHarnessPassed: false,
    fullD3Passed: false,
    passed: false,
  };

  const hardTimer = setTimeout(() => {
    report.timedOut = true;
    runAbort.abort(new Error(`D3 active budget (${activeBudgetMs}ms of ${args.timeoutMs}ms total) exceeded`));
  }, activeBudgetMs);
  hardTimer.unref();

  let chromeProc = null;
  let chromeDiag = null;
  let ownerWindowProc = null;
  let ownerDiag = null;
  let approvedReadyPublished = false;
  let disconnectCleanup = { checked: false, reason: 'not_reached' };
  const writeReport = () => {
    try {
      if (chromeDiag)
        report.diagnostics.chromeProcess = chromeDiag.summary();
      if (ownerDiag)
        report.diagnostics.ownerProcess = ownerDiag.summary();
      report.diagnostics.fixtureRequests = [...fixture.requests];
      fs.writeFileSync(path.join(args.outDir, 'd3-report.json'), JSON.stringify(report, null, 2));
    } catch {}
  };

  try {
    const connectRes = await withRunSignal(core.callTool('browser_connect', {}, runAbort.signal), runAbort.signal, 'browser_connect');
    const connectText = (connectRes.content || []).map((c) => c.text || '').join('\n');
    const urlMatch = connectText.match(/chrome-extension:\/\/\S+/);
    if (!urlMatch)
      throw new Error(`browser_connect did not return an approval URL:\n${connectText}`);
    const connectUrl = urlMatch[0];
    const targetUrl = `${fixture.baseUrl}/target.html`;

    const chromeArgv = buildChromeLaunchArgs({
      profileDir,
      extensionDir: args.extensionDir,
      headless: args.headless,
      autoApprove: args.autoApprove,
      dpr: args.dpr,
      targetUrl,
      connectUrl,
    });

    // Window B (agent target; in --headless or --auto-approve mode launches with ONE initial URL and opens connectUrl via CDP)
    chromeProc = spawn(args.chromeBin, chromeArgv, { stdio: ['ignore', 'pipe', 'pipe'] });
    chromeDiag = attachProcessDiagnostics(chromeProc, {
      label: 'chrome',
      outDir: args.outDir,
      command: args.chromeBin,
      argv: chromeArgv,
    });

    if (args.headless || args.autoApprove) {
      await approveExtensionInHeadless(profileDir, loadedPw.playwright, connectUrl, targetUrl, chromeDiag, runAbort.signal);
    } else {
      // Window A (owner typing canary window, separate Chrome window in the same disposable profile)
      await withRunSignal(new Promise((r) => setTimeout(r, 800)), runAbort.signal, 'launch_owner_window');
      const ownerArgv = buildOwnerWindowLaunchArgs({
        profileDir,
        ownerUrl: `${fixture.baseUrl}/owner.html`,
      });
      ownerWindowProc = spawn(args.chromeBin, ownerArgv, { stdio: ['ignore', 'pipe', 'pipe'] });
      ownerDiag = attachProcessDiagnostics(ownerWindowProc, {
        label: 'owner-window',
        outDir: args.outDir,
        command: args.chromeBin,
        argv: ownerArgv,
      });

      console.log('Disposable two-window Chrome launched.');
      console.log('Step 1: In Window B connect tab, select "D3 Agent Target Window B" and click "Allow & select".');
      console.log('Step 2: In Window A ("D3 Owner Window A"), click "READY — Start Agent Actions" and type the expected canary continuously.');
    }

    // Wait for extension approval under runAbort.signal; fail fast if Chrome exits or the connection closes.
    while (core.connection?.state !== 'ready') {
      if (chromeDiag?.spawnError || chromeDiag?.exited)
        throw new Error(`Chrome exited before extension connection became ready (${chromeDiag.failureDetail()})`);
      if (core.connection?.state === 'closed')
        throw new Error(`Extension connection closed before ready: ${core.connection.reason || 'unknown reason'}`);
      if (runAbort.signal.aborted)
        throw runAbort.signal.reason;
      await withRunSignal(new Promise((r) => setTimeout(r, 250)), runAbort.signal, 'extension_approval');
    }

    // Publish actual Chrome PID + ready metadata before actions so parent can inspect/bind Window B
    // and start bounded OS recording before releasing the READY gate.
    if (!args.headless) {
      const readyMeta = buildApprovedReadyMetadata({
        chromePid: chromeProc?.pid ?? null,
        outDir: args.outDir,
        readyFile: args.readyFile,
        recordingDoneFile: args.recordingDoneFile,
        targetUrl,
        autoApprove: args.autoApprove,
      });
      writeJsonAtomic(path.join(args.outDir, 'approved-ready.json'), readyMeta);
      approvedReadyPublished = true;
      report.diagnostics.approvedReady = readyMeta;
    }

    // Explicit READY gate in headed mode (never clicks immediately after approval).
    if (!args.headless) {
      const readyDeadline = Date.now() + args.readyTimeoutMs;
      while (!fixture.ownerTelemetry.ready && !(args.readyFile && fs.existsSync(args.readyFile))) {
        if (chromeDiag?.spawnError || chromeDiag?.exited)
          throw new Error(`Chrome exited while waiting for READY gate (${chromeDiag.failureDetail()})`);
        if (runAbort.signal.aborted)
          throw runAbort.signal.reason;
        if (Date.now() > readyDeadline)
          throw new Error(`Timed out waiting for explicit READY gate (${args.readyTimeoutMs}ms).`);
        await withRunSignal(new Promise((r) => setTimeout(r, 200)), runAbort.signal, 'ready_gate');
      }
    }

    const page = core.connection.backend()?._context?.currentTab?.()?.page ?? core.connection.context()?.pages?.()?.[0];
    if (!page)
      throw new Error('Connected session has no attached Playwright page');
    const cdp = resolveAttachedPageCdpSession(page);
    if (args.pageScale !== 1)
      await withRunSignal(cdp.send('Emulation.setPageScaleFactor', { pageScaleFactor: args.pageScale }), runAbort.signal, 'page_scale');

    const viewportInfo = await withRunSignal(page.evaluate(() => ({
      width: window.innerWidth,
      height: window.innerHeight,
      dpr: window.devicePixelRatio,
      visualScale: window.visualViewport ? window.visualViewport.scale : 1,
    })), runAbort.signal, 'viewport_info');

    // Capture baseline PNG BEFORE any agent click (must have 0 crimson pixels in target-local region).
    const baselineShot = await withRunSignal(cdp.send('Page.captureScreenshot', { format: 'png' }), runAbort.signal, 'baseline_shot');
    const baselineBuf = Buffer.from(baselineShot.data, 'base64');
    fs.writeFileSync(path.join(args.outDir, 'baseline-before-click.png'), baselineBuf);

    // Start CDP screencast on the existing attached page session to capture ALL composited renderer frames during glide + press + click.
    const screencastSession = await startAttachedPageScreencast(cdp, runAbort.signal);
    const { frames } = screencastSession;

    const agentWindowStart = Date.now();
    let clickRes;
    let mainVisuals;
    try {
      // 1. Main-frame button click via real chrome_browser MCP tools.
      const snapBefore = await withRunSignal(core.callTool('browser_snapshot', {}, runAbort.signal), runAbort.signal, 'snap_before');
      const snapText = (snapBefore.content || []).map((c) => c.text || '').join('\n');
      const refMatch = snapText.match(/button "Increment Counter" \[ref=([^\]]+)\]/);
      if (!refMatch)
        throw new Error(`Could not find Increment Counter ref in snapshot:\n${snapText}`);

      const mainVisualMark = core.cursor.visualMark();
      clickRes = await withRunSignal(core.callTool('browser_click', { element: 'Increment Counter', target: refMatch[1] }, runAbort.signal), runAbort.signal, 'main_click');
      mainVisuals = core.cursor.visualsSince(mainVisualMark);
      await withRunSignal(new Promise((r) => setTimeout(r, 220)), runAbort.signal, 'post_click_settle');
      await screencastSession.stop();
      if (!args.headless && args.demoClickGapMs > 220)
        await withRunSignal(new Promise((r) => setTimeout(r, args.demoClickGapMs - 220)), runAbort.signal, 'demo_post_click_dwell');
    } finally {
      await screencastSession.stop({ suppressError: true });
    }

    const pageFacts = await withRunSignal(page.evaluate(() => ({
      d3: window.__d3,
      bodyText: document.body.innerText,
    })), runAbort.signal, 'page_facts');

    // Preserve ALL screencast frames + durable timestamp manifest + ffconcat for playable recording.
    const dispatchPoint = pageFacts.d3.pointerDownPoint || { x: 100, y: 100 };
    const baselineDims = countCrimsonPixelsInPng(baselineBuf);
    const localRegion = targetLocalRegion(dispatchPoint, viewportInfo, { width: baselineDims.width || 1, height: baselineDims.height || 1 });
    const baselineLocalScan = countCrimsonPixelsInPng(baselineBuf, localRegion);
    const screencast = writeScreencastArtifacts(args.outDir, frames, {
      pointerDownAt: pageFacts.d3.pointerDownAt,
      dispatchPoint,
      viewportInfo,
    });

    // 2. Capture fence verification on browser_take_screenshot.
    const shotRes = await withRunSignal(core.callTool('browser_take_screenshot', { type: 'png', scale: 'css' }, runAbort.signal), runAbort.signal, 'fenced_screenshot');
    const shotImage = (shotRes.content || []).find((c) => c.type === 'image');
    let fenceLocalScan = { ok: false, count: -1 };
    if (shotImage?.data) {
      const shotBuf = Buffer.from(shotImage.data, 'base64');
      fs.writeFileSync(path.join(args.outDir, 'fenced-screenshot.png'), shotBuf);
      const sDims = countCrimsonPixelsInPng(shotBuf);
      const sRegion = targetLocalRegion(dispatchPoint, viewportInfo, { width: sDims.width || 1, height: sDims.height || 1 });
      fenceLocalScan = countCrimsonPixelsInPng(shotBuf, sRegion);
    }

    // 3. ARIA snapshot & innerText cleanliness.
    const snapAfter = await withRunSignal(core.callTool('browser_snapshot', {}, runAbort.signal), runAbort.signal, 'snap_after');
    const snapAfterText = (snapAfter.content || []).map((c) => c.text || '').join('\n');

    // 4. Bounded animated target click (triggers 900 ms bounded motion that settles cleanly, then verifies click succeeds once).
    const movingRef = snapAfterText.match(/button "Animated Target" \[ref=([^\]]+)\]/);
    let movingOutcome = { attempted: false, isError: true, movingCount: 0, movingSettled: false };
    if (movingRef) {
      await withRunSignal(page.evaluate(() => window.__startBoundedMotion(900)), runAbort.signal, 'start_bounded_motion');
      const mRes = await withRunSignal(core.callTool('browser_click', { element: 'Animated Target', target: movingRef[1] }, runAbort.signal), runAbort.signal, 'moving_click');
      const mFacts = await withRunSignal(page.evaluate(() => ({ movingCount: window.__d3.movingCount, movingSettled: window.__d3.movingSettled })), runAbort.signal, 'moving_facts');
      movingOutcome = { attempted: true, isError: Boolean(mRes.isError), ...mFacts };
    }

    // 5. Iframe G10 fail-before diagnostic (recorded separately; diagnostic coverage only, not full iframe parity claim).
    const iframeRef = snapAfterText.match(/button "Iframe Click" \[ref=([^\]]+)\]/);
    let iframeOutcome = { attempted: false, diagnosticOnly: true };
    if (iframeRef) {
      const iMark = core.cursor.visualMark();
      const iRes = await withRunSignal(core.callTool('browser_click', { element: 'Iframe Click', target: iframeRef[1] }, runAbort.signal), runAbort.signal, 'iframe_click');
      const iText = (iRes.content || []).map((c) => c.text || '').join('\n');
      const iCount = await withRunSignal(page.evaluate(() => window.__d3.iframeCount), runAbort.signal, 'iframe_count');
      iframeOutcome = {
        attempted: true,
        diagnosticOnly: true,
        isError: Boolean(iRes.isError),
        iframeCount: iCount,
        unconfirmed: iText.includes('BROWSER_INPUT_UNCONFIRMED'),
        confirmed: !iRes.isError && iCount === 1 && !iText.includes('BROWSER_INPUT_UNCONFIRMED'),
        visuals: core.cursor.visualsSince(iMark),
      };
    }

    // 5b. Optional bounded repeat sequence of real MCP clicks across distinct targets for visible presentation
    // (separate from original Step 1..5 invariants; asserts !isError, !unconfirmed, and +1 count increment per click).
    let demoSequence = null;
    if (!args.headless && args.demoClicks > 1) {
      const seqTargets = [
        { element: 'Increment Counter', ref: snapAfterText.match(/button "Increment Counter" \[ref=([^\]]+)\]/)?.[1], counterKey: 'count' },
        { element: 'Animated Target', ref: movingRef?.[1], counterKey: 'movingCount' },
      ].filter((t) => t.ref);
      demoSequence = await runVisibleDemoClickSequence({
        callTool: (name, toolArgs) => core.callTool(name, toolArgs, runAbort.signal),
        readCounts: () => page.evaluate(() => ({ count: window.__d3.count, movingCount: window.__d3.movingCount })),
        visualMark: () => core.cursor.visualMark(),
        visualsSince: (mark) => core.cursor.visualsSince(mark),
        targets: seqTargets,
        totalClicks: args.demoClicks,
        gapMs: args.demoClickGapMs,
        sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
        signal: runAbort.signal,
      });
    }

    // 6. Strict CSP fixture (/strict-csp.html with style-src 'none').
    await withRunSignal(core.callTool('browser_navigate', { url: `${fixture.baseUrl}/strict-csp.html` }, runAbort.signal), runAbort.signal, 'nav_csp');
    const cspSnap = await withRunSignal(core.callTool('browser_snapshot', {}, runAbort.signal), runAbort.signal, 'snap_csp');
    const cspSnapText = (cspSnap.content || []).map((c) => c.text || '').join('\n');
    const cspRef = cspSnapText.match(/button "CSP Action" \[ref=([^\]]+)\]/);
    let cspOutcome = { attempted: false, isError: true, cspCount: 0, visuals: [] };
    if (cspRef) {
      const cspVMark = core.cursor.visualMark();
      const cspRes = await withRunSignal(core.callTool('browser_click', { element: 'CSP Action', target: cspRef[1] }, runAbort.signal), runAbort.signal, 'csp_click');
      const cspCount = await withRunSignal(page.evaluate(() => window.__cspCount), runAbort.signal, 'csp_count');
      cspOutcome = {
        attempted: true,
        isError: Boolean(cspRes.isError),
        cspCount,
        visuals: core.cursor.visualsSince(cspVMark),
      };
    }

    // 7. Hidden background tab (must skip glide with status === 'hidden_tab' and glideMs === 0).
    await withRunSignal(core.callTool('browser_tabs', { action: 'new', url: `${fixture.baseUrl}/target.html` }, runAbort.signal), runAbort.signal, 'new_hidden_tab');
    const hiddenVisualMark = core.cursor.visualMark();
    const hiddenSnap = await withRunSignal(core.callTool('browser_snapshot', {}, runAbort.signal), runAbort.signal, 'snap_hidden');
    const hiddenRef = ((hiddenSnap.content || []).map((c) => c.text || '').join('\n')).match(/button "Increment Counter" \[ref=([^\]]+)\]/);
    let hiddenClickError = true;
    if (hiddenRef) {
      const hRes = await withRunSignal(core.callTool('browser_click', { element: 'Increment Counter', target: hiddenRef[1] }, runAbort.signal), runAbort.signal, 'hidden_click');
      hiddenClickError = Boolean(hRes.isError);
    }
    const hiddenVisuals = core.cursor.visualsSince(hiddenVisualMark);

    const agentWindowEnd = Date.now();

    // 8. Disconnect cleanup.
    await withRunSignal(core.callTool('browser_disconnect', {}, runAbort.signal), runAbort.signal, 'disconnect');
    disconnectCleanup = { checked: false, reason: 'no_devtools_port_in_headed_mode' };
    if (args.headless || args.autoApprove) {
      try {
        disconnectCleanup = await observeDisconnectCleanupInHeadless(profileDir, loadedPw.playwright, chromeDiag, runAbort.signal);
      } catch (err) {
        disconnectCleanup = { checked: false, reason: `disconnect_check_failed: ${String(err?.message || err)}` };
      }
    }

    // Drain asynchronous Window A owner telemetry in manual headed mode (auto-approve launches no Window A).
    const telemetryComplete = (args.headless || args.autoApprove)
      ? false
      : await drainOwnerTelemetry(fixture.ownerTelemetry, agentWindowEnd, runAbort.signal, 1500);
    const keysDuringAgent = fixture.ownerTelemetry.allKeyTimestamps.filter((t) => t >= agentWindowStart && t <= agentWindowEnd).length;
    const blursDuringAgent = fixture.ownerTelemetry.allBlurTimestamps.filter((t) => t >= agentWindowStart && t <= agentWindowEnd).length;
    const ownerValue = fixture.ownerTelemetry.latest.value;
    const ownerEval = evaluateOwnerNonInterference({
      expectedOwnerText: args.expectedOwnerText,
      telemetryComplete,
      ownerValue,
      keysDuringAgent,
      blursDuringAgent,
      headless: args.headless,
      autoApprove: args.autoApprove,
    });

    report.checks = {
      viewportInfo,
      pageScaleEmulation: {
        requested: args.pageScale,
        measuredVisualViewportScale: viewportInfo.visualScale,
        isBrowserZoom: false,
        note: 'CDP Emulation.setPageScaleFactor emulates visual-viewport pinch scale, not Chrome browser zoom.',
      },
      mainClick: {
        counterIncremented: pageFacts.d3.count === 1,
        clickToolError: Boolean(clickRes.isError),
        pointerDownAt: pageFacts.d3.pointerDownAt,
        pointerDownPoint: pageFacts.d3.pointerDownPoint,
        visuals: mainVisuals,
        baselineTargetLocalCrimson: baselineLocalScan.count,
        screencastFramesTotal: frames.length,
        screencastFramesBeforePointerDown: screencast.preFrameCount,
        screencastFramesUnknownTiming: screencast.unknownTimingCount,
        screencastTiming: screencast.timingSummary,
        crimsonPixelsBeforePointerDownInTargetRegion: screencast.bestPreCount,
        beforePointerDownPng: screencast.bestPreFile,
        beforePointerDownDeltaMs: screencast.bestPreDeltaMs,
        earliestPreCount: screencast.earliestPreCount,
        earliestPrePng: screencast.earliestPreFile,
        earliestPreDeltaMs: screencast.earliestPreDeltaMs,
        rawBestPreCount: screencast.rawBestPreCount,
        rawBestPrePng: screencast.rawBestPreFile,
        rawBestPreDeltaMs: screencast.rawBestPreDeltaMs,
        screencastManifest: screencast.manifestPath,
        screencastFfconcat: screencast.ffconcatPath,
      },
      disconnectCleanup,
      captureFence: {
        fencedScreenshotTargetLocalCrimson: fenceLocalScan.count,
        noOuroborosInSnapshot: !snapAfterText.includes('Ouroboros'),
        noOuroborosInBodyInnerText: !pageFacts.bodyText.includes('Ouroboros'),
      },
      ownerWindowA: {
        readyAt: fixture.ownerTelemetry.readyAt,
        agentWindowStart,
        agentWindowEnd,
        telemetryComplete,
        keysDuringAgent,
        blursDuringAgent,
        ownerValueLength: ownerValue.length,
        ...ownerEval,
      },
      animatedTarget: movingOutcome,
      strictCsp: cspOutcome,
      hiddenTab: {
        clickToolError: hiddenClickError,
        visuals: hiddenVisuals,
      },
      ...(demoSequence ? { visibleDemoSequence: demoSequence } : {}),
    };

    report.diagnostics.iframeG10 = iframeOutcome;
    if (demoSequence)
      report.diagnostics.visibleDemoSequence = demoSequence;

    const hiddenSkipped = hiddenVisuals.some((v) => v.status === 'hidden_tab' && v.glideMs === 0);
    const coreCriteria = {
      mainEffectSucceeded: pageFacts.d3.count === 1 && !clickRes.isError,
      targetLocalBaselineClean: baselineLocalScan.ok && baselineLocalScan.count === 0,
      crimsonPixelsBeforePointerDown: screencast.bestPreCount >= SCREENCAST_CLOCK_LIMITS.minCrimsonPixels,
      animatedTargetSettledClickSucceeded: Boolean(movingOutcome.attempted && !movingOutcome.isError && movingOutcome.movingCount === 1),
      fencedScreenshotClean: fenceLocalScan.ok && fenceLocalScan.count === 0,
      noAriaOrInnerTextLeak: !snapAfterText.includes('Ouroboros') && !pageFacts.bodyText.includes('Ouroboros'),
      hiddenTabSkippedGlide: !hiddenClickError && hiddenSkipped,
      strictCspInputSucceeded: Boolean(cspOutcome.attempted && !cspOutcome.isError && cspOutcome.cspCount === 1),
    };

    report.criteria = {
      ...coreCriteria,
      visibleDemoSequencePassed: args.demoClicks > 1 ? Boolean(demoSequence?.passed) : null,
      ownerWindowNonInterference: ownerEval.passed,
      osDesktopVisibility: false, // Must be confirmed separately by parent/operator OS desktop capture.
    };

    report.rehearsalPassed = Object.values(coreCriteria).every(Boolean);
    report.headedDemoPassed = !args.headless && args.autoApprove && report.rehearsalPassed
      && disconnectCleanup.checked === true && disconnectCleanup.leftoverHosts === 0
      && (args.demoClicks > 1 ? Boolean(demoSequence?.passed) : true);
    report.headedHarnessPassed = !args.headless && report.rehearsalPassed && ownerEval.passed;
    report.fullD3Passed = false; // Requires separate OS-level desktop visibility evidence outside this harness.
    report.passed = false;
    const exitOk = args.headless
      ? report.rehearsalPassed
      : (args.autoApprove ? report.headedDemoPassed : report.headedHarnessPassed);
    if (!exitOk)
      process.exitCode = 1;
  } catch (err) {
    report.error = String(err?.stack || err);
    report.rehearsalPassed = false;
    report.headedDemoPassed = false;
    report.headedHarnessPassed = false;
    report.fullD3Passed = false;
    report.passed = false;
    process.exitCode = report.timedOut ? 124 : 1;
  } finally {
    // Publish actions-finished.json (including any error/timeout) and wait on the bounded
    // recording-finished gate BEFORE Chrome teardown on both success and post-READY error paths.
    const remainingActiveMs = Math.max(0, (runStartedAt + activeBudgetMs) - Date.now());
    const holdOutcome = await finalizeRecordingHoldBeforeTeardown({
      headless: args.headless,
      outDir: args.outDir,
      chromePid: chromeProc?.pid ?? null,
      approvedReadyPublished,
      error: report.error,
      timedOut: report.timedOut,
      recordingDoneFile: args.recordingDoneFile,
      recordingDoneTimeoutMs: args.recordingDoneTimeoutMs,
      remainingActiveMs,
      disconnectCleanup,
      signal: runAbort.signal,
      chromeDiag,
    });
    if (holdOutcome.actionsFinishedMeta)
      report.diagnostics.actionsFinished = holdOutcome.actionsFinishedMeta;
    report.checks.recordingFinishedGate = holdOutcome.recordingFinishedGate;
    clearTimeout(hardTimer);
    writeReport();
    await boundedWait(core.shutdown().catch(() => {}), 2500);
    await boundedWait(guard.close().catch(() => {}), 1500);
    try { fixture.server.close(); } catch {}
    const ownerExit = await stopProcessCleanly(ownerWindowProc, 3000);
    const chromeExit = await stopProcessCleanly(chromeProc, 3000);
    report.teardown = { chromeExit, ownerExit, profileRemoved: false };
    if (chromeExit.exited && ownerExit.exited) {
      try {
        fs.rmSync(profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
        report.teardown.profileRemoved = true;
      } catch (rmErr) {
        report.teardown.profileRetainedAt = profileDir;
        report.teardown.profileRemoveError = String(rmErr?.message || rmErr);
      }
    } else {
      report.teardown.profileRetainedAt = profileDir;
    }
    writeReport();
    console.log(JSON.stringify(report, null, 2));
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
