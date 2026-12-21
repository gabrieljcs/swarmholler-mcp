"""Optional Calibre ``ebook-convert`` bridge for Kindle email delivery.

Amazon's Send-to-Kindle email service accepts only a small set of attachment
formats (EPUB, PDF, DOC/DOCX, TXT, RTF, HTM/HTML and common images).  Popular
ebook and comic formats such as MOBI, AZW/AZW3, FB2, DjVu, LIT and CBZ/CBR are
rejected by email.  When Calibre's ``ebook-convert`` command is installed this
module can convert one of those files to a format the email service accepts,
inside a private temporary directory, without touching the original file.

Calibre is an optional external tool: nothing here downloads it, calls an
Amazon API or uses the network.  The module is stdlib-only, starts no process
at import time, reads the source without modifying it and runs the conversion
in a subprocess with a bounded timeout.  The output is size-checked when
``max_bytes`` is given and the temporary directory is always removed.
:mod:`kindle` wires this into :func:`kindle.send_to_kindle`; it owns validation
of the caller-supplied download path and the 50 MB raw-attachment cap.

Conversion targets
------------------
Every convertible suffix becomes an EPUB (``ebook-convert <input> <output>.epub``)
except DjVu (``.djvu``/``.djv``), which becomes PDF: both formats are accepted
by Send to Kindle email.  EPUB is reflowable; PDF preserves page layout for
scanned books.  Calibre's list of input formats is at
https://manual.calibre-ebook.com/faq.html.

DRM-protected files (for example Kindle books bought from a store) cannot be
converted by Calibre; ``ebook-convert`` reports a failure and this module raises
:class:`ConversionFailed` with an actionable message.

Environment
-----------
``SWARMHOLLER_KINDLE_EBOOK_CONVERT``
    Optional explicit path to the ``ebook-convert`` executable.  When set (and
    non-empty), it is used instead of searching ``PATH`` and the usual macOS
    application bundle location; if the override is not executable the
    converter is reported as unavailable rather than silently falling back.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONVERT_TIMEOUT = 120
MAX_CONVERT_TIMEOUT = 600
CONVERTER_NAME = "ebook-convert"
CONVERTER_ENV = "SWARMHOLLER_KINDLE_EBOOK_CONVERT"
MACOS_APP_CONVERTER = "/Applications/calibre.app/Contents/MacOS/ebook-convert"
DEFAULT_TARGET_SUFFIX = ".epub"
TARGET_SUFFIXES = frozenset({".epub", ".pdf"})

# Suffixes Kindle email rejects directly but Calibre (ebook-convert) can read
# and turn into an accepted EPUB or PDF.  Formats Kindle email already accepts
# (pdf, epub, doc, docx, txt, rtf, htm, html, png, gif, jpg, jpeg, bmp) are
# deliberately absent: those files are sent directly and never converted.
# Calibre's input format list also includes recipe/OPF/textile sources that
# are not standalone ebook files, so they are left out on purpose.
CONVERTIBLE_EXTENSIONS = frozenset(
    {
        ".azw",
        ".azw3",
        ".azw4",
        ".mobi",
        ".prc",
        ".pobi",
        ".fb2",
        ".fbz",
        ".lit",
        ".lrf",
        ".odt",
        ".chm",
        ".djvu",
        ".djv",
        ".pdb",
        ".pml",
        ".pmlz",
        ".rb",
        ".snb",
        ".tcr",
        ".txtz",
        ".htmlz",
        ".kepub",
        ".md",
        ".markdown",
        ".docm",
        ".zip",
        ".rar",
        ".cbz",
        ".cbr",
        ".cb7",
        ".cbc",
    }
)

# DjVu files are page scans, so PDF keeps their layout; everything else becomes
# a reflowable EPUB.
_TARGET_OVERRIDES = {".djvu": ".pdf", ".djv": ".pdf"}

_MAX_DETAIL_CHARS = 300
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class ConversionError(Exception):
    """Base class for Calibre conversion failures; messages are user-safe."""


class ConverterNotFound(ConversionError):
    """Calibre's ``ebook-convert`` executable could not be found."""


class ConversionTooLarge(ConversionError):
    """A source or converted file exceeds the caller's ``max_bytes`` cap."""

    def __init__(self, size: int, max_bytes: int):
        self.size = size
        self.max_bytes = max_bytes
        super().__init__(
            f"File is {size:,} bytes, over the {max_bytes:,}-byte conversion cap."
        )


class ConversionFailed(ConversionError):
    """``ebook-convert`` ran (or could not run) without producing a usable file."""


@dataclass(frozen=True)
class ConversionResult:
    """Where a converted file lives while its temporary directory exists."""

    source_path: Path
    source_suffix: str
    output_path: Path
    output_suffix: str
    size_bytes: int
    converter: str
    timeout: float

    @property
    def attachment_format(self) -> str:
        """Target format name without a leading dot, e.g. ``"epub"``."""
        return self.output_suffix.lstrip(".")


def target_suffix_for(suffix: str) -> str:
    """Return the Kindle email suffix produced for a convertible suffix.

    EPUB for every convertible format except DjVu (``.djvu``/``.djv``), which
    becomes PDF.  Raises :class:`ValueError` for a non-convertible suffix.
    """
    normalized = suffix.strip().lower()
    if normalized and not normalized.startswith("."):
        normalized = "." + normalized
    if normalized not in CONVERTIBLE_EXTENSIONS:
        raise ValueError(f"{suffix!r} is not a convertible Kindle format")
    return _TARGET_OVERRIDES.get(normalized, DEFAULT_TARGET_SUFFIX)


def _is_executable_file(path: object) -> bool:
    if not isinstance(path, (str, os.PathLike)):
        return False
    try:
        text = os.fspath(path)
    except TypeError:
        return False
    if not text or "\x00" in text:
        return False
    try:
        return os.path.isfile(text) and os.access(text, os.X_OK)
    except (OSError, ValueError):
        return False


def find_ebook_converter(env: Mapping[str, str] | None = None) -> str | None:
    """Locate Calibre's ``ebook-convert``; return an executable path or ``None``.

    Resolution order: ``SWARMHOLLER_KINDLE_EBOOK_CONVERT`` (when non-empty),
    ``PATH`` via :func:`shutil.which`, then the standard macOS application
    bundle path.  A non-empty override that is not executable is honoured as
    "unavailable" rather than silently falling back to another installation.
    """
    environ = os.environ if env is None else env
    override = environ.get(CONVERTER_ENV)
    if isinstance(override, str) and override.strip():
        candidate = override.strip()
        return candidate if _is_executable_file(candidate) else None
    try:
        found = shutil.which(CONVERTER_NAME)
    except (OSError, ValueError):
        found = None
    if found and _is_executable_file(found):
        return found
    if _is_executable_file(MACOS_APP_CONVERTER):
        return MACOS_APP_CONVERTER
    return None


def _clean_detail(raw: object) -> str:
    """Reduce subprocess stderr to one short, control-free, user-safe line."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return ""
    text = _ANSI_RE.sub(" ", text)
    chars = [
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn") else ch
        for ch in text
    ]
    cleaned = " ".join("".join(chars).split())
    if len(cleaned) > _MAX_DETAIL_CHARS:
        cleaned = "..." + cleaned[-_MAX_DETAIL_CHARS:]
    return cleaned


def _validate_timeout(timeout: object) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not timeout > 0
    ):
        raise ValueError("convert timeout must be a positive number of seconds")
    if timeout > MAX_CONVERT_TIMEOUT:
        raise ValueError(
            f"convert timeout must be at most {MAX_CONVERT_TIMEOUT} seconds"
        )
    return timeout


def _validate_max_bytes(max_bytes: object) -> int | None:
    if max_bytes is None:
        return None
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer or None")
    return max_bytes


def _format_label(target_suffix: str) -> str:
    return target_suffix.lstrip(".").upper()


@contextmanager
def convert_for_kindle(
    source_path: str | os.PathLike,
    *,
    target_suffix: str | None = None,
    timeout: float = DEFAULT_CONVERT_TIMEOUT,
    max_bytes: int | None = None,
    env: Mapping[str, str] | None = None,
) -> Iterator[ConversionResult]:
    """Convert a completed download for Kindle email in a private temp directory.

    Yields a :class:`ConversionResult` whose ``output_path`` is a converted
    EPUB (or PDF) inside a fresh ``0700`` temporary directory.  The temporary
    directory, and the converted file, are removed when the context exits -
    whether normally or through an exception - so read the file before leaving
    the ``with`` block.  The original ``source_path`` is only read by Calibre
    and is never modified.

    ``target_suffix`` defaults to :func:`target_suffix_for` (EPUB, or PDF for
    DjVu).  ``timeout`` is the subprocess timeout in seconds (greater than 0
    and at most :data:`MAX_CONVERT_TIMEOUT`).  When ``max_bytes`` is given, the
    source and the converted output must both fit it, otherwise
    :class:`ConversionTooLarge` is raised (``.size`` is the offending size).

    Raises :class:`ConverterNotFound` when no executable is available, and
    :class:`ConversionFailed` when the tool fails, times out, cannot start or
    does not produce a non-empty regular output file.  ``ValueError`` is raised
    for invalid arguments before anything runs.  No shell is used and the
    command is always ``[converter, source, output]``.
    """
    timeout = _validate_timeout(timeout)
    limit = _validate_max_bytes(max_bytes)

    try:
        source = Path(source_path)
        info = os.lstat(source)
    except FileNotFoundError:
        raise ConversionFailed("Calibre conversion source does not exist.") from None
    except TypeError:
        raise ValueError("source_path must be a local file path") from None
    except (OSError, ValueError):
        raise ConversionFailed(
            "Calibre conversion source could not be inspected."
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise ConversionFailed(
            "Calibre conversion source must be a regular file, not a symlink."
        )
    if not stat.S_ISREG(info.st_mode):
        raise ConversionFailed("Calibre conversion source must be a regular file.")
    if info.st_size <= 0:
        raise ConversionFailed("Calibre conversion source is empty.")
    if limit is not None and info.st_size > limit:
        raise ConversionTooLarge(info.st_size, limit)

    suffix = source.suffix.lower()
    if suffix not in CONVERTIBLE_EXTENSIONS:
        raise ValueError(f"{suffix!r} is not a convertible Kindle format")

    if target_suffix is not None and not isinstance(target_suffix, str):
        raise ValueError("target_suffix must be '.epub', '.pdf' or None")
    target = (target_suffix or target_suffix_for(suffix)).strip().lower()
    if target and not target.startswith("."):
        target = "." + target
    if target not in TARGET_SUFFIXES:
        raise ValueError("target_suffix must be '.epub' or '.pdf'")

    converter = find_ebook_converter(env)
    if not converter:
        raise ConverterNotFound(
            "Calibre's ebook-convert was not found. Install Calibre so that "
            "ebook-convert is on PATH (or set SWARMHOLLER_KINDLE_EBOOK_CONVERT), "
            "or convert the file to a supported format manually."
        )

    tmpdir = Path(tempfile.mkdtemp(prefix="swarmholler-kindle-"))
    try:
        try:
            os.chmod(tmpdir, 0o700)
        except OSError:
            pass
        output = tmpdir / ("converted" + target)
        try:
            completed = subprocess.run(
                [converter, str(source), str(output)],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ConversionFailed(
                f"Calibre conversion of '{suffix}' to {_format_label(target)} "
                f"timed out after {timeout:g} seconds. Convert the file manually "
                "with ebook-convert, or use a supported format."
            ) from None
        except OSError as exc:
            detail = getattr(exc, "strerror", None) or type(exc).__name__
            raise ConversionFailed(
                "Could not run Calibre's ebook-convert "
                f"({detail}). Reinstall Calibre or convert the file manually."
            ) from None

        if completed.returncode != 0:
            message = (
                f"Calibre could not convert '{suffix}' to {_format_label(target)} "
                f"(ebook-convert exited with status {completed.returncode}). "
                "The file may be corrupt or DRM-protected; convert it manually "
                "with ebook-convert or use a supported format."
            )
            detail = _clean_detail(getattr(completed, "stderr", b""))
            if detail:
                message += f" ebook-convert said: {detail}"
            raise ConversionFailed(message)

        try:
            out_info = os.lstat(output)
        except OSError:
            raise ConversionFailed(
                f"Calibre did not produce a converted {_format_label(target)} file."
            ) from None
        if stat.S_ISLNK(out_info.st_mode) or not stat.S_ISREG(out_info.st_mode):
            raise ConversionFailed(
                "Calibre did not produce a regular "
                f"{_format_label(target)} file."
            )
        if out_info.st_size <= 0:
            raise ConversionFailed(
                f"Calibre produced an empty {_format_label(target)} file."
            )
        if limit is not None and out_info.st_size > limit:
            raise ConversionTooLarge(out_info.st_size, limit)

        yield ConversionResult(
            source_path=source,
            source_suffix=suffix,
            output_path=output,
            output_suffix=target,
            size_bytes=out_info.st_size,
            converter=converter,
            timeout=timeout,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
