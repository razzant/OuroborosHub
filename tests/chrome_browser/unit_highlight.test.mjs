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
  assert.equal(host.getAttribute('popover'), 'manual');
  assert.equal(host.getAttribute('role'), 'none');
  assert.equal(host.getAttribute('aria-hidden'), 'true');
  assert.equal(host.getAttribute('inert'), '');
  assert.equal(host.popoverOpen, true);
  assert.equal(host.shadowRoot, null, 'Shadow DOM is closed');
  assert.equal(host.styles.get('width')?.value, '0px');
  assert.equal(host.styles.get('height')?.value, '0px');
  assert.equal(host.styles.get('width')?.priority, 'important');

  const [ring] = host._closedShadow.children;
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
  for (const [prop, entry] of ring.styles.entries())
    assert.equal(entry.priority, 'important', `${prop} must be important`);

  assert.equal(ring.animations.length, 1);
  assert.equal(ring.animations[0].options.duration, 1750);
  assert.equal(ring.animations[0].keyframes[0].transform, 'scale(1.03)');
  assert.equal(ring.animations[0].keyframes[1].transform, 'scale(1)');
  assert.equal(ring.animations[0].keyframes[3].opacity, 0);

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
  assert.equal(ring1.animations.length, 0, 'prefers-reduced-motion skips Web Animations pulse');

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

  const host = makeNode('x-ob-highlight', { popover: 'manual', role: 'none', 'aria-hidden': 'true', inert: '' });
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
    assert.deepEqual(events, [], 'clearForCapture waits for slow showA');
    resolveShowA();
    const cleared = await clearing;
    assert.equal(cleared.clean, true);
    assert.equal(events[0].kind, 'showA-done');
    assert.equal(events[1].kind, 'hideA');
    assert.equal(events[1].waitFrame, false, 'main frame hide does not wait an extra rAF');
    assert.equal(events.some((e) => e.kind === 'showB'), false, 'superseded showB was skipped under fence');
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

  // 1) clearForCapture called synchronously before show starts skips the queued show cleanly (no hide RPC needed)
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
    assert.deepEqual(syncOrder, [], 'fenced before microtask runs: neither show nor hide RPC sent');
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
