"""Dünner Client: Wörterbuch reicht Jobs/Prozesse an prozess.tassekaffee.com ein."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE = "http://127.0.0.1:8811"


def _base() -> str:
    return (os.environ.get("PROZESS_API_BASE") or DEFAULT_BASE).rstrip("/")


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    key = (os.environ.get("PROZESS_API_KEY") or os.environ.get("API_KEY") or "").strip()
    if key:
        headers["X-API-Key"] = key
    return headers


def _json(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{_base()}{path}", data=data, headers=_headers(), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def submit_job(
    *,
    job_type: str,
    adapter: str,
    payload: dict[str, Any] | None = None,
    resource_requirements: list[str] | None = None,
    priority: int = 100,
) -> dict[str, Any]:
    return _json(
        "POST",
        "/v1/jobs",
        {
            "client_id": os.environ.get("PROZESS_CLIENT_ID") or "woerterbuch",
            "job_type": job_type,
            "adapter": adapter,
            "payload": payload or {},
            "resource_requirements": resource_requirements or [],
            "priority": int(priority),
        },
    )


def start_process(definition_id: str, *, context: dict[str, Any] | None = None) -> dict[str, Any]:
    return _json(
        "POST",
        f"/v1/process-definitions/{urllib.parse.quote(definition_id)}/start",
        {"client_id": os.environ.get("PROZESS_CLIENT_ID") or "woerterbuch", "context": context or {}},
    )


def get_job(job_id: str) -> dict[str, Any]:
    return _json("GET", f"/v1/jobs/{urllib.parse.quote(job_id)}")
