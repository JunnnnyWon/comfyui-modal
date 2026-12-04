"""The prompt route rejects impossible prompts early and uploads what Modal lacks."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import pathlib
import sys
import tarfile
import threading
from types import ModuleType

import pytest

from tests.test_placeholder_routes import _Request, _fake_client
from tests.test_placeholder_routes import _load_node as _load_node_with_noop_threads

_REAL_THREAD = threading.Thread


def _load_node(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, client: ModuleType):
    """Load the node, then give `asyncio.to_thread` its real threads back.

    The shared loader replaces `threading.Thread` with a no-op so no deploy can
    start during import; the preflight runs blocking work through a thread pool.
    """
    loaded = _load_node_with_noop_threads(monkeypatch, tmp_path, client)
    monkeypatch.setattr(threading, "Thread", _REAL_THREAD)
    return loaded


class _Loader:
    @classmethod
    def INPUT_TYPES(cls) -> dict:
        return {"required": {"ckpt_name": (["a.safetensors"],), "note": ("STRING", {})}}


def _install_nodes(monkeypatch: pytest.MonkeyPatch, mappings: dict) -> None:
    nodes = ModuleType("nodes")
    nodes.NODE_CLASS_MAPPINGS = mappings
    monkeypatch.setitem(sys.modules, "nodes", nodes)


def _custom_node_class(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, name: str) -> type:
    """Define a node class in a real file under custom_nodes/<name>/.

    Like ComfyUI's loader, the module is registered in `sys.modules`.
    """
    package = tmp_path / "custom_nodes" / name
    package.mkdir(parents=True)
    source = package / "__init__.py"
    source.write_text(
        "class Custom:\n"
        "    @classmethod\n"
        "    def INPUT_TYPES(cls):\n"
        "        return {'required': {}}\n",
    )
    spec = importlib.util.spec_from_file_location(f"cn_{name}", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module.Custom


def _status(**overrides: object) -> dict:
    status = {
        "models": [],
        "model_files": [],
        "custom_nodes": [],
        "custom_node_entries": [],
        "custom_node_fingerprints": {},
    }
    status.update(overrides)
    return status


def test_prompt_route_rejects_model_missing_everywhere(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async def get_sync_status() -> dict:
        return _status()

    _install_nodes(monkeypatch, {"Loader": _Loader})
    _module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(get_sync_status=get_sync_status))
    body = {
        "prompt": {"4": {"class_type": "Loader", "inputs": {"ckpt_name": "gone.safetensors", "note": "x.pt"}}},
        "extra_data": {"extra_pnginfo": {"workflow": {"models": [
            {"name": "gone.safetensors", "url": "https://example.com/gone", "directory": "checkpoints"},
        ]}}},
    }

    resp = asyncio.run(handlers[("POST", "/comfymodal/prompt")](_Request(body)))

    assert resp.status == 400
    assert resp.data["error"]["type"] == "prompt_outputs_failed_validation"
    # Only the dropdown input is reported; the free-text "note" is not a model.
    errors = resp.data["node_errors"]["4"]["errors"]
    assert [e["extra_info"]["input_name"] for e in errors] == ["ckpt_name"]
    assert resp.data["modal_missing_models"] == [
        {"url": "https://example.com/gone", "filename": "gone.safetensors", "save_path": "checkpoints"},
    ]


def test_prompt_route_rejects_unknown_node_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async def get_sync_status() -> dict:
        return _status()

    _install_nodes(monkeypatch, {"Loader": _Loader})
    _module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(get_sync_status=get_sync_status))

    resp = asyncio.run(handlers[("POST", "/comfymodal/prompt")](
        _Request({"prompt": {"1": {"class_type": "NotInstalled", "inputs": {}}}}),
    ))

    assert resp.status == 400
    assert resp.data["error"]["type"] == "missing_node_type"
    assert resp.data["node_errors"] == {}


def test_prompt_route_accepts_when_volume_status_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async def get_sync_status() -> dict:
        raise RuntimeError("not deployed")

    _install_nodes(monkeypatch, {"Loader": _Loader})
    module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(get_sync_status=get_sync_status))
    monkeypatch.setattr(module.asyncio, "create_task", lambda coro: coro.close())

    resp = asyncio.run(handlers[("POST", "/comfymodal/prompt")](
        _Request({"prompt": {"4": {"class_type": "Loader", "inputs": {"ckpt_name": "gone.safetensors"}}}}),
    ))

    assert resp.status == 200
    assert resp.data["node_errors"] == {}


def test_execute_job_uploads_local_model_and_changed_custom_node(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    chunks: list[tuple[str, str, int, bool, bytes]] = []
    synced: list[tuple[list[str], dict, list]] = []
    runs: list[tuple] = []
    status_calls: list[int] = []

    async def get_sync_status() -> dict:
        status_calls.append(1)
        return _status(custom_node_fingerprints={"Stale": "old"}, custom_node_entries=["Stale"])

    async def upload_model_chunk(chunk_data: bytes, folder: str, filename: str, offset: int, is_last: bool) -> dict:
        chunks.append((folder, filename, offset, is_last, chunk_data))
        return {"status": "ok"}

    async def sync_custom_nodes(archive: bytes, fingerprints: dict, delete: list) -> dict:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            synced.append((sorted(tar.getnames()), fingerprints, delete))
        return {"status": "ok"}

    async def run_prompt(*args: object) -> dict:
        runs.append(args)
        return {"images": [], "videos": []}

    custom_cls = _custom_node_class(monkeypatch, tmp_path, "MyNode")
    _install_nodes(monkeypatch, {"Loader": _Loader, "Custom": custom_cls})
    module, _handlers = _load_node(monkeypatch, tmp_path, _fake_client(
        get_sync_status=get_sync_status,
        upload_model_chunk=upload_model_chunk,
        sync_custom_nodes=sync_custom_nodes,
        run_prompt=run_prompt,
    ))
    lora_dir = tmp_path / "models" / "loras" / "sdxl"
    lora_dir.mkdir(parents=True)
    (lora_dir / "detail.safetensors").write_bytes(b"weights")
    sent_events: list[tuple] = []
    monkeypatch.setattr(module, "_send", lambda sid, event, data: sent_events.append((event, data)))

    workflow = {
        "4": {"class_type": "Loader", "inputs": {"ckpt_name": "sdxl/detail.safetensors"}},
        "5": {"class_type": "Custom", "inputs": {}},
    }
    item = (1, "prompt-1", workflow, {"client_id": "c1"}, ["4", "5"], {})

    asyncio.run(module._execute_job(item, 1))

    assert chunks == [("loras", "sdxl/detail.safetensors", 0, True, b"weights")]
    assert len(synced) == 1
    names, fingerprints, delete = synced[0]
    assert "MyNode/__init__.py" in names
    assert set(fingerprints) == {"MyNode"} and fingerprints["MyNode"]
    assert delete == []
    # The remote is told which node fingerprints it must have loaded.
    assert len(runs) == 1 and runs[0][2] == fingerprints
    # ...and which models it must see, so a warm container reloads its volume.
    assert runs[0][3] == ["loras/sdxl/detail.safetensors"]
    messages = [data["message"] for event, data in sent_events if event == "comfymodal.status"]
    assert any("Uploading model 1/1" in m for m in messages)
    assert any("Syncing custom node 1/1" in m and "MyNode" in m for m in messages)
    assert messages[-1] == ""
    assert not any(event == "execution_error" for event, _ in sent_events)


def test_execute_job_skips_uploads_when_modal_is_up_to_date(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    runs: list[tuple] = []

    async def run_prompt(*args: object) -> dict:
        runs.append(args)
        return {"images": [], "videos": []}

    async def fail(*_a: object, **_k: object) -> dict:
        raise AssertionError("nothing should be uploaded")

    custom_cls = _custom_node_class(monkeypatch, tmp_path, "MyNode")
    _install_nodes(monkeypatch, {"Loader": _Loader, "Custom": custom_cls})
    module, _handlers = _load_node(monkeypatch, tmp_path, _fake_client(
        upload_model_chunk=fail, sync_custom_nodes=fail, run_prompt=run_prompt,
    ))
    (tmp_path / "models" / "checkpoints").mkdir(parents=True)
    (tmp_path / "models" / "checkpoints" / "a.safetensors").write_bytes(b"weights")
    fingerprint = module.fingerprint_entries(tmp_path / "custom_nodes", ["MyNode"])["MyNode"]

    async def get_sync_status() -> dict:
        return _status(
            model_files=[{"folder": "checkpoints", "path": "a.safetensors", "size": 7}],
            custom_node_fingerprints={"MyNode": fingerprint},
        )

    monkeypatch.setattr(module, "get_sync_status", get_sync_status)
    workflow = {
        "4": {"class_type": "Loader", "inputs": {"ckpt_name": "a.safetensors"}},
        "5": {"class_type": "Custom", "inputs": {}},
    }

    asyncio.run(module._execute_job((1, "p", workflow, {"client_id": "c"}, ["4", "5"], {}), 1))

    assert len(runs) == 1
    assert runs[0][2] == {"MyNode": fingerprint}
    assert runs[0][3] == ["checkpoints/a.safetensors"]


def test_sync_custom_nodes_route_mirrors_incrementally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    calls: list[tuple[list[str], dict, list]] = []

    async def sync_custom_nodes(archive: bytes, fingerprints: dict, delete: list) -> dict:
        names: list[str] = []
        if archive:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
                names = sorted({n.split("/")[0] for n in tar.getnames()})
        calls.append((names, fingerprints, delete))
        return {"status": "ok"}

    module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(sync_custom_nodes=sync_custom_nodes))
    root = tmp_path / "custom_nodes"
    for name in ("Same", "Changed", module._SELF_NODE_NAME):
        (root / name).mkdir(parents=True)
        (root / name / "__init__.py").write_text("x = 1\n")
    same = module.fingerprint_entries(root, ["Same"])["Same"]

    async def get_sync_status() -> dict:
        return _status(
            custom_node_entries=["Same", "Changed", "Removed", module._SELF_NODE_NAME],
            custom_node_fingerprints={"Same": same, "Changed": "old", "Removed": "x"},
        )

    monkeypatch.setattr(module, "get_sync_status", get_sync_status)

    resp = asyncio.run(handlers[("POST", "/comfymodal/sync/custom-nodes")](_Request()))

    assert resp.status == 200
    assert resp.data["updated"] == ["Changed"]
    # The plugin itself is removed from Modal and never uploaded.
    assert resp.data["removed"] == sorted(["Removed", module._SELF_NODE_NAME])
    assert calls[0][0] == ["Changed"]
    assert calls[-1] == ([], {}, sorted(["Removed", module._SELF_NODE_NAME]))
    assert len(calls) == 2
