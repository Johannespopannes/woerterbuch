"""GPU-Queue ist Pflicht fuer Bildproduktion; Jobs werden weiterverfolgt."""
from __future__ import annotations

import json
from pathlib import Path

import image_harvester as IH


def test_render_queued_faellt_ohne_queue_nicht_auf_direkt_zurueck(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.delenv("WB_RENDER_QUEUE", raising=False)
    called = {"cloud": False}

    def fake_render_cloud(*_args, **_kwargs):
        called["cloud"] = True
        return True

    monkeypatch.setattr(IH, "render_cloud", fake_render_cloud)
    ok = IH.render_queued("house", tmp_path / "x.png", 384, 4, 1)
    assert ok is False
    assert called["cloud"] is False


def test_render_queued_faellt_bei_submit_fehler_nicht_auf_cloud_zurueck(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.setenv("WB_RENDER_QUEUE", "1")
    called = {"cloud": False}

    def fake_render_cloud(*_args, **_kwargs):
        called["cloud"] = True
        return True

    monkeypatch.setattr(IH, "_gpuq_submit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(IH, "render_cloud", fake_render_cloud)
    ok = IH.render_queued("house", tmp_path / "x.png", 384, 4, 1)
    assert ok is False
    assert called["cloud"] is False


def test_render_queued_timeout_reicht_keinen_zweiten_job_ein(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.setenv("WB_RENDER_QUEUE", "1")
    monkeypatch.setenv("WB_GPUQ_WAIT_S", "1")
    monkeypatch.setenv("WB_GPUQ_POLL_S", "1")
    queue = tmp_path / "queue"
    for name in ("pending", "claimed", "done", "failed"):
        (queue / name).mkdir(parents=True)
    monkeypatch.setattr(IH, "_QUEUE_DIR", queue)

    submits: list[list] = []

    def fake_submit(cmd, _priority):
        job_id = f"job-{len(submits) + 1}"
        submits.append(list(cmd))
        (queue / "pending" / f"{job_id}.json").write_text(
            json.dumps({"id": job_id, "cmd": list(cmd)}),
            encoding="utf-8",
        )
        return job_id

    monkeypatch.setattr(IH, "_gpuq_submit", fake_submit)
    out = tmp_path / "house.png"
    assert IH.render_queued("house", out, 384, 4, 7) is False
    assert len(submits) == 1
    ledger = json.loads((tmp_path / "house.png.render-job.json").read_text(
        encoding="utf-8"
    ))
    assert ledger["job_id"] == "job-1"
    # Zweiter Lauf: Job noch pending → weiterverfolgen, nicht neu einreihen.
    assert IH.render_queued("house", out, 384, 4, 7) is False
    assert len(submits) == 1


def test_render_queued_findet_inflight_job_in_der_queue(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("WB_RENDER_CLOUD", "1")
    monkeypatch.setenv("WB_RENDER_QUEUE", "1")
    monkeypatch.setenv("WB_GPUQ_WAIT_S", "1")
    monkeypatch.setenv("WB_GPUQ_POLL_S", "1")
    queue = tmp_path / "queue"
    for name in ("pending", "claimed", "done", "failed"):
        (queue / name).mkdir(parents=True)
    monkeypatch.setattr(IH, "_QUEUE_DIR", queue)

    out = tmp_path / "tree.png"
    cmd = [
        "/usr/bin/env",
        "WB_RENDER_CLOUD=1",
        f"WB_CLOUD_IMAGE_MODEL={IH.CLOUD_IMAGE_MODEL}",
        f"MODEL_BASE_URL={IH.MODELHUB_URL}",
        f"MODEL_API_KEY={__import__('os').environ.get('MODEL_API_KEY', 'dummy')}",
        __import__("sys").executable,
        str(Path(IH.__file__).resolve()),
        "--render-one", "tree", str(out), "384", "4", "3",
    ]
    (queue / "claimed" / "existing-9.json").write_text(
        json.dumps({"id": "existing-9", "cmd": cmd}),
        encoding="utf-8",
    )
    submits = {"n": 0}

    def fake_submit(*_args, **_kwargs):
        submits["n"] += 1
        return "should-not-happen"

    monkeypatch.setattr(IH, "_gpuq_submit", fake_submit)
    assert IH.render_queued("tree", out, 384, 4, 3) is False
    assert submits["n"] == 0
    ledger = json.loads((tmp_path / "tree.png.render-job.json").read_text(
        encoding="utf-8"
    ))
    assert ledger["job_id"] == "existing-9"


def test_try_reuse_existing_images_nutzt_schwester_und_eintragsbilder(
    monkeypatch,
):
    calls = []

    def fake_api_post(path, payload):
        calls.append((path, payload))
        if path.endswith("/images/reuse"):
            return {"ok": True, "copied": 2, "images": ["a.png", "b.png"]}
        return {"ok": True}

    monkeypatch.setattr(IH, "api_post", fake_api_post)
    out = IH.try_reuse_existing_images({
        "sense_id": 42,
        "reusable_image_count": 2,
        "reusable_images": ["a.png", "b.png"],
    })
    assert out["copied"] == 2
    assert calls[0][0] == "/senses/42/images/reuse"

    calls.clear()
    out = IH.try_reuse_existing_images({
        "sense_id": 7,
        "reusable_image_count": 0,
        "entry_images": ["entry.png"],
    })
    assert out["copied"] == 1
    assert calls[0] == (
        "/senses/7/images",
        {"filename": "entry.png", "assign": True},
    )
