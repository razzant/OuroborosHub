---
name: pdf_tools
description: "Make a PDF from text or Markdown in one call: Cyrillic, headings, lists and real tables. The font is bundled: do not search for or install fonts. Also reads PDFs page by page."
version: 0.2.0
type: script
runtime: python3
permissions: [fs]
when_to_use: The user wants a PDF made or exported, also in Russian or with a table, or attached a PDF to read, summarize, search or compare.
timeout_sec: 120
scripts:
  - name: read_pdf.py
    description: Extract the readable text layer per page and report honestly when a document has no text layer.
  - name: make_pdf.py
    description: Build a PDF from text or light Markdown with headings, lists and real tables, in a bundled font with Cyrillic.
install_specs:
  - kind: pip
    package: "pypdf>=7.4.2,<8"
  - kind: pip
    package: "reportlab>=4.4,<6"
---

# PDF tools

This skill reads PDFs and builds new ones.

## Read a document

`skill_exec(skill="pdf_tools", script="scripts/read_pdf.py", args=["<file path>"])`

Useful arguments include `--pages 1-3,7` to select pages, `--max-chars N` to
bound extracted text, and `--meta-only` to return only the filename and page
count.

The script returns JSON containing the file name, page count, page-level text,
total extracted characters, and truncation status. Briefly confirm what was
read before answering from the document contents.

If a PDF has no text layer, the script returns `status: "no_text_layer"`.
Do not guess at missing contents. Explain that the document is probably a scan
and offer image inspection (`view_image` or `vlm_query`) or a dedicated OCR
skill if one is installed.

## Build a document

One call makes the finished file. The font comes with the skill, has Cyrillic
and is embedded in every PDF, so the page reads the same on a device without
it. Do not search for or install fonts.

```
skill_exec(
    skill="pdf_tools",
    script="scripts/make_pdf.py",
    args=["--out", "plan.pdf", "--title", "План посадок", "--text", "Высаживаем **после заморозков**.\n\n| Культура | Кустов | Когда |\n|---|---:|---|\n| Томаты | 12 | конец мая |\n| Перец | 8 | начало июня |"],
)
```

Then hand it over: `send_file(file_path="<the file value from the result>")`.

Use `--in <file>` instead of `--text` for a text or Markdown file, and
`--page-size letter` for US paper. Pass `--font <file>` only when the user
supplied a font file.

What the text may contain:

- `#`, `##` and `###` headings, paragraphs separated by a blank line, `- `
  bullets, `1. ` numbered items, `---` for a rule, and `**bold**`. `*Italic*`
  is accepted and printed upright.
- Tables: a header row, then a row such as `|---|:---:|---:|` with the same
  number of cells, where colons set the alignment. `<br>` starts a new line
  inside a cell and `\|` is a pipe. A long table continues on the next page
  under a repeated header. A wide one gets smaller type, enough for ten to
  fourteen narrow columns. Words and numbers are never cut (strings of more
  than 30 characters, such as links, may be), so split a table that is wider
  still into several that repeat the first column.
- Almost no emoji: ✅ ❌ ⭐ ❗ ❓ are printed as ✔ ✘ ★ ! ? and listed under
  `substitutions`. Leave other emoji out.

Any status other than `ok` means that no file was made:

- `missing_glyphs`: replace or remove the characters listed in `missing` and run
  the script again.
- `table_error`: follow `hint` for the table at `line`: correct that row, or
  split a table that is too wide. Then run the script again.
- `font_missing`: the font file cannot be used. Follow `hint`.

Ask a clarifying question only when the requested structure or scope is
ambiguous; otherwise create the file directly.

## Output and delivery convention

Generated files are always written inside the skill state directory under
`outputs/`. Pass a bare file name as `--out` (e.g. `--out report.pdf`); a path
outside the state directory is refused with `status: "output_outside_state_dir"`.
The returned JSON carries the absolute path of the created file in `file`.
After the file is created, deliver it to the user yourself with `send_file`
(host tooling) — the skill only creates the file. NEVER construct download URLs.

## Boundaries

- The skill reads and creates PDFs. It does not edit existing PDF forms,
  annotations, complex layouts, or embedded content in place.
- Reading is allowed from Ouroboros working directories: uploads, task results
  and drives, Deliverables, the skill state directory, and the system temporary
  directory. Writing is confined to the skill state directory (`outputs/`).
- Arabic, Hebrew and other scripts that run right to left or join their letters
  are not laid out correctly. Say so instead of sending such a page.
- The bundled font is DejaVu Sans Condensed 2.37 under the Bitstream Vera and
  Arev licenses, see `assets/fonts/LICENSE`.
