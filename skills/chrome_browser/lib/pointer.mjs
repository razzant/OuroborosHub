// The agent's pointer mark: where the last pointer input in a tab was actually dispatched.
//
// The patched pointer path (see the patch, hunk 3) hands over the point of every non-trial pointer input as it is
// dispatched: click, dblclick, hover and both phases of a drag, whatever the hit-target interceptor did. The point is
// Playwright's own: CSS pixels of the main frame's viewport, an iframe's offset already added (pinned coreBundle.js,
// FrameSession._getContentQuads). Keyboard input, browser_drop's synthetic DragEvent and select/fill have no point
// and get no mark.
//
// The mark is drawn by Chrome's DevTools overlay on the tab's existing debugger session (DOM.enable, Overlay.enable,
// Overlay.highlightQuad), the session the official extension already relays: no element is added to the page, no
// page script sees it, and it does not take pointer events. It is painted after the input settles, never before it,
// and never delays or repeats it: a failure to draw is recorded and nothing else happens. A tab in the background
// paints nothing; the owner sees the mark when they look at that tab, until it expires, the agent's next input moves
// it, the page navigates, or the connection ends. (Chrome may also drop it when a real mouse moves over that tab.)
//
// One chain of overlay commands per tab keeps a show, a hide before a capture, an expiry and a cleanup in order; no step
// in it waits for an input, so a hide is never held up behind an input that has not ended. What may be on screen is
// tracked apart from what the agent last pointed at: a highlight counts as possibly drawn from the moment it is sent,
// whatever Chrome answers, and stops counting only when Chrome confirms a hide. A screenshot of a tab first waits for
// that chain and a hide, within a bound, and holds a fence, also in a tab that has no mark yet: no mark is drawn in that
// tab until the capture gives it back. If the hide is not confirmed the capture still goes ahead and its result says that
// the mark may be in the image and where (captureNote): a drawing problem never withholds observation. The frame captured
// before an input (InputFramePreparer) is discarded unseen and does not wait for any of this. A disconnect closes the
// marks before it hides them: an input still dispatched by a call that outlives its connection draws nothing until the
// server opens them again for the next call.

export const POINTER_TTL_MS = 15_000;
export const POINTER_HIDE_TIMEOUT_MS = 1_000;
// An overlay command Chrome does not answer within this is treated as failed, with what it may have drawn still counted.
export const POINTER_COMMAND_TIMEOUT_MS = 3_000;
const MARK = { color: { r: 233, g: 30, b: 140, a: 0.9 }, outlineColor: { r: 255, g: 255, b: 255, a: 1 } };

// An arrow head with its tip exactly at the dispatch point, in main-frame viewport CSS pixels. Overlay.highlightQuad
// takes four points, so this is the classic pointer's outline reduced to a dart.
export function arrowQuad({ x, y }) {
  return [x, y, x, y + 18, x + 5, y + 13.5, x + 12.5, y + 12.5];
}

function sessionOf(page) {
  return page?.delegate?._mainFrameSession?._client;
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

export class AgentPointer {
  constructor({ ttlMs = POINTER_TTL_MS, hideTimeoutMs = POINTER_HIDE_TIMEOUT_MS, commandTimeoutMs = POINTER_COMMAND_TIMEOUT_MS } = {}) {
    this._ttlMs = ttlMs;
    this._hideTimeoutMs = hideTimeoutMs;
    this._commandTimeoutMs = commandTimeoutMs;
    // By the guid Playwright gives the page; the server and client objects of one page share it.
    this._tabs = new Map();
    // False from a disconnect until the server's next page tool call (open()).
    this._open = true;
  }

  _entryFor(guid) {
    let entry = this._tabs.get(guid);
    if (!entry) {
      // point: where the agent last pointed (null once expired or navigated); seq counts inputs and expiries, and settled
      // is the seq whose input has ended. drawn: what may be on screen, from the moment a highlight is sent until Chrome
      // confirms a hide; drawnSeq: the input it was drawn for. fence: captures of this tab in flight.
      entry = { guid, session: null, enabled: null, chain: Promise.resolve(), seq: 0, settled: 0, point: null, drawn: null, drawnSeq: 0, fence: 0, action: '', timer: null, expiresAt: 0, problem: '', listening: false };
      this._tabs.set(guid, entry);
    }
    return entry;
  }

  _entry(page) {
    const entry = this._entryFor(page.guid);
    if (!entry.listening && typeof page.on === 'function') {
      entry.listening = true;
      // A new document has its own geometry: the old point means nothing there. Whatever kept the overlay from being
      // enabled is asked again there.
      page.on('internalframenavigatedtonewdocument', (frame) => {
        if (frame !== page.mainFrame?.())
          return;
        if (entry.enabled === false)
          entry.enabled = null;
        this._expire(entry);
      });
      page.on('close', () => this._forget(entry));
    }
    return entry;
  }

  async _send(entry, method, params) {
    const answer = await bounded(entry.session.send(method, params), this._commandTimeoutMs);
    if (answer === 'timeout')
      throw new Error(`${method}: no answer from Chrome within ${this._commandTimeoutMs} ms`);
    return answer;
  }

  _enqueue(entry, step) {
    entry.chain = entry.chain.then(step).catch((error) => {
      entry.problem = String(error?.message || error).slice(0, 200);
    });
    return entry.chain;
  }

  // Called synchronously from the patched pointer path. Never throws, never waits.
  dispatched(page, action, point, performed) {
    try {
      if (!this._open)
        return;
      const session = sessionOf(page);
      if (!page?.guid || !session || !point || !Number.isFinite(point.x) || !Number.isFinite(point.y))
        return;
      const entry = this._entry(page);
      if (entry.session !== session) {
        // Playwright keeps one session per page, so this is a first input (or a reused guid): the overlay starts off.
        entry.session = session;
        entry.enabled = null;
        entry.drawn = null;
      }
      entry.seq += 1;
      const seq = entry.seq;
      entry.point = { x: point.x, y: point.y };
      entry.action = action?.name || '';
      // The input is waited for here, outside the tab's chain; only its show joins the chain, once it has ended.
      Promise.resolve(performed).then(() => 'done', () => 'failed').then(() => {
        if (entry.seq !== seq || !entry.point || this._tabs.get(entry.guid) !== entry)
          return;
        entry.settled = seq;
        // The mark lasts from the end of this input, not from its last redraw after a capture.
        entry.expiresAt = Date.now() + this._ttlMs;
        this._enqueue(entry, () => this._show(entry, seq));
      });
    } catch {
      // A mark that cannot be scheduled is not a reason to touch the input.
    }
  }

  async _show(entry, seq) {
    if (entry.enabled === null) {
      try {
        await this._send(entry, 'DOM.enable', {});
        await this._send(entry, 'Overlay.enable', {});
        entry.enabled = true;
      } catch (error) {
        entry.enabled = false;
        entry.problem = `the overlay could not be enabled: ${String(error?.message || error).slice(0, 160)}`;
      }
    }
    // Checked with nothing awaited before the highlight is counted: a capture that began meanwhile holds the fence, and
    // release() draws the mark again. Only a point whose input has ended is drawn.
    const left = entry.expiresAt - Date.now();
    if (!entry.enabled || entry.fence || entry.seq !== seq || entry.settled !== seq || !entry.point || left <= 0)
      return;
    entry.drawn = { ...entry.point };
    entry.drawnSeq = seq;
    clearTimeout(entry.timer);
    // The expiry of this mark. A newer input pending by then keeps its point and is drawn when it ends; only this mark
    // is hidden, unless a newer one has replaced it on screen meanwhile.
    entry.timer = setTimeout(() => {
      if (entry.seq === seq) {
        entry.point = null;
        entry.seq += 1;
      }
      this._enqueue(entry, () => (entry.drawnSeq === seq ? this._hide(entry) : undefined));
    }, left);
    entry.timer.unref?.();
    await this._send(entry, 'Overlay.highlightQuad', { quad: arrowQuad(entry.drawn), ...MARK });
  }

  // Sent whenever something may be on screen, also after a highlight Chrome refused or did not answer.
  async _hide(entry) {
    if (!entry.drawn || !entry.session)
      return;
    await this._send(entry, 'Overlay.hideHighlight', {});
    entry.drawn = null;
  }

  _expire(entry) {
    clearTimeout(entry.timer);
    entry.point = null;
    entry.seq += 1;
    this._enqueue(entry, () => this._hide(entry));
  }

  _forget(entry) {
    clearTimeout(entry.timer);
    entry.point = null;
    entry.seq += 1;
    this._tabs.delete(entry.guid);
  }

  // Before a capture of the tab with this guid. Resolves within the bound, never rejects. clean: false means a mark
  // may be in the image, at `point` when that is known. Until release() (call it exactly once, however the capture
  // ends) no mark is drawn in this tab, also for an input that begins during the capture in a tab that had none; then
  // the current one, if any, comes back.
  async clearForCapture(guid) {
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
      if (entry.point) {
        const seq = entry.seq;
        this._enqueue(entry, () => this._show(entry, seq));
      } else if (!entry.session && !entry.listening) {
        // Made only to hold this capture's fence: no input came, nothing to keep.
        this._tabs.delete(guid);
      }
    };
    await bounded(this._enqueue(entry, () => this._hide(entry)), this._hideTimeoutMs);
    // Clean only if nothing was sent since Chrome last confirmed a hide; the fence keeps it so until release().
    const drawn = entry.drawn;
    return { clean: !drawn, point: drawn ? { ...drawn } : null, release };
  }

  // On disconnect and shutdown, while the relay still runs: close the marks (a later input draws nothing until open()),
  // hide every mark, within the bound, and forget them all.
  async clearAll() {
    this._open = false;
    const entries = [...this._tabs.values()];
    for (const entry of entries) {
      clearTimeout(entry.timer);
      entry.point = null;
      entry.seq += 1;
    }
    this._tabs.clear();
    await bounded(Promise.all(entries.map((entry) => this._enqueue(entry, () => this._hide(entry)))), this._hideTimeoutMs);
  }

  // The server is about to run a page tool on a ready connection: its inputs are marked again.
  open() {
    this._open = true;
  }

  // What the mark of this tab is now, for tests and diagnostics.
  state(guid) {
    const entry = this._tabs.get(guid);
    return entry ? { point: entry.point, action: entry.action, shown: !!entry.drawn, enabled: entry.enabled, problem: entry.problem } : null;
  }
}

export function captureNote(cleared) {
  if (!cleared || cleared.clean)
    return '';
  const where = cleared.point ? ` with its tip at (${Math.round(cleared.point.x)}, ${Math.round(cleared.point.y)}) CSS pixels of the viewport` : ', where is not known';
  return `### Agent pointer mark\nThe agent's pointer mark could not be confirmed hidden before this capture, so the image may show it: a pink arrow${where}. It is drawn over the page by Chrome's overlay and is not page content.`;
}
