/* wb.js — gemeinsame Wörterbuch-Funktionen (siehe FUNKTIONSKATALOG.md).
   Jede Funktion genau einmal; Seiten rufen sie auf und passen nur die
   Darstellung an, nicht Texte oder Bewertungsregeln. Kein Build-Schritt. */
(function () {
  'use strict';
  const WB = window.WB = {};

  // ---------- Sprach-Metadaten ----------
  const NAMEN = { de: 'Deutsch', en: 'Englisch', fr: 'Französisch',
                  es: 'Spanisch', it: 'Italienisch',
                  ar: 'Arabisch', tn: 'Tunesisch', tlh: 'Klingonisch',
                  ru: 'Russisch', zh: 'Chinesisch', ja: 'Japanisch',
                  hi: 'Hindi' };
  // ADJ endet auf '-' → im Satz direkt an 'Wort' geheftet (Hindi-Wort)
  const ADJ = { de: 'deutsches', en: 'englisches', fr: 'französisches',
                es: 'spanisches', it: 'italienisches',
                ar: 'arabisches', tn: 'tunesisches', tlh: 'klingonisches',
                ru: 'russisches', zh: 'chinesisches', ja: 'japanisches',
                hi: 'Hindi-' };
  WB.sprachName = (l) => NAMEN[l] || l;
  WB.sprachAdj = (l) => ADJ[l] || (NAMEN[l] || l);

  // ---------- Kleine Helfer ----------
  WB.show = (el, on) => { el.style.display = on ? '' : 'none'; };

  // ---------- Flexion (dauerhaft sichtbar, mobil transponiert) ----------
  const SCHMAL = window.matchMedia('(max-width: 620px)');
  let letzteGrammatik = null;

  // Bei Groessenwechsel die letzte Grammatik-Karte neu rendern (Transposition)
  SCHMAL.addEventListener('change', () => {
    if (letzteGrammatik) WB.grammatikKarte(
      letzteGrammatik.els, letzteGrammatik.grammar,
      letzteGrammatik.wort, letzteGrammatik.lang);
  });

  function flexTabelle(zeilen, transponiert) {
    const vals = Object.values(zeilen);
    const istMatrix = vals.some(v => v && typeof v === 'object');
    const tab = document.createElement('table');
    if (!istMatrix) {
      for (const [k, v] of Object.entries(zeilen)) {
        const tr = document.createElement('tr');
        const th = document.createElement('th');
        th.textContent = k;
        const td = document.createElement('td');
        td.textContent = v;
        tr.append(th, td);
        tab.appendChild(tr);
      }
      return tab;
    }
    const reihen = Object.entries(zeilen);        // z. B. Singular/Plural
    const spalten = [...new Set(vals.filter(v => v && typeof v === 'object')
      .flatMap(v => Object.keys(v)))];
    const trh = document.createElement('tr');
    trh.appendChild(document.createElement('th'));
    const kopf = transponiert ? reihen.map(r => r[0]) : spalten;
    for (const s of kopf) {
      const th = document.createElement('th');
      th.textContent = s;
      trh.appendChild(th);
    }
    tab.appendChild(trh);
    const zeilenListe = transponiert
      ? spalten.map(s => [s, Object.fromEntries(reihen.map(([n, zv]) => [n, zv && zv[s]]))])
      : reihen;
    for (const [name, zv] of zeilenListe) {
      const tr = document.createElement('tr');
      const th = document.createElement('th');
      th.textContent = name;
      tr.appendChild(th);
      for (const s of (transponiert ? reihen.map(r => r[0]) : spalten)) {
        const td = document.createElement('td');
        td.textContent = (zv && zv[s]) || '—';
        tr.appendChild(td);
      }
      tab.appendChild(tr);
    }
    return tab;
  }

  // Rendert alle Blöcke (cases/tenses/comparison) ohne interne Feldnamen.
  WB.renderFlexion = function (box, flexion) {
    box.innerHTML = '';
    if (!flexion || typeof flexion !== 'object') return false;
    const bloecke = Object.values(flexion)
      .filter(v => v && typeof v === 'object');
    if (!bloecke.length) return false;
    for (const zeilen of bloecke) {
      box.appendChild(flexTabelle(zeilen, SCHMAL.matches));
    }
    return true;
  };

  // Baut Zeile + Flexion in eine Grammatik-Karte.
  // els: {zeile, flexwrap, flexbox}; grammar: {word_class, gender, article, lemma, flexion}
  WB.grammatikKarte = function (els, grammar, wort, lang) {
    if (!grammar) { WB.show(els.flexwrap, false); return; }
    letzteGrammatik = { els, grammar, wort, lang };
    const teile = [];
    if (grammar.article) teile.push(grammar.article);
    if (grammar.gender) {
      teile.push({ m: 'maskulin', f: 'feminin', n: 'neutrum' }[grammar.gender]
                 || grammar.gender);
    }
    if (grammar.word_class) teile.push(grammar.word_class);
    els.zeile.textContent = teile.join(' · ');
    if (grammar.lemma && grammar.lemma !== wort) {
      if (teile.length) els.zeile.appendChild(document.createTextNode(' · Grundform: '));
      else els.zeile.appendChild(document.createTextNode('Grundform: '));
      const a = document.createElement('a');
      a.href = '/worteintrag?' + new URLSearchParams({ word: grammar.lemma, lang });
      a.textContent = grammar.lemma;
      els.zeile.appendChild(a);
    }
    const hatFlex = WB.renderFlexion(els.flexbox, grammar.flexion);
    WB.show(els.flexwrap, hatFlex);
  };

  // ---------- Wort-Bewertung (drei Fälle) ----------
  WB.wortVote = async function (entryId, kind) {
    const r = await fetch('/wort/vote', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ entry_id: entryId, kind }),
    });
    return r.ok;
  };

  // ---------- Bild-Bewertung (eine Implementierung, zwei Flüsse) ----------
  // opts: {entryId, understood, image?, nonce?, kind?, session}
  //   session: 'wortseite' -> POST /wort/bildvote (Sitzungs-Modell)
  //            'bewerten'  -> POST /raten/vote (Einmal-Nonce-Modell)
  // liefert {ok, status}
  WB.bildVote = async function (opts) {
    let url, payload;
    if (opts.session === 'bewerten') {
      url = '/raten/vote';
      payload = { entry_id: opts.entryId, understood: opts.understood,
                  image: opts.image || null, kind: opts.kind || 'image',
                  nonce: opts.nonce };
    } else {
      url = '/wort/bildvote';
      payload = { entry_id: opts.entryId, understood: opts.understood,
                  image: opts.image || null };
    }
    const r = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    return { ok: r.ok || r.status === 409, status: r.status };
  };

  // Verbindliche Bildfrage und Antworten — ein Ort für alle Seiten.
  WB.BILD_FRAGEN = {
    frage: 'Versteht man das Bild?',
    ja: 'Ja',
    nein: 'Nein',
  };

  // ---------- Audio ----------
  WB.spielAudio = function (url, btn, idleLabel) {
    if (btn) {
      btn.disabled = true;
      const prev = btn.textContent;
      btn.textContent = '…';
      const fertig = () => {
        btn.disabled = false;
        btn.textContent = idleLabel || prev;
      };
      const a = new Audio(url);
      a.addEventListener('ended', fertig);
      a.addEventListener('error', fertig);
      a.play().catch(fertig);
      return;
    }
    new Audio(url).play().catch(() => {});
  };

  // Aussprache einer Lesart inkl. Anhören-Buttons.
  // opts: { anzahlLesarten, onPlay(entryId, pronunciationId, btn, idleLabel) }
  WB.renderLexAussprache = function (lex, opts) {
    opts = opts || {};
    const anzahl = opts.anzahlLesarten || 1;
    const onPlay = opts.onPlay;
    const rd = (lex.readings || []).find(x => (x.pronunciations || []).length)
      || (lex.readings || [])[0];
    if (!rd) return null;
    const prons = rd.pronunciations || [];
    const box = document.createElement('div');
    box.className = 'lex-aussprache';
    if (!prons.length) {
      if (anzahl <= 1) return null;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ton-klein';
      btn.textContent = '🔊 Lesart';
      btn.title = 'Diese Lesart anhören';
      btn.addEventListener('click', () => {
        if (onPlay) onPlay(lex.id, null, btn, '🔊 Lesart');
      });
      box.appendChild(btn);
      return box;
    }
    for (const pr of prons) {
      const s = document.createElement('span');
      s.className = 'transkript';
      s.appendChild(document.createTextNode(
        (pr.transcription || '') + (pr.note ? ' (' + pr.note + ')' : '')));
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ton-klein';
      btn.textContent = '🔊';
      btn.title = 'Diese Aussprache anhören';
      btn.addEventListener('click', () => {
        if (onPlay) onPlay(lex.id, pr.id || null, btn, '🔊');
      });
      s.appendChild(btn);
      box.appendChild(s);
    }
    return box;
  };

  // Wortdaten-Bundle laden (gemeinsamer Einstieg für Wortseiten).
  WB.fetchWortdaten = async function (wort, language) {
    const r = await fetch('/wortdaten?' + new URLSearchParams({
      word: wort, language: language,
    }));
    if (!r.ok) return null;
    return r.json();
  };

  // ---------- Text / Bedeutungen / Medien / Übersetzungen ----------
  const STOP = new Set(('der die das den dem des ein eine und oder aber mit von zu '
    + 'in im an auf aus bei nach über als auch nicht ich du er sie es wir ihr man '
    + 'sich so wie wenn dann noch schon zum zur vom').split(' '));

  WB.stripWortart = function (t) {
    const m = String(t).match(/^\s*[\p{L}][\p{L}\s,()]{0,30}?:\s+(.*)$/us);
    return m ? m[1] : t;
  };

  WB.linkifyInto = function (el, text, lang) {
    el.innerHTML = '';
    for (const tok of String(text).split(/(\s+)/)) {
      const clean = tok.replace(/[^\p{L}\p{N}-]/gu, '');
      if (clean.length >= 3 && !STOP.has(clean.toLowerCase())) {
        const a = document.createElement('a');
        a.className = 'wref';
        a.textContent = tok;
        a.href = '/worteintrag?' + new URLSearchParams({ word: clean, lang: lang });
        el.appendChild(a);
      } else {
        el.appendChild(document.createTextNode(tok));
      }
    }
  };

  // Mehrsprachige Texte mit Sprach-Chips. codes: {lang: text};
  // quelle: {lang: herkunft}; pageLang: aktive Seitensprache.
  WB.sprachUmschalter = function (box, codes, quelle, pageLang) {
    box.innerHTML = '';
    const keys = Object.keys(codes || {});
    if (!keys.length) return;
    const pEl = document.createElement('p');
    pEl.className = 'def';
    const chips = document.createElement('div');
    chips.className = 'schriften';
    let aktuell = codes[pageLang] !== undefined ? pageLang
      : (codes.de !== undefined ? 'de' : keys[0]);
    const quellTitel = (c) => {
      const s = (quelle && quelle[c]) || '';
      if (s.startsWith('translate:'))
        return 'Übersetzung aus ' + (WB.sprachName(s.slice(10)) || s.slice(10));
      return {
        legacy: 'Bestandsdefinition', harvester: 'Modell (de)',
        'define-own': 'Modell (Eintragssprache)',
        'legacy-checked': 'Geprüfter Bestand',
        model: 'Modell', harvest: 'Ernte',
        'translation-carrier': 'Platzhalter (vorläufig)',
      }[s] || (s || '');
    };
    const render = () => {
      WB.linkifyInto(pEl, WB.stripWortart(codes[aktuell]), pageLang || aktuell);
      for (const c of chips.children)
        c.classList.toggle('aktiv', c.dataset.l === aktuell);
    };
    if (keys.length > 1) {
      for (const c of keys) {
        const a = document.createElement('a');
        a.textContent = WB.sprachName(c) || c;
        a.dataset.l = c;
        a.href = '#';
        const t = quellTitel(c);
        if (t) a.title = t;
        a.addEventListener('click', (ev) => {
          ev.preventDefault(); aktuell = c; render();
        });
        chips.appendChild(a);
      }
    }
    box.appendChild(pEl);
    if (chips.children.length) box.appendChild(chips);
    render();
  };

  // Bedeutungsbilder (Medien einer Sinn-Ebene).
  WB.renderSinnMedien = function (images, opts) {
    opts = opts || {};
    const list = images || [];
    if (!list.length) return null;
    const ib = document.createElement('div');
    ib.className = 'sinn-bilder';
    for (const fn of list) {
      const img = document.createElement('img');
      img.src = '/bilder/' + fn;
      img.alt = opts.alt || 'Bild zur Bedeutung';
      img.title = fn;
      img.loading = 'lazy';
      if (opts.onClick) img.addEventListener('click', () => opts.onClick(fn, img));
      ib.appendChild(img);
    }
    return ib;
  };

  // Übersetzungschips einer Bedeutung.
  WB.renderUebersetzungen = function (translations) {
    const list = translations || [];
    if (!list.length) return null;
    const tdiv = document.createElement('div');
    tdiv.className = 'schriften uebersetzungen';
    for (const t of list) {
      const a = document.createElement('a');
      a.textContent = (t.approx ? '≈ ' : '') + t.word + ' ' +
        String(t.language || '').toUpperCase();
      a.href = '/worteintrag?' + new URLSearchParams({
        word: t.word, lang: t.language,
      });
      if (t.approx)
        a.title = 'Ungefähre Entsprechung, keine 1:1-Übersetzung';
      else if (t.source && String(t.source).startsWith('verify:'))
        a.title = 'Gegengeprüfte Übersetzung';
      else if (t.source)
        a.title = 'Modell-Vorschlag, noch nicht gegengeprüft';
      tdiv.appendChild(a);
    }
    return tdiv;
  };

  // Beleg-/Herkunftslinks einer Bedeutung.
  WB.renderSinnLinks = function (links) {
    const list = links || [];
    if (!list.length) return null;
    const ul = document.createElement('ul');
    ul.className = 'evi';
    const namen = {
      wiktionary: 'Wiktionary', wikipedia: 'Wikipedia',
      dwds: 'DWDS', wortbildung: 'Wortbildung', etymologie: 'Herkunft',
    };
    for (const l of list) {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = l.url;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = namen[l.kind] || l.kind;
      if (l.source && String(l.source).startsWith('vermutung:')) {
        a.textContent = '⚠ ' + a.textContent;
        a.title = 'Vermutung (unbelegt): ' + (l.claim || '');
      } else if (l.claim) {
        a.title = 'Belegt: ' + l.claim;
      }
      li.appendChild(a);
      ul.appendChild(li);
    }
    return ul;
  };

  // Eine Bedeutung (Sinn) aus dem Bundle.
  // opts: { pageLang, fokusLabel }
  WB.renderSinn = function (s, opts) {
    opts = opts || {};
    const d = document.createElement('div');
    d.className = 'sinn';
    if (opts.fokusLabel && s.label === opts.fokusLabel) {
      d.style.cssText = 'outline:2px solid var(--accent);'
        + 'outline-offset:4px;border-radius:4px';
    }
    const h3 = document.createElement('h3');
    h3.className = 'sinnlabel';
    h3.textContent = s.label + (s.word_class ? ' · ' + s.word_class : '');
    d.appendChild(h3);
    const sd = {};
    for (const [lc, t] of Object.entries(s.definitions || {}))
      if (String(t || '').trim()) sd[lc] = t;
    if (Object.keys(sd).length) {
      const db = document.createElement('div');
      WB.sprachUmschalter(db, sd, s.def_sources || {}, opts.pageLang);
      d.appendChild(db);
    }
    if (s.status === 'provisional') {
      const b = document.createElement('span');
      b.className = 'statusbadge';
      b.textContent = 'vorläufig';
      d.appendChild(b);
    }
    const medien = WB.renderSinnMedien(s.images, {
      alt: 'Bild zur Bedeutung „' + (s.label || '') + '“',
    });
    if (medien) d.appendChild(medien);
    const ueb = WB.renderUebersetzungen(s.translations);
    if (ueb) d.appendChild(ueb);
    const links = WB.renderSinnLinks(s.links);
    if (links) d.appendChild(links);
    return d;
  };

  // Bedeutungsblock einer Lesart.
  // opts: { pageLang, fokusLabel, title, id }
  WB.renderBedeutungen = function (sinne, opts) {
    opts = opts || {};
    const list = sinne || [];
    if (!list.length) return null;
    const card = document.createElement('div');
    if (opts.id) card.id = opts.id;
    const h = document.createElement('h2');
    h.className = 'sec';
    h.textContent = opts.title || 'Bedeutungen';
    card.appendChild(h);
    const box = document.createElement('div');
    for (const s of list) box.appendChild(WB.renderSinn(s, opts));
    card.appendChild(box);
    return card;
  };

  // Lesart-Galerie (Hauptbild + Thumbs). opts: { main, gallery, alt, onVote? }
  WB.renderLexMedien = function (images, opts) {
    opts = opts || {};
    const main = (images && images.main) || null;
    if (!main) return null;
    const bildbox = document.createElement('div');
    bildbox.className = 'bildbox';
    const hb = document.createElement('img');
    hb.className = 'wbild';
    hb.alt = opts.alt || 'Bild zur Lesart';
    hb.src = '/bilder/' + main;
    bildbox.appendChild(hb);
    const g = document.createElement('div');
    g.className = 'galerie';
    for (const fn of (images.gallery || [])) {
      const img = document.createElement('img');
      img.src = '/bilder/' + fn;
      img.title = fn + ' — antippen zum Vergrößern';
      img.loading = 'lazy';
      img.addEventListener('click', () => { hb.src = img.src; });
      g.appendChild(img);
    }
    if (g.children.length) bildbox.appendChild(g);
    if (typeof opts.onBuildVote === 'function') {
      const voteEl = opts.onBuildVote(main);
      if (voteEl) bildbox.appendChild(voteEl);
    }
    return bildbox;
  };
})();
