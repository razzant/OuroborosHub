// Visible agent cursor unit tests: glyph contract, self-contained page functions,
// closed-shadow DOM behavior, ordering before beforePerform, timeout/error isolation,
// real cancellation, late-paint invalidation, capture fence, disconnect cleanup, and patch invariants.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import {
  CURSOR_SPEC,
  VISUAL_STATUS,
  animateCursorInPage,
  releasePressInPage,
  invalidateInPage,
  fenceHideInPage,
  fenceRestoreInPage,
  createBrowserCursor,
} from '../../skills/chrome_browser/lib/cursor.mjs';
import { createPointerHooks, DELIVERY } from '../../skills/chrome_browser/lib/input.mjs';
import { parseUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import {
  WINDOW_B_PLANNED_RECT,
  buildApprovedReadyMetadata,
  buildChromeLaunchArgs,
  buildOwnerWindowLaunchArgs,
  classifyScreencastFrameTiming,
  countLeftoverCursorHostsInPages,
  evaluateOwnerNonInterference,
  finalizeRecordingHoldBeforeTeardown,
  parseArgs,
  readExtensionManifest,
  resolveAttachedPageCdpSession,
  runVisibleDemoClickSequence,
  startAttachedPageScreencast,
  waitForRecordingFinishedGate,
  writeScreencastArtifacts,
} from './demo_d3_headed.mjs';
import { SKILL } from './helpers/env.mjs';

// Minimal DOM implementation for testing the serialized page functions offline (no browser).
function createFakeDom({ visibilityState = 'visible', dpr = 1, computedPositionOverride = null } = {}) {
  const makeStyle = () => {
    const props = new Map();
    const priorities = new Map();
    return new Proxy({
      setProperty(k, v, p = '') { props.set(k, String(v)); priorities.set(k, String(p)); },
      getPropertyValue(k) { return props.get(k) ?? ''; },
      getPropertyPriority(k) { return priorities.get(k) ?? ''; },
      removeProperty(k) { props.delete(k); priorities.delete(k); },
    }, {
      get(target, prop) {
        if (prop in target) return target[prop];
        const cssKey = String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
        return props.get(cssKey) ?? '';
      },
      set(target, prop, value) {
        const cssKey = String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
        props.set(cssKey, String(value));
        return true;
      },
    });
  };

  const makeNode = (tag) => {
    const attrs = new Map();
    const children = [];
    let parent = null;
    let shadowRoot = null;
    const node = {
      tagName: tag.toUpperCase(),
      attrs,
      children,
      dataset: {},
      style: makeStyle(),
      textContent: '',
      inert: false,
      tabIndex: 0,
      get offsetWidth() { return 0; },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
      appendChild(child) {
        child._parent = node;
        children.push(child);
        return child;
      },
      remove() {
        if (!parent) return;
        const idx = parent.children.indexOf(node);
        if (idx >= 0) parent.children.splice(idx, 1);
        parent = null;
      },
      attachShadow(opts) {
        node._shadowMode = opts.mode;
        shadowRoot = makeNode('#shadow-root');
        return shadowRoot;
      },
      get _closedShadow() { return shadowRoot; },
      get shadowRoot() { return node._shadowMode === 'open' ? shadowRoot : null; },
      querySelector(sel) {
        const match = /^\[data-ouroboros-cursor="([^"]+)"\]$/.exec(sel);
        if (!match) return null;
        return children.find((c) => c.getAttribute('data-ouroboros-cursor') === match[1]) ?? null;
      },
      showModal() { throw new Error('showModal must never be called'); },
      focus() { throw new Error('focus must never be called'); },
    };
    Object.defineProperty(node, '_parent', {
      get() { return parent; },
      set(v) { parent = v; },
    });
    return node;
  };

  const documentElement = makeNode('html');
  const body = makeNode('body');
  body.textContent = 'Real page content';
  documentElement.appendChild(body);
  const document = {
    documentElement,
    body,
    visibilityState,
    createElement: (tag) => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
  };
  const window = { devicePixelRatio: dpr };
  const getComputedStyle = (el) => ({
    position: computedPositionOverride ?? (el.style.position || 'static'),
    display: el.style.display || 'block',
    pointerEvents: el.style.pointerEvents || 'auto',
  });
  const requestAnimationFrame = (cb) => setTimeout(cb, 1);

  const run = async (fn, arg) => {
    const serialized = fn.toString();
    const compiled = new Function('document', 'window', 'getComputedStyle', 'requestAnimationFrame', `return (${serialized});`)(
      document, window, getComputedStyle, requestAnimationFrame,
    );
    return await compiled(arg);
  };

  return { document, window, documentElement, body, run };
}

test('shared glyph spec matches jointly selected DESIGN.md contract', () => {
  assert.equal(CURSOR_SPEC.color, '#d32d43');
  assert.equal(CURSOR_SPEC.pressColor, '#c32a3f');
  assert.equal(CURSOR_SPEC.label, 'Ouroboros');
  assert.equal(CURSOR_SPEC.labelFontSizePx, 12);
  assert.equal(CURSOR_SPEC.labelFontWeight, 600);
  assert.equal(CURSOR_SPEC.labelRadiusPx, 999);
  assert.equal(CURSOR_SPEC.arrowWidthPx, 20);
  assert.equal(CURSOR_SPEC.arrowHeightPx, 24);
  assert.deepEqual(CURSOR_SPEC.hotspot, { x: 0, y: 0 });
  assert.equal(CURSOR_SPEC.easing, 'cubic-bezier(0.32, 0.72, 0, 1)');
  assert.ok(CURSOR_SPEC.maxGlideMs <= 150, 'browser glide must be capped at <= 150 ms');
  assert.equal(CURSOR_SPEC.idleFadeDelayMs, 5000);
  assert.equal(CURSOR_SPEC.idleFadeDurationMs, 180);
});

test('all page-side cursor functions are self-contained and serializable', () => {
  for (const fn of [animateCursorInPage, releasePressInPage, invalidateInPage, fenceHideInPage, fenceRestoreInPage]) {
    const source = fn.toString();
    const compiled = new Function(`return (${source});`)();
    assert.equal(typeof compiled, 'function', fn.name);
    assert.doesNotMatch(source, /\bCURSOR_SPEC\b|\bVISUAL_STATUS\b|\bredact\b|\bcrypto\b/, fn.name);
  }
});

test('visible tab: closed shadow DOM host, no ARIA/innerText leak, solid crimson arrow without halo/ripple, exact CSS coords on DPR 2', async () => {
  const dom = createFakeDom({ visibilityState: 'visible', dpr: 2 });
  const cursor = createBrowserCursor({ maxGlideMs: 20, idleFadeDelayMs: 60_000, pressSafetyReleaseMs: 60_000 });
  const page = { _guid: 'page@vis-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) };
  const handle = { _page: page };

  const entry = await cursor.beforeDispatchVisual(handle, {}, { name: 'click' }, { x: 120, y: 80 });
  assert.equal(entry.status, VISUAL_STATUS.shown);
  assert.equal(entry.x, 120);
  assert.equal(entry.y, 80);
  assert.equal(entry.pressed, true);
  assert.ok(entry.glideMs <= 150);

  // Host sits on documentElement, not body, with closed shadow DOM and aria-hidden/inert.
  const host = dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`);
  assert.ok(host, 'host element should exist on documentElement');
  assert.equal(host.getAttribute('aria-hidden'), 'true');
  assert.equal(host.inert, true);
  assert.equal(host.shadowRoot, null, 'shadow DOM must be closed');
  assert.equal(dom.body.children.length, 0, 'host must not be appended to body');
  assert.equal(dom.body.textContent, 'Real page content', 'Ouroboros label must not appear in body text');

  // Inspect closed shadow contents: solid #d32d43/#c32a3f arrow (no stroke/halo), 12px weight-600 Ouroboros pill, exact CSS coords (no DPR*2).
  const wrapper = host._closedShadow.children[0];
  assert.equal(wrapper.style.transform, 'translate3d(120px, 80px, 0)', 'must use exact CSS coords without DPR multiplication');
  const [svg, pill] = wrapper.children;
  const arrowPath = svg.children[0];
  assert.equal(arrowPath.getAttribute('stroke'), null, 'no white halo or outline stroke');
  assert.equal(arrowPath.getAttribute('fill'), CURSOR_SPEC.pressColor, 'click applies press colour');
  assert.equal(pill.textContent, 'Ouroboros');
  assert.equal(pill.style.fontSize, '12px');
  assert.equal(pill.style.fontWeight, '600');
  assert.equal(pill.style.backgroundColor, CURSOR_SPEC.pressColor);

  // Hover glides without pressing.
  const hoverEntry = await cursor.beforeDispatchVisual(handle, {}, { name: 'hover' }, { x: 200, y: 90 });
  assert.equal(hoverEntry.status, VISUAL_STATUS.shown);
  assert.equal(hoverEntry.pressed, false);
  assert.equal(arrowPath.getAttribute('fill'), CURSOR_SPEC.color);
  assert.equal(pill.style.backgroundColor, CURSOR_SPEC.color);

  await cursor.resetSession([page], { permanent: true });
});

test('hidden tab: returns hidden_tab with 0 ms glide and injects no DOM host', async () => {
  const dom = createFakeDom({ visibilityState: 'hidden' });
  const cursor = createBrowserCursor({ maxGlideMs: 150 });
  const page = { _guid: 'page@hid-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) };

  const started = Date.now();
  const entry = await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 50, y: 60 });
  const elapsed = Date.now() - started;

  assert.equal(entry.status, VISUAL_STATUS.hiddenTab);
  assert.equal(entry.glideMs, 0);
  assert.ok(elapsed < 100, `hidden tab should skip glide wait (took ${elapsed}ms)`);
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`), null);
});

test('strict CSP or stylesheet blocking fixed positioning is reported truthfully as csp_blocked', async () => {
  const dom = createFakeDom({ visibilityState: 'visible', computedPositionOverride: 'static' });
  const cursor = createBrowserCursor({ maxGlideMs: 10 });
  const page = { _guid: 'page@csp-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) };

  const entry = await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 10, y: 10 });
  assert.equal(entry.status, VISUAL_STATUS.cspBlocked);
  assert.match(entry.detail, /static/);
});

test('cursor throw or timeout never blocks or alters delivery verdict, and late timed-out paint is invalidated', async () => {
  // 1. Throwing cursor still allows beforePerform/afterPerform to confirm delivery.
  const throwingCursor = createBrowserCursor({ visualTimeoutMs: 50 });
  const hooks = createPointerHooks({ cursor: throwingCursor });
  const events = [];
  const throwingHandle = {
    _page: {
      _guid: 'page@err-1',
      mainFrame: () => ({
        evaluate: async () => {
          events.push('visual_throw');
          throw new Error('CSP eval blocked');
        },
      }),
    },
    _evaluateHandleInUtility: async () => {
      events.push('beforePerform');
      return { _objectId: 'probe-1', evaluate: async () => [{ type: 'pointerdown', onTarget: true }], dispose() {} };
    },
  };
  const vMark = throwingCursor.visualMark();
  const dMark = hooks.deliveryMark();
  const progress = { race: (p) => p, log: () => {}, signal: new AbortController().signal };

  await hooks.beforeDispatchVisual(throwingHandle, progress, { name: 'click' }, { x: 40, y: 40 });
  const probe = await hooks.beforePerform(throwingHandle, progress, { name: 'click' });
  await hooks.afterPerform(throwingHandle, progress, { name: 'click' }, probe);
  hooks.releaseProbe(probe);

  assert.deepEqual(events, ['visual_throw', 'beforePerform']);
  assert.deepEqual(hooks.deliveriesSince(dMark).map((e) => e.verdict), [DELIVERY.confirmed]);
  assert.deepEqual(throwingCursor.visualsSince(vMark).map((e) => e.status), [VISUAL_STATUS.error]);

  // 2. Timed-out cursor returns without throwing and invalidates a late paint.
  const dom = createFakeDom({ visibilityState: 'visible' });
  const slowCursor = createBrowserCursor({ maxGlideMs: 120, visualTimeoutMs: 25 });
  const slowPage = { _guid: 'page@slow-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) };
  const entry = await slowCursor.beforeDispatchVisual({ _page: slowPage }, progress, { name: 'click' }, { x: 80, y: 90 });
  assert.equal(entry.status, VISUAL_STATUS.timeout);

  // Wait longer than the glide so the late paint finishes and observes invalidation.
  await new Promise((r) => setTimeout(r, 170));
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${slowCursor.sessionId}"]`), null, 'late timed-out paint must not leave a stray cursor');
});

test('real call cancellation during glide aborts before dispatch and invalidates the paint', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const cursor = createBrowserCursor({ maxGlideMs: 150, visualTimeoutMs: 500 });
  const page = { _guid: 'page@cancel-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) };
  const ac = new AbortController();
  const cancelErr = new Error('Call cancelled by owner');
  setTimeout(() => ac.abort(cancelErr), 20);

  await assert.rejects(
    cursor.beforeDispatchVisual({ _page: page }, { signal: ac.signal, log: () => {} }, { name: 'click' }, { x: 100, y: 100 }),
    (err) => err === cancelErr,
  );
  await new Promise((r) => setTimeout(r, 180));
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`), null, 'cancelled paint must not leave a stray cursor');
});

test('screenshot capture fence hides cursor synchronously and restores in finally; unpainted tabs pay zero IPC', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const cursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  let evals = 0;
  const unpainted = { _guid: 'page@unpainted', evaluate: async () => { evals += 1; return {}; } };
  const noopFence = await cursor.clearForCapture(unpainted);
  assert.equal(noopFence.existed, false);
  assert.equal(noopFence.hidden, true);
  assert.equal(evals, 0, 'unpainted page must pay zero IPC');

  const page = { _guid: 'page@painted', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }), evaluate: (fn, arg) => dom.run(fn, arg) };
  await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 60, y: 70 });
  const host = dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`);
  assert.ok(host);

  const fence = await cursor.clearForCapture(page);
  assert.equal(fence.existed, true);
  assert.equal(fence.hidden, true);
  assert.equal(host.style.display, 'none', 'cursor must be hidden during capture');
  await fence.restore();
  assert.equal(host.style.display, '', 'cursor must be restored after capture');

  // Unconfirmed hide reports problem honestly (when the stored evaluator fails during capture).
  let failNextEval = false;
  const flakyPage = {
    _guid: 'page@flaky-fence',
    mainFrame: () => ({
      evaluate: async (fn, arg) => {
        if (failNextEval)
          throw new Error('target closed');
        return await dom.run(fn, arg);
      },
    }),
  };
  await cursor.beforeDispatchVisual({ _page: flakyPage }, {}, { name: 'click' }, { x: 60, y: 70 });
  failNextEval = true;
  const failedFence = await cursor.clearForCapture({ _guid: 'page@flaky-fence', evaluate: async () => ({ existed: false, hidden: true }) });
  assert.equal(failedFence.hidden, false);
  assert.match(failedFence.problem, /target closed/);

  await cursor.resetSession([], { permanent: true });
});

test('clearForCapture prefers stored utility-world evaluator over client main-world evaluate so idleHidden is respected and cannot be spoofed', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const cursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const sharedGuid = 'page@utilworld1234567890abcdef12345678';
  let utilEvals = 0;
  let mainWorldEvals = 0;
  const serverPage = {
    guid: sharedGuid,
    mainFrame: () => ({
      utilityContext: async () => ({
        evaluate: (fn, arg) => {
          utilEvals += 1;
          return dom.run(fn, arg);
        },
      }),
    }),
  };
  // Client Page evaluates in main world, where utility-world Symbol state does not exist.
  const clientPage = {
    _guid: sharedGuid,
    evaluate: async () => {
      mainWorldEvals += 1;
      return { existed: true, hidden: true };
    },
  };

  await cursor.beforeDispatchVisual({ _page: serverPage }, {}, { name: 'click' }, { x: 40, y: 50 });
  const host = dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`);
  assert.ok(host);
  // Mark cursor as idle-hidden in the utility-world state.
  const state = host[Symbol.for(`__ouroboros_cursor_state_${cursor.sessionId}`)];
  state.idleHidden = true;
  host.style.setProperty('display', 'none', 'important');

  const utilBeforeFence = utilEvals;
  const fence = await cursor.clearForCapture(clientPage);
  assert.equal(fence.existed, true);
  assert.equal(fence.hidden, true);
  assert.equal(mainWorldEvals, 0, 'capture fence must use stored utility-world evaluator, not client main-world evaluate');
  assert.equal(utilEvals, utilBeforeFence + 1);

  await fence.restore();
  assert.equal(mainWorldEvals, 0, 'capture restore must also use stored utility-world evaluator');
  assert.equal(utilEvals, utilBeforeFence + 2);
  assert.equal(host.style.display, 'none', 'idle-hidden cursor must stay hidden after fence restore');

  await cursor.resetSession([], { permanent: true });
});

test('disconnect removes cursor and rotates sessionId; permanent shutdown disables future paints', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const cursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const page = { _guid: 'page@disc-1', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }), evaluate: (fn, arg) => dom.run(fn, arg) };
  const firstSession = cursor.sessionId;

  await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 30, y: 30 });
  assert.ok(dom.documentElement.querySelector(`[data-ouroboros-cursor="${firstSession}"]`));

  await cursor.resetSession([page], { permanent: false });
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${firstSession}"]`), null);
  assert.notEqual(cursor.sessionId, firstSession, 'sessionId rotates across disconnects');

  // New connection on same server process can paint again.
  const second = await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'hover' }, { x: 45, y: 45 });
  assert.equal(second.status, VISUAL_STATUS.shown);

  // Permanent shutdown removes cursor and refuses future paints.
  await cursor.resetSession([page], { permanent: true });
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`), null);
  const afterShutdown = await cursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 50, y: 50 });
  assert.equal(afterShutdown.status, VISUAL_STATUS.disposed);
});

test('new server instance on the same live document after old shutdown starts at opSeq 1 without being invalidated', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const page = { _guid: 'page@same-doc', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }), evaluate: (fn, arg) => dom.run(fn, arg) };

  const oldServer = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  await oldServer.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 10, y: 10 });
  await oldServer.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 20, y: 20 });
  await oldServer.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 30, y: 30 });
  await oldServer.resetSession([page], { permanent: true });
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${oldServer.sessionId}"]`), null);

  // Brand-new createBrowserCursor starts at opSeq 1 on the exact same live document.
  const newServer = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const entry = await newServer.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 55, y: 65 });
  assert.equal(entry.status, VISUAL_STATUS.shown, 'new server must not be invalidated by old server minSeq');
  assert.ok(dom.documentElement.querySelector(`[data-ouroboros-cursor="${newServer.sessionId}"]`));
  await newServer.resetSession([page], { permanent: true });
});

test('overlapping old session cleanup does not invalidate or remove a new session paint on the same document', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const page = { _guid: 'page@overlap', mainFrame: () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }), evaluate: (fn, arg) => dom.run(fn, arg) };

  const oldCursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const oldSid = oldCursor.sessionId;
  await oldCursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 15, y: 15 });

  // New session paints before old session cleanup lands.
  const newCursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const newEntry = await newCursor.beforeDispatchVisual({ _page: page }, {}, { name: 'click' }, { x: 90, y: 90 });
  assert.equal(newEntry.status, VISUAL_STATUS.shown);

  // Old session cleanup arrives overlapping / after new session painted.
  await oldCursor.resetSession([page], { permanent: true });
  assert.equal(dom.documentElement.querySelector(`[data-ouroboros-cursor="${oldSid}"]`), null, 'old host removed');
  assert.ok(dom.documentElement.querySelector(`[data-ouroboros-cursor="${newCursor.sessionId}"]`), 'new host must survive old cleanup');

  // Subsequent action on new session still succeeds.
  const nextEntry = await newCursor.beforeDispatchVisual({ _page: page }, {}, { name: 'hover' }, { x: 120, y: 95 });
  assert.equal(nextEntry.status, VISUAL_STATUS.shown);
  await newCursor.resetSession([page], { permanent: true });
});

test('server Page (guid + mainFrame.utilityContext) and client Page (_guid + evaluate) share canonical capture-fence identity', async () => {
  const dom = createFakeDom({ visibilityState: 'visible' });
  const cursor = createBrowserCursor({ maxGlideMs: 10, idleFadeDelayMs: 60_000 });
  const sharedGuid = 'page@0123456789abcdef0123456789abcdef';
  const serverPage = {
    guid: sharedGuid,
    mainFrame: () => ({ utilityContext: async () => ({ evaluate: (fn, arg) => dom.run(fn, arg) }) }),
  };
  const clientPage = { _guid: sharedGuid, evaluate: (fn, arg) => dom.run(fn, arg) };
  let otherTabEvals = 0;
  const unpaintedOtherTab = { _guid: 'page@ffffffffffffffffffffffffffffffff', evaluate: async () => { otherTabEvals += 1; return {}; } };

  await cursor.beforeDispatchVisual({ _page: serverPage }, {}, { name: 'click' }, { x: 40, y: 50 });
  const host = dom.documentElement.querySelector(`[data-ouroboros-cursor="${cursor.sessionId}"]`);
  assert.ok(host);
  assert.equal(cursor.hasPainted(clientPage), true, 'client _guid matches server guid');
  assert.equal(cursor.hasPainted(unpaintedOtherTab), false, 'unpainted sibling tab stays unpainted');

  const otherFence = await cursor.clearForCapture(unpaintedOtherTab);
  assert.equal(otherFence.existed, false);
  assert.equal(otherTabEvals, 0, 'unpainted sibling tab pays zero IPC');

  const fence = await cursor.clearForCapture(clientPage);
  assert.equal(fence.existed, true);
  assert.equal(fence.hidden, true);
  assert.equal(host.style.display, 'none', 'cursor must be hidden during capture');
  await fence.restore();
  assert.equal(host.style.display, '', 'cursor must be restored after capture');

  await cursor.resetSession([clientPage], { permanent: true });
});

test('patch hunk 2 places beforeDispatchVisual after onBeforeInputAction and before hitTargetInterceptionHandle, and hunk 4 keeps nothing between beforePerform and action.perform', () => {
  const patchText = fs.readFileSync(path.join(SKILL, 'patches', 'playwright-core@1.65.0-alpha-2026-10-30.patch'), 'utf8');
  const parsed = parseUnifiedDiff(patchText);
  assert.equal(parsed.hunks.length, 15);

  const hunk2Lines = parsed.hunks[1].lines.map((l) => `${l.op}${l.text}`);
  const idxBeforeInput = hunk2Lines.findIndex((l) => l.includes('onBeforeInputAction(progress2'));
  const idxTrialGuard = hunk2Lines.findIndex((l) => l.includes('if (!options.trial && pointerActionHooks?.beforeDispatchVisual)'));
  const idxVisual = hunk2Lines.findIndex((l) => l.includes('beforeDispatchVisual(this, progress2, action, point)'));
  const idxHitTargetDecl = hunk2Lines.findIndex((l) => l.includes('let hitTargetInterceptionHandle;'));
  assert.ok(idxBeforeInput >= 0 && idxTrialGuard > idxBeforeInput, 'beforeDispatchVisual guard must follow onBeforeInputAction');
  assert.equal(idxVisual, idxTrialGuard + 1, 'beforeDispatchVisual call must use progress2 directly inside !options.trial guard');
  assert.ok(idxHitTargetDecl > idxVisual, 'beforeDispatchVisual must run before hitTargetInterceptionHandle setup');

  const hunk4Lines = parsed.hunks[3].lines.map((l) => `${l.op}${l.text}`);
  assert.equal(hunk4Lines.some((l) => l.includes('beforeDispatchVisual')), false, 'beforeDispatchVisual must not sit inside waitForSignalsCreatedBy');
  const idxModifiers = hunk4Lines.findIndex((l) => l.includes('ensureModifiers'));
  const idxBeforePerform = hunk4Lines.findIndex((l) => l.includes('pointerActionHooks.beforePerform'));
  const idxActionPerform = hunk4Lines.findIndex((l) => l.includes('await action.perform(progress3, point);'));
  assert.ok(idxModifiers >= 0 && idxBeforePerform > idxModifiers, 'beforePerform must run after ensureModifiers');
  assert.equal(idxActionPerform, idxBeforePerform + 1, 'nothing may come between beforePerform and action.perform');
});

test('demo_d3_headed disposable Chrome launch args enable --use-mock-keychain and preserve sandbox', () => {
  const profileDir = '/tmp/ouroboros-d3-profile-unit';
  const extensionDir = '/tmp/ouroboros-d3-ext-unit';
  const targetUrl = 'http://127.0.0.1:41234/target.html';
  const connectUrl = 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?mcpRelayUrl=ws://127.0.0.1:41235';
  const ownerUrl = 'http://127.0.0.1:41234/owner.html';

  const headlessArgv = buildChromeLaunchArgs({ profileDir, extensionDir, headless: true, dpr: 2, targetUrl, connectUrl });
  assert.ok(headlessArgv.includes(`--user-data-dir=${profileDir}`));
  assert.ok(headlessArgv.includes('--use-mock-keychain'));
  assert.ok(headlessArgv.includes('--headless=new'));
  assert.ok(headlessArgv.includes('--remote-debugging-port=0'));
  assert.ok(headlessArgv.includes('--force-device-scale-factor=2'));
  assert.ok(!headlessArgv.includes('--no-sandbox'), 'sandbox must stay enabled');
  assert.ok(!headlessArgv.includes('--disable-setuid-sandbox'), 'sandbox must stay enabled');
  assert.deepEqual(headlessArgv.filter((a) => !a.startsWith('--')), ['about:blank']);

  const headedArgv = buildChromeLaunchArgs({ profileDir, extensionDir, headless: false, dpr: 0, targetUrl, connectUrl });
  assert.ok(headedArgv.includes(`--user-data-dir=${profileDir}`));
  assert.ok(headedArgv.includes('--use-mock-keychain'));
  assert.ok(!headedArgv.includes('--headless=new'));
  assert.ok(!headedArgv.includes('--no-sandbox'), 'sandbox must stay enabled');
  assert.ok(!headedArgv.includes('--disable-setuid-sandbox'), 'sandbox must stay enabled');
  assert.deepEqual(headedArgv.filter((a) => !a.startsWith('--')), [targetUrl, connectUrl]);

  const ownerArgv = buildOwnerWindowLaunchArgs({ profileDir, ownerUrl });
  assert.ok(ownerArgv.includes(`--user-data-dir=${profileDir}`), 'owner window shares disposable profile');
  assert.ok(ownerArgv.includes('--use-mock-keychain'));
  assert.ok(ownerArgv.includes('--new-window'));
  assert.ok(!ownerArgv.includes('--no-sandbox'), 'sandbox must stay enabled');
  assert.ok(!ownerArgv.includes('--disable-setuid-sandbox'), 'sandbox must stay enabled');
  assert.deepEqual(ownerArgv.filter((a) => !a.startsWith('--')), [ownerUrl]);
});

test('demo_d3_headed resolveAttachedPageCdpSession resolves existing _mainFrameSession._client without newCDPSession', () => {
  const fakeClient = { send: async () => ({}), on: () => {}, off: () => {} };
  const serverPage = { delegate: { _mainFrameSession: { _client: fakeClient } } };
  let newCdpCalled = false;
  const clientPage = {
    _connection: { toImpl: (p) => (p === clientPage ? serverPage : null) },
    context: () => ({ newCDPSession: async () => { newCdpCalled = true; throw new Error('must not be called'); } }),
  };

  assert.equal(resolveAttachedPageCdpSession(clientPage), fakeClient);
  assert.equal(resolveAttachedPageCdpSession(serverPage), fakeClient);
  assert.equal(newCdpCalled, false);
  assert.throws(() => resolveAttachedPageCdpSession(null), /no attached Playwright page/i);
  assert.throws(() => resolveAttachedPageCdpSession({}), /no existing main-frame CDP session/i);
});

test('demo_d3_headed startAttachedPageScreencast avoids duplicate acks when FrameSession listens, acks otherwise, and cleans up', async () => {
  const { EventEmitter } = await import('node:events');

  // Case 1: existing FrameSession listener already registered -> no duplicate Page.screencastFrameAck.
  const sharedCdp = new EventEmitter();
  const sharedSent = [];
  sharedCdp.send = async (method, params) => {
    sharedSent.push({ method, params });
    return {};
  };
  const frameworkListener = () => {};
  sharedCdp.on('Page.screencastFrame', frameworkListener);

  const session1 = await startAttachedPageScreencast(sharedCdp, null);
  assert.equal(sharedCdp.listenerCount('Page.screencastFrame'), 2);
  sharedCdp.emit('Page.screencastFrame', { data: Buffer.from('abc').toString('base64'), sessionId: 42 });
  await new Promise((r) => setImmediate(r));
  assert.equal(session1.frames.length, 1);
  assert.equal(session1.frames[0].buf.toString('utf8'), 'abc');
  assert.deepEqual(sharedSent, [{ method: 'Page.startScreencast', params: { format: 'png', everyNthFrame: 1 } }]);

  await session1.stop();
  await session1.stop(); // idempotent
  assert.equal(sharedCdp.listenerCount('Page.screencastFrame'), 1, 'demo listener removed while framework listener stays');
  assert.deepEqual(sharedSent.map((c) => c.method), ['Page.startScreencast', 'Page.stopScreencast']);

  // Case 2: standalone session with no prior listener -> sends Page.screencastFrameAck itself.
  const standaloneCdp = new EventEmitter();
  const standaloneSent = [];
  standaloneCdp.send = async (method, params) => {
    standaloneSent.push({ method, params });
    return {};
  };
  const session2 = await startAttachedPageScreencast(standaloneCdp, null);
  standaloneCdp.emit('Page.screencastFrame', { data: Buffer.from('xyz').toString('base64'), sessionId: 7 });
  await new Promise((r) => setImmediate(r));
  await session2.stop();
  assert.equal(standaloneCdp.listenerCount('Page.screencastFrame'), 0);
  assert.deepEqual(standaloneSent, [
    { method: 'Page.startScreencast', params: { format: 'png', everyNthFrame: 1 } },
    { method: 'Page.screencastFrameAck', params: { sessionId: 7 } },
    { method: 'Page.stopScreencast', params: undefined },
  ]);

  // Case 3: Page.startScreencast failure detaches listener before rethrowing.
  const failingCdp = new EventEmitter();
  failingCdp.send = async () => { throw new Error('start failed'); };
  await assert.rejects(() => startAttachedPageScreencast(failingCdp, null), /start failed/);
  assert.equal(failingCdp.listenerCount('Page.screencastFrame'), 0);
});

// Minimal valid 8-bit RGB PNG generator for offline screencast artifact regressions.
function makeSolidRgbPng(width, height, [r, g, b]) {
  const crcTable = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1)
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    crcTable[n] = c >>> 0;
  }
  const crc32 = (buf) => {
    let c = 0xffffffff;
    for (let i = 0; i < buf.length; i += 1)
      c = crcTable[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  };
  const chunk = (type, data) => {
    const typeBuf = Buffer.from(type, 'ascii');
    const lenBuf = Buffer.alloc(4);
    lenBuf.writeUInt32BE(data.length, 0);
    const crcBuf = Buffer.alloc(4);
    crcBuf.writeUInt32BE(crc32(Buffer.concat([typeBuf, data])), 0);
    return Buffer.concat([lenBuf, typeBuf, data, crcBuf]);
  };
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 2; // RGB
  const rowBytes = width * 3 + 1;
  const raw = Buffer.alloc(height * rowBytes);
  for (let y = 0; y < height; y += 1) {
    const off = y * rowBytes;
    raw[off] = 0; // filter None
    for (let x = 0; x < width; x += 1) {
      raw[off + 1 + x * 3] = r;
      raw[off + 2 + x * 3] = g;
      raw[off + 3 + x * 3] = b;
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

test('demo_d3_headed startAttachedPageScreencast retains CDP TimeSinceEpoch metadata separately from receipt time', async () => {
  const { EventEmitter } = await import('node:events');
  const cdp = new EventEmitter();
  cdp.send = async () => ({});
  const session = await startAttachedPageScreencast(cdp, null);

  const epochSec = Date.now() / 1000 - 0.045;
  cdp.emit('Page.screencastFrame', {
    data: Buffer.from('frame-with-ts').toString('base64'),
    metadata: { timestamp: epochSec },
    sessionId: 1,
  });
  cdp.emit('Page.screencastFrame', {
    data: Buffer.from('frame-no-ts').toString('base64'),
    metadata: {},
    sessionId: 2,
  });
  cdp.emit('Page.screencastFrame', {
    data: Buffer.from('frame-bad-ts').toString('base64'),
    metadata: { timestamp: 'not-a-number' },
    sessionId: 3,
  });
  await new Promise((r) => setImmediate(r));
  await session.stop();

  assert.equal(session.frames.length, 3);
  assert.equal(session.frames[0].hasMetadataTimestamp, true);
  assert.equal(session.frames[0].rendererTimestampSec, epochSec);
  assert.equal(session.frames[0].rendererTimestampMs, epochSec * 1000);
  assert.equal(typeof session.frames[0].receivedAt, 'number');

  assert.equal(session.frames[1].hasMetadataTimestamp, false);
  assert.equal(session.frames[1].rendererTimestampSec, null);
  assert.equal(session.frames[1].rendererTimestampMs, null);

  assert.equal(session.frames[2].hasMetadataTimestamp, true);
  assert.equal(session.frames[2].rendererTimestampSec, null);
  assert.equal(session.frames[2].rendererTimestampMs, null);
});

test('demo_d3_headed classifyScreencastFrameTiming enforces CDP TimeSinceEpoch sanity checks and unknown handling', () => {
  const pointerDownAt = 1_796_842_729_001;

  // Buffered transport: renderer swapped 46 ms before pointerdown, Node received 41 ms after pointerdown.
  const buffered = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 46) / 1000 },
    { pointerDownAt },
  );
  assert.equal(buffered.status, 'ok');
  assert.equal(buffered.beforePointerDown, true);
  assert.equal(buffered.receivedBeforePointerDown, false);
  assert.equal(buffered.deliveryLagMs, 87);
  assert.equal(buffered.deltaFromPointerDownMs, -46);

  // Equal millisecond timestamp (rendererTimestampMs === pointerDownAt) is NOT proof strictly before input.
  const equalBoundary = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: pointerDownAt / 1000 },
    { pointerDownAt },
  );
  assert.equal(equalBoundary.status, 'ok');
  assert.equal(equalBoundary.beforePointerDown, false);
  assert.equal(equalBoundary.deltaFromPointerDownMs, 0);

  // Real late paint: renderer swapped 19 ms after pointerdown -> must remain false.
  const latePaint = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt + 19) / 1000 },
    { pointerDownAt },
  );
  assert.equal(latePaint.status, 'ok');
  assert.equal(latePaint.beforePointerDown, false);
  assert.equal(latePaint.deltaFromPointerDownMs, 19);

  // Sub-millisecond float vs integer Date.now() truncation (-0.8 ms ahead of receipt) is tolerated.
  const subMsJitter = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt - 10, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 9.2) / 1000 },
    { pointerDownAt },
  );
  assert.equal(subMsJitter.status, 'ok');
  assert.equal(subMsJitter.beforePointerDown, true);

  // Missing metadata timestamp -> unknown (null), even when receivedAt < pointerDownAt.
  const missing = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt - 50, hasMetadataTimestamp: false, rendererTimestampSec: null, rendererTimestampMs: null },
    { pointerDownAt },
  );
  assert.equal(missing.status, 'missing');
  assert.equal(missing.beforePointerDown, null);
  assert.equal(missing.receivedBeforePointerDown, true);

  // Invalid metadata timestamp -> unknown (null).
  const invalid = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt - 50, hasMetadataTimestamp: true, rendererTimestampSec: null, rendererTimestampMs: null },
    { pointerDownAt },
  );
  assert.equal(invalid.status, 'invalid');
  assert.equal(invalid.beforePointerDown, null);

  // Monotonic uptime seconds (not Unix TimeSinceEpoch) -> epoch_out_of_range -> unknown (null).
  const monotonic = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt, hasMetadataTimestamp: true, rendererTimestampSec: 4321.5 },
    { pointerDownAt },
  );
  assert.equal(monotonic.status, 'epoch_out_of_range');
  assert.equal(monotonic.beforePointerDown, null);

  // Milliseconds mistakenly sent as seconds -> epoch_out_of_range -> unknown (null).
  const wrongUnit = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt, hasMetadataTimestamp: true, rendererTimestampSec: pointerDownAt },
    { pointerDownAt },
  );
  assert.equal(wrongUnit.status, 'epoch_out_of_range');
  assert.equal(wrongUnit.beforePointerDown, null);

  // Renderer timestamp far ahead of Node receipt -> ahead_of_receipt -> unknown (null).
  const futureSkew = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt + 10_000) / 1000 },
    { pointerDownAt },
  );
  assert.equal(futureSkew.status, 'ahead_of_receipt');
  assert.equal(futureSkew.beforePointerDown, null);

  // Renderer timestamp far behind Node receipt -> lag_exceeds_window -> unknown (null).
  const staleLag = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 120_000) / 1000 },
    { pointerDownAt },
  );
  assert.equal(staleLag.status, 'lag_exceeds_window');
  assert.equal(staleLag.beforePointerDown, null);

  // Missing pointerDownAt -> beforePointerDown is null (unknown) even if renderer timestamp is valid.
  const noPointerDown = classifyScreencastFrameTiming(
    { receivedAt: pointerDownAt, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 20) / 1000 },
    { pointerDownAt: null },
  );
  assert.equal(noPointerDown.status, 'ok');
  assert.equal(noPointerDown.beforePointerDown, null);
});

test('demo_d3_headed writeScreencastArtifacts distinguishes buffered transport delivery from real late paint and unknown timestamps', () => {
  const tmpBase = fs.mkdtempSync(path.join(os.tmpdir(), 'ouroboros-d3-timing-unit-'));
  const blankPng = makeSolidRgbPng(32, 32, [250, 251, 252]);
  const crimsonPng = makeSolidRgbPng(32, 32, [211, 45, 67]); // #d32d43
  const pointerDownAt = 1_796_842_729_001;
  const dispatchPoint = { x: 8, y: 8 };
  const viewportInfo = { width: 32, height: 32 };

  try {
    // 1. Buffered transport (like r6): crimson frames swapped BEFORE pointerDownAt, delivered in a 2 ms burst 41 ms AFTER.
    const bufferedDir = path.join(tmpBase, 'buffered');
    const bufferedRes = writeScreencastArtifacts(bufferedDir, [
      { receivedAt: pointerDownAt - 200, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 210) / 1000, buf: blankPng },
      { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 45) / 1000, buf: crimsonPng },
      { receivedAt: pointerDownAt + 42, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 18) / 1000, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.equal(bufferedRes.preFrameCount, 3);
    assert.equal(bufferedRes.unknownTimingCount, 0);
    assert.ok(bufferedRes.bestPreCount >= 20, `expected crimson pixels >= 20, got ${bufferedRes.bestPreCount}`);
    assert.ok(bufferedRes.bestPreFile?.endsWith('frame-0001.png'));
    assert.equal(bufferedRes.timingSummary.receivedBeforePointerDownCount, 1);
    assert.equal(bufferedRes.timingSummary.maxDeliveryLagMs, 86);
    const bufferedManifest = JSON.parse(fs.readFileSync(bufferedRes.manifestPath, 'utf8'));
    assert.equal(bufferedManifest.frames[1].beforePointerDown, true);
    assert.equal(bufferedManifest.frames[1].receivedBeforePointerDown, false);
    assert.equal(bufferedManifest.frames[1].deliveryLagMs, 86);

    // 2. Equal-millisecond boundary: crimson frame with rendererTimestampMs === pointerDownAt must NOT count as beforePointerDown.
    const equalDir = path.join(tmpBase, 'equal-boundary');
    const equalRes = writeScreencastArtifacts(equalDir, [
      { receivedAt: pointerDownAt - 200, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 210) / 1000, buf: blankPng },
      { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: pointerDownAt / 1000, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.equal(equalRes.preFrameCount, 1);
    assert.equal(equalRes.bestPreCount, 0);
    assert.equal(equalRes.bestPreFile, null);
    const equalManifest = JSON.parse(fs.readFileSync(equalRes.manifestPath, 'utf8'));
    assert.equal(equalManifest.frames[1].beforePointerDown, false);
    assert.equal(equalManifest.frames[1].deltaFromPointerDownMs, 0);

    // 3. Real late paint: crimson frames swapped AFTER pointerDownAt -> bestPreCount stays 0 (must not pass).
    const lateDir = path.join(tmpBase, 'late-paint');
    const lateRes = writeScreencastArtifacts(lateDir, [
      { receivedAt: pointerDownAt - 200, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 210) / 1000, buf: blankPng },
      { receivedAt: pointerDownAt + 41, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt + 15) / 1000, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.equal(lateRes.preFrameCount, 1);
    assert.equal(lateRes.bestPreCount, 0);
    assert.equal(lateRes.bestPreFile, null);
    const lateManifest = JSON.parse(fs.readFileSync(lateRes.manifestPath, 'utf8'));
    assert.equal(lateManifest.frames[1].beforePointerDown, false);
    assert.equal(lateManifest.frames[1].deltaFromPointerDownMs, 15);

    // 4. Missing / insane renderer timestamps on crimson frames -> treated as unknown (null), never passes even if receivedAt < pointerDownAt.
    const unknownDir = path.join(tmpBase, 'unknown');
    const unknownRes = writeScreencastArtifacts(unknownDir, [
      { receivedAt: pointerDownAt - 50, hasMetadataTimestamp: false, rendererTimestampSec: null, rendererTimestampMs: null, buf: crimsonPng },
      { receivedAt: pointerDownAt - 30, hasMetadataTimestamp: true, rendererTimestampSec: 1234.5, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.equal(unknownRes.preFrameCount, 0);
    assert.equal(unknownRes.unknownTimingCount, 2);
    assert.equal(unknownRes.bestPreCount, 0);
    assert.equal(unknownRes.bestPreFile, null);
    assert.equal(unknownRes.timingSummary.missingOrInvalidRendererTimestamps, 2);
    const unknownManifest = JSON.parse(fs.readFileSync(unknownRes.manifestPath, 'utf8'));
    assert.equal(unknownManifest.frames[0].beforePointerDown, null);
    assert.equal(unknownManifest.frames[0].rendererTimestampStatus, 'missing');
    assert.equal(unknownManifest.frames[1].beforePointerDown, null);
    assert.equal(unknownManifest.frames[1].rendererTimestampStatus, 'epoch_out_of_range');

    // 5. Representative pre-pointerdown selection: exposes the earliest frame with >= 20 crimson pixels and
    // beforePointerDown === true (-25 ms) as representative, alongside the raw maximal-count pre-frame (-3.9 ms)
    // and all frames/timestamps, without claiming a magic clock-skew margin.
    const smallCrimsonPng = makeSolidRgbPng(8, 8, [211, 45, 67]); // 64 crimson pixels (>= 20, fewer than 32x32=1024)
    const earliestDir = path.join(tmpBase, 'earliest');
    const earliestRes = writeScreencastArtifacts(earliestDir, [
      { receivedAt: pointerDownAt - 200, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 210) / 1000, buf: blankPng },
      { receivedAt: pointerDownAt + 20, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 25) / 1000, buf: smallCrimsonPng },
      { receivedAt: pointerDownAt + 25, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 3.9) / 1000, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.equal(earliestRes.preFrameCount, 3);
    assert.ok(earliestRes.bestPreFile?.endsWith('frame-0001.png'), 'representative must be the earliest >= 20 crimson pre-frame (-25 ms)');
    assert.equal(earliestRes.bestPreDeltaMs, -25);
    assert.equal(earliestRes.earliestPreFile, earliestRes.bestPreFile);
    assert.equal(earliestRes.earliestPreDeltaMs, -25);
    assert.ok(earliestRes.earliestPreCount >= 20);
    assert.ok(earliestRes.rawBestPreFile?.endsWith('frame-0002.png'), 'raw maximal-count pre-frame is preserved separately');
    assert.equal(earliestRes.rawBestPreDeltaMs, -3.9);
    assert.ok(earliestRes.rawBestPreCount > earliestRes.earliestPreCount);
    assert.equal(earliestRes.timingSummary.clockSynchronizationAsserted, false);
    assert.equal('prePointerDownMarginMs' in earliestRes.timingSummary, false);

    // 6. Near-boundary frame only at -3.9 ms: no invented margin gate drops it, but unsynchronized clocks
    // and near-boundary uncertainty are explicitly disclosed so the parent inspects earlier actual frames/counter.
    const nearBoundaryDir = path.join(tmpBase, 'near-boundary');
    const nearBoundaryRes = writeScreencastArtifacts(nearBoundaryDir, [
      { receivedAt: pointerDownAt - 200, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 210) / 1000, buf: blankPng },
      { receivedAt: pointerDownAt + 25, hasMetadataTimestamp: true, rendererTimestampSec: (pointerDownAt - 3.9) / 1000, buf: crimsonPng },
    ], { pointerDownAt, dispatchPoint, viewportInfo });
    assert.ok(nearBoundaryRes.bestPreCount >= 20);
    assert.ok(nearBoundaryRes.bestPreFile?.endsWith('frame-0001.png'));
    assert.equal(nearBoundaryRes.bestPreDeltaMs, -3.9);
    assert.ok(nearBoundaryRes.rawBestPreFile?.endsWith('frame-0001.png'));
    assert.equal(nearBoundaryRes.rawBestPreDeltaMs, -3.9);
    assert.equal(nearBoundaryRes.timingSummary.clockSynchronizationAsserted, false);
    const nearBoundaryManifest = JSON.parse(fs.readFileSync(nearBoundaryRes.manifestPath, 'utf8'));
    assert.match(nearBoundaryManifest.timestampClock.clockNote, /not asserted to be synchronized/i);
    assert.match(nearBoundaryManifest.timestampClock.clockNote, /near-boundary/i);
  } finally {
    fs.rmSync(tmpBase, { recursive: true, force: true });
  }
});

test('demo_d3_headed readExtensionManifest formats actual version dynamically without hard-coding 0.6.0', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ouroboros-d3-ext-ver-'));
  try {
    fs.writeFileSync(path.join(tmpDir, 'manifest.json'), JSON.stringify({ name: 'Playwright Extension', version: '0.7.1', manifest_version: 3 }));
    const info = readExtensionManifest(tmpDir);
    assert.equal(info.ok, true);
    assert.equal(info.version, '0.7.1');
    assert.equal(info.versionMatchesPins, false);
    assert.match(info.note, /0\.7\.1 consumer behavior/);
    assert.doesNotMatch(info.note, /0\.6\.0/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('demo_d3_headed countLeftoverCursorHostsInPages reports honest checked/allObserved status and per-page errors', async () => {
  const cleanDom = createFakeDom({ visibilityState: 'visible' });
  const dirtyDom = createFakeDom({ visibilityState: 'visible' });
  const host = dirtyDom.document.createElement('div');
  host.setAttribute('data-ouroboros-cursor', 'stale-session');
  dirtyDom.documentElement.appendChild(host);
  // Minimal querySelectorAll shim on fake documentElement.
  const addQsa = (dom) => {
    dom.documentElement.querySelectorAll = (sel) => (sel === '[data-ouroboros-cursor]'
      ? dom.documentElement.children.filter((c) => c.getAttribute('data-ouroboros-cursor') !== null)
      : []);
  };
  addQsa(cleanDom);
  addQsa(dirtyDom);

  const cleanPage = { url: () => 'http://127.0.0.1/clean', evaluate: (fn) => cleanDom.run(fn) };
  const dirtyPage = { url: () => 'http://127.0.0.1/dirty', evaluate: (fn) => dirtyDom.run(fn) };
  const failingPage = { url: () => 'http://127.0.0.1/failing', evaluate: async () => { throw new Error('target closed'); } };
  const nonNumericPage = { url: () => 'http://127.0.0.1/invalid', evaluate: async () => 'not-a-number' };
  const nullCountPage = { url: () => 'http://127.0.0.1/null', evaluate: async () => null };
  const negativeCountPage = { url: () => 'http://127.0.0.1/neg', evaluate: async () => -1 };

  // Zero pages must NOT report checked: true.
  const resEmpty = await countLeftoverCursorHostsInPages([]);
  assert.equal(resEmpty.checked, false);
  assert.equal(resEmpty.allObserved, false);
  assert.equal(resEmpty.pageCount, 0);
  assert.equal(resEmpty.observedPages, 0);
  assert.equal(resEmpty.failedPages, 0);
  assert.equal(resEmpty.leftoverHosts, null);
  assert.equal(resEmpty.reason, 'no_pages_observed');

  const resClean = await countLeftoverCursorHostsInPages([cleanPage]);
  assert.equal(resClean.checked, true);
  assert.equal(resClean.allObserved, true);
  assert.equal(resClean.pageCount, 1);
  assert.equal(resClean.observedPages, 1);
  assert.equal(resClean.failedPages, 0);
  assert.equal(resClean.leftoverHosts, 0);
  assert.equal(resClean.reason, 'ok');

  const resDirty = await countLeftoverCursorHostsInPages([cleanPage, dirtyPage]);
  assert.equal(resDirty.checked, true);
  assert.equal(resDirty.allObserved, true);
  assert.equal(resDirty.pageCount, 2);
  assert.equal(resDirty.observedPages, 2);
  assert.equal(resDirty.failedPages, 0);
  assert.equal(resDirty.leftoverHosts, 1);

  // Failed evaluate must NOT report checked: true and must preserve per-page error.
  const resFailed = await countLeftoverCursorHostsInPages([cleanPage, failingPage]);
  assert.equal(resFailed.checked, false);
  assert.equal(resFailed.allObserved, false);
  assert.equal(resFailed.pageCount, 2);
  assert.equal(resFailed.observedPages, 1);
  assert.equal(resFailed.failedPages, 1);
  assert.equal(resFailed.leftoverHosts, null);
  assert.equal(resFailed.observedLeftoverHosts, 0);
  assert.equal(resFailed.reason, 'partial_or_failed_page_evaluation');
  assert.equal(resFailed.perPage[1].ok, false);
  assert.equal(resFailed.perPage[1].count, null);
  assert.match(resFailed.perPage[1].error, /target closed/);

  // Non-numeric / null / negative counts must NOT be coerced to 0 or report checked: true.
  const resInvalid = await countLeftoverCursorHostsInPages([nonNumericPage, nullCountPage, negativeCountPage]);
  assert.equal(resInvalid.checked, false);
  assert.equal(resInvalid.allObserved, false);
  assert.equal(resInvalid.pageCount, 3);
  assert.equal(resInvalid.observedPages, 0);
  assert.equal(resInvalid.failedPages, 3);
  assert.equal(resInvalid.leftoverHosts, null);
  assert.equal(resInvalid.reason, 'partial_or_failed_page_evaluation');
  for (const entry of resInvalid.perPage) {
    assert.equal(entry.ok, false);
    assert.equal(entry.count, null);
    assert.match(entry.error, /invalid_cursor_host_count/);
  }
});

test('demo_d3_headed --auto-approve launch args, CLI flag parsing, and approved-ready metadata contract', () => {
  const profileDir = '/tmp/ouroboros-d3-auto-profile';
  const extensionDir = '/tmp/ouroboros-d3-auto-ext';
  const targetUrl = 'http://127.0.0.1:41234/target.html';
  const connectUrl = 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?mcpRelayUrl=ws://127.0.0.1:41235';

  const autoArgv = buildChromeLaunchArgs({ profileDir, extensionDir, headless: false, autoApprove: true, dpr: 0, targetUrl, connectUrl });
  assert.ok(autoArgv.includes('--use-mock-keychain'));
  assert.ok(autoArgv.includes('--remote-debugging-port=0'));
  assert.ok(!autoArgv.includes('--headless=new'), 'auto-approve headed mode must NOT pass --headless=new');
  assert.ok(!autoArgv.includes('--no-sandbox'), 'sandbox must stay enabled');
  assert.ok(autoArgv.includes(`--window-position=${WINDOW_B_PLANNED_RECT.x},${WINDOW_B_PLANNED_RECT.y}`));
  assert.ok(autoArgv.includes(`--window-size=${WINDOW_B_PLANNED_RECT.width},${WINDOW_B_PLANNED_RECT.height}`));
  assert.deepEqual(autoArgv.filter((a) => !a.startsWith('--')), ['about:blank']);

  const parsed = parseArgs([
    'node', 'demo_d3_headed.mjs',
    '--auto-approve',
    '--demo-clicks', '99',
    '--demo-click-gap-ms', '9999',
    '--ready-file', '/tmp/ready.trigger',
    '--recording-done-file', '/tmp/rec-done.trigger',
    '--recording-done-timeout-ms', '999999',
  ]);
  assert.equal(parsed.autoApprove, true);
  assert.equal(parsed.headless, false);
  assert.equal(parsed.demoClicks, 6, 'demoClicks clamped to max 6');
  assert.equal(parsed.demoClickGapMs, 1500, 'demoClickGapMs clamped to max 1500');
  assert.equal(parsed.readyFile, '/tmp/ready.trigger');
  assert.equal(parsed.recordingDoneFile, '/tmp/rec-done.trigger');
  assert.equal(parsed.recordingDoneTimeoutMs, 60_000, 'recordingDoneTimeoutMs clamped to max 60s');

  const meta = buildApprovedReadyMetadata({
    chromePid: 42424,
    outDir: '/tmp/out',
    readyFile: '/tmp/ready.trigger',
    recordingDoneFile: '/tmp/rec-done.trigger',
    targetUrl,
    autoApprove: true,
  });
  assert.equal(meta.chromePid, 42424);
  assert.deepEqual(meta.plannedWindowRect, WINDOW_B_PLANNED_RECT);
  assert.equal(meta.plannedWindowRectString, '540,80,820,680');
  assert.equal(meta.geometryVerifiedAtOs, false, 'must not claim OS-verified geometry');
  assert.equal(meta.actionsStarted, false);
  assert.equal(meta.autoApprove, true);
  assert.equal(meta.readyFile, '/tmp/ready.trigger');
  assert.equal(meta.recordingDoneFile, '/tmp/rec-done.trigger');

  // Auto-approve mode must NEVER pass owner human-typing canary even if expectedOwnerText is supplied.
  const ownerEval = evaluateOwnerNonInterference({
    expectedOwnerText: 'some canary',
    telemetryComplete: true,
    ownerValue: 'some canary',
    keysDuringAgent: 10,
    blursDuringAgent: 0,
    headless: false,
    autoApprove: true,
  });
  assert.equal(ownerEval.passed, false);
  assert.equal(ownerEval.verified, false);
  assert.equal(ownerEval.reason, 'auto_approve_demo_has_no_owner_typing_canary');
});

test('demo_d3_headed runVisibleDemoClickSequence asserts isError, unconfirmed, and exact +1 counter increment per click', async () => {
  const targets = [
    { element: 'Increment Counter', ref: 'e1', counterKey: 'count' },
    { element: 'Animated Target', ref: 'e2', counterKey: 'movingCount' },
  ];

  // 1. Passing 4-click demo (3 repeat clicks after Step 1): alternates targets and increments by +1 each time.
  const counts = { count: 1, movingCount: 1 };
  const calls = [];
  const passRes = await runVisibleDemoClickSequence({
    callTool: async (name, args) => {
      calls.push({ name, args });
      if (args.target === 'e1') counts.count += 1;
      if (args.target === 'e2') counts.movingCount += 1;
      return { isError: false, content: [{ type: 'text', text: 'clicked' }] };
    },
    readCounts: async () => ({ ...counts }),
    visualMark: () => 10,
    visualsSince: (m) => [{ mark: m, status: 'ok' }],
    targets,
    totalClicks: 4,
    gapMs: 0,
  });
  assert.equal(passRes.passed, true);
  assert.equal(passRes.repeatClicksExecuted, 3);
  assert.equal(passRes.expectedRepeatClicks, 3);
  assert.deepEqual(passRes.initialCounts, { count: 1, movingCount: 1 });
  assert.deepEqual(passRes.finalCounts, { count: 3, movingCount: 2 });
  assert.equal(calls.length, 3);
  assert.ok(passRes.steps.every((s) => s.passed && !s.isError && !s.unconfirmed && s.delta === 1));

  // 2. Fails when counter does not increment (silent no-op click).
  const stuckCounts = { count: 1, movingCount: 1 };
  const stuckRes = await runVisibleDemoClickSequence({
    callTool: async () => ({ isError: false, content: [{ type: 'text', text: 'clicked' }] }),
    readCounts: async () => ({ ...stuckCounts }),
    targets,
    totalClicks: 3,
    gapMs: 0,
  });
  assert.equal(stuckRes.passed, false);
  assert.equal(stuckRes.steps[0].delta, 0);
  assert.equal(stuckRes.steps[0].incremented, false);
  assert.equal(stuckRes.steps[0].passed, false);

  // 3. Fails when tool returns BROWSER_INPUT_UNCONFIRMED even if counter incremented.
  const unconfCounts = { count: 1, movingCount: 1 };
  const unconfRes = await runVisibleDemoClickSequence({
    callTool: async (_name, args) => {
      if (args.target === 'e1') unconfCounts.count += 1;
      return { isError: false, content: [{ type: 'text', text: 'BROWSER_INPUT_UNCONFIRMED: retry' }] };
    },
    readCounts: async () => ({ ...unconfCounts }),
    targets,
    totalClicks: 2,
    gapMs: 0,
  });
  assert.equal(unconfRes.passed, false);
  assert.equal(unconfRes.steps[0].unconfirmed, true);
  assert.equal(unconfRes.steps[0].passed, false);

  // 4. Fails when tool returns isError: true.
  const errRes = await runVisibleDemoClickSequence({
    callTool: async () => ({ isError: true, content: [{ type: 'text', text: 'boom' }] }),
    readCounts: async () => ({ count: 1, movingCount: 1 }),
    targets,
    totalClicks: 2,
    gapMs: 0,
  });
  assert.equal(errRes.passed, false);
  assert.equal(errRes.steps[0].isError, true);
  assert.equal(errRes.steps[0].passed, false);

  // 5. Fails when no valid targets are available.
  const noTargetsRes = await runVisibleDemoClickSequence({
    callTool: async () => ({ isError: false, content: [] }),
    readCounts: async () => ({ count: 1, movingCount: 1 }),
    targets: [],
    totalClicks: 3,
    gapMs: 0,
  });
  assert.equal(noTargetsRes.passed, false);
  assert.equal(noTargetsRes.targetsAvailable, false);
});

test('demo_d3_headed waitForRecordingFinishedGate respects marker, timeout, abort, and chrome exit cleanly', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ouroboros-d3-recgate-'));
  try {
    // 1. Not configured -> immediate return.
    const unconf = await waitForRecordingFinishedGate({ markerFile: '' });
    assert.equal(unconf.configured, false);
    assert.equal(unconf.reason, 'not_configured');

    // 2. Marker appears asynchronously -> wakes and returns marker_seen.
    const markerAsync = path.join(tmpDir, 'done-async.trigger');
    setTimeout(() => { fs.writeFileSync(markerAsync, 'ok'); }, 35);
    const seen = await waitForRecordingFinishedGate({ markerFile: markerAsync, timeoutMs: 2000, pollMs: 15 });
    assert.equal(seen.configured, true);
    assert.equal(seen.reason, 'marker_seen');
    assert.equal(seen.markerFile, markerAsync);

    // 3. Bounded timeout -> exits cleanly without hanging.
    const markerMissing = path.join(tmpDir, 'never-created.trigger');
    const timedOut = await waitForRecordingFinishedGate({ markerFile: markerMissing, timeoutMs: 60, pollMs: 15 });
    assert.equal(timedOut.configured, true);
    assert.equal(timedOut.reason, 'timeout');

    // 4. Signal abort -> wakes immediately.
    const ac = new AbortController();
    setTimeout(() => ac.abort(new Error('budget')), 25);
    const aborted = await waitForRecordingFinishedGate({ markerFile: markerMissing, timeoutMs: 5000, signal: ac.signal, pollMs: 50 });
    assert.equal(aborted.configured, true);
    assert.equal(aborted.reason, 'aborted');

    // 5. Chrome exit -> wakes immediately.
    const exitListeners = [];
    const fakeChromeDiag = {
      exited: false,
      spawnError: null,
      onExit(fn) { exitListeners.push(fn); return () => {}; },
    };
    setTimeout(() => {
      fakeChromeDiag.exited = true;
      for (const fn of exitListeners.splice(0)) fn();
    }, 25);
    const exited = await waitForRecordingFinishedGate({ markerFile: markerMissing, timeoutMs: 5000, chromeDiag: fakeChromeDiag, pollMs: 50 });
    assert.equal(exited.configured, true);
    assert.equal(exited.reason, 'chrome_exited');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('demo_d3_headed finalizeRecordingHoldBeforeTeardown runs on post-READY errors, bounds timeout by remaining budget, and skips pre-READY waits', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ouroboros-d3-hold-'));
  try {
    // 1. Error AFTER READY: publishes actions-finished.json with error AND waits on bounded gate before teardown.
    const postReadyMarker = path.join(tmpDir, 'rec-done-post-err.trigger');
    const postReadyOut = path.join(tmpDir, 'post-ready');
    fs.mkdirSync(postReadyOut, { recursive: true });
    setTimeout(() => { fs.writeFileSync(postReadyMarker, 'done'); }, 30);
    const postErr = await finalizeRecordingHoldBeforeTeardown({
      headless: false,
      outDir: postReadyOut,
      chromePid: 55112,
      approvedReadyPublished: true,
      error: 'Error: Step 4 moving_click failed',
      timedOut: false,
      recordingDoneFile: postReadyMarker,
      recordingDoneTimeoutMs: 30_000,
      remainingActiveMs: 12_000,
      disconnectCleanup: { checked: false, reason: 'not_reached' },
    });
    assert.equal(postErr.recordingFinishedGate.configured, true);
    assert.equal(postErr.recordingFinishedGate.reason, 'marker_seen');
    const writtenPost = JSON.parse(fs.readFileSync(path.join(postReadyOut, 'actions-finished.json'), 'utf8'));
    assert.equal(writtenPost.chromePid, 55112);
    assert.equal(writtenPost.approvedReadyPublished, true);
    assert.equal(writtenPost.error, 'Error: Step 4 moving_click failed');
    assert.equal(writtenPost.effectiveHoldTimeoutMs, 12_000, 'bounded by remaining active run budget');
    assert.match(writtenPost.holdNote, /stop its OS recorder promptly/i);

    // 2. Error BEFORE READY: writes actions-finished.json with error, does NOT block on recordingDoneFile.
    const preReadyOut = path.join(tmpDir, 'pre-ready');
    fs.mkdirSync(preReadyOut, { recursive: true });
    let gateCalled = false;
    const preErr = await finalizeRecordingHoldBeforeTeardown({
      headless: false,
      outDir: preReadyOut,
      chromePid: 55113,
      approvedReadyPublished: false,
      error: 'Error: extension approval failed',
      recordingDoneFile: path.join(tmpDir, 'never-created.trigger'),
      recordingDoneTimeoutMs: 30_000,
      remainingActiveMs: 30_000,
      waitGate: async () => { gateCalled = true; return { configured: true, waitedMs: 0, reason: 'unexpected' }; },
    });
    assert.equal(gateCalled, false, 'must not block waiting for recording when approved-ready.json was never published');
    assert.equal(preErr.recordingFinishedGate.reason, 'not_ready_for_recording');
    const writtenPre = JSON.parse(fs.readFileSync(path.join(preReadyOut, 'actions-finished.json'), 'utf8'));
    assert.equal(writtenPre.approvedReadyPublished, false);
    assert.equal(writtenPre.error, 'Error: extension approval failed');

    // 3. Aborted signal: exits hold immediately so teardown stays responsive to total run bound / panic.
    const ac = new AbortController();
    ac.abort(new Error('D3 active budget exceeded'));
    const abortedOut = path.join(tmpDir, 'aborted');
    fs.mkdirSync(abortedOut, { recursive: true });
    const abortRes = await finalizeRecordingHoldBeforeTeardown({
      headless: false,
      outDir: abortedOut,
      chromePid: 55114,
      approvedReadyPublished: true,
      error: 'Error: D3 active budget exceeded',
      timedOut: true,
      recordingDoneFile: path.join(tmpDir, 'never-created.trigger'),
      recordingDoneTimeoutMs: 30_000,
      remainingActiveMs: 0,
      signal: ac.signal,
    });
    assert.equal(abortRes.recordingFinishedGate.reason, 'aborted');
    assert.equal(abortRes.actionsFinishedMeta.timedOut, true);
    assert.equal(abortRes.actionsFinishedMeta.effectiveHoldTimeoutMs, 0);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('demo_d3_headed source invariants: no duplicate preflight block in main() and recording hold placed once in finally before Chrome teardown', () => {
  const src = fs.readFileSync(path.join(path.dirname(new URL(import.meta.url).pathname), 'demo_d3_headed.mjs'), 'utf8');
  const mainIdx = src.indexOf('async function main()');
  assert.ok(mainIdx > 0, 'main() must exist');
  const beforeMain = src.slice(0, mainIdx);
  const mainBody = src.slice(mainIdx);

  // 1. autoApproveArgv preflight check exists exactly once, inside validateDemoContract (before main), never in main().
  assert.equal((src.match(/const autoApproveArgv\s*=/g) || []).length, 1, 'autoApproveArgv must be declared once (in validateDemoContract only)');
  assert.ok(beforeMain.includes('const autoApproveArgv ='), 'autoApproveArgv must live in validateDemoContract');
  assert.equal(mainBody.includes('autoApproveArgv'), false, 'main() must not contain duplicate autoApproveArgv preflight code');
  assert.equal(mainBody.includes('problems.push'), false, 'main() must not reference undefined problems.push');

  // 2. Recording hold runs once in finally BEFORE stopProcessCleanly(chromeProc, ...), not duplicated in try.
  const finallyIdx = mainBody.indexOf('} finally {');
  assert.ok(finallyIdx > 0, 'main() must have a finally block');
  const tryBody = mainBody.slice(0, finallyIdx);
  const finallyBody = mainBody.slice(finallyIdx);

  assert.equal(tryBody.includes('waitForRecordingFinishedGate'), false, 'try block must not duplicate recording gate');
  assert.equal(tryBody.includes('actions-finished.json'), false, 'try block must not duplicate actions-finished.json');
  assert.equal(tryBody.includes('finalizeRecordingHoldBeforeTeardown'), false, 'try block must not call finalizeRecordingHoldBeforeTeardown');

  const holdIdx = finallyBody.indexOf('finalizeRecordingHoldBeforeTeardown(');
  const chromeStopIdx = finallyBody.indexOf('stopProcessCleanly(chromeProc');
  assert.ok(holdIdx > 0, 'finally block must call finalizeRecordingHoldBeforeTeardown');
  assert.ok(chromeStopIdx > holdIdx, 'finalizeRecordingHoldBeforeTeardown must run BEFORE stopProcessCleanly(chromeProc)');
});
