"""Forced Alignment: den bekannten Songtext (LRCLIB oder eingefügt) in der getrennten Gesangsspur wiederfinden.

Die Spracherkennung rät, was gesungen wird, und verhört sich im Gesang (Nutzer-Song "Cannibal"). Hier ist der Text
vorgegeben; ein Sprachmodell (NVIDIA NeMo Conformer-CTC small, Apache-2.0, ONNX über das sherpa-onnx-Projekt auf GitHub,
ca. 76 MB, lokal, kostenlos) liefert alle 40 ms, wie wahrscheinlich welcher Laut ist; ein Viterbi-Weg sucht, wo die
Zeile am besten liegt. Nur sichere Wörter (deutlicher Ausschlag im Modell) verschieben ihre Zeile.

Gemessen am Nutzer-Video gegen eine unabhängige Erkennung: "I'll eat you up" 15,52/15,88/16,20/16,56 s (gemessen
15,52/15,84/16,20/16,56), 2. "cannibal" 11,88 (11,84), "you" 0,72 (0,64); vorher bis 0,8 s daneben.
"""

from __future__ import annotations

import re
import tarfile
from pathlib import Path

import numpy as np

MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
             "sherpa-onnx-nemo-ctc-en-conformer-small.tar.bz2")
ARCHIVE_SHA256 = "83dcb462aece5bef4e8072c267419389f0b8d1f91152d8851765f284ff664caa"
MODEL_DIR = Path(__file__).resolve().parent.parent / "data" / "models" / "ctc-en-conformer-small"
FRAME = 0.04          # Sekunden je Modell-Schritt (10 ms Merkmale, 4fach verdichtet)
SEARCH_S = 1.0        # so weit vor/nach der bisherigen Schätzung wird eine Zeile gesucht
SURE_LOGP = -6.0      # Wort gilt als sicher gefunden, wenn ein Schritt mindestens so wahrscheinlich ist
MAX_MOVE_S = 1.2      # ein sicheres Wort darf höchstens so weit von der Schätzung liegen
GARBAGE = 2.0         # Schritte außerhalb der Zeile: "anderer Laut" (Pause oder anderer Gesang)
EOL = "¶"
NOTE = ""
_SESS: dict = {}

# ---- Merkmale wie Kaldi-Fbank (dither 0, snip_edges False, 80 Bänder, 16 kHz), dann je Band normiert ----
_SR, _FL, _FS, _NB, _NFFT = 16000, 400, 160, 80, 512


def _mel(f):
    return 1127.0 * np.log(1.0 + f / 700.0)


def _banks() -> np.ndarray:
    pts = np.linspace(_mel(20.0), _mel(_SR / 2), _NB + 2)
    fm = _mel(np.arange(_NFFT // 2) * _SR / _NFFT)
    b = np.zeros((_NB, _NFFT // 2 + 1), np.float32)
    for k in range(_NB):
        l, c, r = pts[k], pts[k + 1], pts[k + 2]
        b[k, :_NFFT // 2] = np.maximum(0.0, np.minimum((fm - l) / (c - l), (r - fm) / (r - c)))
    return b


_BANKS = _banks()
_WIN = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(_FL) / (_FL - 1))) ** 0.85  # Povey-Fenster


def features(x: np.ndarray) -> np.ndarray:
    """Samples (-1..1, 16 kHz) -> (Rahmen, 80), Log-Mel wie Kaldi, je Band auf Mittel 0 / Streuung 1."""
    x = np.asarray(x, np.float64) * 32768.0
    n = (len(x) + _FS // 2) // _FS
    pad = _FL // 2 - _FS // 2
    xp = np.concatenate([x[pad:0:-1], x, x[::-1][:_FL]])
    fr = xp[np.arange(n)[:, None] * _FS + np.arange(_FL)[None, :]]
    fr = fr - fr.mean(axis=1, keepdims=True)
    fr = np.concatenate([fr[:, :1] * 0.03, fr[:, 1:] - 0.97 * fr[:, :-1]], axis=1)
    spec = np.abs(np.fft.rfft(fr * _WIN, n=_NFFT, axis=1)) ** 2
    f = np.log(np.maximum(spec @ _BANKS.T, np.finfo(np.float32).eps)).astype(np.float32)
    return (f - f.mean(axis=0, keepdims=True)) / (f.std(axis=0, keepdims=True) + 1e-5)


# ---- Text -> Token ----
class Vocab:
    def __init__(self, path: Path):
        self.tok: dict[str, int] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                s, i = line.rsplit(None, 1)
                self.tok[s] = int(i)
        self.blank = max(self.tok.values())

    def encode(self, word: str) -> list[int]:
        """Wort -> Token (längste passende Stücke, das erste mit Wortanfang-Zeichen ▁)."""
        w = re.sub(r"[^a-z']", "", word.lower())
        out, i, first = [], 0, True
        while i < len(w):
            for j in range(len(w), i, -1):
                piece = ("▁" if first else "") + w[i:j]
                if piece in self.tok:
                    out.append(self.tok[piece])
                    i, first = j, False
                    break
            else:
                if first and "▁" in self.tok:
                    out.append(self.tok["▁"])
                    first = False
                    continue
                i += 1
        return out


def align_line(logp: np.ndarray, toks: list[int], word_of: list[int], t0: int, t1: int, blank: int,
               garbage: float = GARBAGE):
    """Beste Lage der Token-Folge zwischen Schritt t0 und t1 (Viterbi, CTC). Vor und nach der Zeile zählt jeder Schritt
    als "anderer Laut" (Blank oder bester Nicht-Blank minus ``garbage``), so gewinnen keine zusammengedrückten Treffer.
    Rückgabe ({Wort: erster Schritt}, {Wort: bester Log-Wert}) oder None."""
    L, T = len(toks), t1 - t0
    if L == 0 or T < L:
        return None
    ext = [blank]
    for k in toks:
        ext += [k, blank]
    S = len(ext)
    sub = logp[t0:t1]
    lp = sub[:, ext]
    bg = np.maximum(sub[:, blank], np.delete(sub, blank, axis=1).max(axis=1) - garbage)
    cb = np.concatenate([[0.0], np.cumsum(bg)])
    NEG = -1e18
    alpha = np.full((T, S), NEG)
    back = np.zeros((T, S), np.int8)  # 0 bleiben, 1 von s-1, 2 von s-2, 3 hier begonnen
    skip = np.array([s >= 2 and ext[s] != blank and ext[s] != ext[s - 2] for s in range(S)])
    # je Schritt alle Zustände auf einmal (ganzer Clip als eine Zeile: Hunderte Zustände); bei Gleichstand gewinnt
    # wie zuvor die erste Möglichkeit in der Reihenfolge Beginn, Bleiben, von s-1, von s-2
    cand = np.full((4, S), NEG)
    for t in range(T):
        cand[:] = NEG
        cand[0, :2] = cb[t]
        if t:
            prev = alpha[t - 1]
            cand[1] = prev
            cand[2, 1:] = prev[:-1]
            cand[3, 2:] = np.where(skip[2:], prev[:-2], NEG)
        how = np.argmax(cand, axis=0)
        alpha[t] = cand[how, np.arange(S)] + lp[t]
        back[t] = np.array([3, 0, 1, 2], np.int8)[how]
    tail = cb[T] - cb[1:]
    cands = [(alpha[t, S - 1] + tail[t], t, S - 1) for t in range(T)] + \
            [(alpha[t, S - 2] + tail[t], t, S - 2) for t in range(T)]
    _, t, s = max(cands)
    path = []
    while t >= 0:
        path.append((t, s))
        h = back[t, s]
        if h == 3:
            break
        s -= int(h)
        t -= 1
    first: dict[int, int] = {}
    conf: dict[int, float] = {}
    for t_, s_ in reversed(path):
        if s_ % 2 == 1:
            w = word_of[(s_ - 1) // 2]
            first.setdefault(w, t_ + t0)
            conf[w] = max(conf.get(w, -1e9), float(lp[t_, s_]))
    return first, conf


def refine(words: list[str], logp: np.ndarray, vocab: Vocab) -> tuple[list[str], int]:
    """Wörter "a-e:WORT" (Zeilenende EOL) zeilenweise in der Gesangsspur suchen. Sichere Wörter bekommen die gefundene
    Zeit, die übrigen der Zeile werden um den Median der sicheren verschoben; Zeilen ohne sicheres Wort bleiben.
    Rückgabe (Wörter, Zahl sicher gefundener Wörter)."""
    items = []
    for w in words:
        tm, txt = w.split(":", 1)
        a, e = (float(x) for x in tm.split("-"))
        items.append([a, e, txt])
    lines, cur = [], []
    for k, it in enumerate(items):
        cur.append(k)
        if it[2].endswith(EOL):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    n_steps = logp.shape[0]
    prev_end, found = 0, 0
    for ln in lines:
        toks, word_of = [], []
        for wi, k in enumerate(ln):
            ids = vocab.encode(items[k][2].rstrip(EOL))
            toks += ids
            word_of += [wi] * len(ids)
        t0 = max(int((items[ln[0]][0] - SEARCH_S) / FRAME), prev_end, 0)
        t1 = min(int((items[ln[-1]][0] + SEARCH_S + 0.5) / FRAME), n_steps)
        r = align_line(logp, toks, word_of, t0, t1, vocab.blank)
        if r is None:
            continue
        first, conf = r
        sure = {wi: first[wi] * FRAME for wi in first
                if conf[wi] >= SURE_LOGP and abs(first[wi] * FRAME - items[ln[wi]][0]) <= MAX_MOVE_S}
        # eine Zeile wird nur verschoben, wenn mindestens 2 sichere Wörter dieselbe Verschiebung zeigen (Nutzer: der
        # bestätigte Anfang "you better run" rutschte wegen eines einzelnen Worts 0,24 s nach hinten)
        dd = sorted(sure[wi] - items[ln[wi]][0] for wi in sure)
        if len(dd) < 2 or dd[len(dd) // 2] - dd[0] > 0.15 and dd[-1] - dd[len(dd) // 2] > 0.15:
            continue
        d = sorted(sure[wi] - items[ln[wi]][0] for wi in sure)[len(sure) // 2]
        for wi, k in enumerate(ln):
            new = sure.get(wi, items[k][0] + d)
            items[k][1] = max(items[k][1] + (new - items[k][0]), new + 0.1)
            items[k][0] = new
        found += len(sure)
        prev_end = int(max(sure.values()) / FRAME) + 1
    out, last = [], -1e9
    for a, e, txt in items:  # Reihenfolge bleibt, nie zwei Wörter gleichzeitig
        a = max(a, last + 0.05, 0.0)  # nie vor dem Videostart (Testbank Song 13: Zeile auf -0,12 s geschoben, die
        # nächste Stufe konnte die Zeit nicht lesen, die ganze Feinabstimmung entfiel)
        out.append(f"{a:.2f}-{max(e, a + 0.1):.2f}:{txt}")
        last = a
    return out, found


def _load():
    global NOTE
    if "s" in _SESS:
        return _SESS["s"]
    _SESS["s"] = None
    try:
        import onnxruntime as ort
    except ImportError:
        NOTE = "onnxruntime nicht installiert"
        return None
    try:
        model, tokens = MODEL_DIR / "model.int8.onnx", MODEL_DIR / "tokens.txt"
        if not (model.exists() and tokens.exists()):
            import hashlib
            import urllib.request

            MODEL_DIR.mkdir(parents=True, exist_ok=True)
            arc = MODEL_DIR / "model.tar.bz2.part"
            urllib.request.urlretrieve(MODEL_URL, arc)
            if hashlib.sha256(arc.read_bytes()).hexdigest() != ARCHIVE_SHA256:
                arc.unlink()
                NOTE = "Sprachmodell: Prüfsumme falsch, nicht verwendet"
                return None
            with tarfile.open(arc, "r:bz2") as tf:
                for m in tf.getmembers():
                    name = Path(m.name).name
                    if name in ("model.int8.onnx", "tokens.txt") and m.isfile():
                        src = tf.extractfile(m)
                        (MODEL_DIR / name).write_bytes(src.read())
            arc.unlink()
        so = ort.SessionOptions()
        so.log_severity_level = 3
        _SESS["s"] = (ort.InferenceSession(str(model), so, providers=["CPUExecutionProvider"]), Vocab(tokens))
    except Exception as e:  # noqa: BLE001 - ohne Modell bleibt die bisherige Zuordnung
        NOTE = f"Sprachmodell nicht verfügbar: {str(e)[:120]}"
    return _SESS["s"]


def refine_words(words: list[str], vocals16k: np.ndarray | None, sung: list[str] | None = None) -> tuple[list[str], int]:
    """Wörter mit der Gesangsspur (16 kHz, ab Videostart) nachschärfen: erst doppelt bestätigte Wörter (``confirm``),
    dann Zeilen per Forced Alignment (``refine``), zuletzt der ganze Text auf einmal (``settle``). Ohne Modell oder
    Spur: unverändert."""
    global SETTLED
    SETTLED = 0
    if not words or vocals16k is None or len(vocals16k) < 16000:
        return words, 0
    m = _load()
    if m is None:
        return words, 0
    sess, vocab = m
    f = features(vocals16k).T[None].astype(np.float32)
    logp = sess.run(None, {sess.get_inputs()[0].name: f,
                           sess.get_inputs()[1].name: np.array([f.shape[2]], np.int64)})[0][0]
    words, n_conf = confirm(words, logp, vocab, sung)
    words, n_sure = refine(words, logp, vocab)
    words, SETTLED = settle(words, logp, vocab, voice_db(vocals16k))
    return words, n_conf + n_sure


# ---- Schlussprüfung über den ganzen Clip ----
# Nutzer-Clip 2026-12-15 ("'cause aaaall I need"): "all" wird 2,6 s gehalten, "I" kommt erst danach. Gezeigt wurde "I"
# 1,9 s zu früh: LRCLIB verteilt eine Zeile gleichmäßig nach Silben, die Spracherkennung setzt Wörter in gehaltenen
# Tönen falsch, und keine Stufe davor durfte "I" verschieben (1-Buchstaben-Wörter sind nie Anker, ``confirm`` erst ab 5
# Buchstaben, ``refine`` höchstens 1,2 s und nur ganze Zeilen). Hier wird der ganze Text auf einmal in die
# Gesangsspur gelegt (Reihenfolge fest, jedes Wort genau einmal): so kann ein Wort nicht in einem gehaltenen Ton
# eines anderen Worts landen.
SETTLE_NEAR_S = 0.35   # so nah an der bisherigen Zeit: sicheres Wort übernimmt die gefundene Zeit
SETTLE_AGREE = 0.6     # so viele sichere Wörter müssen die bisherige Zuordnung bestätigen, sonst bleibt alles
SETTLE_FAR_S = 1.0     # weiter weg darf nur ein einzelnes Wort springen, keine Wortgruppe
PROBABLE_LOGP = -8.0   # wahrscheinlich gefunden (gehaltene Töne haben keinen spitzen Ausschlag)
SETTLE_PROBABLE_S = 1.0  # so weit darf ein nur wahrscheinliches Wort rücken
SETTLED = 0            # zuletzt so viele Wörter um mindestens 0,1 s verschoben (für die Anzeige)
HELD_GAP_S = 1.0       # ab so viel Abstand zum nächsten Wort: Ende des Worts aus der Lautstärke der Gesangsspur
VOICE_DB = -15.0       # leiser als so viel unter dem lauten Gesang (95. Perzentil) gilt als Pause
VOICE_GAP_S = 0.12     # so lange muss es leise sein


def voice_db(vocals16k: np.ndarray | None) -> np.ndarray | None:
    """Lautstärke der Gesangsspur je Modell-Schritt (dB unter dem 95. Perzentil)."""
    if vocals16k is None:
        return None
    hop = int(FRAME * 16000)
    n = len(vocals16k) // hop
    if n < 3:
        return None
    x = np.asarray(vocals16k[:n * hop], np.float64).reshape(n, hop)
    db = 20 * np.log10(np.sqrt((x ** 2).mean(axis=1)) + 1e-9)
    return db - np.percentile(db, 95)


def settle(words: list[str], logp: np.ndarray, vocab: Vocab, voice: np.ndarray | None = None) -> tuple[list[str], int]:
    """Ganzen Text über den ganzen Clip in die Gesangsspur legen. Bestätigen die sicher gefundenen Wörter die bisherige
    Zuordnung (mindestens 60 % höchstens 0,35 s daneben), gilt für sichere Wörter die gefundene Zeit; weiter als 1 s
    nur für ein einzelnes Wort zwischen zwei sicheren Nachbarn, die nicht auch so weit springen. Sicher heißt: der
    Wortanfang ist deutlich (≥ −6). Wahrscheinliche Wörter (≥ −8) zwischen zwei
    übernommenen bis 1 s. Danach das Ende jedes Worts vor einer Lücke über 1 s aus der Lautstärke (gehaltener Ton
    gegen Pause).
    Rückgabe (Wörter, Zahl der um mindestens 0,1 s verschobenen)."""
    items = []
    for w in words:
        tm, txt = w.split(":", 1)
        a, e = (float(x) for x in tm.split("-"))
        items.append([a, e, txt])
    toks, word_of, first_tok = [], [], {}
    for i, it in enumerate(items):
        ids = vocab.encode(it[2].rstrip(EOL))
        if ids:
            first_tok[i] = ids[0]
        toks += ids
        word_of += [i] * len(ids)
    n = logp.shape[0]
    r = align_line(logp, toks, word_of, 0, n, vocab.blank) if toks else None
    if r is None:
        return words, 0
    first, _ = r
    # Sicherheit am Wortanfang (der bestimmt die gezeigte Zeit), nicht der beste Wert über alle Wortteile: Nutzer-Clip
    # 2026-12-15 (2): "it's" wurde nirgends deutlich gehört (Anfang "▁it" überall unter −9), sein "s" passte aber auf
    # das gehaltene "complete" (−5,2) und hätte das Wort 3,3 s zu früh gesetzt
    conf = {i: float(logp[max(f - 1, 0):f + 2, first_tok[i]].max()) for i, f in first.items()}
    sure = [i for i in first if conf[i] >= SURE_LOGP]
    agree = sum(abs(first[i] * FRAME - items[i][0]) <= SETTLE_NEAR_S for i in sure)
    if len(sure) < 3 or agree < SETTLE_AGREE * len(sure):
        return words, 0
    d_of = {i: first[i] * FRAME - items[i][0] for i in sure}
    # bis SETTLE_FAR_S: übliche Korrektur (``refine`` verschiebt Zeilen bis 1,2 s). Weiter weg nur ein einzelnes Wort,
    # dessen nächste sichere Nachbarn davor und danach nicht auch so weit springen: die Stelle stimmt, nur dieses Wort
    # lag falsch ("I" im gehaltenen "all"; "I'm" im "-ight" von "tonight"). Springt eine ganze Wortgruppe, bleibt sie
    # (könnte eine Wiederholung im Song sein, die im Songtext fehlt).
    order = sorted(sure)
    new = {}
    for k, i in enumerate(order):
        if abs(d_of[i]) > SETTLE_FAR_S:
            # nur zwischen zwei sicheren Nachbarn, die beide nicht weit springen. Erstes Wort des Texts: der Videostart
            # begrenzt links, wenn dort gesungen wird (Testbank Song 21: erstes Wort bei 1,44 s gesungen, Gesangsspur
            # aktiv, Modell sicher; über den rechten Nachbarn geschätzt 2,87 s, dort Stille, das Wort fehlte vorn)
            nb = [order[m] for m in (k - 1, k + 1) if 0 <= m < len(order)]
            edge = i == 0 and k == 0 and len(nb) == 1 and voice is not None and \
                float(voice[min(first[i], len(voice) - 1)]) >= VOICE_DB
            if (len(nb) < 2 and not edge) or any(abs(d_of[j]) > SETTLE_FAR_S for j in nb):
                continue
        new[i] = first[i] * FRAME
    # wahrscheinliche Wörter (Ausschlag schwächer, z. B. Anfang eines gehaltenen Tons): zwischen zwei übernommenen
    # Nachbarn und höchstens SETTLE_PROBABLE_S von der bisherigen Zeit (Test-Render: "'cause"/"all" lagen 0,33 s
    # daneben, weil die Zeile nach ihren späteren Wörtern verschoben worden war)
    fixed0 = sorted(new)
    for i in first:
        if i in new or conf[i] < PROBABLE_LOGP or abs(first[i] * FRAME - items[i][0]) > SETTLE_PROBABLE_S:
            continue
        if any(p < i for p in fixed0) and any(q > i for q in fixed0):
            new[i] = first[i] * FRAME
    old_a = [it[0] for it in items]
    moved = 0
    for i, t in new.items():
        d = t - items[i][0]
        moved += abs(d) >= 0.1
        items[i][1] = max(items[i][1] + d, t + 0.1)
        items[i][0] = t
    fixed = sorted(new)
    # Wörter ohne sichere Zeit: rücken mit, wenn beide festen Nachbarn gleich weit verschoben wurden (die ganze Stelle
    # lag daneben); sonst (ein Nachbar lag allein falsch, z. B. "I" im gehaltenen "all") bleiben sie
    for p, q in zip(fixed, fixed[1:]):
        dp, dq = items[p][0] - old_a[p], items[q][0] - old_a[q]
        if q - p < 2 or abs(dp - dq) > 0.15:
            continue
        for k in range(p + 1, q):
            f = (old_a[k] - old_a[p]) / max(old_a[q] - old_a[p], 1e-6)
            d = dp + (dq - dp) * min(max(f, 0.0), 1.0)
            moved += abs(d) >= 0.1
            items[k][0] += d
            items[k][1] += d
    # und bleiben zwischen ihren festen Nachbarn; sonst gleichmäßig dazwischen
    for p, q in zip([None] + fixed, fixed + [None]):
        lo_k = 0 if p is None else p + 1
        hi_k = len(items) if q is None else q
        if hi_k <= lo_k:
            continue
        ta = items[p][0] if p is not None else None
        tb = items[q][0] if q is not None else None
        ts = [items[k][0] for k in range(lo_k, hi_k)]
        ok = all(x < y for x, y in zip(ts, ts[1:])) and (ta is None or ts[0] > ta + 0.05) and \
            (tb is None or ts[-1] < tb - 0.05)
        if ok:
            continue
        for m, k in enumerate(range(lo_k, hi_k), 1):
            if ta is not None and tb is not None:
                na = ta + m * (tb - ta) / (hi_k - lo_k + 1)
            elif tb is not None:  # vor dem ersten festen Wort
                na = max(tb - 0.25 * (hi_k - k), 0.0)
            else:  # nach dem letzten festen Wort
                na = max(items[k][0], ta + 0.25 * m)
            items[k][1] = max(items[k][1] + na - items[k][0], na + 0.1)
            items[k][0] = na
    # gehaltener Ton oder Pause: vor einer Lücke über 1 s endet das Wort, wo die Stimme verstummt (sonst stand "ALL"
    # nur kurz, obwohl es 2,6 s gesungen wurde)
    if voice is not None:
        quiet = voice < VOICE_DB
        need = max(int(round(VOICE_GAP_S / FRAME)), 1)
        for i, it in enumerate(items):
            nxt = items[i + 1][0] if i + 1 < len(items) else len(voice) * FRAME
            if nxt - it[0] <= HELD_GAP_S:
                continue
            k0 = int(it[0] / FRAME) + 2
            k1 = min(int(nxt / FRAME), len(voice))
            end = nxt - 0.05
            for k in range(k0, k1):
                if quiet[k:k + need].all():
                    end = k * FRAME
                    break
            it[1] = round(max(min(end, nxt - 0.05), it[0] + 0.1), 2)
    out, last = [], -1e9
    for a, e, txt in items:  # Reihenfolge bleibt, nie zwei Wörter gleichzeitig
        a = max(a, last + 0.05, 0.0)  # nie vor dem Videostart (Testbank Song 13: Zeile auf -0,12 s geschoben, die
        # nächste Stufe konnte die Zeit nicht lesen, die ganze Feinabstimmung entfiel)
        out.append(f"{a:.2f}-{max(e, a + 0.1):.2f}:{txt}")
        last = a
    return out, moved


STRONG_LOGP = -2.0    # sehr deutlicher Ausschlag des Modells für den Wortanfang
STRONG_AGREE_S = 0.3  # Whisper hörte dasselbe Wort so nah daran
STRONG_RANGE_S = 3.5  # so weit darf ein so bestätigtes Wort von der bisherigen Schätzung liegen
SAME_SIM = 0.8        # so ähnlich muss das von Whisper gehörte Wort als Ganzes sein (Testbank Song 05: mit Vergleich
                      # nur des Wortanfangs bestätigte "rap" aus der nächsten Zeile ein längeres Wort, das mit denselben
                      # Buchstaben beginnt; die Zeile rückte 2,3 s zu spät, obwohl Whisper das Wort richtig hörte)


def _same(a: str, b: str) -> bool:
    """Dasselbe Wort (ganz verglichen, kleine Hörfehler erlaubt)."""
    import difflib

    return bool(a) and bool(b) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= SAME_SIM)


def _norm(w: str) -> str:
    return re.sub(r"[^a-z0-9']", "", w.lower())


def confirm(words: list[str], logp: np.ndarray, vocab: Vocab, sung: list[str] | None) -> tuple[list[str], int]:
    """Wörter, die zwei unabhängige Verfahren an derselben Stelle hören: ein sehr deutlicher Ausschlag dieses Modells
    für den Wortanfang UND Whisper hörte dasselbe Wort höchstens 0,3 s daneben. Dann gilt diese Zeit, auch wenn LRCLIB
    weit daneben liegt (Nutzer-Clip: LRCLIB "cannibal" fast 4 s neben dem Gesang; Whisper 5,36 s, Modell 5,32 s,
    gezeigt wurde 3,25 s). Die folgenden Wörter derselben Zeile rücken mit. Nur Wörter ab 5 Buchstaben."""
    if not words or not sung:
        return words, 0
    rec = []
    for w in sung:
        tm, txt = w.split(":", 1)
        parts = [float(x) for x in tm.split("-") if x]
        if parts:
            rec.append((parts[0], _norm(txt)))
    items = []
    for w in words:
        tm, txt = w.split(":", 1)
        a, e = (float(x) for x in tm.split("-"))
        items.append([a, e, txt])
    n_steps, moved = logp.shape[0], 0
    for k, it in enumerate(items):
        nw = _norm(it[2].rstrip(EOL).strip("()"))
        ids = vocab.encode(nw)
        if len(nw) < 5 or not ids:
            continue
        col = logp[:, ids[0]]
        lo_t = items[k - 1][0] + 0.05 if k else 0.0
        hi_t = it[0] + STRONG_RANGE_S
        best = None
        for t in range(max(int((it[0] - STRONG_RANGE_S) / FRAME), 0), min(int(hi_t / FRAME) + 1, n_steps)):
            if col[t] < STRONG_LOGP or (t and col[t - 1] > col[t]) or (t + 1 < n_steps and col[t + 1] > col[t]):
                continue
            ts = t * FRAME
            if ts <= lo_t:
                continue
            if not any(abs(rt - ts) <= STRONG_AGREE_S and _same(rw, nw) for rt, rw in rec if len(rw) >= 3):
                continue
            if best is None or abs(ts - it[0]) < abs(best - it[0]):
                best = ts
        if best is None or abs(best - it[0]) < 0.08:
            continue
        d = best - it[0]
        # dieses Wort und die folgenden derselben Zeile verschieben
        j = k
        while j < len(items):
            items[j][0] += d
            items[j][1] += d
            if items[j][2].endswith(EOL):
                break
            j += 1
        moved += 1
        # Zusammenstoß mit den nächsten Wörtern (Nutzer-Clip: Echo "(cannibal," stand 0,06 s nach dem korrigierten
        # "cannibal"): solche Wörter rücken auf das nächste gehörte gleiche Wort, sonst knapp dahinter
        last = items[j][0] if j < len(items) else best
        for m in range(j + 1, len(items)):
            if items[m][0] >= last + 0.15:
                break
            mw = _norm(items[m][2].rstrip(EOL).strip("(),.!?"))
            nxt = [rt for rt, rw in rec if rt >= last + 0.15 and _same(rw, mw)]
            new = min(nxt) if nxt and min(nxt) - last <= 1.5 else last + 0.25
            items[m][1] += new - items[m][0]
            items[m][0] = new
            last = new
    out, last = [], -1e9
    for a, e, txt in items:
        a = max(a, last + 0.05, 0.0)  # nie vor dem Videostart (Testbank Song 13: Zeile auf -0,12 s geschoben, die
        # nächste Stufe konnte die Zeit nicht lesen, die ganze Feinabstimmung entfiel)
        out.append(f"{a:.2f}-{max(e, a + 0.1):.2f}:{txt}")
        last = a
    return out, moved
