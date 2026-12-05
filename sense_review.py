# -*- coding: utf-8 -*-
"""Vorläufige Bedeutungen regulär sprachlich prüfen und korrigieren."""
import argparse
import json
import os
import re
import time

from harvester import api_get, api_patch, post_chat_completions


PROMPT = (
    "Prüfe vorläufige Wörterbuchbedeutungen sprachwissenschaftlich. "
    "Erfundene, bloß aus der Schreibweise abgeleitete oder nicht belastbar "
    "belegte Bedeutungen sind valid=false. Korrigiere bei valid=true Glosse, "
    "Wortart und eine präzise Beschreibung in der Sprache des Worts. "
    "Keine Platzhalter, keine Auslassungspunkte. "
    "Antworte NUR als JSON-Objekt mit den Nummern als Schlüsseln, z.B. "
    '{"1":{"valid":true,"label":"Glosse","wortart":"Substantiv",'
    '"beschreibung":"präzise Definition"},"2":{"valid":false}}.\n\n'
)


def _is_ellipsis_placeholder(value: str | None) -> bool:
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
    return not (value or "").strip() or _is_ellipsis_placeholder(value)


def pruefen(model: str, rows: list[dict]) -> dict:
    zeilen = "\n".join(
        f"{i + 1}. {r['word']} — {r['label']}: {r.get('text') or ''}"
        for i, r in enumerate(rows))
    body = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT + zeilen}],
        "max_tokens": 1200,
        "temperature": 0,
    }
    try:
        result = post_chat_completions(
            body, int(os.environ.get("MODEL_TIMEOUT", "240")))
        text = result["choices"][0]["message"].get("content") or ""
        match = re.search(r"\{.*\}", text, re.S)
        raw = json.loads(match.group(0)) if match else {}
    except Exception:
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _review_rows(model: str, rows: list[dict], batch: int, delay: float,
                 source_prefix: str) -> dict:
    stats = {"reviewed": 0, "rejected": 0, "offen": 0}
    if not rows:
        return stats
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        results = pruefen(model, chunk)
        for index, row in enumerate(chunk, 1):
            result = results.get(str(index))
            if not result or not isinstance(result.get("valid"), bool):
                stats["offen"] += 1
                continue
            valid = result["valid"]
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
            if valid and (
                _is_placeholder_text(label)
                or _is_placeholder_text(word_class)
                or _is_ellipsis_placeholder(description)
                or not description.strip()
            ):
                stats["offen"] += 1
                continue
            api_patch(f"/senses/{row['sense_id']}/review", {
                "valid": valid,
                "label": label,
                "word_class": word_class,
                "description": description,
                "source": f"{source_prefix}:{model}"[:40],
            })
            stats["reviewed" if valid else "rejected"] += 1
        print(f"{min(start + batch, len(rows))}/{len(rows)}: {stats}",
              flush=True)
        time.sleep(delay)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language", required=True)
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--batch", type=int, default=5)
    ap.add_argument("--delay", type=float, default=0.5)
    ap.add_argument("--model", default=os.environ.get(
        "MODEL_NAME", "mistral-large-4:cloud"))
    ap.add_argument(
        "--queues",
        default="review,translation-review",
        help="Komma-Liste: review,translation-review",
    )
    args = ap.parse_args()
    queues = {q.strip() for q in args.queues.split(",") if q.strip()}
    total = {"reviewed": 0, "rejected": 0, "offen": 0}

    if "review" in queues:
        rows = api_get(
            f"/senses/review-queue?language={args.language}&limit={args.limit}"
        ).get("rows", [])
        print(f"{args.language}: review-queue {len(rows)}", flush=True)
        stats = _review_rows(
            args.model, rows, args.batch, args.delay, "sense-review")
        for k, v in stats.items():
            total[k] += v

    if "translation-review" in queues:
        rows = api_get(
            "/senses/translation-review-queue?"
            f"language={args.language}&limit={args.limit}"
        ).get("rows", [])
        # Felder an das Review-Prompt anpassen.
        for row in rows:
            row.setdefault("text", row.get("definition") or "")
            hints = row.get("source_hints") or []
            if hints and not row.get("text"):
                row["text"] = (
                    f"Übersetzungsträger; Quellen: "
                    + ", ".join(
                        f"{h.get('language')}:{h.get('word')}" for h in hints[:3]
                    )
                )
        print(f"{args.language}: translation-review-queue {len(rows)}",
              flush=True)
        stats = _review_rows(
            args.model, rows, args.batch, args.delay, "translation-review")
        for k, v in stats.items():
            total[k] += v

    if not any(total.values()):
        print(f"{args.language}: keine vorläufigen Bedeutungen zu prüfen")
        return
    print(f"{args.language}: Bedeutungsprüfung fertig: {total}")


if __name__ == "__main__":
    main()
