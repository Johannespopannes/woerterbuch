# -*- coding: utf-8 -*-
"""Link-Conflict-Queue: konkurrierende Belegclaims nicht-destruktiv auflösen.

Liest /senses/link-conflict-queue und wählt per Modell einen akzeptierten
Claim; Verlierer bleiben als *-alt erhalten (/senses/{id}/links/resolve).

Standard: alle Familien außer etymologie (die bearbeitet sense_etym.py).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse

from harvester import api_get, api_post, post_chat_completions


def _choose_claim(model: str, row: dict) -> int | None:
    claims = row.get("claims") or []
    if len(claims) < 2:
        return None
    liste = "\n".join(
        f"- id={c.get('id')}: {c.get('claim') or '(leer)'} "
        f"[{c.get('source') or ''}] {c.get('url') or ''}"
        for c in claims
    )
    prompt = (
        "Wähle genau einen Belegclaim der Familie "
        f"{row.get('kind')}, der zur Bedeutung passt. "
        "Antworte NUR JSON "
        '{"accepted_link_id":ZAHL} oder {"accepted_link_id":null}.\n'
        f"Wort: {row.get('word')}\n"
        f"Glosse: {row.get('label') or ''}\n"
        f"Beschreibung: {str(row.get('text') or '')[:400]}\n"
        f"Claims:\n{liste}"
    )
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 200,
        "temperature": 0,
    }
    r = post_chat_completions(
        body, int(os.environ.get("MODEL_TIMEOUT", "180"))
    )
    out = r["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", out, re.S)
    data = json.loads(m.group(0)) if m else {}
    accepted = data.get("accepted_link_id")
    return int(accepted) if accepted is not None else None


def process_rows(
    rows: list[dict],
    *,
    model: str,
    delay: float,
    skip_kinds: set[str],
) -> dict:
    stats = {
        "gesehen": 0,
        "uebersprungen": 0,
        "geloest": 0,
        "offen": 0,
        "fehler": 0,
    }
    for row in rows:
        stats["gesehen"] += 1
        kind = str(row.get("kind") or "").lower()
        if kind in skip_kinds:
            stats["uebersprungen"] += 1
            continue
        claims = row.get("claims") or []
        if len(claims) < 2:
            stats["uebersprungen"] += 1
            continue
        try:
            accepted = _choose_claim(model, row)
            if accepted is None:
                stats["offen"] += 1
                continue
            api_post(
                f"/senses/{row['sense_id']}/links/resolve",
                {
                    "kind": kind,
                    "accepted_link_id": accepted,
                    "note": "link-conflict-pass",
                    "source": "link-resolve",
                },
            )
            stats["geloest"] += 1
        except Exception:
            stats["fehler"] += 1
        time.sleep(delay)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language", required=True)
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument(
        "--kind",
        default="",
        help="Optionale Belegfamilie (leer = alle außer Skip-Liste)",
    )
    ap.add_argument(
        "--include-etymologie",
        action="store_true",
        help="Auch etymologie auflösen (sonst von sense_etym.py)",
    )
    ap.add_argument("--delay", type=float, default=0.4)
    ap.add_argument(
        "--model",
        default=os.environ.get("MODEL_NAME", "mistral-large-4:cloud"),
    )
    args = ap.parse_args()
    params: dict = {"language": args.language, "limit": args.limit}
    if args.kind.strip():
        params["kind"] = args.kind.strip().lower()
    rows = api_get(
        "/senses/link-conflict-queue?" + urllib.parse.urlencode(params)
    ).get("rows", [])
    skip = set() if args.include_etymologie else {"etymologie"}
    print(
        f"{args.language}: link-conflict-queue {len(rows)} "
        f"(skip={sorted(skip) or '-'})",
        flush=True,
    )
    stats = process_rows(
        rows, model=args.model, delay=args.delay, skip_kinds=skip
    )
    print(f"{args.language}: link-conflict-pass fertig: {stats}")


if __name__ == "__main__":
    main()
