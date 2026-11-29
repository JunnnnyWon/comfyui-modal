"""Route-level tests: placeholders are kept in sync and stripped before Modal runs."""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

_CLIENT_FUNCTIONS = (
    "run_prompt", "get_object_info", "health_check", "download_model",
    "batch_download_models", "delete_model", "set_gpu", "get_gpu",
    "sync_custom_nodes", "get_sync_status", "upload_model_to_volume",
    "upload_model_chunk", "clear_cache",
)


class _Routes:
    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], object] = {}

    def _add(self, method: str, path: str):
        def decorator(fn):
            self.handlers[(method, path)] = fn
            return fn

        return decorator

    def get(self, path: str):
        return self._add("GET", path)

    def post(self, path: str):
        return self._add("POST", path)

    def delete(self, path: str):
        return self._add("DELETE", path)


class _NoopThread:
    """Keeps the import-time auto-deploy from running a real `modal deploy`."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        return None

    def start(self) -> None:
        return None


class _Request:
    def __init__(self, body: dict | None = None, match_info: dict | None = None) -> None:
        self._body = body or {}
        self.match_info = match_info or {}

    async def json(self) -> dict:
        return self._body


def _load_node(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, client: ModuleType):
    aiohttp = ModuleType("aiohttp")
    aiohttp.web = SimpleNamespace(
        Request=object,
        Response=object,
        json_response=lambda data, status=200: SimpleNamespace(data=data, status=status),
    )
    routes = _Routes()
    server = ModuleType("server")
    server.PromptServer = SimpleNamespace(
        instance=SimpleNamespace(routes=routes, send_sync=lambda *_a: None, prompt_queue=None),
    )
    folder_paths = ModuleType("folder_paths")
    folder_paths.models_dir = str(tmp_path / "models")

    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp)
    monkeypatch.setitem(sys.modules, "server", server)
    monkeypatch.setitem(sys.modules, "execution", ModuleType("execution"))
    monkeypatch.setitem(sys.modules, "folder_paths", folder_paths)
    monkeypatch.setitem(sys.modules, "modal_client", client)
    monkeypatch.setattr(threading, "Thread", _NoopThread)

    spec = importlib.util.spec_from_file_location("comfyui_modal_routes_test", _REPO_ROOT / "__init__.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_COMFYUI_ROOT", str(tmp_path))
    return module, routes.handlers


def _fake_client(**overrides: object) -> ModuleType:
    client = ModuleType("modal_client")
    for name in _CLIENT_FUNCTIONS:
        setattr(client, name, lambda *_a, **_k: None)
    for name, fn in overrides.items():
        setattr(client, name, fn)
    return client


def test_models_route_syncs_placeholders_and_reports_local_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    models = tmp_path / "models"
    (models / "loras").mkdir(parents=True)
    (models / "loras" / "modal-old.safetensors").touch()
    (models / "clip_vision").mkdir()
    (models / "clip_vision" / "modal-vit.safetensors").touch()

    (models / "ipadapter").mkdir()
    (models / "ipadapter" / "modal-gone.safetensors").touch()
    (models / "vae").mkdir()
    (models / "vae" / "ae.safetensors").write_bytes(b"real")
    calls: list[str] = []

    async def get_sync_status() -> dict:
        calls.append("get_sync_status")
        return {
            "models": [
                {"folder": "unet", "name": "flux.safetensors", "size": 30},
                {"folder": "checkpoints", "name": "sdxl.safetensors", "size": 10},
                {"folder": "diffusion_models", "name": "wan.safetensors", "size": 20},
                {"folder": "checkpoints", "name": "a.safetensors", "size": 5},
                {"folder": "vae", "name": "ae.safetensors", "size": 4},
                {"folder": "clip_vision", "name": "vit.safetensors", "size": 7},
            ],
            "custom_nodes": [],
        }

    _module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(get_sync_status=get_sync_status))

    resp = asyncio.run(handlers[("GET", "/comfymodal/models")](_Request()))

    assert resp.status == 200
    assert calls == ["get_sync_status"]
    # Every panel section is present; checkpoint-family files are grouped and keep their real folder.
    assert set(resp.data) == {
        "checkpoints", "loras", "vae", "controlnet", "upscale_models",
        "embeddings", "clip", "text_encoders", "_placeholders",
    }
    assert [(f["folder"], f["name"]) for f in resp.data["checkpoints"]] == [
        ("checkpoints", "a.safetensors"),
        ("checkpoints", "sdxl.safetensors"),
        ("diffusion_models", "wan.safetensors"),
        ("unet", "flux.safetensors"),
    ]
    assert resp.data["checkpoints"][1] == {
        "name": "sdxl.safetensors", "size": 10, "folder": "checkpoints", "local": "placeholder",
    }
    assert resp.data["vae"] == [{"name": "ae.safetensors", "size": 4, "folder": "vae", "local": "file"}]
    assert resp.data["loras"] == []
    assert resp.data["_placeholders"] == {"changed": True}
    assert (models / "checkpoints" / "modal-sdxl.safetensors").exists()
    assert (models / "unet" / "modal-flux.safetensors").exists()
    assert not (models / "vae" / "modal-ae.safetensors").exists()
    assert not (models / "loras" / "modal-old.safetensors").exists()
    # The listing covers every volume folder, including ones the panel does not show:
    # placeholders are created and pruned there too.
    assert (models / "clip_vision" / "modal-vit.safetensors").exists()
    assert not (models / "ipadapter" / "modal-gone.safetensors").exists()


def test_inject_and_delete_routes_manage_placeholder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async def delete_model(folder: str, filename: str) -> dict:
        return {"status": "ok", "deleted": f"{folder}/{filename}"}

    _module, handlers = _load_node(monkeypatch, tmp_path, _fake_client(delete_model=delete_model))
    placeholder = tmp_path / "models" / "vae" / "modal-ae.safetensors"

    resp = asyncio.run(handlers[("POST", "/comfymodal/models/inject")](
        _Request({"folder": "vae", "filename": "ae.safetensors"}),
    ))
    assert resp.data == {"status": "ok", "local": "placeholder", "name": "modal-ae.safetensors"}
    assert placeholder.exists()

    resp = asyncio.run(handlers[("DELETE", "/comfymodal/models/{folder}/{filename}")](
        _Request(match_info={"folder": "vae", "filename": "ae.safetensors"}),
    ))
    assert resp.data["status"] == "ok"
    assert not placeholder.exists()

    resp = asyncio.run(handlers[("POST", "/comfymodal/models/inject")](
        _Request({"folder": "../x", "filename": "ae.safetensors"}),
    ))
    assert resp.status == 400


def test_execute_job_sends_real_model_names_to_modal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    sent: list[dict] = []

    async def run_prompt(workflow: dict, input_images: dict | None = None) -> dict:
        sent.append(workflow)
        return {"images": [], "videos": []}

    module, _handlers = _load_node(monkeypatch, tmp_path, _fake_client(run_prompt=run_prompt))
    (tmp_path / "models" / "checkpoints").mkdir(parents=True)
    (tmp_path / "models" / "checkpoints" / "modal-sdxl.safetensors").touch()

    workflow = {
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "modal-sdxl.safetensors"}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "modal-run"}},
    }
    item = (1, "prompt-1", workflow, {"client_id": "c1"}, ["4", "9"], {})

    asyncio.run(module._execute_job(item, 1))

    assert sent[0]["4"]["inputs"]["ckpt_name"] == "sdxl.safetensors"
    assert sent[0]["9"]["inputs"]["filename_prefix"] == "modal-run"
