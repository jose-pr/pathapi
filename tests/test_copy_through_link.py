"""A recursive copy, move or sync whose target reaches into its own source
through a symlink, on a class that compares its paths by name: refused as it is
for local files, with one `resolve()` of each side per operation."""

from __future__ import annotations

import errno
import stat

import pytest

from pathapi import FileStat
from pathapi.mempath import MemPath, MemPathBackend
from pathapi.sync import PathSyncer


class LinkTree(MemPathBackend):
    """A `MemPath` tree that also holds symlinks, by the names of the link."""

    def __init__(self):
        super().__init__()
        self.links: "dict[tuple[str, ...], str]" = {}
        #: Paths `resolve()` was asked about.
        self.resolved: "list[str]" = []


class LinkPath(MemPath):
    """A `MemPath` whose links are followed by I/O and, as on a server, by
    nothing that compares names."""

    __slots__ = ()

    def _followed(self, *, final: bool) -> "list[str]":
        """The names of this path with its links applied; the last one too
        when `final`."""
        done: "list[str]" = []
        pending = [name for name in self.segments if name][::-1]
        for _ in range(1000):
            if not pending:
                return done
            name = pending.pop()
            if name == "..":
                del done[-1:]
                continue
            text = self.backend.links.get((*done, name))
            if text is None or (not pending and not final):
                done.append(name)
                continue
            if text.startswith("/"):
                done = []
            pending.extend(part for part in reversed(text.split("/")) if part)
        raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(self))

    def _at(self, names) -> MemPath:
        return MemPath("/" + "/".join(names), backend=self.backend)

    def _parent_container(self):
        return self._at(self._followed(final=True))._parent_container()

    def stat(self, *, follow_symlinks=True):
        if not follow_symlinks:
            names = self._followed(final=False)
            if tuple(names) in self.backend.links:
                return FileStat(st_mode=stat.S_IFLNK | 0o777)
        return super().stat()

    def readlink(self):
        names = tuple(self._followed(final=False))
        if names not in self.backend.links:
            raise OSError(errno.EINVAL, "Invalid argument", str(self))
        return self.with_segments(self.backend.links[names])

    def _symlink_to(self, target, target_is_directory=False):
        self.backend.links[tuple(self._followed(final=False))] = target.as_posix()

    def iterdir(self):
        yield from super().iterdir()
        here = tuple(self._followed(final=True))
        for names in list(self.backend.links):
            if names[:-1] == here:
                yield self.with_segments(*self.segments, names[-1])

    def resolve(self, strict=False):
        self.backend.resolved.append(self.as_posix())
        return super().resolve(strict)


@pytest.fixture
def root():
    """`/d` holding `a` and `sub/b`, `/ln` pointing at `d`, `/other`."""
    root = LinkPath("/", backend=LinkTree())
    (root / "d" / "sub").mkdir(parents=True)
    (root / "d" / "a").write_bytes(b"a")
    (root / "d" / "sub" / "b").write_bytes(b"b")
    (root / "other").mkdir()
    (root / "ln").symlink_to("d")
    return root


def names(path):
    return sorted(child.name for child in path.iterdir())


def assert_untouched(root):
    assert names(root / "d") == ["a", "sub"]
    assert names(root / "d" / "sub") == ["b"]


def refused(call, target):
    with pytest.raises(OSError, match="Cannot copy a directory into itself") as info:
        call()
    assert info.value.errno == errno.EINVAL
    assert info.value.filename == str(target)


@pytest.mark.parametrize(
    "source, target",
    [
        ("d", "ln/sub/x"),
        ("d", "ln/x"),
        ("ln", "d/sub/x"),
        ("d/sub", "ln/sub/x"),
        ("d", "ln"),
    ],
)
@pytest.mark.parametrize("follow_symlinks", [True, False])
def test_a_copy_into_itself_through_a_link_is_refused(
    root, source, target, follow_symlinks
):
    if source == "ln" and not follow_symlinks:
        pytest.skip("the link itself is copied, not the tree behind it")
    source, target = root / source, root / target

    refused(
        lambda: source.copy(
            target, recursive=True, overwrite=True, follow_symlinks=follow_symlinks
        ),
        target,
    )

    assert_untouched(root)


def test_an_absolute_link_and_a_link_to_a_link_are_followed(root):
    (root / "abs").symlink_to("/other/two")
    (root / "other" / "two").symlink_to("../d")
    target = root / "abs" / "sub" / "x"

    refused(lambda: (root / "d").copy(target, recursive=True), target)

    assert_untouched(root)


def test_a_str_target_is_refused_too(root):
    refused(
        lambda: (root / "d").copy("/ln/sub/x", recursive=True),
        root / "ln" / "sub" / "x",
    )


def test_copy_into_and_move_are_refused_and_keep_the_source(root):
    refused(
        lambda: (root / "d").copy_into(root / "ln" / "sub", recursive=True),
        root / "ln" / "sub" / "d",
    )
    refused(lambda: (root / "d").move(root / "ln" / "sub" / "x"), "/ln/sub/x")

    assert_untouched(root)


def test_a_link_that_leads_elsewhere_is_copied_through(root):
    (root / "away").symlink_to("other")

    (root / "d").copy(root / "away" / "x", recursive=True)

    assert (root / "other" / "x" / "sub" / "b").read_bytes() == b"b"
    assert_untouched(root)


def test_the_two_sides_are_resolved_once_for_a_whole_tree(root):
    (root / "d" / "sub" / "deeper" / "deepest").mkdir(parents=True)

    (root / "d").copy(root / "other" / "x", recursive=True)

    assert root.backend.resolved == ["/d", "/other/x"]


def test_each_recursive_copy_is_asked_for_itself(root):
    # A copy started while another runs is a new operation.
    inner = []

    def progress(path, copied, total):
        if not inner:
            inner.append(True)
            refused(
                lambda: (root / "d" / "sub").copy(root / "ln/sub/y", recursive=True),
                root / "ln" / "sub" / "y",
            )

    (root / "d").copy(root / "other" / "x", recursive=True, progress=progress)

    assert inner


def test_a_copy_of_one_file_resolves_nothing(root):
    (root / "d" / "a").copy(root / "other" / "a")
    (root / "d" / "a").copy(root / "other" / "again", recursive=True)

    assert root.backend.resolved == []


@pytest.mark.parametrize("error", [NotImplementedError, PermissionError, RuntimeError])
def test_a_class_that_cannot_resolve_copies_as_before(root, monkeypatch, error):
    def resolve(self, strict=False):
        raise error("cannot")

    monkeypatch.setattr(LinkPath, "resolve", resolve)

    (root / "d").copy(root / "other" / "x", recursive=True)

    assert (root / "other" / "x" / "a").read_bytes() == b"a"


def test_two_trees_are_not_nested_whatever_their_links_say(root):
    elsewhere = LinkPath("/", backend=LinkTree())
    (elsewhere / "ln").symlink_to("d")
    (elsewhere / "d" / "sub").mkdir(parents=True)

    (root / "d").copy(elsewhere / "ln" / "sub" / "x", recursive=True)

    assert (elsewhere / "d" / "sub" / "x" / "a").read_bytes() == b"a"


def test_a_threaded_copy_is_refused_and_resolves_once(root, monkeypatch):
    monkeypatch.setattr(LinkPath, "_threadsafe", True)
    target = root / "ln" / "sub" / "x"

    refused(lambda: (root / "d").copy(target, recursive=True, max_workers=4), target)
    del root.backend.resolved[:]
    (root / "d").copy(root / "other" / "x", recursive=True, max_workers=4)

    assert root.backend.resolved == ["/d", "/other/x"]


@pytest.mark.parametrize(
    "source, target",
    [("d", "ln/sub/x"), ("d", "ln"), ("ln/sub", "d"), ("d/sub", "ln")],
)
def test_a_sync_that_overlaps_through_a_link_is_refused(root, source, target):
    with pytest.raises(ValueError, match="source and target overlap"):
        PathSyncer(remove_missing=True).sync(root / source, root / target)

    assert_untouched(root)


def test_a_sync_resolves_the_two_roots_once(root):
    PathSyncer().sync(root / "d", root / "other" / "x")

    assert root.backend.resolved == ["/d", "/other/x"]
    assert (root / "other" / "x" / "sub" / "b").read_bytes() == b"b"
