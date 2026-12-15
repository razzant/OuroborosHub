// The wire distinguishes an absent override from an explicit false or null.
export const TEXT_LIMIT = 2000;
const RUN_LIMIT = 200;
const RUN_STYLE = ['font', 'size', 'color', 'bold', 'italic', 'underline'];
const defaults = { font: 'Arial', size: 32, color: '#111111', bold: false, italic: false, underline: false };
export const runText = (runs) => runs.map((run) => run.text).join('');
export const editorText = (runs) => runText(runs).replace(/\r\n?/g, '\n');
export const characterCount = (value) => Array.from(value).length;
const sameOverrides = (left, right) => RUN_STYLE.every((key) => left[key] === right[key]);

// A textarea normalizes CR and CRLF, even when CR and LF belong to separate
// runs. Convert its UTF-16 offsets back to the original, lossless wire text.
function wireOffsets(text, start, end) {
    let first = start, last = end, skipped = 0;
    for (const match of text.matchAll(/\r\n/g)) {
        const index = match.index - skipped++;
        if (index >= end) break;
        if (index < start) first++;
        last++;
    }
    return [first, last];
}

function mergeRuns(parts) {
    const runs = [];
    for (const run of parts) {
        if (!run.text) continue;
        const prev = runs.at(-1);
        if (prev && sameOverrides(prev, run)) prev.text += run.text;
        else runs.push({ ...run });
    }
    if (!runs.length) runs.push({ ...(parts[0] || {}), text: '' });
    if (runs.length > RUN_LIMIT) throw new Error('This change would create more than 200 styled text fragments.');
    return runs;
}

function sliceRuns(runs, from, to) {
    const output = [];
    let at = 0;
    for (const run of runs) {
        const text = run.text.slice(Math.max(0, from - at), Math.max(0, to - at));
        if (text) output.push({ ...run, text });
        at += run.text.length;
        if (at >= to) break;
    }
    return output;
}

function editBetween(before, after, selection, caret, type) {
    const matches = (from, to) => from <= caret && caret <= after.length &&
        before.slice(0, from) === after.slice(0, from) && before.slice(to) === after.slice(caret);
    if (selection) {
        const { start, end } = selection;
        if (matches(start, end)) return [start, end, caret];
        // For identical neighboring characters, browser caret/intent disambiguates
        // which formatted character really disappeared.
        if (start === end && type?.endsWith('Backward') && matches(caret, start)) return [caret, start, caret];
        const removed = before.length - after.length;
        if (start === end && type?.endsWith('Forward') && removed > 0 && matches(start, start + removed)) {
            return [start, start + removed, caret];
        }
    }
    // IME/spellcheck/other browser edits may not report a useful beforeinput
    // range. The shared prefix and suffix split by code point, not surrogate.
    const a = Array.from(before), b = Array.from(after);
    let left = 0, right = 0;
    while (left < a.length && left < b.length && a[left] === b[left]) left++;
    while (right + left < a.length && right + left < b.length &&
        a[a.length - 1 - right] === b[b.length - 1 - right]) right++;
    const from = a.slice(0, left).join('').length;
    const commonEnd = a.slice(a.length - right).join('').length;
    return [from, before.length - commonEnd, after.length - commonEnd];
}

export function textChange(runs, text, selection, caret, inputType) {
    const before = editorText(runs);
    if (text === before) return null;
    if (characterCount(text) > TEXT_LIMIT) throw new Error('A text box can hold up to 2,000 characters.');
    const [start, end, afterEnd] = editBetween(before, text, selection, caret, inputType);
    return { start, end, insert: text.slice(start, afterEnd) };
}

export function applyTextChange(runs, { start, end, insert }) {
    const wireText = runText(runs), [first, last] = wireOffsets(wireText, start, end);
    const prefix = sliceRuns(runs, 0, first), suffix = sliceRuns(runs, last, wireText.length);
    if (characterCount(wireText.slice(0, first) + insert + wireText.slice(last)) > TEXT_LIMIT) {
        throw new Error('A text box can hold up to 2,000 characters.');
    }
    // The trailing CRs are complete breaks. Converting only the last one
    // beside a new LF could still collapse the preceding CR into a CRLF.
    if ((insert || suffix[0]?.text)?.startsWith('\n')) {
        for (let i = prefix.length - 1; i >= 0; i--) {
            const run = prefix[i], trailing = run.text.match(/\r+$/)?.[0];
            if (!trailing) break;
            run.text = run.text.slice(0, -trailing.length) + '\n'.repeat(trailing.length);
            if (trailing.length < run.text.length) break;
        }
    }
    // Replacement inherits the first replaced character; an insertion at a
    // boundary inherits the previous one, as in an ordinary text editor.
    const style = (last > first ? sliceRuns(runs, first, last)[0] : prefix.at(-1)) || suffix[0] || runs[0];
    return mergeRuns([...prefix, { ...style, text: insert }, ...suffix]);
}

function pointBoundary(text, at, side) {
    const code = text.charCodeAt(at);
    return code >= 0xdc00 && code <= 0xdfff ? at + side : at;
}

export function styleSelection(runs, start, end, property, value) {
    const text = runText(runs);
    if (!RUN_STYLE.includes(property) || start >= end) return runs;
    [start, end] = wireOffsets(text, start, end);
    start = pointBoundary(text, start, -1);
    end = pointBoundary(text, end, 1);
    const styled = sliceRuns(runs, start, end).map((run) => ({ ...run, [property]: value }));
    return mergeRuns([...sliceRuns(runs, 0, start), ...styled, ...sliceRuns(runs, end, text.length)]);
}

export function formatRange(element, property, start, end) {
    return RUN_STYLE.includes(property) && start < end ? { start, end, text: runText(element.runs) } : null;
}

// A format command carries the property, not a frozen replacement of the box.
// Range offsets are meaningful only against the text that was selected.
export function formatPatch(element, { property, value, range }) {
    if (range) {
        if (runText(element.runs) !== range.text) return null;
        return { runs: styleSelection(element.runs, range.start, range.end, property, value) };
    }
    const set = { style: { ...element.style, [property]: value } };
    if (RUN_STYLE.includes(property) && element.runs.some((run) => property in run)) {
        set.runs = element.runs.map(({ [property]: removed, ...rest }) => rest);
    }
    return set;
}

export function textProperties(element, start, end) {
    const chosen = start < end ? sliceRuns(element.runs, ...wireOffsets(runText(element.runs), start, end)) : element.runs;
    const value = (run, key) => run[key] === undefined ? element.style[key] : run[key];
    return Object.fromEntries(RUN_STYLE.map((key) => {
        const first = chosen.length ? value(chosen[0], key) : element.style[key];
        return [key, chosen.every((run) => value(run, key) === first) ? first : undefined];
    }));
}

function setStyle(node, style) {
    if (style.font !== undefined) node.style.fontFamily = style.font;
    if (style.size !== undefined) node.style.fontSize = `${style.size}px`;
    if (style.color !== undefined) node.style.color = style.color ?? 'transparent';
    if (style.bold !== undefined) node.style.fontWeight = style.bold ? '700' : '400';
    if (style.italic !== undefined) node.style.fontStyle = style.italic ? 'italic' : 'normal';
    // Do not set decoration on the parent: a descendant cannot cancel an
    // ancestor's underline via text-decoration:none.
    if (style.underline !== undefined) node.style.textDecorationLine = style.underline ? 'underline' : 'none';
}

export function paintText(node, element) {
    const style = { ...defaults, ...element.style };
    node.style.justifyContent = { top: 'flex-start', middle: 'center', bottom: 'flex-end' }[style.valign] || 'flex-start';
    const line = document.createElement('div');
    line.className = 'sl-text-runs';
    line.style.textAlign = style.align || 'left';
    setStyle(line, { ...style, underline: undefined });
    const wire = runText(element.runs);
    let end = 0;
    for (const run of element.runs) {
        const span = document.createElement('span');
        end += run.text.length;
        // Normalize only the displayed text. For a CRLF across styled runs,
        // keep the LF (and its style); the CR does not make a second line.
        const displayed = wire[end] === '\n' ? run.text.replace(/\r$/, '') : run.text;
        span.textContent = displayed.replace(/\r\n?/g, '\n');
        setStyle(span, { underline: style.underline, ...run });
        line.append(span);
    }
    node.replaceChildren(line);
}
