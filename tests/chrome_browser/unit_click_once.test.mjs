// A click whose effect is unknown is sent once, through the pinned Playwright's own pointer path.
//
// Only the page I/O is faked. Frame.click and the element's pointer action are the patched bundle's own
// (the pinned patch applied in memory), driven with the skill's real hooks. A thrown verdict would be
// retried by Playwright's locator retry and click again; the hooks record it instead. See the header of
// skills/chrome_browser/lib/input.mjs. unit_input.test.mjs checks the hooks alone.
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import Module from 'node:module';
import { SKILL, NODE_MODULES, requirePinnedInstall } from './helpers/env.mjs';
import { createPointerHooks, NOT_SENT_AGAIN } from '../../skills/chrome_browser/lib/input.mjs';
import { applyUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import { PINS } from '../../skills/chrome_browser/lib/pinned.mjs';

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
// interceptor reports as caught in the page before it reports "done". ensureModifiers: the keyboard's, for `modifiers`.
function clickFixture({ probe, abortClick = false, moving = false, missingState, mouse, intercepted = 0, ensureModifiers = async () => [] }) {
  const { Frame, ElementHandle, NonRecoverableDOMError } = patchedInternals().__qa;
  const counts = { clicks: 0, statesAsked: [], io: [], points: [] };
  let moved = 0;
  const noop = async () => {};
  const page = {
    performActionPreChecks: noop,
    openScope: { race: (promise) => promise },
    frameManager: { waitForSignalsCreatedBy: async (progress, waitAfter, fn) => await fn(progress) },
    keyboard: { ensureModifiers, _modifiers: () => new Set() },
    mouse: {
      click: async (progress, x, y) => {
        counts.points.push({ x, y });
        if (abortClick)
          throw new NonRecoverableDOMError('QA: the action ended before the click went out');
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
      return { _objectId: 'hit-target', evaluate: async () => (caught ? { hitTargetDescription: '<div id="cover"> from <body>' } : 'done'), dispose() {} };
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
  const verdicts = typeof hooks.deliveriesSince === 'function' ? hooks.deliveriesSince(0).map((entry) => entry.verdict) : null;
  return { clicks: counts.clicks, outcome, verdicts, log: progress.logs, statesAsked: counts.statesAsked };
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
  // The input itself fails once dispatched: from then on its effect is unknown (the real mouse: unit tests below).
  const failed = await locatorClick('install-fails', { abortClick: true });
  assert.deepEqual([unavailable.clicks, unavailable.outcome], [1, 'resolved']);
  assert.deepEqual([unreadable.clicks, unreadable.outcome], [1, 'resolved']);
  assert.deepEqual(unavailable.verdicts, ['probe_unavailable']);
  assert.deepEqual(unreadable.verdicts, ['probe_unreadable']);
  assert.equal(aborted.clicks, 0);
  assert.match(aborted.outcome, /^rejected: QA: the action ended before the click went out/);
  assert.deepEqual(aborted.verdicts, [], 'a click that never went out is not reported as sent');
  assert.match(failed.outcome, /^rejected: QA: the action ended/);
  assert.deepEqual(failed.verdicts, ['interrupted'], 'a dispatched input that then failed is reported, not passed over');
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

// The pointer mark's hook (patch hunk 3) is told the point each non-trial pointer input is dispatched at, as the input
// starts: the same point the mouse gets, whether or not upstream's hit-target interceptor was set up (force skips it), and
// with the input's own promise. A trial dispatches nothing to the page's handlers and a refused target nothing at all:
// neither is told. The hook's answer is never awaited, so a hook that never settles does not hold up the click.
test('the dispatch-point hook gets the mouse\'s own point for every non-trial pointer input, without holding it up', async () => {
  const run = async (options = {}, fixture = {}) => {
    const told = [];
    const hooks = createPointerHooks({ pointer: { dispatched: (page, action, point, performed) => told.push({ page, action: action.name, point, performed }) } });
    patchedInternals().tools.setPointerActionHooks(hooks);
    const { Frame, frame, counts } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], ...fixture });
    const progress = fakeProgress(fixture.deadlineMs ?? 2000);
    let outcome = 'resolved';
    await Frame.prototype.click.call(frame, progress, { selector: '#target', strict: true }, { timeout: 2000, ...options }).catch((error) => {
      outcome = String(error.message).split('\n')[0];
    });
    return { told, counts, outcome, page: frame._page };
  };
  const plain = await run();
  assert.equal(plain.outcome, 'resolved');
  assert.equal(plain.told.length, 1);
  assert.deepEqual([plain.told[0].action, plain.told[0].point], ['click', { x: 10, y: 5 }]);
  assert.deepEqual(plain.counts.points, [{ x: 10, y: 5 }], 'the mouse got that same point');
  assert.equal(plain.told[0].page, plain.page, 'the page handed over is the one the input went to');
  assert.equal(typeof plain.told[0].performed?.then, 'function', 'the input\'s own promise is handed over');

  const forced = await run({ force: true });
  assert.deepEqual([forced.outcome, forced.counts.clicks, forced.told.length], ['resolved', 1, 1], 'not conditional on the hit-target interceptor');
  assert.deepEqual(forced.told[0].point, { x: 10, y: 5 });

  const trial = await run({ trial: true });
  assert.deepEqual([trial.outcome, trial.told.length], ['resolved', 0], 'a trial is not marked');

  const moving = await run({}, { moving: true, deadlineMs: 500 });
  assert.deepEqual([moving.counts.clicks, moving.told.length], [0, 0], 'a refused target is neither clicked nor marked');

  // A hook that throws or never settles changes nothing for the input.
  for (const dispatched of [() => { throw new Error('QA: the mark failed'); }, () => new Promise(() => {})]) {
    const hooks = createPointerHooks({ pointer: { dispatched } });
    patchedInternals().tools.setPointerActionHooks(hooks);
    const { Frame, frame, counts } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }] });
    await Frame.prototype.click.call(frame, fakeProgress(2000), { selector: '#target', strict: true }, { timeout: 2000 });
    assert.equal(counts.clicks, 1);
    assert.deepEqual(hooks.deliveriesSince(0).map((entry) => entry.verdict), ['confirmed']);
  }
});

// The pinned bundle's own Mouse and Chromium RawMouseImpl over a stand-in CDP session: what `sent` lists is what Chrome would
// get. Mouse.click without a delay issues the move, the press and the release at once, so all three are out before any answer.
// failOnce: the event type whose first answer is an error (the command itself went out, as when Chrome's reply is lost).
function realMouse({ failOnce } = {}) {
  const sent = [];
  let failed = false;
  const make = (page) => {
    const { Mouse, RawMouseImpl } = patchedInternals().__qa;
    const client = {
      send: async (method, params) => {
        sent.push(params.type);
        if (params.type === failOnce && !failed) {
          failed = true;
          throw new Error(`Protocol error (${method}): QA: no answer to this ${params.type}`);
        }
        return {};
      },
    };
    return new Mouse(new RawMouseImpl(page, client, { isDragging: () => false }), page);
  };
  return { make, sent };
}

async function realClick({ failOnce, deadlineMs = 1500, options = {}, fixture = {} } = {}) {
  const hooks = createPointerHooks();
  patchedInternals().tools.setPointerActionHooks(hooks);
  const mouse = realMouse({ failOnce });
  const { Frame, frame } = clickFixture({ probe: [{ type: 'pointerdown', onTarget: true }], mouse: mouse.make, ...fixture });
  const progress = fakeProgress(deadlineMs);
  let outcome = 'resolved';
  await Frame.prototype.click.call(frame, progress, { selector: '#target', strict: true }, { timeout: deadlineMs, ...options }).catch((error) => {
    outcome = `rejected: ${String(error.message).split('\n')[0]}`;
  });
  return { sent: mouse.sent, outcome, log: progress.logs, deliveries: hooks.deliveriesSince(0) };
}

// The inherited defect (reproduced on the pinned bundle before this fix): Chrome's answer to the first mouseReleased is an
// error, Playwright's locator retry treats it as retriable, and the whole click went out a second time and was reported
// confirmed. From the moment the input is dispatched it counts as sent in this call: it is not repeated, and the call says
// that its effect is unknown.
test('a click whose release fails after it went out is not sent again, and its outcome is reported as unknown', async () => {
  const result = await realClick({ failOnce: 'mouseReleased' });
  assert.deepEqual(result.sent, ['mouseMoved', 'mousePressed', 'mouseReleased'], `sent to Chrome: ${result.sent.join(', ')}`);
  assert.match(result.outcome, /^rejected: Timeout 1500ms exceeded/, 'the refused retry waits out the call, as for any refused second click');
  assert.ok(result.log.some((line) => line.includes(NOT_SENT_AGAIN)), 'the call log says why');
  assert.deepEqual(result.deliveries.map((entry) => entry.verdict), ['interrupted']);
  assert.match(result.deliveries[0].detail, /QA: no answer to this mouseReleased/, 'the failure is kept for the result');
  // The same through the modifiers the click restores after it: the click went out, so it is not repeated either.
  let calls = 0;
  const restore = await realClick({ options: { modifiers: ['Shift'] }, fixture: { ensureModifiers: async () => {
    calls += 1;
    if (calls === 2)
      throw new Error('QA: restoring the modifiers failed');
    return [];
  } } });
  assert.deepEqual(restore.sent, ['mouseMoved', 'mousePressed', 'mouseReleased']);
  assert.deepEqual(restore.deliveries.map((entry) => entry.verdict), ['interrupted']);
});

// What has not gone out may still be retried, as upstream does: a failure before the dispatch (here, pressing the modifiers)
// and a click upstream's hit-target interceptor caught in the page. Each call still sends one click that reaches the page.
test('a failure before the click is dispatched, or a click caught in the page by the hit-target interceptor, is still retried', async () => {
  let calls = 0;
  const before = await realClick({ options: { modifiers: ['Shift'] }, fixture: { ensureModifiers: async () => {
    calls += 1;
    if (calls === 1)
      throw new Error('QA: pressing the modifiers failed');
    return [];
  } } });
  assert.equal(before.outcome, 'resolved');
  assert.deepEqual(before.sent, ['mouseMoved', 'mousePressed', 'mouseReleased'], 'the click went out once, on the retry');
  assert.deepEqual(before.deliveries.map((entry) => entry.verdict), ['confirmed']);

  const caught = await realClick({ fixture: { intercepted: 1 } });
  assert.equal(caught.outcome, 'resolved');
  assert.deepEqual(caught.sent, ['mouseMoved', 'mousePressed', 'mouseReleased', 'mouseMoved', 'mousePressed', 'mouseReleased'],
    'the click the page never received is sent again, as upstream does');
  assert.ok(caught.log.some((line) => line.includes('intercepts pointer events')));
  assert.deepEqual(caught.deliveries.map((entry) => entry.verdict), ['confirmed'], 'one verdict, for the click that reached the page');
});
