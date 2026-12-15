"""The mock server and the generated remote files behave as the tests of the library expect."""

from __future__ import annotations

import hashlib
import io
import tarfile
import time
import zipfile

import httpx
import py7zr
import pytest

from mock_server import parse_range

# --- parse_range ---------------------------------------------------------------


@pytest.mark.parametrize("header, expected", [
    (None, None),
    ("bytes=0-9", (0, 9)),
    ("bytes=90-", (90, 99)),
    ("bytes=-10", (90, 99)),
    ("bytes=-500", (0, 99)),
    ("bytes=95-500", (95, 99)),
    ("bytes=0-0,5-9", None),     # several ranges: ignored
    ("items=0-9", None),         # another unit: ignored
    ("bytes=-", None),
])
def test_parse_range(header, expected):
    assert parse_range(header, 100) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=5-4", "bytes=-0"])
def test_parse_range_out_of_bounds(header):
    with pytest.raises(ValueError):
        parse_range(header, 100)


# --- The server ----------------------------------------------------------------

PLAIN = "/plain-log/app.log"


def _file(mock_data, url: str) -> bytes:
    root, _ = mock_data
    return (root / url.lstrip("/")).read_bytes()


def test_whole_file(mock_server, mock_data):
    response = httpx.get(mock_server.url + PLAIN)
    assert response.status_code == 200
    assert response.content == _file(mock_data, PLAIN)
    assert response.headers["accept-ranges"] == "bytes"


def test_range(mock_server, mock_data):
    response = httpx.get(mock_server.url + PLAIN, headers={"Range": "bytes=100-199"})
    size = len(_file(mock_data, PLAIN))
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 100-199/{size}"
    assert response.content == _file(mock_data, PLAIN)[100:200]


def test_range_out_of_bounds(mock_server, mock_data):
    size = len(_file(mock_data, PLAIN))
    response = httpx.get(mock_server.url + PLAIN, headers={"Range": f"bytes={size}-"})
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{size}"


def test_head(mock_server, mock_data):
    response = httpx.head(mock_server.url + PLAIN)
    assert response.status_code == 200
    assert int(response.headers["content-length"]) == len(_file(mock_data, PLAIN))
    assert response.content == b""


def test_query_string_is_ignored(mock_server):
    response = httpx.get(mock_server.url + PLAIN + "?sig=abc&expires=1",
                         headers={"Range": "bytes=0-9"})
    assert response.status_code == 206


def test_if_range(mock_server):
    etag = httpx.head(mock_server.url + PLAIN).headers["etag"]
    same = httpx.get(mock_server.url + PLAIN, headers={"Range": "bytes=0-9", "If-Range": etag})
    other = httpx.get(mock_server.url + PLAIN, headers={"Range": "bytes=0-9", "If-Range": '"x"'})
    assert same.status_code == 206
    assert other.status_code == 200     # the file "changed": all of it


def test_not_found_and_outside_root(mock_server):
    assert httpx.get(mock_server.url + "/nothing").status_code == 404
    assert httpx.get(mock_server.url + "/../conftest.py").status_code == 404


def test_token(mock_server):
    mock_server.settings.token = "t0k"
    assert httpx.get(mock_server.url + PLAIN).status_code == 401
    good = httpx.get(mock_server.url + PLAIN, headers={"Authorization": "Bearer t0k"})
    assert good.status_code == 200


def test_fail_rate(mock_server):
    mock_server.settings.fail_rate = 1
    assert httpx.get(mock_server.url + PLAIN).status_code == 503


def test_drop_rate(mock_server):
    mock_server.settings.drop_rate = 1
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.get(mock_server.url + PLAIN)
    request = mock_server.stats.snapshot()["requests"][-1]
    assert request["dropped"]
    assert request["bytes_sent"] < request["last"] - request["first"] + 1


def test_rate_limit(mock_server):
    mock_server.settings.rate = 200_000             # 200 kB/s
    started = time.monotonic()
    response = httpx.get(mock_server.url + PLAIN, headers={"Range": "bytes=0-59999"})
    assert len(response.content) == 60_000
    assert time.monotonic() - started >= 0.2        # 60 kB at 200 kB/s, less the 100 ms burst


def test_stats(mock_server):
    httpx.get(mock_server.url + PLAIN, headers={"Range": "bytes=0-9"})
    stats = httpx.get(mock_server.url + "/_stats").json()
    assert stats["bytes_sent"] == 10
    assert stats["by_status"] == {"206": 1}
    assert stats["requests"][0]["first"] == 0 and stats["requests"][0]["last"] == 9


def test_settings_endpoint(mock_server):
    response = httpx.put(mock_server.url + "/_settings", json={"latency": 0.01})
    assert response.json()["latency"] == 0.01
    assert mock_server.settings.latency == 0.01
    assert httpx.put(mock_server.url + "/_settings", json={"nope": 1}).status_code == 400


# --- The generated remote files ------------------------------------------------


def _joined(mock_data, remote: dict) -> bytes:
    return b"".join(_file(mock_data, part["url"]) for part in remote["parts"])


def _remote(mock_data, name: str) -> dict:
    _, manifest = mock_data
    return next(r for r in manifest["remote_files"] if r["name"] == name)


def test_parts_match_manifest(mock_data):
    _, manifest = mock_data
    for remote in manifest["remote_files"]:
        assert sum(p["size"] for p in remote["parts"]) == remote["size"]
        for part in remote["parts"]:
            assert hashlib.sha256(_file(mock_data, part["url"])).hexdigest() == part["sha256"]


def test_multipart_files_have_several_parts(mock_data):
    assert len(_remote(mock_data, "bugreport-7z-split")["parts"]) == 3
    names = [p["url"].rsplit("/", 1)[1] for p in _remote(mock_data, "bugreport-zip-spanned")["parts"]]
    assert names == ["bugreport.z01", "bugreport.z02", "bugreport.zip"]


def test_split_7z_joins_into_one_archive(mock_data):
    data = _joined(mock_data, _remote(mock_data, "bugreport-7z-split"))
    with py7zr.SevenZipFile(io.BytesIO(data)) as archive:
        assert "android/radio.7z.001" in archive.getnames()


def test_encrypted_7z_needs_its_password(mock_data):
    remote = _remote(mock_data, "bugreport-7z-encrypted")
    data = _joined(mock_data, remote)
    with pytest.raises(py7zr.PasswordRequired):
        py7zr.SevenZipFile(io.BytesIO(data))
    with py7zr.SevenZipFile(io.BytesIO(data), password=remote["password"]) as archive:
        assert "README.txt" in archive.getnames()


def test_spanned_zip_offsets_count_from_each_part(mock_data):
    """Joined as they are, the parts are not a valid zip; with each entry's offset
    moved by the start of its part, they are, and every member reads back."""
    remote = _remote(mock_data, "bugreport-zip-spanned")
    parts = [_file(mock_data, p["url"]) for p in remote["parts"]]
    starts = [sum(len(p) for p in parts[:i]) for i in range(len(parts))]
    data = b"".join(parts)
    assert data[:4] == b"PK\x07\x08"

    archive = zipfile.ZipFile(io.BytesIO(data))
    assert any(info.volume > 0 for info in archive.infolist())
    # zipfile adds the same correction to every offset: the gap between where
    # the central directory is and where the end record says it is.
    end = data.rfind(b"PK\x05\x06")
    cd_size, cd_offset = int.from_bytes(data[end + 12:end + 16], "little"), \
        int.from_bytes(data[end + 16:end + 20], "little")
    correction = end - cd_size - cd_offset
    infos = archive.infolist()
    for info in infos:
        info.header_offset = info.header_offset - correction + starts[info.volume]
    # zipfile worked out where each entry ends (its "overlapped entries" check)
    # from the offsets it read. Work it out again from the corrected ones.
    cd_start = end - cd_size
    ordered = sorted(infos, key=lambda i: i.header_offset)
    for info, following in zip(ordered, ordered[1:] + [None]):
        info._end_offset = following.header_offset if following else cd_start
    assert archive.testzip() is None
    assert archive.read("README.txt").startswith(b"Bug report")


def test_tar_holds_every_member(mock_data):
    data = _joined(mock_data, _remote(mock_data, "bugreport-tar-xz"))
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as archive:
        names = archive.getnames()
    assert {"android/kernel.z01", "android/kernel.zip", "android/radio.7z.003",
            "android/notes.zip", "qnx/qnx01.tar.xz"} <= set(names)


def test_broken_report_lacks_parts(mock_data):
    remote = _remote(mock_data, "bugreport-broken-tar-gz")
    data = _joined(mock_data, remote)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        names = set(archive.getnames())
    assert "android/broken.7z.001" in names and "android/broken.7z.002" not in names
    assert remote["failed"] == ["android/broken.7z"]


def test_leaves_of_a_nested_tar_match_manifest(mock_data):
    remote = _remote(mock_data, "bugreport-tar-gz")
    data = _joined(mock_data, remote)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as outer:
        inner_bytes = outer.extractfile("android/logcat001.tar.gz").read()
    with tarfile.open(fileobj=io.BytesIO(inner_bytes), mode="r:gz") as inner:
        log = inner.extractfile("logcat.txt").read()
    expected = remote["leaves"]["android/logcat001.tar.gz/logcat.txt"]
    assert hashlib.sha256(log).hexdigest() == expected["sha256"]


# --- validators, and a file that changes under the server (phase 06) ------------------------------

def _own_file(mock_server, mock_data, data: bytes = b"0123456789" * 10) -> str:
    folder = mock_data[0] / "mock-own"
    folder.mkdir(exist_ok=True)
    (folder / "f.bin").write_bytes(data)
    return mock_server.url + "/mock-own/f.bin"


def test_replace_file_changes_the_bytes_the_etag_and_the_last_modified(mock_server, mock_data):
    url = _own_file(mock_server, mock_data)
    before = httpx.head(url).headers
    mock_server.replace_file("mock-own/f.bin", b"abcdefghij" * 10)       # the same size
    after = httpx.head(url).headers
    assert after["etag"] != before["etag"] and after["last-modified"] != before["last-modified"]
    assert httpx.get(url, headers={"Range": "bytes=0-9"}).content == b"abcdefghij"
    changed = httpx.get(url, headers={"Range": "bytes=0-9", "If-Range": before["etag"]})
    assert changed.status_code == 200 and changed.content == b"abcdefghij" * 10
    changed = httpx.get(url, headers={"Range": "bytes=0-9", "If-Range": before["last-modified"]})
    assert changed.status_code == 200
    same = httpx.get(url, headers={"Range": "bytes=0-9", "If-Range": after["last-modified"]})
    assert same.status_code == 206


def test_replace_file_refuses_a_path_that_leaves_the_folder(mock_server):
    with pytest.raises(ValueError):
        mock_server.replace_file("../escape", b"x")


def test_the_etag_setting_gives_a_weak_or_no_etag_and_a_weak_etag_never_matches(mock_server, mock_data):
    url = _own_file(mock_server, mock_data)
    mock_server.settings.etag = "weak"
    weak = httpx.head(url).headers["etag"]
    assert weak.startswith("W/")
    assert httpx.get(url, headers={"Range": "bytes=0-9", "If-Range": weak}).status_code == 200
    mock_server.settings.etag = "none"
    assert "etag" not in httpx.head(url).headers
    mock_server.settings.last_modified = False
    assert "last-modified" not in httpx.head(url).headers


def test_the_stats_record_the_if_range_header(mock_server, mock_data):
    url = _own_file(mock_server, mock_data)
    mock_server.stats.reset()
    httpx.get(url, headers={"Range": "bytes=0-9", "If-Range": '"x"'})
    httpx.get(url, headers={"Range": "bytes=0-9"})
    assert [r["if_range"] for r in mock_server.stats.snapshot()["requests"]] == ['"x"', None]


def test_a_held_range_waits_until_it_is_released(mock_server, mock_data):
    import threading
    got: list[int] = []

    def ask(range_header: str) -> None:
        got.append(httpx.get(mock_server.url + PLAIN, headers={"Range": range_header}, timeout=10).status_code)

    with mock_server.hold(PLAIN, first=1000) as hold:
        other = threading.Thread(target=ask, args=("bytes=0-99",))
        held = threading.Thread(target=ask, args=("bytes=900-1100",))
        other.start()
        other.join(5)
        assert got == [206] and not hold.wait_hit(0)          # a range before the hold is served
        held.start()
        assert hold.wait_hit(5)
        held.join(0.3)
        assert held.is_alive() and got == [206]               # this one waits
    held.join(5)
    assert got == [206, 206]
