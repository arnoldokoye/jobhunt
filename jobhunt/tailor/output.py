"""Render checked resume text locally as Markdown, HTML, PDF and optional LaTeX."""

from html import escape
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import Error, sync_playwright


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
    text = escape(text, quote=False)
    text = re.sub(r"([\\`*_\[\]|])", r"\\\1", text)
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
                yield ("subheading", block[4:]) if block.startswith("### ") else ("text", block)
            else:
                for bullet in block:
                    yield "bullet", f"[{bullet.id}] {bullet.text}"


def _markdown(resume):
    lines = []
    for kind, text in _resume_lines(resume):
        if kind == "bullet":
            citation, _, claim = text.partition(" ")
            lines.append(f"- {citation} {_md(claim)}")
        else:
            prefix = {"name": "# ", "section": "\n## ", "subheading": "\n### ", "text": "\n"}[kind]
            lines.append(prefix + _md(text))
    return "\n".join(lines) + "\n"


def _html(resume):
    header = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tailored resume</title>
<style>
body { font: 1rem/1.45 system-ui, sans-serif; max-width: 47em; margin: 2rem auto; padding: 0 1rem; }
h1, h2, h3 { line-height: 1.2; margin-bottom: .4em; break-after: avoid; }
p, ul { margin-top: .4em; margin-bottom: .5em; }
li { break-inside: avoid; }
@media print { body { margin: 0; padding: 0; font-size: 10.5pt; } }
</style>
</head>
<body>
"""
    lines = [header]
    in_list = False
    for kind, text in _resume_lines(resume):
        if in_list and kind != "bullet":
            lines.append("</ul>")
        elif not in_list and kind == "bullet":
            lines.append("<ul>")
        in_list = kind == "bullet"
        tag = {"name": "h1", "section": "h2", "subheading": "h3", "text": "p", "bullet": "li"}[kind]
        lines.append(f"<{tag}>{escape(text)}</{tag}>")
    if in_list:
        lines.append("</ul>")
    return "\n".join([*lines, "</body>", "</html>", ""])


def _latex(resume):
    lines = [
        r"\documentclass[10pt]{article}",
        r"\usepackage[margin=0.75in]{geometry}",
        r"\pagestyle{empty}",
        r"\begin{document}",
    ]
    in_list = False
    for kind, text in _resume_lines(resume):
        if in_list and kind != "bullet":
            lines.append(r"\end{itemize}")
        elif not in_list and kind == "bullet":
            lines.append(r"\begin{itemize}")
        in_list = kind == "bullet"
        template = {
            "name": r"{\LARGE\bfseries %s}\par",
            "section": r"\section*{%s}",
            "subheading": r"\subsection*{%s}",
            "text": r"%s\par",
            "bullet": r"\item {}%s",
        }[kind]
        lines.append(template % _tex(text))
    if in_list:
        lines.append(r"\end{itemize}")
    return "\n".join([*lines, r"\end{document}", ""])


def _report(source, current, keywords, warnings, rejections):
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
        with pdf_path.open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except (OSError, subprocess.SubprocessError):
        return False


def _render_pdf(html, path):
    try:
        with sync_playwright() as playwright:
            args = ["--single-process", "--disable-gpu", "--in-process-gpu"] if sys.platform == "darwin" else []
            browser = playwright.chromium.launch(headless=True, args=args, timeout=10_000)
            try:
                context = browser.new_context(offline=True, java_script_enabled=False, service_workers="block")
                page = context.new_page()
                page.set_content(html, timeout=10_000)
                contents = page.pdf(
                    format="Letter",
                    margin={side: "0.65in" for side in ("top", "right", "bottom", "left")},
                )
            finally:
                browser.close()
        if contents.startswith(b"%PDF-"):
            path.write_bytes(contents)
            return True
    except (Error, OSError):
        pass
    return False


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


def write_outputs(source_path, output_dir, source, current, keywords, warnings, rejections):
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
        has_pdf = _render_pdf(files["html"], pdf)
        if binary := shutil.which("tectonic"):
            tex = staging / _FILENAMES["tex"]
            tex.write_text(_latex(current), encoding="utf-8")
            available.append("tex")
            if not has_pdf:
                has_pdf = _compile_latex(binary, staging, tex, pdf)
                if not has_pdf:
                    warnings.append("Tectonic could not compile offline.")
        if has_pdf:
            available.append("pdf")
        else:
            warnings.append("PDF generation was unavailable. Open the HTML draft to review your resume.")
        files["report"] = _report(source, current, keywords, warnings, rejections)
        for kind, contents in files.items():
            (staging / _FILENAMES[kind]).write_text(contents, encoding="utf-8")
        for kind in available:
            artifact = staging / _FILENAMES[kind]
            artifact.chmod(0o600)
        _publish(staging, paths, available)
        for kind in available:
            result[kind] = str(paths[kind])
    return {**result, "warnings": warnings, "keywords": keywords}
