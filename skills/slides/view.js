import { createStage, objectLabel, objectName, paintThumbnail } from './canvas.js';
import { editorText, paintText, textProperties } from './text.js';

export function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
}
const paths = {
    back: 'm12 5-6 5 6 5M6 10h9', plus: 'M10 4v12M4 10h12', undo: 'M7 4 3 8l4 4M3 8h9a4 4 0 0 1 0 8',
    redo: 'm13 4 4 4-4 4m4-4H8a4 4 0 0 0 0 8', play: 'M7 4v12l10-6z', close: 'm5 5 10 10M15 5 5 15',
    copy: 'M6 6V3h11v11h-3M3 6h11v11H3z', up: 'm5 12 5-5 5 5', down: 'm5 8 5 5 5-5',
    prev: 'm12 15-5-5 5-5', next: 'm8 5 5 5-5 5', trash: 'M4 5h12M7 5V3h6v2m2 0-1 12H6L5 5m4 3v6m2-6v6',
    text: 'M4 6V4h12v2M10 4v12m-3 0h6', image: 'M3 4h14v12H3zM3 13l4-4 4 4 2-2 4 4m-3-7h.02',
    shape: 'M3 5h11v11H3zM9 5l3-3 6 6-4 4', file: 'M5 2h7l3 3v13H5zm7 0v4h3M8 10h4m-4 3h4',
    note: 'M3 4h14v10H8l-4 3v-3H3zM6 8h8m-8 3h5',
};
function icon(name) {
    const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 20 20');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', paths[name]);
    svg.append(path);
    return svg;
}
export function button(action, label, options = {}) {
    const { mark, tone = 'quiet', hideLabel = false } = options;
    const el = node('button', `sl-button sl-${tone}${hideLabel ? ' sl-icon-only' : ''}`);
    el.type = 'button';
    if (action) el.dataset.action = action;
    el.setAttribute('aria-label', label);
    if (mark) el.append(icon(mark));
    if (!hideLabel) el.append(node('span', '', label));
    else el.title = label;
    return el;
}

export function inputField(field, type, extra = {}) {
    const input = node('input', 'sl-field');
    input.type = type;
    if (field) input.dataset.field = field;
    for (const [name, value] of Object.entries(extra)) input.setAttribute(name, value);
    return input;
}
export function fieldLabel(text, input) {
    const label = node('label', 'sl-label');
    label.append(node('span', '', text), input);
    return label;
}
function selectField(field, options, label) {
    const select = node('select', 'sl-field');
    select.dataset.field = field;
    if (label) select.setAttribute('aria-label', label);
    for (const [value, text] of options) {
        const option = node('option', '', text);
        option.value = value;
        select.append(option);
    }
    return select;
}
function updateValue(input, value, dirty) {
    if (dirty === input || input.value === String(value ?? '')) return;
    if (input.type === 'text') textValue(input, String(value ?? ''));
    else input.value = value ?? '';
}
function textValue(input, value) {
    if (input.value === value) return;
    const focused = document.activeElement === input;
    const range = [input.selectionStart, input.selectionEnd, input.selectionDirection];
    input.value = value;
    if (focused) input.setSelectionRange(...range);
}

const noteCount = (count) => `${count} open ${count === 1 ? 'note' : 'notes'}`;

function createRail(root, media) {
    const slides = new Map();
    const render = (entry) => {
        if (!entry.resize && entry.visible && entry.box.clientWidth) {
            entry.resize = paintThumbnail(entry.box, entry.deck, entry.slide, media);
        }
    };
    const io = new IntersectionObserver((records) => {
        for (const record of records) {
            const entry = slides.get(record.target.dataset.slideId);
            if (!entry) continue;
            entry.visible = record.isIntersecting;
            if (entry.visible) render(entry);
            else if (entry.resize) { entry.resize = null; entry.box.replaceChildren(); }
        }
    });
    let raf;
    const ro = new ResizeObserver((records) => {
        cancelAnimationFrame(raf);
        raf = requestAnimationFrame(() => {
            for (const record of records) {
                const entry = slides.get(record.target.parentElement?.dataset.slideId);
                if (!entry || !entry.visible || !record.contentRect.width) continue;
                render(entry);
                entry.resize?.(record.contentRect.width);
            }
        });
    });
    return {
        draw(deck, selected, counts) {
            const ids = new Set(deck.slides.map(({ id }) => id));
            for (const [id, entry] of slides) {
                if (!ids.has(id)) { io.unobserve(entry.tab); ro.unobserve(entry.box); entry.tab.remove(); slides.delete(id); }
            }
            const moved = root.dataset.activeSlide !== selected;
            root.dataset.activeSlide = selected || '';
            deck.slides.forEach((slide, i) => {
                const index = String(i + 1);
                let entry = slides.get(slide.id);
                if (!entry) {
                    const tab = node('button', 'sl-thumb');
                    tab.type = 'button';
                    tab.dataset.slideId = slide.id;
                    tab.dataset.action = 'slide';
                    const box = node('span', 'sl-thumb-box'), number = node('span', 'sl-thumb-number');
                    const meta = node('span', 'sl-thumb-meta'), notes = node('span', 'sl-thumb-notes'), badge = node('span');
                    notes.append(icon('note'), badge);
                    meta.append(number, notes);
                    tab.append(box, meta);
                    entry = { tab, box, number, notes, badge, visible: false };
                    slides.set(slide.id, entry);
                    io.observe(tab);
                    ro.observe(box);
                }
                if (root.children[i] !== entry.tab) root.insertBefore(entry.tab, root.children[i] || null);
                const active = slide.id === selected ? 'true' : 'false';
                if (entry.tab.getAttribute('aria-current') !== active) entry.tab.setAttribute('aria-current', active);
                const count = counts.get(slide.id) || 0;
                if (entry.slide !== slide || entry.number.textContent !== index || entry.count !== count) {
                    const name = slide.elements.find((el) => el.type === 'text');
                    entry.tab.setAttribute('aria-label', `Slide ${index}${name ? `, ${objectLabel(name)}` : ''}${count ? `, ${noteCount(count)}` : ''}`);
                    if (entry.number.textContent !== index) entry.number.textContent = index;
                    entry.count = count;
                    entry.notes.hidden = !count;
                    entry.badge.textContent = count || '';
                }
                if (entry.slide !== slide || entry.deck?.size !== deck.size || entry.deck?.background !== deck.background) {
                    entry.slide = slide;
                    entry.deck = deck;
                    entry.resize = null;
                    entry.box.style.aspectRatio = `${deck.size.w} / ${deck.size.h}`;
                    entry.box.replaceChildren();
                    render(entry);
                }
            });
            // Make a newly selected item reachable without scrolling the chat or
            // the (possibly very short) widget frame itself.
            const tab = slides.get(selected)?.tab;
            if (moved && tab && root.clientWidth) {
                const outer = root.getBoundingClientRect(), box = tab.getBoundingClientRect();
                if (box.left < outer.left) root.scrollLeft += box.left - outer.left;
                else if (box.right > outer.right) root.scrollLeft += box.right - outer.right;
                if (box.top < outer.top) root.scrollTop += box.top - outer.top;
                else if (box.bottom > outer.bottom) root.scrollTop += box.bottom - outer.bottom;
            }
        },
        reset() {
            for (const entry of slides.values()) {
                entry.resize = null;
                entry.box.replaceChildren();
                render(entry);
            }
        },
        dispose() { io.disconnect(); ro.disconnect(); cancelAnimationFrame(raf); },
    };
}

function geometryControls() {
    const details = node('details', 'sl-placement');
    details.append(node('summary', '', 'Placement'));
    const fields = node('div', 'sl-fields');
    for (const [id, label, min, max] of [['x', 'X', -100000, 100000], ['y', 'Y', -100000, 100000],
        ['w', 'Width', 1, 20000], ['h', 'Height', 1, 20000], ['rotation', 'Rotation °', -3600, 3600]]) {
        fields.append(fieldLabel(label, inputField(id, 'number', { min, max, step: 'any' })));
    }
    const stack = node('div', 'sl-row');
    stack.append(button('backward', 'Send backward'), button('forward', 'Bring forward'));
    details.append(fields, stack);
    return details;
}

function makeEditor(type) {
    const scope = node('div', 'sl-edit-fields');
    const primary = node('div', 'sl-primary-edit');
    scope.append(primary);
    let style;
    if (type === 'text') {
        const field = node('textarea', 'sl-field sl-text-input');
        field.dataset.field = 'text';
        field.rows = 2;
        field.placeholder = 'Type on this slide';
        field.setAttribute('aria-describedby', 'slides-text-fit');
        const styles = node('div', 'sl-row sl-formats');
        for (const [key, label, letter] of [['bold', 'Bold', 'B'], ['italic', 'Italic', 'I'], ['underline', 'Underline', 'U']]) {
            const control = button(key, label, { hideLabel: true });
            control.textContent = letter;
            control.style[key === 'bold' ? 'fontWeight' : key === 'italic' ? 'fontStyle' : 'textDecoration'] =
                key === 'bold' ? '700' : key === 'italic' ? 'italic' : 'underline';
            control.setAttribute('aria-pressed', 'false');
            styles.append(control);
        }
        const fields = node('div', 'sl-fields sl-text-fields');
        fields.append(fieldLabel('Font', inputField('font', 'text', { maxlength: 240 })),
            fieldLabel('Size', inputField('size', 'number', { min: 4, max: 400, step: 'any' })),
            fieldLabel('Color', inputField('color', 'color')),
            fieldLabel('Align', selectField('align', [['left', 'Left'], ['center', 'Center'], ['right', 'Right']])),
            fieldLabel('Vertical align', selectField('valign', [['top', 'Top'], ['middle', 'Middle'], ['bottom', 'Bottom']])));
        primary.append(fieldLabel('Slide text', field), styles);
        style = node('details', 'sl-refinement');
        style.append(node('summary', '', 'Font & alignment'), fields);
    } else if (type === 'image') {
        primary.append(fieldLabel('Image fit', selectField('fit', [['cover', 'Crop to fit'], ['contain', 'Show whole image'], ['fill', 'Stretch']])));
    } else if (type === 'shape') {
        const fields = node('div', 'sl-fields');
        fields.append(fieldLabel('Shape', selectField('shape', [['rect', 'Rectangle'], ['ellipse', 'Ellipse'], ['triangle', 'Triangle']])),
            fieldLabel('Fill', inputField('fill', 'color')), fieldLabel('Outline', inputField('stroke', 'color')),
            fieldLabel('Outline width', inputField('stroke_width', 'number', { min: 0, max: 100, step: 'any' })));
        const options = node('div', 'sl-row');
        options.append(button('clear-fill', 'No fill'), button('clear-stroke', 'No outline'));
        primary.append(fields, options);
    } else {
        primary.append(fieldLabel('Slide background', inputField('background', 'color')), button('clear-background', 'Use deck background'));
    }
    if (type !== 'slide') {
        scope.classList.add('sl-edit-object');
        const refinements = node('div', 'sl-refinements');
        if (style) refinements.append(style);
        refinements.append(geometryControls(), button('delete-object', 'Delete object', { mark: 'trash', tone: 'danger' }));
        scope.append(refinements);
    }
    return scope;
}

function textOverflows(box, element) {
    // Lay out the same rich text at slide size, independent of stage zoom,
    // rotation and scroll clipping. Range rectangles describe laid-out text,
    // even the fragments that would be outside the painted box.
    box.style.width = `${element.w}px`;
    box.style.height = `${element.h}px`;
    paintText(box, element);
    const bounds = box.getBoundingClientRect();
    const lines = box.firstElementChild;
    const lineBounds = lines.getBoundingClientRect();
    const top = bounds.top - 1, bottom = bounds.bottom + 1;
    // A Range can extend past its line box because it reports font bounds.
    // Check vertical clipping only on sides the laid-out block crosses.
    const checkTop = lineBounds.top < top, checkBottom = lineBounds.bottom > bottom;
    const range = document.createRange();
    for (const span of lines.children) {
        const text = span.firstChild;
        if (!text) continue;
        const lineHeight = checkTop || checkBottom ? parseFloat(getComputedStyle(span).lineHeight) : 0;
        // Hanging whitespace at the edge does not cut off any text.
        for (const part of text.data.matchAll(/\S+/gu)) {
            range.setStart(text, part.index);
            range.setEnd(text, part.index + part[0].length);
            for (const rect of range.getClientRects()) {
                if (rect.left < bounds.left - 1 || rect.right > bounds.right + 1) return true;
                if (!checkTop && !checkBottom) continue;
                // Blank lines can extend the block without clipping words.
                // Remove negative half-leading per run before testing a word.
                const inset = Math.max(0, (rect.height - lineHeight) / 2);
                if ((checkTop && rect.top + inset < top) || (checkBottom && rect.bottom - inset > bottom)) return true;
            }
        }
    }
    return false;
}

const guardFields = {
    runs: 'text', style: 'formatting', x: 'X position', y: 'Y position', w: 'width', h: 'height', rotation: 'rotation',
    order: 'order', media_id: 'image', fit: 'image fit', shape: 'shape', fill: 'fill', stroke: 'outline',
    stroke_width: 'outline width', background: 'background',
};
function protectionText(guard) {
    if (guard.includes('*')) return 'Everything on this selection is protected from the agent.';
    return `Protected from the agent: ${guard.map((key) => guardFields[key] ?? key).join(', ')}.`;
}

function makeNotes() {
    const scope = node('div', 'sl-notes'), list = node('div', 'sl-note-list');
    const draft = node('textarea', 'sl-field'), target = node('small', 'sl-note-target');
    draft.rows = 2;
    draft.dataset.field = 'note';
    draft.placeholder = 'Leave a note for the agent…';
    target.id = 'slides-note-target';
    draft.setAttribute('aria-label', 'Note');
    draft.setAttribute('aria-describedby', target.id);
    const label = fieldLabel('Note', draft);
    label.firstElementChild.append(target);
    const post = button('post-note', 'Post note', { tone: 'primary' });
    scope.append(label, post, list);
    return { scope, list, draft, target, post };
}

export function createView(root, media, events) {
    const app = node('main', 'sl-app');
    const library = node('section', 'sl-library');
    const editor = node('section', 'sl-editor');
    const notices = node('div', 'sl-notice');
    notices.hidden = true;
    notices.setAttribute('role', 'status');
    const recovery = node('div', 'sl-notice');
    recovery.hidden = true;
    recovery.dataset.tone = 'warn';
    const recover = button('recover-notes', 'Recover note draft');
    const recoveryText = node('span');
    recoveryText.setAttribute('role', 'status');
    recovery.append(recoveryText, recover);
    let file;
    const dialog = node('dialog', 'sl-dialog');
    dialog.setAttribute('aria-labelledby', 'slides-dialog-title');
    const menu = node('details', 'sl-file');
    const menuTitle = node('summary', 'sl-button sl-quiet');
    menuTitle.append(icon('file'), node('span', '', 'File'));
    const menuBody = node('div', 'sl-menu');
    for (const [action, label, tone] of [['new', 'New presentation'], ['import', 'Import file…'], ['rename', 'Rename presentation'],
        ['pptx', 'Download PowerPoint'], ['bundle', 'Download Slides file…'], ['unlock-deck', 'Unlock deck for agent'],
        ['delete-deck', 'Delete presentation…', 'danger']]) menuBody.append(button(action, label, { tone }));
    menu.append(menuTitle, menuBody);

    const title = node('h2', 'sl-deck-title'), status = node('span', 'sl-save-state');
    status.setAttribute('role', 'status');
    const head = node('header', 'sl-header'), name = node('div', 'sl-name'), actions = node('div', 'sl-header-actions');
    name.append(button('library', 'All presentations', { mark: 'back', hideLabel: true }), title, status);
    actions.append(button('undo', 'Undo', { mark: 'undo', hideLabel: true }), button('redo', 'Redo', { mark: 'redo', hideLabel: true }),
        menu, button('present', 'Present', { mark: 'play', tone: 'primary' }));
    head.append(name, actions);

    const layout = node('div', 'sl-layout');
    const film = node('aside', 'sl-film');
    film.setAttribute('aria-label', 'Slides');
    const filmTitle = node('header', 'sl-film-title'), count = node('span', 'sl-count');
    filmTitle.append(node('span', '', 'Slides'), count, button('add-slide', 'New slide', { mark: 'plus', hideLabel: true }));
    const railList = node('div', 'sl-rail');
    railList.setAttribute('aria-label', 'Slide thumbnails');
    const slideActions = node('div', 'sl-slide-actions');
    for (const [action, label, mark] of [['earlier', 'Move slide earlier', 'up'], ['later', 'Move slide later', 'down'],
        ['duplicate-slide', 'Duplicate slide', 'copy'], ['delete-slide', 'Delete slide', 'trash']]) {
        slideActions.append(button(action, label, { mark, hideLabel: true }));
    }
    film.append(filmTitle, railList, slideActions);
    const rail = createRail(railList, media);

    const stage = node('section', 'sl-stage'), tools = node('div', 'sl-stage-tools'), add = node('div', 'sl-insert');
    add.append(button('add-text', 'Text', { mark: 'text' }), button('add-image', 'Image', { mark: 'image' }),
        button('add-shape', 'Shape', { mark: 'shape' }));
    const zoom = selectField('zoom', [['1', 'Fit'], ['0.75', '75% of fit'], ['1.25', '125% of fit'], ['1.5', '150% of fit'],
        ['2', '200% of fit']], 'Canvas zoom');
    tools.append(add, zoom);
    const viewport = node('div', 'sl-viewport');
    viewport.dataset.surface = 'stage';
    viewport.setAttribute('aria-label', 'Editable slide canvas');
    const blank = node('div', 'sl-stage-empty');
    blank.append(node('p', '', 'This presentation has no slides.'), button('add-slide', 'Add first slide', { mark: 'plus', tone: 'primary' }));
    viewport.append(blank);
    const stagePaint = createStage(viewport, media, events.stage);
    stage.append(tools, viewport);

    const dock = node('aside', 'sl-dock');
    dock.setAttribute('aria-label', 'Selection controls');
    const dockTools = node('div', 'sl-dock-tools');
    const dockHeading = node('h3');
    let release = button('unlock', 'Unlock for agent');
    let releaseObjects = button('unlock-objects', 'Unlock objects on this slide…');
    const protection = node('div', 'sl-protection'), protectedFields = node('p');
    protectedFields.id = 'slides-protected-fields';
    release.setAttribute('aria-describedby', protectedFields.id);
    releaseObjects.setAttribute('aria-describedby', protectedFields.id);
    protection.append(protectedFields, release, releaseObjects);
    const objects = selectField('object', [], 'Select an object or slide');
    const tabs = node('div', 'sl-dock-tabs');
    const editTab = button('edit-tab', 'Edit'), notesTab = button('notes-tab', 'Notes');
    tabs.append(editTab, notesTab);
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', 'Selection views');
    const editHost = node('div', 'sl-edit-host'), notes = makeNotes();
    const editFields = node('div');
    const textFit = node('p', 'sl-text-fit');
    textFit.id = 'slides-text-fit';
    textFit.setAttribute('role', 'status');
    editHost.append(textFit, editFields);
    const fitProbe = node('div', 'sl-fit-probe'), fitBox = node('div', 'sl-art sl-art-text');
    fitProbe.setAttribute('aria-hidden', 'true');
    fitProbe.append(fitBox);
    for (const [key, tab, panel] of [['edit', editTab, editHost], ['notes', notesTab, notes.scope]]) {
        tab.id = `slides-tab-${key}`;
        panel.id = `slides-panel-${key}`;
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-controls', panel.id);
        panel.setAttribute('role', 'tabpanel');
        panel.setAttribute('aria-labelledby', tab.id);
    }
    dockTools.append(dockHeading, objects, tabs);
    dock.append(dockTools, protection, editHost, notes.scope);
    layout.append(film, stage, dock);
    editor.append(head, notices, layout);

    const presenter = node('section', 'sl-presenter'), presentation = node('div', 'sl-present-viewport');
    presentation.dataset.surface = 'present';
    const presentPaint = createStage(presentation, media);
    const presentNav = node('div', 'sl-present-nav'), presentIndex = node('span', 'sl-count');
    presentIndex.setAttribute('role', 'status');
    presentNav.append(button('prev', 'Previous slide', { mark: 'prev', hideLabel: true }), presentIndex,
        button('next', 'Next slide', { mark: 'next', hideLabel: true }),
        button('exit-present', 'Exit presentation', { mark: 'close', hideLabel: true }));
    presenter.append(presentation, presentNav);
    app.append(recovery, library, editor, presenter, dialog, fitProbe);
    root.replaceChildren(app);

    let inputs, dockKey, objectsKey, notesKey, noteDraftKey, libraryKey, fitted;
    let returnFocus, formatPress, staleTextSelection;
    const closeMenu = () => { menu.open = false; };
    const listeners = new AbortController();
    function on(target, type, fn) { target.addEventListener(type, fn, { signal: listeners.signal }); }
    on(root, 'click', (event) => {
        if (!menu.contains(event.target)) closeMenu();
        const control = event.target.closest('button[data-action]');
        const press = formatPress;
        formatPress = null;
        if (!control || control.disabled) return;
        if (menuBody.contains(control)) closeMenu();
        if (control.closest('.sl-formats') && (event.detail || event.pointerType)) {
            if (press?.control === control) events.action(control.dataset.action, control, press.target);
        } else events.action(control.dataset.action, control);
    });
    on(root, 'pointerdown', (event) => {
        if (!event.isPrimary || event.button !== 0) return;
        if (event.target === staleTextSelection) staleTextSelection = null;
        const control = event.target.closest('.sl-formats button');
        formatPress = control && !control.disabled ? { control, target: events.formatTarget(control.dataset.action) } : null;
        // Keep the selection visible for a mouse press. On touch WebKit can
        // suppress activation entirely if pointerdown is canceled.
        if (formatPress && event.pointerType !== 'touch' && document.activeElement?.dataset.field === 'text') event.preventDefault();
    });
    on(root, 'pointercancel', (event) => { if (event.isPrimary) formatPress = null; });
    on(tabs, 'keydown', (event) => {
        const next = event.key === 'Home' ? editTab : event.key === 'End' ? notesTab
            : ['ArrowLeft', 'ArrowRight'].includes(event.key) ? (event.target === editTab ? notesTab : editTab) : null;
        if (!next) return;
        event.preventDefault();
        next.click();
        if (next.tabIndex === 0) next.focus({ preventScroll: true });
    });
    for (const type of ['beforeinput', 'input', 'change', 'compositionstart', 'compositionend', 'select', 'focusin', 'focusout']) {
        on(root, type, (event) => {
            if (type === 'input' && event.target === staleTextSelection) staleTextSelection = null;
            if (event.target.dataset.field) events.field(type, event.target, event);
        });
    }
    on(dialog, 'close', () => {
        if (returnFocus?.isConnected && returnFocus.getClientRects().length) returnFocus.focus({ preventScroll: true });
        else (editor.hidden ? library : title).focus({ preventScroll: true });
        returnFocus = null;
    });
    on(dialog, 'cancel', (event) => { if (dialog.querySelector('.sl-dialog-actions > button:disabled')) event.preventDefault(); });
    on(document, 'keydown', (event) => {
        if (event.target === staleTextSelection &&
            ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) staleTextSelection = null;
        if (!dialog.open && event.key === 'Escape' && menu.open) {
            event.preventDefault();
            closeMenu();
            menuTitle.focus();
            return;
        }
        if (!dialog.open) events.key(event);
    });
    title.tabIndex = -1;
    library.tabIndex = -1;

    function drawNotes(comments, choices, state) {
        const newKey = JSON.stringify([comments, comments.map(({ element_id }) => choices.get(element_id || ''))]);
        if (notesKey !== newKey) {
            notesKey = newKey;
            const fragment = document.createDocumentFragment();
            if (!comments.length) fragment.append(node('p', 'sl-subtle', 'No notes on this slide yet.'));
            for (const comment of comments) {
                const entry = node('article', `sl-note${comment.resolved_at ? ' sl-resolved' : ''}`);
                const heading = node('header', 'sl-note-by');
                const author = node('div', 'sl-note-author');
                const name = comment.imported ? (comment.author === 'owner' ? 'Imported owner' : 'Imported agent')
                    : comment.author === 'owner' ? 'You' : 'Agent';
                author.append(node('strong', '', name));
                const target = button('note-target', choices.get(comment.element_id || '') || 'Slide');
                target.dataset.noteTarget = comment.element_id || '';
                author.append(target);
                heading.append(author);
                if (comment.resolved_at) heading.append(node('span', '', 'Resolved'));
                else {
                    const resolve = button('resolve-note', 'Resolve');
                    resolve.dataset.commentId = comment.id;
                    heading.append(resolve);
                }
                entry.append(heading, node('p', '', comment.text));
                fragment.append(entry);
            }
            notes.list.replaceChildren(fragment);
        }
        if (noteDraftKey !== state.noteKey) {
            noteDraftKey = state.noteKey;
            // Native text input and an in-progress click or Space press belong
            // to the old target's controls, never to the fallback slide.
            for (const key of ['draft', 'post']) {
                const control = notes[key].cloneNode(true);
                control.dataset.noteKey = state.noteKey;
                notes[key].replaceWith(control);
                notes[key] = control;
            }
        }
        notes.target.textContent = state.element ? ` for ${choices.get(state.element.id)}` : ' for this slide';
        textValue(notes.draft, state.note || '');
    }

    function showTextFit(element) {
        if (!element) {
            if (fitted) textFit.textContent = '';
            fitted = undefined;
            return;
        }
        if (fitted?.runs === element.runs && fitted.style === element.style &&
            fitted.w === element.w && fitted.h === element.h) return;
        // The module loads its stylesheet asynchronously; don't cache a guess.
        if (getComputedStyle(fitBox).display !== 'flex') return;
        fitted = element;
        const message = textOverflows(fitBox, element)
            ? 'Text does not fit this box. Resize it in Placement or shorten the text.' : '';
        fitBox.replaceChildren();
        if (textFit.textContent !== message) textFit.textContent = message;
    }

    function dockFields(slide, element, state, comments, count) {
        dock.hidden = !slide;
        showTextFit(state.dockTab === 'edit' && element?.type === 'text' ? element : null);
        if (!slide) return;
        const type = element?.type || 'slide';
        const key = `${state.doc.id}:${element?.id || slide.id}`;
        if (dockKey !== key) {
            dockKey = key;
            staleTextSelection = null;
            // Like Post note, these native buttons must not carry a held
            // pointer or Space press from the old selection to the new one.
            const nextRelease = release.cloneNode(true), nextReleaseObjects = releaseObjects.cloneNode(true);
            release.replaceWith(nextRelease);
            releaseObjects.replaceWith(nextReleaseObjects);
            release = nextRelease;
            releaseObjects = nextReleaseObjects;
            editFields.replaceChildren(makeEditor(type));
            inputs = Object.fromEntries(Array.from(editFields.querySelectorAll('[data-field]'), (el) => [el.dataset.field, el]));
        }
        const choices = new Map([['', 'Slide'], ...slide.elements.map((el) => [el.id, objectLabel(el)])]);
        const keyChoices = JSON.stringify([...choices]);
        if (keyChoices !== objectsKey) {
            objectsKey = keyChoices;
            const option = (id, text) => { const row = node('option', '', text); row.value = id; return row; };
            objects.replaceChildren(...Array.from(choices, ([id, text]) => option(id, text)));
        }
        objects.hidden = !slide.elements.length;
        dockHeading.hidden = !objects.hidden;
        dockHeading.textContent = 'Slide';
        objects.value = element?.id || '';
        const guard = (element || slide).guard;
        const guarded = element ? 0 : slide.elements.filter((el) => el.guard.length).length;
        protection.hidden = !guard.length && !guarded;
        release.hidden = !guard.length;
        releaseObjects.hidden = !guarded;
        const own = !guard.length ? '' : !element && guard.includes('*')
            ? 'The slide itself is protected from the agent.' : protectionText(guard);
        protectedFields.textContent = [own, guarded ? guarded === 1 ? '1 protected object on this slide.'
            : `${guarded} protected objects on this slide.` : ''].filter(Boolean).join(' ');
        const onNotes = state.dockTab === 'notes';
        for (const [tab, active] of [[editTab, !onNotes], [notesTab, onNotes]]) {
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
        }
        const label = count ? `Notes (${count})` : 'Notes';
        notesTab.firstElementChild.textContent = label;
        notesTab.setAttribute('aria-label', label);
        notes.scope.hidden = !onNotes;
        editHost.hidden = onNotes;
        if (onNotes) drawNotes(comments, choices, state);
        else if (type === 'text') {
            const input = inputs.text, value = editorText(element.runs);
            if (!state.transient && input.value !== value) {
                const { selectionStart: start, selectionEnd: end } = input;
                // Replacing the text invalidates the old range. A collapsed
                // range here must not imply that the user chose the whole box.
                if (start < end) staleTextSelection = input;
                input.value = value;
                if (document.activeElement === input || staleTextSelection === input) input.setSelectionRange(start, start);
            }
            const properties = textProperties(element, inputs.text.selectionStart, inputs.text.selectionEnd);
            for (const id of ['bold', 'italic', 'underline']) editHost.querySelector(`[data-action=${id}]`)
                .setAttribute('aria-pressed', properties[id] === undefined ? 'mixed' : String(properties[id]));
            for (const id of ['font', 'size', 'color']) {
                updateValue(inputs[id], properties[id] ?? (id === 'color' ? element.style.color || '#111111' : ''), state.dirtyField);
                if (id !== 'color') inputs[id].placeholder = properties[id] === undefined ? 'Mixed' : '';
            }
            updateValue(inputs.align, element.style.align, state.dirtyField);
            updateValue(inputs.valign, element.style.valign, state.dirtyField);
        }
        if (type === 'slide') updateValue(inputs.background, slide.background ?? state.doc.background ?? '#FFFFFF', state.dirtyField);
        if (type === 'image') updateValue(inputs.fit, element.fit, state.dirtyField);
        if (type === 'shape') {
            for (const id of ['shape', 'fill', 'stroke', 'stroke_width']) updateValue(inputs[id], element[id] ?? '#111111', state.dirtyField);
        }
        if (element) for (const id of ['x', 'y', 'w', 'h', 'rotation']) updateValue(inputs[id], Math.round(element[id] * 100) / 100, state.dirtyField);
    }

    function disable(scope, ids, value) {
        scope.querySelectorAll('button[data-action]').forEach((el) => { if (ids.includes(el.dataset.action)) el.disabled = value; });
    }
    return {
        el: app,
        get textInput() { return inputs?.text; },
        get needsTextSelection() {
            if (!staleTextSelection) return false;
            if (staleTextSelection.selectionStart < staleTextSelection.selectionEnd) staleTextSelection = null;
            return Boolean(staleTextSelection);
        },
        get modalOpen() { return dialog.open; },
        library(state) {
            showTextFit(null);
            library.hidden = false; editor.hidden = presenter.hidden = true;
            const key = JSON.stringify([state.loading, state.message, state.decks, state.openAgain]);
            if (key === libraryKey) return;
            libraryKey = key;
            const header = node('header', 'sl-library-head');
            const controls = node('div', 'sl-row');
            controls.append(button('refresh-library', 'Refresh'), button('import', 'Import file'),
                button('new', 'New presentation', { mark: 'plus', tone: 'primary' }));
            header.append(node('h2', '', 'Presentations'), controls);
            library.replaceChildren(header);
            if (state.message) {
                const notice = node('div', 'sl-library-status');
                notice.setAttribute('role', 'status');
                notice.append(node('p', '', state.message));
                if (state.openAgain) notice.append(button('reopen-deck', 'Retry opening'));
                library.append(notice);
            }
            if (state.loading) library.append(node('p', 'sl-library-status', 'Loading presentations…'));
            else if (state.decks?.length) {
                const rows = node('div', 'sl-decks');
                const titles = new Map();
                for (const doc of state.decks) titles.set(doc.title, (titles.get(doc.title) || 0) + 1);
                for (const doc of state.decks) {
                    const text = node('span', 'sl-deck-row-text');
                    const date = new Date(doc.updated_at);
                    const repeated = titles.get(doc.title) > 1;
                    const meta = `${doc.slides} ${doc.slides === 1 ? 'slide' : 'slides'}` +
                        (Number.isFinite(date.getTime()) ? ` · ${date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })}` : '') +
                        (repeated ? ` · ${doc.id}` : '');
                    const control = button('open', `Open ${doc.title}${repeated ? `, ${meta}` : ''}`);
                    control.dataset.documentId = doc.id;
                    control.className = 'sl-deck-row';
                    text.append(node('strong', '', doc.title), node('small', '', meta));
                    control.replaceChildren(icon('file'), text, icon('next'));
                    rows.append(control);
                }
                library.append(rows);
            } else if (state.decks) {
                const intro = node('div', 'sl-intro');
                intro.append(node('div', 'sl-intro-art'), node('h3', '', 'Make a deck together'),
                    node('p', '', 'Arrange slides here, add the agent’s images, and leave notes on the objects you want changed.'));
                library.append(intro);
            }
            for (const control of controls.querySelectorAll('button')) control.disabled = state.loading;
        },
        editor(state) {
            library.hidden = true;
            editor.hidden = Boolean(state.present);
            presenter.hidden = !state.present;
            if (state.present) {
                showTextFit(null);
                presentPaint.draw(state.doc, state.slide);
                presentIndex.textContent = `${state.index + 1} / ${state.doc.slides.length}`;
                disable(presenter, ['prev'], state.index <= 0);
                disable(presenter, ['next'], state.index >= state.doc.slides.length - 1);
                return;
            }
            if (title.textContent !== state.doc.title) { title.textContent = state.doc.title; title.title = state.doc.title; }
            if (status.textContent !== state.status) status.textContent = state.status;
            status.dataset.state = state.status;
            status.title = state.status;
            menuBody.querySelector('[data-action=unlock-deck]').hidden = !state.doc.guard?.length;
            count.textContent = state.doc.slides.length;
            const counts = new Map();
            for (const { slide_id, resolved_at } of state.doc.comments) {
                if (!resolved_at) counts.set(slide_id, (counts.get(slide_id) || 0) + 1);
            }
            rail.draw(state.doc, state.slide?.id, counts);
            blank.hidden = Boolean(state.slide);
            viewport.style.setProperty('--slide-ratio', `${state.doc.size.w} / ${state.doc.size.h}`);
            stagePaint.draw(state.doc, state.slide, { zoom: state.zoom, selected: state.element?.id, optimistic: state.optimistic });
            if (zoom.value !== String(state.zoom)) zoom.value = state.zoom;
            dockFields(state.slide, state.element, state, state.doc.comments.filter((c) => c.slide_id === state.slide?.id), counts.get(state.slide?.id));
            disable(head, ['undo'], state.blocked || !state.canUndo);
            disable(head, ['redo'], state.blocked || !state.canRedo);
            disable(head, ['library'], state.blocked);
            disable(head, ['present'], state.blocked || !state.slide);
            disable(head, ['new', 'import', 'rename', 'pptx', 'bundle', 'unlock-deck', 'delete-deck'], state.blocked);
            disable(film, ['add-slide'], state.blocked || state.doc.slides.length >= 200);
            disable(blank, ['add-slide'], state.blocked);
            disable(film, ['earlier'], state.blocked || state.index <= 0);
            disable(film, ['later'], state.blocked || state.index < 0 || state.index >= state.doc.slides.length - 1);
            disable(film, ['duplicate-slide'], state.blocked || !state.slide || state.doc.slides.length >= 200);
            disable(film, ['delete-slide'], state.blocked || !state.slide);
            disable(stage, ['add-text', 'add-image', 'add-shape'], state.blocked || !state.slide || state.slide.elements.length >= 200);
            disable(dock, ['unlock', 'unlock-objects', 'delete-object', 'forward', 'backward', 'post-note', 'resolve-note', 'clear-fill',
                'clear-stroke', 'clear-background'], state.blocked);
            disable(dock, ['forward'], state.blocked || state.elementIndex >= state.slide?.elements.length - 1);
            disable(dock, ['backward'], state.blocked || state.elementIndex <= 0);
            disable(editHost, ['bold', 'italic', 'underline'], state.editBlocked);
            for (const [id, field] of Object.entries(inputs || {})) {
                if (id === 'text') field.readOnly = state.editBlocked && !state.composing;
                else if (['font', 'size', 'color', 'align', 'valign'].includes(id)) field.disabled = state.editBlocked && state.dirtyField !== field;
                else field.disabled = state.blocked;
            }
        },
        notice(message, tone, controls = []) {
            const key = JSON.stringify([message, tone, controls]);
            if (notices.dataset.key === key) return;
            notices.dataset.key = key;
            notices.hidden = !message;
            notices.dataset.tone = tone || '';
            notices.replaceChildren(...(message ? [node('span', '', message), ...controls.map(([action, label]) => button(action, label))] : []));
        },
        recovery(count, blocked) {
            recovery.hidden = !count;
            recover.disabled = blocked;
            const message = count === 1 ? 'An unposted note lost its target.' : `${count} unposted notes lost their targets.`;
            if (count && recoveryText.textContent !== message) recoveryText.textContent = message;
        },
        show(titleText, body, controls, { subtitle, status, scrollLabel } = {}) {
            if (!dialog.open) {
                const active = document.activeElement;
                returnFocus = menuBody.contains(active) ? menuTitle : (app.contains(active) ? active : null);
            }
            const header = node('header', 'sl-dialog-head');
            const heading = node('h3', '', titleText);
            heading.id = 'slides-dialog-title';
            heading.tabIndex = -1;
            header.append(heading);
            if (subtitle) header.append(node('p', 'sl-file-name', subtitle));
            body.classList.add('sl-dialog-scroll');
            if (scrollLabel) {
                body.tabIndex = 0;
                body.setAttribute('role', 'region');
                body.setAttribute('aria-label', scrollLabel);
            }
            const buttons = node('footer', 'sl-dialog-actions');
            for (const { label, tone, run } of controls) {
                const control = button(null, label, { tone });
                control.addEventListener('click', () => {
                    if (!control.disabled && dialog.open && dialog.contains(control)) run(control);
                });
                buttons.append(control);
            }
            if (status) buttons.append(status);
            dialog.replaceChildren(header, body, buttons);
            if (!dialog.open) dialog.showModal();
            heading.focus({ preventScroll: true });
            body.scrollTop = 0;
            return { dialog, buttons };
        },
        close() { if (dialog.open) dialog.close(); },
        closeMenu,
        openFile(accept) {
            file?.remove();
            file = inputField('file', 'file');
            file.hidden = true;
            file.accept = accept;
            app.insertBefore(file, dialog);
            file.click();
            return file;
        },
        presentFocus() { presenter.querySelector('[data-action=exit-present]').focus({ preventScroll: true }); },
        retryImages() { media.retry(); stagePaint.resetImages(); presentPaint.resetImages(); rail.reset(); },
        dispose() { listeners.abort(); rail.dispose(); stagePaint.dispose(); presentPaint.dispose(); },
    };
}
