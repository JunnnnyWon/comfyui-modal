"""Regression tests for issue #20 (ModuleNotFoundError: workflow_inputs).

Modal imports comfyapp.py in every container it starts, so the module must load
even where workflow_inputs is not shipped, and every image should ship it anyway.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
from types import ModuleType, SimpleNamespace

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class _RecordingImage:
    def __init__(self, local_sources: tuple[str, ...] = ()) -> None:
        self.local_sources = local_sources

    def _same(self, *_args: object, **_kwargs: object) -> "_RecordingImage":
        return _RecordingImage(self.local_sources)

    apt_install = _same
    pip_install = _same
    run_commands = _same

    def add_local_python_source(self, *modules: str, **_kwargs: object) -> "_RecordingImage":
        return _RecordingImage(self.local_sources + modules)


class _RecordingApp:
    def __init__(self, *_args: object, image: _RecordingImage | None = None, **_kwargs: object) -> None:
        self.default_image = image
        self.registered: dict[str, _RecordingImage | None] = {}

    def _register(self, kwargs: dict[str, object]):
        def decorator(value):
            self.registered[value.__name__] = kwargs.get("image", self.default_image)
            return value

        return decorator

    def function(self, *_args: object, **kwargs: object):
        return self._register(kwargs)

    def cls(self, *_args: object, **kwargs: object):
        return self._register(kwargs)


def _passthrough(*_args: object, **_kwargs: object):
    return lambda value: value


def _fake_modal() -> ModuleType:
    fake = ModuleType("modal")
    fake.Image = SimpleNamespace(debian_slim=lambda *_a, **_k: _RecordingImage())
    fake.App = _RecordingApp
    fake.Volume = SimpleNamespace(from_name=lambda *_a, **_k: SimpleNamespace())
    fake.web_server = _passthrough
    fake.method = _passthrough
    fake.enter = _passthrough
    fake.exit = _passthrough
    fake.concurrent = _passthrough
    return fake


def _load_comfyapp(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setitem(sys.modules, "modal", _fake_modal())
    spec = importlib.util.spec_from_file_location("comfyapp_images_test", _REPO_ROOT / "comfyapp.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_comfyapp_imports_without_workflow_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    # A None entry makes `import workflow_inputs` raise ModuleNotFoundError,
    # which is what a Modal container without the module sees.
    monkeypatch.setitem(sys.modules, "workflow_inputs", None)

    comfyapp = _load_comfyapp(monkeypatch)

    assert comfyapp.app.registered


def test_every_modal_function_image_ships_workflow_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    comfyapp = _load_comfyapp(monkeypatch)

    missing = [
        name
        for name, image in comfyapp.app.registered.items()
        if image is None or "workflow_inputs" not in image.local_sources
    ]

    assert comfyapp.app.registered, "no Modal functions were registered"
    assert missing == []
