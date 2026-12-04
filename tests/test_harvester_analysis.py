"""Lexem-Analyse trennt Schreibweise und Lemma; Queue-Anschlüsse."""
from __future__ import annotations

import harvester as H


def test_parse_analysis_trennt_lemma_von_schreibweise():
    raw = """{
      "Häuser": {"lemma": "Haus", "wortart": "Substantiv",
                 "definition": "Substantiv: Wohngebäude im Plural"},
      "ging": {"lemma": "gehen", "wortart": "Verb",
               "definition": "Verb: Präteritum von gehen"}
    }"""
    out = H.parse_analysis(raw)
    assert out["Häuser"]["lemma"] == "Haus"
    assert out["Häuser"]["wortart"] == "Substantiv"
    assert "Wohngebäude" in out["Häuser"]["definition"]
    assert out["ging"]["lemma"] == "gehen"


def test_parse_analysis_fallback_bei_reiner_definition():
    out = H.parse_analysis('{"Apfel": "Substantiv: Frucht"}')
    assert out["Apfel"]["lemma"] == "Apfel"
    assert out["Apfel"]["definition"] == "Substantiv: Frucht"


def test_parse_definitions_akzeptiert_analyse_objekte():
    out = H.parse_definitions(
        '{"X": {"definition": "Substantiv: Test", "lemma": "X"}}'
    )
    assert out["X"] == "Substantiv: Test"


def test_analyze_batch_sendet_lemma_nicht_als_schreibweise(monkeypatch):
    posts = []

    monkeypatch.setattr(
        H,
        "chat",
        lambda *_a, **_k: (
            '{"Häuser":{"lemma":"Haus","wortart":"Substantiv",'
            '"definition":"Substantiv: Gebäude"}}'
        ),
    )
    monkeypatch.setattr(
        H, "api_post", lambda path, payload: posts.append((path, payload))
    )
    n = H._analyze_batch(
        [{"word": "Häuser", "form_id": 9, "language": "de"}],
        "deutsche",
        0.2,
    )
    assert n == 1
    assert posts[0][0] == "/lexemes/analyze"
    assert posts[0][1]["form_id"] == 9
    assert posts[0][1]["lemma"] == "Haus"
    assert posts[0][1]["word_class"] == "Substantiv"


def test_example_reuse_nutzt_nur_bestandsbeispiele(monkeypatch):
    import example_reuse as ER

    calls = []

    def fake_get(path):
        assert "example-queue" in path
        return {
            "rows": [
                {"sense_id": 1, "reusable_entry_example_count": 2},
                {"sense_id": 2, "reusable_entry_example_count": 0},
            ]
        }

    def fake_post(path, payload):
        calls.append(path)
        return {"copied": 2}

    monkeypatch.setattr(ER, "api_get", fake_get)
    monkeypatch.setattr(ER, "api_post", fake_post)
    monkeypatch.setattr(
        "sys.argv",
        ["example_reuse.py", "--language", "de", "--limit", "10"],
    )
    ER.main()
    assert calls == ["/senses/1/examples/reuse-entry"]
