"""Forced Alignment: den bekannten Songtext (LRCLIB oder eingefügt) in der getrennten Gesangsspur wiederfinden.

Die Spracherkennung rät, was gesungen wird, und verhört sich im Gesang (Nutzer-Song "Cannibal"). Hier ist der Text
vorgegeben; ein Sprachmodell (NVIDIA NeMo Conformer-CTC small, Apache-2.0, ONNX über das sherpa-onnx-Projekt auf GitHub,
ca. 76 MB, lokal, kostenlos) liefert alle 40 ms, wie wahrscheinlich welcher Laut ist; ein Viterbi-Weg sucht, wo
jedes Wort am besten liegt (``place``). Nur deutlich gefundene Wörter bekommen die gefundene Zeit.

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
SURE_LOGP = -6.0      # Wort gilt als sicher gefunden, wenn ein Schritt mindestens so wahrscheinlich ist
GARBAGE = 2.0         # Schritte zwischen den Wörtern: "anderer Laut" (Pause oder anderer Gesang)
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
    """Wörter mit der Gesangsspur (16 kHz, ab Videostart) nachschärfen (``place``). Ohne Modell oder Spur: unverändert.
    Rückgabe (Wörter, Zahl der im Gesang gefundenen)."""
    if not words or vocals16k is None or len(vocals16k) < 16000:
        return words, 0
    m = _load()
    if m is None:
        return words, 0
    sess, vocab = m
    f = features(vocals16k).T[None].astype(np.float32)
    logp = sess.run(None, {sess.get_inputs()[0].name: f,
                           sess.get_inputs()[1].name: np.array([f.shape[2]], np.int64)})[0][0]
    return place(words, logp, vocab, sung, voice_db(vocals16k))


HELD_GAP_S = 1.0       # ab so viel Abstand zum nächsten Wort: Ende des Worts aus der Lautstärke der Gesangsspur
HELD_ON_S = 0.5        # so spät nach dem gesetzten Anfang darf die Stimme einsetzen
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


SAME_SIM = 0.8        # so ähnlich muss das von Whisper gehörte Wort als Ganzes sein (Testbank Song 05: mit Vergleich
                      # nur des Wortanfangs bestätigte "rap" aus der nächsten Zeile ein längeres Wort, das mit denselben
                      # Buchstaben beginnt; die Zeile rückte 2,3 s zu spät, obwohl Whisper das Wort richtig hörte)


def _same(a: str, b: str) -> bool:
    """Dasselbe Wort (ganz verglichen, kleine Hörfehler erlaubt)."""
    import difflib

    return bool(a) and bool(b) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= SAME_SIM)


def _norm(w: str) -> str:
    return re.sub(r"[^a-z0-9']", "", w.lower())


# ---- Ganzer Text in einem Durchgang ----
# Nutzer-Clip 2026-12-22 (21 s): Text lief ab 3,5 s immer weiter hinterher, am Ende 6 s zu spät. Nachgestellt:
# die Zeiten der Erkennung stimmten auf 0,1 s, aber ``confirm`` verschob ein Wort samt Rest seiner Zeile, schob beim
# Zusammenstoß alle folgenden Wörter weiter (Domino), ``refine`` suchte ab der falschen Stelle weiter und ``settle``
# griff nicht ein, weil weniger als 60 % passten. Deshalb jetzt eine einzige Suche statt drei Nachbesserungen: der
# ganze Text über den ganzen Clip, und jedes Wort bezahlt für den Abstand zu dem, was die Erkennung sagt.
PLACE_PER_S = 4.0     # Kosten je Sekunde Abstand zur bisherigen Zeit (Log-Einheiten)
PLACE_FREE_S = 0.25   # so weit kostenlos (Streuung der Erkennung)
PLACE_SKIP = 20.0     # Kosten, ein Wort auszulassen (nicht gesungen oder nicht zu hören): richtet sich dann nach den
                      # Nachbarn, statt alle folgenden mitzuziehen
PLACE_HEARD = 1.0     # Whisper hörte dasselbe Wort an anderer Stelle: dort nur diese Kosten ...
PLACE_HEARD_S = 0.15  # ... so nah daran
PLACE_HEARD_RANGE_S = 4.0  # ... und höchstens so weit von der bisherigen Zeit
PLACE_PROOF = 2.0     # Gutschrift, wo Whisper genau dieses Wort hörte (ein Beleg wie der Klang, nicht nur eine Vermutung)
PLACE_PROOF_S = 0.3   # so nah daran voll, danach in derselben Spanne auslaufend
PLACE_EDGE0_S = 0.05  # Whisper legt das erste Wort oft auf 0,00, auch wenn es erst später gesungen wird
PLACE_EDGE_S = 0.5    # am Rand (nur ein gefundener Nachbar) rücken andere Zeilen höchstens so weit mit


def _split(words: list[str]) -> list[list]:
    out = []
    for w in words:
        tm, txt = w.split(":", 1)
        p = [float(x) for x in tm.split("-") if x]
        out.append([p[0], p[-1], txt])
    return out


def _path(logp: np.ndarray, toks: list[list[int]], cost: np.ndarray, blank: int) -> list[int | None]:
    """Bester Weg durch alle Wörter (Viterbi, CTC). ``cost[i, t]``: Zusatzkosten, Wort i bei Schritt t zu beginnen.
    Zwischen den Wörtern ist alles erlaubt (Pause, anderer Laut: ``GARBAGE``), jedes Wort darf für ``PLACE_SKIP``
    ausfallen. Rückgabe je Wort der erste Schritt oder None (ausgelassen)."""
    T, N = logp.shape[0], len(toks)
    ext, between, start, gap = [blank], [True], [], [0]
    for tk in toks:
        for k, x in enumerate(tk):
            if k:
                ext.append(blank)
                between.append(False)
            else:
                start.append(len(ext))
            ext.append(x)
            between.append(False)
        gap.append(len(ext))
        ext.append(blank)
        between.append(True)
    S = len(ext)
    ext_, betw, st, gp = np.array(ext), np.array(between), np.array(start), np.array(gap)
    other = np.maximum(logp[:, blank], np.delete(logp, blank, axis=1).max(axis=1) - GARBAGE)
    lp = logp[:, ext_].copy()
    lp[:, betw] = other[:, None]
    # Laut direkt nach Laut (Blank dazwischen fällt weg), auch über die Wortgrenze; gleiche Laute brauchen den Blank
    direct = np.array([s >= 2 and s % 2 == 1 and ext[s] != ext[s - 2] for s in range(S)])
    enter = np.zeros((T, S))
    enter[:, st] = -cost.T
    ramp = PLACE_SKIP * np.arange(N + 1)
    NEG = -1e15
    back, jump = np.zeros((T, S), np.int8), np.zeros((T, N + 1), np.int32)

    def skip(a: np.ndarray) -> np.ndarray:
        """Wörter auslassen: von jedem Zwischenraum zu jedem späteren, Kosten je Wort. Rückgabe: woher."""
        v = a[gp] + ramp
        best = np.maximum.accumulate(v)
        src = np.maximum.accumulate(np.where(v >= best, np.arange(N + 1), 0))
        a[gp] = best - ramp
        return src

    a = np.full(S, NEG)
    a[0] = 0.0
    skip(a)
    cand = np.full((3, S), NEG)  # bleiben, von s-1, von s-2
    for t in range(T):
        cand[:] = NEG
        cand[0] = a if t else np.where(betw, a, NEG)
        cand[1, 1:] = a[:-1]
        cand[2, 2:] = np.where(direct[2:], a[:-2], NEG)
        cand[1:] += enter[t]
        how = np.argmax(cand, axis=0)
        a = cand[how, np.arange(S)] + lp[t]
        back[t] = how
        jump[t] = skip(a)
    word_at, gap_at = {int(x): i for i, x in enumerate(st)}, {int(x): i for i, x in enumerate(gp)}
    first: list[int | None] = [None] * N
    s = S - 1 if a[S - 1] >= a[S - 2] else S - 2
    for t in range(T - 1, -1, -1):
        if s in gap_at:
            s = int(gp[jump[t][gap_at[s]]])
        h = int(back[t, s])
        if h and s in word_at:
            first[word_at[s]] = t
        s -= h
    return first


def place(words: list[str], logp: np.ndarray, vocab: Vocab, sung: list[str] | None = None,
          voice: np.ndarray | None = None) -> tuple[list[str], int]:
    """Wörter "a-e:WORT" im Gesang wiederfinden: Reihenfolge fest, ein Durchgang über den ganzen Clip. Je Wort zählen
    der Klang (Sprachmodell), der Abstand zur bisherigen Zeit und ob Whisper dasselbe Wort dort hörte. Deutlich
    gefundene Wörter (Wortanfang ≥ ``SURE_LOGP``) bekommen die gefundene Zeit; die übrigen verschieben sich wie ihre
    gefundenen Nachbarn und bleiben zwischen ihnen. Das Ende eines Worts vor einer Lücke über 1 s kommt aus der
    Lautstärke. Rückgabe (Wörter, Zahl der gefundenen)."""
    items = _split(words)
    enc = [(i, ids) for i, ids in ((i, vocab.encode(it[2].rstrip(EOL))) for i, it in enumerate(items)) if ids]
    if not enc or logp.shape[0] < 3:
        return words, 0
    at = np.arange(logp.shape[0]) * FRAME
    heard = [(a, _norm(txt)) for a, _, txt in _split(sung or [])]
    cost = np.zeros((len(enc), len(at)))
    for k, (i, _) in enumerate(enc):
        a0, nw = items[i][0], _norm(items[i][2])
        c = PLACE_PER_S * np.maximum(np.abs(at - a0) - PLACE_FREE_S, 0.0)
        proof = np.zeros(len(at))
        for a, w in heard:
            if a < PLACE_EDGE0_S:  # klebt am Anfang des Ausschnitts: keine gehörte Stelle
                continue
            near = abs(a - a0) <= PLACE_FREE_S  # kurze Wörter ("I", "to") kommen zu oft vor: nur an ihrer Stelle
            if (len(nw) >= 3 and abs(a - a0) <= PLACE_HEARD_RANGE_S or near) and _same(w, nw):
                if not near:
                    c = np.minimum(c, PLACE_HEARD + PLACE_PER_S * np.maximum(np.abs(at - a) - PLACE_HEARD_S, 0.0))
                proof = np.maximum(proof, np.clip(2.0 - np.abs(at - a) / PLACE_PROOF_S, 0.0, 1.0))
        cost[k] = c - PLACE_PROOF * proof
    # sicher heißt: der Wortanfang ist deutlich (er bestimmt die gezeigte Zeit), nicht irgendein Wortteil (Nutzer-Clip
    # 2026-12-15: nur das "s" von "it's" passte auf einen gehaltenen Ton, 3,3 s zu früh)
    found = {}
    for (i, ids), t in zip(enc, _path(logp, [ids for _, ids in enc], cost, vocab.blank)):
        if t is not None and float(logp[max(t - 1, 0):t + 2, ids[0]].max()) >= SURE_LOGP:
            found[i] = t * FRAME
    if not found:
        return words, 0
    old, new, sure = [it[0] for it in items], [it[0] for it in items], sorted(found)
    line = np.cumsum([0] + [it[2].endswith(EOL) for it in items])  # Zeile je Wort
    for i, t in found.items():
        new[i] = t
    for p, q in zip([None, *sure], [*sure, None]):  # Wörter zwischen zwei gefundenen
        lo, hi = 0 if p is None else p + 1, len(items) if q is None else q
        if hi <= lo:
            continue
        dp, dq = None if p is None else new[p] - old[p], None if q is None else new[q] - old[q]
        for k in range(lo, hi):
            if p is None or q is None:  # vor dem ersten, nach dem letzten: ein einzelnes weit verschobenes Wort nimmt
                d, near = (dq, q) if p is None else (dp, p)  # nur seine Zeile mit, nicht alle anderen
                new[k] = old[k] + (d if line[k] == line[near] or abs(d) <= PLACE_EDGE_S else 0.0)
            else:
                f = min(max((old[k] - old[p]) / max(old[q] - old[p], 1e-6), 0.0), 1.0)
                new[k] = old[k] + dp + (dq - dp) * f
        ts = new[lo:hi]
        if all(x < y for x, y in zip(ts, ts[1:])) and (p is None or ts[0] > new[p] + 0.05) and \
                (q is None or ts[-1] < new[q] - 0.05) and ts[0] >= 0:
            continue
        for m, k in enumerate(range(lo, hi), 1):  # passt nicht dazwischen: gleichmäßig verteilen
            if p is None:
                new[k] = max(new[q] - 0.25 * (hi - k), 0.0)
            elif q is None:
                new[k] = max(new[k], new[p] + 0.25 * m)
            else:
                new[k] = new[p] + m * (new[q] - new[p]) / (hi - lo + 1)
    for k, it in enumerate(items):
        it[0], it[1] = new[k], max(it[1] + new[k] - old[k], new[k] + 0.1)
    _held_ends(items, voice)
    out, last = [], -1e9
    for a, e, txt in items:  # Reihenfolge bleibt, nie zwei Wörter gleichzeitig, nie vor dem Videostart
        a = max(a, last + 0.05, 0.0)
        out.append(f"{a:.2f}-{max(e, a + 0.1):.2f}:{txt}")
        last = a
    return out, len(found)


def _held_ends(items: list[list], voice: np.ndarray | None) -> None:
    """Vor einer Lücke über ``HELD_GAP_S`` endet das Wort, wo die Stimme verstummt (gehaltener Ton gegen Pause; sonst
    stand "ALL" nur kurz, obwohl es 2,6 s gesungen wurde)."""
    if voice is None:
        return
    quiet, need = voice < VOICE_DB, max(int(round(VOICE_GAP_S / FRAME)), 1)
    for i, it in enumerate(items):
        nxt = items[i + 1][0] if i + 1 < len(items) else len(voice) * FRAME
        if nxt - it[0] <= HELD_GAP_S:
            continue
        end, k0 = nxt - 0.05, int(it[0] / FRAME)
        # die Stille vor dem Einsatz zählt nicht als Ende (Testbank Song 08: Wort 0,1 s zu früh gesetzt, dadurch
        # stand ein 1,8 s gehaltener Ton nur 0,1 s)
        on = next((k for k in range(k0, min(k0 + int(HELD_ON_S / FRAME), len(voice))) if not quiet[k]), k0)
        for k in range(max(on + 1, k0 + 2), min(int(nxt / FRAME), len(voice))):
            if quiet[k:k + need].all():
                end = k * FRAME
                break
        it[1] = round(max(min(end, nxt - 0.05), it[0] + 0.1), 2)
