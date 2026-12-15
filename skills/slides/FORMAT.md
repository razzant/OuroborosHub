# Slides format, version 1

The document, edit operations and replies used by the Slides tools and widget.
For installation and editing in the app, see [SKILL.md](SKILL.md). Start with
the [agent example](#example-create-a-text-box-and-edit-it) for working calls.
HTTP control bodies and tool arguments are JSON; see §6–7 for files.

## 1. Units, ids, revisions

- Lengths are CSS pixels as finite numbers. The default canvas is
  `{"w": 1920, "h": 1080}`; 1 px is 6350 EMU, so the default canvas is a 16:9
  PowerPoint slide. `x`, `y` is the top-left corner before rotation.
- Colors are `"#RRGGBB"` (case-insensitive, stored uppercase) or `null` for none.
- Ids are strings of 14 characters: a letter, an underscore and 12 lowercase hex
  digits, for example `d_0f3a6c9d2b51`. Documents start with `d_`, slides `s_`,
  elements `e_`, media `m_`, comments `c_`, imports `i_`. The server assigns
  them; a caller never invents one. Loading a file creates a deck with new ids.
- Time is UTC ISO-8601 with `Z`, set by the server.
- `revision` is a whole number of a document. It starts at 1 and grows by one
  with every applied edit, including undo and redo. Patch, image placement,
  undo, redo and delete require `expected_revision`, the revision the caller last
  read. A different revision is refused as `stale_revision` and changes nothing.
  An image upload alone does not edit the deck.
- `request_id` is a caller-chosen string of 1 to 128 characters, fresh for each
  intended change. Repeating the same id with the same arguments returns the
  first answer with `replayed: true` and changes nothing; the same id with
  different arguments is `request_conflict`. Used ids stay remembered for the
  whole life of a deck, so a change is never applied twice. `request_id` is
  required for a patch, image placement, undo, redo and delete. It is optional
  when creating a deck; create IDs are scoped to the installation and bound to
  the original caller role (owner or agent).
  Delete replays the same `deleted: true` receipt. A replay can describe an older
  state; read the deck for its current revision before a new edit. An image
  placement replay returns the original media and element IDs and dimensions
  without reading the source file again, even if undo history no longer retains
  the image. Retries must preserve the exact `path` and optional arguments,
  including which fields were omitted.

## 2. Document

```json
{
  "id": "d_0f3a6c9d2b51", "title": "Q3 review", "revision": 4,
  "size": {"w": 1920, "h": 1080}, "background": "#FFFFFF", "guard": [],
  "slides": [
    {
      "id": "s_1a2b3c4d5e6f", "background": null, "guard": ["order"],
      "elements": [
        {"id": "e_9f8e7d6c5b4a", "type": "text", "x": 120.0, "y": 90.0, "w": 1200.0, "h": 140.0,
         "rotation": 0,
         "style": {"font": "Arial", "size": 44, "color": "#111111", "bold": false, "italic": false,
                   "underline": false, "align": "left", "valign": "top"},
         "runs": [{"text": "Q3 "}, {"text": "review", "bold": true}], "guard": ["x", "y"]}
      ]
    }
  ],
  "comments": [
    {"id": "c_4d5e6f7a8b9c", "slide_id": "s_1a2b3c4d5e6f", "element_id": null, "author": "agent",
     "text": "Is this the final number?", "created_at": "2026-12-15T00:00:00Z", "resolved_at": null}
  ]
}
```

- `title` is 1 to 200 characters. `size.w` and `size.h` are integers 320 to 7680.
- A slide's `background` of `null` shows the document background.
- `guard` lists the fields protected from agent edits; a read always carries
  the key, `[]` when nothing is guarded. A deck created in the widget starts
  with `guard: ["title"]`; an agent-created deck starts unlocked.

### Elements (shared fields first)

`x`, `y`, `w`, `h` (`x` and `y` from -100000 to 100000, `w` and `h` from 1 to
20000) and `rotation` (degrees, -3600 to 3600, default 0).

| `type` | Own fields |
| --- | --- |
| `text` | `style`: `font` (CSS family list, at most 120 characters, default `Arial`), `size` (px, 4 to 400, default 32), `color` (default `#111111`), `bold`, `italic`, `underline` (default false), `align` (`left`, `center`, `right`), `valign` (`top`, `middle`, `bottom`). `runs`: 1 to 200 objects `{text, bold?, italic?, underline?, color?, size?, font?}`; each optional field falls back to `style`. The joined run text is the text of the box. Up to 2000 characters in all. |
| `image` | `media_id` (a media id of this document), `fit`: `cover` (fill the box, crop; default), `contain` (fit the whole picture) or `fill` (stretch). |
| `shape` | `shape`: `rect`, `ellipse` or `triangle`; `fill` (default `null`), `stroke` (default `null`), `stroke_width` (px, 0 to 100, default 0). |

Element order in `elements` is the drawing order: the last is on top. An
element written to the document comes back with every field filled in.
In text runs, U+000B (an Office line break) becomes LF. Slide text, deck titles
and font names reject characters forbidden by PowerPoint XML after that
conversion. Valid tabs, CR, LF and other Unicode characters remain in the
document and portable file. The editor and PPTX export show LF, lone CR, and
CRLF (even across runs) as one line break each; the LF supplies a CRLF break's
style. PPTX export does not change the source, and reimporting it reads those
line breaks as LF.

### Comments

`slide_id` names the commented slide; `element_id` additionally names one
element of that slide or is `null`. `author` is `agent` or `owner`, set by the
server from the caller for new comments. A portable import marks its copied
comments `imported: true`; their `author` is a role recorded in the source file,
not a verified identity. `text` is 1 to 2000 characters. `resolved_at` is `null`
until the comment is resolved. A comment follows its element to another slide
and disappears when its slide or element is deleted. A document holds at most
500 unresolved comments.

## 3. Limits

At most 200 slides per document and 200 elements per slide. Each image is PNG
or JPEG, at most 8 MiB. The current deck may reference up to 200 image IDs and
32 MiB of image bytes. The limit applies to the final state of an edit. Reusing
one ID on several slides counts once; uploading the same bytes twice produces
separate IDs. History and pending uploads have their own limits (§5–6).
The document JSON limit is 8 MiB, including room for `imported: true` to be
added to each note on portable import, even if the note is resolved.
One upload is at most 8 MiB for an image, 32 MiB for a PPTX or 64 MiB for a
portable file.
Listing decks, reading documents and previewing PPTX files use compact tool
pages (§8). Tools return complete receipts for changes; the host may show a
shortened view with a source address if one receipt does not fit its window.

## 4. Operations

A patch is `{document_id, expected_revision, ops, request_id}` with 1 to 200
operations. The server checks each operation against the result of the preceding
one. If any fails, the whole patch leaves the document unchanged.

| `op` | Fields |
| --- | --- |
| `add_slide` | `index` (0 to slide count; omitted: at the end), `background` (optional), `elements` (optional: element objects without `id` and `guard`, as in creating a deck). |
| `update_slide` | `slide_id`, `set` (`background`). |
| `delete_slide` | `slide_id`. Deleting the last slide is allowed; a deck may be empty. |
| `move_slide` | `slide_id`, `index`. |
| `add_element` | `slide_id`, `element` (one element object without `id` and `guard`), `index` (omitted: on top). |
| `update_element` | `slide_id`, `element_id`, `set` (one or more own or shared fields of that element except `id`, `type` and `guard`). Each supplied field replaces its whole value; preserve other style values or runs when changing one of them. |
| `delete_element` | `slide_id`, `element_id`. |
| `move_element` | `slide_id`, `element_id`, `to_slide_id`, `index` (omitted: on top). |
| `set_document` | `set` (one or more of `title`, `background`, `size`). |
| `add_comment` | `slide_id`, `element_id` (optional), `text`. |
| `resolve_comment` | `comment_id`. |
| `delete_comment` | `comment_id`. |
| `set_guard` | Widget only: `add` (list of fields, may be omitted), `remove` (list of fields; the one word `all` removes every guard of the object), and either `slide_id` with an optional `element_id`, or neither for the document's own `title`, `background` and `size`. |

Every operation may carry `"manual": true`. Only the widget (the owner's
session) may set it; from an agent the patch is refused. It locks the written
fields: for `update_*` every key of `set`, for `set_document` every key, for
`move_slide` and `move_element` the field `order`, for `add_*` the new slide,
element or the slide's new elements with the guard `"*"` (all of them).

### Patch answers

- `{ok: true, applied: true, replayed: false, revision: 7, changed: 3, created: [{"op": 0, "slide_id": "…", "element_ids": ["…"]}], comment_ids: ["…"]}`.
  `changed` is the number of operations. `created` lists, in operation order,
  each slide that was added or received an element (`op` is the operation's
  position). `comment_ids` lists comments added in this patch.
- Errors change nothing. `not_found` (`document_id`, `slide_id`, `element_id`
  or `comment_id` unknown), `invalid_input` (`index` of the failing operation,
  `path`, `message`), `guarded_fields` (agent calls only; `index` of the
  operation and `conflicts: [{slide_id, element_id, path}]`, `path` `*` for a
  deletion), `stale_revision` (`current_revision` in the answer),
  `request_conflict`, `too_large`.

## 5. Locks and history

- Slides enforces hand-edit guards on its agent tool operations; they are not
  filesystem permissions or protection for exported copies. The whole patch is
  refused with `guarded_fields` if it sets a locked field, deletes a protected
  object (or a slide containing one), or moves an item with `order` locked.
  Moving another item past a locked peer in the deck's slide order or the
  slide's layer order is also refused and names the locked peer. A `*` lock
  includes `order`.
  A layer that ends the patch on its original slide must keep its relative
  order with locked peers there, even if moved through other slides.
  An order lock does not prevent unrelated insertions or deletions.
- An element's `runs` lock protects its runs. With only `style` locked, a text
  rewrite can inherit the protected box style or keep the existing effective
  override spans for each formatting attribute. In an empty box the first run
  supplies the style of the next insertion, so its effective style also counts.
  A conflicting run override is refused at `style`.
- The owner can still edit guarded fields in the widget. Edits must pass the
  same `expected_revision` check; a stale revision changes nothing. The
  selection panel names the protected fields. **Unlock for agent** sends a
  normal `set_guard` patch (`remove: ["all"]`) for that selection and creates a
  new revision. **Unlock objects on this slide…** sends the same operation once
  per protected object, in one patch after confirmation. It leaves the slide's
  own guard, the deck guard and other slides alone. The agent reads the new
  revision before trying its edit again.
- The undo stack is linear and belongs to each deck. Undo returns the deck to
  the revision before the latest change and creates a new revision; redo
  returns to the change an undo left. Any new change after an undo discards the
  redo branch (`nothing_to_redo`); Undo still walks the retained history before
  the new edit. A fresh deck has nothing to undo. The stack keeps up to 200
  undo steps and 128 MiB of original image bytes per deck. Each image ID
  counts once across all retained snapshots, including the current snapshot
  and any redo snapshots. A new edit drops only the oldest steps needed to fit
  these limits. Failed edits, Undo and Redo do not prune history. Undo beyond
  the retained history returns `history_exhausted`. The byte limit excludes
  pending uploads and PPTX previews and does not describe the SQLite file size.
  Undo, Redo and deleting a deck belong to the owner in the widget; the agent
  has no tool for them.
- The recent revision log uses rows `{revision, kind, at, summary}` with `kind`
  `create`, `patch`, `import`, `undo` or `redo`. For a patch, `summary` counts
  the operations by name. An undo or redo answer carries up to 20 recent rows,
  including the action just taken.

## 6. Media and upload

Media belongs to one document. The agent copies a file in with the `image`
tool. The widget sends one file as the raw body of
`POST /api/extensions/slides/upload?purpose=<image|pptx|bundle>` with a binary
`Content-Type`. An image upload also names its deck: `&document_id=<id>`.
The server checks the bytes against `purpose`. A recognized file of a different
kind is `invalid_input`; an unknown kind is `unsupported_format`. Uploads that
exceed the limits in §3 are refused.

| The bytes are | Answer |
| --- | --- |
| a PNG or JPEG (judged by its signature, then decoded as that format only; other image formats are unsupported) | `{media: {id, mime, width, height, size, sha256}}`. The image's original bytes are stored for the deck; `width` and `height` are the displayed size after EXIF orientation. A patch puts the image on a slide. An upload alone changes no revision. |
| a PowerPoint file (a ZIP) | the import preview: `{import_id, warnings, slides: [{index, texts: [strings], excerpt?}]}`; `excerpt: true` marks a shortened slide summary |
| a portable Slides file (JSON) | `{document_id, revision: 1}`: the new deck |

The widget reads an image with
`OuroborosWidget.fetch('/api/extensions/slides/media?document_id=<deck>&media_id=<id>')`,
makes a `Blob` URL of it and shows that (`resourceUrl` does not provide this
route to a native ESM widget). Each deck can hold up to 200 pending uploads
and 32 MiB of pending image bytes, separate from the current deck and history.
A pending image expires after 24 hours unless a committed edit uses it. It
then stays available while any retained snapshot references it. The agent's
`slides_image` tool stores and places the image in one edit without using a
pending slot. A full deck can stage a replacement; the resulting deck must
still satisfy §3 to save it.

## 7. Files

- **Portable Slides file**: one JSON document
  `{"format": "slides", "format_version": 1, "document": <document as in §2>,
  "media": {"<media_id>": "<PNG or JPEG base64 data URL>"}}`. It holds internal
  comments and hand-edit locks along with the current deck and exactly its used
  images. It does not contain undo/redo snapshots, the revision log, unused
  uploads or the original PowerPoint file. Each used image is copied in full,
  byte for byte, including metadata and areas outside its crop.
  Open it using **Import file** in the widget; this creates a fresh deck and
  fresh IDs at revision 1. The agent import tool accepts only PPTX.
- **PPTX export** writes a separate `.pptx` of one or more slides. Text, images
  and simple shapes remain separate objects. The file omits internal comments,
  locks and edit history and does not embed fonts. Rendering can differ across
  apps; for example, the exporter uses the first named font family rather than
  the widget's fallback list. PNG and JPEG bytes are kept when they need no
  orientation correction. Otherwise the exporter applies EXIF orientation to
  the pixels in its copy and uses the displayed size for fit and crop. It may
  reduce JPEG quality to fit the 8 MiB image limit without resizing. If the
  oriented image still exceeds the limit, use a smaller copy or the portable
  Slides file. The entire image is embedded; export is not a metadata-removal
  feature. An unsupported object or missing image fails the export.
- **PPTX import** uses a preview to show warnings about losses before the owner
  chooses to apply it. The converter reads editable formatted text, embedded
  PNG/JPEG images, simple shapes and solid backgrounds. It can flatten groups
  and simplify crops, shape geometry and formatting. A placeholder without
  its own position looks up its layout placeholder by index and, if needed,
  the master placeholder by type. If there is no layout match, only an
  explicit slide placeholder type can select a master placeholder. Objects
  without a usable box are skipped with a warning. The converter does not carry over
  charts, tables, SmartArt, speaker notes or PowerPoint comments. A slide
  marked hidden is imported as a normal visible slide. Effects on embedded
  pictures, such as transparency, may also reveal parts of the original image
  when dropped. These two notices come first and do not count toward the 500
  ordinary warning entries. Hidden groups and individual objects are skipped.
  Backgrounds without a readable solid fill, including explicit no-fill
  backgrounds, become white with a warning. Other detected changes include
  pictures clipped to a shape becoming rectangular and changes to inherited
  formatting, alignment, bullets or spacing. Warnings are grouped by slide and code; a limit
  notice means some detected changes are omitted. The preview is a slide-text
  outline and a limited warning list, not a visual comparison. Applying it
  creates a new copy at revision 1 without modifying the original. The widget
  normally uses the filename without `.pptx` as the title. For 24 hours from
  preview creation, reapplying returns the same deck ID with `replayed: true`.
  Preview expiry does not delete an imported deck.
  Deleting that deck also removes its preview. Reading or applying an expired
  or removed preview returns `not_found`.

### PPTX conversion interface (`pptx_io.py`)

```python
def import_pptx(data: bytes) -> dict
# {"size": {"w": 1920, "h": 1080},
#  "slides": [{"background": None,
#    "elements": [{"type": "text", "x": 96.0, "y": 54.0, "w": 640.0, "h": 80.0, "rotation": 0,
#                  "style": {...as §2, every field...}, "runs": [{"text": ".."}]},
#               {"type": "image", "x": .., "y": .., "w": .., "h": .., "rotation": 0,
#                "media": b"...", "mime": "image/png", "fit": "cover"},
#               {"type": "shape", "shape": "rect", "x": .., "y": .., "w": .., "h": .., "rotation": 0,
#                "fill": "#112233", "stroke": None, "stroke_width": 0}]},
#   "warnings": [{"code": "unsupported_font", "message": "…", "slide_index": 0}]}
def export_pptx(document: dict, media_bytes: Callable[[str], bytes | None]) -> bytes
```

- `import_pptx` returns elements without `id` and `guard`, in the shapes of
  §2 with every field filled in, pixels as floats and an image element carrying
  its bytes in `media` instead of `media_id`. `warnings` is always a list (it may
  be empty). Unsupported features may appear as warnings; if the file cannot
  be imported at all, it raises `ValueError` with the reason. Non-white
  backgrounds are explicit per slide; the imported deck inherits white.
- `export_pptx` receives the document of §2 and returns the bytes of a `.pptx`
  file; `media_bytes(media_id)` returns the stored image bytes or `None`. If an
  element or image would be left out, it raises `ValueError` instead of writing
  an incomplete file. The backend turns both into `pptx_failed` answers.
- A missing converter is `pptx_unavailable`.

## 8. Agent tools

Every tool answers JSON: `{"ok": true, …}` or
`{"ok": false, "error": {"code", "message", …}}`. Unknown arguments are
refused as `invalid_input`.

| Tool | Arguments | Answer |
| --- | --- | --- |
| `slides_list` | `cursor` (optional) | `documents: [{id, title, revision, slides, updated_at}]`, `complete`, `next_cursor` if there are more decks. |
| `slides_create` | `title`, `slides` (optional: list of `{background?, elements?}` with text or shape elements as in §2 without `id` or `guard`), `size` (optional), `request_id` (optional) | `{document_id, revision: 1, created: [{op, slide_id, element_ids}], replayed}`; `op` is the zero-based index of an initial slide. Place images after creation with `slides_image`. |
| `slides_read` | `document_id`, `cursor` (optional) | One page: `document` (`id`, `title`, `revision`, `size`, `background`, `guard`), plus `slides: [{id, background, guard, elements: [...]}]` or `comments: [...]`, with `can_undo`, `can_redo` and pagination. Repeated slide IDs continue that slide's elements; `continued: true` at page level marks part of one text box. Concatenate its `runs` by element ID in page order; every part carries the same geometry and style. |
| `slides_patch` | `document_id`, `expected_revision`, `ops`, `request_id` | §4 |
| `slides_image` | `document_id`, `path`, `slide_id`, `expected_revision`, `request_id`; optional `x`, `y` (default 0), `w`, `h` (omit both for displayed image size or one to preserve its displayed aspect ratio) | `{applied, changed, created, media_id, slide_id, element_id, revision, width, height, replayed}`. The image is stored and placed on the slide as one revision. |
| `slides_import` | `action: "preview"` with `path`, or with `import_id` and optional `cursor` to read an existing preview; `action: "apply"` with `import_id` and optional `title` | Preview: `import_id`, `warnings` and/or `slides` as in §6, with pagination. Apply: `{document_id, revision: 1, replayed}`. |
| `slides_export` | `document_id`, `format`: `pptx` or `bundle`, `filename` (optional bare name, with or without that format's suffix) | `{path, format, size}`. The file is written under the skill's `outputs` folder. If the name already exists, choose a different one. |

Pagination: when `complete` is false, pass `next_cursor` unchanged to the
same tool and source. If a list changes or a deck reaches a different revision,
the continuation returns `stale_cursor`; restart without a cursor so the
pages describe one state. After an import preview, read all warning pages
before applying. Slide summaries are excerpts; use `slides_read` on the new
deck to read its full text.

`path` names a file in the task's workspace or room folder, the task's artifact
store (including attachments), the task drive or this skill's `outputs` folder.
A relative path requires a task workspace or room folder and starts there.
Resolved paths outside these roots, including symlinks that lead outside, are
`outside_allowed_roots`. Files protected by the task's resource policy are
`task_policy_blocked`. Where filesystem identity is available, aliases of a
protected file and files under an alias of a protected directory are blocked
too. Rules written as executor paths are also checked against the corresponding
host path, using the most specific mapping.

### Example: create a text box and edit it

Call `ext_8_r_slides_slides_create` with these arguments:

```json
{
  "title": "Field guide to clouds",
  "request_id": "cloud-guide-create-01",
  "slides": [{"elements": [{
    "type": "text", "x": 120, "y": 90, "w": 1200, "h": 140,
    "style": {"size": 72}, "runs": [{"text": "A field guide to clouds"}]
  }]}]
}
```

Suppose creation returns `document_id: "d_0f3a6c9d2b51"` at revision `1`,
with `created[0].slide_id: "s_1a2b3c4d5e6f"` and
`created[0].element_ids: ["e_9f8e7d6c5b4a"]`. Use your actual returned IDs
and, before editing an existing deck, check the current revision with
`slides_read`. To edit only the text, call `ext_8_r_slides_slides_patch`:

```json
{
  "document_id": "d_0f3a6c9d2b51",
  "expected_revision": 1,
  "request_id": "cloud-guide-edit-title-01",
  "ops": [{
    "op": "update_element", "slide_id": "s_1a2b3c4d5e6f", "element_id": "e_9f8e7d6c5b4a",
    "set": {"runs": [{"text": "Clouds in the field"}]}
  }]
}
```

On success the revision is `2`. The box retains its position and base style.
These request IDs are examples; choose fresh ones for new work, and reuse the
same request ID and arguments only to reconcile the same intended edit.

## 9. Widget routes

All routes are under `/api/extensions/slides/` and take and return JSON,
except the binary upload and the file answers. Errors are
`{"ok": false, "code", "message", …}` with HTTP 400 for a refused request,
404 for an unknown object and 500 for an unexpected failure in a Slides route.
The widget edits through the owner's session, so its patches can set `manual`
and are not blocked by hand-edit locks.

| Route | Request | Answer |
| --- | --- | --- |
| `GET session` | none | `{documents: [{id, title, revision, slides, updated_at}]}`. With one deck the editor opens it; with several the owner chooses. |
| `GET revision` | `?document_id=` | `{revision, can_undo, can_redo}`. Reads no document content; the editor polls it while it is visible. |
| `GET document` | `?document_id=` | `{document, media: [{id, mime, width, height, size}], can_undo, can_redo}` |
| `POST create` | `{title, size?, slides?, request_id?}` | as `slides_create`, with the new deck's title guarded (§2) |
| `POST patch` | `{document_id, expected_revision, ops, request_id}` | as §4, never `guarded_fields` |
| `POST history` | `{document_id, expected_revision, action: "undo" or "redo", request_id}` | `{revision, kind, restored, history: [last 20 rows], replayed}` (`restored` is the revision whose content is shown again) |
| `POST delete` | `{document_id, expected_revision, request_id}` | `{deleted: true}`. Permanent. |
| `POST upload` | raw body, `?purpose=image|pptx|bundle`, for an image also `&document_id=` | §6 |
| `POST import` | `{import_id, title?}` | `{document_id, revision: 1, replayed}` |
| `GET export` | `?document_id=&format=bundle or pptx` | The file bytes as a download named from the deck title, with `.pptx` or `.slides.json`. |
| `GET media` | `?document_id=&media_id=` (both required) | The image bytes with their MIME type. |
