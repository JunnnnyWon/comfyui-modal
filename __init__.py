import asyncio
import json
import uuid
import sys
import os
import re
import base64
import copy
import threading
import subprocess
import time
from pathlib import Path
from aiohttp import web

_NODE_DIR = os.path.dirname(os.path.abspath(__file__))
if _NODE_DIR not in sys.path:
    sys.path.insert(0, _NODE_DIR)

from workflow_inputs import prepare_local_workflow_inputs
from custom_node_sync import (
    build_archive,
    fingerprint_entries,
    list_local_entries,
    plan_sync,
)
from preflight import (
    extract_model_urls,
    missing_model_downloads,
    missing_model_node_errors,
    missing_node_error,
    plan_models,
    remote_model_keys,
    validation_error,
)
from model_placeholders import (
    collect_placeholder_names,
    create_placeholder,
    local_reference,
    remove_placeholder,
    strip_placeholder_prefixes,
    sync_placeholders,
)

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "web"


def _unique_path(directory: str, filename: str) -> str:
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(filename)
    suffix = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1_000_000) % 1_000_000:06d}"
    return os.path.join(directory, f"{stem}_{suffix}{ext}")


_COMFYAPP_PATH = os.path.join(_NODE_DIR, "comfyapp.py")
_DEPLOY_STATE_FILE = os.path.join(_NODE_DIR, ".deployed_version")
_DEPLOY_LOG_FILE = os.path.join(_NODE_DIR, ".deploy_log")

_pip_install_error = ""

def _ensure_modal():
    global _pip_install_error
    try:
        import modal  # noqa: F401
        return
    except ImportError:
        pass
    print("[comfyui-modal] 'modal' package not found — installing...")
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "modal"],
            check=True,
            capture_output=True,
            text=True,
        )
        print("[comfyui-modal] 'modal' installed successfully.")
    except subprocess.CalledProcessError as e:
        _pip_install_error = e.stderr or str(e)
        print(f"[comfyui-modal] ERROR: Failed to install 'modal' package: {e.stderr}")
        print("[comfyui-modal] Please install manually: pip install modal")
    except Exception as e:
        _pip_install_error = str(e)
        print(f"[comfyui-modal] ERROR: Unexpected error installing 'modal': {e}")
        print("[comfyui-modal] Please install manually: pip install modal")

_ensure_modal()


_deploy_status = {"state": "idle", "message": ""}

def _get_deployed_version():
    try:
        with open(_DEPLOY_STATE_FILE, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None

def _set_deployed_version(version: str):
    with open(_DEPLOY_STATE_FILE, "w") as f:
        f.write(version)

def _get_comfyapp_version():
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("comfyapp_meta", _COMFYAPP_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return getattr(mod, "COMFYAPP_VERSION", "unknown")
    except Exception as e:
        print(f"[comfyui-modal] Could not read COMFYAPP_VERSION: {e}")
        return "unknown"

def _find_modal_executable():
    import shutil
    modal_cmd = shutil.which("modal")
    if modal_cmd:
        return modal_cmd
    python_dir = os.path.dirname(sys.executable)
    candidates = [
        os.path.join(python_dir, "modal"),
        os.path.join(python_dir, "modal.exe"),
        os.path.join(python_dir, "Scripts", "modal"),
        os.path.join(python_dir, "Scripts", "modal.exe"),
        os.path.expanduser("~/.local/bin/modal"),
        "/usr/local/bin/modal",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None

def _parse_deploy_error(output):
    """Try to extract specific failure info from deploy output."""
    # Look for pip install failures
    m = re.search(r"ERROR: Could not find a version that satisfies the requirement (\S+)", output)
    if m:
        return f"Failed package: {m.group(1)}."
    m = re.search(r"ERROR: No matching distribution found for (\S+)", output)
    if m:
        return f"Failed package: {m.group(1)}."
    if "conflicting dependencies" in output.lower():
        m = re.search(r"(\S+) requires (\S+)", output)
        if m:
            return f"Conflicting dependencies: {m.group(1)} requires {m.group(2)}."
        return "Conflicting dependencies detected."
    # Look for failed node install
    m = re.search(r"Installing (\S+).{0,200}?(?:error|failed|Error)", output, re.IGNORECASE)
    if m:
        return f"Failed node: {m.group(1)}."
    return ""


def _run_deploy_background():
    global _deploy_status

    modal_cmd = _find_modal_executable()
    if not modal_cmd:
        _deploy_status = {
            "state": "error",
            "message": "modal CLI not found. Run: pip install modal",
        }
        print(f"[comfyui-modal] {_deploy_status['message']}")
        return

    _deploy_status = {"state": "deploying", "message": "Running modal deploy..."}
    print(f"[comfyui-modal] Deploying comfyapp.py (modal: {modal_cmd})")

    try:
        result = subprocess.run(
            [modal_cmd, "deploy", _COMFYAPP_PATH],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        combined_output = (result.stdout or "") + "\n" + (result.stderr or "")

        # Always write full log
        try:
            with open(_DEPLOY_LOG_FILE, "w", encoding="utf-8") as f:
                f.write(combined_output)
        except Exception as e:
            print(f"[comfyui-modal] Warning: could not write deploy log: {e}")

        if result.returncode == 0:
            version = _get_comfyapp_version()
            _set_deployed_version(version)
            _deploy_status = {"state": "ready", "message": f"Deployed v{version}"}
            print(f"[comfyui-modal] Deploy succeeded (v{version})")
            if _modal_available:
                try:
                    clear_cache()
                except Exception as e:
                    print(f"[comfyui-modal] clear_cache failed: {e}")
        else:
            combined = combined_output.strip()
            if "token" in combined.lower() or "auth" in combined.lower() or "credentials" in combined.lower():
                msg = "Modal token not set. Run: modal setup"
            else:
                error_prefix = _parse_deploy_error(combined)
                truncated = combined[:2000]
                msg = f"Deploy failed: {truncated}"
                if error_prefix:
                    msg = f"{error_prefix} {msg}"
            _deploy_status = {
                "state": "error",
                "message": msg,
                "details": combined[:2000],
            }
            print(f"[comfyui-modal] {msg[:500]}")
    except subprocess.TimeoutExpired:
        _deploy_status = {"state": "error", "message": "Deploy timed out (10 min)", "details": "Deploy timed out after 10 minutes"}
        print(f"[comfyui-modal] Deploy timed out")
    except Exception as e:
        _deploy_status = {"state": "error", "message": str(e), "details": str(e)}
        print(f"[comfyui-modal] Deploy error: {e}")

_NO_AUTODEPLOY_ENV = "COMFYUI_MODAL_NO_AUTODEPLOY"


def _auto_deploy_disabled() -> bool:
    return os.environ.get(_NO_AUTODEPLOY_ENV, "").strip().lower() in ("1", "true", "yes")


def _maybe_auto_deploy():
    if _auto_deploy_disabled():
        _deploy_status["message"] = f"Auto-deploy disabled by {_NO_AUTODEPLOY_ENV}"
        print(f"[comfyui-modal] {_NO_AUTODEPLOY_ENV} is set — skipping auto-deploy")
        return

    current_version = _get_comfyapp_version()
    deployed_version = _get_deployed_version()

    if current_version == deployed_version:
        _deploy_status["state"] = "ready"
        _deploy_status["message"] = f"Already deployed v{current_version}"
        print(f"[comfyui-modal] comfyapp.py v{current_version} already deployed — skipping deploy")
        return

    print(f"[comfyui-modal] Version changed ({deployed_version} → {current_version}), starting background deploy...")
    t = threading.Thread(target=_run_deploy_background, daemon=True)
    t.start()

try:
    from server import PromptServer
    import execution
    _server = PromptServer.instance
except Exception as e:
    print(f"[comfyui-modal] Could not get PromptServer: {e}")
    _server = None
    execution = None

try:
    import modal as _modal_pkg
    from modal_client import run_prompt, get_object_info, health_check, download_model, batch_download_models, delete_model, set_gpu, get_gpu, sync_custom_nodes, get_sync_status, upload_model_to_volume, upload_model_chunk, clear_cache
    _modal_available = True
    _maybe_auto_deploy()
except ImportError:
    _err_detail = f" (install error: {_pip_install_error})" if _pip_install_error else ""
    print(f"[comfyui-modal] WARNING: 'modal' package not installed.{_err_detail} Run: pip install modal")
    _modal_available = False
    _deploy_msg = "modal package not installed. Run: pip install modal"
    if _pip_install_error:
        _deploy_msg += f" (pip error: {_pip_install_error})"
    _deploy_status = {"state": "error", "message": _deploy_msg}
    def run_prompt(*a, **kw): raise RuntimeError("modal not installed")
    def get_object_info(*a, **kw): raise RuntimeError("modal not installed")
    def health_check(*a, **kw): raise RuntimeError("modal not installed")
    def download_model(*a, **kw): raise RuntimeError("modal not installed")
    def batch_download_models(*a, **kw): raise RuntimeError("modal not installed")
    def delete_model(*a, **kw): raise RuntimeError("modal not installed")
    def sync_custom_nodes(*a, **kw): raise RuntimeError("modal not installed")
    def get_sync_status(*a, **kw): raise RuntimeError("modal not installed")
    def upload_model_to_volume(*a, **kw): raise RuntimeError("modal not installed")
    def upload_model_chunk(*a, **kw): raise RuntimeError("modal not installed")
    def set_gpu(gpu): pass
    def get_gpu(): return "a10g"

_COMFYUI_ROOT = os.path.dirname(os.path.dirname(_NODE_DIR))

# Use ComfyUI's own models directory (honours --base-directory) when available.
try:
    import folder_paths as _folder_paths
    _MODELS_ROOT = _folder_paths.models_dir
except Exception:
    _MODELS_ROOT = os.path.join(_COMFYUI_ROOT, "models")

# Sections of the sidebar Models panel; keys must match FOLDERS in
# web/modal-settings.js. "checkpoints" also lists diffusion_models/ and unet/
# files, and each file keeps its real "folder" so inject/delete use the right path.
_MODELS_PANEL_SECTIONS = {
    "checkpoints": ("checkpoints", "diffusion_models", "unet"),
    "loras": ("loras",),
    "vae": ("vae",),
    "controlnet": ("controlnet",),
    "upscale_models": ("upscale_models",),
    "embeddings": ("embeddings",),
    "clip": ("clip",),
    "text_encoders": ("text_encoders",),
}


def _group_models_for_panel(remote_models: list) -> dict:
    """Group a get_volume_status model listing into the Models panel sections."""
    by_folder: dict = {}
    for m in remote_models:
        if not isinstance(m, dict):
            continue
        folder, name = m.get("folder"), m.get("name")
        if isinstance(folder, str) and isinstance(name, str):
            by_folder.setdefault(folder, []).append(
                {"name": name, "size": m.get("size", 0), "folder": folder}
            )
    return {
        section: [
            f
            for folder in folders
            for f in sorted(by_folder.get(folder, []), key=lambda f: f["name"])
        ]
        for section, folders in _MODELS_PANEL_SECTIONS.items()
    }


def _sync_placeholders_safe(remote_models: list, folders=None):
    """Sync local modal- placeholders; never fails the calling request."""
    try:
        result = sync_placeholders(Path(_MODELS_ROOT), remote_models, folders)
    except OSError as e:
        print(f"[comfyui-modal] Warning: placeholder sync failed: {e}")
        return None
    if result.changed:
        print(f"[comfyui-modal] Placeholders: +{len(result.created)} created, -{len(result.removed)} removed")
    return result


def _create_placeholder_safe(folder: str, filename: str) -> None:
    try:
        create_placeholder(Path(_MODELS_ROOT), folder, filename)
    except OSError as e:
        print(f"[comfyui-modal] Warning: could not create placeholder for {folder}/{filename}: {e}")


def _remove_placeholder_safe(folder: str, filename: str) -> None:
    try:
        remove_placeholder(Path(_MODELS_ROOT), folder, filename)
    except OSError as e:
        print(f"[comfyui-modal] Warning: could not remove placeholder for {folder}/{filename}: {e}")


# ---------------------------------------------------------------------------
# Preflight: check a workflow against the Modal volumes before sending it.
# ---------------------------------------------------------------------------

_SELF_NODE_NAME = os.path.basename(_NODE_DIR)
_MODEL_UPLOAD_CHUNK = 100 * 1024 * 1024
_REMOTE_STATUS_MAX_AGE = 20.0
_REMOTE_STATUS_TIMEOUT = 30.0
_remote_status_cache = {"at": 0.0, "value": None}


def _custom_nodes_root() -> Path:
    return Path(_COMFYUI_ROOT) / "custom_nodes"


def _invalidate_remote_status() -> None:
    _remote_status_cache["value"] = None


async def _remote_status(max_age: float = _REMOTE_STATUS_MAX_AGE):
    """Volume listing from the CPU-only Modal function, cached briefly.

    Returns ``None`` when it cannot be fetched (not deployed yet, offline…), in
    which case callers skip the preflight instead of blocking the prompt.
    """
    cached = _remote_status_cache["value"]
    if cached is not None and time.monotonic() - _remote_status_cache["at"] < max_age:
        return cached
    try:
        status = await asyncio.wait_for(get_sync_status(), timeout=_REMOTE_STATUS_TIMEOUT)
    except Exception as e:
        print(f"[comfyui-modal] Preflight skipped: could not read Modal volume status: {e}")
        return None
    if not isinstance(status, dict):
        return None
    _remote_status_cache["value"] = status
    _remote_status_cache["at"] = time.monotonic()
    return status


def _node_class_mappings():
    """ComfyUI's registry of node classes, or None outside a ComfyUI process."""
    try:
        import nodes as _comfy_nodes
        mappings = getattr(_comfy_nodes, "NODE_CLASS_MAPPINGS", None)
    except Exception:
        return None
    return mappings if isinstance(mappings, dict) else None


def _make_combo_predicate(mappings):
    """Build ``is_combo`` and ``is_local_option`` from the nodes' INPUT_TYPES."""
    cache: dict = {}

    def input_types(class_type: str) -> dict:
        if class_type not in cache:
            specs: dict = {}
            cls = mappings.get(class_type) if mappings else None
            if cls is not None:
                try:
                    declared = cls.INPUT_TYPES()
                except Exception:
                    declared = {}
                if isinstance(declared, dict):
                    for section in ("required", "optional"):
                        section_specs = declared.get(section)
                        if isinstance(section_specs, dict):
                            specs.update(section_specs)
            cache[class_type] = specs
        return cache[class_type]

    def options(class_type: str, input_name: str):
        """The dropdown's values, or None when the input is not a dropdown."""
        spec = input_types(class_type).get(input_name)
        if not isinstance(spec, (list, tuple)) or not spec:
            return None
        if isinstance(spec[0], (list, tuple)):
            return spec[0]
        if spec[0] == "COMBO":
            config = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
            declared = config.get("options")
            return declared if isinstance(declared, (list, tuple)) else ()
        return None

    def is_combo(class_type: str, input_name: str) -> bool:
        return options(class_type, input_name) is not None

    def is_local_option(class_type: str, input_name: str, value: str) -> bool:
        return value in (options(class_type, input_name) or ())

    return is_combo, is_local_option


def _model_search_roots() -> list:
    """Directories ComfyUI searches for model files."""
    roots: list = []
    seen: set = set()

    def add(path) -> None:
        candidate = Path(path)
        key = str(candidate)
        if key not in seen and candidate.is_dir():
            seen.add(key)
            roots.append(candidate)

    try:
        import folder_paths as _fp
        registered = getattr(_fp, "folder_names_and_paths", {})
        for folder_name, entry in registered.items():
            if folder_name in ("custom_nodes", "configs"):
                continue
            for path in entry[0]:
                add(path)
    except Exception:
        pass
    models_root = Path(_MODELS_ROOT)
    try:
        for child in sorted(models_root.iterdir()):
            if not child.name.startswith("."):
                add(child)
    except OSError:
        pass
    return roots


def _custom_node_entry(cls, custom_nodes_root: Path):
    """Name of the custom_nodes/ entry that defines a node class, or None for core nodes."""
    import inspect

    try:
        root = custom_nodes_root.resolve()
        relative = Path(inspect.getfile(cls)).resolve().relative_to(root)
        if relative.parts:
            return relative.parts[0]
    except (TypeError, OSError, ValueError):
        pass
    module_name = getattr(cls, "RELATIVE_PYTHON_MODULE", "") or ""
    if module_name.startswith("custom_nodes."):
        name = module_name.split(".", 1)[1]
        if (custom_nodes_root / name).exists():
            return name
        if (custom_nodes_root / f"{name}.py").exists():
            return f"{name}.py"
    return None


class _Preflight:
    """What has to happen before a workflow can run on Modal."""

    def __init__(self) -> None:
        self.error = None             # ComfyUI error body; set when the prompt must be rejected
        self.node_errors: dict = {}   # ComfyUI node_errors
        self.downloads: list = []     # batch-install items for missing models with a known URL
        self.model_uploads: tuple = ()
        self.node_uploads: tuple = ()
        self.required_nodes: dict = {}  # entry name -> fingerprint the remote must have loaded
        self.required_models: tuple = ()  # folder/path keys the remote must be able to see

    @property
    def rejected(self) -> bool:
        return self.error is not None

    @property
    def message(self) -> str:
        if not self.error:
            return ""
        parts = [str(self.error.get("message", ""))]
        for entry in self.node_errors.values():
            for err in entry.get("errors", []):
                parts.append(f"{entry.get('class_type', '')}: {err.get('message', '')} ({err.get('details', '')})")
        return "; ".join(p for p in parts if p)


def _compute_preflight(workflow: dict, ui_workflow, status: dict) -> _Preflight:
    result = _Preflight()
    mappings = _node_class_mappings()

    # 1. Node types this ComfyUI does not know cannot run anywhere.
    if mappings is not None:
        for node_id, node in workflow.items():
            class_type = node.get("class_type") if isinstance(node, dict) else None
            if isinstance(class_type, str) and class_type not in mappings:
                result.error = missing_node_error(str(node_id), class_type)
                return result

    # 2. Models: upload the ones that exist only locally, reject the ones that exist nowhere.
    listing = status.get("model_files")
    if listing is None:
        listing = status.get("models", [])
    is_combo, is_local_option = _make_combo_predicate(mappings)
    plan = plan_models(
        workflow,
        remote_model_keys(listing),
        _model_search_roots(),
        Path(_MODELS_ROOT),
        is_combo,
        is_local_option,
    )
    result.model_uploads = plan.uploads
    result.required_models = plan.required
    if plan.missing:
        result.node_errors = missing_model_node_errors(plan.missing)
        result.downloads = missing_model_downloads(plan.missing, extract_model_urls(ui_workflow))
        names = ", ".join(sorted({ref.value for ref in plan.missing}))
        result.error = validation_error(f"Not found locally or on Modal: {names}")
        return result

    # 3. Custom nodes: the entries this workflow uses must be on the volume, up to date.
    remote_fingerprints = status.get("custom_node_fingerprints")
    if mappings is not None and isinstance(remote_fingerprints, dict):
        root = _custom_nodes_root()
        needed: set = set()
        for node in workflow.values():
            class_type = node.get("class_type") if isinstance(node, dict) else None
            cls = mappings.get(class_type) if isinstance(class_type, str) else None
            if cls is None:
                continue
            entry = _custom_node_entry(cls, root)
            if entry and entry != _SELF_NODE_NAME:
                needed.add(entry)
        local = {n: f for n, f in fingerprint_entries(root, sorted(needed)).items() if f}
        result.required_nodes = local
        result.node_uploads = plan_sync(local, remote_fingerprints).upload
    return result


async def _run_preflight(workflow: dict, ui_workflow=None) -> _Preflight:
    status = await _remote_status()
    if status is None:
        return _Preflight()
    try:
        return await asyncio.to_thread(_compute_preflight, workflow, ui_workflow, status)
    except Exception as e:
        print(f"[comfyui-modal] Preflight skipped: {e}")
        return _Preflight()


async def _upload_model_file(folder: str, name: str, path, size: int, on_progress=None) -> None:
    """Upload one local model file to the Modal volume in chunks."""
    offset = 0
    with open(path, "rb") as f:
        while True:
            chunk = await asyncio.to_thread(f.read, _MODEL_UPLOAD_CHUNK)
            if not chunk:
                break
            is_last = (offset + len(chunk)) >= size
            await upload_model_chunk(
                chunk_data=chunk,
                folder=folder,
                filename=name,
                offset=offset,
                is_last=is_last,
            )
            offset += len(chunk)
            if on_progress:
                on_progress(offset, size)


async def _upload_custom_nodes(names, fingerprints: dict, on_progress=None) -> None:
    """Upload custom node entries one at a time so no single request gets huge."""
    root = _custom_nodes_root()
    names = list(names)
    for index, name in enumerate(names, start=1):
        if on_progress:
            on_progress(index, len(names), name)
        archive = await asyncio.to_thread(build_archive, root, [name])
        await sync_custom_nodes(archive, {name: fingerprints.get(name, "")}, [])


async def _apply_preflight(preflight: _Preflight, notify) -> None:
    """Upload whatever the workflow needs that Modal does not have yet."""
    uploads = preflight.model_uploads
    for index, model in enumerate(uploads, start=1):
        label = f"Uploading model {index}/{len(uploads)} to Modal: {model.key}"
        notify(label)

        def progress(done: int, total: int, label: str = label) -> None:
            percent = int(done * 100 / total) if total else 100
            notify(f"{label} ({percent}%)")

        await _upload_model_file(model.folder, model.path, model.abs_path, model.size, progress)

    if preflight.node_uploads:
        def node_progress(index: int, total: int, name: str) -> None:
            notify(f"Syncing custom node {index}/{total} to Modal: {name}")

        await _upload_custom_nodes(preflight.node_uploads, preflight.required_nodes, node_progress)

    if uploads or preflight.node_uploads:
        _invalidate_remote_status()

_MODAL_TOML_PATH = os.path.expanduser("~/.modal.toml")
_HF_TOKEN_PATH = os.path.join(os.path.dirname(__file__), ".hf_token")

def _read_hf_token() -> str:
    try:
        with open(_HF_TOKEN_PATH, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""

def _write_hf_token(token: str):
    with open(_HF_TOKEN_PATH, "w") as f:
        f.write(token.strip())

def _is_modal_token_set() -> bool:
    try:
        with open(_MODAL_TOML_PATH, "r") as f:
            content = f.read()
        return "token_id" in content and "token_secret" in content
    except FileNotFoundError:
        return False

def _write_modal_toml(token_id: str, token_secret: str):
    content = f'[default]\ntoken_id = "{token_id}"\ntoken_secret = "{token_secret}"\n'
    os.makedirs(os.path.dirname(_MODAL_TOML_PATH), exist_ok=True)
    with open(_MODAL_TOML_PATH, "w") as f:
        f.write(content)


_queue: asyncio.Queue = asyncio.Queue()
_queue_worker_started = False
_item_counter = 0
_counter_lock = asyncio.Lock()


def _send(sid: str, event: str, data: dict):
    if _server:
        _server.send_sync(event, data, sid)


def _pq():
    return _server.prompt_queue if _server else None


def _register_running(item: tuple) -> int:
    pq = _pq()
    if pq is None:
        return 0
    import heapq
    with pq.mutex:
        try:
            pq.queue.remove(item)
            heapq.heapify(pq.queue)
        except ValueError:
            pass
        key = pq.task_counter
        pq.currently_running[key] = copy.deepcopy(item)
        pq.task_counter += 1
        pq.server.queue_updated()
    return key


def _finish_job(item_id: int, prompt_id: str, outputs: dict, success: bool):
    pq = _pq()
    if pq is None:
        return
    status = execution.PromptQueue.ExecutionStatus(
        status_str='success' if success else 'error',
        completed=success,
        messages=[],
    )
    history_result = {"outputs": outputs, "meta": {}}
    pq.task_done(item_id, history_result, status=status,
                 process_item=lambda prompt: prompt[:5] + prompt[6:])


async def _process_queue():
    while True:
        item, item_id = await _queue.get()
        try:
            await _execute_job(item, item_id)
        finally:
            _queue.task_done()


async def _execute_job(item: tuple, item_id: int):
    number, prompt_id, workflow, extra_data, _, _ = item
    sid = extra_data.get("client_id", "")

    task_key = _register_running(item)

    node_ids = list(workflow.keys())
    _send(sid, "execution_start", {"prompt_id": prompt_id})
    _send(sid, "execution_cached", {"nodes": [], "prompt_id": prompt_id})

    for node_id in node_ids:
        _send(sid, "executing", {"node": node_id, "display_node": node_id, "prompt_id": prompt_id})
        await asyncio.sleep(0)

    success = False
    outputs = {}
    try:
        # Placeholders appear in dropdowns as modal-<name>; Modal has the real <name>.
        remote_workflow = strip_placeholder_prefixes(
            workflow,
            collect_placeholder_names(Path(_MODELS_ROOT)),
        )
        prepared_inputs = prepare_local_workflow_inputs(
            remote_workflow,
            Path(_COMFYUI_ROOT),
        )
        for missing_file in prepared_inputs.missing_files:
            print(f"[comfyui-modal] Warning: input image not found locally: {missing_file}")

        def notify(message: str) -> None:
            _send(sid, "comfymodal.status", {"message": message, "prompt_id": prompt_id})

        # Checked again here: the volume may have changed while the prompt was queued.
        preflight = await _run_preflight(remote_workflow)
        if preflight.rejected:
            raise RuntimeError(preflight.message)
        await _apply_preflight(preflight, notify)
        notify("Running on Modal GPU")
        if preflight.required_nodes or preflight.required_models:
            result = await run_prompt(
                prepared_inputs.workflow,
                prepared_inputs.input_images,
                preflight.required_nodes,
                list(preflight.required_models),
            )
        else:
            result = await run_prompt(prepared_inputs.workflow, prepared_inputs.input_images)
        success = True
    except asyncio.CancelledError:
        _send(sid, "comfymodal.status", {"message": "", "prompt_id": prompt_id})
        _send(sid, "execution_error", {"message": "cancelled", "prompt_id": prompt_id})
        _finish_job(task_key, prompt_id, outputs, success=False)
        raise
    except Exception as e:
        _send(sid, "comfymodal.status", {"message": "", "prompt_id": prompt_id})
        _send(sid, "execution_error", {"message": str(e), "prompt_id": prompt_id})
        _finish_job(task_key, prompt_id, outputs, success=False)
        return

    _send(sid, "comfymodal.status", {"message": "", "prompt_id": prompt_id})

    output_dir = os.path.join(_COMFYUI_ROOT, "output")
    os.makedirs(output_dir, exist_ok=True)

    for img in result.get("images", []):
        img_bytes = base64.b64decode(img["data"])
        local_filename = img["filename"]
        local_path = _unique_path(output_dir, local_filename)
        local_filename = os.path.basename(local_path)
        with open(local_path, "wb") as f:
            f.write(img_bytes)

        node_id = img["node_id"]
        img_entry = {"filename": local_filename, "subfolder": "", "type": "output"}

        if node_id not in outputs:
            outputs[node_id] = {"images": []}
        outputs[node_id]["images"].append(img_entry)

        _send(sid, "executed", {
            "node": node_id,
            "display_node": node_id,
            "prompt_id": prompt_id,
            "output": {"images": [img_entry]},
        })

    for vid in result.get("videos", []):
        vid_bytes = base64.b64decode(vid["data"])
        local_filename = vid["filename"]
        local_path = _unique_path(output_dir, local_filename)
        local_filename = os.path.basename(local_path)
        with open(local_path, "wb") as f:
            f.write(vid_bytes)

        node_id = vid["node_id"]
        vid_entry = {"filename": local_filename, "subfolder": "", "type": "output"}

        if node_id not in outputs:
            outputs[node_id] = {"images": [], "animated": (True,)}
        outputs[node_id].setdefault("images", []).append(vid_entry)
        outputs[node_id]["animated"] = (True,)

        _send(sid, "executed", {
            "node": node_id,
            "display_node": node_id,
            "prompt_id": prompt_id,
            "output": {"images": [vid_entry], "animated": [True]},
        })

    _send(sid, "executing", {"node": None, "display_node": None, "prompt_id": prompt_id})
    _send(sid, "execution_success", {"prompt_id": prompt_id})
    _finish_job(task_key, prompt_id, outputs, success=True)


if _server:
    @_server.routes.get("/comfymodal/auth/status")
    async def modal_auth_status(request: web.Request) -> web.Response:
        return web.json_response({"connected": _is_modal_token_set()})

    @_server.routes.get("/comfymodal/hf-token")
    async def modal_hf_token_get(request: web.Request) -> web.Response:
        token = _read_hf_token()
        return web.json_response({"token": token[:8] + "..." if len(token) > 8 else ("set" if token else "")})

    @_server.routes.post("/comfymodal/hf-token")
    async def modal_hf_token_set(request: web.Request) -> web.Response:
        body = await request.json()
        token = body.get("token", "").strip()
        if token and not token.startswith("hf_"):
            return web.json_response({"status": "error", "message": "HF token must start with hf_"}, status=400)
        _write_hf_token(token)
        return web.json_response({"status": "ok"})

    @_server.routes.post("/comfymodal/auth/setup")
    async def modal_auth_setup(request: web.Request) -> web.Response:
        body = await request.json()
        token_id = body.get("token_id", "").strip()
        token_secret = body.get("token_secret", "").strip()
        if not token_id or not token_secret:
            return web.json_response({"status": "error", "message": "token_id and token_secret required"}, status=400)
        if not token_id.startswith("ak-") or not token_secret.startswith("as-"):
            return web.json_response({"status": "error", "message": "Invalid token format. Token ID starts with ak-, Secret starts with as-"}, status=400)
        try:
            _write_modal_toml(token_id, token_secret)
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=500)
        t = threading.Thread(target=_run_deploy_background, daemon=True)
        t.start()
        return web.json_response({"status": "ok"})

    @_server.routes.post("/comfymodal/prompt")
    async def modal_prompt(request: web.Request) -> web.Response:
        global _queue_worker_started, _item_counter

        body = await request.json()
        workflow = body.get("prompt", body)
        client_id = body.get("client_id", str(uuid.uuid4()))
        prompt_id = str(uuid.uuid4())

        # Reject what can never run before a GPU container is started for it.
        extra = body.get("extra_data") if isinstance(body.get("extra_data"), dict) else {}
        pnginfo = extra.get("extra_pnginfo") if isinstance(extra.get("extra_pnginfo"), dict) else {}
        if isinstance(workflow, dict):
            preflight = await _run_preflight(
                strip_placeholder_prefixes(workflow, collect_placeholder_names(Path(_MODELS_ROOT))),
                pnginfo.get("workflow"),
            )
            if preflight.rejected:
                return web.json_response(
                    {
                        "error": preflight.error,
                        "node_errors": preflight.node_errors,
                        "modal_missing_models": preflight.downloads,
                    },
                    status=400,
                )

        import time
        async with _counter_lock:
            _item_counter += 1
            item_id = _item_counter
            extra_data = {"client_id": client_id, "create_time": int(time.time() * 1000)}
            item = (_item_counter, prompt_id, workflow, extra_data, list(workflow.keys()), {})

        pq = _pq()
        if pq:
            with pq.mutex:
                import heapq
                heapq.heappush(pq.queue, item)
                pq.server.queue_updated()

        await _queue.put((item, item_id))

        if not _queue_worker_started:
            _queue_worker_started = True
            asyncio.create_task(_process_queue())

        return web.json_response({
            "prompt_id": prompt_id,
            "number": _item_counter,
            "node_errors": {},
        })

    @_server.routes.post("/comfymodal/models/batch-install")
    async def modal_batch_model_install(request: web.Request) -> web.Response:
        body = await request.json()
        items = body.get("items", [])
        if not items:
            return web.json_response({"status": "error", "message": "items required"}, status=400)
        for it in items:
            if not it.get("url") or not it.get("filename"):
                return web.json_response({"status": "error", "message": "each item needs url and filename"}, status=400)
        try:
            results = await batch_download_models(items, hf_token=_read_hf_token())
            _invalidate_remote_status()
            for it, res in zip(items, results):
                if isinstance(res, dict) and res.get("status") == "ok":
                    _create_placeholder_safe(it.get("save_path", "checkpoints"), it["filename"])
            return web.json_response({"status": "ok", "results": results})
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=500)

    @_server.routes.post("/comfymodal/model/install")
    async def modal_model_install(request: web.Request) -> web.Response:
        body = await request.json()
        url = body.get("url", "")
        filename = body.get("filename", "")
        save_path = body.get("save_path", "checkpoints")

        if not url or not filename:
            return web.json_response(
                {"status": "error", "message": "url and filename required"},
                status=400,
            )

        try:
            result = await download_model(url=url, filename=filename, save_path=save_path, hf_token=_read_hf_token())
            _invalidate_remote_status()
            _create_placeholder_safe(save_path, filename)
            return web.json_response({"status": "ok", **result})
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=500)

    @_server.routes.get("/comfymodal/deploy/status")
    async def modal_deploy_status(request: web.Request) -> web.Response:
        resp = dict(_deploy_status)
        resp.setdefault("has_log", os.path.isfile(_DEPLOY_LOG_FILE))
        if resp.get("state") != "error":
            resp.setdefault("details", "")
        return web.json_response(resp)

    @_server.routes.get("/comfymodal/deploy/log")
    async def modal_deploy_log(request: web.Request) -> web.Response:
        try:
            file_size = os.path.getsize(_DEPLOY_LOG_FILE)
            max_bytes = 512000  # 500KB
            with open(_DEPLOY_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                if file_size > max_bytes:
                    f.seek(file_size - max_bytes)
                    # Discard partial first line after seek
                    f.readline()
                    log = "[...truncated, showing last 500KB...]\n" + f.read()
                else:
                    log = f.read()
        except FileNotFoundError:
            log = ""
        return web.json_response({"log": log})

    @_server.routes.post("/comfymodal/deploy")
    async def modal_deploy_trigger(request: web.Request) -> web.Response:
        if _deploy_status.get("state") == "deploying":
            return web.json_response({"status": "already_deploying"})
        t = threading.Thread(target=_run_deploy_background, daemon=True)
        t.start()
        return web.json_response({"status": "started"})

    @_server.routes.get("/comfymodal/config")
    async def modal_get_config(request: web.Request) -> web.Response:
        return web.json_response({"gpu": get_gpu()})

    @_server.routes.post("/comfymodal/config")
    async def modal_set_config(request: web.Request) -> web.Response:
        body = await request.json()
        gpu = body.get("gpu", "")
        if not gpu:
            return web.json_response({"status": "error", "message": "gpu required"}, status=400)
        set_gpu(gpu)
        return web.json_response({"status": "ok", "gpu": get_gpu()})

    @_server.routes.get("/comfymodal/health")
    async def modal_health(request: web.Request) -> web.Response:
        mode = request.rel_url.query.get("mode", "deploy")
        if mode == "deploy":
            state = _deploy_status.get("state", "idle")
            if state == "ready":
                return web.json_response({"status": "ok", "mode": "deploy"})
            elif state == "deploying":
                return web.json_response({"status": "deploying"}, status=503)
            else:
                return web.json_response({"status": state, "message": _deploy_status.get("message", "")}, status=503)
        try:
            result = await asyncio.wait_for(health_check(), timeout=10)
            return web.json_response(result)
        except asyncio.TimeoutError:
            return web.json_response({"status": "error", "message": "timeout"}, status=503)
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)

    @_server.routes.get("/comfymodal/object_info")
    async def modal_object_info(request: web.Request) -> web.Response:
        try:
            result = await get_object_info()
            return web.json_response(result)
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)

    @_server.routes.delete("/comfymodal/cancel/{client_id}")
    async def modal_cancel(request: web.Request) -> web.Response:
        client_id = request.match_info.get("client_id", "")
        return web.json_response({"status": "not_supported"}, status=404)

    @_server.routes.get("/comfymodal/models")
    async def modal_list_models(request: web.Request) -> web.Response:
        # get_volume_status is a CPU-only Modal function, so this never wakes a GPU container.
        try:
            remote = await get_sync_status()
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)

        remote_models = remote.get("models", []) if isinstance(remote, dict) else []
        # The listing covers every folder on the volume, so prune stale placeholders everywhere.
        sync = _sync_placeholders_safe(remote_models)
        result = _group_models_for_panel(remote_models)
        models_root = Path(_MODELS_ROOT)
        for files in result.values():
            for f in files:
                f["local"] = local_reference(models_root, f["folder"], f["name"])
        result["_placeholders"] = {"changed": bool(sync and sync.changed)}
        return web.json_response(result)

    @_server.routes.post("/comfymodal/models/inject")
    async def modal_inject_placeholder(request: web.Request) -> web.Response:
        """Create a local modal-<filename> placeholder so node dropdowns list the model."""
        body = await request.json()
        folder = body.get("folder", "")
        filename = body.get("filename", "")
        models_root = Path(_MODELS_ROOT)
        if local_reference(models_root, folder, filename) == "file":
            return web.json_response({"status": "ok", "local": "file", "name": filename})
        try:
            dest = create_placeholder(models_root, folder, filename)
        except OSError as e:
            return web.json_response({"status": "error", "message": str(e)}, status=500)
        if dest is None:
            return web.json_response(
                {"status": "error", "message": f"Cannot create a placeholder for {folder}/{filename}"},
                status=400,
            )
        return web.json_response({"status": "ok", "local": "placeholder", "name": dest.name})

    @_server.routes.delete("/comfymodal/models/{folder}/{filename}")
    async def modal_delete_model(request: web.Request) -> web.Response:
        folder = request.match_info.get("folder", "")
        filename = request.match_info.get("filename", "")
        if not folder or not filename:
            return web.json_response({"status": "error", "message": "folder and filename required"}, status=400)
        try:
            result = await delete_model(folder=folder, filename=filename)
            _invalidate_remote_status()
            if isinstance(result, dict) and result.get("status") == "ok":
                _remove_placeholder_safe(folder, filename)
            return web.json_response(result)
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=500)

    @_server.routes.get("/comfymodal/sync/status")
    async def modal_sync_status(request: web.Request) -> web.Response:
        """Get sync status: compare local models/custom_nodes with remote volumes."""
        try:
            # Get remote volume status
            remote = await get_sync_status()
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)

        # get_volume_status lists every folder, so stale placeholders can be pruned everywhere.
        placeholder_sync = _sync_placeholders_safe(remote.get("models", []))

        # Scan local models
        models_root = _MODELS_ROOT
        local_models = []
        if os.path.isdir(models_root):
            for folder in os.listdir(models_root):
                folder_path = os.path.join(models_root, folder)
                if not os.path.isdir(folder_path):
                    continue
                for fname in os.listdir(folder_path):
                    fpath = os.path.join(folder_path, fname)
                    if os.path.isfile(fpath) and not fname.startswith("."):
                        size = os.path.getsize(fpath)
                        if size > 0:  # skip empty placeholder files
                            local_models.append({"folder": folder, "name": fname, "size": size})

        # Scan local custom nodes (this plugin itself is never sent to Modal)
        cn_root = _custom_nodes_root()
        local_custom_nodes = list_local_entries(cn_root, exclude={_SELF_NODE_NAME})
        local_fingerprints = await asyncio.to_thread(fingerprint_entries, cn_root, local_custom_nodes)

        # Compare
        remote_models = remote.get("models", [])
        remote_model_keys = {f"{m['folder']}/{m['name']}" for m in remote_models}
        local_model_keys = {f"{m['folder']}/{m['name']}" for m in local_models}

        synced_models = [m for m in local_models if f"{m['folder']}/{m['name']}" in remote_model_keys]
        pending_models = [m for m in local_models if f"{m['folder']}/{m['name']}" not in remote_model_keys]

        remote_cn = set(remote.get("custom_node_entries", remote.get("custom_nodes", [])))
        remote_fingerprints = remote.get("custom_node_fingerprints")
        if isinstance(remote_fingerprints, dict):
            # Pending also covers entries that changed locally since the last sync.
            pending_cn = list(plan_sync(local_fingerprints, remote_fingerprints).upload)
        else:
            pending_cn = sorted(set(local_custom_nodes) - remote_cn)
        synced_cn = sorted(set(local_custom_nodes) - set(pending_cn))

        return web.json_response({
            "status": "ok",
            "models": {
                "local": local_models,
                "remote": remote_models,
                "synced": synced_models,
                "pending": pending_models,
            },
            "custom_nodes": {
                "local": local_custom_nodes,
                "remote": sorted(remote_cn),
                "synced": synced_cn,
                "pending": pending_cn,
            },
            "placeholders": {
                "created": list(placeholder_sync.created) if placeholder_sync else [],
                "removed": list(placeholder_sync.removed) if placeholder_sync else [],
            },
        })

    @_server.routes.post("/comfymodal/sync/models")
    async def modal_sync_models(request: web.Request) -> web.Response:
        """Upload local models that are not yet on the remote volume."""
        try:
            remote = await get_sync_status()
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)

        remote_model_keys = {f"{m['folder']}/{m['name']}" for m in remote.get("models", [])}

        # Scan local models
        models_root = _MODELS_ROOT
        to_upload = []
        if os.path.isdir(models_root):
            for folder in os.listdir(models_root):
                folder_path = os.path.join(models_root, folder)
                if not os.path.isdir(folder_path):
                    continue
                for fname in os.listdir(folder_path):
                    fpath = os.path.join(folder_path, fname)
                    if not os.path.isfile(fpath) or fname.startswith("."):
                        continue
                    size = os.path.getsize(fpath)
                    if size == 0:
                        continue
                    key = f"{folder}/{fname}"
                    if key not in remote_model_keys:
                        to_upload.append({"folder": folder, "name": fname, "path": fpath, "size": size})

        if not to_upload:
            return web.json_response({"status": "ok", "message": "All models already synced", "uploaded": 0})

        uploaded = 0
        errors = []
        for item in to_upload:
            try:
                await _upload_model_file(item["folder"], item["name"], item["path"], item["size"])
                uploaded += 1
            except Exception as e:
                errors.append({"name": f"{item['folder']}/{item['name']}", "error": str(e)})
        _invalidate_remote_status()

        result = {"status": "ok", "uploaded": uploaded, "total": len(to_upload)}
        if errors:
            result["errors"] = errors
        return web.json_response(result)

    @_server.routes.post("/comfymodal/sync/custom-nodes")
    async def modal_sync_custom_nodes(request: web.Request) -> web.Response:
        """Make the Modal volume mirror the local custom_nodes directory.

        Only entries that changed since the last sync are uploaded; entries that
        no longer exist locally are removed from the volume.
        """
        cn_root = _custom_nodes_root()
        if not cn_root.is_dir():
            return web.json_response({"status": "error", "message": "custom_nodes directory not found"}, status=400)

        try:
            remote = await get_sync_status()
        except Exception as e:
            return web.json_response({"status": "error", "message": str(e)}, status=503)
        remote = remote if isinstance(remote, dict) else {}

        names = list_local_entries(cn_root, exclude={_SELF_NODE_NAME})
        local = await asyncio.to_thread(fingerprint_entries, cn_root, names)
        remote_fingerprints = remote.get("custom_node_fingerprints")
        plan = plan_sync(
            local,
            remote_fingerprints if isinstance(remote_fingerprints, dict) else {},
            remote.get("custom_node_entries", remote.get("custom_nodes", [])),
            mirror=True,
        )

        try:
            await _upload_custom_nodes(plan.upload, local)
            if plan.delete:
                await sync_custom_nodes(b"", {}, list(plan.delete))
        except Exception as e:
            _invalidate_remote_status()
            return web.json_response({"status": "error", "message": str(e)}, status=500)
        _invalidate_remote_status()
        return web.json_response({
            "status": "ok",
            "nodes": names,
            "updated": list(plan.upload),
            "removed": list(plan.delete),
        })

    print("[comfyui-modal] Routes registered: /comfymodal/prompt, /comfymodal/model/install, /comfymodal/models/batch-install, /comfymodal/health, /comfymodal/object_info, /comfymodal/cancel/{id}, /comfymodal/models, /comfymodal/models/inject, /comfymodal/sync/status, /comfymodal/sync/models, /comfymodal/sync/custom-nodes")
