"""Der alte lokale Router bleibt nur als stillgelegter Kompatibilitätspfad."""
from __future__ import annotations

import json
from pathlib import Path

import llm_router as router

BASE = Path(__file__).resolve().parent.parent


def test_katalog_parst():
    cfg = json.loads((BASE / "llm_models.json").read_text(encoding="utf-8"))
    assert cfg["models"], "Katalog leer"
    assert Path(cfg["llama_server"]).exists(), "llama-server.exe fehlt"


def test_katalog_ids_und_ports_eindeutig():
    cfg = json.loads((BASE / "llm_models.json").read_text(encoding="utf-8"))
    ids = [m["id"] for m in cfg["models"]]
    ports = [m.get("port") for m in cfg["models"] if m.get("port")]
    assert len(ids) == len(set(ids)), "doppelte Modell-IDs"
    assert len(ports) == len(set(ports)), "doppelte Ports"


def test_router_ist_stillgelegt():
    assert "stillgelegt" in router.DEPRECATION_MESSAGE


def test_router_main_beendet_mit_hinweis(capsys):
    try:
        router.main()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("router.main() muss mit SystemExit abbrechen")
    captured = capsys.readouterr()
    assert "ModelHub" in captured.err


def test_freier_ram_bytes_liefert_int():
    frei = router.freier_ram_bytes()
    assert isinstance(frei, int)
    assert frei >= 0
