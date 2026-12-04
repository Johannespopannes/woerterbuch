"""Tests fuer das generische Wortdaten-Bundle (/wortdaten) und die
explizite Ziel-Bedeutung bei Übersetzungsverbindungen."""
import os
import tempfile
from pathlib import Path

os.environ["RATE_WRITE_PER_MIN"] = "10000"
os.environ["RATE_WRITE_KEYED_PER_MIN"] = "10000"
os.environ["RATE_VOTE_PER_MIN"] = "10000"
os.environ["API_KEY"] = "test-key-wortdaten"

import app.db as db
from app.main import app, API_KEY

from fastapi.testclient import TestClient

_tmp = tempfile.TemporaryDirectory()
db.DB_PATH = Path(_tmp.name) / "test.db"

client = TestClient(app)
KEY = {"X-API-Key": API_KEY} if API_KEY else {}


def _eintrag(word, lang="de"):
    r = client.post("/entries", json={"word": word, "language": lang},
                    headers=KEY)
    if r.status_code == 201:
        return r.json()["id"]
    assert r.status_code == 409, r.text
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT r.lexeme_id AS id FROM word_forms w"
            " JOIN readings r ON r.form_id = w.id"
            " WHERE w.word = ? AND w.language = ?"
            " ORDER BY r.id LIMIT 1",
            (word, lang),
        ).fetchone()
        assert row is not None
        return row["id"]
    finally:
        conn.close()


def test_wortdaten_bundle_struktur():
    eid = _eintrag("bundletest", "de")
    sid = client.post(f"/entries/{eid}/senses",
                      json={"label": "Prüfung", "word_class": "Substantiv"},
                      headers=KEY).json()["sense_id"]
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Testbeschreibung"},
               headers=KEY)
    client.patch(f"/entries/{eid}/definitions",
                 json={"lang": "de", "text": "Wortebene"}, headers=KEY)
    b = client.get("/wortdaten", params={"word": "bundletest",
                                         "language": "de"}).json()
    assert b["form"]["word"] == "bundletest"
    assert len(b["lexemes"]) == 1
    lex = b["lexemes"][0]
    for feld in ("id", "lemma", "word_class", "attrs", "status", "source",
                 "created_at", "definitions", "images", "examples",
                 "grammar", "meanings", "readings", "source_links",
                 "ratings"):
        assert feld in lex, f"Bundle fehlt: {feld}"
    assert lex["definitions"]["de"]["text"] == "Wortebene"
    assert lex["images"] == {"main": None, "gallery": []}
    m = lex["meanings"][0]
    assert m["definitions"]["de"] == "Testbeschreibung"
    assert m["word_class"] == "Substantiv"
    r = lex["ratings"]
    for feld in ("image", "unknown", "word", "per_image"):
        assert feld in r


def test_patch_alias_definition():
    eid = _eintrag("patchtest", "de")
    r = client.patch(f"/entries/{eid}/definitions",
                     json={"lang": "de", "text": "per PATCH"}, headers=KEY)
    assert r.status_code == 200, r.text
    r = client.get(f"/entries/{eid}/definitions")
    assert r.json()["definitions"]["de"] == "per PATCH"


def test_mehrdeutiges_ziel_409_und_target_sense_id():
    de = _eintrag("zielbank", "de")
    en = _eintrag("targetbank", "en")
    s_de = client.post(f"/entries/{de}/senses",
                       json={"label": "Finanzinstitut",
                             "word_class": "Substantiv"},
                       headers=KEY).json()["sense_id"]
    s_en = client.post(f"/entries/{en}/senses",
                       json={"label": "institution",
                             "word_class": "Substantiv"},
                       headers=KEY).json()["sense_id"]
    client.post(f"/entries/{en}/senses",
                json={"label": "seat", "word_class": "Substantiv"},
                headers=KEY)
    # ohne Zielauswahl: 409 (keine erfundene Zuordnung)
    r = client.post(f"/senses/{s_de}/translations",
                    json={"entry_id": en}, headers=KEY)
    assert r.status_code == 409
    # mit expliziter Ziel-Bedeutung: 201
    r = client.post(f"/senses/{s_de}/translations",
                    json={"entry_id": en, "target_sense_id": s_en},
                    headers=KEY)
    assert r.status_code == 201, r.text
    # fremde Ziel-Bedeutung: 404
    r = client.post(f"/senses/{s_de}/translations",
                    json={"entry_id": en, "target_sense_id": 999999},
                    headers=KEY)
    assert r.status_code == 404


def test_translate_queue_liefert_word_class():
    eid = _eintrag("wctest", "de")
    sid = client.post(f"/entries/{eid}/senses",
                      json={"label": "Test", "word_class": "Substantiv"},
                      headers=KEY).json()["sense_id"]
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "x"}, headers=KEY)
    rows = client.get("/senses/translate-queue",
                      params={"from": "de", "to": "en"}).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["word_class"] == "Substantiv"


def test_wortform_begruendet_nicht_automatisch_lexem():
    wort = "nurwortform"
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": wort, "language": "de",
                         "source": "test-kandidat"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 1
    offen = client.get(
        "/word-forms",
        params={"language": "de", "prefix": wort, "unanalyzed": True}
    ).json()
    assert len(offen) == 1
    assert offen[0]["analyzed"] == 0
    assert client.get(
        "/wortdaten", params={"word": wort, "language": "de"}
    ).json()["lexemes"] == []

    r = client.post(
        "/lexemes/analyze",
        json={"form_id": offen[0]["form_id"], "lemma": wort,
              "word_class": "Substantiv",
              "definition": "eine regulär untersuchte Testbedeutung",
              "source": "test-analyse"},
        headers=KEY)
    assert r.status_code == 201, r.text
    bundle = client.get(
        "/wortdaten", params={"word": wort, "language": "de"}
    ).json()
    assert len(bundle["lexemes"]) == 1
    assert bundle["lexemes"][0]["lemma"] == wort
    assert bundle["lexemes"][0]["definitions"]["de"]["text"].startswith(
        "eine regulär untersuchte")


def test_flexionsform_verweist_auf_dasselbe_lexem():
    eid = _eintrag("Flexkopf", "de")
    r = client.post(
        "/grammatik/batch",
        json={"items": [{
            "language": "de", "lemma": "Flexkopf",
            "word_class": "Substantiv",
            "flexion": {"Numerus": {"Plural": "Flexkoepfe"}},
        }]},
        headers=KEY)
    assert r.status_code == 200, r.text
    bundle = client.get(
        "/wortdaten", params={"word": "Flexkoepfe", "language": "de"}
    ).json()
    assert [lex["id"] for lex in bundle["lexemes"]] == [eid]
    assert bundle["lexemes"][0]["lemma"] == "Flexkopf"


def test_mehrere_lexeme_pro_schreibweise_bleiben_getrennt():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "Bank", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "Bank"}
    ).json()[0]
    for wortart, text in (
        ("Substantiv", "Sitzmöbel"),
        ("Verb", "mit einer Kurve abkippen"),
    ):
        r = client.post(
            "/lexemes/analyze",
            json={"form_id": form["form_id"], "lemma": "Bank",
                  "word_class": wortart, "definition": text,
                  "source": "test-analyse"},
            headers=KEY)
        assert r.status_code == 201, r.text
    bundle = client.get(
        "/wortdaten", params={"word": "Bank", "language": "de"}
    ).json()
    assert sorted((lex["lemma"], lex["word_class"]) for lex in bundle["lexemes"]) == [
        ("Bank", "Substantiv"),
        ("Bank", "Verb"),
    ]
    g = client.get("/grammatik", params={"word": "Bank", "language": "de"})
    assert g.status_code == 409
    assert g.json()["detail"]["error"] == "ambiguous_form"


def test_grammatik_batch_laesst_unklare_lemmafaelle_offen():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "Lauf", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "Lauf"}
    ).json()[0]
    for wortart in ("Substantiv", "Verb"):
        r = client.post(
            "/lexemes/analyze",
            json={"form_id": form["form_id"], "lemma": "Lauf",
                  "word_class": wortart, "definition": f"{wortart} Test",
                  "source": "test-analyse"},
            headers=KEY)
        assert r.status_code == 201, r.text
    r = client.post(
        "/grammatik/batch",
        json={"items": [{
            "language": "de", "lemma": "Lauf",
            "gender": "maskulin",
        }]},
        headers=KEY)
    assert r.status_code == 200, r.text
    assert r.json()["ambiguous"] == 1


def test_formen_batch_nutzt_lesart_statt_id_gleichheit():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "FormLink", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "FormLink"}
    ).json()[0]
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('de', 'Altlemma', 'test')"
        )
        lex_id = cur.lastrowid
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (form["form_id"], lex_id),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post(
        "/formen/batch",
        json={"items": [{
            "word": "FormLink", "language": "de",
            "lemma": "NeuLemma", "form": "Plural"
        }]},
        headers=KEY)
    assert r.status_code == 200, r.text
    bundle = client.get(
        "/wortdaten", params={"word": "FormLink", "language": "de"}
    ).json()
    assert bundle["lexemes"][0]["id"] == lex_id
    assert bundle["lexemes"][0]["lemma"] == "NeuLemma"
    assert bundle["lexemes"][0]["attrs"]["form"] == "Plural"


def test_recheck_markiert_bestand_ohne_datenverlust():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "RecheckwortNeu", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "RecheckwortNeu"}
    ).json()[0]
    r = client.post(
        "/lexemes/analyze",
        json={"form_id": form["form_id"], "lemma": "RecheckwortNeu",
              "word_class": "Substantiv",
              "definition": "bestehende Wortebene",
              "source": "test-analyse"},
        headers=KEY)
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    sid = client.post(
        f"/entries/{eid}/senses",
        json={"label": "Altdeutung", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    client.put(
        f"/senses/{sid}/definitions",
        json={"lang": "de", "text": "bestehende Beschreibung"},
        headers=KEY)
    client.patch(
        f"/senses/{sid}/review",
        json={"valid": True, "label": "Altdeutung",
              "word_class": "Substantiv",
              "description": "bestehende Beschreibung"},
        headers=KEY)
    r = client.post(
        f"/entries/{eid}/recheck",
        json={"reason": "bestehende Zuordnung erneut prüfen",
              "source": "test-recheck"},
        headers=KEY)
    assert r.status_code == 202, r.text
    queue = client.get(
        "/lexemes/recheck-queue",
        params={"language": "de", "limit": 200},
    ).json()["rows"]
    row = next(x for x in queue if x["entry_id"] == eid)
    assert row["review_requested_reason"] == "bestehende Zuordnung erneut prüfen"
    assert row["review_requested_source"] == "test-recheck"
    assert row["meaning_count"] == 1
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    assert senses[0]["status"] == "provisional"
    assert senses[0]["definitions"]["de"] == "bestehende Beschreibung"


def test_bilder_neu_nutzt_lesart_statt_id_gleichheit():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "BildAltpfad", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "BildAltpfad"}
    ).json()[0]
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('de', 'BildAltpfad', 'test')"
        )
        lex_id = cur.lastrowid
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (form["form_id"], lex_id),
        )
        conn.execute(
            "INSERT INTO lexeme_images (lexeme_id, filename, is_main)"
            " VALUES (?, 'de-bildaltpfad.png', 1)",
            (lex_id,),
        )
        conn.commit()
    finally:
        conn.close()
    rows = client.get("/bilder/neu", params={"limit": 30}).json()
    row = next(x for x in rows if x["entry_id"] == lex_id)
    assert row["word"] == "BildAltpfad"
    assert row["language"] == "de"


def test_pronunciation_endpoint_haengt_variante_an_lesart():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "AusspracheVar", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "AusspracheVar"}
    ).json()[0]
    r = client.post(
        "/lexemes/analyze",
        json={"form_id": form["form_id"], "lemma": "AusspracheVar",
              "word_class": "Substantiv", "definition": "x",
              "source": "test-analyse"},
        headers=KEY)
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    created = client.post(
        f"/entries/{eid}/pronunciations",
        json={"form_id": form["form_id"], "transcription": "aUs",
              "note": "IPA-Variante", "source": "test-pron"},
        headers=KEY)
    assert created.status_code == 201, created.text
    assert created.json()["pronunciation_id"] > 0
    bundle = client.get(
        "/wortdaten", params={"word": "AusspracheVar", "language": "de"}
    ).json()
    prons = bundle["lexemes"][0]["readings"][0]["pronunciations"]
    assert prons[0]["id"] == created.json()["pronunciation_id"]
    assert prons[0]["transcription"] == "aUs"
    assert prons[0]["note"] == "IPA-Variante"


def test_wortform_und_lexem_ids_sind_unabhaengig():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "IdKollision", "language": "de"}]},
        headers=KEY)
    assert r.status_code == 200
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "IdKollision"}
    ).json()[0]
    conn = db.get_conn()
    try:
        try:
            conn.execute(
                "INSERT INTO lexemes (id, language, lemma, source)"
                " VALUES (?, 'de', 'anderes Lexem', 'test')",
                (form["form_id"],))
            conn.commit()
        except Exception:
            conn.rollback()
    finally:
        conn.close()
    r = client.post(
        "/lexemes/analyze",
        json={"form_id": form["form_id"], "lemma": "IdKollision",
              "definition": "belegte Analyse", "source": "test-analyse"},
        headers=KEY)
    assert r.status_code == 201, r.text
    assert r.json()["id"] != form["form_id"]


def test_form_reassign_haengt_lesart_und_audio_verlustfrei_um():
    for wort in ("MergeQuelle", "MergeZiel"):
        r = client.post(
            "/word-forms/batch",
            json={"forms": [{"word": wort, "language": "de"}]},
            headers=KEY)
        assert r.status_code == 200, r.text
    source_form = client.get(
        "/word-forms", params={"language": "de", "prefix": "MergeQuelle"}
    ).json()[0]
    target_form = client.get(
        "/word-forms", params={"language": "de", "prefix": "MergeZiel"}
    ).json()[0]
    source = client.post(
        "/lexemes/analyze",
        json={"form_id": source_form["form_id"], "lemma": "MergeQuelle",
              "word_class": "Substantiv", "definition": "Quelle",
              "source": "test-analyse"},
        headers=KEY).json()["id"]
    target = client.post(
        "/lexemes/analyze",
        json={"form_id": target_form["form_id"], "lemma": "MergeZiel",
              "word_class": "Substantiv", "definition": "Ziel",
              "source": "test-analyse"},
        headers=KEY).json()["id"]
    conn = db.get_conn()
    try:
        reading = conn.execute(
            "SELECT id FROM readings WHERE form_id = ? AND lexeme_id = ?",
            (source_form["form_id"], source),
        ).fetchone()
        assert reading is not None
        conn.execute(
            "INSERT INTO pronunciations (reading_id, transcription, note, source)"
            " VALUES (?, 'mɛʁgə', 'Test', 'test')",
            (reading["id"],),
        )
        conn.execute(
            "INSERT INTO reading_audio (reading_id, voice, length_scale, filename)"
            " VALUES (?, 'thorsten', 1.0, 'de-mergequelle.wav')",
            (reading["id"],),
        )
        conn.execute(
            "INSERT INTO lexeme_forms (lexeme_id, form_id, cell)"
            " VALUES (?, ?, ?)",
            (source, source_form["form_id"], '["Numerus","Plural"]'),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post(
        f"/entries/{source}/forms/reassign",
        json={"form_id": source_form["form_id"], "target_entry_id": target,
              "reason": "Altzuordnung korrigieren", "source": "test-transfer"},
        headers=KEY)
    assert r.status_code == 202, r.text
    reassigned_bundle = client.get(
        "/wortdaten", params={"word": "MergeQuelle", "language": "de"}
    ).json()
    assert [lex["id"] for lex in reassigned_bundle["lexemes"]] == [target]
    target_bundle = client.get(
        "/wortdaten", params={"word": "MergeZiel", "language": "de"}
    ).json()
    assert [lex["id"] for lex in target_bundle["lexemes"]] == [target]
    target_lex = reassigned_bundle["lexemes"][0]
    assert target_lex["readings"][0]["pronunciations"][0]["transcription"] == "mɛʁgə"
    assert target_lex["readings"][0]["audio"][0]["filename"] == "de-mergequelle.wav"
    assert any(cell["word"] == "MergeQuelle" for cell in target_lex["paradigm"])
    queue = client.get(
        "/lexemes/recheck-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    source_row = next(x for x in queue if x["entry_id"] == source)
    target_row = next(x for x in queue if x["entry_id"] == target)
    assert source_row["review_requested_reason"] == "Altzuordnung korrigieren"
    assert target_row["review_requested_source"] == "test-transfer"
    assert source_form["form_id"] in target_row["review_form_ids"]


def test_sense_reassign_erhaelt_definitionen_und_bilder():
    links = {}
    for wort in ("SinnQuelle", "SinnZiel"):
        r = client.post(
            "/word-forms/batch",
            json={"forms": [{"word": wort, "language": "de"}]},
            headers=KEY)
        assert r.status_code == 200, r.text
        form = client.get(
            "/word-forms", params={"language": "de", "prefix": wort}
        ).json()[0]
        links[wort] = client.post(
            "/lexemes/analyze",
            json={"form_id": form["form_id"], "lemma": wort,
                  "word_class": "Substantiv", "definition": wort,
                  "source": "test-analyse"},
            headers=KEY).json()["id"]
    source = links["SinnQuelle"]
    target = links["SinnZiel"]
    sid = client.post(
        f"/entries/{source}/senses",
        json={"label": "verschiebbarer Sinn", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    client.put(
        f"/senses/{sid}/definitions",
        json={"lang": "de", "text": "bleibt erhalten"},
        headers=KEY)
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO lexeme_images (lexeme_id, filename, is_main)"
            " VALUES (?, 'de-sinnquelle.png', 1)",
            (source,),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post(
        f"/senses/{sid}/images",
        json={"filename": "de-sinnquelle.png", "assign": True},
        headers=KEY)
    assert r.status_code == 200, r.text
    r = client.post(
        f"/senses/{sid}/reassign",
        json={"target_entry_id": target,
              "reason": "Sinn gehoert zum anderen Lexem",
              "source": "test-sense-transfer"},
        headers=KEY)
    assert r.status_code == 202, r.text
    source_senses = client.get(f"/entries/{source}/senses").json()["senses"]
    target_senses = client.get(f"/entries/{target}/senses").json()["senses"]
    assert source_senses == []
    assert len(target_senses) == 1
    assert target_senses[0]["label"] == "verschiebbarer Sinn"
    assert target_senses[0]["definitions"]["de"] == "bleibt erhalten"
    assert target_senses[0]["images"] == ["de-sinnquelle.png"]
    queue = client.get(
        "/lexemes/recheck-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    source_row = next(x for x in queue if x["entry_id"] == source)
    target_row = next(x for x in queue if x["entry_id"] == target)
    assert source_row["review_requested_source"] == "test-sense-transfer"
    assert target_row["review_requested_reason"] == "Sinn gehoert zum anderen Lexem"


def test_lexeme_merge_haengt_bestand_verlustfrei_um():
    links = {}
    forms = {}
    for wort in ("LexMergeQuelle", "LexMergeZiel"):
        r = client.post(
            "/word-forms/batch",
            json={"forms": [{"word": wort, "language": "de"}]},
            headers=KEY)
        assert r.status_code == 200, r.text
        form = client.get(
            "/word-forms", params={"language": "de", "prefix": wort}
        ).json()[0]
        forms[wort] = form["form_id"]
        links[wort] = client.post(
            "/lexemes/analyze",
            json={"form_id": form["form_id"], "lemma": wort,
                  "word_class": "Substantiv", "definition": f"def-{wort}",
                  "source": "test-analyse"},
            headers=KEY).json()["id"]
    source = links["LexMergeQuelle"]
    target = links["LexMergeZiel"]
    sid = client.post(
        f"/entries/{source}/senses",
        json={"label": "übernommener Sinn", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    client.put(
        f"/senses/{sid}/definitions",
        json={"lang": "de", "text": "bleibt nach Merge"},
        headers=KEY)
    client.post(
        f"/entries/{source}/source-links",
        json={"kind": "wiktionary",
              "url": "https://example.org/lexmergequelle"},
        headers=KEY)
    conn = db.get_conn()
    try:
        reading = conn.execute(
            "SELECT id FROM readings WHERE form_id = ? AND lexeme_id = ?",
            (forms["LexMergeQuelle"], source),
        ).fetchone()
        conn.execute(
            "INSERT INTO reading_audio (reading_id, voice, length_scale, filename)"
            " VALUES (?, 'thorsten', 1.0, 'de-lexmergequelle.wav')",
            (reading["id"],),
        )
        conn.execute(
            "INSERT INTO lexeme_images (lexeme_id, filename, is_main)"
            " VALUES (?, 'de-lexmergequelle.png', 1)",
            (source,),
        )
        conn.execute(
            "INSERT INTO lexeme_examples (lexeme_id, form_id, text, source)"
            " VALUES (?, ?, 'Beispiel aus der Quelle.', 'test')",
            (source, forms["LexMergeQuelle"]),
        )
        conn.execute(
            "INSERT INTO ratings (lexeme_id, understood, image, kind, session_id)"
            " VALUES (?, 1, 'de-lexmergequelle.png', 'image', 'merge-sess')",
            (source,),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post(
        f"/entries/{source}/merge",
        json={"target_entry_id": target,
              "reason": "Doppelanlage zusammenführen",
              "source": "test-merge"},
        headers=KEY)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["source_status"] == "merged"
    assert forms["LexMergeQuelle"] in body["moved_form_ids"]
    assert sid in body["moved_sense_ids"]
    assert body["assets"]["images_copied"] == 1
    assert body["assets"]["ratings_moved"] == 1
    source_bundle = client.get(
        "/wortdaten", params={"word": "LexMergeQuelle", "language": "de"}
    ).json()
    assert [lex["id"] for lex in source_bundle["lexemes"]] == [target]
    target_lex = source_bundle["lexemes"][0]
    assert any(
        a["filename"] == "de-lexmergequelle.wav"
        for rd in target_lex["readings"] for a in rd["audio"]
    )
    senses = client.get(f"/entries/{target}/senses").json()["senses"]
    assert any(s["id"] == sid and s["definitions"]["de"] == "bleibt nach Merge"
               for s in senses)
    conn = db.get_conn()
    try:
        link = conn.execute(
            "SELECT url FROM source_links WHERE lexeme_id = ? AND kind = ?",
            (target, "wiktionary"),
        ).fetchone()
        assert link["url"] == "https://example.org/lexmergequelle"
        img = conn.execute(
            "SELECT 1 FROM lexeme_images WHERE lexeme_id = ? AND filename = ?",
            (target, "de-lexmergequelle.png"),
        ).fetchone()
        assert img is not None
        # Quellbild bleibt als Spur erhalten
        src_img = conn.execute(
            "SELECT 1 FROM lexeme_images WHERE lexeme_id = ? AND filename = ?",
            (source, "de-lexmergequelle.png"),
        ).fetchone()
        assert src_img is not None
        rating = conn.execute(
            "SELECT 1 FROM ratings WHERE lexeme_id = ? AND image = ?",
            (target, "de-lexmergequelle.png"),
        ).fetchone()
        assert rating is not None
        example = conn.execute(
            "SELECT text FROM lexeme_examples WHERE lexeme_id = ?",
            (target,),
        ).fetchone()
        assert example["text"] == "Beispiel aus der Quelle."
        src = conn.execute(
            "SELECT status, attrs FROM lexemes WHERE id = ?", (source,)
        ).fetchone()
        assert src["status"] == "merged"
        attrs = __import__("json").loads(src["attrs"])
        assert attrs["merged_into"] == target
        assert sid in attrs["merged_sense_ids"]
        tgt = conn.execute(
            "SELECT attrs FROM lexemes WHERE id = ?", (target,)
        ).fetchone()
        tgt_attrs = __import__("json").loads(tgt["attrs"])
        assert source in tgt_attrs["merged_from"]
    finally:
        conn.close()
    queue = client.get(
        "/lexemes/merge-trace-queue", params={"language": "de", "limit": 100}
    ).json()["rows"]
    row = next(x for x in queue if x["entry_id"] == source)
    assert row["merged_into"] == target
    assert row["merged_reason"] == "Doppelanlage zusammenführen"
    recheck = client.get(
        "/lexemes/recheck-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    assert any(x["entry_id"] == target for x in recheck)
    assert all(x["entry_id"] != source for x in recheck)


def test_lexeme_split_lagert_formen_und_sinne_aus():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [
            {"word": "LexSplitStamm", "language": "de"},
            {"word": "LexSplitNeben", "language": "de"},
        ]},
        headers=KEY)
    assert r.status_code == 200, r.text
    stamm = client.get(
        "/word-forms", params={"language": "de", "prefix": "LexSplitStamm"}
    ).json()[0]
    neben = client.get(
        "/word-forms", params={"language": "de", "prefix": "LexSplitNeben"}
    ).json()[0]
    eid = client.post(
        "/lexemes/analyze",
        json={"form_id": stamm["form_id"], "lemma": "LexSplitStamm",
              "word_class": "Substantiv", "definition": "Haupt",
              "source": "test-analyse"},
        headers=KEY).json()["id"]
    # zweite Form ans selbe Lexem hängen
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (neben["form_id"], eid),
        )
        conn.execute(
            "INSERT INTO lexeme_forms (lexeme_id, form_id, cell)"
            " VALUES (?, ?, '')",
            (eid, neben["form_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    keep = client.post(
        f"/entries/{eid}/senses",
        json={"label": "bleibt", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    move = client.post(
        f"/entries/{eid}/senses",
        json={"label": "wandert", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    client.put(
        f"/senses/{move}/definitions",
        json={"lang": "de", "text": "split-erhalten"},
        headers=KEY)
    r = client.post(
        f"/entries/{eid}/split",
        json={"form_ids": [neben["form_id"]], "sense_ids": [move],
              "lemma": "LexSplitNeben",
              "reason": "Homograph trennen", "source": "test-split"},
        headers=KEY)
    assert r.status_code == 201, r.text
    body = r.json()
    new_id = body["new_entry_id"]
    assert new_id != eid
    assert body["moved_form_ids"] == [neben["form_id"]]
    assert body["moved_sense_ids"] == [move]
    source_senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    new_senses = client.get(f"/entries/{new_id}/senses").json()["senses"]
    assert {s["id"] for s in source_senses} == {keep}
    assert len(new_senses) == 1
    assert new_senses[0]["id"] == move
    assert new_senses[0]["definitions"]["de"] == "split-erhalten"
    neben_bundle = client.get(
        "/wortdaten", params={"word": "LexSplitNeben", "language": "de"}
    ).json()
    assert [lex["id"] for lex in neben_bundle["lexemes"]] == [new_id]
    stamm_bundle = client.get(
        "/wortdaten", params={"word": "LexSplitStamm", "language": "de"}
    ).json()
    assert [lex["id"] for lex in stamm_bundle["lexemes"]] == [eid]
    conn = db.get_conn()
    try:
        src = conn.execute(
            "SELECT attrs FROM lexemes WHERE id = ?", (eid,)
        ).fetchone()
        neu = conn.execute(
            "SELECT attrs FROM lexemes WHERE id = ?", (new_id,)
        ).fetchone()
        src_attrs = __import__("json").loads(src["attrs"])
        neu_attrs = __import__("json").loads(neu["attrs"])
        assert new_id in src_attrs["split_into"]
        assert neu_attrs["split_from"] == eid
        assert neu_attrs["moved_sense_ids"] == [move]
    finally:
        conn.close()
    queue = client.get(
        "/lexemes/recheck-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    assert {x["entry_id"] for x in queue} >= {eid, new_id}


def test_lexeme_split_nimmt_related_assets_mit_und_laesst_undo_zu():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [
            {"word": "AssetSplitA", "language": "de"},
            {"word": "AssetSplitB", "language": "de"},
        ]},
        headers=KEY)
    assert r.status_code == 200, r.text
    form_a = client.get(
        "/word-forms", params={"language": "de", "prefix": "AssetSplitA"}
    ).json()[0]
    form_b = client.get(
        "/word-forms", params={"language": "de", "prefix": "AssetSplitB"}
    ).json()[0]
    eid = client.post(
        "/lexemes/analyze",
        json={"form_id": form_a["form_id"], "lemma": "AssetSplitA",
              "word_class": "Substantiv", "definition": "Stamm",
              "source": "test-analyse"},
        headers=KEY).json()["id"]
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (form_b["form_id"], eid),
        )
        conn.execute(
            "INSERT INTO lexeme_forms (lexeme_id, form_id, cell)"
            " VALUES (?, ?, '')",
            (eid, form_b["form_id"]),
        )
        conn.execute(
            "INSERT INTO lexeme_images (lexeme_id, filename, is_main)"
            " VALUES (?, 'de-assetsplitb.png', 0)",
            (eid,),
        )
        conn.execute(
            "INSERT INTO lexeme_examples (lexeme_id, form_id, text, source)"
            " VALUES (?, ?, 'Nebenform-Beispiel', 'test')",
            (eid, form_b["form_id"]),
        )
        conn.execute(
            "INSERT INTO source_links (lexeme_id, kind, url)"
            " VALUES (?, 'wiktionary', 'https://example.org/assetsplit')",
            (eid,),
        )
        conn.execute(
            "INSERT INTO ratings (lexeme_id, understood, image, kind, session_id)"
            " VALUES (?, 1, 'de-assetsplitb.png', 'image', 'split-sess')",
            (eid,),
        )
        conn.commit()
    finally:
        conn.close()
    keep = client.post(
        f"/entries/{eid}/senses",
        json={"label": "bleibt", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    move = client.post(
        f"/entries/{eid}/senses",
        json={"label": "wandert", "word_class": "Substantiv"},
        headers=KEY).json()["sense_id"]
    client.post(
        f"/senses/{move}/images",
        json={"filename": "de-assetsplitb.png", "assign": True},
        headers=KEY)
    candidates = client.get(
        "/lexemes/split-candidate-queue",
        params={"language": "de", "limit": 100},
    ).json()["rows"]
    cand = next(x for x in candidates if x["entry_id"] == eid)
    assert cand["reading_count"] >= 2
    assert cand["meaning_count"] >= 2
    r = client.post(
        f"/entries/{eid}/split",
        json={"form_ids": [form_b["form_id"]], "sense_ids": [move],
              "lemma": "AssetSplitB", "asset_mode": "related",
              "reason": "Assets mitnehmen", "source": "test-split-assets"},
        headers=KEY)
    assert r.status_code == 201, r.text
    body = r.json()
    new_id = body["new_entry_id"]
    assert body["assets"]["mode"] == "related"
    assert body["assets"]["images_copied"] >= 1
    assert body["assets"]["examples_copied"] == 1
    assert body["assets"]["source_links_copied"] == 1
    assert body["assets"]["ratings_copied"] >= 1
    conn = db.get_conn()
    try:
        # Quelle behält Assets
        assert conn.execute(
            "SELECT 1 FROM lexeme_images WHERE lexeme_id = ? AND filename = ?",
            (eid, "de-assetsplitb.png"),
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM source_links WHERE lexeme_id = ? AND kind = ?",
            (eid, "wiktionary"),
        ).fetchone()
        # Ziel hat Kopien
        assert conn.execute(
            "SELECT 1 FROM lexeme_images WHERE lexeme_id = ? AND filename = ?",
            (new_id, "de-assetsplitb.png"),
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM source_links WHERE lexeme_id = ? AND kind = ?",
            (new_id, "wiktionary"),
        ).fetchone()
        assert conn.execute(
            "SELECT text FROM lexeme_examples WHERE lexeme_id = ?",
            (new_id,),
        ).fetchone()["text"] == "Nebenform-Beispiel"
        assert conn.execute(
            "SELECT 1 FROM ratings WHERE lexeme_id = ? AND image = ?",
            (new_id, "de-assetsplitb.png"),
        ).fetchone()
        # Quell-Rating bleibt
        assert conn.execute(
            "SELECT 1 FROM ratings WHERE lexeme_id = ? AND image = ?",
            (eid, "de-assetsplitb.png"),
        ).fetchone()
    finally:
        conn.close()
    traces = client.get(
        "/lexemes/split-trace-queue",
        params={"language": "de", "limit": 100},
    ).json()["rows"]
    assert any(x["entry_id"] == eid and new_id in x["split_into"] for x in traces)
    # gezielte Nachkopie eines weiteren Assets
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO lexeme_images (lexeme_id, filename, is_main)"
            " VALUES (?, 'de-assetsplit-extra.png', 0)",
            (eid,),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post(
        f"/entries/{eid}/assets/copy",
        json={"target_entry_id": new_id,
              "image_filenames": ["de-assetsplit-extra.png"],
              "reason": "Nachzug", "source": "test-asset-copy"},
        headers=KEY)
    assert r.status_code == 202, r.text
    assert r.json()["assets"]["images_copied"] == 1
    # Undo führt Kind zurück
    r = client.post(
        f"/entries/{new_id}/split/undo",
        json={"reason": "Split war unnötig", "source": "test-split-undo"},
        headers=KEY)
    assert r.status_code == 202, r.text
    assert r.json()["restored_entry_id"] == eid
    assert r.json()["source_status"] == "merged"
    restored_senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    assert {s["id"] for s in restored_senses} >= {keep, move}
    neben_bundle = client.get(
        "/wortdaten", params={"word": "AssetSplitB", "language": "de"}
    ).json()
    assert [lex["id"] for lex in neben_bundle["lexemes"]] == [eid]
    # zweites Undo blockiert
    r = client.post(
        f"/entries/{new_id}/split/undo",
        json={"reason": "nochmal", "source": "test-split-undo"},
        headers=KEY)
    assert r.status_code == 409
