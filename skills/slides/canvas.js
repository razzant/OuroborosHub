import { paintText, runText } from './text.js';

const svgNS = 'http://www.w3.org/2000/svg';
export const clamp = (n, min, max) => Math.min(max, Math.max(min, n));
export const objectName = (el) => el.type === 'text' ? 'Text' : el.type === 'image' ? 'Image'
    : { rect: 'Rectangle', ellipse: 'Ellipse', triangle: 'Triangle' }[el.shape] || 'Shape';
export function objectLabel(el) {
    const excerpt = el.type === 'text' ? Array.from(runText(el.runs).replace(/\s+/g, ' ').trim()).slice(0, 55).join('') : '';
    return excerpt ? `Text: ${excerpt}` : objectName(el);
}

export function mediaCache(api) {
    let deck;
    const entries = new Map();
    const release = (entry) => { entry.abort.abort(); if (entry.url) URL.revokeObjectURL(entry.url); };
    return {
        use(id) {
            if (deck === id) return;
            entries.forEach(release);
            entries.clear();
            deck = id;
        },
        retain(ids) {
            for (const [id, entry] of entries) {
                if (ids.has(id)) continue;
                release(entry);
                entries.delete(id);
            }
        },
        get(id) {
            if (!entries.has(id)) {
                const abort = new AbortController();
                const entry = { abort };
                entry.promise = api.image(deck, id, abort.signal).then((blob) => {
                    if (!abort.signal.aborted) entry.url = URL.createObjectURL(blob);
                    return entry.url || '';
                }, () => '');
                entries.set(id, entry);
            }
            return entries.get(id).promise;
        },
        retry() {
            for (const [id, entry] of entries) if (!entry.url) { release(entry); entries.delete(id); }
        },
    };
}

function setBox(node, el) {
    node.style.left = `${el.x}px`;
    node.style.top = `${el.y}px`;
    node.style.width = `${el.w}px`;
    node.style.height = `${el.h}px`;
    node.style.transform = `rotate(${el.rotation || 0}deg)`;
}

function paintShape(node, el) {
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${el.w} ${el.h}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('aria-hidden', 'true');
    const outline = el.stroke == null ? 0 : Math.min(el.stroke_width, el.w, el.h);
    // A zero-area SVG rect/ellipse paints nothing. The outline has filled
    // the silhouette, so paint it as a solid shape in the outline color.
    const solid = outline >= Math.min(el.w, el.h);
    const width = solid ? 0 : outline;
    const inset = width / 2;
    const symbol = document.createElementNS(svgNS, { rect: 'rect', ellipse: 'ellipse', triangle: 'polygon' }[el.shape]);
    const box = el.shape === 'rect' ? { x: inset, y: inset, width: el.w - width, height: el.h - width }
        : el.shape === 'ellipse' ? { cx: el.w / 2, cy: el.h / 2, rx: el.w / 2 - inset, ry: el.h / 2 - inset }
            : { points: `${el.w / 2},${inset} ${el.w - inset},${el.h - inset} ${inset},${el.h - inset}` };
    for (const [key, value] of Object.entries({ ...box, fill: (solid ? el.stroke : el.fill) ?? 'none', stroke: el.stroke ?? 'none',
        'stroke-width': width, 'stroke-linejoin': 'round' })) symbol.setAttribute(key, value);
    svg.append(symbol);
    node.replaceChildren(svg);
}

function paintImage(node, el, media, report) {
    const img = document.createElement('img');
    img.alt = '';
    img.draggable = false;
    img.decoding = 'async';
    img.style.objectFit = el.fit;
    const placeholder = document.createElement('span');
    placeholder.className = 'sl-image-missing';
    placeholder.textContent = 'Loading image…';
    function missing() {
        if (!placeholder.isConnected) return;
        placeholder.textContent = 'Image unavailable';
        report?.();
    }
    img.addEventListener('load', () => { placeholder.hidden = true; }, { once: true });
    img.addEventListener('error', missing, { once: true });
    node.replaceChildren(img, placeholder);
    media.get(el.media_id).then((url) => {
        if (!placeholder.isConnected) return;
        if (url) img.src = url;
        else missing();
    });
}

function paintObject(holder, el, media, report) {
    const old = holder.data;
    setBox(holder.node, el);
    if (el.type === 'text' && (el.runs !== old?.runs || el.style !== old?.style)) paintText(holder.art, el);
    if (el.type === 'image' && (el.media_id !== old?.media_id || el.fit !== old?.fit)) paintImage(holder.art, el, media, report);
    if (el.type === 'shape' && (!old || ['shape', 'fill', 'stroke', 'stroke_width', 'w', 'h'].some((key) => el[key] !== old[key]))) {
        paintShape(holder.art, el);
    }
    if (holder.node.tabIndex >= 0 && (el.runs !== old?.runs || el.shape !== old?.shape || !old)) {
        holder.node.setAttribute('aria-label', objectLabel(el));
    }
    holder.data = el;
}

function makePlane(container) {
    const fit = document.createElement('div');
    fit.className = 'sl-slide-fit';
    const plane = document.createElement('div');
    plane.className = 'sl-plane';
    const art = document.createElement('div');
    art.className = 'sl-artwork';
    plane.append(art);
    fit.append(plane);
    container.append(fit);
    return { fit, plane, art };
}

function makeObject(el, interactive) {
    const node = document.createElement('div');
    node.className = 'sl-object';
    if (interactive) {
        node.dataset.elementId = el.id;
        node.setAttribute('role', 'button');
        node.setAttribute('aria-pressed', 'false');
        node.tabIndex = 0;
    }
    const art = document.createElement('div');
    art.className = `sl-art sl-art-${el.type}`;
    node.append(art);
    return { node, art, data: null };
}

export function paintThumbnail(box, doc, slide, media) {
    const { plane, fit, art } = makePlane(box);
    fit.setAttribute('aria-hidden', 'true');
    const scale = box.clientWidth / doc.size.w;
    plane.style.width = `${doc.size.w}px`;
    plane.style.height = `${doc.size.h}px`;
    plane.style.transform = `scale(${scale})`;
    fit.style.width = '100%';
    fit.style.height = '100%';
    art.style.backgroundColor = slide.background ?? doc.background ?? '#FFFFFF';
    for (const el of slide.elements) {
        const holder = makeObject(el, false);
        art.append(holder.node);
        paintObject(holder, el, media);
    }
    return (width) => { plane.style.transform = `scale(${width / doc.size.w})`; };
}

function moveBox(start, corner, dx, dy) {
    if (!corner) return { x: clamp(start.x + dx, -100000, 100000), y: clamp(start.y + dy, -100000, 100000) };
    // Resize in the object's own axes and leave the opposite rotated corner
    // where it is. Stored coordinates are the unrotated box's top left.
    const ax = corner.includes('w') ? -1 : 1, ay = corner.includes('n') ? -1 : 1;
    const angle = (start.rotation || 0) * Math.PI / 180;
    const c = Math.cos(angle), s = Math.sin(angle);
    const w = clamp(start.w + ax * (dx * c + dy * s), 1, 20000);
    const h = clamp(start.h + ay * (dy * c - dx * s), 1, 20000);
    const dw = w - start.w, dh = h - start.h, ox = ax * dw / 2, oy = ay * dh / 2;
    return { x: clamp(start.x + ox * c - oy * s - dw / 2, -100000, 100000),
        y: clamp(start.y + ox * s + oy * c - dh / 2, -100000, 100000), w, h };
}

export function createStage(viewport, media, handlers = null) {
    const { fit, plane, art } = makePlane(viewport);
    const mounted = new Map();
    let doc, gesture, selected, zoom = 1, timer, selectedBox, activeSlide;
    if (handlers) {
        selectedBox = document.createElement('div');
        selectedBox.className = 'sl-selection';
        selectedBox.hidden = true;
        for (const [corner, label] of Object.entries({ nw: 'top left', ne: 'top right', sw: 'bottom left', se: 'bottom right' })) {
            const handle = document.createElement('span');
            handle.dataset.resize = corner;
            handle.className = 'sl-resize-handle';
            handle.setAttribute('aria-hidden', 'true');
            handle.title = `Resize from ${label}`;
            selectedBox.append(handle);
        }
        plane.append(selectedBox);
    }
    const adjust = () => {
        if (!doc) return;
        const padding = getComputedStyle(viewport);
        const width = viewport.clientWidth - parseFloat(padding.paddingLeft) - parseFloat(padding.paddingRight);
        const height = viewport.clientHeight - parseFloat(padding.paddingTop) - parseFloat(padding.paddingBottom);
        if (Math.min(width, height) <= 0) return;
        const scale = Math.min(width / doc.size.w, height / doc.size.h) * zoom;
        fit.style.width = `${doc.size.w * scale}px`;
        fit.style.height = `${doc.size.h * scale}px`;
        plane.style.setProperty('--sl-unit', `${1 / scale}px`);
        plane.style.transform = `scale(${scale})`;
    };
    const ro = new ResizeObserver(() => { cancelAnimationFrame(timer); timer = requestAnimationFrame(adjust); });
    ro.observe(viewport);
    const events = new AbortController();
    const on = (event, callback) => viewport.addEventListener(event, callback, { signal: events.signal });

    function end(event, save) {
        if (!gesture || (event && event.pointerId !== gesture.pointer)) return;
        const old = gesture;
        gesture = null;
        if (viewport.hasPointerCapture(old.pointer)) viewport.releasePointerCapture(old.pointer);
        handlers.gesture(false);
        if (save && old.change) handlers.move(old.slideId, old.id, old.change);
    }
    function resizeCorner(event) {
        const handle = event.target.closest('[data-resize]');
        if (!handle) return;
        // Hit areas stay finger-sized even when a box is tiny. DOM paint
        // order would let a lower handle cover the visible upper corner.
        const { clientX: x, clientY: y } = event;
        let closest = handle, distance = Infinity;
        for (const hit of document.elementsFromPoint(x, y)) {
            if (hit.parentElement !== selectedBox || !hit.dataset.resize) continue;
            const box = hit.getBoundingClientRect();
            const delta = (x - box.left - box.width / 2) ** 2 + (y - box.top - box.height / 2) ** 2;
            if (delta < distance) { closest = hit; distance = delta; }
        }
        return closest.dataset.resize;
    }
    if (handlers) {
        on('pointerdown', (event) => {
            if (!event.isPrimary || event.button !== 0 || gesture || !doc) return;
            const resize = resizeCorner(event);
            const id = resize ? selected : event.target.closest('[data-element-id]')?.dataset.elementId;
            if (!id) { if (plane.contains(event.target)) handlers.select(null); return; }
            const holder = mounted.get(id);
            if (!holder) return;
            const rect = plane.getBoundingClientRect();
            if (handlers.select(id) === false) return;
            if (event.pointerType === 'mouse') {
                // Keep arrow and Delete shortcuts after a click, without a
                // second ring when focus followed the pointer from the dock.
                holder.node.dataset.pointerFocus = '';
                holder.node.focus({ preventScroll: true });
                if (document.activeElement !== holder.node) delete holder.node.dataset.pointerFocus;
            }
            if (!handlers.canMove() || !rect.width || !rect.height) return;
            gesture = { id, slideId: activeSlide, resize, pointer: event.pointerId,
                x: event.clientX, y: event.clientY, scaleX: rect.width / doc.size.w, scaleY: rect.height / doc.size.h,
                start: holder.data, change: null };
            handlers.gesture(true);
            // Capture only when the pointer first moves. Capturing on down would
            // retarget the two clicks of a text object's native dblclick.
        });
        on('pointermove', (event) => {
            if (event.pointerId !== gesture?.pointer) return;
            const dx = event.clientX - gesture.x, dy = event.clientY - gesture.y;
            if (!gesture.change && Math.hypot(dx, dy) < 3) return;
            if (!viewport.hasPointerCapture(event.pointerId)) viewport.setPointerCapture(event.pointerId);
            gesture.change = moveBox(gesture.start, gesture.resize, dx / gesture.scaleX, dy / gesture.scaleY);
            const el = { ...gesture.start, ...gesture.change };
            setBox(mounted.get(el.id).node, el);
            setBox(selectedBox, el);
        });
        on('pointerup', (event) => end(event, true));
        on('pointercancel', (event) => end(event, false));
        on('lostpointercapture', (event) => {
            // A touch target loses its implicit capture when the viewport
            // takes over on the first move. Only loss at the viewport ends it.
            if (event.target === viewport) end(event, false);
        });
        on('pointerleave', (event) => { if (!gesture?.change) end(event, false); });
        on('click', (event) => {
            const id = event.target.closest('[data-element-id]')?.dataset.elementId;
            if (id && event.detail === 0) handlers.select(id);
        });
        on('dblclick', (event) => {
            const id = event.target.closest('[data-element-id]')?.dataset.elementId;
            if (mounted.get(id)?.data.type === 'text') handlers.edit(id);
        });
        on('focusout', (event) => { delete event.target.dataset.pointerFocus; });
        on('keydown', (event) => {
            delete event.target.dataset.pointerFocus;
            if (event.key === 'Escape' && gesture) { event.preventDefault(); event.stopPropagation(); end(null, false); return; }
            const id = event.target.closest('[data-element-id]')?.dataset.elementId;
            const el = mounted.get(id)?.data;
            if (!el) return;
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                handlers.select(id);
                if (el.type === 'text' && event.key === 'Enter') handlers.edit(id);
                return;
            }
            const step = event.shiftKey ? 20 : 4;
            const dir = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[event.key];
            if (dir && !event.ctrlKey && !event.metaKey && handlers.canMove()) {
                event.preventDefault();
                if (handlers.select(id) !== false) handlers.move(activeSlide, id, moveBox(el, null, ...dir));
            }
        });
    }
    return {
        draw(document_, slide, options = {}) {
            doc = document_;
            selected = options.selected;
            zoom = options.zoom || 1;
            activeSlide = slide?.id;
            fit.hidden = !slide;
            if (!slide) {
                art.replaceChildren();
                mounted.clear();
                if (selectedBox) selectedBox.hidden = true;
                return;
            }
            plane.style.width = `${doc.size.w}px`;
            plane.style.height = `${doc.size.h}px`;
            art.style.backgroundColor = slide.background ?? doc.background ?? '#FFFFFF';
            const ids = new Set(slide.elements.map((el) => el.id));
            for (const [id, holder] of mounted) if (!ids.has(id)) { holder.node.remove(); mounted.delete(id); }
            slide.elements.forEach((base, index) => {
                const el = options.optimistic?.(base) || base;
                if (!mounted.has(el.id)) mounted.set(el.id, makeObject(el, Boolean(handlers)));
                const holder = mounted.get(el.id);
                if (art.children[index] !== holder.node) art.insertBefore(holder.node, art.children[index] || null);
                if (gesture?.id !== el.id) paintObject(holder, el, media, handlers?.imageMissing);
                if (handlers) holder.node.setAttribute('aria-pressed', String(el.id === selected));
            });
            if (selectedBox) {
                const el = mounted.get(selected)?.data;
                selectedBox.hidden = !el;
                if (el && !gesture?.change) setBox(selectedBox, el);
            }
            adjust();
        },
        resetImages() { for (const holder of mounted.values()) if (holder.data?.type === 'image') holder.data = null; },
        dispose() { events.abort(); ro.disconnect(); cancelAnimationFrame(timer); },
    };
}
