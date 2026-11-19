"""The artifact store touches nothing outside ``<base>/<entity id>/<metadata key>/``."""

from __future__ import annotations

import errno
import io
from pathlib import Path
from uuid import uuid4

import pytest
from app.services.artifact_store import ArtifactStore, UnsafeArtifactPath

ENTITY = str(uuid4())

# Each cannot be one file or folder name of its own: empty, the folder itself, its parent, NUL, over 255 bytes.
REFUSED = ["", ".", "..", "a\x00b", "é" * 128]

USABLE = [
    str(uuid4()),
    "report-validation",
    "thumbnail",
    "with space",
    "ünïcødé",
    "a.b",
    "...",
    ".. ",
    " .",
    "%2e%2e",
    "..%2f",
    "..\\x",
    "․․",
    "x" * 255,
    "é" * 127,
]


def _tree(root: Path) -> dict[str, bytes | None]:
    """Every file (its bytes) and folder (None) below ``root``."""
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


def _raised(call) -> type[BaseException] | None:
    """The type of what ``call`` raised; checked after the filesystem, which shows any escape first."""
    try:
        call()
    except Exception as exc:
        return type(exc)
    return None


@pytest.fixture
def store(tmp_path) -> ArtifactStore:
    """A store in ``tmp_path/store`` holding artifacts of ENTITY and of another entity, and a file beside it."""
    store = ArtifactStore(tmp_path / "store")
    store.save(ENTITY, "k", "mine", io.BytesIO(b"mine"))
    store.save(str(uuid4()), "k", "theirs", io.BytesIO(b"theirs"))
    (tmp_path / "outside.txt").write_bytes(b"outside")
    return store


def _operations(name: str) -> dict:
    data = io.BytesIO(b"new")
    return {
        "save-entity": lambda s: s.save(name, "k", "a1", data),
        "save-key": lambda s: s.save(ENTITY, name, "a1", data),
        "save-artifact": lambda s: s.save(ENTITY, "k", name, data),
        "open-entity": lambda s: s.open(name, "k", "mine"),
        "open-key": lambda s: s.open(ENTITY, name, "mine"),
        "open-artifact": lambda s: s.open(ENTITY, "k", name),
        "delete-artifact-entity": lambda s: s.delete_artifact(name, "k", "mine"),
        "delete-artifact-key": lambda s: s.delete_artifact(ENTITY, name, "mine"),
        "delete-artifact-artifact": lambda s: s.delete_artifact(ENTITY, "k", name),
    }


@pytest.mark.parametrize("operation", list(_operations("x")))
@pytest.mark.parametrize("name", REFUSED, ids=["empty", "dot", "dotdot", "nul", "256-bytes"])
def test_a_name_that_is_no_name_of_its_own_is_refused_and_touches_nothing(store, tmp_path, name, operation) -> None:
    before = _tree(tmp_path)
    raised = _raised(lambda: _operations(name)[operation](store))
    assert _tree(tmp_path) == before
    assert raised is UnsafeArtifactPath


def test_no_name_reads_a_file_outside_the_store(store) -> None:
    assert _raised(lambda: store.open("..", ".", "outside.txt").close()) is UnsafeArtifactPath


@pytest.mark.parametrize("name", USABLE)
def test_usable_names_stay_in_their_own_folder(store, tmp_path, name) -> None:
    store.save(ENTITY, name, name, io.BytesIO(b"payload"))
    with store.open(ENTITY, name, name) as f:
        assert f.read() == b"payload"
    assert (tmp_path / "store" / ENTITY / name / name).read_bytes() == b"payload"

    store.delete_artifact(ENTITY, name, name)

    assert not (tmp_path / "store" / ENTITY / name).exists()
    assert (tmp_path / "store" / ENTITY / "k" / "mine").read_bytes() == b"mine"
    assert (tmp_path / "outside.txt").read_bytes() == b"outside"


def test_a_slash_keeps_mapping_to_an_underscore(store, tmp_path) -> None:
    # Folders written before the name check exist under these names; they must stay reachable.
    store.save(ENTITY, "a/b", "../x", io.BytesIO(b"payload"))
    assert (tmp_path / "store" / ENTITY / "a_b" / ".._x").read_bytes() == b"payload"
    with store.open(ENTITY, "a_b", ".._x") as f:
        assert f.read() == b"payload"


@pytest.mark.parametrize("operation", ["save", "open", "delete-artifact"])
def test_nothing_is_reached_through_a_linked_entity_folder(store, tmp_path, operation) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "k").mkdir(parents=True)
    (elsewhere / "k" / "f").write_bytes(b"elsewhere")
    linked = str(uuid4())
    (tmp_path / "store" / linked).symlink_to(elsewhere)
    before = _tree(elsewhere)
    call = {
        "save": lambda: store.save(linked, "k", "f", io.BytesIO(b"new")),
        "open": lambda: store.open(linked, "k", "f"),
        "delete-artifact": lambda: store.delete_artifact(linked, "k", "f"),
    }[operation]
    raised = _raised(call)
    assert _tree(elsewhere) == before
    assert raised is UnsafeArtifactPath


@pytest.mark.parametrize("operation", ["save", "open", "delete-artifact"])
def test_nothing_is_reached_through_a_linked_file(store, tmp_path, operation) -> None:
    (tmp_path / "store" / ENTITY / "k" / "f").symlink_to(tmp_path / "outside.txt")
    call = {
        "save": lambda: store.save(ENTITY, "k", "f", io.BytesIO(b"new")),
        "open": lambda: store.open(ENTITY, "k", "f"),
        "delete-artifact": lambda: store.delete_artifact(ENTITY, "k", "f"),
    }[operation]
    raised = _raised(call)
    assert (tmp_path / "outside.txt").read_bytes() == b"outside"
    assert raised is UnsafeArtifactPath


def test_listing_follows_no_link(store, tmp_path) -> None:
    (tmp_path / "elsewhere" / "k").mkdir(parents=True)
    (tmp_path / "elsewhere" / "k" / "f").write_bytes(b"elsewhere")
    (tmp_path / "store" / str(uuid4())).symlink_to(tmp_path / "elsewhere")
    (tmp_path / "store" / ENTITY / "linked-key").symlink_to(tmp_path / "elsewhere" / "k")
    (tmp_path / "store" / ENTITY / "k" / "linked-file").symlink_to(tmp_path / "outside.txt")
    assert sorted(name for _, _, name, _ in store.iter_artifact_files()) == ["mine", "theirs"]


@pytest.mark.parametrize("base", ["relative", "linked"])
def test_the_store_works_below_a_relative_or_linked_base(tmp_path, monkeypatch, base: str) -> None:
    # The default ARTIFACTS_DIR is ./artifacts; a deployment may also mount it through a link.
    if base == "relative":
        monkeypatch.chdir(tmp_path)
        store, root = ArtifactStore(Path("artifacts")), tmp_path / "artifacts"
    else:
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        store, root = ArtifactStore(tmp_path / "link"), tmp_path / "real"

    store.save(ENTITY, "k", "a1", io.BytesIO(b"payload"))
    with store.open(ENTITY, "k", "a1") as f:
        assert f.read() == b"payload"
    assert (root / ENTITY / "k" / "a1").read_bytes() == b"payload"
    assert [listed[:3] for listed in store.iter_artifact_files()] == [(ENTITY, "k", "a1")]
    store.delete_artifact(ENTITY, "k", "a1")
    assert list(root.iterdir()) == []


def test_a_file_is_never_written_over(store, tmp_path) -> None:
    raised = _raised(lambda: store.save(ENTITY, "k", "mine", io.BytesIO(b"new")))
    assert (tmp_path / "store" / ENTITY / "k" / "mine").read_bytes() == b"mine"
    assert raised is FileExistsError


def test_a_save_writes_into_a_folder_a_delete_removed_meanwhile(store, tmp_path, monkeypatch) -> None:
    # A delete removes the folders it leaves empty; an upload may have just created one of them.
    mkdir, removed = Path.mkdir, []

    def mkdir_then_removed(self, *args, **kwargs) -> None:
        mkdir(self, *args, **kwargs)
        if not removed:
            removed.append(self)
            self.rmdir()

    monkeypatch.setattr(Path, "mkdir", mkdir_then_removed)
    store.save(ENTITY, "new", "a1", io.BytesIO(b"payload"))
    assert removed == [tmp_path / "store" / ENTITY / "new"]
    assert (tmp_path / "store" / ENTITY / "new" / "a1").read_bytes() == b"payload"


def test_a_delete_keeps_a_folder_an_upload_writes_into_meanwhile(store, tmp_path, monkeypatch) -> None:
    store.save(ENTITY, "k2", "old", io.BytesIO(b"old"))
    rmdir = Path.rmdir

    def upload_then_rmdir(self) -> None:
        if self.name == "k2":
            (self / "new").write_bytes(b"new")
        rmdir(self)

    monkeypatch.setattr(Path, "rmdir", upload_then_rmdir)
    store.delete_artifact(ENTITY, "k2", "old")
    assert [p.name for p in (tmp_path / "store" / ENTITY / "k2").iterdir()] == ["new"]


@pytest.mark.parametrize("folder", ["k", "new-key"], ids=["existing-folder", "new-folder"])
def test_a_save_that_fails_midway_leaves_nothing_behind(store, tmp_path, monkeypatch, folder: str) -> None:
    open_ = Path.open

    class FullDisk:
        def __init__(self, f) -> None:
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            self.f.close()

        def write(self, data: bytes) -> None:
            self.f.write(data[:3])
            self.f.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

    def open_on_a_full_disk(self, mode="r", *args, **kwargs):
        f = open_(self, mode, *args, **kwargs)
        return FullDisk(f) if mode == "xb" else f

    before = _tree(tmp_path)
    monkeypatch.setattr(Path, "open", open_on_a_full_disk)
    raised = _raised(lambda: store.save(ENTITY, folder, "a1", io.BytesIO(b"payload")))
    monkeypatch.undo()
    assert _tree(tmp_path) == before
    assert raised is OSError
