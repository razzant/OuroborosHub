from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import pypdf
import pytest
import reportlab
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import ttfonts
from reportlab.pdfbase.pdfmetrics import stringWidth


SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

import make_pdf  # noqa: E402
import pdf_common as common  # noqa: E402
import pdf_markup as markup  # noqa: E402
import read_pdf  # noqa: E402

VERA = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"  # a font without Cyrillic that is always at hand


class Piece(NamedTuple):
    page: int
    text: str
    x: float
    y: float
    right: float
    size: float
    bold: bool


def pieces(result):
    """Everything drawn, line by line, after checking that no page relies on a font it only names."""
    found = []
    for number, page in enumerate(pypdf.PdfReader(result["file"]).pages):
        for reference in page["/Resources"]["/Font"].values():
            font = reference.get_object()
            assert "/FontDescriptor" in font and "/FontFile2" in font["/FontDescriptor"], font["/BaseFont"]

        def visit(text, cm, tm, font, size):
            if text.strip():
                bold, x = "Bold" in font["/BaseFont"], tm[4] + cm[4]
                width = stringWidth(text.strip(), result["bold_font" if bold else "font"], size)
                found.append(Piece(number, text.strip(), x, tm[5] + cm[5], x + width, size, bold))

        page.extract_text(visitor_text=visit)
    return found


@pytest.fixture
def make(tmp_path, monkeypatch, capsys):
    """make_pdf.py on a machine without system fonts: takes a text, returns the JSON an agent reads."""
    monkeypatch.setattr(common, "FONT_CANDIDATES", ())
    monkeypatch.setenv("OUROBOROS_SKILL_STATE_DIR", str(tmp_path))
    target = tmp_path / "outputs" / "page.pdf"

    def run(text, *options):
        target.unlink(missing_ok=True)
        try:
            make_pdf.main(["--out", "page.pdf", "--text", text, *options])
        except SystemExit as stop:
            assert stop.code and not target.exists()
        return json.loads(capsys.readouterr().out)

    return run


def test_page_selection_is_sorted_bounded_and_accepts_reverse_ranges():
    assert read_pdf.parse_pages("3-1,5", 4) == [1, 2, 3]
    assert read_pdf.parse_pages("", 3) == [1, 2, 3]


def test_inline_markup_is_escaped_before_reportlab_tags_are_added():
    assert make_pdf.to_xml(markup.parse_inline("<tag> **bold** and *italic*")) == (
        "&lt;tag&gt; <b>bold</b> and <i>italic</i>"
    )


def test_password_protected_pdf_reports_encrypted_not_unreadable(tmp_path, capsys):
    target = tmp_path / "locked.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt("secret")
    with target.open("wb") as handle:
        writer.write(handle)

    with pytest.raises(SystemExit):
        read_pdf.main([str(target)])
    assert json.loads(capsys.readouterr().out)["status"] == "encrypted"


def test_writes_are_confined_to_the_state_dir_outputs(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    state = data / "state" / "skills" / "pdf_tools"
    monkeypatch.setenv("OUROBOROS_SKILL_STATE_DIR", str(state))

    # A bare file name lands under <state>/outputs/ and the dir is created.
    resolved = common.resolve_output_path("report.pdf", ".pdf")
    assert resolved == common.state_dir() / "outputs" / "report.pdf"
    assert resolved.parent.is_dir()

    # An absolute path in the system temp dir is refused for writing...
    with pytest.raises(SystemExit):
        common.resolve_output_path(str(tmp_path / "evil.pdf"), ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"

    # ...and so is a task drive, even though it stays readable.
    drive = data / "task_drives" / "t1"
    with pytest.raises(SystemExit):
        common.resolve_output_path(str(drive / "out.pdf"), ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"
    drive.mkdir(parents=True)
    readable = drive / "in.txt"
    readable.write_text("x", encoding="utf-8")
    assert common.resolve_path(str(readable), must_exist=True) == readable.resolve()

    # Traversal cannot escape outputs/: "--out .." would resolve to the state
    # dir itself and the suffix is applied BEFORE the containment check, so a
    # sibling "<state>.pdf" is refused instead of written.
    with pytest.raises(SystemExit):
        common.resolve_output_path("..", ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"

    # "--out ." resolves to outputs/ itself and is refused, not written as
    # "<state>/outputs.pdf".
    with pytest.raises(SystemExit):
        common.resolve_output_path(".", ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"

    # An absolute path inside the state dir but OUTSIDE outputs/ is refused:
    # the documented contract is "always under outputs/".
    with pytest.raises(SystemExit):
        common.resolve_output_path(str(common.state_dir() / "loose.pdf"), ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"

    # A missing suffix is normalized under outputs/ rather than refused.
    assert (
        common.resolve_output_path("plain", ".pdf")
        == common.state_dir() / "outputs" / "plain.pdf"
    )

    # An uppercase suffix counts as the required suffix (kept verbatim) and
    # cannot smuggle the path outside outputs/ either.
    assert (
        common.resolve_output_path("REPORT.PDF", ".pdf")
        == common.state_dir() / "outputs" / "REPORT.PDF"
    )
    with pytest.raises(SystemExit):
        common.resolve_output_path("../EVIL.PDF", ".pdf")
    assert json.loads(capsys.readouterr().out)["status"] == "output_outside_state_dir"


PAGE = """# Журнал теплицы

Полив **через день**, остальное в таблице.

| Культура | Ящиков | Место |
|:---|---:|:---:|
| Томат «Черри» | 12 | у окна<br>№ 3 |
| Ёлочная мята | 140 | |

- проветрить
1. записать
"""


def test_a_russian_page_with_a_table_needs_no_system_font(make):
    result = make(PAGE, "--title", "Журнал теплицы")
    assert result["status"] == "ok" and result["pages"] == 1 and result["font_source"] == "bundled"
    assert set(result) == {"status", "file", "name", "pages", "bytes", "font", "bold_font", "font_source"}

    drawn = pieces(result)
    at = {piece.text: piece for piece in drawn}
    assert [piece.text for piece in drawn].count("Журнал теплицы") == 1  # the title repeats the first heading
    header = [at["Культура"], at["Ящиков"], at["Место"]]
    assert len({cell.y for cell in header}) == 1 and all(cell.bold for cell in header)
    assert header[0].right < header[1].x and header[1].right < header[2].x
    assert at["Томат «Черри»"].y == at["12"].y == at["у окна"].y > at["№ 3"].y > at["Ёлочная мята"].y
    assert at["12"].right == pytest.approx(at["140"].right, abs=0.1) and at["12"].x > at["140"].x
    assert at["через день"].bold and not at["проветрить"].bold
    assert {"•", "1."} <= set(at)


def test_only_a_leading_heading_is_merged_with_the_title(make, tmp_path):
    source = tmp_path / "source.md"
    source.write_text("Вступление.\n\n## Склад\n\n| Семена | Пачек |\n|---|---:|\n| Укроп | 7 |\n\n"
                      "# Журнал теплицы\n\n| Культура | Ящиков |\n|---|---:|\n| Томат | 12 |\n", encoding="utf-8")
    result = make("", "--in", str(source), "--title", "Журнал теплицы")
    drawn = pieces(result)
    assert result["pages"] == 1 and [piece.text for piece in drawn] == [
        "Журнал теплицы", "Вступление.", "Склад", "Семена", "Пачек", "Укроп", "7",
        "Журнал теплицы", "Культура", "Ящиков", "Томат", "12"]
    title, intro, store, *_, section, crop, _, _, _ = drawn
    assert title.y > intro.y > store.y > drawn[3].y > drawn[5].y > section.y > crop.y > drawn[10].y
    assert title.size > section.size > store.size


def test_the_example_in_skill_md_runs_the_way_the_app_runs_it(tmp_path):
    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    example = re.search(r"^skill_exec\(\n.*?^\)$", skill_md, re.S | re.M)
    call = {word.arg: ast.literal_eval(word.value) for word in ast.parse(example[0]).body[0].value.keywords}

    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "OUROBOROS_SKILL_STATE_DIR": str(tmp_path)}

    def execute(script, args):
        done = subprocess.run([sys.executable, "-B", script, *args], cwd=SKILL, env=env, capture_output=True,
                              encoding="utf-8")
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    made = execute(call["script"], call["args"])
    assert made["font_source"] == "bundled" and made["file"] == str(tmp_path.resolve() / "outputs" / "plan.pdf")
    text = json.dumps(execute("scripts/read_pdf.py", [made["file"]]), ensure_ascii=False)
    assert "|" not in text and all(word in text for word in ("План посадок", "Культура", "Томаты", "начало июня"))


def test_long_tables_and_tall_rows_go_on_under_a_repeated_header(make):
    words = [f"слово{number}" for number in range(900)]
    names = [f"образец-{number}" for number in range(90)]
    result = make("| Имя | Заметка |\n|---|---|\n| первый | " + " ".join(words) + " |\n"
                  + "\n".join(f"| {name} | коротко |" for name in names))
    drawn = pieces(result)
    assert result["pages"] > 3
    for number in range(result["pages"]):
        assert [piece.text for piece in drawn if piece.page == number][:2] == ["Имя", "Заметка"]
    text = " ".join(piece.text for piece in drawn).split()
    assert [word for word in text if word.startswith("слово")] == words
    assert [word for word in text if word.startswith("образец")] == names


@pytest.mark.parametrize("encoding", ["ascii", "cp1251", "cp1252", "utf-8"])
def test_the_answer_is_the_same_json_in_every_output_encoding(tmp_path, encoding):
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding, "OUROBOROS_SKILL_STATE_DIR": str(tmp_path)}

    def answer(text):
        done = subprocess.run([sys.executable, "-B", "scripts/make_pdf.py", "--out", "отчёт.pdf", "--text", text],
                              cwd=SKILL, env=env, capture_output=True)
        return done.returncode, json.loads(done.stdout.decode("utf-8"))

    code, result = answer("Готово ✅")
    assert (code, result["status"], result["name"]) == (0, "ok", "отчёт.pdf")
    assert result["substitutions"] == [{"from": "✅", "to": "✔", "count": 1}]
    code, result = answer("Ура \U0001f389")
    assert code == 4 and result["missing"] == ["\U0001f389 U+1F389 PARTY POPPER"]


def one_row(names, values):
    return "\n".join(f"|{'|'.join(row)}|" for row in (names, ["---:"] * len(names), values))


def units(texts):
    """Words, and numbers with all their groups."""
    return sorted(unit for text in texts for unit in re.findall(r"\d[\d ]*\d|\S+", text))


def printed_lines(drawn):
    """The text of every line in every cell: fragments of one line, bold or not, share its start and baseline."""
    lines = {}
    for piece in drawn:
        lines.setdefault((piece.page, piece.x, piece.y), []).append(piece.text)
    return ["".join(texts) for texts in lines.values()]


WEEKS = [f"Неделя {number}" for number in range(1, 16)]


@pytest.mark.parametrize("names, values, size", [
    (["Вид", "Сумма", "Заметка"], ["**Перво**цвет", "1 250 000", "длинная заметка из многих слов " * 20], 9.5),
    (WEEKS[:14], [str(12345 * number) for number in range(1, 15)], 7),
    (list("ABCDEFGHIJ"), ["1 250 000"] * 10, 8),
    (list("ABCDE"), ["12 345 678 901 234 567", "12 345\u00a0678 901\u00a0234 567"] * 2 + ["7"], 9),
    (["Код", "До", "После", "Итог"], ["550e8400-e29b-41d4-a716-446655440000"] + ["заметка из слов " * 9] * 3, 9.5),
])
def test_a_wide_table_gets_smaller_type_and_no_word_or_number_is_cut(make, names, values, size):
    drawn = pieces(make(one_row(names, values)))
    assert min(piece.x for piece in drawn) >= 20 * mm
    assert max(piece.right for piece in drawn) <= A4[0] - 20 * mm
    assert units(printed_lines(drawn)) == units(text.replace("**", "").replace("\u00a0", " ")
                                                for text in names + values)
    assert {round(piece.size, 1) for piece in drawn} == {size}


@pytest.mark.parametrize("names, size", [(["Сумма", "Ссылка"], 9.5), (["Сумма"] * 10 + [""], 8.5)])
def test_a_long_link_may_be_cut_but_not_into_crumbs(make, names, size):
    link = "https://example.org/" + "0123456789" * 8
    drawn = pieces(make(one_row(names, ["123456"] * (len(names) - 1) + [link])))
    assert max(piece.right for piece in drawn) <= A4[0] - 20 * mm
    assert {round(piece.size, 1) for piece in drawn} == {size}
    texts = [piece.text for piece in drawn]
    parts = [text for text in texts if text not in ("Сумма", "Ссылка", "123456")]
    assert texts.count("123456") == len(names) - 1 and "".join(parts) == link and min(map(len, parts[:-1])) >= 10


def test_where_a_line_may_end():
    assert markup.clean("1 250 000 и 12 345,5") == "1\u00a0250\u00a0000 и 12\u00a0345,5"
    longest = "123 456 789 012 345 678 901"
    assert markup.clean(longest) == longest.replace(" ", "\u00a0")
    assert markup.clean(longest + " 234") == longest + " 234"  # over 30 characters it breaks between groups
    assert markup.clean("2026 100 A12 345 67") == "2026 100 A12 345 67"  # these are not groups of one number
    assert make_pdf.WORD_RE.findall("1\u00a0250 кг 重量") == ["1\u00a0250", "кг", "重", "量"]


@pytest.mark.parametrize("text, align, rows", [
    ("Имя | Вес\n--- | ---\nклён | 5", "left left", [["Имя", "Вес"], ["клён", "5"]]),
    ("| A | B | C |\n|:-|:-:|-:|\n| 1 |", "left center right", [["A", "B", "C"], ["1", "", ""]]),
    ("# | Item\n--|--\n1. Desk | 5\n- Lamp | 4", "left left",
     [["#", "Item"], ["1. Desk", "5"], ["- Lamp", "4"]]),
    (r"| a \| b | c |" + "\n|---|---|\n| d<br>e | **f** |", "left left", [["a | b", "c"], ["d\ne", "f"]]),
    ("| A |\n|---|\n| 1 |\nПосле таблицы", "left", [["A"], ["1"]]),
])
def test_pipe_tables_are_recognized(text, align, rows):
    table = markup.parse_blocks(text)[0]
    assert table.kind == "table" and table.align == align.split()
    assert [["".join(run.text for run in cell) for cell in row] for row in table.rows] == rows


@pytest.mark.parametrize("text", [
    "вход | выход\nбез строки с дефисами",
    "A | B\n---\nпосле черты",  # a rule
])
def test_other_text_with_pipes_stays_text(text):
    blocks = markup.parse_blocks(text)
    assert "table" not in {block.kind for block in blocks}
    assert "".join(run.text for block in blocks for run in block.runs).count("|") == text.count("|")


def test_a_table_that_cannot_be_drawn_whole_is_refused_by_line(make):
    result = make("Вступление.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 | 5 |")
    assert (result["status"], result["line"], result["row"]) == ("table_error", 6, "| 3 | 4 | 5 |")
    result = make("| A | B |\n|---|\n| 1 | 2 |")
    assert (result["status"], result["line"], result["row"]) == ("table_error", 2, "|---|")
    weeks = make("\n" + one_row(WEEKS, ["1"] * 15))  # one column more than the smallest type can hold
    assert (weeks["status"], weeks["line"], weeks["row"]) == ("table_error", 2, " | ".join(WEEKS))
    broad = make(one_row(["\u2031" * 30] * 2, ["1"] * 2))  # only one of these columns would fit
    assert broad["status"] == "table_error"
    for result in (weeks, broad):
        assert "shorten the longest words" in result["hint"] and "fewer columns" in result["hint"]
        # How many columns fit depends on which ones, so the hint must not name a number of them.
        assert not re.search(r"\d+\W+(\w+\W+){0,2}columns?|columns?\W+(\w+\W+){0,2}\d", result["hint"])


@pytest.mark.parametrize("text, expected", [
    ("5 * 3 * 2", "5 * 3 * 2"),
    ("120*60*75", "120*60*75"),
    ("2 ** 3 ** 2", "2 ** 3 ** 2"),
    ("***оба*** и *курсив*", "<b><i>оба</i></b> и <i>курсив</i>"),
    ("**Итого *(без доставки)***", "<b>Итого </b><b><i>(без доставки)</i></b>"),
])
def test_emphasis_needs_markers_that_touch_the_text(text, expected):
    assert make_pdf.to_xml(markup.parse_inline(text)) == expected


@pytest.mark.parametrize("text, options", [
    ("Абзац \U0001f642", ()), ("# Заголовок \U0001f642", ()), ("- пункт \U0001f642", ()),
    ("| Имя |\n|---|\n| \U0001f642 |", ()), ("Абзац", ("--title", "Название \U0001f642")),
])
def test_text_no_font_can_draw_is_refused_by_character(make, text, options):
    result = make(text, *options)
    assert result["status"] == "missing_glyphs"
    assert result["missing"] == ["\U0001f642 U+1F642 SLIGHTLY SMILING FACE"]


def test_every_character_is_checked_in_the_weight_that_draws_it(make):
    light, heavy = "\U0001d5a0", "\U0001d5d4"  # the first is only in the regular file, the second only in the bold
    assert make(f"{light} **{heavy}**")["status"] == "ok"
    result = make(f"{heavy} **{light}**")
    assert result["missing"] == [f"{light} U+1D5A0 MATHEMATICAL SANS-SERIF CAPITAL A",
                                 f"{heavy} U+1D5D4 MATHEMATICAL SANS-SERIF BOLD CAPITAL A"]


def test_only_named_emoji_are_replaced_and_reported(make, monkeypatch):
    result = make("✅ ✅ ❌ ⭐ ❗ ❓")
    assert [piece.text for piece in pieces(result)] == ["✔ ✔ ✘ ★ ! ?"]
    assert {row["from"]: (row["to"], row["count"]) for row in result["substitutions"]} == {
        "✅": ("✔", 2), "❌": ("✘", 1), "⭐": ("★", 1), "❗": ("!", 1), "❓": ("?", 1)}
    monkeypatch.setitem(common.LOOKALIKES, "Щ", "Ш")
    assert "substitutions" not in make("Щука")  # the font has this sign


def test_letters_are_composed_and_invisible_characters_dropped(make):
    result = make("и\u0306од, Е\u0308лка, пе\u00adре\u200bнос, \u2714\ufe0f")
    assert [piece.text for piece in pieces(result)] == ["йод, Ёлка, перенос, \u2714"]


def test_the_font_is_explicit_then_bundled_then_system(make, monkeypatch, tmp_path):
    result = make("Plain text", "--font", str(VERA))
    assert (result["font_source"], result["font"], result["bold_font"]) == ("explicit", str(VERA.resolve()), None)
    pieces(result)
    result = make("Русский текст", "--font", str(VERA))  # refused, never replaced
    assert result["status"] == "missing_glyphs" and VERA.name in result["error"]
    assert "never drop letters" in result["hint"] and "leave --font out" in result["hint"]

    bundled = common.BUNDLED_FONT
    monkeypatch.setattr(common, "BUNDLED_FONT", (VERA, VERA.with_name("VeraBd.ttf")))
    monkeypatch.setattr(common, "FONT_CANDIDATES", ((str(VERA), ""), tuple(map(str, bundled))))
    assert make("Plain **text**")["font_source"] == "bundled"
    result = make("Русский **текст**")  # the first system font lacks these letters too
    assert (result["font_source"], result["font"]) == ("system", str(bundled[0]))

    damaged = tmp_path / "damaged.ttf"
    damaged.write_bytes(b"no font")
    monkeypatch.setattr(common, "BUNDLED_FONT", (damaged, damaged))
    monkeypatch.setattr(common, "FONT_CANDIDATES", ())
    assert make("Plain text")["status"] == "font_missing"


@pytest.mark.parametrize("kind", ["absent", "folder", "pipe"])
def test_a_font_that_is_no_regular_file_is_refused_before_it_is_opened(make, monkeypatch, tmp_path, kind):
    path, opened = tmp_path / "given.ttf", []
    if kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        if not hasattr(os, "mkfifo"):
            pytest.skip("no named pipes here")
        os.mkfifo(path)
    monkeypatch.setattr(ttfonts, "TTFont", lambda *args: opened.append(args))  # a real one would wait for the pipe
    result = make("Plain text", "--font", str(path))
    assert result["status"] == "font_missing" and str(path) in result["error"] and result["hint"]
    assert not opened


def test_the_bundled_fonts_are_the_published_files():
    fonts = SKILL / "assets" / "fonts"
    listed = re.findall(r"^([0-9a-f]{64})  (\S+)$", (fonts / "README.md").read_text(encoding="utf-8"), re.M)
    for file in (*common.BUNDLED_FONT, fonts / "LICENSE"):
        assert (hashlib.sha256(file.read_bytes()).hexdigest(), file.name) in listed


@pytest.mark.parametrize("argv", [
    ["--text", "x"], ["--out", "a.pdf"], ["--out", "a.pdf", "--text", "x", "--page-size", "a5"],
    ["--out", "a.pdf", "--in", "/absent.md"], ["--out", "a.pdf", "--text", "x"],
])
def test_every_failure_is_json(argv, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OUROBOROS_SKILL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(make_pdf, "build_story", lambda *_: 1 / 0)
    with pytest.raises(SystemExit) as stop:
        make_pdf.main(argv)
    answer = json.loads(capsys.readouterr().out)
    assert stop.value.code and answer["status"] == "error" and answer["error"]
