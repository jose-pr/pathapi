"""Every `OSError` the package raises about a path has `errno`, `strerror` and
`filename`, as the ones `os` raises do."""

from __future__ import annotations

import errno
import io
import tarfile
import urllib.parse
import zipfile

import pytest

from pathapi import LocalPath
from pathapi.archive import TarPath, ZipPath, make_archive
from pathapi.ftp import FTPBackend, FTPPath
from pathapi.http import HTTPStatusError, translate_errors
from pathapi.http._deadline import Deadline
from pathapi.mempath import MemPath, MemPathBackend
from pathapi.protocols import _moving
from pathapi.sync import _replace


def check(info, code, path):
    error = info.value
    assert error.errno == code
    assert error.strerror
    assert error.filename == str(path)


@pytest.fixture
def zip_root(tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("file", b"x")
        out.writestr("folder/inner", b"y")
    return ZipPath("", archive=archive)


@pytest.mark.parametrize(
    "name, call",
    [
        ("missing", lambda path: path.stat()),
        ("missing", lambda path: path.read_bytes()),
        ("missing", lambda path: path.open("rb")),
        ("missing", lambda path: list(path.iterdir())),
        ("missing", lambda path: path.readlink()),
        ("missing", lambda path: path.unlink()),
        ("missing", lambda path: path.rmdir()),
        ("missing", lambda path: path.rename(path.with_name("other"))),
        ("missing/inner", lambda path: path.write_bytes(b"x")),
    ],
    ids=[
        "stat",
        "read_bytes",
        "open",
        "iterdir",
        "readlink",
        "unlink",
        "rmdir",
        "rename",
        "write",
    ],
)
def test_a_missing_zip_member(zip_root, name, call):
    path = zip_root / name

    with pytest.raises(FileNotFoundError) as info:
        call(path)

    assert info.value.errno == errno.ENOENT
    assert info.value.strerror
    # A write reports the parent that is missing, as `open()` of one does.
    assert info.value.filename in (str(path), str(path.parent))


@pytest.mark.parametrize(
    "name, call",
    [
        ("file", lambda path: path.open("xb")),
        ("file", lambda path: path.mkdir()),
        ("folder", lambda path: path.mkdir()),
        ("", lambda path: path.mkdir()),
    ],
    ids=["open-x", "mkdir-file", "mkdir-folder", "mkdir-root"],
)
def test_an_existing_zip_member(zip_root, name, call):
    path = zip_root / name if name else zip_root

    with pytest.raises(FileExistsError) as info:
        call(path)

    check(info, errno.EEXIST, path)


@pytest.mark.parametrize(
    "call", [lambda path: path.stat(), lambda path: path.read_bytes()]
)
def test_a_missing_tar_member(tmp_path, call):
    with tarfile.open(tmp_path / "a.tar", "w"):
        pass
    path = TarPath("missing", archive=tmp_path / "a.tar")

    with pytest.raises(FileNotFoundError) as info:
        call(path)

    check(info, errno.ENOENT, path)


def test_a_tar_member_with_no_content_to_read(tmp_path):
    with tarfile.open(tmp_path / "a.tar", "w") as out:
        member = tarfile.TarInfo("pipe")
        member.type = tarfile.FIFOTYPE
        out.addfile(member, io.BytesIO())
    path = TarPath("pipe", archive=tmp_path / "a.tar")

    with pytest.raises(IsADirectoryError) as info:
        path.read_bytes()

    check(info, errno.EISDIR, path)


def test_an_archive_of_a_missing_source(tmp_path):
    source = LocalPath(tmp_path / "missing")

    with pytest.raises(FileNotFoundError) as info:
        make_archive(source, "zip", LocalPath(tmp_path / "a.zip"))

    check(info, errno.ENOENT, source)


@pytest.fixture(params=["local", "memory"])
def tree(request, tmp_path):
    """`file`, `other` and the folders `folder` and `second`."""
    if request.param == "local":
        root = LocalPath(tmp_path)
    else:
        root = MemPath("/", backend=MemPathBackend())
    (root / "file").write_bytes(b"x")
    (root / "other").write_bytes(b"y")
    (root / "folder").mkdir()
    (root / "second").mkdir()
    (root / "second" / "inner").write_bytes(b"z")
    return root


@pytest.mark.parametrize(
    "source, target, operation, keywords, error, code",
    [
        ("file", "other", "copy", {}, FileExistsError, errno.EEXIST),
        ("file", "folder", "copy", {}, IsADirectoryError, errno.EISDIR),
        ("second", "other", "copy", {"recursive": True}, FileExistsError, errno.EEXIST),
        (
            "second",
            "folder",
            "copy",
            {"recursive": True},
            FileExistsError,
            errno.EEXIST,
        ),
        ("file", "other", "move", {}, FileExistsError, errno.EEXIST),
        (
            "file",
            "folder",
            "move",
            {"overwrite": True},
            IsADirectoryError,
            errno.EISDIR,
        ),
    ],
    ids=[
        "copy-onto-a-file",
        "copy-a-file-onto-a-folder",
        "copy-a-folder-onto-a-file",
        "copy-a-folder-onto-a-folder",
        "move-onto-a-file",
        "move-a-file-onto-a-folder",
    ],
)
def test_copy_and_move_onto_what_is_there(
    tree, source, target, operation, keywords, error, code
):
    with pytest.raises(error) as info:
        getattr(tree / source, operation)(tree / target, **keywords)

    check(info, code, tree / target)


@pytest.mark.parametrize(
    "target, keywords, error, code",
    [
        ("other", {}, FileExistsError, errno.EEXIST),
        ("folder", {"overwrite": True}, IsADirectoryError, errno.EISDIR),
    ],
)
def test_copying_a_link_onto_what_is_there(tmp_path, target, keywords, error, code):
    root = LocalPath(tmp_path)
    (root / "other").write_bytes(b"y")
    (root / "folder").mkdir()
    try:
        (root / "link").symlink_to("elsewhere")
    except OSError:
        pytest.skip("this system cannot make symlinks")

    with pytest.raises(error) as info:
        (root / "link").copy(root / target, follow_symlinks=False, **keywords)

    check(info, code, root / target)


@pytest.fixture
def ftp_root(ftp_server):
    parts = urllib.parse.urlsplit(ftp_server)
    backend = FTPBackend(
        parts.hostname,
        parts.port,
        user=parts.username,
        password=parts.password,
        timeout=10,
    )
    try:
        yield FTPPath("/", backend=backend)
    finally:
        backend.close()


@pytest.mark.parametrize(
    "call", [lambda path: path.stat(), lambda path: path.read_bytes()]
)
def test_a_missing_ftp_file(ftp_root, call):
    path = ftp_root / "missing"

    with pytest.raises(FileNotFoundError) as info:
        call(path)

    check(info, errno.ENOENT, path)


def test_an_existing_ftp_file(ftp_root):
    path = ftp_root / "there"
    path.write_bytes(b"x")

    with pytest.raises(FileExistsError) as info:
        path.open("xb")

    check(info, errno.EEXIST, path)


@pytest.mark.parametrize(
    "raised, expected, code",
    [
        (TimeoutError("slow"), TimeoutError, errno.ETIMEDOUT),
        (ConnectionError("gone"), ConnectionError, errno.ECONNABORTED),
        (
            ConnectionResetError(errno.ECONNRESET, "reset"),
            ConnectionError,
            errno.ECONNRESET,
        ),
    ],
    ids=["timeout", "connection", "reset"],
)
def test_a_failed_request_names_its_subject(raised, expected, code):
    with pytest.raises(expected) as info:
        with translate_errors("http://host/x"):
            raise raised

    assert type(info.value) is expected
    check(info, code, "http://host/x")
    assert "http://host/x" in info.value.strerror


def test_a_failing_status_names_its_subject():
    class Reply:
        status = 502
        reason = "Bad Gateway"

    with pytest.raises(OSError) as info:
        with translate_errors("http://host/x"):
            raise HTTPStatusError(Reply())

    check(info, errno.EIO, "http://host/x")
    assert info.value.strerror.startswith("HTTP Error 502 Bad Gateway")


def test_a_passed_deadline_has_an_errno():
    deadline = Deadline(1e-9, "GET http://host/x", "http://host/x")
    deadline._at = 0

    with pytest.raises(TimeoutError) as info:
        deadline.check()

    check(info, errno.ETIMEDOUT, "http://host/x")
    assert "deadline of GET http://host/x passed" in info.value.strerror


class Failing:
    """A path whose every change is refused."""

    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name

    def rename(self, target):
        raise PermissionError(errno.EACCES, "no")

    def is_dir(self):
        return False

    def is_symlink(self):
        return False

    def unlink(self, missing_ok=False):
        raise PermissionError(errno.EACCES, "no")


@pytest.mark.parametrize(
    "step",
    [
        lambda: _moving._put_back(Failing("/aside"), Failing("/t"), ValueError("x")),
        lambda: _moving._discard(Failing("/aside"), Failing("/t")),
    ],
    ids=["put-back", "discard"],
)
def test_a_move_that_cannot_clean_up_names_the_target(step):
    with pytest.raises(OSError) as info:
        step()

    assert type(info.value) is OSError
    check(info, errno.EIO, "/t")
    assert "/aside" in info.value.strerror


@pytest.mark.parametrize(
    "cause, code, expected",
    [
        (ValueError("x"), errno.EIO, OSError),
        (PermissionError(errno.EACCES, "no"), errno.EACCES, PermissionError),
    ],
)
def test_the_only_copy_of_a_file_is_named(cause, code, expected):
    error = _replace._only_copy(cause, Failing("/temp"), Failing("/t"))

    assert type(error) is expected
    assert (error.errno, error.filename) == (code, "/t")
    assert "/temp" in error.strerror
