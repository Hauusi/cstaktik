"""Wort-Testbank: misst nur den Songtext-Weg des Clippers (memeclip.lyric_words), ohne Videoschnitt.

Aufruf (aus backend/):
  python tools/wordbench.py --prepare [--only 3,7]     Erkennungen einmal rechnen und merken (~2 min je Song)
  python tools/wordbench.py [--only 3,7] [--models small,medium]     messen (Sekunden je Song)

Warum zusätzlich zu clipbench: dort sind die Videos ~9 s lang und es läuft das größte Erkennungsmodell, das in den
Speicher passt. Nutzer-Clips sind 20-35 s lang, und auf dem Server kann das kleine Modell laufen. Der Fehler im
Nutzer-Clip 2026-12-22 (Text nach 4 s bis 6 s zu spät) trat genau dort auf und fiel in clipbench nie auf.

Je Song die ganze Hörprobe (28 s) an ihrer Stelle im Song, einmal mit jedem Erkennungsmodell. Gemessen gegen Whisper
large-v3 ohne Songtext-Vorgabe auf der Gesangsspur; dessen Wortzeiten sind ungenau (Median 0,26 s daneben, nach Pausen
bis 1 s zu früh), darum setzt ein zweites unabhängiges Modell die Zeiten (wav2vec2-base-960h, Buchstaben, ONNX). Es
stimmt mit dem Modell des Clippers im Median auf 0,03 s überein. Gibt keine Songtexte aus, nur Zahlen. Daten in
data/bench/."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import statistics
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import clipbench  # noqa: E402
from cstaktik import forced, lrclib, vocals  # noqa: E402
from cstaktik import memeclip as m  # noqa: E402

LEN = 28.0       # so viel der Hörprobe (30 s)
OFF_S = 0.3      # weiter weg vom Schiedsrichter: sichtbar daneben
GROSS_S = 0.5    # ein Abschnitt so weit verschoben: grober Fehler
JUDGE_SURE = -1.5  # nur Wörter, deren Anfang das Schiedsrichter-Modell so deutlich hört
JUDGE = "https://huggingface.co/Xenova/wav2vec2-base-960h/resolve/main/"
JUDGE_DIR = ROOT / "data" / "models" / "wav2vec2-base-960h"
REF_MODEL = "large-v3"
# eigene Fälle: Unterordner von data/bench mit meta.json (music, music_ss, seconds, query), z. B. Ton eines Nutzer-Clips
EXTRA = "u*"

_real = {"sung": m.sung_words, "voc": vocals.vocals_16k, "fetch": lrclib.fetch}


def cache(d: Path, model: str, prepare: bool) -> None:
    """Erkennung, Stimmtrennung und LRCLIB-Antwort je Song auf der Platte merken: gleiche Eingabe in jedem Lauf."""
    cd = d / "words"
    cd.mkdir(exist_ok=True)

    def sung(music, ss, dur, hint=None):
        key = hashlib.md5(repr((model, round(ss, 2), round(dur, 2), hint)).encode()).hexdigest()[:10]
        p = cd / f"sung_{model}_{key}.json"
        if p.exists():
            return json.loads(p.read_text())
        if not prepare:
            raise RuntimeError(f"Erkennung fehlt ({model}), erst --prepare")
        m.WHISPER_MODELS, m._mem_available_gb = (model,), lambda: 99.0
        if m.WHISPER_USED != model:
            m._WHISPER.clear()
        r = _real["sung"](music, ss, dur, hint)
        if r is None and "fehlgeschlagen" in m.SUNG_NOTE:
            raise RuntimeError(m.SUNG_NOTE)
        p.write_text(json.dumps(r))
        return r

    def voc(music, ss, dur):
        p = cd / f"voc_{ss:.2f}_{dur:.2f}.npy"
        if p.exists():
            return np.load(p).astype(np.float32)
        r = _real["voc"](music, ss, dur)
        if r is not None:
            np.save(p, np.asarray(r, np.float16))
        return r

    def fetch(q, dur=None, timeout=8.0):
        p = cd / "lrclib.json"
        if p.exists():
            x = json.loads(p.read_text())
            return x and dict(x, lines=[tuple(y) for y in x["lines"]])
        r = _real["fetch"](q, dur, 30.0)
        p.write_text(json.dumps(r))
        return r

    m.sung_words, vocals.vocals_16k, lrclib.fetch = sung, voc, fetch


def cases(only: set) -> list[tuple[str, Path, dict]]:
    out = []
    for i, name in enumerate(clipbench.SONGS):
        d = clipbench.OUT / f"{i:02d}"
        if only and f"{i:02d}" not in only:
            continue
        meta = clipbench.setup(name, d)
        off = meta["offset"] or 0.0
        out.append((name, d, dict(meta, music_ss=round(off + 0.5, 2), seconds=min(LEN, meta["preview_s"] - 1.0))))
    for d in sorted(clipbench.OUT.glob(EXTRA)):
        if (d / "meta.json").exists() and (not only or d.name in only):
            meta = json.loads((d / "meta.json").read_text())
            out.append((meta["name"], d, meta))
    return out


def norm(w: str) -> str:
    return lrclib._norm(w.rstrip(lrclib.EOL))


def parse(ws) -> list[tuple[float, float, str]]:
    out = []
    for w in ws or []:
        tm, txt = w.split(":", 1)
        p = [float(x) for x in tm.split("-") if x]
        out.append((p[0], p[-1], txt))
    return out


def _judge():
    import onnxruntime as ort

    if "s" not in _JUDGE:
        JUDGE_DIR.mkdir(parents=True, exist_ok=True)
        for name, src in (("model.onnx", "onnx/model.onnx"), ("vocab.json", "vocab.json")):
            if not (JUDGE_DIR / name).exists():
                urllib.request.urlretrieve(JUDGE + src, JUDGE_DIR / (name + ".part"))
                (JUDGE_DIR / (name + ".part")).rename(JUDGE_DIR / name)
        so = ort.SessionOptions()
        so.log_severity_level = 3
        _JUDGE["s"] = ort.InferenceSession(str(JUDGE_DIR / "model.onnx"), so, providers=["CPUExecutionProvider"])
        _JUDGE["v"] = {k.lower(): i for k, i in json.loads((JUDGE_DIR / "vocab.json").read_text()).items()}
    return _JUDGE["s"], _JUDGE["v"]


_JUDGE: dict = {}


def judge_times(ref: list, voc: np.ndarray, d: Path) -> dict[int, float]:
    """Genaue Zeit je Wort des Schiedsrichter-Texts (nur die deutlich gehörten): {Index: Sekunde}."""
    _, vocab = _judge()
    p = d / "words" / "w2v.npy"
    if not p.exists():
        x = np.asarray(voc, np.float32)
        x = (x - x.mean()) / (x.std() + 1e-7)
        sess = _judge()[0]
        y = sess.run(None, {sess.get_inputs()[0].name: x[None]})[0][0]
        y = y - y.max(axis=1, keepdims=True)
        y = y - np.log(np.exp(y).sum(axis=1, keepdims=True))
        pad, bar = vocab["<pad>"], vocab["|"]
        y[:, pad] = np.logaddexp(y[:, pad], y[:, bar])  # Wortgrenze zählt wie "kein Laut"
        y[:, bar] = -30.0
        np.save(p, y.astype(np.float32))
    lp = np.load(p).astype(np.float64)
    step = len(voc) / 16000 / len(lp)
    enc = [(i, [vocab[c] for c in norm(r[2]) if c in vocab]) for i, r in enumerate(ref)]
    enc = [(i, e) for i, e in enc if e]
    at = np.arange(len(lp)) * step
    cost = np.stack([4.0 * np.maximum(np.abs(at - ref[i][0]) - 1.3, 0.0) for i, _ in enc])
    first = forced._path(lp, [e for _, e in enc], cost, vocab["<pad>"])
    return {i: t * step for (i, e), t in zip(enc, first)
            if t is not None and float(lp[max(t - 1, 0):t + 2, e[0]].max()) >= JUDGE_SURE}


def score(words, ref, voc, d: Path) -> dict:
    """Gezeigte Wörter gegen den Schiedsrichter: gleiche Wörter in gleicher Reihenfolge, deren Zeitabstand.
    ``late``: größter Median über 5 Wörter am Stück (ein ganzer verschobener Abschnitt, das sieht der Nutzer).
    ``cov``: Anteil der Gesangszeit, zu der höchstens 0,6 s vorher ein Wort beginnt oder gerade gesungen wird."""
    ws = [(a, e, norm(t)) for a, e, t in parse(words) if norm(t)]
    rs = [(a, e, norm(t)) for a, e, t in parse(ref) if norm(t)]
    if not ws or not rs:
        return {"n": len(ws), "pairs": 0, "off": None, "med": None, "late": None, "cov": 0.0}
    at = judge_times(rs, voc, d)
    dl = []
    for bl in difflib.SequenceMatcher(None, [w[2] for w in ws], [r[2] for r in rs], autojunk=False
                                      ).get_matching_blocks():
        if bl.size >= 2:  # einzelne "you"/"I" treffen überall
            dl += [ws[bl.a + k][0] - at[bl.b + k] for k in range(bl.size) if bl.b + k in at]
    runs = [abs(statistics.median(dl[k:k + 5])) for k in range(len(dl) - 4)]
    act = m.voice_activity(voc)
    t = (np.arange(len(act)) + 0.5) * m.VOICE_FR
    hit = np.zeros(len(act), bool)
    for x, e, _ in ws:
        hit |= (t >= x - 0.1) & (t <= max(e, x + 0.6))
    return {"n": len(ws), "pairs": len(dl), "off": sum(abs(x) > OFF_S for x in dl),
            "med": round(statistics.median(map(abs, dl)), 2) if dl else None,
            "late": round(max(runs), 2) if runs else None,
            "cov": round(float((hit & act).sum() / max(act.sum(), 1)), 2)}


def prepare(todo: list, models: list[str]) -> None:
    """Ein Modell nach dem anderen über alle Songs: nie zwei gleichzeitig im Speicher."""
    for stage in ["voc", models[0], REF_MODEL, *models[1:]]:
        t0 = time.time()
        for _name, d, c in todo:
            cache(d, stage, True)
            if stage == "voc":
                vocals.vocals_16k(c["music"], c["music_ss"], c["seconds"])
            elif stage == REF_MODEL:
                p = d / "words" / "ref.json"
                if not p.exists():
                    p.write_text(json.dumps(m.sung_words(c["music"], c["music_ss"], c["seconds"], None)))
            else:
                m.lyric_words(c["music"], c["music_ss"], c["seconds"], None, c["query"])
            print(stage, d.name, f"{time.time() - t0:.0f} s", flush=True)
        m._WHISPER.clear()
        m.WHISPER_USED = ""


def foreign(words, c: dict) -> tuple[int, int]:
    """Gezeigte Wörter, die nicht im Songtext stehen (falsch gehört oder andere Fassung): (Zahl, davon ab 4
    Buchstaben)."""
    hit = lrclib.fetch(c["query"])
    if not hit or not words:
        return 0, 0
    have = {norm(w) for _, _, w in lrclib.timed_words(hit["lines"])}
    odd = [norm(t) for _, _, t in parse(words) if norm(t) and norm(t) not in have]
    return len(odd), sum(len(w) >= 4 for w in odd)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--models", default="small,medium")
    ap.add_argument("--json", default="", help="Ergebnis zusätzlich als JSON ablegen (Vergleich zweier Stände)")
    a = ap.parse_args()
    rows, todo = [], cases({x.strip() for x in a.only.split(",") if x.strip()})
    if a.prepare:
        return prepare(todo, a.models.split(","))
    for name, d, c in todo:
        ref_p = d / "words" / "ref.json"
        if not ref_p.exists():
            print(f"{d.name} nicht vorbereitet (--prepare)")
            continue
        for model in a.models.split(","):
            t0 = time.time()
            cache(d, model, False)
            words, source, _sung, _dbg = m.lyric_words(c["music"], c["music_ss"], c["seconds"], None, c["query"])
            s = score(words, json.loads(ref_p.read_text()), vocals.vocals_16k(c["music"], c["music_ss"], c["seconds"]), d)
            s.update(case=d.name, model=model, source=source, foreign=foreign(words, c)[0] if source == "lrclib" else 0)
            rows.append(s)
            print(f"{d.name} {name[:24]:24s} {model:6s} " + " ".join(f"{k}={s[k]}" for k in
                  ("n", "pairs", "off", "med", "late", "cov", "foreign", "source")) + f" ({time.time() - t0:.0f} s)", flush=True)
    for model in a.models.split(","):
        r = [x for x in rows if x["model"] == model and x["pairs"]]
        if r:
            print(f"== {model}: über {OFF_S} s daneben {sum(x['off'] for x in r)} von {sum(x['pairs'] for x in r)}, "
                  f"Songs mit verschobenem Abschnitt (über {GROSS_S} s) {sum((x['late'] or 0) > GROSS_S for x in r)} "
                  f"von {len(r)}, nicht im Songtext {sum(x['foreign'] for x in r)}, Abdeckung {statistics.mean(x['cov'] for x in r if x['cov'] is not None):.3f}")
    if a.json:
        Path(a.json).write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
