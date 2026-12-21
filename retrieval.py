"""Fetch one catalogued file into a private staging directory."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import job_control
from manifests import verify


def select(path, hit):
    if hit.get("match_hash"):
        from archive_map import entries

        matches = [
            (i, size)
            for i, size, digest, _ in entries(path, hit["btih"])
            if digest == hit["md5"]
        ]
        if len(matches) != 1:
            raise ValueError("No unique MD5 in this release")
        return matches[0]
    if hit.get("native_file"):
        listing = verify(path, hit["btih"])
        filename = re.escape(hit["native_file"].removeprefix("./").encode())
        matches = re.findall(
            rb"^ *([0-9]+)\|\./(?:[^\r\n]*/)?"
            + filename
            + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
            listing,
            re.M,
        )
        if len(matches) != 1:
            raise ValueError("No unique native filename in release")
        return int(matches[0][0]), int(matches[0][1].replace(b",", b""))
    if "group_name" in hit:
        from archive_map import select as select_hash

        return select_hash(path, hit)
    listing = verify(path, hit["btih"])
    source_id = (
        re.escape(hit["file_aacid"].encode())
        if hit.get("file_aacid")
        else str(int(hit["source_id"])).encode()
    )
    matches = re.findall(
        rb"^ *([0-9]+)\|\./[^\r\n]*/"
        + source_id
        + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
        listing,
        re.M,
    )
    if len(matches) != 1:
        raise ValueError(
            "No unique file path for this source ID. Refusing to download a whole release."
        )
    index, length = matches[0]
    return int(index), int(length.replace(b",", b""))


def destination(hit, folder):
    md5 = hit["md5"]
    if not re.fullmatch("[0-9a-f]{32}", md5):
        raise ValueError("Invalid catalog MD5")
    ext = (hit.get("format") or "").lower()
    if ext not in {
        "pdf",
        "epub",
        "mobi",
        "djvu",
        "djv",
        "fb2",
        "fb2.zip",
        "azw",
        "azw3",
        "txt",
        "rtf",
        "lit",
        "cbz",
        "cbr",
        "zip",
        "doc",
        "docx",
        "chm",
        "odt",
    }:
        ext = "bin"
    return folder / (md5 + "." + ext)


def transfer(path, index, stage, timeout, local=False):
    job_control.check_cancelled()
    stage = stage.resolve()
    payload = stage / "book"
    options = (
        [
            "--disable-ipv6=true",
            "--enable-dht=false",
            "--enable-dht6=false",
            "--enable-peer-exchange=false",
            "--interface=127.0.0.1",
        ]
        if local
        else ["--enable-dht=true"]
    )
    command = [
        "aria2c",
        "--no-conf",
        "--file-allocation=none",
        "--seed-time=0",
        "--allow-overwrite=false",
        "--auto-file-renaming=false",
        "--bt-enable-lpd=false",
        "--follow-torrent=false",
        "--follow-metalink=false",
        "--enable-mmap=false",
        "--summary-interval=15",
        f"--dir={stage}",
        f"--select-file={index}",
        f"--index-out={index}=book",
        *options,
        str(path.resolve()),
    ]
    if job_control.cancellation_event() is None:
        # Outside a job keep the exact historical subprocess.run path (tests
        # patch it and synchronous CLI use needs no cancellation plumbing).
        subprocess.run(command, check=True, timeout=timeout)
    else:
        job_control.run_cancellable(command, check=True, timeout=timeout)
    job_control.check_cancelled()
    return payload


def download(path, hit, folder, timeout=600, *, local=False):
    job_control.check_cancelled()
    target = destination(hit, folder)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Already exists: {target}")
    index, size = select(path, hit)
    job_control.check_cancelled()
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < size + 512 * 1024**2:
        raise OSError("Insufficient space for this file and 512 MiB of headroom")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".swarmholler-") as tmp:
        stage = Path(tmp).resolve()
        job_control.check_cancelled()
        payload = transfer(path, index, stage, timeout, local)
        job_control.check_cancelled()
        if (
            payload.is_symlink()
            or not payload.is_file()
            or payload.stat().st_size != size
        ):
            raise ValueError("Selected file missing or wrong size")
        digest = hashlib.md5()
        with payload.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                job_control.check_cancelled()
                digest.update(block)
        if digest.hexdigest() != hit["md5"]:
            raise ValueError("Catalog MD5 mismatch. Download discarded.")
        payload.chmod(0o600)
        job_control.check_cancelled()
        os.link(payload, target)
        if job_control.is_cancelled():
            # A cancel that raced with publishing must not leave a verified
            # file behind while the job is recorded as cancelled.
            target.unlink(missing_ok=True)
            job_control.check_cancelled()
    try:
        job_control.check_cancelled()
    except job_control.JobCancelled:
        target.unlink(missing_ok=True)
        raise
    return target
