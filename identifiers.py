"""Offline ISBN-10/ISBN-13 parsing shared by the local catalogs.

Only checksum-valid ISBNs are recognized. DOI parsing lives in
``scry_lookup.parse_doi`` and is deliberately not touched here.
"""

import re

PREFIX = re.compile(r"^isbn(?:[-\s]?(?:10|13))?\s*:?\s*", re.IGNORECASE)
SEPARATORS = re.compile(r"[-\u2010-\u2015\s]+")
SPLIT = re.compile(r"[,;\n|]+")
ISBN10 = re.compile(r"[0-9]{9}[0-9X]")
ISBN13 = re.compile(r"97[89][0-9]{10}")


def _check_10(base):
    total = sum((10 - index) * int(digit) for index, digit in enumerate(base))
    check = (11 - total % 11) % 11
    return "X" if check == 10 else str(check)


def _check_13(base):
    total = sum(
        int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(base)
    )
    return str((10 - total % 10) % 10)


def isbn_forms(value):
    """Return the matching canonical ISBN forms for a valid ISBN query.

    Accepts an ISBN-10 or ISBN-13, optionally hyphenated or spaced and with
    a case-insensitive ``isbn:``, ``isbn-10:`` or ``isbn-13:`` prefix. The
    canonical ISBN-13 comes first; the equivalent ISBN-10 follows for
    978-prefixed ISBN-13 values (979 has no ISBN-10 form). Returns ``()``
    when the text is not an ISBN or its checksum is invalid.
    """
    if not isinstance(value, str):
        return ()
    compact = SEPARATORS.sub("", PREFIX.sub("", value.strip())).upper()
    if ISBN10.fullmatch(compact):
        if _check_10(compact[:9]) != compact[9]:
            return ()
        thirteen = "978" + compact[:9]
        return (thirteen + _check_13(thirteen), compact)
    if ISBN13.fullmatch(compact):
        if _check_13(compact[:12]) != compact[12]:
            return ()
        if compact.startswith("978"):
            ten = compact[3:12]
            return (compact, ten + _check_10(ten))
        return (compact,)
    return ()


def parse_isbn(value):
    """Return ``(isbn13, isbn10)`` for a valid ISBN, else ``None``.

    ``isbn10`` is ``None`` for 979-prefixed ISBN-13 values, which have no
    ISBN-10 equivalent.
    """
    forms = isbn_forms(value)
    if not forms:
        return None
    return forms[0], forms[1] if len(forms) == 2 else None


def isbn_forms_in(value):
    """Return every canonical ISBN form found in a metadata value.

    This is the tolerant reader for catalog metadata such as Anna's Archive
    ``identifiers_unified`` fields. Unlike :func:`isbn_forms`, which expects
    one whole value to be an ISBN, a string may hold several ISBNs separated
    by commas, semicolons, newlines, pipes or whitespace, and stray non-ISBN
    text is ignored. Lists, tuples, sets and the values of dicts are walked
    recursively. Forms are deduplicated in first-seen order; invalid
    checksums and non-string values are skipped.
    """
    found = {}

    def collect(text):
        direct = isbn_forms(text)
        if direct:
            found.update(dict.fromkeys(direct))
            return
        for part in SPLIT.split(text):
            direct = isbn_forms(part)
            if direct:
                found.update(dict.fromkeys(direct))
                continue
            for word in part.split():
                found.update(dict.fromkeys(isbn_forms(word)))

    def walk(item):
        if isinstance(item, str):
            collect(item)
        elif isinstance(item, dict):
            for nested in item.values():
                walk(nested)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for nested in item:
                walk(nested)

    walk(value)
    return tuple(found)
