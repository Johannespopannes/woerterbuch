# -*- coding: utf-8 -*-
"""Split-Kandidaten-Queue: Homographen vorsichtig auslagern.

Liest /lexemes/split-candidate-queue. Nur wenn das Modell klar getrennte
Lexeme und eine nicht-leere Teilmenge von Sinnen nennt, wird
POST /entries/{id}/split aufgerufen. Sonst nur Recheck-Markierung.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse

from harvester import api_get, api_post, post_chat_completions


def _decide_split(model: str, row: dict) -> dict | None:
    senses = row.get("senses") or []
    forms = row.get("forms") or []
    if len(senses) < 2:
        return None
    prompt = (
        "Prüfe, ob ein Lexem mehrere unabhängige Wörter (Homographe) "
        "vermischt. Polysemie desselben Lexems ist KEIN Split. "
        "Antworte NUR JSON: "
        '{"split":false} oder '
        '{"split":true,"lemma":"...","sense_ids":[...],'
        '"form_ids":[...],"reason":"..."}. '
        "sense_ids müssen eine echte Teilmenge sein (mindestens einer "
        "bleibt am Ausgangslexem). form_ids optional.\n"
        f"Wort/Lemma: {row.get('word')} / {row.get('lemma')}\n"
        f"Sinne: {json.dumps(senses, ensure_ascii=False)}\n"
        f"Formen: {json.dumps(forms, ensure_ascii=False)}"
    )
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 400,
        "temperature": 0,
    }
    r = post_chat_completions(
        body, int(os.environ.get("MODEL_TIMEOUT", "240"))
    )
    out = r["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        return None
    data = json.loads(m.group(0))
    return data if isinstance(data, dict) else None


def process_rows(
    rows: list[dict],
    *,
    model: str,
    delay: float,
    apply_split: bool,
) -> dict:
    stats = {
        "gesehen": 0,
        "bereits_gesplittet": 0,
        "split": 0,
        "recheck": 0,
        "offen": 0,
        "fehler": 0,
    }
    for row in rows:
        stats["gesehen"] += 1
        entry_id = row.get("entry_id")
        if row.get("already_split"):
            stats["bereits_gesplittet"] += 1
            continue
        senses = row.get("senses") or []
        if len(senses) < 2:
            stats["offen"] += 1
            continue
        try:
            decision = _decide_split(model, row)
            if not decision:
                stats["offen"] += 1
                continue
            if not decision.get("split"):
                api_post(
                    f"/entries/{entry_id}/recheck",
                    {
                        "reason": "split-candidate: polysem, kein Split",
                        "source": "split-candidate-pass",
                    },
                )
                stats["recheck"] += 1
                time.sleep(delay)
                continue
            sense_ids = sorted({
                int(x) for x in (decision.get("sense_ids") or [])
            })
            all_sense_ids = {int(s["sense_id"]) for s in senses}
            move_senses = set(sense_ids)
            if (
                not move_senses
                or not move_senses.issubset(all_sense_ids)
                or move_senses == all_sense_ids
            ):
                stats["offen"] += 1
                continue
            form_ids = sorted({
                int(x) for x in (decision.get("form_ids") or [])
            })
            known_forms = {int(f["form_id"]) for f in (row.get("forms") or [])}
            form_ids = [fid for fid in form_ids if fid in known_forms]
            # Mindestens eine Form muss am Ausgang bleiben, falls Formen
            # mitwandern sollen.
            if form_ids and known_forms and set(form_ids) == known_forms:
                stats["offen"] += 1
                continue
            if not apply_split:
                api_post(
                    f"/entries/{entry_id}/recheck",
                    {
                        "reason": "split-candidate: Split vorgeschlagen",
                        "source": "split-candidate-pass",
                    },
                )
                stats["recheck"] += 1
                time.sleep(delay)
                continue
            payload = {
                "sense_ids": sense_ids,
                "form_ids": form_ids,
                "lemma": str(
                    decision.get("lemma") or row.get("lemma") or row.get("word")
                    or ""
                ).strip(),
                "reason": str(decision.get("reason") or "Homograph trennen")[
                    :300
                ],
                "source": "split-candidate-pass",
                "asset_mode": "related",
            }
            api_post(f"/entries/{entry_id}/split", payload)
            stats["split"] += 1
        except Exception:
            stats["fehler"] += 1
        time.sleep(delay)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language", required=True)
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--delay", type=float, default=0.5)
    ap.add_argument(
        "--model",
        default=os.environ.get("MODEL_NAME", "mistral-large-4:cloud"),
    )
    ap.add_argument(
        "--dry-recheck-only",
        action="store_true",
        help="Nie splitten, nur Recheck setzen (sichere Variante)",
    )
    args = ap.parse_args()
    rows = api_get(
        "/lexemes/split-candidate-queue?" + urllib.parse.urlencode({
            "language": args.language, "limit": args.limit,
        })
    ).get("rows", [])
    # Noch nicht gesplittete Kandidaten bevorzugen.
    rows = [r for r in rows if not r.get("already_split")]
    print(f"{args.language}: split-candidate-queue {len(rows)}", flush=True)
    stats = process_rows(
        rows,
        model=args.model,
        delay=args.delay,
        apply_split=not args.dry_recheck_only,
    )
    print(f"{args.language}: split-candidate-pass fertig: {stats}")


if __name__ == "__main__":
    main()
