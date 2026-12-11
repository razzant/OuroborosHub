// Unit tests for AgentHighlight and its page-side ring renderer (no browser).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import Module from 'node:module';
import vm from 'node:vm';
import { EventEmitter } from 'node:events';
import { SKILL, NODE_MODULES, requirePinnedInstall, scratchDir } from './helpers/env.mjs';
import { applyUnifiedDiff } from '../../skills/chrome_browser/lib/patch.mjs';
import { PINS } from '../../skills/chrome_browser/lib/pinned.mjs';
import {
  AgentHighlight,
  HIGHLIGHT_FADE_MS,
  HIGHLIGHT_HOLD_MS,
  HIGHLIGHT_TTL_MS,
  HIGHLIGHTED_ACTIONS,
  captureNote,
  clickHighlightConfigPath,
  hideHighlightInPage,
  parseHighlightEnv,
  readClickHighlightPreference,
  showHighlightInPage,
  writeClickHighlightPreference,
} from '../../skills/chrome_browser/lib/highlight.mjs';

requirePinnedInstall();

// Compile page-side functions in a shared VM realm (like one frame's utility world) so any stray
// closure reference throws immediately while show/hide share the realm's globalThis.__obClickRing.
function compilePageRealm(sandboxExtras = {}) {
  const ctx = vm.createContext({ ...sandboxExtras });
  return {
    compile: (fn) => vm.runInContext(`(${fn.toString()})`, ctx),
  };
}
const plain = (v) => (v && typeof v === 'object' ? JSON.parse(JSON.stringify(v)) : v);

// CSS cascade (css-cascade-5 6.1): an !important declaration beats a Web Animation, a normal one does not. Every property
// the ring's animation drives must therefore have no !important inline declaration, itself or through `all`.
function assertAnimationWins(ring) {
  const animated = new Set(ring.animations.flatMap((anim) => anim.keyframes.flatMap((frame) => Object.keys(frame).filter((key) => key !== 'offset' && key !== 'easing'))));
  assert.ok(animated.has('opacity'), 'the fade is animated');
  for (const prop of [...animated, 'all'])
    assert.notEqual(ring.styles.get(prop)?.priority, 'important', `${prop} must not be !important on the ring, or the animation is overridden`);
}

// Minimal synthetic DOM that implements the exact CSSOM/popover/ShadowRoot/Web Animations/rAF/timer
// surfaces showHighlightInPage and hideHighlightInPage use.
function createFakeDom({
  visibilityState = 'visible',
  innerWidth = 508,
  innerHeight = 700,
  htmlZoom = 1,
  reducedMotion = false,
  nonHtml = false,
  noPopover = false,
  popoverThrows = false,
  shadowThrows = false,
  tamperWindowTimers = false,
} = {}) {
  class FakeHTMLElement {
    constructor(tagName) {
      this.nodeType = 1;
      this.tagName = tagName.toUpperCase();
      this.nodeName = this.tagName;
      this.attrs = new Map();
      this.styles = new Map();
      this.children = [];
      this.parentNode = null;
      this.isConnected = false;
      this.currentCSSZoom = htmlZoom;
      this.popoverOpen = false;
      this.animations = [];
      this.shadowRoot = null; // stays null for closed shadow DOM, as in the DOM spec
      this._closedShadow = null;
      this._rect = { left: 150, top: 200, right: 390, bottom: 290, width: 240, height: 90 };
      this._computedStyle = {
        borderTopLeftRadius: '8px',
        borderTopRightRadius: '8px',
        borderBottomRightRadius: '8px',
        borderBottomLeftRadius: '8px',
      };
      this.style = {
        setProperty: (k, v, priority) => {
          this.styles.set(k, { value: v, priority });
        },
        getPropertyValue: (k) => this.styles.get(k)?.value ?? '',
      };
    }

    setAttribute(name, value) {
      if (name === 'style')
        throw new Error('CSP violation: style attribute must never be used');
      this.attrs.set(name, String(value));
    }

    getAttribute(name) {
      return this.attrs.has(name) ? this.attrs.get(name) : null;
    }

    hasAttribute(name) {
      return this.attrs.has(name);
    }

    appendChild(child) {
      child.parentNode = this;
      child.isConnected = this.isConnected || this === root;
      this.children.push(child);
      return child;
    }

    remove() {
      if (this.parentNode) {
        const idx = this.parentNode.children.indexOf(this);
        if (idx >= 0)
          this.parentNode.children.splice(idx, 1);
      }
      this.parentNode = null;
      this.isConnected = false;
    }

    attachShadow({ mode }) {
      if (shadowThrows)
        throw new Error('attachShadow failed');
      const shadow = {
        mode,
        children: [],
        appendChild: (child) => {
          child.parentNode = shadow;
          child.isConnected = true;
          shadow.children.push(child);
          return child;
        },
      };
      if (mode === 'open')
        this.shadowRoot = shadow;
      this._closedShadow = shadow;
      return shadow;
    }

    getBoundingClientRect() {
      return { ...this._rect };
    }

    animate(keyframes, options) {
      const anim = { keyframes, options, cancelled: false, cancel() { this.cancelled = true; } };
      this.animations.push(anim);
      return anim;
    }

    get offsetHeight() {
      doc.reflows += 1;
      return 0;
    }
  }

  if (!noPopover) {
    FakeHTMLElement.prototype.showPopover = function showPopover() {
      if (popoverThrows)
        throw new Error('NotSupportedError: popover failed');
      this.popoverOpen = true;
    };
    FakeHTMLElement.prototype.hidePopover = function hidePopover() {
      this.popoverOpen = false;
    };
  }

  const root = nonHtml ? { nodeType: 1, tagName: 'SVG', children: [], isConnected: true } : new FakeHTMLElement('html');
  root.isConnected = true;
  const body = new FakeHTMLElement('body');
  if (!nonHtml)
    root.appendChild(body);

  const timers = new Map();
  let nextTimerId = 1;
  const rafs = new Map();
  let nextRafId = 1;
  const docListeners = new Map();
  const winListeners = new Map();
  const addListener = (map, type, fn) => {
    const list = map.get(type) || [];
    list.push(fn);
    map.set(type, list);
  };
  const removeListener = (map, type, fn) => {
    const list = map.get(type) || [];
    const idx = list.indexOf(fn);
    if (idx >= 0)
      list.splice(idx, 1);
  };
  const emit = (map, type) => {
    for (const fn of [...(map.get(type) || [])])
      fn();
  };

  const builtinSetTimeout = (fn, ms) => {
    const id = nextTimerId++;
    timers.set(id, { fn, ms });
    return id;
  };
  const builtinClearTimeout = (id) => {
    timers.delete(id);
  };
  const builtinRaf = (fn) => {
    const id = nextRafId++;
    rafs.set(id, fn);
    return id;
  };
  const builtinCancelRaf = (id) => {
    rafs.delete(id);
  };

  let nowMs = 0;
  const win = {
    HTMLElement: FakeHTMLElement,
    innerWidth,
    innerHeight,
    performance: { now: () => nowMs },
    getComputedStyle: (el) => el._computedStyle || {},
    matchMedia: (query) => ({ matches: query.includes('prefers-reduced-motion') ? reducedMotion : false }),
    addEventListener: (type, fn) => addListener(winListeners, type, fn),
    removeEventListener: (type, fn) => removeListener(winListeners, type, fn),
    setTimeout: tamperWindowTimers ? () => { throw new Error('tampered window.setTimeout'); } : builtinSetTimeout,
    clearTimeout: tamperWindowTimers ? () => { throw new Error('tampered window.clearTimeout'); } : builtinClearTimeout,
    requestAnimationFrame: tamperWindowTimers ? () => { throw new Error('tampered window.rAF'); } : builtinRaf,
    cancelAnimationFrame: tamperWindowTimers ? () => { throw new Error('tampered window.cAF'); } : builtinCancelRaf,
  };

  const doc = {
    documentElement: root,
    body,
    defaultView: win,
    visibilityState,
    reflows: 0,
    createElement: (tag) => {
      if (tag.toLowerCase() === 'style')
        throw new Error('CSP violation: <style> tag must never be created');
      const el = new FakeHTMLElement(tag);
      el.ownerDocument = doc;
      return el;
    },
    addEventListener: (type, fn) => addListener(docListeners, type, fn),
    removeEventListener: (type, fn) => removeListener(docListeners, type, fn),
  };
  if (!nonHtml) {
    root.ownerDocument = doc;
    body.ownerDocument = doc;
  }

  const injected = {
    document: doc,
    window: win,
    retarget: (node, behavior) => (behavior === 'button-link' && node._closestButton ? node._closestButton : node),
    utils: {
      builtins: {
        setTimeout: builtinSetTimeout,
        clearTimeout: builtinClearTimeout,
        requestAnimationFrame: builtinRaf,
        cancelAnimationFrame: builtinCancelRaf,
      },
    },
  };

  const makeButton = (rect, { radii, zoom = htmlZoom } = {}) => {
    const btn = doc.createElement('button');
    btn._rect = { left: rect.left, top: rect.top, width: rect.width, height: rect.height, right: rect.left + rect.width, bottom: rect.top + rect.height };
    btn.currentCSSZoom = zoom;
    if (radii)
      btn._computedStyle = radii;
    body.appendChild(btn);
    return btn;
  };

  return {
    doc,
    win,
    root,
    body,
    injected,
    timers,
    rafs,
    docListeners,
    winListeners,
    makeButton,
    setVisibility: (v) => {
      doc.visibilityState = v;
      emit(docListeners, 'visibilitychange');
    },
    fireScroll: () => emit(winListeners, 'scroll'),
    fireResize: () => emit(winListeners, 'resize'),
    firePagehide: () => emit(winListeners, 'pagehide'),
    advanceNow: (ms) => { nowMs += ms; },
    stepRaf: () => {
      const batch = [...rafs.entries()];
      rafs.clear();
      for (const [, fn] of batch)
        fn();
    },
    fireTimersByMs: (ms) => {
      const batch = [...timers.entries()].filter(([, entry]) => entry.ms === ms);
      for (const [id] of batch)
        timers.delete(id);
      for (const [, entry] of batch)
        entry.fn();
    },
    fireAllTimers: () => {
      const batch = [...timers.entries()];
      timers.clear();
      for (const [, entry] of batch)
        entry.fn();
    },
    findHosts: () => (root.children || []).filter((c) => c.tagName === 'X-OB-HIGHLIGHT'),
  };
}

function makeFakeTab({ guid = 'page@tab1', evalShow, evalHide, hasUtilityContext = true } = {}) {
  const page = new EventEmitter();
  page.guid = guid;
  const mainFrame = {
    existingContext: (world) => (world === 'utility' && hasUtilityContext
      ? { evaluate: evalHide || (async () => ({ hidden: true })) }
      : null),
  };
  page.mainFrame = () => mainFrame;
  const makeHandle = (frame = mainFrame) => ({
    _page: page,
    _frame: frame,
    evaluateInUtility: evalShow || (async () => ({ drawn: true, box: { left: 145, top: 195, width: 250, height: 100 } })),
  });
  return { page, mainFrame, makeHandle };
}

test('page-side functions are completely self-contained and serialize cleanly', () => {
  const dom = createFakeDom();
  const btn = dom.makeButton({ left: 150, top: 200, width: 240, height: 90 });
  const realm = compilePageRealm({ document: dom.doc });
  const show = realm.compile(showHighlightInPage);
  const hide = realm.compile(hideHighlightInPage);
  const shown = show([dom.injected, btn, { runId: 'r1', seq: 1, holdMs: HIGHLIGHT_HOLD_MS, fadeMs: HIGHLIGHT_FADE_MS }]);
  assert.equal(shown.drawn, true);
  assert.equal(dom.findHosts().length, 1);
  const hidden = hide({ runId: 'r1', seq: 2 });
  assert.equal(hidden.hidden, true);
  assert.equal(dom.findHosts().length, 0);
  assert.ok(dom.doc.reflows >= 1, 'hideHighlightInPage forces a synchronous layout flush');
});

test('geometry: retargets inner span to button, applies 2px gap + 3px border + concentric radius + double contrast shadow + pure CSSOM', () => {
  const dom = createFakeDom({ tamperWindowTimers: true });
  const btn = dom.makeButton({ left: 150, top: 200, width: 240, height: 90 }, {
    radii: { borderTopLeftRadius: '8px', borderTopRightRadius: '8px', borderBottomRightRadius: '0px', borderBottomLeftRadius: '60px' },
  });
  const span = dom.doc.createElement('span');
  span._closestButton = btn;
  span._rect = { left: 200, top: 230, right: 260, bottom: 250, width: 60, height: 20 };
  btn.appendChild(span);

  const show = compilePageRealm({ document: dom.doc }).compile(showHighlightInPage);
  const res = show([dom.injected, span, { runId: 'r1', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  assert.equal(res.drawn, true);
  assert.deepEqual(plain(res.box), { left: 145, top: 195, width: 250, height: 100 });

  const [host] = dom.findHosts();
  assert.equal(host.getAttribute('popover'), null, 'the light-DOM host is no popover: page ::backdrop/:popover-open rules cannot match it');
  assert.equal(host.popoverOpen, false);
  assert.equal(host.getAttribute('role'), 'none');
  assert.equal(host.getAttribute('aria-hidden'), 'true');
  assert.equal(host.getAttribute('inert'), '');
  assert.equal(host.shadowRoot, null, 'Shadow DOM is closed');
  assert.equal(host.styles.get('width')?.value, '0px');
  assert.equal(host.styles.get('height')?.value, '0px');
  for (const [prop, entry] of host.styles.entries())
    assert.equal(entry.priority, 'important', `host ${prop} must be important against page rules`);

  const [ring] = host._closedShadow.children;
  assert.equal(ring.getAttribute('popover'), 'manual', 'the top-layer popover is inside the closed shadow root');
  assert.equal(ring.popoverOpen, true);
  assert.equal(ring.styles.get('background')?.value, 'transparent');
  assert.equal(ring.styles.get('border-color')?.value, '#D32D43');
  assert.equal(ring.styles.get('border-width')?.value, '3px');
  assert.equal(ring.styles.get('left')?.value, '145px');
  assert.equal(ring.styles.get('top')?.value, '195px');
  assert.equal(ring.styles.get('width')?.value, '250px');
  assert.equal(ring.styles.get('height')?.value, '100px');
  assert.equal(ring.styles.get('border-top-left-radius')?.value, '13px', '8 + 5');
  assert.equal(ring.styles.get('border-bottom-right-radius')?.value, '3px', '0px corner -> 3px outer radius');
  assert.equal(ring.styles.get('border-bottom-left-radius')?.value, '65px', 'CSS 5.5: 8 + 60 <= 90 so 60px is unscaled, plus 5 = 65px');
  assert.match(ring.styles.get('box-shadow')?.value, /inset 0 0 0 1\.5px rgba\(255, 255, 255, 0\.92\)/);
  assert.match(ring.styles.get('box-shadow')?.value, /0 0 0 2\.5px rgba\(15, 17, 23, 0\.45\)/);
  assert.equal(ring.animations.length, 1);
  assert.equal(ring.animations[0].options.duration, 1750);
  assert.equal(ring.animations[0].keyframes[0].transform, 'scale(1.03)');
  assert.equal(ring.animations[0].keyframes[1].transform, 'scale(1)');
  assert.equal(ring.animations[0].keyframes[3].opacity, 0);
  assertAnimationWins(ring);

  // Builtin timer cleans up even though window.setTimeout was tampered with.
  assert.equal(dom.timers.size, 1);
  dom.fireAllTimers();
  assert.equal(dom.findHosts().length, 0);
  assert.equal(ring.animations[0].cancelled, true);
});

test('CSS zoom compensation on <html> and on container, plus viewport clamping and prefers-reduced-motion', () => {
  // 1) html { zoom: 2 } -> host.currentCSSZoom === 2 -> all CSS lengths divided by 2
  const domHtmlZoom = createFakeDom({ htmlZoom: 2, reducedMotion: true });
  const btn1 = domHtmlZoom.makeButton({ left: 100, top: 80, width: 200, height: 60 }, {
    radii: { borderTopLeftRadius: '10px', borderTopRightRadius: '10px', borderBottomRightRadius: '10px', borderBottomLeftRadius: '10px' },
    zoom: 2,
  });
  const show1 = compilePageRealm({ document: domHtmlZoom.doc }).compile(showHighlightInPage);
  const res1 = show1([domHtmlZoom.injected, btn1, { runId: 'z1', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  assert.equal(res1.drawn, true);
  assert.equal(res1.zoom, 2);
  assert.equal(res1.reducedMotion, true);
  const [ring1] = domHtmlZoom.findHosts()[0]._closedShadow.children;
  assert.equal(ring1.styles.get('left')?.value, '47.5px', '(100 - 5) / 2');
  assert.equal(ring1.styles.get('top')?.value, '37.5px', '(80 - 5) / 2');
  assert.equal(ring1.styles.get('width')?.value, '105px', '(200 + 10) / 2');
  assert.equal(ring1.styles.get('border-width')?.value, '1.5px', '3 / 2');
  assert.equal(ring1.styles.get('border-top-left-radius')?.value, '12.5px', '(10*2 + 5) / 2');
  assert.equal(ring1.animations.length, 1, 'prefers-reduced-motion keeps the fade');
  assert.deepEqual(plain(ring1.animations[0].keyframes.map((frame) => frame.opacity)), [1, 1, 0]);
  assert.ok(ring1.animations[0].keyframes.every((frame) => !('transform' in frame)), 'and drops the scale pulse');
  assert.equal(ring1.animations[0].options.duration, 1750);
  assertAnimationWins(ring1);

  // 2) container zoom (htmlZoom = 1, button zoom = 1.5)
  const domContainerZoom = createFakeDom({ htmlZoom: 1 });
  const btn2 = domContainerZoom.makeButton({ left: 150, top: 120, width: 180, height: 60 }, {
    radii: { borderTopLeftRadius: '8px', borderTopRightRadius: '8px', borderBottomRightRadius: '8px', borderBottomLeftRadius: '8px' },
    zoom: 1.5,
  });
  const show2 = compilePageRealm({ document: domContainerZoom.doc }).compile(showHighlightInPage);
  const res2 = show2([domContainerZoom.injected, btn2, { runId: 'z2', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  assert.equal(res2.drawn, true);
  const [ring2] = domContainerZoom.findHosts()[0]._closedShadow.children;
  assert.equal(ring2.styles.get('left')?.value, '145px');
  assert.equal(ring2.styles.get('border-top-left-radius')?.value, '17px', '8*1.5 + 5');

  // 3) iframe/viewport clamping to [1, vw - 1] x [1, vh - 1]
  const domNarrow = createFakeDom({ innerWidth: 100, innerHeight: 40 });
  const btn3 = domNarrow.makeButton({ left: 2, top: 1, width: 96, height: 38 });
  const show3 = compilePageRealm({ document: domNarrow.doc }).compile(showHighlightInPage);
  const res3 = show3([domNarrow.injected, btn3, { runId: 'z3', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  assert.equal(res3.drawn, true);
  assert.deepEqual(plain(res3.box), { left: 1, top: 1, width: 98, height: 38 });
});

test('refuses safely when hidden, non-HTML, html/body, < 2px, offscreen, or popover/shadow unsupported', () => {
  const cases = [
    ['hidden', () => createFakeDom({ visibilityState: 'hidden' }), (d) => d.makeButton({ left: 20, top: 20, width: 80, height: 30 }), 'hidden'],
    ['non-html', () => createFakeDom({ nonHtml: true }), (d) => ({ nodeType: 1, isConnected: true, ownerDocument: d.doc, tagName: 'RECT' }), 'non-html'],
    ['html', () => createFakeDom(), (d) => d.root, 'root-element'],
    ['body', () => createFakeDom(), (d) => d.body, 'root-element'],
    ['too-small', () => createFakeDom(), (d) => d.makeButton({ left: 20, top: 20, width: 1.5, height: 20 }), 'too-small'],
    ['offscreen', () => createFakeDom(), (d) => d.makeButton({ left: 600, top: 20, width: 80, height: 30 }), 'offscreen'],
    ['no-popover', () => createFakeDom({ noPopover: true }), (d) => d.makeButton({ left: 20, top: 20, width: 80, height: 30 }), 'no-popover'],
    ['popover-failed', () => createFakeDom({ popoverThrows: true }), (d) => d.makeButton({ left: 20, top: 20, width: 80, height: 30 }), 'popover-failed'],
    ['no-shadow', () => createFakeDom({ shadowThrows: true }), (d) => d.makeButton({ left: 20, top: 20, width: 80, height: 30 }), 'no-shadow'],
  ];
  for (const [label, makeDom, pickNode, expectedReason] of cases) {
    const dom = makeDom();
    const node = pickNode(dom);
    const show = compilePageRealm({ document: dom.doc }).compile(showHighlightInPage);
    const res = show([dom.injected, node, { runId: label, seq: 1, holdMs: 1450, fadeMs: 300 }]);
    assert.deepEqual(plain(res), { drawn: false, reason: expectedReason }, label);
    assert.equal(dom.findHosts().length, 0, `${label}: no leftover host`);
  }
});

test('tracks scroll/rAF movement, freezes at last valid rect on detach, and clears immediately on visibilitychange to hidden', () => {
  const dom = createFakeDom();
  const btn = dom.makeButton({ left: 100, top: 200, width: 120, height: 40 });
  const show = compilePageRealm({ document: dom.doc }).compile(showHighlightInPage);
  show([dom.injected, btn, { runId: 'track', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  const [ring] = dom.findHosts()[0]._closedShadow.children;
  assert.equal(ring.styles.get('top')?.value, '195px');

  // Scroll moves the button up by 50px -> ring follows on scroll event
  btn._rect = { left: 100, top: 150, right: 220, bottom: 190, width: 120, height: 40 };
  dom.fireScroll();
  assert.equal(ring.styles.get('top')?.value, '145px');

  // Layout shift -> ring follows on rAF
  btn._rect = { left: 130, top: 160, right: 250, bottom: 200, width: 120, height: 40 };
  dom.stepRaf();
  assert.equal(ring.styles.get('left')?.value, '125px');
  assert.equal(ring.styles.get('top')?.value, '155px');

  // Scrolled wholly out of the viewport -> the ring is hidden, not clamped into a strip over other content
  btn._rect = { left: 130, top: -300, right: 250, bottom: -170, width: 120, height: 130 };
  dom.fireScroll();
  assert.equal(ring.styles.get('visibility')?.value, 'hidden');
  assert.equal(ring.styles.get('top')?.value, '155px', 'no clamped strip position was written');
  // Partly back in view -> visible again, clamped to the viewport edge
  btn._rect = { left: 130, top: -20, right: 250, bottom: 20, width: 120, height: 40 };
  dom.fireScroll();
  assert.equal(ring.styles.get('visibility')?.value, 'visible');
  assert.equal(ring.styles.get('top')?.value, '1px');
  btn._rect = { left: 130, top: 160, right: 250, bottom: 200, width: 120, height: 40 };
  dom.fireScroll();
  assert.equal(ring.styles.get('top')?.value, '155px');

  // Button removes itself from DOM -> ring stays frozen at last rect (125, 155)
  btn.remove();
  btn._rect = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
  dom.stepRaf();
  assert.equal(dom.findHosts().length, 1, 'ring remains visible for remainder of TTL after target detaches');
  assert.equal(ring.styles.get('left')?.value, '125px');
  assert.equal(ring.styles.get('top')?.value, '155px');

  // Tab becomes hidden -> ring is removed immediately
  dom.setVisibility('hidden');
  assert.equal(dom.findHosts().length, 0);
});

test('pinned Playwright generateAriaTree produces 0 nodes from <x-ob-highlight> even when snapshotting :root', () => {
  const coreFile = path.join(NODE_MODULES, 'playwright-core', 'lib', 'coreBundle.js');
  const stock = fs.readFileSync(coreFile, 'utf8');
  const patched = applyUnifiedDiff(stock, fs.readFileSync(path.join(SKILL, PINS.patch.file), 'utf8'));
  const mod = new Module(coreFile, null);
  mod.filename = coreFile;
  mod.paths = Module._nodeModulePaths(path.dirname(coreFile));
  mod._compile(`${patched};module.exports.__src = () => (init_injectedScriptSource(), source5);\n`, coreFile);
  const injectedSource = mod.exports.__src();

  const sandbox = {
    module: {},
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_FRAGMENT_NODE: 11 },
    MutationObserver: class { observe() {} disconnect() {} },
    CSS: { escape: (s) => s },
    getComputedStyle: null,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(injectedSource, sandbox);

  // Build a minimal DOM tree accepted by generateAriaTree: <html><body><button>Counter +1</button></body><x-ob-highlight .../></html>
  class FakeElement {}
  class FakeHTMLElement extends FakeElement {}
  class FakeButtonElement extends FakeHTMLElement {}
  const makeNode = (tag, attrs = {}, text = '') => {
    const Ctor = tag === 'button' ? FakeButtonElement : FakeHTMLElement;
    const el = new Ctor();
    Object.assign(el, {
      nodeType: 1,
      nodeName: tag.toUpperCase(),
      tagName: tag.toUpperCase(),
      localName: tag.toLowerCase(),
      namespaceURI: 'http://www.w3.org/1999/xhtml',
      childNodes: [],
      children: [],
      firstChild: null,
      lastChild: null,
      nextSibling: null,
      previousSibling: null,
      parentElement: null,
      parentNode: null,
      isConnected: true,
      shadowRoot: null, // closed Shadow DOM exposes null shadowRoot
      assignedNodes: null,
      textContent: text,
      getAttribute: (k) => (k in attrs ? String(attrs[k]) : null),
      hasAttribute: (k) => k in attrs,
      getBoundingClientRect: () => (tag === 'x-ob-highlight' ? { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 } : { left: 10, top: 10, right: 110, bottom: 40, width: 100, height: 30 }),
      getClientRects: () => (tag === 'x-ob-highlight' ? [] : [{ left: 10, top: 10, right: 110, bottom: 40, width: 100, height: 30 }]),
      matches: () => false,
      closest: () => null,
      getRootNode: () => fakeDoc,
      querySelectorAll: () => [],
      checkVisibility: () => true,
      getAttributeNames: () => Object.keys(attrs),
    });
    return el;
  };
  const computedStyleOf = (el) => ({
    display: 'block',
    visibility: 'visible',
    opacity: '1',
    cursor: el.tagName === 'BUTTON' ? 'pointer' : 'auto',
    pointerEvents: el.tagName === 'X-OB-HIGHLIGHT' ? 'none' : 'auto',
    getPropertyValue: () => '',
  });
  sandbox.getComputedStyle = computedStyleOf;
  const fakeWin = {
    Node: sandbox.Node,
    MutationObserver: sandbox.MutationObserver,
    Element: FakeElement,
    HTMLElement: FakeHTMLElement,
    SVGElement: class extends FakeElement {},
    HTMLInputElement: class extends FakeHTMLElement {},
    HTMLTextAreaElement: class extends FakeHTMLElement {},
    HTMLSelectElement: class extends FakeHTMLElement {},
    HTMLOptionElement: class extends FakeHTMLElement {},
    HTMLButtonElement: FakeButtonElement,
    HTMLAnchorElement: class extends FakeHTMLElement {},
    HTMLSlotElement: class extends FakeHTMLElement {},
    HTMLIFrameElement: class extends FakeHTMLElement {},
    CSS: { escape: (s) => s },
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame() {},
    getComputedStyle: computedStyleOf,
  };
  sandbox.Element = fakeWin.Element;
  sandbox.HTMLElement = fakeWin.HTMLElement;
  for (const k of ['SVGElement', 'HTMLInputElement', 'HTMLTextAreaElement', 'HTMLSelectElement', 'HTMLOptionElement', 'HTMLButtonElement', 'HTMLAnchorElement', 'HTMLSlotElement', 'HTMLIFrameElement', 'HTMLFormElement', 'HTMLAreaElement', 'HTMLLabelElement', 'HTMLFieldSetElement', 'HTMLDialogElement']) {
    if (!fakeWin[k]) fakeWin[k] = class extends FakeHTMLElement {};
    sandbox[k] = fakeWin[k];
  }
  const html = makeNode('html');
  const body = makeNode('body');
  const btn = makeNode('button', {}, 'Counter +1');
  const textNode = { nodeType: 3, nodeValue: 'Counter +1', data: 'Counter +1', parentElement: btn, parentNode: btn, firstChild: null, nextSibling: null, previousSibling: null, isConnected: true };
  const attach = (parent, child) => {
    const prev = parent.childNodes[parent.childNodes.length - 1] || null;
    if (prev) {
      prev.nextSibling = child;
      child.previousSibling = prev;
    } else {
      parent.firstChild = child;
    }
    parent.lastChild = child;
    child.nextSibling = null;
    child.parentElement = parent;
    child.parentNode = parent;
    parent.childNodes.push(child);
    if (child.nodeType === 1)
      parent.children.push(child);
  };
  attach(btn, textNode);
  attach(html, body);
  attach(body, btn);
  const fakeDoc = {
    nodeType: 9,
    documentElement: html,
    body,
    defaultView: fakeWin,
    activeElement: null,
    addEventListener() {},
    removeEventListener() {},
    createRange: () => ({
      selectNodeContents() {},
      getBoundingClientRect: () => ({ width: 80, height: 20, left: 15, top: 15, right: 95, bottom: 35 }),
      getClientRects: () => [{ width: 80, height: 20, left: 15, top: 15, right: 95, bottom: 35 }],
    }),
  };
  fakeWin.document = fakeDoc;
  for (const n of [html, body, btn, textNode])
    n.ownerDocument = fakeDoc;

  const InjectedScriptCtor = sandbox.module.exports.InjectedScript();
  const inst = new InjectedScriptCtor(fakeWin, { isUnderTest: false, sdkLanguage: 'javascript', testIdAttributeName: 'data-testid', stableRafCount: 1, browserName: 'chromium', customEngines: [] });
  const before = inst.ariaSnapshot(html, { mode: 'ai' });

  const host = makeNode('x-ob-highlight', { role: 'none', 'aria-hidden': 'true', inert: '' });
  host.ownerDocument = fakeDoc;
  attach(html, host);
  const withHighlight = inst.ariaSnapshot(html, { mode: 'ai' });
  const bodyWithHighlight = inst.ariaSnapshot(body, { mode: 'ai' });

  assert.equal(withHighlight, before, 'root ARIA snapshot is byte-identical with <x-ob-highlight> mounted');
  assert.doesNotMatch(withHighlight, /x-ob-highlight/i);
  assert.doesNotMatch(bodyWithHighlight, /x-ob-highlight/i);
  assert.match(withHighlight, /button \[ref=e\d+\].*Counter \+1/);

  // Positive control: a visible non-hidden sibling of <body> on <html> WOULD appear in :root snapshot.
  const control = makeNode('div', { role: 'alert' }, 'Visible Alert');
  control.ownerDocument = fakeDoc;
  const controlText = { nodeType: 3, nodeValue: 'Visible Alert', data: 'Visible Alert', ownerDocument: fakeDoc, firstChild: null, nextSibling: null, previousSibling: null, isConnected: true };
  attach(control, controlText);
  attach(html, control);
  const withControl = inst.ariaSnapshot(html, { mode: 'ai' });
  assert.match(withControl, /alert.*Visible Alert/, 'positive control confirms :root traversal sees children of <html>');
});

test('AgentHighlight filters actions, skips when closed or fenced, and ignores stale races', async () => {
  const calls = [];
  const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 200, commandTimeoutMs: 200 });
  const { page, makeHandle } = makeFakeTab({
    evalShow: async (fn, arg) => {
      calls.push({ kind: 'show', seq: arg.seq });
      return { drawn: true, box: { left: 10, top: 20, width: 100, height: 40 } };
    },
    evalHide: async (fn, arg) => {
      calls.push({ kind: 'hide', seq: arg.seq });
      return { hidden: true };
    },
  });
  const handle = makeHandle();

  // Only click, dblclick and move and up are highlighted
  assert.deepEqual([...HIGHLIGHTED_ACTIONS].sort(), ['click', 'dblclick', 'move and up']);
  for (const skipped of ['hover', 'move and down', 'drop', 'tap'])
    hl.onDispatch(handle, {}, { name: skipped }, { x: 10, y: 10 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(calls.length, 0);

  for (const ok of ['click', 'dblclick', 'move and up']) {
    hl.onDispatch(handle, {}, { name: ok }, { x: 10, y: 10 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 10));
  }
  assert.equal(calls.filter((c) => c.kind === 'show').length, 3);
  assert.equal(hl.state(page.guid)?.shown, true);
  assert.equal(hl.state(page.guid)?.action, 'move and up');

  // Clear for capture holds fence, hides, and does NOT redraw on release
  const cleared = await hl.clearForCapture(page.guid);
  assert.equal(cleared.clean, true);
  assert.equal(hl.state(page.guid)?.shown, false);
  assert.equal(hl.state(page.guid)?.fence, 1);

  // Input during capture fence is ignored
  hl.onDispatch(handle, {}, { name: 'click' }, { x: 20, y: 20 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(calls.filter((c) => c.kind === 'show').length, 3, 'no show while fence is held');

  cleared.release();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(hl.state(page.guid)?.shown, false, 'release does not redraw the highlight');
  assert.equal(calls.filter((c) => c.kind === 'show').length, 3);

  // clearAll closes highlight; subsequent onDispatch is skipped until open()
  await hl.clearAll();
  assert.equal(hl.state(page.guid), null);
  hl.onDispatch(handle, {}, { name: 'click' }, { x: 30, y: 30 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(calls.filter((c) => c.kind === 'show').length, 3);

  hl.open();
  hl.onDispatch(handle, {}, { name: 'click' }, { x: 30, y: 30 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(calls.filter((c) => c.kind === 'show').length, 4);
  assert.equal(hl.state(page.guid)?.shown, true);
});

test('border-radius: handles 50% circles, 999px pills, elliptical corners, percentages under zoom, and CSS 5.5 uniform scaling', () => {
  const cases = [
    {
      label: '50% circle 120x120',
      rect: { left: 50, top: 50, width: 120, height: 120 },
      radii: { borderTopLeftRadius: '50%', borderTopRightRadius: '50%', borderBottomRightRadius: '50%', borderBottomLeftRadius: '50%' },
      expected: '65px',
    },
    {
      label: '999px pill 200x40 keeps semicircular caps',
      rect: { left: 50, top: 50, width: 200, height: 40 },
      radii: { borderTopLeftRadius: '999px', borderTopRightRadius: '999px', borderBottomRightRadius: '999px', borderBottomLeftRadius: '999px' },
      expected: '25px',
    },
    {
      label: '50% ellipse 200x40',
      rect: { left: 50, top: 50, width: 200, height: 40 },
      radii: { borderTopLeftRadius: '50%', borderTopRightRadius: '50%', borderBottomRightRadius: '50%', borderBottomLeftRadius: '50%' },
      expected: '105px 25px',
    },
    {
      label: '10% rectangular 200x40',
      rect: { left: 50, top: 50, width: 200, height: 40 },
      radii: { borderTopLeftRadius: '10%', borderTopRightRadius: '10%', borderBottomRightRadius: '10%', borderBottomLeftRadius: '10%' },
      expected: '25px 9px',
    },
    {
      label: 'explicit elliptical 20px 10px',
      rect: { left: 50, top: 50, width: 200, height: 80 },
      radii: { borderTopLeftRadius: '20px 10px', borderTopRightRadius: '20px 10px', borderBottomRightRadius: '20px 10px', borderBottomLeftRadius: '20px 10px' },
      expected: '25px 15px',
    },
    {
      label: 'degenerate 0px 10px corner stays square (3px outer)',
      rect: { left: 50, top: 50, width: 200, height: 80 },
      radii: { borderTopLeftRadius: '0px 10px', borderTopRightRadius: '0px 10px', borderBottomRightRadius: '0px 10px', borderBottomLeftRadius: '0px 10px' },
      expected: '3px',
    },
    {
      label: 'uniform CSS 5.5 scaling when adjacent corners exceed side (60+60 > 90)',
      rect: { left: 50, top: 50, width: 240, height: 90 },
      radii: { borderTopLeftRadius: '60px', borderTopRightRadius: '60px', borderBottomRightRadius: '60px', borderBottomLeftRadius: '60px' },
      expected: '50px',
    },
    {
      label: '50% circle under html zoom: 2 is not double-multiplied by zoom',
      htmlZoom: 2,
      rect: { left: 40, top: 40, width: 200, height: 200 },
      radii: { borderTopLeftRadius: '50%', borderTopRightRadius: '50%', borderBottomRightRadius: '50%', borderBottomLeftRadius: '50%' },
      expected: '52.5px',
    },
  ];
  for (const c of cases) {
    const dom = createFakeDom({ htmlZoom: c.htmlZoom ?? 1 });
    const btn = dom.makeButton(c.rect, { radii: c.radii, zoom: c.htmlZoom ?? 1 });
    const show = compilePageRealm({ document: dom.doc }).compile(showHighlightInPage);
    const res = show([dom.injected, btn, { runId: c.label, seq: 1, holdMs: 1450, fadeMs: 300 }]);
    assert.equal(res.drawn, true, c.label);
    const [ring] = dom.findHosts()[0]._closedShadow.children;
    assert.equal(ring.styles.get('border-top-left-radius')?.value, c.expected, c.label);
  }
});

test('pagehide removes highlight before bfcache snapshot, and rAF burst transitions to 100ms poll after 250ms', () => {
  const dom = createFakeDom();
  const btn = dom.makeButton({ left: 100, top: 200, width: 120, height: 40 });
  const show = compilePageRealm({ document: dom.doc }).compile(showHighlightInPage);
  show([dom.injected, btn, { runId: 'burst', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  const [ring] = dom.findHosts()[0]._closedShadow.children;

  // During first 250ms: rAF re-arms itself and no 100ms poll timer exists yet
  assert.equal(dom.rafs.size, 1);
  assert.equal(dom.timers.size, 1, 'only TTL timer scheduled at mount');
  dom.advanceNow(100);
  dom.stepRaf();
  assert.equal(dom.rafs.size, 1, 'still in rAF burst at 100ms');

  // Past 250ms: rAF stops re-arming and hands off to 100ms poll timer
  dom.advanceNow(200);
  dom.stepRaf();
  assert.equal(dom.rafs.size, 0, 'rAF loop stopped after 250ms');
  assert.equal(dom.timers.size, 2, 'TTL timer + 100ms poll timer');

  // Poll tracks layout shift while scroll listener stays instant
  btn._rect = { left: 140, top: 210, right: 260, bottom: 250, width: 120, height: 40 };
  dom.fireTimersByMs(100);
  assert.equal(ring.styles.get('left')?.value, '135px');
  assert.equal(ring.styles.get('top')?.value, '205px');

  // pagehide clears host, animation, listeners, and both timers (bfcache-safe)
  dom.firePagehide();
  assert.equal(dom.findHosts().length, 0);
  assert.equal(dom.timers.size, 0, 'TTL and poll timers cleared on pagehide');
  assert.equal(dom.rafs.size, 0);
  assert.equal(dom.winListeners.get('pagehide')?.length ?? 0, 0);
  assert.equal(dom.winListeners.get('scroll')?.length ?? 0, 0);
});

test('hideHighlightInPage waitFrame awaits one rAF (or 34ms fallback) for OOPIF compositor flush and stays sync otherwise', async () => {
  const dom = createFakeDom();
  const btn = dom.makeButton({ left: 100, top: 200, width: 120, height: 40 });
  const realm = compilePageRealm({ document: dom.doc });
  const show = realm.compile(showHighlightInPage);
  const hide = realm.compile(hideHighlightInPage);

  // Sync path (waitFrame omitted/false)
  show([dom.injected, btn, { runId: 'wf', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  const syncRes = hide({ runId: 'wf', seq: 2 });
  assert.equal(typeof syncRes.then, 'undefined', 'default hide is synchronous');
  assert.deepEqual(plain(syncRes), { hidden: true });

  // waitFrame: true resolves on rAF
  show([dom.injected, btn, { runId: 'wf', seq: 3, holdMs: 1450, fadeMs: 300 }]);
  const pRaf = hide({ runId: 'wf', seq: 4, waitFrame: true });
  assert.equal(typeof pRaf.then, 'function');
  assert.equal(dom.findHosts().length, 0, 'host removed before rAF resolves');
  let rafResolved = false;
  pRaf.then(() => { rafResolved = true; });
  await Promise.resolve();
  assert.equal(rafResolved, false);
  dom.stepRaf();
  assert.deepEqual(plain(await pRaf), { hidden: true });
  assert.equal(dom.timers.size, 0, 'fallback timer cleared after rAF wins');

  // waitFrame: true resolves via 34ms fallback when rAF does not fire
  show([dom.injected, btn, { runId: 'wf', seq: 5, holdMs: 1450, fadeMs: 300 }]);
  const pFallback = hide({ runId: 'wf', seq: 6, waitFrame: true });
  dom.fireTimersByMs(34);
  assert.deepEqual(plain(await pFallback), { hidden: true });
});

test('AgentHighlight: clearForCapture closes both cross-frame races (slow prevFrame hide and slow earlier show)', async () => {
  // Race 1: click on frameA draws, click on frameB returns drawn:false while frameA hide is slow.
  // clearForCapture MUST wait for frameA to finish hiding (or report clean:false if it hangs).
  {
    let resolveHideA;
    let hideACompleted = false;
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 300, commandTimeoutMs: 300 });
    const page = new EventEmitter();
    page.guid = 'page@race1';
    const frameA = {
      existingContext: () => ({
        evaluate: () => new Promise((r) => {
          resolveHideA = () => {
            hideACompleted = true;
            r({ hidden: true });
          };
        }),
      }),
    };
    const frameB = {
      existingContext: () => ({ evaluate: async () => ({ hidden: true }) }),
    };
    page.mainFrame = () => frameA;
    const hA = { _page: page, _frame: frameA, evaluateInUtility: async () => ({ drawn: true, box: { left: 10, top: 10, width: 50, height: 20 } }) };
    const hB = { _page: page, _frame: frameB, evaluateInUtility: async () => ({ drawn: false, reason: 'offscreen' }) };

    hl.onDispatch(hA, {}, { name: 'click' }, { x: 15, y: 15 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 15));
    hl.onDispatch(hB, {}, { name: 'click' }, { x: 25, y: 25 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(typeof resolveHideA, 'function', 'frameA hide is in flight');

    let captureDone = false;
    const clearing = hl.clearForCapture(page.guid).then((res) => { captureDone = true; return res; });
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(captureDone, false, 'clearForCapture did not early-exit while frameA hide is in flight');
    resolveHideA();
    const cleared = await clearing;
    assert.equal(hideACompleted, true);
    assert.equal(cleared.clean, true);
    cleared.release();
  }

  // Race 1b: if frameA hide hangs beyond hideTimeoutMs, clearForCapture reports clean:false + captureNote
  {
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 50, commandTimeoutMs: 200 });
    const page = new EventEmitter();
    page.guid = 'page@race1-hang';
    const frameA = { existingContext: () => ({ evaluate: () => new Promise(() => {}) }) };
    const frameB = { existingContext: () => ({ evaluate: async () => ({ hidden: true }) }) };
    page.mainFrame = () => frameA;
    const hA = { _page: page, _frame: frameA, evaluateInUtility: async () => ({ drawn: true, box: { left: 10, top: 10, width: 50, height: 20 } }) };
    const hB = { _page: page, _frame: frameB, evaluateInUtility: async () => ({ drawn: false, reason: 'offscreen' }) };

    hl.onDispatch(hA, {}, { name: 'click' }, { x: 15, y: 15 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 15));
    hl.onDispatch(hB, {}, { name: 'click' }, { x: 25, y: 25 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 15));
    const cleared = await hl.clearForCapture(page.guid);
    assert.equal(cleared.clean, false, 'hanging frameA hide is never misreported clean');
    assert.match(captureNote(cleared), /Agent click highlight/);
    cleared.release();
  }

  // Race 2: slow show1 on frameA + click2 on frameB (drawn:false) + immediate clearForCapture.
  // clearForCapture MUST wait for show1 and hide frameA before returning clean:true.
  {
    let resolveShowA;
    const events = [];
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 300, commandTimeoutMs: 300 });
    const page = new EventEmitter();
    page.guid = 'page@race2';
    const frameA = {
      existingContext: () => ({
        evaluate: async (_fn, arg) => {
          events.push({ kind: 'hideA', seq: arg.seq, waitFrame: arg.waitFrame });
          return { hidden: true };
        },
      }),
    };
    const frameB = { existingContext: () => ({ evaluate: async () => ({ hidden: true }) }) };
    page.mainFrame = () => frameA;
    const hA = {
      _page: page,
      _frame: frameA,
      evaluateInUtility: () => new Promise((r) => {
        resolveShowA = () => {
          events.push({ kind: 'showA-done' });
          r({ drawn: true, box: { left: 10, top: 10, width: 50, height: 20 } });
        };
      }),
    };
    const hB = {
      _page: page,
      _frame: frameB,
      evaluateInUtility: async () => {
        events.push({ kind: 'showB' });
        return { drawn: false, reason: 'offscreen' };
      },
    };

    hl.onDispatch(hA, {}, { name: 'click' }, { x: 15, y: 15 }, Promise.resolve());
    await new Promise((r) => setTimeout(r, 10));
    hl.onDispatch(hB, {}, { name: 'click' }, { x: 25, y: 25 }, Promise.resolve());
    const clearing = hl.clearForCapture(page.guid);
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(plain(events), [{ kind: 'showB' }], 'showB is asked at dispatch, while its handle is valid; the capture waits for slow showA');
    resolveShowA();
    const cleared = await clearing;
    assert.equal(cleared.clean, true);
    assert.equal(events[1].kind, 'showA-done');
    assert.equal(events[2].kind, 'hideA');
    assert.equal(events[2].waitFrame, false, 'main frame hide does not wait an extra rAF');
    cleared.release();
  }
});

test('AgentHighlight: main-frame nav clears highlighted iframe immediately, framedetached clears, and subframe captureNote/waitFrame', async () => {
  const hideCalls = [];
  const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 60, commandTimeoutMs: 200 });
  const page = new EventEmitter();
  page.guid = 'page@nav';
  const mainFrame = { existingContext: () => ({ evaluate: async (_fn, arg) => { hideCalls.push({ who: 'main', arg }); return { hidden: true }; } }) };
  const childFrame = { existingContext: () => ({ evaluate: async (_fn, arg) => { hideCalls.push({ who: 'child', arg }); return { hidden: true }; } }) };
  const hangingChild = { existingContext: () => ({ evaluate: () => new Promise(() => {}) }) };
  page.mainFrame = () => mainFrame;

  // 1) Highlight child iframe -> main-frame navigation clears state immediately even if old child hangs
  const hHangingChild = { _page: page, _frame: hangingChild, evaluateInUtility: async () => ({ drawn: true, box: { left: 12, top: 24, width: 80, height: 30 } }) };
  hl.onDispatch(hHangingChild, {}, { name: 'click' }, { x: 20, y: 30 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(hl.state(page.guid)?.shown, true);
  assert.equal(hl.state(page.guid)?.isMainFrame, false);

  page.emit('internalframenavigatedtonewdocument', mainFrame);
  assert.equal(hl.state(page.guid)?.shown, false, 'main-frame nav clears highlighted iframe state immediately');
  const t0 = Date.now();
  const afterNav = await hl.clearForCapture(page.guid);
  assert.equal(afterNav.clean, true, 'new main document capture is not blocked by old iframe');
  assert.ok(Date.now() - t0 < 40);
  afterNav.release();

  // 2) Subframe capture passes waitFrame: true to hideHighlightInPage
  const hChild = { _page: page, _frame: childFrame, evaluateInUtility: async () => ({ drawn: true, box: { left: 12, top: 24, width: 80, height: 30 } }) };
  hl.onDispatch(hChild, {}, { name: 'click' }, { x: 20, y: 30 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  const clearedChild = await hl.clearForCapture(page.guid);
  assert.equal(clearedChild.clean, true);
  assert.equal(hideCalls.at(-1)?.who, 'child');
  assert.equal(hideCalls.at(-1)?.arg?.waitFrame, true, 'subframe capture flush sets waitFrame: true');
  clearedChild.release();

  // 3) Hanging subframe hide produces captureNote scoped to "of an embedded frame"
  hl.onDispatch(hHangingChild, {}, { name: 'click' }, { x: 20, y: 30 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 15));
  const stuckChild = await hl.clearForCapture(page.guid);
  assert.equal(stuckChild.clean, false);
  assert.equal(stuckChild.isMainFrame, false);
  assert.match(captureNote(stuckChild), /12, 24, 80×30\) CSS pixels of an embedded frame/);
  stuckChild.release();

  // 4) framedetached cleans up highlighted subframe
  page.emit('framedetached', hangingChild);
  assert.equal(hl.state(page.guid)?.shown, false);
});

test('click highlight preference resolution: env precedence, persistent state config.json, atomic write preserving keys, and corrupt refusal', () => {
  const dir = scratchDir('highlight-pref');
  const envBase = { OUROBOROS_SKILL_STATE_DIR: dir };

  // Default when neither env nor config exists
  assert.equal(clickHighlightConfigPath(envBase), path.join(dir, 'config.json'));
  assert.equal(parseHighlightEnv({}), null);
  assert.deepEqual(readClickHighlightPreference(envBase), {
    enabled: true,
    source: 'default',
    configPath: path.join(dir, 'config.json'),
    configValue: null,
    envOverride: null,
    configError: '',
  });

  // All false/true env spellings
  for (const v of ['0', 'false', 'FALSE', ' off ', 'no'])
    assert.equal(parseHighlightEnv({ OUROBOROS_CHROME_CLICK_HIGHLIGHT: v }), false, v);
  for (const v of ['1', 'true', 'ON', 'yes'])
    assert.equal(parseHighlightEnv({ OUROBOROS_CHROME_CLICK_HIGHLIGHT: v }), true, v);
  assert.equal(parseHighlightEnv({ OUROBOROS_CHROME_CLICK_HIGHLIGHT: 'maybe' }), null);

  // Atomic write preserves unrelated keys in config.json
  fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({ unrelated: 42 }) + '\n', 'utf8');
  const off = writeClickHighlightPreference(false, envBase);
  assert.equal(off.enabled, false);
  assert.equal(off.source, 'config');
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'config.json'), 'utf8')), { unrelated: 42, clickHighlight: false });

  // Env override beats config.json
  const envOn = readClickHighlightPreference({ ...envBase, OUROBOROS_CHROME_CLICK_HIGHLIGHT: '1' });
  assert.equal(envOn.enabled, true);
  assert.equal(envOn.source, 'env');
  assert.equal(envOn.configValue, false);

  // Re-enable persists and preserves unrelated keys
  const on = writeClickHighlightPreference(true, envBase);
  assert.equal(on.enabled, true);
  assert.equal(on.source, 'config');
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'config.json'), 'utf8')), { unrelated: 42, clickHighlight: true });

  // Missing OUROBOROS_SKILL_STATE_DIR refuses write with clear message
  assert.throws(() => writeClickHighlightPreference(false, {}), /OUROBOROS_SKILL_STATE_DIR is not set/);

  // Corrupt config.json falls back to enabled on read (recording configError) and refuses overwrite on write
  fs.writeFileSync(path.join(dir, 'config.json'), '{not-json', 'utf8');
  const corrupt = readClickHighlightPreference(envBase);
  assert.equal(corrupt.enabled, true);
  assert.equal(corrupt.source, 'default');
  assert.match(corrupt.configError, /invalid JSON/);
  assert.throws(() => writeClickHighlightPreference(false, envBase), /invalid JSON/);
});

test('AgentHighlight: cross-frame click hides previous frame, navigation/close clean up, and slow hide produces captureNote', async () => {
  const hiddenFrames = [];
  const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 60, commandTimeoutMs: 200 });
  const page = new EventEmitter();
  page.guid = 'page@multi';
  const frameA = {
    name: 'A',
    existingContext: () => ({ evaluate: async () => { hiddenFrames.push('A'); return { hidden: true }; } }),
  };
  const frameB = {
    name: 'B',
    existingContext: () => ({ evaluate: async () => { hiddenFrames.push('B'); return { hidden: true }; } }),
  };
  page.mainFrame = () => frameA;
  const hA = { _page: page, _frame: frameA, evaluateInUtility: async () => ({ drawn: true, box: { left: 10, top: 10, width: 50, height: 20 } }) };
  const hB = { _page: page, _frame: frameB, evaluateInUtility: async () => ({ drawn: true, box: { left: 20, top: 20, width: 60, height: 30 } }) };

  hl.onDispatch(hA, {}, { name: 'click' }, { x: 15, y: 15 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 10));
  hl.onDispatch(hB, {}, { name: 'click' }, { x: 25, y: 25 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(hiddenFrames, ['A'], 'switching frame in same tab hides the previous frame');

  // Child frame navigation clears drawn state
  page.emit('internalframenavigatedtonewdocument', frameB);
  assert.equal(hl.state(page.guid)?.shown, false);

  // Hanging hide times out within hideTimeoutMs and returns clean: false + captureNote
  const stuckFrame = {
    existingContext: () => ({ evaluate: () => new Promise(() => {}) }),
  };
  const hStuck = { _page: page, _frame: stuckFrame, evaluateInUtility: async () => ({ drawn: true, box: { left: 100, top: 150, width: 200, height: 80 } }) };
  hl.onDispatch(hStuck, {}, { name: 'click' }, { x: 150, y: 180 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 10));
  const t0 = Date.now();
  const cleared = await hl.clearForCapture(page.guid);
  const elapsed = Date.now() - t0;
  assert.equal(cleared.clean, false);
  assert.ok(elapsed < 400, `bounded hide took ${elapsed}ms`);
  assert.match(captureNote(cleared), /Agent click highlight[\s\S]*100, 150, 200×80/);
  assert.equal(captureNote({ clean: true }), '');
  cleared.release();

  // Page close forgets tab
  page.emit('close');
  assert.equal(hl.state(page.guid), null);
});

test('AgentHighlight: two overlapping clicks and clearForCapture waiting for inflightShow preserve monotonic seq', async () => {
  const dom = createFakeDom();
  const btn1 = dom.makeButton({ left: 20, top: 20, width: 100, height: 40 });
  const btn2 = dom.makeButton({ left: 200, top: 20, width: 100, height: 40 });
  const realm = compilePageRealm({ document: dom.doc });
  const runShow = realm.compile(showHighlightInPage);
  const runHide = realm.compile(hideHighlightInPage);

  // Simulate out-of-order delivery: click 2 arrives before click 1
  const res2 = runShow([dom.injected, btn2, { runId: 'race', seq: 2, holdMs: 1450, fadeMs: 300 }]);
  assert.equal(res2.drawn, true);
  const res1Late = runShow([dom.injected, btn1, { runId: 'race', seq: 1, holdMs: 1450, fadeMs: 300 }]);
  assert.deepEqual(plain(res1Late), { drawn: false, reason: 'stale' });
  assert.equal(dom.findHosts().length, 1);
  const [ring] = dom.findHosts()[0]._closedShadow.children;
  assert.equal(ring.styles.get('left')?.value, '195px', 'stale click 1 did not overwrite click 2');

  // Stale hide (seq 1) must not remove click 2 (seq 2); newer hide (seq 3) does
  assert.deepEqual(plain(runHide({ runId: 'race', seq: 1 })), { hidden: false, reason: 'stale' });
  assert.equal(dom.findHosts().length, 1);
  assert.deepEqual(plain(runHide({ runId: 'race', seq: 3 })), { hidden: true });
  assert.equal(dom.findHosts().length, 0);

  // 1) clearForCapture right after dispatch: the show was already asked (while the handle is valid), so the capture
  // hides after its answer instead of assuming nothing was drawn
  {
    const syncOrder = [];
    const hlSync = new AgentHighlight({ holdMs: 1450, fadeMs: 300, hideTimeoutMs: 500 });
    const { page: syncPage, makeHandle: makeSyncHandle } = makeFakeTab({
      evalShow: async () => { syncOrder.push('show'); return { drawn: true, box: { left: 10, top: 10, width: 40, height: 20 } }; },
      evalHide: async () => { syncOrder.push('hide'); return { hidden: true }; },
    });
    hlSync.onDispatch(makeSyncHandle(), {}, { name: 'click' }, { x: 20, y: 20 }, Promise.resolve());
    const clearedSync = await hlSync.clearForCapture(syncPage.guid);
    assert.equal(clearedSync.clean, true);
    assert.deepEqual(syncOrder, ['show', 'hide']);
    clearedSync.release();
  }

  // 2) clearForCapture waits for an already in-flight show before hiding
  let resolveShow;
  const order = [];
  const hl = new AgentHighlight({ holdMs: 1450, fadeMs: 300, hideTimeoutMs: 500 });
  const { page, makeHandle } = makeFakeTab({
    evalShow: () => new Promise((r) => {
      resolveShow = () => {
        order.push('show-done');
        r({ drawn: true, box: { left: 10, top: 10, width: 40, height: 20 } });
      };
    }),
    evalHide: async () => {
      order.push('hide');
      return { hidden: true };
    },
  });
  hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 20, y: 20 }, Promise.resolve());
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(typeof resolveShow, 'function', 'show is already in flight');
  const clearing = hl.clearForCapture(page.guid);
  await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(order, [], 'hide waits for inflightShow');
  resolveShow();
  const cleared = await clearing;
  assert.deepEqual(order, ['show-done', 'hide']);
  assert.equal(cleared.clean, true);
  cleared.release();
});

test('AgentHighlight: clearAll on close asks every dirty frame to hide before it returns, past a stuck queue; without close it waits its turn', async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  {
    // A show Chrome never answers holds the tab's queue for commandTimeoutMs. Closing does not wait for it: the hide
    // (a later sequence number, so it wins in the page) is asked synchronously, in the main frame and in the iframe
    // that holds a ring, with no frame wait; the returned promise settles within hideTimeoutMs although no hide answers.
    const hides = [];
    const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 80, commandTimeoutMs: 5_000 });
    const { page, mainFrame, makeHandle } = makeFakeTab({
      guid: 'page@closing',
      evalShow: () => new Promise(() => {}),
      evalHide: (_fn, arg) => { hides.push({ frame: 'main', ...arg }); return new Promise(() => {}); },
    });
    const child = { existingContext: () => ({ evaluate: (_fn, arg) => { hides.push({ frame: 'child', ...arg }); return new Promise(() => {}); } }) };
    hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 5, y: 5 }, Promise.resolve());
    hl.onDispatch(makeHandle(child), {}, { name: 'click' }, { x: 6, y: 6 }, Promise.resolve());
    await sleep(10);
    assert.ok(mainFrame);
    const started = Date.now();
    const closing = hl.clearAll();
    assert.deepEqual(hides.map((h) => h.frame).sort(), ['child', 'main'], 'both dirty frames were asked before clearAll returned');
    assert.ok(hides.every((h) => h.waitFrame === false), 'no frame wait while closing');
    assert.ok(hides.every((h) => h.seq > 2), 'the hide outranks both shows');
    assert.equal(hl.state(page.guid), null, 'the tab records are gone at once');
    hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 7, y: 7 }, Promise.resolve());
    assert.equal(await closing, undefined);
    assert.ok(Date.now() - started < 1_000, 'bounded by hideTimeoutMs, not by the stuck show');
    assert.equal(hides.length, 2, 'nothing new after close');
  }
  {
    // A frame whose context lookup throws makes no rejection come out of clearAll.
    const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 50, commandTimeoutMs: 50 });
    const { makeHandle } = makeFakeTab({ guid: 'page@throws', evalShow: async () => ({ drawn: true, box: { left: 1, top: 1, width: 10, height: 10 } }) });
    const broken = { existingContext: () => { throw new Error('frame gone'); } };
    hl.onDispatch(makeHandle(broken), {}, { name: 'click' }, { x: 5, y: 5 }, Promise.resolve());
    await sleep(5);
    assert.equal(await hl.clearAll(), undefined);
  }
  {
    // Switched off mid-session (close: false): the hide waits behind the stuck show in that tab's queue.
    const hides = [];
    const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 1_000, commandTimeoutMs: 120 });
    const { page, makeHandle } = makeFakeTab({
      guid: 'page@switch-off',
      evalShow: () => new Promise(() => {}),
      evalHide: async (_fn, arg) => { hides.push(arg.seq); return { hidden: true }; },
    });
    hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 5, y: 5 }, Promise.resolve());
    await sleep(5);
    const switching = hl.clearAll({ close: false });
    assert.equal(hides.length, 0, 'not asked past the queue');
    await switching;
    assert.equal(hides.length, 1, 'asked after the show gave up');
    assert.notEqual(hl.state(page.guid), null, 'the tab record stays');
  }
});

test('AgentHighlight: a ring that mounts late, or whose show times out, stays dirty until a hide is confirmed', async () => {
  // holdMs + fadeMs = 50 ms: a forget timer counted from dispatch would have dropped the frame long before the ring mounts.
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  {
    const hides = [];
    let resolveShow;
    const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 200, commandTimeoutMs: 1000 });
    const { page, makeHandle } = makeFakeTab({
      guid: 'page@late',
      evalShow: () => new Promise((r) => { resolveShow = r; }),
      evalHide: async (_fn, arg) => { hides.push(arg.seq); return { hidden: true }; },
    });
    hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 5, y: 5 }, Promise.resolve());
    await sleep(350);
    resolveShow({ drawn: true, box: { left: 1, top: 2, width: 30, height: 20 } });
    await sleep(60);
    assert.equal(hl.state(page.guid)?.shown, true, 'still counted as possibly drawn');
    const cleared = await hl.clearForCapture(page.guid);
    assert.equal(hides.length, 1, 'the capture sent a hide for the late ring');
    assert.equal(cleared.clean, true);
    cleared.release();
    // Once a hide is confirmed, the next capture has nothing to do.
    const again = await hl.clearForCapture(page.guid);
    assert.equal(hides.length, 1);
    assert.equal(again.clean, true);
    again.release();
  }
  {
    // The server gives up on the show; the page may still draw it later. The frame stays dirty: the capture hides it, and
    // reports the ring when that hide cannot be confirmed either.
    let hideAnswers = true;
    let hides = 0;
    const hl = new AgentHighlight({ holdMs: 40, fadeMs: 10, hideTimeoutMs: 60, commandTimeoutMs: 30 });
    const { page, makeHandle } = makeFakeTab({
      guid: 'page@show-timeout',
      evalShow: () => new Promise(() => {}),
      evalHide: () => { hides += 1; return hideAnswers ? Promise.resolve({ hidden: true }) : new Promise(() => {}); },
    });
    hl.onDispatch(makeHandle(), {}, { name: 'click' }, { x: 5, y: 5 }, Promise.resolve());
    await sleep(350);
    assert.match(hl.state(page.guid)?.problem, /showHighlightInPage: no answer/);
    hideAnswers = false;
    const stuck = await hl.clearForCapture(page.guid);
    assert.equal(hides, 1);
    assert.equal(stuck.clean, false);
    assert.match(captureNote(stuck), /Agent click highlight/);
    stuck.release();
    hideAnswers = true;
    await sleep(10);
    const confirmed = await hl.clearForCapture(page.guid);
    assert.equal(hides, 2);
    assert.equal(confirmed.clean, true);
    confirmed.release();
  }
});

test('AgentHighlight: a show is asked while the handle is valid, a drag only after its release, and an old subframe ring is hidden with a frame wait', async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  // Playwright disposes the element handle once its action returns; a disposed handle fails the way the pinned
  // evaluateExpression does, after the evaluation's own awaits.
  const handleFor = (page, frame, calls, label) => {
    const handle = {
      _page: page,
      _frame: frame,
      disposed: false,
      evaluateInUtility: async () => {
        await null;
        await null;
        if (handle.disposed)
          throw new Error('JSHandle is disposed!');
        calls.push(label);
        return { drawn: true, box: { left: 1, top: 1, width: 10, height: 10 } };
      },
    };
    return handle;
  };
  {
    const calls = [];
    const hides = [];
    let releaseHideA;
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 500, commandTimeoutMs: 500 });
    const page = new EventEmitter();
    page.guid = 'page@handle';
    const frameA = { existingContext: () => ({ evaluate: (_fn, arg) => { hides.push({ who: 'A', waitFrame: arg.waitFrame }); return new Promise((r) => { releaseHideA = () => r({ hidden: true }); }); } }) };
    const frameB = { existingContext: () => ({ evaluate: async (_fn, arg) => { hides.push({ who: 'B', waitFrame: arg.waitFrame }); return { hidden: true }; } }) };
    page.mainFrame = () => frameA;

    hl.onDispatch(handleFor(page, frameA, calls, 'A'), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    await sleep(10);
    hl.onDispatch(handleFor(page, frameB, calls, 'B1'), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    await sleep(10);
    assert.equal(typeof releaseHideA, 'function', 'the old frame A hide is still in the queue');
    // Another click while that hide waits; its handle is disposed as soon as the action returns.
    const handleB2 = handleFor(page, frameB, calls, 'B2');
    hl.onDispatch(handleB2, {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    setTimeout(() => { handleB2.disposed = true; }, 0);
    await sleep(20);
    assert.deepEqual(calls, ['A', 'B1', 'B2'], 'the last target was asked before its handle went');
    assert.equal(hl.state(page.guid)?.problem, '');
    releaseHideA();
    await sleep(10);
    assert.equal(hides[0].waitFrame, false, 'the main frame hide needs no frame wait');

    // Back to the main frame: the old subframe ring is hidden with a frame wait, so a capture right after it cannot
    // catch the subframe's compositor still showing it.
    hl.onDispatch(handleFor(page, frameA, calls, 'A2'), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    await sleep(15);
    assert.deepEqual(plain(hides.at(-1)), { who: 'B', waitFrame: true });
  }
  {
    // browser_drag: Frame.dragAndDrop's "move and up" moves first and releases after; the target is shown only once
    // that perform settled, and not at all when it failed.
    const calls = [];
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 100, commandTimeoutMs: 100 });
    const { page, mainFrame } = makeFakeTab({ guid: 'page@drag' });
    let release;
    const performed = new Promise((r) => { release = r; });
    hl.onDispatch(handleFor(page, mainFrame, calls, 'drop'), {}, { name: 'move and up' }, { x: 1, y: 1 }, performed);
    await sleep(20);
    assert.deepEqual(calls, [], 'nothing shown while the move is still going out');
    release();
    await sleep(10);
    assert.deepEqual(calls, ['drop']);

    const failed = Promise.reject(new Error('mouse.move failed'));
    hl.onDispatch(handleFor(page, mainFrame, calls, 'failed-drop'), {}, { name: 'move and up' }, { x: 1, y: 1 }, failed);
    await failed.catch(() => {});
    await sleep(10);
    assert.deepEqual(calls, ['drop'], 'a drag whose move failed shows nothing');
  }
});

test('AgentHighlight: an older show answer (not drawn, or its context gone) never clears a later show asked in that frame', async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
  // A handle whose show answers only when the test says so.
  const handleOf = (page, frame, d) => ({ _page: page, _frame: frame, evaluateInUtility: () => d.promise });
  const drawn = { drawn: true, box: { left: 1, top: 1, width: 10, height: 10 } };
  const tab = (guid) => {
    const page = new EventEmitter();
    page.guid = guid;
    const hides = [];
    const frame = { existingContext: () => ({ evaluate: async (_fn, arg) => { hides.push(arg.seq); return { hidden: true }; } }) };
    page.mainFrame = () => frame;
    return { page, frame, hides };
  };
  for (const [label, older] of [
    ['a not-drawn answer', (d) => d.resolve({ drawn: false, reason: 'detached' })],
    ['a context-gone failure', (d) => d.reject(new Error('Execution context was destroyed, most likely because of a navigation'))],
  ]) {
    // Two clicks in the same frame: the first one's answer arrives after the second was asked, then the second draws.
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 200, commandTimeoutMs: 500 });
    const { page, frame, hides } = tab(`page@${label}`);
    const first = deferred();
    const second = deferred();
    hl.onDispatch(handleOf(page, frame, first), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    hl.onDispatch(handleOf(page, frame, second), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    older(first);
    await sleep(10);
    second.resolve(drawn);
    await sleep(10);
    assert.equal(hl.state(page.guid)?.shown, true, `${label}: the later ring is still counted`);
    const cleared = await hl.clearForCapture(page.guid);
    assert.equal(hides.length, 1, `${label}: the capture hid the later ring`);
    assert.equal(cleared.clean, true);
    cleared.release();
  }
});

test('AgentHighlight: a hide the page answers as stale confirms nothing', async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
  // A handle whose show answers only when the test says so.
  const handleOf = (page, frame, d) => ({ _page: page, _frame: frame, evaluateInUtility: () => d.promise });
  const drawn = { drawn: true, box: { left: 1, top: 1, width: 10, height: 10 } };
  const tab = (guid) => {
    const page = new EventEmitter();
    page.guid = guid;
    const hides = [];
    const frame = { existingContext: () => ({ evaluate: async (_fn, arg) => { hides.push(arg.seq); return { hidden: true }; } }) };
    page.mainFrame = () => frame;
    return { page, frame, hides };
  };
  {
    // A hide that the page answers as stale was not applied there (the page had seen a later sequence number): it
    // confirms nothing, so the capture reports the ring, and a later applied hide clears it.
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 200, commandTimeoutMs: 500 });
    const page = new EventEmitter();
    page.guid = 'page@stale-hide';
    const answers = [{ hidden: false, reason: 'stale' }, { hidden: true }];
    const frame = { existingContext: () => ({ evaluate: async () => answers.shift() }) };
    page.mainFrame = () => frame;
    const shown = deferred();
    hl.onDispatch(handleOf(page, frame, shown), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    shown.resolve(drawn);
    await sleep(10);
    const stale = await hl.clearForCapture(page.guid);
    assert.equal(stale.clean, false, 'a stale hide is no confirmation');
    assert.match(captureNote(stale), /Agent click highlight/);
    stale.release();
    const applied = await hl.clearForCapture(page.guid);
    assert.equal(applied.clean, true);
    assert.equal(answers.length, 0);
    applied.release();
  }
});

test('AgentHighlight: an older hide confirmation leaves a frame counted for a show asked there after it', async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
  // A handle whose show answers only when the test says so.
  const handleOf = (page, frame, d) => ({ _page: page, _frame: frame, evaluateInUtility: () => d.promise });
  const drawn = { drawn: true, box: { left: 1, top: 1, width: 10, height: 10 } };
  const tab = (guid) => {
    const page = new EventEmitter();
    page.guid = guid;
    const hides = [];
    const frame = { existingContext: () => ({ evaluate: async (_fn, arg) => { hides.push(arg.seq); return { hidden: true }; } }) };
    page.mainFrame = () => frame;
    return { page, frame, hides };
  };
  {
    // Click in frame B, then in frame A: A's show hides B's old ring with A's sequence number. Before that hide
    // answers, the agent clicks in B again. The old hide's confirmation must leave B counted for the new show.
    const hl = new AgentHighlight({ holdMs: 500, fadeMs: 100, hideTimeoutMs: 300, commandTimeoutMs: 500 });
    const page = new EventEmitter();
    page.guid = 'page@old-hide';
    const hidesA = [];
    const hidesB = [];
    let answerOldHide;
    const frameA = { existingContext: () => ({ evaluate: async (_fn, arg) => { hidesA.push(arg.seq); return { hidden: true }; } }) };
    const frameB = { existingContext: () => ({ evaluate: (_fn, arg) => {
      hidesB.push(arg.seq);
      if (hidesB.length === 1)
        return new Promise((r) => { answerOldHide = () => r({ hidden: true }); });
      return Promise.resolve({ hidden: true });
    } }) };
    page.mainFrame = () => frameA;
    const b1 = deferred();
    const a1 = deferred();
    const b2 = deferred();
    hl.onDispatch(handleOf(page, frameB, b1), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    b1.resolve(drawn);
    await sleep(5);
    hl.onDispatch(handleOf(page, frameA, a1), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    a1.resolve(drawn);
    await sleep(5);
    assert.equal(typeof answerOldHide, 'function', 'the hide of B for A\'s show is on its way');
    hl.onDispatch(handleOf(page, frameB, b2), {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    answerOldHide();
    await sleep(5);
    b2.resolve(drawn);
    await sleep(10);
    const cleared = await hl.clearForCapture(page.guid);
    assert.equal(hidesB.length, 2, 'the capture hid B again, for the show asked after the old hide');
    assert.ok(hidesB[1] > hidesB[0]);
    assert.equal(cleared.clean, true);
    cleared.release();
  }
});
