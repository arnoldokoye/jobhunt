import json
from pathlib import Path
from stat import S_IMODE

import pytest
from docx import Document
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from jobhunt.cli import main
from jobhunt.service import JobHunt
from jobhunt.sources import Job
from jobhunt.tailor.source import parse_source


NAME = "Jordan Rivera"
CONTACT = "jordan.rivera@example.com"
UNSORTED = "Ask about rotating exhibits."
STUDIES = "Example State University, Class of 2028"
CLAIM = "Built a Python pipeline for 12 feeds."
LINES = (NAME, CONTACT, UNSORTED, "Education", f"- {STUDIES}", "Experience", f"- {CLAIM}")
IMPORTED = (
    f"# {NAME}\n{CONTACT}\n\n## Education\n\n- [b01] {STUDIES}\n"
    f"\n## Experience\n\n- [b02] {CLAIM}\n\n## Unsorted\n\n{UNSORTED}\n"
)


def _write_pdf(path, lines=LINES):
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }),
        }),
    })
    contents = DecodedStreamObject()
    rows = []
    for index, line in enumerate(lines):
        spans = ((48, line),) if isinstance(line, str) else line
        for x, text in spans:
            rows.append(f"1 0 0 1 {x} {744 - 16 * index} Tm <{text.encode('cp1252').hex()}> Tj")
    contents.set_data(("BT /F1 12 Tf\n" + "\n".join(rows) + "\nET\n").encode("ascii"))
    page.replace_contents(contents)
    writer.write(path)


def _write_docx(path):
    doc = Document()
    doc.add_heading(NAME, level=0)
    doc.add_paragraph(CONTACT)
    doc.add_paragraph(UNSORTED)
    doc.add_heading("Education", level=1)
    doc.add_paragraph(STUDIES, style="List Bullet")
    doc.add_heading("Experience", level=1)
    doc.add_paragraph(CLAIM, style="List Bullet")
    doc.save(path)


@pytest.fixture(params=["pdf", "docx", "txt"])
def resume_file(tmp_path, request):
    path = tmp_path / f"Jordan Rivera.{request.param}"
    if request.param == "pdf":
        _write_pdf(path)
    elif request.param == "docx":
        _write_docx(path)
    else:
        path.write_text("\n".join(LINES), encoding="utf-8")
    return path


def test_import_preview_and_confirm(resume_file, tmp_path):
    home = tmp_path / "local-home"
    app = JobHunt(home)
    before = resume_file.read_bytes()
    preview = app.import_resume(resume_file)
    assert preview == app.import_resume(resume_file)
    assert preview["status"] == "preview"
    assert preview["preview"] == IMPORTED
    assert preview["counts"] == {"sections": 2, "entries": 0, "bullets": 2, "unsorted_lines": 1}
    assert not preview["replaces_existing"]
    assert preview["warnings"] == ["Review the text under Unsorted before using this draft."]
    assert not home.exists()

    saved = app.import_resume(resume_file, confirm_token=preview["confirm_token"])
    target = Path(saved["path"])
    assert saved == {"status": "saved", "path": str(home / "resume.md")}
    assert target.read_text() == IMPORTED
    assert S_IMODE(target.stat().st_mode) == 0o600
    assert resume_file.read_bytes() == before
    assert parse_source(IMPORTED).sections[0].blocks[0][0].id == "b01"


@pytest.mark.parametrize(
    ("lines", "expected", "entries", "bullets"),
    [
        (
            (
                "Software Developer Jun 2026 – Present", "Self-employed Remote",
                "–Built a full-stack catalog with staff",
                "login and an admin area.",
                "– Added an export for 242 products and a cart with auto-",
                "mated purchase orders.",
                "Data Intern May 2026 – Aug 2026", "Example Robotics Boston, MA",
                "– Wrote purchase reports.",
            ),
            [
                "### Software Developer", "Jun 2026 – Present", "Self-employed", "Remote",
                "Built a full-stack catalog with staff login and an admin area.",
                "Added an export for 242 products and a cart with automated purchase orders.",
                "### Data Intern", "May 2026 – Aug 2026", "Example Robotics", "Boston, MA",
                "Wrote purchase reports.",
            ],
            2, 4,
        ),
        (
            ("• Built an index in Type-", "Script and checked all 12 records.", "•Verified the export."),
            ["Built an index in TypeScript and checked all 12 records.", "Verified the export."],
            0, 3,
        ),
        (
            ("- Built an index.", "-Checked all 12 records."),
            ["Built an index.", "Checked all 12 records."],
            0, 3,
        ),
        (
            (
                ((48, "Data Intern"), (392, "May 2026 – Aug 2026")),
                ((48, "Example Robotics"), (420, "New York, NY")),
                "- Built an index.",
                ((48, "Student Researcher"), (412, "Expected Dec 2027")),
                "- Published a catalog.",
            ),
            [
                "### Data Intern", "May 2026 – Aug 2026", "Example Robotics", "New York, NY",
                "Built an index.", "### Student Researcher", "Expected Dec 2027", "Published a catalog.",
            ],
            2, 3,
        ),
    ],
    ids=["jakes-en-dash", "round-bullet", "hyphen", "two-column-entry"],
)
def test_pdf_layouts_keep_words_and_entry_context(tmp_path, lines, expected, entries, bullets):
    path = tmp_path / "Jordan Rivera.pdf"
    _write_pdf(path, (NAME, CONTACT, "Education", f"- {STUDIES}", "Experience", *lines))
    preview = JobHunt(tmp_path).import_resume(path)
    assert preview["counts"] == {
        "sections": 2, "entries": entries, "bullets": bullets, "unsorted_lines": 0,
    }
    assert preview["warnings"] == []
    resume = parse_source(preview["preview"])
    assert resume.name == NAME
    assert resume.contact == [CONTACT]
    assert [section.heading for section in resume.sections] == ["Education", "Experience"]
    assert [bullet.text for block in resume.sections[0].blocks for bullet in block] == [STUDIES]
    assert [
        text
        for block in resume.sections[1].blocks
        for text in ([block] if isinstance(block, str) else [bullet.text for bullet in block])
    ] == expected


def test_word_list_wrap_stays_within_list_paragraph(tmp_path):
    doc = Document()
    doc.add_heading(NAME, level=0)
    doc.add_paragraph(CONTACT)
    doc.add_heading("Education", level=1)
    doc.add_paragraph(STUDIES)
    doc.add_heading("Experience", level=1)
    doc.add_paragraph("Built a Python pipe-\nline for 12 feeds.", style="List Bullet")
    doc.add_paragraph("Notes for the archive.")
    doc.add_paragraph("Verified the export.", style="List Bullet")
    path = tmp_path / "Jordan Rivera.docx"
    doc.save(path)

    preview = JobHunt(tmp_path).import_resume(path)
    assert preview["counts"] == {"sections": 2, "entries": 0, "bullets": 2, "unsorted_lines": 0}
    assert preview["warnings"] == ["The Education section has body text but no labeled bullets."]
    first, plain, second = parse_source(preview["preview"]).sections[1].blocks
    assert [bullet.text for bullet in first] == [CLAIM]
    assert plain == "Notes for the archive."
    assert [bullet.text for bullet in second] == ["Verified the export."]


def test_all_markers_skills_and_block_boundaries(tmp_path):
    markers = ("•", "●", "▪", "◦", "○", "■", "–", "—", "-", "*", "·", "➢", "►", "1.", "1)")
    claims = [f"Reviewed batch {i}." for i in range(len(markers) * 2)]
    marked = [
        marker + space + claim
        for (marker, space), claim in zip(
            ((marker, space) for marker in markers for space in ("", " ")), claims, strict=True
        )
    ]
    path = tmp_path / "Jordan Rivera.txt"
    path.write_text(
        "\n".join((
            NAME, CONTACT, "Education", "Example State University",
            "Experience", *marked, "", "Reference text.",
            "Technical Skills", "Languages: Python, SQL,", "TypeScript",
            "Tools: Git, SQLite, Astro", "Activities",
        )),
        encoding="utf-8",
    )
    preview = JobHunt(tmp_path).import_resume(path)
    assert preview["counts"] == {"sections": 4, "entries": 0, "bullets": 32, "unsorted_lines": 0}
    assert preview["warnings"] == ["The Education section has body text but no labeled bullets."]
    _, experience, skills, _ = parse_source(preview["preview"]).sections
    bullets, reference = experience.blocks
    assert [bullet.text for bullet in bullets] == claims
    assert reference == "Reference text."
    assert [bullet.text for bullet in skills.blocks[0]] == [
        "Languages: Python, SQL, TypeScript", "Tools: Git, SQLite, Astro",
    ]


def test_cli_confirmation_is_bound_to_preview_and_previous_local_resume(tmp_path, capsys):
    source = tmp_path / "resume.txt"
    source.write_text("\n".join(LINES), encoding="utf-8")
    target = tmp_path / "resume.md"
    target.write_text("existing draft", encoding="utf-8")
    args = ["--home", str(tmp_path), "import-resume", str(source)]
    assert main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["replaces_existing"]
    assert target.read_text() == "existing draft"

    target.write_text("existing draft with new edits", encoding="utf-8")
    assert main([*args, "--confirm-token", preview["confirm_token"]]) == 1
    assert "Preview the import again" in capsys.readouterr().err
    assert target.read_text() == "existing draft with new edits"

    assert main(args) == 0
    updated = json.loads(capsys.readouterr().out)
    assert main([*args, "--confirm-token", updated["confirm_token"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "saved"
    assert target.read_text() == IMPORTED


def test_image_only_pdf_does_not_create_resume(tmp_path):
    path = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(path)
    with pytest.raises(ValueError, match="No text could be extracted"):
        JobHunt(tmp_path).import_resume(path)
    assert not (tmp_path / "resume.md").exists()


def test_imported_resume_tailors_to_local_chromium_pdf(tmp_path, monkeypatch):
    from jobhunt.tailor import output

    monkeypatch.setattr(output.shutil, "which", lambda binary: None)
    path = tmp_path / "Jordan Rivera.txt"
    path.write_text("\n".join(LINES), encoding="utf-8")
    app = JobHunt(tmp_path / "home")
    app.init()
    app.store.save_jobs([Job(
        "synthetic", "greenhouse", "Example Robotics", "Data Intern", "Remote",
        "https://example.com/jobs/synthetic", "Experience with Python.",
    )])
    preview = app.import_resume(path)
    app.import_resume(path, confirm_token=preview["confirm_token"])
    result = app.tailor_resume("synthetic")
    assert result["pdf"], result["warnings"]
    assert Path(result["html"]).is_file()
    text = "\n".join(page.extract_text() for page in PdfReader(result["pdf"]).pages)
    assert NAME in text and STUDIES in text and CLAIM in text
