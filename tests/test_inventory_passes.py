"""Produktionspässe für Evidence-, Link-Conflict- und Split-Queues."""
from __future__ import annotations

import evidence_pass as EP
import link_conflict_pass as LCP
import split_candidate_pass as SCP


def test_evidence_pass_reused_bilder_und_beispiele(monkeypatch):
    posts = []

    def fake_post(path, payload):
        posts.append((path, payload))
        if path.endswith("/images/reuse"):
            return {"copied": 1}
        if path.endswith("/examples/reuse-entry"):
            return {"copied": 2}
        return {"ok": True}

    monkeypatch.setattr(EP, "api_post", fake_post)
    stats = EP.process_rows([
        {
            "sense_id": 11,
            "entry_id": 3,
            "evidence_signals": {"band": "weak", "has_link_conflict": False},
        }
    ])
    assert stats["bilder_reuse"] == 1
    assert stats["beispiele_reuse"] == 1
    assert stats["recheck"] == 0
    assert any(p.endswith("/images/reuse") for p, _ in posts)


def test_evidence_pass_markiert_recheck_ohne_reuse(monkeypatch):
    posts = []

    def fake_post(path, payload):
        posts.append((path, payload))
        if "reuse" in path:
            raise RuntimeError("kein bestand")
        return {"ok": True}

    monkeypatch.setattr(EP, "api_post", fake_post)
    stats = EP.process_rows([
        {
            "sense_id": 12,
            "entry_id": 4,
            "evidence_signals": {"band": "weak", "has_link_conflict": False},
        }
    ])
    assert stats["recheck"] == 1
    assert posts[-1][0] == "/entries/4/recheck"


def test_evidence_pass_laesst_link_konflikte_liegen():
    stats = EP.process_rows([
        {
            "sense_id": 1,
            "entry_id": 1,
            "evidence_signals": {"band": "partial", "has_link_conflict": True},
        }
    ])
    assert stats["konflikt_offen"] == 1


def test_link_conflict_pass_loest_dwds_auf(monkeypatch):
    monkeypatch.setattr(LCP, "_choose_claim", lambda model, row: 99)
    posts = []
    monkeypatch.setattr(
        LCP, "api_post", lambda path, payload: posts.append((path, payload))
    )
    stats = LCP.process_rows(
        [{
            "sense_id": 5,
            "kind": "dwds",
            "word": "Bank",
            "claims": [
                {"id": 98, "claim": "A"},
                {"id": 99, "claim": "B"},
            ],
        }],
        model="test",
        delay=0,
        skip_kinds={"etymologie"},
    )
    assert stats["geloest"] == 1
    assert posts[0][0] == "/senses/5/links/resolve"
    assert posts[0][1]["accepted_link_id"] == 99
    assert posts[0][1]["kind"] == "dwds"


def test_link_conflict_pass_ueberspringt_etymologie(monkeypatch):
    monkeypatch.setattr(LCP, "_choose_claim", lambda *_a, **_k: 1)
    monkeypatch.setattr(LCP, "api_post", lambda *_a, **_k: None)
    stats = LCP.process_rows(
        [{
            "sense_id": 5,
            "kind": "etymologie",
            "claims": [{"id": 1}, {"id": 2}],
        }],
        model="test",
        delay=0,
        skip_kinds={"etymologie"},
    )
    assert stats["uebersprungen"] == 1
    assert stats["geloest"] == 0


def test_split_candidate_pass_splittet_teilmenge(monkeypatch):
    monkeypatch.setattr(
        SCP,
        "_decide_split",
        lambda model, row: {
            "split": True,
            "lemma": "Bank2",
            "sense_ids": [20],
            "form_ids": [],
            "reason": "Homograph",
        },
    )
    posts = []
    monkeypatch.setattr(
        SCP, "api_post", lambda path, payload: posts.append((path, payload))
    )
    stats = SCP.process_rows(
        [{
            "entry_id": 7,
            "already_split": False,
            "lemma": "Bank",
            "word": "Bank",
            "senses": [
                {"sense_id": 10, "label": "Sitz"},
                {"sense_id": 20, "label": "Geld"},
            ],
            "forms": [{"form_id": 1, "word": "Bank"}],
        }],
        model="test",
        delay=0,
        apply_split=True,
    )
    assert stats["split"] == 1
    assert posts[0][0] == "/entries/7/split"
    assert posts[0][1]["sense_ids"] == [20]


def test_split_candidate_pass_lehnt_vollstaendige_sinn_raeumung_ab(monkeypatch):
    monkeypatch.setattr(
        SCP,
        "_decide_split",
        lambda model, row: {
            "split": True,
            "sense_ids": [10, 20],
            "form_ids": [],
        },
    )
    monkeypatch.setattr(SCP, "api_post", lambda *_a, **_k: None)
    stats = SCP.process_rows(
        [{
            "entry_id": 7,
            "already_split": False,
            "senses": [
                {"sense_id": 10, "label": "a"},
                {"sense_id": 20, "label": "b"},
            ],
            "forms": [],
        }],
        model="test",
        delay=0,
        apply_split=True,
    )
    assert stats["offen"] == 1
    assert stats["split"] == 0
