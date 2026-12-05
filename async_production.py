# -*- coding: utf-8 -*-
"""Asynchrone Wörterbuch-Produktion über prozess modelhub_infer.

Statt ganze Harvester-Skripte synchron zu blockieren:
  1. dispatch  — Queues → einzelne Inferenz-Jobs (ohne Warten)
  2. collect   — fertige Jobs abholen, Fach-API schreiben, Folgejobs ableiten
  3. local     — modellfreie Passes parallel (example_reuse, evidence)
  4. tick/loop — Dauerbetrieb

Fachlogik bleibt hier. prozess sieht nur generische modelhub_infer-Jobs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from typing import Any, Callable

import app.db as db
from app import prozess_client as pc
from evidence_pass import process_rows as evidence_process_rows
from harvester import (
    PROMPT_RECHECK,
    api_delete,
    api_get,
    api_patch,
    api_post,
)
from sense_etym import PROMPT as ETYM_ITEM_PROMPT
from sense_etym import beleg_texte_holen

# Modell für Inferenz-Jobs (Cloud-Default laut AGENTS)
INFER_MODEL = os.environ.get("MODEL_NAME", "mistral-large-4:cloud")
if ":24b" in INFER_MODEL.lower() or INFER_MODEL.endswith("3.2-24b"):
    INFER_MODEL = "mistral-large-4:cloud"

PROMPT_REVIEW = (
    "Prüfe vorläufige Wörterbuchbedeutungen sprachwissenschaftlich. "
    "Erfundene, bloß aus der Schreibweise abgeleitete oder nicht belastbar "
    "belegte Bedeutungen sind valid=false. Korrigiere bei valid=true Glosse, "
    "Wortart und eine präzise Beschreibung in der Sprache des Worts. "
    "Keine Platzhalter, keine Auslassungspunkte. "
    "Antworte NUR als JSON-Objekt mit den Nummern als Schlüsseln, z.B. "
    '{"1":{"valid":true,"label":"Glosse","wortart":"Substantiv",'
    '"beschreibung":"präzise Definition"},"2":{"valid":false}}.\n\n'
)

PROMPT_TRANSLATE = (
    "Übersetze die folgenden Wörterbuch-BEDEUTUNGEN ins {ziel}. "
    "Achtung: Es geht um den konkreten Sinn, nicht das Stichwort. "
    "Mehrere gültige Übersetzungen sind erlaubt (keine Obergrenze)."
    " Ungefähre "
    "Entsprechungen bekommen ungefaehr=true — nichts erfinden: wenn "
    "keine Entsprechung existiert, leere Liste. "
    "Keine Platzhalter, keine Test-/Probe-Artefakte. "
    "Antworte NUR mit einem "
    'JSON-Objekt {{"1":[{{"wort":"Zielwort","ungefaehr":false}}],"2":[]}}.'
    "\n\n"
)

# Test-/Schema-Artefakte, die nie als Übersetzungsziel angelegt/verknüpft werden.
_INVALID_TRANSLATE_TARGET_RE = re.compile(
    r"(?i)(?:wbasync|async[_-]?probe|^(?:wb)?async\d*$|"
    r"^test(?:word|entry|lemma|sense)?\d*$|"
    r"^placeholder\d*$|^proben?\d+$)"
)

PROMPT_SENSE_MAP = (
    "Ordne eine konkrete Wörterbuchbedeutung genau einer semantisch "
    "gleichen Zielbedeutung zu. Wortartgleichheit allein ist KEIN "
    "Beleg. Wenn keine Kandidatin eindeutig dieselbe Bedeutung hat, "
    'antworte mit {"id":null}. Sonst antworte ausschließlich mit '
    '{"id":ZAHL}.\n'
)

PROMPT_LINK_CONFLICT = (
    "Wähle genau einen Belegclaim der Familie {kind}, der zur Bedeutung "
    "passt. Antworte NUR JSON "
    '{{"accepted_link_id":ZAHL}} oder {{"accepted_link_id":null}}.\n'
)

# Default-Übersetzungspaare für Autonomy (env: WB_TRANSLATE_PAIRS=de:en,de:fr)
DEFAULT_TRANSLATE_PAIRS = (("de", "en"),)

# Transiente Infer-/Netzfehler: nicht endgültig failed, erneut einreichen.
MAX_TRANSIENT_ATTEMPTS = int(os.environ.get("WB_INFER_RETRY", "5"))
_TRANSIENT_MARKERS = (
    "500", "503", "502", "504", "429",
    "internal server error",
    "service temporarily unavailable",
    "timed out", "timeout", "connection refused",
    "connection reset", "temporarily unavailable",
    "bad gateway", "gateway timeout",
)

JOB_TYPE_BY_KIND = {
    "recheck_batch": "woerterbuch.infer.recheck",
    "sense_review": "woerterbuch.infer.sense_review",
    "translate_batch": "woerterbuch.infer.translate",
    "sense_map": "woerterbuch.infer.sense_map",
    "etym_batch": "woerterbuch.infer.etym",
    "link_conflict": "woerterbuch.infer.link_conflict",
}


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


def parse_translate_pairs(raw: str | None = None) -> list[tuple[str, str]]:
    text = (raw if raw is not None else os.environ.get("WB_TRANSLATE_PAIRS", ""))
    text = (text or "").strip()
    if not text:
        return list(DEFAULT_TRANSLATE_PAIRS)
    pairs = []
    for part in text.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        a, b = part.split(":", 1)
        a, b = a.strip().lower(), b.strip().lower()
        if a and b:
            pairs.append((a, b))
    return pairs or list(DEFAULT_TRANSLATE_PAIRS)


def count_inflight(kind: str | None = None) -> int:
    n = 0
    for t in list_tasks(status="submitted", limit=500):
        td = _row_dict(t)
        if kind is None or td.get("kind") == kind:
            n += 1
    return n


def busy_ids_for_kind(kind: str, id_key: str) -> set[int]:
    busy: set[int] = set()
    for t in list_tasks(status="submitted", limit=500) + list_tasks(
        status="pending", limit=100
    ):
        td = _row_dict(t)
        if td.get("kind") != kind:
            continue
        try:
            pl = json.loads(td.get("payload") or "{}")
        except json.JSONDecodeError:
            continue
        for r in pl.get("rows") or []:
            if r.get(id_key) is not None:
                busy.add(int(r[id_key]))
        # Einzelobjekt-Payloads (sense_map)
        if pl.get(id_key) is not None:
            busy.add(int(pl[id_key]))
    return busy


def build_chat_body(prompt: str, temperature: float = 0.2,
                    max_tokens: int = 4096) -> dict:
    return {
        "model": INFER_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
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
        },
        resource_requirements=["model:mistral-large-4:cloud"],
        priority=100,
    )


def _submit_task_job(
    *,
    kind: str,
    language: str,
    payload: dict,
    body: dict,
    job_type: str,
    timeout_s: int = 180,
) -> dict | None:
    task_id = create_task(kind, language, payload)
    try:
        job = submit_infer_job(body, job_type=job_type, timeout_s=timeout_s)
        jid = job.get("id") or (job.get("job") or {}).get("id")
        if not jid:
            update_task(task_id, status="failed", error="no_job_id")
            return None
        update_task(task_id, status="submitted", prozess_job_id=str(jid))
        return {"task_id": task_id, "job_id": jid}
    except Exception as e:
        update_task(task_id, status="failed", error=str(e)[:500])
        return None


def _parse_json_obj(raw: str) -> dict:
    """Extrahiert das letzte sinnvolle JSON-Objekt (auch aus Reasoning-Prosa)."""
    text = (raw or "").strip()
    if not text:
        return {}
    candidates: list[dict] = []
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _end = dec.raw_decode(text[i:])
        except Exception:
            continue
        if isinstance(obj, dict) and obj:
            candidates.append(obj)
    if not candidates:
        return {}
    # Bevorzuge nummerierte Batch-Antworten {"1":...}
    for obj in reversed(candidates):
        if any(str(k).isdigit() for k in obj):
            return obj
    return candidates[-1]


# ---------- Recheck ----------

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


def dispatch_recheck(
    language: str,
    *,
    limit: int = 8,
    batch_size: int = 4,
    max_inflight: int = 3,
) -> dict:
    inflight_n = count_inflight("recheck_batch")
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

    busy = busy_ids_for_kind("recheck_batch", "entry_id")
    fresh = [r for r in rows if int(r.get("entry_id") or 0) not in busy]
    dispatched = []
    for i in range(0, min(len(fresh), slots * batch_size), batch_size):
        if len(dispatched) >= slots:
            break
        chunk = fresh[i:i + batch_size]
        prompt = build_recheck_prompt(chunk)
        meta = _submit_task_job(
            kind="recheck_batch",
            language=language,
            payload={"rows": chunk, "prompt": prompt, "model": INFER_MODEL},
            body=build_chat_body(prompt),
            job_type="woerterbuch.infer.recheck",
        )
        if meta:
            dispatched.append({**meta, "n": len(chunk)})
    return {"dispatched": len(dispatched), "jobs": dispatched, "model": INFER_MODEL}


def apply_recheck_result(language: str, chunk: list[dict], raw: str) -> dict:
    obj = _parse_json_obj(raw)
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


# ---------- Sense review ----------

def build_review_prompt(chunk: list[dict]) -> str:
    zeilen = "\n".join(
        f"{i + 1}. {r.get('word')} — {r.get('label')}: "
        f"{r.get('text') or r.get('definition') or ''}"
        for i, r in enumerate(chunk)
    )
    return PROMPT_REVIEW + zeilen


def _normalize_review_rows(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        r = dict(row)
        r.setdefault("text", r.get("definition") or "")
        hints = r.get("source_hints") or []
        if hints and not r.get("text"):
            r["text"] = (
                "Übersetzungsträger; Quellen: "
                + ", ".join(
                    f"{h.get('language')}:{h.get('word')}" for h in hints[:3]
                )
            )
        out.append(r)
    return out


def dispatch_sense_review(
    language: str,
    *,
    limit: int = 10,
    batch_size: int = 5,
    max_inflight: int = 2,
    queues: tuple[str, ...] = ("review", "translation-review"),
) -> dict:
    inflight_n = count_inflight("sense_review")
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n}

    rows: list[dict] = []
    if "review" in queues:
        rows.extend(api_get(
            f"/senses/review-queue?language={language}&limit={limit}"
        ).get("rows", []))
    if "translation-review" in queues:
        rows.extend(_normalize_review_rows(api_get(
            "/senses/translation-review-queue?"
            f"language={language}&limit={limit}"
        ).get("rows", [])))
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty"}

    busy = busy_ids_for_kind("sense_review", "sense_id")
    fresh = [r for r in rows if int(r.get("sense_id") or 0) not in busy]
    dispatched = []
    for i in range(0, min(len(fresh), slots * batch_size), batch_size):
        if len(dispatched) >= slots:
            break
        chunk = fresh[i:i + batch_size]
        prompt = build_review_prompt(chunk)
        meta = _submit_task_job(
            kind="sense_review",
            language=language,
            payload={
                "rows": chunk,
                "prompt": prompt,
                "model": INFER_MODEL,
                "source_prefix": "async-sense-review",
            },
            body=build_chat_body(prompt, temperature=0, max_tokens=2500),
            job_type="woerterbuch.infer.sense_review",
        )
        if meta:
            dispatched.append({**meta, "n": len(chunk)})
    return {"dispatched": len(dispatched), "jobs": dispatched, "model": INFER_MODEL}


def _is_ellipsis_placeholder(value: str | None) -> bool:
    """True für reine Auslassungs-/Schema-Platzhalter wie '...'."""
    text = (value or "").strip()
    if not text:
        return False
    normalized = (
        text.replace("…", ".")
        .replace("․", ".")
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )
    return bool(normalized) and set(normalized) <= {"."}


def _is_placeholder_text(value: str | None) -> bool:
    """True für leere oder reine Auslassungs-/Schema-Platzhalter."""
    return not (value or "").strip() or _is_ellipsis_placeholder(value)


def is_invalid_translate_target(word: str | None) -> bool:
    """True für leere, Schema- oder Async-Probe-/Test-Zielwörter."""
    text = (word or "").strip()
    if not text or _is_ellipsis_placeholder(text):
        return True
    if _INVALID_TRANSLATE_TARGET_RE.search(text):
        return True
    if not re.search(r"[^\W\d_]", text, re.UNICODE):
        return True
    return False


def apply_sense_review_result(chunk: list[dict], raw: str,
                              source_prefix: str = "async-sense-review") -> dict:
    obj = _parse_json_obj(raw)
    stats = {"reviewed": 0, "rejected": 0, "offen": 0}
    for index, row in enumerate(chunk, 1):
        result = obj.get(str(index))
        if not result or not isinstance(result.get("valid"), bool):
            stats["offen"] += 1
            continue
        valid = bool(result["valid"])
        raw_label = result.get("label")
        raw_wortart = result.get("wortart")
        raw_beschr = result.get("beschreibung")
        if _is_ellipsis_placeholder(str(raw_label or "")):
            raw_label = None
        if _is_ellipsis_placeholder(str(raw_wortart or "")):
            raw_wortart = None
        if _is_ellipsis_placeholder(str(raw_beschr or "")):
            raw_beschr = None
        label = str(raw_label or row.get("label") or "")[:200]
        word_class = str(raw_wortart or row.get("word_class") or "")[:40]
        description = str(
            raw_beschr
            or row.get("text")
            or row.get("definition")
            or "")[:1000]
        # Prompt-Schema ("...") darf nie in den Bestand geschrieben werden.
        if valid and (
            _is_placeholder_text(label)
            or _is_placeholder_text(word_class)
            or _is_ellipsis_placeholder(description)
            or not description.strip()
        ):
            stats["offen"] += 1
            continue
        try:
            api_patch(f"/senses/{row['sense_id']}/review", {
                "valid": valid,
                "label": label,
                "word_class": word_class,
                "description": description,
                "source": f"{source_prefix}:{INFER_MODEL}"[:40],
            })
            stats["reviewed" if valid else "rejected"] += 1
        except Exception as e:
            print(f"  review {row.get('sense_id')}: {e}", file=sys.stderr)
            stats["offen"] += 1
    return stats


# ---------- Translate + Sense-Map Folge ----------

def build_translate_prompt(ziel: str, chunk: list[dict]) -> str:
    zeilen = [
        f"{r.get('word')} ({r.get('label')}): "
        f"{str(r.get('text') or '')[:200]}"
        for r in chunk
    ]
    nummeriert = "\n".join(f"{i + 1}. {z}" for i, z in enumerate(zeilen))
    return PROMPT_TRANSLATE.format(ziel=ziel) + nummeriert


def _parse_translate_obj(raw: str) -> dict[str, list[dict]]:
    obj = _parse_json_obj(raw)
    erg: dict[str, list[dict]] = {}
    for k, v in obj.items():
        eintraege = v if isinstance(v, list) else ([v] if v else [])
        liste = []
        for e in eintraege:
            if isinstance(e, dict) and e.get("wort"):
                wort = str(e["wort"]).strip()
                if is_invalid_translate_target(wort):
                    continue
                liste.append({
                    "wort": wort,
                    "ungefaehr": bool(e.get("ungefaehr")),
                })
            elif isinstance(e, str) and e.strip() and e.strip() != "?":
                wort = e.strip()
                if is_invalid_translate_target(wort):
                    continue
                liste.append({"wort": wort, "ungefaehr": False})
        if liste:
            erg[str(k)] = liste
    return erg


def lookup_or_create_entry(word: str, language: str) -> dict | None:
    """Zielwort finden; fehlt es, provisionalen Eintrag anlegen und verknüpfen."""
    w = (word or "").strip()
    if not w or is_invalid_translate_target(w):
        return None
    candidates = [w]
    low = w.lower()
    if low not in candidates:
        candidates.append(low)
    titled = low[:1].upper() + low[1:] if low else w
    if titled not in candidates:
        candidates.append(titled)

    def _lookup(cand: str) -> dict | None:
        try:
            return api_get("/lookup?" + urllib.parse.urlencode({
                "word": cand, "language": language,
            }))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        except Exception:
            return None

    for cand in candidates:
        hit = _lookup(cand)
        if hit:
            return hit
    try:
        created = api_post("/entries", {
            "word": w,
            "language": language,
            "definition": None,
            "source": "async-translate",
        })
        if created and created.get("id"):
            return created
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return _lookup(w) or _lookup(low)
    except Exception as e:
        print(f"  ensure entry {language}:{w}: {e}", file=sys.stderr)
    return _lookup(w) or _lookup(low)


def dispatch_translate(
    frm: str,
    to: str,
    *,
    limit: int = 10,
    batch_size: int = 5,
    max_inflight: int = 2,
) -> dict:
    kind = "translate_batch"
    inflight_n = count_inflight(kind)
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n,
                "pair": f"{frm}->{to}"}

    rows = api_get("/senses/translate-queue?" + urllib.parse.urlencode({
        "from": frm, "to": to, "limit": limit,
    })).get("rows", [])
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty", "pair": f"{frm}->{to}"}

    busy = busy_ids_for_kind(kind, "sense_id")
    # Auch sense_map-busy vermeiden
    busy |= busy_ids_for_kind("sense_map", "sense_id")
    fresh = [r for r in rows if int(r.get("sense_id") or 0) not in busy]
    dispatched = []
    for i in range(0, min(len(fresh), slots * batch_size), batch_size):
        if len(dispatched) >= slots:
            break
        chunk = fresh[i:i + batch_size]
        prompt = build_translate_prompt(to, chunk)
        meta = _submit_task_job(
            kind=kind,
            language=frm,
            payload={
                "rows": chunk,
                "from": frm,
                "to": to,
                "prompt": prompt,
                "model": INFER_MODEL,
            },
            body=build_chat_body(prompt, temperature=0, max_tokens=2000),
            job_type="woerterbuch.infer.translate",
        )
        if meta:
            dispatched.append({**meta, "n": len(chunk), "pair": f"{frm}->{to}"})
    return {
        "dispatched": len(dispatched),
        "jobs": dispatched,
        "model": INFER_MODEL,
        "pair": f"{frm}->{to}",
    }


def enqueue_sense_map(
    quell_sinn: dict,
    ziel_entry_id: int,
    *,
    approx: bool,
    frm: str,
    to: str,
) -> dict | None:
    """Folgejob: mehrdeutigen Zieleintrag auf einen Sinn mappen."""
    try:
        sinne = api_get(f"/entries/{ziel_entry_id}/senses").get("senses", [])
    except Exception:
        return None
    if len(sinne) == 1:
        # kein Modell nötig
        try:
            api_post(f"/senses/{quell_sinn['sense_id']}/translations", {
                "entry_id": ziel_entry_id,
                "target_sense_id": sinne[0]["id"],
                "approx": approx,
                "source": "async-sense-map:single",
            })
            return {"applied_direct": True, "target_sense_id": sinne[0]["id"]}
        except Exception:
            return None
    if not sinne:
        return None

    kandidaten = [{
        "id": s["id"],
        "label": s.get("label") or "",
        "beschreibungen": s.get("definitions") or {},
    } for s in sinne]
    prompt = (
        PROMPT_SENSE_MAP
        + "Quellbedeutung: "
        + json.dumps({
            "wort": quell_sinn.get("word") or "",
            "label": quell_sinn.get("label") or "",
            "beschreibung": quell_sinn.get("text") or "",
        }, ensure_ascii=False)
        + "\nZielbedeutungen: "
        + json.dumps(kandidaten, ensure_ascii=False)
    )
    sid = int(quell_sinn["sense_id"])
    if sid in busy_ids_for_kind("sense_map", "sense_id"):
        return {"skipped": "busy"}
    return _submit_task_job(
        kind="sense_map",
        language=frm,
        payload={
            "sense_id": sid,
            "target_entry_id": ziel_entry_id,
            "approx": approx,
            "from": frm,
            "to": to,
            "word": quell_sinn.get("word"),
            "label": quell_sinn.get("label"),
            "text": quell_sinn.get("text"),
            "candidate_ids": [s["id"] for s in sinne],
        },
        body=build_chat_body(prompt, temperature=0, max_tokens=400),
        job_type="woerterbuch.infer.sense_map",
    )


def _queue_or_apply_sense_map(
    quell_sinn: dict,
    ziel_entry_id: int,
    *,
    approx: bool,
    frm: str,
    to: str,
    stats: dict,
) -> None:
    follow = enqueue_sense_map(
        quell_sinn, ziel_entry_id, approx=approx, frm=frm, to=to,
    )
    if follow and follow.get("applied_direct"):
        stats["verknuepft"] += 1
    elif follow and follow.get("task_id"):
        stats["mehrdeutig_queued"] += 1
        stats["followups"].append(follow)
    elif follow and follow.get("skipped"):
        stats["doppelt"] += 1
    else:
        stats["doppelt"] += 1


def _mark_entry_for_recheck(entry_id: int | None, reason: str) -> bool:
    if not entry_id:
        return False
    try:
        api_post(f"/entries/{int(entry_id)}/recheck", {
            "reason": reason[:120],
            "source": "async-translate-gate",
        })
        return True
    except Exception as e:
        print(f"  recheck-mark {entry_id}: {e}", file=sys.stderr)
        return False


def apply_translate_result(
    frm: str,
    to: str,
    chunk: list[dict],
    raw: str,
) -> dict:
    # Rohantwort separat prüfen: ungültige Ziele zählen, auch wenn Parser sie droppt.
    raw_obj = _parse_json_obj(raw)
    uebers = _parse_translate_obj(raw)
    stats = {
        "verknuepft": 0, "fehlend": 0, "angelegt": 0, "doppelt": 0,
        "mehrdeutig_queued": 0, "ungueltig": 0, "fehler": 0, "followups": [],
        "recheck_markiert": 0,
    }
    marked: set[int] = set()
    for n, r in enumerate(chunk, 1):
        raw_ziele = raw_obj.get(str(n), [])
        if not isinstance(raw_ziele, list):
            raw_ziele = [raw_ziele] if raw_ziele else []
        for e in raw_ziele:
            wort = ""
            if isinstance(e, dict):
                wort = str(e.get("wort") or "").strip()
            elif isinstance(e, str):
                wort = e.strip()
            if wort and is_invalid_translate_target(wort):
                stats["ungueltig"] += 1
                eid = int(r.get("entry_id") or 0)
                if eid and eid not in marked and _mark_entry_for_recheck(
                    eid, "corrupt-async-translate-target"
                ):
                    marked.add(eid)
                    stats["recheck_markiert"] += 1

        for ziel in uebers.get(str(n), []):
            if is_invalid_translate_target(ziel["wort"]):
                stats["ungueltig"] += 1
                continue
            before = None
            try:
                before = api_get("/lookup?" + urllib.parse.urlencode({
                    "word": ziel["wort"], "language": to,
                }))
            except Exception:
                before = None
            # Existierendes Probe-Artefakt nicht verknüpfen.
            if before and is_invalid_translate_target(
                str(before.get("word") or ziel["wort"])
            ):
                stats["ungueltig"] += 1
                eid = int(r.get("entry_id") or 0)
                if eid and eid not in marked and _mark_entry_for_recheck(
                    eid, "corrupt-async-translate-target"
                ):
                    marked.add(eid)
                    stats["recheck_markiert"] += 1
                continue
            lu = before or lookup_or_create_entry(ziel["wort"], to)
            if not lu or not lu.get("id"):
                stats["fehlend"] += 1
                continue
            if before is None:
                stats["angelegt"] += 1
            try:
                sinne = api_get(f"/entries/{lu['id']}/senses").get("senses", [])
            except Exception:
                sinne = []
            # Mehrdeutigkeit: regulär Sense-Map-Folgejob, nicht blind POST.
            if len(sinne) > 1:
                _queue_or_apply_sense_map(
                    r, lu["id"], approx=ziel["ungefaehr"], frm=frm, to=to,
                    stats=stats,
                )
                continue
            body = {
                "entry_id": lu["id"],
                "approx": ziel["ungefaehr"],
                "source": "async-translate",
            }
            if len(sinne) == 1:
                body["target_sense_id"] = sinne[0]["id"]
            try:
                api_post(f"/senses/{r['sense_id']}/translations", body)
                stats["verknuepft"] += 1
            except urllib.error.HTTPError as e:
                if e.code != 409:
                    stats["doppelt"] += 1
                    continue
                _queue_or_apply_sense_map(
                    r, lu["id"], approx=ziel["ungefaehr"], frm=frm, to=to,
                    stats=stats,
                )
            except Exception:
                stats["doppelt"] += 1
    return stats


def scrub_corrupt_async_translations(limit: int = 40) -> dict:
    """Offensichtlich korrupte async-Translate-Links entfernen und neu prüfbar machen."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT t.from_meaning_id AS from_sense_id,"
            " t.to_meaning_id AS to_sense_id,"
            " mfrom.lexeme_id AS from_entry_id,"
            " mto.lexeme_id AS to_entry_id,"
            " COALESCE(wto.word, mto.label, '') AS target_word,"
            " t.source AS source"
            " FROM meaning_translations t"
            " JOIN meanings mto ON mto.id = t.to_meaning_id"
            " JOIN meanings mfrom ON mfrom.id = t.from_meaning_id"
            " LEFT JOIN readings rt ON rt.id = ("
            "   SELECT r0.id FROM readings r0"
            "   WHERE r0.lexeme_id = mto.lexeme_id"
            "   ORDER BY r0.id LIMIT 1)"
            " LEFT JOIN word_forms wto ON wto.id = rt.form_id"
            " WHERE t.source LIKE ?"
            " ORDER BY t.id LIMIT ?",
            ("async%", limit),
        ).fetchall()
    finally:
        conn.close()

    stats = {
        "gesehen": len(rows),
        "entfernt": 0,
        "markiert": 0,
        "übersprungen": 0,
        "fehler": 0,
    }
    marked: set[int] = set()
    for row in rows:
        rr = dict(row)
        target = str(rr.get("target_word") or "")
        if not is_invalid_translate_target(target):
            stats["übersprungen"] += 1
            continue
        try:
            api_delete(
                f"/senses/{int(rr['from_sense_id'])}/translations/"
                f"{int(rr['to_entry_id'])}"
            )
            stats["entfernt"] += 1
        except Exception as e:
            print(f"  scrub unlink {rr.get('from_sense_id')}: {e}",
                  file=sys.stderr)
            stats["fehler"] += 1
            continue
        for eid, reason in (
            (rr.get("from_entry_id"), "unlink-corrupt-async-translate"),
            (rr.get("to_entry_id"), "corrupt-async-translate-artifact"),
        ):
            eid_i = int(eid or 0)
            if eid_i and eid_i not in marked and _mark_entry_for_recheck(
                eid_i, reason
            ):
                marked.add(eid_i)
                stats["markiert"] += 1
    return stats


def dispatch_translation_conflicts(
    frm: str,
    to: str,
    *,
    limit: int = 8,
    max_inflight: int = 2,
) -> dict:
    """Offene Übersetzungs-Konflikte → Sense-Map-Infer (ohne Skript-Monolith)."""
    inflight_n = count_inflight("sense_map")
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n,
                "pair": f"{frm}->{to}"}
    try:
        rows = api_get(
            "/senses/translation-conflict-queue?" + urllib.parse.urlencode({
                "from": frm, "to": to, "limit": limit,
            })
        ).get("rows", [])
    except Exception as e:
        return {"dispatched": 0, "reason": str(e)[:200], "pair": f"{frm}->{to}"}
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty", "pair": f"{frm}->{to}"}

    busy = busy_ids_for_kind("sense_map", "sense_id")
    dispatched = []
    for row in rows:
        if len(dispatched) >= slots:
            break
        sid = int(row.get("sense_id") or 0)
        if not sid or sid in busy:
            continue
        target_entry_id = row.get("target_entry_id")
        if target_entry_id is None:
            continue
        candidates = row.get("candidate_target_senses") or []
        if len(candidates) <= 1 and row.get("target_status") != "provisional":
            # Trotzdem mappen, wenn Zieleintrag mehrere Sinne hat.
            try:
                sinne = api_get(
                    f"/entries/{int(target_entry_id)}/senses"
                ).get("senses", [])
            except Exception:
                sinne = []
            if len(sinne) <= 1:
                continue
        follow = enqueue_sense_map(
            {
                "sense_id": sid,
                "word": row.get("word"),
                "label": row.get("label"),
                "text": row.get("text"),
            },
            int(target_entry_id),
            approx=False,
            frm=frm,
            to=to,
        )
        if follow and follow.get("task_id"):
            dispatched.append(follow)
            busy.add(sid)
        elif follow and follow.get("applied_direct"):
            dispatched.append({**follow, "direct": True})
    return {
        "dispatched": len(dispatched),
        "jobs": dispatched,
        "pair": f"{frm}->{to}",
    }


def apply_sense_map_result(payload: dict, raw: str) -> dict:
    obj = _parse_json_obj(raw)
    stats = {"verknuepft": 0, "offen": 0}
    try:
        gewaehlt = obj.get("id")
        if gewaehlt is None and "accepted_link_id" in obj:
            gewaehlt = obj.get("accepted_link_id")
        gewaehlt = int(gewaehlt) if gewaehlt is not None else None
    except Exception:
        gewaehlt = None
    valid = set(int(x) for x in (payload.get("candidate_ids") or []))
    if gewaehlt is None or gewaehlt not in valid:
        stats["offen"] += 1
        return stats
    try:
        api_post(f"/senses/{payload['sense_id']}/translations", {
            "entry_id": payload["target_entry_id"],
            "target_sense_id": gewaehlt,
            "approx": bool(payload.get("approx")),
            "source": "async-sense-map",
        })
        stats["verknuepft"] += 1
    except Exception as e:
        print(f"  sense_map {payload.get('sense_id')}: {e}", file=sys.stderr)
        stats["offen"] += 1
    return stats


# ---------- Etymologie (Wiki lokal, Infer asynchron) ----------

def build_etym_prompt(chunk: list[dict], ausschnitte: dict[int, str]
                      ) -> tuple[str, list[int]]:
    nummeriert = []
    id_map: list[int] = []
    for r in chunk:
        sid = int(r["sense_id"])
        a = ausschnitte.get(sid)
        if not a:
            continue
        id_map.append(sid)
        n = len(id_map)
        nummeriert.append(
            f"### AUFGABE {n} ###\n" + ETYM_ITEM_PROMPT.format(
                wort=r.get("word") or "",
                sprache=r.get("language") or "",
                sinn=r.get("label") or "",
                ausschnitt=a[:1500],
            )
        )
    if not nummeriert:
        return "", []
    prompt = (
        f"Prüfe jede der folgenden {len(nummeriert)} Aufgaben. Antworte NUR mit "
        'einem JSON-Objekt {{"1": {{"belegt": true, "aussage": "...", "typ": '
        '"herkunft", "unsicher": false}}, "2": {{...}}, ...}}.\n\n'
        + "\n\n".join(nummeriert)
    )
    return prompt, id_map


def dispatch_etym(
    language: str,
    *,
    limit: int = 8,
    batch_size: int = 3,
    max_inflight: int = 1,
) -> dict:
    """Holt Etym-Queue, lädt Wiki/DWDS lokal, reicht Infer-Jobs ohne Warten ein."""
    kind = "etym_batch"
    inflight_n = count_inflight(kind)
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n,
                "ohne_beleg": 0}

    rows = api_get(
        f"/senses/etym-queue?language={language}&limit={limit}"
    ).get("rows", [])
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty", "ohne_beleg": 0}

    busy = busy_ids_for_kind(kind, "sense_id")
    fresh = [r for r in rows if int(r.get("sense_id") or 0) not in busy]
    dispatched = []
    ohne_beleg = 0
    for i in range(0, len(fresh), batch_size):
        if len(dispatched) >= slots:
            break
        chunk = fresh[i:i + batch_size]
        ausschnitte: dict[int, str] = {}
        quellen: dict[int, list[str]] = {}
        usable = []
        for r in chunk:
            sid = int(r["sense_id"])
            try:
                texte = beleg_texte_holen(language, r.get("word") or "")
            except Exception:
                texte = []
            if not texte:
                ohne_beleg += 1
                continue
            ausschnitte[sid] = "\n---\n".join(t for t, _ in texte)
            quellen[sid] = [q for _, q in texte]
            usable.append(r)
        if not usable:
            continue
        prompt, id_map = build_etym_prompt(usable, ausschnitte)
        if not prompt:
            continue
        meta = _submit_task_job(
            kind=kind,
            language=language,
            payload={
                "rows": usable,
                "id_map": id_map,
                "prompt": prompt,
                "ausschnitte": {str(k): v[:2000] for k, v in ausschnitte.items()},
                "quellen": {str(k): v for k, v in quellen.items()},
                "model": INFER_MODEL,
            },
            body=build_chat_body(prompt, temperature=0, max_tokens=2500),
            job_type="woerterbuch.infer.etym",
            timeout_s=240,
        )
        if meta:
            dispatched.append({**meta, "n": len(id_map)})
    return {
        "dispatched": len(dispatched),
        "jobs": dispatched,
        "ohne_beleg": ohne_beleg,
        "model": INFER_MODEL,
    }


def apply_etym_result(language: str, payload: dict, raw: str) -> dict:
    obj = _parse_json_obj(raw)
    id_map = [int(x) for x in (payload.get("id_map") or [])]
    rows_by_id = {
        int(r["sense_id"]): r for r in (payload.get("rows") or [])
    }
    quellen = payload.get("quellen") or {}
    stats = {"belegt": 0, "wortbildung": 0, "vermutung": 0, "ohne_beleg": 0}
    seite = "https://{}.wiktionary.org/wiki/{}"
    for n, sid in enumerate(id_map, 1):
        v = obj.get(str(n))
        if not isinstance(v, dict) or v.get("belegt") is not True or not v.get("aussage"):
            stats["ohne_beleg"] += 1
            continue
        aussage = str(v["aussage"]).strip()[:190]
        aussage = re.sub(r"\[\[([^]|]*\|)?([^]]*)\]\]", r"\2", aussage)
        aussage = aussage.replace("''", "").strip()
        if not aussage:
            stats["ohne_beleg"] += 1
            continue
        typ = str(v.get("typ") or "herkunft").strip().lower()
        unsicher = bool(v.get("unsicher"))
        wortbildung = typ == "wortbildung"
        qs = quellen.get(str(sid)) or quellen.get(sid) or ["wiktionary"]
        if wortbildung:
            beleg = "wiktionary"
        else:
            beleg = "dwds" if "dwds" in qs else (qs[0] if qs else "wiktionary")
        row = rows_by_id.get(sid) or {}
        word = row.get("word") or ""
        try:
            api_post(f"/senses/{sid}/links", {
                "kind": "wortbildung" if wortbildung else "etymologie",
                "url": seite.format(language, urllib.parse.quote(word)),
                "claim": aussage,
                "source": ("vermutung:" if unsicher else "verify:") + beleg,
            })
            stats["belegt"] += 1
            if wortbildung:
                stats["wortbildung"] += 1
            if unsicher:
                stats["vermutung"] += 1
        except Exception as e:
            print(f"  etym {sid}: {e}", file=sys.stderr)
            stats["ohne_beleg"] += 1
    return stats


# ---------- Link conflict ----------

def dispatch_link_conflict(
    language: str,
    *,
    limit: int = 8,
    max_inflight: int = 2,
) -> dict:
    kind = "link_conflict"
    inflight_n = count_inflight(kind)
    slots = max(0, max_inflight - inflight_n)
    if slots <= 0:
        return {"dispatched": 0, "reason": "inflight_cap", "inflight": inflight_n}

    rows = api_get(
        "/senses/link-conflict-queue?" + urllib.parse.urlencode({
            "language": language, "limit": limit,
        })
    ).get("rows", [])
    if not rows:
        return {"dispatched": 0, "reason": "queue_empty"}

    busy = busy_ids_for_kind(kind, "sense_id")
    dispatched = []
    for row in rows:
        if len(dispatched) >= slots:
            break
        sid = int(row.get("sense_id") or 0)
        if sid in busy:
            continue
        claims = row.get("claims") or []
        if len(claims) < 2:
            continue
        # etymologie bleibt sense_etym vorbehalten
        if str(row.get("kind") or "") == "etymologie":
            continue
        liste = "\n".join(
            f"- id={c.get('id')}: {c.get('claim') or '(leer)'} "
            f"[{c.get('source') or ''}] {c.get('url') or ''}"
            for c in claims
        )
        prompt = (
            PROMPT_LINK_CONFLICT.format(kind=row.get("kind") or "")
            + f"Wort: {row.get('word')}\n"
            f"Glosse: {row.get('label') or ''}\n"
            f"Beschreibung: {str(row.get('text') or '')[:400]}\n"
            f"Claims:\n{liste}"
        )
        meta = _submit_task_job(
            kind=kind,
            language=language,
            payload={"rows": [row], "sense_id": sid, "model": INFER_MODEL},
            body=build_chat_body(prompt, temperature=0, max_tokens=200),
            job_type="woerterbuch.infer.link_conflict",
        )
        if meta:
            dispatched.append({**meta, "sense_id": sid})
    return {"dispatched": len(dispatched), "jobs": dispatched, "model": INFER_MODEL}


def apply_link_conflict_result(row: dict, raw: str) -> dict:
    obj = _parse_json_obj(raw)
    stats = {"resolved": 0, "offen": 0}
    accepted = obj.get("accepted_link_id")
    try:
        accepted = int(accepted) if accepted is not None else None
    except Exception:
        accepted = None
    if accepted is None:
        stats["offen"] += 1
        return stats
    try:
        api_post(f"/senses/{row['sense_id']}/links/resolve", {
            "accepted_link_id": accepted,
            "source": f"async-link-conflict:{INFER_MODEL}"[:40],
        })
        stats["resolved"] += 1
    except Exception as e:
        print(f"  link_conflict {row.get('sense_id')}: {e}", file=sys.stderr)
        stats["offen"] += 1
    return stats


# ---------- Collect ----------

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
            # Manche Cloud-Modelle liefern JSON nur in reasoning und leerem content.
            text = str(msg.get("content") or "").strip()
            if not text:
                text = str(msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
            return text
        if "raw" in response:
            return str(response["raw"])
    return str(payload.get("stdout_tail") or "")


def _is_transient_error(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _TRANSIENT_MARKERS)


def _job_error_text(finished: dict, status: str) -> str:
    result = finished.get("result") or {}
    detail = ((finished.get("job") or finished).get("detail") or {})
    summary = detail.get("summary") or {}
    return str(
        result.get("error_reason")
        or summary.get("error_reason")
        or detail.get("outcome")
        or status
    )[:500]


def _prompt_from_payload(kind: str, pl: dict, language: str = "de") -> str:
    prompt = str(pl.get("prompt") or "")
    if prompt:
        return prompt
    if kind == "etym_batch":
        ausschnitte = {
            int(k): v for k, v in (pl.get("ausschnitte") or {}).items()
        }
        prompt, _ = build_etym_prompt(list(pl.get("rows") or []), ausschnitte)
        return prompt
    if kind == "sense_map":
        return (
            PROMPT_SENSE_MAP
            + "Quellbedeutung: "
            + json.dumps({
                "wort": pl.get("word") or "",
                "label": pl.get("label") or "",
                "beschreibung": pl.get("text") or "",
            }, ensure_ascii=False)
            + "\nZielbedeutungen: "
            + json.dumps([
                {"id": i} for i in (pl.get("candidate_ids") or [])
            ], ensure_ascii=False)
        )
    if kind == "link_conflict":
        rows = list(pl.get("rows") or [])
        row = rows[0] if rows else pl
        claims = row.get("claims") or []
        liste = "\n".join(
            f"- id={c.get('id')}: {c.get('claim') or '(leer)'}"
            for c in claims
        )
        return (
            PROMPT_LINK_CONFLICT.format(kind=row.get("kind") or "")
            + f"Wort: {row.get('word')}\n"
            f"Glosse: {row.get('label') or ''}\n"
            f"Beschreibung: {str(row.get('text') or '')[:400]}\n"
            f"Claims:\n{liste}"
        )
    return ""


def retry_transient_tasks(limit: int = 10) -> dict:
    """Tasks mit status=retry erneut bei prozess einreichen (503/Timeout)."""
    retried = []
    failed = []
    for task in list_tasks(status="retry", limit=limit):
        td = _row_dict(task)
        try:
            pl = json.loads(td.get("payload") or "{}")
        except json.JSONDecodeError:
            pl = {}
        kind = td.get("kind") or ""
        job_type = JOB_TYPE_BY_KIND.get(kind)
        prompt = _prompt_from_payload(kind, pl, td.get("language") or "de")
        if not job_type or not prompt:
            update_task(td["id"], status="failed", error="retry_missing_prompt")
            failed.append(td["id"])
            continue
        max_tokens = 4096
        if kind in ("sense_map", "link_conflict"):
            max_tokens = 400
        elif kind in ("sense_review", "translate_batch", "etym_batch"):
            max_tokens = 2500
        try:
            job = submit_infer_job(
                build_chat_body(
                    prompt,
                    temperature=0 if kind != "recheck_batch" else 0.2,
                    max_tokens=max_tokens,
                ),
                job_type=job_type,
                timeout_s=240 if kind == "etym_batch" else 180,
            )
            jid = job.get("id") or (job.get("job") or {}).get("id")
            if not jid:
                update_task(td["id"], status="failed", error="retry_no_job_id")
                failed.append(td["id"])
                continue
            update_task(
                td["id"],
                status="submitted",
                prozess_job_id=str(jid),
                error="",
                payload=json.dumps(pl, ensure_ascii=False),
            )
            retried.append({"task_id": td["id"], "job_id": jid, "kind": kind})
        except Exception as e:
            err = str(e)[:500]
            if _is_transient_error(err):
                update_task(td["id"], error=err)
            else:
                update_task(td["id"], status="failed", error=err)
                failed.append(td["id"])
    return {"retried": len(retried), "jobs": retried, "failed": failed}


def collect_infer_tasks(limit: int = 30) -> dict:
    """Holt submitted Tasks ab, schreibt Ergebnisse, leitet Folgejobs ab.

    Transiente Fehler (503/Timeout): status=retry statt failed — Autonomy
    reicht denselben Auftrag später erneut ein.
    """
    client = pc.ProzessClient()
    terminal_ok = {"completed", "completed_with_errors"}
    terminal_bad = {"failed", "cancelled", "lost"}
    done = []
    failed = []
    pending = []
    retried = []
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
            err = str(e)[:500]
            # Dauerhaft verschwundener Job (404) nicht ewig als submitted halten.
            if "404" in err or "not found" in err.lower():
                update_task(
                    td["id"],
                    status="failed",
                    error=f"job_gone:{err}"[:500],
                )
                failed.append(td["id"])
            else:
                # Polling selbst transient → Task bleibt submitted.
                pending.append({"task_id": td["id"], "error": err[:200]})
            continue
        job = finished.get("job") or finished
        status = job.get("status")
        if status not in terminal_ok | terminal_bad:
            pending.append({"task_id": td["id"], "job_status": status})
            continue
        try:
            pl = json.loads(td.get("payload") or "{}")
        except json.JSONDecodeError:
            pl = {}
        if status in terminal_bad:
            err = _job_error_text(finished, status)
            attempts = int(pl.get("attempts") or 0)
            if _is_transient_error(err) and attempts < MAX_TRANSIENT_ATTEMPTS:
                pl["attempts"] = attempts + 1
                update_task(
                    td["id"],
                    status="retry",
                    prozess_job_id="",
                    error=err,
                    payload=json.dumps(pl, ensure_ascii=False),
                    result=json.dumps(finished, ensure_ascii=False)[:4000],
                )
                retried.append({
                    "task_id": td["id"], "attempts": pl["attempts"],
                    "error": err[:120],
                })
            else:
                update_task(
                    td["id"],
                    status="failed",
                    error=err,
                    result=json.dumps(finished, ensure_ascii=False)[:8000],
                )
                failed.append(td["id"])
            continue
        raw = _content_from_infer_result(finished)
        kind = td.get("kind")
        apply_stats: dict[str, Any] = {}
        if kind == "recheck_batch":
            apply_stats = apply_recheck_result(
                td.get("language") or "de",
                list(pl.get("rows") or []),
                raw,
            )
        elif kind == "sense_review":
            apply_stats = apply_sense_review_result(
                list(pl.get("rows") or []),
                raw,
                source_prefix=str(pl.get("source_prefix") or "async-sense-review"),
            )
        elif kind == "translate_batch":
            apply_stats = apply_translate_result(
                str(pl.get("from") or td.get("language") or "de"),
                str(pl.get("to") or "en"),
                list(pl.get("rows") or []),
                raw,
            )
        elif kind == "sense_map":
            apply_stats = apply_sense_map_result(pl, raw)
        elif kind == "link_conflict":
            rows = list(pl.get("rows") or [])
            apply_stats = apply_link_conflict_result(
                rows[0] if rows else pl, raw,
            )
        elif kind == "etym_batch":
            apply_stats = apply_etym_result(
                td.get("language") or "de", pl, raw,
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
        done.append({
            "task_id": td["id"], "job_id": jid,
            "kind": kind, "apply": apply_stats,
        })
    return {
        "done": done, "failed": failed,
        "still_waiting": pending, "marked_retry": retried,
    }


# ---------- Local passes ----------

def run_local_example_reuse(language: str, limit: int = 20) -> dict:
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


def run_local_evidence(language: str, limit: int = 20) -> dict:
    rows = api_get(
        "/senses/evidence-queue?" + urllib.parse.urlencode({
            "language": language, "limit": limit,
        })
    ).get("rows", [])
    return evidence_process_rows(rows, mark_recheck=True)


# ---------- Dispatch orchestration ----------

def dispatch_all(
    language: str = "de",
    *,
    max_inflight: int = 4,
    batch_size: int = 4,
    limit: int = 8,
    translate_pairs: list[tuple[str, str]] | None = None,
) -> dict:
    """Füllt freie Inflight-Slots mit mehreren Fach-Queues (ohne Warten)."""
    pairs = translate_pairs or parse_translate_pairs()
    total = count_inflight()
    free = max(0, max_inflight - total)
    report: dict[str, Any] = {
        "inflight_before": total,
        "slots": free,
        "kinds": {},
    }
    if free <= 0:
        report["reason"] = "inflight_cap"
        return report

    # Priorität: Review → Recheck → Translate → Etym → Link-Konflikt
    plan: list[tuple[str, Callable[[], dict], int]] = [
        ("sense_review", lambda: dispatch_sense_review(
            language, limit=limit, batch_size=min(batch_size, 5),
            max_inflight=min(2, free),
        ), 2),
        ("recheck_batch", lambda: dispatch_recheck(
            language, limit=limit, batch_size=batch_size,
            max_inflight=min(2, free),
        ), 2),
    ]
    for frm, to in pairs:
        plan.append((
            f"translate:{frm}->{to}",
            lambda f=frm, t=to: dispatch_translate(
                f, t, limit=limit, batch_size=min(batch_size, 5),
                max_inflight=min(2, free),
            ),
            1,
        ))
        plan.append((
            f"translate_conflict:{frm}->{to}",
            lambda f=frm, t=to: dispatch_translation_conflicts(
                f, t, limit=limit, max_inflight=min(2, free),
            ),
            1,
        ))
    plan.append((
        "etym_batch",
        lambda: dispatch_etym(
            language, limit=min(limit, 6), batch_size=min(batch_size, 3),
            max_inflight=min(1, free),
        ),
        1,
    ))
    plan.append((
        "link_conflict",
        lambda: dispatch_link_conflict(
            language, limit=limit, max_inflight=min(1, free),
        ),
        1,
    ))

    for name, fn, _cap in plan:
        free = max(0, max_inflight - count_inflight())
        if free <= 0:
            break
        out = fn()
        report["kinds"][name] = out
    report["inflight_after"] = count_inflight()
    report["dispatched_total"] = sum(
        int((v or {}).get("dispatched") or 0)
        for v in report["kinds"].values()
    )
    return report


def autonomy_tick(
    language: str = "de",
    *,
    dispatch_limit: int = 8,
    batch_size: int = 4,
    max_inflight: int = 4,
    local_example_limit: int = 15,
    local_evidence_limit: int = 15,
) -> dict:
    """collect → Retry (503) → lokale Passes → multi-kind dispatch."""
    collected = collect_infer_tasks()
    retried = retry_transient_tasks()
    local = {
        "example_reuse": run_local_example_reuse(
            language, limit=local_example_limit,
        ),
        "evidence": run_local_evidence(
            language, limit=local_evidence_limit,
        ),
        "scrub_corrupt_translations": scrub_corrupt_async_translations(
            limit=40,
        ),
    }
    dispatched = dispatch_all(
        language,
        max_inflight=max_inflight,
        batch_size=batch_size,
        limit=dispatch_limit,
    )
    return {
        "language": language,
        "collected": collected,
        "retried": retried,
        "local": local,
        "dispatched": dispatched,
        "inflight": count_inflight(),
    }


def autonomy_loop(
    language: str = "de",
    *,
    sleep_s: float = 30.0,
    rounds: int = 0,
    **tick_kw: Any,
) -> None:
    n = 0
    while True:
        n += 1
        try:
            report = autonomy_tick(language, **tick_kw)
            # Bei vielen transienten Retries etwas länger pausieren.
            marked = len((report.get("collected") or {}).get("marked_retry") or [])
            pause = sleep_s * (1.5 if marked >= 2 else 1.0)
            print(json.dumps({"round": n, **report}, ensure_ascii=False), flush=True)
        except Exception as e:
            # Transiente API-/Netzfehler (z. B. Dienstneustart) nicht den Loop beenden.
            pause = sleep_s
            print(json.dumps({
                "round": n, "error": str(e)[:500], "retry_in_s": pause,
            }, ensure_ascii=False), flush=True)
        if rounds and n >= rounds:
            break
        time.sleep(pause)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_d = sub.add_parser("dispatch-recheck", help="Recheck-Batches einreichen")
    p_d.add_argument("--language", default="de")
    p_d.add_argument("--limit", type=int, default=8)
    p_d.add_argument("--batch-size", type=int, default=4)
    p_d.add_argument("--max-inflight", type=int, default=3)

    p_dr = sub.add_parser("dispatch-review", help="Sense-Review-Batches einreichen")
    p_dr.add_argument("--language", default="de")
    p_dr.add_argument("--limit", type=int, default=10)
    p_dr.add_argument("--batch-size", type=int, default=5)
    p_dr.add_argument("--max-inflight", type=int, default=2)

    p_dt = sub.add_parser("dispatch-translate", help="Übersetzungs-Batches einreichen")
    p_dt.add_argument("--from", dest="frm", default="de")
    p_dt.add_argument("--to", default="en")
    p_dt.add_argument("--limit", type=int, default=10)
    p_dt.add_argument("--batch-size", type=int, default=5)
    p_dt.add_argument("--max-inflight", type=int, default=2)

    p_da = sub.add_parser("dispatch-all", help="Alle Queues (Slots füllen)")
    p_da.add_argument("--language", default="de")
    p_da.add_argument("--limit", type=int, default=8)
    p_da.add_argument("--batch-size", type=int, default=4)
    p_da.add_argument("--max-inflight", type=int, default=4)

    p_de = sub.add_parser("dispatch-etym", help="Etym-Batches (Wiki lokal + Infer)")
    p_de.add_argument("--language", default="de")
    p_de.add_argument("--limit", type=int, default=8)
    p_de.add_argument("--batch-size", type=int, default=3)
    p_de.add_argument("--max-inflight", type=int, default=1)

    p_c = sub.add_parser("collect", help="Fertige Infer-Jobs abholen und anwenden")
    p_c.add_argument("--limit", type=int, default=30)

    p_t = sub.add_parser("tick", help="Ein Autonomy-Tick")
    p_t.add_argument("--language", default="de")
    p_t.add_argument("--limit", type=int, default=8)
    p_t.add_argument("--batch-size", type=int, default=4)
    p_t.add_argument("--max-inflight", type=int, default=4)
    p_t.add_argument("--example-limit", type=int, default=15)
    p_t.add_argument("--evidence-limit", type=int, default=15)

    p_l = sub.add_parser("loop", help="Dauerbetrieb-Ticks")
    p_l.add_argument("--language", default="de")
    p_l.add_argument("--sleep-s", type=float, default=30.0)
    p_l.add_argument("--rounds", type=int, default=0, help="0=endlos")
    p_l.add_argument("--limit", type=int, default=8)
    p_l.add_argument("--batch-size", type=int, default=4)
    p_l.add_argument("--max-inflight", type=int, default=4)
    p_l.add_argument("--example-limit", type=int, default=15)
    p_l.add_argument("--evidence-limit", type=int, default=15)

    sub.add_parser("status", help="infer_tasks Status zählen")

    p_scrub = sub.add_parser(
        "scrub-corrupt-translations",
        help="Korrupte async-Translate-Probe-Links entfernen und neu prüfbar machen",
    )
    p_scrub.add_argument("--limit", type=int, default=40)

    args = ap.parse_args(argv)

    if args.cmd == "dispatch-recheck":
        print(json.dumps(dispatch_recheck(
            args.language, limit=args.limit, batch_size=args.batch_size,
            max_inflight=args.max_inflight,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "dispatch-review":
        print(json.dumps(dispatch_sense_review(
            args.language, limit=args.limit, batch_size=args.batch_size,
            max_inflight=args.max_inflight,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "dispatch-translate":
        print(json.dumps(dispatch_translate(
            args.frm, args.to, limit=args.limit, batch_size=args.batch_size,
            max_inflight=args.max_inflight,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "dispatch-all":
        print(json.dumps(dispatch_all(
            args.language, max_inflight=args.max_inflight,
            batch_size=args.batch_size, limit=args.limit,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "dispatch-etym":
        print(json.dumps(dispatch_etym(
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
            local_evidence_limit=args.evidence_limit,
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
            local_evidence_limit=args.evidence_limit,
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
    if args.cmd == "scrub-corrupt-translations":
        print(json.dumps(
            scrub_corrupt_async_translations(limit=args.limit),
            ensure_ascii=False, indent=2,
        ))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
