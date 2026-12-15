import { DeckWrites, requestId, slidesClient } from './client.js';
import { clamp, mediaCache, objectLabel, objectName } from './canvas.js';
import { applyTextChange, characterCount, editorText, formatPatch, formatRange, runText, textChange, textProperties } from './text.js';
import { createView, fieldLabel, inputField, node } from './view.js';

const root = document.getElementById('root');
const bridge = window.OuroborosWidget;
const html = document.documentElement;
const deckMissing = 'This presentation is no longer available.';
const formatFields = ['font', 'size', 'color', 'align', 'valign'];
html.lang = 'en';
const applyTheme = (theme) => { html.dataset.theme = theme === 'dark' ? 'dark' : 'light'; };
if (!html.dataset.theme) applyTheme(window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
const stylesheet = node('link');
stylesheet.rel = 'stylesheet';
stylesheet.href = new URL('./slides.css', import.meta.url).href;
document.head.append(stylesheet);

if (!bridge) root.textContent = 'Open Slides in Ouroboros to edit a presentation.';
else mount();

function contrastingInk(background) {
    const [r, g, b] = background.slice(1).match(/../g).map((part) => {
        const v = parseInt(part, 16) / 255;
        return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b < 0.179 ? '#FFFFFF' : '#000000';
}

function mount() {
    const api = slidesClient(bridge);
    const media = mediaCache(api);
    const offTheme = bridge.onTheme?.(applyTheme);
    const noteDrafts = new Map();
    let write = null, slideId = null, elementId = null, selection = 0, dockTab = 'edit', zoom = 1;
    let present = false, loading = false, decks = null, inView = false, ended = false, dragging = false;
    let job = '', fault = '', feedback = '', imageMissing = false, connection = '', libraryFault = '';
    let fileTarget, beforeEdit, transient, focusField, pollTimer, shownDocument, openAgain;
    let navigation = 0;

    const deck = () => write?.snapshot?.document;
    const currentSlide = () => deck()?.slides.find((s) => s.id === slideId);
    const currentElement = () => {
        const element = currentSlide()?.elements.find((el) => el.id === elementId);
        return element && write.optimisticElement(element);
    };
    const draftKey = () => `${deck()?.id}/${elementId || slideId}`;
    const noteText = () => noteDrafts.get(draftKey())?.text || '';
    const recoveryDrafts = () => [...noteDrafts.values()].filter((draft) => draft.missing);
    const switching = () => Boolean(ended || loading || job);
    function activeContext() {
        const writer = write, epoch = navigation;
        return () => !ended && write === writer && navigation === epoch;
    }
    const pendingBody = () => write?.pending.some((entry) => !entry.text) || write?.received.some(({ intent }) => !intent.text);
    const blocked = () => Boolean(switching() || write?.busy || write?.issue || transient || dragging);
    const textBlocked = () => Boolean(switching() || write?.issue || pendingBody());
    const dirtyField = () => focusField?.el.isConnected &&
        (focusField.el.value !== focusField.original || focusField.el.validity.badInput) ? focusField.el : null;
    const unfinishedEdit = () => Boolean(transient || focusField?.format || dirtyField());
    const unsavedDraft = () => Boolean(write?.pending.length || transient || dirtyField());

    const view = createView(root, media, {
        stage: {
            select: selectObject,
            edit: (id) => selectObject(id, true),
            move: (sid, id, delta) => patch([{ op: 'update_element', slide_id: sid, element_id: id, set: delta }], 'Move or resize object'),
            canMove: () => !blocked(),
            gesture: (active) => { dragging = active; if (!active) render(); },
            imageMissing: () => {
                imageMissing = true;
                renderNotice();
            },
        },
        action, field, key, formatTarget,
    });
    stylesheet.addEventListener('load', render, { once: true });

    function renderNotice() {
        if (ended) return;
        const issue = write?.issue;
        if (issue?.kind === 'conflict') return view.notice('This presentation changed elsewhere. Your edit is still here.', 'warn', [
            ['review-conflict', 'Review changes'],
        ]);
        if (issue?.kind === 'unknown') return view.notice('Save not confirmed. Retry the same change before making another.', 'error', [
            ['retry-save', 'Retry save'],
        ]);
        if (issue?.kind === 'missing') return view.notice(deckMissing, 'warn', [
            unsavedDraft() ? ['review-conflict', 'Review changes'] : ['leave-missing', 'Back to presentations'],
        ]);
        if (issue?.kind === 'refresh') {
            const unsaved = unsavedDraft();
            return view.notice(unsaved ? 'Earlier changes were saved. Your newer edits are still here and have not been saved.'
                : 'Your change was saved, but Slides could not reload the presentation.', 'warn', [
                ['retry-save', unsaved ? 'Retry save' : 'Reload presentation'],
            ]);
        }
        if (issue?.kind === 'rejected') return view.notice(`Change refused. ${issue.error.message}`, 'error', [
            ['review-conflict', 'Review unsaved change'],
        ]);
        if (transient?.problem) return view.notice(transient.problem, 'warn', [['discard-text', 'Revert unsaved text']]);
        if (job || loading) return view.notice(job || 'Opening presentation…', 'info');
        if (openAgain) return view.notice(libraryFault, 'error', [['reopen-deck', 'Retry opening']]);
        if (fault) return view.notice(fault, 'error', [['dismiss', 'Dismiss']]);
        if (connection) return view.notice(connection, 'warn', [['check-updates', 'Check again']]);
        if (imageMissing) return view.notice('An image could not be loaded.', 'warn', [['retry-images', 'Reload images']]);
        if (feedback) return view.notice(feedback, 'info', [['dismiss', 'Dismiss']]);
        view.notice('');
    }

    function render() {
        if (ended) return;
        const doc = deck();
        view.recovery(present ? 0 : recoveryDrafts().length, switching());
        if (!doc) {
            view.library({ loading: switching(), message: job || fault || libraryFault, decks, openAgain });
            return;
        }
        const slide = currentSlide(), element = currentElement();
        if (shownDocument !== doc) {
            shownDocument = doc;
            media.use(doc.id);
            media.retain(new Set(doc.slides.flatMap((s) => s.elements.flatMap((el) => el.type === 'image' ? [el.media_id] : []))));
        }
        const dirty = dirtyField();
        const issue = write.issue?.kind;
        const issueStatus = { refresh: 'Saved', missing: 'Unavailable' }[issue];
        const status = issue ? (!unsavedDraft() && issueStatus) || 'Unsaved'
            : transient?.problem ? 'Unsaved' : write.busy && (!write.deferred || write.pending.length || write.flight) ? 'Saving…'
                : transient?.composing || dirty || write.deferred ? 'Editing…' : connection ? 'Offline' : 'Saved';
        view.editor({ doc, slide, element, blocked: blocked(), editBlocked: textBlocked(), dockTab, noteKey: draftKey(), note: noteText(), zoom, present,
            index: doc.slides.indexOf(slide), elementIndex: slide?.elements.findIndex((el) => el.id === element?.id) ?? -1,
            optimistic: (el) => write.optimisticElement(el), canUndo: write.snapshot.can_undo, canRedo: write.snapshot.can_redo, status,
            transient: Boolean(transient), composing: Boolean(transient?.composing), dirtyField: dirty });
        if (!dirty && focusField?.el.isConnected) focusField.original = focusField.el.value;
        renderNotice();
    }

    function pickSlide(id, user = true) {
        if (user && (switching() || transient || dragging)) return;
        if (id === slideId) return;
        if (user && (!commitField() || !deck()?.slides.some((s) => s.id === id))) return;
        slideId = id;
        elementId = null;
        if (user) selection++;
        beforeEdit = null;
        render();
    }

    function selectObject(id, text = false) {
        if (switching()) return false;
        if ((transient || dragging) && id !== elementId) return false;
        if (id !== elementId) {
            if (!commitField()) return false;
            if (!currentSlide()?.elements.some((el) => el.id === id)) id = null;
            elementId = id;
            selection++;
            beforeEdit = null;
        }
        if (text) dockTab = 'edit';
        render();
        if (text) view.textInput?.focus({ preventScroll: false });
        return true;
    }

    function applied(receipts) {
        if (ended) return;
        for (const { intent, result } of receipts) {
            if (intent.route === 'delete') {
                updateDraftTargets(deck().id);
                void showLibrary(false);
                return;
            }
            if (intent.noteKey && noteDrafts.get(intent.noteKey)?.text === intent.note) noteDrafts.delete(intent.noteKey);
            if (intent.select === selection) {
                const added = result.created?.[0];
                if (added) {
                    slideId = added.slide_id;
                    elementId = intent.selectElement ? added.element_ids[0] : null;
                    dockTab = 'edit';
                }
            }
        }
        const doc = deck();
        updateDraftTargets(doc.id, doc);
        const selectedSlide = elementId && slideForObject(doc, elementId);
        if (selectedSlide) slideId = selectedSlide.id;
        else elementId = null;
        if (!currentSlide()) slideId = doc.slides[0]?.id || null;
        if (!doc.slides.length && present) endPresentation();
        render();
        const edit = receipts.find(({ intent }) => intent.focusText && intent.select === selection);
        if (edit && view.textInput && !write?.pending.length) {
            view.textInput.focus();
            view.textInput.select();
        }
    }

    async function showLibrary(openOnly, message = '') {
        resetSelection();
        write?.probe?.abort();
        write = null;
        shownDocument = null;
        media.use(undefined);
        imageMissing = false;
        fault = '';
        libraryFault = message;
        openAgain = null;
        loading = true;
        render();
        try {
            const result = await api.get('session');
            if (ended) return;
            decks = result.documents;
            const ids = new Set(decks.map(({ id }) => id));
            for (const draft of noteDrafts.values()) if (!ids.has(draft.documentId)) draft.missing = true;
            if (openOnly && decks.length === 1) { await openDeck(decks[0].id); return; }
        } catch (error) { libraryFault = `Could not load presentations. ${error.message}`; }
        finally { loading = false; render(); }
    }

    async function openDeck(id) {
        // Keep the old deck disabled until the new snapshot has actually arrived.
        view.close();
        navigation++;
        fileTarget = null;
        write?.probe?.abort();
        openAgain = null;
        loading = true;
        render();
        try {
            const snapshot = await api.get('document', id);
            if (ended) return;
            resetSelection();
            fault = feedback = connection = libraryFault = '';
            slideId = snapshot.document.slides[0]?.id || null;
            updateDraftTargets(snapshot.document.id, snapshot.document);
            const writer = new DeckWrites(api, () => { if (write === writer) render(); }, (receipts) => {
                if (write === writer) applied(receipts);
            }, unfinishedEdit);
            writer.use(snapshot);
            write = writer;
            render();
        } catch (error) {
            if (!write && error.code === 'not_found') {
                updateDraftTargets(id);
                decks = decks?.filter((row) => row.id !== id);
                libraryFault = deckMissing;
            } else {
                openAgain = id;
                libraryFault = `Could not open this presentation. ${error.message}`;
            }
        }
        finally { loading = false; render(); }
    }

    function resetSelection() {
        navigation++;
        selection++;
        present = false;
        elementId = slideId = transient = beforeEdit = focusField = fileTarget = null;
        dockTab = 'edit'; zoom = 1;
        view.close();
        view.closeMenu();
    }

    function patch(ops, label, options = {}) {
        const { text, finishEdit } = options;
        if (switching() || (text ? textBlocked() && !finishEdit : blocked())) return false;
        feedback = fault = '';
        return write?.enqueue('patch', { ops: ops.map((op) => ({ ...op, manual: true })) }, { label, ...options });
    }

    function elementPatch(set, label, options) {
        if (!elementId) return false;
        return patch([{ op: 'update_element', slide_id: slideId, element_id: elementId, set }], label, options);
    }

    function textInput(target, inputType) {
        const element = currentElement();
        const finishEdit = Boolean(transient?.composing);
        if (element?.type !== 'text' || (textBlocked() && !finishEdit)) return;
        const value = target.value;
        try {
            const before = beforeEdit?.value === editorText(element.runs) ? beforeEdit : undefined;
            const change = textChange(element.runs, value, before, target.selectionEnd, inputType);
            const runs = change && applyTextChange(element.runs, change);
            transient = null;
            if (change) elementPatch({ runs }, 'Edit text', { text: true, key: `text:${element.id}`, finishEdit,
                textEdit: { base: runText(element.runs), changes: [change] } });
            else resumeReadback();
            render();
        } catch (error) {
            transient = { value, problem: error.message };
            render();
        } finally { beforeEdit = null; }
    }

    function formatTarget(property) {
        const element = currentElement(), field = view.textInput;
        if (element?.type !== 'text' || !field || textBlocked() || transient) return null;
        if (property !== 'align' && property !== 'valign' && view.needsTextSelection) return null;
        const start = field.selectionStart, end = field.selectionEnd;
        return { slideId, element, range: formatRange(element, property, start, end) };
    }

    function askForSelection() {
        feedback = 'The text changed. Select it again to format it.';
        renderNotice();
    }

    function formatText(property, value, bound, finishEdit = Boolean(bound)) {
        const target = bound || formatTarget(property);
        if (!target) {
            if (view.needsTextSelection) askForSelection();
            return;
        }
        const { element, range } = target;
        if (value === undefined) value = textProperties(element, range?.start, range?.end)[property] !== true;
        const format = { property, value, range };
        try {
            patch([{ op: 'update_element', slide_id: target.slideId, element_id: element.id, set: formatPatch(element, format) }],
                'Format text', { text: true, format, finishEdit });
        } catch (error) { fault = error.message; renderNotice(); }
    }

    function resumeReadback() {
        if (write?.received.length && !write.pending.length && !unfinishedEdit()) write.flush();
    }

    function fieldValue(target) {
        return target.type === 'number' ? target.valueAsNumber : target.type === 'color' ? target.value.toUpperCase() : target.value;
    }
    function validField(target, value) {
        return target.validity.valid && (typeof value !== 'number' || Number.isFinite(value))
            && (target.dataset.field !== 'font' || (Boolean(value.trim()) && characterCount(value) <= 120));
    }
    function commitField() {
        const input = dirtyField();
        if (input && ((!focusField.format && write.issue) || !validField(input, fieldValue(input)))) {
            fault = 'Finish editing the current field before changing the selection.';
            renderNotice();
            input.focus({ preventScroll: true });
            return false;
        }
        // A stage pointerdown changes selection before the browser would blur
        // the field. Deliver its native "change" while its target still exists.
        if (input || focusField?.format) focusField.el.blur();
        return true;
    }

    function saveField(target) {
        const name = target.dataset.field, value = fieldValue(target);
        const bound = focusField?.el === target ? focusField : null;
        if (bound?.original === target.value && !target.validity.badInput) return;
        if (!validField(target, value)) {
            fault = 'Enter a value in the range for this field.';
            renderNotice();
            return;
        }
        const format = bound?.format;
        if (bound) { bound.original = target.value; bound.format = null; }
        if (formatFields.includes(name)) formatText(name, value, format);
        else if (name === 'background') patch([{ op: 'update_slide', slide_id: slideId, set: { background: value } }], 'Change slide background');
        else elementPatch({ [name]: value }, `Change ${name}`);
        resumeReadback();
    }

    function field(type, target, event) {
        const name = target.dataset.field;
        if (name === 'text') {
            if (type === 'compositionstart' && !textBlocked()) {
                transient = { value: target.value, composing: true };
                beforeEdit = { start: target.selectionStart, end: target.selectionEnd, value: target.value };
            }
            if (type === 'beforeinput' && !transient?.composing) beforeEdit = { start: target.selectionStart, end: target.selectionEnd, value: target.value };
            if (type === 'input' && (event.isComposing || transient?.composing)) {
                transient = { value: target.value, composing: true };
                render();
            }
            else if (type === 'input' || type === 'compositionend') textInput(target, event.inputType);
            if (type === 'select') render();
            return;
        }
        if (name === 'note') {
            // Note drafts stay local, including the native change when the textarea blurs.
            if (type === 'input' && target.dataset.noteKey === draftKey()) {
                if (target.value) {
                    const doc = deck(), el = currentElement();
                    noteDrafts.set(target.dataset.noteKey, { documentId: doc.id, slideId, elementId: el?.id,
                        text: target.value, target: `${doc.title} · ${el ? objectLabel(el) : `Slide ${doc.slides.indexOf(currentSlide()) + 1}`}` });
                }
                else noteDrafts.delete(target.dataset.noteKey);
            }
            return;
        }
        if (type === 'focusin' && !['file', 'zoom', 'object'].includes(name)) {
            focusField = { el: target, original: target.value, format: formatFields.includes(name) ? formatTarget(name) : null };
        }
        if (focusField?.el === target) {
            if ((type === 'beforeinput' || type === 'input') && formatFields.includes(name)) focusField.format ??= formatTarget(name);
            if (type === 'focusout') {
                // Some native fields deliver change on blur. If it hasn't
                // arrived yet, finish the bound edit before releasing readback.
                if (focusField.format && dirtyField()) saveField(target);
                focusField = null;
                resumeReadback();
                render();
            }
        }
        if (type !== 'change') return;
        if (name === 'file') { if (target.files?.[0]) void receiveFile(target); return; }
        if (name === 'zoom') { zoom = Number(target.value); render(); return; }
        if (name === 'object') { selectObject(target.value || null); return; }
        saveField(target);
    }

    function action(name, control, formatPress) {
        if (switching()) return;
        const doc = deck(), slide = currentSlide(), el = currentElement();
        const index = doc?.slides.indexOf(slide);
        if (name === 'recover-notes') return recoverNotes();
        if (name === 'new' && !blocked()) return titleDialog();
        if (name === 'refresh-library' && !doc) return void showLibrary(false);
        if (name === 'open' && !doc) return void openDeck(control.dataset.documentId);
        if (name === 'reopen-deck' && openAgain && !blocked()) return void openDeck(openAgain);
        if (name === 'library' && !blocked()) return void showLibrary(false);
        if (name === 'import' && !blocked()) return pickFile('.pptx,.json,application/json');
        if (name === 'dismiss') { fault = feedback = ''; return render(); }
        if (name === 'discard-text') { transient = null; beforeEdit = null; resumeReadback(); return render(); }
        if (name === 'retry-save') return write.retry();
        if (name === 'review-conflict') {
            if (focusField?.format && dirtyField()) saveField(focusField.el);
            return void showConflict();
        }
        if (name === 'leave-missing' && write?.issue?.kind === 'missing' && !unsavedDraft()) return leaveMissing();
        if (name === 'check-updates') return void poll();
        if (name === 'retry-images') { imageMissing = false; view.retryImages(); return render(); }
        if (!doc) return;
        if (name === 'rename') return titleDialog(doc);
        if (name === 'slide') return pickSlide(control.dataset.slideId);
        if (name === 'edit-tab' || name === 'notes-tab') {
            if (transient || !commitField()) return;
            dockTab = name === 'notes-tab' ? 'notes' : 'edit';
            return render();
        }
        if (name === 'note-target') return selectObject(control.dataset.noteTarget || null);
        if (['bold', 'italic', 'underline'].includes(name)) {
            if (view.needsTextSelection) return askForSelection();
            if (formatPress === undefined) return formatText(name); // Keyboard or assistive activation.
            if (!formatPress || textBlocked() || transient || el?.type !== 'text' ||
                el.id !== formatPress.element.id || slideId !== formatPress.slideId) return;
            const { range, element } = formatPress;
            if (range && runText(el.runs) !== range.text) return askForSelection();
            const value = textProperties(element, range?.start, range?.end)[name] !== true;
            return formatText(name, value, { ...formatPress, element: el }, false);
        }
        if (name === 'present') { present = true; render(); view.presentFocus(); return; }
        if (name === 'exit-present') return endPresentation();
        if (name === 'prev' || name === 'next') return showSlide(index + (name === 'prev' ? -1 : 1));
        if (name === 'undo' || name === 'redo') {
            if (!blocked() && (name === 'undo' ? write.snapshot.can_undo : write.snapshot.can_redo)) {
                write.enqueue('history', { action: name }, { label: name === 'undo' ? 'Undo' : 'Redo' });
            }
            return;
        }
        if (name === 'pptx') return void runJob('Preparing PowerPoint…', () => api.download(doc, 'pptx'), 'Download started.');
        if (name === 'bundle') return confirm('Download a Slides file?', 'This editable copy includes images and internal notes. Use PowerPoint for a copy without notes.',
            'Download Slides file', () => void runJob('Preparing Slides file…', () => api.download(doc, 'bundle'), 'Download started.'), 'primary');
        if (name === 'unlock-deck' || name === 'unlock') {
            const target = name === 'unlock-deck' ? {} : { slide_id: slide.id, ...(el ? { element_id: el.id } : {}) };
            patch([{ op: 'set_guard', ...target, remove: ['all'] }], 'Unlock for agent');
            return;
        }
        if (name === 'unlock-objects' && slide && !el) {
            const ops = slide.elements.filter((item) => item.guard.length).map((item) => ({
                op: 'set_guard', slide_id: slide.id, element_id: item.id, remove: ['all'],
            }));
            if (!ops.length) return;
            const count = `${ops.length} ${ops.length === 1 ? 'object' : 'objects'}`;
            return confirm('Unlock objects on this slide?', `The agent will be able to edit ${count} on this slide. Locks on the slide itself and elsewhere stay in place.`,
                'Unlock objects', () => patch(ops, 'Unlock objects on this slide'), 'primary');
        }
        if (name === 'add-slide' || name === 'duplicate-slide') {
            const attrs = name === 'duplicate-slide' ? {
                background: slide.background, elements: slide.elements.map(({ id, guard, ...rest }) => rest),
            } : {};
            patch([{ op: 'add_slide', index: index + 1, ...attrs }], name === 'add-slide' ? 'New slide' : 'Duplicate slide', { select: selection });
            return;
        }
        if (name === 'delete-deck') return confirm('Delete this presentation?', `“${doc.title}” and its slides and notes will be deleted permanently.`,
            'Delete presentation', () => { if (!blocked()) write.enqueue('delete', {}, { label: 'Delete presentation' }); });
        if (name === 'earlier' || name === 'later') {
            patch([{ op: 'move_slide', slide_id: slide.id, index: index + (name === 'earlier' ? -1 : 1) }], 'Reorder slide');
            return;
        }
        if (name === 'delete-slide') return confirm(`Delete slide ${index + 1}?`, 'Its objects and notes will be removed. Undo can restore this slide.',
            'Delete slide', () => patch([{ op: 'delete_slide', slide_id: slide.id }], 'Delete slide'));
        if (name === 'delete-object' && el) return deleteObject(slide.id, el);
        if (name === 'add-image') return pickFile('image/png,image/jpeg', slide.id);
        if (name === 'add-text' || name === 'add-shape') {
            const w = doc.size.w, h = doc.size.h;
            const element = name === 'add-text' ? { type: 'text', x: w * 0.1, y: h * 0.15, w: w * 0.8, h: h * 0.3,
                style: { size: clamp(w / 32, 16, 132), bold: true, color: contrastingInk(slide.background ?? doc.background ?? '#FFFFFF') },
                runs: [{ text: 'New text' }] }
                : { type: 'shape', shape: 'rect', x: w * 0.35, y: h * 0.3, w: w * 0.3, h: h * 0.4, fill: '#E8E9EF' };
            return addElement(slide.id, element, name === 'add-text');
        }
        if (name === 'forward' || name === 'backward') {
            const pos = slide.elements.findIndex((item) => item.id === el.id);
            patch([{ op: 'move_element', slide_id: slide.id, to_slide_id: slide.id, element_id: el.id,
                index: pos + (name === 'forward' ? 1 : -1) }], 'Move layer');
            return;
        }
        if (name === 'clear-fill' || name === 'clear-stroke') return elementPatch({ [name.slice(6)]: null }, 'Change shape style');
        if (name === 'clear-background') return patch([{ op: 'update_slide', slide_id: slide.id, set: { background: null } }], 'Use deck background');
        if (name === 'post-note') {
            const noteKey = control.dataset.noteKey;
            if (!slide || noteKey !== draftKey()) return;
            const raw = noteText(), text = raw.trim();
            if (!text || characterCount(text) > 2000) { fault = 'Enter a note of 1 to 2,000 characters.'; return renderNotice(); }
            patch([{ op: 'add_comment', slide_id: slide.id, element_id: el?.id || null, text }], 'Post note', { noteKey, note: raw });
            return;
        }
        if (name === 'resolve-note') patch([{ op: 'resolve_comment', comment_id: control.dataset.commentId }], 'Resolve note');
    }

    function addElement(sid, element, focusText = false) {
        patch([{ op: 'add_element', slide_id: sid, element }], `Add ${objectName(element).toLowerCase()}`,
            { select: sid === slideId ? selection : -1, selectElement: true, focusText });
    }

    function deleteObject(sid, element) {
        confirm(`Delete ${objectName(element).toLowerCase()}?`, `${objectLabel(element)}. Its notes will also be removed. You can undo this change.`,
            'Delete object', () => patch([{ op: 'delete_element', slide_id: sid, element_id: element.id }], 'Delete object'));
    }

    function slideForObject(doc, id) {
        return doc.slides.find((slide) => slide.elements.some((el) => el.id === id));
    }

    function updateDraftTargets(id, doc) {
        const slideIds = new Set(doc?.slides.map((slide) => slide.id));
        const objectSlides = new Map(doc?.slides.flatMap((slide) => slide.elements.map((el) => [el.id, slide.id])));
        for (const draft of noteDrafts.values()) {
            if (draft.documentId !== id) continue;
            const target = draft.elementId ? objectSlides.get(draft.elementId) : draft.slideId;
            draft.missing = !slideIds.has(target);
        }
    }

    function recoverNotes() {
        const drafts = recoveryDrafts();
        if (!drafts.length) return;
        const body = node('div', 'sl-dialog-body');
        body.append(node('p', '', 'The original targets are no longer available. Copy any text you want to keep. No note has been moved to another target.'));
        for (const draft of drafts) {
            const text = node('textarea', 'sl-field');
            text.value = draft.text;
            text.readOnly = true;
            text.rows = 3;
            body.append(node('p', 'sl-subtle', draft.target), fieldLabel('Unposted note', text));
        }
        view.show('Recover note drafts', body, [{ label: 'Done', run: () => view.close() }]);
    }

    function confirm(title, text, label, fn, tone = 'danger') {
        const belongs = activeContext();
        view.show(title, node('p', '', text), [
            { label: 'Cancel', run: () => view.close() },
            { label, tone, run: () => { if (belongs() && !blocked()) { view.close(); fn(); } } },
        ]);
    }

    function titleDialog(doc) {
        const belongs = activeContext();
        const entry = inputField('', 'text', { maxlength: 400, autocomplete: 'off' });
        entry.value = doc?.title || '';
        entry.placeholder = 'My presentation';
        const body = node('div', 'sl-dialog-body');
        const message = node('p', 'sl-dialog-status');
        message.setAttribute('role', 'status');
        body.append(fieldLabel('Title', entry), message);
        let posted;
        const { buttons } = view.show(doc ? 'Rename presentation' : 'New presentation', body, [
            { label: 'Cancel', run: (control) => { if (!control.disabled) view.close(); } },
            { label: doc ? 'Rename' : 'Create presentation', tone: 'primary', run: async (control) => {
                if (!belongs() || blocked()) return;
                const title = entry.value.trim();
                if (!title || characterCount(title) > 200) { message.textContent = 'Enter a title of 1 to 200 characters.'; return; }
                if (doc) { view.close(); if (title !== doc.title) patch([{ op: 'set_document', set: { title } }], 'Rename presentation'); return; }
                posted ??= { title, slides: [{}], request_id: requestId() };
                job = 'Creating presentation…';
                control.disabled = buttons.firstElementChild.disabled = entry.readOnly = true;
                message.textContent = job;
                try {
                    const created = await api.post('create', posted);
                    if (belongs()) await openDeck(created.document_id);
                } catch (error) {
                    if (error.refused) { posted = null; entry.readOnly = false; }
                    message.textContent = error.refused ? error.message : 'Creation was not confirmed. Create again to retry the same request.';
                    if (!error.refused && !view.modalOpen) fault = 'Creation was not confirmed. Refresh the list before starting another presentation.';
                } finally { job = ''; control.disabled = buttons.firstElementChild.disabled = false; render(); }
            } },
        ]);
        entry.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) buttons.lastElementChild.click(); });
        entry.focus();
    }

    async function runJob(label, fn, success = '') {
        if (ended || job) return;
        fault = feedback = '';
        job = label;
        render();
        try {
            const value = await fn();
            feedback = success;
            return value;
        } catch (error) { fault = error.message || 'Slides could not confirm the action.'; }
        finally { job = ''; render(); }
    }

    function pickFile(accept, sid) {
        const belongs = activeContext();
        fileTarget = { belongs, slideId: sid, input: view.openFile(accept) };
    }

    async function receiveFile(input) {
        const target = fileTarget;
        if (target?.input !== input) return;
        fileTarget = null;
        if (!target.belongs() || blocked()) return;
        const doc = deck(), file = input.files[0];
        // A native picker can return after another dialog appeared. Dismiss
        // that dialog before beginning an operation that could open a copy.
        view.close();
        if (target.slideId) {
            if (!doc?.slides.some((s) => s.id === target.slideId)) {
                fault = 'The slide selected for this image is no longer open.';
                return render();
            }
            const result = await runJob('Uploading image…', () => api.upload(file, 'image', doc.id));
            if (!result || !target.belongs()) return;
            const image = result.media;
            const scale = Math.min(doc.size.w * 0.65 / image.width, doc.size.h * 0.65 / image.height, 1);
            const w = Math.max(1, image.width * scale), h = Math.max(1, image.height * scale);
            addElement(target.slideId, { type: 'image', media_id: image.id, fit: 'contain', x: (doc.size.w - w) / 2,
                y: (doc.size.h - h) / 2, w, h });
            return;
        }
        const extension = file.name.split('.').at(-1).toLowerCase();
        if (!['pptx', 'json'].includes(extension)) { fault = 'Choose a PowerPoint (.pptx) or Slides (.slides.json) file.'; return render(); }
        const format = extension === 'pptx' ? 'pptx' : 'bundle';
        await runJob('Reading presentation…', async () => {
            let result;
            try { result = await api.upload(file, format); }
            catch (error) {
                if (format === 'bundle' && !error.refused) throw new Error('Import was not confirmed. Refresh the list to see whether the copy was created.');
                throw error;
            }
            if (!target.belongs()) return;
            if (format === 'bundle') await openDeck(result.document_id);
            else previewImport(file.name, result);
        });
    }

    function previewImport(filename, result) {
        const belongs = activeContext();
        const body = node('div', 'sl-dialog-body');
        const stem = filename.replace(/\.pptx$/i, '').replace(/[\u0000-\u001f\u007f]/g, ' ').trim();
        const title = Array.from(stem).slice(0, 200).join('').trimEnd();
        const count = result.slides.length;
        body.append(node('p', 'sl-import-summary', `${count} ${count === 1 ? 'slide' : 'slides'}. Import creates a new presentation and leaves the original file unchanged.`));
        if (result.warnings.length) {
            body.append(node('h4', 'sl-import-warnings', `What will change (${result.warnings.length})`));
            const list = node('ul', 'sl-warnings');
            for (const warning of result.warnings) list.append(node('li', '',
                (Number.isInteger(warning.slide_index) ? `Slide ${warning.slide_index + 1}: ` : '') + warning.message));
            body.append(list);
        } else body.append(node('p', 'sl-subtle', 'No import warnings.'));
        const outline = node('details', 'sl-preview-outline');
        outline.append(node('summary', '', 'Slide text preview'));
        const list = node('ol', 'sl-outline');
        for (const { texts, excerpt } of result.slides) list.append(node('li', '',
            (texts.join(' · ') || 'No text') + (excerpt ? ' (excerpt)' : '')));
        outline.append(list);
        const status = node('p', 'sl-dialog-status');
        status.setAttribute('role', 'status');
        body.append(outline);
        const { buttons } = view.show('Import PowerPoint', body, [
            { label: 'Cancel', run: () => view.close() },
            { label: 'Import copy', tone: 'primary', run: async (control) => {
                if (!belongs() || blocked()) return;
                control.disabled = buttons.firstElementChild.disabled = true;
                job = 'Creating a copy…';
                status.textContent = job;
                try {
                    const done = await api.post('import', { import_id: result.import_id, ...(title && { title }) });
                    if (belongs()) await openDeck(done.document_id);
                } catch (err) { status.textContent = err.refused ? err.message : 'Import was not confirmed. Retry Import copy to check the same preview.'; }
                finally { job = ''; control.disabled = buttons.firstElementChild.disabled = false; render(); }
            } },
        ], { subtitle: filename, scrollLabel: 'PowerPoint preview details', status });
    }

    function rebaseDrafts(latest) {
        if (write.issue.kind !== 'conflict' || !write.pending.length) return null;
        const copied = [], changed = new Map();
        for (const intent of write.pending) {
            if (intent.route !== 'patch') return null;
            const ops = [];
            for (let op of intent.payload.ops) {
                const slide = op.op === 'add_comment' && op.element_id ? slideForObject(latest, op.element_id)
                    : latest.slides.find((s) => s.id === op.slide_id);
                if (op.op === 'update_element') {
                    const original = slide?.elements.find((el) => el.id === op.element_id);
                    if (!original) return null;
                    const element = changed.get(original.id) || original;
                    try {
                        if (intent.format) {
                            const set = formatPatch(element, intent.format);
                            if (!set) return null;
                            op = { ...op, set };
                        } else if (intent.textEdit && runText(element.runs) === intent.textEdit.base) {
                            const runs = intent.textEdit.changes.reduce(applyTextChange, element.runs);
                            op = { ...op, set: { ...op.set, runs } };
                        }
                        // Differing words still use the existing, explicit draft replacement.
                    } catch { return null; } // New styling may exceed the styled-fragment limit.
                    changed.set(original.id, { ...element, ...op.set });
                } else if (op.op === 'add_element' && op.element.type === 'image') {
                    // The upload was confirmed. Reuse its ID on the same
                    // surviving slide; do not upload again or pick a new target.
                    if (!slide) return null;
                } else if (op.op === 'add_comment' || op.op === 'update_slide') {
                    if (!slide) return null;
                    if (slide.id !== op.slide_id) op = { ...op, slide_id: slide.id };
                } else if (op.op !== 'set_document' || !('title' in op.set)) return null;
                ops.push(op);
            }
            copied.push({ ...intent, payload: { ops } });
        }
        return copied;
    }

    function conflictText(doc, intents, draft) {
        const value = (v) => v === undefined ? '(no value)' : typeof v === 'object' ? JSON.stringify(v) : String(v);
        return intents.flatMap(({ label, payload, format }) => (payload.ops || []).length ? payload.ops.map((op) => {
            const slide = doc.slides.find((s) => s.id === op.slide_id);
            const el = slide?.elements.find((e) => e.id === op.element_id);
            const scope = op.slide_id ? op.element_id ? el : slide : doc;
            const range = format?.range;
            const selected = range ? value(editorText([{ text: range.text }]).slice(range.start, range.end)) : 'the whole text box';
            const heading = draft && format ? `${label}: ${format.property} → ${value(format.value)} (${selected})` : label;
            if (op.set && (draft || scope)) return `${heading}\n` + Object.keys(op.set).map((field) => {
                const data = (draft ? op.set : scope)[field];
                return `${field === 'runs' ? 'Text' : field}: ${field === 'runs' && data ? runText(data) : value(data)}`;
            }).join('\n');
            if (op.op === 'add_element' && op.element.type === 'image' && slide) {
                const number = doc.slides.indexOf(slide) + 1;
                if (draft) return `${label} to slide ${number}`;
                return slide.elements.some((item) => item.type === 'image' && item.media_id === op.element.media_id)
                    ? `This upload already appears on slide ${number}.` : `This upload has not been placed on slide ${number}.`;
            }
            if (op.text && draft) return `${label}\n${op.text}`;
            return scope ? heading : `${heading} (target no longer exists)`;
        }) : [label]).join('\n\n');
    }

    function conflictFormatting(doc, ops, draft) {
        const format = (style) => Object.entries(style).map(([key, value]) =>
            `${key}: ${typeof value === 'boolean' ? value ? 'on' : 'off' : value ?? 'none'}`).join(', ');
        return ops.map((op) => {
            const el = slideForObject(doc, op.element_id)?.elements.find((item) => item.id === op.element_id);
            if (!draft && !el) return 'Text box no longer exists.';
            const side = draft ? op.set : el;
            const labelTarget = draft && 'runs' in op.set ? { type: 'text', runs: op.set.runs } : el;
            const fields = [labelTarget ? objectLabel(labelTarget) : 'Text box'];
            if ('style' in op.set) fields.push(`Box formatting: ${format(side.style) || 'Default'}`);
            if ('runs' in op.set) {
                fields.push('Character formatting:');
                side.runs.forEach(({ text, ...style }, index) => {
                    const excerpt = Array.from(text);
                    const fragment = JSON.stringify(excerpt.slice(0, 48).join('') + (excerpt.length > 48 ? '…' : ''));
                    fields.push(`${index + 1}. ${fragment} — ${format(style) || 'Inherits box style'}`);
                });
            }
            return fields.join('\n');
        }).join('\n\n');
    }

    function comparison(leftLabel, leftText, rightLabel, rightText) {
        const columns = node('div', 'sl-compare');
        for (const [label, text] of [[leftLabel, leftText], [rightLabel, rightText]]) {
            const field = node('textarea', 'sl-field');
            field.rows = 4;
            field.readOnly = true;
            field.value = text;
            columns.append(fieldLabel(label, field));
        }
        return columns;
    }

    function leaveMissing() {
        const id = deck().id;
        updateDraftTargets(id);
        decks = decks?.filter((row) => row.id !== id);
        void showLibrary(false, deckMissing);
    }

    async function showConflict() {
        if (!write || view.modalOpen) return;
        const belongs = activeContext(), queue = write, issue = write.issue;
        const currentConflict = () => belongs() && queue.issue === issue;
        function showUnreadable(error) {
            if (!currentConflict() || view.modalOpen) return;
            const missing = error.code === 'not_found';
            const body = node('div', 'sl-dialog-body');
            body.append(node('p', '', missing ? 'Copy any unsaved edits you want to keep before leaving.'
                : `Current presentation could not be loaded. ${error.message}`));
            const draft = node('textarea', 'sl-field');
            draft.readOnly = true;
            const field = dirtyField();
            draft.value = [conflictText(deck(), queue.pending, true), transient?.value,
                field && `${field.getAttribute('aria-label') || field.dataset.field}: ${field.value}`].filter(Boolean).join('\n\n');
            body.append(fieldLabel('Your unsaved changes', draft));
            const actions = [{ label: 'Close', run: () => view.close() }];
            if (missing) actions.push({ label: 'Back to presentations', run: () => {
                if (currentConflict()) leaveMissing();
            } });
            view.show('Review changes', body, actions);
        }
        if (issue?.kind === 'missing') return showUnreadable(issue.error);
        let next;
        try { next = await queue.current(); }
        catch (error) { return showUnreadable(error); }
        if (!next || !currentConflict() || view.modalOpen) return;
        const body = node('div', 'sl-dialog-body');
        const intents = !transient && rebaseDrafts(next.document);
        const preview = intents || queue.pending;
        const draftText = [conflictText(next.document, preview, true), transient?.value].filter(Boolean).join('\n\n');
        const formats = preview.flatMap((intent) => intent.payload.ops || []).filter((op) =>
            op.op === 'update_element' && ('style' in op.set || 'runs' in op.set));
        body.append(node('p', '', intents ? preview.some((intent) => intent.format)
            ? 'The formatting shown includes the current presentation’s text and any styling your format changes leave alone.'
            : 'Choose which version of these edits to keep. Changes to other parts of the presentation stay.'
            : 'These edits cannot be applied as they are. Copy anything you want to keep before opening the current presentation.'),
        comparison('Current presentation', conflictText(next.document, preview, false), 'Your unsaved changes', draftText));
        if (formats.length) body.append(comparison('Current formatting', conflictFormatting(next.document, formats, false),
            'Your formatting', conflictFormatting(next.document, formats, true)));
        const choose = (drafts) => {
            if (!currentConflict()) return;
            transient = null; beforeEdit = null; view.close(); queue.resolve(next, drafts);
        };
        const controls = [{ label: 'Cancel', run: () => view.close() }, { label: 'Open current version', run: () => choose([]) }];
        if (intents) controls.push({ label: 'Apply my edits', tone: 'primary', run: () => choose(intents) });
        view.show('Review changes', body, controls);
    }

    function showSlide(index) {
        const slide = deck()?.slides[index];
        if (slide) pickSlide(slide.id);
    }
    function endPresentation() {
        present = false;
        render();
        root.querySelector('[data-action=present]')?.focus({ preventScroll: true });
    }
    function key(event) {
        if (!deck()) return;
        if (present) {
            const index = deck().slides.indexOf(currentSlide());
            if (event.key === 'Escape') { event.preventDefault(); endPresentation(); }
            else if (['ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown'].includes(event.key)) {
                event.preventDefault(); showSlide(index + (['ArrowLeft', 'PageUp'].includes(event.key) ? -1 : 1));
            }
            return;
        }
        if (focusField?.format && event.target === focusField.el && event.key === 'Escape') {
            event.preventDefault();
            focusField.el.value = focusField.original;
            focusField.el.blur();
            return;
        }
        if (event.target?.closest('input, textarea, select')) return;
        if (event.key === 'Escape') selectObject(null);
        if (!blocked() && (event.metaKey || event.ctrlKey) && ['z', 'y'].includes(event.key.toLowerCase())) {
            event.preventDefault();
            action(event.shiftKey || event.key.toLowerCase() === 'y' ? 'redo' : 'undo');
        }
        if (!blocked() && (event.key === 'Delete' || event.key === 'Backspace')) {
            const id = event.target.closest('[data-element-id]')?.dataset.elementId;
            const target = id && currentSlide()?.elements.find((el) => el.id === id);
            if (target) { event.preventDefault(); deleteObject(slideId, target); }
        }
    }

    function canPoll() {
        if (switching() || !inView || document.visibilityState !== 'visible' || !view.el.clientWidth) return false;
        return !unfinishedEdit() && !dragging && !view.modalOpen;
    }
    async function poll() {
        if (!write || !canPoll()) return;
        const writer = write, belongs = activeContext();
        try {
            const changed = await writer.poll(() => belongs() && canPoll());
            if (!belongs()) return;
            if (changed || connection) {
                connection = '';
                render();
            }
        } catch (error) {
            if (!belongs() || writer.busy || error.name === 'AbortError') return;
            if (error.code === 'not_found') {
                updateDraftTargets(deck().id);
                if (!unsavedDraft() && !view.modalOpen) return leaveMissing();
                writer.issue = { kind: 'missing', error };
            } else connection = 'Slides could not check for other changes.';
            render();
        }
    }
    const visibility = new IntersectionObserver(([entry]) => { inView = entry.isIntersecting; if (inView) void poll(); });
    visibility.observe(root);
    pollTimer = setInterval(() => void poll(), 2400);
    window.__ouroWidgetOnDispose?.(async () => {
        if (transient?.composing && view.textInput) textInput(view.textInput);
        if (write && !write.issue) commitField();
        ended = true;
        visibility.disconnect();
        clearInterval(pollTimer);
        offTheme?.();
        view.dispose();
        media.use(undefined);
        await write?.dispose();
    });
    void showLibrary(true);
}
