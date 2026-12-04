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
    assert argv[:3] == ["/repo/.venv/bin/python", "-u", "harvester.py"]
    assert "--mode" in argv and "define" in argv
    assert argv[argv.index("--language") + 1] == "de"
    assert argv[argv.index("--limit") + 1] == "5"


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
