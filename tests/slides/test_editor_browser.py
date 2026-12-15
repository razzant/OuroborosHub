"""Slides in the pinned core's opaque ESM widget bridge, with real plugin handlers.

Set OUROBOROS_THEME_CORE_ROOT to run both engines (required when set, including
in Hub's widgets CI). The fixture supplies the surrounding page, asset leases
and a temporary extension store; it needs neither a supervisor socket nor an
installed profile.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import mimetypes
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from zipfile import ZipFile

import pytest
from starlette.requests import Request

PAYLOAD = Path(__file__).resolve().parents[2] / "skills" / "slides"
ROUTE = "/api/extensions/slides/"
LEASE = "/api/widgets/asset-leases"
ASSET = "/api/widget-assets/slides-fixture/"
PAGE = """<!doctype html><title>Slides fixture</title><script src="/static/theme.js"></script>
<meta http-equiv="Content-Security-Policy" content="worker-src 'none'">
<style>body { margin: 0 }
.widgets-frame { display: block; width: 100%; height: var(--widget-frame-height); border: 0 }</style>
<section data-widget-key="slides:slides"><div class="widgets-card-status"></div><div id="mount"></div></section>
<script type="module">
import { boardFrameGeometry, mountModuleWidget } from '/static/modules/widget_module.js';
import { createInlineFit } from '/static/modules/card_frames.js';
const tab = __FIXTURE_TAB__;
const mount = document.getElementById('mount');
const placement = new URLSearchParams(location.search).get('placement');
const status = document.querySelector('.widgets-card-status');
const fit = placement === 'message' ? createInlineFit(mount) : null;
const inline = fit ? { fit: fit.fit, fault: (text) => { status.textContent = text; } } : null;
const board = placement === 'board' ? {
    geometry: () => boardFrameGeometry(tab.render), starting() {}, attach: () => () => {},
} : null;
ouroTheme.set('light');
const dispose = await mountModuleWidget(mount, tab, tab.render, null, new Set(), inline, board);
window.disposeSlides = () => { fit?.dispose(); return dispose(); };
</script>"""


@pytest.fixture
def slide_upload_receipts():
    return []


@pytest.fixture
def slides_host(tmp_path, monkeypatch, slide_upload_receipts):
    core_root = os.environ.get("OUROBOROS_THEME_CORE_ROOT")
    if not core_root:
        pytest.skip("set OUROBOROS_THEME_CORE_ROOT to exercise the pinned ESM widget bridge")
    web = Path(core_root).resolve() / "web"
    assert (web / "modules/widget_module.js").is_file(), web

    spec = importlib.util.spec_from_file_location("_slides_browser_plugin", PAYLOAD / "plugin.py",
                                                 submodule_search_locations=[str(PAYLOAD)])
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    routes, tools, tab, on_unload = {}, {}, {}, []

    def register_tab(tab_id, title, *, render, **_):
        tab.update(skill="slides", tab_id=tab_id, title=title, generation="fixture",
                   ws_prefix="ext:slides:", render=render)

    plugin.register(SimpleNamespace(
        get_state_dir=lambda: tmp_path / "state",
        register_tool=lambda name, handler, **_: tools.update({name: handler}),
        register_route=lambda path, handler, *, methods: routes.update({(method, path): handler for method in methods}),
        register_ui_tab=register_tab, log=lambda *_: None, on_unload=on_unload.append,
    ))
    assets = {path: (PAYLOAD / path).read_bytes() for path in [tab["render"]["entry"], *tab["render"]["assets"]]}
    lease = {"token": "slides-fixture", "base_url": ASSET, "expires_in": 120, "renew_after": 40}
    faults = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, body=b"", status=200, headers=None):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {"Content-Type": "application/json"}).items():
                if name.lower() != "content-length":
                    self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Widget teardown can abort a read already in flight.

        def dispatch(self):
            url = urlsplit(self.path)
            path = url.path
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            method = self.command
            if method == "GET" and path == "/":
                return self.send(PAGE.replace("__FIXTURE_TAB__", json.dumps(tab)).encode(), headers={"Content-Type": "text/html"})
            if method == "GET" and path.startswith("/static/"):
                source = (web / path.removeprefix("/static/")).resolve()
                if source.is_relative_to(web) and source.is_file():
                    return self.send(source.read_bytes(), headers={"Content-Type": mimetypes.guess_type(source)[0]})
            if method == "GET" and path.startswith(ASSET) and path.removeprefix(ASSET) in assets:
                name = path.removeprefix(ASSET)
                return self.send(assets[name], headers={"Access-Control-Allow-Origin": "null",
                                                        "Content-Type": mimetypes.guess_type(name)[0]})
            if method == "POST" and path == LEASE:
                expected = {key: tab[key] for key in ("skill", "tab_id", "generation")}
                return self.send(lease) if json.loads(raw) == expected else self.send(status=400)
            if method == "POST" and path in (LEASE + "/renew", LEASE + "/revoke"):
                if json.loads(raw) != {"token": lease["token"]}:
                    return self.send(status=400)
                return self.send({"ok": True} if path.endswith("/revoke") else lease)
            if method == "POST" and path == "/api/widgets/fault":
                faults.append(json.loads(raw))
                return self.send({"ok": True})
            if path == "/favicon.ico":
                return self.send(status=204)
            if path.startswith(ROUTE) and (handler := routes.get(("GET" if method == "HEAD" else method, path.removeprefix(ROUTE)))):
                async def receive():
                    return {"type": "http.request", "body": raw}

                request = Request({"type": "http", "method": method, "path": path,
                                   "query_string": url.query.encode(), "headers": [
                                       (k.lower().encode(), v.encode()) for k, v in self.headers.items()]}, receive)
                response = asyncio.run(handler(request))
                if method == "POST" and path == ROUTE + "upload":
                    slide_upload_receipts.append((response.status_code, response.body))
                return self.send(b"" if method == "HEAD" else response.body, response.status_code, response.headers)
            return self.send({"error": f"unmatched fixture request: {method} {path}"}, status=404)

        do_GET = do_POST = do_HEAD = dispatch

    def tool(name, **args):
        return json.loads(tools[f"slides_{name}"](**args))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", tool
        finally:
            server.shutdown()
            thread.join()
            for callback in on_unload:
                callback()
    assert not faults, faults


def slide_text(value, *, mixed=False):
    runs = [{"text": value}]
    if mixed:
        runs.append({"text": "lights", "bold": True, "color": "#254F9C"})
    return {"type": "text", "x": 140, "y": 140, "w": 980, "h": 190,
            "style": {"size": 66}, "runs": runs}


def assert_canvas_fits(frame, *, width):
    from playwright.sync_api import TimeoutError

    # WebKit can report the resized iframe before the widget's ResizeObserver
    # has applied the new scale. Wait for usable geometry, not a frame count.
    measure = """() => {
        const node = document.querySelector('[data-surface="stage"] .sl-plane');
        const b = node.getBoundingClientRect();
        return { width: innerWidth, height: innerHeight, scroll: document.documentElement.scrollWidth,
                 slide: b.width, left: b.left, right: b.right, top: b.top, bottom: b.bottom,
                 centerHit: node.contains(document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2)) };
    }"""
    try:
        frame.wait_for_function("""(width) => {
            const g = (""" + measure + """)();
            return g.width === width && g.scroll <= width + 1 && g.slide >= 200 &&
                g.left >= -1 && g.right <= width + 1 && g.top >= 0 && g.bottom <= g.height && g.centerHit;
        }""", arg=width, timeout=5000)
    except TimeoutError:
        pytest.fail(f"Slide canvas does not fit at {width}px: {frame.evaluate(measure)}")


def assert_slide_actions_fit(frame, *, minimum=24):
    boxes = frame.locator(".sl-slide-actions button").evaluate_all("buttons => buttons.map(button => button.getBoundingClientRect().toJSON())")
    assert len(boxes) == 4
    for i, a in enumerate(boxes):
        assert min(a["width"], a["height"]) >= minimum - 0.01, boxes
        for b in boxes[i + 1:]:
            assert min(a["right"], b["right"]) - max(a["left"], b["left"]) <= 0.01 or (
                min(a["bottom"], b["bottom"]) - max(a["top"], b["top"]) <= 0.01), boxes


def assert_inspector_fits(frame):
    geometry = frame.locator(".sl-dock").evaluate("""dock => {
        const box = dock.getBoundingClientRect();
        const left = box.left + dock.clientLeft, right = left + dock.clientWidth;
        const escaped = [...dock.querySelectorAll('button, input, select, textarea, summary, .sl-note')]
            .filter(el => el.getClientRects().length && (el.getBoundingClientRect().left < left - 1 ||
                el.getBoundingClientRect().right > right + 1))
            .map(el => el.getAttribute('aria-label') || el.dataset.field || el.textContent);
        return { viewport: [innerWidth, innerHeight], pageWidth: document.documentElement.scrollWidth,
            width: box.width, height: box.height, clientWidth: dock.clientWidth, scrollWidth: dock.scrollWidth,
            clientHeight: dock.clientHeight, scrollHeight: dock.scrollHeight, scrollLeft: dock.scrollLeft, escaped };
    }""")
    assert geometry["pageWidth"] <= geometry["viewport"][0] + 1, geometry
    assert geometry["scrollWidth"] <= geometry["clientWidth"] + 1, geometry
    assert geometry["scrollLeft"] == 0 and not geometry["escaped"], geometry
    return geometry


def assert_inspector_hit(control):
    # Vertical scrolling within the card is expected on narrow/short frames.
    # Test the right edge as well as the center: a clipped field can still focus.
    control.scroll_into_view_if_needed()
    points = control.evaluate("""el => {
        const b = el.getBoundingClientRect(), y = (b.top + b.bottom) / 2;
        return [(b.left + b.right) / 2, b.right - 4].map(x => el.contains(document.elementFromPoint(x, y)));
    }""")
    assert all(points), (control, points)


def update(slide, obj, **values):
    return {"op": "update_element", "slide_id": slide, "element_id": obj, "set": values}


def drag(page, locator, dx, dy):
    locator.scroll_into_view_if_needed()
    box = locator.bounding_box()
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx, y + dy, steps=6)
    page.mouse.up()


def launch_editor_browser(pw, engine, tmp_path):
    # A fresh Playwright profile, with writable browser homes and downloads in scratch.
    browser_home = tmp_path / "home"
    browser_home.mkdir()
    browser_env = {"PATH": os.defpath, "HOME": str(browser_home), "TMPDIR": str(tmp_path),
                   "CFFIXED_USER_HOME": str(browser_home), "XDG_CACHE_HOME": str(browser_home / "cache")}
    return getattr(pw, engine).launch(headless=True, env=browser_env, downloads_path=str(tmp_path))


def editor_page(browser, url, **options):
    # The fixture page forbids workers; Playwright's block option itself
    # accesses navigator.serviceWorker inside the opaque frame and throws.
    context = browser.new_context(**({"viewport": {"width": 1280, "height": 850}} | options))
    context.route("**/*", lambda route: route.continue_()
                  if route.request.url.startswith((url + "/", "blob:")) else route.abort())
    page = context.new_page()
    page.set_default_timeout(12_000)
    return page


def observe_browser_faults(page):
    page_errors, console_errors = [], []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    def log(message):
        if message.type == "error" or "blocked autofocusing" in message.text.lower():
            console_errors.append((message.text, message.location.get("url")))

    page.on("console", log)
    return page_errors, console_errors


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_present_stays_inside_the_widget(slides_host, tmp_path, engine):
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    deck = tool("create", title="Harbor survey", slides=[
        {"elements": [slide_text("Morning at the harbor")]},
        {"elements": [slide_text("Tide log")]},
    ])
    assert deck["ok"], deck

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            for placement, height in [("message", 595), ("board", 720)]:
                page = editor_page(browser, url)
                page_errors, console_errors = observe_browser_faults(page)
                page.set_viewport_size({"width": 722, "height": 850})
                page.goto(f"{url}/?placement={placement}")
                mounted = page.locator("#mount iframe")
                expect(mounted).to_have_attribute("sandbox", "allow-scripts allow-pointer-lock allow-downloads")
                expect(mounted).to_have_css("height", f"{height}px")
                frame = page.frame_locator("#mount iframe")
                present = frame.get_by_role("button", name="Present", exact=True)
                next_slide = frame.get_by_role("button", name="Next slide")
                previous = frame.get_by_role("button", name="Previous slide")
                exit_show = frame.get_by_role("button", name="Exit presentation")
                canvas = frame.locator('[data-surface="present"] .sl-plane')
                index = frame.locator(".sl-present-nav [role=status]")

                present.click()
                expect(frame.locator(".sl-editor")).to_be_hidden()
                expect(canvas).to_be_in_viewport(ratio=.99)
                expect(canvas).to_have_text("Morning at the harbor")
                expect(index).to_have_text("1 / 2")
                expect(previous).to_be_disabled()
                expect(exit_show).to_be_focused()
                expect(frame.get_by_role("button", name="Fullscreen", exact=True)).to_have_count(0)

                next_slide.click()
                expect(canvas).to_have_text("Tide log")
                expect(index).to_have_text("2 / 2")
                expect(next_slide).to_be_disabled()
                expect(exit_show).to_be_in_viewport(ratio=1)
                page.screenshot(path=str(tmp_path / f"slides-present-{placement}.png"))
                exit_show.click()
                expect(canvas).to_be_hidden()
                expect(present).to_be_focused()
                expect(frame.locator('[data-surface="stage"] .sl-text-runs')).to_have_text("Tide log")
                page.evaluate("window.disposeSlides()")
                expect(mounted).to_have_count(0)
                assert not page_errors and not console_errors, (placement, page_errors, console_errors)
                page.context.close()
        finally:
            browser.close()


def stage_text_layout(box):
    # Read the painted stage independently of the inspector's hidden probe.
    return box.evaluate("""box => {
        const art = box.querySelector('.sl-art'), runs = art.firstElementChild;
        const outer = art.getBoundingClientRect(), block = runs.getBoundingClientRect();
        const scale = outer.height / art.clientHeight;
        return {boxHeight: art.clientHeight, boxWidth: art.clientWidth,
                textHeight: runs.offsetHeight, textWidth: runs.scrollWidth,
                lineHeight: parseFloat(getComputedStyle(runs).lineHeight),
                font: getComputedStyle(runs).fontFamily, size: getComputedStyle(runs).fontSize,
                top: (block.top - outer.top) / scale, bottom: (block.bottom - outer.bottom) / scale,
                valign: getComputedStyle(art).justifyContent};
    }""")


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_selected_text_fit_is_advisory(slides_host, tmp_path, engine):
    from xml.etree import ElementTree as ET

    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    headline = {"type": "text", "x": 120, "y": 214, "w": 820, "h": 132,
                "style": {"font": "Georgia, serif", "size": 96, "color": "#F0EBE1"},
                "runs": [{"text": "Восход Земли"}]}
    caption = {**slide_text("Аполлон-8 · декабрь 1968"), "x": 120, "y": 400, "w": 1500,
               "style": {"size": 48, "color": "#F0EBE1"}}
    deck = tool("create", title="Земля над Луной · Аполлон-8",
                slides=[{"background": "#101216", "elements": [headline, caption]}])
    assert deck["ok"], deck
    object_id, other_id = deck["created"][0]["element_ids"]
    deck_id = deck["document_id"]
    full_text = "Восход Земли · 1968"

    def saved_headline():
        result = tool("read", document_id=deck_id)
        assert result["ok"], result
        return result["slides"][0]["elements"][0]

    def canvas_layout(box, phase, *, width=820, height=132, size=96, lines, fits):
        layout = stage_text_layout(box)
        (tmp_path / f"{engine}-text-fit-{phase}.json").write_text(json.dumps(layout), encoding="utf-8")
        assert (layout["boxWidth"], layout["boxHeight"], layout["size"]) == (width, height, f"{size}px"), layout
        assert layout["valign"] == "flex-start" and layout["top"] == pytest.approx(0, abs=1), layout
        assert layout["textHeight"] == pytest.approx(lines * layout["lineHeight"], abs=1), layout
        assert layout["textWidth"] <= layout["boxWidth"], layout
        assert (layout["bottom"] <= -12 if fits else layout["bottom"] >= 12), layout
        return layout

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url, viewport={"width": 722, "height": 850})
            faults = observe_browser_faults(page)
            page.goto(f"{url}/?placement=message")
            frame = page.frame_locator("#mount iframe")
            canvas = frame.locator('[data-surface="stage"]')
            box = canvas.locator(f'[data-element-id="{object_id}"]')
            if engine == "chromium":
                page.wait_for_function("typeof window.disposeSlides === 'function'")
                page.evaluate("ouroTheme.set('dark')")
                expect(frame.locator("html")).to_have_attribute("data-theme", "dark")
            box.dblclick()
            field = frame.get_by_label("Slide text", exact=True)
            saved = frame.locator(".sl-save-state")
            warning = frame.get_by_text("Text does not fit this box.", exact=False)
            expect(field).to_be_focused()
            expect(field).to_have_value(headline["runs"][0]["text"])
            layout = canvas_layout(box, "initial", lines=1, fits=True)
            assert "Georgia" in layout["font"], layout
            page.screenshot(path=str(tmp_path / f"{engine}-text-fit-initial.png"))
            expect(warning, f"Fitting title on stage: {layout}").to_be_hidden()
            original = saved_headline()
            assert original["style"]["valign"] == "top" and original["style"]["font"] == "Georgia, serif"
            field.press("End")
            page.keyboard.insert_text(" · 1968")
            expect(field).to_have_value(full_text)
            expect(box).to_have_text(full_text)
            expect(saved).to_have_text("Saved")
            layout = canvas_layout(box, "edited", lines=2, fits=False)
            edited = {**original, "runs": [{"text": full_text}], "guard": ["runs"]}
            assert saved_headline() == edited
            page.screenshot(path=str(tmp_path / f"{engine}-text-fit-edited.png"))
            expect(warning, f"Clipped title on stage: {layout}").to_be_visible(timeout=2500)
            expect(warning).to_be_in_viewport(ratio=1)
            expect(warning).to_have_attribute("role", "status")
            expect(field).to_have_accessible_description("Text does not fit this box. Resize it in Placement or shorten the text.")

            frame.get_by_role("tab", name="Notes", exact=True).click()
            expect(warning).to_be_hidden()
            frame.get_by_role("tab", name="Edit", exact=True).click()
            expect(warning).to_be_visible()
            picker = frame.get_by_label("Select an object or slide")
            picker.select_option(other_id)
            caption_box = canvas.locator(f'[data-element-id="{other_id}"]')
            layout = canvas_layout(caption_box, "top-aligned-caption", width=1500, height=190, size=48, lines=1, fits=True)
            expect(warning, f"Fitting top-aligned caption: {layout}").to_be_hidden()
            picker.select_option(object_id)
            expect(warning).to_be_visible()
            assert_inspector_fits(frame)

            frame.get_by_text("File", exact=True).click()
            with page.expect_download() as received:
                frame.get_by_role("button", name="Download PowerPoint", exact=True).click()
            with ZipFile(received.value.path()) as exported:
                xml = exported.read("ppt/slides/slide1.xml")
            (tmp_path / f"{engine}-slide1.xml").write_bytes(xml)
            ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main",
                  "p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
            shape = ET.fromstring(xml).find(".//p:sp", ns)
            assert shape.findtext(".//a:t", namespaces=ns) == full_text
            transform = shape.find("p:spPr/a:xfrm", ns)
            assert transform.find("a:off", ns).attrib == {"x": str(120 * 6350), "y": str(214 * 6350)}
            assert transform.find("a:ext", ns).attrib == {"cx": str(820 * 6350), "cy": str(132 * 6350)}

            # Keep the same text but make room. Undo must bring back both the
            # original box and its hint; then verify a font-only fix as well.
            frame.get_by_text("Placement", exact=True).click()
            height = frame.get_by_label("Height", exact=True)
            height.fill("270")
            height.press("Tab")
            expect(saved).to_have_text("Saved")
            layout = canvas_layout(box, "resized", height=270, lines=2, fits=True)
            expect(warning, f"Fitting title after resize: {layout}").to_be_hidden()
            expect(height).to_have_value("270")
            assert saved_headline() == {**edited, "h": 270, "guard": ["h", "runs"]}
            frame.get_by_role("button", name="Undo", exact=True).click()
            expect(saved).to_have_text("Saved")
            layout = canvas_layout(box, "undone", lines=2, fits=False)
            expect(warning, f"Clipped title after undo: {layout}").to_be_visible()
            expect(height).to_have_value("132")
            assert saved_headline() == edited
            frame.get_by_text("Font & alignment", exact=True).click()
            size = frame.get_by_label("Size", exact=True)
            size.fill("48")
            field.focus()
            expect(saved).to_have_text("Saved")
            layout = canvas_layout(box, "smaller-font", size=48, lines=1, fits=True)
            expect(warning, f"Fitting title after font change: {layout}").to_be_hidden()
            expect(size).to_have_value("48")
            assert saved_headline() == {**edited, "style": {**edited["style"], "size": 48}, "guard": ["runs", "style"]}
            expect(field).to_have_value(full_text)
            frame.get_by_text("Font & alignment", exact=True).click()
            frame.get_by_text("Placement", exact=True).click()
            field.scroll_into_view_if_needed()
            page.screenshot(path=str(tmp_path / f"{engine}-text-fit-repaired.png"))
            assert not any(faults), faults
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_selected_text_fit_checks_clipped_fragments(slides_host, tmp_path, engine):
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    # An oversized block of blank lines is not the same as cropped lettering.
    # Use an independently known one-letter overflow for the width control.
    mixed = [{"text": "Small "}, {"text": "BIG", "size": 96}]
    cases = [
        ("font metrics", [{"text": "Восход Земли"}], 820, 132, 96, "top", (False, False, False), False),
        # pre-wrap may hang the trailing spaces beyond the edge, so their
        # reported scroll width isn't an oracle for horizontal text clipping.
        ("trailing blanks", [{"text": "  X                    \n\n "}], 240, 52, 36, "top", (False, True, None), False),
        ("leading blanks", [{"text": " \n\nX"}], 240, 52, 36, "bottom", (True, False, False), False),
        ("wide glyph", [{"text": "W"}], 24, 180, 96, "top", (False, False, True), True),
        ("mixed top", mixed, 820, 66, 36, "top", (False, True, False), True),
        ("mixed middle", mixed, 820, 66, 36, "middle", (True, True, False), True),
        ("mixed bottom", mixed, 820, 66, 36, "bottom", (True, False, False), True),
    ]
    deck = tool("create", title="Text box clipping controls", slides=[{"elements": [{
        "type": "text", "x": 120, "y": 214, "w": width, "h": height,
        "style": {"font": "monospace", "size": size, "valign": valign}, "runs": runs,
    }]} for _, runs, width, height, size, valign, _, _ in cases])
    assert deck["ok"], deck

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url, viewport={"width": 722, "height": 850})
            faults = observe_browser_faults(page)
            page.goto(f"{url}/?placement=message")
            frame = page.frame_locator("#mount iframe")
            rail = frame.locator(".sl-rail")
            picker = frame.get_by_label("Select an object or slide")
            warning = frame.locator("#slides-text-fit")
            for created, case in zip(deck["created"], cases, strict=True):
                name, runs, width, height, size, _, clipped_sides, warns = case
                slide_id, (object_id,) = created["slide_id"], created["element_ids"]
                rail.locator(f'[data-slide-id="{slide_id}"]').click()
                picker.select_option(object_id)
                text = "".join(run["text"] for run in runs)
                expect(frame.get_by_label("Slide text", exact=True)).to_have_value(text)
                box = frame.locator(f'[data-surface="stage"] [data-element-id="{object_id}"]')
                layout = stage_text_layout(box)
                assert (layout["boxWidth"], layout["boxHeight"], layout["size"]) == (width, height, f"{size}px"), (name, layout)
                above, below, wide = clipped_sides
                # A comfortably crossing block is independent of Range font metrics.
                for delta, crosses in [(-layout["top"], above), (layout["bottom"], below),
                                       (layout["textWidth"] - width, wide)]:
                    if crosses is not None:
                        assert (delta >= 10 if crosses else delta <= 1), (name, layout)
                if name == "font metrics":
                    assert layout["textHeight"] == pytest.approx(layout["lineHeight"], abs=1), layout
                if warns:
                    expect(warning, f"{name}: {layout}").to_contain_text("Text does not fit this box.")
                else:
                    expect(warning, f"{name}: {layout}").to_have_text("")
            assert not any(faults), faults
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_owner_edits_and_agent_share_the_mounted_deck(slides_host, tmp_path, engine):
    from PIL import Image, ImageDraw
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    shape = {"type": "shape", "shape": "rect", "x": 1360, "y": 520, "w": 280, "h": 240, "fill": "#247D6D"}
    caption = {**slide_text("Notes made at the harbor on the morning survey"), "y": 450}
    deck = tool("create", title="Harbor field notes", slides=[
        {"elements": [slide_text("Harbor ", mixed=True), shape, caption]},
        {"elements": [slide_text("Tide log")]},
    ])
    assert deck["ok"], deck
    deck_id = deck["document_id"]
    first, second = (row["slide_id"] for row in deck["created"])
    text_id, shape_id, caption_id = deck["created"][0]["element_ids"]
    image = Image.new("RGB", (160, 96), "#27445D")
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((116, 11, 134, 29), fill="#F4D995")
    drawing.polygon([(0, 65), (55, 40), (116, 62), (159, 52), (159, 95), (0, 95)], fill="#79ADC3")
    image.save(tmp_path / "harbor.png")
    placed = tool("image", ctx=SimpleNamespace(workspace_root=tmp_path, is_workspace_mode=lambda: True), path="harbor.png",
                  document_id=deck_id, expected_revision=1, slide_id=first, request_id="image", x=1340, y=160, w=440, h=264)
    assert placed["ok"], placed
    image_id = placed["element_id"]

    def read():
        result = tool("read", document_id=deck_id)
        assert result["ok"] and result["complete"], result
        return result["document"]["revision"], result["slides"]

    def patch(revision, request_id, *ops):
        return tool("patch", document_id=deck_id, expected_revision=revision, request_id=request_id, ops=list(ops))

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url)
            errors, console_errors = observe_browser_faults(page)
            page.goto(url)
            page.wait_for_function("typeof window.disposeSlides === 'function'")
            mounted = page.locator("#mount iframe")
            expect(mounted).to_have_attribute("sandbox", "allow-scripts allow-pointer-lock allow-downloads")
            assert mounted.evaluate("frame => frame.clientHeight + 'px' === frame.style.getPropertyValue('--widget-frame-height')")
            frame = page.frame_locator("#mount iframe")
            try:
                expect(frame.get_by_role("heading", name="Harbor field notes")).to_be_visible()
            except AssertionError as exc:
                pytest.fail(f"{exc}\nBrowser errors: {errors}\nWidget body: {frame.locator('body').text_content()}\n"
                            f"Host status: {page.locator('.widgets-card-status').text_content()}")
            saved = frame.locator(".sl-save-state")
            plane = frame.locator('[data-surface="stage"] .sl-plane')
            text = plane.locator(f'[data-element-id="{text_id}"]')
            rect = plane.locator(f'[data-element-id="{shape_id}"] rect')
            photo = plane.locator(f'[data-element-id="{image_id}"]')
            patch_url = f"{url}{ROUTE}patch"
            expect(text).to_be_visible()
            expect(rect).to_have_attribute("fill", "#247D6D")
            expect(photo.locator("img")).to_have_js_property("naturalWidth", 160)
            with page.expect_response(patch_url) as photo_move:
                drag(page, photo, 22, 16)
            assert photo_move.value.json()["revision"] == placed["revision"] + 1
            expect(saved).to_have_text("Saved")
            expect(photo).to_have_css("outline-style", "none")
            with page.expect_response(patch_url) as photo_resize:
                drag(page, plane.locator('[data-resize="se"]'), 20, 15)
            assert photo_resize.value.json()["revision"] == placed["revision"] + 2
            expect(saved).to_have_text("Saved")
            edited_photo = read()[1][0]["elements"][-1]
            assert edited_photo["id"] == image_id and {"x", "y", "w", "h"} <= set(edited_photo["guard"])
            assert edited_photo["x"] > 1340 and edited_photo["y"] > 160 and edited_photo["w"] > 440 and edited_photo["h"] > 264
            frame.get_by_label("Canvas zoom").focus()
            page.keyboard.press("Tab")
            expect(text).to_be_focused()
            expect(text).to_have_css("outline-style", "solid")
            expected_revision, _ = read()
            text.click()
            expect(text).to_have_attribute("aria-pressed", "true")
            # Selecting can change the dock width. Measure displacement in slide units.
            # A real pointer drag must change persisted geometry, not just the on-screen preview.
            with page.expect_response(f"{url}{ROUTE}patch") as moved:
                drag(page, text, 42, 24)
            assert moved.value.json()["revision"] == expected_revision + 1
            expect(saved).to_have_text("Saved")
            revision, slides = read()
            position = {key: slides[0]["elements"][0][key] for key in ("x", "y", "w", "h")}
            assert position["x"] > 140 and position["y"] > 140
            assert (position["w"], position["h"]) == (980, 190)
            painted_left = text.evaluate("box => parseFloat(box.style.left)")
            assert painted_left == pytest.approx(position["x"], abs=0.01)

            # Invoke the registered agent tool between UI edits. The second edit must use this revision.
            painted = patch(revision, "agent-fill", update(first, shape_id, fill="#BD583C"),
                            update(first, caption_id, runs=[{"text": "Morning survey"}]))
            assert painted["ok"] and painted["revision"] == revision + 1, painted
            expect(rect).to_have_attribute("fill", "#BD583C", timeout=15_000)
            expect(plane.locator(f'[data-element-id="{caption_id}"]')).to_have_text("Morning survey")
            text.dblclick()
            editor = frame.get_by_label("Slide text", exact=True)
            expect(editor).to_be_focused()
            expect(editor).to_have_value("Harbor lights")

            def concurrent_patch(route):
                # Put a real model change between preparation of the UI write and its
                # delivery. This makes the CAS race deterministic without a fake refusal.
                try:
                    result = patch(painted["revision"], "agent-stroke",
                                   update(first, shape_id, stroke="#663621", stroke_width=9))
                    assert result["ok"], result
                finally:
                    route.continue_()

            page.route(patch_url, concurrent_patch, times=1)
            # Move only the caret; the native browser input path must preserve the original runs.
            editor.evaluate("box => box.setSelectionRange(box.value.length, box.value.length)")
            with page.expect_response(patch_url) as stale:
                page.keyboard.insert_text(" at dawn")
            assert stale.value.status == 400
            refusal = stale.value.json()
            assert refusal["code"] == "stale_revision" and refusal["current_revision"] == painted["revision"] + 1, refusal
            expect(saved).to_have_text("Unsaved")
            assert read()[1][0]["elements"][0]["runs"][1]["text"] == "lights"
            frame.get_by_role("button", name="Review changes", exact=True).click()
            review = frame.get_by_role("dialog", name="Review changes", exact=True)
            expect(review.get_by_label("Your unsaved changes")).to_have_value("Edit text\nText: Harbor lights at dawn")
            with page.expect_response(patch_url) as typed:
                review.get_by_role("button", name="Apply my edits", exact=True).click()
            assert typed.value.json()["revision"] == refusal["current_revision"] + 1
            expect(saved).to_have_text("Saved")
            expect(text.locator(".sl-text-runs span").nth(1)).to_have_css("font-weight", "700")
            expect(text.locator(".sl-text-runs span").nth(1)).to_have_css("color", "rgb(37, 79, 156)")
            revision, slides = read()
            written, recolored = slides[0]["elements"][:2]
            assert {key: written[key] for key in position} == position
            assert written["runs"] == [{"text": "Harbor "}, {"text": "lights at dawn", "bold": True, "color": "#254F9C"}]
            assert set(written["guard"]) >= {"x", "y", "runs"}
            assert (recolored["fill"], recolored["stroke"], recolored["stroke_width"]) == ("#BD583C", "#663621", 9)
            unlock = frame.get_by_role("button", name="Unlock for agent")
            expect(unlock).to_have_accessible_description("Protected from the agent: text, X position, Y position.")
            expect(plane.locator("[data-mark]")).to_have_count(0)

            guarded = patch(revision, "agent-guard", update(first, shape_id, fill="#111111"),
                            update(first, text_id, x=1, runs=[{"text": "Overwritten"}]))
            assert guarded["error"]["code"] == "guarded_fields", guarded
            assert read() == (revision, slides), "a refused batch must not even apply its unguarded first operation"
            expect(text).to_contain_text("Harbor lights at dawn")

            thumbs = frame.locator("button[data-slide-id]")
            with page.expect_response(f"{url}{ROUTE}patch") as reordered:
                frame.get_by_role("button", name="Move slide later", exact=True).click()
            assert reordered.value.json()["revision"] == revision + 1
            expect(thumbs.first).to_have_attribute("data-slide-id", second)
            expect(thumbs.nth(1)).to_have_attribute("data-slide-id", first)
            expect(saved).to_have_text("Saved")
            with page.expect_response(f"{url}{ROUTE}history") as undone:
                frame.get_by_role("button", name="Undo", exact=True).click()
            assert undone.value.json()["revision"] == revision + 2
            expect(thumbs.first).to_have_attribute("data-slide-id", first)
            expect(saved).to_have_text("Saved")
            assert read() == (revision + 2, slides)
            canvas_frame = mounted.element_handle().content_frame()
            assert_canvas_fits(canvas_frame, width=1280)
            assert_slide_actions_fit(frame)
            page.screenshot(path=str(tmp_path / "slides-wide.png"))

            page.set_viewport_size({"width": 722, "height": 850})
            page.evaluate("ouroTheme.set('dark')")
            canvas_frame.wait_for_function("document.documentElement.dataset.theme === 'dark'")
            assert_canvas_fits(canvas_frame, width=722)
            assert_slide_actions_fit(frame)
            expect(editor).to_be_in_viewport(ratio=1)
            expect(frame.get_by_text("Placement", exact=True)).to_be_in_viewport(ratio=1)
            page.screenshot(path=str(tmp_path / "slides-card.png"))

            page.set_viewport_size({"width": 430, "height": 850})
            assert_canvas_fits(canvas_frame, width=430)
            assert_slide_actions_fit(frame)
            page.screenshot(path=str(tmp_path / "slides-narrow.png"))

            with page.expect_response(patch_url) as released:
                unlock.click()
            assert released.value.json()["revision"] == revision + 3
            expect(unlock).to_be_hidden()
            assert not read()[1][0]["elements"][0]["guard"]
            page.evaluate("window.disposeSlides()")
            expect(page.locator("iframe")).to_have_count(0)
            assert not errors, errors
            # The test above deliberately provokes one stale-revision HTTP 400.
            assert all(source == patch_url and "400" in text for text, source in console_errors), console_errors
            assert len(console_errors) <= 1, console_errors
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_long_object_choices_keep_selection_controls_in_the_frame(slides_host, tmp_path, engine):
    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    caption = "Wide mountain windows welcome warm morning light, while the last shadows still cover the eastern ridge."
    note = "Compare the brighter edge against " + "RIDGELINE" * 8 + " before moving the crop."
    deck = tool("create", title="Morning on the ridge", slides=[{"elements": [
        slide_text("Windows at dawn"),
        {**slide_text(caption), "y": 420, "h": 360, "style": {"size": 50}},
    ]}])
    assert deck["ok"], deck
    deck_id, slide_id = deck["document_id"], deck["created"][0]["slide_id"]
    heading_id, caption_id = deck["created"][0]["element_ids"]
    Image.new("RGB", (48, 36), "#DFC288").save(tmp_path / "ridge.png")
    image = tool("image", ctx=SimpleNamespace(workspace_root=tmp_path, is_workspace_mode=lambda: True), path="ridge.png",
                 document_id=deck_id, expected_revision=1, slide_id=slide_id, request_id="image", x=1240, y=180, w=500, h=560)
    assert image["ok"], image

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url)
            page_errors, console_errors = observe_browser_faults(page)
            ready = page.request.post(f"{url}{ROUTE}patch", data={"document_id": deck_id,
                "expected_revision": image["revision"], "request_id": "prepare-inspector", "ops": [
                    {"op": "set_guard", "slide_id": slide_id, "element_id": heading_id, "add": ["runs", "x", "y"]},
                    {"op": "add_comment", "slide_id": slide_id, "element_id": caption_id, "text": note},
                ]})
            assert ready.ok and ready.json()["ok"], ready.text()
            page.goto(url)
            mounted = page.locator("#mount iframe")
            frame = page.frame_locator("#mount iframe")
            objects = frame.get_by_label("Select an object or slide")
            heading = frame.locator(f'[data-surface="stage"] [data-element-id="{heading_id}"]')
            unlock = frame.get_by_role("button", name="Unlock for agent")
            edit, notes = frame.get_by_role("tab", name="Edit"), frame.get_by_role("tab", name="Notes (1)")
            font = frame.get_by_text("Font & alignment", exact=True)
            placement = frame.get_by_text("Placement", exact=True)

            for width, theme in [(1204, "light"), (722, "dark"), (375, "light")]:
                page.set_viewport_size({"width": width, "height": 850})
                page.evaluate("theme => ouroTheme.set(theme)", theme)
                expect(frame.locator("html")).to_have_attribute("data-theme", theme)
                mounted.element_handle().content_frame().wait_for_function("width => innerWidth === width", arg=width)
                heading.click()
                expect(objects).to_have_value(heading_id)
                # The long choice is present but not selected. It must not width-size the Edit panel.
                expect(objects.locator(f'option[value="{caption_id}"]')).to_have_text(f"Text: {caption[:55]}")
                assert_inspector_fits(frame)
                for control in (objects, edit, notes, unlock, frame.get_by_label("Slide text", exact=True)):
                    assert_inspector_hit(control)

                font.click()
                placement.click()
                assert_inspector_fits(frame)
                for field in ("font", "valign", "rotation"):
                    assert_inspector_hit(frame.locator(f'[data-field="{field}"]'))

                notes.click()
                note_target = frame.get_by_role("article").get_by_role("button", name=f"Text: {caption[:55]}")
                note_target.click()
                expect(objects).to_have_value(caption_id)
                draft = frame.get_by_label("Note", exact=True)
                expect(draft).to_have_accessible_description(f"for Text: {caption[:55]}")
                expect(frame.get_by_role("article").locator("p")).to_have_text(note)
                assert_inspector_fits(frame)
                for control in (draft, note_target, frame.get_by_role("button", name="Resolve")):
                    assert_inspector_hit(control)

                edit.click()
                objects.select_option(image["element_id"])
                fit = frame.locator('select[data-field="fit"]')
                expect(fit.locator('option[value="contain"]')).to_have_text("Show whole image")
                assert_inspector_fits(frame)
                assert_inspector_hit(fit)
                objects.select_option("")
                assert_inspector_fits(frame)
                assert_inspector_hit(frame.get_by_label("Slide background", exact=True))

            objects.select_option(heading_id)
            with page.expect_response(f"{url}{ROUTE}patch") as released:
                unlock.click()
            assert released.value.json()["revision"] == ready.json()["revision"] + 1
            expect(unlock).to_be_hidden()
            page.evaluate("window.disposeSlides()")
            expect(mounted).to_have_count(0)
            assert not page_errors and not console_errors, (page_errors, console_errors)
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_note_blur_keeps_draft_and_post_adds_one_owner_comment(slides_host, tmp_path, engine):
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    deck = tool("create", title="Harbor notes", slides=[{"elements": [slide_text("Harbor")]}])
    assert deck["ok"], deck
    deck_id = deck["document_id"]
    slide_id = deck["created"][0]["slide_id"]
    element_id = deck["created"][0]["element_ids"][0]
    before = tool("read", document_id=deck_id)
    assert before["ok"] and before["complete"], before
    revision = before["document"]["revision"]
    patch_url = f"{url}{ROUTE}patch"
    text = "Keep the harbor lights bright."

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url)
            page_errors, console_errors = observe_browser_faults(page)
            writes = []
            page.on("request", lambda request: writes.append(request.post_data_json)
                    if request.url == patch_url and request.method == "POST" else None)
            page.goto(url)
            frame = page.frame_locator("#mount iframe")
            frame.locator(f'[data-surface="stage"] [data-element-id="{element_id}"]').click()
            notes = frame.get_by_role("tab", name="Notes", exact=True)
            notes.click()
            draft = frame.get_by_label("Note", exact=True)
            draft.fill("Unsent draft")
            draft.press("Tab")  # A native blur/change even in engines that do not focus buttons on click.
            expect(draft).not_to_be_focused()
            assert frame.locator(".sl-save-state").text_content() == "Saved"
            edit = frame.get_by_role("tab", name="Edit", exact=True)
            edit.click()
            expect(draft).to_be_hidden()
            assert not writes and tool("read", document_id=deck_id) == before

            notes.click()
            expect(draft).to_have_value("Unsent draft")
            draft.fill(f"  {text}  ")
            with page.expect_response(patch_url) as posted:
                frame.get_by_role("button", name="Post note", exact=True).click()
            reply = posted.value.json()
            assert posted.value.ok and reply["revision"] == revision + 1, reply
            [comment_id] = reply["comment_ids"]
            expect(frame.get_by_role("article").get_by_text(text, exact=True)).to_be_visible()
            expect(draft).to_have_value("")
            [write] = writes
            assert write["document_id"] == deck_id and write["expected_revision"] == revision
            assert write["ops"] == [{"op": "add_comment", "manual": True, "slide_id": slide_id,
                                     "element_id": element_id, "text": text}]

            first_page = tool("read", document_id=deck_id)
            assert first_page["ok"] and first_page["document"]["revision"] == revision + 1, first_page
            assert first_page["slides"] == before["slides"]
            result = tool("read", document_id=deck_id, cursor=first_page["next_cursor"])
            assert result["ok"] and result["complete"], result
            [comment] = result["comments"]
            assert (comment["id"], comment["slide_id"], comment["element_id"], comment["author"], comment["text"]) == (
                comment_id, slide_id, element_id, "owner", text)
            edit.click()
            frame.get_by_label("Select an object or slide").select_option("")
            expect(frame.get_by_role("button", name="Slide 1, Text: Harbor, 1 open note")).to_be_visible()
            frame.get_by_role("tab", name="Notes (1)", exact=True).click()
            expect(draft).to_have_accessible_description("for this slide")
            frame.get_by_role("article").get_by_role("button", name="Text: Harbor").click()
            expect(draft).to_have_accessible_description("for Text: Harbor")
            expect(frame.locator(f'[data-surface="stage"] [data-element-id="{element_id}"]')).to_have_attribute("aria-pressed", "true")
            assert len(writes) == 1
            assert not page_errors and not console_errors, (page_errors, console_errors)
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_file_actions_keep_duplicate_decks_and_long_import_readable(slides_host, tmp_path, engine):
    from playwright.sync_api import expect, sync_playwright

    url, tool = slides_host
    count = 34
    title = "Harbor survey"
    older = tool("create", title=title, slides=[{"elements": [slide_text(f"Survey {i}")]} for i in range(1, count + 1)])
    # Same visible title, slide count and minute. The user can still identify the intended copy.
    other = tool("create", title=title, slides=[{}] * count)
    path = tmp_path / "Harbor survey with margins.pptx"

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, engine, tmp_path)
        try:
            page = editor_page(browser, url)
            page_errors, console_errors = observe_browser_faults(page)
            page.goto(url)
            frame = page.frame_locator("#mount iframe")
            rows = frame.get_by_role("button", name=f"Open {title}")
            expect(rows).to_have_count(2)
            for deck in (older, other):
                expect(rows.filter(has_text=deck["document_id"])).to_have_count(1)
            rows.filter(has_text=older["document_id"]).click()
            expect(frame.locator('[data-surface="stage"] .sl-text-runs')).to_have_text("Survey 1")

            def download(label):
                frame.get_by_text("File", exact=True).click()
                action = frame.get_by_role("button", name=label, exact=True)
                if label == "Download Slides file…":
                    action.click()
                    dialog = frame.get_by_role("dialog")
                    expect(dialog.get_by_role("heading")).to_be_focused()
                    action = dialog.get_by_role("button", name="Download Slides file", exact=True)
                with page.expect_download() as received:
                    action.click()
                return received.value

            downloaded = download("Download PowerPoint")
            assert downloaded.suggested_filename.endswith(".pptx")
            portable = download("Download Slides file…")
            assert portable.suggested_filename.endswith(".slides.json")
            assert json.loads(portable.path().read_bytes())["document"]["id"] == older["document_id"]
            # Real PPTX ZIP and converter. Each slide adds one actual warning rather
            # than stubbing a long reply from the bridge.
            with ZipFile(downloaded.path()) as source, ZipFile(path, "w") as imported:
                for name in source.namelist():
                    data = source.read(name)
                    if name.startswith("ppt/slides/slide") and name.endswith(".xml"):
                        data = data.replace(b'lIns="0"', b'lIns="12700"')
                    imported.writestr(name, data)
            expect(frame.get_by_role("button", name="All presentations")).to_be_enabled()
            frame.get_by_role("button", name="All presentations").click()
            with page.expect_file_chooser() as chooser:
                frame.get_by_role("button", name="Import file", exact=True).click()
            chooser.value.set_files(path)
            preview = frame.get_by_role("dialog", name="Import PowerPoint")
            detail = preview.get_by_role("region", name="PowerPoint preview details")
            first, last = detail.locator(".sl-warnings li").first, detail.locator(".sl-warnings li").last
            confirm = preview.get_by_role("button", name="Import copy")
            heading = preview.get_by_role("heading", name="Import PowerPoint")
            expect(heading).to_be_focused()
            expect(heading).to_be_in_viewport(ratio=1)
            expect(preview.get_by_text(path.name, exact=True)).to_be_in_viewport(ratio=1)
            expect(detail.locator(".sl-warnings li")).to_have_count(count)
            expect(first).to_be_in_viewport(ratio=1)
            assert detail.evaluate("el => el.scrollTop === 0 && el.scrollHeight > el.clientHeight")
            expect(confirm).to_be_in_viewport(ratio=1)
            page.screenshot(path=str(tmp_path / "slides-import-top.png"))
            last.scroll_into_view_if_needed()
            expect(last).to_be_in_viewport(ratio=1)
            expect(preview.get_by_text(path.name, exact=True)).to_be_in_viewport(ratio=1)
            expect(confirm).to_be_in_viewport(ratio=1)
            with page.expect_response(f"{url}{ROUTE}import") as applied:
                confirm.click()
            copied = applied.value.json()
            assert copied["ok"] and copied["document_id"] not in {older["document_id"], other["document_id"]}
            expect(frame.locator('[data-surface="stage"] .sl-text-runs')).to_have_text("Survey 1")
            expect(frame.get_by_role("heading", name=path.stem, exact=True)).to_be_visible()
            stored = tool("read", document_id=copied["document_id"])
            assert stored["ok"] and stored["document"]["title"] == path.stem and stored["document"]["revision"] == 1
            assert not page_errors and not console_errors, (page_errors, console_errors)
        finally:
            browser.close()
