// A click whose effect is unknown is sent once, through the pinned Playwright's own pointer path.
//
// Only the page I/O is faked. Frame.click and the element's pointer action are the patched bundle's own
// (the pinned patch applied in memory), driven with the skill's real hooks. A thrown verdict would be
// retried by Playwright's locator retry and click again; the hooks record it instead. See the header of
// skills/chrome_browser/lib/input.mjs. unit_input.test.mjs checks the hooks alone. The last test sends such a click
// through the server's own tool gateway (createServerCore over the real relay, as unit_server.test.mjs does), for what the
// agent is told.
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import Module from 'node:module';
import { SKILL, NODE_MODULES, requirePinnedInstall } from './helpers/env.mjs';
import { startMockGuard } from './helpers/mock_guard.mjs';
import { connectFakeChrome } from './helpers/fake_chrome.mjs';
import { parseGuardEndpoint } from '../../skills/chrome_browser/lib/guard.mjs';
import { createPointerHooks, NOT_SENT_AGAIN, unverifiedInputMessage } from '../../skills/chrome_browser/lib/input.mjs';
import { applyUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import { loadPinnedPlaywright, PINS } from '../../skills/chrome_browser/lib/pinned.mjs';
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
  mod._compile(`${patched};module.exports.__qa = { Frame, ElementHandle, NonRecoverableDOMError, Mouse, RawMouseImpl };\n`, file);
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
// interceptor answers for before it answers "done"; interceptorAnswer: what it answers for them (by default what the pinned
// interceptor answers when it stopped the input in the page). ensureModifiers: the keyboard's, for `modifiers`.
const STOPPED_IN_PAGE = { hitTargetDescription: '<div id="cover"> from <body>' };
function clickFixture({ probe, abortClick = false, moving = false, missingState, mouse, intercepted = 0, interceptorAnswer = STOPPED_IN_PAGE, ensureModifiers = async () => [] }) {
  const { Frame, ElementHandle, NonRecoverableDOMError } = patchedInternals().__qa;
  const counts = { clicks: 0, statesAsked: [], io: [] };
  let moved = 0;
  const noop = async () => {};
  const page = {
    performActionPreChecks: noop,
    openScope: { race: (promise) => promise },
    frameManager: { waitForSignalsCreatedBy: async (progress, waitAfter, fn) => await fn(progress) },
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
  if (mouse)
    page.mouse = mouse(page);
  const frame = Object.create(Frame.prototype);
  Object.assign(frame, {
    _page: page,
    _parentFrame: null,
    _detachedScope: { race: (promise) => promise, isClosed: () => false },
    _asLocator: (selector) => selector,
    raceAgainstEvaluationStallingEvents: (fn) => fn(),
  });
  const box = { x: 1, y: 2, width: 30, height: 10 };
  const handle = Object.create(ElementHandle.prototype);
  Object.assign(handle, {
    _frame: frame,
    _page: page,
    instrumentation: { onBeforeInputAction: noop },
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
    _clickablePoint: async () => ({ point: { x: 10, y: 5 }, box }),
    _checkFrameIsHitTarget: async (progress, point) => ({ framePoint: point }),
    _evaluateHandleInUtility: async (fn) => {
      if (fn.name === 'installProbeInPage') {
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
      // The interceptor's stop() answers for the attempt it was set up for; the later call in upstream's finally is ignored.
      const caught = intercepted > 0;
      intercepted -= 1;
      return { _objectId: 'hit-target', evaluate: async () => (caught ? interceptorAnswer : 'done'), dispose() {} };
    },
  });
  frame.selectors = {
    callOnSelectorHandle: async () => ({
      frameVisible: true,
      result: {
        evaluate: async (read) => read({ log: '', success: true, box }),
        evaluateHandle: async () => handle,
        dispose: () => {},
      },
    }),
  };
  return { Frame, frame, counts };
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
  assert.equal(note, 'BROWSER_INPUT_NOT_VERIFIED: the click attempt was not repeated: it failed at or after the point where the click is dispatched '
    + '(QA: the mouse failed before it sent anything), so the click may have reached the page in full, in part or not at all. '
    + 'Take a fresh browser_snapshot to see its effect before deciding what to do next.');
  const saysSent = /was sent|sent once|went out|began going out/;
  assert.doesNotMatch(note, saysSent);
  assert.doesNotMatch(NOT_SENT_AGAIN, saysSent);
  assert.ok(failed.log.some((line) => line.includes('this attempt failed at or after the point where the click is dispatched')), failed.log.join(' | '));
  assert.ok(!failed.log.some((line) => saysSent.test(line)), `the call log says the click was sent: ${failed.log.join(' | ')}`);
  for (const verdict of ['probe_unavailable', 'probe_unreadable'])
    assert.match(unverifiedInputMessage('click', verdict), /^BROWSER_INPUT_NOT_VERIFIED: the click was sent once and not repeated, but whether it reached the target is unknown: /);
});

// Negative controls on the same path. Nothing is dispatched to a moving, hidden or disabled target: Playwright waits on the
// missing state until the call's deadline and the call ends with its timeout error. The states it asks the page about are
// still every upstream state except "stable", which the host-timed hook replaces. (A covered target is caught inside the
// page by upstream's hit-target interceptor, which a fake page cannot reproduce; the patch leaves it unchanged and pinned.)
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
// modifiers) and a click upstream's hit-target interceptor answers it stopped in the page. Each call still sends one click
// that reaches the page.
test('a failure before the click is dispatched, or a click the hit-target interceptor stopped in the page, is still retried', async () => {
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

  const caught = await realClick({ fixture: { intercepted: 1 } });
  assert.equal(caught.outcome, 'resolved');
  assert.deepEqual(caught.sent, [...ONE_CLICK, ...ONE_CLICK], 'the click the interceptor stopped is sent again, as upstream does');
  assert.ok(caught.log.some((line) => line.includes('intercepts pointer events')));
  assert.deepEqual(caught.deliveries.map((entry) => entry.verdict), ['confirmed'], 'one verdict, for the click that reached the page');
});

// Only the interceptor's own answer that it stopped the input gives the click back. In the pinned bundle its stop() answers
// "done" or { hitTargetDescription }, and a stop() that failed arrives as "done"; so no other answer can reach the hook
// today. The hook still reads the answer instead of trusting that: "error:notconnected" is an answer upstream retries on,
// and it says nothing about what the page received.
test('an answer of the hit-target check that does not say the page was spared does not give the click back', async () => {
  const unproven = await realClick({ fixture: { intercepted: 1, interceptorAnswer: 'error:notconnected' } });
  assert.ok(unproven.log.includes('element was detached from the DOM, retrying'), 'upstream did start over on that answer');
  assert.deepEqual(unproven.sent, ONE_CLICK, `sent to Chrome: ${unproven.sent.join(', ')}`);
  assert.match(unproven.outcome, /^rejected: Timeout 1500ms exceeded/);
  assert.deepEqual(unproven.deliveries.map((entry) => entry.verdict), ['interrupted']);
  // The hook alone, for every kind of answer: after it, is a second click in the same call refused?
  const refusedAfter = async (answer) => {
    const hooks = createPointerHooks();
    const progress = fakeProgress();
    const handle = { _evaluateHandleInUtility: async () => undefined, evaluateInUtility: async () => ({ x: 0, y: 0, width: 1, height: 1 }) };
    const attempt = await hooks.beforePerform(handle, progress, { name: 'click' });
    hooks.interceptedInPage(attempt, answer);
    hooks.releaseProbe(attempt);
    const next = await hooks.stability(handle, progress, { name: 'click' });
    return [next?.missingState === NOT_SENT_AGAIN, hooks.deliveriesSince(0).map((entry) => entry.verdict)];
  };
  assert.deepEqual(await refusedAfter(STOPPED_IN_PAGE), [false, []], 'the interceptor stopped it: upstream may send it again, and nothing is reported');
  for (const answer of [undefined, null, 'error:notconnected', 'done', {}, { hitTargetDescription: 7 }, ['<div id="cover">']])
    assert.deepEqual(await refusedAfter(answer), [true, ['interrupted']], `answer ${JSON.stringify(answer)}`);
});

// What the agent is told, through the server's own tool gateway: the real createServerCore over the real relay and
// Playwright's consumers and MCP tools, with a stand-in Chrome (as in unit_server.test.mjs). The element upstream's
// browser_click resolves is a stand-in whose click and dblclick run the pointer path above, under the hooks this server
// installed. The failure is a synthetic one that quotes the relay's one-time addresses.
const TOKEN = 'e'.repeat(64);
const CDP_ID = '0f8fad5b-d9cb-469f-a165-70867728950e';
const EXTENSION_ID = '7c9e6679-7425-40de-944b-e07fc1f90ae7';
const textOf = (result) => (result.content || []).filter((part) => part.type === 'text').map((part) => part.text).join('\n');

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
  assert.ok(text.includes('### Input delivery\nBROWSER_INPUT_NOT_VERIFIED: the click attempt was not repeated: it failed at or after the point where the click is dispatched '
    + '(Protocol error (Input.dispatchMouseEvent): QA: no answer from ws://127.0.0.1:9/cdp/<redacted> '
    + '(extension at ws://127.0.0.1:9/extension/<redacted>)), so the click may have reached the page in full, in part or not at all. '
    + 'Take a fresh browser_snapshot to see its effect before deciding what to do next.'), text);
  assert.match(text, /^### Error\n.*Timeout 400ms exceeded/m, 'upstream\'s own error for the call stays, next to the note');
  for (const id of [CDP_ID, EXTENSION_ID, CDP_ID.slice(0, 8), EXTENSION_ID.slice(0, 8)])
    assert.ok(!JSON.stringify(interrupted).includes(id), `the result quotes a one-time address: ${id}`);

  // A failure longer than the 200 characters the note keeps. The addresses are redacted before the line is cut: cut first,
  // this line would end in the first five characters of the address, which the redactor no longer recognizes.
  const long = await click('click', { failOnce: 'mouseReleased', failure: `${'x'.repeat(130)} ws://127.0.0.1:9/cdp/${CDP_ID}` });
  assert.ok(textOf(long).includes(`${'x'.repeat(130)} ws://127.0.0.1:9/cdp/<reda), so the click may have reached the page in full, in part or not at all.`), textOf(long));
  assert.ok(!textOf(long).includes(CDP_ID.slice(0, 4)), textOf(long));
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
  assert.match(textOf(twice), /### Input delivery\nBROWSER_INPUT_NOT_VERIFIED: the dblclick attempt was not repeated: it failed at or after the point where the dblclick is dispatched /);
  assert.ok(!JSON.stringify(twice).includes(CDP_ID));

  // The neighbouring calls on the same server: a click Chrome answers, and one the interceptor first stopped in the page.
  const plain = await click('click', {});
  assert.equal(plain.isError, undefined, textOf(plain));
  assert.deepEqual(call.mouse.sent, ONE_CLICK);
  assert.doesNotMatch(textOf(plain), /Input delivery|BROWSER_INPUT/);
  const caught = await click('click', { fixture: { intercepted: 1 } });
  assert.equal(caught.isError, undefined, textOf(caught));
  assert.deepEqual(call.mouse.sent, [...ONE_CLICK, ...ONE_CLICK]);
  assert.doesNotMatch(textOf(caught), /Input delivery|BROWSER_INPUT/);
});
