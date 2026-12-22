"""Forced Alignment: Viterbi findet die Zeile an der richtigen Stelle, nur sichere Wörter verschieben die Zeile."""

import numpy as np

from cstaktik import forced


class _Voc:
    blank = 3

    def encode(self, w):
        return {"you": [0], "better": [1], "run": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def _logp(peaks, n=100):
    """Künstliche Modell-Ausgabe: überall Blank, an den angegebenen Schritten deutlich das Token."""
    lp = np.full((n, 4), -8.0)
    lp[:, 3] = -0.05
    for t, k in peaks.items():
        lp[t, k], lp[t, 3] = -0.1, -5.0
    return lp


def _t(words):
    return [float(w.split("-")[0]) for w in words]


def test_place_unsure_word_follows_its_neighbours():
    lp = _logp({30: 0, 40: 1})  # "run" ohne Ausschlag: unsicher, rückt mit der Zeile (+0,30)
    out, n = forced.place(["0.90-1.10:you", "1.30-1.50:better", "1.80-2.00:run¶"], lp, _Voc())
    assert n == 2 and np.allclose(_t(out), [1.20, 1.60, 2.10], atol=0.011)


def test_features_shape_and_no_model():
    f = forced.features(np.random.default_rng(1).uniform(-0.1, 0.1, 16000).astype(np.float32))
    assert f.shape == (100, 80) and abs(float(f.mean())) < 1e-3
    assert forced.refine_words(["0.1-0.2:you"], np.zeros(32000, np.float32)) == (["0.1-0.2:you"], 0)  # ohne Modell


def test_place_never_before_video_start():
    """Testbank Song 13: Zeile am Videostart um -0,12 s verschoben, "-0.12-0.28" brachte die nächste Stufe zum
    Absturz (im Tool fiel die ganze Feinabstimmung weg)."""
    lp = _logp({7: 1, 12: 2})  # "better" 0,28 statt 0,40, "run" 0,48 statt 0,60: Zeile -0,12 s
    out, n = forced.place(["0.00-0.40:you", "0.40-0.60:better", "0.60-0.80:run¶"], lp, _Voc())
    assert n == 2 and min(_t(out)) >= 0 and _t(out) == sorted(_t(out)) and not any(w.startswith("-") for w in out)


class _VocEdge:
    blank = 3

    def encode(self, w):
        return {"aa": [0], "bbbb": [1], "cccc": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def test_place_first_word_may_jump_back_to_video_start_side():
    """Testbank Song 21: erstes Wort bei 1,44 s gesungen (Modell sicher), auf 2,87 s geschätzt (dort Stille)."""
    lp = _logp({36: 0, 78: 0, 84: 1, 126: 0, 132: 1, 144: 2}, n=170)
    words = ["2.87-3.13:aa", "3.12-3.33:aa", "3.36-4.04:bbbb", "5.04-5.40:aa", "5.28-5.74:bbbb", "5.76-6.32:cccc"]
    out, _ = forced.place(words, lp, _VocEdge())
    assert np.allclose(_t(out), [1.44, 3.12, 3.36, 5.04, 5.28, 5.76], atol=0.011)


class _Voc2:
    blank = 3

    def encode(self, w):
        return {"cannibal": [0, 1], "i": [2], "am": [2]}.get(w.strip(forced.EOL + "(,").lower(), [])


def _lp4(peaks, n=250):
    lp = np.full((n, 4), -8.0)
    lp[:, 3] = -0.05
    for t, k in peaks.items():
        lp[t, k], lp[t, 3] = -0.2, -5.0
    return lp


def test_place_far_when_whisper_heard_the_word_there():
    """Nutzer-Clip: LRCLIB "cannibal" 2 s zu früh; Modell und Whisper hören es bei 5,32/5,36. Seine Zeile rückt mit,
    die nächste nicht (Nutzer-Clip 2026-12-22: ein verschobenes Wort zog alle folgenden Zeilen mit)."""
    lp = _lp4({133: 0})
    words = ["2.85-3.08:I", "3.08-3.31:am", "3.31-3.80:cannibal¶", "8.58-8.83:I"]
    out, n = forced.place(words, lp, _Voc2(), ["5.36-5.80:cannibal"])
    assert n == 1 and abs(_t(out)[2] - 5.32) < 0.01 and _t(out)[3] == 8.58
    # 4,7 s weiter und nur vom Modell gehört: anderes Vorkommen im Song, nichts verschieben
    out2, n2 = forced.place(words[:3], _lp4({200: 0}), _Voc2(), ["3.40-3.80:cannibal"])
    assert n2 == 0 and out2 == words[:3]


def test_place_echo_words_keep_their_own_heard_times():
    """Nutzer-Clip: Echo "(cannibal," stand 0,06 s nach dem korrigierten "cannibal"."""
    lp = _lp4({133: 0, 136: 1, 158: 0, 161: 1, 181: 0, 184: 1, 208: 2})
    words = ["3.31-3.80:cannibal¶", "5.38-5.70:(cannibal,", "6.36-6.70:cannibal,", "7.06-7.30:I"]
    sung = ["5.38-5.70:cannibal", "6.36-6.70:cannibal", "7.28-7.50:cannibal", "8.34-8.60:I"]
    out, n = forced.place(words, lp, _Voc2(), sung)
    assert n == 4 and np.allclose(_t(out), [5.32, 6.32, 7.24, 8.32], atol=0.011)


class _VocPrefix:
    blank = 3

    def encode(self, w):
        return {"zorbity": [0, 1], "zor": [0], "wal": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def test_place_needs_same_whole_word():
    """Testbank Song 05: kürzeres Wort mit gleichem Anfang aus der nächsten Zeile (Platzhalter "zor") bestätigte
    "zorbity" 2,3 s zu spät; Whisper hörte "zorbity" an der richtigen Stelle. Kein Verschieben."""
    lp = _lp4({194: 0})  # 7,76 s: deutlicher Ausschlag nur für den Wortanfang
    words = ["5.14-5.26:wal", "5.42-5.72:zorbity", "7.40-7.70:wal¶"]
    out, _ = forced.place(words, lp, _VocPrefix(), ["5.14-5.26:wal", "5.42-5.72:zorbity", "7.76-7.96:zor"])
    assert out == words
    # dasselbe Wort, nur leicht anders gehört: gilt
    out2, _ = forced.place(words[:2], lp, _VocPrefix(), ["7.76-7.96:zorbitty"])
    assert abs(_t(out2)[1] - 7.76) < 0.01


class _Voc3:
    blank = 5

    def encode(self, w):
        return {"one": [0], "two": [1], "i": [2], "need": [3], "you": [4]}.get(w.rstrip(forced.EOL).lower(), [])


def _lp3(peaks, n=250):
    lp = np.full((n, 6), -12.0)
    lp[:, 5] = -0.05
    for t, k in peaks.items():
        lp[t, k], lp[t, 5] = -0.5, -5.0
    return lp


def test_place_moves_short_word_out_of_a_held_note():
    """Nutzer-Clip: "all" gehalten, "I" erst danach gesungen; gezeigt 1,9 s zu früh, keine Stufe durfte es schieben."""
    lp = _lp3({10: 0, 30: 1, 190: 2, 205: 3, 230: 4})  # one 0,4  two 1,2  I 7,6  need 8,2  you 9,2
    words = ["0.40-0.60:one", "1.20-1.50:two", "5.80-6.00:I", "8.05-8.40:need", "9.20-9.40:you¶"]
    voice = np.full(250, -3.0)
    voice[186:189] = -40.0  # kurze Pause vor "I"
    out, _ = forced.place(words, lp, _Voc3(), None, voice)
    assert np.allclose(_t(out), [0.40, 1.20, 7.60, 8.20, 9.20], atol=0.011)
    assert out[1].startswith("1.20-7.44:")  # "two" gehalten bis zur Pause, nicht bis zum geschätzten Ende


class _Voc6:
    blank = 6

    def encode(self, w):
        return {"one": [0], "two": [1], "three": [2], "four": [3], "five": [4], "zorbity": [5]}.get(
            w.rstrip(forced.EOL).lower(), [])


DOMINO = ["1.00-1.20:one", "1.40-1.60:two¶", "2.00-2.30:zorbity¶", "2.40-2.60:three", "2.80-3.00:four¶",
          "3.20-3.40:one", "3.60-3.80:five¶", "4.80-5.00:two", "5.20-5.40:three¶"]


def domino_logp():
    lp = np.full((150, 7), -12.0)
    lp[:, 6] = -0.05
    for t, k in {25: 0, 35: 1, 60: 2, 70: 3, 80: 0, 90: 4, 110: 5, 120: 1, 130: 2}.items():
        lp[t, k], lp[t, 6] = -0.5, -5.0  # Schritt 110 = 4,4 s: "zorbity"
    return lp


def test_place_one_wrong_word_does_not_push_the_rest():
    """Nutzer-Clip 2026-12-22: Whisper (small) hörte ein Wort 2,4 s später noch einmal, das Modell schlug dort auch an.
    Die alte Stufe schob das Wort dorthin und jedes folgende dahinter (Domino): alles bis zum Ende bis 6 s zu spät.
    Jetzt bleiben die richtig erkannten Wörter, das eine richtet sich nach seinen Nachbarn."""
    sung = [w.rstrip("¶") for w in DOMINO if "zor" not in w] + ["4.40-4.60:zorbity"]
    out, n = forced.place(DOMINO, domino_logp(), _Voc6(), sung)
    assert n == 8 and np.allclose(_t(out), _t(DOMINO), atol=0.011)


def test_place_keeps_everything_when_nothing_is_found():
    words = ["3.00-3.20:one", "4.00-4.20:two", "5.00-5.20:I"]
    assert forced.place(words, _lp3({}), _Voc3()) == (words, 0)


class _Voc4:
    blank = 5

    def encode(self, w):
        return {"one": [0], "two": [1], "its": [2, 3], "you": [4]}.get(w.rstrip(forced.EOL).lower(), [])


def test_place_judges_a_word_by_its_start():
    """Nutzer-Clip: "it's" nirgends deutlich ("▁it" < −9), nur sein "s" passte auf das gehaltene "complete" davor.
    Sicherheit zählt am Wortanfang: das Wort bleibt, statt 3,3 s zu früh zu springen."""
    lp = _lp3({10: 0, 30: 1, 60: 3, 230: 4})
    lp[:, 2] = -9.0  # Anfang von "its" überall schwach
    out, _ = forced.place(["0.40-0.60:one", "1.20-1.50:two", "8.00-8.20:its", "9.20-9.40:you¶"], lp, _Voc4())
    assert out[2].startswith("8.00-")


def test_held_end_ignores_silence_before_the_onset():
    """Wort etwas zu früh gesetzt: die Stille bis zum Einsatz ist nicht das Wortende."""
    voice = np.full(200, -80.0)
    voice[int(1.2 / forced.FRAME):int(3.0 / forced.FRAME)] = 0.0
    items = [[1.0, 1.1, "WORT"], [4.0, 4.3, "WORT"]]
    forced._held_ends(items, voice)
    assert abs(items[0][1] - 3.0) < 0.1


def _weak_and_strong():
    """Wörter leise an ihrer Stelle (1,2/1,6/2,0 s), deutlicher Anklang je 0,85 s davor."""
    lp = np.full((100, 4), -14.0)
    lp[:, 3] = 0.0
    for k, t in enumerate((30, 40, 50)):
        lp[t, k], lp[t, 3] = -1.5, -0.1
        lp[t - 21, k], lp[t - 21, 3] = 0.0, -14.0
    return lp


def test_place_trusts_words_whisper_heard_right_there():
    """Testbank Song 20: die Erkennung hörte fünf Wörter hintereinander an der richtigen Stelle, der Klang war dort
    schwächer als ein Anklang davor. Gesucht wurde trotzdem davor, bis 1,3 s zu früh."""
    words = ["1.20-1.50:you", "1.60-1.90:better", "2.00-2.30:run¶"]
    out, _ = forced.place(words, _weak_and_strong(), _Voc(), words)
    assert np.allclose(_t(out), [1.20, 1.60, 2.00], atol=0.05)
    out, _ = forced.place(words, _weak_and_strong(), _Voc(), None)  # ohne Beleg zählt der Klang
    assert _t(out)[0] < 0.6


def test_place_ignores_a_heard_word_glued_to_the_start():
    """Whisper legt das erste Wort oft auf 0,00: das ist kein Beleg, dass es dort gesungen wird."""
    lp = _logp({20: 0, 40: 1, 50: 2})
    words = ["0.00-0.80:you", "1.60-1.90:better", "2.00-2.30:run¶"]
    out, _ = forced.place(words, lp, _Voc(), words)
    assert abs(_t(out)[0] - 0.80) < 0.05
