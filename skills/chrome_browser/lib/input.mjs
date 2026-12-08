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
// call across all its retries, and it retries after a click in two ways: ElementHandle._setChecked
// clicks once more when the state read right after the click finds the element detached, and the
// locator retry (above) starts the whole action again after any retriable error, also one thrown
// once the click was going out, such as Chrome's failed answer to its mouseReleased or a failure to
// restore the modifiers. Either is a second click whose first effect is unknown. So a click counts
// as sent from just before the patched pointer path calls the action (beforePerform returns and
// action.perform is the next statement), whatever happens after. Only upstream's hit-target
// interceptor answering that it stopped the input in the page gives that back (interceptedInPage),
// and upstream then retries as before; an interceptor whose answer failed or could not be read
// arrives as "done" and gives nothing back. Everything before that point (the actionability
// checks, pressing the modifiers) is retried as upstream does. An attempt that ends after it
// without a verdict is recorded as interrupted, with the first line of its error. "Counts as sent"
// is the rule for not repeating, not a finding: such an attempt may have put none, part or all of
// its click out, so its note says the attempt failed and was not repeated, and does not say the
// click was sent. The stability hook, which runs before every dispatch, refuses a second one by
// reporting a state Playwright waits on; the call then ends with Playwright's own timeout error and
// its call log says why. It cannot return an unknown result instead: Playwright's assertDone is
// empty, so the call would end as a success.
//
// A call that ended while the probe was being installed (its deadline passed, or it was cancelled)
// dispatches no click: upstream's mouse would put the whole click out before it looked at the call
// again. beforePerform throws the error that call ended with, before anything counts as sent, and
// records nothing.
//
// Tool calls are not serialized, so two can be under way at once. Each verdict is kept with the
// tool call its attempt was made for (currentCall), and a call's result carries only its own.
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
  // The attempt failed at or after the point where its click is dispatched (Chrome's answer to part of it, restoring the
  // modifiers, the call's end): none, part or all of the click may have gone out.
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
export function createPointerHooks({ gapMs = STABLE_GAP_MS, currentCall = () => undefined } = {}) {
  const deliveries = [];
  let deliverySeq = 0;
  // Progress objects (one per Playwright call) in which a probed click already went out.
  const sent = new WeakSet();
  const record = (attempt, verdict, seen = [], detail = '') => {
    deliverySeq += 1;
    deliveries.push({ seq: deliverySeq, call: attempt.call, action: attempt.action.name, verdict, seen, detail });
    if (deliveries.length > DELIVERY_LOG_SIZE)
      deliveries.shift();
  };
  return {
    // For the tool result: verdicts recorded after a mark taken before the call, of that call's own attempts when the
    // call is named (every verdict after the mark when it is not).
    deliveryMark: () => deliverySeq,
    deliveriesSince: (mark, call) => deliveries.filter((entry) => entry.seq > mark && (call === undefined || entry.call === call)),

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

    // The last step before the input (patch hunk 3): the patched code calls action.perform next, with nothing between.
    // So the click counts as sent in this call from this hook's return, before any of it goes out, and whatever follows
    // can fail without it being sent again (see the header).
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
      // settled: this attempt's outcome is recorded (afterPerform), or upstream's interceptor stopped its input in the
      // page (interceptedInPage). detail: why it failed after the input began going out (attemptFailed). call: whose
      // attempt this is, read here once, for the verdict it ends with.
      const attempt = { handle: null, released: false, action, progress, settled: false, detail: '', call: currentCall() };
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
    // only once the click went out and upstream's hit-target check passed; a click that check
    // caught was blocked in the page and Playwright may still retry it.
    async afterPerform(handle, progress, action, probe) {
      probe.settled = true;
      if (!probe.handle) {
        record(probe, DELIVERY.probeUnavailable);
        return;
      }
      let seen;
      try {
        seen = await progress.race(probe.handle.evaluate((p) => p.stop()));
      } catch {
        seen = undefined;
      }
      if (!Array.isArray(seen)) {
        // The document may have changed under the click: delivery can be neither shown nor denied.
        progress.log('  delivery probe unreadable after the input (the document may have changed)');
        record(probe, DELIVERY.probeUnreadable);
        return;
      }
      if (seen.some((event) => event.onTarget)) {
        progress.log(`  trusted ${[...new Set(seen.filter((event) => event.onTarget).map((event) => event.type))].join(', ')} reached the target`);
        record(probe, DELIVERY.confirmed, seen);
        return;
      }
      progress.log('  no trusted pointer event reached the target; the input is not sent again');
      record(probe, DELIVERY.denied, seen);
    },

    // Upstream's hit-target check ended with something other than "done" (patch hunk 4), and upstream is about to retry.
    // In the pinned bundle that answer is { hitTargetDescription }: its interceptor found another element at the event's
    // point and stopped that event, and every later one of this input, in a capture listener on the window, ahead of the
    // page's handlers on the target. (A capture listener the page put on the window before Playwright's own may still
    // have seen it; upstream has always retried that click.) Only that answer gives the click back to the retry. A stop()
    // that failed or could not be read arrives as "done" and never here, and any other answer is no evidence that the
    // page was spared: the click then stays sent and the attempt ends as interrupted. Called synchronously; never throws.
    interceptedInPage(probe, hitTargetResult) {
      if (!probe || probe.settled)
        return;
      if (hitTargetResult !== null && typeof hitTargetResult === 'object' && typeof hitTargetResult.hitTargetDescription === 'string') {
        probe.settled = true;
        sent.delete(probe.progress);
      }
    },

    // The attempt threw at or after the point where its click is dispatched (patch hunk 5): the click itself, restoring
    // the modifiers, the call's deadline. Keeps why, for the result's note. Called synchronously, before releaseProbe;
    // never throws.
    attemptFailed(probe, error) {
      if (probe && !probe.detail)
        probe.detail = failureDetail(error);
    },

    // Every attempt that reached beforePerform ends here, however it ended (the patched finally).
    releaseProbe(probe) {
      if (!probe || probe.released)
        return;
      probe.released = true;
      if (!probe.settled && probe.action) {
        probe.progress?.log?.(`  this attempt failed at or after the point where the ${probe.action.name} is dispatched; the ${probe.action.name} is not attempted again in this call`);
        record(probe, DELIVERY.interrupted, [], probe.detail);
      }
      discardProbe(probe.handle);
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
