from __future__ import annotations

import os
import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest

# The repo root is itself a package (`__init__.py`), so pytest imports it during
# collection, and some tests load it again. Importing it calls `_maybe_auto_deploy()`,
# which would otherwise start a real `modal deploy` with the developer's token.
# Force this on so a value already set in the shell can't turn deploys back on.
os.environ["COMFYUI_MODAL_NO_AUTODEPLOY"] = "1"


def _install_aiohttp_stub() -> None:
    aiohttp_module = ModuleType("aiohttp")
    aiohttp_module.web = SimpleNamespace(
        Request=object,
        Response=object,
        json_response=lambda *_args, **_kwargs: None,
    )
    sys.modules.setdefault("aiohttp", aiohttp_module)


def _install_modal_stub() -> None:
    modal_module = ModuleType("modal")
    sys.modules.setdefault("modal", modal_module)


def _install_modal_client_stub() -> None:
    sys.modules.setdefault("modal_client", ModuleType("modal_client"))


_install_aiohttp_stub()
_install_modal_stub()
_install_modal_client_stub()


class _NoopThread:
    """Stand-in for `threading.Thread` whose `start()` never runs the target."""

    def __init__(
        self,
        group: object = None,
        target: object = None,
        name: str | None = None,
        args: tuple[object, ...] = (),
        kwargs: dict[str, object] | None = None,
        *,
        daemon: bool | None = None,
    ) -> None:
        self.target = target
        self.name = name
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = daemon

    def start(self) -> None:
        return None

    def join(self, timeout: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return False


@pytest.fixture
def started_threads(monkeypatch: pytest.MonkeyPatch) -> list[_NoopThread]:
    """Replace `threading.Thread` with a no-op for the test.

    Returns the list of threads whose `start()` was called, so a test can assert
    that nothing (e.g. a background deploy) was started.
    """
    started: list[_NoopThread] = []

    class _RecordingNoopThread(_NoopThread):
        def start(self) -> None:
            started.append(self)

    monkeypatch.setattr(threading, "Thread", _RecordingNoopThread)
    return started
