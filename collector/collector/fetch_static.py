"""Download static GTFS schedules (stops, routes, timetables) from 511.org
and archive them by feed_version.

You need these to (a) load OpenTripPlanner and (b) compute delay for feeds
that only report predicted times (VTA reports no delays at all). Trip IDs can
change between schedule versions, so every version is kept: scoring picks the
one whose feed_start_date..feed_end_date covers the service date.

Layout (nothing is ever deleted or overwritten):
    <out>/<agency>/<feed_version>.zip
    <out>/<agency>/<feed_version>-<sha12>.zip   same version label, different bytes

Usage:
    python -m collector.fetch_static --out data/gtfs              # download SC and BA
    python -m collector.fetch_static --out data/gtfs SC           # just VTA
    python -m collector.fetch_static --out data/gtfs \\
        --import SC=data/otp/vta-gtfs.zip --import BA=data/otp/bart-gtfs.zip
                                                  # archive existing zips, no download

Run weekly (see README). Each download is one 511 request per agency.
Exit status is non-zero if any agency failed, so cron can report it.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import os
import re
import sys
import tempfile
import zipfile

import requests

from .feed import BASE_URL, USER_AGENT

REQUIRED_FILES = ("trips.txt", "stop_times.txt")


def download(api_key: str, operator_id: str) -> bytes:
    resp = requests.get(
        f"{BASE_URL}/datafeeds",
        params={"api_key": api_key, "operator_id": operator_id},
        headers={"User-Agent": USER_AGENT},
        timeout=120,
    )
    resp.raise_for_status()
    return resp.content


def feed_version_of(content: bytes) -> str:
    """feed_info.txt's feed_version, made safe for a filename.

    Falls back to a content hash when the feed has no version. Raises ValueError
    if the bytes aren't a usable GTFS zip (e.g. 511 returned an error page)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"not a zip file ({len(content)} bytes)") from exc
    with zf:
        names = set(zf.namelist())
        missing = [n for n in REQUIRED_FILES if n not in names]
        if missing:
            raise ValueError(f"not a GTFS feed, missing {', '.join(missing)}")
        version = ""
        if "feed_info.txt" in names:
            with zf.open("feed_info.txt") as f:
                rows = list(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")))
            if rows:
                version = (rows[0].get("feed_version") or "").strip()
    version = re.sub(r"[^A-Za-z0-9._-]", "_", version).strip("._")
    return version or "sha-" + hashlib.sha256(content).hexdigest()[:12]


def archive(content: bytes, agency: str, root: str) -> tuple[str, bool]:
    """Store one GTFS zip under root/agency/. Returns (path, newly_written).

    Same version + same bytes: nothing written. Same version label + different
    bytes: kept side by side with a hash suffix, never overwritten."""
    version = feed_version_of(content)
    sha = hashlib.sha256(content).hexdigest()
    directory = os.path.join(root, agency)
    os.makedirs(directory, exist_ok=True)

    for name in (f"{version}.zip", f"{version}-{sha[:12]}.zip"):
        path = os.path.join(directory, name)
        if not os.path.exists(path):
            _write_atomic(path, content)
            return path, True
        with open(path, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() == sha:
                return path, False
    raise RuntimeError(f"hash collision archiving {agency} {version}")  # unreachable


def _write_atomic(path: str, content: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _report(agency: str, path: str, created: bool, size: int) -> None:
    state = "saved" if created else "unchanged, already have"
    print(f"{agency}: {state} {path} ({size / 1e6:.1f} MB)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("operators", nargs="*", help="511 operator IDs (default: SC BA)")
    parser.add_argument("--out", default="data/gtfs")
    parser.add_argument(
        "--import", dest="imports", action="append", default=[], metavar="AGENCY=PATH",
        help="archive an existing zip instead of downloading (repeatable)",
    )
    args = parser.parse_args(argv)

    failures = 0

    if args.imports:
        if args.operators:
            parser.error("give either operators to download or --import, not both")
        for item in args.imports:
            agency, sep, path = item.partition("=")
            if not sep or not agency or not path:
                parser.error(f"--import expects AGENCY=PATH, got {item!r}")
            try:
                with open(path, "rb") as f:
                    content = f.read()
                saved, created = archive(content, agency.upper(), args.out)
                _report(agency.upper(), saved, created, len(content))
            except (OSError, ValueError) as exc:
                print(f"{agency}: FAILED {path}: {exc}", file=sys.stderr)
                failures += 1
        return 1 if failures else 0

    api_key = os.environ.get("API_511_KEY", "").strip()
    if not api_key:
        print("API_511_KEY is not set", file=sys.stderr)
        return 1
    for op in args.operators or ["SC", "BA"]:
        try:
            content = download(api_key, op)
            saved, created = archive(content, op, args.out)
            _report(op, saved, created, len(content))
        except (requests.RequestException, OSError, ValueError) as exc:
            print(f"{op}: FAILED: {exc}", file=sys.stderr)
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
