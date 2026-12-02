"""An unreadable structure index must never become an empty writable store."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from backend.app.core.errors import AppError
from backend.app.schemas.structure import StructureSummary
from backend.app.services.file_store import FileStore


def seed_store(tmp_path):
    root = tmp_path / "files"
    store = FileStore(root)
    file = store.register_file("file_saved", "POSCAR", "poscar", b"saved source\n")
    structure = store.store_structure(file.file_id, StructureSummary(formula="Si"))
    return root, file, structure, tmp_path / "structs.index.json"


def assert_protected(store, root, index, original):
    operations = [
        lambda: store.store_file("new", "file", b"new"),
        lambda: store.register_file("file_saved", "POSCAR", "poscar", b"overwrite"),
        lambda: store.store_structure("file_saved", StructureSummary()),
        lambda: store.get_file("file_saved"),
        lambda: store.get_structure("str_saved"),
        store._persist,
    ]
    for operation in operations:
        with pytest.raises(AppError) as error:
            operation()
        assert error.value.code == "FILE_STORE_UNAVAILABLE"
        assert error.value.http_status == 503
        assert error.value.retryable is True
    store.cleanup_expired()
    if original is None:
        assert not index.exists()
    else:
        assert index.read_bytes() == original
    assert (root / "file_saved").read_bytes() == b"saved source\n"
    assert sorted(path.name for path in root.iterdir()) == ["file_saved"]
    assert not list(index.parent.glob(".structs_*.tmp"))


@pytest.mark.parametrize("original", [b"{incomplete", b"\xff\xfe"])
def test_corrupt_index_is_preserved_by_every_access_and_cleanup(tmp_path, original):
    root, _, _, index = seed_store(tmp_path)
    index.write_bytes(original)
    store = FileStore(root, ttl_seconds=0)
    assert store._files == {} and store._structures == {}
    assert_protected(store, root, index, original)


@pytest.mark.parametrize("patch", [
    None, [], {},
    {"version": 99}, {"version": True}, {"files": []}, {"structures": []},
    {"files": {"file_saved": None}},
    {"files": {"../outside": {}}},
    {"files": {"file_\x00": {}}},
    {"files": {"file_saved": {"file_id": "other"}}},
    {"files": {"file_saved": {"size_bytes": "broken"}}},
    {"files": {"file_saved": {"touched_at": float("nan")}}},
    {"files": {"file_saved": {"touched_at": 10 ** 400}}},
    {"structures": {"str_bad": None}},
    {"structures": {"str_bad": {"summary": []}}},
    {"structures": {"str_bad": {"summary": {"atom_count": "broken"}}}},
])
def test_valid_json_with_invalid_shape_never_publishes_partial_rows(tmp_path, patch):
    root, _, _, index = seed_store(tmp_path)
    valid = json.loads(index.read_text(encoding="utf-8"))
    # None/list/empty object exercise invalid top-level values; other patches
    # retain valid preceding rows so a later bad row cannot partially load.
    value = {**valid, **copy.deepcopy(patch)} if patch else patch
    original = json.dumps(value, ensure_ascii=False).encode("utf-8")
    index.write_bytes(original)
    store = FileStore(root, ttl_seconds=0)
    assert store._files == {} and store._structures == {}
    assert_protected(store, root, index, original)


@pytest.mark.parametrize("group,field", [
    ("files", field) for field in (
        "file_id", "name", "kind", "size_bytes", "sha256", "file_status",
        "expires_at", "created_at", "touched_at")
] + [
    ("structures", field) for field in (
        "structure_id", "file_id", "summary", "created_at", "touched_at")
] + [
    ("summary", field) for field in (
        "source_file", "formula", "elements", "counts", "atom_count", "lattice", "poscar_text")
] + [("files", None), ("structures", None), ("summary", None)])
def test_missing_v1_fields_cannot_default_to_expired_or_empty_records(tmp_path, group, field):
    root, _, _, index = seed_store(tmp_path)
    value = json.loads(index.read_text(encoding="utf-8"))
    row = next(iter(value["structures" if group == "summary" else group].values()))
    if group == "summary":
        row = row["summary"]
    if field is None:
        row.clear()
    else:
        del row[field]
    original = json.dumps(value, ensure_ascii=False).encode("utf-8")
    index.write_bytes(original)
    store = FileStore(root)
    # In particular, a missing touched_at must not become epoch zero and let
    # cleanup delete an otherwise fresh file before anyone opens its preview.
    store.cleanup_expired()
    assert (root / "file_saved").read_bytes() == b"saved source\n"
    assert index.read_bytes() == original
    assert_protected(store, root, index, original)


def test_original_v1_summary_without_later_optional_fields_still_reopens(tmp_path):
    root, _, structure, index = seed_store(tmp_path)
    value = json.loads(index.read_text(encoding="utf-8"))
    row = value["structures"][structure.structure_id]
    original_fields = {"structure_id", "source_file", "formula", "elements", "counts",
                       "atom_count", "lattice", "poscar_text", "source_sha256", "transition_metals"}
    row["summary"] = {key: field for key, field in row["summary"].items() if key in original_fields}
    row["summary"]["structure_id"] = None  # The earliest writer did not bind this nested ID.
    original = json.dumps(value, ensure_ascii=False).encode("utf-8")
    index.write_bytes(original)
    store = FileStore(root)
    assert store._index_error is None
    assert index.read_bytes() == original
    assert store.get_structure(structure.structure_id).summary.formula == "Si"


@pytest.mark.parametrize("failure", [PermissionError("denied"), OSError("disk unavailable")])
def test_temporarily_unreadable_index_preserved_and_recovers_after_reopen(tmp_path, monkeypatch, failure):
    root, file, structure, index = seed_store(tmp_path)
    original = index.read_bytes()
    read_text = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == index:
            raise failure
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", unreadable)
        protected = FileStore(root)
        assert_protected(protected, root, index, original)
    recovered = FileStore(root)
    assert index.read_bytes() == original  # Reopen never rewrites valid bytes.
    assert recovered.get_file(file.file_id).path.read_bytes() == b"saved source\n"
    assert recovered.get_structure(structure.structure_id).summary.formula == "Si"


def test_new_store_initializes_and_valid_reopen_preserves_unknown_fields(tmp_path):
    root, file, structure, index = seed_store(tmp_path)
    value = json.loads(index.read_text(encoding="utf-8"))
    value["future_metadata"] = {"keep": True}
    original = json.dumps(value, separators=(",", ":")).encode("utf-8")
    index.write_bytes(original)
    restored = FileStore(root)
    assert restored._index_error is None
    assert index.read_bytes() == original
    assert file.file_id in restored._files
    assert structure.structure_id in restored._structures


def test_missing_payload_does_not_remove_its_index_during_other_writes(tmp_path):
    root, file, _, index = seed_store(tmp_path)
    file.path.unlink()
    restored = FileStore(root)
    restored.store_file("unrelated", "file", b"new")
    assert file.file_id in json.loads(index.read_text(encoding="utf-8"))["files"]


def test_missing_index_with_existing_payloads_is_protected_and_recoverable(tmp_path):
    root, file, structure, index = seed_store(tmp_path)
    original = index.read_bytes()
    index.unlink()
    protected = FileStore(root, ttl_seconds=0)
    assert_protected(protected, root, index, None)
    index.write_bytes(original)
    restored = FileStore(root)
    assert restored.get_file(file.file_id).path.read_bytes() == b"saved source\n"
    assert restored.get_structure(structure.structure_id).summary.formula == "Si"


def test_failed_atomic_publication_preserves_index_and_disables_later_cleanup(tmp_path, monkeypatch):
    root, _, _, index = seed_store(tmp_path)
    original = index.read_bytes()
    store = FileStore(root, ttl_seconds=0)

    def fail(*_args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(AppError, match="索引不可用"):
        store.store_structure("file_saved", StructureSummary())
    assert_protected(store, root, index, original)


def test_corrupt_index_does_not_block_application_import_or_other_routes(tmp_path):
    root, _, _, index = seed_store(tmp_path)
    original = b"{corrupt index"
    index.write_bytes(original)
    repo = Path(__file__).resolve().parents[2]
    env = {**os.environ, "DATA_DIR": str(tmp_path),
           "VASP_AI_HOME": str(tmp_path / "runtime"),
           "PYTHONPATH": os.pathsep.join([str(repo / "backend"), str(repo),
                                         os.environ.get("PYTHONPATH", "")]),
           "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([
        sys.executable, "-B", "-c",
        "from fastapi.testclient import TestClient; "
        "from app.main import app; "
        "client = TestClient(app); "
        "assert client.get('/api/v1/bootstrap').status_code == 200; "
        "response = client.get('/api/v1/files/file_saved/preview'); "
        "assert response.status_code == 503, response.text; "
        "assert response.json()['error']['code'] == 'FILE_STORE_UNAVAILABLE'",
    ], cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert index.read_bytes() == original
    assert (root / "file_saved").read_bytes() == b"saved source\n"
