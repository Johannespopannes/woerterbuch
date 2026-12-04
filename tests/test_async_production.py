# -*- coding: utf-8 -*-
"""Tests für asynchrone Inferenz-Produktion."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["RATE_WRITE_PER_MIN"] = "10000"
os.environ["RATE_WRITE_KEYED_PER_MIN"] = "10000"
os.environ["API_KEY"] = "test-async"

import app.db as db

_tmp = tempfile.TemporaryDirectory()
db.DB_PATH = Path(_tmp.name) / "async.db"

import async_production as ap  # noqa: E402  — nach DB_PATH


def test_apply_recheck_result_schreibt_formen_und_recheck():
    posts = []

    def fake_post(path, body):
        posts.append((path, body))
        return {"ok": True, "copied": 1}

    chunk = [
        {"entry_id": 11, "lemma": "Alt", "word_class": "Substantiv", "word": "Alt"},
        {"entry_id": 12, "lemma": "Neu", "word_class": "Adjektiv", "word": "Neu"},
    ]
    raw = json.dumps({
        "1": {"lemma": "Alten", "wortart": "Substantiv", "ok": False},
        "2": {"lemma": "Neu", "wortart": "Adjektiv", "ok": True},
    })
    with patch.object(ap, "api_post", side_effect=fake_post):
        stats = ap.apply_recheck_result("de", chunk, raw)
    assert stats["korrigiert"] == 1
    assert stats["ok"] == 1
    assert any(p.startswith("/entries/11/recheck") for p, _ in posts)
    batch = [b for p, b in posts if p == "/formen/batch"][0]
    assert batch["items"][0]["lemma"] == "Alten"


def test_dispatch_recheck_reicht_modelhub_infer_ohne_warten():
    rows = {
        "rows": [
            {"entry_id": 1, "lemma": "A", "word_class": "N", "word": "A",
             "forms": [{"word": "A"}], "review_requested_reason": "x"},
            {"entry_id": 2, "lemma": "B", "word_class": "N", "word": "B",
             "forms": [{"word": "B"}], "review_requested_reason": "y"},
        ]
    }
    submitted = []

    def fake_submit(body, *, job_type, timeout_s=180):
        submitted.append({"body": body, "job_type": job_type, "timeout_s": timeout_s})
        return {"id": f"j_{len(submitted)}"}

    with patch.object(ap, "api_get", return_value=rows):
        with patch.object(ap, "submit_infer_job", side_effect=fake_submit):
            out = ap.dispatch_recheck("de", limit=8, batch_size=2, max_inflight=2)
    assert out["dispatched"] == 1
    assert submitted[0]["job_type"] == "woerterbuch.infer.recheck"
    assert "messages" in submitted[0]["body"]
    tasks = ap.list_tasks(status="submitted")
    assert len(tasks) >= 1
    assert tasks[0]["prozess_job_id"].startswith("j_")


def test_collect_wendet_completed_job_an():
    # frische Task anlegen
    tid = ap.create_task(
        "recheck_batch",
        "de",
        {"rows": [
            {"entry_id": 7, "lemma": "X", "word_class": "N", "word": "X"},
        ]},
    )
    ap.update_task(tid, status="submitted", prozess_job_id="j_test")

    finished = {
        "job": {"id": "j_test", "status": "completed", "detail": {}},
        "result": {
            "result_payload": {
                "status_code": 200,
                "response": {
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "1": {"lemma": "Y", "wortart": "N", "ok": False},
                            }),
                        },
                    }],
                },
            },
        },
    }
    client = MagicMock()
    client.get_job.return_value = finished
    posts = []

    with patch.object(ap.pc, "ProzessClient", return_value=client):
        with patch.object(ap, "api_post", side_effect=lambda p, b: posts.append((p, b)) or {}):
            out = ap.collect_infer_tasks()
    assert any(d["task_id"] == tid and d["job_id"] == "j_test" for d in out["done"])
    done_tasks = ap.list_tasks(status="done")
    assert any(int(t["id"]) == tid for t in done_tasks)


def test_autonomy_tick_reihenfolge_collect_local_dispatch():
    order = []

    with patch.object(ap, "collect_infer_tasks", side_effect=lambda: order.append("collect") or {"done": []}):
        with patch.object(ap, "run_local_example_reuse", side_effect=lambda *a, **k: order.append("local") or {}):
            with patch.object(ap, "dispatch_recheck", side_effect=lambda *a, **k: order.append("dispatch") or {"dispatched": 0}):
                with patch.object(ap, "list_tasks", return_value=[]):
                    ap.autonomy_tick("de")
    assert order == ["collect", "local", "dispatch"]
