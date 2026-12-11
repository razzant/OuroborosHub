// A click whose effect is unknown is sent once, through the pinned Playwright's own pointer path.
//
// Only the page I/O is faked. Frame.click and the element's pointer action are the patched bundle's own
// (the pinned patch applied in memory), driven with the skill's real hooks. A thrown verdict would be
// retried by Playwright's locator retry and click again; the hooks record it instead. See the header of
// skills/chrome_browser/lib/input.mjs. unit_input.test.mjs checks the hooks alone. The last tests send such clicks
// through the server's own tool gateway (createServerCore over the real relay, as unit_server.test.mjs does), for what the
// agent is told: the first with a stand-in for the locator upstream clicks, the others with the click going through
// Playwright's own in-process channel to the bundle's Frame.click and the page's own mouse. One test runs the pinned
// page-side hit-target interceptor itself, evaluated from the bundle's embedded source on a stand-in window (no browser).
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import Module from 'node:module';
import vm from 'node:vm';
import { SKILL, NODE_MODULES, requirePinnedInstall } from './helpers/env.mjs';
import { startMockGuard } from './helpers/mock_guard.mjs';
import { connectFakeChrome } from './helpers/fake_chrome.mjs';
import { parseGuardEndpoint } from '../../skills/chrome_browser/lib/guard.mjs';
import { createPointerHooks, NOT_SENT_AGAIN, noVerdictInputMessage, unverifiedInputMessage } from '../../skills/chrome_browser/lib/input.mjs';
import { applyUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import { loadPinnedPlaywright, loadPinnedUtils, PINS } from '../../skills/chrome_browser/lib/pinned.mjs';
import { createServerCore } from '../../skills/chrome_browser/lib/server.mjs';

requirePinnedInstall();
const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex');

let internals = null;
function patchedInternals() {
  if (internals)
    return internals;
  const file = path.join(NODE_MODULES, 'playwright-core', 'lib', 'coreBundle.js');
  const source = fs.readFileSync(file, 'utf8');
  assert.equal(sha256(Buffer.from(source, 'utf8')), PINS.patch.preimage_sha256);
  const patched = applyUnifiedDiff(source, fs.readFileSync(path.join(SKILL, PINS.patch.file), 'utf8'));
  assert.equal(sha256(Buffer.from(patched, 'utf8')), PINS.patch.postimage_sha256, 'exactly the production postimage');
  // Test-only accessor appended after the production bytes; the module is not registered in the cache.
  const mod = new Module(file, null);
  mod.filename = file;
  mod.paths = Module._nodeModulePaths(path.dirname(file));
  mod._compile(`${patched};module.exports.__qa = { Frame, ElementHandle, NonRecoverableDOMError, Mouse, RawMouseImpl, ProgressController, injectedScriptSource: () => (init_injectedScriptSource(), source5) };\n`, file);
  internals = mod.exports;
  return internals;
}

// Like Playwright's progress for one call: whatever the call awaits through race() or wait() ends with a timeout error
// at the call's deadline, so a call that keeps retrying fails instead of spinning (the real wait races the same way). The
// clock is read at every race(): this page answers instantly, so a retry loop may never yield to a timer.
function fakeProgress(deadlineMs = 5000) {
  const logs = [];
  const deadline = Date.now() + deadlineMs;
  const timeout = () => Object.assign(new Error(`Timeout ${deadlineMs}ms exceeded.`), { name: 'TimeoutError' });
  const expired = new Promise((resolve, reject) => setTimeout(() => reject(timeout()), deadlineMs).unref());
  expired.catch(() => {});
  const race = (promise) => (Date.now() >= deadline ? Promise.reject(timeout())
    : Promise.race([Array.isArray(promise) ? Promise.race(promise) : promise, expired]));
  return {
    logs,
    timeout: deadlineMs,
    log: (line) => logs.push(line),
    race,
    wait: (ms) => race(new Promise((resolve) => setTimeout(resolve, Math.min(ms, 5)))),
    setAllowConcurrentOrNestedRaces: () => {},
  };
}

// A Frame and an ElementHandle of the patched bundle whose page I/O answers like a hidden tab
// where the hit-target interceptor sees nothing (it then reports "done", as upstream does).
// moving: the box differs at every sample. missingState: the page says the target lacks that state (hidden, disabled);
// a function is asked when the page is asked, for a state that changes. counts.io is the order of the page's answers.
// mouse: makes the page's mouse instead of the stand-in (realMouse). intercepted: how many attempts upstream's hit-target
// interceptor answers for, read back after the input, before it answers "done"; interceptorAnswer: what it answers for
// them (by default what the pinned interceptor answers when it saw something else at the click's point).
// ensureModifiers: the keyboard's, for `modifiers`. settle: what upstream waits for after a click it
// waits after (the navigations the click started). live: the page's side of the probe and of the interceptor is the
// code itself, run on that page (interceptorPage), with its mouse; '#other' is then a second element there.
// probe: the trusted events the page's probe recorded; 'install-fails' or 'unreadable' for a probe the page cannot install
// or read back; a function for the page's own answer to the installation, whenever it comes (heldProbe).
const STOPPED_IN_PAGE = { hitTargetDescription: '<div id="cover"> from <body>' };
function clickFixture({ probe, abortClick = false, moving = false, missingState, mouse, intercepted = 0, interceptorAnswer = STOPPED_IN_PAGE, ensureModifiers = async () => [], settle, live }) {
  const { Frame, NonRecoverableDOMError } = patchedInternals().__qa;
  const counts = { clicks: 0, statesAsked: [], io: [] };
  const noop = async () => {};
  const page = {
    performActionPreChecks: noop,
    openScope: { race: (promise) => promise },
    frameManager: { waitForSignalsCreatedBy: async (progress, waitAfter, fn) => {
      const result = await fn(progress);
      if (waitAfter)
        await settle?.(progress);
      return result;
    } },
    keyboard: { ensureModifiers, _modifiers: () => new Set() },
    mouse: {
      click: async () => {
        if (abortClick)
          throw new NonRecoverableDOMError('QA: the mouse failed before it sent anything');
        counts.clicks += 1;
        if (counts.clicks >= 3)
          throw new NonRecoverableDOMError('QA stop: the same click was dispatched a third time');
      },
    },
  };
  if (mouse || live)
    page.mouse = (mouse || live.mouse)(page);
  const frame = Object.create(Frame.prototype);
  Object.assign(frame, {
    _page: page,
    _parentFrame: null,
    _detachedScope: { race: (promise) => promise, isClosed: () => false },
    _asLocator: (selector) => selector,
    raceAgainstEvaluationStallingEvents: (fn) => fn(),
  });
  const element = (node) => standInElement(frame, { probe, moving, missingState, intercepted, interceptorAnswer, counts, live, node });
  const [target, other] = [element(live?.button), element(live?.other)];
  frame.selectors = { callOnSelectorHandle: (asked) => (asked.selector === '#other' ? other : target)() };
  return { Frame, frame, counts };
}

// The element those frames click: an ElementHandle of the patched bundle in `frame`, with the page's answers about it stated
// here. Returned: what the frame's selector engine answers when the frame looks the element up. atPoint: awaited when the
// page is asked for the point to click, the last question before the click (a test holds the attempt there).
function standInElement(frame, { probe, moving = false, missingState, intercepted = 0, interceptorAnswer = STOPPED_IN_PAGE, atPoint, counts = { statesAsked: [], io: [] }, live, node }) {
  const { ElementHandle } = patchedInternals().__qa;
  let moved = 0;
  const box = { x: 1, y: 2, width: 30, height: 10 };
  const handle = Object.create(ElementHandle.prototype);
  Object.assign(handle, {
    _frame: frame,
    _page: frame._page,
    instrumentation: { onBeforeInputAction: async () => {} },
    dispose: () => {},
    evaluateInUtility: async (fn, arg) => {
      if (fn.name === 'measureInPage') {
        counts.io.push('box');
        return moving ? { ...box, x: box.x + (moved += 1) } : { ...box };
      }
      if (String(fn).includes('scrollIntoView'))
        return 'done';
      if (String(fn).includes('checkElementStates')) {
        counts.statesAsked.push(arg.elementStates);
        counts.io.push('states');
        const missing = typeof missingState === 'function' ? missingState() : missingState;
        return missing ? { missingState: missing } : undefined;
      }
      return undefined; // markTargetElements: nothing to report
    },
    _scrollRectIntoViewIfNeeded: async () => 'done',
    _clickablePoint: async () => {
      await atPoint?.();
      return { point: { x: 10, y: 5 }, box };
    },
    _checkFrameIsHitTarget: async (progress, point) => ({ framePoint: point }),
    _evaluateHandleInUtility: async (fn, arg) => {
      if (live)
        return live.evaluateHandle(fn, node, arg);
      if (fn.name === 'installProbeInPage') {
        if (typeof probe === 'function')
          return await probe();
        if (probe === 'install-fails')
          throw new Error('Execution context was destroyed');
        return {
          _objectId: 'probe',
          evaluate: async (read) => {
            if (probe === 'unreadable')
              throw new Error('Execution context was destroyed');
            return read({ stop: () => probe });
          },
          dispose() {},
        };
      }
      // Upstream's interceptor, as far as upstream reads it in the page: its stop() answers for the attempt it was set up
      // for, also when upstream stops it again as the attempt ends.
      const caught = intercepted > 0;
      intercepted -= 1;
      const interceptor = { stop: () => (caught ? interceptorAnswer : 'done') };
      return { _objectId: 'hit-target', evaluate: async (read) => read(interceptor), dispose() {} };
    },
  });
  return async () => ({
    frameVisible: true,
    result: {
      evaluate: async (read) => read({ log: '', success: true, box }),
      evaluateHandle: async () => handle,
      dispose: () => {},
    },
  });
}

// What the note for an attempt that failed once its click was being dispatched has to say, whatever its wording: its
// code, that the attempt was not repeated, that the click's effect is unknown, and what to do next. It may not say the
// click was sent (none of it may have gone out), and it stays short whatever the failure quoted in it.
const SAYS_SENT = /was sent|sent once|went out|began going out/;
function assertUnknownEffectNote(note, action = 'click') {
  assert.match(note, /^BROWSER_INPUT_NOT_VERIFIED: /, note);
  assert.match(note, new RegExp(`\\b${action} attempt was not repeated\\b`), note);
  assert.match(note, /in full, in part or not at all/, note);
  assert.match(note, /browser_snapshot/, note);
  assert.doesNotMatch(note, SAYS_SENT);
  assert.ok(note.length <= 500 && !note.includes('\n'), `one bounded line: ${note.length} characters`);
}
// The note of a click whose result holds no verdict of its own. It states what the result does not know and sends the
// reader to the page. It does not say that the click was sent, that something opened or is open, or what the click did.
function assertNoVerdictNote(note) {
  assert.match(note, /^BROWSER_INPUT_NOT_VERIFIED: /, note);
  assert.match(note, /does not say whether the click was dispatched or reached its target/, note);
  assert.match(note, /no later result will report it/, note);
  assert.match(note, /Do not repeat the click before looking/, note);
  assert.match(note, /browser_snapshot/, note);
  assert.doesNotMatch(note, SAYS_SENT);
  assert.doesNotMatch(note, /\bopened\b|\bconfirmed\b|\bnot repeated\b/, note);
  assert.match(note, /a dialog or a file chooser if one is open/, 'a dialog is named only as a possibility');
  assert.ok(note.length <= 500 && !note.includes('\n'), `one bounded line: ${note.length} characters`);
}

async function locatorClick(probe, { deadlineMs, clickOptions = {}, ...options } = {}) {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const { Frame, frame, counts } = clickFixture({ probe, ...options });
  const progress = fakeProgress(deadlineMs);
  let outcome;
  try {
    await Frame.prototype.click.call(frame, progress, { selector: '#target', strict: true }, { timeout: 5000, ...clickOptions });
    outcome = 'resolved';
  } catch (error) {
    outcome = `rejected: ${String(error.message).split('\n')[0]}`;
  }
  const deliveries = typeof hooks.deliveriesSince === 'function' ? hooks.deliveriesSince(0) : null;
  return { clicks: counts.clicks, outcome, verdicts: deliveries && deliveries.map((entry) => entry.verdict), deliveries, log: progress.logs, statesAsked: counts.statesAsked };
}

test('a click the page saw no trusted event for is dispatched once through the real locator retry', async () => {
  const denied = await locatorClick([]);
  const confirmed = await locatorClick([{ type: 'pointerdown', onTarget: true }]);
  assert.deepEqual([confirmed.clicks, confirmed.outcome], [1, 'resolved']);
  assert.equal(denied.clicks, 1, `the click was dispatched ${denied.clicks} times (${denied.outcome})`);
  assert.equal(denied.outcome, 'resolved');
  assert.deepEqual(denied.verdicts, ['denied']);
});

test('a probe that cannot be installed or read back is recorded as unverified, and the click is sent once', async () => {
  const unavailable = await locatorClick('install-fails');
  const unreadable = await locatorClick('unreadable');
  // The call ends before the click is dispatched (here, while the modifiers are pressed): nothing went out.
  const aborted = await locatorClick('install-fails', { clickOptions: { modifiers: ['Shift'] }, ensureModifiers: async () => {
    throw new (patchedInternals().__qa.NonRecoverableDOMError)('QA: the action ended before the click went out');
  } });
  // The input itself fails, here before anything went to Chrome, which the hook cannot know: it counts as sent from just
  // before it, so its effect is unknown (the real mouse: tests below).
  const failed = await locatorClick('install-fails', { abortClick: true });
  assert.deepEqual([unavailable.clicks, unavailable.outcome], [1, 'resolved']);
  assert.deepEqual([unreadable.clicks, unreadable.outcome], [1, 'resolved']);
  assert.deepEqual(unavailable.verdicts, ['probe_unavailable']);
  assert.deepEqual(unreadable.verdicts, ['probe_unreadable']);
  assert.equal(aborted.clicks, 0);
  assert.match(aborted.outcome, /^rejected: QA: the action ended before the click went out/);
  assert.deepEqual(aborted.verdicts, [], 'a click that never went out is not reported as sent');
  assert.equal(failed.clicks, 0);
  assert.match(failed.outcome, /^rejected: QA: the mouse failed before it sent anything/);
  assert.deepEqual(failed.verdicts, ['interrupted'], 'an input that failed once it was called is reported, not passed over');
  // What that report says: the attempt failed and was not repeated. It does not say the click was sent, and neither does
  // the call log or the reason a later click in the call is refused. The notes for a click that did go out are 0.5.0's.
  const [entry] = failed.deliveries;
  const note = unverifiedInputMessage(entry.action, entry.verdict, entry.detail);
  assertUnknownEffectNote(note);
  assert.ok(note.includes('(QA: the mouse failed before it sent anything)'), `the note quotes why the attempt failed: ${note}`);
  assert.doesNotMatch(NOT_SENT_AGAIN, SAYS_SENT);
  assert.ok(failed.log.some((line) => line.includes('this attempt failed at or after the point where the click is dispatched')), failed.log.join(' | '));
  assert.ok(!failed.log.some((line) => SAYS_SENT.test(line)), `the call log says the click was sent: ${failed.log.join(' | ')}`);
  for (const verdict of ['probe_unavailable', 'probe_unreadable'])
    assert.match(unverifiedInputMessage('click', verdict), /^BROWSER_INPUT_NOT_VERIFIED: the click was sent once and not repeated, but whether it reached the target is unknown: /);
});

// Negative controls on the same path. Nothing is dispatched to a moving, hidden or disabled target: Playwright waits on the
// missing state until the call's deadline and the call ends with its timeout error. The states it asks the page about are
// still every upstream state except "stable", which the host-timed hook replaces. (A covered target is found by upstream's
// hit-target check when it is set up, before any input: the pinned one runs in a test below, on interceptorPage.)
test('a moving, hidden or disabled target is never clicked, and every upstream state but "stable" is still checked', async () => {
  const scenarios = { stable: { moving: true }, visible: { missingState: 'visible' }, enabled: { missingState: 'enabled' } };
  for (const [state, fault] of Object.entries(scenarios)) {
    const result = await locatorClick([{ type: 'pointerdown', onTarget: true }], { deadlineMs: 1000, ...fault });
    assert.equal(result.clicks, 0, `${state}: a click was dispatched`);
    assert.match(result.outcome, /^rejected: Timeout 1000ms exceeded/, state);
    assert.ok(result.log.some((line) => line.includes(`element is not ${state}`)), `${state}: the call log names the missing state`);
    // As in upstream's own check, a target that has not settled is refused before the other states are read.
    assert.deepEqual(result.statesAsked[0], state === 'stable' ? undefined : ['visible', 'enabled', 'non-inert'], state);
    assert.deepEqual(result.verdicts, [], `${state}: nothing was sent, so no delivery is reported`);
  }
});

// Upstream's checkElementStates settles first and reads the other states afterwards, and the hit-target interceptor does not
// look at them again. So the states are read after the host's wait too: a control that stays put but turns disabled during that
// wait (validating, say) is not clicked. The wait is what flips the state here. The always-enabled control is the same path.
test('a stationary target that turns disabled during the settling wait is not clicked; one that stays enabled is, once', async () => {
  const run = async (turnsDisabled) => {
    const hooks = createPointerHooks();
    patchedInternals().tools.setPointerActionHooks(hooks);
    let disabled = false;
    const { Frame, frame, counts } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], missingState: () => (disabled ? 'enabled' : undefined) });
    const progress = fakeProgress(500);
    const settle = progress.wait;
    progress.wait = async (ms) => {
      await settle(ms);
      disabled = turnsDisabled;
    };
    let outcome = 'resolved';
    await Frame.prototype.click.call(frame, progress, { selector: '#target', strict: true }, { timeout: 500 }).catch((error) => {
      outcome = String(error.message).split('\n')[0];
    });
    return { counts, outcome, log: progress.logs, verdicts: hooks.deliveriesSince(0).map((entry) => entry.verdict) };
  };
  const enabled = await run(false);
  assert.deepEqual([enabled.counts.clicks, enabled.outcome, enabled.verdicts], [1, 'resolved', ['confirmed']]);
  assert.deepEqual(enabled.counts.io, ['box', 'box', 'states'], 'the states are read after the two samples of the box');
  assert.deepEqual(enabled.counts.statesAsked, [['visible', 'enabled', 'non-inert']]);
  const disabled = await run(true);
  assert.equal(disabled.counts.clicks, 0, 'the click went out to a disabled target');
  assert.match(disabled.outcome, /^Timeout 500ms exceeded/);
  assert.ok(disabled.log.includes('  element is not enabled'), 'the call log names the missing state');
  assert.deepEqual(disabled.verdicts, [], 'nothing was sent, so no delivery is reported');
});

// Playwright keeps one progress object for a call across its retries, and retries a check box after its click. A second
// click in the same call is refused by the hooks, so a state that waits forever ends the call by timeout, not by clicking again.
test('a second click in the same call is not sent: the call waits on it and ends by timeout', async () => {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const { Frame, frame, counts } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }] });
  const progress = fakeProgress(1000);
  const target = { selector: '#target', strict: true };
  await Frame.prototype.click.call(frame, progress, target, { timeout: 5000 });
  assert.equal(counts.clicks, 1);
  await assert.rejects(Frame.prototype.click.call(frame, progress, target, { timeout: 5000 }), /Timeout 1000ms exceeded/);
  assert.equal(counts.clicks, 1, 'the second click went out');
  assert.ok(progress.logs.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why');
});

// The pinned bundle's own Mouse and Chromium RawMouseImpl over a stand-in CDP session: what `sent` lists is what Chrome would
// get. Mouse.click without a delay issues the move and every press and release at once, so all of them are out before any
// answer. failOnce: the event type whose answer is an error once (the command itself went out, as when Chrome's reply is
// lost); failAt: which of its occurrences (2: the second release of a double click); failure: that error's text.
function realMouse({ failOnce, failAt = 1, failure } = {}) {
  const sent = [];
  const clickCounts = [];
  let occurrences = 0;
  const make = (page) => {
    const { Mouse, RawMouseImpl } = patchedInternals().__qa;
    const client = {
      send: async (method, params) => {
        sent.push(params.type);
        if (params.type !== 'mouseMoved')
          clickCounts.push(params.clickCount);
        if (params.type === failOnce && (occurrences += 1) === failAt)
          throw new Error(`Protocol error (${method}): ${failure ?? `QA: no answer to this ${params.type}`}`);
        return {};
      },
    };
    return new Mouse(new RawMouseImpl(page, client, { isDragging: () => false }), page);
  };
  return { make, sent, clickCounts };
}

// One click or double click of the patched bundle's own Frame, with that mouse, under the hooks installed at the time.
function realPointerCall({ action = 'click', failOnce, failAt, failure, deadlineMs = 1500, options = {}, fixture = {} } = {}) {
  const mouse = realMouse({ failOnce, failAt, failure });
  const { Frame, frame } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], mouse: mouse.make, ...fixture });
  const progress = fakeProgress(deadlineMs);
  return { mouse, progress, run: () => Frame.prototype[action].call(frame, progress, { selector: '#target', strict: true }, { timeout: deadlineMs, ...options }) };
}

async function realClick(scenario = {}) {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const call = realPointerCall(scenario);
  let outcome = 'resolved';
  await call.run().catch((error) => {
    outcome = `rejected: ${String(error.message).split('\n')[0]}`;
  });
  return { sent: call.mouse.sent, clickCounts: call.mouse.clickCounts, outcome, log: call.progress.logs, deliveries: hooks.deliveriesSince(0) };
}

const ONE_CLICK = ['mouseMoved', 'mousePressed', 'mouseReleased'];
const ONE_DOUBLE_CLICK = ['mouseMoved', 'mousePressed', 'mouseReleased', 'mousePressed', 'mouseReleased'];

// The inherited defect (reproduced on the pinned bundle with release 0.5.0's patch and hooks): Chrome's answer to the first
// mouseReleased is an error, Playwright's locator retry treats it as retriable, and the whole click went out a second time
// and was reported confirmed. A click counts as sent in this call from just before the input is called: it is not repeated,
// and the call says that its effect is unknown.
test('a click whose release fails after it went out is not sent again, and its outcome is reported as unknown', async () => {
  const result = await realClick({ failOnce: 'mouseReleased' });
  assert.deepEqual(result.sent, ONE_CLICK, `sent to Chrome: ${result.sent.join(', ')}`);
  assert.match(result.outcome, /^rejected: Timeout 1500ms exceeded/, 'the refused retry waits out the call, as for any refused second click');
  assert.ok(result.log.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why');
  assert.deepEqual(result.deliveries.map((entry) => entry.verdict), ['interrupted']);
  assert.equal(result.deliveries[0].detail, 'Protocol error (Input.dispatchMouseEvent): QA: no answer to this mouseReleased', 'the failure is kept for the result');
  // The same through the modifiers the click restores after it: the click went out, so it is not repeated either.
  let calls = 0;
  const restore = await realClick({ options: { modifiers: ['Shift'] }, fixture: { ensureModifiers: async () => {
    calls += 1;
    if (calls === 2)
      throw new Error('QA: restoring the modifiers failed');
    return [];
  } } });
  assert.deepEqual(restore.sent, ONE_CLICK);
  assert.match(restore.outcome, /^rejected: Timeout 1500ms exceeded/);
  assert.deepEqual(restore.deliveries.map((entry) => [entry.verdict, entry.detail]), [['interrupted', 'QA: restoring the modifiers failed']]);
  // And when no answer comes at all: the call's own deadline ends the attempt, with nothing sent after it.
  const silent = await realClick({ deadlineMs: 300, fixture: { mouse: (page) => {
    const { Mouse, RawMouseImpl } = patchedInternals().__qa;
    const client = { send: (method, params) => (params.type === 'mouseReleased' ? new Promise(() => {}) : Promise.resolve({})) };
    return new Mouse(new RawMouseImpl(page, client, { isDragging: () => false }), page);
  } } });
  assert.match(silent.outcome, /^rejected: Timeout 300ms exceeded/);
  assert.deepEqual(silent.deliveries.map((entry) => [entry.verdict, entry.detail]), [['interrupted', 'Timeout 300ms exceeded.']],
    'a call that ends while the click is unanswered says the click may have reached the page, not only that it timed out');
});

// A double click is one input of two presses (Chrome's clickCount 1, then 2), all sent before any answer. Retried after its
// last answer failed, release 0.5.0 sent both presses again: a third and a fourth.
test('a double click whose last release fails after it went out is not sent again: no third press', async () => {
  const result = await realClick({ action: 'dblclick', failOnce: 'mouseReleased', failAt: 2 });
  assert.deepEqual(result.sent, ONE_DOUBLE_CLICK, `sent to Chrome: ${result.sent.join(', ')}`);
  assert.deepEqual(result.clickCounts, [1, 1, 2, 2], 'the presses Chrome counts as the first and the second of one double click');
  assert.match(result.outcome, /^rejected: Timeout 1500ms exceeded/);
  assert.deepEqual(result.deliveries.map((entry) => [entry.action, entry.verdict]), [['dblclick', 'interrupted']]);
  // The neighbouring case: a double click Chrome answers goes out once, whole, and is confirmed.
  const whole = await realClick({ action: 'dblclick' });
  assert.deepEqual([whole.outcome, whole.sent, whole.clickCounts], ['resolved', ONE_DOUBLE_CLICK, [1, 1, 2, 2]]);
  assert.deepEqual(whole.deliveries.map((entry) => [entry.action, entry.verdict]), [['dblclick', 'confirmed']]);
});

// What has not gone out may still be retried, as upstream does: a failure before the input is called (here, pressing the
// modifiers). From the input on, nothing is. Upstream reads its hit-target check back after the input and starts the click
// over on any answer but "done". That answer says what the check saw at the click's point, not that the page got none of
// the click (a test below runs the pinned check itself), so the retry finds the click refused and the attempt is
// reported once, as one whose effect is unknown.
test('a failure before the click is dispatched is still retried; no answer of the hit-target check after the input sends the click again', async () => {
  let calls = 0;
  const before = await realClick({ options: { modifiers: ['Shift'] }, fixture: { ensureModifiers: async () => {
    calls += 1;
    if (calls === 1)
      throw new Error('QA: pressing the modifiers failed');
    return [];
  } } });
  assert.equal(before.outcome, 'resolved');
  assert.deepEqual(before.sent, ONE_CLICK, 'the click went out once, on the retry');
  assert.deepEqual(before.deliveries.map((entry) => entry.verdict), ['confirmed']);

  // Read back after the input, the pinned check answers "done" or what it saw at the click's point (a test below runs
  // it), and upstream's pointer retry starts over on the second. 'error:notconnected' is an answer of the check's
  // setup, which its stop() never gives. It is stated here for the read-back as a synthetic answer, to take the other
  // way upstream starts a click over: the frame's own retry for a detached element. Neither sends the click again.
  const retriedOn = { 'intercepts pointer events': STOPPED_IN_PAGE, 'element was detached from the DOM, retrying': 'error:notconnected' };
  for (const [logged, interceptorAnswer] of Object.entries(retriedOn)) {
    const answered = await realClick({ fixture: { intercepted: 1, interceptorAnswer } });
    assert.ok(answered.log.some((line) => line.includes(logged)), `upstream did start over (${logged}): ${answered.log.slice(0, 12).join(' | ')}`);
    assert.deepEqual(answered.sent, ONE_CLICK, `sent to Chrome: ${answered.sent.join(', ')}`);
    assert.match(answered.outcome, /^rejected: Timeout 1500ms exceeded/, 'the refused retry waits out the call, as for any refused second click');
    assert.ok(answered.log.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why');
    assert.deepEqual(answered.deliveries.map((entry) => [entry.verdict, entry.detail]), [['interrupted', '']], 'reported once; there is no failure to quote');
    assertUnknownEffectNote(unverifiedInputMessage('click', 'interrupted', answered.deliveries[0].detail));
  }
});

// A page as far as upstream's hit-target interceptor goes, without a browser: the pinned bundle's own page-side class,
// evaluated here from its embedded source. Of it, setupHitTargetInterceptor and the window listener that hands each event
// to the installed interceptor run, on a stand-in window; the events they listen for are read from the same source. The
// patched bundle's page functions (the interceptor's setup and stop, the skill's probe) run against it as they are.
// Stated by the test: whether something covers the click's point (covered), and what happens just before or after
// Chrome delivers a mouse command (before, after: each used once). The window hands a trusted event to its capture
// listeners in the order they were added, as a page does; a click none of them stopped is counted by the page's own
// handler for that point (clicks). sent: the mouse commands Chrome got.
const CHROME_DELIVERS = { mouseMoved: ['mousemove'], mousePressed: ['pointerdown', 'mousedown'], mouseReleased: ['pointerup', 'mouseup', 'click'] };
function interceptorPage() {
  const source = patchedInternals().__qa.injectedScriptSource();
  const sandbox = { module: {} };
  vm.runInNewContext(source, sandbox);
  const eventsOf = (kind) => new Set(JSON.parse(new RegExp(`_${kind}HitTargetInterceptorEvents = /\\* @__PURE__ \\*/ new Set\\((\\[[^\\]]*\\])\\)`).exec(source)[1]));
  const capture = [];
  const page = { covered: false, clicks: 0, sent: [], before: {}, after: {}, button: { isConnected: true }, other: { isConnected: true } };
  const injected = Object.assign(Object.create(sandbox.module.exports.InjectedScript().prototype), {
    window: {
      addEventListener: (type, listener) => capture.push({ type, listener }),
      removeEventListener: (type, listener) => {
        const at = capture.findIndex((entry) => entry.type === type && entry.listener === listener);
        if (at !== -1)
          capture.splice(at, 1);
      },
    },
    onGlobalListenersRemoved: new Set(),
    retarget: (node) => node,
    // What is at the point is the element asked about, unless something covers the point.
    expectHitTarget: () => (page.covered ? { hitTargetDescription: '<div id="cover"></div>' } : 'done'),
    _hoverHitTargetInterceptorEvents: eventsOf('hover'),
    _tapHitTargetInterceptorEvents: eventsOf('tap'),
    _mouseHitTargetInterceptorEvents: eventsOf('mouse'),
  });
  injected._allHitTargetInterceptorEvents = new Set(['hover', 'tap', 'mouse'].flatMap((kind) => [...eventsOf(kind)]));
  injected._setupHitTargetInterceptors();
  const deliver = (type) => {
    const event = {
      type, isTrusted: true, clientX: 10, clientY: 5, stopped: false,
      composedPath: () => (page.covered ? [] : [page.button]),
      preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() { event.stopped = true; },
    };
    for (const entry of [...capture]) {
      if (entry.type === type && !event.stopped)
        entry.listener(event);
    }
    if (type === 'click' && !event.stopped && !page.covered)
      page.clicks += 1;
  };
  const once = (steps, name) => {
    const step = steps[name];
    delete steps[name];
    return step;
  };
  return Object.assign(page, {
    installed: () => typeof injected._hitTargetInterceptor === 'function',
    // What Playwright's evaluateHandle gives for a page function's answer: a handle for an object, the value otherwise.
    evaluateHandle: (fn, node, arg) => {
      if (String(fn).includes('setupHitTargetInterceptor'))
        page.setup = (element, actionType = 'mouse') => fn([injected, element, { actionType, hitPoint: { x: 10, y: 5 }, trial: false }]);
      const answer = fn([injected, node, arg]);
      return answer !== null && typeof answer === 'object'
        ? { _objectId: 'page-object', evaluate: async (read) => read(answer), dispose() {} }
        : { rawValue: () => answer };
    },
    // The pinned Mouse over a session whose Chrome delivers each command's events to that window, in the order sent.
    mouse: (owner) => {
      const { Mouse, RawMouseImpl } = patchedInternals().__qa;
      const client = { send: async (method, params) => {
        page.sent.push(params.type);
        for (const step of [once(page.before, params.type), () => CHROME_DELIVERS[params.type].forEach(deliver), once(page.after, params.type)]) {
          const pending = step?.();
          if (pending)
            await pending;
        }
        return {};
      } };
      // No drag is under way: a move that is not part of a click goes out as it is.
      const noDrag = { isDragging: () => false, interceptDragCausedByMove: (progress, x, y, button, buttons, modifiers, move) => move(progress) };
      return new Mouse(new RawMouseImpl(owner, client, noDrag), owner);
    },
  });
}

// One click of the patched bundle's own Frame on such a page, under fresh hooks. script(page, another) states what the
// page does; another.hover() is a pointer action of another call on the same page (its own progress), on '#other'.
async function clickOnInterceptorPage(script, { deadlineMs = 400 } = {}) {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const page = interceptorPage();
  const { Frame, frame } = clickFixture({ live: page });
  const settled = (call) => call.then(() => 'resolved', (error) => `rejected: ${String(error.message).split('\n')[0]}`);
  script(page, { hover: () => settled(Frame.prototype.hover.call(frame, fakeProgress(), { selector: '#other', strict: true }, {})) });
  const progress = fakeProgress(deadlineMs);
  const outcome = await settled(Frame.prototype.click.call(frame, progress, { selector: '#target', strict: true }, {}));
  return { page, outcome, log: progress.logs, deliveries: hooks.deliveriesSince(0) };
}

// The page has one hit-target interceptor at a time, and the setup of any other pointer action there replaces it. A
// replaced one stops nothing from then on, yet its stop() still answers with what it saw first. So its answer after the
// input does not say that the page got none of the click, and nothing is made of it: upstream's setup and stop run as
// they are in the pinned bundle, and a click that reached the dispatch is not sent again, whatever they answer. A point
// that is covered before the click is found when the check is set up, before any input, and waited out as upstream does.
test('upstream\'s hit-target check runs as it is: a point covered before the click is waited out, and no answer after the input sends the click again', async () => {
  // Covered the first two times the check is set up, then free: nothing goes to Chrome meanwhile, and one click does.
  const waited = await clickOnInterceptorPage((page) => {
    page.covered = true;
    const { evaluateHandle } = page;
    let setups = 0;
    page.evaluateHandle = (fn, node, arg) => {
      const answer = evaluateHandle(fn, node, arg);
      if (String(fn).includes('setupHitTargetInterceptor') && (setups += 1) === 2)
        page.covered = false;
      return answer;
    };
  });
  assert.deepEqual([waited.outcome, waited.page.clicks, waited.page.sent], ['resolved', 1, ONE_CLICK]);
  assert.equal(waited.log.filter((line) => line.includes('intercepts pointer events')).length, 2, waited.log.join(' | '));
  assert.deepEqual(waited.deliveries.map((entry) => entry.verdict), ['confirmed']);

  // Something covers the point from the press until after the release. The check stops that click in the page, whose
  // own handler never runs, and its answer has upstream start over: the click is refused there. That the page got
  // nothing is what happened here. The server cannot know it: the next case ends with the same answer.
  const stopped = await clickOnInterceptorPage((page) => {
    page.before.mousePressed = () => {
      page.covered = true;
    };
    page.after.mouseReleased = () => {
      page.covered = false;
    };
  });
  assert.deepEqual([stopped.page.clicks, stopped.page.sent], [0, ONE_CLICK], `sent to Chrome: ${stopped.page.sent.join(', ')}`);
  assert.match(stopped.outcome, /^rejected: Timeout 400ms exceeded/);
  assert.ok(stopped.log.some((line) => line.includes('intercepts pointer events')), stopped.log.slice(0, 12).join(' | '));
  assert.ok(stopped.log.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why the click was not sent again');
  assert.deepEqual(stopped.deliveries.map((entry) => [entry.verdict, entry.detail]), [['interrupted', '']]);

  // The same press. Before its release reaches the page, the cover goes and a pointer action of another call (a hover)
  // runs there: its setup replaces the click's interceptor, and the release and the click event reach the page.
  let hovered;
  const replaced = await clickOnInterceptorPage((page, another) => {
    page.before.mousePressed = () => {
      page.covered = true;
    };
    page.before.mouseReleased = async () => {
      page.covered = false;
      hovered = await another.hover();
    };
  });
  assert.equal(hovered, 'resolved', 'the other call\'s hover, which is not probed, ran as upstream runs it');
  assert.equal(replaced.page.clicks, 1, `the page's handler ran for ${replaced.page.clicks} clicks of one call`);
  assert.deepEqual(replaced.page.sent.filter((type) => type !== 'mouseMoved'), ['mousePressed', 'mouseReleased'], 'the click went to Chrome again');
  assert.match(replaced.outcome, /^rejected: Timeout 400ms exceeded/);
  assert.ok(replaced.log.some((line) => line.includes('intercepts pointer events')), 'upstream did start over on the interceptor\'s answer');
  assert.ok(replaced.log.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why the click was not sent again');
  assert.deepEqual(replaced.deliveries.map((entry) => [entry.verdict, entry.detail]), [['interrupted', '']], 'the same report as for the click the check did stop');
  assertUnknownEffectNote(unverifiedInputMessage('click', 'interrupted', replaced.deliveries[0].detail));

  // The check the patched bundle sets up on that page is upstream's own. A replaced one answers as if nothing had
  // happened to it, and stopping it leaves the one that replaced it installed.
  const { page } = replaced;
  const first = page.setup(page.button);
  const second = page.setup(page.other);
  assert.deepEqual([first.stop(), page.installed()], ['done', true]);
  assert.deepEqual([second.stop(), page.installed()], ['done', false]);
  page.covered = true;
  assert.deepEqual([page.setup(page.button), page.installed()], ['<div id="cover"></div>', false], 'a covered point is answered at setup, with nothing installed');
});

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};
// Everything already queued has run: promise reactions first, then one turn of the event loop.
const turn = () => new Promise((resolve) => setImmediate(resolve));

// The page's answer to the installation of the probe, given when the test says: arrive() hands over a probe that recorded
// `seen` and whose stop() and dispose() are listed in `removed` once the hooks remove it; fail() is a failed installation.
function heldProbe(seen = []) {
  const asked = deferred();
  const answer = deferred();
  const removed = [];
  let wasAsked = false;
  const handle = {
    _objectId: 'held-probe',
    evaluate: async (read) => read({ stop: () => {
      removed.push('stop');
      return seen;
    } }),
    dispose: () => removed.push('dispose'),
  };
  return {
    removed,
    asked: asked.promise,
    wasAsked: () => wasAsked,
    install: () => {
      wasAsked = true;
      asked.resolve();
      return answer.promise;
    },
    arrive: () => answer.resolve(handle),
    fail: (error) => answer.reject(error),
  };
}

// One click (or double click) of the patched bundle's own Frame, with that mouse, under Playwright's own
// ProgressController. The dispatcher runs every call in one: its deadline, or its abort() when the call is cancelled,
// ends whatever the call awaits and aborts the signal the hooks read. timeoutMs 0: no deadline.
function controlledClick({ action = 'click', timeoutMs = 0, fixture = {} } = {}) {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const mouse = realMouse();
  const { Frame, frame } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], mouse: mouse.make, ...fixture });
  const controller = new (patchedInternals().__qa.ProgressController)();
  const ended = controller.run((progress) => Frame.prototype[action].call(frame, progress, { selector: '#target', strict: true }, {}), timeoutMs)
      .then(() => 'resolved', (error) => `rejected: ${String(error.message).split('\n')[0]}`)
      .then((outcome) => {
        const deliveries = hooks.deliveriesSince(0);
        return { outcome, sent: mouse.sent, log: controller.metadata.log, deliveries, verdicts: deliveries.map((entry) => entry.verdict) };
      });
  return { controller, ended, sent: mouse.sent };
}

// Upstream's Mouse.click issues the move, the press and the release at once and looks at the call only afterwards. Release
// 0.5.0 took a call that ended while the page was still installing the probe for a probe that could not be installed, so
// the whole click went to Chrome after the call's own deadline. The call's error now ends it before the click.
test('a call that ends while the probe is being installed sends no click, and a probe that arrives afterwards is removed', async () => {
  // Its deadline passes.
  const late = heldProbe();
  const timed = controlledClick({ timeoutMs: 400, fixture: { probe: late.install } });
  const afterDeadline = await timed.ended;
  assert.ok(late.wasAsked(), 'the call reached the installation of the probe before its deadline');
  assert.equal(afterDeadline.outcome, 'rejected: Timeout 400ms exceeded.');
  assert.deepEqual(afterDeadline.sent, [], `sent to Chrome after the deadline: ${afterDeadline.sent.join(', ')}`);
  assert.deepEqual(afterDeadline.verdicts, [], 'a click that never went out is not reported');
  assert.ok(!afterDeadline.log.some((line) => line.includes('the click proceeds without it')), afterDeadline.log.join(' | '));
  late.arrive();
  await turn();
  assert.deepEqual(late.removed, ['stop', 'dispose'], 'the probe the page installed after all is stopped and freed');
  assert.deepEqual(timed.sent, []);

  // It is cancelled. The installation then fails: nothing is left to remove (an unhandled rejection would fail this test).
  const never = heldProbe();
  const cancelled = controlledClick({ fixture: { probe: never.install } });
  await never.asked;
  await cancelled.controller.abort(new Error('QA: the call was cancelled'));
  const afterCancel = await cancelled.ended;
  assert.deepEqual([afterCancel.outcome, afterCancel.sent, afterCancel.verdicts], ['rejected: QA: the call was cancelled', [], []]);
  never.fail(new Error('Execution context was destroyed'));
  await turn();
  assert.deepEqual([never.removed, cancelled.sent], [[], []]);

  // The hook alone, whatever the race answered: in a call that has ended, a probe the page did install is removed as
  // well, the error the call ended with is thrown, and nothing counts as sent.
  const hooks = createPointerHooks();
  const call = new AbortController();
  call.abort(new Error('QA: the call ended'));
  const installed = heldProbe();
  installed.arrive();
  const progress = { ...fakeProgress(), signal: call.signal };
  const handle = { _evaluateHandleInUtility: installed.install, evaluateInUtility: async () => ({ x: 0, y: 0, width: 1, height: 1 }) };
  await assert.rejects(hooks.beforePerform(handle, progress, { name: 'click' }), /^Error: QA: the call ended$/);
  await turn();
  assert.deepEqual(installed.removed, ['stop', 'dispose']);
  assert.equal(await hooks.stability(handle, progress, { name: 'click' }), 'done', 'a later click in the call is not refused as a second one');
  assert.deepEqual(hooks.deliveriesSince(0), []);

  // The other cases are as before: in a call still running, a probe the page installs in time confirms the click, and an
  // installation that fails leaves a click sent once and unverified.
  const inTime = heldProbe([{ type: 'pointerdown', onTarget: true }]);
  const running = controlledClick({ timeoutMs: 5000, fixture: { probe: inTime.install } });
  await inTime.asked;
  inTime.arrive();
  const confirmed = await running.ended;
  assert.deepEqual([confirmed.outcome, confirmed.sent, confirmed.verdicts], ['resolved', ONE_CLICK, ['confirmed']]);
  const failed = await controlledClick({ timeoutMs: 5000, fixture: { probe: 'install-fails' } }).ended;
  assert.deepEqual([failed.outcome, failed.sent, failed.verdicts], ['resolved', ONE_CLICK, ['probe_unavailable']]);
  assert.ok(failed.log.some((line) => line.includes('the click proceeds without it')), failed.log.join(' | '));
});

// After a double click upstream waits for nothing more, so nothing later in the call looks at its deadline. A call that
// ended while the probe was being read back was taken for a probe the page could not answer (this release before the
// change): the double click finished as a success after its own deadline, with a note about a changed document. Such a
// call now ends with its own error. Three ends are kept apart: no verdict before the call ended (interrupted), a
// document that changed in a call still running (unreadable, as before), and a call that failed only after its verdict.
test('a call that ends while the delivery check is read back ends with its own error; a verdict already read is kept', async () => {
  // The page does not answer the read-back (it is busy), and the call's deadline passes.
  const silent = { probe: async () => ({ _objectId: 'probe', evaluate: () => new Promise(() => {}), dispose() {} }) };
  const twice = await controlledClick({ action: 'dblclick', timeoutMs: 400, fixture: silent }).ended;
  assert.equal(twice.outcome, 'rejected: Timeout 400ms exceeded.', 'the double click ended as a success after its deadline');
  assert.deepEqual(twice.sent, ONE_DOUBLE_CLICK, `sent to Chrome: ${twice.sent.join(', ')}`);
  assert.deepEqual(twice.deliveries.map((entry) => [entry.action, entry.verdict, entry.detail]), [['dblclick', 'interrupted', 'Timeout 400ms exceeded.']]);
  const once = await controlledClick({ timeoutMs: 400, fixture: silent }).ended;
  assert.deepEqual([once.outcome, once.sent, once.verdicts], ['rejected: Timeout 400ms exceeded.', ONE_CLICK, ['interrupted']]);
  // The document changed under the click, in a call still running: the click went out once and its delivery is
  // unknown, as before, and the call goes on.
  const changed = await controlledClick({ action: 'dblclick', timeoutMs: 5000, fixture: { probe: 'unreadable' } }).ended;
  assert.deepEqual([changed.outcome, changed.sent, changed.verdicts], ['resolved', ONE_DOUBLE_CLICK, ['probe_unreadable']]);
  // The page confirmed the click, and upstream's wait for what the click started (a navigation) then outlasts the
  // call. Playwright's timeout ends it; the verdict stays "confirmed", and nothing unknown is reported for it. That the
  // attempt then failed is kept beside the verdict, for a result that would not show it (a call upstream had handed back).
  const slow = await controlledClick({ timeoutMs: 400, fixture: { settle: (progress) => progress.race(new Promise(() => {})) } }).ended;
  assert.deepEqual([slow.outcome, slow.sent, slow.verdicts], ['rejected: Timeout 400ms exceeded.', ONE_CLICK, ['confirmed']]);
  assert.deepEqual(slow.deliveries.map((entry) => [entry.thenFailed, entry.failure, entry.detail]), [[true, 'Timeout 400ms exceeded.', '']]);

  // The hook alone, in a call that has ended (Playwright aborts the progress signal with the error the call ends with),
  // through what the patched code does with an attempt that throws: attemptFailed, then releaseProbe.
  const call = new AbortController();
  call.abort(new Error('QA: the call ended'));
  const readBack = async (probe) => {
    const hooks = createPointerHooks();
    const attempt = await hooks.beforePerform({ _evaluateHandleInUtility: async () => probe }, fakeProgress(), { name: 'click' });
    const thrown = await hooks.afterPerform(null, { ...fakeProgress(), signal: call.signal }, { name: 'click' }, attempt).then(() => null, (error) => error);
    if (thrown)
      hooks.attemptFailed(attempt, thrown);
    hooks.releaseProbe(attempt);
    return [thrown?.message, hooks.deliveriesSince(0).map((entry) => [entry.verdict, entry.detail])];
  };
  const answering = (seen) => ({ _objectId: 'probe', evaluate: async (read) => read({ stop: () => seen }), dispose() {} });
  assert.deepEqual(await readBack(answering([{ type: 'click', onTarget: true }])), ['QA: the call ended', [['confirmed', '']]], 'a verdict read as the call ended is kept');
  assert.deepEqual(await readBack(answering([])), ['QA: the call ended', [['denied', '']]]);
  assert.deepEqual(await readBack({ _objectId: 'probe', evaluate: async () => {
    throw new Error('Execution context was destroyed');
  }, dispose() {} }), ['QA: the call ended', [['interrupted', 'QA: the call ended']]]);
  assert.deepEqual(await readBack(undefined), ['QA: the call ended', [['interrupted', 'QA: the call ended']]], 'no probe, and the call has ended');
});

// Tool calls are not serialized, so a click of one call can end while another call is under way. A verdict is kept with the
// call its attempt was made for (the server names the call; whichever call is current when the verdict is recorded does
// not matter), and a call is given the verdicts of its own attempts.
test('each verdict is kept with the call its attempt was made for', async () => {
  let current;
  const hooks = createPointerHooks({ currentCall: () => current });
  const action = { name: 'click' };
  const begin = async (call, seen) => {
    current = call;
    const handle = { _evaluateHandleInUtility: async () => ({ _objectId: 'probe', evaluate: async (read) => read({ stop: () => seen }), dispose() {} }) };
    return await hooks.beforePerform(handle, fakeProgress(), action);
  };
  const verdicts = (call) => hooks.deliveriesSince(mark, call).map((entry) => [entry.verdict, entry.detail]);
  const [first, second] = [{}, {}];
  const mark = hooks.deliveryMark();
  const denied = await begin(first, []);
  const confirmed = await begin(second, [{ type: 'click', onTarget: true }]);
  const interrupted = await begin(first, []);
  // Each attempt ends while the other call is the current one.
  current = second;
  await hooks.afterPerform(null, fakeProgress(), action, denied);
  hooks.attemptFailed(interrupted, new Error('QA: the release was not answered'));
  hooks.releaseProbe(interrupted);
  current = first;
  await hooks.afterPerform(null, fakeProgress(), action, confirmed);
  assert.deepEqual(verdicts(first), [['denied', ''], ['interrupted', 'QA: the release was not answered']]);
  assert.deepEqual(verdicts(second), [['confirmed', '']]);
  assert.deepEqual(verdicts({}), [], 'a call that made no attempt is given none');
  assert.deepEqual(verdicts().map(([verdict]) => verdict), ['denied', 'interrupted', 'confirmed'], 'without a call named: every verdict after the mark');
});

// One short log held every call's verdicts (the last 50), and a call read its own out of it when it ended. A call that
// checks fifty boxes beside it (browser_fill_form clicks each) pushed a click's denial out before that click's call
// could report it. A call's verdicts are now also kept with the call. Of more than are kept there, the confirmed ones
// leave first: they add no note to a result.
test('a call keeps its own verdicts whatever the calls beside it record, and its warnings ahead of its confirmed clicks', async () => {
  let current;
  const hooks = createPointerHooks({ currentCall: () => current });
  const progress = () => ({ log() {}, race: (promise) => promise });
  const click = async (call, seen) => {
    current = call;
    const handle = { _evaluateHandleInUtility: async () => ({ _objectId: 'probe', evaluate: async (read) => read({ stop: () => seen }), dispose() {} }) };
    await hooks.afterPerform(null, progress(), { name: 'click' }, await hooks.beforePerform(handle, progress(), { name: 'click' }));
  };
  const onTarget = [{ type: 'click', onTarget: true }];
  const verdicts = (call) => hooks.deliveriesSince(mark, call).map((entry) => entry.verdict);
  const [mine, beside, busy, unlucky] = [{}, {}, {}, {}];
  const mark = hooks.deliveryMark();
  await click(mine, []);
  for (let index = 0; index < 55; index += 1)
    await click(beside, onTarget);
  assert.deepEqual(verdicts(mine), ['denied'], 'another call\'s clicks pushed this call\'s verdict out');
  assert.deepEqual(verdicts(beside), Array(50).fill('confirmed'), 'a call\'s own verdicts are bounded too');
  // The short log of every call's verdicts is as it was: the last 50, in order.
  assert.deepEqual(hooks.deliveriesSince(mark).map((entry) => entry.seq), Array.from({ length: 50 }, (unused, index) => index + 7));
  // Inside one call: its first click was denied, and 55 confirmed ones followed.
  await click(busy, []);
  for (let index = 0; index < 55; index += 1)
    await click(busy, onTarget);
  assert.deepEqual(verdicts(busy), ['denied', ...Array(49).fill('confirmed')]);
  // When every verdict is a warning, the oldest leaves.
  for (let index = 0; index < 52; index += 1)
    await click(unlucky, [{ type: 'click', onTarget: false, index }]);
  assert.deepEqual(hooks.deliveriesSince(mark, unlucky).map((entry) => [entry.verdict, entry.seen[0].index]), Array.from({ length: 50 }, (unused, index) => ['denied', index + 2]));
  // A confirmed click whose attempt failed afterwards can add a note too, and stays ahead of those that went through.
  const late = {};
  current = late;
  const failing = await hooks.beforePerform({ _evaluateHandleInUtility: async () => ({ _objectId: 'probe', evaluate: async (read) => read({ stop: () => onTarget }), dispose() {} }) }, progress(), { name: 'click' });
  await hooks.afterPerform(null, progress(), { name: 'click' }, failing);
  hooks.attemptFailed(failing, new Error('QA: the navigation did not finish'));
  hooks.releaseProbe(failing);
  for (let index = 0; index < 55; index += 1)
    await click(late, onTarget);
  assert.deepEqual(hooks.deliveriesSince(mark, late).map((entry) => [entry.verdict, entry.failure]), [['confirmed', 'QA: the navigation did not finish'], ...Array(49).fill(['confirmed', ''])]);
  // A call named by something that cannot key the per-call list is read from the short log, as before.
  await click('named-by-a-string', []);
  assert.deepEqual(verdicts('named-by-a-string'), ['denied']);
  assert.deepEqual(verdicts({}), [], 'a call that made no attempt is given none');
});

// What the agent is told, through the server's own tool gateway: the real createServerCore over the real relay and
// Playwright's consumers and MCP tools, with a stand-in Chrome (as in unit_server.test.mjs). The element upstream's
// browser_click resolves is a stand-in whose click and dblclick run the pointer path above, under the hooks this server
// installed. The failure is a synthetic one that quotes the relay's one-time addresses.
const TOKEN = 'e'.repeat(64);
const CDP_ID = '0f8fad5b-d9cb-469f-a165-70867728950e';
const EXTENSION_ID = '7c9e6679-7425-40de-944b-e07fc1f90ae7';
const textOf = (result) => (result.content || []).filter((part) => part.type === 'text').map((part) => part.text).join('\n');
// The one line of a result's "Input delivery" section.
const noteOf = (result) => {
  const [, section, ...more] = textOf(result).split('### Input delivery\n');
  assert.ok(section !== undefined && !more.length, `one "Input delivery" section: ${textOf(result)}`);
  const lines = section.split('\n### ')[0].split('\n').filter(Boolean);
  assert.equal(lines.length, 1, `one note: ${section}`);
  return lines[0];
};

test('through the server: an interrupted click is an error that says BROWSER_INPUT_NOT_VERIFIED once, with the failure redacted, and nothing is sent again', async (t) => {
  const runtime = { ...loadPinnedPlaywright(NODE_MODULES), extension: PINS.extension };
  const guard = await startMockGuard({ token: TOKEN, decide: (message) => ('armed' in message ? { armed: true } : { block: '' }) });
  t.after(() => guard.close());
  const core = createServerCore({
    loadRuntime: () => runtime,
    guardEnvironment: { configured: true, endpoint: parseGuardEndpoint(guard.endpoint), token: TOKEN },
    framePreparer: { prepare: async () => ({ prepared: false }) },
  });
  t.after(() => core.shutdown());
  const link = textOf(await core.callTool('browser_connect')).split('\n').find((line) => line.startsWith('chrome-extension://'));
  const chrome = await connectFakeChrome(runtime.utils.ws, new URL(link).searchParams.get('mcpRelayUrl'),
    { tabs: [{ id: 7, url: 'https://allowed.example/start', title: 'Start', windowId: 1, index: 0, active: true }] });
  t.after(async () => chrome.close());
  for (const deadline = Date.now() + 20_000; core.connection.state !== 'ready';) {
    assert.ok(Date.now() < deadline && core.connection.state !== 'closed', `connection ${core.connection.state}: ${core.connection.reason}`);
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  // The same patched bytes as the server's bundle (patchedInternals checks the postimage), under the server's own hooks.
  patchedInternals().tools.setPointerActionHooks((await core.runtime()).pointerHooks);
  let call;
  const click = (action, scenario) => {
    call = null;
    const through = (name) => async (options) => {
      assert.equal(name, action, `upstream called ${name}`);
      call = realPointerCall({ action, deadlineMs: 400, options: options.modifiers ? { modifiers: options.modifiers } : {}, ...scenario });
      await call.run();
    };
    core.connection.backend()._context.currentTab().targetLocator = async () => ({ locator: { click: through('click'), dblclick: through('dblclick') }, selector: '#pay' });
    return core.callTool('browser_click', { target: '#pay', ...(action === 'dblclick' ? { doubleClick: true } : {}) });
  };
  const failure = `QA: no answer from ws://127.0.0.1:9/cdp/${CDP_ID} (extension at ws://127.0.0.1:9/extension/${EXTENSION_ID})`;

  const interrupted = await click('click', { failOnce: 'mouseReleased', failure });
  const text = textOf(interrupted);
  assert.equal(interrupted.isError, true, text);
  assert.deepEqual(call.mouse.sent, ONE_CLICK, `sent to Chrome: ${call.mouse.sent.join(', ')}`);
  assert.equal(text.split('BROWSER_INPUT_NOT_VERIFIED').length - 1, 1, text);
  assertUnknownEffectNote(noteOf(interrupted));
  assert.ok(noteOf(interrupted).includes('QA: no answer from ws://127.0.0.1:9/cdp/<redacted> (extension at ws://127.0.0.1:9/extension/<redacted>)'),
    `the note quotes the failure with its addresses redacted: ${noteOf(interrupted)}`);
  assert.match(text, /^### Error\n.*Timeout 400ms exceeded/m, 'upstream\'s own error for the call stays, next to the note');
  for (const id of [CDP_ID, EXTENSION_ID, CDP_ID.slice(0, 8), EXTENSION_ID.slice(0, 8)])
    assert.ok(!JSON.stringify(interrupted).includes(id), `the result quotes a one-time address: ${id}`);

  // A failure longer than the 200 characters the note keeps. The addresses are redacted before the line is cut: cut first,
  // this line would end in the first five characters of the address, which the redactor no longer recognizes. So no
  // part of the address may be left, however the line ends; that it was cut at all shows in the note's length.
  const long = await click('click', { failOnce: 'mouseReleased', failure: `${'x'.repeat(130)} ws://127.0.0.1:9/cdp/${CDP_ID} ${'y'.repeat(300)}` });
  assertUnknownEffectNote(noteOf(long));
  assert.ok(noteOf(long).includes(`${'x'.repeat(130)} ws://127.0.0.1:9/cdp/`) && !noteOf(long).includes('yyy'), noteOf(long));
  assert.ok(!JSON.stringify(long).includes(CDP_ID.slice(0, 4)), `the result keeps the start of a one-time address: ${textOf(long)}`);
  // The server redacts what it prints, whatever the hook kept: a delivery whose reason still quotes the addresses.
  const hooks = (await core.runtime()).pointerHooks;
  const { deliveriesSince } = hooks;
  hooks.deliveriesSince = () => [{ action: 'click', verdict: 'interrupted', seen: [], detail: failure }];
  const quoted = await click('click', {}).finally(() => {
    hooks.deliveriesSince = deliveriesSince;
  });
  assert.ok(textOf(quoted).includes('ws://127.0.0.1:9/cdp/<redacted> (extension at ws://127.0.0.1:9/extension/<redacted>)'), textOf(quoted));
  assert.ok(!JSON.stringify(quoted).includes(CDP_ID) && !JSON.stringify(quoted).includes(EXTENSION_ID), textOf(quoted));

  const twice = await click('dblclick', { failOnce: 'mouseReleased', failAt: 2, failure });
  assert.equal(twice.isError, true, textOf(twice));
  assert.deepEqual([call.mouse.sent, call.mouse.clickCounts], [ONE_DOUBLE_CLICK, [1, 1, 2, 2]], 'no third press went out');
  assertUnknownEffectNote(noteOf(twice), 'dblclick');
  assert.ok(!JSON.stringify(twice).includes(CDP_ID));

  // The neighbouring calls on the same server: a click Chrome answers, and one that upstream's hit-target check answers
  // for after the input. That one is not sent again either, and is reported as any attempt that ended there.
  const plain = await click('click', {});
  assert.equal(plain.isError, undefined, textOf(plain));
  assert.deepEqual(call.mouse.sent, ONE_CLICK);
  assert.doesNotMatch(textOf(plain), /Input delivery|BROWSER_INPUT/);
  const caught = await click('click', { fixture: { intercepted: 1 } });
  assert.equal(caught.isError, true, textOf(caught));
  assert.deepEqual(call.mouse.sent, ONE_CLICK, `sent to Chrome: ${call.mouse.sent.join(', ')}`);
  assert.match(textOf(caught), /^### Error\n.*Timeout 400ms exceeded/m);
  assert.equal(textOf(caught).split('BROWSER_INPUT_NOT_VERIFIED').length - 1, 1, textOf(caught));
  assertUnknownEffectNote(noteOf(caught));
  // A click the page confirmed, whose call then times out in upstream's wait for what the click started. The call
  // ends with Playwright's own error and no note: the click's delivery is known, and it was sent once.
  const slow = await click('click', { fixture: { settle: (progress) => progress.race(new Promise(() => {})) } });
  assert.equal(slow.isError, true, textOf(slow));
  assert.match(textOf(slow), /^### Error\n.*Timeout 400ms exceeded/m);
  assert.doesNotMatch(textOf(slow), /Input delivery|BROWSER_INPUT/);
  assert.deepEqual(call.mouse.sent, ONE_CLICK);
});

// The same gateway, with the click going the whole way through Playwright's own in-process channel: upstream's
// browser_click clicks the client's own locator, the call travels the client connection and the dispatcher (which runs it
// under its own ProgressController, with the call's timeout as its deadline) to the bundle's Frame.click, the patched
// pointer path and the page's own Mouse, and its events go down the real CDP session and relay to the stand-in Chrome,
// which lists what it got. The server's runtime is this file's compiled copy of the production postimage
// (patchedInternals), so that the classes behind the channel are the ones this file can reach. Stated by the test: the
// page's answers about each element (standInElement, by selector), and what Chrome does on a command or answers to it
// (says). Upstream's own lookup of the target asks the page for the element, which this Chrome does not render; it is
// replaced by the locator that lookup returns.
const TAB = 7;
async function until(predicate, what) {
  for (const deadline = Date.now() + 20_000; !predicate();) {
    assert.ok(Date.now() < deadline, `not in time: ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

async function serverOverTheChannel(t, { refused = () => '' } = {}) {
  const bundle = patchedInternals();
  const runtime = { bundle, utils: loadPinnedUtils(NODE_MODULES), playwright: bundle.inprocess.playwright, extension: PINS.extension };
  const guard = await startMockGuard({ token: TOKEN, decide: (message) => ('armed' in message ? { armed: true } : { block: message.url ? refused(message.url) : '' }) });
  t.after(() => guard.close());
  const core = createServerCore({
    loadRuntime: () => runtime,
    guardEnvironment: { configured: true, endpoint: parseGuardEndpoint(guard.endpoint), token: TOKEN },
    framePreparer: { prepare: async () => ({ prepared: false }) },
  });
  t.after(() => core.shutdown());
  const link = textOf(await core.callTool('browser_connect')).split('\n').find((line) => line.startsWith('chrome-extension://'));
  const says = { onCommand: null, answer: null };
  const chrome = await connectFakeChrome(runtime.utils.ws, new URL(link).searchParams.get('mcpRelayUrl'), {
    tabs: [{ id: TAB, url: 'https://allowed.example/start', title: 'Start', windowId: 1, index: 0, active: true }],
    onCommand: (method, params) => method === 'chrome.debugger.sendCommand' && says.onCommand?.(params[1], params[2]),
    answer: (method, params) => says.answer?.(method, params),
  });
  t.after(async () => chrome.close());
  await until(() => core.connection.state === 'ready' || core.connection.state === 'closed', 'the connection');
  assert.equal(core.connection.state, 'ready', String(core.connection.reason));
  const tab = core.connection.backend()._context.currentTab();
  // The server's side of the channel: the frame the client's locator belongs to, and the elements it finds.
  const frame = tab.page._connection.toImpl(tab.page.mainFrame());
  assert.ok(frame instanceof bundle.__qa.Frame, 'the frame behind the channel is the patched bundle\'s');
  const elements = new Map();
  frame.selectors.callOnSelectorHandle = (target) => elements.get(target.selector)();
  tab.targetLocator = async ({ target }) => ({ locator: tab.page.locator(target), selector: target });
  return {
    core, chrome, tab, says,
    hooks: (await core.runtime()).pointerHooks,
    element: (selector, answers) => elements.set(selector, standInElement(frame, answers)),
    // The mouse events Chrome got, in order.
    mouseEvents: () => chrome.cdp('Input.dispatchMouseEvent').map((params) => params.type),
    // A round trip through Playwright and the stand-in: whatever was sent to Chrome before it has arrived there.
    arrived: async () => await tab.page.context().cookies(),
  };
}

// Tool calls are not serialized: main.mjs hands each to the server as it comes, and upstream returns a click's call as soon
// as a dialog shows, with the click still under way. With one list of verdicts read by every call (release 0.5.0), a call
// was told of the clicks of whichever call ran beside it: a confirmed click became an error for another click's denial.
test('over Playwright\'s own channel: a call is told of its own clicks only, also beside another click and under a dialog', async (t) => {
  const { core, chrome, tab, says, hooks, element, mouseEvents } = await serverOverTheChannel(t);
  // Two clicks at once: the first is held at the last question before its click, while the second, for which the page
  // recorded no trusted event, runs from start to end.
  const held = deferred();
  const go = deferred();
  element('#slow', { probe: [{ type: 'pointerdown', onTarget: true }], atPoint: async () => {
    held.resolve();
    await go.promise;
  } });
  element('#pay', { probe: [] });
  const mark = hooks.deliveryMark();
  const slowCall = core.callTool('browser_click', { target: '#slow' });
  await held.promise;
  const pay = await core.callTool('browser_click', { target: '#pay' });
  go.resolve();
  const slow = await slowCall;
  assert.equal(pay.isError, true, textOf(pay));
  assert.equal(textOf(pay).split('BROWSER_INPUT_UNCONFIRMED').length - 1, 1, textOf(pay));
  assert.equal(slow.isError, undefined, `a confirmed click is an error for another call's click: ${textOf(slow)}`);
  assert.doesNotMatch(textOf(slow), /Input delivery|BROWSER_INPUT/);
  assert.deepEqual(mouseEvents(), [...ONE_CLICK, ...ONE_CLICK], 'each click went out once');
  // How: on the far side of the channel each attempt was named for the call it was made for.
  const recorded = hooks.deliveriesSince(mark);
  assert.deepEqual(recorded.map((entry) => entry.verdict), ['denied', 'confirmed']);
  assert.ok(recorded.every((entry) => entry.call !== undefined), 'an attempt reached the hooks without its call\'s mark');
  assert.notEqual(recorded[0].call, recorded[1].call);

  // A click that opens a dialog. Its call returns once the dialog shows; the page answers the probe only when the dialog
  // is gone, here while browser_handle_dialog is still under way. That call is not told of a click it did not make.
  const dialogGone = deferred();
  element('#ask', { probe: async () => ({
    _objectId: 'probe',
    evaluate: async (read) => {
      await dialogGone.promise;
      return read({ stop: () => [] });
    },
    dispose() {},
  }) });
  says.onCommand = (method, params) => {
    if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased')
      chrome.emit(TAB, 'Page.javascriptDialogOpening', { url: 'https://allowed.example/start', message: 'Sure?', type: 'confirm', hasBrowserHandler: false, defaultPrompt: '' });
  };
  const askMark = hooks.deliveryMark();
  const ask = await core.callTool('browser_click', { target: '#ask' });
  says.onCommand = null;
  assert.equal(ask.isError, undefined, textOf(ask));
  assert.match(textOf(ask), /### Modal state\n.*"confirm" dialog with message "Sure\?".*browser_handle_dialog/);
  assert.deepEqual(hooks.deliveriesSince(askMark), [], 'the click is still under way when its call returns');
  // The result says so, in place of a verdict it does not have: with no note it would read as a confirmed click.
  assertNoVerdictNote(noteOf(ask));
  assert.equal(noteOf(ask), noVerdictInputMessage());
  assert.doesNotMatch(textOf(ask), SAYS_SENT);
  // The dialog's call is held where upstream waits for the page to settle after the answer.
  const settling = deferred();
  const settled = deferred();
  tab.waitForTimeout = async () => {
    settling.resolve();
    await settled.promise;
  };
  const dialogCall = core.callTool('browser_handle_dialog', { accept: true });
  await settling.promise;
  dialogGone.resolve();
  await until(() => hooks.deliveriesSince(askMark).length, 'the verdict of the click that opened the dialog');
  settled.resolve();
  const dialog = await dialogCall;
  delete tab.waitForTimeout;
  assert.equal(dialog.isError, undefined, textOf(dialog));
  assert.doesNotMatch(textOf(dialog), /Input delivery|BROWSER_INPUT/, 'the dialog\'s call is told of the click that opened it');
  assert.deepEqual(chrome.cdp('Page.handleJavaScriptDialog').map((params) => params.accept), [true], 'the dialog was answered while the click was under way');
  assert.deepEqual(mouseEvents().slice(6), ONE_CLICK);
  // The verdict is kept with the click's own call. That call had returned, saying that its click was not verified; no
  // result carries the verdict itself, whichever call is under way when it comes.
  const [late] = hooks.deliveriesSince(askMark);
  assert.equal(late.verdict, 'denied');
  assert.ok(late.call !== undefined && !recorded.some((entry) => entry.call === late.call));
});

// The dialog a click opened can be gone again before the click's result is written, with the page still not having
// answered the delivery check: the owner answers it in Chrome, say. Here Chrome reports it closed as upstream starts to
// write the result of the call it handed back, so nothing in that result shows a dialog. The result has no verdict of its
// own either way, and says so in the same words as with the dialog open. Read only while a dialog stood open in the tab,
// the missing verdict left such a result without a note, and it read as a confirmed click.
test('over Playwright\'s own channel: a click handed back with no verdict says so also when the dialog it opened is gone before its result is written', async (t) => {
  const { core, chrome, tab, says, hooks, element, mouseEvents } = await serverOverTheChannel(t);
  const answer = deferred();
  element('#ask', { probe: async () => ({
    _objectId: 'probe',
    evaluate: async (read) => {
      await answer.promise;
      return read({ stop: () => [{ type: 'click', onTarget: true }] });
    },
    dispose() {},
  }) });
  says.onCommand = (method, params) => {
    if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased')
      chrome.emit(TAB, 'Page.javascriptDialogOpening', { url: 'https://allowed.example/start', message: 'Sure?', type: 'confirm', hasBrowserHandler: false, defaultPrompt: '' });
  };
  // Upstream reads the tab's dialogs first when it writes a result (Tab.captureSnapshot). The stand-in Chrome reports the
  // dialog closed just before that; when it does is this test's statement.
  const { captureSnapshot } = tab;
  let openAtHandBack = -1;
  tab.captureSnapshot = async function(...args) {
    openAtHandBack = tab.modalStates().length;
    chrome.emit(TAB, 'Page.javascriptDialogClosed', { result: true, userInput: '' });
    await until(() => !tab.modalStates().length, 'upstream to hear that the dialog closed');
    return await captureSnapshot.apply(this, args);
  };
  const mark = hooks.deliveryMark();
  const result = await core.callTool('browser_click', { target: '#ask' });
  says.onCommand = null;
  delete tab.captureSnapshot;
  assert.equal(openAtHandBack, 1, 'upstream handed the call back for the dialog');
  assert.equal(result.isError, undefined, textOf(result));
  assert.deepEqual(mouseEvents(), ONE_CLICK);
  assert.deepEqual(hooks.deliveriesSince(mark), [], 'the click has no verdict when its result is written');
  assert.doesNotMatch(textOf(result), /Modal state|dialog with message/, 'nothing in the result shows a dialog');
  assertNoVerdictNote(noteOf(result));
  assert.equal(noteOf(result), noVerdictInputMessage(), 'the one note, as with the dialog open');
  // The page answers afterwards. The verdict stays with the click's own call, and the next call's result has none of it.
  answer.resolve();
  await until(() => hooks.deliveriesSince(mark).length, 'the verdict of the click');
  const [late] = hooks.deliveriesSince(mark);
  assert.equal(late.verdict, 'confirmed');
  element('#next', { probe: [{ type: 'pointerdown', onTarget: true }] });
  const next = await core.callTool('browser_click', { target: '#next' });
  assert.equal(next.isError, undefined, textOf(next));
  assert.doesNotMatch(textOf(next), /Input delivery|BROWSER_INPUT/);
  assert.deepEqual(hooks.deliveriesSince(mark).map((entry) => [entry.verdict, entry.call === late.call]), [['confirmed', true], ['confirmed', false]]);
  assert.deepEqual(mouseEvents(), [...ONE_CLICK, ...ONE_CLICK], 'neither click was sent again');
});

// A click that opens a dialog, and whose attempt is known to have ended at the dispatch when its result is written: Chrome
// answers the release with an error. Upstream still hands the call back for the dialog, as a success. The result is an
// error that says what is known of the click, and it keeps the dialog, which has to be handled either way.
test('over Playwright\'s own channel: a click known to have failed when its result is written is an error that keeps the dialog it opened', async (t) => {
  const { core, chrome, tab, says, hooks, element, mouseEvents } = await serverOverTheChannel(t);
  tab.actionTimeoutOptions = { timeout: 400 };
  element('#ask', { probe: [{ type: 'pointerdown', onTarget: true }] });
  const failure = 'QA: no answer to this release';
  const release = (method, params) => method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased';
  says.onCommand = (method, params) => {
    if (release(method, params))
      chrome.emit(TAB, 'Page.javascriptDialogOpening', { url: 'https://allowed.example/start', message: 'Sure?', type: 'confirm', hasBrowserHandler: false, defaultPrompt: '' });
  };
  says.answer = (method, params) => (release(method, params) ? new Error(failure) : undefined);
  // That the attempt has ended when the result is written is this test's statement: upstream starts to write the result
  // of the call it handed back (Tab.captureSnapshot) once Chrome's answer to the release has reached the click.
  const { captureSnapshot } = tab;
  tab.captureSnapshot = async function(...args) {
    await until(() => hooks.deliveriesSince(0).length, 'the end of the attempt');
    return await captureSnapshot.apply(this, args);
  };
  // The Playwright call the click belongs to, which goes on after the tool call was handed back (see the end).
  let clickCall;
  const { beforePerform } = hooks;
  hooks.beforePerform = (handle, progress, action) => {
    clickCall = progress;
    return beforePerform(handle, progress, action);
  };
  const result = await core.callTool('browser_click', { target: '#ask' });
  says.onCommand = null;
  says.answer = null;
  delete tab.captureSnapshot;
  const text = textOf(result);
  assert.equal(result.isError, true, text);
  assert.match(text, /^### Error\nBROWSER_INPUT_NOT_VERIFIED: /);
  assert.equal(text.split('BROWSER_INPUT_NOT_VERIFIED').length - 1, 1, text);
  const [, note] = text.split('\n');
  assertUnknownEffectNote(note);
  assert.ok(note.includes(`(Protocol error (Input.dispatchMouseEvent): ${failure})`), note);
  assert.match(text, /### Modal state\n.*"confirm" dialog with message "Sure\?".*browser_handle_dialog/, 'the dialog stays in the result');
  assert.doesNotMatch(text, SAYS_SENT);
  assert.deepEqual(hooks.deliveriesSince(0).map((entry) => entry.verdict), ['interrupted']);
  assert.deepEqual(mouseEvents(), ONE_CLICK);
  // The dialog is handled as any other, by a call that is told nothing of the click; nothing is sent again after it.
  const dialog = await core.callTool('browser_handle_dialog', { accept: true });
  assert.equal(dialog.isError, undefined, textOf(dialog));
  assert.doesNotMatch(textOf(dialog), /Input delivery|BROWSER_INPUT/);
  assert.deepEqual(chrome.cdp('Page.handleJavaScriptDialog').map((params) => params.accept), [true]);
  assert.deepEqual(mouseEvents(), ONE_CLICK, 'the click went out again once the dialog was gone');
  // Upstream goes on trying the failed click until the deadline of its own call, and this server refuses it each time.
  // The test ends when that call has ended: the patched bundle is one for this file, and it would hand a click still
  // being tried to the hooks of the next test's server.
  await until(() => clickCall.signal.aborted, 'the deadline of the click\'s own call');
  assert.deepEqual(mouseEvents(), ONE_CLICK, 'the click went out again before its call ended');
  assert.deepEqual(hooks.deliveriesSince(0).map((entry) => entry.verdict), ['interrupted']);
});

// The deadline is the dispatcher's own: upstream's 5 s action timeout, shortened here. Release 0.5.0 sent the whole click to
// Chrome when that deadline passed during the installation of the probe, and reported the call as timed out.
test('over Playwright\'s own channel: a call whose deadline passes while the probe is being installed sends nothing to Chrome', async (t) => {
  const { core, tab, hooks, element, mouseEvents, arrived } = await serverOverTheChannel(t);
  tab.actionTimeoutOptions = { timeout: 400 };
  const late = heldProbe();
  element('#pay', { probe: late.install });
  const result = await core.callTool('browser_click', { target: '#pay' });
  assert.ok(late.wasAsked(), 'the call reached the installation of the probe before its deadline');
  late.arrive();
  await arrived();
  assert.deepEqual(mouseEvents(), [], `sent to Chrome after the deadline: ${mouseEvents().join(', ')}`);
  assert.deepEqual(late.removed, ['stop', 'dispose'], 'the probe the page installed after all is stopped and freed');
  assert.equal(result.isError, true, textOf(result));
  assert.match(textOf(result), /^### Error\n.*Timeout 400ms exceeded/m);
  assert.doesNotMatch(textOf(result), /Input delivery|BROWSER_INPUT/, 'nothing was sent, so no delivery is reported');
  assert.deepEqual(hooks.deliveriesSince(0), []);
  // The next call on the same server, its probe installed in time: one click, confirmed.
  element('#pay', { probe: [{ type: 'pointerdown', onTarget: true }] });
  const next = await core.callTool('browser_click', { target: '#pay' });
  assert.equal(next.isError, undefined, textOf(next));
  assert.deepEqual(mouseEvents(), ONE_CLICK);
  assert.deepEqual(hooks.deliveriesSince(0).map((entry) => entry.verdict), ['confirmed']);
});

// Why an attempt failed is Chrome's or the relay's own line, and it can quote the page. A result whose page output is
// withheld keeps the note, which is this server's fixed text, and leaves that line out.
test('over Playwright\'s own channel: a withheld result keeps the BROWSER_INPUT_NOT_VERIFIED note without the failure\'s own line', async (t) => {
  const { core, chrome, tab, says, hooks, element, mouseEvents } = await serverOverTheChannel(t,
    { refused: (url) => (url.includes('forbidden.example') ? `REFUSED_BY_HOST: ${new URL(url).origin}` : '') });
  tab.actionTimeoutOptions = { timeout: 400 };
  element('#pay', { probe: [{ type: 'pointerdown', onTarget: true }] });
  const failure = 'QA-MARKER-4711: no answer about the page';
  const note = (detail) => `### Input delivery\n${unverifiedInputMessage('click', 'interrupted', detail)}`;
  // Chrome answers the next release with an error, once: the click went out and is not sent again.
  const failNextRelease = () => {
    says.answer = (method, params) => {
      if (method !== 'Input.dispatchMouseEvent' || params.type !== 'mouseReleased')
        return undefined;
      says.answer = null;
      return new Error(failure);
    };
  };
  // On a page the task may read, the note quotes the failure.
  failNextRelease();
  const shown = await core.callTool('browser_click', { target: '#pay' });
  assert.equal(shown.isError, true, textOf(shown));
  assert.ok(textOf(shown).includes(note(`Protocol error (Input.dispatchMouseEvent): ${failure}`)), textOf(shown));
  assert.deepEqual(mouseEvents(), ONE_CLICK);
  // The same failure, and while the click is going out the tab moves to a page the task may not read.
  failNextRelease();
  says.onCommand = (method, params) => {
    if (method === 'Input.dispatchMouseEvent' && params.type === 'mousePressed')
      chrome.navigation(TAB, ['https://forbidden.example/moved']);
  };
  const mark = hooks.deliveryMark();
  const withheld = await core.callTool('browser_click', { target: '#pay' });
  says.onCommand = null;
  const text = textOf(withheld);
  assert.equal(withheld.isError, true, text);
  assert.match(text, /^### Error\nREFUSED_BY_HOST: https:\/\/forbidden\.example\nThe call ran, but its output is withheld: this task may not read https:\/\/forbidden\.example\/moved/);
  assert.equal(text.split('BROWSER_INPUT_NOT_VERIFIED').length - 1, 1, text);
  assert.ok(text.includes(`${note('')}\n`) || text.endsWith(note('')), text);
  assert.ok(!JSON.stringify(withheld).includes('QA-MARKER'), `the withheld result quotes the failure: ${text}`);
  assert.deepEqual(hooks.deliveriesSince(mark).map((entry) => [entry.verdict, entry.detail]), [['interrupted', `Protocol error (Input.dispatchMouseEvent): ${failure}`]],
    'the hooks kept the failure: the server left it out');
  assert.deepEqual(mouseEvents(), [...ONE_CLICK, ...ONE_CLICK], 'neither click was sent again');
});

test('click highlight onDispatch: throwing or hanging highlight never delays, repeats or alters delivery verdicts and callToken', async () => {
  const seen = [];
  const callA = {};
  const callB = {};
  let activeCall = callA;
  const runWithHighlight = async (highlight, action = 'click', clickOptions = {}) => {
    const hooks = createPointerHooks({ currentCall: () => activeCall, highlight });
    patchedInternals().tools.setPointerActionHooks(hooks);
    const mouse = realMouse();
    const { Frame, frame } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], mouse: mouse.make });
    const progress = fakeProgress(1500);
    await Frame.prototype[action].call(frame, progress, { selector: '#target', strict: true }, { timeout: 1500, ...clickOptions });
    return { sent: mouse.sent, deliveries: hooks.deliveriesSince(0, activeCall) };
  };

  // Normal click fires onDispatch synchronously with non-trial action; trial skips onDispatch
  const ok = await runWithHighlight({
    onDispatch: (handle, progress, action, point, performed) => {
      seen.push({ action: action.name, point, hasThen: typeof performed?.then === 'function' });
    },
  });
  assert.deepEqual(ok.sent, ONE_CLICK);
  assert.deepEqual(ok.deliveries.map((e) => [e.verdict, e.call]), [['confirmed', callA]]);
  assert.equal(seen.length, 1);
  assert.deepEqual(seen[0], { action: 'click', point: { x: 10, y: 5 }, hasThen: true });

  await runWithHighlight({ onDispatch: () => seen.push('trial') }, 'click', { trial: true });
  assert.equal(seen.length, 1, 'trial does not trigger onDispatch');

  // Throwing onDispatch does not fail, delay, or repeat the click
  activeCall = callB;
  const threw = await runWithHighlight({
    onDispatch: () => { throw new Error('QA: highlight exploded'); },
  });
  assert.deepEqual(threw.sent, ONE_CLICK);
  assert.deepEqual(threw.deliveries.map((e) => [e.verdict, e.call]), [['confirmed', callB]]);

  // Never-settling onDispatch does not block action.perform
  const t0 = Date.now();
  const hung = await runWithHighlight({
    onDispatch: () => new Promise(() => {}),
  });
  assert.ok(Date.now() - t0 < 500, 'hanging highlight return value is never awaited');
  assert.deepEqual(hung.sent, ONE_CLICK);
  assert.deepEqual(hung.deliveries.map((e) => [e.verdict, e.call]), [['confirmed', callB]]);
});
