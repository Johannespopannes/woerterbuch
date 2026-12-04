# -*- coding: utf-8 -*-
"""Wörterbuch-Client für die generische Process-/Job-API von prozess.

Fachlogik bleibt hier (Passes, Harvester). prozess erhält nur generische
Aufträge: Process-Definitionen registrieren/starten und Jobs einreichen.

Umgebung (nur lesen, nie schreiben):
  PROZESS_URL          Default http://127.0.0.1:8811
  PROZESS_API_KEY      optional, Header X-API-Key
  WB_REPO_DIR          Default /home/johannes/woerterbuch (cwd der Jobs)
  WB_PYTHON            Default <repo>/.venv/bin/python
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CLIENT_ID = "woerterbuch"
DEFAULT_URL = "http://127.0.0.1:8811"
DEFAULT_REPO = "/home/johannes/woerterbuch"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def repo_dir() -> Path:
    return Path(_env("WB_REPO_DIR", DEFAULT_REPO))


def python_bin() -> str:
    configured = _env("WB_PYTHON")
    if configured:
        return configured
    return str(repo_dir() / ".venv" / "bin" / "python")


def base_url() -> str:
    return _env("PROZESS_URL", _env("PROZESS_API_BASE", DEFAULT_URL)).rstrip("/")


def api_key() -> str | None:
    """Key nur lesen — gleiche Quelle wie prozess/pi/run.sh (Wörterbuch-.env)."""
    for name in ("PROZESS_API_KEY", "DICT_API_KEY", "API_KEY"):
        key = _env(name)
        if key:
            return key
    env_file = repo_dir() / ".env"
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() in {"PROZESS_API_KEY", "API_KEY", "DICT_API_KEY"} and v.strip():
                    return v.strip().strip('"').strip("'")
        except OSError:
            pass
    return None


# Pass-Katalog: Name → CLI-Argumente relativ zum Repo (ohne Python-Interpreter).
PASS_CATALOG: dict[str, dict[str, Any]] = {
    "define": {
        "argv_tail": ["harvester.py", "--mode", "define"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.define",
    },
    "recheck": {
        "argv_tail": ["harvester.py", "--mode", "recheck"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.recheck",
    },
    "sense_review": {
        "argv_tail": ["sense_review.py"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.sense_review",
    },
    "example_reuse": {
        "argv_tail": ["example_reuse.py"],
        "needs_language": True,
        "resources": [],
        "timeout_s": 900,
        "job_type": "woerterbuch.pass.example_reuse",
    },
    "evidence": {
        "argv_tail": ["evidence_pass.py"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.evidence",
    },
    "link_conflict": {
        "argv_tail": ["link_conflict_pass.py"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.link_conflict",
    },
    "split_candidate": {
        "argv_tail": ["split_candidate_pass.py"],
        "needs_language": True,
        "resources": ["model:mistral-large-4:cloud"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.split_candidate",
    },
    "images": {
        "argv_tail": ["image_harvester.py"],
        "needs_language": True,
        "resources": ["queue:icons-gpu"],
        "timeout_s": 1800,
        "job_type": "woerterbuch.pass.images",
        "extra_env": {"WB_RENDER_QUEUE": "1"},
    },
    "probe": {
        "argv_tail": None,  # spezieller Echo-Job, kein Repo-Skript
        "needs_language": False,
        "resources": [],
        "timeout_s": 30,
        "job_type": "woerterbuch.probe.echo",
    },
}

# Fachsequenzen im Wörterbuch-Client (nicht als Multi-Action in prozess).
# Jeder Schritt = ein generischer Einzeljob; der Client wartet dazwischen.
SEQUENCE_CATALOG: dict[str, dict[str, Any]] = {
    "inventory_light": {
        "passes": ["example_reuse", "evidence"],
        "description": "Bestands-leicht: Beispiele wiederverwenden, dann Evidence",
    },
    "words_near": {
        "passes": ["define", "recheck"],
        "description": "Words-nah: definieren, dann Recheck-Queue",
    },
    "conflict_light": {
        "passes": ["evidence", "link_conflict"],
        "description": "Evidence, danach Link-Konflikte auflösen",
    },
}


def resolve_sequence(name_or_passes: str) -> list[str]:
    """Sequenzname aus Katalog oder Komma-Liste `a,b,c` → Pass-Namen."""
    key = (name_or_passes or "").strip()
    if not key:
        raise ValueError("leere Sequenz")
    if key in SEQUENCE_CATALOG:
        return list(SEQUENCE_CATALOG[key]["passes"])
    if "," in key:
        passes = [p.strip() for p in key.split(",") if p.strip()]
    else:
        passes = [key]
    unknown = [p for p in passes if p not in PASS_CATALOG]
    if unknown:
        raise KeyError(f"unbekannte Passes: {unknown}")
    return passes


def pass_job_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Nicht-geheime Job-Env. Secrets kommen über `source .env` im Worker-Shell,
    nicht ins persistierte Job-JSON."""
    env: dict[str, str] = {
        "DICT_API_URL": _env("DICT_API_URL", "http://127.0.0.1:8805"),
        "MODEL_BASE_URL": _env(
            "MODEL_BASE_URL", "https://modelhub.tassekaffee.com/v1"
        ),
        "MODEL_API_KEY": _env("MODEL_API_KEY", "dummy"),
    }
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    # Harte Absicherung: keine Keys in Job-Details speichern
    for secret_key in ("DICT_API_KEY", "API_KEY", "PROZESS_API_KEY"):
        env.pop(secret_key, None)
    return env


class ProzessClient:
    """Dünner HTTP-Client für /health und /v1/*."""

    def __init__(
        self,
        url: str | None = None,
        key: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.url = (url or base_url()).rstrip("/")
        self.key = key if key is not None else api_key()
        self.timeout_s = timeout_s

    def _headers(self, write: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if write:
            headers["Content-Type"] = "application/json"
        if self.key:
            headers["X-API-Key"] = self.key
        return headers

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        query: dict | None = None,
    ) -> Any:
        q = ""
        if query:
            q = "?" + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None}
            )
        url = f"{self.url}{path}{q}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(write=body is not None or method.upper() != "GET"),
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"prozess {method} {path}: HTTP {e.code} {detail}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"prozess {method} {path}: {e}") from e

    def health(self) -> dict:
        return self.request("GET", "/health")

    def list_definitions(self, limit: int = 100) -> list[dict]:
        data = self.request("GET", "/v1/process-definitions", query={"limit": limit})
        return list((data or {}).get("definitions") or [])

    def find_definition_by_name(self, name: str) -> dict | None:
        for d in self.list_definitions(limit=500):
            if d.get("name") == name:
                return d
        return None

    def register_definition(self, name: str, spec: dict, state: str = "active") -> dict:
        return self.request(
            "POST",
            "/v1/process-definitions",
            body={"name": name, "spec": spec, "state": state},
        )

    def start_definition(
        self,
        definition_id: str,
        *,
        context: dict | None = None,
        version: int | None = None,
        client_id: str | None = CLIENT_ID,
    ) -> dict:
        body: dict[str, Any] = {"context": dict(context or {})}
        if client_id:
            body["client_id"] = client_id
            body["context"].setdefault("client_id", client_id)
        if version is not None:
            body["version"] = version
        return self.request(
            "POST",
            f"/v1/process-definitions/{definition_id}/start",
            body=body,
        )

    def get_instance(self, instance_id: str) -> dict:
        return self.request("GET", f"/v1/process-instances/{instance_id}")

    def list_instances(
        self,
        *,
        definition_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        data = self.request(
            "GET",
            "/v1/process-instances",
            query={
                "definition_id": definition_id,
                "state": state,
                "limit": limit,
            },
        )
        return list((data or {}).get("instances") or [])

    def submit_job(
        self,
        *,
        job_type: str,
        adapter: str,
        payload: dict,
        resource_requirements: list[str] | None = None,
        priority: int = 100,
        callback: str | None = None,
        instance_id: str | None = None,
        client_id: str = CLIENT_ID,
    ) -> dict:
        body: dict[str, Any] = {
            "client_id": client_id,
            "job_type": job_type,
            "adapter": adapter,
            "payload": payload,
            "resource_requirements": list(resource_requirements or []),
            "priority": priority,
        }
        if callback:
            body["callback"] = callback
        if instance_id:
            body["instance_id"] = instance_id
        return self.request("POST", "/v1/jobs", body=body)

    def get_job(self, job_id: str) -> dict:
        return self.request("GET", f"/v1/jobs/{job_id}")

    def list_jobs(
        self,
        *,
        status: str | None = None,
        client_id: str | None = CLIENT_ID,
        job_type: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        data = self.request(
            "GET",
            "/v1/jobs",
            query={
                "status": status,
                "client_id": client_id,
                "job_type": job_type,
                "limit": limit,
            },
        )
        return list((data or {}).get("jobs") or [])


def pass_argv(
    pass_name: str,
    *,
    language: str | None = None,
    limit: int | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Baut argv für einen Katalog-Pass (inkl. Interpreter).

    Fachpasses laufen unter bash -lc mit `source .env` im Repo-cwd, damit
    DICT_API_KEY nicht im Job-Payload (und damit in der Broker-DB) landet.
    """
    if pass_name not in PASS_CATALOG:
        raise KeyError(f"unbekannter Pass: {pass_name}")
    meta = PASS_CATALOG[pass_name]
    if pass_name == "probe":
        return ["/bin/sh", "-lc", "printf woerterbuch-client-ok"]
    inner = [python_bin(), "-u", *list(meta["argv_tail"])]
    if meta.get("needs_language"):
        if not language:
            raise ValueError(f"Pass {pass_name} braucht --language")
        inner.extend(["--language", language])
    if limit is not None:
        inner.extend(["--limit", str(limit)])
    if extra_args:
        inner.extend(extra_args)
    quoted = " ".join(shlex.quote(str(x)) for x in inner)
    shell = (
        "set -a; "
        "[ -f .env ] && . ./.env; "
        "set +a; "
        "export DICT_API_URL=\"${DICT_API_URL:-http://127.0.0.1:8805}\"; "
        "export DICT_API_KEY=\"${DICT_API_KEY:-${API_KEY:-}}\"; "
        f"exec {quoted}"
    )
    return ["/bin/bash", "-lc", shell]


def build_pass_job(
    pass_name: str,
    *,
    language: str | None = None,
    limit: int | None = None,
    extra_args: list[str] | None = None,
    priority: int = 100,
) -> dict:
    meta = PASS_CATALOG[pass_name]
    argv = pass_argv(
        pass_name, language=language, limit=limit, extra_args=extra_args
    )
    payload: dict[str, Any] = {
        "argv": argv,
        "cwd": str(repo_dir()),
        "timeout_s": int(meta.get("timeout_s") or 1800),
        "env": pass_job_env(dict(meta.get("extra_env") or {})),
    }
    return {
        "job_type": meta["job_type"],
        "adapter": "subprocess_worker",
        "payload": payload,
        "resource_requirements": list(meta.get("resources") or []),
        "priority": priority,
        "client_id": CLIENT_ID,
    }


def one_shot_process_spec(
    *,
    job_type: str,
    resources: list[str],
    timeout_s: int,
    schedule_every_ticks: int | None = None,
) -> dict:
    """Generische Ein-Action-Definition; argv/cwd kommen aus Start-Kontext."""
    spec: dict[str, Any] = {
        "initial_state": "start",
        "states": ["start", "running", "done", "failed"],
        "terminal_states": ["done", "failed"],
        "actions": {
            "run": {
                "adapter": "subprocess_worker",
                "job_type": job_type,
                "priority": 100,
                "resource_requirements": list(resources),
                "payload_template": {
                    "argv": "$argv",
                    "cwd": "$cwd",
                    "timeout_s": "$timeout_s",
                    "env": "$env",
                },
                # Fallback, falls Start ohne Template-Kontext kommt
                "payload": {
                    "argv": ["/bin/sh", "-lc", "printf missing-context"],
                    "cwd": str(repo_dir()),
                    "timeout_s": timeout_s,
                },
            }
        },
        "transitions": [
            {
                "from": "start",
                "event": "instance.started",
                "action": "run",
                "to": "running",
            },
            {"from": "running", "event": "action.completed", "to": "done"},
            {"from": "running", "event": "action.failed", "to": "failed"},
        ],
    }
    if schedule_every_ticks and schedule_every_ticks > 0:
        spec["schedules"] = [{"every_ticks": int(schedule_every_ticks)}]
    return spec


def ensure_client_definitions(
    client: ProzessClient,
    *,
    with_schedule: bool = False,
) -> dict[str, str]:
    """Registriert fehlende Wörterbuch-Definitionen (persistierte Objekte).

    Schedules sind absichtlich opt-in (`with_schedule`): sonst würden
    Words/Images nach dem ersten ensure sofort per Tick anlaufen.
    """
    sched = 1 if with_schedule else None
    wanted = {
        "woerterbuch.pass": one_shot_process_spec(
            job_type="woerterbuch.pass",
            resources=[],
            timeout_s=1800,
        ),
        "woerterbuch.words": one_shot_process_spec(
            job_type="woerterbuch.words_cycle",
            resources=["model:mistral-large-4:cloud"],
            timeout_s=1800,
            schedule_every_ticks=sched,
        ),
        "woerterbuch.images": one_shot_process_spec(
            job_type="woerterbuch.images_cycle",
            resources=["queue:icons-gpu"],
            timeout_s=1800,
            schedule_every_ticks=sched,
        ),
        "woerterbuch.probe": one_shot_process_spec(
            job_type="woerterbuch.probe.echo",
            resources=[],
            timeout_s=30,
        ),
    }
    out: dict[str, str] = {}
    for name, spec in wanted.items():
        existing = client.find_definition_by_name(name)
        if existing:
            out[name] = existing["id"]
            continue
        created = client.register_definition(name, spec)
        # register_process returns definition-ish payload
        did = created.get("id") or (created.get("definition") or {}).get("id")
        if not did:
            # fallback: re-list
            again = client.find_definition_by_name(name)
            did = None if not again else again["id"]
        if not did:
            raise RuntimeError(f"Definition {name} nicht registrierbar: {created}")
        out[name] = did
    return out


def start_pass_process(
    client: ProzessClient,
    pass_name: str,
    *,
    language: str | None = None,
    limit: int | None = None,
    definition_name: str = "woerterbuch.pass",
) -> dict:
    """Stellt sicher, dass die Pass-Definition existiert, und startet eine Instanz."""
    ids = ensure_client_definitions(client)
    job = build_pass_job(pass_name, language=language, limit=limit)
    payload = job["payload"]
    context = {
        "client_id": CLIENT_ID,
        "pass": pass_name,
        "argv": payload["argv"],
        "cwd": payload["cwd"],
        "timeout_s": payload["timeout_s"],
        "env": payload.get("env") or {},
        "language": language,
        "limit": limit,
    }
    def_id = ids[definition_name]
    return client.start_definition(def_id, context=context)


def submit_pass_job(
    client: ProzessClient,
    pass_name: str,
    *,
    language: str | None = None,
    limit: int | None = None,
    priority: int = 100,
) -> dict:
    job = build_pass_job(
        pass_name, language=language, limit=limit, priority=priority
    )
    return client.submit_job(**job)


def wait_job(
    client: ProzessClient,
    job_id: str,
    *,
    timeout_s: float = 120.0,
    poll_s: float = 1.0,
) -> dict:
    terminal = {
        "completed",
        "completed_with_errors",
        "failed",
        "cancelled",
        "lost",
    }
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        last = client.get_job(job_id)
        job = last.get("job") or last
        status = job.get("status")
        if status in terminal:
            return last
        time.sleep(poll_s)
    raise TimeoutError(f"Job {job_id} nicht terminal nach {timeout_s}s: {last}")


def _job_id_from_submit(result: dict) -> str | None:
    return result.get("id") or (result.get("job") or {}).get("id")


def _job_ok(finished: dict) -> bool:
    job = finished.get("job") or finished
    status = job.get("status")
    if status == "completed":
        return True
    if status == "completed_with_errors":
        return True
    return False


def run_pass_sequence(
    client: ProzessClient,
    passes: list[str],
    *,
    language: str | None = None,
    limit: int | None = None,
    priority: int = 100,
    wait_s: float = 900.0,
    stop_on_failure: bool = True,
) -> dict[str, Any]:
    """Reicht Passes nacheinander als Einzeljobs ein und wartet je Schritt.

    Fachliche Sequenz liegt im Wörterbuch-Client; prozess sieht nur Jobs.
    """
    steps: list[dict[str, Any]] = []
    for pass_name in passes:
        submitted = submit_pass_job(
            client,
            pass_name,
            language=language,
            limit=limit,
            priority=priority,
        )
        jid = _job_id_from_submit(submitted)
        step: dict[str, Any] = {
            "pass": pass_name,
            "submitted": submitted,
            "job_id": jid,
        }
        if not jid:
            step["ok"] = False
            step["error"] = "no_job_id"
            steps.append(step)
            if stop_on_failure:
                break
            continue
        finished = wait_job(client, jid, timeout_s=wait_s)
        step["finished"] = finished
        step["ok"] = _job_ok(finished)
        job = finished.get("job") or {}
        step["status"] = job.get("status")
        detail = job.get("detail") or {}
        step["result"] = detail.get("result") or (finished.get("result") or {}).get(
            "result_payload"
        )
        steps.append(step)
        if stop_on_failure and not step["ok"]:
            break
    return {
        "sequence": passes,
        "language": language,
        "limit": limit,
        "ok": all(s.get("ok") for s in steps) and len(steps) == len(passes),
        "steps": steps,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=None, help="PROZESS_URL Override")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="GET /health")

    p_list = sub.add_parser("list-defs", help="Prozessdefinitionen listen")
    p_list.add_argument("--limit", type=int, default=100)

    p_ensure = sub.add_parser(
        "ensure-defs", help="Wörterbuch-Definitionen registrieren falls fehlend"
    )
    p_ensure.add_argument(
        "--with-schedule",
        action="store_true",
        help="Words/Images mit every_ticks=1 registrieren (sonst ohne Schedule)",
    )

    p_submit = sub.add_parser("submit-pass", help="Pass als Einzeljob einreichen")
    p_submit.add_argument("pass_name", choices=sorted(PASS_CATALOG))
    p_submit.add_argument("--language")
    p_submit.add_argument("--limit", type=int)
    p_submit.add_argument("--priority", type=int, default=100)
    p_submit.add_argument("--wait", action="store_true")
    p_submit.add_argument("--wait-s", type=float, default=120.0)

    p_start = sub.add_parser("start-pass", help="Pass als Process-Instanz starten")
    p_start.add_argument("pass_name", choices=sorted(PASS_CATALOG))
    p_start.add_argument("--language")
    p_start.add_argument("--limit", type=int)
    p_start.add_argument(
        "--definition",
        default="woerterbuch.pass",
        help="Definitionsname (Default woerterbuch.pass)",
    )

    p_start_def = sub.add_parser("start-def", help="Definition per Name starten")
    p_start_def.add_argument("name")
    p_start_def.add_argument("--context-json", default="{}")

    p_job = sub.add_parser("job", help="Job-Status lesen")
    p_job.add_argument("job_id")

    p_inst = sub.add_parser("instance", help="Instanz-Status lesen")
    p_inst.add_argument("instance_id")

    p_jobs = sub.add_parser("list-jobs", help="Jobs des Clients listen")
    p_jobs.add_argument("--status")
    p_jobs.add_argument("--limit", type=int, default=20)

    sub.add_parser("list-sequences", help="Dokumentierte Fachsequenzen listen")

    p_seq = sub.add_parser(
        "run-sequence",
        help="Fachsequenz: Passes nacheinander als Jobs einreichen und abwarten",
    )
    p_seq.add_argument(
        "sequence",
        help="Katalogname (inventory_light, words_near, …) oder Komma-Liste",
    )
    p_seq.add_argument("--language")
    p_seq.add_argument("--limit", type=int)
    p_seq.add_argument("--priority", type=int, default=100)
    p_seq.add_argument("--wait-s", type=float, default=900.0)
    p_seq.add_argument(
        "--continue-on-failure",
        action="store_true",
        help="Weitere Schritte trotz Fehler ausführen",
    )

    args = ap.parse_args(argv)
    client = ProzessClient(url=args.url)

    if args.cmd == "health":
        print(json.dumps(client.health(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list-defs":
        defs = client.list_definitions(limit=args.limit)
        slim = [
            {
                "id": d.get("id"),
                "name": d.get("name"),
                "state": d.get("state"),
                "current_version": d.get("current_version"),
            }
            for d in defs
        ]
        print(json.dumps({"definitions": slim}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "ensure-defs":
        mapping = ensure_client_definitions(
            client, with_schedule=args.with_schedule
        )
        print(json.dumps(mapping, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "submit-pass":
        result = submit_pass_job(
            client,
            args.pass_name,
            language=args.language,
            limit=args.limit,
            priority=args.priority,
        )
        if args.wait:
            jid = _job_id_from_submit(result)
            if not jid:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 2
            result = wait_job(client, jid, timeout_s=args.wait_s)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list-sequences":
        out = {
            name: {
                "passes": meta["passes"],
                "description": meta.get("description", ""),
            }
            for name, meta in SEQUENCE_CATALOG.items()
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "run-sequence":
        try:
            passes = resolve_sequence(args.sequence)
        except (KeyError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 1
        result = run_pass_sequence(
            client,
            passes,
            language=args.language,
            limit=args.limit,
            priority=args.priority,
            wait_s=args.wait_s,
            stop_on_failure=not args.continue_on_failure,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2

    if args.cmd == "start-pass":
        result = start_pass_process(
            client,
            args.pass_name,
            language=args.language,
            limit=args.limit,
            definition_name=args.definition,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "start-def":
        d = client.find_definition_by_name(args.name)
        if not d:
            print(f"Definition nicht gefunden: {args.name}", file=sys.stderr)
            return 1
        ctx = json.loads(args.context_json)
        result = client.start_definition(d["id"], context=ctx)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "job":
        print(json.dumps(client.get_job(args.job_id), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "instance":
        print(json.dumps(client.get_instance(args.instance_id), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list-jobs":
        jobs = client.list_jobs(status=args.status, limit=args.limit)
        print(json.dumps({"jobs": jobs}, ensure_ascii=False, indent=2))
        return 0

    return 1


# --- Kompakte Bibliotheks-API (für Imports aus app.prozess_client) ---

def submit_job(
    *,
    job_type: str,
    adapter: str,
    payload: dict[str, Any] | None = None,
    resource_requirements: list[str] | None = None,
    priority: int = 100,
) -> dict[str, Any]:
    return ProzessClient().submit_job(
        job_type=job_type,
        adapter=adapter,
        payload=payload or {},
        resource_requirements=resource_requirements,
        priority=priority,
    )


def start_process(
    definition_id: str, *, context: dict[str, Any] | None = None
) -> dict[str, Any]:
    return ProzessClient().start_definition(definition_id, context=context)


def get_job(job_id: str) -> dict[str, Any]:
    return ProzessClient().get_job(job_id)


if __name__ == "__main__":
    raise SystemExit(main())
