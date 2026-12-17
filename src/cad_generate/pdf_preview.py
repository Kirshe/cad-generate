"""Bounded, optional Poppler previews for trusted local drawing files."""

import os
import re
import shutil
import signal
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

try:
    import resource
except ImportError:  # The MCP tools still work without the optional preview backend.
    resource = None

MAX_EDGE = 1600
MAX_PNG_BYTES = 4 * 1024**2
MAX_INFO_BYTES = 64 * 1024
WALL_SECONDS = 6
CPU_SECONDS = 3
MEMORY_BYTES = 768 * 1024**2

# Set limits in a fresh process before exec, not with preexec_fn in the threaded server.
LIMITED_EXEC = """
import os, resource, sys
for limit, value in ((resource.RLIMIT_CPU, int(sys.argv[1])),
                     (resource.RLIMIT_AS, int(sys.argv[2])),
                     (resource.RLIMIT_FSIZE, int(sys.argv[3])),
                     (resource.RLIMIT_CORE, 0)):
    soft, hard = resource.getrlimit(limit)
    value = min(v for v in (value, soft, hard) if v != resource.RLIM_INFINITY)
    resource.setrlimit(limit, (value, value))
os.execv(sys.argv[4], sys.argv[4:])
"""


class PDFPreviewError(ValueError):
    """A bounded preview or page count could not be obtained."""


@dataclass(frozen=True)
class PDFPage:
    count: int
    width: int
    height: int
    png: bytes


@dataclass(frozen=True)
class Poppler:
    info: str
    render: str

    @classmethod
    def discover(cls):
        if resource is None or not all(
            hasattr(resource, name)
            for name in ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE", "RLIMIT_CORE")
        ):
            return None
        info, render = shutil.which("pdfinfo"), shutil.which("pdftoppm")
        if not info or not render:
            return None
        return cls(os.path.abspath(info), os.path.abspath(render))

    @staticmethod
    def _run(directory, command, output_limit, *, inspect=False):
        # Regular files let RLIMIT_FSIZE bound writes before the parent reads. Raster
        # diagnostics are discarded; inspection stderr is only used to classify encryption.
        with TemporaryFile(dir=directory) as output, TemporaryFile(dir=directory) as diagnostics:
            try:
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        "-c",
                        LIMITED_EXEC,
                        str(CPU_SECONDS),
                        str(MEMORY_BYTES),
                        str(output_limit + 1),
                        *command,
                    ],
                    cwd=directory,
                    env={"LC_ALL": "C", "HOME": directory, "XDG_CACHE_HOME": directory},
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=diagnostics if inspect else subprocess.DEVNULL,
                    start_new_session=True,
                ) as process:
                    try:
                        status = process.wait(timeout=WALL_SECONDS)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        raise PDFPreviewError("PDF preview timed out") from None
            except OSError:
                raise PDFPreviewError("PDF preview could not start the Poppler renderer") from None

            output.seek(0)
            data = output.read(output_limit + 1)
            if len(data) > output_limit or status == -signal.SIGXFSZ:
                raise PDFPreviewError("PDF preview output exceeds its size limit")
            if status == -signal.SIGKILL or status == -signal.SIGXCPU:
                raise PDFPreviewError("PDF preview exceeded its process limits")
            if status != 0:
                diagnostics.seek(0)
                if inspect and b"Incorrect password" in diagnostics.read(MAX_INFO_BYTES):
                    raise PDFPreviewError("Encrypted PDFs are not supported for page previews")
                if inspect:
                    raise PDFPreviewError("Malformed or unreadable PDF (could not inspect pages)")
                raise PDFPreviewError("Could not render the PDF page within preview limits")
            return data

    def _page_count(self, directory, path):
        data = self._run(directory, [self.info, str(path)], MAX_INFO_BYTES, inspect=True)
        # pdfinfo prints user-controlled metadata first, then its own document fields.
        counts = re.findall(rb"^Pages:[ \t]+([0-9]{1,10})[ \t]*$", data, re.MULTILINE)
        encrypted = re.findall(rb"^Encrypted:[ \t]+(yes|no)\b", data, re.MULTILINE)
        if encrypted and encrypted[-1] == b"yes":
            raise PDFPreviewError("Encrypted PDFs are not supported for page previews")
        if not counts or not encrypted or not (1 <= (count := int(counts[-1])) <= 2**31 - 1):
            raise PDFPreviewError("Malformed or unreadable PDF (invalid page metadata)")
        return count

    def page_count(self, content):
        with TemporaryDirectory(prefix="cad-pdf-") as directory:
            path = Path(directory) / "drawing.pdf"
            path.write_bytes(content)
            return self._page_count(directory, path)

    def page(self, content, page):
        if type(page) is not int or page < 1:
            raise ValueError("PDF page must be a 1-based integer")
        with TemporaryDirectory(prefix="cad-pdf-") as directory:
            path = Path(directory) / "drawing.pdf"
            path.write_bytes(content)
            count = self._page_count(directory, path)
            if page > count:
                raise ValueError(f"PDF page {page} is out of range (1–{count})")
            png = self._run(
                directory,
                [
                    self.render,
                    "-f",
                    str(page),
                    "-l",
                    str(page),
                    "-singlefile",
                    "-scale-to",
                    str(MAX_EDGE),
                    "-cropbox",
                    "-png",
                    str(path),
                ],
                MAX_PNG_BYTES,
            )
        if not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or not png.endswith(
            b"\x00\x00\x00\x00IEND\xaeB`\x82"
        ):
            raise PDFPreviewError("Poppler did not produce a complete PNG preview")
        width, height = struct.unpack_from("!II", png, 16)
        if not (1 <= width <= MAX_EDGE and 1 <= height <= MAX_EDGE):
            raise PDFPreviewError("PNG dimensions exceed PDF preview limits")
        return PDFPage(count, width, height, png)
