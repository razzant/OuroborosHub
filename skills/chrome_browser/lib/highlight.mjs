// The agent's click highlight: a short-lived crimson ring around the element the agent just clicked.
//
// The patched pointer path (see the patch, hunk 3) notifies onDispatch synchronously right after
// action.perform starts dispatching the input to Chrome, without awaiting the highlight or delaying
// or altering the click. Only committed pointer actions in HIGHLIGHTED_ACTIONS (click, dblclick, and
// the release phase "move and up" of browser_drag) are highlighted; browser_hover,
// browser_select_option, browser_type, text fields in browser_fill_form, and synthetic browser_drop
// are not. A click's ring is requested at once, while Playwright still holds the element handle; a
// drag's ring only once its release was sent (its perform settled: pinned Frame.dragAndDrop moves,
// then releases), so a drag whose move fails draws nothing.
//
// The ring is drawn inside the clicked element's ownerDocument through Playwright's already-warmed
// utility world (ElementHandle.evaluateInUtility): an ephemeral fixed host
// (<x-ob-highlight role="none" aria-hidden="true" inert>) appended to document.documentElement,
// with a closed Shadow DOM whose single ring element is the top-layer popover="manual". Page
// selectors (::backdrop, :popover-open, [popover], :has()) and the non-composed toggle events do not
// cross that closed shadow boundary. Styles are CSSOM style.setProperty() calls (no <style> element,
// so strict CSP style-src 'none' does not block them; the host's style attribute reflects them and
// is readable while the host is mounted). The host's declarations are !important against page
// rules; the ring's are not, because no page rule reaches it and the Web Animations fade and pulse
// must win over them. Drawing in ownerDocument handles DPR 1/2, browser zoom, CSS zoom (via
// currentCSSZoom), scroll, transform, same-process iframes and cross-origin OOPIFs uniformly.
//
// Architecture note: the per-tab state map keyed by Playwright page guid, monotonic sequencing against
// stale timers/races, per-tab command serialization, bounded timeouts, capture fence (clearForCapture)
// and captureNote contract are adapted from Andrei Kaznacheev's (kazzand) AgentPointer in OuroborosHub
// PR #391 (commit dede9a0b: skills/chrome_browser/lib/pointer.mjs).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export const HIGHLIGHT_HOLD_MS = 1_450;
export const HIGHLIGHT_FADE_MS = 300;
export const HIGHLIGHT_TTL_MS = HIGHLIGHT_HOLD_MS + HIGHLIGHT_FADE_MS;
export const HIGHLIGHT_HIDE_TIMEOUT_MS = 1_000;
export const HIGHLIGHT_COMMAND_TIMEOUT_MS = 1_500;
export const HIGHLIGHTED_ACTIONS = new Set(['click', 'dblclick', 'move and up']);
export const HIGHLIGHT_CONFIG_FILE = 'config.json';

const FALSE_ENV_VALUES = new Set(['0', 'false', 'off', 'no']);
const TRUE_ENV_VALUES = new Set(['1', 'true', 'on', 'yes']);

// Returns boolean if OUROBOROS_CHROME_CLICK_HIGHLIGHT explicitly sets on/off, or null otherwise.
export function parseHighlightEnv(env = process.env) {
  const raw = env?.OUROBOROS_CHROME_CLICK_HIGHLIGHT;
  if (typeof raw !== 'string')
    return null;
  const normalized = raw.trim().toLowerCase();
  if (FALSE_ENV_VALUES.has(normalized))
    return false;
  if (TRUE_ENV_VALUES.has(normalized))
    return true;
  return null;
}

// Persistent per-skill state file shared by setup.mjs (skill_exec) and server.mjs (Connect tools).
export function clickHighlightConfigPath(env = process.env) {
  const dir = typeof env?.OUROBOROS_SKILL_STATE_DIR === 'string' ? env.OUROBOROS_SKILL_STATE_DIR.trim() : '';
  return dir ? path.join(dir, HIGHLIGHT_CONFIG_FILE) : '';
}

function readConfigObject(filePath) {
  if (!filePath)
    return { exists: false, data: null, error: '' };
  let raw;
  try {
    raw = fs.readFileSync(filePath, 'utf8');
  } catch (error) {
    if (error && error.code === 'ENOENT')
      return { exists: false, data: null, error: '' };
    return { exists: true, data: null, error: `could not read ${filePath}: ${error?.message || error}` };
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    return { exists: true, data: null, error: `invalid JSON in ${filePath}: ${error?.message || error}` };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))
    return { exists: true, data: null, error: `${filePath} must contain a JSON object` };
  return { exists: true, data: parsed, error: '' };
}

// Effective preference resolution:
// 1. OUROBOROS_CHROME_CLICK_HIGHLIGHT env override ('0'/'false'/'off'/'no' or '1'/'true'/'on'/'yes')
// 2. $OUROBOROS_SKILL_STATE_DIR/config.json {"clickHighlight": false|true}
// 3. Default enabled (true)
export function readClickHighlightPreference(env = process.env) {
  const envOverride = parseHighlightEnv(env);
  const configPath = clickHighlightConfigPath(env);
  const loaded = readConfigObject(configPath);
  const configValue = loaded.data && typeof loaded.data.clickHighlight === 'boolean'
    ? loaded.data.clickHighlight
    : null;
  if (envOverride !== null) {
    return {
      enabled: envOverride,
      source: 'env',
      configPath: configPath || null,
      configValue,
      envOverride,
      configError: loaded.error || '',
    };
  }
  if (configValue !== null) {
    return {
      enabled: configValue,
      source: 'config',
      configPath: configPath || null,
      configValue,
      envOverride: null,
      configError: loaded.error || '',
    };
  }
  return {
    enabled: true,
    source: 'default',
    configPath: configPath || null,
    configValue: null,
    envOverride: null,
    configError: loaded.error || '',
  };
}

// Atomically updates {"clickHighlight": boolean} in $OUROBOROS_SKILL_STATE_DIR/config.json,
// preserving unrelated keys. Refuses to overwrite a malformed config.json.
export function writeClickHighlightPreference(enabled, env = process.env) {
  if (typeof enabled !== 'boolean')
    throw new TypeError('enabled must be a boolean');
  const configPath = clickHighlightConfigPath(env);
  if (!configPath) {
    throw new Error(
      'OUROBOROS_SKILL_STATE_DIR is not set, so there is no persistent skill state directory to update. '
      + 'Run this through Ouroboros (skill_exec), or set OUROBOROS_CHROME_CLICK_HIGHLIGHT=0 in the server environment.',
    );
  }
  const loaded = readConfigObject(configPath);
  if (loaded.error)
    throw new Error(loaded.error);
  const next = { ...(loaded.data || {}), clickHighlight: enabled };
  const dir = path.dirname(configPath);
  fs.mkdirSync(dir, { recursive: true });
  const tmp = path.join(dir, `${HIGHLIGHT_CONFIG_FILE}.tmp.${process.pid}.${crypto.randomBytes(6).toString('hex')}`);
  try {
    fs.writeFileSync(tmp, `${JSON.stringify(next, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 });
    fs.renameSync(tmp, configPath);
  } catch (error) {
    try { fs.rmSync(tmp, { force: true }); } catch {}
    throw error;
  }
  return readClickHighlightPreference(env);
}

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
  const ring = doc.createElement('div');
  if (typeof ring.showPopover !== 'function' || typeof host.attachShadow !== 'function')
    return { drawn: false, reason: 'no-popover' };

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

  ring.setAttribute('popover', 'manual');
  ring.setAttribute('role', 'none');
  ring.setAttribute('aria-hidden', 'true');
  ring.setAttribute('inert', '');
  shadow.appendChild(ring);
  root.appendChild(host);

  try {
    ring.showPopover();
  } catch {
    try { host.remove(); } catch {}
    return { drawn: false, reason: 'popover-failed' };
  }

  const rawZoom = typeof ring.currentCSSZoom === 'number'
    ? ring.currentCSSZoom
    : (typeof host.currentCSSZoom === 'number' ? host.currentCSSZoom : 1);
  if (!Number.isFinite(rawZoom) || rawZoom <= 0) {
    try { ring.hidePopover?.(); } catch {}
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

  // Not !important: only these inline declarations reach an element inside the closed shadow root,
  // and an !important one would override the Web Animations opacity and transform below.
  const setPlain = (el, pairs) => {
    for (let i = 0; i < pairs.length; i += 1)
      el.style.setProperty(pairs[i][0], pairs[i][1]);
  };
  setPlain(ring, [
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
    ['visibility', 'visible'],
    ['margin', '0px'],
    ['padding', '0px'],
    ['overflow', 'visible'],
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
  let offscreen = false;
  const applyBox = (r) => {
    const vwNow = win.innerWidth || root.clientWidth || 0;
    const vhNow = win.innerHeight || root.clientHeight || 0;
    // A target scrolled wholly out of the viewport gets no ring: clamping it would draw a strip over
    // other content at the edge. A partly visible target keeps its clamped ring.
    const out = vwNow <= 0 || vhNow <= 0 || r.right <= 0 || r.bottom <= 0 || r.left >= vwNow || r.top >= vhNow;
    if (out !== offscreen) {
      offscreen = out;
      ring.style.setProperty('visibility', out ? 'hidden' : 'visible');
    }
    if (out)
      return lastBox;
    const box = computeBox(r, vwNow, vhNow);
    if (lastBox && lastBox.left === box.left && lastBox.top === box.top && lastBox.width === box.width && lastBox.height === box.height)
      return box;
    lastBox = box;
    ring.style.setProperty('left', px(box.left));
    ring.style.setProperty('top', px(box.top));
    ring.style.setProperty('width', px(box.width));
    ring.style.setProperty('height', px(box.height));
    return box;
  };

  const applyRadii = (el, r) => {
    const cs = typeof win.getComputedStyle === 'function' ? win.getComputedStyle(el) : null;
    const tz = (typeof el.currentCSSZoom === 'number' && Number.isFinite(el.currentCSSZoom) && el.currentCSSZoom > 0) ? el.currentCSSZoom : 1;
    const parseLen = (token, basis) => {
      if (!token)
        return 0;
      const n = parseFloat(token);
      if (!Number.isFinite(n) || n <= 0)
        return 0;
      if (token.endsWith('%'))
        return (n / 100) * basis;
      return n * tz;
    };
    const parseCorner = (prop) => {
      const raw = cs && typeof cs[prop] === 'string' ? cs[prop].trim() : '';
      if (!raw)
        return { x: 0, y: 0 };
      const parts = raw.split(/\s+/);
      const x = parseLen(parts[0], r.width);
      const y = parseLen(parts.length > 1 ? parts[1] : parts[0], r.height);
      return { x, y };
    };
    const tl = parseCorner('borderTopLeftRadius');
    const tr = parseCorner('borderTopRightRadius');
    const br = parseCorner('borderBottomRightRadius');
    const bl = parseCorner('borderBottomLeftRadius');
    // CSS Backgrounds and Borders Level 3 section 5.5 uniform corner scaling so pills (e.g. 999px)
    // stay circular caps and percentages / elliptical corners scale proportionally before outset.
    let f = 1;
    const constrain = (sum, side) => {
      if (sum > 0 && side >= 0)
        f = Math.min(f, side / sum);
    };
    constrain(tl.x + tr.x, r.width);
    constrain(bl.x + br.x, r.width);
    constrain(tl.y + bl.y, r.height);
    constrain(tr.y + br.y, r.height);
    const formatCorner = (c) => {
      const rx = c.x * f;
      const ry = c.y * f;
      if (rx <= 0 || ry <= 0)
        return px(BORDER);
      const ox = rx + OUTSET;
      const oy = ry + OUTSET;
      return Math.abs(ox - oy) < 0.01 ? px(ox) : `${px(ox)} ${px(oy)}`;
    };
    ring.style.setProperty('border-top-left-radius', formatCorner(tl));
    ring.style.setProperty('border-top-right-radius', formatCorner(tr));
    ring.style.setProperty('border-bottom-right-radius', formatCorner(br));
    ring.style.setProperty('border-bottom-left-radius', formatCorner(bl));
  };

  const initialBox = applyBox(rect);
  applyRadii(target, rect);

  let anim = null;
  let reducedMotion = false;
  try {
    reducedMotion = typeof win.matchMedia === 'function' && !!win.matchMedia('(prefers-reduced-motion: reduce)')?.matches;
  } catch {}
  // Reduced motion drops the scale pulse and keeps the opacity fade.
  if (typeof ring.animate === 'function' && totalMs > 0) {
    const holdOffset = Math.min(1, Math.max(0, holdMs / totalMs));
    const pulseOffset = Math.min(holdOffset, 120 / totalMs);
    const frames = reducedMotion
      ? [
          { opacity: 1, offset: 0 },
          { opacity: 1, offset: holdOffset, easing: 'ease-in' },
          { opacity: 0, offset: 1 },
        ]
      : [
          { opacity: 1, transform: 'scale(1.03)', offset: 0, easing: 'ease-out' },
          { opacity: 1, transform: 'scale(1)', offset: pulseOffset },
          { opacity: 1, transform: 'scale(1)', offset: holdOffset, easing: 'ease-in' },
          { opacity: 0, transform: 'scale(1)', offset: 1 },
        ];
    try {
      anim = ring.animate(frames, { duration: totalMs, fill: 'forwards' });
    } catch {
      anim = null;
    }
  }

  const builtins = injected && injected.utils && injected.utils.builtins;
  const bSetTimeout = (builtins && builtins.setTimeout) || ((fn, ms) => win.setTimeout(fn, ms));
  const bClearTimeout = (builtins && builtins.clearTimeout) || ((id) => win.clearTimeout(id));
  const bRaf = (builtins && builtins.requestAnimationFrame) || (typeof win.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : null);
  const bCancelRaf = (builtins && builtins.cancelAnimationFrame) || (typeof win.cancelAnimationFrame === 'function' ? (id) => win.cancelAnimationFrame(id) : null);
  state.builtins = {
    setTimeout: bSetTimeout,
    clearTimeout: bClearTimeout,
    requestAnimationFrame: bRaf,
    cancelAnimationFrame: bCancelRaf,
  };

  let cleaned = false;
  let rafId = 0;
  let pollTimerId = 0;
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
    if (pollTimerId) {
      try { bClearTimeout(pollTimerId); } catch {}
      pollTimerId = 0;
    }
    if (rafId && bCancelRaf) {
      try { bCancelRaf(rafId); } catch {}
      rafId = 0;
    }
    try { doc.removeEventListener('visibilitychange', onVis); } catch {}
    try { win.removeEventListener('scroll', sync, true); } catch {}
    try { win.removeEventListener('resize', sync); } catch {}
    try { win.removeEventListener('pagehide', cleanup); } catch {}
    try { anim?.cancel(); } catch {}
    try { ring.hidePopover?.(); } catch {}
    try { host.remove(); } catch {}
  };

  state.cleanup = cleanup;
  if (typeof doc.addEventListener === 'function')
    doc.addEventListener('visibilitychange', onVis);
  if (typeof win.addEventListener === 'function') {
    win.addEventListener('scroll', sync, { capture: true, passive: true });
    win.addEventListener('resize', sync, { passive: true });
    // bfcache-safe: clears the ring before Chrome snapshots the page for back/forward cache.
    win.addEventListener('pagehide', cleanup);
  }

  // Track layout shifts via rAF for the first 250 ms, then drop to a 100 ms poll while scroll/resize
  // listeners remain instant. Avoids 120 Hz forced layouts across the full 1.75 s lifetime.
  const RAF_BURST_MS = 250;
  const POLL_MS = 100;
  const now = () => {
    try {
      const t = win.performance && typeof win.performance.now === 'function' ? win.performance.now() : NaN;
      if (Number.isFinite(t))
        return t;
    } catch {}
    return Date.now();
  };
  const startMs = now();
  const schedulePoll = () => {
    if (cleaned || typeof bSetTimeout !== 'function')
      return;
    pollTimerId = bSetTimeout(() => {
      pollTimerId = 0;
      if (cleaned)
        return;
      sync();
      if (!cleaned)
        schedulePoll();
    }, POLL_MS);
  };
  const tick = () => {
    rafId = 0;
    if (cleaned)
      return;
    sync();
    if (cleaned)
      return;
    if (bRaf && now() - startMs < RAF_BURST_MS)
      rafId = bRaf(tick);
    else
      schedulePoll();
  };
  if (bRaf)
    rafId = bRaf(tick);
  else
    schedulePoll();
  if (typeof bSetTimeout === 'function')
    timerId = bSetTimeout(cleanup, totalMs);

  return { drawn: true, box: initialBox, zoom: hostZoom, reducedMotion };
}

// Runs in the target frame's Playwright utility world (serialized via toString()). Must be
// completely self-contained with zero closure references.
export function hideHighlightInPage(opts) {
  const runId = opts && opts.runId ? String(opts.runId) : '';
  const seq = opts && Number.isFinite(opts.seq) ? opts.seq : 0;
  const waitFrame = Boolean(opts && opts.waitFrame);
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
    g.__obClickRing = { runId, seq, cleanup: null, builtins: state && state.builtins ? state.builtins : null };
  }
  const doc = g.document;
  try {
    if (doc && doc.documentElement)
      void doc.documentElement.offsetHeight;
  } catch {}
  if (waitFrame && doc && doc.visibilityState === 'visible') {
    const win = doc.defaultView || g.window || null;
    const builtins = g.__obClickRing && g.__obClickRing.builtins;
    const bRaf = (builtins && builtins.requestAnimationFrame) || (win && typeof win.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : null);
    const bSetTimeout = (builtins && builtins.setTimeout) || (win && typeof win.setTimeout === 'function' ? (fn, ms) => win.setTimeout(fn, ms) : null);
    const bClearTimeout = (builtins && builtins.clearTimeout) || (win && typeof win.clearTimeout === 'function' ? (id) => win.clearTimeout(id) : null);
    if (bRaf) {
      return new Promise((resolve) => {
        let done = false;
        let fallbackId = 0;
        const finish = () => {
          if (done)
            return;
          done = true;
          if (fallbackId && bClearTimeout) {
            try { bClearTimeout(fallbackId); } catch {}
            fallbackId = 0;
          }
          resolve({ hidden: true });
        };
        if (bSetTimeout)
          fallbackId = bSetTimeout(finish, 34);
        try {
          bRaf(finish);
        } catch {
          finish();
        }
      });
    }
  }
  return { hidden: true };
}

export class AgentHighlight {
  constructor({
    holdMs = HIGHLIGHT_HOLD_MS,
    fadeMs = HIGHLIGHT_FADE_MS,
    hideTimeoutMs = HIGHLIGHT_HIDE_TIMEOUT_MS,
    commandTimeoutMs = HIGHLIGHT_COMMAND_TIMEOUT_MS,
    enabled = true,
  } = {}) {
    this._holdMs = holdMs;
    this._fadeMs = fadeMs;
    this._hideTimeoutMs = hideTimeoutMs;
    this._commandTimeoutMs = commandTimeoutMs;
    this._enabled = Boolean(enabled);
    this._runId = crypto.randomBytes(8).toString('hex');
    // Process-local monotonic sequence across tabs and reconnects, paired with _runId inside each page.
    this._seq = 0;
    // By Playwright's page guid (shared between server Page.guid and client Page._guid).
    this._tabs = new Map();
    // False from disconnect/shutdown until open() on the next page tool call.
    this._open = true;
  }

  get enabled() {
    return this._enabled;
  }

  setEnabled(enabled) {
    this._enabled = Boolean(enabled);
  }

  _entryFor(guid) {
    let entry = this._tabs.get(guid);
    if (!entry) {
      entry = {
        guid,
        page: null,
        frame: null,
        isMainFrame: true,
        // Frames that may hold a ring, each with the sequence number of the last show asked there. A
        // frame leaves only when an answer covers that show (_clearUpTo), its document changes or it
        // detaches. No timer forgets it: a ring can mount late, and the page's 1.75 s runs from then.
        dirtyFrames: new Map(),
        chain: Promise.resolve(),
        pending: 0,
        seq: 0,
        drawn: false,
        drawnSeq: 0,
        box: null,
        point: null,
        action: '',
        fence: 0,
        problem: '',
        listening: false,
      };
      this._tabs.set(guid, entry);
    }
    return entry;
  }

  _isSubframe(entry, frame) {
    return Boolean(frame && entry.page && typeof entry.page.mainFrame === 'function' && frame !== entry.page.mainFrame());
  }

  // An answer about sequence number seq (a show's own answer, or a hide the page applied) clears a
  // frame only if no later show was asked there: in the page a later show outranks it, so that show
  // may still draw (or already has) whatever order the answers come back in.
  _clearUpTo(entry, frame, seq) {
    const last = entry.dirtyFrames.get(frame);
    if (last !== undefined && last <= seq)
      entry.dirtyFrames.delete(frame);
  }

  _settleIfClean(entry) {
    if (entry.frame && !entry.dirtyFrames.has(entry.frame)) {
      entry.frame = null;
      entry.box = null;
    }
    if (entry.dirtyFrames.size === 0 && !entry.frame)
      entry.drawn = false;
  }

  _clearFrameLocally(entry, frame) {
    entry.dirtyFrames.delete(frame);
    if (entry.frame === frame) {
      entry.frame = null;
      entry.box = null;
    }
    if (entry.dirtyFrames.size === 0 && !entry.frame) {
      entry.seq = ++this._seq;
      entry.drawn = false;
    }
  }

  _entry(page) {
    const guid = guidOf(page);
    const entry = this._entryFor(guid);
    if (page && typeof page === 'object')
      entry.page = page;
    if (!entry.listening && typeof page?.on === 'function') {
      entry.listening = true;
      page.on('internalframenavigatedtonewdocument', (frame) => {
        const isMain = typeof page.mainFrame === 'function' ? frame === page.mainFrame() : false;
        if (!isMain && frame !== entry.frame && !entry.dirtyFrames.has(frame))
          return;
        if (isMain) {
          const navSeq = ++this._seq;
          entry.seq = navSeq;
          entry.drawn = false;
          entry.box = null;
          entry.frame = null;
          const oldFrames = [...entry.dirtyFrames.keys()].filter((f) => f !== frame);
          entry.dirtyFrames.clear();
          // Best-effort cleanup of old child frames outside the new document's capture barrier.
          for (const oldFrame of oldFrames)
            void this._hideFrame(entry, oldFrame, navSeq, this._hideTimeoutMs, { recordProblem: false, updateDirty: false });
          return;
        }
        this._clearFrameLocally(entry, frame);
      });
      page.on('framedetached', (frame) => {
        if (frame !== entry.frame && !entry.dirtyFrames.has(frame))
          return;
        this._clearFrameLocally(entry, frame);
      });
      page.on('close', () => this._forget(entry));
    }
    return entry;
  }

  _enqueue(entry, step) {
    entry.pending += 1;
    entry.chain = entry.chain
      .then(step)
      .catch((error) => {
        entry.problem = String(error?.message || error).slice(0, 200);
      })
      .finally(() => {
        entry.pending -= 1;
      });
    return entry.chain;
  }

  // A subframe's hide also waits for one of its frames (34 ms fallback), so that an out-of-process
  // iframe's compositor has dropped the ring before a capture that may follow.
  // waitFrame: false skips that wait (closing, where no capture follows).
  async _hideFrame(entry, frame, seq, timeoutMs, { recordProblem = true, updateDirty = true, waitFrame = undefined } = {}) {
    if (!frame)
      return true;
    const ctx = typeof frame.existingContext === 'function' ? frame.existingContext('utility') : null;
    if (!ctx || typeof ctx.evaluate !== 'function') {
      if (updateDirty)
        this._clearUpTo(entry, frame, seq);
      return true;
    }
    if (waitFrame === undefined)
      waitFrame = this._isSubframe(entry, frame);
    try {
      const answer = await bounded(
        ctx.evaluate(hideHighlightInPage, { runId: this._runId, seq, waitFrame }),
        timeoutMs,
      );
      if (answer === 'timeout') {
        if (recordProblem)
          entry.problem = `hideHighlightInPage: no answer from Chrome within ${timeoutMs} ms`;
        return false;
      }
      // A stale hide was not applied: the page had already seen a later sequence number, whose own
      // answer settles the frame. It confirms nothing.
      if (answer && answer.hidden === false)
        return true;
      if (updateDirty)
        this._clearUpTo(entry, frame, seq);
      return true;
    } catch (error) {
      if (isContextGoneError(error)) {
        if (updateDirty)
          this._clearUpTo(entry, frame, seq);
        return true;
      }
      if (recordProblem)
        entry.problem = String(error?.message || error).slice(0, 200);
      return false;
    }
  }

  async _hideDirty(entry, seq, timeoutMs) {
    if (entry.seq !== seq)
      return false;
    const targets = [...entry.dirtyFrames.keys()];
    if (targets.length === 0) {
      entry.drawn = false;
      entry.box = null;
      entry.frame = null;
      return true;
    }
    const deadline = Date.now() + timeoutMs;
    const remaining = () => Math.max(1, deadline - Date.now());
    let allOk = true;
    for (const frame of targets) {
      if (entry.seq !== seq)
        return false;
      const ok = await this._hideFrame(entry, frame, seq, remaining());
      if (!ok)
        allOk = false;
    }
    if (entry.seq === seq)
      this._settleIfClean(entry);
    return allOk && entry.dirtyFrames.size === 0;
  }

  _forget(entry) {
    entry.seq = ++this._seq;
    entry.drawn = false;
    entry.box = null;
    entry.frame = null;
    entry.page = null;
    entry.dirtyFrames.clear();
    if (this._tabs.get(entry.guid) === entry)
      this._tabs.delete(entry.guid);
  }

  _admits(entry) {
    return this._open && this._enabled && entry.fence === 0;
  }

  // Called synchronously from the patched pointer path right after action.perform starts.
  // Never throws, never returns a promise, never awaits performed.
  onDispatch(handle, progress, action, point, performed) {
    try {
      if (!this._open || !this._enabled)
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
      const at = point && Number.isFinite(point.x) && Number.isFinite(point.y) ? { x: point.x, y: point.y } : null;
      if (actionName === 'move and up') {
        // The drag's release goes out after its move (pinned Frame.dragAndDrop): show its target only
        // once perform settled. This reaction was registered before upstream's own await of the same
        // promise, so it runs first, while the handle is still valid. A rejection draws nothing.
        if (performed && typeof performed.then === 'function') {
          performed.then(() => {
            try {
              if (this._tabs.get(guid) === entry && this._admits(entry))
                this._show(entry, handle, frame, actionName, at);
            } catch {}
          }, () => {});
        }
        return;
      }
      this._show(entry, handle, frame, actionName, at);
    } catch {
      // A highlight failure must never delay, repeat or alter the input.
    }
  }

  _show(entry, handle, frame, actionName, point) {
    const seq = ++this._seq;
    entry.seq = seq;
    entry.frame = frame;
    entry.isMainFrame = !this._isSubframe(entry, frame);
    entry.action = actionName;
    entry.point = point;
    entry.problem = '';
    entry.drawn = true;
    entry.drawnSeq = seq;
    entry.box = null;
    // Dirty from the moment the page is asked: the ring may mount at any time until a hide is confirmed.
    entry.dirtyFrames.set(frame, seq);

    // Ask the page now, while Playwright still holds the handle (it disposes it once the action
    // returns), even if earlier steps of this tab are still queued. The in-page sequence keeps a
    // later hide or show authoritative whatever order Chrome runs them in.
    let showPromise;
    try {
      showPromise = Promise.resolve(handle.evaluateInUtility(showHighlightInPage, {
        runId: this._runId,
        seq,
        holdMs: this._holdMs,
        fadeMs: this._fadeMs,
      }));
    } catch (error) {
      showPromise = Promise.reject(error);
    }
    const settled = showPromise.then((value) => ({ value }), (error) => ({ error }));

    // The queue waits for that answer, so clearForCapture and clearAll hide only after it (or report
    // the ring as unconfirmed when their own bound runs out first).
    this._enqueue(entry, async () => {
      const outcome = await bounded(settled, this._commandTimeoutMs);
      if (outcome === 'timeout') {
        // The page may still draw it: the frame stays dirty until a hide is confirmed there.
        entry.problem = `showHighlightInPage: no answer from Chrome within ${this._commandTimeoutMs} ms`;
        return;
      }
      if (outcome.error) {
        if (isContextGoneError(outcome.error)) {
          this._clearUpTo(entry, frame, seq);
          if (entry.drawnSeq === seq)
            this._settleIfClean(entry);
          return;
        }
        entry.problem = String(outcome.error?.message || outcome.error).slice(0, 200);
        return;
      }
      const result = outcome.value;
      if (!result || typeof result !== 'object' || !result.drawn) {
        // Not drawn: the page cleared this frame's earlier rings too. A stale answer means a later
        // show or hide owns the frame, so it stays dirty for that one; so does a later show asked
        // while this answer was on its way.
        if (result?.reason !== 'stale')
          this._clearUpTo(entry, frame, seq);
        if (entry.drawnSeq === seq)
          this._settleIfClean(entry);
        return;
      }
      if (entry.drawn && entry.drawnSeq === seq && entry.frame === frame && result.box)
        entry.box = result.box;
    });

    this._enqueue(entry, async () => {
      if (entry.seq !== seq)
        return;
      const staleFrames = [...entry.dirtyFrames.keys()].filter((f) => f !== frame);
      for (const oldFrame of staleFrames) {
        if (entry.seq !== seq)
          return;
        await this._hideFrame(entry, oldFrame, seq, this._hideTimeoutMs);
      }
      if (entry.seq === seq && entry.drawnSeq === seq)
        this._settleIfClean(entry);
    });
  }

  // Before an agent screenshot of this tab. Waits for all queued show/hide steps and hides every
  // dirty frame within hideTimeoutMs, holding a fence until release() (without redrawing on release).
  async clearForCapture(pageOrGuid) {
    const guid = guidOf(pageOrGuid);
    if (!guid)
      return { clean: true, box: null, isMainFrame: true, release: () => {} };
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
      if (!entry.drawn && !entry.listening && entry.pending === 0 && entry.dirtyFrames.size === 0 && !entry.frame)
        this._tabs.delete(guid);
    };

    if (!entry.drawn && entry.pending === 0 && entry.dirtyFrames.size === 0 && !entry.frame)
      return { clean: true, box: null, isMainFrame: true, release };

    const hideSeq = ++this._seq;
    entry.seq = hideSeq;

    const hidePromise = this._enqueue(entry, () => this._hideDirty(entry, hideSeq, this._hideTimeoutMs));
    await bounded(hidePromise, this._hideTimeoutMs);

    const clean = !entry.drawn && entry.dirtyFrames.size === 0;
    const stillHasCurrent = Boolean(entry.frame && entry.dirtyFrames.has(entry.frame));
    return {
      clean,
      box: !clean && stillHasCurrent && entry.box ? { ...entry.box } : null,
      isMainFrame: stillHasCurrent ? entry.isMainFrame : true,
      release,
    };
  }

  // Hides what may be drawn in every tab, bounded by hideTimeoutMs.
  // close (disconnect or shutdown): synchronously, before returning, stops new highlights, drops the
  // tab records and asks every dirty frame to hide, past each tab's queue: the in-page sequence makes
  // this later hide win over any show still on its way, and the requests start before the caller
  // disposes the transport, which does not wait for them. If Chrome does not get one in time, the
  // ring's own 1.75 s timer in the page removes it. The returned promise is bounded and never rejects.
  // Without close (highlight switched off mid-session) the hides wait their turn in each tab's queue,
  // and a tab whose hide is unconfirmed stays dirty.
  clearAll({ close = true } = {}) {
    const entries = [...this._tabs.values()];
    const hideSeq = ++this._seq;
    for (const entry of entries)
      entry.seq = hideSeq;
    if (close) {
      this._open = false;
      this._tabs.clear();
      const hides = [];
      for (const entry of entries) {
        for (const frame of [...entry.dirtyFrames.keys()])
          hides.push(this._hideFrame(entry, frame, hideSeq, this._hideTimeoutMs, { recordProblem: false, waitFrame: false }));
      }
      return bounded(Promise.all(hides), this._hideTimeoutMs).then(() => {}, () => {});
    }
    return this._clearAllQueued(entries, hideSeq);
  }

  async _clearAllQueued(entries, hideSeq) {
    await bounded(
      Promise.all(entries.map((entry) => this._enqueue(entry, () => this._hideDirty(entry, hideSeq, this._hideTimeoutMs)))),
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
          isMainFrame: entry.isMainFrame,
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
  const frameLabel = cleared.isMainFrame === false ? 'of an embedded frame' : 'of the viewport';
  const where = cleared.box
    ? ` around (${Math.round(cleared.box.left)}, ${Math.round(cleared.box.top)}, ${Math.round(cleared.box.width)}×${Math.round(cleared.box.height)}) CSS pixels ${frameLabel} when it appeared`
    : '';
  return `### Agent click highlight\nThe agent's click highlight could not be confirmed hidden before this capture, so the image may show a crimson ring${where}. It is drawn by the agent overlay and is not page content.`;
}
