"""Amberkeep's installed CLI: task-folder output and selected Hermes imports.

``select OUT.zip`` and ``inspect --rows ROWS.json`` create a new file only in
the folder the command runs in — the task's own folder when the host starts it
there (``run_command(cwd='task_drive')``) — named plainly or by its absolute
path there, and nothing when the command runs inside the installed skill,
where a new file would change the payload its review judged. A file appears
under its name only once complete; an existing name is never replaced; where
that cannot be guaranteed, nothing is written. Reading commands keep working
from the skill folder.

``hermes-stage`` adds a directory of explicitly selected skill files; the
Hermes cases also check inspection and evidence reading across synthetic
carriers without applying proposed changes or running source helpers.

Each test has a disposable installed copy and task directory. Subprocess
checks invoke the copy via ``python3 -B``; the write-failure and archive-read
limit checks also exercise installed code in-process. All inputs are invented.
"""
from __future__ import annotations

import errno
import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import warnings
import zipfile
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

HUB_SKILL = Path(__file__).resolve().parents[1] / "skills" / "amberkeep"
NOTE = "Марта решила сажать чеснок в октябре, а лук — весной."


def install_copy(tmp_path: Path, *, ignore=None) -> tuple[Path, Path]:
    """Copy the installed payload model and create its separate task folder."""
    skill = tmp_path / "installed" / "amberkeep"
    shutil.copytree(HUB_SKILL, skill, ignore=ignore)
    task = tmp_path / "task"
    task.mkdir()
    return skill, task


def snapshot(folder: Path) -> dict:
    """Every file of a folder, caches included, with its sha256."""
    return {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(folder.rglob("*")) if path.is_file()}


def run(skill: Path, argv: Iterable[str | Path | int], cwd: Path, *, timeout=120, encoding=None, env=None):
    """The documented command: the installed script as ``python3 -B``, started in ``cwd``."""
    return subprocess.run([sys.executable, "-B", str(skill / "scripts" / "amberkeep.py"), *map(str, argv)],
                          cwd=cwd, capture_output=True, text=True, timeout=timeout, encoding=encoding, env=env)


def ok(result) -> dict:
    assert result.returncode == 0, result.stderr + result.stdout
    return json.loads(result.stdout)


def refused(result) -> str:
    assert result.returncode != 0, result.stdout
    doc = json.loads(result.stdout)
    assert "ok" not in doc, "a refusal is never a verdict"
    return doc["refused"]


@pytest.fixture
def setting(tmp_path):
    """An installed copy, an empty task folder and one invented attachment."""
    skill, task = install_copy(tmp_path, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    inbox = tmp_path / "attachments"
    inbox.mkdir()
    note = inbox / "garden-note.txt"
    note.write_text(NOTE, encoding="utf-8")
    return skill, task, note


def test_a_transfer_in_the_task_folder_creates_whole_private_files_and_leaves_the_skill(setting):
    skill, task, note = setting
    payload = snapshot(skill)

    shown = ok(run(skill, ["inspect", str(note), "--kind", "text", "--rows", "rows.json"], task))
    rows = Path(shown["rows_document"]["path"])
    assert rows.is_absolute() and rows == (task / "rows.json").resolve()

    picked = ok(run(skill, ["select", "carry.zip", "--original", str(note), "--kind", "text",
                            "--rows", "rows.json"], task))
    package = Path(picked["package"])
    assert package.is_absolute() and package == (task / "carry.zip").resolve(), \
        "the path select reports is the file to hand over, with no guess about where it is"
    assert sorted(path.name for path in task.iterdir()) == ["carry.zip", "rows.json"], \
        "no temporary file is left beside the finished ones"
    if os.name == "posix":
        for made in (rows, package):
            assert stat.S_IMODE(made.stat().st_mode) == 0o600, "owner access only, from the start"

    verified = ok(run(skill, ["verify", "carry.zip"], task))
    assert verified["ok"] is True and verified["record_count"] == picked["record_count"] == 1
    assert ok(run(skill, ["read", "carry.zip"], task))["rows"][0]["text"] == NOTE, \
        "free text travels as written"

    # Create-only: the same name again is refused, and the file stays as it was.
    before = package.read_bytes()
    message = refused(run(skill, ["select", str(package), "--original", str(note), "--kind", "text",
                                  "--rows", "rows.json"], task))
    assert "already exists" in message and "never overwrites" in message
    assert package.read_bytes() == before
    assert sorted(path.name for path in task.iterdir()) == ["carry.zip", "rows.json"]
    assert snapshot(skill) == payload, "the documented command leaves the installed skill as it was"


def test_inside_the_installed_skill_nothing_is_written_and_the_refusal_names_the_route(setting):
    skill, task, note = setting
    payload = snapshot(skill)
    script = (skill / "scripts" / "amberkeep.py").resolve()

    # Reading commands still run from the skill folder.
    receipt = ok(run(skill, ["inspect", str(note), "--kind", "text"], skill))["receipt"]

    for cwd in (skill, skill / "scripts"):
        for argv in (["select", "carry.zip", "--original", str(note), "--kind", "text", "--all",
                      "--receipt", receipt],
                     ["inspect", str(note), "--kind", "text", "--rows", "rows.json"]):
            message = refused(run(skill, argv, cwd))
            assert "inside the installed skill folder" in message, (cwd, argv)
            assert "run_command(cwd='task_drive'" in message and str(script) in message, \
                "the refusal names the exact command to run instead"

    # From the task's folder, a name in the skill is another folder: refused too.
    message = refused(run(skill, ["select", str(skill / "carry.zip"), "--original", str(note),
                                  "--kind", "text", "--all", "--receipt", receipt], task))
    assert "folder this command runs in" in message
    assert snapshot(skill) == payload, "the installed skill is unchanged"
    assert list(task.iterdir()) == []


def test_only_the_folder_the_command_runs_in_takes_a_new_file(setting, tmp_path):
    skill, task, note = setting
    downloads = tmp_path / "home" / "Downloads"
    downloads.mkdir(parents=True)
    receipt = ok(run(skill, ["inspect", str(note), "--kind", "text"], task))["receipt"]

    # A guessed home folder and a sub-folder name are both another folder.
    for out in (str(downloads / "carry.zip"), "exports/carry.zip"):
        message = refused(run(skill, ["select", out, "--original", str(note), "--kind", "text",
                                      "--all", "--receipt", receipt], task))
        assert "folder this command runs in" in message and "cwd='task_drive'" in message, out
    assert list(downloads.iterdir()) == [] and list(task.iterdir()) == []

    # The absolute form of a plain name in this folder is the same file.
    doc = ok(run(skill, ["select", str(task / "carry.zip"), "--original", str(note), "--kind", "text",
                         "--all", "--receipt", receipt], task))
    assert Path(doc["package"]) == (task / "carry.zip").resolve()


def test_help_names_this_copy_and_the_documented_command(setting):
    skill, task, _note = setting
    result = run(skill, ["--help"], task)
    assert result.returncode == 0, result.stderr
    assert f"This copy: {(skill / 'scripts' / 'amberkeep.py').resolve()}" in result.stdout.splitlines(), \
        "the whole path on one line, never wrapped"
    text = " ".join(result.stdout.split())
    assert "cwd='task_drive'" in text and "python3 -B" in text and "never over an existing file" in text


# ------------------------------------------------- the write itself, in process

def load_cli(skill: Path, alias: str):
    spec = importlib.util.spec_from_file_location(alias, skill / "scripts" / "amberkeep.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def in_process(setting, monkeypatch, capsys):
    """The copy's CLI in this process, started in the task folder, plus a pick."""
    skill, task, note = setting
    cli = load_cli(skill, f"amberkeep_output_cli_{os.getpid()}")
    monkeypatch.chdir(task)

    def main(argv: list[str]) -> tuple[int, dict]:
        code = cli.main(argv)
        return code, json.loads(capsys.readouterr().out)

    code, shown = main(["inspect", str(note), "--kind", "text"])
    assert code == 0
    pick = ["--original", str(note), "--kind", "text", "--all", "--receipt", shown["receipt"]]
    return main, task, pick


def test_where_a_finished_file_cannot_be_published_nothing_is_written(in_process, monkeypatch):
    main, task, pick = in_process

    def no_links(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "hard links are not permitted on this file system")

    monkeypatch.setattr(os, "link", no_links)
    code, doc = main(["select", "carry.zip", *pick])
    assert code == 1 and "cannot publish a finished file" in doc["refused"]
    assert "nothing was written" in doc["refused"]
    assert list(task.iterdir()) == [], "no partial file under the name and no temporary file"


def test_a_failed_write_leaves_nothing_under_the_name(in_process, monkeypatch):
    main, task, pick = in_process

    def full_disk(_descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    code, doc = main(["select", "carry.zip", *pick])
    assert code == 1 and "No space left" in doc["refused"]
    assert list(task.iterdir()) == [], "no partial file under the name and no temporary file"


# ------------------------------------------------- Hermes carriers, staging, and evidence

PROFILE = "sample"
LOCATOR = "commerce/weekly-orders"
SKILL = f"{PROFILE}/skills/{LOCATOR}"
MANIFEST = b"---\nname: weekly-orders\ndescription: Make a weekly report.\n---\nUse the template.\n"
HELPER = b'raise AssertionError("import should never run a source helper")\n'
FILES = {
    "SKILL.md": MANIFEST,
    "scripts/sum.py": HELPER,
    "templates/report.txt": b"Total: {total}\r\n",
    "references/amounts.md": "# Amounts\nUse the user's currency.\n".encode(),
    "assets/logo.bin": b"\x00\xff\x01",
    "LICENSE.txt": b"Fictional licence notice\n",
}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class HermesCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        self.payload, self.task = install_copy(self.tmp)
        self.cli = self.payload / "scripts/amberkeep.py"

    def call(self, *argv, error=None, cwd=None):
        proc = run(self.payload, argv, cwd or self.task, encoding="utf-8", timeout=30,
                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(proc.returncode, 0 if error is None else 1, proc.stderr + proc.stdout)
        doc = json.loads(proc.stdout)
        if error is not None:
            self.assertIn(error, doc["refused"])
            self.assertNotIn("ok", doc)
        else:
            self.assertTrue(doc["ok"])
        return doc

    def _archive(self, suffix, inputs):
        source = self.tmp / f"snapshot{suffix}"
        if suffix == ".zip":
            with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, blob in inputs.items():
                    archive.writestr(name, blob)
        else:
            with tarfile.open(source, "w:gz") as archive:
                for name, blob in inputs.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(blob)
                    archive.addfile(member, io.BytesIO(blob))
        return source

    def _inspect(self, source, loc=LOCATOR):
        return self.call("hermes-inspect", source, "--skill", loc)["skill"]

    def _tree(self, directory, inputs):
        root = self.tmp / directory
        for name, data in inputs.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return root

    def test_three_carriers_stage_the_same_bytes_and_only_the_chosen_skill(self):
        inputs = {f"{SKILL}/{name}": data for name, data in FILES.items()}
        inputs[f"{PROFILE}/skills/editorial/weekly-orders/SKILL.md"] = b"Unchosen namesake"
        inputs[f"{PROFILE}/workspace/private.txt"] = b"Unrelated contents do not travel"
        inputs[f"{SKILL}/scripts/.env"] = b"Synthetic marker outside the payload"
        inputs[f"{SKILL}/private.txt"] = b"Not a declared supporting directory"
        for name, data in inputs.items():
            path = self.tmp / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        digests = set()
        for i, source in enumerate([self.tmp / PROFILE, self._archive(".zip", inputs),
                                    self._archive(".tar.gz", inputs)]):
            with self.subTest(source=source.name):
                inventory = self.call("hermes-inspect", source)["skills"]
                self.assertEqual([row["locator"] for row in inventory["items"]],
                                 [LOCATOR, "editorial/weekly-orders"])
                selection = self._inspect(source)
                sha = selection["sha256"]
                digests.add(sha)
                self.assertEqual(selection["skipped_entries"], 2)
                self.assertEqual({f["path"]: f["sha256"] for f in selection["files"]["items"]},
                                 {name: _sha(data) for name, data in FILES.items()})

                result = self.call("hermes-stage", source, f"chosen-{i}", "--skill", LOCATOR, sha)
                folder = Path(result["folder"])
                self.assertEqual(folder.parent, self.task)
                actual = {p.relative_to(folder / "skills" / LOCATOR).as_posix(): p.read_bytes()
                          for p in folder.rglob("*") if p.is_file() and p.name != "selection.json"}
                self.assertEqual(actual, FILES)
                receipt = Path(result["receipt"])
                self.assertEqual(json.loads(receipt.read_text())["skills"][0]["locator"], LOCATOR)
                self.assertNotIn("editorial", receipt.read_text())
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                    self.assertFalse((folder / "skills" / LOCATOR / "scripts/sum.py").stat().st_mode & 0o111)
        self.assertEqual(len(digests), 1, "repackaging does not change the chosen file bytes or paths")
        self.assertEqual((self.tmp / SKILL / "scripts/sum.py").read_bytes(), HELPER)

    def test_named_folder_keeps_companions_but_single_attachment_keeps_only_the_manifest(self):
        inbox = self.tmp / "attachments"
        inbox.mkdir()
        source = inbox / ("1" * 32 + "_SKILL.md")
        source.write_bytes(MANIFEST)
        (inbox / "SKILL.md").write_bytes(MANIFEST)
        (inbox / "templates").mkdir()
        (inbox / "templates/another-file.txt").write_bytes(b"separately named only")
        item = self._inspect(source, ".")
        self.assertEqual(item["files"]["total"], 1)
        folder = self.call("hermes-stage", source, "manifest-only", "--skill", ".", item["sha256"])["folder"]
        self.assertEqual((Path(folder) / "skills/SKILL.md").read_bytes(), MANIFEST)
        self.assertFalse((Path(folder) / "skills/templates").exists())
        item = self._inspect(inbox, ".")
        self.assertEqual(item["files"]["total"], 2)
        self.assertNotEqual(item["sha256"], self._inspect(source, ".")["sha256"])

    def test_same_length_edit_or_addition_invalidates_a_pick_before_writing(self):
        source = self.tmp / "skills-copy"
        (source / "scripts").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(MANIFEST)
        resource = source / "scripts/helper.py"
        resource.write_bytes(b"old")
        before = self._inspect(source, ".")["sha256"]
        resource.write_bytes(b"new")
        self.call("hermes-stage", source, "stale", "--skill", ".", before, error="changed since inspection")
        self.assertFalse((self.task / "stale").exists())
        fresh = self._inspect(source, ".")["sha256"]
        self.call("hermes-stage", source, "fresh", "--skill", ".", fresh)
        self.call("hermes-stage", source, "fresh", "--skill", ".", fresh, error="already exists")
        self.assertEqual((self.task / "fresh/skills/scripts/helper.py").read_bytes(), b"new")
        (source / "scripts/added.py").write_bytes(b"")
        self.call("hermes-stage", source, "stale-again", "--skill", ".", fresh,
                  error="changed since inspection")
        self.assertFalse((self.task / "stale-again").exists())

    def test_multi_pick_is_exact_and_requires_every_inspected_hash(self):
        source = self._archive(".zip", {"topic/a/SKILL.md": b"A", "topic/b/SKILL.md": b"B"})
        a, b = (self._inspect(source, f"topic/{name}")["sha256"] for name in ("a", "b"))
        self.call("hermes-stage", source, "selection", "--skill", "topic/a", a,
                  "--skill", "topic/b", a, error="changed since inspection")
        self.assertFalse((self.task / "selection").exists())
        self.call("hermes-stage", source, "selection", "--skill", "topic/a", a, "--skill", "topic/b", b)
        self.assertEqual((self.task / "selection/skills/topic/a/SKILL.md").read_bytes(), b"A")
        self.assertEqual((self.task / "selection/skills/topic/b/SKILL.md").read_bytes(), b"B")
        self.call("hermes-stage", source, "duplicate", "--skill", "topic/a", a,
                  "--skill", "topic/a", a, error="only once")
        self.call("hermes-stage", source, "inside", "--skill", "topic/a", a, cwd=self.payload,
                  error="inside the installed skill folder")
        self.assertFalse((self.payload / "inside").exists())

    def test_profile_named_skills_is_confined_to_its_own_skills_tree(self):
        inputs = {"skills/skills/reports/SKILL.md": MANIFEST,
                  "skills/skills/scripts/standalone/SKILL.md": b"A skill in a category",
                  "skills/workspace/outside/SKILL.md": b"Not inside the skill tree"}
        archive = self._archive(".tar.gz", {**inputs, "skills/SKILL.md": b"Not the root skill"})
        unpacked = self._tree("outer", inputs)
        for source in (archive, self._archive(".zip", inputs), unpacked, unpacked / "skills"):
            with self.subTest(source=source):
                result = self.call("hermes-inspect", source)
                self.assertEqual(result["skills_root"], "skills/" if source == unpacked / "skills"
                                 else "skills/skills/")
                self.assertEqual([row["locator"] for row in result["skills"]["items"]],
                                 ["reports", "scripts/standalone"])
        self.call("hermes-inspect", archive, "--skill", "workspace/outside", error="no such skill")

    def test_root_and_nested_skills_have_disjoint_picks_but_keep_resource_manifests(self):
        inputs = {
            "SKILL.md": b"Root instructions",
            "examples/sample.csv": b"example contents",
            "examples/demo/SKILL.md": b"Independent demo skill",
            "examples/demo/scripts/demo.py": HELPER,
            "examples/demo/notes/only-for-demo.md": b"Not part of examples carried by the parent",
            "references/literal/SKILL.md": b"Reference contents",
            "scripts/literal/SKILL.md": b"Script resource",
            "assets/literal/SKILL.md": b"Asset resource",
            "templates/literal/SKILL.md": b"Template resource",
            "reports/SKILL.md": b"Reports instructions",
            "reports/weekly/SKILL.md": MANIFEST,
            "reports/weekly/templates/report.txt": FILES["templates/report.txt"],
            "site-packages/not-a-skill/SKILL.md": b"Installed dependency",
            "examples/site-packages/ordinary.py": HELPER,
        }
        expected = {".": ["SKILL.md", "assets/literal/SKILL.md", "examples/sample.csv",
                         "references/literal/SKILL.md", "scripts/literal/SKILL.md", "templates/literal/SKILL.md"],
                    "examples/demo": ["SKILL.md", "scripts/demo.py"],
                    "reports": ["SKILL.md"], "reports/weekly": ["SKILL.md", "templates/report.txt"]}
        for i, source in enumerate((self._tree("exact-tree", inputs), self._archive(".zip", inputs))):
            with self.subTest(source=source):
                rows = self.call("hermes-inspect", source)["skills"]["items"]
                self.assertEqual([row["locator"] for row in rows], list(expected))
                picks = [arg for loc in expected for arg in ("--skill", loc, self._inspect(source, loc)["sha256"])]
                result = self.call("hermes-stage", source, f"overlap-{i}", *picks)
                receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
                for pick in receipt["skills"]:
                    loc = pick["locator"]
                    staged = Path(result["folder"]) / pick["folder"]
                    self.assertEqual(sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*")
                                            if p.is_file()), expected[loc])
                    for fact in pick["files"]:
                        self.assertEqual((staged / fact["path"]).read_bytes(), inputs[fact["source_member"]])

    def test_can_choose_the_last_skill_from_a_paged_inventory(self):
        inputs = {f"default/skills/team/skill-{i:02}/SKILL.md": f"instructions {i}".encode()
                  for i in range(27)}
        source = self._archive(".tar.gz", inputs)
        first = self.call("hermes-inspect", source)["skills"]
        self.assertEqual((len(first["items"]), first["total"], first["next_offset"]), (24, 27, 24))
        last = self.call("hermes-inspect", source, "--offset", first["next_offset"])["skills"]
        self.assertIsNone(last["next_offset"])
        loc = last["items"][-1]["locator"]
        self.assertEqual(loc, "team/skill-26")
        result = self.call("hermes-stage", source, "late-pick", "--skill", loc, self._inspect(source, loc)["sha256"])
        self.assertEqual((Path(result["folder"]) / "skills" / loc / "SKILL.md").read_bytes(),
                         b"instructions 26")
        self.assertEqual(len(list(Path(result["folder"]).rglob("SKILL.md"))), 1)

    def test_backup_and_wrong_profile_shape_are_refused(self):
        for suffix in (".zip", ".tar.gz"):
            with self.subTest(suffix=suffix):
                source = self._archive(suffix, {f"{SKILL}/SKILL.md": MANIFEST, f"{PROFILE}/auth.json": b"{}"})
                self.call("hermes-inspect", source, error="full or credential-bearing backup")
                self.call("hermes-evidence", source, "--member", f"{PROFILE}/workspace/suggestion.diff",
                          error="full or credential-bearing backup")
        source = self._archive(".tar.gz", {f"{SKILL}/SKILL.md": MANIFEST, "second/notes.md": b"other root"})
        self.call("hermes-inspect", source, error="one top-level folder")
        source = self._archive(".zip", {f"{SKILL}/SKILL.md": MANIFEST, "profiles/work/vault.key": b"synthetic"})
        self.call("hermes-inspect", source, error="full or credential-bearing backup")

    def test_nonportable_archive_paths_and_duplicate_entries_are_refused(self):
        source = self._archive(".zip", {"topic/my-skill/SKILL.md": MANIFEST, "./not-canonical.txt": b"X"})
        self.call("hermes-inspect", source, error="not a plain, portable relative name")
        for reserved in ("con.txt", "AUX .txt", "LPT².txt", "conin$.txt"):
            source = self._archive(".zip", {"SKILL.md": MANIFEST, f"assets/{reserved}": b"X"})
            self.call("hermes-inspect", source, error="not a plain, portable relative name")
        with warnings.catch_warnings(), zipfile.ZipFile(source, "w") as archive:
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("topic/my-skill/SKILL.md", MANIFEST)
            archive.writestr("topic/my-skill/SKILL.md", MANIFEST)
        self.call("hermes-inspect", source, error="duplicate")
        self.assertEqual(list(self.task.iterdir()), [])

    def test_zip_and_tar_do_not_read_or_restore_links(self):
        name = f"{SKILL}/references/linked.txt"
        zip_path = self._archive(".zip", {f"{SKILL}/SKILL.md": MANIFEST})
        with zipfile.ZipFile(zip_path, "a") as archive:
            link = zipfile.ZipInfo(name)
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "synthetic-target.txt")
        tar_path = self._archive(".tar.gz", {f"{SKILL}/SKILL.md": MANIFEST})
        with tarfile.open(tar_path, "w:gz") as archive:
            info = tarfile.TarInfo(f"{SKILL}/SKILL.md")
            info.size = len(MANIFEST)
            archive.addfile(info, io.BytesIO(MANIFEST))
            for kind, suffix in ((tarfile.SYMTYPE, ""), (tarfile.LNKTYPE, ".hard")):
                link = tarfile.TarInfo(name + suffix)
                link.type = kind
                link.linkname = f"{SKILL}/SKILL.md"
                archive.addfile(link)
        for i, source in enumerate((zip_path, tar_path), 1):
            chosen = self._inspect(source)
            self.assertEqual(chosen["files"]["total"], 1)
            self.assertEqual(chosen["skipped_entries"], i)
            picked = self.call("hermes-stage", source, f"picked-{i}", "--skill", LOCATOR, chosen["sha256"])
            self.assertFalse((Path(picked["folder"]) / "skills" / LOCATOR / "references").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX symlink fixture")
    def test_directory_symlinks_are_not_followed(self):
        source = self.tmp / "skill"
        (source / "references").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(MANIFEST)
        outside = self.tmp / "not-shared"
        outside.mkdir()
        (outside / "resource.txt").write_bytes(b"unshared")
        (source / "assets").symlink_to(outside, target_is_directory=True)
        (source / "references/link.txt").symlink_to(outside / "resource.txt")
        (self.tmp / "linked-root").symlink_to(source, target_is_directory=True)
        shown = self._inspect(source, ".")
        self.assertEqual(shown["files"]["total"], 1)
        self.assertEqual(shown["skipped_entries"], 2)
        self.call("hermes-inspect", self.tmp / "linked-root/SKILL.md", error="linked paths")

    def _check_unavailable_nested_skills(self, source, output):
        rows = self.call("hermes-inspect", source)["skills"]["items"]
        self.assertEqual([row["locator"] for row in rows], [LOCATOR])
        chosen = self._inspect(source)
        picked = self.call("hermes-stage", source, output, "--skill", LOCATOR, chosen["sha256"])
        staged = Path(picked["folder"]) / "skills" / LOCATOR
        expected = ["SKILL.md", "examples/sample.csv", "references/literal/SKILL.md"]
        self.assertEqual(sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*")
                                if p.is_file()), expected)
        self.assertEqual([f["path"] for f in chosen["files"]["items"]], expected)
        self.assertEqual(chosen["skipped_entries"], 4)
        for child in ("demo", "special"):
            self.call("hermes-inspect", source, "--skill", f"{LOCATOR}/examples/{child}",
                      error="no such skill")

    def _nested_skill_inputs(self):
        return {f"{SKILL}/SKILL.md": MANIFEST,
                f"{SKILL}/examples/sample.csv": b"amount\n1\n",
                f"{SKILL}/references/literal/SKILL.md": b"A parent's reference",
                f"{SKILL}/examples/demo/example.txt": b"Demo only",
                f"{SKILL}/examples/special/example.txt": b"Special only"}

    @unittest.skipUnless(os.name == "posix", "POSIX link and FIFO fixtures")
    def test_folder_boundaries_include_unavailable_manifests(self):
        root = self._tree("nested-skills", self._nested_skill_inputs())
        (root / SKILL / "examples/demo/SKILL.md").symlink_to("missing.md")
        os.mkfifo(root / SKILL / "examples/special/SKILL.md")
        self._check_unavailable_nested_skills(root / PROFILE, "folder-pick")

    def test_archive_boundaries_include_unavailable_manifests(self):
        inputs = self._nested_skill_inputs()
        zip_path = self._archive(".zip", inputs)
        with zipfile.ZipFile(zip_path, "a") as archive:
            for subdir, mode in (("demo", stat.S_IFLNK), ("special", stat.S_IFIFO)):
                marker = zipfile.ZipInfo(f"{SKILL}/examples/{subdir}/SKILL.md")
                marker.create_system = 3
                marker.external_attr = (mode | 0o600) << 16
                archive.writestr(marker, b"missing.md" if mode == stat.S_IFLNK else b"")
        tar_path = self.tmp / "nested-skills.tar.gz"
        with tarfile.open(tar_path, "w:gz") as archive:
            for name, blob in inputs.items():
                member = tarfile.TarInfo(name)
                member.size = len(blob)
                archive.addfile(member, io.BytesIO(blob))
            for subdir, kind in (("demo", tarfile.SYMTYPE), ("special", tarfile.FIFOTYPE)):
                marker = tarfile.TarInfo(f"{SKILL}/examples/{subdir}/SKILL.md")
                marker.type = kind
                if kind == tarfile.SYMTYPE:
                    marker.linkname = "missing.md"
                archive.addfile(marker)
        for label, source in (("zip-pick", zip_path), ("tar-pick", tar_path)):
            with self.subTest(source=source.name):
                self._check_unavailable_nested_skills(source, label)

    def test_archive_bound_is_enforced_before_any_stage(self):
        # An invented single unsupported-sized resource, no execution. A sparse
        # input triggers the compressed archive size guard without a big allocation.
        source = self.tmp / "large.zip"
        with source.open("wb") as stream:
            stream.truncate(64 * 1024 ** 2 + 1)
        self.call("hermes-inspect", source, error="archive exceeds")

    def test_expanded_profile_tar_is_refused_before_indexing_or_staging(self):
        limit = 8 * 1024
        source = self._archive(".tar.gz", {f"{SKILL}/SKILL.md": MANIFEST,
                                          f"{PROFILE}/workspace/notes.txt": b"sample\n" * 600})
        self.assertLess(source.stat().st_size, limit)
        # The normal reader accepts this profile and its selected file fits.
        sha = self._inspect(source)["sha256"]
        args = SimpleNamespace(command="hermes-stage", source=source, directory="refused",
                               skill=[(LOCATOR, sha)])
        spec = importlib.util.spec_from_file_location("amberkeep_hermes_limit_test", self.cli.with_name("hermes.py"))
        hermes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hermes)
        real_read = gzip.GzipFile.read
        expanded = []

        def read_bounded(stream, size=-1):
            self.assertTrue(0 <= size <= limit + 1, f"gzip requested an out-of-bound read: {size}")
            data = real_read(stream, size)
            expanded.append(len(data))
            return data

        with (mock.patch.object(hermes, "ARCHIVE_LIMIT", limit),
              mock.patch.object(gzip.GzipFile, "read", read_bounded),
              mock.patch.object(tarfile, "open", side_effect=AssertionError("TAR parsed before size refusal")),
              mock.patch.object(Path, "mkdir", side_effect=AssertionError("staging directory created before refusal")),
              self.assertRaisesRegex(ValueError, "uncompressed TAR exceeds")):
            hermes.run(args, self.task.joinpath, mock.Mock())
        self.assertEqual(sum(expanded), limit + 1)
        self.assertEqual(list(self.task.iterdir()), [])

    def test_evidence_is_returned_exactly_and_never_applied(self):
        ledger = (json.dumps({"id": "old", "actor": "agent", "before": [], "after": [
            {"path": "/invented/profile/skills/commerce/weekly-orders/SKILL.md", "sha256": _sha(MANIFEST)}]}) + "\n")
        other = f"{PROFILE}/skills/editorial/word-choice/SKILL.md"
        payload = {"action": "batch", "operations": [
            {"action": "patch", "name": "weekly-orders", "file_path": "scripts/sum.py",
             "old_string": HELPER.decode(), "new_string": "# Proposed replacement only\n"},
            {"action": "patch", "name": "word-choice",
             "content": "---\nname: word-choice\ndescription: Choose words.\n---\nProposed instructions.\n"},
            {"action": "write_file", "name": "weekly-orders", "file_path": "references/week.md",
             "file_content": "A week"}]}
        pending = json.dumps({"subsystem": "skills", "action": "batch", "origin": "background_review",
                              "payload": payload}, indent=2) + "\n"
        diff = "--- old\n+++ new\n@@ -1 +1 @@\n-old text\n+new text\n"
        blob = b"Earlier text\n"
        evidence = {
            f"{PROFILE}/skills/.curator_ledger.jsonl": ("recorded_mutations", ledger),
            f"{PROFILE}/pending/skills/ab12.json": ("pending_proposal", pending),
            f"{PROFILE}/workspace/run/skill.diff": ("change_artifact", diff),
            f"{PROFILE}/.curator_backups/blobs/{_sha(blob)}": ("historical_blob", blob.decode()),
        }
        source = self._archive(".tar.gz", {f"{SKILL}/SKILL.md": MANIFEST, f"{SKILL}/scripts/sum.py": HELPER,
                                           other: b"Original second skill", **{
            name: text.encode() for name, (_, text) in evidence.items()}})
        original = _sha(source.read_bytes())
        for name, (kind, text) in evidence.items():
            with self.subTest(name=name):
                page = self.call("hermes-evidence", source, "--member", name, "--length", 11)
                rest = self.call("hermes-evidence", source, "--member", name, "--offset", page["next_offset"])
                self.assertEqual(page["kind"], kind)
                self.assertEqual(page["text"] + rest["text"], text)
                self.assertEqual(page["sha256"], _sha(text.encode()))
        self.assertEqual(_sha(source.read_bytes()), original)
        self.assertEqual({row["path"]: row["sha256"] for row in self._inspect(source)["files"]["items"]},
                         {"SKILL.md": _sha(MANIFEST), "scripts/sum.py": _sha(HELPER)})
        self.assertEqual(self._inspect(source, "editorial/word-choice")["files"]["items"][0]["sha256"],
                         _sha(b"Original second skill"))
        self.assertEqual(list(self.task.iterdir()), [])

    def test_evidence_only_export_lists_names_and_reads_a_chosen_create(self):
        proposals = {f"default/pending/skills/{i:08}.json": json.dumps({"subsystem": "skills",
                     "payload": {"action": "create", "name": f"example-{i}",
                                 "content": MANIFEST.decode()}}).encode() for i in range(26)}
        inputs = {**proposals, "default/workspace/unrelated.txt": b"DO NOT SHOW",
                  "default/workspace/run/skill.diff": b"Only in an archive inventory"}
        chosen = next(reversed(proposals))
        unpacked = self._tree("evidence", inputs) / "default"
        for source in (self._archive(".tar.gz", inputs), self._archive(".zip", inputs), unpacked):
            with self.subTest(source=source):
                self.call("hermes-inspect", source, error="no regular SKILL.md")
                first = self.call("hermes-evidence", source, "--list")["members"]
                rest = self.call("hermes-evidence", source, "--list", "--offset", first["next_offset"])["members"]
                names = first["items"] + rest["items"]
                expected = (sorted(name.removeprefix("default/") for name in proposals)
                            if source == unpacked else sorted([*proposals, "default/workspace/run/skill.diff"]))
                self.assertEqual(names, expected)
                self.assertIsNone(rest["next_offset"])
                exact = chosen.removeprefix("default/") if source == unpacked else chosen
                read = self.call("hermes-evidence", source, "--member", exact)
                self.assertEqual(read["kind"], "pending_proposal")
                self.assertEqual(read["text"].encode(), proposals[chosen])

    def test_gepa_folder_lists_skill_diff_at_its_root(self):
        diff = b"--- baseline\n+++ candidate\n"
        root = self._tree("gepa", {"skill.diff": diff, "metrics.json": b"{}",
                                   "unrelated.diff": b"not a fixed GEPA name",
                                   "other/skill.diff": b"not at the named root"})
        self.assertEqual(self.call("hermes-evidence", root, "--list")["members"]["items"],
                         ["metrics.json", "skill.diff"])
        evidence = self.call("hermes-evidence", root, "--member", "skill.diff")
        self.assertEqual((evidence["kind"], evidence["text"].encode()), ("change_artifact", diff))

    def test_known_secret_names_arent_staged_or_read_even_with_an_attachment_prefix(self):
        prefix = "b" * 32 + "_"
        protected = ("id_rsa", "report.env", "credentials.json", prefix + "service-account.json",
                     prefix + "_.env.local")
        plausible = b'{"subsystem":"skills","payload":{"action":"create"}}'
        inputs = {f"{SKILL}/SKILL.md": MANIFEST,
                  **{f"{SKILL}/assets/{name}": plausible for name in protected},
                  f"{PROFILE}/pending/skills/{prefix}credentials.json": plausible}
        for i, source in enumerate((self._archive(".tar.gz", inputs), self._archive(".zip", inputs),
                                    self._tree("credential-fixture", inputs) / PROFILE)):
            with self.subTest(source=source):
                skill = self._inspect(source)
                self.assertEqual(skill["files"]["total"], 1)
                self.assertEqual(skill["skipped_entries"], len(protected))
                result = self.call("hermes-stage", source, f"private-names-{i}", "--skill", LOCATOR,
                                   skill["sha256"])
                self.assertFalse((Path(result["folder"]) / "skills" / LOCATOR / "assets").exists())
                self.assertEqual(self.call("hermes-evidence", source, "--list")["members"]["items"], [])
                member = f"pending/skills/{prefix}credentials.json"
                if source.is_file():
                    member = f"{PROFILE}/{member}"
                self.call("hermes-evidence", source, "--member", member, error="credential")
        detached = self.tmp / (prefix + "service-account.json")
        detached.write_bytes(plausible)
        self.call("hermes-evidence", detached, error="credential")

    def test_snapshot_is_not_a_payload_and_wrong_blob_hash_refuses(self):
        snapshot = self.tmp / "skills.json"
        snapshot.write_text(json.dumps({"hermes_version": "0.1.0", "skills": [{"name": "weekly"}], "taps": []}))
        self.assertEqual(self.call("hermes-evidence", snapshot)["kind"], "skills_snapshot_no_payload")
        self.call("hermes-inspect", snapshot, error="JSON is not a skill payload")
        addr = self.tmp / ("0" * 64)
        addr.write_bytes(b"not that hash")
        self.call("hermes-evidence", addr, error="do not match the hash")


if __name__ == "__main__":
    unittest.main()
