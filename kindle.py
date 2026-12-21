"""Optional email-based Send-to-Kindle delivery for Swarmholler.

Transport: Amazon does not expose a public Send-to-Kindle API.  This module is
email-only - it delivers one completed download as an attachment through the
user's own SMTP account to the user's Send-to-Kindle address.  No Amazon API,
browser session or Amazon credentials are used.

This module is stdlib-only and side-effect free at import time.  For the MCP
layer::

    from kindle import send_to_kindle, kindle_status, KindleError

    kindle_status()      # JSON-friendly configuration check, never raises
    send_to_kindle(download_path, title)   # call with a completed download

``download_path`` must be provided by trusted server code (for example the
path just returned by a download helper).  It must never come directly from an
MCP tool argument: this module only performs file-level checks and has no idea
which directory is a legitimate download directory.  It requires an absolute
path with no ``..`` components, rejects final symlinks and non-regular files,
then opens the file with ``O_NOFOLLOW`` and re-checks it with ``fstat`` before
reading at most the configured size cap.  The extension of the source path
selects the MIME type and must be one of the accepted Kindle types, unless the
optional Calibre conversion described below applies.

What Kindle email accepts (checked 2026-12-21)
----------------------------------------------
* Email attachments accepted by the Send to Kindle service are PDF, DOC, DOCX,
  TXT, RTF, HTM, HTML, PNG, GIF, JPG, JPEG, BMP and EPUB:
  https://www.amazon.com/sendtokindle/email
* An email may contain up to 25 attachments and at most 50 MB in total; each
  attachment must be under 50 MB.  Only an approved sender address may send:
  https://www.amazon.com/gp/help/customer/display.html?nodeId=201974220
* Troubleshooting reference (50 MB per attachment, approved sender):
  https://www.amazon.com/gp/help/customer/display.html?nodeId=T48rsVm3gY7KeGkKUk
* The supported-format help page also lists HTML, RTF, TXT, JPEG, GIF, PNG,
  BMP, PDF and EPUB:
  https://www.amazon.com/gp/help/customer/display.html?nodeId=G5WYD9SAF7PGXRNA
* Amazon Send to Kindle for Web accepts files up to 200 MB per file, which is
  the route for files over the 50 MB email limit: https://www.amazon.com/sendtokindle

This module sends one attachment per email, so Amazon's per-attachment limit is
also the total-size limit.  The cap is decimal MB (50 MB means 50,000,000
bytes) and applies only to the raw attachment: base64 MIME encoding adds about
33%, and the mail provider enforces its own message-size limit.  Gmail's
default message-size limit is 25 MB, so a raw attachment cap near 50 MB can
still be rejected by Gmail.  ``kindle_status`` warns when the configured
``max_mb`` exceeds a known consumer provider's safe raw-attachment size (18 MB
for Gmail, 18 MB for Outlook.com and Yahoo Mail, 14 MB for iCloud Mail) and
reports ``recommended_max_mb``.  Provider sources:
https://support.google.com/mail/answer/6584
https://support.microsoft.com/en-us/outlook/sending-limits-in-outlook-com
https://help.yahoo.com/kb/SLN5673.html
https://support.apple.com/en-us/102198

Optional Calibre conversion
---------------------------
Suffixes are matched case-insensitively.  Supported formats are always sent
directly.  With conversion enabled (the default), an unsupported but
convertible ebook/document/comic format (for example MOBI, AZW/AZW3, FB2, DjVu,
LIT, ODT, CHM, ZIP, CBZ or CBR; see ``kindle_convert.CONVERTIBLE_EXTENSIONS``)
is converted to EPUB - or to PDF for DjVu scans - with Calibre's
``ebook-convert`` command, and the converted file is attached instead.  The
original download is never modified.  Conversion runs in a private temporary
directory with a bounded timeout (default 120 seconds, maximum 600); both the
source and the converted output must fit ``max_mb``; temporary files are always
removed.  Calibre's input format list: https://manual.calibre-ebook.com/faq.html

Disable conversion with ``SWARMHOLLER_KINDLE_CONVERT=0`` (or
``[kindle] convert = false``), or per call with
``send_to_kindle(..., convert=False)``; convertible formats then raise
``KindleUnsupportedFormat``.  When conversion is enabled but no
``ebook-convert`` executable is found, a convertible file raises
``KindleConversionUnavailable`` (a ``KindleUnsupportedFormat`` subclass) with
install-Calibre guidance.  A conversion that runs and fails raises
``KindleConversionError``; DRM-protected Kindle books cannot be converted.
Converted sends add ``converted``, ``converted_from`` and
``attachment_format`` to the result; direct sends keep the original keys.

Configuration
-------------
Environment variables (a non-empty value overrides the TOML file):

=====================================  =========================================
``SWARMHOLLER_KINDLE_TO``              Send-to-Kindle address (``...@kindle.com``
                                       or a regional ``@kindle.<ccTLD>`` address)
``SWARMHOLLER_KINDLE_FROM``            Sender address; must be on the Amazon
                                       Approved Personal Document Email List
``SWARMHOLLER_SMTP_HOST``              SMTP server host name
``SWARMHOLLER_SMTP_PORT``              Defaults: starttls 587, ssl 465, none 25
``SWARMHOLLER_SMTP_SECURITY``          ``starttls`` (default), ``ssl`` or
                                       ``none``
``SWARMHOLLER_SMTP_USERNAME``          Optional; set together with password
``SWARMHOLLER_SMTP_PASSWORD``          Optional, never returned or logged
``SWARMHOLLER_KINDLE_MAX_MB``          Raw attachment cap in MB, default 50,
                                       maximum 50
``SWARMHOLLER_KINDLE_CONVERT``         ``auto``/true (default) enables Calibre
                                       conversion; false/0/off disables it
``SWARMHOLLER_KINDLE_CONVERT_TIMEOUT`` Conversion timeout in seconds, default
                                       120, maximum 600
``SWARMHOLLER_KINDLE_EBOOK_CONVERT``   Optional explicit path to the
                                       ``ebook-convert`` executable
=====================================  =========================================

Optional TOML file: ``$SWARMHOLLER_CONFIG`` or
``~/.config/swarmholler/config.toml`` (a missing file is not an error)::

    [kindle]
    to = "reader@kindle.com"
    from = "me@example.com"
    max_mb = 50
    convert = true            # optional; false disables Calibre conversion
    convert_timeout = 120     # optional; seconds, 1..600

    [smtp]
    host = "smtp.example.com"
    port = 587
    security = "starttls"   # starttls | ssl | none
    username = "me@example.com"
    password = "app-password"

The file may contain an SMTP password, so keep it private (``chmod 600``).
Passwords are never included in status dicts, send results, reprs or errors.
Use an app password rather than an account password where the provider offers
one.  ``max_mb`` is a raw-attachment cap, not your mail provider's message-size
limit: lower it for providers with smaller limits (``kindle_status`` warns
about Gmail, Outlook.com, Yahoo Mail and iCloud Mail by exact SMTP host and
exposes ``recommended_max_mb``).
"""

from __future__ import annotations

import errno
import os
import re
import smtplib
import ssl
import stat
import tomllib
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Iterator, Mapping

import kindle_convert
from kindle_convert import (
    CONVERTIBLE_EXTENSIONS,
    DEFAULT_CONVERT_TIMEOUT,
    MAX_CONVERT_TIMEOUT,
)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "swarmholler" / "config.toml"
CONFIG_ENV = "SWARMHOLLER_CONFIG"
DEFAULT_TIMEOUT = 60

AMAZON_MAX_MB = 50
DEFAULT_MAX_MB = AMAZON_MAX_MB
SMTP_SECURITY_MODES = ("starttls", "ssl", "none")
DEFAULT_SMTP_PORTS = {"starttls": 587, "ssl": 465, "none": 25}

ENV_VARS = {
    "to": "SWARMHOLLER_KINDLE_TO",
    "sender": "SWARMHOLLER_KINDLE_FROM",
    "smtp_host": "SWARMHOLLER_SMTP_HOST",
    "smtp_port": "SWARMHOLLER_SMTP_PORT",
    "smtp_security": "SWARMHOLLER_SMTP_SECURITY",
    "smtp_username": "SWARMHOLLER_SMTP_USERNAME",
    "smtp_password": "SWARMHOLLER_SMTP_PASSWORD",
    "max_mb": "SWARMHOLLER_KINDLE_MAX_MB",
    "convert": "SWARMHOLLER_KINDLE_CONVERT",
    "convert_timeout": "SWARMHOLLER_KINDLE_CONVERT_TIMEOUT",
}

SUPPORTED_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".epub",
        ".doc",
        ".docx",
        ".txt",
        ".rtf",
        ".htm",
        ".html",
        ".png",
        ".gif",
        ".jpg",
        ".jpeg",
        ".bmp",
    }
)

_MIME_TYPES = {
    ".pdf": ("application", "pdf"),
    ".epub": ("application", "epub+zip"),
    ".doc": ("application", "msword"),
    ".docx": (
        "application",
        "vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".txt": ("text", "plain"),
    ".rtf": ("application", "rtf"),
    ".htm": ("text", "html"),
    ".html": ("text", "html"),
    ".png": ("image", "png"),
    ".gif": ("image", "gif"),
    ".jpg": ("image", "jpeg"),
    ".jpeg": ("image", "jpeg"),
    ".bmp": ("image", "bmp"),
}

_TOML_KEYS = {
    "to": ("kindle", "to"),
    "sender": ("kindle", "from"),
    "smtp_host": ("smtp", "host"),
    "smtp_port": ("smtp", "port"),
    "smtp_security": ("smtp", "security"),
    "smtp_username": ("smtp", "username"),
    "smtp_password": ("smtp", "password"),
    "max_mb": ("kindle", "max_mb"),
    "convert": ("kindle", "convert"),
    "convert_timeout": ("kindle", "convert_timeout"),
}


@dataclass(frozen=True)
class SMTPProviderLimit:
    """Known consumer SMTP provider limit and a safe raw-attachment cap."""

    name: str
    message_limit_mb: int
    recommended_max_mb: int


# Exact SMTP hostname matches only: custom hosts and lookalike domains must not
# trigger a provider warning.  ``recommended_max_mb`` reserves about 1 MB for
# MIME headers/body and the ~33% base64 expansion: floor((limit - 1) * 0.75).
SMTP_PROVIDER_LIMITS = {
    "smtp.gmail.com": SMTPProviderLimit("Gmail", 25, 18),
    "smtp.googlemail.com": SMTPProviderLimit("Gmail", 25, 18),
    "smtp-mail.outlook.com": SMTPProviderLimit("Outlook.com", 25, 18),
    "smtp.live.com": SMTPProviderLimit("Outlook.com", 25, 18),
    "smtp.mail.yahoo.com": SMTPProviderLimit("Yahoo Mail", 25, 18),
    "smtp.mail.me.com": SMTPProviderLimit("iCloud Mail", 20, 14),
}

_SUPPORTED_SUFFIXES = ", ".join(sorted(SUPPORTED_EXTENSIONS))

# A pragmatic RFC 5322 addr-spec: ASCII atoms, dot-separated, no display name,
# no comments, no control characters (so header injection cannot pass).
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LOCAL_PART = rf"{_ATOM}(?:\.{_ATOM})*"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DOMAIN = rf"(?:{_DOMAIN_LABEL}\.)+{_DOMAIN_LABEL}"
_DOMAIN_RE = re.compile(_DOMAIN)
_EMAIL_RE = re.compile(rf"{_LOCAL_PART}@{_DOMAIN}")
_KINDLE_DOMAIN_RE = re.compile(
    r"kindle\.(?:com|[a-z]{2}|(?:com|co)\.[a-z]{2})", re.IGNORECASE
)
_HOST_RE = re.compile(r"[A-Za-z0-9._:\[\]-]+")

_FILENAME_MAX_CHARS = 120
_FILENAME_MAX_BYTES = 200
_FILENAME_UNSAFE = frozenset('/\\:*?"<>|;')
_RESERVED_FILENAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class KindleError(Exception):
    """Base class for Kindle delivery errors; messages are safe to show users."""


class KindleNotConfigured(KindleError):
    """Required Kindle/SMTP settings are missing."""


class KindleConfigError(KindleError):
    """A Kindle/SMTP setting is invalid or the config file cannot be read."""


class KindleInvalidFile(KindleError):
    """The attachment path is missing, unsafe, empty or not a regular file."""


class KindleUnsupportedFormat(KindleError):
    """The attachment suffix is not accepted by Send to Kindle email."""


class KindleFileTooLarge(KindleError):
    """The attachment exceeds the configured size cap."""


class KindleSMTPError(KindleError):
    """The SMTP connection, login or send failed (messages never include secrets)."""


class KindleConversionUnavailable(KindleUnsupportedFormat):
    """Calibre's ebook-convert is not available for a convertible format."""


class KindleConversionError(KindleError):
    """Calibre conversion ran but failed, timed out or produced no usable file."""


@dataclass(frozen=True)
class KindleConfig:
    """Resolved Kindle/SMTP settings.  ``smtp_password`` is hidden from repr."""

    to: str | None = None
    sender: str | None = None
    smtp_host: str | None = None
    smtp_port: int = DEFAULT_SMTP_PORTS["starttls"]
    smtp_security: str = "starttls"
    smtp_username: str | None = None
    smtp_password: str | None = field(default=None, repr=False)
    max_mb: int = DEFAULT_MAX_MB
    convert: bool = True
    convert_timeout: int = DEFAULT_CONVERT_TIMEOUT

    @property
    def max_bytes(self) -> int:
        if not _is_int(self.max_mb) or self.max_mb < 1:
            return 0
        return self.max_mb * 1_000_000

    @property
    def configured(self) -> bool:
        return not self.missing_settings() and not self.problems()

    def missing_settings(self) -> list[str]:
        """Environment names of required settings that are not set."""
        return [
            ENV_VARS[name]
            for name in ("to", "sender", "smtp_host")
            if not getattr(self, name)
        ]

    def problems(self) -> list[str]:
        """Human-readable validation issues, without echoing configured values."""
        issues: list[str] = []
        for name in (
            "to",
            "sender",
            "smtp_host",
            "smtp_security",
            "smtp_username",
            "smtp_password",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                issues.append(f"{ENV_VARS[name]} must be text.")
        if self.to and not _valid_kindle_destination(self.to):
            issues.append(
                f"{ENV_VARS['to']} must be a valid Send to Kindle email address "
                "ending in @kindle.com or a regional @kindle.<ccTLD> address."
            )
        if self.sender and not _valid_email(self.sender):
            issues.append(
                f"{ENV_VARS['sender']} must be a bare, valid email address "
                "(no display name or line breaks)."
            )
        if self.smtp_host and not _valid_host(self.smtp_host):
            issues.append(f"{ENV_VARS['smtp_host']} is not a valid SMTP host name.")
        if (
            isinstance(self.smtp_security, str)
            and self.smtp_security.lower() not in SMTP_SECURITY_MODES
        ):
            issues.append(
                f"{ENV_VARS['smtp_security']} must be one of: "
                + ", ".join(SMTP_SECURITY_MODES)
                + "."
            )
        if not _is_int(self.smtp_port) or not 1 <= self.smtp_port <= 65535:
            issues.append(
                f"{ENV_VARS['smtp_port']} must be an integer between 1 and 65535."
            )
        if not _is_int(self.max_mb) or not 1 <= self.max_mb <= AMAZON_MAX_MB:
            issues.append(
                f"{ENV_VARS['max_mb']} must be an integer between 1 and "
                f"{AMAZON_MAX_MB} (Amazon's Send to Kindle email limit)."
            )
        if not isinstance(self.convert, bool):
            issues.append(
                f"{ENV_VARS['convert']} must be true or false "
                "(auto/on/off are accepted as text)."
            )
        if (
            not _is_int(self.convert_timeout)
            or not 1 <= self.convert_timeout <= MAX_CONVERT_TIMEOUT
        ):
            issues.append(
                f"{ENV_VARS['convert_timeout']} must be an integer between 1 "
                f"and {MAX_CONVERT_TIMEOUT} seconds."
            )
        if bool(self.smtp_username) != bool(self.smtp_password):
            issues.append(
                f"{ENV_VARS['smtp_username']} and {ENV_VARS['smtp_password']} "
                "must be set together."
            )
        return issues

    def validate(self) -> None:
        """Raise a typed error unless the settings are complete and valid."""
        missing = self.missing_settings()
        if missing:
            raise KindleNotConfigured(
                "Kindle delivery is not configured. Set "
                + ", ".join(missing)
                + " (or the matching [kindle]/[smtp] keys in config.toml)."
            )
        issues = self.problems()
        if issues:
            raise KindleConfigError("Invalid Kindle configuration: " + " ".join(issues))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _setting_name(name: str) -> str:
    table, key = _TOML_KEYS[name]
    return f"{ENV_VARS[name]} ({table}.{key})"


def _valid_email(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 254:
        return False
    if not value.isascii() or _EMAIL_RE.fullmatch(value) is None:
        return False
    local, _, domain = value.partition("@")
    return len(local) <= 64 and len(domain) <= 253


def _valid_kindle_destination(value: object) -> bool:
    if not isinstance(value, str) or not _valid_email(value):
        return False
    return _KINDLE_DOMAIN_RE.fullmatch(value.rpartition("@")[2]) is not None


def _valid_host(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 253:
        return False
    return _HOST_RE.fullmatch(value) is not None


def _mask_email(value: object) -> str | None:
    """Return a non-reversible-but-recognisable hint such as ``r***@kindle.com``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    local, sep, domain = text.rpartition("@")
    if not sep:
        first = next((ch for ch in text if ch.isalnum()), "")
        return f"{first}***" if first else "***"
    first = next((ch for ch in local if ch.isalnum()), "")
    masked = f"{first}***" if first else "***"
    if _DOMAIN_RE.fullmatch(domain):
        return f"{masked}@{domain}"
    return masked


def _resolve_config_path(
    env: Mapping[str, str], config_path: str | os.PathLike | None
) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    override = env.get(CONFIG_ENV)
    if isinstance(override, str) and override.strip():
        return Path(override.strip()).expanduser()
    return DEFAULT_CONFIG_PATH


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise KindleConfigError(
            f"Could not parse Kindle config file {path}: {exc}"
        ) from None
    except (OSError, ValueError) as exc:
        detail = getattr(exc, "strerror", None) or type(exc).__name__
        raise KindleConfigError(
            f"Could not read Kindle config file {path}: {detail}"
        ) from None
    if not isinstance(data, dict):  # pragma: no cover - tomllib always returns dict
        raise KindleConfigError(f"Kindle config file {path} must contain a table.")
    return data


def _parse_int(value: object, name: str) -> int:
    if _is_int(value):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise KindleConfigError(f"{_setting_name(name)} must be an integer.")


_TRUE_VALUES = frozenset({"auto", "true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def _parse_bool(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise KindleConfigError(
        f"{_setting_name(name)} must be true or false "
        "(auto/on/off are also accepted as text)."
    )


def load_config(
    env: Mapping[str, str] | None = None,
    config_path: str | os.PathLike | None = None,
) -> KindleConfig:
    """Load settings from TOML and environment (non-empty env wins).

    A missing config file is not an error and missing required settings do not
    raise here; call :meth:`KindleConfig.validate` or :func:`kindle_status` to
    check those.  Malformed TOML and wrong value types raise
    :class:`KindleConfigError` (without echoing any configured value).
    """
    environ = os.environ if env is None else env
    path = _resolve_config_path(environ, config_path)
    data = _read_toml(path)

    sections: dict[str, Mapping[str, Any]] = {}
    for table in ("kindle", "smtp"):
        section = data.get(table)
        if section is None:
            continue
        if not isinstance(section, dict):
            raise KindleConfigError(
                f"Kindle config file {path}: [{table}] must be a table."
            )
        sections[table] = section

    raw: dict[str, object] = {}
    for name, (table, key) in _TOML_KEYS.items():
        section = sections.get(table)
        if section is not None and key in section:
            raw[name] = section[key]
    for name, var in ENV_VARS.items():
        value = environ.get(var)
        if value is None:
            continue
        if not isinstance(value, str):
            raise KindleConfigError(f"{var} must be text.")
        if name == "smtp_password":
            if value != "":
                raw[name] = value
        elif value.strip() != "":
            raw[name] = value

    def text(name: str, *, strip: bool = True) -> str | None:
        value = raw.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise KindleConfigError(f"{_setting_name(name)} must be text.")
        cleaned = value.strip() if strip else value
        return cleaned or None

    to = text("to")
    sender = text("sender")
    smtp_host = text("smtp_host")
    smtp_username = text("smtp_username")
    smtp_password = text("smtp_password", strip=False)

    security_value = text("smtp_security")
    security = security_value.lower() if security_value is not None else "starttls"

    port_value = raw.get("smtp_port")
    if isinstance(port_value, str) and not port_value.strip():
        port_value = None
    smtp_port = (
        _parse_int(port_value, "smtp_port")
        if port_value is not None
        else DEFAULT_SMTP_PORTS.get(security, DEFAULT_SMTP_PORTS["starttls"])
    )

    max_value = raw.get("max_mb")
    if isinstance(max_value, str) and not max_value.strip():
        max_value = None
    max_mb = (
        _parse_int(max_value, "max_mb") if max_value is not None else DEFAULT_MAX_MB
    )

    convert_value = raw.get("convert")
    if isinstance(convert_value, str) and not convert_value.strip():
        convert_value = None
    convert_enabled = (
        _parse_bool(convert_value, "convert") if convert_value is not None else True
    )

    convert_timeout_value = raw.get("convert_timeout")
    if (
        isinstance(convert_timeout_value, str)
        and not convert_timeout_value.strip()
    ):
        convert_timeout_value = None
    convert_timeout = (
        _parse_int(convert_timeout_value, "convert_timeout")
        if convert_timeout_value is not None
        else DEFAULT_CONVERT_TIMEOUT
    )

    return KindleConfig(
        to=to,
        sender=sender,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=security,
        smtp_username=smtp_username,
        smtp_password=smtp_password,
        max_mb=max_mb,
        convert=convert_enabled,
        convert_timeout=convert_timeout,
    )


def _provider_limit_for(host: object) -> SMTPProviderLimit | None:
    """Return the known provider limit for an exact SMTP host, else ``None``."""
    if not isinstance(host, str):
        return None
    return SMTP_PROVIDER_LIMITS.get(host.strip().lower().rstrip("."))


def _conversion_targets() -> dict[str, str]:
    return {
        suffix: kindle_convert.target_suffix_for(suffix)
        for suffix in sorted(CONVERTIBLE_EXTENSIONS)
    }


def kindle_status(
    env: Mapping[str, str] | None = None,
    config_path: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """Return a JSON-serialisable configuration check; never raises.

    Passwords are never present.  ``destination``/``sender``/``smtp_username``
    are masked, ``password_set`` only reports whether a password is configured,
    and ``missing``/``problems`` explain why ``configured`` is false.

    ``warnings`` is non-blocking: it notes an unencrypted SMTP connection when
    ``smtp_security`` is ``none``, and warns when the configured raw attachment
    cap ``max_mb`` exceeds the safe raw size for a known consumer SMTP host
    (Gmail, Outlook.com, Yahoo Mail or iCloud Mail).  Provider warnings never
    change ``configured``; ``smtp_provider``, ``provider_message_limit_mb``
    and ``recommended_max_mb`` report the matching provider information.

    Conversion fields: ``convert`` and ``convert_timeout`` are the configured
    settings, ``convertible_formats`` and ``conversion_targets`` describe what
    Calibre can convert, and ``converter_available``/``converter_path`` report
    whether an ``ebook-convert`` executable was found.
    """
    environ = os.environ if env is None else env
    path = _resolve_config_path(environ, config_path)
    try:
        config_loaded = path.is_file()
    except (OSError, ValueError):
        config_loaded = False
    try:
        converter_path = kindle_convert.find_ebook_converter(environ)
    except Exception:  # pragma: no cover - status must never raise
        converter_path = None

    status: dict[str, Any] = {
        "configured": False,
        "missing": [],
        "problems": [],
        "warnings": [],
        "destination": None,
        "sender": None,
        "smtp_host": None,
        "smtp_port": None,
        "smtp_security": None,
        "smtp_username": None,
        "password_set": False,
        "max_mb": None,
        "max_bytes": None,
        "smtp_provider": None,
        "provider_message_limit_mb": None,
        "recommended_max_mb": None,
        "convert": None,
        "convert_timeout": None,
        "convertible_formats": sorted(CONVERTIBLE_EXTENSIONS),
        "conversion_targets": _conversion_targets(),
        "converter_available": converter_path is not None,
        "converter_path": converter_path,
        "supported_formats": sorted(SUPPORTED_EXTENSIONS),
        "config_path": str(path),
        "config_loaded": config_loaded,
    }

    try:
        config = load_config(environ, path)
    except KindleError as exc:
        status["problems"] = [str(exc)]
        return status

    missing = config.missing_settings()
    problems = config.problems()
    provider = _provider_limit_for(config.smtp_host)
    status.update(
        {
            "configured": not missing and not problems,
            "missing": missing,
            "problems": problems,
            "destination": _mask_email(config.to),
            "sender": _mask_email(config.sender),
            "smtp_host": config.smtp_host,
            "smtp_port": config.smtp_port,
            "smtp_security": config.smtp_security,
            "smtp_username": _mask_email(config.smtp_username),
            "password_set": bool(config.smtp_password),
            "max_mb": config.max_mb,
            "max_bytes": config.max_bytes,
            "smtp_provider": provider.name if provider else None,
            "provider_message_limit_mb": (
                provider.message_limit_mb if provider else None
            ),
            "recommended_max_mb": (
                provider.recommended_max_mb if provider else None
            ),
            "convert": config.convert,
            "convert_timeout": config.convert_timeout,
        }
    )
    if config.smtp_security == "none":
        if config.smtp_username:
            status["warnings"].append(
                "SMTP security is 'none': the SMTP username and password will be "
                "sent unencrypted."
            )
        else:
            status["warnings"].append(
                "SMTP security is 'none': the message will be sent unencrypted."
            )
    if (
        provider is not None
        and _is_int(config.max_mb)
        and config.max_mb > provider.recommended_max_mb
    ):
        status["warnings"].append(
            f"{provider.name} has a {provider.message_limit_mb} MB message-size "
            "limit by default, and base64 attachment encoding adds about 33% "
            "overhead. "
            f"{ENV_VARS['max_mb']}={config.max_mb} is a raw attachment cap, not "
            "the provider's message-size limit, so a large attachment can still "
            "be rejected even though it passes the local check. "
            f"Set {ENV_VARS['max_mb']} to {provider.recommended_max_mb} or lower "
            f"when sending through {provider.name}. This is a warning only; the "
            "configuration is still usable."
        )
    return status


def _clean_text(value: object) -> str:
    """Normalise text for headers/filenames: no control or format characters."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value)
    chars = [
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn") else ch
        for ch in text
    ]
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _filename_part(value: object) -> str:
    text = _clean_text(value)
    text = "".join(" " if ch in _FILENAME_UNSAFE else ch for ch in text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\.{2,}", ".", text)
    return text.strip(" ._-")


def _attachment_filename(title: object, suffix: str, fallback_stem: str) -> str:
    part = _filename_part(title)
    if not part:
        part = _filename_part(fallback_stem) or "document"
    known_extensions = SUPPORTED_EXTENSIONS | CONVERTIBLE_EXTENSIONS
    for ext in sorted(known_extensions, key=len, reverse=True):
        if part.lower().endswith(ext):
            stripped = part[: -len(ext)].rstrip(" ._-")
            if stripped:
                part = stripped
            break
    if part.split(".")[0].upper() in _RESERVED_FILENAMES:
        part = "_" + part
    part = (part[: _FILENAME_MAX_CHARS - len(suffix)].rstrip(" ._-")) or "document"
    filename = part + suffix
    while len(filename.encode("utf-8")) > _FILENAME_MAX_BYTES and len(part) > 1:
        part = part[:-1].rstrip(" ._-") or "d"
        filename = part + suffix
    return filename


def _subject_text(title: object, fallback_stem: str) -> str:
    text = _clean_text(title)
    if not text or not any(ch.isalnum() for ch in text):
        text = _clean_text(fallback_stem) or "Kindle document"
    text = text[:200].rstrip(" .")
    return text or "Kindle document"


def _too_large_message(max_bytes: int, size: int) -> str:
    return (
        f"Attachment is {size:,} bytes ({size / 1_000_000:.1f} MB); the configured "
        f"Kindle email attachment cap is {max_bytes:,} bytes "
        f"({max_bytes // 1_000_000} MB). This cap is a raw-attachment limit, not "
        "your mail provider's message-size limit (Gmail, for example, rejects "
        "messages over 25 MB once base64 encoding is added). For files over "
        "Amazon's 50 MB Send to Kindle email limit, upload the file at Amazon "
        "Send to Kindle for Web (up to 200 MB per file) instead."
    )


def _suffix_label(suffix: str) -> str:
    return f"'{suffix}' files" if suffix else "files without an extension"


def _unsupported_format_message(suffix: str, *, convert_enabled: bool) -> str:
    message = (
        f"Kindle email delivery does not support {_suffix_label(suffix)}. "
        f"Supported formats: {_SUPPORTED_SUFFIXES}."
    )
    if suffix in CONVERTIBLE_EXTENSIONS:
        target = kindle_convert.target_suffix_for(suffix).lstrip(".").upper()
        if convert_enabled:
            message += (
                f" Calibre conversion to {target} is enabled, but it could not "
                "be started."
            )
        else:
            message += (
                f" Calibre can convert {suffix} to {target}: enable it with "
                f"{ENV_VARS['convert']}=auto (or pass convert=True) and install "
                "Calibre's ebook-convert."
            )
    return message


def _conversion_unavailable_message(suffix: str, target_suffix: str) -> str:
    target = target_suffix.lstrip(".").upper()
    return (
        f"Kindle email delivery does not support '{suffix}' files, and Calibre's "
        "ebook-convert was not found. Install Calibre and make sure "
        "ebook-convert is on PATH (or set "
        f"{kindle_convert.CONVERTER_ENV}) to convert '{suffix}' files to "
        f"{target} automatically, or convert the file to a supported format: "
        f"{_SUPPORTED_SUFFIXES}. Amazon Send to Kindle for Web also accepts only "
        "those formats (up to 200 MB per file)."
    )


def _coerce_path(file_path: str | os.PathLike) -> Path:
    """Validate the shape of a trusted caller-supplied path (not its target)."""
    try:
        raw = os.fspath(file_path)
    except TypeError:
        raise KindleInvalidFile(
            "Kindle attachment must be a local file path."
        ) from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise KindleInvalidFile("Kindle attachment must be a local file path.")
    path = Path(raw)
    if not path.is_absolute():
        raise KindleInvalidFile("Kindle attachment path must be absolute.")
    if ".." in path.parts:
        raise KindleInvalidFile(
            "Kindle attachment path must not contain '..' components."
        )
    return path


@contextmanager
def _open_validated_regular_file(
    path: Path, max_bytes: int
) -> Iterator[Any]:
    """Open ``path`` safely and verify its type, non-emptiness and size cap.

    Yields an open binary stream; callers must not close it.  Raises
    :class:`KindleInvalidFile` or :class:`KindleFileTooLarge`.
    """

    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        raise KindleInvalidFile("Kindle attachment does not exist.") from None
    except OSError:
        raise KindleInvalidFile("Kindle attachment could not be inspected.") from None
    if stat.S_ISLNK(lst.st_mode):
        raise KindleInvalidFile(
            "Kindle attachment must be a regular file, not a symlink."
        )
    if not stat.S_ISREG(lst.st_mode):
        raise KindleInvalidFile("Kindle attachment must be a regular file.")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise KindleInvalidFile("Kindle attachment does not exist.") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise KindleInvalidFile(
                "Kindle attachment must be a regular file, not a symlink."
            ) from None
        raise KindleInvalidFile("Kindle attachment could not be opened.") from None

    stream = None
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise KindleInvalidFile("Kindle attachment must be a regular file.")
            if info.st_size <= 0:
                raise KindleInvalidFile("Kindle attachment is empty.")
            if info.st_size > max_bytes:
                raise KindleFileTooLarge(
                    _too_large_message(max_bytes, info.st_size)
                )
            stream = os.fdopen(fd, "rb")
            fd = -1
        except OSError:
            raise KindleInvalidFile(
                "Kindle attachment could not be opened."
            ) from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        yield stream
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _validate_regular_file(path: Path, max_bytes: int) -> None:
    """Check existence, type, non-emptiness and the size cap without reading."""
    with _open_validated_regular_file(path, max_bytes):
        pass


def _read_regular_bytes(path: Path, max_bytes: int) -> bytes:
    try:
        with _open_validated_regular_file(path, max_bytes) as stream:
            data = stream.read(max_bytes + 1)
    except OSError:
        raise KindleInvalidFile("Kindle attachment could not be read.") from None
    if not data:
        raise KindleInvalidFile("Kindle attachment is empty.")
    if len(data) > max_bytes:
        raise KindleFileTooLarge(_too_large_message(max_bytes, len(data)))
    return data


def _read_attachment(
    file_path: str | os.PathLike, max_bytes: int
) -> tuple[bytes, str, str]:
    """Validate and read a trusted caller-supplied attachment.

    Returns ``(data, suffix, stem)``.  The source path is not opened until its
    shape, suffix, existence, type and symlink status have been checked; the
    open uses ``O_NOFOLLOW`` and the descriptor is re-checked with ``fstat`` so
    a file cannot be swapped for a symlink or oversized file in between.
    """
    path = _coerce_path(file_path)
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise KindleUnsupportedFormat(
            _unsupported_format_message(suffix, convert_enabled=False)
        )
    data = _read_regular_bytes(path, max_bytes)
    return data, suffix, path.stem


def _build_message(
    config: KindleConfig, data: bytes, suffix: str, title: object, stem: str
) -> tuple[EmailMessage, str]:
    filename = _attachment_filename(title, suffix, stem)
    maintype, subtype = _MIME_TYPES[suffix]
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = config.to
    message["Subject"] = _subject_text(title, stem)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=config.sender.rpartition("@")[2])
    message.set_content(
        "Sent to your Kindle from Swarmholler.\n\n" f"Document: {filename}\n"
    )
    message.add_attachment(
        data, maintype=maintype, subtype=subtype, filename=filename
    )
    return message, filename


def _deliver(config: KindleConfig, message: EmailMessage, timeout: float) -> None:
    security = config.smtp_security.lower()
    context = (
        ssl.create_default_context() if security in ("starttls", "ssl") else None
    )
    server = None
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(
                config.smtp_host, config.smtp_port, timeout=timeout, context=context
            )
        else:
            server = smtplib.SMTP(
                config.smtp_host, config.smtp_port, timeout=timeout
            )
        if security == "starttls":
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        if config.smtp_username:
            server.login(config.smtp_username, config.smtp_password)
        server.send_message(message, from_addr=config.sender, to_addrs=[config.to])
    except smtplib.SMTPAuthenticationError as exc:
        raise KindleSMTPError(
            "SMTP authentication failed. Check the SMTP username and app password."
        ) from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise KindleSMTPError(
            "The SMTP server refused the Kindle destination. Check "
            "SWARMHOLLER_KINDLE_TO and that the sender is on your Amazon "
            "Approved Personal Document Email List."
        ) from exc
    except smtplib.SMTPNotSupportedError as exc:
        raise KindleSMTPError(
            "The SMTP server does not support a requested feature (STARTTLS or "
            "AUTH). Check SWARMHOLLER_SMTP_SECURITY (starttls, ssl or none) and "
            "the SMTP username settings."
        ) from exc
    except smtplib.SMTPServerDisconnected as exc:
        raise KindleSMTPError(
            "The SMTP server disconnected before the message was sent. Try again."
        ) from exc
    except smtplib.SMTPException as exc:
        raise KindleSMTPError(
            f"SMTP error while sending the Kindle email ({type(exc).__name__}). "
            "Check the SMTP settings and try again."
        ) from exc
    except ssl.SSLError as exc:
        raise KindleSMTPError(
            "TLS negotiation with the SMTP server failed. Check the SMTP host, "
            "port and security mode (SWARMHOLLER_SMTP_SECURITY)."
        ) from exc
    except OSError as exc:
        raise KindleSMTPError(
            f"Could not reach the SMTP server at {config.smtp_host}:"
            f"{config.smtp_port}. Check SWARMHOLLER_SMTP_HOST, "
            "SWARMHOLLER_SMTP_PORT and your network connection."
        ) from exc
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def send_to_kindle(
    file_path: str | os.PathLike,
    title: object,
    *,
    config: KindleConfig | None = None,
    env: Mapping[str, str] | None = None,
    config_path: str | os.PathLike | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    convert: bool | None = None,
    convert_timeout: float | None = None,
) -> dict[str, Any]:
    """Email one completed download to the configured Kindle address.

    ``file_path`` must be an absolute path supplied by trusted server code (the
    completed download), never a raw tool argument.  ``title`` is the human
    title used for the Subject and the sanitized attachment filename.

    Configuration is loaded from env/TOML when ``config`` is omitted; ``env=``
    and ``config_path=`` exist for tests and dependency injection.  STARTTLS
    with certificate verification is used unless the configured security mode
    is ``ssl`` or ``none``.  Returns a JSON-serialisable dict without passwords
    or full email addresses.  Raises a :class:`KindleError` subclass on any
    expected failure; no credential is ever logged or included in a message.

    ``convert`` defaults to ``None``, which uses the ``convert`` setting from
    env/TOML (enabled unless ``SWARMHOLLER_KINDLE_CONVERT=0``).  Supported
    formats are always sent directly.  When conversion is enabled, an
    unsupported but convertible format (see
    ``kindle_convert.CONVERTIBLE_EXTENSIONS``) is converted with Calibre's
    ``ebook-convert`` to EPUB (PDF for DjVu) in a private temporary directory
    and the converted file is attached instead; the original is untouched.
    Pass ``convert=False`` to skip Calibre and raise
    :class:`KindleUnsupportedFormat` instead.  ``convert_timeout`` overrides
    the configured conversion timeout for this call (seconds, 1..600).

    Converted sends add ``converted=True``, ``converted_from`` (the original
    lowercase suffix, e.g. ``".mobi"``) and ``attachment_format`` (e.g.
    ``"epub"``) to the result; direct sends keep the original result keys.
    ``filename`` and ``size_bytes`` always describe the attachment actually
    emailed.
    """
    if config is not None and not isinstance(config, KindleConfig):
        raise TypeError("config must be a KindleConfig instance or None")
    if config is None:
        config = load_config(env=env, config_path=config_path)
    config.validate()
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not timeout > 0
    ):
        raise ValueError("timeout must be a positive number of seconds")
    if convert is not None and not isinstance(convert, bool):
        raise TypeError("convert must be a bool or None")
    allow_convert = config.convert if convert is None else convert
    if convert_timeout is None:
        conversion_timeout = config.convert_timeout
    else:
        if (
            isinstance(convert_timeout, bool)
            or not isinstance(convert_timeout, (int, float))
            or not convert_timeout > 0
        ):
            raise ValueError(
                "convert_timeout must be a positive number of seconds"
            )
        if convert_timeout > MAX_CONVERT_TIMEOUT:
            raise ValueError(
                f"convert_timeout must be at most {MAX_CONVERT_TIMEOUT} seconds"
            )
        conversion_timeout = convert_timeout

    source = _coerce_path(file_path)
    suffix = source.suffix.lower()
    converted_from: str | None = None
    attachment_format: str | None = None

    if suffix in SUPPORTED_EXTENSIONS:
        data, suffix, stem = _read_attachment(source, config.max_bytes)
    elif suffix in CONVERTIBLE_EXTENSIONS and allow_convert:
        # Check the original before running Calibre: existence, regular file,
        # non-empty and the same raw-attachment size cap as a direct send.
        _validate_regular_file(source, config.max_bytes)
        target_suffix = kindle_convert.target_suffix_for(suffix)
        converter_env = os.environ if env is None else env
        try:
            with kindle_convert.convert_for_kindle(
                source,
                target_suffix=target_suffix,
                timeout=conversion_timeout,
                max_bytes=config.max_bytes,
                env=converter_env,
            ) as conversion:
                data, attachment_suffix, _temp_stem = _read_attachment(
                    conversion.output_path, config.max_bytes
                )
        except kindle_convert.ConverterNotFound:
            raise KindleConversionUnavailable(
                _conversion_unavailable_message(suffix, target_suffix)
            ) from None
        except kindle_convert.ConversionTooLarge as exc:
            raise KindleFileTooLarge(
                _too_large_message(config.max_bytes, exc.size)
            ) from None
        except kindle_convert.ConversionError as exc:
            raise KindleConversionError(str(exc)) from None
        suffix = attachment_suffix
        stem = source.stem
        converted_from = source.suffix.lower()
        attachment_format = suffix.lstrip(".")
    else:
        raise KindleUnsupportedFormat(
            _unsupported_format_message(suffix, convert_enabled=allow_convert)
        )

    message, filename = _build_message(config, data, suffix, title, stem)
    _deliver(config, message, timeout)
    result: dict[str, Any] = {
        "sent": True,
        "destination": _mask_email(config.to),
        "sender": _mask_email(config.sender),
        "filename": filename,
        "size_bytes": len(data),
        "smtp_host": config.smtp_host,
        "smtp_security": config.smtp_security.lower(),
    }
    if converted_from is not None and attachment_format is not None:
        result["converted"] = True
        result["converted_from"] = converted_from
        result["attachment_format"] = attachment_format
    return result
