// The agent's click highlight: a short-lived crimson ring around the element the agent just clicked.
//
// The patched pointer path (see the patch, hunk 3) notifies onDispatch synchronously right after
// action.perform starts dispatching the input to Chrome, without awaiting the highlight or delaying
// or altering the click. Only committed pointer actions in HIGHLIGHTED_ACTIONS (click, dblclick, and
// the drop phase "move and up" of a drag) are highlighted; hover, select and fill are not.
//
// The ring is drawn inside the clicked element's ownerDocument through Playwright's already-warmed
// utility world (ElementHandle.evaluateInUtility), using a single ephemeral top-layer host
// (<x-ob-highlight popover="manual" role="none" aria-hidden="true" inert>) appended to
// document.documentElement with a closed Shadow DOM, pure CSSOM style.setProperty(..., 'important')
// declarations (no <style> tags or style="..." attributes, compatible with strict CSP style-src 'none'),
// and Web Animations API. Drawing in ownerDocument handles DPR 1/2, browser zoom, CSS zoom (via
// currentCSSZoom), scroll, transform, same-process iframes and cross-origin OOPIFs uniformly.
//
// Architecture note: the per-tab state map keyed by Playwright page guid, monotonic sequencing against
// stale timers/races, per-tab command serialization, bounded timeouts, capture fence (clearForCapture)
// and captureNote contract are adapted from Andrei Kaznacheev's (kazzand) AgentPointer in OuroborosHub
// PR #391 (commit dede9a0b: skills/chrome_browser/lib/pointer.mjs).
import crypto from 'node:crypto';

export const HIGHLIGHT_HOLD_MS = 1_450;
export const HIGHLIGHT_FADE_MS = 300;
export const HIGHLIGHT_TTL_MS = HIGHLIGHT_HOLD_MS + HIGHLIGHT_FADE_MS;
export const HIGHLIGHT_HIDE_TIMEOUT_MS = 1_000;
export const HIGHLIGHT_COMMAND_TIMEOUT_MS = 1_500;
export const HIGHLIGHTED_ACTIONS = new Set(['click', 'dblclick', 'move and up']);

function guidOf(pageOrGuid) {
  if (typeof pageOrGuid === 'string')
    return pageOrGuid;
  return pageOrGuid?.guid ?? pageOrGuid?._guid ?? '';
}

function bounded(promise, ms) {
  let timer;
  return Promise.race([
    promise,
    new Promise((resolve) => {
      timer = setTimeout(() => resolve('timeout'), ms);
      timer.unref?.();
    }),
  ]).finally(() => clearTimeout(timer));
}

function isContextGoneError(error) {
  const message = String(error?.message || error || '');
  return /Execution context was destroyed|Cannot find context|Target closed|Target page, context or browser has been closed|Frame was detached|Session closed/i.test(message);
}

// Runs in the target frame's Playwright utility world (serialized via toString()). Must be
// completely self-contained with zero closure references.
export function showHighlightInPage([injected, node, opts]) {
  const runId = opts && opts.runId ? String(opts.runId) : '';
  const seq = opts && Number.isFinite(opts.seq) ? opts.seq : 0;
  const holdMs = opts && Number.isFinite(opts.holdMs) ? Math.max(0, opts.holdMs) : 1450;
  const fadeMs = opts && Number.isFinite(opts.fadeMs) ? Math.max(0, opts.fadeMs) : 300;
  const totalMs = holdMs + fadeMs;

  const doc = (node && node.ownerDocument) || (injected && injected.document) || null;
  const win = (doc && doc.defaultView) || (injected && injected.window) || null;
  if (!doc || !win)
    return { drawn: false, reason: 'no-document' };

  const root = doc.documentElement;
  if (!root || (typeof win.HTMLElement === 'function' && !(root instanceof win.HTMLElement)))
    return { drawn: false, reason: 'non-html' };

  const g = globalThis;
  let state = g.__obClickRing;
  if (!state || state.runId !== runId) {
    try {
      if (state && typeof state.cleanup === 'function')
        state.cleanup();
    } catch {}
    state = g.__obClickRing = { runId, seq: 0, cleanup: null };
  }
  if (seq <= state.seq)
    return { drawn: false, reason: 'stale' };

  const clearPrevious = () => {
    try {
      if (typeof state.cleanup === 'function')
        state.cleanup();
    } catch {}
    state.cleanup = null;
  };

  if (doc.visibilityState !== 'visible') {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'hidden' };
  }

  let target = node;
  if (injected && typeof injected.retarget === 'function') {
    try {
      const retargeted = injected.retarget(node, 'button-link');
      if (retargeted)
        target = retargeted;
    } catch {}
  }
  if (target && target.nodeType !== 1)
    target = target.parentElement || null;
  if (!target || !target.isConnected) {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'detached' };
  }

  const tag = String(target.tagName || '').toUpperCase();
  if (target === root || target === doc.body || tag === 'HTML' || tag === 'BODY') {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'root-element' };
  }

  if (typeof target.getBoundingClientRect !== 'function') {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'no-rect' };
  }
  const rect = target.getBoundingClientRect();
  if (!rect || !Number.isFinite(rect.left) || !Number.isFinite(rect.top) || !Number.isFinite(rect.width) || !Number.isFinite(rect.height) || rect.width < 2 || rect.height < 2) {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'too-small' };
  }

  const vw = win.innerWidth || root.clientWidth || 0;
  const vh = win.innerHeight || root.clientHeight || 0;
  if (vw <= 0 || vh <= 0 || rect.right <= 0 || rect.bottom <= 0 || rect.left >= vw || rect.top >= vh) {
    state.seq = seq;
    clearPrevious();
    return { drawn: false, reason: 'offscreen' };
  }

  state.seq = seq;
  clearPrevious();

  const host = doc.createElement('x-ob-highlight');
  if (typeof host.showPopover !== 'function' || typeof host.attachShadow !== 'function')
    return { drawn: false, reason: 'no-popover' };

  host.setAttribute('popover', 'manual');
  host.setAttribute('role', 'none');
  host.setAttribute('aria-hidden', 'true');
  host.setAttribute('inert', '');

  const setImp = (el, pairs) => {
    for (let i = 0; i < pairs.length; i += 1)
      el.style.setProperty(pairs[i][0], pairs[i][1], 'important');
  };

  setImp(host, [
    ['all', 'initial'],
    ['display', 'block'],
    ['position', 'fixed'],
    ['top', '0px'],
    ['left', '0px'],
    ['width', '0px'],
    ['height', '0px'],
    ['margin', '0px'],
    ['padding', '0px'],
    ['border', '0px'],
    ['background', 'transparent'],
    ['overflow', 'visible'],
    ['pointer-events', 'none'],
    ['contain', 'none'],
    ['transform', 'none'],
    ['filter', 'none'],
    ['opacity', '1'],
    ['visibility', 'visible'],
    ['box-sizing', 'border-box'],
  ]);

  let shadow;
  try {
    shadow = host.attachShadow({ mode: 'closed' });
  } catch {
    return { drawn: false, reason: 'no-shadow' };
  }

  const ring = doc.createElement('div');
  ring.setAttribute('role', 'none');
  ring.setAttribute('aria-hidden', 'true');
  ring.setAttribute('inert', '');
  shadow.appendChild(ring);
  root.appendChild(host);

  try {
    host.showPopover();
  } catch {
    try { host.remove(); } catch {}
    return { drawn: false, reason: 'popover-failed' };
  }

  const rawZoom = typeof ring.currentCSSZoom === 'number'
    ? ring.currentCSSZoom
    : (typeof host.currentCSSZoom === 'number' ? host.currentCSSZoom : 1);
  if (!Number.isFinite(rawZoom) || rawZoom <= 0) {
    try { host.hidePopover?.(); } catch {}
    try { host.remove(); } catch {}
    return { drawn: false, reason: 'invalid-zoom' };
  }
  const hostZoom = rawZoom;

  const GAP = 2;
  const BORDER = 3;
  const OUTSET = GAP + BORDER;
  const px = (n) => `${(n / hostZoom).toFixed(4).replace(/\.?0+$/, '')}px`;

  const shadowCss = [
    `inset 0 0 0 ${px(1.5)} rgba(255, 255, 255, 0.92)`,
    `0 0 0 ${px(1.5)} rgba(255, 255, 255, 0.92)`,
    `0 0 0 ${px(2.5)} rgba(15, 17, 23, 0.45)`,
    `0 ${px(2)} ${px(10)} rgba(211, 45, 67, 0.28)`,
  ].join(', ');

  setImp(ring, [
    ['all', 'initial'],
    ['display', 'block'],
    ['position', 'fixed'],
    ['box-sizing', 'border-box'],
    ['pointer-events', 'none'],
    ['background', 'transparent'],
    ['border-style', 'solid'],
    ['border-color', '#D32D43'],
    ['border-width', px(BORDER)],
    ['box-shadow', shadowCss],
    ['transform-origin', 'center center'],
    ['opacity', '1'],
    ['visibility', 'visible'],
    ['margin', '0px'],
    ['padding', '0px'],
  ]);

  const computeBox = (r, vwNow, vhNow) => {
    let left = r.left - OUTSET;
    let top = r.top - OUTSET;
    let right = r.right + OUTSET;
    let bottom = r.bottom + OUTSET;
    if (vwNow >= 6) {
      left = Math.max(1, Math.min(left, vwNow - 5));
      right = Math.min(vwNow - 1, Math.max(right, left + 4));
    }
    if (vhNow >= 6) {
      top = Math.max(1, Math.min(top, vhNow - 5));
      bottom = Math.min(vhNow - 1, Math.max(bottom, top + 4));
    }
    return {
      left,
      top,
      width: Math.max(4, right - left),
      height: Math.max(4, bottom - top),
    };
  };

  let lastBox = null;
  const applyBox = (r) => {
    const vwNow = win.innerWidth || root.clientWidth || 0;
    const vhNow = win.innerHeight || root.clientHeight || 0;
    const box = computeBox(r, vwNow, vhNow);
    if (lastBox && lastBox.left === box.left && lastBox.top === box.top && lastBox.width === box.width && lastBox.height === box.height)
      return box;
    lastBox = box;
    ring.style.setProperty('left', px(box.left), 'important');
    ring.style.setProperty('top', px(box.top), 'important');
    ring.style.setProperty('width', px(box.width), 'important');
    ring.style.setProperty('height', px(box.height), 'important');
    return box;
  };

  const applyRadii = (el, r) => {
    const cs = typeof win.getComputedStyle === 'function' ? win.getComputedStyle(el) : null;
    const tz = (typeof el.currentCSSZoom === 'number' && Number.isFinite(el.currentCSSZoom) && el.currentCSSZoom > 0) ? el.currentCSSZoom : 1;
    const maxR = Math.min(r.width, r.height) / 2;
    const corner = (prop) => {
      const raw = cs ? parseFloat(cs[prop]) : 0;
      const visual = Number.isFinite(raw) && raw > 0 ? Math.min(raw * tz, maxR) : 0;
      return px(visual > 0 ? visual + OUTSET : BORDER);
    };
    ring.style.setProperty('border-top-left-radius', corner('borderTopLeftRadius'), 'important');
    ring.style.setProperty('border-top-right-radius', corner('borderTopRightRadius'), 'important');
    ring.style.setProperty('border-bottom-right-radius', corner('borderBottomRightRadius'), 'important');
    ring.style.setProperty('border-bottom-left-radius', corner('borderBottomLeftRadius'), 'important');
  };

  const initialBox = applyBox(rect);
  applyRadii(target, rect);

  let anim = null;
  let reducedMotion = false;
  try {
    reducedMotion = typeof win.matchMedia === 'function' && !!win.matchMedia('(prefers-reduced-motion: reduce)')?.matches;
  } catch {}
  if (!reducedMotion && typeof ring.animate === 'function' && totalMs > 0) {
    const holdOffset = Math.min(1, Math.max(0, holdMs / totalMs));
    const pulseOffset = Math.min(holdOffset, 120 / totalMs);
    try {
      anim = ring.animate([
        { opacity: 1, transform: 'scale(1.03)', offset: 0, easing: 'ease-out' },
        { opacity: 1, transform: 'scale(1)', offset: pulseOffset },
        { opacity: 1, transform: 'scale(1)', offset: holdOffset, easing: 'ease-in' },
        { opacity: 0, transform: 'scale(1)', offset: 1 },
      ], { duration: totalMs, fill: 'forwards' });
    } catch {
      anim = null;
    }
  }

  const builtins = injected && injected.utils && injected.utils.builtins;
  const bSetTimeout = (builtins && builtins.setTimeout) || ((fn, ms) => win.setTimeout(fn, ms));
  const bClearTimeout = (builtins && builtins.clearTimeout) || ((id) => win.clearTimeout(id));
  const bRaf = (builtins && builtins.requestAnimationFrame) || (typeof win.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : null);
  const bCancelRaf = (builtins && builtins.cancelAnimationFrame) || (typeof win.cancelAnimationFrame === 'function' ? (id) => win.cancelAnimationFrame(id) : null);

  let cleaned = false;
  let rafId = 0;
  let timerId = 0;

  const onVis = () => {
    if (doc.visibilityState !== 'visible')
      cleanup();
  };

  const sync = () => {
    if (cleaned)
      return;
    if (doc.visibilityState !== 'visible') {
      cleanup();
      return;
    }
    if (!target.isConnected)
      return;
    const cur = target.getBoundingClientRect();
    if (!cur || !Number.isFinite(cur.left) || !Number.isFinite(cur.top) || !Number.isFinite(cur.width) || !Number.isFinite(cur.height) || cur.width < 2 || cur.height < 2)
      return;
    applyBox(cur);
  };

  const cleanup = () => {
    if (cleaned)
      return;
    cleaned = true;
    if (state.cleanup === cleanup)
      state.cleanup = null;
    if (timerId) {
      try { bClearTimeout(timerId); } catch {}
      timerId = 0;
    }
    if (rafId && bCancelRaf) {
      try { bCancelRaf(rafId); } catch {}
      rafId = 0;
    }
    try { doc.removeEventListener('visibilitychange', onVis); } catch {}
    try { win.removeEventListener('scroll', sync, true); } catch {}
    try { win.removeEventListener('resize', sync); } catch {}
    try { anim?.cancel(); } catch {}
    try { host.hidePopover?.(); } catch {}
    try { host.remove(); } catch {}
  };

  state.cleanup = cleanup;
  if (typeof doc.addEventListener === 'function')
    doc.addEventListener('visibilitychange', onVis);
  if (typeof win.addEventListener === 'function') {
    win.addEventListener('scroll', sync, { capture: true, passive: true });
    win.addEventListener('resize', sync, { passive: true });
  }

  const tick = () => {
    if (cleaned)
      return;
    sync();
    if (!cleaned && bRaf)
      rafId = bRaf(tick);
  };
  if (bRaf)
    rafId = bRaf(tick);
  if (typeof bSetTimeout === 'function')
    timerId = bSetTimeout(cleanup, totalMs);

  return { drawn: true, box: initialBox, zoom: hostZoom, reducedMotion };
}

// Runs in the target frame's Playwright utility world (serialized via toString()). Must be
// completely self-contained with zero closure references.
export function hideHighlightInPage(opts) {
  const runId = opts && opts.runId ? String(opts.runId) : '';
  const seq = opts && Number.isFinite(opts.seq) ? opts.seq : 0;
  const g = globalThis;
  const state = g.__obClickRing;
  if (state && state.runId === runId) {
    if (seq < state.seq)
      return { hidden: false, reason: 'stale' };
    state.seq = seq;
    try {
      if (typeof state.cleanup === 'function')
        state.cleanup();
    } catch {}
    state.cleanup = null;
  } else {
    if (state) {
      try {
        if (typeof state.cleanup === 'function')
          state.cleanup();
      } catch {}
    }
    g.__obClickRing = { runId, seq, cleanup: null };
  }
  try {
    const doc = globalThis.document;
    if (doc && doc.documentElement)
      void doc.documentElement.offsetHeight;
  } catch {}
  return { hidden: true };
}

export class AgentHighlight {
  constructor({
    holdMs = HIGHLIGHT_HOLD_MS,
    fadeMs = HIGHLIGHT_FADE_MS,
    hideTimeoutMs = HIGHLIGHT_HIDE_TIMEOUT_MS,
    commandTimeoutMs = HIGHLIGHT_COMMAND_TIMEOUT_MS,
  } = {}) {
    this._holdMs = holdMs;
    this._fadeMs = fadeMs;
    this._ttlMs = holdMs + fadeMs;
    this._hideTimeoutMs = hideTimeoutMs;
    this._commandTimeoutMs = commandTimeoutMs;
    this._runId = crypto.randomBytes(8).toString('hex');
    // Process-local monotonic sequence across tabs and reconnects, paired with _runId inside each page.
    this._seq = 0;
    // By Playwright's page guid (shared between server Page.guid and client Page._guid).
    this._tabs = new Map();
    // False from disconnect/shutdown until open() on the next page tool call.
    this._open = true;
  }

  _entryFor(guid) {
    let entry = this._tabs.get(guid);
    if (!entry) {
      entry = {
        guid,
        frame: null,
        chain: Promise.resolve(),
        inflightShow: null,
        seq: 0,
        drawn: false,
        drawnSeq: 0,
        box: null,
        point: null,
        action: '',
        fence: 0,
        timer: null,
        problem: '',
        listening: false,
      };
      this._tabs.set(guid, entry);
    }
    return entry;
  }

  _entry(page) {
    const guid = guidOf(page);
    const entry = this._entryFor(guid);
    if (!entry.listening && typeof page?.on === 'function') {
      entry.listening = true;
      page.on('internalframenavigatedtonewdocument', (frame) => {
        const isMain = frame === page.mainFrame?.();
        if (!isMain && frame !== entry.frame)
          return;
        clearTimeout(entry.timer);
        entry.timer = null;
        entry.seq = ++this._seq;
        // If the navigated frame was the one showing the highlight, its document is already gone.
        if (frame === entry.frame) {
          entry.drawn = false;
          entry.box = null;
          entry.frame = null;
        } else if (entry.drawn && entry.frame) {
          const oldFrame = entry.frame;
          const hideSeq = entry.seq;
          entry.frame = null;
          this._enqueue(entry, () => this._hideFrame(entry, oldFrame, hideSeq, this._hideTimeoutMs));
        }
      });
      page.on('close', () => this._forget(entry));
    }
    return entry;
  }

  _enqueue(entry, step) {
    entry.chain = entry.chain.then(step).catch((error) => {
      entry.problem = String(error?.message || error).slice(0, 200);
    });
    return entry.chain;
  }

  async _hideFrame(entry, frame, seq, timeoutMs) {
    if (!frame)
      return true;
    const ctx = typeof frame.existingContext === 'function' ? frame.existingContext('utility') : null;
    if (!ctx || typeof ctx.evaluate !== 'function')
      return true;
    try {
      const answer = await bounded(ctx.evaluate(hideHighlightInPage, { runId: this._runId, seq }), timeoutMs);
      if (answer === 'timeout') {
        entry.problem = `hideHighlightInPage: no answer from Chrome within ${timeoutMs} ms`;
        return false;
      }
      return true;
    } catch (error) {
      if (isContextGoneError(error))
        return true;
      entry.problem = String(error?.message || error).slice(0, 200);
      return false;
    }
  }

  async _hideCurrent(entry, seq, timeoutMs) {
    if (!entry.drawn && !entry.frame)
      return true;
    const frame = entry.frame;
    const ok = await this._hideFrame(entry, frame, seq, timeoutMs);
    if (ok && entry.seq === seq) {
      entry.drawn = false;
      entry.box = null;
      if (entry.frame === frame)
        entry.frame = null;
    }
    return ok;
  }

  _forget(entry) {
    clearTimeout(entry.timer);
    entry.timer = null;
    entry.seq = ++this._seq;
    entry.drawn = false;
    entry.box = null;
    entry.frame = null;
    this._tabs.delete(entry.guid);
  }

  // Called synchronously from the patched pointer path right after action.perform starts.
  // Never throws, never returns a promise, never awaits performed.
  onDispatch(handle, progress, action, point, performed) {
    try {
      if (!this._open)
        return;
      const actionName = action?.name || '';
      if (!HIGHLIGHTED_ACTIONS.has(actionName))
        return;
      const page = handle?._page;
      const frame = handle?._frame;
      const guid = guidOf(page);
      if (!guid || !frame || typeof handle?.evaluateInUtility !== 'function')
        return;
      const entry = this._entry(page);
      if (entry.fence > 0)
        return;

      const seq = ++this._seq;
      const prevFrame = entry.drawn && entry.frame && entry.frame !== frame ? entry.frame : null;
      entry.seq = seq;
      entry.frame = frame;
      entry.action = actionName;
      entry.point = point && Number.isFinite(point.x) && Number.isFinite(point.y) ? { x: point.x, y: point.y } : null;
      entry.problem = '';
      entry.drawn = true;
      entry.drawnSeq = seq;
      entry.box = null;

      clearTimeout(entry.timer);
      entry.timer = setTimeout(() => {
        if (entry.drawnSeq === seq) {
          entry.drawn = false;
          entry.box = null;
          if (entry.frame === frame)
            entry.frame = null;
        }
      }, this._ttlMs + 250);
      entry.timer.unref?.();

      if (prevFrame)
        this._enqueue(entry, () => this._hideFrame(entry, prevFrame, seq, this._hideTimeoutMs));

      const showPromise = Promise.resolve()
        .then(() => bounded(
          handle.evaluateInUtility(showHighlightInPage, {
            runId: this._runId,
            seq,
            holdMs: this._holdMs,
            fadeMs: this._fadeMs,
          }),
          this._commandTimeoutMs,
        ))
        .then((result) => {
          if (result === 'timeout') {
            entry.problem = `showHighlightInPage: no answer from Chrome within ${this._commandTimeoutMs} ms`;
            return;
          }
          if (!result || typeof result !== 'object' || !result.drawn) {
            if (entry.drawnSeq === seq) {
              clearTimeout(entry.timer);
              entry.timer = null;
              entry.drawn = false;
              entry.box = null;
              if (entry.frame === frame)
                entry.frame = null;
            }
            return;
          }
          if (entry.seq === seq && entry.drawnSeq === seq && result.box)
            entry.box = result.box;
        })
        .catch((error) => {
          if (isContextGoneError(error)) {
            if (entry.drawnSeq === seq) {
              clearTimeout(entry.timer);
              entry.timer = null;
              entry.drawn = false;
              entry.box = null;
              if (entry.frame === frame)
                entry.frame = null;
            }
            return;
          }
          entry.problem = String(error?.message || error).slice(0, 200);
        })
        .finally(() => {
          if (entry.inflightShow === showPromise)
            entry.inflightShow = null;
        });

      entry.inflightShow = showPromise;
      // Avoid touching performed directly; ignore any rejection on our own side.
      void performed;
    } catch {
      // A highlight failure must never delay, repeat or alter the input.
    }
  }

  // Before an agent screenshot of this tab. Waits for any in-flight show and hides the ring
  // within hideTimeoutMs, holding a fence until release() (without redrawing on release).
  async clearForCapture(pageOrGuid) {
    const guid = guidOf(pageOrGuid);
    if (!guid)
      return { clean: true, box: null, release: () => {} };
    const entry = this._entryFor(guid);
    entry.fence += 1;
    let released = false;
    const release = () => {
      if (released)
        return;
      released = true;
      entry.fence -= 1;
      if (entry.fence || this._tabs.get(guid) !== entry)
        return;
      if (!entry.drawn && !entry.listening && !entry.inflightShow && !entry.frame)
        this._tabs.delete(guid);
    };

    if (!entry.drawn && !entry.inflightShow && !entry.frame)
      return { clean: true, box: null, release };

    clearTimeout(entry.timer);
    entry.timer = null;
    const hideSeq = ++this._seq;
    entry.seq = hideSeq;

    const deadline = Date.now() + this._hideTimeoutMs;
    const remaining = () => Math.max(1, deadline - Date.now());
    const inflight = entry.inflightShow;
    if (inflight)
      await bounded(inflight, remaining());
    await bounded(this._enqueue(entry, () => this._hideCurrent(entry, hideSeq, remaining())), remaining());

    return {
      clean: !entry.drawn,
      box: entry.drawn && entry.box ? { ...entry.box } : null,
      release,
    };
  }

  // On disconnect and shutdown, while the relay still carries commands.
  async clearAll() {
    this._open = false;
    const entries = [...this._tabs.values()];
    const hideSeq = ++this._seq;
    for (const entry of entries) {
      clearTimeout(entry.timer);
      entry.timer = null;
      entry.seq = hideSeq;
    }
    this._tabs.clear();
    const deadline = Date.now() + this._hideTimeoutMs;
    const remaining = () => Math.max(1, deadline - Date.now());
    await bounded(
      Promise.all(entries.map(async (entry) => {
        if (entry.inflightShow)
          await bounded(entry.inflightShow, remaining());
        await this._enqueue(entry, () => this._hideCurrent(entry, hideSeq, remaining()));
      })),
      this._hideTimeoutMs,
    );
  }

  open() {
    this._open = true;
  }

  state(pageOrGuid) {
    const guid = guidOf(pageOrGuid);
    const entry = guid ? this._tabs.get(guid) : null;
    return entry
      ? {
          action: entry.action,
          shown: !!entry.drawn,
          box: entry.box ? { ...entry.box } : null,
          point: entry.point ? { ...entry.point } : null,
          problem: entry.problem,
          fence: entry.fence,
        }
      : null;
  }
}

export function captureNote(cleared) {
  if (!cleared || cleared.clean)
    return '';
  const where = cleared.box
    ? ` around (${Math.round(cleared.box.left)}, ${Math.round(cleared.box.top)}, ${Math.round(cleared.box.width)}×${Math.round(cleared.box.height)}) CSS pixels of the viewport`
    : '';
  return `### Agent click highlight\nThe agent's click highlight could not be confirmed hidden before this capture, so the image may show a crimson ring${where}. It is drawn by the agent overlay and is not page content.`;
}
