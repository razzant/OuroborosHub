// Background-safe input for the patched Playwright pointer actions.
//
// Playwright's own "stable" check waits for the page's requestAnimationFrame, which never
// runs in a hidden tab, so a click there times out. These hooks keep every other upstream
// actionability check (visible, enabled, non-inert, scrolling, clickable point, hit target)
// and replace only that wait: the element's box is read twice, a fixed interval apart on the
// server's own clock. A box that moved means "not stable", and Playwright retries until its
// action timeout; nothing is dispatched to a moving, covered, disabled or hidden target. As in
// upstream's own check, the other states are read after that wait, so a target that turned
// disabled during it is not clicked.
//
// After a click, the page is asked whether a trusted pointer event actually reached the
// target. Chrome can acknowledge input to a hidden renderer that never delivers it; that case
// is reported (BROWSER_INPUT_UNCONFIRMED) and the click is never sent again. The verdict is
// recorded, not thrown: Playwright's locator retry (Frame.retryWithProgressAndTimeouts) treats
// any error that is not its own non-retriable kind as "try again" and would click a second
// time. A probe that could not be installed or read back is recorded too, so the result can
// say the click went out once with its delivery unverified instead of passing as confirmed.
//
// A click goes out at most once per Playwright call. Playwright keeps one progress object for a
// call across all its retries, and it starts a click over in three ways: ElementHandle._setChecked
// clicks once more when the state read right after the click finds the element detached; the
// locator retry (above) starts the whole action again after any retriable error, also one thrown
// once the click was going out, such as Chrome's failed answer to its mouseReleased or a failure to
// restore the modifiers; and the pointer retry (ElementHandle._retryAction) starts over when
// upstream's hit-target check, read back after the input, answers anything but "done". Each would
// be a second click whose first effect is unknown. So a click counts as sent from just before the
// patched pointer path calls the action (beforePerform returns and action.perform is the next
// statement), and that is a one-way boundary: nothing that happens or is learned afterwards gives
// the click back to a retry. The hit-target check's answer does not either. It says what that check
// saw at the click's point, not that the page received none of the click: a page holds one such
// check at a time, any other pointer action there replaces it, and a replaced one still answers
// with what it saw first. Everything before the boundary is retried as upstream retries it: the
// actionability checks, the hit-target check when it is set up (a covered point is found there,
// before any input), pressing the modifiers.
// An attempt that ends after the boundary without a verdict is recorded as interrupted, once, with
// why if it threw. "Counts as sent" is the rule for not repeating, not a finding: such an attempt may
// have put none, part or all of its click out, so its note says the attempt failed and was not
// repeated, and does not say the click was sent. The stability hook, which runs before every
// dispatch, refuses a second one by reporting a state Playwright waits on; the call then ends with
// Playwright's own timeout error and its call log says why. It cannot return an unknown result
// instead: Playwright's assertDone is empty, so the call would end as a success.
//
// A call that ended while the probe was being installed (its deadline passed, or it was cancelled)
// dispatches no click: upstream's mouse would put the whole click out before it looked at the call
// again. beforePerform throws the error that call ended with, before anything counts as sent, and
// records nothing. A call that ended while the probe was being read back, after the click, ends
// with that error too (afterPerform throws it; Playwright does not retry it). Taken for a probe
// the page could not answer, it was swallowed: a double click, after which upstream waits for
// nothing more, then finished as a success past its deadline. Without a verdict such an attempt is
// recorded as interrupted; a verdict already read stays as it is, and a later failure of the attempt
// (upstream's wait for a navigation the click started outlasting the call, say) changes none. That
// failure is kept beside the verdict as a fact of its own (attemptFailed). Mostly the call ends with
// it as upstream's own error; upstream also hands a call back as soon as a dialog or a file chooser
// opens, and a failure of the click after that is in no error of the call, so the result says it.
//
// Tool calls are not serialized, so two can be under way at once. Each verdict is kept with the
// tool call its attempt was made for (currentCall), and a call's result carries only its own. They
// are kept apart from the short log of every call's verdicts, so that the clicks of the calls
// beside it cannot push them out before its result is written.
//
// Design source: the background input preparation, real-time geometry sampling and
// "never replay an unknown input" rules come from the chrome_browser contribution by
// Andrei Kaznacheev (kazzand) in OuroborosHub PR #119 (extension/service_worker.js:
// prepareInputFrame, stablePoint, pointerClick). The code here is a re-implementation for
// Playwright's ElementHandle, not a copy of that file. Counting a click as sent once it is being
// dispatched, so that an attempt failing after that point is reported and not retried, is from his
// OuroborosHub PR #391 to this skill.
import { redact } from './connection.mjs';

export const STABLE_GAP_MS = 60;
export const FRAME_PREP_TIMEOUT_MS = 8_000;
export const PROBED_ACTIONS = new Set(['click', 'dblclick']);
export const PROBE_EVENT_TYPES = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'dblclick', 'auxclick', 'contextmenu'];
// Delivery verdicts: only "confirmed" means the page saw a trusted event at the target.
export const DELIVERY = Object.freeze({
  confirmed: 'confirmed',
  denied: 'denied',
  probeUnavailable: 'probe_unavailable',
  probeUnreadable: 'probe_unreadable',
  // The attempt ended at or after the point where its click is dispatched, with no verdict read (Chrome's answer to part
  // of it, restoring the modifiers, the call's end, upstream's hit-target check answering anything but "done" after the
  // input): none, part or all of the click may have gone out.
  interrupted: 'interrupted',
});
const DELIVERY_LOG_SIZE = 50;
const FAILURE_DETAIL_CHARS = 200;
// Logged by Playwright as "element is not <this>" on each retry it then waits through.
export const NOT_SENT_AGAIN = 'clicked again in this call: a click attempt already reached the point where the click is dispatched; its effect is unknown, so it is not repeated';

// Same comparison as Playwright's injected _checkElementIsStable: exact equality.
export function sameRect(a, b) {
  return a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
}

// Runs in the page's utility world (serialized by Playwright); it may not use closure state.
function measureInPage([injected, node]) {
  const element = injected.retarget(node, 'no-follow-label');
  if (!element || !element.isConnected)
    return 'error:notconnected';
  const rect = element.getBoundingClientRect();
  return { x: rect.left, y: rect.top, width: rect.width, height: rect.height };
}

// Runs in the page's utility world. Records trusted pointer events and whether each one's
// composed path contained the target, until stop() is called.
function installProbeInPage([injected, node, types]) {
  const element = injected.retarget(node, 'button-link') || node;
  const seen = [];
  const listener = (event) => {
    if (!event.isTrusted)
      return;
    const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
    seen.push({ type: event.type, onTarget: path.includes(element) });
  };
  for (const type of types)
    injected.window.addEventListener(type, listener, true);
  let stopped = false;
  return {
    stop() {
      if (!stopped) {
        stopped = true;
        for (const type of types)
          injected.window.removeEventListener(type, listener, true);
      }
      return seen;
    },
  };
}

export function unconfirmedInputMessage(actionName, seen) {
  const elsewhere = seen.length ? ' (trusted events were seen elsewhere on the page)' : '';
  return `BROWSER_INPUT_UNCONFIRMED: Chrome accepted the ${actionName}, but the page recorded no trusted pointer event at the target${elsewhere}. It was not sent again. Take a fresh browser_snapshot before deciding what to do next.`;
}

export function unverifiedInputMessage(actionName, verdict, detail = '') {
  const next = 'Take a fresh browser_snapshot to see its effect before deciding what to do next.';
  // Interrupted: what is known is that the attempt failed at or after the dispatch and was not repeated, not that the
  // click was sent (the input may have failed before anything went out).
  if (verdict === DELIVERY.interrupted)
    return `BROWSER_INPUT_NOT_VERIFIED: the ${actionName} attempt was not repeated: it failed at or after the point where the ${actionName} is dispatched${detail ? ` (${detail})` : ''}, so the ${actionName} may have reached the page in full, in part or not at all. ${next}`;
  const why = verdict === DELIVERY.probeUnavailable
    ? 'the page did not accept the delivery check before it'
    : 'the delivery check could not be read back after it (the document may have changed, for example because the click navigated)';
  return `BROWSER_INPUT_NOT_VERIFIED: the ${actionName} was sent once and not repeated, but whether it reached the target is unknown: ${why}. ${next}`;
}

// For a click whose result is written with no verdict of its own recorded. Upstream hands a call back as soon as a
// dialog or a file chooser opens, with its click still under way or not yet dispatched, and a verdict recorded for that
// click later reaches no result. The note says only what this result does not know: not that the click was sent, that
// anything opened, or what the click did.
export function noVerdictInputMessage() {
  return 'BROWSER_INPUT_NOT_VERIFIED: no delivery verdict for this click was recorded when this result was written, so the result does not say whether the click was dispatched or reached its target; the click may still be under way, and no later result will report it. Do not repeat the click before looking: handle a dialog or a file chooser if one is open, then take a fresh browser_snapshot and decide from what the page shows.';
}

// For an attempt that threw after its delivery verdict was recorded, in a result that does not hold that error itself
// (see the header). The verdict stands: only a confirmed click, which has no note of its own, is said here to have
// reached its target. The failure's first line is quoted as it came; nothing says the click was sent again.
export function actionFailedInputMessage(actionName, verdict, failure = '') {
  const lead = verdict === DELIVERY.confirmed
    ? `the ${actionName} reached its target, and the action then`
    : `after its delivery check, the ${actionName} action`;
  return `BROWSER_INPUT_ACTION_FAILED: ${lead} ended in an error${failure ? ` (${failure})` : ''}. The ${actionName} was not repeated. Before clicking again, handle a dialog or a file chooser if one is open, then take a fresh browser_snapshot and decide from what the page shows.`;
}

// The first line of why an attempt failed, for the result's note. It is Chrome's or the relay's own text, so the relay's
// one-time addresses are redacted before the line is cut (a cut first could leave part of one).
function failureDetail(error) {
  try {
    return redact(String(error?.message || error).split('\n')[0]).slice(0, FAILURE_DETAIL_CHARS);
  } catch {
    return '';
  }
}

// Removes a probe from the page: its listeners are stopped and its handle is freed, in the background and as far as the
// page still allows (the document may be gone with both). Anything else the page answered holds nothing there.
function discardProbe(handle) {
  if (!handle || typeof handle !== 'object' || !handle._objectId)
    return;
  Promise.resolve()
      .then(() => handle.evaluate((p) => p.stop()))
      .catch(() => {})
      .finally(() => {
        try {
          handle.dispose();
        } catch {
          // already gone with its context
        }
      });
}

// currentCall: names the tool call a click attempt is made for (the server's, kept across Playwright's own channel), so
// that its verdict is reported to that call and to no call running at the same time. Without it every attempt is unnamed.
// cursor: optional BrowserCursor instance (cursor.mjs) for pre-dispatch visual glide/press before modifiers and beforePerform.
export function createPointerHooks({ gapMs = STABLE_GAP_MS, currentCall = () => undefined, cursor = null } = {}) {
  // The last verdicts of every call, and each named call's own, which leave with the call (a call is named by an object).
  const deliveries = [];
  const byCall = new WeakMap();
  let deliverySeq = 0;
  // Progress objects (one per Playwright call) in which a probed click already went out.
  const sent = new WeakSet();
  const record = (attempt, verdict, seen = [], detail = '') => {
    deliverySeq += 1;
    // thenFailed, failure: the attempt threw after this verdict was recorded, and that error's first line (attemptFailed).
    const entry = { seq: deliverySeq, call: attempt.call, action: attempt.action.name, verdict, seen, detail, thenFailed: false, failure: '' };
    attempt.entry = entry;
    deliveries.push(entry);
    if (deliveries.length > DELIVERY_LOG_SIZE)
      deliveries.shift();
    if (attempt.call === null || typeof attempt.call !== 'object')
      return;
    const own = byCall.get(attempt.call) ?? [];
    byCall.set(attempt.call, own);
    own.push(entry);
    // A call that clicked more often than is kept loses its oldest confirmed click that did not fail afterwards first:
    // that one adds no note to the result, and every other one can.
    if (own.length > DELIVERY_LOG_SIZE)
      own.splice(Math.max(0, own.findIndex((kept) => kept.verdict === DELIVERY.confirmed && !kept.thenFailed)), 1);
  };
  return {
    // For the tool result: verdicts recorded after a mark taken before the call, of that call's own attempts when the
    // call is named (every verdict after the mark, as far as the short log still has them, when it is not).
    deliveryMark: () => deliverySeq,
    deliveriesSince: (mark, call) => (byCall.get(call) ?? deliveries).filter((entry) => entry.seq > mark && (call === undefined || entry.call === call)),

    async stability(handle, progress, action) {
      if (action && PROBED_ACTIONS.has(action.name) && sent.has(progress))
        return { missingState: NOT_SENT_AGAIN };
      const measure = () => progress.race(handle.evaluateInUtility(measureInPage, {}));
      const first = await measure();
      if (typeof first === 'string')
        return first;
      progress.log(`  sampling the element's box twice, ${gapMs}ms apart on the server clock`);
      await progress.wait(gapMs);
      const second = await measure();
      if (typeof second === 'string')
        return second;
      if (!sameRect(first, second))
        return { missingState: 'stable' };
      return 'done';
    },

    // Runs after onBeforeInputAction and before arming the hit-target interceptor, modifier changes and beforePerform (patch hunk 2); never between beforePerform and action.perform.
    // Visual failures/timeouts are isolated inside cursor.mjs and never alter delivery verdicts or retry behavior.
    async beforeDispatchVisual(handle, progress, action, point) {
      if (!cursor)
        return undefined;
      return await cursor.beforeDispatchVisual(handle, progress, action, point);
    },

    // The last step before the input (patch hunk 4): the patched code calls action.perform next, with nothing between.
    // So the click counts as sent in this call from this hook's return, before any of it goes out, and whatever follows
    // can fail, or be answered by the page, without it being sent again (see the header). Nothing removes it from `sent`.
    async beforePerform(handle, progress, action) {
      if (!PROBED_ACTIONS.has(action.name))
        return undefined;
      let probe;
      let install;
      try {
        install = handle._evaluateHandleInUtility(installProbeInPage, PROBE_EVENT_TYPES);
        probe = await progress.race(install);
      } catch {
        probe = undefined;
      }
      // The call ended while the page was installing the probe: its deadline passed or it was cancelled (Playwright
      // aborts the progress signal for both, with the error the call ends with). No click is dispatched for it: that
      // error is thrown here, before anything counts as sent, and nothing is recorded. A probe the page installs after
      // all is removed when it arrives. An installation that fails in a call still running is the other case, below.
      if (progress.signal?.aborted) {
        Promise.resolve(install).then(discardProbe, () => {});
        throw progress.signal.reason;
      }
      // settled: this attempt's verdict is recorded (afterPerform). detail: why it threw at or after the dispatch
      // (attemptFailed). call: whose attempt this is, read here once, for the verdict it ends with. entry: that verdict
      // as recorded.
      const attempt = { handle: null, elementHandle: handle, released: false, action, progress, settled: false, detail: '', call: currentCall(), entry: null };
      if (!probe || typeof probe !== 'object' || !probe._objectId) {
        // The click still goes out once, and its delivery stays unverified (afterPerform, or releaseProbe if it fails).
        progress.log('  delivery probe unavailable; the click proceeds without it');
      } else {
        attempt.handle = probe;
      }
      sent.add(progress);
      return attempt;
    },

    // Never throws for a verdict: Playwright would retry a thrown click (see the header). Reached
    // only once the input was called and upstream's hit-target check, read back after it, answered
    // "done". On any other answer upstream returns before this hook: the attempt then ends without
    // a verdict (releaseProbe records it as interrupted) and upstream's retry finds the click
    // refused. What this hook does throw is the error of a call that has ended (its deadline
    // passed, or it was cancelled: Playwright aborts the progress signal with it), which
    // Playwright does not retry.
    async afterPerform(handle, progress, action, probe) {
      let seen;
      if (probe.handle) {
        try {
          seen = await progress.race(probe.handle.evaluate((p) => p.stop()));
        } catch {
          seen = undefined;
        }
      }
      const ended = progress.signal?.aborted === true;
      if (!Array.isArray(seen)) {
        // No verdict, and the call is over: its own error ends it. The attempt stays unsettled, so releaseProbe records
        // it as interrupted with that error (patch hunk 6); upstream waits for nothing more after a double click, and a
        // return from here would have ended that call as a success.
        if (ended)
          throw progress.signal.reason;
        probe.settled = true;
        if (!probe.handle) {
          record(probe, DELIVERY.probeUnavailable);
          return;
        }
        // The document may have changed under the click: delivery can be neither shown nor denied.
        progress.log('  delivery probe unreadable after the input (the document may have changed)');
        record(probe, DELIVERY.probeUnreadable);
        return;
      }
      probe.settled = true;
      if (seen.some((event) => event.onTarget)) {
        progress.log(`  trusted ${[...new Set(seen.filter((event) => event.onTarget).map((event) => event.type))].join(', ')} reached the target`);
        record(probe, DELIVERY.confirmed, seen);
      } else {
        progress.log('  no trusted pointer event reached the target; the input is not sent again');
        record(probe, DELIVERY.denied, seen);
      }
      // The verdict is kept as read; a call that ended meanwhile still ends with its own error.
      if (ended)
        throw progress.signal.reason;
    },

    // The attempt threw at or after the point where its click is dispatched (patch hunk 6): the click itself, restoring
    // the modifiers, the call's deadline. Keeps why, for the result's note. Called synchronously, before releaseProbe;
    // never throws. A verdict already recorded for the attempt is not changed: that the attempt then threw (upstream's
    // wait for what the click started ran into the call's end, say) is kept with it, as a second fact.
    attemptFailed(probe, error) {
      if (!probe)
        return;
      if (!probe.detail)
        probe.detail = failureDetail(error);
      if (probe.settled && probe.entry && !probe.entry.thenFailed) {
        probe.entry.thenFailed = true;
        probe.entry.failure = probe.detail;
      }
    },

    // Every attempt that reached beforePerform ends here, however it ended (the patched finally): thrown, or returned to
    // upstream's retry by the hit-target check's answer after the input. Without a verdict it is recorded here, once.
    releaseProbe(probe) {
      if (!probe || probe.released)
        return;
      probe.released = true;
      if (!probe.settled && probe.action) {
        probe.progress?.log?.(`  this attempt failed at or after the point where the ${probe.action.name} is dispatched; the ${probe.action.name} is not attempted again in this call`);
        record(probe, DELIVERY.interrupted, [], probe.detail);
      }
      discardProbe(probe.handle);
      if (cursor && probe.elementHandle)
        cursor.releasePress(probe.elementHandle);
    },
  };
}

export class InputNotReadyError extends Error {
  constructor(detail) {
    super(`BROWSER_INPUT_NOT_READY: Chrome produced no frame for this tab${detail ? ` (${detail})` : ''}; no input was sent.`);
    this.name = 'InputNotReadyError';
    this.code = 'BROWSER_INPUT_NOT_READY';
  }
}

// Before the first input into each document, capture one frame of the target tab and
// discard the pixels. A newly loaded hidden renderer in headed Chrome can otherwise accept
// input without delivering DOM events (observed by the PR #119 author; not reproduced in
// headless Chrome). This is preparation, not proof: delivery is checked separately.
export class InputFramePreparer {
  constructor({ timeoutMs = FRAME_PREP_TIMEOUT_MS } = {}) {
    this._timeoutMs = timeoutMs;
    this._documents = new WeakMap();
    this._prepared = new WeakMap();
  }

  _documentSeq(page) {
    if (!this._documents.has(page)) {
      this._documents.set(page, 0);
      page.on('framenavigated', (frame) => {
        if (frame === page.mainFrame())
          this._documents.set(page, this._documents.get(page) + 1);
      });
    }
    return this._documents.get(page);
  }

  async prepare(page) {
    const seq = this._documentSeq(page);
    if (this._prepared.get(page) === seq)
      return { prepared: false };
    const started = Date.now();
    let pixels;
    try {
      pixels = await page.screenshot({ type: 'png', caret: 'initial', scale: 'css', timeout: this._timeoutMs });
    } catch (error) {
      throw new InputNotReadyError(error?.name === 'TimeoutError' ? `no frame within ${this._timeoutMs} ms` : 'capture failed');
    }
    if (!pixels || !pixels.length)
      throw new InputNotReadyError('empty capture');
    this._prepared.set(page, seq);
    return { prepared: true, elapsed_ms: Date.now() - started };
  }
}
