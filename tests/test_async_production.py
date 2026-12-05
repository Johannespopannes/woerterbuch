# -*- coding: utf-8 -*-
"""Tests für asynchrone Inferenz-Produktion."""
from __future__ import annotations

import json
import os
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["RATE_WRITE_PER_MIN"] = "10000"
os.environ["RATE_WRITE_KEYED_PER_MIN"] = "10000"
os.environ["API_KEY"] = "test-async"
os.environ["DICT_API_KEY"] = "test-async"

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


def test_apply_sense_review_result_patched():
    patches = []

    def fake_patch(path, body):
        patches.append((path, body))
        return {"ok": True}

    chunk = [
        {"sense_id": 9, "label": "alt", "word_class": "Adj", "text": "x"},
    ]
    raw = json.dumps({
        "1": {"valid": True, "label": "neu", "wortart": "Adjektiv",
              "beschreibung": "besser"},
    })
    with patch.object(ap, "api_patch", side_effect=fake_patch):
        stats = ap.apply_sense_review_result(chunk, raw)
    assert stats["reviewed"] == 1
    assert patches[0][0] == "/senses/9/review"
    assert patches[0][1]["label"] == "neu"


def test_apply_sense_review_skips_ellipsis_placeholders():
    patches = []

    def fake_patch(path, body):
        patches.append((path, body))
        return {"ok": True}

    # Modell liefert Schema-Platzhalter → Fallback auf bestehende Zeile.
    chunk = [
        {"sense_id": 9, "label": "alt", "word_class": "Adj",
         "text": "bestehende Beschreibung"},
    ]
    raw = json.dumps({
        "1": {"valid": True, "label": "...", "wortart": "...",
              "beschreibung": "..."},
    })
    with patch.object(ap, "api_patch", side_effect=fake_patch):
        stats = ap.apply_sense_review_result(chunk, raw)
    assert stats["reviewed"] == 1
    assert patches[0][1]["label"] == "alt"
    assert patches[0][1]["description"] == "bestehende Beschreibung"

    # Auch Bestand schon Platzhalter → offen, kein Write.
    patches.clear()
    bad_chunk = [
        {"sense_id": 10, "label": "...", "word_class": "...", "text": "..."},
    ]
    with patch.object(ap, "api_patch", side_effect=fake_patch):
        stats2 = ap.apply_sense_review_result(bad_chunk, raw)
    assert stats2["offen"] == 1
    assert stats2["reviewed"] == 0
    assert patches == []
    assert ap._is_ellipsis_placeholder("...")
    assert ap._is_ellipsis_placeholder("…")
    assert ap._is_placeholder_text("...")
    assert not ap._is_placeholder_text("Frucht")


def test_apply_translate_queues_sense_map_on_ambiguity():
    """Mehrere Zielsinne → Sense-Map ohne Umweg über 409."""
    gets = {
        "/lookup?word=bank&language=en": {"id": 55, "word": "bank"},
        "/entries/55/senses": {
            "senses": [
                {"id": 1, "label": "finance", "definitions": {}},
                {"id": 2, "label": "bench", "definitions": {}},
            ],
        },
    }

    def fake_get(path):
        if "lookup" in path:
            return gets["/lookup?word=bank&language=en"]
        if "/senses" in path and path.startswith("/entries/"):
            return gets["/entries/55/senses"]
        return {}

    posts = []
    submitted = []

    def fake_submit(body, *, job_type, timeout_s=180):
        submitted.append(job_type)
        return {"id": f"j_map_{len(submitted)}"}

    chunk = [{"sense_id": 3, "word": "Bank", "label": "Geld", "text": "Institut"}]
    raw = json.dumps({"1": [{"wort": "bank", "ungefaehr": False}]})
    with patch.object(ap, "api_get", side_effect=fake_get):
        with patch.object(ap, "api_post", side_effect=lambda p, b: posts.append((p, b)) or {}):
            with patch.object(ap, "submit_infer_job", side_effect=fake_submit):
                stats = ap.apply_translate_result("de", "en", chunk, raw)
    assert stats["mehrdeutig_queued"] == 1
    assert "woerterbuch.infer.sense_map" in submitted
    assert not any(p.endswith("/translations") for p, _ in posts)
    maps = [t for t in ap.list_tasks(status="submitted") if t["kind"] == "sense_map"]
    assert maps


def test_apply_translate_legt_fehlendes_zielwort_an():
    posts = []

    def fake_get(path):
        if path.startswith("/entries/") and path.endswith("/senses"):
            return {"senses": []}
        raise urllib.error.HTTPError(path, 404, "missing", hdrs=None, fp=None)

    def fake_post(path, body):
        posts.append((path, body))
        if path == "/entries":
            return {"id": 77, "word": body["word"]}
        return {"ok": True}

    chunk = [{"sense_id": 4, "entry_id": 4, "word": "Haus",
              "label": "Gebäude", "text": "Wohnbau"}]
    raw = json.dumps({"1": [{"wort": "house", "ungefaehr": False}]})
    with patch.object(ap, "api_get", side_effect=fake_get):
        with patch.object(ap, "api_post", side_effect=fake_post):
            stats = ap.apply_translate_result("de", "en", chunk, raw)
    assert stats["verknuepft"] == 1
    assert stats["angelegt"] == 1
    assert any(p == "/entries" for p, _ in posts)
    assert any(p.endswith("/translations") for p, _ in posts)


def test_apply_translate_rejects_probe_and_placeholder_targets():
    posts = []
    deletes = []

    def fake_get(path):
        raise AssertionError(f"lookup sollte nicht laufen: {path}")

    def fake_post(path, body):
        posts.append((path, body))
        return {"ok": True}

    chunk = [{"sense_id": 22, "entry_id": 1, "word": "Apfel",
              "label": "Frucht", "text": "Obst"}]
    raw = json.dumps({
        "1": [
            {"wort": "wbasyncprobe22", "ungefaehr": False},
            {"wort": "...", "ungefaehr": False},
            {"wort": "apple", "ungefaehr": False},
        ],
    })

    def fake_get_mixed(path):
        if "lookup" in path and "apple" in path:
            return {"id": 9, "word": "apple"}
        if path.endswith("/senses"):
            return {"senses": [{"id": 90}]}
        raise urllib.error.HTTPError(path, 404, "missing", hdrs=None, fp=None)

    with patch.object(ap, "api_get", side_effect=fake_get_mixed):
        with patch.object(ap, "api_post", side_effect=fake_post):
            stats = ap.apply_translate_result("de", "en", chunk, raw)
    assert stats["ungueltig"] >= 2
    assert stats["verknuepft"] == 1
    assert stats["angelegt"] == 0
    assert any(p.endswith("/translations") for p, _ in posts)
    assert not any(p == "/entries" for p, _ in posts)
    assert any("/recheck" in p for p, _ in posts)
    assert ap.is_invalid_translate_target("wbasyncprobe22")
    assert ap.is_invalid_translate_target("...")
    assert not ap.is_invalid_translate_target("apple")
    assert not ap.is_invalid_translate_target("Chorprobe")


def test_scrub_corrupt_async_translations_unlinks_probe():
    deletes = []
    posts = []

    def fake_delete(path):
        deletes.append(path)
        return None

    def fake_post(path, body):
        posts.append((path, body))
        return {"ok": True}

    fake_rows = [{
        "from_sense_id": 22,
        "to_sense_id": 3402,
        "from_entry_id": 1,
        "to_entry_id": 100189,
        "target_word": "wbasyncprobe22",
        "source": "async-translate",
    }]

    class FakeConn:
        def execute(self, sql, params=None):
            class R:
                def fetchall(self_inner):
                    return fake_rows
            return R()

        def close(self):
            return None

    with patch.object(ap, "_conn", return_value=FakeConn()):
        with patch.object(ap, "api_delete", side_effect=fake_delete):
            with patch.object(ap, "api_post", side_effect=fake_post):
                stats = ap.scrub_corrupt_async_translations(limit=10)
    assert stats["entfernt"] == 1
    assert stats["markiert"] == 2
    assert deletes == ["/senses/22/translations/100189"]
    assert any("/entries/1/recheck" in p for p, _ in posts)
    assert any("/entries/100189/recheck" in p for p, _ in posts)


def test_collect_marks_503_as_retry_not_failed():
    tid = ap.create_task(
        "translate_batch", "de",
        {"prompt": "x", "from": "de", "to": "en", "rows": [], "attempts": 0},
    )
    ap.update_task(tid, status="submitted", prozess_job_id="j_503")
    finished = {
        "job": {"id": "j_503", "status": "failed", "detail": {
            "summary": {"error_reason": "<HTTPError 503: 'Service Temporarily Unavailable'>"},
        }},
        "result": {"error_reason": "<HTTPError 503: 'Service Temporarily Unavailable'>"},
    }
    client = MagicMock()
    client.get_job.return_value = finished
    with patch.object(ap.pc, "ProzessClient", return_value=client):
        out = ap.collect_infer_tasks()
    assert any(r["task_id"] == tid for r in out["marked_retry"])
    assert tid not in out["failed"]
    retries = ap.list_tasks(status="retry")
    assert any(int(t["id"]) == tid for t in retries)


def test_collect_marks_500_as_retry():
    tid = ap.create_task(
        "sense_review", "de",
        {"prompt": "x", "rows": [], "attempts": 0},
    )
    ap.update_task(tid, status="submitted", prozess_job_id="j_500")
    finished = {
        "job": {"id": "j_500", "status": "failed", "detail": {}},
        "result": {"error_reason": "<HTTPError 500: 'Internal Server Error'>"},
    }
    client = MagicMock()
    client.get_job.return_value = finished
    with patch.object(ap.pc, "ProzessClient", return_value=client):
        out = ap.collect_infer_tasks()
    assert any(r["task_id"] == tid for r in out["marked_retry"])


def test_collect_fails_gone_job_404():
    tid = ap.create_task(
        "sense_map", "de",
        {"prompt": "x", "candidate_ids": [1, 2]},
    )
    ap.update_task(tid, status="submitted", prozess_job_id="j_gone")
    client = MagicMock()
    client.get_job.side_effect = Exception(
        'prozess GET /v1/jobs/j_gone: HTTP 404 {"detail":"Not Found"}'
    )
    with patch.object(ap.pc, "ProzessClient", return_value=client):
        out = ap.collect_infer_tasks()
    assert tid in out["failed"]
    assert any(int(t["id"]) == tid and t["status"] == "failed"
               for t in ap.list_tasks(status="failed"))


def test_retry_transient_resubmits_job():
    tid = ap.create_task(
        "recheck_batch", "de",
        {"prompt": "Prüfe 1.", "rows": [], "attempts": 1},
    )
    ap.update_task(tid, status="retry", prozess_job_id="")
    # Andere retry-Tasks aus Paralleltests nicht mitzählen — nur unsere ID.
    n = 0

    def fake_submit(body, *, job_type, timeout_s=180):
        nonlocal n
        n += 1
        return {"id": f"j_retry{n}"}

    with patch.object(ap, "submit_infer_job", side_effect=fake_submit):
        out = ap.retry_transient_tasks(limit=50)
    assert any(j["task_id"] == tid for j in out["jobs"])
    tasks = ap.list_tasks(status="submitted")
    assert any(int(t["id"]) == tid and str(t["prozess_job_id"]).startswith("j_retry")
               for t in tasks)


def test_apply_etym_result_schreibt_links():
    posts = []
    payload = {
        "id_map": [10],
        "rows": [{"sense_id": 10, "word": "Apfel", "label": "Frucht"}],
        "quellen": {"10": ["wiktionary"]},
    }
    raw = json.dumps({
        "1": {
            "belegt": True, "aussage": "aus lat. malum",
            "typ": "herkunft", "unsicher": False,
        },
    })
    with patch.object(ap, "api_post", side_effect=lambda p, b: posts.append((p, b)) or {}):
        stats = ap.apply_etym_result("de", payload, raw)
    assert stats["belegt"] == 1
    assert posts[0][0] == "/senses/10/links"
    assert posts[0][1]["kind"] == "etymologie"


def test_content_from_infer_falls_back_to_reasoning():
    finished = {
        "result": {
            "result_payload": {
                "response": {
                    "choices": [{
                        "message": {
                            "content": "",
                            "reasoning": '{"1":{"valid":false}}',
                        },
                    }],
                },
            },
        },
    }
    assert ap._content_from_infer_result(finished) == '{"1":{"valid":false}}'


def test_autonomy_tick_reihenfolge_collect_local_dispatch():
    order = []

    with patch.object(ap, "collect_infer_tasks", side_effect=lambda: order.append("collect") or {"done": []}):
        with patch.object(ap, "retry_transient_tasks", side_effect=lambda: order.append("retry") or {"retried": 0}):
            with patch.object(ap, "run_local_example_reuse", side_effect=lambda *a, **k: order.append("example") or {}):
                with patch.object(ap, "run_local_evidence", side_effect=lambda *a, **k: order.append("evidence") or {}):
                    with patch.object(ap, "scrub_corrupt_async_translations", side_effect=lambda *a, **k: order.append("scrub") or {}):
                        with patch.object(ap, "dispatch_all", side_effect=lambda *a, **k: order.append("dispatch") or {"dispatched_total": 0}):
                            with patch.object(ap, "count_inflight", return_value=0):
                                ap.autonomy_tick("de")
    assert order == ["collect", "retry", "example", "evidence", "scrub", "dispatch"]


def test_dispatch_all_calls_multiple_kinds():
    calls = []

    def wrap(name, result):
        def fn(*a, **k):
            calls.append(name)
            return result
        return fn

    with patch.object(ap, "count_inflight", side_effect=[0, 0, 1, 2, 3, 4, 4, 4, 4]):
        with patch.object(ap, "dispatch_sense_review", side_effect=wrap("review", {"dispatched": 1})):
            with patch.object(ap, "dispatch_recheck", side_effect=wrap("recheck", {"dispatched": 1})):
                with patch.object(ap, "dispatch_translate", side_effect=wrap("translate", {"dispatched": 1})):
                    with patch.object(ap, "dispatch_translation_conflicts", side_effect=wrap("conflict", {"dispatched": 0})):
                        with patch.object(ap, "dispatch_etym", side_effect=wrap("etym", {"dispatched": 0})):
                            with patch.object(ap, "dispatch_link_conflict", side_effect=wrap("link", {"dispatched": 0})):
                                out = ap.dispatch_all("de", max_inflight=4, limit=4)
    assert "review" in calls
    assert out["dispatched_total"] >= 1
