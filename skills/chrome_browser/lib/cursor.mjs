// Visible agent cursor for chrome_browser pointer actions.
//
// Draws a single closed-Shadow-DOM pointer host on the top document (document.documentElement)
// at the exact viewport CSS coordinates Playwright is about to dispatch to (point.x, point.y),
// AFTER onBeforeInputAction and BEFORE arming the hit-target check, modifier changes, and
// beforePerform. Nothing is ever inserted between beforePerform and action.perform.
//
// Guarantees and explicit limits:
// - Visual status is strictly separate from input delivery verdicts (DELIVERY.*). A visual
//   timeout or evaluation error never throws into input, never retries a click, and never
//   changes isError or delivery honesty.
// - Real call cancellation (progress.signal.aborted) ends input before dispatch: the cursor
//   invalidates its in-flight paint and rethrows progress.signal.reason.
// - Late timed-out or cancelled paints are invalidated via a monotonic sequence token on
//   document.documentElement so a stalled paint never leaves a stray cursor after timeout
//   or disconnect.
// - Hidden tabs (document.visibilityState !== 'visible') return immediately with 0 ms glide.
// - The injected host is observable to the page's DOM/JS; we make no isolation or CSP
//   guarantee. If styling or positioning is blocked, the failure is reported truthfully.
// - Never calls showModal() or requests focus.
// - Coordinates come directly from Playwright's dispatch point (main-frame CSS pixels);
//   devicePixelRatio is never multiplied in.
import crypto from 'node:crypto';
import { redact } from './connection.mjs';

export const CURSOR_SPEC = Object.freeze({
  color: '#d32d43',
  pressColor: '#c32a3f',
  pressFilter: 'brightness(0.9)',
  label: 'Ouroboros',
  labelFontSizePx: 12,
  labelFontWeight: 600,
  labelRadiusPx: 999,
  arrowWidthPx: 20,
  arrowHeightPx: 24,
  hotspot: Object.freeze({ x: 0, y: 0 }),
  easing: 'cubic-bezier(0.32, 0.72, 0, 1)',
  floatShadow: '0 2px 8px rgb(0 0 0 / .45), 0 18px 44px rgb(0 0 0 / .5)',
  maxGlideMs: 150,
  idleFadeDelayMs: 5000,
  idleFadeDurationMs: 180,
  pressSafetyReleaseMs: 220,
  visualTimeoutMs: 400,
  captureFenceTimeoutMs: 250,
  cleanupTimeoutMs: 250,
});

export const VISUAL_STATUS = Object.freeze({
  shown: 'shown',
  hiddenTab: 'hidden_tab',
  timeout: 'timeout',
  error: 'error',
  cspBlocked: 'csp_blocked',
  noDocument: 'no_document',
  unavailable: 'unavailable',
  disposed: 'disposed',
  invalidated: 'invalidated',
});

const PRESS_ACTIONS = new Set(['click', 'dblclick', 'move and down', 'tap']);
const VISUAL_LOG_SIZE = 50;
const DETAIL_MAX_CHARS = 200;

function safeDetail(error) {
  try {
    return redact(String(error?.message || error).split('\n')[0]).slice(0, DETAIL_MAX_CHARS);
  } catch {
    return '';
  }
}

// Canonical Playwright page identity: client Page (ChannelOwner) exposes _guid and
// server Page (SdkObject) exposes guid; both carry the exact same "page@<32hex>" string.
function pageKeyOf(page) {
  if (!page || typeof page !== 'object')
    return null;
  if (typeof page._guid === 'string' && page._guid)
    return page._guid;
  if (typeof page.guid === 'string' && page.guid)
    return page.guid;
  return page;
}

// Evaluates a self-contained function in the top document, supporting both Playwright's
// server-side ElementHandle/Page (mainFrame().utilityContext().evaluate in utility world,
// coreBundle.js Frame.utilityContext / ExecutionContext.evaluate) and client-side Page
// (page.evaluate in main world), as well as lightweight test fakes.
function evaluatorOf(target) {
  if (!target || typeof target !== 'object')
    return null;
  const page = target._page ?? target;
  if (typeof page.mainFrame === 'function') {
    const main = page.mainFrame();
    if (main && typeof main.utilityContext === 'function')
      return async (fn, arg) => (await main.utilityContext()).evaluate(fn, arg);
    if (main && typeof main.evaluate === 'function')
      return (fn, arg) => main.evaluate(fn, arg);
  }
  if (typeof page.evaluate === 'function')
    return (fn, arg) => page.evaluate(fn, arg);
  return null;
}

// Self-contained page function (serialized by Playwright; must not reference module scope).
export async function animateCursorInPage(arg) {
  const { sessionId, opSeq, x, y, press, maxGlideMs, idleFadeDelayMs, idleFadeDurationMs, pressSafetyReleaseMs, spec } = arg;
  const root = typeof document !== 'undefined' ? document.documentElement : null;
  if (!root)
    return { status: 'no_document' };
  if (document.visibilityState !== 'visible')
    return { status: 'hidden_tab', glideMs: 0 };

  const minSeqAttr = `data-ouroboros-cursor-min-seq-${sessionId}`;
  const disposedAttr = `data-ouroboros-cursor-disposed-${sessionId}`;
  const isInvalidated = () => {
    if (root.getAttribute(disposedAttr) === '1')
      return true;
    const minSeq = Number(root.getAttribute(minSeqAttr) || '0');
    return Number.isFinite(minSeq) && opSeq < minSeq;
  };
  if (isInvalidated()) {
    const stale = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
    if (stale)
      stale.remove();
    return { status: 'invalidated' };
  }

  const stateKey = Symbol.for(`__ouroboros_cursor_state_${sessionId}`);
  let host = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
  let state = host ? host[stateKey] : null;

  if (!host || !state) {
    if (host)
      host.remove();
    host = document.createElement('div');
    host.setAttribute('data-ouroboros-cursor', sessionId);
    host.setAttribute('aria-hidden', 'true');
    host.inert = true;
    host.tabIndex = -1;
    host.style.position = 'fixed';
    host.style.left = '0';
    host.style.top = '0';
    host.style.width = '0';
    host.style.height = '0';
    host.style.overflow = 'visible';
    host.style.pointerEvents = 'none';
    host.style.userSelect = 'none';
    host.style.zIndex = '2147483647';
    host.style.margin = '0';
    host.style.padding = '0';
    host.style.border = '0';
    host.style.background = 'transparent';

    const shadow = host.attachShadow({ mode: 'closed' });
    const wrapper = document.createElement('div');
    wrapper.style.position = 'fixed';
    wrapper.style.left = '0';
    wrapper.style.top = '0';
    wrapper.style.pointerEvents = 'none';
    wrapper.style.userSelect = 'none';
    wrapper.style.willChange = 'transform, opacity';
    wrapper.style.opacity = '0';

    const svgNS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('width', String(spec.arrowWidthPx));
    svg.setAttribute('height', String(spec.arrowHeightPx));
    svg.setAttribute('viewBox', `0 0 ${spec.arrowWidthPx} ${spec.arrowHeightPx}`);
    svg.setAttribute('aria-hidden', 'true');
    svg.style.display = 'block';
    svg.style.overflow = 'visible';
    svg.style.pointerEvents = 'none';
    svg.style.filter = 'drop-shadow(0 2px 6px rgba(0, 0, 0, 0.38))';

    const arrow = document.createElementNS(svgNS, 'path');
    // Solid pointer arrow with tip hotspot at (0, 0); no outline, no halo, no stroke.
    arrow.setAttribute('d', 'M 0 0 L 0 19.5 L 5.2 14.8 L 9.2 22.8 L 12.1 21.4 L 8.2 13.6 L 15.2 13.6 Z');
    arrow.setAttribute('fill', spec.color);
    svg.appendChild(arrow);

    const pill = document.createElement('div');
    pill.textContent = spec.label;
    pill.style.position = 'absolute';
    pill.style.left = '14px';
    pill.style.top = '14px';
    pill.style.display = 'inline-flex';
    pill.style.alignItems = 'center';
    pill.style.padding = '2px 8px';
    pill.style.borderRadius = `${spec.labelRadiusPx}px`;
    pill.style.backgroundColor = spec.color;
    pill.style.color = '#ffffff';
    pill.style.fontFamily = '-apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif';
    pill.style.fontSize = `${spec.labelFontSizePx}px`;
    pill.style.fontWeight = String(spec.labelFontWeight);
    pill.style.lineHeight = '16px';
    pill.style.letterSpacing = '-0.01em';
    pill.style.whiteSpace = 'nowrap';
    pill.style.boxShadow = spec.floatShadow;
    pill.style.pointerEvents = 'none';
    pill.style.userSelect = 'none';

    wrapper.appendChild(svg);
    wrapper.appendChild(pill);
    shadow.appendChild(wrapper);
    root.appendChild(host);

    state = {
      wrapper,
      arrow,
      pill,
      lastX: null,
      lastY: null,
      opSeq: 0,
      idleTimer: null,
      releaseTimer: null,
      idleHidden: false,
    };
    host[stateKey] = state;
  }

  // Verify basic layout took effect (truthful CSP / stylesheet check).
  if (typeof getComputedStyle === 'function') {
    const cs = getComputedStyle(host);
    if (cs && cs.position && cs.position !== 'fixed')
      return { status: 'csp_blocked', detail: `computed position is ${cs.position}, expected fixed` };
  }

  if (state.idleTimer) {
    clearTimeout(state.idleTimer);
    state.idleTimer = null;
  }
  if (state.releaseTimer) {
    clearTimeout(state.releaseTimer);
    state.releaseTimer = null;
  }
  state.opSeq = opSeq;
  state.idleHidden = false;
  host.dataset.ouroborosCursorOpSeq = String(opSeq);
  host.style.removeProperty('display');

  const hadPrevious = typeof state.lastX === 'number' && typeof state.lastY === 'number';
  const startX = hadPrevious ? state.lastX : Math.max(0, x - 18);
  const startY = hadPrevious ? state.lastY : Math.max(0, y - 18);
  const dx = x - startX;
  const dy = y - startY;
  const dist = Math.hypot(dx, dy);
  const glideMs = dist < 1 ? 0 : Math.min(maxGlideMs, Math.max(60, Math.round(dist * 0.25)));

  // Reset to unpressed solid crimson before gliding.
  state.arrow.setAttribute('fill', spec.color);
  state.pill.style.backgroundColor = spec.color;
  state.wrapper.style.transition = 'none';
  state.wrapper.style.transform = `translate3d(${startX}px, ${startY}px, 0)`;
  if (!hadPrevious || state.wrapper.style.opacity === '0')
    state.wrapper.style.opacity = '0';
  void state.wrapper.offsetWidth;

  if (glideMs > 0) {
    state.wrapper.style.transition = `transform ${glideMs}ms ${spec.easing}, opacity ${Math.min(glideMs, 100)}ms ${spec.easing}`;
    state.wrapper.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    state.wrapper.style.opacity = '1';
    await new Promise((resolve) => setTimeout(resolve, glideMs));
  } else {
    state.wrapper.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    state.wrapper.style.opacity = '1';
  }

  if (isInvalidated() || state.opSeq !== opSeq) {
    if (isInvalidated())
      host.remove();
    return { status: 'invalidated' };
  }

  state.lastX = x;
  state.lastY = y;

  // Press changes colour only (no sink, lift, outline, or ripple).
  if (press) {
    state.arrow.setAttribute('fill', spec.pressColor);
    state.pill.style.backgroundColor = spec.pressColor;
    state.releaseTimer = setTimeout(() => {
      state.releaseTimer = null;
      state.arrow.setAttribute('fill', spec.color);
      state.pill.style.backgroundColor = spec.color;
    }, pressSafetyReleaseMs);
  }

  // Wait one paint frame (bounded) so the cursor is committed at (x, y) before dispatch.
  await new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (!done) {
        done = true;
        resolve();
      }
    };
    setTimeout(finish, 24);
    if (typeof requestAnimationFrame === 'function')
      requestAnimationFrame(finish);
  });

  if (isInvalidated() || state.opSeq !== opSeq) {
    if (isInvalidated())
      host.remove();
    return { status: 'invalidated' };
  }

  // Schedule idle fade out after inactivity.
  state.idleTimer = setTimeout(() => {
    if (state.opSeq !== opSeq || isInvalidated())
      return;
    state.wrapper.style.transition = `opacity ${idleFadeDurationMs}ms ${spec.easing}`;
    state.wrapper.style.opacity = '0';
    state.idleTimer = setTimeout(() => {
      if (state.opSeq !== opSeq || isInvalidated())
        return;
      state.idleHidden = true;
      host.style.setProperty('display', 'none', 'important');
    }, idleFadeDurationMs + 20);
  }, idleFadeDelayMs);

  return {
    status: 'shown',
    x,
    y,
    glideMs,
    pressed: Boolean(press),
    dpr: typeof window !== 'undefined' && typeof window.devicePixelRatio === 'number' ? window.devicePixelRatio : 1,
  };
}

// Self-contained page function: restores unpressed crimson colour after action completes.
export function releasePressInPage({ sessionId, color }) {
  const root = typeof document !== 'undefined' ? document.documentElement : null;
  if (!root)
    return false;
  const host = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
  const state = host?.[Symbol.for(`__ouroboros_cursor_state_${sessionId}`)];
  if (!state)
    return false;
  if (state.releaseTimer) {
    clearTimeout(state.releaseTimer);
    state.releaseTimer = null;
  }
  state.arrow.setAttribute('fill', color);
  state.pill.style.backgroundColor = color;
  return true;
}

// Self-contained page function: invalidates late paints for ONE sessionId and optionally removes its host.
export function invalidateInPage({ sessionId, minSeq, dispose }) {
  const root = typeof document !== 'undefined' ? document.documentElement : null;
  if (!root)
    return false;
  const minSeqAttr = `data-ouroboros-cursor-min-seq-${sessionId}`;
  const disposedAttr = `data-ouroboros-cursor-disposed-${sessionId}`;
  if (typeof minSeq === 'number') {
    const prev = Number(root.getAttribute(minSeqAttr) || '0');
    if (!Number.isFinite(prev) || minSeq > prev)
      root.setAttribute(minSeqAttr, String(minSeq));
  }
  if (dispose)
    root.setAttribute(disposedAttr, '1');
  const host = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
  if (!host)
    return true;
  const hostSeq = Number(host.dataset.ouroborosCursorOpSeq || '0');
  if (dispose || (typeof minSeq === 'number' && hostSeq < minSeq)) {
    const state = host[Symbol.for(`__ouroboros_cursor_state_${sessionId}`)];
    if (state?.idleTimer)
      clearTimeout(state.idleTimer);
    if (state?.releaseTimer)
      clearTimeout(state.releaseTimer);
    host.remove();
  }
  return true;
}

// Self-contained page function: hides the cursor synchronously before a screenshot capture.
export function fenceHideInPage({ sessionId }) {
  const root = typeof document !== 'undefined' ? document.documentElement : null;
  if (!root)
    return { existed: false, hidden: true };
  const host = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
  if (!host)
    return { existed: false, hidden: true };
  const prevDisplay = host.style.getPropertyValue('display');
  const prevPriority = host.style.getPropertyPriority('display');
  host.dataset.ouroborosCursorFencePrev = `${prevDisplay}|${prevPriority}`;
  host.style.setProperty('display', 'none', 'important');
  void host.offsetWidth;
  const hidden = typeof getComputedStyle === 'function' ? getComputedStyle(host).display === 'none' : host.style.display === 'none';
  return { existed: true, hidden };
}

// Self-contained page function: restores the cursor after a screenshot capture unless disposed/idle-hidden.
export function fenceRestoreInPage({ sessionId }) {
  const root = typeof document !== 'undefined' ? document.documentElement : null;
  if (!root)
    return false;
  if (root.getAttribute(`data-ouroboros-cursor-disposed-${sessionId}`) === '1')
    return false;
  const host = root.querySelector(`[data-ouroboros-cursor="${sessionId}"]`);
  if (!host)
    return false;
  const state = host[Symbol.for(`__ouroboros_cursor_state_${sessionId}`)];
  if (state?.idleHidden)
    return true;
  const saved = host.dataset.ouroborosCursorFencePrev ?? '';
  delete host.dataset.ouroborosCursorFencePrev;
  const [prevDisplay, prevPriority] = saved.split('|');
  if (prevDisplay)
    host.style.setProperty('display', prevDisplay, prevPriority || '');
  else
    host.style.removeProperty('display');
  return true;
}

function raceWithTimeoutAndSignal(promise, timeoutMs, signal) {
  let timer;
  let onAbort;
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, value) => {
      if (settled)
        return;
      settled = true;
      if (timer)
        clearTimeout(timer);
      if (signal && onAbort)
        signal.removeEventListener('abort', onAbort);
      fn(value);
    };
    if (signal?.aborted) {
      finish(reject, { kind: 'aborted', reason: signal.reason });
      return;
    }
    if (signal) {
      onAbort = () => finish(reject, { kind: 'aborted', reason: signal.reason });
      signal.addEventListener('abort', onAbort, { once: true });
    }
    timer = setTimeout(() => finish(reject, { kind: 'timeout' }), timeoutMs);
    timer.unref?.();
    Promise.resolve(promise).then(
      (value) => finish(resolve, value),
      (error) => finish(reject, { kind: 'error', error }),
    );
  });
}

export function createBrowserCursor({
  currentCall = () => undefined,
  maxGlideMs = CURSOR_SPEC.maxGlideMs,
  idleFadeDelayMs = CURSOR_SPEC.idleFadeDelayMs,
  idleFadeDurationMs = CURSOR_SPEC.idleFadeDurationMs,
  pressSafetyReleaseMs = CURSOR_SPEC.pressSafetyReleaseMs,
  visualTimeoutMs = CURSOR_SPEC.visualTimeoutMs,
  captureFenceTimeoutMs = CURSOR_SPEC.captureFenceTimeoutMs,
  cleanupTimeoutMs = CURSOR_SPEC.cleanupTimeoutMs,
} = {}) {
  let sessionId = crypto.randomBytes(8).toString('hex');
  let disposed = false;
  let opSeq = 0;
  let visualSeq = 0;
  const records = [];
  const byCall = new WeakMap();
  // Pages where a paint was attempted in this session: canonical guid -> { page, evaluator }
  const paintedPages = new Map();

  const record = (actionName, status, extra = {}) => {
    visualSeq += 1;
    const call = currentCall();
    const entry = { seq: visualSeq, call, action: actionName || 'pointer', status, ...extra };
    records.push(entry);
    if (records.length > VISUAL_LOG_SIZE)
      records.shift();
    if (call && typeof call === 'object') {
      const own = byCall.get(call) ?? [];
      byCall.set(call, own);
      own.push(entry);
      if (own.length > VISUAL_LOG_SIZE)
        own.shift();
    }
    return entry;
  };

  const fireInvalidate = (evaluator, sid, minSeq, disposeFlag) => {
    if (!evaluator)
      return;
    Promise.resolve()
      .then(() => evaluator(invalidateInPage, { sessionId: sid, minSeq, dispose: disposeFlag }))
      .catch(() => {});
  };

  return {
    get sessionId() {
      return sessionId;
    },

    visualMark: () => visualSeq,

    visualsSince: (mark, call) => (byCall.get(call) ?? records).filter((entry) => entry.seq > mark && (call === undefined || entry.call === call)),

    hasPainted(page) {
      const key = pageKeyOf(page);
      return key !== null && paintedPages.has(key);
    },

    async beforeDispatchVisual(handle, progress, action, point) {
      // Real call cancellation stops input before dispatch.
      if (progress?.signal?.aborted)
        throw progress.signal.reason;
      const actionName = action?.name || 'pointer';
      if (disposed)
        return record(actionName, VISUAL_STATUS.disposed);
      if (!point || !Number.isFinite(point.x) || !Number.isFinite(point.y))
        return record(actionName, VISUAL_STATUS.unavailable, { detail: 'no finite dispatch point' });
      const evaluator = evaluatorOf(handle);
      if (!evaluator)
        return record(actionName, VISUAL_STATUS.unavailable, { detail: 'no top-document evaluator' });

      const sid = sessionId;
      const seq = ++opSeq;
      const page = handle?._page ?? handle;
      const key = pageKeyOf(page);
      if (key !== null)
        paintedPages.set(key, { page, evaluator });

      const press = PRESS_ACTIONS.has(actionName);
      const boundedGlide = Math.min(Math.max(0, maxGlideMs), CURSOR_SPEC.maxGlideMs);
      const payload = {
        sessionId: sid,
        opSeq: seq,
        x: point.x,
        y: point.y,
        press,
        maxGlideMs: boundedGlide,
        idleFadeDelayMs,
        idleFadeDurationMs,
        pressSafetyReleaseMs,
        spec: CURSOR_SPEC,
      };

      try {
        const res = await raceWithTimeoutAndSignal(
          evaluator(animateCursorInPage, payload),
          visualTimeoutMs,
          progress?.signal,
        );
        if (progress?.signal?.aborted) {
          fireInvalidate(evaluator, sid, ++opSeq, false);
          throw progress.signal.reason;
        }
        if (disposed || sid !== sessionId) {
          fireInvalidate(evaluator, sid, ++opSeq, true);
          return record(actionName, VISUAL_STATUS.invalidated);
        }
        const status = res && typeof res.status === 'string' ? res.status : VISUAL_STATUS.error;
        return record(actionName, status, {
          x: point.x,
          y: point.y,
          glideMs: res?.glideMs ?? 0,
          pressed: Boolean(res?.pressed),
          ...(res?.detail ? { detail: safeDetail(res.detail) } : {}),
        });
      } catch (caught) {
        if (caught?.kind === 'aborted') {
          fireInvalidate(evaluator, sid, ++opSeq, false);
          throw caught.reason;
        }
        if (progress?.signal?.aborted) {
          fireInvalidate(evaluator, sid, ++opSeq, false);
          throw progress.signal.reason;
        }
        if (caught?.kind === 'timeout') {
          // Visual timeout alone NEVER throws, NEVER retries, and invalidates any late paint.
          fireInvalidate(evaluator, sid, ++opSeq, false);
          progress?.log?.(`  visible cursor timed out after ${visualTimeoutMs}ms; continuing input without retry`);
          return record(actionName, VISUAL_STATUS.timeout, { x: point.x, y: point.y, detail: `visual timeout (${visualTimeoutMs}ms)` });
        }
        const detail = safeDetail(caught?.error ?? caught);
        progress?.log?.(`  visible cursor failed (${detail}); continuing input`);
        return record(actionName, VISUAL_STATUS.error, { x: point.x, y: point.y, detail });
      }
    },

    releasePress(handle) {
      if (disposed)
        return;
      const evaluator = evaluatorOf(handle);
      if (!evaluator)
        return;
      const sid = sessionId;
      Promise.resolve()
        .then(() => evaluator(releasePressInPage, { sessionId: sid, color: CURSOR_SPEC.color }))
        .catch(() => {});
    },

    async clearForCapture(page) {
      if (!page || !this.hasPainted(page))
        return { existed: false, hidden: true, problem: '', restore: async () => {} };
      const evaluator = paintedPages.get(pageKeyOf(page))?.evaluator ?? evaluatorOf(page);
      if (!evaluator)
        return { existed: true, hidden: false, problem: 'no top-document evaluator for capture fence', restore: async () => {} };
      const sid = sessionId;
      let hidden = false;
      let existed = true;
      let problem = '';
      try {
        const res = await raceWithTimeoutAndSignal(
          evaluator(fenceHideInPage, { sessionId: sid }),
          captureFenceTimeoutMs,
          null,
        );
        existed = Boolean(res?.existed);
        hidden = Boolean(res?.hidden);
        if (existed && !hidden)
          problem = 'the agent cursor could not be confirmed hidden before screenshot capture';
      } catch (caught) {
        hidden = false;
        problem = caught?.kind === 'timeout'
          ? `hiding the agent cursor timed out after ${captureFenceTimeoutMs}ms`
          : `hiding the agent cursor failed (${safeDetail(caught?.error ?? caught)})`;
      }
      const restore = async () => {
        if (disposed || sid !== sessionId)
          return;
        try {
          await raceWithTimeoutAndSignal(
            evaluator(fenceRestoreInPage, { sessionId: sid }),
            captureFenceTimeoutMs,
            null,
          );
        } catch {
          // Best-effort restore; never breaks a screenshot result.
        }
      };
      return { existed, hidden, problem, restore };
    },

    async resetSession(pages = [], { permanent = false } = {}) {
      const prevSid = sessionId;
      const minSeq = ++opSeq;
      if (permanent)
        disposed = true;
      else
        sessionId = crypto.randomBytes(8).toString('hex');

      const targets = new Map();
      for (const [key, entry] of paintedPages.entries())
        targets.set(key, entry.evaluator);
      for (const page of pages || []) {
        const key = pageKeyOf(page);
        const ev = evaluatorOf(page);
        if (key !== null && ev && !targets.has(key))
          targets.set(key, ev);
      }
      paintedPages.clear();

      await Promise.all([...targets.values()].map((ev) =>
        raceWithTimeoutAndSignal(
          ev(invalidateInPage, { sessionId: prevSid, minSeq, dispose: true }),
          cleanupTimeoutMs,
          null,
        ).catch(() => {}),
      ));
    },
  };
}
