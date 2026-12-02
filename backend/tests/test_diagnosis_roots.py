"""Diagnosis archives must keep files, evidence and fixes scoped to the same run."""
import io
import zipfile

from fastapi.testclient import TestClient

from app.api.v1 import diagnosis as api
from app.main import app
from app.services.run_store import RunStore


def upload(tmp_path, monkeypatch, entries):
    monkeypatch.setattr(api, "store", RunStore())
    monkeypatch.setattr(api.settings, "data_dir", str(tmp_path))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, text in entries.items():
            archive.writestr(path, text)
    client = TestClient(app)
    response = client.post("/api/v1/diagnosis/upload", files={"file": ("sample.zip", buffer.getvalue())})
    assert response.status_code == 200, response.text
    return client, response.json()["data"]


def test_nested_folder_is_selected_for_report_and_preview(tmp_path, monkeypatch):
    client, uploaded = upload(tmp_path, monkeypatch, {"计算/静态/INCAR": "ENCUT = 480\n",
                                                     "计算/静态/slurm.out": "CANCELLED DUE TO TIME LIMIT\n"})
    ident = uploaded["diagnosis_id"]
    assert uploaded["candidate_roots"] == ["计算/静态"]
    result = client.post("/api/v1/diagnosis/run", json={"diagnosis_id": ident})
    assert result.status_code == 200, result.text
    detected = result.json()["data"]["detected_run"]
    assert detected["root"] == "计算/静态"
    assert [f["path"] for f in detected["files"]] == ["INCAR", "slurm.out"]
    report = client.get(f"/api/v1/diagnosis/{ident}/report").text
    assert "计算/静态" in report and "TIME LIMIT" in report
    preview = client.get(f"/api/v1/diagnosis/{ident}/preview", params={"path": "INCAR"})
    assert preview.json()["data"]["preview"]["content"] == "ENCUT = 480"


def test_multiple_roots_require_choice_and_reject_other_runs_log(tmp_path, monkeypatch):
    client, uploaded = upload(tmp_path, monkeypatch, {
        "INCAR": "ENCUT = 460", "a/INCAR": "ENCUT = 520",
        "slurm.out": "DUE TO TIME LIMIT", "a/job.log": "out of memory",
    })
    assert uploaded["candidate_roots"] == [".", "a"]
    ident = uploaded["diagnosis_id"]

    def run(**fields):
        return client.post("/api/v1/diagnosis/run", json={"diagnosis_id": ident, **fields})

    assert run().json()["error"]["code"] == "DIAGNOSIS_ROOT_REQUIRED"
    assert run(selected_root="missing").json()["error"]["code"] == "INVALID_DIAGNOSIS_ROOT"
    assert run(selected_root=".", job_log="a/job.log").json()["error"]["code"] == "INVALID_JOB_LOG"
    assert run(selected_root="a", job_log="INCAR").json()["error"]["code"] == "INVALID_JOB_LOG"
    ok = run(selected_root="a", job_log="a/job.log")
    assert ok.status_code == 200, ok.text
    assert "out of memory" in client.get(f"/api/v1/diagnosis/{ident}/report").text
    ok = run(selected_root=".")
    assert ok.status_code == 200, ok.text
    result = ok.json()["data"]
    assert {f["path"] for f in result["detected_run"]["files"]} == {"INCAR", "slurm.out"}
    report = client.get(f"/api/v1/diagnosis/{ident}/report").text
    assert "TIME LIMIT" in report and "out of memory" not in report
    assert client.get(f"/api/v1/diagnosis/{ident}/preview", params={"path": "a/INCAR"}).status_code == 403
