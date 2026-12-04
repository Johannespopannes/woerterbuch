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
    assert r.status_code == 201, r.text
    return r.json()["id"]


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
