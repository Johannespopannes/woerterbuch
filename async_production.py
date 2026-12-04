# -*- coding: utf-8 -*-
"""Asynchrone Wörterbuch-Produktion über prozess modelhub_infer.

Statt ganze Harvester-Skripte synchron zu blockieren:
  1. dispatch  — Arbeit aus Queues holen, Inferenz-Jobs bei prozess einreichen
  2. collect   — fertige Jobs abholen, Ergebnisse in die API schreiben
  3. local     — modellfreie Passes parallel dazwischen (z. B. example_reuse)
  4. tick/loop — Dauerbetrieb ohne Schedule-Autostart in prozess

Fachlogik bleibt hier. prozess sieht nur generische modelhub_infer-Jobs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from typing import Any

import app.db as db
from app import prozess_client as pc
from harvester import (
    PROMPT_RECHECK,
    api_get,
    api_post,
)

# Modell für Inferenz-Jobs (Cloud-Default laut AGENTS)
INFER_MODEL = os.environ.get("MODEL_NAME", "mistral-large-4:cloud")
if ":24b" in INFER_MODEL.lower() or INFER_MODEL.endswith("3.2-24b"):
    INFER_MODEL = "mistral-large-4:cloud"


def _now() -> str:
    return db.now_str()


def _conn():
    return db.get_conn()


def create_task(kind: str, language: str, payload: dict) -> int:
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO infer_tasks (kind, language, status, payload, updated_at)"
            " VALUES (?, ?, 'pending', ?, ?)",
            (kind, language, json.dumps(payload, ensure_ascii=False), _now()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def update_task(task_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = []
    vals: list[Any] = []
    for k, v in fields.items():
        cols.append(f"{k} = ?")
        vals.append(v)
    cols.append("updated_at = ?")
    vals.append(_now())
    vals.append(task_id)
    conn = _conn()
    try:
        conn.execute(
            f"UPDATE infer_tasks SET {', '.join(cols)} WHERE id = ?",
            vals,
        )
        conn.commit()
    finally:
        conn.close()


def list_tasks(status: str | None = None, limit: int = 50) -> list[dict]:
    conn = _conn()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM infer_tasks WHERE status = ?"
                " ORDER BY id LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM infer_tasks ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) if hasattr(r, "keys") else r for r in rows]
    finally:
        conn.close()


def _row_dict(row: Any) -> dict:
    if isinstance(row, dict):
        return row
    return {k: row[k] for k in row.keys()}


def build_recheck_prompt(chunk: list[dict]) -> str:
    zeilen = []
    for n, row in enumerate(chunk, 1):
        forms = ", ".join(
            f"{f.get('word')}" for f in (row.get("forms") or [])
        ) or row.get("word") or ""
        zeilen.append(
            f"{n}. lemma={row.get('lemma') or ''}; "
            f"wortart={row.get('word_class') or ''}; "
            f"schreibweisen=[{forms}]; "
            f"grund={row.get('review_requested_reason') or ''}"
        )
    return PROMPT_RECHECK.format(zeilen="\n".join(zeilen))


def build_chat_body(prompt: str, temperature: float = 0.2) -> dict:
    return {
        "model": INFER_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": 4096,
        "enable_thinking": False,
    }


def submit_infer_job(body: dict, *, job_type: str, timeout_s: int = 180) -> dict:
    client = pc.ProzessClient()
    return client.submit_job(
        job_type=job_type,
        adapter="modelhub_infer",
        payload={
            "path": "/chat/completions",
            "timeout_s": timeout_s,
            "body": body,
            # api_key nicht setzen — prozess nutzt MODEL_API_KEY aus Service-Env
        },
        resource_requirements=["model:mistral-large-4:cloud"],
        priority=100,
    )


def dispatch_recheck(
    language: str,
    *,
    limit: int = 8,
    batch_size: int = 4,
    max_inflight: int = 3,
) -> dict:
    """Holt Recheck-Queue, reicht Batches als modelhub_infer-Jobs ein (ohne Warten)."""
    inflight = list_tasks(status="submitted", limit=200)
    inflight_n = sum(1 for t in inflight if _row_dict(t).get("kind") == "recheck_batch")
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n}

    rows = api_get(
        "/lexemes/recheck-queue?" + urllib.parse.urlencode({
            "language": language, "limit": limit,
        })
    ).get("rows", [])
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty"}

    # Bereits laufende Entry-IDs nicht erneut einreichen
    busy: set[int] = set()
    for t in list_tasks(status="submitted", limit=200) + list_tasks(status="pending", limit=50):
        td = _row_dict(t)
        if td.get("kind") != "recheck_batch":
            continue
        try:
            pl = json.loads(td.get("payload") or "{}")
        except json.JSONDecodeError:
            continue
        for r in pl.get("rows") or []:
            if r.get("entry_id") is not None:
                busy.add(int(r["entry_id"]))

    fresh = [r for r in rows if int(r.get("entry_id") or 0) not in busy]
    dispatched = []
    for i in range(0, min(len(fresh), slots * batch_size), batch_size):
        if len(dispatched) >= slots:
            break
        chunk = fresh[i:i + batch_size]
        prompt = build_recheck_prompt(chunk)
        body = build_chat_body(prompt)
        task_id = create_task(
            "recheck_batch",
            language,
            {"rows": chunk, "prompt": prompt, "model": INFER_MODEL},
        )
        try:
            job = submit_infer_job(body, job_type="woerterbuch.infer.recheck")
            jid = job.get("id") or (job.get("job") or {}).get("id")
            if not jid:
                update_task(task_id, status="failed", error="no_job_id")
                continue
            update_task(task_id, status="submitted", prozess_job_id=str(jid))
            dispatched.append({"task_id": task_id, "job_id": jid, "n": len(chunk)})
        except Exception as e:
            update_task(task_id, status="failed", error=str(e)[:500])
    return {"dispatched": len(dispatched), "jobs": dispatched, "model": INFER_MODEL}


def _content_from_infer_result(finished: dict) -> str:
    result = finished.get("result") or {}
    payload = result.get("result_payload") or {}
    if not payload:
        job = finished.get("job") or {}
        payload = (job.get("detail") or {}).get("result") or {}
    response = payload.get("response") or {}
    if isinstance(response, dict):
        choices = response.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            return str(msg.get("content") or "")
        if "raw" in response:
            return str(response["raw"])
    return str(payload.get("stdout_tail") or "")


def apply_recheck_result(language: str, chunk: list[dict], raw: str) -> dict:
    """Wendet Modell-JSON auf formen/batch + entries/.../recheck an."""
    try:
        m = re.search(r"\{.*\}", raw, re.S)
        obj = json.loads(m.group(0)) if m else {}
    except Exception:
        obj = {}
    stats = {"ok": 0, "korrigiert": 0, "offen": 0}
    formen_items = []
    for n, row in enumerate(chunk, 1):
        result = obj.get(str(n)) if isinstance(obj, dict) else None
        if not isinstance(result, dict):
            stats["offen"] += 1
            continue
        lemma = str(result.get("lemma") or row.get("lemma") or "").strip()
        wortart = str(
            result.get("wortart") or result.get("word_class")
            or row.get("word_class") or ""
        ).strip()
        if not lemma:
            stats["offen"] += 1
            continue
        changed = (
            lemma != (row.get("lemma") or "")
            or wortart != (row.get("word_class") or "")
        )
        word = row.get("word") or lemma
        formen_items.append({
            "word": word,
            "language": language,
            "lemma": lemma,
            "form": wortart or "Grundform",
        })
        if changed:
            stats["korrigiert"] += 1
        else:
            stats["ok"] += 1
        try:
            api_post(f"/entries/{row['entry_id']}/recheck", {
                "reason": "async-recheck:" + (
                    "lemma-korrigiert" if changed else "bestaetigt"
                ),
                "source": f"async-recheck:{INFER_MODEL}"[:50],
            })
        except Exception as e:
            print(f"  recheck {row.get('entry_id')}: {e}", file=sys.stderr)
    if formen_items:
        try:
            api_post("/formen/batch", {"items": formen_items})
        except Exception as e:
            print(f"  formen/batch: {e}", file=sys.stderr)
            stats["offen"] += len(formen_items)
    return stats


def collect_infer_tasks(limit: int = 20) -> dict:
    """Holt submitted Tasks ab und schreibt Ergebnisse in die Fach-API."""
    client = pc.ProzessClient()
    terminal_ok = {"completed", "completed_with_errors"}
    terminal_bad = {"failed", "cancelled", "lost"}
    done = []
    failed = []
    pending = []
    for task in list_tasks(status="submitted", limit=limit):
        td = _row_dict(task)
        jid = td.get("prozess_job_id") or ""
        if not jid:
            update_task(td["id"], status="failed", error="missing_job_id")
            failed.append(td["id"])
            continue
        try:
            finished = client.get_job(jid)
        except Exception as e:
            pending.append({"task_id": td["id"], "error": str(e)})
            continue
        job = finished.get("job") or finished
        status = job.get("status")
        if status not in terminal_ok | terminal_bad:
            pending.append({"task_id": td["id"], "job_status": status})
            continue
        if status in terminal_bad:
            update_task(
                td["id"],
                status="failed",
                error=str((finished.get("result") or {}).get("error_reason")
                          or status)[:500],
                result=json.dumps(finished, ensure_ascii=False)[:8000],
            )
            failed.append(td["id"])
            continue
        raw = _content_from_infer_result(finished)
        try:
            pl = json.loads(td.get("payload") or "{}")
        except json.JSONDecodeError:
            pl = {}
        kind = td.get("kind")
        apply_stats = {}
        if kind == "recheck_batch":
            apply_stats = apply_recheck_result(
                td.get("language") or "de",
                list(pl.get("rows") or []),
                raw,
            )
        update_task(
            td["id"],
            status="done",
            result=json.dumps(
                {"raw": raw[:4000], "apply": apply_stats},
                ensure_ascii=False,
            ),
            error="",
        )
        done.append({"task_id": td["id"], "job_id": jid, "apply": apply_stats})
    return {"done": done, "failed": failed, "still_waiting": pending}


def run_local_example_reuse(language: str, limit: int = 20) -> dict:
    """Modellfreier Pass — läuft lokal parallel zu wartenden Inferenzen."""
    rows = api_get(
        "/senses/example-queue?" + urllib.parse.urlencode({
            "language": language, "limit": limit,
        })
    ).get("rows", [])
    stats = {"reused": 0, "ohne_bestand": 0, "fehler": 0, "gesehen": len(rows)}
    for row in rows:
        if int(row.get("reusable_entry_example_count") or 0) <= 0:
            stats["ohne_bestand"] += 1
            continue
        try:
            result = api_post(
                f"/senses/{row['sense_id']}/examples/reuse-entry", {}
            )
            if int(result.get("copied") or 0):
                stats["reused"] += 1
            else:
                stats["ohne_bestand"] += 1
        except Exception:
            stats["fehler"] += 1
    return stats


def autonomy_tick(
    language: str = "de",
    *,
    dispatch_limit: int = 8,
    batch_size: int = 4,
    max_inflight: int = 3,
    local_example_limit: int = 15,
) -> dict:
    """Ein Dauerbetriebs-Tick: collect → local → dispatch (nicht blockierend)."""
    collected = collect_infer_tasks()
    local = run_local_example_reuse(language, limit=local_example_limit)
    dispatched = dispatch_recheck(
        language,
        limit=dispatch_limit,
        batch_size=batch_size,
        max_inflight=max_inflight,
    )
    return {
        "language": language,
        "collected": collected,
        "local_example_reuse": local,
        "dispatched": dispatched,
        "inflight": len(list_tasks(status="submitted", limit=200)),
    }


def autonomy_loop(
    language: str = "de",
    *,
    sleep_s: float = 30.0,
    rounds: int = 0,
    **tick_kw: Any,
) -> None:
    """rounds=0 → endlos. Sonst genau n Ticks."""
    n = 0
    while True:
        n += 1
        report = autonomy_tick(language, **tick_kw)
        print(json.dumps({"round": n, **report}, ensure_ascii=False), flush=True)
        if rounds and n >= rounds:
            break
        time.sleep(sleep_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_d = sub.add_parser("dispatch-recheck", help="Recheck-Batches als Infer-Jobs einreichen")
    p_d.add_argument("--language", default="de")
    p_d.add_argument("--limit", type=int, default=8)
    p_d.add_argument("--batch-size", type=int, default=4)
    p_d.add_argument("--max-inflight", type=int, default=3)

    p_c = sub.add_parser("collect", help="Fertige Infer-Jobs abholen und anwenden")
    p_c.add_argument("--limit", type=int, default=20)

    p_t = sub.add_parser("tick", help="Ein Autonomy-Tick (collect+local+dispatch)")
    p_t.add_argument("--language", default="de")
    p_t.add_argument("--limit", type=int, default=8)
    p_t.add_argument("--batch-size", type=int, default=4)
    p_t.add_argument("--max-inflight", type=int, default=3)
    p_t.add_argument("--example-limit", type=int, default=15)

    p_l = sub.add_parser("loop", help="Dauerbetrieb-Ticks")
    p_l.add_argument("--language", default="de")
    p_l.add_argument("--sleep-s", type=float, default=30.0)
    p_l.add_argument("--rounds", type=int, default=0, help="0=endlos")
    p_l.add_argument("--limit", type=int, default=8)
    p_l.add_argument("--batch-size", type=int, default=4)
    p_l.add_argument("--max-inflight", type=int, default=3)
    p_l.add_argument("--example-limit", type=int, default=15)

    sub.add_parser("status", help="infer_tasks Status zählen")

    args = ap.parse_args(argv)

    if args.cmd == "dispatch-recheck":
        print(json.dumps(dispatch_recheck(
            args.language, limit=args.limit, batch_size=args.batch_size,
            max_inflight=args.max_inflight,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "collect":
        print(json.dumps(collect_infer_tasks(limit=args.limit),
                         ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "tick":
        print(json.dumps(autonomy_tick(
            args.language,
            dispatch_limit=args.limit,
            batch_size=args.batch_size,
            max_inflight=args.max_inflight,
            local_example_limit=args.example_limit,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "loop":
        autonomy_loop(
            args.language,
            sleep_s=args.sleep_s,
            rounds=args.rounds,
            dispatch_limit=args.limit,
            batch_size=args.batch_size,
            max_inflight=args.max_inflight,
            local_example_limit=args.example_limit,
        )
        return 0
    if args.cmd == "status":
        conn = _conn()
        try:
            rows = conn.execute(
                "SELECT status, kind, COUNT(*) n FROM infer_tasks"
                " GROUP BY status, kind ORDER BY status, kind"
            ).fetchall()
            print(json.dumps(
                [dict(r) if hasattr(r, "keys") else r for r in rows],
                ensure_ascii=False, indent=2,
            ))
        finally:
            conn.close()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
