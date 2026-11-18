"""Render the first page of a local tailored resume PDF for visual review."""

import argparse
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path, help="path to the tailored resume PDF")
    parser.add_argument("-o", "--output", type=Path, help="PNG path (defaults to <pdf-stem>-page-1.png)")
    args = parser.parse_args()

    pdf = args.pdf.expanduser().absolute()
    output = (args.output or pdf.with_name(f"{pdf.stem}-page-1.png")).expanduser().absolute()
    if not pdf.is_file():
        parser.error(f"PDF file not found: {pdf}")
    if output.suffix.lower() != ".png" or output.resolve() == pdf.resolve():
        parser.error("Choose a separate .png output file.")
    if not (renderer := shutil.which("pdftoppm")):
        parser.error("Install Poppler to provide pdftoppm, then run this command again.")

    try:
        result = subprocess.run(
            [renderer, "-f", "1", "-l", "1", "-singlefile", "-png", str(pdf)],
            capture_output=True,
            timeout=30,
            check=True,
        )
        if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            parser.error("Poppler did not return a PNG for page 1.")
        with TemporaryDirectory(prefix=".render-check-", dir=output.parent) as temp:
            staged = Path(temp) / "page-1.png"
            staged.touch(mode=0o600)
            staged.write_bytes(result.stdout)
            staged.replace(output)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        parser.error(f"Could not render page 1 (Poppler exited with {exc.returncode}). {detail}")
    except subprocess.TimeoutExpired:
        parser.error("Poppler timed out while rendering page 1.")
    except OSError as exc:
        parser.error(f"Could not create the preview: {exc}")
    print(output)


if __name__ == "__main__":
    main()
