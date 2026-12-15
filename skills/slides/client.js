const PREFIX = '/api/extensions/slides/';
const CONTROL_TIMEOUT = 8_000;
const FILE_TIMEOUT = 60_000;

function path(route, params) {
    const query = params ? new URLSearchParams(params).toString() : '';
    return PREFIX + route + (query ? `?${query}` : '');
}

export function requestId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, '0')).join('');
}

export class SlidesError extends Error {
    constructor(message, code = '', refused = false) {
        super(message);
        this.code = code;
        this.refused = refused;
    }
}

export function slidesClient(bridge) {
    async function json(route, params, init = {}) {
        const response = await bridge.fetch(path(route, params), { timeoutMs: CONTROL_TIMEOUT, ...init });
        const data = await response.json();
        if (data?.ok === false) {
            throw new SlidesError(data.message || 'Slides refused the request.', data.code,
                response.status < 500 && !['store_busy', 'store_io'].includes(data.code));
        }
        if (!response.ok || data?.ok !== true) throw new SlidesError('Slides did not confirm the result.');
        return data;
    }
    return {
        get: (route, id, signal) => json(route, id ? { document_id: id } : null, { signal }),
        post: (route, body) => json(route, null, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        }),
        upload: (file, purpose, documentId) => json('upload', documentId
            ? { purpose, document_id: documentId } : { purpose }, {
            method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
            timeoutMs: FILE_TIMEOUT,
        }),
        async image(documentId, mediaId, signal) {
            const response = await bridge.fetch(path('media', { document_id: documentId, media_id: mediaId }), {
                signal, timeoutMs: CONTROL_TIMEOUT,
            });
            const mime = response.headers.get('Content-Type')?.split(';')[0];
            if (!response.ok || !['image/png', 'image/jpeg'].includes(mime)) {
                await response.body?.cancel();
                throw new SlidesError('This image could not be loaded.');
            }
            return response.blob();
        },
        async download(doc, format) {
            const suffix = format === 'pptx' ? '.pptx' : '.slides.json';
            const slug = Array.from(doc.title.replace(/[\\/:*?"<>|\u0000-\u001f\u007f]/g, '_').trim().replace(/^\.+/, '')).slice(0, 100).join('');
            const receipt = await bridge.download((slug || 'Slides') + suffix,
                path('export', { document_id: doc.id, format }));
            if (!receipt?.ok) throw new SlidesError(receipt?.error || 'The download could not be started.');
        },
    };
}

// One document, one serial writer. A prepared body survives an uncertain reply
// byte for byte. Only a known CAS refusal permits preparing a NEW request.
export class DeckWrites {
    constructor(api, change, applied, hasUnfinishedEdit = () => false) {
        this.api = api;
        this.change = change;
        this.applied = applied;
        this.hasUnfinishedEdit = hasUnfinishedEdit;
        this.pending = [];
        this.received = [];
        this.deferred = null;
        this.issue = null;
        this.timer = 0;
        this.flight = null;
        this.closing = false;
        this.probe = null;
    }

    use(snapshot) {
        this.snapshot = snapshot;
        this.revision = snapshot.document.revision;
    }

    get busy() { return Boolean(this.pending.length || this.received.length || this.flight); }

    enqueue(route, payload, options = {}) {
        if (!this.snapshot || this.closing || (this.issue && !options.finishEdit)) return false;
        const intent = { route, payload, ...options };
        const tail = this.pending.at(-1);
        if (intent.key && tail?.key === intent.key && !tail.body) {
            if (tail.textEdit && intent.textEdit) {
                // Coalesce the wire write, not the ordered edits that produced it.
                intent.textEdit = { base: tail.textEdit.base, changes: [...tail.textEdit.changes, ...intent.textEdit.changes] };
            }
            this.pending.pop();
        }
        this.pending.push(intent);
        this.probe?.abort();
        clearTimeout(this.timer);
        if (options.key) this.timer = setTimeout(() => this.flush(), 220);
        else this.flush();
        this.change();
        return true;
    }

    optimisticElement(element) {
        let result = element;
        const intents = this.received.map(({ intent }) => intent).concat(this.pending);
        for (const intent of intents) {
            for (const op of intent.payload.ops || []) {
                if (op.op === 'update_element' && op.element_id === element.id) result = { ...result, ...op.set };
            }
        }
        return result;
    }

    flush(refreshFirst = false) {
        clearTimeout(this.timer);
        if (this.issue || this.flight || this.closing === 'done') return this.flight;
        if (this.deferred) {
            if (!this.pending.length) {
                if (!this.hasUnfinishedEdit()) this.adopt(this.deferred);
                return;
            }
            if (this.deferred.document.revision > this.revision) {
                this.issue = { kind: 'conflict' };
                this.change();
                return;
            }
            this.deferred = null;
        }
        this.flight = (refreshFirst ? this.readback() : this.write()).finally(() => {
            this.flight = null;
            this.change();
            // Text typed during the readback may be ready to save now.
            if ((this.pending.length || this.deferred && !this.hasUnfinishedEdit()) && !this.issue) this.flush();
        });
        return this.flight;
    }

    async write() {
        const id = this.snapshot.document.id;
        while (this.pending.length && this.closing !== 'done') {
            const intent = this.pending[0];
            intent.body ??= { ...intent.payload, document_id: id, expected_revision: this.revision, request_id: requestId() };
            let result;
            try {
                result = await this.api.post(intent.route, intent.body);
                if (intent.route === 'delete' ? result.deleted !== true : !Number.isSafeInteger(result.revision)) {
                    throw new SlidesError('Slides did not confirm the change.');
                }
            } catch (error) {
                this.issue = { kind: error.code === 'stale_revision' ? 'conflict' : error.refused ? 'rejected' : 'unknown', error };
                return;
            }
            this.pending.shift();
            if (intent.route === 'delete') {
                this.applied([{ intent, result }]);
                return;
            }
            this.received.push({ intent, result });
            this.revision = result.revision;
        }
        if (this.received.length && !this.closing) await this.readback();
    }

    async readback() {
        const read = new AbortController();
        this.reading = read;
        try {
            const next = await this.api.get('document', this.snapshot.document.id, read.signal);
            if (this.closing) return;
            if (next.document.revision < this.revision) throw new SlidesError('Waiting for the saved revision.');
            if (next.document.revision > this.revision && this.pending.length) this.issue = { kind: 'conflict' };
            // Keep the editor that a composition or inspector edit started
            // in. The receipt is already known; release the read on commit
            // or cancellation, without reposting or waiting on another poll.
            else if (this.hasUnfinishedEdit()) this.deferred = next;
            else this.adopt(next);
        } catch (error) {
            if (!this.closing) this.issue = { kind: error.code === 'not_found' ? 'missing' : 'refresh', error };
        } finally {
            this.reading = null;
        }
    }

    adopt(snapshot) {
        this.deferred = null;
        this.use(snapshot);
        this.applied(this.received.splice(0));
    }

    async poll(canAdopt) {
        if (!this.snapshot || this.busy || this.issue || this.closing || this.probe) return false;
        const probe = new AbortController();
        this.probe = probe;
        const id = this.snapshot.document.id;
        try {
            const result = await this.api.get('revision', id, probe.signal);
            if (result.revision === this.revision || this.busy || !canAdopt()) return false;
            const snapshot = await this.api.get('document', id, probe.signal);
            if (this.busy || this.issue || this.closing || probe.signal.aborted || !canAdopt()) return false;
            this.adopt(snapshot);
            return true;
        } finally {
            if (this.probe === probe) this.probe = null;
        }
    }

    retry() {
        const kind = this.issue?.kind;
        if (!['unknown', 'refresh'].includes(kind) || this.flight) return;
        this.issue = null;
        // Re-read a confirmed write, never send it again. If another edit was
        // queued behind it, check for concurrent changes before sending that edit.
        this.flush(kind === 'refresh');
        this.change();
    }

    async current() {
        const issue = this.issue;
        if (!issue || !['conflict', 'rejected'].includes(issue.kind)) return null;
        const snapshot = await this.api.get('document', this.snapshot.document.id);
        return this.issue === issue ? snapshot : null;
    }

    // An explicit choice made after reviewing both versions. The UI only offers
    // "apply" for stable targets and edits which still have a meaning there.
    resolve(snapshot, intents = []) {
        if (!['conflict', 'rejected'].includes(this.issue?.kind)) return;
        this.pending = intents.map(({ body, ...intent }) => intent);
        this.issue = null;
        this.adopt(snapshot);
        if (this.pending.length) this.flush();
        this.change();
    }

    async dispose() {
        this.closing = true;
        clearTimeout(this.timer);
        this.probe?.abort();
        // The receipt already advanced the revision. Give queued edits the
        // close window; only cancel the read, never a POST awaiting its receipt.
        this.reading?.abort();
        let deadline;
        const limit = new Promise((resolve) => { deadline = setTimeout(resolve, 850); });
        await Promise.race([(async () => {
            await this.flight;
            if (this.pending.length && !this.issue) await this.flush();
        })(), limit]);
        clearTimeout(deadline);
        this.closing = 'done';
    }
}
