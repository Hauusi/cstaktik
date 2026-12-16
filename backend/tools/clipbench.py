"""Testbank für den Clipper: schneidet mit echten Spielclips und den Deezer-Hörproben vieler Songs komplette Edits
(derselbe Weg wie auf dem Server: make_beat mit Songname und Drop) und misst, was man sieht und hört.

Aufruf (aus backend/):  python tools/clipbench.py --clips a.mp4 b.mp4 ... [--only 3,7] [--measure-only]
Braucht Netz zu api.deezer.com, cdnt-preview.dzcdn.net, lrclib.net und (für die Spracherkennung) huggingface.co.
Hörproben, Videos und Messwerte landen in data/bench/ (nicht im Repo). Gibt keine Songtexte aus, nur Zahlen.

Aufbau je Song: Die Hörprobe (30 s) wird an ihre Stelle im Song gelegt (Stelle über LRCLIB + Erkennung), davor und
danach Stille, so lang wie der ganze Song. Drop auf einen Zeilenanfang ~10 s in der Hörprobe, Musik 8 s davor (wie
preview.INTRO_S). Gemessen wird gegen eine zweite, unabhängige Erkennung (Whisper ohne Songtext-Vorgabe) auf der
getrennten Gesangsspur."""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cstaktik import lrclib  # noqa: E402
from cstaktik import memeclip as m  # noqa: E402

OUT = ROOT / "data" / "bench"
SONGS = [  # verschiedene Tempi, Gesangsarten, Sprachen; die ersten aus Nutzer-Clips
    "Kesha Cannibal", "Justin Bieber Beauty and a Beat", "Lady Gaga Paparazzi", "Childish Gambino Heartbeat",
    "The Weeknd Blinding Lights", "Eminem Rap God", "Eminem Lose Yourself", "Travis Scott SICKO MODE",
    "Imagine Dragons Believer", "Linkin Park Numb", "Kanye West Stronger", "Daft Punk One More Time",
    "Avicii Wake Me Up", "Pitbull Timber", "LMFAO Party Rock Anthem", "Rihanna Diamonds", "Billie Eilish bad guy",
    "Lil Nas X INDUSTRY BABY", "Kendrick Lamar HUMBLE.", "Capital Bra Cherry Lady", "Apache 207 Roller",
    "Rammstein Du hast", "Juice WRLD Lucid Dreams", "Post Malone rockstar", "Drake God's Plan", "Doja Cat Say So",
    "Dua Lipa Levitating", "Bad Bunny Tití Me Preguntó", "Busta Rhymes Look At Me Now", "Shakira Hips Don't Lie",
]
UA = {"User-Agent": lrclib.UA}
INTRO = 8.0       # wie preview.INTRO_S
DROP_IN = 10.0    # Drop so weit in der Hörprobe (Zeilenanfang in der Nähe)

# Grenzen: ab hier gilt ein Song als nicht bestanden (Begründung je Wert in STATUS.md, Abschnitt Testbank)
LIMITS = {"cov": 0.75, "match": 0.9, "sync_bad": 0.1, "stale": 0.8, "short": 0, "punct": 0,
          "subs": 0, "tp": -1.0, "gaps": 0, "drop_off": 0.25}


def _get(url: str, timeout: float = 15.0) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def deezer(q: str) -> dict | None:
    d = json.loads(_get("https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 5})))
    for x in d.get("data") or []:
        if x.get("preview"):
            return {"title": x["title"], "artist": x["artist"]["name"], "duration": x["duration"],
                    "preview": x["preview"]}
    return None


DROP_V = 2  # Fassung der Drop-Wahl (zwischengespeicherte Songs werden bei Änderung neu gewählt)


def choose_drop(hit: dict, off: float, pdur: float) -> float:
    """Drop auf einen Zeilenanfang, vor dem im Text-Teil gesungen wird (mind. 2 Zeilen in den 8 s davor; Song 3: an
    der festen Stelle nur Musik, der Clip hatte zu Recht keinen Text und prüfte nichts), mit Abstand zum Ende der
    Hörprobe (danach ist die Datei stumm; Song 16: Lücke bei 6,98 s war das Probe-Ende)."""
    lt = [t for t, _ in hit["lines"]]
    starts = [t for t in lt if off + INTRO + 0.5 <= t <= off + pdur - 8
              and sum(1 for u in lt if t - INTRO + 0.5 <= u < t - 0.5) >= 2]
    return min(starts, key=lambda t: abs(t - off - DROP_IN)) if starts else off + DROP_IN


def setup(name: str, d: Path) -> dict:
    """Hörprobe holen, Stelle im Song bestimmen, Musikdatei in Songlänge bauen. Ergebnis wird zwischengespeichert."""
    meta_p = d / "meta.json"
    if meta_p.exists():
        meta = json.loads(meta_p.read_text())
        if meta.get("drop_v") != DROP_V and meta.get("mode") == "ganzer Song":  # Drop-Wahl geändert: nur sie neu
            hit = lrclib.fetch(meta["query"], meta["deezer_s"])
            drop = choose_drop(hit, meta["offset"], meta["preview_s"])
            meta.update(drop_at=round(drop, 3), music_ss=round(drop - INTRO, 3), drop_v=DROP_V)
            meta_p.write_text(json.dumps(meta, indent=1))
        return meta
    d.mkdir(parents=True, exist_ok=True)
    dz = deezer(name)
    if not dz:
        raise RuntimeError("Deezer: keine Hörprobe")
    pv = d / "preview.mp3"
    pv.write_bytes(_get(dz["preview"]))
    pdur = m.duration(str(pv))
    query = f"{dz['title']} {dz['artist']}"
    hit = lrclib.fetch(query, dz["duration"])
    meta = {"name": name, "query": query, "deezer_s": dz["duration"], "preview_s": round(pdur, 2),
            "lrclib": bool(hit), "lrclib_s": hit and hit.get("duration")}
    off = None
    if hit:
        tw = lrclib.timed_words(hit["lines"])
        sung = m.sung_words(str(pv), 0.0, pdur, None)
        off, sup, _ = lrclib.vote_offset(tw, sung, 0.0)
        meta["offset_support"] = sup
    song_len = float(hit["duration"]) if hit and hit.get("duration") else float(dz["duration"])
    if off is not None and 0 <= off and off + pdur <= song_len + 1:
        # Hörprobe an ihre Stelle im Song, Stille davor/danach: Datei so lang wie der Song (wie ein Nutzer-Upload)
        music = d / "song.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-t", f"{off:.3f}", "-i",
                        "anullsrc=r=44100:cl=stereo", "-i", str(pv), "-filter_complex",
                        f"[1:a]aresample=44100,aformat=channel_layouts=stereo[p];[0:a][p]concat=n=2:v=0:a=1,"
                        f"apad=whole_dur={song_len:.3f}", "-c:a", "aac", "-b:a", "256k", str(music)], check=True)
        drop = choose_drop(hit, off, pdur)
        meta.update(mode="ganzer Song", offset=round(off, 2), music=str(music))
    else:  # Stelle nicht gefunden: Hörprobe selbst als Ausschnitt (der andere Weg auf dem Server)
        drop = DROP_IN
        meta.update(mode="Ausschnitt", offset=None, music=str(pv))
    meta.update(drop_at=round(drop, 3), music_ss=round(drop - INTRO, 3), drop_v=DROP_V)
    meta_p.write_text(json.dumps(meta, indent=1))
    return meta


def _ref(music: str, v0: float, total: float) -> list[tuple[float, float, str]]:
    """Zweite Erkennung ohne Songtext-Vorgabe: (Beginn, Ende, Wort) in Videozeit."""
    out = []
    for w in m.sung_words(music, v0, total, None) or []:
        tm, txt = w.split(":", 1)
        a, b = (float(x) for x in tm.split("-"))
        out.append((a, b, lrclib._norm(txt)))
    return out


def gaps(path: str, total: float) -> list[float]:
    """Stellen, an denen der Ton im Video wegbricht: 20-ms-Pegel mind. 60 ms lang 25 dB unter dem Umfeld (1 s)."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(raw, np.float32)
    n = 320
    k = len(x) // n
    if k < 10:
        return []
    db = 20 * np.log10(np.sqrt((x[:k * n].reshape(k, n) ** 2).mean(1)) + 1e-9)
    out, run = [], 0
    for i in range(k):
        t = i * 0.02
        lo, hi = max(0, i - 25), min(k, i + 25)
        env = float(np.median(db[lo:hi]))
        low = db[i] < max(-45.0, env - 25.0) and 0.2 <= t <= total - 0.5
        run = run + 1 if low else 0
        if run == 3:
            out.append(round(t - 0.04, 2))
    return out


def _like(a: str, b: str) -> bool:
    """Gleiches Wort, anders geschrieben oder gehört (ähnlich genug)."""
    import difflib

    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.6


def _silent(music: str, t: float) -> bool:
    """Ist der Song selbst an Stelle ``t`` (s in der Datei) still (unter −50 dB über 0,2 s)?"""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t - 0.05, 0):.3f}", "-t", "0.2", "-i", music, "-vn",
                          "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True).stdout
    x = np.frombuffer(raw, np.float32)
    return len(x) == 0 or 20 * np.log10(float(np.sqrt((x ** 2).mean())) + 1e-9) < -50.0


def _env(path: str, ss: float, d: float) -> np.ndarray:
    """Pegel je 20 ms (dB) ab ``ss``."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{ss:.3f}", "-t", f"{d:.3f}", "-i", path, "-vn", "-ac", "1",
                          "-ar", "16000", "-f", "f32le", "-"], capture_output=True).stdout
    x = np.frombuffer(raw, np.float32)
    k = len(x) // 320
    return 20 * np.log10(np.sqrt((x[:k * 320].reshape(k, 320) ** 2).mean(1)) + 1e-9)


def _dips(env: np.ndarray, t: float) -> bool:
    """Bricht der Song selbst bei ``t`` ein (wie ``gaps``: 25 dB unter dem Umfeld von 1 s)?"""
    i = int(round(t / 0.02))
    if not 0 <= i < len(env):
        return False
    lo, hi = max(0, i - 25), min(len(env), i + 25)
    return float(env[max(0, i - 2):i + 4].min()) < max(-45.0, float(np.median(env[lo:hi])) - 25.0)


FR = 0.02  # Raster der Gesangs-Messung (s)
VOCALISE = {"oh", "ooh", "ah", "aah", "uh", "mm", "mmm", "hmm", "eh", "woah", "whoa"}  # Laute ohne Text
REF_TOL = 0.5  # Zeit-Unschärfe der zweiten Erkennung (wie beim Sync: erst darüber ein grober Fehler)


def voice(music: str, v0: float, total: float) -> np.ndarray | None:
    """Gesang aktiv je 20 ms (getrennte Gesangsspur): Pegel höchstens 20 dB unter dem lauten Gesang (95. Perzentil)
    und über −45 dBFS. Unabhängig von jeder Erkennung."""
    from cstaktik import vocals

    x = vocals.vocals_16k(music, v0, total)
    if x is None:
        return None
    n = int(16000 * FR)
    k = len(x) // n
    db = 20 * np.log10(np.sqrt((x[:k * n].reshape(k, n) ** 2).mean(1)) + 1e-9)
    return db > max(float(np.percentile(db, 95)) - 20.0, -45.0)


def _cached_ref(meta: dict, out: Path, v0: float, total: float) -> tuple[list, np.ndarray | None]:
    """Zweite Erkennung und Gesangsspur je Ausschnitt nur einmal rechnen (hängen nur von Song und Stelle ab)."""
    cp = out.parent / "ref.json"
    key = [meta["music"], round(v0, 3), round(total, 3)]
    if cp.exists():
        c = json.loads(cp.read_text())
        if c.get("key") == key:
            return [tuple(x) for x in c["ref"]], (np.array(c["act"], bool) if c["act"] is not None else None)
    ref = _ref(meta["music"], v0, total)
    act = voice(meta["music"], v0, total)
    cp.write_text(json.dumps({"key": key, "ref": ref, "act": act.tolist() if act is not None else None}))
    return ref, act


def _lyric_match(meta: dict, shown: list[str], heard: list[str]) -> float | None:
    """Steht der richtige Teil des Songs da? Ähnlichkeit (Buchstaben) zwischen gezeigtem und gehörtem Text, geteilt
    durch die beste Ähnlichkeit irgendeines gleich langen Stücks aus dem ganzen Songtext. 1,0: kein Teil des Songs
    passt besser zum Gehörten als der gezeigte; falscher Teil: deutlich darunter. Verhörer der zweiten Erkennung
    (Song 25: eine Zeile als ähnlich klingende andere Wörter gehört) treffen alle Stücke
    gleich und fallen so heraus. None ohne Songtext."""
    import difflib

    if len(shown) < 4 or len(heard) < 3:
        return None
    hit = lrclib.fetch(meta["query"], m.duration(meta["music"]))
    if not hit:
        return None
    allw = [x for x in (lrclib._norm(w) for _, _, w in lrclib.timed_words(hit["lines"])) if x]
    n = len(shown)
    if len(allw) < n:
        return None
    h = " ".join(heard)

    def sim(ws):
        return difflib.SequenceMatcher(None, " ".join(ws), h, autojunk=False).ratio()

    best = max(sim(allw[k:k + n]) for k in range(len(allw) - n + 1))
    return round(min(sim(shown) / best, 1.0), 2) if best > 0 else None


def measure(meta: dict, out: Path, v0: float, r: dict) -> dict:
    lyr = m.load_lyrics(out)
    total, drop = lyr["total"], lyr.get("drop") or lyr["total"]
    shown = m.preview_words(lyr)
    subs = [x for x in shown if x.get("sub")]
    big = [x for x in shown if not x.get("sub")]
    ref, act = _cached_ref(meta, out, v0, total)
    toks = [(x["a"], lrclib._norm(t), i, k) for i, x in enumerate(big) for k, t in enumerate(x["txt"].split())]
    # Text-Treffer: gezeigte Wörter, die die zweite Erkennung in der Nähe auch hört (falscher Songteil -> niedrig);
    # deren Wortzeiten sind am Zeilenanfang unzuverlässig (kleben am Abschnittsbeginn), darum 2 s Spielraum
    mp = lrclib.fuzzy_align([(a, t) for a, t, _, _ in toks], [(a, t) for a, _, t in ref], 2.0)
    matched_ref = set(mp.values())
    pre_tok = [j for j, (a, t, _, _) in enumerate(toks) if a < drop - 0.2 and len(t) >= 2]
    res = {"words_shown": len(big), "subs": len(subs), "ref_words": len(ref),
           "ref_pre": sum(1 for a, _, w in ref if a < drop - 0.2 and len(w) >= 2)}
    # alter Wert (Anteil wiedergefundener Wörter) nur als Info: Verhörer der zweiten Erkennung drückten ihn bei
    # richtigem Text unter die Grenze (Songs 08, 15, 17, 25: Text und Zeiten stimmten, Wörter anders gehört)
    res["heard"] = round(sum(1 for j in pre_tok if j in mp) / len(pre_tok), 2) if len(pre_tok) >= 4 else None
    t_first = min((toks[j][0] for j in pre_tok), default=0.0)
    # gehört ab knapp vor dem ersten gezeigten Wort: fehlende Wörter davor misst die Abdeckung, nicht der Treffer.
    # Ende des gehörten Texts bis REF_TOL um die Grenze des gezeigten, die beste Übereinstimmung zählt: so weit streuen
    # die Zeiten der zweiten Erkennung (Song 02: Wort direkt auf dem Drop, CTC-Modell und Tool-Erkennung 5,36/5,34 s,
    # zweite Erkennung 4,94 s; zählte als gehört, aber nicht gezeigt)
    cut = drop - 0.2
    ends = sorted({cut - REF_TOL, cut, cut + REF_TOL} | {a for a, _, _ in ref if abs(a - cut) < REF_TOL})
    ms = [_lyric_match(meta, [toks[j][1] for j in pre_tok], [w for a, _, w in ref if t_first - 0.25 <= a < e and w])
          for e in ends]
    res["match"] = max((x for x in ms if x is not None), default=None)
    if act is not None:
        fr = np.arange(len(act)) * FR
        on = np.zeros(len(act), bool)
        for x in big:
            on |= (fr >= x["a"]) & (fr < x["end"])
        # Gesang ohne Worte vor dem ersten gehörten Wort zählt nicht (Songs 00, 26: Stimm-Effekte am Anfang, weder die
        # zweite Erkennung noch das CTC-Modell hören dort Wörter, LRCLIB hat dort keine Zeile)
        # Ein Laut wie "oh" ist ein Stimm-Effekt, kein Text (Song 26, Testbank-Lauf 6: Video kürzer, gleiche Musik; die
        # zweite Erkennung hörte dann bei 0,6 s "oh", vorher dort nichts; Abdeckung 1,0 -> 0,6 bei gleichem Text)
        lex0 = min((a for a, _, w in ref if w and w not in VOCALISE), default=0.3)
        pre = (fr >= max(0.3, lex0 - 0.1)) & (fr < drop - 0.2)
        # Abdeckung: Anteil der Gesangszeit im Text-Teil, in der ein großes Wort steht
        res["cov"] = round(float((act & on & pre).sum() / max((act & pre).sum(), 1)), 2) if (act & pre).sum() > 50 \
            else None
    # Sync: Einblendung gegen die zweite Erkennung. Deren Wortzeiten streuen um 0,1-0,3 s (Song 1: dort früher am
    # Nutzer-Clip Bild für Bild 0-0,07 s gemessen, die Erkennung sagt bis 0,34 s), darum zählen nur grobe Fehler über
    # 0,5 s (falsche Zeile, ganze Zeile verschoben; so sah der Nutzer-Fehler "asynchron" aus: 0,8 s). Erkannte Wörter
    # über 1 s Länge kleben an einem Abschnittsbeginn und zählen nicht (Song 0: 0,0-1,52 s, 1,52-4,10 s).
    # Erkannte Wörter bei 0,00 kleben am Ausschnittsbeginn (Song 07: ein Ruf bei 0,00 erkannt, gesungen bei 0,44 laut
    # Gesangsspur und CTC-Modell). Bei wiederholten Wörtern (derselbe Ruf dreimal) zählt das nächste gleiche Wort, die
    # Zuordnung allein griff dort ein späteres
    def _sync(j):
        a, t = toks[j][0], toks[j][1]
        near = [y[0] for y in ref if y[0] >= 0.05 and y[1] - y[0] <= 1.0 and _like(y[2], t) and abs(y[0] - a) <= 2.0]
        return min((a - y for y in near), key=abs) if near else None

    ds = [d for d in (_sync(j) for j in mp if toks[j][3] == 0 and ref[mp[j]][0] >= 0.05) if d is not None]
    res["sync_worst"] = [(toks[j][0], round(d, 2)) for j in mp if toks[j][3] == 0 and ref[mp[j]][0] >= 0.05
                         for d in [_sync(j)] if d is not None and abs(d) > 0.5]
    res["sync_med"] = round(statistics.median(abs(x) for x in ds), 3) if ds else None
    # ein einzelner Ausreißer ist Streuung der Erkennung (Song 14: ein Wort über die Pause gezogen), erst ab zweien
    n_bad = sum(1 for x in ds if abs(x) > 0.5)
    res["sync_bad"] = (round(n_bad / len(ds), 2) if n_bad >= 2 else 0.0) if len(ds) >= 4 else None
    res["sync_n"] = len(ds)
    # stehen gebliebene Wörter: im Text-Teil begonnen und noch zu sehen (auch über den Drop), während schon ein anderes,
    # nicht gezeigtes Wort gesungen wird
    stale = 0.0
    for i, x in enumerate(big):
        if x["a"] >= drop - 0.2:
            continue
        own = {toks[j][1] for j in range(len(toks)) if toks[j][2] == i}
        # eigenes Wort anders gehört (Song 7: gezeigt ein Ruf, erkannt derselbe Ruf anders geschrieben) zählt nicht
        own_j = "".join(sorted(own, key=len)[-1:])

        def split_of_own(k):  # Teil eines anders zerlegten eigenen Worts (Song 08: gezeigt eins, gehört zwei)
            import difflib

            return any(difflib.SequenceMatcher(None, ref[k2][2] + ref[k2 + 1][2], own_j).ratio() >= 0.8
                       for k2 in (k - 1, k) if 0 <= k2 < len(ref) - 1)

        later = [y for k, y in enumerate(ref) if x["a"] + 0.3 <= y[0] < x["end"]
                 and len(y[2]) >= 2 and not any(_like(y[2], o) for o in own) and k not in matched_ref
                 and not split_of_own(k)]
        if later:
            stale = max(stale, x["end"] - later[0][0])
    res["stale"] = round(stale, 2)
    res["across"] = sum(1 for x in big if x["a"] < drop - 0.05 and x["end"] > drop + 0.1)  # nur Info
    res["short"] = sum(1 for x in big if x["end"] - x["a"] < 0.15)  # unter 5 Bildern (30 fps) kaum lesbar
    res["min_s"] = round(min((x["end"] - x["a"] for x in big), default=0), 2)
    # nur am Wortende (G.O.D ist ein Wort, Song 24)
    res["punct"] = sum(1 for x in big if any(t[-1] in ",.;:" for t in x["txt"].split() if t))
    res["tp"] = m.true_peak(str(out))
    # nur Lücken, die nicht schon im Song sind: Musik dort still oder der Song bricht an derselben Stelle genauso ein
    # (Songs 03, 16: Stopps im Rhythmus, Video und Song 20-ms-genau gleich, bis -66 dB)
    song_env = _env(meta["music"], v0, total)
    res["gaps"] = [t for t in gaps(str(out), total) if not _silent(meta["music"], v0 + t) and not _dips(song_env, t)]
    res["lufs"] = m.loudness(str(out))
    res["source"], res["note"] = r.get("lyrics_source"), (r.get("lyrics_note") or "")[:300]
    res["drop"], res["total"] = drop, total
    return res


def verdict(res: dict) -> list[str]:
    bad = []
    for k in ("cov", "match"):
        if res.get(k) is not None and res[k] < LIMITS[k]:
            bad.append(f"{k} {res[k]}")
    for k in ("sync_bad", "stale"):
        if res.get(k) is not None and res[k] > LIMITS[k]:
            bad.append(f"{k} {res[k]}")
    for k in ("short", "punct", "subs"):
        if res.get(k):
            bad.append(f"{k} {res[k]}")
    if res.get("tp") is not None and res["tp"] > LIMITS["tp"]:
        bad.append(f"tp {res['tp']}")
    if res.get("gaps"):
        bad.append(f"gaps {res['gaps']}")
    if res.get("drop_off") is not None and abs(res["drop_off"]) > LIMITS["drop_off"]:
        bad.append(f"drop_off {res['drop_off']}")
    if not res.get("words_shown") and (res.get("ref_pre") or 0) >= 4:  # nur, wo auch Wörter gesungen werden
        bad.append("kein Text")
    return bad


def run_song(i: int, name: str, clips: list[str], measure_only: bool) -> dict:
    d = OUT / f"{i:02d}"
    meta = setup(name, d)
    out = d / "out.mp4"
    rp = d / "result.json"
    if measure_only and rp.exists():
        r = json.loads(rp.read_text())
    else:
        cap: dict = {}
        orig = m.plan_clean

        def pc(*a, **k):
            pl = orig(*a, **k)
            cap["shift"] = pl.get("music_shift", 0.0)
            return pl

        m.plan_clean = pc
        t0 = time.time()
        try:
            r = m.make_beat(clips, meta["music"], str(out), music_ss=meta["music_ss"], song=meta["query"],
                            drop_at=meta["drop_at"], fmt="hoch", style="hart")
        finally:
            m.plan_clean = orig
        r = {k: v for k, v in r.items() if k in ("lyrics_source", "lyrics_note", "words", "drop", "seconds", "bpm",
                                                 "music_ss")}
        r["shift"], r["render_s"] = cap.get("shift", 0.0), round(time.time() - t0)
        rp.write_text(json.dumps(r, indent=1, default=str))
    # tatsächlicher Musikstart aus dem Tool (Drop-Ausrichtung verschiebt ihn), sonst wie geplant
    v0 = r["music_ss"] if r.get("music_ss") is not None else meta["music_ss"] + r["shift"]
    res = measure(meta, out, v0, r)
    # Bild-Drop gegen hörbaren Drop (Videozeit): Song 26 vorher 2,5 s auseinander
    res["drop_off"] = round(res["drop"] - (meta["drop_at"] - v0), 3) if res.get("drop") is not None else None
    res.update(mode=meta["mode"], bpm=r.get("bpm"), render_s=r.get("render_s"))
    res["fail"] = verdict(res)
    (d / "measure.json").write_text(json.dumps(res, indent=1, default=str))
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", nargs="+", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--measure-only", action="store_true")
    a = ap.parse_args()
    only = {int(x) for x in a.only.split(",") if x.strip()}
    rows = []
    for i, name in enumerate(SONGS):
        if only and i not in only:
            continue
        try:
            res = run_song(i, name, a.clips, a.measure_only)
        except Exception as e:  # noqa: BLE001 - ein kaputter Song hält die Testbank nicht an
            traceback.print_exc()
            res = {"fail": [f"Fehler: {type(e).__name__}: {str(e)[:200]}"]}
        rows.append((i, name, res))
        keys = ("mode", "bpm", "words_shown", "cov", "match", "sync_med", "sync_bad", "stale", "across", "short",
                "tp", "drop_off", "total", "render_s")
        print(f"{i:02d} {name[:28]:28s} " + " ".join(f"{k}={res.get(k)}" for k in keys)
              + ("  OK" if not res["fail"] else "  FEHLER " + "; ".join(res["fail"])), flush=True)
    ok = sum(1 for *_, r in rows if not r["fail"])
    print(f"bestanden {ok} von {len(rows)}")
    (OUT / "summary.json").write_text(json.dumps([{"i": i, "name": n, **r} for i, n, r in rows], indent=1,
                                                 default=str))


if __name__ == "__main__":
    main()
