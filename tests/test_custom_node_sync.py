"""Custom nodes are fingerprinted so only changed entries are uploaded."""
from __future__ import annotations

import io
import os
import pathlib
import tarfile

from custom_node_sync import (
    build_archive,
    fingerprint_entries,
    fingerprint_entry,
    list_local_entries,
    plan_sync,
)


def _make_node(root: pathlib.Path, name: str, body: str = "x = 1\n") -> pathlib.Path:
    node = root / name
    node.mkdir(parents=True)
    (node / "__init__.py").write_text(body)
    return node


def test_fingerprint_changes_only_when_relevant_files_change(tmp_path: pathlib.Path) -> None:
    node = _make_node(tmp_path, "NodeA")
    before = fingerprint_entry(node)

    # Caches, VCS data and credentials do not affect the fingerprint.
    (node / "__pycache__").mkdir()
    (node / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"cache")
    (node / ".git").mkdir()
    (node / ".git" / "HEAD").write_text("ref")
    (node / ".hf_token").write_text("hf_secret")
    assert fingerprint_entry(node) == before

    (node / "nodes.py").write_text("y = 2\n")
    assert fingerprint_entry(node) != before


def test_fingerprint_detects_edit_with_same_size(tmp_path: pathlib.Path) -> None:
    node = _make_node(tmp_path, "NodeA", "x = 1\n")
    before = fingerprint_entry(node)
    target = node / "__init__.py"
    stat = target.stat()
    target.write_text("x = 2\n")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert fingerprint_entry(node) != before


def test_list_local_entries_skips_self_hidden_and_disabled(tmp_path: pathlib.Path) -> None:
    _make_node(tmp_path, "NodeA")
    _make_node(tmp_path, "comfyui-modal")
    _make_node(tmp_path, ".hidden")
    _make_node(tmp_path, "__pycache__")
    _make_node(tmp_path, "Old.disabled")
    (tmp_path / "single.py").write_text("NODE_CLASS_MAPPINGS = {}\n")
    (tmp_path / "notes.txt").write_text("ignored")

    assert list_local_entries(tmp_path, exclude={"comfyui-modal"}) == ["NodeA", "single.py"]


def test_plan_sync_uploads_only_changed_entries() -> None:
    local = {"A": "1", "B": "2", "C": "3"}
    remote = {"A": "1", "B": "old", "Gone": "9"}

    plan = plan_sync(local, remote)
    assert plan.upload == ("B", "C")
    assert plan.delete == ()

    mirrored = plan_sync(local, remote, ["A", "B", "Gone", "Untracked"], mirror=True)
    assert mirrored.upload == ("B", "C")
    assert mirrored.delete == ("Gone", "Untracked")

    assert not plan_sync({"A": "1"}, {"A": "1"}, ["A"], mirror=True).changed


def test_build_archive_contains_only_requested_entries_without_secrets(
    tmp_path: pathlib.Path,
) -> None:
    node = _make_node(tmp_path, "NodeA")
    (node / ".hf_token").write_text("hf_secret")
    (node / ".git").mkdir()
    (node / ".git" / "HEAD").write_text("ref")
    (node / "sub").mkdir()
    (node / "sub" / "util.py").write_text("z = 3\n")
    _make_node(tmp_path, "NodeB")

    archive = build_archive(tmp_path, ["NodeA"])
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        names = set(tar.getnames())

    assert "NodeA/__init__.py" in names
    assert "NodeA/sub/util.py" in names
    assert not any(n.startswith("NodeB") for n in names)
    assert not any(".hf_token" in n or ".git" in n for n in names)


def test_fingerprint_entries_covers_single_file_nodes(tmp_path: pathlib.Path) -> None:
    (tmp_path / "single.py").write_text("NODE_CLASS_MAPPINGS = {}\n")
    result = fingerprint_entries(tmp_path, ["single.py", "missing"])
    assert result["single.py"]
    # An entry that does not exist has no fingerprint, so plan_sync never uploads it.
    assert result["missing"] == ""
    assert plan_sync(result, {}).upload == ("single.py",)
