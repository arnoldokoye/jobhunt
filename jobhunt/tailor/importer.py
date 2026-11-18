"""Convert locally extracted resume text to the checked Markdown source format."""

import hashlib
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from jobhunt.untrusted import clean_text

from .source import BULLET, has_contact, parse_source


_SECTIONS = {
    "academic background", "activities", "additional information", "awards",
    "awards and honors", "certifications", "coursework", "education",
    "education and training", "employment", "employment history", "experience",
    "honors", "honors and awards", "interests", "languages", "leadership",
    "leadership experience", "licenses and certifications", "objective",
    "personal projects", "professional experience", "professional summary",
    "profile", "projects", "publications", "references", "relevant coursework",
    "relevant experience", "research", "research experience", "skills", "summary",
    "technical skills", "training", "unsorted", "volunteer experience",
    "volunteering", "work experience", "work history",
}
_LIST = re.compile(r"(?:[•●▪◦○■–—*·➢►‣∙\uf0b7-]|\+\s|\d+(?:\.(?!\d)|\)))\s*(?=\S)")
_LINK = re.compile(r"(?:https?://|www\.|(?:linkedin|github)\.com/)", re.I)
_NAME_WORD = re.compile(r"[^\W\d_]+(?:['’.-][^\W\d_]+)*\.?", re.UNICODE)
_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
_DATE = rf"(?:{_MONTH}\s+)?\d{{4}}"
_DATE_END = re.compile(rf"\s+(Expected\s+{_DATE}|{_DATE}\s*[-–—]\s*(?:{_DATE}|Present))$", re.I)
_CITY_WORD = r"[^\W\d_]+(?:['’.-][^\W\d_]+)*\.?"
_CITY = rf"{_CITY_WORD}(?: +{_CITY_WORD})*,\s+[A-Z]{{2}}"
_ALIGNED_LOCATION = re.compile(rf"(?: {{2,}}|\t+)({_CITY}|Remote)$")
_LOCATION_END = re.compile(rf"\s+({_CITY_WORD},\s+[A-Z]{{2}}|Remote)$")
_SKILL_LABEL = re.compile(r"[^:]+:\s+\S")


def _entry_end(line):
    """Use the column gap for locations when available."""
    if match := _DATE_END.search(line):
        return line[:match.start()].rstrip(), match[1], True
    if match := _ALIGNED_LOCATION.search(line) or _LOCATION_END.search(line):
        return line[:match.start()].rstrip(), match[1], False
    return None


def _join_bullet(text, line):
    if text.endswith("\u00ad") or (
        len(text) >= 2 and text.endswith("-") and text[-2].isalpha() and line[0].isalpha()
    ):
        return text[:-1] + line
    return text + " " + line


def _clean_line(raw):
    raw = raw.rstrip()
    # Retain only a terminal soft hyphen long enough to recognize a wrapped word.
    return clean_text(raw).strip() + ("\u00ad" if raw.endswith("\u00ad") else "")


def _pdf_lines(path):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError("Unlock the PDF locally before importing it.")
        for page in reader.pages:
            plain = page.extract_text()
            layout = page.extract_text(extraction_mode="layout")
            # Keep column gaps and vertical breaks when layout mode preserves reading order.
            text = layout if layout.split() == plain.split() else plain
            for line in text.splitlines():
                yield "", line
            yield "", ""
    except PdfReadError as exc:
        raise ValueError("Could not read the PDF. Try a new export or use a DOCX or text copy.") from exc


def _word_lines(path):
    from docx import Document
    from docx.opc.exceptions import PackageNotFoundError
    from docx.text.paragraph import Paragraph
    from lxml.etree import XMLSyntaxError

    def lines(container):
        for block in container.iter_inner_content():
            if isinstance(block, Paragraph):
                style = (block.style.name or "").casefold()
                kind = ""
                if style == "title":
                    kind = "title"
                elif style == "heading 1":
                    kind = "heading"
                elif style.startswith("heading"):
                    kind = "subheading"
                elif style.startswith(("list bullet", "list number")) or block._p.xpath("./w:pPr/w:numPr"):
                    kind = "bullet"
                for index, line in enumerate(block.text.splitlines()):
                    yield kind if index == 0 else "", line
                yield "paragraph", ""
            else:
                seen = set()
                for row in block.rows:
                    for cell in row.cells:
                        if cell._tc not in seen:
                            seen.add(cell._tc)
                            yield from lines(cell)

    try:
        document = Document(path)
        for section in document.sections:
            if not section.header.is_linked_to_previous:
                yield from lines(section.header)
        yield from lines(document)
        for section in document.sections:
            if not section.footer.is_linked_to_previous:
                for _, text in lines(section.footer):
                    yield "footer", text
    except (PackageNotFoundError, BadZipFile, XMLSyntaxError, KeyError) as exc:
        raise ValueError("Could not read the DOCX. Try a new export or use a PDF or text copy.") from exc


def _extract(path):
    if path.suffix.lower() == ".pdf":
        yield from _pdf_lines(path)
    elif path.suffix.lower() == ".docx":
        yield from _word_lines(path)
    elif path.suffix.lower() == ".txt":
        try:
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                yield "", line
        except UnicodeDecodeError as exc:
            raise ValueError("Save the text file as UTF-8 before importing it.") from exc
    else:
        raise ValueError("Choose a PDF, DOCX or TXT resume.")


def _section(kind, text):
    heading = text[3:].strip() if text.startswith("## ") else text
    if text.startswith("### ") or kind in {"bullet", "footer"}:
        return None
    candidate = heading.rstrip(":").strip()
    if candidate.casefold() in _SECTIONS or text.startswith("## ") or kind == "heading":
        return candidate or None
    return None


def _name(kind, text):
    if (
        _section(kind, text) or has_contact([text])
        or text.casefold() in {"curriculum vitae", "resume", "résumé"}
    ):
        return None
    if kind == "title" or text.startswith("# "):
        return text.removeprefix("# ").strip()
    words = text.split()
    if 2 <= len(words) <= 6 and all(_NAME_WORD.fullmatch(word) for word in words):
        return text
    return None


def _format_resume(lines):
    first = next(index for index, (_, line) in enumerate(lines) if line)
    first_kind, first_text = lines[first]
    name = _name(first_kind, first_text.removesuffix("\u00ad"))
    contacts = []
    sections = {}
    unsorted = ("Unsorted", [])
    current = None
    continuation = None
    expects_location = False
    counts = {"sections": 0, "entries": 0, "bullets": 0, "unsorted_lines": 0}
    for kind, line in lines[first + bool(name):]:
        if not line:
            continuation = None
            if kind != "paragraph":
                expects_location = False
            continue
        follows_entry = expects_location
        expects_location = False
        heading = _section(kind, line)
        if heading:
            key = heading.casefold()
            current = unsorted if key == "unsorted" else sections.setdefault(key, (heading, []))
            continuation = None
            continue
        if current is None and (has_contact([line]) or _LINK.search(line)):
            contacts.append(line.removesuffix("\u00ad"))
            continuation = None
            continue
        destination = unsorted if kind == "footer" else current or unsorted
        blocks = destination[1]
        if destination is unsorted:
            counts["unsorted_lines"] += 1
        match = _LIST.match(line)
        if kind == "bullet" or match:
            if existing := BULLET.fullmatch(line):
                line = existing[2]
            elif match:
                line = line[match.end():]
            blocks.append((True, line))
            continuation = blocks
        elif destination is not unsorted and (kind == "subheading" or line.startswith("### ")):
            title = line.removeprefix("### ")
            if entry := _entry_end(title):
                title, metadata, expects_location = entry
                blocks.extend(((False, f"### {title}"), (False, metadata)))
            else:
                blocks.append((False, f"### {title}"))
            counts["entries"] += 1
            continuation = None
        elif destination[0].casefold() in {"skills", "technical skills"} and _SKILL_LABEL.match(line):
            blocks.append((True, line))
            continuation = blocks
        elif destination is not unsorted and (entry := _entry_end(line)):
            title, metadata, has_date = entry
            if has_date or not follows_entry:
                title = f"### {title}"
                counts["entries"] += 1
            blocks.extend(((False, title), (False, metadata)))
            expects_location = has_date
            continuation = None
        elif continuation is blocks and kind != "footer" and not line.startswith("# "):
            blocks[-1] = True, _join_bullet(blocks[-1][1], line)
        else:
            blocks.append((False, line))
            continuation = None

    output = [f"# {name}", *contacts] if name else contacts[:]
    warnings = []
    counts["sections"] = len(sections)
    for heading, blocks in [*sections.values(), *([unsorted] if unsorted[1] else [])]:
        output.extend(("", f"## {heading}", ""))
        if blocks and blocks is not unsorted[1] and not any(is_bullet for is_bullet, _ in blocks):
            warnings.append(f"The {heading} section has body text but no labeled bullets.")
        for is_bullet, text in blocks:
            text = text.replace("\u00ad", "")
            if is_bullet:
                counts["bullets"] += 1
                output.append(f"- [b{counts['bullets']:02d}] {text}")
            else:
                output.append("\\" + text if text.startswith("# ") else text)
    return "\n".join(output).lstrip("\n") + "\n", counts, warnings


def _destination_token(target, preview):
    if target.is_symlink():
        raise ValueError("Move the linked resume.md before importing into the jobhunt folder.")
    prior = target.read_bytes() if target.exists() else None
    digest = hashlib.sha256()
    digest.update(os.fsencode(target))
    digest.update(b"\0")
    digest.update(hashlib.sha256(preview.encode()).digest())
    if prior is not None:
        digest.update(hashlib.sha256(prior).digest())
    return digest.hexdigest(), prior is not None


def import_resume(path, target, *, confirm_token=None):
    """Return a preview, then write it privately when its confirmation token is supplied."""
    source = Path(path).expanduser()
    lines = [(kind, _clean_line(raw)) for kind, raw in _extract(source)]
    if not any(line for _, line in lines):
        raise ValueError("No text could be extracted. Use a text-based PDF, DOCX or TXT copy.")
    preview, counts, warnings = _format_resume(lines)
    if confirm_token is None:
        token, replacing = _destination_token(target, preview)
        try:
            parse_source(preview)
        except ValueError as exc:
            warnings.insert(0, f"Before tailoring, review the draft. {exc}.")
        if counts["unsorted_lines"]:
            warnings.append("Review the text under Unsorted before using this draft.")
        return {
            "status": "preview", "path": str(target), "preview": preview,
            "confirm_token": token, "replaces_existing": replacing, "counts": counts, "warnings": warnings,
        }

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = target.parent / ".resume-import"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ValueError("Another resume import is writing to the jobhunt folder.") from exc
    try:
        token, replacing = _destination_token(target, preview)
        if token != confirm_token:
            raise ValueError("The resume preview or destination changed. Preview the import again.")
        with TemporaryDirectory(prefix=".resume-", dir=target.parent) as directory:
            draft = Path(directory) / target.name
            with open(draft, "w", encoding="utf-8", opener=_private_file) as stream:
                stream.write(preview)
            if replacing:
                draft.replace(target)
            else:
                os.link(draft, target)
    finally:
        lock.rmdir()
    return {"status": "saved", "path": str(target)}


def _private_file(path, flags):
    return os.open(path, flags, 0o600)
