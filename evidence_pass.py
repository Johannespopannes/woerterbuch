# -*- coding: utf-8 -*-
"""Evidence-Queue abarbeiten: vorhandene Belege nutzen, Lücken nachziehen.

Liest /senses/evidence-queue und:
  1. übernimmt Schwester-/Eintragsbilder bzw. Eintragsbeispiele, wenn vorhanden
  2. markiert sonst schwache Lexeme erneut zur Prüfung (/entries/{id}/recheck)

Keine neuen Fachinhalte — nur Bestandsweiterverarbeitung.
"""
from __future__ import annotations

import argparse
import urllib.parse

from harvester import api_get, api_post


def _reuse_images(sense_id: int) -> int:
    try:
        result = api_post(f"/senses/{sense_id}/images/reuse", {})
        return int(result.get("copied") or 0)
    except Exception:
        return 0


def _reuse_examples(sense_id: int) -> int:
    try:
        result = api_post(f"/senses/{sense_id}/examples/reuse-entry", {})
        return int(result.get("copied") or 0)
    except Exception:
        return 0


def process_rows(rows: list[dict], *, mark_recheck: bool = True) -> dict:
    stats = {
        "gesehen": 0,
        "bilder_reuse": 0,
        "beispiele_reuse": 0,
        "recheck": 0,
        "konflikt_offen": 0,
        "ohne_handlung": 0,
        "fehler": 0,
    }
    for row in rows:
        stats["gesehen"] += 1
        sense_id = row.get("sense_id")
        entry_id = row.get("entry_id")
        signals = row.get("evidence_signals") or {}
        acted = False
        try:
            if signals.get("has_link_conflict"):
                # Link-Konflikte bearbeitet link_conflict_pass.py
                stats["konflikt_offen"] += 1
                continue
            copied_img = _reuse_images(int(sense_id))
            if copied_img:
                stats["bilder_reuse"] += 1
                acted = True
            copied_ex = _reuse_examples(int(sense_id))
            if copied_ex:
                stats["beispiele_reuse"] += 1
                acted = True
            if (
                not acted
                and mark_recheck
                and entry_id is not None
                and signals.get("band") in ("weak", "partial")
            ):
                api_post(
                    f"/entries/{entry_id}/recheck",
                    {
                        "reason": "evidence-pass: schwache Beleglage",
                        "source": "evidence-pass",
                    },
                )
                stats["recheck"] += 1
                acted = True
            if not acted:
                stats["ohne_handlung"] += 1
        except Exception:
            stats["fehler"] += 1
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language", required=True)
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument(
        "--conflicts-only",
        action="store_true",
        help="Nur Einträge mit offenen Link-Konflikten listen (keine Auto-Aktion)",
    )
    ap.add_argument(
        "--no-recheck",
        action="store_true",
        help="Keine Recheck-Markierung bei schwacher Beleglage",
    )
    args = ap.parse_args()
    params = {
        "language": args.language,
        "limit": args.limit,
    }
    if args.conflicts_only:
        params["conflicts_only"] = "true"
    rows = api_get(
        "/senses/evidence-queue?" + urllib.parse.urlencode(params)
    ).get("rows", [])
    print(f"{args.language}: evidence-queue {len(rows)}", flush=True)
    if args.conflicts_only:
        print(
            f"{args.language}: evidence-pass (conflicts-only) "
            f"— {len(rows)} Konfliktfälle, keine Auto-Aktion"
        )
        return
    stats = process_rows(rows, mark_recheck=not args.no_recheck)
    print(f"{args.language}: evidence-pass fertig: {stats}")


if __name__ == "__main__":
    main()
