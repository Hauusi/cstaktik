"""Meme-Clip: Kill-Zeitpunkte aus Rahmen-Zählung und Schnittplan (ohne ffmpeg)."""

import math
from pathlib import Path

import pytest
from PIL import Image

from cstaktik import memeclip


def test_kills_bridge_short_dropouts_and_count_double_kills():
    cnt = [0] * 20 + [1] * 30 + [0] * 10 + [1] * 20 + [0] * 80 + [1] * 10 + [2] * 20 + [0] * 10
    ks = [t for t, _ in memeclip.kills_from_counts(cnt, fps=20)]
    assert ks == [1.0, 8.0, 8.5]  # Aussetzer von 0,5 s ist kein neuer Kill; 1 -> 2 ist ein zweiter
    assert memeclip.kills_from_counts([0] * 10 + [1] * 2 + [0] * 30) == []  # einzelnes Aufblitzen unter 0,2 s zählt nicht


def test_plan_cuts_dead_time_and_ends_on_freeze():
    box = (1100, 80, 1270, 105)
    segs = memeclip.plan([{"t": 4.15, "box": box}, {"t": 10.1, "box": box}], 18.0)
    kinds = [s["kind"] for s in segs]
    assert kinds == ["lead", "hit", "lead", "hit", "hold"]
    assert [s["text"] for s in segs if s["kind"] != "lead"] == ["+1", "+2", "2 KILLS"]
    assert segs[2]["ss"] > segs[1]["ss"] + segs[1]["d"] + 2  # Totzeit zwischen den Kills fällt weg
    assert segs[1]["ss"] < 4.05 < segs[1]["ss"] + segs[1]["d"]  # der Kill liegt in der Zeitlupe, nicht davor
    assert all(s["d"] > 0 for s in segs) and segs[-1]["d"] == memeclip.LAST_HOLD_S
    one = memeclip.plan([{"t": 0.2, "box": box}], 3.0)
    assert one[-1]["text"] == "KILL" and one[0]["ss"] >= 0


def test_beat_grid_finds_tempo_and_plan_puts_kills_on_beats():
    import numpy as np

    from cstaktik import beats

    env = np.zeros(1500)
    env[5::50] = 1.0  # ein Schlag alle 0,5 s (10 ms Raster) = 120 Schläge pro Minute
    g = beats.beat_grid(env)
    assert abs(g["bpm"] - 120) < 2 and abs(g["beats"][1] - g["beats"][0] - 0.5) < 0.02
    box = (1100, 80, 1270, 105)
    bt = [round(0.1 + 0.5 * i, 3) for i in range(27)]
    k2 = [{"t": 4.15, "box": box, "src": "a.mp4", "dur": 18.2}, {"t": 10.1, "box": box, "src": "a.mp4", "dur": 18.2},
          {"t": 3.0, "box": box, "src": "b.mp4", "dur": 9.0}]
    pl = memeclip.plan_beat(k2, 18.2, bt)
    hits = [s for s in pl["segments"] if s["kind"] == "hit"]
    assert len(hits) == 3 and all(any(abs(h["o0"] - b) < 0.001 for b in bt) for h in hits)  # Kill genau auf dem Schlag
    kinds = [s["kind"] for s in pl["segments"]]
    assert kinds[:6] == ["shot", "ramp", "hit", "shot", "ramp", "hit"]  # je Takt: Schnitt, Anlauf, Kill
    cuts = [s["o0"] for s in pl["segments"]]
    assert all(any(abs(c - b) < 0.002 for b in bt + [0.0]) or c < 0.11 for c in cuts)  # jeder Bildwechsel auf einem Schlag
    sh = pl["segments"][3]
    assert sh["ss"] + sh["d"] <= pl["segments"][4]["ss"] + 0.001  # der Schnitt zeigt die Szene vor dem Anlauf
    assert [round(hits[i + 1]["o0"] - hits[i]["o0"], 2) for i in range(2)] == [2.0, 2.0]  # fester Abstand: ein Takt
    assert hits[0]["o0"] <= 1.2 and hits[2]["src"] == "b.mp4"  # erster Kill früh; dritter aus dem zweiten Clip
    o = 0.0
    for s in pl["segments"]:  # lückenlos: jedes Segment beginnt, wo das vorige endet
        assert abs(s["o0"] - o) < 0.002 and s["ss"] >= 0, s
        o += s["out"]
    assert abs(o - pl["seconds"]) < 0.01
    from math import log

    r = next(s for s in pl["segments"] if s["kind"] == "ramp" and s["v0"] != s["v1"])  # Tempo gleitet, füllt die Lücke genau
    assert abs(r["d"] / (r["v1"] - r["v0"]) * log(r["v1"] / r["v0"]) - r["out"]) < 0.01 and r["v0"] > 1 > r["v1"]
    assert all(abs(h["out"] - 1.0) < 0.01 for h in hits)  # der Kill steht zwei Schläge lang in Zeitlupe
    assert memeclip.ramp_fit(2.0, 0.5)[1:] == (0.25, 0.25)  # zu wenig Material: gleichmäßig langsam
    assert memeclip.word_times(["A", "B", "1.45:C"], bt)[:3] == [(0.1, 0.6, "A"), (0.6, 1.45, "B"), (1.45, 1.95, "C")]


def test_onset_cut_and_word_merge():
    import numpy as np

    m = np.zeros(100)
    m[42:] = 5.0  # Bewegung setzt bei 4,2 s ein (10 Werte je Sekunde)
    assert abs(memeclip.onset_cut((10, m), 3.0, 6.0) - 4.1) < 0.15
    assert memeclip.onset_cut(None, 3.0, 6.0) == 6.0
    bt = [round(0.5 * i, 3) for i in range(20)]
    ws = memeclip.word_times(["1.00:I", "1.10:AM", "1.20:HERE", "2.0:NOW"], bt)
    assert [w[2] for w in ws] == ["I AM HERE", "NOW"]  # zu kurz hintereinander: zusammen, höchstens drei


def test_wall_picks_held_words_before_pause():
    bt = [round(0.5 * i, 3) for i in range(30)]
    words = ["1.00-1.15:TALK", "1.20-1.35:TO", "1.40-1.55:ME", "1.60-2.40:BABY", "2.90-3.05:IM", "3.10-3.30:GOING",
             "3.35-3.50:SO", "3.55-3.70:FAST"]
    wl = memeclip.word_list(words, bt)
    wb = next(x for x in wl if x["txt"] == "BABY")
    assert wb["sung"] == 2.4 and wb["next"] == 2.86  # an der Wand bis zum nächsten Wort (das 40 ms früher kommt)  # steht bis zum nächsten Wort
    picks = memeclip.wall_picks(wl)
    assert [x["txt"] for x in wl] == ["TALK TO ME", "BABY", "IM GOING", "SO FAST"]
    assert "BABY" in [wl[j]["txt"] for j in picks] and 0 not in picks  # gezogen + Pause ja, schnelle Wörter nein
    assert memeclip.wall_picks(memeclip.word_list(["EINS", "ZWEI"], bt)) == set()  # eingetippt: einfache Regel
    assert memeclip.word_times(["1.45:A"], bt) == [(1.45, 1.95, "A")]


def test_kill_beats_prefer_strong_and_vary():
    bt = [round(0.5 * i, 3) for i in range(40)]
    st = [0.1] * 40
    for i in (2, 7, 10, 16, 20, 25):
        st[i] = 1.0  # betonte Schläge
    kb = memeclip.kill_beats(4, 40, st, bt)
    assert kb == [2, 7, 10, 16]  # jeweils der starke Schlag im Fenster 3 bis 6
    gaps = [b - a for a, b in zip(kb, kb[1:])]
    assert len(set(gaps)) > 1  # kein starres Raster
    assert memeclip.kill_beats(3, 40, None, bt) == [2, 6, 10]  # ohne Stärken: gleichmäßig
    w = memeclip.word_list(["1.00-1.50:BABY", "2.00:EINS"], bt)
    assert w[0]["a"] == 0.96 and w[1]["a"] == 2.0  # gesungen: 40 ms früher; feste Zeit: genau


def test_sync_anchors_put_shots_on_eighth_notes():
    half = 0.25  # Achtelschlag bei 120 Schlägen pro Minute
    anc = memeclip.sync_anchors([1.4, 1.7, 1.95], s0=1.0, ks=2.2, gap=1.5, half=half)
    assert anc[0] == (1.0, 0.0) and anc[-1] == (2.2, 1.5)  # Anfang und Kill (auf dem Schlag) fest
    for (x0, y0), (x1, y1) in zip(anc, anc[1:]):
        assert x1 > x0 and y1 > y0  # zeitlich vorwärts
    for x, y in anc[1:]:
        assert abs((1.5 - y) / half - round((1.5 - y) / half)) < 1e-6  # jeder Schuss auf einem Achtelschlag
    for (x0, y0), (x1, y1) in zip(anc[1:], anc[2:]):
        assert memeclip.SYNC_MIN <= (x1 - x0) / (y1 - y0) <= memeclip.SYNC_MAX
    v = [(x1 - x0) / (y1 - y0) for (x0, y0), (x1, y1) in zip(anc, anc[1:])] + [memeclip.HIT_SLOW]
    assert all(max(a / b, b / a) <= memeclip.SYNC_JUMP + 1e-6 for a, b in zip(v, v[1:]))  # keine Tempo-Sprünge
    assert len(anc) >= 4  # mehrere Schüsse eingerastet
    assert memeclip.sync_anchors([], 1.0, 2.2, 1.5, half) == [(1.0, 0.0), (2.2, 1.5)]


def test_align_lyrics_keeps_text_and_fills_gaps():
    typed = "Talk to me baby im going blind".split()
    sung = ["1.00-1.20:talk", "1.25-1.40:too", "1.45-1.60:me", "1.65-2.40:Baby", "3.00-3.20:I'm", "3.80-4.10:blind"]
    out = memeclip.align_lyrics(typed, sung, 10.0)
    assert [w.split(":", 1)[1] for w in out] == typed  # Text bleibt der eingefügte, vollständig
    assert out[0] == "1.00-1.20:Talk" and out[3] == "1.65-2.40:baby" and out[6] == "3.80-4.10:blind"
    t_to, t_going = float(out[1].split(":")[0]), float(out[5].split(":")[0])
    assert 1.2 < t_to < 1.45 and 3.0 < t_going < 3.8  # verpasste Wörter zwischen die Nachbarn verteilt
    assert memeclip.align_lyrics(typed, None, 10.0) == typed
    assert memeclip.align_lyrics(typed, ["1.0-1.2:xyz"], 10.0) == typed  # nichts passt: unverändert


def test_hallucinated_segments_dropped():
    from types import SimpleNamespace as S
    assert memeclip._hallucinated(S(text=" Thanks for watching!", no_speech_prob=0.1, avg_logprob=-0.3))
    assert memeclip._hallucinated(S(text=" na na", no_speech_prob=0.8, avg_logprob=-1.4))
    assert not memeclip._hallucinated(S(text=" Im a diva", no_speech_prob=0.2, avg_logprob=-0.6))


def test_end_on_bar_and_brightness_match():
    bt = [round(0.5 * i, 3) for i in range(40)]
    h = memeclip.end_hold(5.0, bt, 2, 0.5)  # erster Kill auf Schlag 2: Takte beginnen bei 2, 6, 10, 14 ...
    assert 0.95 <= h <= 2.05 and round((5.0 + h) / 0.5) % 4 == 2
    assert memeclip.end_hold(19.5, bt, 2, 0.5) == 1.0  # Musik zu Ende: 2 Schläge
    off = memeclip.brightness_offsets({"hell.mp4": 150.0, "dunkel.mp4": 70.0})
    assert off["hell.mp4"] < 0 < off["dunkel.mp4"] and max(abs(v) for v in off.values()) <= 0.08
    assert memeclip.brightness_offsets({"a.mp4": 90.0}) == {"a.mp4": 0.0}


def test_transitions_and_sfx_only_at_scene_changes():
    segs = [{"kind": "shot", "o0": 0.0}, {"kind": "ramp", "o0": 0.5}, {"kind": "hit", "o0": 1.0, "out": 1.0},
            {"kind": "shot", "o0": 2.0}, {"kind": "ramp", "o0": 2.5}, {"kind": "hit", "o0": 3.0, "out": 1.0},
            {"kind": "hold", "o0": 4.0}]
    cuts = memeclip.transition_cuts(segs)
    assert cuts == [2.0]  # nur neue Szene nach einem Kill, nicht der Anfang, nicht innerhalb der Szene
    assert memeclip.transition_vf([]) == "" and "gblur" not in memeclip.transition_vf(cuts)  # Zoom ohne Unschärfe
    e = memeclip.sfx_expr(segs, 0.5, cuts)
    assert e.count("*pow((t-") == 2 and "sin(2*PI*(220" not in e and e.count("exp(-pow(") == 1 and "(t-1.000)" in e and "(t-3.000)" in e  # je Kill ein Riser und ein Impact


def test_whip_cuts_skip_drop_runs_and_seamless():
    segs = [{"o0": 0.0, "ss": 1.0, "d": 2.0, "src": "a"},
            {"o0": 2.0, "ss": 3.0, "d": 1.0, "src": "a"},          # nahtlos weiter im selben Clip: kein Wischen
            {"o0": 3.0, "ss": 9.0, "d": 1.0, "src": "a"},          # Sprung im selben Clip: Wischen
            {"o0": 4.0, "ss": 0.5, "d": 0.6, "src": "b", "run": True},
            {"o0": 4.6, "ss": 2.0, "d": 0.6, "src": "b", "run": True},  # innerhalb der Serie: hart
            {"o0": 5.2, "ss": 0.0, "d": 1.0, "src": "c"},          # Drop: weißer Blitz statt Wischen
            {"o0": 6.2, "ss": 4.0, "d": 1.0, "src": "a"}]
    assert memeclip.whip_cuts(segs, t_drop=5.2) == [3.0, 4.0, 6.2]
    assert memeclip.whip_vf([]) == ""
    vf = memeclip.whip_vf([3.0])
    assert vf.count("gblur") == 2 and "sigmaV=0" in vf and "between(t,2.950,3.049)" in vf


def test_word_frame_centered_pop_and_echo():
    import numpy as np
    from PIL import ImageFont

    font = ImageFont.truetype(str(memeclip.LYRIC_FONT), 60)
    fr = memeclip._word_frame("HEY", font, 400, 120, (17, 17, 17), (255, 255, 255, 80), (0, 230, 118), 5)
    a = np.array(fr)
    ys, xs = np.nonzero(a[:, :, 3] > 200)
    assert abs((xs.min() + xs.max()) / 2 - 200) < 8 and abs((ys.min() + ys.max()) / 2 - 60) < 8  # mittig
    green = (a[:, :, 1] > 180) & (a[:, :, 0] < 60) & (a[:, :, 3] > 150)
    assert green.sum() > 50  # farbiges Echo hinter dem Wort
    def solid(scale):
        im = memeclip._word_frame("HEY", font, 400, 120, (17, 17, 17), (255, 255, 255, 80), None, 0, scale=scale)
        return (np.array(im)[:, :, 3] > 200).sum()

    assert solid(1.2) > solid(1.0) * 1.3  # Aufploppen: größer


def test_drop_found_where_bass_starts():
    import numpy as np
    from cstaktik import beats

    e = np.concatenate([np.full(400, 0.1), np.full(600, 1.0)])  # 20 s ruhig, dann Bass (ein Wert je 50 ms)
    assert abs(beats.drop_time(e, 0.05) - 20.0) < 0.3
    assert beats.drop_time(np.full(1000, 0.5), 0.05) is None  # kein Anstieg: kein Drop
    from cstaktik.api import _music_start
    assert _music_start("") == -1.0 and _music_start("12,5") == 12.5 and _music_start("x") == -1.0


def test_margin_keeps_ramp_formula_valid():
    r = {"kind": "ramp", "d": 0.3, "v0": 1.6, "v1": 0.4}
    m = memeclip._margin(r)
    assert 0 < m <= 0.15 and r["v1"] - (r["v0"] - r["v1"]) * m / r["d"] > 0  # Tempo bleibt positiv
    assert memeclip._margin({"kind": "hit", "d": 0.5}) == 0.15


def test_printable_lyrics_and_wall_perspective():
    import glob

    from cstaktik import wall_text
    f = glob.glob(str(memeclip.Path(memeclip.__file__).parent / "static/fonts/*.ttf"))[0]
    assert memeclip.printable("mу", f) == "MY"  # kyrillisches y sieht aus wie ein lateinisches
    assert memeclip.printable("don’t​", f) == "DON'T"  # typografischer Apostroph, unsichtbares Zeichen
    assert memeclip.printable("(cannibal", f) == "CANNIBAL" and memeclip.printable("up)", f) == "UP"  # keine Klammern
    assert memeclip.printable("go\U0001F600", f) == "GO"  # Zeichen ohne Glyph fällt weg statt Kästchen
    t, b = wall_text.limit_perspective(0.6, -0.4, 100, 20)
    hl, hr = 20 + (t - b) * 50, 20 - (t - b) * 50
    assert hl / hr <= wall_text.MAX_PERSP + 1e-6 and abs((t + b) / 2 - 0.1) < 1e-6


def test_hit_speeds_up_into_next_scene():
    box = (1100, 80, 1270, 105)
    bt = [round(0.1 + 0.5 * i, 3) for i in range(27)]
    pl = memeclip.plan_beat([{"t": 1.5, "box": box, "src": "a", "dur": 9.0}, {"t": 5.0, "box": box, "src": "a", "dur": 9.0}],
                            9.0, bt)
    h = [x for x in pl["segments"] if x["kind"] == "hit"]
    assert h[0].get("ramp_out") and not h[-1].get("ramp_out")  # der letzte Kill bleibt bis zum Ende langsam
    o1, o2, s = h[0]["out"] - h[0]["ramp_out"], h[0]["ramp_out"], h[0]["slow"]
    assert abs(h[0]["d"] - (o1 * s + o2 * (s + memeclip.OUT_V) / 2)) < 0.002  # Material passt genau zur Tempokurve
    assert "settb=1/60000" in memeclip.hit_pts(h[0], 0.5)  # feines Zeitraster: keine doppelten Zeitstempel


def test_drop_start_puts_drop_on_first_kill_beat(monkeypatch):
    from cstaktik import beats
    monkeypatch.setattr(beats, "beats", lambda *a, **k: {"beats": [0.0, 0.5, 1.0, 1.5, 2.0]})
    assert beats.drop_start("x.mp3", 12.0) == 10.75  # Drop auf Schlag-Index 2 (Schläge bei 0,25 / 0,75 / 1,25)
    monkeypatch.setattr(beats, "beats", lambda *a, **k: {"beats": [0.0, 0.3, 0.6, 0.9]})
    assert beats.drop_start("x.mp3", 12.0) == 10.95  # schnelles Tempo: Index 3
    assert "setsar=1" in memeclip.LOOK  # Vignette nie als schwarze Ellipse


def test_look_and_dedup_settings():
    assert memeclip.SAT > 1.2 and memeclip.GRADE in memeclip.LOOK  # Farbabstimmung nach Vorbild
    assert memeclip.INTERP == "none" and memeclip.DEDUP == ""  # nur echte Bilder: clean, keine Bildfehler
    assert not memeclip.KILL_FX and memeclip.SHOW_FEED and memeclip.HIT_SLOW >= 0.7  # wenig Edit beim Kill


def test_sync_report_and_sixteenths():
    bt = [0.0, 0.5, 1.0, 1.5, 2.0]
    r = memeclip.sync_report([0.26, 0.13, 0.69, 1.01], bt, 0.5)  # 0.26 Achtel, 0.13 Sechzehntel, 0.69 daneben (60 ms)
    assert r["total"] == 4 and r["on"] == 3 and r["worst_ms"] == 10
    # dichtes Feuer: Schuss 0,13 s vor dem Kill passt auf kein Achtel (0,25 s), aber auf ein Sechzehntel
    anc = memeclip.sync_anchors([2.87, 2.95], s0=1.0, ks=3.0, gap=1.5, half=0.25)
    assert any(abs((1.5 - y) / 0.125 - round((1.5 - y) / 0.125)) < 1e-6 for _, y in anc[1:-1])


def test_frame_grid_whole_frames_no_drift():
    pl = {"segments": [{"o0": 0.0, "out": 1.008}, {"o0": 1.008, "out": 0.504}, {"o0": 1.512, "out": 1.008}], "seconds": 2.52}
    memeclip.frame_grid(pl)
    for a, b in zip(pl["segments"], pl["segments"][1:]):
        assert abs(a["o0"] + a["out"] - b["o0"]) < 1e-6  # lückenlos
    assert all(abs(s["out"] * 60 - round(s["out"] * 60)) < 1e-3 for s in pl["segments"])  # ganze Bilder
    assert abs(pl["segments"][2]["o0"] - 1.512) <= 1 / 120 + 1e-6  # höchstens halbe Bilddauer verschoben


def test_render_workers_bounded():
    assert 1 <= memeclip.render_workers() <= 4


def test_kills_from_boxes_new_entry_while_old_expires():
    import numpy as np
    rng = np.random.default_rng(1)
    A = {"w": 150, "e": rng.standard_normal((12, 70)).astype(np.float32)}  # Kantenbild Gegnername A
    B = {"w": 226, "e": rng.standard_normal((12, 70)).astype(np.float32)}  # anderer Gegner B
    box = (1120, 80, 1270, 105)  # Breite 150 wie A
    fb, sg = [], []
    for i in range(160):  # 8 s bei 20 Bildern/s
        t = i / 20
        e = []
        if 1.0 <= t < 3.0 and not (2.0 <= t < 2.4):  # Eintrag A mit kurzem Aussetzer (Mündungsfeuer)
            e.append(A)
        if 3.0 <= t < 5.5:  # A verschwindet genau, als B kommt: Anzahl bleibt 1
            e.append(dict(B, w=226))
        fb.append([box if x is A else (1044, 80, 1270, 105) for x in e]); sg.append(e)
    k = memeclip.kills_from_boxes(fb, sg)
    assert [x[0] for x in k] == [1.0, 3.0]  # Aussetzer kein neuer Kill, B trotz gleicher Anzahl erkannt
    assert memeclip._same(A, dict(A, w=A["w"] + 10)) == 1.0 and memeclip._same(A, dict(B, w=150)) == 0.0


def test_kill_starts_at_kill_shot():
    assert memeclip.kill_start(4.15, [3.25, 3.52, 3.81]) == 3.73  # letzter Schuss vor dem Eintrag
    assert memeclip.kill_start(9.3, [8.1, 8.2, 12.0]) == 8.12  # Eintrag kam spät: trotzdem der Schuss
    assert memeclip.kill_start(4.15, []) == 3.8 and memeclip.kill_start(4.15, None) == 3.8  # ohne Schuss: 0,35 s davor
    assert memeclip.kill_start(9.3, [5.0]) == 8.95  # Schuss zu weit weg: nicht dieser


def test_plan_clean_fixed_rules():
    box = (1100, 80, 1270, 105)
    bt = [round(0.2 + 0.5 * i, 3) for i in range(40)]  # 120 BPM, erster Schlag bei 0,2 s
    kills = [{"t": 4.15, "box": box, "src": "a", "dur": 18.0}, {"t": 5.3, "box": box, "src": "a", "dur": 18.0},  # Doppel-Kill
             {"t": 10.1, "box": box, "src": "a", "dur": 18.0}, {"t": 3.0, "box": box, "src": "b", "dur": 9.0}]
    shots = {"a": [3.81, 5.10, 9.96], "b": [2.80]}
    pl = memeclip.plan_clean(kills, bt, shots)
    segs = pl["segments"]
    assert [s["kind"] for s in segs] == ["clip"] * 3 and pl["kills_used"] == 4
    assert len(segs[0]["kills"]) == 2  # Doppel-Kill bleibt ein durchgehendes Stück
    o = 0.0
    for s in segs:  # lückenlos, echtes Tempo, ganze Schläge
        assert abs(s["o0"] - o) < 1e-3 and s["d"] == s["out"] and abs(s["out"] / 0.5 - round(s["out"] / 0.5)) < 1e-3
        o += s["out"]
    a = [s for s in segs if s["src"] == "a"]
    assert a[1]["ss"] >= a[0]["ss"] + a[0]["out"] - 1e-3  # nie zurück, nichts doppelt
    for s in segs:  # erster Kill-Schuss auf einem Schlag (Video beginnt am ersten Schlag)
        assert abs(s["kills"][0]["shot"] / 0.5 - round(s["kills"][0]["shot"] / 0.5)) < 1e-3
        assert all(k["feed"] >= k["shot"] for k in s["kills"])  # Killfeed nie vor dem Schuss
    assert pl["music_shift"] == 0.2


def test_boxes_two_stacked_entries_share_a_line():
    import numpy as np
    fr = np.full((120, 400, 3), 30, np.int16)  # dunkler Killfeed-Hintergrund
    for y in (20, 42, 64):  # drei rote Linien: Eintrag 1 = 20..42, Eintrag 2 = 42..64 (gemeinsame Linie)
        fr[y:y + 2, 100:380] = (220, 30, 30)
    fr[28:36, 150:300:6] = (240, 240, 240)  # helle Schrift in beiden Einträgen
    fr[50:58, 150:300:6] = (240, 240, 240)
    b = memeclip._boxes(fr)
    assert [(x[1], x[3]) for x in b] == [(20, 43), (42, 65)]  # beide Einträge, nicht nur der obere
    fr2 = fr.copy(); fr2[50:58, 150:300:6] = (30, 30, 30)  # zwischen den Linien keine Schrift: kein Eintrag
    assert len(memeclip._boxes(fr2)) == 1


def test_lyric_schedule_one_word_at_a_time():
    items = [{"a": 1.0, "b": 1.3, "txt": "START", "eol": False, "stop": 1.4},
             {"a": 1.4, "b": 1.7, "txt": "LIVING", "eol": False, "stop": 2.0},
             {"a": 2.0, "b": 2.4, "txt": "DANGEROUSLY", "eol": True, "stop": 6.0},
             {"a": 6.0, "b": 6.3, "txt": "TALK", "eol": False, "stop": 6.5}]  # danach ein Wand-Wort ab 6,5
    s = memeclip.lyric_schedule(items, 8.0)
    assert [(x["a"], x["end"]) for x in s[:2]] == [(1.0, 1.4), (1.4, 2.0)]  # bleibt bis zum nächsten, keine Lücke
    assert s[2]["fade"] and abs(s[2]["end"] - 3.5) < 1e-6  # Zeilenende: länger stehen, dann ausblenden
    assert s[3]["end"] == 6.5  # endet, wenn das Wand-Wort beginnt: nie zwei Wörter gleichzeitig


def test_lyric_schedule_keeps_held_word_while_sung():
    """Nutzer-Clip: "ALL" 2,6 s gehalten; stand nur 1,5 s, danach Lücke, obwohl weiter gesungen wurde."""
    items = [{"a": 4.8, "b": 5.7, "txt": "ALL", "eol": False, "stop": 8.16, "sung": 7.44},
             {"a": 8.16, "b": 8.6, "txt": "NEED", "eol": False, "stop": 9.0, "sung": 9.2}]
    s = memeclip.lyric_schedule(items, 15.0)
    assert s[0]["fade"] and abs(s[0]["end"] - 7.74) < 1e-6  # bis zum Ende des Gesangs, dann ausblenden
    items[0]["sung"] = 5.0  # kurz gesungen: wie bisher
    assert abs(memeclip.lyric_schedule(items, 15.0)[0]["end"] - 6.3) < 1e-6


def test_silent_mix_is_an_error_not_a_flat_line(tmp_path):
    import subprocess
    f = tmp_path / "still.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "aevalsrc=-0.08:d=2:s=48000", str(f)], check=True)
    import pytest
    with pytest.raises(ValueError, match="fast still"):
        memeclip.level_chain(str(f))
    g = tmp_path / "ton.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2:sample_rate=48000", str(g)], check=True)
    assert memeclip.level_chain(str(g)).startswith("highpass=f=20,")


def test_level_mix_keeps_true_peak_after_aac(tmp_path):
    """Messung 2026-12-15: Limiter bei 48 kHz, danach AAC, hob Schüsse über 0 dBTP (Testmischung +2,3 dBTP). Rauschstöße
    nach leisem Ton (wie Schüsse) müssen auch nach der Kodierung unter TP_MAX bleiben (mit dem alten Weg: +2,5)."""
    import subprocess
    f = tmp_path / "schuss.wav"
    expr = "if(lt(mod(t\\,0.5)\\,0.05)\\,2*random(0)-1\\,0.05*sin(2*PI*220*t))"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc={expr}:d=4:s=48000:c=stereo", str(f)],
                   check=True)
    out = tmp_path / "o.wav"
    tp = memeclip.level_mix(str(f), str(out))
    assert tp is not None and tp <= memeclip.TP_MAX
    enc = tmp_path / "o.m4a"  # so wie im Video kodiert
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-c:a", "aac", "-b:a", memeclip.AUDIO_RATE, str(enc)],
                   check=True)
    assert memeclip.true_peak(str(enc)) <= memeclip.TP_MAX
    assert not list(tmp_path.glob("*.probe.m4a"))


def test_level_mix_lowers_limit_by_the_overshoot(tmp_path, monkeypatch):
    import subprocess
    f = tmp_path / "ton.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1:sample_rate=48000", str(f)],
                   check=True)
    seen, tps = [], iter([0.5, -1.2])
    orig = memeclip.level_chain
    monkeypatch.setattr(memeclip, "level_chain", lambda p, **k: seen.append(k["limit_db"]) or orig(p, **k))
    monkeypatch.setattr(memeclip, "true_peak", lambda p: next(tps))
    assert memeclip.level_mix(str(f), str(tmp_path / "o.wav")) == -1.2
    assert seen == [memeclip.LIMIT_DB, memeclip.LIMIT_DB - (0.5 - memeclip.TP_MAX + 0.2)]


def test_mix_audio_python_not_silent(tmp_path):
    import subprocess
    import numpy as np
    seg = tmp_path / "s0.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:d=2:sample_rate=48000",
                    "-c:a", "aac", str(seg)], check=True)
    mus = tmp_path / "m.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=500:d=3:sample_rate=44100", str(mus)], check=True)
    out = tmp_path / "mix.wav"
    marks = [{"o0": 1.0, "kind": "hit", "out": 1.0}]
    memeclip.mix_audio([seg], [{"o0": 0.0, "out": 2.0}], str(mus), 0.0, 2.0, marks, [1.0], 0.5, [], out)
    a = memeclip._read_audio(str(out))
    assert abs(len(a) - 96000) < 100 and float(np.sqrt((a ** 2).mean())) > 0.05  # Ton da, richtige Länge
    assert abs(float(a.mean())) < 0.01  # kein Gleichspannungsversatz


def test_shift_words_and_form_value():
    assert memeclip.shift_words(["1.00-1.40:A", "0.10:B", "C"], -0.2) == ["0.80-1.20:A", "0.00:B", "C"]
    from cstaktik.api import _shift
    assert _shift("-0,3") == -0.3 and _shift("") == 0.0 and _shift("9") == 2.0 and _shift("x") == 0.0


def test_story_keep_all_words_until_first_kill_then_keywords():
    ws = [{"txt": t, "a": a, "b": a + 0.2, "sung": a + h, "next": a + 0.3, "eol": e}
          for t, a, h, e in [("I", 0.0, 0.1, False), ("can", 0.3, 0.1, False), ("feel", 0.6, 0.1, True),
                             ("and", 2.0, 0.1, False), ("the", 2.3, 0.1, False), ("thunder", 2.6, 0.1, False),
                             ("oh", 3.5, 0.6, False), ("is", 4.5, 0.1, False), ("loud", 4.8, 0.1, True)]]
    keep = memeclip.story_keep(ws, first_kill=1.5)
    assert {0, 1, 2} <= keep  # vor dem ersten Kill: jedes Wort
    assert 5 in keep and 6 in keep and 8 in keep  # Inhaltswort, gezogenes Wort, Zeilenende
    assert not {3, 4, 7} & keep  # Füllwörter fallen weg
    assert memeclip.story_keep(ws, None) == set(range(len(ws)))  # ohne Kill: alles


def test_sign_png_marks_front_face(tmp_path):
    from PIL import Image

    p = tmp_path / "s.png"
    memeclip.sign_png("TALK", p, str(memeclip.LYRIC_FONT))
    im = Image.open(p)
    x0, y0, x1, y1 = (float(v) for v in im.info["inner"].split(","))
    assert 0 < x0 < x1 < im.width and 0 < y0 < y1 < im.height
    px = im.convert("RGBA").getpixel((int((x0 + x1) / 2), int(y1) + 2))  # unter der Vorderseite: Tiefe oder Leuchten
    assert px[3] > 0


def test_align_lyrics_new_line_after_pause_sticks_to_next_word():
    typed = "when I say¶ let me take you dancing¶".split()
    sung = ["1.50-1.80:when", "1.80-1.95:i", "2.00-2.30:say", "5.30-5.90:dancing"]
    out = memeclip.align_lyrics(typed, sung, 10.0)
    t = {w.split(":", 1)[1]: float(w.split(":", 1)[0].split("-")[0]) for w in out}
    # "let me take you" nach der Pause direkt vor "dancing", nicht gleichmäßig in die Pause verteilt
    assert t["let"] > 4.0 and t["let"] < t["me"] < t["take"] < t["you"] < 5.3
    assert t["dancing¶"] == 5.3


def test_typed_words_keep_line_ends():
    from cstaktik import clips

    txt = clips.lyrics_text("hope you know  what I mean\r\n\nLet me take you dancing \n")
    assert txt == "hope you know what I mean\nLet me take you dancing"
    assert clips.typed_words(txt)[5] == "mean¶" and clips.typed_words(txt)[-1] == "dancing¶"


def test_story_drop_at_cut_where_bass_rises(tmp_path):
    """Drop am Schnitt, an dem der Bass einsetzt (Vorbilder: Text-Teil, dann Kills ohne Text)."""
    import subprocess

    m = tmp_path / "m.wav"
    # 20 s: bis 11 s leise Hi-Hats, ab 11 s Bass
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='0.05*(random(0)*2-1)+gte(t,11)*0.8*sin(2*PI*55*t)':d=20:s=8000", str(m)], check=True)
    segs = [{"o0": x} for x in (0.0, 3.0, 7.0, 11.0, 14.0, 17.0)]
    assert memeclip.story_drop(str(m), 0.0, 20.0, segs) == 11.0
    assert memeclip.story_drop(str(m), 0.0, 8.0, segs) is None  # zu kurz
    flat = tmp_path / "f.wav"  # ohne Anstieg: Schnitt nahe 45 %
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "aevalsrc='0.3*sin(2*PI*55*t)':d=20:s=8000",
                    str(flat)], check=True)
    assert memeclip.story_drop(str(flat), 0.0, 20.0, segs) == 7.0


def test_lyrics_debug_compact():
    d = memeclip._lyrics_debug({"lrclib": ["-1.50:so", "0.50:hope", "0.90:you¶"]}, ["0.40-0.80:hope", "0.85-1.20:you¶"],
                               ["0.42-0.70:hope", "0.88-1.10:you"])
    assert d["gezeigt"] == ["0.40 hope", "0.85 you"] and d["erkannt"][0] == "0.42 hope" and d["lrclib"][:3] == ["-1.50 so", "0.50 hope", "0.90 you"]
    assert memeclip._lyrics_debug({}, [], None) is None
    assert memeclip._safe_debug(None, ["0.1-0.2:x"], None) is None  # kaputte Eingabe: nie ein Fehler


def test_text_plan_lines_first_then_emphasis():
    def w(t, a, eol=False, held=0.1):
        return {"txt": t, "a": a, "b": a + 0.3, "sung": a + held, "next": a + 0.3, "eol": eol}

    ws = [w("hope", 0.0), w("you", 0.3), w("know", 0.6, True),  # Zeile 1 vor dem ersten Kill: ganze Zeile
          w("let", 2.0), w("me", 2.3), w("take", 2.6), w("you", 2.9), w("dancing", 3.2, True, 0.8),  # betont: dancing
          w("two-step", 5.0), w("to", 5.4), w("the", 5.6), w("bedroom", 5.9, True, 0.5),
          w("after", 12.5), w("drop", 12.8, True)]
    lines, emph = memeclip.text_plan(ws, first_kill=1.5, t_drop=12.0)
    assert lines == {}  # ganze Zeilen aus (Nutzer: "wie ein Gedicht"), überall Wort für Wort
    best = {j for j, (g, r, need) in emph.items() if r == 0}
    assert best == {2, 7, 11} and all(wd < 12 for wd in emph)  # je Zeile das betonte Wort zuerst, nichts nach dem Drop
    assert {g for g, _, _ in emph.values()} == {0, 1, 2} and max(r for _, r, _ in emph.values()) >= 1  # Ersatz-Kandidaten
    assert not {ws[j]["txt"] for j in emph} & {"to", "the", "you", "me", "let"}  # Füllwörter nie betont



def test_line_layout_and_frame_no_jump():
    f = str(memeclip.LYRIC_FONT)
    lay = memeclip._line_layout(["we", "don't", "need", "no", "dance", "floor"], f, 1080, 360)
    assert len({y for _, y, _ in lay["pos"]}) in (1, 2) and all(0 <= x and x < 1080 for x, _, _ in lay["pos"])
    a = memeclip._line_frame(lay, 1, 1.0, False, 1080, 360).getbbox()
    b = memeclip._line_frame(lay, 3, 1.0, False, 1080, 360).getbbox()
    assert a[0] == b[0] or a[1] == b[1]  # bereits stehende Wörter bewegen sich nicht


def _wall_path(quads, a, fps=10):
    """Bahn wie aus wall_text.trace: ein Viereck je Bild (kleine Auflösung)."""
    import numpy as np

    return {"n0": int(round(a * fps)), "quads": [np.array(q, np.float32) for q in quads]}


def _box_quad(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


WALL_LYR = {"out_w": 1080, "out_h": 1920, "box": 1080, "box_y": 440, "box_x": 0, "y_mid": 764, "band": 380, "fps": 10,
            "total": 6.0, "cuts": [2.8]}
LOW = _box_quad(20, 170, 110, 215)    # im Bild y 1120-1300, links: unter der Textzeile, neben dem Fadenkreuz
UNDER_TEXT = _box_quad(20, 60, 110, 105)  # im Bild y 680-860: genau in der Textzeile


def test_split_walls_groups_pick_best_with_wall(tmp_path, monkeypatch):
    """Je Gruppe das beste Wort mit Wand an die Wand, alle übrigen normal; nie zwei Wörter gleichzeitig im Text."""
    import subprocess

    from cstaktik import wall_text

    base = tmp_path / "b.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=10:d=6",
                    "-preset", "ultrafast", str(base)], check=True)
    walls_at = {1.5: LOW}  # nur das zweitbeste Wort der Gruppe 0 hat eine Wand

    def trace(src, a, b, aspect, box_y, box, fps, box_x=0, avoid=None, full=None):
        q = walls_at.get(round(a, 1))
        return _wall_path([q] * int(round((b - a) * fps)), a) if q else None

    monkeypatch.setattr(wall_text, "trace", trace)

    def w(txt, a, g, r):
        return {"a": a, "b": a + 2.0, "txt": txt, "j": 0, "group": g, "rank": r, "need": 1, "eligible": True}

    walls = [w("DANCING", 1.0, 0, 0), w("TAKE", 1.5, 0, 1), w("LET", 2.0, 0, 2),
             w("BEDROOM", 4.0, 1, 0), w("STEP", 4.3, 1, 1)]
    keep, moved = memeclip.split_walls(str(base), walls, dict(WALL_LYR))
    assert [x["txt"] for x in keep] == ["TAKE"]  # Gruppe 0: bestes Wort mit Wand
    assert sorted(x["txt"] for x in moved) == ["BEDROOM", "DANCING", "LET", "STEP"]  # alle übrigen normal (jedes Wort)
    assert keep[0]["own"] == 2.0 and keep[0]["b"] == 2.8  # Text läuft weiter, das Wort steht bis zum Schnitt


def test_wall_word_stays_until_cut_or_until_text_covers_it():
    """Wand-Wort und weiterlaufender Text gleichzeitig, aber nie übereinander, nie über Schnitt oder Fadenkreuz."""
    lyr = dict(WALL_LYR, cuts=[])
    w = {"a": 5.0, "b": 5.4, "scene": 6.2, "path": _wall_path([LOW] * 12, 5.0)}
    nxt = [{"a": 5.4, "txt": "FRIEND"}, {"a": 5.8, "txt": "FRIEND"}]
    assert memeclip.wall_stay(w, nxt, lyr) == 6.2  # unter der Textzeile: bis zum Schnitt
    under = dict(w, path=_wall_path([UNDER_TEXT] * 12, 5.0))
    assert memeclip.wall_stay(under, nxt, lyr) == 5.4  # der Text läge darauf: bis zum nächsten Wort
    into = dict(w, path=_wall_path([LOW] * 7 + [UNDER_TEXT] * 5, 5.0))
    assert memeclip.wall_stay(into, nxt, lyr) == 5.7  # die Kamera schiebt es unter den Text
    aim = dict(w, path=_wall_path([LOW] * 8 + [_box_quad(100, 120, 170, 150)] * 4, 5.0))
    assert memeclip.wall_stay(aim, [], lyr) == 5.8  # läuft ins Fadenkreuz
    gone = dict(w, path=_wall_path([LOW] * 6 + [_box_quad(-80, 170, 10, 215)] * 6, 5.0))
    assert memeclip.wall_stay(gone, nxt, lyr) == 5.6  # mit der Wand aus dem Bild
    other = {"a": 5.6, "txt": "X", "path": _wall_path([LOW], 5.6)}
    assert memeclip.wall_stay(w, [other], lyr) == 5.6  # nächstes Wand-Wort


def test_wall_that_leaves_the_picture_is_not_used():
    """Läuft die Wand aus dem Bild, bevor das nächste Wort kommt, bleibt das Wort lieber in der Textspur."""
    w = {"a": 5.0, "b": 6.0, "scene": 6.0, "path": _wall_path([LOW] * 4 + [_box_quad(-80, 170, 10, 215)] * 6, 5.0)}
    assert not memeclip.wall_stays(w, WALL_LYR)
    assert memeclip.wall_stays(dict(w, path=_wall_path([LOW] * 10, 5.0)), WALL_LYR)
    # am Rand angeschnitten, solange es gesungen wird: ebenfalls Textspur (Nutzer-Clip: halbe Wörter am Bildrand)
    assert not memeclip.wall_stays(dict(w, path=_wall_path([LOW] * 5 + [_box_quad(-15, 170, 75, 215)] * 5, 5.0)), WALL_LYR)


def test_sign_with_several_words_uses_two_rows(tmp_path):
    """Wortgruppen auf der Wand zweireihig: einreihig wären sie breiter als jede Wand (Breite/Höhe bis 11)."""
    font = str(memeclip.LYRIC_FONT)
    for txt, rows in (("WORT", "1"), ("LANGES WORT", "2"), ("EIN LANGES WORT", "2")):
        p = tmp_path / "s.png"
        memeclip.word_png(txt, p, 0, font, wall=True)
        assert Image.open(p).info["rows"] == rows
        assert memeclip.png_aspect(p) < memeclip.WALL_MAX_ASPECT


def test_whisper_falls_back_to_smaller_model(monkeypatch):
    tried = []

    class Fake:
        def __init__(self, name, device, compute_type):
            tried.append(name)
            if name == "medium":
                raise MemoryError("zu wenig Speicher")

    monkeypatch.setattr(memeclip, "_WHISPER", {})
    monkeypatch.setattr(memeclip, "_mem_available_gb", lambda: 8.0)
    m = memeclip._whisper(Fake)
    assert isinstance(m, Fake) and tried == ["medium", "small"] and memeclip.WHISPER_USED == "small"
    assert memeclip._whisper(Fake) is m  # bleibt geladen


def test_whisper_tries_the_large_model_again_after_release(monkeypatch):
    """Einmal knapper Speicher darf nicht bis zum Neustart das kleine Modell bedeuten."""
    class Fake:
        def __init__(self, name, device, compute_type):
            self.name = name

    free = [1.0]
    monkeypatch.setattr(memeclip, "_WHISPER", {})
    monkeypatch.setattr(memeclip, "_mem_available_gb", lambda: free[0])
    assert memeclip._whisper(Fake).name == "small"
    free[0] = 6.0
    memeclip.release_whisper()
    assert memeclip._whisper(Fake).name == "medium"


def test_whisper_skips_medium_when_memory_low(monkeypatch):
    tried = []

    class Fake:
        def __init__(self, name, device, compute_type):
            tried.append(name)

    monkeypatch.setattr(memeclip, "_WHISPER", {})
    monkeypatch.setattr(memeclip, "_mem_available_gb", lambda: 1.5)
    memeclip._whisper(Fake)
    assert tried == ["small"]


def test_drop_cut_user_second():
    segs = [{"o0": x} for x in (0.0, 3.0, 7.0, 11.0, 14.0, 17.0)]
    assert memeclip.drop_cut(11.2, 20.0, segs) == 11.0  # Schnitt kurz vor der gewünschten Stelle
    assert memeclip.drop_cut(6.8, 20.0, segs) == 7.0  # kurz danach
    assert memeclip.drop_cut(0.2, 20.0, segs) == 3.0  # zu früh: erster möglicher Schnitt
    assert memeclip.drop_cut(8.0, 20.0, [{"o0": x} for x in (0.0, 5.07, 9.2, 13.0)]) == 9.2  # Nutzer-Clip: nicht 5,07
    assert memeclip.drop_cut(8.0, 20.0, [{"o0": x} for x in (0.0, 5.07, 12.0)]) == 5.07  # nächster liegt näher davor


def test_story_drop_without_bass_uses_loudness(tmp_path):
    """Song ohne Bass-Drop: es wird bei 14 s laut (Synth/Gesang), der Drop soll dort liegen, nicht bei 45 %."""
    import subprocess

    m = tmp_path / "m.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='(0.05+gte(t,14)*0.6)*sin(2*PI*880*t)':d=20:s=8000", str(m)], check=True)
    segs = [{"o0": x} for x in (0.0, 3.0, 7.0, 11.0, 14.0, 17.0)]
    assert memeclip.story_drop(str(m), 0.0, 20.0, segs) == 14.0


def test_feed_box_at_follows_shifted_entry():
    """Eintrag ist seit der Erkennung 34 px nach oben gerutscht (älterer Eintrag darüber verschwand)."""
    import numpy as np

    fr = np.zeros((720, 1280, 3), np.int16) + 120
    x0, x1, y0, y1 = 1000, 1240, 26, 52  # neue Lage
    fr[y0 + 2:y1 - 1, x0:x1] = 30  # dunkler Grund
    fr[y0 + 8:y0 + 14, x0 + 20:x0 + 120] = 250  # helle Schrift
    for y in (y0, y0 + 1, y1 - 1, y1):
        fr[y, x0:x1] = (230, 30, 30)  # rote Kante oben und unten
    b = memeclip.feed_box_at(fr, (1000, 60, 1240, 86))  # alte Lage aus der Erkennung
    assert b is not None and abs(b[1] - y0) <= 2 and abs(b[2] - x1) <= 2
    assert memeclip.feed_box_at(fr, (600, 60, 800, 86)) is None  # anderer Eintrag (anderer rechter Rand): nicht nehmen


def test_emph_after_drop_one_strong_word_per_line():
    def w(t, a, eol=False, held=0.1):
        return {"txt": t, "a": a, "b": a + 0.3, "sung": a + held, "next": a + 0.3, "eol": eol}

    ws = [w("hope", 1.0), w("you", 1.3, True),  # vor dem Drop: nicht betroffen
          w("I", 9.0), w("am", 9.3), w("cannibal", 9.6, True, 0.6),
          w("whenever", 12.0), w("you", 12.4), w("tell", 12.6), w("me", 12.8), w("I'm", 13.0), w("pretty", 13.2, True),
          w("oh", 15.0), w("oh", 15.3, True)]
    e = memeclip.emph_after_drop(ws, 8.0)
    best = {ws[j]["txt"] for j, (_, r, _) in e.items() if r == 0}
    assert best == {"cannibal", "whenever"} or best == {"cannibal", "pretty"}
    # Ersatz-Kandidaten (für die Wand) sind auch nie Füllwörter; gezeigt wird je Zeile eins betont
    assert all(need == 1 for _, _, need in e.values()) and not {ws[j]["txt"] for j in e} & {"you", "me", "I'm", "oh"}


def test_emph_after_drop_long_line_gets_a_word_per_section():
    """Nutzer-Clip: Zeile nach dem Drop 4,2 s lang, gezeigt nur ihr letztes Wort, davor 4,2 s kein Text trotz Gesang."""
    def w(t, a, eol=False, held=0.2):
        return {"txt": t, "a": a, "b": a + 0.3, "sung": a + held, "next": a + 0.3, "eol": eol}

    ws = [w("so", 7.76), w("want", 8.24, held=1.0), w("is", 9.72), w("a", 9.92), w("rhythm", 10.12), w("and", 11.04),
          w("a", 11.56), w("drum", 11.96, True, 0.9)]
    e = memeclip.emph_after_drop(ws, 7.667)
    assert [ws[j]["txt"] for j in sorted(e) if e[j][1] == 0] == ["want", "drum"]
    sub = ws[4:]  # kurze Zeile (1,84 s): ein Wort
    assert [sub[j]["txt"] for j, e in memeclip.emph_after_drop(sub, 7.667).items() if e[1] == 0] == ["drum"]


def test_fillers_include_short_forms():
    """Nutzer-Clip: "IT'S" war das betonte Wort der letzten Zeile; Kurzformen sind Füllwörter wie die vollen."""
    assert all(memeclip.filler(x) for x in ["It's", "'bout", "IT\u2019S", "ya", "'cause", "gonna", "the"])
    assert not any(memeclip.filler(x) for x in ["rhythm", "complete", "cannibal", "need"])
    ws = [{"txt": t, "a": a, "b": a + 0.3, "sung": a + 0.3, "next": a + 0.3, "eol": e}
          for t, a, e in [("It's", 19.0, False), ("so", 19.44, False), ("'bout", 20.09, False), ("ya", 20.33, True)]]
    assert memeclip.emph_after_drop(ws, 7.667) == {}


def test_plan_clean_dynamic_kill_on_strongest_accent():
    """Kill-Schuss landet auf dem stärksten Einsatz im möglichen Vorlauf, nicht auf dem nächsten Rasterschlag."""
    beats = [0.5 + 0.5 * k for k in range(60)]  # 120 BPM
    kills = [{"t": 3.0, "box": (0, 0, 1, 1), "src": "a.mp4", "dur": 20.0}]
    shots = {"a.mp4": [2.7]}
    grid = memeclip.plan_clean(kills, beats, shots)
    acc = [(1.25, 1.3), (1.50, 0.3), (2.00, 0.4), (3.6, 1.2), (4.3, 0.5)]
    dyn = memeclip.plan_clean(kills, beats, shots, acc)
    shot = dyn["marks"][0]["o0"] + dyn["music_shift"]
    assert abs(shot - 1.25) < 0.02  # stärkster Einsatz (1,3) statt Raster
    seg = dyn["segments"][0]
    assert seg["ss"] < 2.7 < seg["ss"] + seg["out"] and seg["ss"] + seg["out"] >= 3.0 + memeclip.DYN_POST[0] - 1e-6
    assert grid["marks"][0]["o0"] != dyn["marks"][0]["o0"]


def test_sync_report_counts_accents():
    r = memeclip.sync_report([1.19], [0.0, 0.5, 1.0, 1.5], 0.5, extra=[1.19])
    assert r["on"] == 1
    assert memeclip.sync_report([1.19], [0.0, 0.5, 1.0, 1.5], 0.5)["on"] == 0


def test_plan_clean_run_one_kill_per_note():
    """Melodie-Serie: jeder Ton bekommt einen eigenen Kill, auch Kills aus einem Mehrfach-Kill (Nutzer: Last Christmas)."""
    beats = [0.5 + 0.56 * k for k in range(60)]
    kills = [{"t": 3.0 + 0.8 * i, "box": (0, 0, 1, 1), "src": "a.mp4", "dur": 60.0} for i in range(3)]  # Mehrfach-Kill
    kills += [{"t": 12.0 + 4 * i, "box": (0, 0, 1, 1), "src": "a.mp4", "dur": 60.0} for i in range(3)]
    shots = {"a.mp4": [k["t"] - 0.3 for k in kills]}
    run = [1.70, 2.26, 2.82, 3.38]
    pl = memeclip.plan_clean(kills, beats, shots, [(1.7, 1.0)], [run])
    sh = pl["music_shift"]
    shots_song = [round(mk["shot"] + sh, 2) for sg in pl["segments"] if sg.get("run") for mk in sg["kills"]]
    assert shots_song == run  # je Ton ein Kill-Schuss
    segs = pl["segments"]
    assert all(abs(a["o0"] + a["out"] - b["o0"]) < 1e-3 for a, b in zip(segs, segs[1:]))  # lückenlos
    assert pl["kills_used"] == 6  # danach normal weiter, kein Kill verloren


def test_run_pieces_show_the_kill_before_the_cut():
    """Nutzer-Clip: Töne 0,28 s auseinander, Stück begann 0,3 s vor dem Schuss -> Schuss auf dem Schnitt, Kill nie zu
    sehen. Jetzt: der Kill (bis zum Killfeed-Eintrag) ist im Stück, erst dann wird geschnitten."""
    for gap in (0.28, 0.56):
        beats = [0.5 + 0.56 * k for k in range(60)]
        kills = [{"t": 3.0 + 4 * i, "box": (0, 0, 1, 1), "src": f"{'ab'[i % 2]}.mp4", "dur": 60.0} for i in range(6)]
        shots = {x: [k["t"] - 0.25 for k in kills if k["src"] == x] for x in ("a.mp4", "b.mp4")}
        run = [round(1.7 + gap * i, 3) for i in range(4)]
        pl = memeclip.plan_clean(kills, beats, shots, [(1.7, 1.0)], [run])
        rs = [sg for sg in pl["segments"] if sg.get("run")]
        assert len(rs) == 4
        for sg in rs[:-1]:
            mk = sg["kills"][0]
            after = sg["o0"] + sg["out"] - mk["shot"]
            assert after >= memeclip.RUN_POST_MIN - 1e-3, (gap, after)  # Kill sichtbar vor dem Schnitt
            if gap > 0.5:
                assert after >= 0.25 + 0.05 - 1e-3  # bei Platz: bis der Killfeed-Eintrag erscheint
            assert mk["shot"] - sg["o0"] >= memeclip.RUN_PRE_MIN - 1e-3


def _story_kills():
    box = (0, 0, 10, 10)
    k = lambda t, src: {"t": t, "src": src, "dur": 30.0, "box": box}  # noqa: E731
    return [k(6.0, "a"), k(14.0, "a"),                       # Clip a: zwei Einzel-Kills (ruhiger Anfang 0-5 s)
            k(4.0, "b"), k(12.0, "b"), k(12.4, "b"), k(12.8, "b"),  # Clip b: Einzel-Kill, dann Dreifach-Kill
            k(8.0, "c"), k(8.5, "c")]                        # Clip c: Doppel-Kill


def test_story_order_drop_best_final_second_and_no_backjumps():
    beats = [round(0.5 * i, 3) for i in range(120)]
    pl = memeclip.plan_clean(_story_kills(), beats, drop_t=9.0)
    segs = pl["segments"]
    assert pl["story"] and segs[0].get("intro") and segs[0]["kills"] == []  # ruhiger Einstieg ohne Kill
    drop = next(sg for sg in segs if sg.get("drop"))
    assert len(drop["kills"]) == 3 and drop["src"] == "b"  # stärkster Moment auf dem Drop
    assert abs(drop["o0"] - 9.0) < 1e-6  # genau auf dem Drop (Schläge beginnen bei 0)
    assert len(segs[-1]["kills"]) == 2 and segs[-1]["src"] == "c"  # Finale: zweitbester Moment
    before = [sg for sg in segs if sg["o0"] < drop["o0"] and not sg.get("intro")]
    assert any(sg["src"] == "b" and len(sg["kills"]) == 1 for sg in before)  # Kill davor im selben Clip: Aufbau
    for src in "abc":  # innerhalb eines Clips nie zurück
        mine = [sg for sg in segs if sg["src"] == src]
        assert all(x["ss"] + x["d"] <= y["ss"] + 1e-6 for x, y in zip(mine, mine[1:]))
    assert "Drop" in pl["story"]["note"] and "Finale" in pl["story"]["note"]


def test_story_order_only_when_it_makes_sense():
    box = (0, 0, 10, 10)
    two = [{"t": 5.0, "src": "a", "dur": 20.0, "box": box}, {"t": 9.0, "src": "a", "dur": 20.0, "box": box}]
    beats = [round(0.5 * i, 3) for i in range(80)]
    assert memeclip.plan_clean(two, beats, drop_t=8.0)["story"] is None  # zu wenige Momente: der Reihe nach
    assert memeclip.plan_clean(_story_kills(), beats, drop_t=None)["story"] is None  # ohne Drop: wie bisher
    assert memeclip.plan_clean(_story_kills(), beats, drop_t=1.5)["story"] is None  # Drop zu früh für einen Aufbau


def test_section_length_more_kills_faster_cuts_exact_end():
    """Länge nach Song-Abschnitt (Nutzer): Video endet genau nach ganzen Takten ab dem Drop, mehr Kills = kürzere
    Stücke, bei zu vielen fallen die schwächsten weg (Drop-Moment und Finale bleiben)."""
    box = (0, 0, 10, 10)
    beats = [round(0.5 * i, 3) for i in range(160)]
    acc = [(b, 1.0 if i % 2 == 0 else 0.6) for i, b in enumerate(beats)]
    avgs = []
    for extra in (0, 8, 20):
        kills = _story_kills() + [{"t": 16.0 + 1.7 * i, "src": "d", "dur": 60.0, "box": box} for i in range(extra)]
        pl = memeclip.plan_clean(kills, beats, acc=acc, drop_t=9.0, section=True)
        end = pl["story"]["end"]
        bars = (pl["seconds"] - 9.0) / 2.0  # 1 Takt = 2 s
        assert abs(bars - round(bars)) < 1e-6 and bars >= 1  # endet auf einem Taktstrich, nie gestreckt
        post = [sg for sg in pl["segments"] if sg["o0"] >= 9.0 - 1e-6]
        assert len(post[0]["kills"]) == 3 and post[-1]["src"] == "c"  # Drop-Moment und Finale bleiben
        assert all(sg["out"] >= memeclip.PIECE_MIN - 1e-6 for sg in post)
        avgs.append((pl["seconds"] - 9.0) / len(post))
    assert avgs[0] > avgs[1] >= avgs[2] - 0.05  # mehr Kills: schnellere Schnitte (bis kurz vor PIECE_MIN)
    assert avgs[-1] < 2.0
    old = memeclip.plan_clean(_story_kills(), beats, acc=acc, drop_t=9.0)  # "so lang wie die Kills": wie bisher
    assert "end" not in old["story"]


def test_still_angle_short_lead_and_no_static_intro():
    """Nutzer: "Szenen wo ich einen Angle halte, das will keiner sehen". Ohne Kamera-Drehung vor dem Schuss beginnt
    das Stück kurz davor, und ein Einstieg aus Angle-Halten wird nicht genommen."""
    import numpy as np

    box = (0, 0, 10, 10)
    beats = [round(0.25 * i, 3) for i in range(400)]
    acc = [(b, 1.0) for b in beats]
    kills = [{"t": 20.0, "box": box, "src": "a", "dur": 40.0}, {"t": 30.0, "box": box, "src": "a", "dur": 40.0}]
    still = (10, np.zeros(400))  # Kamera steht die ganze Zeit
    moving = (10, np.full(400, 5.0))  # Kamera dreht sich ständig
    p_still = memeclip.plan_clean(kills, beats, acc=acc, cams={"a": still})
    p_move = memeclip.plan_clean(kills, beats, acc=acc, cams={"a": moving})
    lead = lambda pl: pl["segments"][0]["kills"][0]["shot"] - pl["segments"][0]["o0"]  # noqa: E731
    assert lead(p_still) <= memeclip.STILL_LEAD + 0.13 < lead(p_move)
    # Einstieg: gleiche Momente, einmal mit Drehung, einmal Angle-Halten am Clip-Anfang
    beats2 = [round(0.5 * i, 3) for i in range(160)]
    mv = memeclip.plan_clean(_story_kills(), beats2, drop_t=9.0,
                             cams={x: moving for x in "abc"})
    st = memeclip.plan_clean(_story_kills(), beats2, drop_t=9.0,
                             cams={x: still for x in "abc"})
    assert mv["segments"][0].get("intro") and not st["segments"][0].get("intro")


def test_run_gets_priority_over_running_piece():
    """Nutzer-Clip: das Drop-Stück lief über die Melodie-Serie, die Serie fiel weg. Jetzt endet das Stück davor,
    sobald sein Kill zu sehen war, und die Töne bekommen ihre Kills."""
    box = (0, 0, 10, 10)
    beats = [round(0.25 * i, 3) for i in range(200)]
    acc = [(b, (0.5 * b if 1.0 < b < 2.3 else 1.0)) for b in beats]  # später Schnitt wäre der stärkste
    kills = [{"t": 1.0, "box": box, "src": "a", "dur": 60.0}]
    kills += [{"t": 10.0 + 4 * i, "box": box, "src": "bcde"[i], "dur": 60.0} for i in range(4)]
    run = [2.0, 2.56, 3.12, 3.68]
    pl = memeclip.plan_clean(kills, beats, acc=acc, runs=[run])
    first = pl["segments"][0]
    assert not first.get("run") and first["o0"] + first["out"] <= run[0] - memeclip.DYN_LEAD[0] + 1e-6
    assert first["o0"] + first["out"] - first["kills"][0]["feed"] >= memeclip.RUN_POST_MIN  # Kill war zu sehen
    shots = [round(mk["shot"] + pl["music_shift"], 2) for sg in pl["segments"] if sg.get("run") for mk in sg["kills"]]
    assert shots == run


def test_predrop_fills_gap_with_moment_instead_of_stretching():
    """Nutzer-Clip: Stück vor dem Drop lief fast 2 s nach dem Kill weiter, nur damit es genau am Drop endet. Jetzt
    kommt ein weiterer Moment davor; der Drop bleibt exakt, kein Stück vor dem Drop hat lange Stillstand."""
    import numpy as np

    box = (0, 0, 10, 10)
    beats = [round(0.25 * i, 3) for i in range(400)]
    acc = [(b, 1.0) for b in beats]
    k = lambda t, src: {"t": t, "src": src, "dur": 40.0, "box": box}  # noqa: E731
    kills = [k(5.0, "b"), k(12.0, "b"), k(12.4, "b"), k(12.8, "b"), k(6.0, "c"), k(9.0, "c"), k(7.0, "d"),
             k(11.0, "d"), k(4.0, "e"), k(15.0, "e")]
    still = (10, np.zeros(500))
    pl = memeclip.plan_clean(kills, beats, acc=acc, drop_t=7.0, cams={x: still for x in "bcde"})
    segs = pl["segments"]
    drop = next(sg for sg in segs if sg.get("drop"))
    assert abs(drop["o0"] - 7.0) < 1e-6 and len(drop["kills"]) == 3
    for sg in segs:
        if sg["o0"] < drop["o0"] and sg["kills"]:
            assert sg["o0"] + sg["out"] - max(mk["feed"] for mk in sg["kills"]) <= memeclip.DYN_POST[1] + 0.3
            assert sg["kills"][0]["shot"] - sg["o0"] <= 1.0  # Angle halten: kurzer Vorlauf
    assert drop["kills"][0]["shot"] - drop["o0"] <= memeclip.DROP_LEAD_MAX + 1e-6  # Kill gleich nach dem Drop


def test_runs_on_beats_and_max_piece():
    """Melodie-Stelle: Kills auf die Schläge statt auf unsichere Einzeltöne (Nutzer: "komplett asynchron"); kein
    Stück länger als MAX_PIECE_S (Nutzer: "langgezogene Stellen to much")."""
    beats = [round(0.56 * i, 3) for i in range(100)]
    runs = [[50.24 - 40.0, 50.54 - 40.0, 50.79 - 40.0, 51.10 - 40.0, 51.38 - 40.0, 51.69 - 40.0]]  # 0,3-s-"Töne"
    rb = memeclip.runs_on_beats(runs, beats)
    assert rb and all(abs(x / 0.56 - round(x / 0.56)) < 1e-6 for x in rb[0]) and len(rb[0]) >= memeclip.RUN_JOIN
    assert memeclip.runs_on_beats([[1.0, 1.3]], beats) == []  # zu kurz für eine Serie
    box = (0, 0, 10, 10)
    kills = [{"t": 4.0 + 6 * i, "box": box, "src": "ab"[i % 2], "dur": 60.0} for i in range(6)]
    acc = [(b, 1.0 if i % 4 == 0 else 0.5) for i, b in enumerate(beats)]
    pl = memeclip.plan_clean(kills, beats, acc=acc)
    assert max(sg["out"] for sg in pl["segments"][:-1]) <= memeclip.MAX_PIECE_S + 1e-6


def test_sfx_whoosh_on_cuts_riser_only_into_drop():
    import numpy as np

    sr, beat, n = memeclip.SR_MIX, 0.5, int(8 * memeclip.SR_MIX)
    marks = [{"o0": 2.0}, {"o0": 6.5}]

    def rms(x, a, b):
        return float(np.sqrt(np.mean(x[int(a * sr):int(b * sr)] ** 2)))

    fx = memeclip.sfx_wave(marks, beat, [], n)
    assert rms(fx, 1.0, 1.95) < 1e-6  # kein Rauschen mehr vor jedem Kill
    assert rms(fx, 2.0, 2.2) > 0.05  # Schlag auf dem Kill
    fx = memeclip.sfx_wave(marks, beat, [3.0], n)
    assert rms(fx, 2.85, 3.05) > 0.05 and rms(fx, 3.3, 3.9) < 1e-6  # Whoosh am Wisch-Übergang, danach Ruhe
    fx = memeclip.sfx_wave(marks, beat, [3.0], n, drop=5.0)
    gap = memeclip.drop_gap(beat)
    assert rms(fx, 4.4, 5.0 - gap - 0.01) > 0.02  # Riser in den Drop
    assert rms(fx, 5.0, 5.3) > rms(fx, 2.0, 2.3)  # Drop-Schlag größer als ein Kill-Schlag


def test_music_gain_short_duck_and_no_gap_before_drop():
    import numpy as np

    sr, n = memeclip.SR_MIX, int(6 * memeclip.SR_MIX)
    g = memeclip.music_gain([{"o0": 1.0}], [], 6.0, n, drop=4.0, beat=0.5)
    at = lambda t: float(g[int(t * sr)])  # noqa: E731
    assert at(1.1) == pytest.approx(1 - memeclip.KILL_DUCK, abs=0.01)  # beim Kill leicht leiser
    assert at(1.6) == pytest.approx(1.0, abs=0.01)  # nach 0,4 s wieder voll (vorher ~0,8 s um 60 % leiser)
    # keine Pause vor dem Drop (Nutzer: "Stopper"; schnitt gehaltene Töne ab)
    assert min(at(t) for t in (3.8, 3.9, 3.95, 3.99, 4.0, 4.05)) == pytest.approx(1.0, abs=0.01)
    assert (g < 0.7).mean() < 0.06


def test_punch_only_after_drop_and_filter_shape():
    marks = [{"shot": 1.0}, {"shot": 4.02}, {"shot": 5.5}]
    assert memeclip.punch_times(marks, 4.0) == [5.5]  # Text-Teil ruhig, Kill auf dem Drop: Drop-Puls
    assert memeclip.punch_times(marks, None) == [1.0, 4.02, 5.5]
    vf = memeclip.punch_vf([5.5], 4.0)
    assert vf.count("exp(-(t-5.500)") == 2 and "exp(-(t-4.000)" in vf and vf.count("rgbashift") == 2
    assert memeclip.punch_vf([], None) == ""


def _tempo_src(knots, t):
    return memeclip.tempo_used(knots, 0.0, t)


def test_tempo_curve_keeps_shot_and_length():
    """Tempo-Kurve: schnell hinein, echtes Tempo am Schuss, Zeitlupe am Treffer, schnell hinaus; der Kill-Schuss
    bleibt auf dem Beat und das Stück gleich lang."""
    segs = [{"o0": 0.0, "out": 1.5, "ss": 3.0, "src": "a", "kills": [{"shot": 0.6}]}]
    kills = [{"src": "a", "t": 3.7}]
    assert memeclip.plan_tempo(segs, 0.0, {"a": 10.0}, {"a": [3.4, 3.5, 3.6]}, kills, {"a": 60.0}) == 1
    tc = segs[0]["tempo"]
    kn = tc["knots"]
    assert kn[0] == (0.0, memeclip.TEMPO_IN_V) and kn[-1] == (1.5, memeclip.TEMPO_OUT_V)
    assert min(v for _, v in kn) == memeclip.TEMPO_SLOW_V
    # Kill-Schuss (3,6 s im Clip) genau bei 0,6 s; die Salve davor (ab 3,4 s) läuft in echtem Tempo wie der Ton
    assert tc["ss"] + _tempo_src(kn, 0.6) == pytest.approx(3.6, abs=1e-3)
    assert tc["ss"] + _tempo_src(kn, 0.4) == pytest.approx(3.4, abs=1e-3)
    # setpts-Ausdruck auswerten: läuft nie rückwärts, trifft den Schuss und endet genau am Stückende
    import re

    expr, need = memeclip.tempo_pts(kn)
    body = re.search(r"setpts='\((.*)\)/TB'", expr).group(1).replace("\\,", ",")
    T = lambda x: eval(body.replace("((PTS-STARTPTS)*TB)", f"({x})"), {"max": max})  # noqa: E731
    assert T(need) == pytest.approx(1.5, abs=2e-3) and T(3.6 - tc["ss"]) == pytest.approx(0.6, abs=2e-3)
    ts = [T(i * need / 300) for i in range(301)]
    assert all(b > a for a, b in zip(ts, ts[1:]))


def test_tempo_curve_shows_nothing_twice_and_no_dropped_kill():
    segs = [{"o0": 0.0, "out": 1.4, "ss": 2.0, "src": "a", "kills": [{"shot": 0.6}]},
            {"o0": 1.4, "out": 1.2, "ss": 1.0, "src": "b", "kills": [{"shot": 2.3}]},  # Kill kurz vor dem Schnitt
            {"o0": 2.6, "out": 1.5, "ss": 3.6, "src": "a", "kills": [{"shot": 3.2}]}]
    kills = [{"src": "a", "t": 2.7}, {"src": "b", "t": 2.0}, {"src": "a", "t": 4.3}, {"src": "a", "t": 1.4}]
    n = memeclip.plan_tempo(segs, 0.0, {"a": 10.0, "b": 10.0}, {}, kills, {"a": 60.0, "b": 60.0})
    assert n == 3
    rng = [(s["tempo"]["ss"], s["tempo"]["ss"] + _tempo_src(s["tempo"]["knots"], s["out"])) for s in segs]
    assert rng[0][1] <= rng[2][0] + 1e-3  # gleicher Clip: keine Stelle doppelt
    assert 2.0 > rng[0][0] >= 1.4 + memeclip.TEMPO_KILL_GAP - 1e-3  # der weggelassene Kill bei 1,4 s bleibt ungezeigt
    assert min(v for _, v in segs[1]["tempo"]["knots"]) == 1.0  # Schnitt gleich nach dem Kill: keine Zeitlupe
    for s in segs:
        ks = s["kills"][0]["shot"] - s["o0"]
        assert s["tempo"]["ss"] + _tempo_src(s["tempo"]["knots"], ks) == pytest.approx(s["ss"] + ks, abs=1e-3)
    assert memeclip.plan_tempo(segs, 5.0, {"a": 10.0, "b": 10.0}, {}, kills, {}) == 0  # vor dem Drop: ruhig
    assert all("tempo" not in s for s in segs)
    # nach dem Kill weitergeschossen: der Spielton endet vor dem nächsten Schuss (in der Zeitlupe käme er zu früh)
    memeclip.plan_tempo(segs[:1], 0.0, {"a": 10.0}, {"a": [2.6, 2.75]}, kills, {"a": 60.0})
    assert segs[0]["tempo"]["quiet"] == pytest.approx(0.72)


def test_tempo_seamless_neighbour_and_low_frame_rate():
    # nahtlos weiterlaufender Nachbar: das Stück muss genau dort enden, wo er beginnt (sonst Sprung ohne Übergang)
    segs = [{"o0": 0.0, "out": 1.6, "ss": 2.0, "src": "a", "kills": [{"shot": 0.5}]},
            {"o0": 1.6, "out": 1.5, "ss": 3.6, "src": "a", "kills": [{"shot": 2.2}]}]
    memeclip.plan_tempo(segs, None, {"a": 10.0}, {}, [], {"a": 60.0})
    tc = segs[0]["tempo"]
    assert tc["ss"] + _tempo_src(tc["knots"], 1.6) == pytest.approx(3.6, abs=2e-3)
    # Aufnahme mit nur 30 echten Bildern je Sekunde: keine Zeitlupe (würde ruckeln), nur schnell hinein und hinaus
    one = [{"o0": 0.0, "out": 1.5, "ss": 3.0, "src": "a", "kills": [{"shot": 0.6}]}]
    memeclip.plan_tempo(one, None, {"a": 10.0}, {}, [], {"a": 30.0})
    assert min(v for _, v in one[0]["tempo"]["knots"]) == 1.0
    memeclip.plan_tempo(one, None, {"a": 10.0}, {}, [], {"a": 40.0})
    assert min(v for _, v in one[0]["tempo"]["knots"]) == pytest.approx(0.75)


def test_color_table_keeps_strong_colours_only(tmp_path):
    p = memeclip.color_table(tmp_path / "t.cube")
    rows = [tuple(map(float, x.split())) for x in p.read_text().splitlines()[1:]]
    assert len(rows) == 33 ** 3

    def out(r, g, b):
        i = [round(x * 32) for x in (r, g, b)]
        c = rows[i[2] * 33 * 33 + i[1] * 33 + i[0]]
        return max(c) - min(c)

    assert out(0.75, 0.62, 0.45) < 0.1  # Wand (beige)
    assert out(0.78, 0.4, 0.15) < 0.2  # Ziegel (Farbton 24)
    assert out(0.25, 0.55, 0.9) > 0.5 and out(0.8, 0.05, 0.1) > 0.6 and out(0.1, 0.7, 0.6) > 0.5  # Himmel, Messer, Skin


def test_color_that_fills_the_scene_is_world_not_accent(tmp_path, monkeypatch):
    """Blaue Halle mit rotem Messer: das Blau füllt die Szene und wird grau, das seltene Rot bleibt."""
    import subprocess

    memeclip.set_layout("hoch")
    v = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x2060E0:s=1080x1920:r=10:d=0.5", "-vf",
                    "drawbox=x=100:y=1200:w=250:h=250:color=0xD01020:t=fill", "-preset", "ultrafast", str(v)], check=True)
    area = memeclip.hue_area(v)
    assert max(area) > 0.8 and 0.02 < area[35] < 0.12
    rows = [tuple(map(float, x.split())) for x in
            memeclip.color_table(tmp_path / "t.cube", area).read_text().splitlines()[1:]]

    def out(r, g, b):
        i = [round(x * 32) for x in (r, g, b)]
        c = rows[i[2] * 33 * 33 + i[1] * 33 + i[0]]
        return max(c) - min(c)

    assert out(0.125, 0.375, 0.875) < 0.2 and out(0.8, 0.06, 0.125) > 0.6
    # je Szene eine Tabelle, genau bis zu ihrem Schnitt; ab dem Drop keine mehr
    vf = memeclip.text_grade([(0.0, 2.0, Path("a.cube")), (2.0, 5.0, Path("b.cube"))])
    assert "a.cube':enable='gte(t,-0.004)*lt(t,1.996)'" in vf and "b.cube':enable='gte(t,1.996)*lt(t,4.996)'" in vf
    assert "eq=contrast=1.08:enable='lt(t,4.996)'" in vf and memeclip.text_grade([]) == ""


def test_loop_image_gets_text_part_grade():
    # Video beginnt im Text-Teil fast schwarz-weiß: das Schleifenbild am Ende braucht dieselbe Farbe, sonst springt
    # es bei jeder Wiederholung von bunt auf grau
    vf = memeclip.loop_vf(23.7, 8.0, Path("t.cube"))
    assert vf.startswith("lut3d=file='t.cube',eq=contrast=1.08,")
    assert "fade=t=in:st=23.700" in vf
    assert not memeclip.loop_vf(23.7, None).startswith("lut3d")


def _sch(*ws):
    """Wörter wie aus lyric_schedule: (Start, Ende, Text[, gezogen bis])."""
    return [{"a": a, "end": e, "b": e, "txt": t, "sung": (r[0] if r else None)} for a, e, t, *r in ws]


def test_word_fx_zoom_before_drop_echo_on_exclamations():
    s = _sch((0.0, 0.5, "WE"), (0.5, 1.0, "GO"), (1.0, 1.6, "HARD"), (1.6, 2.4, "WHOA-OH"), (2.4, 2.6, "OH"),
             (2.6, 3.4, "FIRE"), (3.4, 4.0, "FIRE"), (4.0, 5.2, "BURN", 5.1), (5.2, 6.0, "NOW"), (6.2, 7.0, "UP"))
    fx = memeclip.word_fx(s, drop=6.1)
    assert fx[8] == "zoom"            # letztes Wort vor dem Drop
    assert fx[1] == "zoom"            # Schlagwort "GO"
    assert fx[9] is None              # "UP" wäre Schlagwort, aber schon 2 Zoom-Wörter
    assert fx[3] == "echo"            # Ausruf WHOA-OH
    assert fx[4] is None              # "OH" steht zu kurz für ein Echo
    assert fx[6] == "echo"            # direkt wiederholtes Wort
    assert fx[7] == "echo"            # lang gezogen (1,1 s gesungen)
    assert fx[0] is None and fx[2] is None and fx[5] is None
    # ohne Drop nur Schlagwörter, nie zwei Zoom-Wörter direkt hintereinander
    s2 = _sch((0.0, 0.5, "GO"), (0.5, 1.0, "GO"), (1.0, 1.5, "NOW"))
    assert memeclip.word_fx(s2, None) == ["zoom", "echo", "zoom"]


def _fl(a, t, eol=False, b=None):
    return {"a": a, "b": b if b is not None else a + 0.2, "txt": t, "eol": eol}


def test_fast_lines_stay_big_words_by_default():
    """Nutzer-Clip 2026-12-15 (schneller Song): Text-Teil 0-4,5 s nur als kleine Zeile unten. Schnelle Zeilen bleiben
    große Wörter (wie bei langsamen Songs), keine Untertitel."""
    flat = [_fl(0.0, "w1"), _fl(0.16, "w2"), _fl(0.44, "w3"), _fl(0.72, "w4"), _fl(1.04, "w5", True)]
    rest, subs = memeclip.sub_lines(flat, [], drop=7.9)
    assert subs == [] and rest == flat


def test_text_part_big_words_at_every_tempo():
    """Text-Teil muss bei jedem Song-Tempo große Wörter zeigen (vorher: unter 0,32 s je Wort nur Untertitel, 0 große
    Wörter). Geprüft von Rap-Tempo bis Ballade: fast lückenlos, keine Einblendung unter 0,24 s."""
    for gap in [0.12, 0.15, 0.2, 0.26, 0.35, 0.5, 0.8]:
        n = 24
        words = [f"{1.0 + i * gap:.2f}-{1.0 + i * gap + gap * 0.8:.2f}:w{i}" + ("\u00b6" if i % 6 == 5 else "")
                 for i in range(n)]
        wl = memeclip.word_list(words, [k * 0.45 for k in range(200)])
        drop = 1.0 + n * gap + 0.3
        flat = [{"a": x["a"], "b": x["b"], "txt": x["txt"], "eol": x["eol"], "stop": x["next"], "sung": x["sung"]}
                for x in wl]
        rest, subs = memeclip.sub_lines(flat, [], drop)
        sch = memeclip.lyric_schedule(rest, drop)
        assert subs == [] and len(sch) >= n // 3, gap  # höchstens drei Wörter je Einblendung
        assert sum(min(x["end"], drop) - x["a"] for x in sch) / (drop - flat[0]["a"]) > 0.9, gap
        assert min(x["end"] - x["a"] for x in sch) >= 0.24 - 1e-6, gap


def test_sub_lines_only_fast_lines_before_drop(monkeypatch):
    monkeypatch.setattr(memeclip, "SUBTITLES", True)
    flat = [_fl(0.0, "sweet,"), _fl(0.2, "sweet"), _fl(0.4, "crazy"), _fl(0.6, "love", True),   # schnell
            _fl(1.5, "I'm"), _fl(2.1, "going"), _fl(2.7, "blind", True, 3.2),                      # langsam
            _fl(4.0, "let's"), _fl(4.2, "lose"), _fl(4.4, "our"), _fl(4.6, "minds", True),         # nach dem Drop
            ]
    walls = [{"a": 0.6, "b": 1.0, "txt": "TONIGHT", "eol": True}]
    flat[3]["eol"] = False  # Zeile endet mit dem Wand-Wort
    rest, subs = memeclip.sub_lines(flat, walls, drop=4.0)
    assert len(subs) == 1
    assert [w for _, w in subs[0]["words"]] == ["sweet,", "sweet", "crazy", "love", "TONIGHT"]
    assert subs[0]["a"] == 0.0 and subs[0]["end"] <= 1.5  # endet spätestens mit der nächsten Zeile
    assert [x["txt"] for x in rest] == ["I'm", "going", "blind", "let's", "lose", "our", "minds"]
    # ohne Zeilenenden oder ohne Drop: keine Untertitel
    no_eol = [dict(x, eol=False) for x in flat]
    assert memeclip.sub_lines(no_eol, [], 4.0)[1] == []
    assert memeclip.sub_lines(flat, walls, None)[1] == []


def test_printable_drops_punctuation_at_word_end():
    """Nutzer-Clip 2026-12-15: "YA," und 1,4 s später "YA" (Komma aus der Songtext-Datenbank)."""
    f = str(memeclip.LYRIC_FONT)
    assert memeclip.printable("ya,", f) == "YA" and memeclip.printable("night.", f) == "NIGHT"
    assert memeclip.printable("ya, I'm", f) == "YA I'M"
    assert memeclip.printable("'bout", f) == "'BOUT" and memeclip.printable("why?", f) == "WHY?"
    assert memeclip.printable("ya, and", f, upper=False) == "ya, and"  # Untertitel-Zeile behält ihre Zeichen


def test_printable_can_keep_case():
    f = str(memeclip.SUB_FONT)
    assert memeclip.printable("I'm goin' blind", f, upper=False) == "I'm goin' blind"
    assert memeclip.printable("blind", f) == "BLIND"


def test_text_fx_tracks_render(tmp_path):
    sched = [{"a": 0.0, "b": 0.4, "txt": "GO", "eol": False, "stop": 0.4},
             {"a": 0.4, "b": 1.0, "txt": "WHOA-OH", "eol": True, "stop": 1.0}]
    memeclip.render_lyric_track(sched, 1.0, tmp_path / "l.mov", 540, 190, fps=10, drop=1.0)
    memeclip.render_sub_track([{"a": 0.0, "end": 0.9, "words": [(0.0, "sweet,"), (0.2, "sweet"), (0.4, "love")]}],
                              1.0, tmp_path / "s.mov", 540, fps=10)
    assert (tmp_path / "l.mov").stat().st_size > 0 and (tmp_path / "s.mov").stat().st_size > 0


def test_distinct_sources_same_clip_once(tmp_path):
    a, b, c = tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "c.mp4"
    a.write_bytes(b"x" * 5000)
    b.write_bytes(b"x" * 5000)  # derselbe Clip unter anderem Namen
    c.write_bytes(b"y" * 5000)
    assert memeclip.distinct_sources([str(a), str(b), str(c), str(a)]) == [str(a), str(c)]


def test_plan_clean_no_piece_without_its_kill():
    """Testbank: derselbe Clip doppelt -> Kills in schon gezeigtem Material, Stücke ohne Kill und mit 0 s Länge
    (Absturz beim Rendern). Solche Momente fallen weg."""
    box = (0, 0, 10, 10)
    k = lambda t, src: {"t": t, "src": src, "dur": 20.0, "box": box}  # noqa: E731
    kills = [k(4.0, "a"), k(8.0, "b"), k(4.0, "a"), k(8.0, "b"), k(12.0, "a")]
    pl = memeclip.plan_clean(kills, [round(0.5 * i, 3) for i in range(80)])
    segs = pl["segments"]
    assert len(segs) == 3
    for sg in segs:
        assert sg["out"] >= memeclip.PIECE_FLOOR
        assert sg["o0"] - 1e-6 <= sg["kills"][0]["shot"] <= sg["o0"] + sg["out"]  # der Kill ist im Stück


def test_story_pre_min_keeps_moments_before_drop():
    """Neuplanung mit späterem Musikstart: so viele Momente vor dem Drop wie zuerst geplant (sonst schrumpfte der
    Text-Teil mit jedem Versuch)."""
    beats = [round(0.5 * i, 3) for i in range(120)]
    assert memeclip.plan_clean(_story_kills(), beats, drop_t=6.0)["story"]["n_pre"] == 1
    pl = memeclip.plan_clean(_story_kills(), beats, drop_t=6.0, pre_min=3)
    assert pl["story"]["n_pre"] == 3
    drop = next(sg for sg in pl["segments"] if sg.get("drop"))
    assert abs(drop["o0"] - 6.0) < 1e-6


def test_word_list_short_word_joins_held_word():
    beats = [0.5 * i for i in range(20)]
    # Platzhalter-Wörter: kurzes Wort (0,12 s) direkt vor einem gezogenen -> eine Einblendung
    wl = memeclip.word_list(["1.00-1.12:aa", "1.12-1.60:bbbbbb"], beats)
    assert [x["txt"] for x in wl] == ["aa bbbbbb"] and wl[0]["sung"] == 1.6
    # genug Zeit für das erste: gezogenes Wort bleibt allein
    wl = memeclip.word_list(["1.00-1.40:aa", "1.40-2.00:bbbbbb"], beats)
    assert [x["txt"] for x in wl] == ["aa", "bbbbbb"]


def test_word_groups_follow_the_sentence():
    """Nutzer-Clip 2026-12-22: Paare quer durch den Satz (Füllwort hing am Wort davor statt am nächsten). Platzhalter-
    Wörter in schnellem Tempo: Artikel und Vornamenwörter stehen beim folgenden Wort, nie über das Zeilenende."""
    beats = [0.5 * i for i in range(40)]
    line = ["walk", "to", "the", "river¶", "and", "sing", "with", "my", "brother¶"]
    ws = [f"{1 + 0.2 * k:.2f}-{1.15 + 0.2 * k:.2f}:{w}" for k, w in enumerate(line)]
    txt = [x["txt"] for x in memeclip.word_list(ws, beats)]
    assert not any(t.split()[-1] in ("the", "and", "my") for t in txt), txt
    assert not any("river" in t and "and" in t.split() for t in txt)
    # langsam gesungen: jedes Wort für sich
    slow = [f"{1 + 0.6 * k:.2f}-{1.5 + 0.6 * k:.2f}:{w}" for k, w in enumerate(line)]
    assert len(memeclip.word_list(slow, beats)) == len(line)


def test_groups_use_two_rows_to_stay_large():
    """Drei Wörter in einer Reihe wurden 88 px klein (Nutzer-Clip 2026-12-22), einzelne Wörter stehen in 220 px."""
    from PIL import ImageFont

    f = str(memeclip.LYRIC_FONT)
    t, size = memeclip.fit_word("WORT DAS LANGWORT", f, 1080, 380)
    assert t.count("\n") == 1 and size >= 150
    assert memeclip.fit_word("FRIEND", f, 1080, 380) == ("FRIEND", 220)
    fr = memeclip._word_frame(t, ImageFont.truetype(f, size), 1080, 380, (255, 255, 255), (0, 0, 0, 170), None, 0)
    box = fr.getchannel("A").point(lambda v: 255 * (v > 200)).getbbox()  # beide Reihen ganz in der Spur, mittig
    assert box[1] > 10 and box[3] < 370 and abs((box[1] + box[3]) / 2 - 190) < 6 and box[3] - box[1] > 200


def test_two_filler_words_are_never_emphasised():
    """Nutzer-Clip 2026-12-22: zwei Füllwörter in einer Einblendung galten zusammen als langes Inhaltswort."""
    assert memeclip.filler("let you") and memeclip.filler("you why") and not memeclip.filler("let you dance")
    assert memeclip.content_len("let you") == 0 and memeclip.content_len("with the river") == 5
    ws = [{"txt": t, "a": a, "b": a + 0.4, "sung": a + 0.4, "next": a + 0.4, "eol": e}
          for t, a, e in [("let you", 9.0, False), ("river", 9.4, False), ("you why", 9.8, True)]]
    assert set(memeclip.emph_after_drop(ws, 8.0)) == {1}


def test_every_word_after_drop_is_shown():
    """Nutzer-Clip 2026-12-22: nach dem Drop bis 2,1 s ohne Text, obwohl gesungen wurde. Jetzt steht nach dem Drop zu
    jeder gesungenen Stelle Text, betont ist je Abschnitt nur einer."""
    words = [f"{k * 0.35:.2f}-{k * 0.35 + 0.3:.2f}:word{k}" + ("¶" if k % 6 == 5 else "") for k in range(60)]
    wl, keep, _, _, emph = memeclip.text_select(words, [i * 0.42 for i in range(60)], 2.0, 8.0, 21.0)
    assert keep == set(range(len(wl)))
    assert max(b["a"] - a["a"] for a, b in zip(wl, wl[1:])) < 1.2
    assert all(memeclip.content_len(wl[j]["txt"]) for j in emph)


def test_pause_end_stops_at_a_word_outside_the_lyrics():
    """Testbank Song 23: betontes Wort stand über einem Zwischenruf, der nicht im Songtext steht."""
    wd, nxt = {"a": 2.63, "sung": 2.88, "next": 4.48, "txt": "WORT"}, {"txt": "NEUE ZEILE"}
    inf, hold = float("inf"), 2.63 + memeclip.LINE_HOLD_S
    assert abs(memeclip.pause_end(wd, nxt, ["2.68-3.30:wort", "3.30-4.32:ruf"]) - hold) < 1e-6
    assert memeclip.pause_end(wd, nxt, ["2.68-3.30:wort", "4.10-4.32:ruf"]) == 4.1
    assert memeclip.pause_end(wd, nxt, ["2.68-3.30:wort", "3.30-4.32:zeile"]) == inf  # gehört zum nächsten Wort
    assert memeclip.pause_end(wd, nxt, ["2.68-3.30:wort", "4.32-4.72:ruf"]) == inf  # echte Pause bis kurz davor
    assert memeclip.pause_end(wd, None, None) == inf


def test_text_layer_plans_every_word_once(tmp_path):
    words = [f"{0.5 * k + 0.5:.2f}-{0.5 * k + 0.9:.2f}:WORT{chr(65 + k)}{chr(182) if k in (3, 7) else ''}" for k in range(12)]
    flat, walls = memeclip.text_layer(words, words, [0.5 * k for k in range(16)], [0.0, 3.0, 5.0], 3.2, 3.0, 7.0,
                                      memeclip._font(), tmp_path)
    got = sorted((x["a"], x["txt"]) for x in flat + walls)
    assert " ".join(t for _, t in got).split() == [f"WORT{chr(65 + k)}" for k in range(12)]
    assert walls and all(x["b"] <= x["a"] + 2.5 for x in walls)


def test_word_hold_never_across_drop():
    # Gesang endet vor dem Drop, weitergesungen wird erst danach: Wort geht mit dem Drop
    assert memeclip.word_hold({"a": 4.5, "next": 5.6, "sung": 5.0}, 7.0, 5.3, 12.0) == 5.3
    # über den Drop gesungen: bis zum nächsten gesungenen Wort, aber nicht über weggelassene hinaus
    assert memeclip.word_hold({"a": 4.5, "next": 5.6, "sung": 5.4}, 7.0, 5.3, 12.0) == 5.6
    # nach dem Drop: weggelassene Wörter dazwischen, Wort bleibt länger (höchstens STORY_HOLD_S)
    assert memeclip.word_hold({"a": 6.0, "next": 6.4, "sung": 6.3}, 8.0, 5.3, 12.0) == 6.4 + memeclip.STORY_HOLD_S


def test_pre_fill_drop_lands_on_drop(monkeypatch):
    """Aufbau-Stücke teilen sich die Zeit bis zum Drop: drei Momente vor einem frühen Drop (4,5 s). Vorher natürliche
    Längen, das Drop-Stück kam 2 s zu spät (Testbank: Neuplanung pendelte, Bild-Drop bis 1 s neben dem hörbaren)."""
    beats = [round(0.5 * i, 3) for i in range(120)]

    def miss():
        pl = memeclip.plan_clean(_story_kills(), beats, drop_t=4.5, pre_min=3)
        d = next(sg for sg in pl["segments"] if sg.get("drop"))
        return abs(d["o0"] + pl["music_shift"] - 4.5)

    assert miss() < 1e-6
    monkeypatch.setattr(memeclip, "PRE_FILL", False)
    assert miss() > 1.0


def test_wall_fits_until_word_is_sung():
    # Schnitt (Wand weg) 1,9 s bevor das Wort zu Ende gesungen ist: flach statt Wand
    assert not memeclip.wall_fits(2.30, 4.24, 2.86)
    # Schnitt erst nach dem Gesang oder kaum davor: Wand
    assert memeclip.wall_fits(2.30, 4.24, 2.20) and memeclip.wall_fits(2.30, 4.24, 2.40)
    # das Wort endet ohnehin vor dem Gesang (nächstes Wort kommt): Wand reicht bis dahin
    assert memeclip.wall_fits(2.30, 2.35, 2.86)
    # ohne Gesangszeit (eingetippter Text): bis zum Ende der Einblendung
    assert not memeclip.wall_fits(2.30, 3.0, None) and memeclip.wall_fits(2.90, 3.0, None)


def test_visible_keep_drops_word_flashing_at_video_end():
    wl = [{"a": 8.36, "txt": "aaaa"}, {"a": 9.83, "txt": "bbb"}]
    # 0,07 s vor dem Ende: nur ein Aufblitzen, weg; das Wort davor bleibt bis zum Ende
    assert memeclip.visible_keep(wl, {0, 1}, 9.9) == {0}
    assert memeclip.word_hold({"a": 8.36, "next": 9.83}, 9.9, None, 9.9) == 9.9
    # genug Zeit bis zum Ende: bleibt
    assert memeclip.visible_keep(wl, {0, 1}, 10.2) == {0, 1}


def test_word_list_no_flash_with_two_words_before():
    beats = [0.5 * i for i in range(20)]
    # zwei Wörter schon zusammen, das nächste nur 0,12 s später: sonst stünden die beiden 0,12 s (Platzhalter)
    wl = memeclip.word_list(["0.40-0.46:aa", "0.46-0.52:bbbbbb", "0.52-0.82:cc", "0.82-1.30:dddd"], beats)
    assert [x["txt"] for x in wl] == ["aa bbbbbb cc", "dddd"]
    assert all(b["a"] - a["a"] >= memeclip.FLASH_S for a, b in zip(wl, wl[1:]))


def test_voiced_at_from_vocal_track(monkeypatch):
    import numpy as np

    from cstaktik import vocals

    x = np.zeros(16000 * 4, np.float32)
    x[16000:32000] = 0.3 * np.sin(np.arange(16000) * 0.2)  # Gesang 1-2 s
    monkeypatch.setattr(vocals, "vocals_16k", lambda *a: x)
    f = memeclip.voiced_at("m.mp3", 0.0, 4.0)
    assert f(1.5, 0.3) and f(2.1, 0.5) and not f(2.4, 0.5) and not f(3.5, 0.3) and not f(0.3, 0.3)
    monkeypatch.setattr(vocals, "vocals_16k", lambda *a: None)
    assert memeclip.voiced_at("m.mp3", 0.0, 4.0) is None


def test_level_mix_gain_fallback_when_limiter_not_enough(tmp_path, monkeypatch):
    """Nach den Limiter-Versuchen noch über TP_MAX: leiser um den Überschuss (fester Betrag, sicher)."""
    import subprocess

    f = tmp_path / "ton.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1:sample_rate=48000", str(f)],
                   check=True)
    tps = iter([0.5, 0.3, 0.1, -1.4])
    monkeypatch.setattr(memeclip, "true_peak", lambda p: next(tps))
    cmds = []
    orig = memeclip._run
    monkeypatch.setattr(memeclip, "_run", lambda c, *a, **k: cmds.append(c) or orig(c, *a, **k))
    out = tmp_path / "o.wav"
    assert memeclip.level_mix(str(f), str(out)) == -1.4
    gains = [c[c.index("-af") + 1] for c in cmds if "-af" in c and c[c.index("-af") + 1].startswith("volume=")]
    assert gains == [f"volume={memeclip.TP_MAX - 0.1 - 0.3:.2f}dB"] and out.exists()
    assert not list(tmp_path.glob("*.gain.wav")) and not list(tmp_path.glob("*.probe.m4a"))


def test_sung_filled_runs_second_pass_without_hint(monkeypatch):
    calls = []

    def fake(music, ss, d, hint=None):
        calls.append(hint)
        memeclip.SUNG_NOTE = "erkannt."
        return ["0.00-1.00:alpha"] if hint else ["0.10-0.90:alfa", "1.50-2.20:bravo"]

    monkeypatch.setattr(memeclip, "sung_words", fake)
    out = memeclip.sung_filled("x.mp3", 0.0, 5.0, "alpha bravo")
    assert calls == ["alpha bravo", None]
    assert out == ["0.00-1.00:alpha", "1.50-2.20:bravo"]
    assert "1 Wörter in Lücken ergänzt" in memeclip.SUNG_NOTE and memeclip.SUNG_NOTE.startswith("erkannt.")


def test_text_select_shows_words_until_video_end():
    # 33 s Gesang, drei Wörter je Sekunde, Zeilen zu sechs Wörtern (Nutzer-Clip 2026-12-16: Text endete nach
    # 40 Wörtern bei 16,4 s, gesungen wurde bis zum Ende)
    words = []
    for k in range(99):
        a = 0.2 + k / 3
        words.append(f"{a:.2f}-{a + 0.3:.2f}:word{k}" + ("¶" if k % 6 == 5 else ""))
    beats = [i * 0.42 for i in range(82)]
    wl, keep, _, _, _ = memeclip.text_select(words, beats, 2.0, 7.8, 33.9)
    shown = sorted(wl[j]["a"] for j in keep)
    assert shown[-1] > 30.0
    assert sum(1 for a in shown if a > 16.5) >= 6  # nach dem Drop je Zeilenabschnitt ein Wort, bis zum Ende
