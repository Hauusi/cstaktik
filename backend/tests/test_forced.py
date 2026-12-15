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


def test_align_line_finds_tokens_and_ignores_shorter_fakes():
    lp = _logp({30: 0, 40: 1, 52: 2, 5: 0})  # "you" auch bei 5 (Echo), die Zeile liegt bei 30/40/52
    first, conf = forced.align_line(lp, [0, 1, 2], [0, 1, 2], 0, 100, 3)
    assert first == {0: 30, 1: 40, 2: 52} and min(conf.values()) > -1


def test_refine_moves_line_by_sure_words_only():
    lp = _logp({30: 0, 40: 1})  # "run" ohne Ausschlag: unsicher, folgt der Zeile
    words = ["0.90-1.10:you", "1.30-1.50:better", "1.80-2.00:run¶"]
    out, n = forced.refine(words, lp, _Voc())
    t = [float(w.split("-")[0]) for w in out]
    assert n == 2 and abs(t[0] - 1.20) < 0.01 and abs(t[1] - 1.60) < 0.01
    assert abs(t[2] - (1.80 + 0.30)) < 0.06  # um den Median der sicheren (+0,30) verschoben


def test_features_shape_and_no_model():
    f = forced.features(np.random.default_rng(1).uniform(-0.1, 0.1, 16000).astype(np.float32))
    assert f.shape == (100, 80) and abs(float(f.mean())) < 1e-3
    assert forced.refine_words(["0.1-0.2:you"], np.zeros(32000, np.float32)) == (["0.1-0.2:you"], 0)  # ohne Modell


def test_refine_never_before_video_start():
    """Testbank Song 13: Zeile am Videostart um -0,12 s verschoben, "-0.12-0.28" brachte die nächste Stufe zum
    Absturz (im Tool fiel die ganze Feinabstimmung weg)."""
    lp = _logp({7: 1, 12: 2})  # "better" 0,28 statt 0,40, "run" 0,48 statt 0,60: Zeile -0,12 s
    words = ["0.00-0.40:you", "0.40-0.60:better", "0.60-0.80:run¶"]
    out, n = forced.refine(words, lp, _Voc())
    assert n == 2 and all(not w.startswith("-") for w in out) and out[0].startswith("0.00-")
    out2, _ = forced.settle(out, lp, _Voc())  # nächste Stufe liest die Zeiten
    assert len(out2) == 3


class _VocEdge:
    blank = 3

    def encode(self, w):
        return {"aa": [0], "bbbb": [1], "cccc": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def test_settle_first_word_may_jump_back_to_video_start_side():
    """Testbank Song 21: erstes Wort bei 1,44 s gesungen (Modell sicher, Gesangsspur aktiv), über den rechten
    Nachbarn auf 2,87 s geschätzt (dort Stille). Der Videostart begrenzt links: das Wort springt nach vorn."""
    lp = _logp({36: 0, 78: 0, 84: 1, 126: 0, 132: 1, 144: 2}, n=170)
    words = ["2.87-3.13:aa", "3.12-3.33:aa", "3.36-4.04:bbbb", "5.04-5.40:aa", "5.28-5.74:bbbb", "5.76-6.32:cccc"]
    voice = np.full(170, -30.0)
    for a, b in ((35, 55), (77, 100), (125, 160)):
        voice[a:b] = 0.0
    out, n = forced.settle(words, lp, _VocEdge(), voice)
    assert out[0].startswith("1.44-") and out[1].startswith("3.12-")
    # dort Stille in der Gesangsspur: kein Sprung
    voice[30:60] = -30.0
    out, n = forced.settle(words, lp, _VocEdge(), voice)
    assert out[0].startswith("2.87-")


def test_refine_needs_two_agreeing_sure_words():
    """Ein einzelnes sicheres Wort verschiebt seine Zeile nicht (Nutzer: bestätigter Anfang rutschte sonst weg)."""
    lp = _logp({30: 0})
    words = ["0.00-0.40:you", "0.94-1.20:better", "1.44-1.60:run\u00b6"]
    out, n = forced.refine(words, lp, _Voc())
    assert n == 0 and out[0].startswith("0.00-")


class _Voc2:
    blank = 3

    def encode(self, w):
        return {"cannibal": [0, 1], "i": [2], "am": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def test_confirm_when_model_and_whisper_agree():
    """Nutzer-Clip: LRCLIB "cannibal" 2 s zu früh; Modell (deutlicher Ausschlag) und Whisper hören es bei 5,32/5,36."""
    lp = np.full((200, 4), -8.0)
    lp[:, 3] = -0.05
    lp[133, 0], lp[133, 3] = -0.2, -5.0  # 133 x 0,04 = 5,32 s
    words = ["2.85-3.08:I", "3.08-3.31:am", "3.31-3.80:cannibal¶", "8.58-8.83:I"]
    out, n = forced.confirm(words, lp, _Voc2(), ["5.36-5.80:cannibal"])
    t = [float(w.split("-")[0]) for w in out]
    assert n == 1 and abs(t[2] - 5.32) < 0.01 and t[0] == 2.85 and t[3] == 8.58  # nur dieses Wort, Folgezeile bleibt
    out2, n2 = forced.confirm(words, lp, _Voc2(), ["7.50-7.80:cannibal"])  # Whisper woanders: keine Bestätigung
    assert n2 == 0 and out2[2].startswith("3.31")


def test_confirm_pushes_echo_words_to_next_heard():
    """Korrigiertes "cannibal" darf nicht mit dem Echo zusammenstoßen: Echo rückt auf das nächste gehörte."""
    lp = np.full((250, 4), -8.0)
    lp[:, 3] = -0.05
    lp[133, 0], lp[133, 3] = -0.2, -5.0
    words = ["3.31-3.80:cannibal¶", "5.38-5.70:(cannibal,", "6.36-6.70:cannibal,", "7.06-7.30:I"]
    sung = ["5.38-5.70:cannibal", "6.36-6.70:cannibal", "7.28-7.50:cannibal", "8.34-8.60:I"]
    out, n = forced.confirm(words, lp, _Voc2(), sung)
    t = [float(w.split("-")[0]) for w in out]
    assert n == 1 and abs(t[0] - 5.32) < 0.01 and t[1] == 6.36 and t[2] == 7.28 and t[3] == 8.34


class _VocPrefix:
    blank = 3

    def encode(self, w):
        return {"zorbity": [0, 1], "zor": [0], "wal": [2]}.get(w.rstrip(forced.EOL).lower(), [])


def test_confirm_needs_same_whole_word():
    """Testbank Song 05: kürzeres Wort mit gleichem Anfang aus der nächsten Zeile (Platzhalter "zor") bestätigte
    "zorbity" 2,3 s zu spät; Whisper hörte "zorbity" an der richtigen Stelle. Kein Verschieben."""
    lp = np.full((250, 4), -8.0)
    lp[:, 3] = -0.05
    lp[194, 0], lp[194, 3] = -0.2, -5.0  # 194 x 0,04 = 7,76 s: deutlicher Ausschlag nur für den Wortanfang
    words = ["5.14-5.26:wal", "5.42-5.72:zorbity", "7.40-7.70:wal¶"]
    sung = ["5.14-5.26:wal", "5.42-5.72:zorbity", "7.76-7.96:zor"]
    out, n = forced.confirm(words, lp, _VocPrefix(), sung)
    assert n == 0 and out[1].startswith("5.42")
    # dasselbe Wort, nur leicht anders gehört: bestätigt weiter
    out2, n2 = forced.confirm(words, lp, _VocPrefix(), ["7.76-7.96:zorbitty"])
    assert n2 == 1 and abs(float(out2[1].split("-")[0]) - 7.76) < 0.01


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


def test_settle_moves_short_word_out_of_a_held_note():
    """Nutzer-Clip: "all" gehalten, "I" erst danach gesungen; gezeigt 1,9 s zu früh, keine Stufe durfte es schieben."""
    lp = _lp3({10: 0, 30: 1, 190: 2, 205: 3, 230: 4})  # one 0,4  two 1,2  I 7,6  need 8,2  you 9,2
    words = ["0.40-0.60:one", "1.20-1.50:two", "5.80-6.00:I", "8.05-8.40:need", "9.20-9.40:you¶"]
    voice = np.full(250, -3.0)
    voice[186:189] = -40.0  # kurze Pause vor "I"
    out, n = forced.settle(words, lp, _Voc3(), voice)
    t = [float(w.split("-")[0]) for w in out]
    assert abs(t[2] - 7.60) < 0.01 and abs(t[3] - 8.20) < 0.01 and t[:2] == [0.40, 1.20] and n == 2
    assert out[1].startswith("1.20-7.44:")  # "two" gehalten bis zur Pause, nicht bis zum geschätzten Ende


def test_settle_moves_single_words_only_not_whole_groups():
    """Weit springen darf nur ein einzelnes Wort zwischen bestätigten Nachbarn; springt eine Wortgruppe, bleibt sie
    (könnte eine Wiederholung im Song sein, die im Songtext fehlt)."""
    lp = _lp3({10: 0, 30: 1, 190: 2, 205: 3, 230: 4})
    words = ["0.40-0.60:one", "1.20-1.50:two", "5.80-6.00:I", "6.00-6.20:need", "9.20-9.40:you\u00b6"]
    out, _ = forced.settle(words, lp, _Voc3())
    assert out[2].startswith("5.80-") and out[3].startswith("6.00-")


def test_settle_changes_nothing_when_text_does_not_fit():
    """Bestätigen die sicheren Wörter die bisherige Zuordnung nicht, bleibt alles (anderer Text, falsche Stelle)."""
    lp = _lp3({10: 0, 30: 1, 190: 2, 205: 3, 230: 4})
    words = ["3.00-3.20:one", "4.00-4.20:two", "5.00-5.20:I", "6.00-6.20:need", "7.00-7.20:you"]
    assert forced.settle(words, lp, _Voc3()) == (words, 0)


def test_settle_moves_unsure_words_with_their_neighbours():
    """Liegt die ganze Stelle gleich weit daneben, rückt ein unsicheres Wort mit seinen sicheren Nachbarn mit."""
    lp = _lp3({10: 0, 30: 1, 205: 3, 230: 4})  # "I" ohne Ausschlag (unsicher)
    words = ["0.40-0.60:one", "0.90-1.10:two", "4.00-4.20:I", "7.90-8.10:need", "9.20-9.40:you\u00b6"]
    t = [float(w.split("-")[0]) for w in forced.settle(words, lp, _Voc3())[0]]
    assert abs(t[1] - 1.20) < 0.01 and abs(t[3] - 8.20) < 0.01 and abs(t[2] - 4.30) < 0.01  # beide +0,3: mit
    words[1] = "1.20-1.40:two"  # Nachbarn uneinig (0 und +0,3): unsicheres Wort bleibt
    t = [float(w.split("-")[0]) for w in forced.settle(words, lp, _Voc3())[0]]
    assert t[2] == 4.00


class _Voc4:
    blank = 5

    def encode(self, w):
        return {"one": [0], "two": [1], "its": [2, 3], "you": [4]}.get(w.rstrip(forced.EOL).lower(), [])


def test_settle_judges_a_word_by_its_start():
    """Nutzer-Clip: "it's" nirgends deutlich ("▁it" < −9), nur sein "s" passte auf das gehaltene "complete" davor.
    Sicherheit zählt am Wortanfang: das Wort bleibt, statt 3,3 s zu früh zu springen."""
    lp = _lp3({10: 0, 30: 1, 60: 3, 230: 4})
    lp[:, 2] = -9.0  # Anfang von "its" überall schwach
    words = ["0.40-0.60:one", "1.20-1.50:two", "8.00-8.20:its", "9.20-9.40:you¶"]
    out, _ = forced.settle(words, lp, _Voc4())
    assert out[2].startswith("8.00-")
