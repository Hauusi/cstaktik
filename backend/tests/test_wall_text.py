"""Wand-Text: Homographie, robuste Schätzung mit Ausreißern, Verfolgung einer Verschiebung, Kantenwinkel."""

import numpy as np

from cstaktik import wall_text as wt


def test_homography_and_ransac():
    h_true = np.array([[1.05, 0.08, 4.0], [-0.03, 0.97, -2.0], [0.0004, -0.0002, 1.0]])
    rng = np.random.default_rng(1)
    src = rng.uniform(20, 200, (30, 2))
    dst = wt.apply_h(h_true, src)
    assert np.allclose(wt.apply_h(wt.homography(src[:4], dst[:4]), src), dst, atol=1e-6)
    dst[:6] += 25  # Ausreißer: falsch verfolgte Punkte
    h, frac = wt.ransac_h(src, dst)
    assert frac > 0.75 and np.allclose(wt.apply_h(h, src[6:]), dst[6:], atol=0.5)
    assert wt.ransac_h(src[:5], dst[:5]) == (None, 0.0)  # zu wenige Punkte


def test_track_shift_and_slopes():
    rng = np.random.default_rng(2)
    a = np.kron(rng.uniform(0, 255, (34, 34)), np.ones((8, 8))).astype(np.float32)[:270, :270]  # Muster mit Struktur
    b = np.roll(a, (3, 5), axis=(0, 1))  # Kamera bewegt sich: 5 nach rechts, 3 nach unten
    pts = wt.corners(a, (40, 40, 230, 230), n=30)
    new, ok = wt.track(a, b, pts)
    assert ok.mean() > 0.8 and np.allclose(np.median(new[ok] - pts[ok], axis=0), (5, 3), atol=0.6)
    yy, xx = np.mgrid[0:200, 0:200].astype(np.float32)
    g = 100 * (1 + np.sin(2 * np.pi * (yy - 0.2 * xx) / 25))  # weiche schräge Fugen wie an einer Wand: Steigung 0,2
    top, bot = wt.edge_slopes(g, (0, 0, 200, 200))
    assert abs(top - 0.2) < 0.05 and abs(bot - 0.2) < 0.05


def _texture(seed: int) -> np.ndarray:
    """Weiche, periodische Struktur 270 x 270 (Wand mit Flecken): lässt sich exakt um Bruchteile verschieben."""
    rng = np.random.default_rng(seed)
    f = np.fft.fft2(rng.normal(0, 1, (270, 270)))
    ky, kx = np.meshgrid(np.fft.fftfreq(270), np.fft.fftfreq(270), indexing="ij")
    img = np.fft.ifft2(f * np.exp(-(kx ** 2 + ky ** 2) / (2 * 0.06 ** 2))).real
    return ((img - img.mean()) / img.std() * 40 + 120).astype(np.float32)


def _shifted(img: np.ndarray, sx: float, sy: float) -> np.ndarray:
    ky, kx = np.meshgrid(np.fft.fftfreq(img.shape[0]), np.fft.fftfreq(img.shape[1]), indexing="ij")
    return np.fft.ifft2(np.fft.fft2(img) * np.exp(-2j * np.pi * (kx * sx + ky * sy))).real.astype(np.float32)


def test_track_follows_slow_pan_below_one_pixel_per_frame():
    """Langsamer Schwenk: 0,3 Pixel je Bild (auf 1/4 Auflösung, = 72 px/s bei 1080 und 60 Bildern/s). Die alte
    Verfolgung rundete jedes Bild auf ganze Pixel und maß 0: das Wort stand still, die Wand lief weg."""
    a = _texture(7)
    pts = wt.corners(a, (40, 40, 230, 230), n=30)
    st = wt.track_start(a, pts)
    prev, cur, ok = a, pts.copy(), np.ones(len(pts), bool)
    for i in range(1, 31):
        b = _shifted(a, 0.3 * i, 0.1 * i)
        cur, o = wt.track(prev, b, cur, st)
        ok &= o
        prev = b
    assert ok.mean() > 0.8
    assert np.allclose(np.median(cur[ok] - pts[ok], axis=0), (9.0, 3.0), atol=0.5)


def test_track_follows_fast_pan_beyond_search_range():
    """Schneller Schwenk: 40 Pixel in einem Bild (1/4 Auflösung, = 160 px bei 1080). Weiter als die Blocksuche reicht;
    die Gesamtbewegung (Phasenkorrelation) gibt den Startpunkt. Nutzer-Clip 2026-12-16 (183020): Drehung mit
    120-250 px je Bild, die Wand ging verloren und das Wort blieb am Bildschirm stehen."""
    a = _texture(9)
    pts = wt.corners(a, (40, 40, 230, 230), n=30)
    b = _shifted(a, 40.0, -6.0)
    new, ok = wt.track(a, b, pts, wt.track_start(a, pts))
    assert ok.mean() > 0.8
    assert np.allclose(np.median(new[ok] - pts[ok], axis=0), (40.0, -6.0), atol=0.5)


def test_on_plane_drops_points_off_the_wall():
    """Punkte vor der Wand (Waffe, Boden vorne) oder dahinter (Durchgang) bewegen sich beim Laufen anders als die
    Wand und fallen raus; Punkte auf der Wand bleiben, auch wenn deren Disparität zur Seite hin abfällt."""
    d = np.full((270, 270), 0.05, np.float32)
    xx = np.arange(270, dtype=np.float32)[None, :].repeat(270, 0)
    d[:, :150] = 0.9 - xx[:, :150] * 0.004  # schräge Wand links
    d[150:, 180:] = 1.0  # Waffe unten rechts
    mask = np.zeros((30, 30), bool)
    mask[:, :16] = True  # Wandzellen
    d[60:80, 60:80] = 0.2  # Durchgang in der Wand: weit hinten
    pts = np.array([[20, 100], [120, 40], [70, 70], [200, 200], [140, 120]], np.float32)
    assert wt.on_plane(d, {"mask": mask}, pts).tolist() == [True, True, False, False, True]


def test_similarity_robust():
    rng = np.random.default_rng(3)
    src = rng.uniform(10, 200, (25, 2))
    dst = src * 1.1 + [7.0, -4.0]
    dst[:4] += 30  # Ausreißer
    sc, t, err = wt.similarity(src, dst)
    assert abs(sc - 1.1) < 0.01 and np.allclose(t, [7, -4], atol=0.5) and err < 0.5
    assert wt.similarity(src[:4], dst[:4]) is None


def _scene():
    """Spielbild 270 x 270 (kleine Auflösung): unruhiger Hintergrund, links eine glatte Wand in Perspektive
    (Ober- und Unterkante laufen zum Fluchtpunkt rechts auf dem Horizont)."""
    rng = np.random.default_rng(4)
    rgb = rng.uniform(0, 255, (270, 270, 3)).astype(np.float32)
    yy, xx = np.mgrid[0:270, 0:270]
    vx, hz = 420.0, 135.0
    top = hz + (40 - hz) * (vx - xx) / vx   # bei x=0 auf 40, läuft zum Fluchtpunkt
    bot = hz + (230 - hz) * (vx - xx) / vx
    wall = (xx < 110) & (yy > top) & (yy < bot)
    rgb[wall] = (90, 110, 170)
    return rgb, wall, (vx, hz)


def test_place_on_wall_follows_wall_perspective():
    rgb, wall, (vx, hz) = _scene()
    g = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
    pl = wt.place_on_wall(g, rgb, 2.5)
    assert pl is not None
    q = pl["quad"]
    # Wort liegt auf der Wand und hat deren Winkel: Ober- und Unterkante zeigen zum Fluchtpunkt
    assert wall[int(q[:, 1].mean()), int(q[:, 0].mean())]
    for a, b in ((q[0], q[1]), (q[3], q[2])):
        slope = (b[1] - a[1]) / (b[0] - a[0])
        expect = (hz - a[1]) / (vx - a[0])
        assert abs(slope - expect) < 0.06
    assert q[1, 1] > q[0, 1] and q[2, 1] < q[3, 1]  # rechts kleiner (weiter weg)


def test_no_wall_in_noise():
    rng = np.random.default_rng(5)
    rgb = rng.uniform(0, 255, (270, 270, 3)).astype(np.float32)
    g = rgb.mean(axis=2)
    assert wt.place_on_wall(g, rgb, 2.5) is None


def test_full_quad_inner_box():
    from PIL import Image

    im = Image.new("RGBA", (200, 100))
    im.info["inner"] = "50,25,150,75"
    q = np.array([[0, 0], [100, 0], [100, 50], [0, 50]], np.float32)
    f = wt.full_quad(im, q)
    assert np.allclose(f, [[-50, -25], [150, -25], [150, 75], [-50, 75]], atol=1e-3)
    assert abs(wt.word_aspect(im) - 2.0) < 1e-6


def test_depth_regions_vertical_wall_not_floor():
    """Tiefenkarte: links eine schräge Wand (Disparität fällt nach rechts, oben/unten gleich), unten Boden
    (Disparität steigt nach unten). Nur die Wand wird Fläche, mit Fluchtpunkt dort, wo ihre Disparität 0 wird."""
    yy, xx = np.mgrid[0:270, 0:270].astype(np.float32)
    d = np.full((270, 270), 0.02, np.float32)  # Himmel/fern
    wall = xx < 100
    d[wall] = 1.0 - xx[wall] * 0.008  # Fluchtpunkt bei x = 125
    floor = (yy > 190) & ~wall
    d[floor] = 0.3 + (yy[floor] - 190) * 0.01
    regs = wt.depth_regions(d)
    assert len(regs) == 1
    r = regs[0]
    assert r["mask"][:, :10].sum() > 20 and not r["mask"][-5:, 15:].any()
    assert abs(r["vx"] - 125) < 8


def test_place_on_wall_uses_depth_when_available(monkeypatch):
    rgb = np.random.default_rng(6).uniform(0, 255, (270, 270, 3)).astype(np.float32)  # Farbe hilft nicht
    g = rgb.mean(axis=2)
    yy, xx = np.mgrid[0:270, 0:270].astype(np.float32)
    d = np.full((270, 270), 0.02, np.float32)
    top = 135 + (40 - 135) * (420 - xx) / 420  # Ober- und Unterkante laufen zum Fluchtpunkt (420, 135)
    bot = 135 + (230 - 135) * (420 - xx) / 420
    wall = (xx < 110) & (yy > top) & (yy < bot)
    d[wall] = 1.0 - xx[wall] * 0.0015
    monkeypatch.setattr(wt, "depth_map", lambda full, size: d)
    pl = wt.place_on_wall(g, rgb, 2.5, full=rgb)
    assert pl is not None
    q = pl["quad"]
    assert q[:, 0].max() <= 115 and q[1, 1] > q[0, 1] and q[2, 1] < q[3, 1]  # auf der Wand, rechts kleiner
    # Verfolgungspunkte: nur in der Ebene der Wand, keine im oberen Band (eingeblendeter Killfeed)
    p = pl["pts"]
    assert len(p) >= wt.MIN_POINTS and p[:, 1].min() >= wt.TOP_BAND
    assert wall[p[:, 1].astype(int), p[:, 0].astype(int)].all()


def test_viewmodel_mask_blade_not_floor_or_wall():
    """Waffe vor dem Text: Klinge von unten bis in den Textbereich wird erkannt; naher Boden unten und eine nahe
    Wand, die die ganze Zeile füllt, nicht."""
    n = 128
    y = np.arange(n)[:, None] / n
    d = np.clip((y - 0.5) * 1.8, 0, 1) * np.ones((1, n))  # Boden: unten nah, steigt sanft an
    d[:30, :] = np.maximum(d[:30, :], 0.0)
    d[20:30, :] = 0.85  # nahe Wand/Decke füllt die Zeilen 20-29
    d[25:, 90:100] = 0.97  # Klinge: ganz nah, reicht bis zum unteren Rand
    m = wt.viewmodel_mask(d.astype(np.float32), 10, 60)
    assert m[30 - 10:60 - 10, 92:98].min() > 0.9  # Klinge im Textbereich (unterhalb der Wand)
    assert m[:, :80].max() == 0  # Boden/Wand links davon nicht
    assert m[0:10, :].max() == 0  # über der Klinge nichts
    flo = np.clip((y - 0.5) * 1.8, 0, 1) * np.ones((1, n))
    assert wt.viewmodel_mask(flo.astype(np.float32), 0, n).max() == 0  # nur Boden: keine Waffe


def test_viewmodel_mask_ignores_near_wall_from_top():
    """Nutzer-Clip: nahe Wand am linken Rand von oben bis unten galt als Waffe, "I'" von "I'M COMING" fehlte.
    Nahes, das vom oberen Bildrand kommt, ist keine Waffe; die Klinge daneben bleibt erkannt."""
    n = 128
    d = np.zeros((n, n), np.float32)
    d[:, :30] = 0.95  # Wand links, ganze Höhe
    d[25:, 90:100] = 0.97  # Klinge von unten
    m = wt.viewmodel_mask(d, 10, 60)
    assert m[:, :32].max() == 0
    assert m[30 - 10:60 - 10, 92:98].min() > 0.9


def test_apply_word_moves_with_slow_pan(tmp_path, monkeypatch):
    """Ende zu Ende: Video schwenkt 1 px je Bild (30 Bilder). Das Wort im fertigen Video wandert mit (30 px).
    Vorher stand es bei so langsamen Schwenks still (Nutzer: Wörter an Wänden bewegen sich mit der Kamera)."""
    import subprocess

    from PIL import Image

    n, pad, size = 31, 40, 360
    rng = np.random.default_rng(8)
    ky, kx = np.meshgrid(np.fft.fftfreq(size), np.fft.fftfreq(size + pad), indexing="ij")
    big = np.fft.ifft2(np.fft.fft2(rng.normal(0, 1, (size, size + pad))) * np.exp(-(kx ** 2 + ky ** 2) / (2 * 0.04 ** 2))).real
    big = np.clip((big - big.mean()) / big.std() * 40 + 120, 0, 255).astype(np.uint8)
    frames = [np.repeat(big[:, pad - i:pad - i + size, None], 3, axis=2) for i in range(n)]  # Inhalt läuft nach rechts
    src, out = tmp_path / "in.mp4", tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size}x{size}", "-r", "30",
                    "-i", "-", "-f", "lavfi", "-t", str(n / 30), "-i", "anullsrc=r=48000:cl=mono", "-shortest",
                    "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv444p", "-c:a", "aac", str(src)],
                   input=b"".join(f.tobytes() for f in frames), check=True)
    png = tmp_path / "w.png"
    Image.new("RGBA", (120, 40), (255, 0, 255, 255)).save(png)

    def fake_place(g, rgb, aspect, full=None):  # feste Stelle, Punkte rundherum (Wandsuche ist eigens getestet)
        quad = np.array([[30, 40], [60, 40], [60, 50], [30, 50]], np.float32)
        return {"quad": quad, "pts": wt.corners(g, (16, 16, 74, 74), n=30), "side": "wall"}

    monkeypatch.setattr(wt, "place_on_wall", fake_place)
    wt.apply(str(src), str(out), [{"a": 0.0, "b": 5.0, "png": str(png)}], box_y=0, box=size, fps=30, flat_y=300,
             enc=["-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv444p"], size=(size, size))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True, check=True).stdout
    vid = np.frombuffer(raw, np.uint8).reshape(-1, size, size, 3).astype(int)
    xs = []
    for f in (vid[3], vid[n - 1]):
        m = (f[..., 0] > 200) & (f[..., 1] < 90) & (f[..., 2] > 200)
        xs.append(np.nonzero(m)[1].mean())
    assert abs((xs[1] - xs[0]) - (n - 1 - 3)) < 4


def test_apply_word_has_no_lag_in_fast_pan(tmp_path, monkeypatch):
    """Ende zu Ende: Bild steht, schwenkt dann 6 Bilder lang 10 px je Bild, steht wieder. Das Wort muss in jedem Bild
    dort sein, wo die Wand ist. Vorher wurde die Lage mit 35 % aus dem Vorbild geglättet: das Wort hing bei schnellen
    Schwenks rund eine halbe Bildbewegung hinterher (Nutzer-Clip 183020: bis 82 px bei 1080, sichtbar als
    Mitwandern mit der Kamera)."""
    import subprocess

    from PIL import Image

    size, pad = 360, 80
    shifts = [0] * 8 + [10 * k for k in range(1, 7)] + [60] * 6
    n = len(shifts)
    rng = np.random.default_rng(9)
    ky, kx = np.meshgrid(np.fft.fftfreq(size), np.fft.fftfreq(size + pad), indexing="ij")
    big = np.fft.ifft2(np.fft.fft2(rng.normal(0, 1, (size, size + pad))) * np.exp(-(kx ** 2 + ky ** 2) / (2 * 0.04 ** 2))).real
    big = np.clip((big - big.mean()) / big.std() * 40 + 120, 0, 255).astype(np.uint8)
    frames = [np.repeat(big[:, s:s + size, None], 3, axis=2) for s in shifts]  # Inhalt läuft nach links
    src, out = tmp_path / "in.mp4", tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size}x{size}", "-r", "30",
                    "-i", "-", "-f", "lavfi", "-t", str(n / 30), "-i", "anullsrc=r=48000:cl=mono", "-shortest",
                    "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv444p", "-c:a", "aac", str(src)],
                   input=b"".join(f.tobytes() for f in frames), check=True)
    png = tmp_path / "w.png"
    Image.new("RGBA", (120, 40), (255, 0, 255, 255)).save(png)

    def fake_place(g, rgb, aspect, full=None):
        quad = np.array([[45, 40], [75, 40], [75, 50], [45, 50]], np.float32)
        return {"quad": quad, "pts": wt.corners(g, (20, 16, 86, 74), n=40), "side": "wall"}

    monkeypatch.setattr(wt, "place_on_wall", fake_place)
    wt.apply(str(src), str(out), [{"a": 0.0, "b": 5.0, "png": str(png)}], box_y=0, box=size, fps=30, flat_y=300,
             enc=["-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv444p"], size=(size, size))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True, check=True).stdout
    vid = np.frombuffer(raw, np.uint8).reshape(-1, size, size, 3).astype(int)
    xs = []
    for f in vid[:n]:
        m = (f[..., 0] > 200) & (f[..., 1] < 90) & (f[..., 2] > 200)
        xs.append(np.nonzero(m)[1].mean())
    err = [abs((xs[i] - xs[5]) + (shifts[i] - shifts[5])) for i in range(6, n)]
    assert max(err) < 2.0, [round(e, 1) for e in err]


def _pan(shifts, size=360, pad=700, seed=8):
    """Video-Bilder: großes Zufallsmuster, um ``shifts`` Pixel (je Bild, summiert) nach links geschoben."""
    rng = np.random.default_rng(seed)
    ky, kx = np.meshgrid(np.fft.fftfreq(size), np.fft.fftfreq(size + pad), indexing="ij")
    big = np.fft.ifft2(np.fft.fft2(rng.normal(0, 1, (size, size + pad))) * np.exp(-(kx ** 2 + ky ** 2) / (2 * 0.04 ** 2))).real
    big = np.clip((big - big.mean()) / big.std() * 40 + 120, 0, 255).astype(np.uint8)
    return [np.repeat(big[:, s:s + size, None], 3, axis=2) for s in np.cumsum(shifts)]


def test_word_leaves_the_picture_with_its_wall(tmp_path, monkeypatch):
    """Die Kamera dreht sich von der Wand weg: das Wort geht mit hinaus. Vorher blieb es nach 0,2 s ohne Halt am
    Bildschirm kleben und wanderte mit der Kamera mit."""
    import subprocess

    size, steps = 1080, [0] * 3 + [40] * 24
    src = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size}x{size}", "-r", "30",
                    "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8", "-pix_fmt", "yuv444p", str(src)],
                   input=b"".join(f.tobytes() for f in _pan(steps, size, 1100)), check=True)

    def fake_place(g, rgb, aspect, full=None, avoid=None):
        quad = np.array([[40, 120], [100, 120], [100, 140], [40, 140]], np.float32)
        return {"quad": quad, "pts": wt.corners(g, (16, 80, 130, 180), n=40), "side": "wall"}

    monkeypatch.setattr(wt, "place_on_wall", fake_place)
    p = wt.trace(str(src), 0.0, len(steps) / 30, 3.0, 0, size, 30)
    x = np.array([q[:, 0].mean() for q in p["quads"]])
    want = 70 - np.cumsum(steps) / wt.SCALE
    assert len(x) == len(steps)
    assert np.abs(x - want).max() < 6  # auch lange nachdem die Wand aus dem Bild ist (Mitte bei x = -170)
    assert wt.shown_share(p["quads"][-1], size // wt.SCALE) == 0


def test_place_on_wall_avoids_text_line():
    """Passt das Wort an derselben Wand auch neben die Textzeile, kommt es dorthin."""
    size = 270
    n = size // wt.CELL
    mask = np.zeros((n, n), bool)
    mask[4:24, 2:12] = True
    free, _ = wt.wall_quad({"mask": mask}, size, 3.0)
    band = (0, 70, size, 125)
    q, _ = wt.wall_quad({"mask": mask}, size, 3.0, [band])
    assert free[:, 1].min() < band[3] and free[:, 1].max() > band[1]  # ohne Vorgabe: mitten in der Textzeile
    assert q[:, 1].min() >= band[3] or q[:, 1].max() <= band[1]


def test_wall_place_stays_in_picture_when_camera_moves():
    """Kamera dreht nach rechts, die Wand läuft nach links: das Wort muss so weit rechts sitzen, dass es ganz im Bild
    bleibt (Nutzer-Clip 2026-12-22: halbe Wörter am Bildrand)."""
    size, n = 270, 270 // wt.CELL
    m = np.zeros((n, n), bool)
    m[int(n * 0.2):int(n * 0.6), :] = True  # breite Wand
    reg = {"mask": m, "vx": None}
    moves = [np.array([[1, 0, -dx], [0, 1, 0], [0, 0, 1]], float) for dx in (20, 45, 70)]
    before = wt.wall_quad(reg, size, 3.0)[0]
    after = wt.wall_quad(reg, size, 3.0, None, moves)[0]
    assert wt.seen_worst(before, moves, size) < wt.FULL_SHARE
    assert wt.seen_worst(after, moves, size) >= wt.FULL_SHARE
