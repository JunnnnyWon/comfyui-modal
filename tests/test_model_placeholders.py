from __future__ import annotations

from pathlib import Path

from model_placeholders import (
    collect_placeholder_names,
    create_placeholder,
    local_reference,
    remove_placeholder,
    strip_placeholder_prefixes,
    sync_placeholders,
)


def _write(path: Path, data: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_create_placeholder_makes_empty_prefixed_file(tmp_path: Path) -> None:
    dest = create_placeholder(tmp_path, "loras", "style.safetensors")

    assert dest == tmp_path / "loras" / "modal-style.safetensors"
    assert dest.read_bytes() == b""
    assert local_reference(tmp_path, "loras", "style.safetensors") == "placeholder"


def test_create_placeholder_skips_when_real_local_copy_exists(tmp_path: Path) -> None:
    _write(tmp_path / "loras" / "style.safetensors", b"weights")

    assert create_placeholder(tmp_path, "loras", "style.safetensors") is None
    assert not (tmp_path / "loras" / "modal-style.safetensors").exists()
    assert local_reference(tmp_path, "loras", "style.safetensors") == "file"


def test_create_placeholder_never_overwrites_a_real_modal_prefixed_file(tmp_path: Path) -> None:
    real = _write(tmp_path / "vae" / "modal-ae.safetensors", b"real-weights")

    assert create_placeholder(tmp_path, "vae", "ae.safetensors") is None
    assert real.read_bytes() == b"real-weights"


def test_invalid_names_are_rejected(tmp_path: Path) -> None:
    assert create_placeholder(tmp_path, "..", "x.safetensors") is None
    assert create_placeholder(tmp_path, "loras", "../x.safetensors") is None
    assert create_placeholder(tmp_path, "loras", "sub\\x.safetensors") is None
    assert create_placeholder(tmp_path, "", "x.safetensors") is None
    assert list(tmp_path.iterdir()) == []


def test_remove_placeholder_only_removes_empty_files(tmp_path: Path) -> None:
    create_placeholder(tmp_path, "loras", "a.safetensors")
    real = _write(tmp_path / "loras" / "modal-b.safetensors", b"real")

    assert remove_placeholder(tmp_path, "loras", "a.safetensors") is True
    assert remove_placeholder(tmp_path, "loras", "b.safetensors") is False
    assert not (tmp_path / "loras" / "modal-a.safetensors").exists()
    assert real.exists()


def test_sync_creates_missing_and_removes_stale_placeholders(tmp_path: Path) -> None:
    create_placeholder(tmp_path, "loras", "old.safetensors")
    _write(tmp_path / "loras" / "modal-keep-real.safetensors", b"real")

    result = sync_placeholders(
        tmp_path,
        [
            {"folder": "loras", "name": "new.safetensors"},
            {"folder": "checkpoints", "name": "sdxl.safetensors"},
            {"folder": "loras", "name": "../escape.safetensors"},
        ],
    )

    assert set(result.created) == {
        "loras/modal-new.safetensors",
        "checkpoints/modal-sdxl.safetensors",
    }
    assert result.removed == ("loras/modal-old.safetensors",)
    assert (tmp_path / "loras" / "modal-keep-real.safetensors").read_bytes() == b"real"
    assert not (tmp_path / "escape.safetensors").exists()


def test_sync_limits_stale_removal_to_given_folders(tmp_path: Path) -> None:
    create_placeholder(tmp_path, "clip_vision", "vit.safetensors")
    create_placeholder(tmp_path, "loras", "gone.safetensors")

    result = sync_placeholders(tmp_path, [], folders=["loras"])

    assert result.removed == ("loras/modal-gone.safetensors",)
    assert (tmp_path / "clip_vision" / "modal-vit.safetensors").exists()


def test_sync_removes_placeholder_shadowed_by_real_copy(tmp_path: Path) -> None:
    create_placeholder(tmp_path, "loras", "a.safetensors")
    _write(tmp_path / "loras" / "a.safetensors", b"uploaded")

    result = sync_placeholders(tmp_path, [{"folder": "loras", "name": "a.safetensors"}])

    assert result.created == ()
    assert result.removed == ("loras/modal-a.safetensors",)


def test_strip_rewrites_only_existing_placeholder_names(tmp_path: Path) -> None:
    create_placeholder(tmp_path, "checkpoints", "sdxl.safetensors")
    workflow: dict[str, object] = {
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "modal-sdxl.safetensors"},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "modal-run", "images": ["8", 0]},
        },
    }

    stripped = strip_placeholder_prefixes(workflow, collect_placeholder_names(tmp_path))

    assert stripped["4"]["inputs"]["ckpt_name"] == "sdxl.safetensors"
    assert stripped["9"]["inputs"]["filename_prefix"] == "modal-run"
    assert workflow["4"]["inputs"]["ckpt_name"] == "modal-sdxl.safetensors"
