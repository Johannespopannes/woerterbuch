"""Tests für die Sprecher-/Audio-Erweiterung (Piper mehrere Stimmen)."""
import os
import tempfile
from pathlib import Path

# Rate-Limits für Tests hochsetzen (muss vor app.main-Import passieren)
os.environ["RATE_WRITE_PER_MIN"] = "10000"
os.environ["RATE_WRITE_KEYED_PER_MIN"] = "10000"
os.environ["RATE_VOTE_PER_MIN"] = "10000"
os.environ["API_KEY"] = "test-key-audio"

import app.db as db
import app.main as main_mod
from app.main import app, API_KEY

from fastapi.testclient import TestClient

_tmp = tempfile.TemporaryDirectory()
db.DB_PATH = Path(_tmp.name) / "test.db"
_test_audio = Path(_tmp.name) / "audio"
_test_audio.mkdir(parents=True, exist_ok=True)
main_mod.AUDIO_DIR = _test_audio  # Modul-Konstante im Endpoint umlenken

client = TestClient(app)
KEY = {"X-API-Key": API_KEY} if API_KEY else {}


def _eintrag(word, lang):
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": word, "language": lang}]},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    rows = client.get(
        "/word-forms", params={"language": lang, "prefix": word}
    ).json()
    assert rows, rows
    return rows[0]["form_id"]


def test_stimmen_liste():
    r = client.get("/stimmen")
    assert r.status_code == 200
    data = {d["language"]: d for d in r.json()}
    # ar hat genau eine Stimme, tn keine (text-only)
    assert len(data["ar"]["voices"]) == 1
    assert data["ar"]["voices"][0]["key"] == "kareem"
    assert data["tn"]["voices"] == []
    # jede Sprache mit Stimmen hat genau einen Default
    for lang, d in data.items():
        if d["voices"]:
            assert sum(1 for v in d["voices"] if v["default"]) == 1
    assert len(data["de"]["voices"]) >= 2


def test_anhoeren_tn_404():
    _eintrag("دارصوت", "tn")
    r = client.get("/anhoeren", params={"word": "دارصوت", "language": "tn"})
    assert r.status_code == 404


def test_anhoeren_stimme_unbekannt():
    wid = _eintrag("HausAudio", "de")
    r = client.get("/anhoeren",
                   params={"word": "HausAudio", "language": "de", "voice": "xyz"})
    assert r.status_code == 404
    # bekannte Stimme, aber Cache-Datei fehlt -> Syntheseversuch -> 503
    # (kein Piper im Test) — vorher darf kein 500 aus Regexp/Validierung kommen
    r2 = client.get("/anhoeren",
                    params={"word": "HausAudio", "language": "de", "voice": "thorsten"})
    assert r2.status_code in (500, 503)


def test_anhoeren_gecached():
    wid = _eintrag("BaumAudio", "de")
    cache = _test_audio / f"de-{wid}-thorsten.wav"
    cache.write_bytes(b"RIFF-fake")
    r = client.get("/anhoeren",
                   params={"word": "BaumAudio", "language": "de", "voice": "thorsten"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")
    # arabisches Wort: Regex akzeptiert, Synthese fehlt -> 500/503, kein 400
    aid = _eintrag("بيت", "ar")
    r2 = client.get("/anhoeren",
                    params={"word": "بيت", "language": "ar"})
    assert r2.status_code in (500, 503)


def test_anhoeren_findet_audio_bei_getrennter_lexem_id():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "Lesartwort", "language": "de"}]},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "Lesartwort"}
    ).json()[0]
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO lexemes (language, lemma, source)"
            " VALUES ('de', 'Lesartwort', 'test')"
        )
        lex_id = cur.lastrowid
        conn.execute(
            "INSERT INTO readings (form_id, lexeme_id, source)"
            " VALUES (?, ?, 'test')",
            (form["form_id"], lex_id),
        )
        conn.execute(
            "INSERT INTO reading_audio (reading_id, voice, length_scale, filename)"
            " VALUES ((SELECT id FROM readings WHERE form_id = ? AND lexeme_id = ?),"
            " ?, ?, ?)",
            (form["form_id"], lex_id, "thorsten", 1.0, "de-lesartwort-thorsten.wav"),
        )
        conn.commit()
    finally:
        conn.close()
    (_test_audio / "de-lesartwort-thorsten.wav").write_bytes(b"RIFF-fake")
    r = client.get(
        "/anhoeren",
        params={"word": "Lesartwort", "language": "de", "voice": "thorsten"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")


def test_anhoeren_kann_gezielt_lexemgebundenes_audio_waehlen():
    r = client.post(
        "/word-forms/batch",
        json={"forms": [{"word": "MehrLesartAudio", "language": "de"}]},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    form = client.get(
        "/word-forms", params={"language": "de", "prefix": "MehrLesartAudio"}
    ).json()[0]
    conn = db.get_conn()
    try:
        lex_ids = []
        for lemma in ("MehrLesartAudio A", "MehrLesartAudio B"):
            cur = conn.execute(
                "INSERT INTO lexemes (language, lemma, source)"
                " VALUES ('de', ?, 'test')",
                (lemma,),
            )
            lex_id = cur.lastrowid
            lex_ids.append(lex_id)
            conn.execute(
                "INSERT INTO readings (form_id, lexeme_id, source)"
                " VALUES (?, ?, 'test')",
                (form["form_id"], lex_id),
            )
        conn.execute(
            "INSERT INTO reading_audio (reading_id, voice, length_scale, filename)"
            " VALUES ((SELECT id FROM readings WHERE form_id = ? AND lexeme_id = ?),"
            " ?, ?, ?)",
            (form["form_id"], lex_ids[0], "thorsten", 1.0, "de-mla-a.wav"),
        )
        conn.execute(
            "INSERT INTO reading_audio (reading_id, voice, length_scale, filename)"
            " VALUES ((SELECT id FROM readings WHERE form_id = ? AND lexeme_id = ?),"
            " ?, ?, ?)",
            (form["form_id"], lex_ids[1], "thorsten", 1.0, "de-mla-b.wav"),
        )
        conn.commit()
    finally:
        conn.close()
    (_test_audio / "de-mla-a.wav").write_bytes(b"RIFF-a")
    (_test_audio / "de-mla-b.wav").write_bytes(b"RIFF-b")
    r = client.get(
        "/anhoeren",
        params={"word": "MehrLesartAudio", "language": "de",
                "voice": "thorsten", "entry_id": lex_ids[1]},
    )
    assert r.status_code == 200
    assert r.content == b"RIFF-b"


def test_anhoeren_length_scale_validiert():
    wid = _eintrag("KatzeAudio", "de")
    r = client.get("/anhoeren",
                   params={"word": "KatzeAudio", "language": "de",
                           "length_scale": 9.0})
    assert r.status_code == 400


def test_stimme_bewerten_und_doppelvote():
    r = client.post("/stimme/bewerten",
                    json={"language": "de", "voice": "thorsten", "gut": True})
    assert r.status_code == 201
    r2 = client.post("/stimme/bewerten",
                     json={"language": "de", "voice": "thorsten", "gut": False})
    assert r2.status_code == 409
    r3 = client.post("/stimme/bewerten",
                     json={"language": "de", "voice": "unbekannt", "gut": True})
    assert r3.status_code == 404
    # Bilanz sichtbar
    data = {d["language"]: d for d in client.get("/stimmen").json()}
    th = [v for v in data["de"]["voices"] if v["key"] == "thorsten"][0]
    assert th["bewertung"]["gut"] == 1


def test_vorwaermen_braucht_key():
    r = client.post("/audio/vorwaermen", json={"language": "de"})
    assert r.status_code in (401, 403, 422)
