# -*- coding: utf-8 -*-
"""Beispiel-Wiederverwendung aus der Example-Queue.

Zieht geprüfte Bedeutungen ohne eigene Beispiele und übernimmt vorhandene
Eintragsbeispiele über /senses/{id}/examples/reuse-entry. Keine neuen
Beispieltexte — nur Bestandsweiterverarbeitung.
"""
import argparse
import urllib.parse

from harvester import api_get, api_post


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language", required=True)
    ap.add_argument("--limit", type=int, default=100)
    args = ap.parse_args()
    rows = api_get(
        "/senses/example-queue?" + urllib.parse.urlencode({
            "language": args.language, "limit": args.limit,
        })
    ).get("rows", [])
    print(f"{args.language}: example-queue {len(rows)}", flush=True)
    stats = {"reused": 0, "ohne_bestand": 0, "fehler": 0}
    for row in rows:
        if int(row.get("reusable_entry_example_count") or 0) <= 0:
            stats["ohne_bestand"] += 1
            continue
        try:
            result = api_post(
                f"/senses/{row['sense_id']}/examples/reuse-entry", {}
            )
            copied = int(result.get("copied") or 0)
            if copied:
                stats["reused"] += 1
            else:
                stats["ohne_bestand"] += 1
        except Exception:
            stats["fehler"] += 1
    print(f"{args.language}: example-reuse fertig: {stats}")


if __name__ == "__main__":
    main()
