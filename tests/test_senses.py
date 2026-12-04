"""Tests fuer die Sinn-Ebene (Wort -> Bedeutung -> Uebersetzung)."""
import os
import tempfile
from pathlib import Path

os.environ["RATE_WRITE_PER_MIN"] = "10000"
os.environ["RATE_WRITE_KEYED_PER_MIN"] = "10000"
os.environ["RATE_VOTE_PER_MIN"] = "10000"
os.environ["API_KEY"] = "test-key-senses"
os.environ["DICT_API_KEY"] = "test-key-senses"

import app.db as db
from app.main import app, API_KEY
import sense_translate

from fastapi.testclient import TestClient

_tmp = tempfile.TemporaryDirectory()
db.DB_PATH = Path(_tmp.name) / "test.db"

client = TestClient(app)
KEY = {"X-API-Key": API_KEY} if API_KEY else {}


def _eintrag(word, lang="de", definition=None):
    r = client.post("/entries", json={"word": word, "language": lang},
                    headers=KEY)
    if r.status_code == 201:
        eid = r.json()["id"]
    else:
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
            eid = row["id"]
        finally:
            conn.close()
    if definition is not None:
        client.patch(f"/entries/{eid}",
                     json={"definition": definition}, headers=KEY)
    return eid


def _sinn(eid, label):
    r = client.post(f"/entries/{eid}/senses",
                    json={"label": label, "source": "test"}, headers=KEY)
    assert r.status_code == 201, r.text
    return r.json()["sense_id"]


def test_sinn_anlegen_und_auslesen():
    eid = _eintrag("Banktest", "de", "Finanzinstitut oder Sitzmoebel")
    sid = _sinn(eid, "Finanzinstitut")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Institut fuer Geldgeschaefte",
                     "source": "test"}, headers=KEY)
    client.post(f"/senses/{sid}/links",
                json={"kind": "dwds", "url": "https://www.dwds.de/wb/Banktest",
                      "claim": "mittelhochdeutsch banc", "source": "test"},
                headers=KEY)
    s = client.get(f"/entries/{eid}/senses").json()["senses"]
    assert len(s) == 1
    assert s[0]["label"] == "Finanzinstitut"
    assert s[0]["definitions"]["de"] == "Institut fuer Geldgeschaefte"
    assert s[0]["links"][0]["claim"] == "mittelhochdeutsch banc"


def test_uebersetzungsverbindung():
    bank = _eintrag("Bankverb", "de", "mehrdeutig")
    bench = _eintrag("bench", "en", "long seat")
    s1 = _sinn(bank, "Finanzinstitut")
    s2 = _sinn(bank, "Sitzmoebel")
    r = client.post(f"/senses/{s2}/translations",
                    json={"entry_id": bench, "source": "test"}, headers=KEY)
    assert r.status_code == 201, r.text
    # doppelt anlegen -> 409 (Mehrdeutigkeit gehoert auf Sinne, nicht Duplikate)
    r = client.post(f"/senses/{s2}/translations",
                    json={"entry_id": bench}, headers=KEY)
    assert r.status_code == 409
    # fehlender Zieleintrag -> 404
    r = client.post(f"/senses/{s1}/translations",
                    json={"entry_id": 999999}, headers=KEY)
    assert r.status_code == 404
    s = client.get(f"/entries/{bank}/senses").json()["senses"]
    t_s2 = next(x for x in s if x["id"] == s2)
    assert t_s2["translations"][0]["word"] == "bench"
    # entfernen -> 204, nochmal -> 404
    assert client.delete(f"/senses/{s2}/translations/{bench}",
                         headers=KEY).status_code == 204
    assert client.delete(f"/senses/{s2}/translations/{bench}",
                         headers=KEY).status_code == 404


def test_queue_nur_definierte_ohne_sinne():
    a = _eintrag("queueA", "de", "mit Definition")
    b = _eintrag("queueB", "de")  # ohne Definition
    rows = client.get("/senses/queue?language=de&limit=200").json()["rows"]
    ids = {r["id"] for r in rows}
    assert a in ids and b not in ids
    _sinn(a, "einziger Sinn")
    rows = client.get("/senses/queue?language=de&limit=200").json()["rows"]
    ids = {r["id"] for r in rows}
    assert a not in ids  # mit Sinn raus aus der Queue


def test_translate_queue():
    bank = _eintrag("Banktq", "de", "mehrdeutig")
    s1 = _sinn(bank, "Finanzinstitut")
    client.put(f"/senses/{s1}/definitions",
               json={"lang": "de", "text": "Geldinstitut"}, headers=KEY)
    rows = client.get("/senses/translate-queue?from=de&to=en&limit=50"
                      ).json()["rows"]
    assert any(r["sense_id"] == s1 for r in rows)
    bench = _eintrag("bankbench", "en", "seat")
    client.post(f"/senses/{s1}/translations",
                json={"entry_id": bench}, headers=KEY)
    # Fachmodell: keine Obergrenze — der Sinn bleibt für weitere EN-Ziele
    # regulär untersuchbar und meldet vorhandene Zielverbindungen mit.
    rows = client.get("/senses/translate-queue?from=de&to=en&limit=50"
                      ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == s1)
    assert row["target_translation_count"] == 1
    # zweite Verbindung zu einem anderen EN-Wort bleibt erlaubt (201)
    corp = _eintrag("bankcorp", "en", "x")
    r = client.post(f"/senses/{s1}/translations",
                    json={"entry_id": corp}, headers=KEY)
    assert r.status_code == 201, r.text
    rows = client.get("/senses/translate-queue?from=de&to=en&limit=50"
                      ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == s1)
    assert row["target_translation_count"] == 2


def test_word_class_und_approx():
    eid = _eintrag("Wortarttest", "de", "x")
    r = client.post(f"/entries/{eid}/senses",
                    json={"label": "Gerät", "source": "test",
                          "word_class": "Substantiv"}, headers=KEY)
    assert r.status_code == 201, r.text
    sid = r.json()["sense_id"]
    en = _eintrag("devicetest", "en", "y")
    r = client.post(f"/senses/{sid}/translations",
                    json={"entry_id": en, "approx": True}, headers=KEY)
    assert r.status_code == 201, r.text
    s = client.get(f"/entries/{eid}/senses").json()["senses"][0]
    assert s["word_class"] == "Substantiv"
    assert s["translations"][0]["approx"] == 1


def test_def_queue():
    eid = _eintrag("Defq", "de", "x")
    sid = _sinn(eid, "Sinn mit de")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "nur deutsch"}, headers=KEY)
    rows = client.get("/senses/def-queue?from=de&to=en&limit=50"
                      ).json()["rows"]
    assert any(r["sense_id"] == sid for r in rows)
    # Beschreibung auf EN nachliefern -> raus aus der Queue
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "en", "text": "english only",
                     "source": "translate:de"}, headers=KEY)
    rows = client.get("/senses/def-queue?from=de&to=en&limit=50"
                      ).json()["rows"]
    assert all(r["sense_id"] != sid for r in rows)
    # def-queue von en -> de ist jetzt leer fuer diesen Sinn
    rows = client.get("/senses/def-queue?from=en&to=de&limit=50"
                      ).json()["rows"]
    assert all(r["sense_id"] != sid for r in rows)


def test_mehrfachuebersetzungen_pro_sinn():
    """Keine Obergrenze: beliebig viele Zielwoerter pro Zielsprache,
    Dubletten (gleiche Ziel-Bedeutung) weiterhin 409."""
    eid = _eintrag("Mehrtest", "de", "x")
    sid = _sinn(eid, "Sinn")
    ziele = [_eintrag(f"multi{i}", "en", "x") for i in range(4)]
    for z in ziele:
        r = client.post(f"/senses/{sid}/translations",
                        json={"entry_id": z}, headers=KEY)
        assert r.status_code == 201, r.text
    # erneute Verbindung zum selben Ziel -> 409 (Duplikat)
    r = client.post(f"/senses/{sid}/translations",
                    json={"entry_id": ziele[0]}, headers=KEY)
    assert r.status_code == 409


def test_translation_carrier_bleibt_in_translate_queue_sichtbar():
    quelle = _eintrag("QueueQuelle", "de", "x")
    sid = _sinn(quelle, "Sinn")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Beschreibung"}, headers=KEY)
    ziel = _eintrag("QueueTarget", "en", "x")
    r = client.post(f"/senses/{sid}/translations",
                    json={"entry_id": ziel, "source": "test"}, headers=KEY)
    assert r.status_code == 201, r.text
    rows = client.get("/senses/translate-queue?from=de&to=en&limit=200"
                      ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["target_translation_count"] == 1
    assert row["provisional_target_count"] == 1


def test_translation_review_queue_priorisiert_provisorische_ziele():
    quelle = _eintrag("ReviewQuelle", "de", "x")
    sid = _sinn(quelle, "Sinn")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Beschreibung"}, headers=KEY)
    ziel = _eintrag("ReviewTarget", "en", "x")
    r = client.post(f"/senses/{sid}/translations",
                    json={"entry_id": ziel, "source": "test"}, headers=KEY)
    assert r.status_code == 201, r.text
    rows = client.get(
        "/senses/translation-review-queue",
        params={"language": "en", "limit": 50},
    ).json()["rows"]
    row = next(r for r in rows if r["entry_id"] == ziel)
    assert row["status"] == "provisional"
    assert row["source"] == "translation-carrier"
    assert row["incoming_translation_count"] == 1
    assert row["source_hints"][0]["word"] == "ReviewQuelle"
    assert row["source_hints"][0]["language"] == "de"


def test_translation_conflict_queue_zeigt_mehrdeutige_ziele():
    quelle = _eintrag("ConflictQuelle", "de", "x")
    sid = _sinn(quelle, "Sinn")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Beschreibung"}, headers=KEY)
    ziel = _eintrag("ConflictTarget", "en", "x")
    zs1 = _sinn(ziel, "erste Zielbedeutung")
    zs2 = _sinn(ziel, "zweite Zielbedeutung")
    client.put(f"/senses/{zs1}/definitions",
               json={"lang": "en", "text": "first"}, headers=KEY)
    client.put(f"/senses/{zs2}/definitions",
               json={"lang": "en", "text": "second"}, headers=KEY)
    r = client.post(
        f"/senses/{sid}/translations",
        json={"entry_id": ziel, "target_sense_id": zs1, "source": "test"},
        headers=KEY,
    )
    assert r.status_code == 201, r.text
    rows = client.get(
        "/senses/translation-conflict-queue",
        params={"from": "de", "to": "en", "limit": 50},
    ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["target_sense_count"] == 2
    assert row["target_sense_id"] == zs1
    assert {x["sense_id"] for x in row["candidate_target_senses"]} == {zs1, zs2}


def test_translation_anzeige_nutzt_lesart_statt_id_gleichheit():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "QuelleSemantik", "language": "de"},
                         {"word": "TargetSemantik", "language": "en"}]},
        headers=KEY)
    assert r.status_code == 200, r.text
    de_form = client.get(
        "/word-forms", params={"language": "de", "prefix": "QuelleSemantik"}
    ).json()[0]
    en_form = client.get(
        "/word-forms", params={"language": "en", "prefix": "TargetSemantik"}
    ).json()[0]
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('de', 'QuelleSemantik', 'test')"
        )
        de_lex = cur.lastrowid
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (de_form["form_id"], de_lex),
        )
        de_sense = conn.execute(
            "INSERT INTO meanings (lexeme_id, label, source)"
            " VALUES (?, 'Sinn', 'test')",
            (de_lex,),
        ).lastrowid
        conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('en', 'dummy-vorlauf', 'test')"
        )
        cur = conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('en', 'TargetLemma', 'test')"
        )
        en_lex = cur.lastrowid
        assert en_lex != en_form["form_id"]
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (en_form["form_id"], en_lex),
        )
        en_sense = conn.execute(
            "INSERT INTO meanings (lexeme_id, label, source)"
            " VALUES (?, 'target sense', 'test')",
            (en_lex,),
        ).lastrowid
        conn.execute(
            "INSERT INTO meaning_translations"
            " (from_meaning_id, to_meaning_id, approx, source)"
            " VALUES (?, ?, 0, 'test')",
            (de_sense, en_sense),
        )
        conn.commit()
    finally:
        conn.close()
    senses = client.get(f"/entries/{de_lex}/senses").json()["senses"]
    trans = senses[0]["translations"]
    assert trans[0]["entry_id"] == en_lex
    assert trans[0]["target_sense_id"] == en_sense
    assert trans[0]["word"] == "TargetSemantik"
    assert trans[0]["language"] == "en"


def test_sinn_loeschen_kaskadiert():
    eid = _eintrag("Kaskade", "de", "x")
    sid = _sinn(eid, "Sinn")
    client.put(f"/senses/{sid}/definitions",
               json={"lang": "de", "text": "Beschreibung"}, headers=KEY)
    r = client.delete(f"/senses/{sid}", headers=KEY)
    assert r.status_code == 204
    s = client.get(f"/entries/{eid}/senses").json()["senses"]
    assert s == []
    assert client.delete(f"/senses/{sid}", headers=KEY).status_code == 404


def test_sense_link_nur_https():
    eid = _eintrag("Linkcheck", "de", "x")
    sid = _sinn(eid, "Sinn")
    r = client.post(f"/senses/{sid}/links",
                    json={"kind": "dwds", "url": "http://unsicher.example"},
                    headers=KEY)
    assert r.status_code == 400


def test_etym_queue_nur_unbelegte():
    eid = _eintrag("etymq", "de", "mehrdeutig")
    sid = _sinn(eid, "Sinn ohne Beleg")
    client.post(
        f"/entries/{eid}/source-links",
        json={"kind": "wiktionary",
              "url": "https://de.wiktionary.org/wiki/etymq"},
        headers=KEY,
    )
    rows = client.get("/senses/etym-queue?language=de&limit=200"
                      ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert {"kind": "wiktionary",
            "url": "https://de.wiktionary.org/wiki/etymq"} in row["entry_source_links"]
    client.post(f"/senses/{sid}/links",
                json={"kind": "etymologie",
                      "url": "https://de.wiktionary.org/wiki/etymq",
                      "claim": "belegt", "source": "test"}, headers=KEY)
    rows = client.get("/senses/etym-queue?language=de&limit=200"
                      ).json()["rows"]
    assert all(r["sense_id"] != sid for r in rows)


def test_etym_conflict_queue_zeigt_konkurrierende_claims():
    eid = _eintrag("etymkonflikt", "de", "mehrdeutig")
    sid = _sinn(eid, "Sinn mit Konflikt")
    for claim, url in (
        ("aus dem Lateinischen", "https://example.org/latin"),
        ("aus dem Französischen", "https://example.org/french"),
    ):
        r = client.post(
            f"/senses/{sid}/links",
            json={"kind": "etymologie", "url": url, "claim": claim,
                  "source": "test"},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
    rows = client.get(
        "/senses/etym-conflict-queue", params={"language": "de", "limit": 50}
    ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["etymology_claim_count"] == 2
    assert row["evidence_signals"]["etymology_conflict"] is True
    assert {c["claim"] for c in row["claims"]} == {
        "aus dem Lateinischen", "aus dem Französischen"
    }


def test_etymology_resolve_erhaelt_konkurrierende_claims():
    eid = _eintrag("etymresolve", "de", "mehrdeutig")
    sid = _sinn(eid, "Sinn mit Resolve")
    for claim, url in (
        ("aus dem Lateinischen", "https://example.org/latin2"),
        ("aus dem Französischen", "https://example.org/french2"),
    ):
        r = client.post(
            f"/senses/{sid}/links",
            json={"kind": "etymologie", "url": url, "claim": claim,
                  "source": "test"},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    links = next(x for x in senses if x["id"] == sid)["links"]
    accepted = next(x for x in links if x["claim"] == "aus dem Lateinischen")
    r = client.post(
        f"/senses/{sid}/etymology/resolve",
        json={"accepted_link_id": accepted["id"],
              "note": "lateinische Herkunft belegt",
              "source": "test-resolve"},
        headers=KEY,
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["demoted"] == 1
    assert body["evidence_signals"]["etymology_conflict"] is False
    assert body["evidence_signals"]["etymology_resolved"] is True
    assert body["evidence_signals"]["etymology_contested_count"] == 1
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    links = next(x for x in senses if x["id"] == sid)["links"]
    by_claim = {x["claim"]: x for x in links}
    assert by_claim["aus dem Lateinischen"]["kind"] == "etymologie"
    assert by_claim["aus dem Lateinischen"]["status"] == "accepted"
    assert by_claim["aus dem Französischen"]["kind"] == "etymologie-alt"
    assert by_claim["aus dem Französischen"]["status"] == "contested"
    rows = client.get(
        "/senses/etym-conflict-queue", params={"language": "de", "limit": 50}
    ).json()["rows"]
    assert all(r["sense_id"] != sid for r in rows)


def test_evidence_signals_gewichten_belegtypen():
    eid = _eintrag("Beleggewicht", "de", "x")
    sid = _sinn(eid, "Sinn")
    client.post(
        f"/senses/{sid}/links",
        json={"kind": "dwds", "url": "https://example.org/dwds",
              "claim": "allgemein", "source": "test"},
        headers=KEY,
    )
    client.post(
        f"/senses/{sid}/links",
        json={"kind": "etymologie", "url": "https://example.org/etym-w",
              "claim": "Herkunft A", "source": "test"},
        headers=KEY,
    )
    client.post(
        f"/senses/{sid}/links",
        json={"kind": "etymologie", "url": "https://example.org/etym-w2",
              "claim": "Herkunft B", "source": "test"},
        headers=KEY,
    )
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    signals = next(x for x in senses if x["id"] == sid)["evidence_signals"]
    assert signals["link_kinds"]["dwds"] == 1
    assert signals["etymology_claim_count"] == 2
    assert signals["etymology_conflict"] is True
    assert signals["supporting_link_count"] == 0
    assert signals["primary_evidence"] == 3
    assert signals["review_classes"]["lexicon"]["active"] == 1
    assert signals["review_classes"]["etymology"]["conflict"] is True
    assert "etymologie" in signals["link_conflicts"]
    assert signals["has_link_conflict"] is True
    # Herkunfts-/Lexikonbelege zählen stärker; Konflikte mindern.
    assert signals["score"] >= 2


def test_link_resolve_fuer_dwds_erhaelt_konkurrierende_claims():
    eid = _eintrag("dwdsresolve", "de", "mehrdeutig")
    sid = _sinn(eid, "Sinn mit DWDS-Konflikt")
    for claim, url in (
        ("Bedeutung A", "https://example.org/dwds-a"),
        ("Bedeutung B", "https://example.org/dwds-b"),
    ):
        r = client.post(
            f"/senses/{sid}/links",
            json={"kind": "dwds", "url": url, "claim": claim, "source": "test"},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
        assert r.json()["review_class"] == "lexicon"
        assert r.json()["strength"] == "primary"
    rows = client.get(
        "/senses/link-conflict-queue",
        params={"language": "de", "kind": "dwds", "limit": 50},
    ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["claim_count"] == 2
    assert row["review_class"] == "lexicon"
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    links = next(x for x in senses if x["id"] == sid)["links"]
    accepted = next(x for x in links if x["claim"] == "Bedeutung A")
    r = client.post(
        f"/senses/{sid}/links/resolve",
        json={"kind": "dwds", "accepted_link_id": accepted["id"],
              "note": "DWDS-Hauptlesart", "source": "test-resolve"},
        headers=KEY,
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["kind"] == "dwds"
    assert body["demoted"] == 1
    assert body["evidence_signals"]["link_families"]["dwds"]["conflict"] is False
    assert body["evidence_signals"]["link_families"]["dwds"]["resolved"] is True
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    links = next(x for x in senses if x["id"] == sid)["links"]
    by_claim = {x["claim"]: x for x in links}
    assert by_claim["Bedeutung A"]["kind"] == "dwds"
    assert by_claim["Bedeutung A"]["status"] == "accepted"
    assert by_claim["Bedeutung B"]["kind"] == "dwds-alt"
    assert by_claim["Bedeutung B"]["status"] == "contested"
    rows = client.get(
        "/senses/link-conflict-queue",
        params={"language": "de", "kind": "dwds", "limit": 50},
    ).json()["rows"]
    assert all(r["sense_id"] != sid for r in rows)
    # *-alt darf nicht direkt geschrieben werden
    bad = client.post(
        f"/senses/{sid}/links",
        json={"kind": "dwds-alt", "url": "https://example.org/x",
              "claim": "illegal", "source": "test"},
        headers=KEY,
    )
    assert bad.status_code == 400


def test_evidence_queue_priorisiert_konflikte():
    eid = _eintrag("evidkonflikt", "de", "x")
    sid = _sinn(eid, "Konflikt")
    for claim, url in (
        ("Lesart 1", "https://example.org/wik1"),
        ("Lesart 2", "https://example.org/wik2"),
    ):
        assert client.post(
            f"/senses/{sid}/links",
            json={"kind": "wiktionary", "url": url, "claim": claim,
                  "source": "test"},
            headers=KEY,
        ).status_code == 200
    rows = client.get(
        "/senses/evidence-queue",
        params={"language": "de", "conflicts_only": True, "limit": 100},
    ).json()["rows"]
    row = next(r for r in rows if r["sense_id"] == sid)
    assert row["evidence_signals"]["has_link_conflict"] is True
    assert "wiktionary" in row["evidence_signals"]["link_conflicts"]
    assert row["evidence_signals"]["review_classes"]["dictionary"]["conflict"]


def test_evidence_queue_zeigt_schwaechere_sinne():
    stark = _eintrag("Starkwort", "de", "x")
    schwach = _eintrag("Schwachwort", "de", "x")
    sid_stark = _sinn(stark, "gut belegt")
    sid_schwach = _sinn(schwach, "kaum belegt")
    client.put(f"/senses/{sid_stark}/definitions",
               json={"lang": "de", "text": "stark"}, headers=KEY)
    client.post(
        f"/entries/{stark}/source-links",
        json={"kind": "wiktionary", "url": "https://example.org/stark"},
        headers=KEY,
    )
    client.post(
        f"/entries/{stark}/examples",
        json={"text": "Ein stark belegtes Beispiel.", "source": "test"},
        headers=KEY,
    )
    client.post(
        f"/senses/{sid_stark}/examples/reuse-entry",
        headers=KEY,
    )
    client.post(
        f"/senses/{sid_stark}/links",
        json={"kind": "dwds", "url": "https://example.org/beleg",
              "claim": "belegt", "source": "test"},
        headers=KEY,
    )
    client.post(
        f"/senses/{sid_stark}/links",
        json={"kind": "etymologie", "url": "https://example.org/etym",
              "claim": "starke Herkunft", "source": "test"},
        headers=KEY,
    )
    rows = client.get(
        "/senses/evidence-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    ids = {r["sense_id"] for r in rows}
    assert sid_schwach in ids
    assert sid_stark not in ids
    row = next(r for r in rows if r["sense_id"] == sid_schwach)
    assert row["evidence_signals"]["band"] in ("weak", "partial")


def test_sinn_bilder_zuordnen():
    """Bilder sind eintragsweit, können aber einem Sinn zugeordnet werden."""
    import base64
    from app.main import IMAGES_DIR
    eid = _eintrag("Gerichtetest", "de", "mehrdeutig")
    s1 = _sinn(eid, "Mahlzeit")
    s2 = _sinn(eid, "juristisches Organ")
    png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
           "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    fn = "gerichtetest.png"
    r = client.post(f"/entries/{eid}/image",
                    json={"filename": fn, "data_b64": png}, headers=KEY)
    assert r.status_code == 200, r.text
    try:
        # Zuordnung zum zweiten Sinn — erscheint nur dort
        r = client.post(f"/senses/{s2}/images",
                        json={"filename": fn}, headers=KEY)
        assert r.status_code == 200, r.text
        s = client.get(f"/entries/{eid}/senses").json()["senses"]
        assert next(x for x in s if x["id"] == s2)["images"] == [fn]
        assert next(x for x in s if x["id"] == s1)["images"] == []
        # fremde Datei des Eintrags -> 404
        r = client.post(f"/senses/{s2}/images",
                        json={"filename": "fremd.png"}, headers=KEY)
        assert r.status_code == 404
        # Zuordnung aufheben
        r = client.post(f"/senses/{s2}/images",
                        json={"filename": fn, "assign": False}, headers=KEY)
        assert r.status_code == 200, r.text
        s = client.get(f"/entries/{eid}/senses").json()["senses"]
        assert next(x for x in s if x["id"] == s2)["images"] == []
    finally:
        (IMAGES_DIR / fn).unlink(missing_ok=True)


def test_uebersetzungsziel_wird_semantisch_gewaehlt(monkeypatch):
    """Gleiche Wortart darf Speise und Justizorgan nicht verwechseln."""
    monkeypatch.setattr(
        sense_translate, "api_get",
        lambda _path: {"senses": [
            {"id": 10, "label": "Mahlzeit", "word_class": "Substantiv",
             "definitions": {"de": "zubereitete Speise"}},
            {"id": 11, "label": "Justizorgan", "word_class": "Substantiv",
             "definitions": {"de": "staatliche Rechtsprechungsinstanz"}},
        ]})
    monkeypatch.setattr(
        sense_translate, "post_chat_completions",
        lambda _body, _timeout: {
            "choices": [{"message": {"content": '{"id":11}'}}]})
    quelle = {"word": "Gericht", "label": "Justizbehörde",
              "text": "staatliche Einrichtung, die Recht spricht",
              "word_class": "Substantiv"}
    assert sense_translate.sinn_einordnen(quelle, 7, "testmodell") == 11


def test_uebersetzungsziel_bleibt_bei_unklarheit_offen(monkeypatch):
    monkeypatch.setattr(
        sense_translate, "api_get",
        lambda _path: {"senses": [
            {"id": 20, "label": "A", "definitions": {}},
            {"id": 21, "label": "B", "definitions": {}},
        ]})
    monkeypatch.setattr(
        sense_translate, "post_chat_completions",
        lambda _body, _timeout: {
            "choices": [{"message": {"content": '{"id":null}'}}]})
    assert sense_translate.sinn_einordnen(
        {"word": "x", "label": "unklar", "text": ""}, 8, "testmodell"
    ) is None


def test_vorlaeufiger_sinn_wird_regulaer_geprueft_und_erhalten():
    eid = _eintrag("Pruefsinn", "de", "Altbestand")
    sid = _sinn(eid, "unbelegte Behauptung")
    queue = client.get(
        "/senses/review-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    assert any(row["sense_id"] == sid for row in queue)
    r = client.patch(
        f"/senses/{sid}/review",
        json={"valid": False, "source": "sense-review:test"},
        headers=KEY)
    assert r.status_code == 200, r.text
    assert client.get(f"/entries/{eid}/senses").json()["senses"] == []
    conn = db.get_conn()
    try:
        saved = conn.execute(
            "SELECT status FROM meanings WHERE id = ?", (sid,)).fetchone()
        assert saved["status"] == "rejected"
    finally:
        conn.close()


def test_bildqueue_arbeitet_auf_geprueften_bedeutungen():
    eid = _eintrag("Bildsinn", "de", "Wortebenenbestand")
    sid = _sinn(eid, "konkreter Sinn")
    client.put(
        f"/senses/{sid}/definitions",
        json={"lang": "de", "text": "ein konkret sichtbarer Gegenstand"},
        headers=KEY)
    client.patch(
        f"/senses/{sid}/review",
        json={"valid": True, "label": "Gegenstand",
              "word_class": "Substantiv",
              "description": "ein konkret sichtbarer Gegenstand"},
        headers=KEY)
    rows = client.get(
        "/senses/image-queue", params={"language": "de", "limit": 500}
    ).json()["rows"]
    row = next(x for x in rows if x["sense_id"] == sid)
    assert row["entry_id"] == eid
    assert row["label"] == "Gegenstand"


def test_example_queue_zeigt_wiederverwendbare_lexembeispiele():
    eid = _eintrag("BeispielWort", "de", "x")
    sid = _sinn(eid, "konkreter Sinn")
    client.put(
        f"/senses/{sid}/definitions",
        json={"lang": "de", "text": "etwas Konkretes"},
        headers=KEY)
    client.patch(
        f"/senses/{sid}/review",
        json={"valid": True, "label": "konkreter Sinn",
              "word_class": "Substantiv",
              "description": "etwas Konkretes"},
        headers=KEY)
    r = client.post(
        f"/entries/{eid}/examples",
        json={"text": "Das ist ein Beispiel.", "source": "test"},
        headers=KEY,
    )
    assert r.status_code == 201, r.text
    rows = client.get(
        "/senses/example-queue", params={"language": "de", "limit": 200}
    ).json()["rows"]
    row = next(x for x in rows if x["sense_id"] == sid)
    assert row["reusable_entry_example_count"] == 1
    assert row["reusable_entry_examples"][0]["text"] == "Das ist ein Beispiel."


def test_sinn_kann_lexembeispiele_wiederverwenden():
    eid = _eintrag("ReuseBeispiel", "de", "x")
    sid = _sinn(eid, "Sinn")
    r = client.post(
        f"/entries/{eid}/examples",
        json={"text": "Wiederverwendbares Beispiel.", "source": "test"},
        headers=KEY,
    )
    assert r.status_code == 201, r.text
    r = client.post(f"/senses/{sid}/examples/reuse-entry", headers=KEY)
    assert r.status_code == 202, r.text
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    examples = next(x for x in senses if x["id"] == sid)["examples"]
    assert examples[0]["text"] == "Wiederverwendbares Beispiel."


def test_synonyme_erscheinen_an_bedeutung():
    eid = _eintrag("Synwort", "de", "x")
    s1 = _sinn(eid, "schnell")
    s2 = _sinn(eid, "rasch")
    r = client.post(
        f"/senses/{s1}/synonyms",
        json={"target_sense_id": s2, "source": "test"},
        headers=KEY,
    )
    assert r.status_code == 201, r.text
    senses = client.get(f"/entries/{eid}/senses").json()["senses"]
    syns = next(x for x in senses if x["id"] == s1)["synonyms"]
    assert len(syns) == 1
    assert syns[0]["sense_id"] == s2
    assert syns[0]["label"] == "rasch"


def test_bildqueue_zeigt_wiederverwendbare_bedeutungsbilder():
    import base64
    from app.main import IMAGES_DIR
    eid = _eintrag("ReuseBild", "de", "mehrdeutig")
    s1 = _sinn(eid, "konkreter Sinn")
    s2 = _sinn(eid, "naher Sinn")
    png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
           "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    fn = "reusebild.png"
    r = client.post(f"/entries/{eid}/image",
                    json={"filename": fn, "data_b64": png}, headers=KEY)
    assert r.status_code == 200, r.text
    try:
        for sid, text in ((s1, "sichtbarer Gegenstand"),
                          (s2, "zweiter sichtbarer Gegenstand")):
            client.put(
                f"/senses/{sid}/definitions",
                json={"lang": "de", "text": text}, headers=KEY)
            client.patch(
                f"/senses/{sid}/review",
                json={"valid": True, "label": "Gegenstand",
                      "word_class": "Substantiv", "description": text},
                headers=KEY)
        r = client.post(f"/senses/{s1}/images",
                        json={"filename": fn}, headers=KEY)
        assert r.status_code == 200, r.text
        rows = client.get(
            "/senses/image-queue", params={"language": "de", "limit": 200}
        ).json()["rows"]
        row = next(x for x in rows if x["sense_id"] == s2)
        assert row["reusable_image_count"] == 1
        assert row["reusable_images"] == [fn]
        assert row["reusable_from_sense_ids"] == [s1]
        assert row["entry_image_count"] >= 1
        assert fn in row["entry_images"]
    finally:
        (IMAGES_DIR / fn).unlink(missing_ok=True)


def test_bedeutungsbilder_koennen_aus_schwestersinn_wiederverwendet_werden():
    import base64
    from app.main import IMAGES_DIR
    eid = _eintrag("ReuseCopy", "de", "mehrdeutig")
    s1 = _sinn(eid, "Quelle")
    s2 = _sinn(eid, "Ziel")
    png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
           "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    fn = "reusecopy.png"
    r = client.post(f"/entries/{eid}/image",
                    json={"filename": fn, "data_b64": png}, headers=KEY)
    assert r.status_code == 200, r.text
    try:
        r = client.post(f"/senses/{s1}/images",
                        json={"filename": fn}, headers=KEY)
        assert r.status_code == 200, r.text
        r = client.post(
            f"/senses/{s2}/images/reuse",
            json={"source_sense_id": s1},
            headers=KEY,
        )
        assert r.status_code == 202, r.text
        assert r.json()["copied"] == 1
        senses = client.get(f"/entries/{eid}/senses").json()["senses"]
        assert next(x for x in senses if x["id"] == s2)["images"] == [fn]
    finally:
        (IMAGES_DIR / fn).unlink(missing_ok=True)
