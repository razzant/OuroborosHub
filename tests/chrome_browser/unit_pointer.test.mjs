// The agent's pointer mark (skills/chrome_browser/lib/pointer.mjs) against a stand-in debugger session.
//
// What Chrome draws, whether a background tab shows it later, and whether Overlay commands pass the official
// extension's relay are not established here: the session below states its answers. These tests check the order and
// the failure rules: drawn only after the input settled, at the dispatch point, never in the way of the input, hidden
// before a capture or reported as possibly in it, gone after expiry, navigation and disconnect.
import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { AgentPointer, arrowQuad, captureNote } from '../../skills/chrome_browser/lib/pointer.mjs';
import { createPointerHooks } from '../../skills/chrome_browser/lib/input.mjs';

const tick = () => new Promise((resolve) => setImmediate(resolve));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// A server-side page as the patched pointer path hands it over: its guid, its main frame and the main frame's session.
function fakePage(guid = 'page@a', { refuse = {}, hang = {} } = {}) {
  const page = new EventEmitter();
  const sent = [];
  const main = { name: 'main' };
  const client = {
    send: async (method, params) => {
      sent.push({ method, params });
      if (hang[method])
        return await new Promise(() => {});
      if (refuse[method])
        throw new Error(refuse[method]);
      return {};
    },
  };
  Object.assign(page, { guid, delegate: { _mainFrameSession: { _client: client } }, mainFrame: () => main });
  return { page, sent, main, methods: () => sent.map((entry) => entry.method) };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test('the mark is drawn only once the input settled, with its tip at the dispatch point', async () => {
  const pointer = new AgentPointer();
  const { page, sent, methods } = fakePage();
  const input = deferred();
  pointer.dispatched(page, { name: 'click' }, { x: 120, y: 48 }, input.promise);
  await tick();
  assert.deepEqual(methods(), [], 'nothing is sent while the input is still being dispatched');
  input.resolve();
  await sleep(5);
  assert.deepEqual(methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad']);
  const quad = sent[2].params.quad;
  assert.deepEqual(quad.slice(0, 2), [120, 48], 'the arrow tip is the dispatch point');
  assert.deepEqual(quad, arrowQuad({ x: 120, y: 48 }));
  assert.deepEqual(pointer.state('page@a'), { point: { x: 120, y: 48 }, action: 'click', shown: true, enabled: true, problem: '' });
  // A second input moves the mark; the overlay is enabled once per session.
  pointer.dispatched(page, { name: 'hover' }, { x: 5, y: 6 }, Promise.resolve());
  await sleep(5);
  assert.deepEqual(methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad', 'Overlay.highlightQuad']);
  assert.deepEqual(sent[3].params.quad.slice(0, 2), [5, 6]);
});

test('an input that failed after it was dispatched is still marked, and only the latest of several pending inputs is drawn', async () => {
  const pointer = new AgentPointer();
  const { page, sent } = fakePage();
  const first = deferred();
  pointer.dispatched(page, { name: 'click' }, { x: 1, y: 1 }, first.promise);
  pointer.dispatched(page, { name: 'click' }, { x: 2, y: 2 }, Promise.reject(new Error('reply lost')));
  first.resolve();
  await sleep(5);
  const drawn = sent.filter((entry) => entry.method === 'Overlay.highlightQuad').map((entry) => entry.params.quad.slice(0, 2));
  assert.deepEqual(drawn, [[2, 2]]);
});

test('a refused overlay, a missing session or a bad point draw nothing and never throw into the input', async () => {
  const pointer = new AgentPointer();
  const refused = fakePage('page@r', { refuse: { 'Overlay.enable': 'Overlay not allowed' } });
  pointer.dispatched(refused.page, { name: 'click' }, { x: 3, y: 4 }, Promise.resolve());
  await sleep(5);
  assert.deepEqual(refused.methods(), ['DOM.enable', 'Overlay.enable']);
  assert.match(pointer.state('page@r').problem, /could not be enabled: Overlay not allowed/);
  assert.equal(pointer.state('page@r').shown, false);
  const cleared = await pointer.clearForCapture('page@r');
  assert.equal(cleared.clean, true, 'nothing was drawn, so the capture is clean');
  assert.doesNotThrow(() => pointer.dispatched({ guid: 'page@x' }, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve()));
  assert.doesNotThrow(() => pointer.dispatched(fakePage('page@n').page, { name: 'click' }, { x: Number.NaN, y: 1 }, Promise.resolve()));
  assert.doesNotThrow(() => pointer.dispatched(null, null, null, null));
  // The hook the patched path calls swallows even a pointer that throws.
  const hooks = createPointerHooks({ pointer: { dispatched() { throw new Error('boom'); } } });
  assert.equal(hooks.dispatched({ _page: refused.page }, {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve()), undefined);
  assert.equal(createPointerHooks().dispatched({}, {}, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve()), undefined);
});

test('a capture holds back a pending mark until it is given back, and the mark then comes back', async () => {
  const pointer = new AgentPointer();
  const { page, methods } = fakePage();
  const input = deferred();
  pointer.dispatched(page, { name: 'click' }, { x: 10, y: 20 }, input.promise);
  setTimeout(() => input.resolve(), 20);
  const cleared = await pointer.clearForCapture('page@a');
  assert.equal(cleared.clean, true);
  await sleep(40);
  assert.deepEqual(methods(), ['DOM.enable', 'Overlay.enable'], 'the input settled during the capture, and nothing was drawn');
  assert.equal(captureNote(cleared), '');
  cleared.release();
  cleared.release();
  await sleep(5);
  assert.deepEqual(methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad'], 'drawn once after the capture');
  assert.equal(pointer.state('page@a').shown, true);
  // A drawn mark is hidden before the next capture.
  const next = await pointer.clearForCapture('page@a');
  assert.equal(next.clean, true);
  assert.deepEqual(methods().slice(-1), ['Overlay.hideHighlight']);
  next.release();
  // A tab with no mark is clean at once.
  assert.equal((await pointer.clearForCapture('page@none')).clean, true);
});

test('a hide Chrome does not confirm in time, or refuses, leaves the capture going ahead with the mark disclosed', async () => {
  for (const fault of [{ hang: { 'Overlay.hideHighlight': true } }, { refuse: { 'Overlay.hideHighlight': 'gone' } }]) {
    const pointer = new AgentPointer({ hideTimeoutMs: 50 });
    const { page } = fakePage('page@h', fault);
    pointer.dispatched(page, { name: 'click' }, { x: 33.4, y: 7.6 }, Promise.resolve());
    await sleep(5);
    const started = Date.now();
    const cleared = await pointer.clearForCapture('page@h');
    assert.ok(Date.now() - started < 1000, 'the capture is not held up past the bound');
    assert.equal(cleared.clean, false);
    assert.match(captureNote(cleared), /may show it: a pink arrow with its tip at \(33, 8\) CSS pixels/);
    assert.doesNotThrow(() => cleared.release());
  }
});

test('the mark expires, and goes with a new main-frame document but not with a subframe navigation', async () => {
  const pointer = new AgentPointer({ ttlMs: 30 });
  const expiring = fakePage('page@e');
  pointer.dispatched(expiring.page, { name: 'click' }, { x: 1, y: 2 }, Promise.resolve());
  await sleep(80);
  assert.deepEqual(expiring.methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad', 'Overlay.hideHighlight']);
  assert.equal(pointer.state('page@e').point, null);

  const navigating = fakePage('page@n');
  const lasting = new AgentPointer();
  lasting.dispatched(navigating.page, { name: 'click' }, { x: 1, y: 2 }, Promise.resolve());
  await sleep(5);
  navigating.page.emit('internalframenavigatedtonewdocument', { name: 'child' });
  await sleep(5);
  assert.equal(lasting.state('page@n').shown, true, 'a subframe navigation leaves the mark');
  navigating.page.emit('internalframenavigatedtonewdocument', navigating.main);
  await sleep(5);
  assert.deepEqual(navigating.methods().slice(-1), ['Overlay.hideHighlight']);
  assert.deepEqual([lasting.state('page@n').point, lasting.state('page@n').shown], [null, false]);
  // A capture after it is clean and draws nothing again.
  const cleared = await lasting.clearForCapture('page@n');
  cleared.release();
  await sleep(5);
  assert.deepEqual(navigating.methods().slice(-1), ['Overlay.hideHighlight']);
});

test('disconnect hides every mark within the bound and forgets them; a closed tab is forgotten', async () => {
  const pointer = new AgentPointer({ hideTimeoutMs: 50 });
  const a = fakePage('page@1');
  const b = fakePage('page@2', { hang: { 'Overlay.hideHighlight': true } });
  pointer.dispatched(a.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
  pointer.dispatched(b.page, { name: 'click' }, { x: 2, y: 2 }, Promise.resolve());
  await sleep(5);
  const started = Date.now();
  await pointer.clearAll();
  assert.ok(Date.now() - started < 1000);
  assert.deepEqual(a.methods().slice(-1), ['Overlay.hideHighlight']);
  assert.deepEqual(b.methods().slice(-1), ['Overlay.hideHighlight']);
  assert.equal(pointer.state('page@1'), null);
  pointer.open();
  const c = fakePage('page@3');
  pointer.dispatched(c.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
  await sleep(5);
  assert.equal(pointer.state('page@3').shown, true);
  c.page.emit('close');
  assert.equal(pointer.state('page@3'), null);
});

// What may be on screen is kept apart from where the agent pointed: an expiry or a new document forgets the point, but a
// hide Chrome refused leaves the mark counted, and the next capture says where it may be.
test('an expiry or navigation whose hide fails leaves the next capture labelled with the mark it may show', async () => {
  for (const trigger of ['expiry', 'navigation']) {
    const pointer = new AgentPointer({ ttlMs: trigger === 'expiry' ? 20 : 60_000, hideTimeoutMs: 50 });
    const tab = fakePage('page@f', { refuse: { 'Overlay.hideHighlight': 'Target closed' } });
    pointer.dispatched(tab.page, { name: 'click' }, { x: 41, y: 52 }, Promise.resolve());
    await sleep(5);
    if (trigger === 'navigation')
      tab.page.emit('internalframenavigatedtonewdocument', tab.main);
    await sleep(60);
    assert.equal(pointer.state('page@f').point, null, `${trigger}: the point is forgotten`);
    assert.equal(pointer.state('page@f').shown, true, `${trigger}: the refused hide leaves the mark counted`);
    const cleared = await pointer.clearForCapture('page@f');
    assert.equal(cleared.clean, false, trigger);
    assert.deepEqual(cleared.point, { x: 41, y: 52 }, trigger);
    assert.match(captureNote(cleared), /a pink arrow with its tip at \(41, 52\)/, trigger);
    cleared.release();
  }
  // Never a contaminated capture without a label: with no point known, the note still says the mark may be there.
  assert.match(captureNote({ clean: false, point: null }), /may show it: a pink arrow, where is not known/);
});

test('a highlight Chrome refused or did not answer still counts as drawn: it is hidden before a capture, or the capture is labelled', async () => {
  const refused = new AgentPointer({ hideTimeoutMs: 100 });
  const r = fakePage('page@q', { refuse: { 'Overlay.highlightQuad': 'reply lost' } });
  refused.dispatched(r.page, { name: 'click' }, { x: 7, y: 8 }, Promise.resolve());
  await sleep(5);
  assert.equal(refused.state('page@q').shown, true);
  const afterRefusal = await refused.clearForCapture('page@q');
  assert.deepEqual(r.methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad', 'Overlay.hideHighlight'], 'the hide is sent, not skipped');
  assert.equal(afterRefusal.clean, true, 'clean once Chrome confirmed the hide');
  afterRefusal.release();

  const silent = new AgentPointer({ hideTimeoutMs: 50, commandTimeoutMs: 30 });
  const q = fakePage('page@s', { hang: { 'Overlay.highlightQuad': true, 'Overlay.hideHighlight': true } });
  silent.dispatched(q.page, { name: 'click' }, { x: 9, y: 10 }, Promise.resolve());
  await sleep(5);
  const afterSilence = await silent.clearForCapture('page@s');
  assert.equal(afterSilence.clean, false);
  assert.match(captureNote(afterSilence), /tip at \(9, 10\)/);
  afterSilence.release();
  await sleep(80);
  assert.match(silent.state('page@s').problem, /no answer from Chrome within 30 ms/, 'an unanswered command does not hold the tab\'s chain for ever');
});

test('an input dispatched while a capture is in flight is not drawn until the capture is given back, also with the overlay still being enabled', async () => {
  const pointer = new AgentPointer();
  const tab = fakePage('page@c');
  pointer.dispatched(tab.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
  await sleep(5);
  const cleared = await pointer.clearForCapture('page@c');
  assert.equal(cleared.clean, true);
  pointer.dispatched(tab.page, { name: 'click' }, { x: 2, y: 2 }, Promise.resolve());
  pointer.dispatched(tab.page, { name: 'hover' }, { x: 3, y: 3 }, Promise.resolve());
  await sleep(10);
  assert.deepEqual(tab.methods(), ['DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad', 'Overlay.hideHighlight'], 'nothing drawn while the capture runs');
  cleared.release();
  await sleep(5);
  const drawn = tab.sent.filter((entry) => entry.method === 'Overlay.highlightQuad').map((entry) => entry.params.quad.slice(0, 2));
  assert.deepEqual(drawn, [[1, 1], [3, 3]], 'only the newest point, after the capture');

  // A show already waiting for Chrome to enable the overlay when the capture begins does not draw during it.
  const slow = new AgentPointer();
  const enabling = deferred();
  const s = fakePage('page@e2');
  const send = s.page.delegate._mainFrameSession._client.send;
  s.page.delegate._mainFrameSession._client.send = async (method, params) => {
    if (method === 'Overlay.enable')
      await enabling.promise;
    return await send(method, params);
  };
  slow.dispatched(s.page, { name: 'click' }, { x: 4, y: 4 }, Promise.resolve());
  await sleep(5);
  const during = slow.clearForCapture('page@e2');
  enabling.resolve();
  const result = await during;
  assert.equal(result.clean, true);
  assert.deepEqual(s.methods(), ['DOM.enable', 'Overlay.enable'], 'enabled, but not drawn during the capture');
  result.release();
  await sleep(5);
  assert.deepEqual(s.methods().slice(-1), ['Overlay.highlightQuad']);
});

// The cases below are the full review's reproductions against the first 0.6.0 candidate; each failed there.

test('the first capture of a tab with no mark yet holds back an input that begins during it', async () => {
  const pointer = new AgentPointer();
  const tab = fakePage('page@first');
  const cleared = await pointer.clearForCapture('page@first');
  assert.equal(cleared.clean, true);
  pointer.dispatched(tab.page, { name: 'click' }, { x: 5, y: 6 }, Promise.resolve());
  await sleep(5);
  assert.ok(!tab.methods().includes('Overlay.highlightQuad'), 'nothing is drawn while the capture runs');
  cleared.release();
  await sleep(5);
  assert.deepEqual(tab.methods().slice(-1), ['Overlay.highlightQuad'], 'drawn once the capture gave the tab back');
  // A fence no input came to leaves nothing behind.
  const unused = await pointer.clearForCapture('page@unused');
  unused.release();
  assert.equal(pointer.state('page@unused'), null);
});

test('an input that has not ended holds up neither a capture\'s hide nor a disconnect\'s', async () => {
  for (const ending of ['capture', 'disconnect']) {
    const pointer = new AgentPointer({ hideTimeoutMs: 300 });
    const tab = fakePage('page@p');
    pointer.dispatched(tab.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
    await sleep(5);
    pointer.dispatched(tab.page, { name: 'click' }, { x: 2, y: 2 }, new Promise(() => {}));
    const started = Date.now();
    const cleared = ending === 'capture' ? await pointer.clearForCapture('page@p') : await pointer.clearAll();
    assert.ok(Date.now() - started < 200, `${ending}: the hide did not wait for the input (${Date.now() - started} ms)`);
    assert.deepEqual(tab.methods().slice(-1), ['Overlay.hideHighlight'], ending);
    if (ending === 'capture') {
      assert.equal(cleared.clean, true, 'Chrome confirmed the hide, so the capture is clean');
      cleared.release();
      await sleep(5);
      assert.deepEqual(tab.methods().slice(-1), ['Overlay.hideHighlight'], 'a point whose input has not ended is not drawn');
    }
  }
});

test('an older mark\'s expiry takes it down on time and keeps a newer pending point, drawn once its input ends', async () => {
  const pointer = new AgentPointer({ ttlMs: 30 });
  const tab = fakePage('page@t');
  pointer.dispatched(tab.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
  await sleep(5);
  const second = deferred();
  pointer.dispatched(tab.page, { name: 'click' }, { x: 2, y: 2 }, second.promise);
  await sleep(60);
  assert.deepEqual(tab.methods().slice(-1), ['Overlay.hideHighlight'], 'the first mark expired on time');
  assert.deepEqual(pointer.state('page@t').point, { x: 2, y: 2 }, 'the newer point is kept');
  second.resolve();
  await sleep(5);
  const drawn = tab.sent.filter((entry) => entry.method === 'Overlay.highlightQuad').map((entry) => entry.params.quad.slice(0, 2));
  assert.deepEqual(drawn, [[1, 1], [2, 2]]);
  // That newer mark has its own expiry, which the older timer did not cut short.
  await sleep(60);
  assert.deepEqual([pointer.state('page@t').point, tab.methods().slice(-1)[0]], [null, 'Overlay.hideHighlight']);
});

test('after a disconnect, an input that ends or begins late draws nothing until the server opens the marks again', async () => {
  const pointer = new AgentPointer({ hideTimeoutMs: 50 });
  const tab = fakePage('page@d');
  const pending = deferred();
  pointer.dispatched(tab.page, { name: 'click' }, { x: 1, y: 1 }, pending.promise);
  const closing = pointer.clearAll();
  pointer.dispatched(tab.page, { name: 'click' }, { x: 2, y: 2 }, Promise.resolve());
  pending.resolve();
  await closing;
  await sleep(10);
  assert.ok(!tab.methods().includes('Overlay.highlightQuad'), `nothing drawn after the disconnect began: ${tab.methods().join(', ')}`);
  pointer.open();
  pointer.dispatched(tab.page, { name: 'click' }, { x: 3, y: 3 }, Promise.resolve());
  await sleep(5);
  const drawn = tab.sent.filter((entry) => entry.method === 'Overlay.highlightQuad').map((entry) => entry.params.quad.slice(0, 2));
  assert.deepEqual(drawn, [[3, 3]], 'the next connection\'s input is drawn');
});

test('an overlay Chrome once refused to enable is asked again in the next document, and the next input there is drawn', async () => {
  const pointer = new AgentPointer();
  const tab = fakePage('page@o');
  let refusals = 1;
  const send = tab.page.delegate._mainFrameSession._client.send;
  tab.page.delegate._mainFrameSession._client.send = async (method, params) => {
    if (method === 'Overlay.enable' && refusals-- > 0) {
      tab.sent.push({ method, params });
      throw new Error('QA: a transient refusal');
    }
    return await send(method, params);
  };
  pointer.dispatched(tab.page, { name: 'click' }, { x: 1, y: 1 }, Promise.resolve());
  await sleep(5);
  assert.equal(pointer.state('page@o').enabled, false);
  pointer.dispatched(tab.page, { name: 'click' }, { x: 2, y: 2 }, Promise.resolve());
  await sleep(5);
  assert.deepEqual(tab.methods(), ['DOM.enable', 'Overlay.enable'], 'in the same document it is not asked again');
  tab.page.emit('internalframenavigatedtonewdocument', tab.main);
  pointer.dispatched(tab.page, { name: 'click' }, { x: 3, y: 3 }, Promise.resolve());
  await sleep(5);
  assert.deepEqual(tab.methods(), ['DOM.enable', 'Overlay.enable', 'DOM.enable', 'Overlay.enable', 'Overlay.highlightQuad']);
  assert.equal(pointer.state('page@o').enabled, true);
});
