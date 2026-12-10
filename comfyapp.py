import subprocess
import sys
import time
import json
import uuid
import os
import modal

# Keep the node directory importable so `add_local_python_source("workflow_inputs")`
# can locate the module when `modal deploy` runs locally.
_NODE_DIR = os.path.dirname(os.path.abspath(__file__))
if _NODE_DIR not in sys.path:
    sys.path.insert(0, _NODE_DIR)

# NOTE: Do not import local helper modules (e.g. workflow_inputs) at module level.
# Modal imports this file in every container, so a top-level import fails in any
# container whose image does not ship that module (see issue #20). Import inside
# the function that needs it instead.

# Bump this version whenever comfyapp.py (or a module it ships, like
# workflow_inputs.py) changes. The custom node compares this against the last
# deployed version and re-runs `modal deploy` only when the version changes.
COMFYAPP_VERSION = "2.1.0"

APP_NAME = "comfyui"
VOLUME_NAME = "comfyui-models"
CUSTOM_NODES_VOLUME_NAME = "comfyui-custom-nodes"
COMFYUI_PORT = 8188
COMFYUI_API_PORT = 8189
MODELS_PATH = "/root/models"
CUSTOM_NODES_PATH = "/root/custom_nodes_vol"
# Fingerprints of the custom node entries on the volume, written by the sync function.
NODE_MANIFEST_NAME = ".comfyui-modal-manifest.json"
# Model uploads are written under this suffix and renamed when complete.
PARTIAL_SUFFIX = ".part"

SUPPORTED_GPUS = ["a10g", "a100", "t4"]


def _read_node_manifest() -> dict:
    """Return {entry name: fingerprint} for the custom nodes volume."""
    try:
        with open(os.path.join(CUSTOM_NODES_PATH, NODE_MANIFEST_NAME), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def _write_node_manifest(manifest: dict) -> None:
    with open(os.path.join(CUSTOM_NODES_PATH, NODE_MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)


def _is_node_entry(name: str, path: str) -> bool:
    """A custom node package directory or single-file node on the volume."""
    if name.startswith("."):
        return False
    return os.path.isdir(path) or (os.path.isfile(path) and name.endswith(".py"))


def _safe_volume_path(root: str, *parts: str) -> str:
    """Join parts under root, rejecting anything that would escape it."""
    root_real = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root_real, *parts))
    if target != root_real and not target.startswith(root_real + os.sep):
        raise ValueError(f"Unsafe path: {'/'.join(parts)}")
    return target


image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "git",
        "libgl1",
        "libglib2.0-0",
        "libsm6",
        "libxrender1",
        "libxext6",
        "ffmpeg",
    )
    .pip_install("comfy-cli==1.3.7")
    .run_commands(
        "comfy --skip-prompt install --nvidia",
        gpu="a10g",
    )
    .add_local_python_source("workflow_inputs")
)

download_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("httpx>=0.27.0")
    .add_local_python_source("workflow_inputs")
)

# Lightweight image for volume utility functions (sync, status, uploads).
util_image = (
    modal.Image.debian_slim(python_version="3.11")
    .add_local_python_source("workflow_inputs")
)

app = modal.App(APP_NAME, image=image)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
custom_nodes_vol = modal.Volume.from_name(CUSTOM_NODES_VOLUME_NAME, create_if_missing=True)


@app.function(
    gpu="a10g",
    cpu=4,
    memory=16384,
    timeout=3600,
    min_containers=0,
    scaledown_window=2,
    volumes={MODELS_PATH: vol, CUSTOM_NODES_PATH: custom_nodes_vol},
)
@modal.web_server(COMFYUI_PORT, startup_timeout=300)
def ui():
    subprocess.Popen(
        f"comfy launch -- --listen 0.0.0.0 --port {COMFYUI_PORT}",
        shell=True,
    )


@app.function(
    image=download_image,
    cpu=2,
    memory=512,
    timeout=1800,
    volumes={MODELS_PATH: vol},
)
def download_model_to_volume(url: str, filename: str, save_path: str = "checkpoints", hf_token: str = ""):
    import httpx
    from pathlib import Path

    dest = Path(MODELS_PATH) / save_path / filename
    dest.parent.mkdir(parents=True, exist_ok=True)

    if dest.exists():
        return {"status": "ok", "skipped": True, "path": str(dest)}

    headers = {}
    if hf_token and "huggingface.co" in url:
        headers["Authorization"] = f"Bearer {hf_token}"

    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=1800) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        downloaded = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(chunk_size=1048576):
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded / total * 100
                    sys.stdout.write(f"\r  {pct:.1f}%  ({downloaded // 1024**2} MB / {total // 1024**2} MB)")
                    sys.stdout.flush()

    vol.commit()
    return {"status": "ok", "path": str(dest)}


@app.function(
    image=download_image,
    cpu=2,
    memory=512,
    timeout=1800,
    volumes={MODELS_PATH: vol},
)
def batch_download_models(items: list, hf_token: str = "") -> list:
    results = list(
        download_model_to_volume.starmap(
            [(item["url"], item["filename"], item.get("save_path", "checkpoints"), hf_token) for item in items]
        )
    )
    return results


@app.function(
    image=util_image,
    cpu=2,
    memory=4096,
    timeout=1800,
    volumes={CUSTOM_NODES_PATH: custom_nodes_vol},
)
def sync_custom_nodes_to_volume(archive_data: bytes, fingerprints: dict = None, delete: list = None) -> dict:
    """Apply an incremental custom node update to the volume.

    ``archive_data`` is a tar.gz whose top-level entries replace the entries of
    the same name. ``fingerprints`` maps each uploaded entry to its fingerprint,
    which is stored in the manifest. ``delete`` lists entries to remove.
    Entries not mentioned are left untouched.
    """
    import tarfile
    import io
    import os
    import shutil

    fingerprints = fingerprints or {}
    delete = delete or []
    custom_nodes_vol.reload()
    manifest = _read_node_manifest()

    def remove_entry(name: str) -> None:
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            raise ValueError(f"Unsafe custom node name: {name!r}")
        path = os.path.join(CUSTOM_NODES_PATH, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        elif os.path.lexists(path):
            os.remove(path)

    staging_dir = os.path.join(CUSTOM_NODES_PATH, ".staging")
    if os.path.exists(staging_dir):
        shutil.rmtree(staging_dir)

    updated = []
    if archive_data:
        os.makedirs(staging_dir)
        buf = io.BytesIO(archive_data)
        staging_real = os.path.realpath(staging_dir)
        with tarfile.open(fileobj=buf, mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.name.startswith("/") or ".." in member.name.split("/"):
                    raise ValueError(f"Tar member '{member.name}' contains unsafe path")
                member_path = os.path.realpath(os.path.join(staging_real, member.name))
                if member_path != staging_real and not member_path.startswith(staging_real + os.sep):
                    raise ValueError(f"Tar member '{member.name}' would extract outside target directory")
                if member.issym() or member.islnk():
                    raise ValueError(f"Tar member '{member.name}' is a link")
            tar.extractall(path=staging_dir, filter="data")

        for name in sorted(os.listdir(staging_dir)):
            remove_entry(name)
            shutil.move(os.path.join(staging_dir, name), os.path.join(CUSTOM_NODES_PATH, name))
            manifest[name] = str(fingerprints.get(name, ""))
            updated.append(name)
        shutil.rmtree(staging_dir)

    removed = []
    for name in delete:
        remove_entry(name)
        manifest.pop(name, None)
        removed.append(name)

    # Drop manifest records for entries that no longer exist.
    manifest = {
        name: fingerprint
        for name, fingerprint in manifest.items()
        if os.path.lexists(os.path.join(CUSTOM_NODES_PATH, name))
    }
    _write_node_manifest(manifest)
    custom_nodes_vol.commit()

    nodes = sorted(
        name for name in os.listdir(CUSTOM_NODES_PATH)
        if _is_node_entry(name, os.path.join(CUSTOM_NODES_PATH, name))
    )
    return {"status": "ok", "nodes": nodes, "updated": updated, "removed": removed, "fingerprints": manifest}


@app.function(
    image=util_image,
    cpu=1,
    memory=512,
    timeout=60,
    volumes={MODELS_PATH: vol, CUSTOM_NODES_PATH: custom_nodes_vol},
)
def get_volume_status() -> dict:
    """Return current state of both volumes."""
    import os

    vol.reload()
    custom_nodes_vol.reload()

    # "models" lists the files directly inside each folder (used by the Models panel).
    # "model_files" lists every file recursively, with a path relative to its folder.
    models = []
    model_files = []
    if os.path.isdir(MODELS_PATH):
        for folder in sorted(os.listdir(MODELS_PATH)):
            folder_path = os.path.join(MODELS_PATH, folder)
            if not os.path.isdir(folder_path) or folder.startswith("."):
                continue
            for current, dirnames, filenames in os.walk(folder_path):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for fname in sorted(filenames):
                    if fname.startswith(".") or fname.endswith(PARTIAL_SUFFIX):
                        continue
                    fpath = os.path.join(current, fname)
                    if not os.path.isfile(fpath):
                        continue
                    size = os.path.getsize(fpath)
                    relative = os.path.relpath(fpath, folder_path).replace(os.sep, "/")
                    model_files.append({"folder": folder, "path": relative, "size": size})
                    if current == folder_path:
                        models.append({"folder": folder, "name": fname, "size": size})

    # "custom_nodes" lists package directories; fingerprints also cover single-file nodes.
    custom_nodes = []
    entries = []
    if os.path.isdir(CUSTOM_NODES_PATH):
        for d in sorted(os.listdir(CUSTOM_NODES_PATH)):
            path = os.path.join(CUSTOM_NODES_PATH, d)
            if not _is_node_entry(d, path):
                continue
            entries.append(d)
            if os.path.isdir(path):
                custom_nodes.append(d)

    manifest = _read_node_manifest()
    return {
        "models": models,
        "model_files": model_files,
        "custom_nodes": custom_nodes,
        "custom_node_entries": entries,
        "custom_node_fingerprints": {name: manifest.get(name, "") for name in entries},
    }


@app.function(
    image=util_image,
    cpu=2,
    memory=4096,
    timeout=1800,
    volumes={MODELS_PATH: vol},
)
def upload_model_to_volume(file_data: bytes, folder: str, filename: str) -> dict:
    """Upload a model file directly to the volume."""
    import os
    from pathlib import Path

    dest = Path(MODELS_PATH) / folder / filename
    dest.parent.mkdir(parents=True, exist_ok=True)

    with open(dest, "wb") as f:
        f.write(file_data)

    vol.commit()
    return {"status": "ok", "path": str(dest), "size": len(file_data)}


@app.function(
    image=util_image,
    cpu=2,
    memory=4096,
    timeout=3600,
    volumes={MODELS_PATH: vol},
)
def upload_model_chunk(chunk_data: bytes, folder: str, filename: str, offset: int, is_last: bool) -> dict:
    """Upload a model file chunk to the volume. Chunks are appended sequentially.

    ``filename`` may contain sub-folders. Data is written to ``<filename>.part``
    and renamed after the last chunk, so an interrupted upload never looks like
    a complete model.
    """
    import os

    dest = _safe_volume_path(MODELS_PATH, folder, *filename.replace("\\", "/").split("/"))
    partial = dest + PARTIAL_SUFFIX
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    if offset > 0:
        # A new container may serve this chunk; pick up what earlier chunks committed.
        vol.reload()
        current = os.path.getsize(partial) if os.path.exists(partial) else 0
        if current != offset:
            raise RuntimeError(
                f"Upload of {folder}/{filename} is out of sync (have {current} bytes, expected {offset})"
            )

    with open(partial, "ab" if offset > 0 else "wb") as f:
        f.write(chunk_data)

    if is_last:
        os.replace(partial, dest)
        vol.commit()
        return {"status": "ok", "path": dest, "size": os.path.getsize(dest)}

    vol.commit()
    return {"status": "partial", "offset": offset + len(chunk_data)}


class _ComfyAPIMixin:
    """Shared implementation for all GPU-specific ComfyAPI classes."""

    @modal.enter(snap=True)
    def startup(self):
        import os
        import shutil
        import threading

        self._nodes_lock = threading.Lock()
        self._loaded_nodes = {}
        self._attempted_nodes = {}
        self._node_install_errors = {}

        # Symlink models from volume into ComfyUI
        comfy_models = "/root/comfy/ComfyUI/models"
        if os.path.isdir(comfy_models) and not os.path.islink(comfy_models):
            shutil.rmtree(comfy_models)
        if not os.path.islink(comfy_models):
            os.symlink(MODELS_PATH, comfy_models)

        vol.reload()
        custom_nodes_vol.reload()
        self._link_custom_nodes()
        self._start_comfy()
        self._wait_for_comfy()

    def _start_comfy(self):
        # `comfy launch` is a wrapper that runs ComfyUI as a child process. Give it
        # its own process group so _stop_comfy can stop the whole tree.
        self._proc = subprocess.Popen(
            ["comfy", "launch", "--", "--listen", "0.0.0.0",
             f"--port={COMFYUI_API_PORT}", "--disable-auto-launch"],
            start_new_session=True,
        )

    def _comfy_port_open(self):
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            return sock.connect_ex(("127.0.0.1", COMFYUI_API_PORT)) == 0

    def _stop_comfy(self):
        """Stop ComfyUI and wait until its port is free again."""
        import os
        import signal

        proc = getattr(self, "_proc", None)
        if proc is None:
            return

        def signal_tree(sig):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                if proc.poll() is None:
                    proc.send_signal(sig)

        def wait_until_stopped(seconds):
            deadline = time.time() + seconds
            while time.time() < deadline:
                if proc.poll() is not None and not self._comfy_port_open():
                    return True
                time.sleep(0.2)
            return False

        signal_tree(signal.SIGTERM)
        if not wait_until_stopped(15):
            signal_tree(signal.SIGKILL)
            if not wait_until_stopped(10):
                raise RuntimeError("Could not stop the running ComfyUI process")
        self._proc = None

    def _link_custom_nodes(self):
        """Symlink volume custom nodes into ComfyUI and install their requirements.

        Records the fingerprint of every linked entry in ``self._loaded_nodes`` so
        a later request can tell whether the running ComfyUI is out of date.
        """
        import os

        comfy_custom_nodes = "/root/comfy/ComfyUI/custom_nodes"
        os.makedirs(comfy_custom_nodes, exist_ok=True)

        # Entries deleted from the volume leave dangling symlinks behind.
        for name in os.listdir(comfy_custom_nodes):
            dst = os.path.join(comfy_custom_nodes, name)
            if os.path.islink(dst) and not os.path.exists(dst):
                os.unlink(dst)

        manifest = _read_node_manifest()
        previous = getattr(self, "_loaded_nodes", {})
        loaded = {}
        errors = {}
        if os.path.isdir(CUSTOM_NODES_PATH):
            for name in sorted(os.listdir(CUSTOM_NODES_PATH)):
                src = os.path.join(CUSTOM_NODES_PATH, name)
                if not _is_node_entry(name, src):
                    continue
                dst = os.path.join(comfy_custom_nodes, name)
                if os.path.lexists(dst) and not os.path.islink(dst):
                    # The image already ships this node (e.g. ComfyUI-Manager); keep it.
                    continue
                if not os.path.lexists(dst):
                    os.symlink(src, dst)
                fingerprint = manifest.get(name, "")
                loaded[name] = fingerprint
                if name in previous and previous[name] == fingerprint:
                    if name in self._node_install_errors:
                        errors[name] = self._node_install_errors[name]
                    continue
                error = self._install_node_requirements(name, src)
                if error:
                    errors[name] = error
        self._loaded_nodes = loaded
        self._node_install_errors = errors

    def _install_node_requirements(self, name, src):
        """pip-install a node's requirements.txt. Returns an error summary or ''."""
        import os

        req_file = os.path.join(src, "requirements.txt")
        if not os.path.isfile(req_file):
            return ""
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", req_file],
                capture_output=True, text=True, timeout=600,
            )
        except Exception as e:
            print(f"[comfyui-modal] WARNING: Failed to install requirements for {name}: {e}")
            return str(e)
        if result.returncode != 0:
            tail = (result.stderr or result.stdout or "").strip()[-600:]
            print(f"[comfyui-modal] WARNING: pip install failed for {name}:\n{tail}")
            return tail or f"pip exited with code {result.returncode}"
        return ""

    def _ensure_custom_nodes(self, required):
        """Restart ComfyUI when the volume holds custom nodes newer than the loaded ones.

        ``required`` maps entry name to the fingerprint the caller just synced.
        Memory snapshots and warm containers keep running the ComfyUI process
        that was started earlier, which only knows the nodes of that moment.
        """
        if not required:
            return

        def is_current(name, fingerprint):
            return (
                self._loaded_nodes.get(name) == fingerprint
                or self._attempted_nodes.get(name) == fingerprint
            )

        with self._nodes_lock:
            if all(is_current(n, f) for n, f in required.items()):
                return
            print("[comfyui-modal] Custom nodes changed on the volume; restarting ComfyUI")
            self._stop_comfy()
            try:
                custom_nodes_vol.reload()
            except Exception as e:
                print(f"[comfyui-modal] WARNING: could not reload custom nodes volume: {e}")
            self._link_custom_nodes()
            # Remember what was asked for, so an entry that cannot be loaded does
            # not restart ComfyUI again on every prompt.
            self._attempted_nodes.update(required)
            self._start_comfy()
            self._wait_for_comfy()

    def _ensure_models(self, required):
        """Reload the models volume when a model the workflow needs is not visible.

        A running container keeps the view of the volume it started with, so a
        model uploaded or downloaded afterwards is invisible until a reload.
        ``required`` lists ``folder/path`` keys relative to the models volume.
        """
        import os

        if not required:
            return

        def missing():
            result = []
            for key in required:
                try:
                    path = _safe_volume_path(MODELS_PATH, *str(key).split("/"))
                except ValueError:
                    continue
                if not os.path.isfile(path):
                    result.append(key)
            return result

        if not missing():
            return
        with self._nodes_lock:
            if not missing():
                return
            try:
                vol.reload()
                return
            except Exception as e:
                # reload() refuses while ComfyUI holds model files open.
                print(f"[comfyui-modal] Models volume reload needs a ComfyUI restart: {e}")
            self._stop_comfy()
            try:
                vol.reload()
            except Exception as e:
                print(f"[comfyui-modal] WARNING: could not reload models volume: {e}")
            self._start_comfy()
            self._wait_for_comfy()

    def _install_error_note(self):
        errors = getattr(self, "_node_install_errors", None)
        if not errors:
            return ""
        names = ", ".join(sorted(errors))
        return f" Note: installing requirements on Modal failed for custom node(s): {names}."

    @modal.enter(snap=False)
    def restore(self):
        self._wait_for_comfy()

    @modal.exit()
    def shutdown(self):
        self._stop_comfy()

    def _wait_for_comfy(self):
        import urllib.request
        for _ in range(120):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{COMFYUI_API_PORT}/system_stats")
                return
            except Exception:
                time.sleep(1)
        raise RuntimeError("ComfyUI API failed to start")

    @modal.method()
    def object_info(self):
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{COMFYUI_API_PORT}/object_info") as r:
            return json.loads(r.read())

    @modal.method()
    def run_prompt(
        self,
        workflow: dict,
        input_images: dict = None,
        required_nodes: dict = None,
        required_models: list = None,
    ) -> dict:
        import urllib.request
        import urllib.error
        from pathlib import Path

        self._ensure_models(required_models)
        self._ensure_custom_nodes(required_nodes)

        if input_images:
            from workflow_inputs import stage_remote_input_images

            stage_remote_input_images(
                Path("/root/comfy/ComfyUI/input"),
                input_images,
            )

        client_id = str(uuid.uuid4())
        payload = json.dumps({"prompt": workflow, "client_id": client_id}).encode()

        req = urllib.request.Request(
            f"http://127.0.0.1:{COMFYUI_API_PORT}/prompt",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as r:
                queued = json.loads(r.read())
        except urllib.error.HTTPError as e:
            # Read the response body for validation error details
            error_body = ""
            try:
                error_body = e.read().decode("utf-8", errors="replace")
                error_data = json.loads(error_body)
                # Extract meaningful error info from ComfyUI's response
                node_errors = error_data.get("node_errors", {})
                if node_errors:
                    msgs = []
                    for node_id, err_info in node_errors.items():
                        class_type = err_info.get("class_type", f"Node {node_id}")
                        for err in err_info.get("errors", []):
                            msgs.append(f"{class_type}: {err.get('message', 'unknown error')}")
                    if msgs:
                        raise RuntimeError(f"Workflow validation failed: {'; '.join(msgs)}.{self._install_error_note()}") from e
                # Fallback: use the message field
                msg = error_data.get("message", "") or error_data.get("error", "")
                if msg:
                    raise RuntimeError(f"Workflow validation failed: {msg}.{self._install_error_note()}") from e
            except (json.JSONDecodeError, RuntimeError):
                if isinstance(sys.exc_info()[1], RuntimeError):
                    raise
            raise RuntimeError(f"ComfyUI rejected the prompt (HTTP {e.code}): {error_body[:500]}") from e

        prompt_id = queued["prompt_id"]
        return self._poll_until_done(prompt_id, client_id)

    def _poll_until_done(self, prompt_id: str, client_id: str) -> dict:
        import urllib.request
        delay = 0.5
        elapsed = 0.0
        while elapsed < 3600:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{COMFYUI_API_PORT}/history/{prompt_id}"
            ) as r:
                history = json.loads(r.read())
            if prompt_id in history:
                outputs = history[prompt_id].get("outputs", {})
                return self._collect_outputs(outputs)
            time.sleep(delay)
            elapsed += delay
            delay = min(delay * 1.5, 5.0)
        raise TimeoutError(f"Prompt {prompt_id} timed out")

    def _collect_outputs(self, outputs: dict) -> dict:
        import urllib.request
        import base64

        images = []
        videos = []

        for node_id, node_output in outputs.items():
            for img in node_output.get("images", []):
                animated = node_output.get("animated", (False,))
                is_animated = animated[0] if animated else False
                url = (
                    f"http://127.0.0.1:{COMFYUI_API_PORT}/view"
                    f"?filename={img['filename']}&subfolder={img.get('subfolder','')}&type={img.get('type','output')}"
                )
                with urllib.request.urlopen(url) as r:
                    data = base64.b64encode(r.read()).decode()
                entry = {"filename": img["filename"], "data": data, "node_id": node_id}
                if is_animated:
                    videos.append(entry)
                else:
                    images.append(entry)

            for vid in node_output.get("gifs", []):
                url = (
                    f"http://127.0.0.1:{COMFYUI_API_PORT}/view"
                    f"?filename={vid['filename']}&subfolder={vid.get('subfolder','')}&type={vid.get('type','output')}"
                )
                with urllib.request.urlopen(url) as r:
                    data = base64.b64encode(r.read()).decode()
                videos.append({"filename": vid["filename"], "data": data, "node_id": node_id})

        return {"images": images, "videos": videos}

    @modal.method()
    def health(self):
        return {"status": "ok"}

    @modal.method()
    def delete_model(self, folder: str, filename: str):
        import os
        safe_folder = os.path.basename(folder)
        safe_file = os.path.basename(filename)
        target = os.path.join(MODELS_PATH, safe_folder, safe_file)
        if not os.path.isfile(target):
            return {"status": "error", "message": "File not found"}
        os.remove(target)
        vol.commit()
        return {"status": "ok", "deleted": f"{safe_folder}/{safe_file}"}


@app.cls(
    gpu="a10g",
    cpu=4,
    memory=16384,
    timeout=3600,
    min_containers=0,
    # Keep containers warm for 60s to avoid cold-start costs during iterative workflows
    scaledown_window=60,
    volumes={MODELS_PATH: vol, CUSTOM_NODES_PATH: custom_nodes_vol},
    enable_memory_snapshot=True,
    experimental_options={"enable_gpu_snapshot": True},
)
@modal.concurrent(max_inputs=4)
class ComfyAPI(_ComfyAPIMixin):
    pass


@app.cls(
    gpu="a100",
    cpu=4,
    memory=32768,
    timeout=3600,
    min_containers=0,
    # Keep containers warm for 60s to avoid cold-start costs during iterative workflows
    scaledown_window=60,
    volumes={MODELS_PATH: vol, CUSTOM_NODES_PATH: custom_nodes_vol},
    enable_memory_snapshot=True,
    experimental_options={"enable_gpu_snapshot": True},
)
@modal.concurrent(max_inputs=4)
class ComfyAPI_A100(_ComfyAPIMixin):
    pass


@app.cls(
    gpu="t4",
    cpu=2,
    memory=8192,
    timeout=3600,
    min_containers=0,
    # Keep containers warm for 60s to avoid cold-start costs during iterative workflows
    scaledown_window=60,
    volumes={MODELS_PATH: vol, CUSTOM_NODES_PATH: custom_nodes_vol},
    enable_memory_snapshot=True,
    experimental_options={"enable_gpu_snapshot": True},
)
@modal.concurrent(max_inputs=4)
class ComfyAPI_T4(_ComfyAPIMixin):
    pass
