"""Retrieve one DOI from a scimag ZIP. Only the digest-matched PDF is published."""

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import archive_map
import gather_manifests
import job_control
import retrieval
import scimag
from manifests import verify

RESERVE = 512 * 1024**2


def select(path, btih, zip_name):
    listing = verify(path, btih)
    matches = re.findall(
        rb"^ *([0-9]+)\|\./(?:[^\r\n]+/)?"
        + re.escape(zip_name.encode())
        + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
        listing,
        re.M,
    )
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous scimag ZIP in manifest")
    idx, size = matches[0]
    return int(idx), int(size.replace(b",", b""))


def _member(zf, digest):
    # Scan untrusted member bytes without ever using their names as filesystem paths.
    for info in zf.infolist():
        job_control.check_cancelled()
        if info.is_dir():
            continue
        with zf.open(info) as data:
            head = data.read(1024)
            if b"%PDF-" not in head:
                continue
            md5 = hashlib.md5(head)
            while block := data.read(1024 * 1024):
                job_control.check_cancelled()
                md5.update(block)
            if md5.hexdigest() == digest:
                return info
    raise ValueError("No PDF matched this scimag MD5")


def _publish(archive, target, digest):
    payload = archive.parent / "paper"
    try:
        with ZipFile(archive) as zf:
            info = _member(zf, digest)
            if shutil.disk_usage(target.parent).free < info.file_size + RESERVE:
                raise OSError("Insufficient disk space for PDF")
            with zf.open(info) as data, payload.open("xb") as out:
                while block := data.read(1024 * 1024):
                    job_control.check_cancelled()
                    out.write(block)
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Unreadable scimag ZIP") from exc
    with payload.open("rb") as f:
        if hashlib.file_digest(f, "md5").hexdigest() != digest:
            raise ValueError("Extracted PDF hash mismatch")
    job_control.check_cancelled()
    payload.chmod(0o600)
    os.link(payload, target)
    return target


def _manifest(hit):
    record = archive_map.inventory(scimag.ROOT / "torrents.json").get(hit["name"])
    if record is None or record[2] != "scihub":
        raise ValueError("No unique matching scimag release")
    btih, name, _, url = record
    path = scimag.ROOT / name
    if not path.exists():
        gather_manifests.CACHE.mkdir(exist_ok=True)
        path = gather_manifests.CACHE / (btih + ".torrent")
        if not path.exists():
            gather_manifests.fetch({"url": url}, path, "20261210000000")
    return path, btih


def download(doi, folder, timeout=600):
    job_control.check_cancelled()
    hits = [h for h in scimag.lookup(doi) if re.fullmatch("[a-f0-9]{32}", h["md5"])]
    if len(hits) != 1:
        raise ValueError("No unique scimag record with a known MD5")
    hit = hits[0]
    target = Path(folder) / (hit["md5"] + ".pdf")
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    if timeout <= 0:
        raise ValueError("Timeout must be positive")
    job_control.check_cancelled()
    path, btih = _manifest(hit)
    job_control.check_cancelled()
    idx, size = select(path, btih, hit["zip_name"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target.parent).free < size + RESERVE:
        raise OSError("Insufficient disk space for scimag ZIP")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".swarmholler-") as tmp:
        archive = retrieval.transfer(path, idx, Path(tmp).resolve(), timeout)
        job_control.check_cancelled()
        if (
            archive.is_symlink()
            or not archive.is_file()
            or archive.stat().st_size != size
        ):
            raise ValueError("Selected ZIP missing or wrong size")
        return _publish(archive, target, hit["md5"])
