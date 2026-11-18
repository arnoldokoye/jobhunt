"""Render checked resume text locally as Markdown, HTML, PDF and optional LaTeX."""

from html import escape
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import Error, sync_playwright
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .source import ENTRY_DATE, ENTRY_LOCATION, split_entry_date


_FILENAMES = {
    "markdown": "tailored_resume.md",
    "html": "tailored_resume.html",
    "report": "tailor_report.md",
    "tex": "tailored_resume.tex",
    "pdf": "tailored_resume.pdf",
}
_TEX_ESCAPE = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "%": r"\%", "$": r"\$",
    "&": r"\&", "#": r"\#", "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}",
}


def _md(text):
    text = re.sub(r"([\\`*_\[\]|<>])", r"\\\1", text)
    text = re.sub(r"^([#=+-])(?=\s|[#=+-])", r"\\\1", text)
    return re.sub(r"^(\d+)([.)])(?=\s)", r"\1\\\2", text)


def _tex(text):
    return "".join(_TEX_ESCAPE.get(char, char) for char in text)


def _resume_lines(resume):
    yield "name", resume.name
    for contact in resume.contact:
        yield "text", contact
    for section in resume.sections:
        yield "section", section.heading
        for block in section.blocks:
            if isinstance(block, str):
                yield ("entry", block[4:]) if block.startswith("### ") else ("text", block)
            else:
                for bullet in block:
                    yield "bullet", bullet


def _markdown(resume):
    lines = []
    for kind, value in _resume_lines(resume):
        if kind == "bullet":
            lines.append(f"- [{value.id}] {_md(value.text)}")
        else:
            prefix = {"name": "# ", "section": "\n## ", "entry": "\n### ", "text": "\n"}[kind]
            lines.append(prefix + _md(value))
    return "\n".join(lines) + "\n"


def _layout_lines(resume):
    """Reassemble the title/date and organization/location rows saved by import."""
    lines = list(_resume_lines(resume))
    index = 0
    while index < len(lines):
        kind, value = lines[index]
        index += 1
        if kind != "entry":
            yield kind, value.text if kind == "bullet" else value, ""
            continue
        title, dates = split_entry_date(value)
        if not dates and index < len(lines):
            next_kind, next_value = lines[index]
            if next_kind == "text" and ENTRY_DATE.fullmatch(next_value):
                dates = next_value
                index += 1
        yield "entry", title, dates
        if index < len(lines) and lines[index][0] == "text" and ENTRY_LOCATION.fullmatch(lines[index][1]):
            yield "detail", "", lines[index][1]
            index += 1
        elif index + 1 < len(lines) and lines[index][0] == lines[index + 1][0] == "text":
            location = lines[index + 1][1]
            if ENTRY_LOCATION.fullmatch(location):
                yield "detail", lines[index][1], location
                index += 2


def _html(resume):
    header = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tailored resume</title>
<style>
@page { size: Letter; margin: 0.5in; }
body {
  font: 10.5pt/1.18 Arial, sans-serif;
  max-width: 7.5in;
  margin: 0.5in auto;
  padding: 0 0.25in;
  color: #111;
  --section-gap: 6pt;
  --entry-gap: 3pt;
  --bullet-gap: 0.75pt;
}
body.dense {
  font-size: 10pt;
  line-height: 1.10;
  --section-gap: 4pt;
  --entry-gap: 2pt;
  --bullet-gap: 0pt;
}
h1, h2, h3, p, ul { margin: 0; }
h1, h2, h3, p.detail { break-after: avoid; }
h1 { font-size: 19pt; line-height: 1.10; margin-bottom: 2pt; }
h2 {
  font-size: 11pt;
  margin-top: var(--section-gap);
  margin-bottom: 1pt;
  border-bottom: 0.5pt solid currentColor;
}
h3 { font-size: inherit; margin-top: var(--entry-gap); }
.entry, .detail { display: flex; justify-content: space-between; gap: 0.75em; }
.left { min-width: 0; overflow-wrap: anywhere; }
.right { flex-shrink: 0; margin-left: auto; white-space: nowrap; font-weight: normal; }
ul { padding-left: 1.15em; }
li { break-inside: avoid; margin-bottom: var(--bullet-gap); }
p, li { overflow-wrap: anywhere; }
@media print { body { margin: 0; padding: 0; max-width: none; } }
</style>
</head>
<body>
"""
    lines = [header]
    in_list = False
    for kind, value, right in _layout_lines(resume):
        if in_list and kind != "bullet":
            lines.append("</ul>")
        elif not in_list and kind == "bullet":
            lines.append("<ul>")
        in_list = kind == "bullet"
        tag = {"name": "h1", "section": "h2", "entry": "h3", "detail": "p", "text": "p", "bullet": "li"}[kind]
        if kind in {"entry", "detail"}:
            row = f'<span class="left">{escape(value)}</span>'
            if right:
                row += f'<span class="right">{escape(right)}</span>'
            lines.append(f'<{tag} class="{kind}">{row}</{tag}>')
        else:
            lines.append(f"<{tag}>{escape(value)}</{tag}>")
    if in_list:
        lines.append("</ul>")
    return "\n".join([*lines, "</body>", "</html>", ""])


def _latex(resume, *, dense=False):
    body_size = "10" if dense else "10.5"
    leading = "11" if dense else "12.39"
    section_gap = "4" if dense else "6"
    entry_gap = "2" if dense else "3"
    bullet_gap = "0" if dense else "0.75"
    lines = [
        r"\documentclass[10pt,letterpaper]{article}",
        r"\usepackage[margin=0.5in]{geometry}",
        r"\usepackage{tabularx}",
        r"\setlength{\parindent}{0pt}",
        r"\pagestyle{empty}",
        r"\begin{document}",
        rf"\fontsize{{{body_size}}}{{{leading}}}\selectfont",
    ]
    in_list = False
    for kind, value, right in _layout_lines(resume):
        if in_list and kind != "bullet":
            lines.append(r"\end{list}")
        elif not in_list and kind == "bullet":
            lines.append(
                r"\begin{list}{\textbullet}{\setlength{\leftmargin}{1.15em}"
                r"\setlength{\topsep}{0pt}\setlength{\partopsep}{0pt}"
                rf"\setlength{{\itemsep}}{{{bullet_gap}pt}}\setlength{{\parsep}}{{0pt}}}}"
            )
        in_list = kind == "bullet"
        text = _tex(value)
        if kind in {"entry", "detail"}:
            if kind == "entry":
                text = rf"\textbf{{{text}}}"
                lines.append(rf"\vspace{{{entry_gap}pt}}")
            lines.append(
                r"\begin{tabularx}{\linewidth}{@{}Xr@{}}"
                + f"{text} & {_tex(right)}"
                + r"\end{tabularx}\par\nopagebreak"
            )
        elif kind == "section":
            lines.append(rf"\vspace{{{section_gap}pt}}{{\bfseries {text}}}\par\nopagebreak\hrule\nopagebreak")
        else:
            template = {"name": r"{\LARGE\bfseries %s}\par", "text": r"%s\par", "bullet": r"\item {}%s"}[kind]
            lines.append(template % text)
    if in_list:
        lines.append(r"\end{list}")
    return "\n".join([*lines, r"\end{document}", ""])


def _report(source, current, keywords, warnings, rejections, drop_candidates):
    lines = [
        "# Tailoring report", "", "## Posting keywords", "",
        "| Keyword | Status | Source bullet IDs |", "| --- | --- | --- |",
    ]
    for item in keywords:
        ids = ", ".join(item["source_ids"]) or "—"
        lines.append(f'| {_md(item["keyword"])} | {item["status"]} | {_md(ids)} |')
    if not keywords:
        lines.append("| — | No keywords extracted from the saved posting | — |")
    lines.extend(["", "## Bullet changes (old → new)", ""])
    after = {
        bullet.id: bullet.text
        for section in current.sections for block in section.blocks if isinstance(block, list)
        for bullet in block
    }
    for section in source.sections:
        for block in section.blocks:
            if not isinstance(block, list):
                continue
            for bullet in block:
                new = _md(after[bullet.id]) if bullet.id in after else "*Dropped*"
                lines.append(f"- [{bullet.id}] {_md(bullet.text)} → {new}")
    if warnings:
        lines.extend(["", "## Warnings", "", *(f"- {_md(warning)}" for warning in warnings)])
    if drop_candidates:
        lines.extend(["", "## Lowest-relevance bullets to consider dropping", ""])
        lines.extend(f"- [{bullet.id}] {_md(bullet.text)}" for bullet in drop_candidates)
    lines.extend(["", "## Rejected edits", ""])
    if rejections:
        lines.extend(f"- {_md(item)}" for item in rejections)
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def _compile_latex(binary, staged, tex_path, pdf_path):
    try:
        subprocess.run(
            [os.path.abspath(binary), "-X", "compile", "--only-cached", "--untrusted", tex_path.name],
            cwd=staged, capture_output=True, timeout=30, check=True,
        )
        return len(PdfReader(pdf_path).pages)
    except (OSError, PdfReadError, subprocess.SubprocessError):
        return 0


def _render_pdf(html, dense_html, path):
    try:
        with sync_playwright() as playwright:
            args = ["--single-process", "--disable-gpu", "--in-process-gpu"] if sys.platform == "darwin" else []
            browser = playwright.chromium.launch(headless=True, args=args, timeout=10_000)
            try:
                context = browser.new_context(offline=True, java_script_enabled=False, service_workers="block")
                page = context.new_page()
                for dense, markup in ((False, html), (True, dense_html)):
                    page.set_content(markup, timeout=10_000)
                    contents = page.pdf(prefer_css_page_size=True)
                    pages = len(PdfReader(BytesIO(contents)).pages)
                    if pages == 1:
                        break
            finally:
                browser.close()
        path.write_bytes(contents)
        return pages, dense
    except (Error, OSError, PdfReadError):
        return 0, False


def _publish(staging, paths, available):
    # Use a short cross-process lock while updating a shared output directory.
    # Preparing artifacts (including TeX compilation) can happen concurrently.
    lock = staging.parent / ".tailor-publish"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ValueError("Another tailoring result is being written to this output directory") from exc
    backups = {}
    published = []
    try:
        if any(path.is_dir() for path in paths.values()):
            raise ValueError("A tailoring output filename is already a directory")
        for kind, path in paths.items():
            if path.exists() or path.is_symlink():
                backups[kind] = path.replace(staging / f".prior-{path.name}")
        for kind in available:
            artifact = staging / _FILENAMES[kind]
            artifact.replace(paths[kind])
            published.append(kind)
    except OSError:
        for kind in published:
            paths[kind].unlink()
        for kind, backup in backups.items():
            backup.replace(paths[kind])
        raise
    finally:
        lock.rmdir()


def write_outputs(source_path, output_dir, source, current, keywords, warnings, rejections, drop_candidates):
    output_dir = output_dir.expanduser().resolve()
    paths = {kind: output_dir / filename for kind, filename in _FILENAMES.items()}
    if any(path.resolve() == source_path.resolve() for path in paths.values()):
        raise ValueError("Choose an output directory that keeps the source resume separate")
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = dict.fromkeys(paths)
    with TemporaryDirectory(prefix=".tailor-", dir=output_dir) as directory:
        staging = Path(directory)
        files = {
            "markdown": _markdown(current),
            "html": _html(current),
        }
        available = [*files, "report"]
        pdf = staging / _FILENAMES["pdf"]
        dense_html = files["html"].replace("<body>", '<body class="dense">', 1)
        pages, dense = _render_pdf(files["html"], dense_html, pdf)
        if binary := shutil.which("tectonic"):
            tex = staging / _FILENAMES["tex"]
            tex.write_text(_latex(current, dense=dense), encoding="utf-8")
            available.append("tex")
            if not pages:
                pages = _compile_latex(binary, staging, tex, pdf)
                if pages > 1:
                    # Keep the readable first pass if the denser compilation fails.
                    retry = staging / "dense"
                    retry.mkdir()
                    retry_tex, retry_pdf = retry / tex.name, retry / pdf.name
                    retry_tex.write_text(_latex(current, dense=True), encoding="utf-8")
                    if retry_pages := _compile_latex(binary, retry, retry_tex, retry_pdf):
                        retry_pdf.replace(pdf)
                        retry_tex.replace(tex)
                        pages = retry_pages
                        dense = True
                if not pages:
                    warnings.append("Tectonic could not compile offline.")
        if dense:
            files["html"] = dense_html
        if pages:
            available.append("pdf")
            if pages > 1:
                warnings.append(f"The resume does not fit on one page ({pages} pages). Review the content before uploading.")
        else:
            warnings.append("PDF generation was unavailable. Open the HTML draft to review your resume.")
        files["report"] = _report(
            source, current, keywords, warnings, rejections, drop_candidates if pages > 1 else [],
        )
        for kind, contents in files.items():
            (staging / _FILENAMES[kind]).write_text(contents, encoding="utf-8")
        for kind in available:
            artifact = staging / _FILENAMES[kind]
            artifact.chmod(0o600)
        _publish(staging, paths, available)
        for kind in available:
            result[kind] = str(paths[kind])
    return {**result, "warnings": warnings, "keywords": keywords}
