"""Volume-side functions: incremental node sync, listings, resumable uploads."""
from __future__ import annotations

import io
import pathlib
import tarfile
from types import ModuleType

import pytest

from tests.test_comfyapp_run_prompt import _load_comfyapp


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture
def comfyapp(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> ModuleType:
    module = _load_comfyapp(monkeypatch)
    (tmp_path / "nodes").mkdir()
    (tmp_path / "models").mkdir()
    monkeypatch.setattr(module, "CUSTOM_NODES_PATH", str(tmp_path / "nodes"))
    monkeypatch.setattr(module, "MODELS_PATH", str(tmp_path / "models"))
    return module


def test_sync_replaces_only_uploaded_entries(comfyapp: ModuleType, tmp_path: pathlib.Path) -> None:
    nodes = tmp_path / "nodes"
    comfyapp.sync_custom_nodes_to_volume(
        _archive({"A/__init__.py": b"a1", "A/old.py": b"x", "B/__init__.py": b"b1"}),
        {"A": "fa1", "B": "fb1"},
    )

    result = comfyapp.sync_custom_nodes_to_volume(
        _archive({"A/__init__.py": b"a2", "single.py": b"s"}),
        {"A": "fa2", "single.py": "fs"},
    )

    assert (nodes / "A" / "__init__.py").read_bytes() == b"a2"
    assert not (nodes / "A" / "old.py").exists()  # the entry is replaced, not merged
    assert (nodes / "B" / "__init__.py").read_bytes() == b"b1"  # untouched
    assert result["updated"] == ["A", "single.py"]
    assert result["fingerprints"] == {"A": "fa2", "B": "fb1", "single.py": "fs"}
    assert not (nodes / ".staging").exists()

    status = comfyapp.get_volume_status()
    assert status["custom_nodes"] == ["A", "B"]
    assert status["custom_node_entries"] == ["A", "B", "single.py"]
    assert status["custom_node_fingerprints"] == {"A": "fa2", "B": "fb1", "single.py": "fs"}


def test_sync_deletes_entries_without_an_archive(comfyapp: ModuleType, tmp_path: pathlib.Path) -> None:
    comfyapp.sync_custom_nodes_to_volume(
        _archive({"A/__init__.py": b"a", "B/__init__.py": b"b"}), {"A": "fa", "B": "fb"},
    )

    result = comfyapp.sync_custom_nodes_to_volume(b"", {}, ["B"])

    assert result["removed"] == ["B"]
    assert result["nodes"] == ["A"]
    assert result["fingerprints"] == {"A": "fa"}
    assert not (tmp_path / "nodes" / "B").exists()


@pytest.mark.parametrize("bad", ["../escape", "a/b", ".staging", ""])
def test_sync_rejects_unsafe_delete_names(comfyapp: ModuleType, bad: str) -> None:
    with pytest.raises(ValueError):
        comfyapp.sync_custom_nodes_to_volume(b"", {}, [bad])


def test_sync_rejects_archive_escaping_the_volume(comfyapp: ModuleType, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        comfyapp.sync_custom_nodes_to_volume(_archive({"../evil.py": b"x"}), {})
    assert not (tmp_path / "evil.py").exists()


def test_volume_status_lists_nested_models_and_hides_partial_uploads(
    comfyapp: ModuleType,
    tmp_path: pathlib.Path,
) -> None:
    models = tmp_path / "models"
    (models / "loras" / "sdxl").mkdir(parents=True)
    (models / "loras" / "top.safetensors").write_bytes(b"12")
    (models / "loras" / "sdxl" / "nested.safetensors").write_bytes(b"123")
    (models / "loras" / "half.safetensors.part").write_bytes(b"1")

    status = comfyapp.get_volume_status()

    assert status["models"] == [{"folder": "loras", "name": "top.safetensors", "size": 2}]
    assert status["model_files"] == [
        {"folder": "loras", "path": "top.safetensors", "size": 2},
        {"folder": "loras", "path": "sdxl/nested.safetensors", "size": 3},
    ]


def test_chunk_upload_is_invisible_until_complete(comfyapp: ModuleType, tmp_path: pathlib.Path) -> None:
    dest = tmp_path / "models" / "loras" / "sdxl" / "m.safetensors"

    first = comfyapp.upload_model_chunk(b"abc", "loras", "sdxl/m.safetensors", 0, False)
    assert first == {"status": "partial", "offset": 3}
    assert not dest.exists()
    assert comfyapp.get_volume_status()["model_files"] == []

    last = comfyapp.upload_model_chunk(b"de", "loras", "sdxl/m.safetensors", 3, True)
    assert last["status"] == "ok" and last["size"] == 5
    assert dest.read_bytes() == b"abcde"
    assert not pathlib.Path(str(dest) + ".part").exists()


def test_chunk_upload_rejects_gaps_and_path_escapes(comfyapp: ModuleType) -> None:
    comfyapp.upload_model_chunk(b"abc", "loras", "m.safetensors", 0, False)
    with pytest.raises(RuntimeError, match="out of sync"):
        comfyapp.upload_model_chunk(b"de", "loras", "m.safetensors", 10, True)
    with pytest.raises(ValueError):
        comfyapp.upload_model_chunk(b"x", "loras", "../../evil", 0, True)


class _API:
    """Builds a ComfyAPI whose ComfyUI process and pip are recorded, not run."""

    def __new__(cls, comfyapp: ModuleType, comfy_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        import os
        import threading

        events: list[str] = []
        real_join = os.path.join

        class FakeAPI(comfyapp._ComfyAPIMixin):
            def _start_comfy(self) -> None:
                events.append("start")

            def _stop_comfy(self) -> None:
                events.append("stop")

            def _wait_for_comfy(self) -> None:
                events.append("wait")

            def _install_node_requirements(self, name: str, src: str) -> str:
                events.append(f"pip:{name}")
                return "boom" if name == "Broken" else ""

        def fake_makedirs(path: str, exist_ok: bool = False) -> None:
            return None

        # _link_custom_nodes hardcodes ComfyUI's custom_nodes path; redirect it.
        def join(first: str, *rest: str) -> str:
            if first == "/root/comfy/ComfyUI/custom_nodes":
                first = str(comfy_dir)
            return real_join(first, *rest)

        real_listdir = os.listdir
        real_makedirs = os.makedirs
        monkeypatch.setattr(os.path, "join", join)
        monkeypatch.setattr(
            os, "listdir",
            lambda p: real_listdir(str(comfy_dir) if p == "/root/comfy/ComfyUI/custom_nodes" else p),
        )
        monkeypatch.setattr(
            os, "makedirs",
            lambda p, *a, **k: fake_makedirs(p) if p == "/root/comfy/ComfyUI/custom_nodes" else real_makedirs(p, *a, **k),
        )

        api = FakeAPI()
        api._nodes_lock = threading.Lock()
        api._loaded_nodes = {}
        api._attempted_nodes = {}
        api._node_install_errors = {}
        api.events = events
        return api


def test_ensure_custom_nodes_restarts_comfy_only_when_fingerprints_change(
    comfyapp: ModuleType,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    comfy_dir = tmp_path / "comfy_custom_nodes"
    comfy_dir.mkdir()
    (comfy_dir / "Shipped").mkdir()  # a node the image already ships as a real directory
    comfyapp.sync_custom_nodes_to_volume(
        _archive({"A/__init__.py": b"a", "Broken/__init__.py": b"b", "Shipped/__init__.py": b"s"}),
        {"A": "fa1", "Broken": "fb1", "Shipped": "fs1"},
    )
    api = _API(comfyapp, comfy_dir, monkeypatch)

    # Startup links what is on the volume.
    api._link_custom_nodes()
    assert api._loaded_nodes == {"A": "fa1", "Broken": "fb1"}
    assert (comfy_dir / "A").is_symlink()
    assert not (comfy_dir / "Shipped").is_symlink()
    assert api._node_install_errors == {"Broken": "boom"}
    assert "Broken" in api._install_error_note()
    api.events.clear()

    # Nothing changed: no restart, no pip.
    api._ensure_custom_nodes({"A": "fa1"})
    api._ensure_custom_nodes(None)
    assert api.events == []

    # A was updated and C added on the volume: one restart, pip only for those two.
    comfyapp.sync_custom_nodes_to_volume(
        _archive({"A/__init__.py": b"a2", "C/__init__.py": b"c"}), {"A": "fa2", "C": "fc1"},
    )
    api._ensure_custom_nodes({"A": "fa2", "C": "fc1"})
    assert api.events == ["stop", "pip:A", "pip:C", "start", "wait"]
    assert api._loaded_nodes == {"A": "fa2", "Broken": "fb1", "C": "fc1"}
    assert api._node_install_errors == {"Broken": "boom"}  # remembered, not re-run
    api.events.clear()

    # An entry that can never be linked restarts ComfyUI once, not on every prompt.
    api._ensure_custom_nodes({"Shipped": "fs1"})
    assert api.events == ["stop", "start", "wait"]
    api.events.clear()
    api._ensure_custom_nodes({"Shipped": "fs1"})
    assert api.events == []

    # A deleted entry leaves no dangling symlink behind.
    comfyapp.sync_custom_nodes_to_volume(b"", {}, ["C"])
    api._ensure_custom_nodes({"A": "fa3"})
    assert not (comfy_dir / "C").is_symlink()
    assert "C" not in api._loaded_nodes


def test_ensure_models_reloads_volume_only_for_invisible_models(
    comfyapp: ModuleType,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = tmp_path / "models"
    (models / "loras").mkdir()
    (models / "loras" / "seen.safetensors").write_bytes(b"1")
    api = _API(comfyapp, tmp_path / "unused", monkeypatch)
    reloads: list[str] = []

    class Volume:
        def __init__(self, fail_first: bool) -> None:
            self.fail_first = fail_first

        def reload(self) -> None:
            reloads.append("reload")
            if self.fail_first:
                self.fail_first = False
                raise RuntimeError("there are open files preventing the operation")

    monkeypatch.setattr(comfyapp, "vol", Volume(fail_first=False))
    api._ensure_models(None)
    api._ensure_models(["loras/seen.safetensors"])
    assert reloads == [] and api.events == []

    # A model uploaded after the container started: a plain reload is enough.
    api._ensure_models(["loras/seen.safetensors", "loras/new.safetensors", "../outside"])
    assert reloads == ["reload"] and api.events == []

    # When ComfyUI holds files open, it is restarted around the reload.
    reloads.clear()
    monkeypatch.setattr(comfyapp, "vol", Volume(fail_first=True))
    api._ensure_models(["loras/new.safetensors"])
    assert reloads == ["reload", "reload"]
    assert api.events == ["stop", "start", "wait"]
