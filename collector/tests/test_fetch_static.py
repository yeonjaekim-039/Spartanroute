import io
import os
import zipfile

import pytest

from collector import fetch_static
from collector.fetch_static import archive, feed_version_of


def gtfs_zip(version: str | None = "20261103", extra: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("trips.txt", "route_id,service_id,trip_id\n22,72914,T1\n" + extra)
        z.writestr("stop_times.txt", "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n")
        if version is not None:
            # BOM + CRLF, like real 511 files
            z.writestr("feed_info.txt",
                       "﻿feed_publisher_name,feed_version\r\n511 SF Bay," + version + "\r\n")
    return buf.getvalue()


def test_feed_version_from_feed_info():
    assert feed_version_of(gtfs_zip("20261103")) == "20261103"


def test_feed_version_is_filename_safe():
    assert feed_version_of(gtfs_zip("2026/11 03")) == "2026_11_03"
    assert feed_version_of(gtfs_zip("../..")).startswith("sha-")


def test_feed_version_falls_back_to_hash():
    v = feed_version_of(gtfs_zip(version=None))
    assert v.startswith("sha-") and len(v) == 16


def test_rejects_non_zip_and_non_gtfs():
    with pytest.raises(ValueError, match="not a zip"):
        feed_version_of(b'{"error": "invalid api_key"}')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "hi")
    with pytest.raises(ValueError, match="missing trips.txt"):
        feed_version_of(buf.getvalue())


def test_archive_layout_and_dedupe(tmp_path):
    content = gtfs_zip("20261103")
    path, created = archive(content, "SC", str(tmp_path))
    assert created and path == str(tmp_path / "SC" / "20261103.zip")
    assert open(path, "rb").read() == content

    again, created = archive(content, "SC", str(tmp_path))
    assert (again, created) == (path, False)
    assert sorted(os.listdir(tmp_path / "SC")) == ["20261103.zip"]  # no temp files left


def test_same_version_different_bytes_is_kept_not_overwritten(tmp_path):
    first, _ = archive(gtfs_zip("20261103"), "SC", str(tmp_path))
    changed = gtfs_zip("20261103", extra="22,72914,T2\n")
    second, created = archive(changed, "SC", str(tmp_path))
    assert created and second != first
    assert os.path.basename(second).startswith("20261103-")
    assert open(first, "rb").read() == gtfs_zip("20261103")  # original untouched
    assert archive(changed, "SC", str(tmp_path)) == (second, False)


def test_new_version_is_added_alongside(tmp_path):
    archive(gtfs_zip("20261103"), "SC", str(tmp_path))
    archive(gtfs_zip("20261201"), "SC", str(tmp_path))
    assert sorted(os.listdir(tmp_path / "SC")) == ["20261103.zip", "20261201.zip"]


def test_cli_import(tmp_path, capsys):
    src = tmp_path / "vta.zip"
    src.write_bytes(gtfs_zip("20261103"))
    out = tmp_path / "gtfs"
    assert fetch_static.main(["--out", str(out), "--import", f"sc={src}"]) == 0
    assert (out / "SC" / "20261103.zip").exists()
    assert "SC: saved" in capsys.readouterr().out


def test_cli_download_failure_is_reported(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("API_511_KEY", "k")
    monkeypatch.setattr(fetch_static, "download", lambda key, op: b"<html>rate limited</html>")
    assert fetch_static.main(["--out", str(tmp_path), "SC"]) == 1
    assert "SC: FAILED" in capsys.readouterr().err
    assert not (tmp_path / "SC").exists()  # nothing created for a bad download
