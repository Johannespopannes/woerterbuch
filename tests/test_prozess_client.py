# -*- coding: utf-8 -*-
"""Tests für den Wörterbuch-Prozess-Client (ohne Live-prozess)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import app.prozess_client as pc


def test_pass_argv_define_baut_interpreter_und_language():
    with patch.object(pc, "python_bin", return_value="/repo/.venv/bin/python"):
        with patch.object(pc, "repo_dir", return_value=pc.Path("/repo")):
            argv = pc.pass_argv("define", language="de", limit=5)
    assert argv[0] == "/bin/bash"
    assert argv[1] == "-lc"
    shell = argv[2]
    assert "harvester.py" in shell
    assert "--mode" in shell and "define" in shell
    assert "--language" in shell and "de" in shell
    assert "--limit" in shell and "5" in shell
    assert ". ./.env" in shell
    assert "DICT_API_KEY" not in pc.pass_job_env()


def test_build_pass_job_images_setzt_queue_gate_und_env():
    with patch.object(pc, "python_bin", return_value="/repo/.venv/bin/python"):
        with patch.object(pc, "repo_dir", return_value=pc.Path("/repo")):
            job = pc.build_pass_job("images", language="de", limit=3)
    assert job["adapter"] == "subprocess_worker"
    assert job["client_id"] == "woerterbuch"
    assert "queue:icons-gpu" in job["resource_requirements"]
    assert job["payload"]["env"]["WB_RENDER_QUEUE"] == "1"
    assert job["payload"]["cwd"] == str(pc.Path("/repo"))


def test_probe_job_ohne_language():
    job = pc.build_pass_job("probe")
    assert job["payload"]["argv"][0] == "/bin/sh"
    assert job["resource_requirements"] == []


def test_client_submit_job_sendet_json():
    client = pc.ProzessClient(url="http://prozess.test", key="secret")
    captured = {}

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = dict(req.headers)
        captured["body"] = json.loads(req.data.decode())
        resp = MagicMock()
        resp.read.return_value = b'{"id":"job_1","status":"queued"}'
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = client.submit_job(
            job_type="woerterbuch.probe.echo",
            adapter="subprocess_worker",
            payload={"argv": ["/bin/sh", "-lc", "printf ok"]},
            resource_requirements=[],
        )
    assert out["id"] == "job_1"
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/v1/jobs")
    assert captured["body"]["client_id"] == "woerterbuch"
    assert captured["headers"].get("X-api-key") == "secret" or \
        captured["headers"].get("X-Api-Key") == "secret" or \
        any(k.lower() == "x-api-key" and v == "secret"
            for k, v in captured["headers"].items())


def test_ensure_definitions_registriert_nur_fehlende():
    client = MagicMock()
    client.find_definition_by_name.side_effect = lambda name: (
        {"id": "pd_existing", "name": name}
        if name == "woerterbuch.pass"
        else None
    )
    client.register_definition.side_effect = lambda name, spec, state="active": {
        "id": f"pd_{name.replace('.', '_')}",
        "name": name,
    }
    mapping = pc.ensure_client_definitions(client)
    assert mapping["woerterbuch.pass"] == "pd_existing"
    assert mapping["woerterbuch.words"].startswith("pd_")
    assert mapping["woerterbuch.images"].startswith("pd_")
    assert mapping["woerterbuch.probe"].startswith("pd_")
    assert client.register_definition.call_count == 3


def test_cli_health(monkeypatch, capsys):
    class Fake(pc.ProzessClient):
        def health(self):
            return {"ok": True, "service": "prozess", "backend": "mysql"}

    monkeypatch.setattr(pc, "ProzessClient", Fake)
    rc = pc.main(["health"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["backend"] == "mysql"


def test_resolve_sequence_katalog_und_kommaliste():
    assert pc.resolve_sequence("inventory_light") == [
        "example_reuse", "evidence",
    ]
    assert pc.resolve_sequence("example_reuse,evidence") == [
        "example_reuse", "evidence",
    ]
    try:
        pc.resolve_sequence("example_reuse,nope")
        assert False, "sollte fehlschlagen"
    except KeyError:
        pass


def test_run_pass_sequence_reicht_nacheinander_ein_und_wartet():
    client = MagicMock()
    submits = [
        {"id": "j1", "status": "queued"},
        {"id": "j2", "status": "queued"},
    ]
    finishes = [
        {"job": {"id": "j1", "status": "completed", "detail": {
            "result": {"rc": 0, "stdout_tail": "step1"}}}},
        {"job": {"id": "j2", "status": "completed", "detail": {
            "result": {"rc": 0, "stdout_tail": "step2"}}}},
    ]

    def fake_submit(**kwargs):
        return submits.pop(0)

    def fake_get(job_id):
        return finishes.pop(0)

    client.submit_job.side_effect = fake_submit
    client.get_job.side_effect = fake_get

    with patch.object(pc, "python_bin", return_value="/repo/.venv/bin/python"):
        with patch.object(pc, "repo_dir", return_value=pc.Path("/repo")):
            with patch.object(pc, "api_key", return_value="k"):
                with patch.object(pc.time, "sleep", return_value=None):
                    out = pc.run_pass_sequence(
                        client,
                        ["example_reuse", "evidence"],
                        language="de",
                        limit=2,
                        wait_s=10,
                    )
    assert out["ok"] is True
    assert [s["job_id"] for s in out["steps"]] == ["j1", "j2"]
    assert client.submit_job.call_count == 2
    # Zweiter Submit erst nach Abschluss des ersten (get_job wurde mind. 2× gerufen)
    assert client.get_job.call_count == 2


def test_run_pass_sequence_stoppt_bei_fehler():
    client = MagicMock()
    client.submit_job.side_effect = [
        {"id": "j1"},
        {"id": "j2"},
    ]
    client.get_job.return_value = {
        "job": {"id": "j1", "status": "failed", "detail": {"result": {"rc": 1}}},
        "result": {"outcome": "failed"},
    }
    with patch.object(pc, "python_bin", return_value="/repo/.venv/bin/python"):
        with patch.object(pc, "repo_dir", return_value=pc.Path("/repo")):
            with patch.object(pc, "api_key", return_value=None):
                with patch.object(pc.time, "sleep", return_value=None):
                    out = pc.run_pass_sequence(
                        client,
                        ["example_reuse", "evidence"],
                        language="de",
                        limit=1,
                    )
    assert out["ok"] is False
    assert len(out["steps"]) == 1
    assert client.submit_job.call_count == 1
