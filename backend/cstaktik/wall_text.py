"""Songtext auf Wänden: ein Wort im Winkel einer Wand ins Spielbild legen und der Wand folgen, während sich die
Kamera bewegt. Nur numpy und Pillow (kein OpenCV nötig).

Ablauf je Wort (im fertigen Hochformat-Video, nur im Spielbild-Quadrat):
1. Wand suchen: linker oder rechter Bildrand des Spielbilds (die Mitte gehört Fadenkreuz und Gegner), dort wo es
   viele markante Punkte und waagrecht laufende Kanten gibt (Fugen, Fenster, Dachkanten).
2. Winkel: Richtung der Kanten in der oberen und unteren Hälfte des Bereichs. Laufen sie zusammen, ergibt das die
   Perspektive der Wand; das Wort wird als Viereck mit genau diesen Kanten gelegt.
3. Verfolgen: markante Punkte in der Ebene der Wand (Tiefenkarte; nicht im Killfeed-Band oben) Bild für Bild
   suchen, jeweils mit ihrem Block aus dem Anfangsbild und genauer als ein Pixel (grob nach fein), daraus
   Verschiebung + Größe oder eine Perspektiv-Abbildung (Homographie, RANSAC). Das Wort-Viereck wird damit mitbewegt.
4. Verliert das Tool die Wand (zu schnelle Bewegung, zu wenige Punkte, unplausible Verzerrung), bleibt das Wort an
   seiner letzten Stelle stehen; findet es zu Beginn keine Wand, steht das Wort flach im unteren Drittel wie sonst.

Grenzen: Schnelle Flicks und Schnitte brechen die Verfolgung ab. Nur für Wörter ohne Schnitt und ohne Kill im
Zeitfenster.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

SCALE = 4          # Verfolgung auf einem Viertel der Auflösung
PATCH, SEARCH = 4, 10  # Blockgröße (Radius) und Suchradius in Pixeln der kleinen Auflösung
MIN_POINTS = 8


def _gray(rgb: np.ndarray) -> np.ndarray:
    small = rgb[::SCALE, ::SCALE].astype(np.float32)
    return small[..., 0] * 0.299 + small[..., 1] * 0.587 + small[..., 2] * 0.114


def _blur(a: np.ndarray) -> np.ndarray:
    k = np.array([1, 4, 6, 4, 1], np.float32) / 16
    for ax in (1, 0):  # wie np.convolve(..., "same") je Zeile und Spalte, außerhalb des Bilds 0
        p = np.pad(a, [(2, 2) if x == ax else (0, 0) for x in (0, 1)])
        n = a.shape[ax]
        a = sum(k[i] * (p[:, i:i + n] if ax else p[i:i + n]) for i in range(5))
    return a


def corners(g: np.ndarray, mask: tuple[int, int, int, int], n: int = 60) -> np.ndarray:
    """Markante Punkte (Harris) im Rechteck (x0, y0, x1, y1). Rückgabe: Punkte als (x, y)."""
    gy, gx = np.gradient(g)
    sxx, syy, sxy = _blur(gx * gx), _blur(gy * gy), _blur(gx * gy)
    r = sxx * syy - sxy * sxy - 0.05 * (sxx + syy) ** 2
    x0, y0, x1, y1 = mask
    m = PATCH + SEARCH + 2
    x0, y0, x1, y1 = max(x0, m), max(y0, m), min(x1, g.shape[1] - m), min(y1, g.shape[0] - m)
    if x1 <= x0 or y1 <= y0:
        return np.zeros((0, 2))
    sub = r[y0:y1, x0:x1]
    pts = []
    thr = max(sub.max() * 0.01, 1e-3)
    order = np.argsort(sub, axis=None)[::-1]
    h, w = sub.shape
    free = np.ones((h + 8, w + 8), bool)  # belegt: näher als 5 px an einem schon gewählten Punkt
    dy, dx = np.mgrid[-4:5, -4:5]
    near = dx ** 2 + dy ** 2 < 25
    for idx in order[: n * 40]:
        y, x = divmod(int(idx), w)
        if sub[y, x] < thr:
            break
        if free[y + 4, x + 4]:
            pts.append((x, y))
            free[y:y + 9, x:x + 9][near] = False
            if len(pts) >= n:
                break
    return np.array([(x + x0, y + y0) for x, y in pts], np.float32)


def edge_slopes(g: np.ndarray, rect: tuple[int, int, int, int]) -> tuple[float, float] | None:
    """Steigung der waagrecht laufenden Kanten oben und unten im Rechteck (dy/dx). None ohne klare Kanten."""
    x0, y0, x1, y1 = rect
    gy, gx = np.gradient(g[y0:y1, x0:x1])
    mag = np.hypot(gx, gy)
    out = []
    for part in (slice(0, (y1 - y0) // 2), slice((y1 - y0) // 2, y1 - y0)):
        m, ex, ey = mag[part], gx[part], gy[part]
        strong = m >= max(np.percentile(m, 80), 8)
        # Kante quer zum Gradienten; nur fast waagrechte Kanten (Gradient vor allem senkrecht)
        sel = strong & (np.abs(ey) > np.abs(ex) * 1.4)
        if sel.sum() < 25:
            return None
        slope = -ex[sel] / ey[sel]  # Richtung der Kante
        w = m[sel]
        o = np.argsort(slope)
        cw = np.cumsum(w[o])
        out.append(float(np.clip(slope[o][np.searchsorted(cw, cw[-1] / 2)], -0.6, 0.6)))
    return out[0], out[1]


def homography(src: np.ndarray, dst: np.ndarray) -> np.ndarray | None:
    """Perspektiv-Abbildung src -> dst aus mindestens 4 Punktpaaren (DLT)."""
    a = []
    for (x, y), (u, v) in zip(src, dst):
        a.append([-x, -y, -1, 0, 0, 0, u * x, u * y, u])
        a.append([0, 0, 0, -x, -y, -1, v * x, v * y, v])
    try:
        _, _, vt = np.linalg.svd(np.asarray(a, np.float64))
    except np.linalg.LinAlgError:
        return None
    h = vt[-1].reshape(3, 3)
    return h / h[2, 2] if abs(h[2, 2]) > 1e-9 else None


def apply_h(h: np.ndarray, pts: np.ndarray) -> np.ndarray:
    p = np.c_[pts, np.ones(len(pts))] @ h.T
    return p[:, :2] / p[:, 2:3]


def similarity(src: np.ndarray, dst: np.ndarray) -> tuple[float, np.ndarray, float] | None:
    """Verschiebung und Größe von src nach dst (ohne Drehung), robust gegen falsch verfolgte Punkte.
    Rückgabe (Skalierung, Verschiebung, mittlerer Restfehler) oder None bei zu wenigen Punkten."""
    keep = np.ones(len(src), bool)
    for _ in range(3):
        if keep.sum() < 6:
            return None
        cs, cd = np.median(src[keep], axis=0), np.median(dst[keep], axis=0)
        ds, dd = src[keep] - cs, dst[keep] - cd
        s = float(np.sqrt((dd ** 2).sum() / max((ds ** 2).sum(), 1e-6)))
        s = min(max(s, 0.6), 1.7)
        t = cd - s * cs
        err = np.hypot(*(src * s + t - dst).T)
        keep = err < max(2.0, 2.5 * float(np.median(err[keep])))
    return s, t, float(np.median(err[keep]))


def ransac_h(src: np.ndarray, dst: np.ndarray, iters: int = 120, tol: float = 1.5, seed: int = 0):
    """Robuste Homographie: Ausreißer (falsch verfolgte Punkte) werden ignoriert. Rückgabe (H, Anteil passend)."""
    n = len(src)
    if n < MIN_POINTS:
        return None, 0.0
    rng = np.random.default_rng(seed)
    best, best_in = None, np.zeros(n, bool)
    for _ in range(iters):
        idx = rng.choice(n, 4, replace=False)
        h = homography(src[idx], dst[idx])
        if h is None:
            continue
        err = np.hypot(*(apply_h(h, src) - dst).T)
        inl = err < tol
        if inl.sum() > best_in.sum():
            best, best_in = h, inl
    if best is None or best_in.sum() < MIN_POINTS:
        return None, 0.0
    h = homography(src[best_in], dst[best_in])
    return h, float(best_in.mean())


MATCH_MAX = 400.0  # mittlere quadratische Abweichung eines Blocks, ab der er als nicht gefunden gilt
HOLD_S = 0.2  # so lange ohne Halt (Blitz, Zoom-Stoß beim Kill): danach zählt eine Wand nur nahe der erwarteten Stelle


def _ssd(tpl: np.ndarray, cur: np.ndarray, cx: int, cy: int, R: int) -> np.ndarray | None:
    """Abweichung (mittleres Quadrat) des Blocks ``tpl`` an allen Stellen im Umkreis R um (cx, cy) in ``cur``:
    Feld (2R+1) x (2R+1), Mitte = keine Verschiebung. None, wenn der Suchbereich über den Rand reicht."""
    r = tpl.shape[0] // 2
    h, w = cur.shape
    if not (R + r <= cx < w - R - r and R + r <= cy < h - R - r):
        return None
    reg = cur[cy - R - r:cy + R + r + 1, cx - R - r:cx + R + r + 1]
    return ((np.lib.stride_tricks.sliding_window_view(reg, tpl.shape) - tpl) ** 2).mean(axis=(2, 3))


def _ssd_all(tpl: np.ndarray, cur: np.ndarray, cx: np.ndarray, cy: np.ndarray, R: int) -> np.ndarray:
    """Wie ``_ssd`` für viele Punkte auf einmal (n x (2R+1) x (2R+1)), rund viermal so schnell: (a-b)² = a² - 2ab + b².
    Alle Suchbereiche müssen im Bild liegen."""
    n, s, D = len(tpl), tpl.shape[1], 2 * R + 1
    c = cur - 120.0  # kleinere Zahlen: genauer in float32
    t = (tpl - 120.0).reshape(n, -1, 1).astype(np.float32)
    win = np.lib.stride_tricks.sliding_window_view(c, (s, s))
    r = s // 2
    w = np.stack([win[y - R - r:y + R - r + 1, x - R - r:x + R - r + 1] for x, y in zip(cx, cy)]
                 ).reshape(n, D * D, -1).astype(np.float32)
    return ((np.einsum("nij,nij->ni", w, w) - 2.0 * (w @ t)[..., 0] + (t ** 2).sum(axis=1)) / (s * s)).reshape(n, D, D)


def _subpixel(d: np.ndarray, i: int, j: int) -> tuple[float, float]:
    """Lage des Minimums zwischen den Pixeln (Parabel je Achse durch Minimum und Nachbarn), je -0,5..0,5."""
    def p(a, b, c):
        den = a - 2 * b + c
        return 0.0 if den <= 1e-9 else float(np.clip(0.5 * (a - c) / den, -0.5, 0.5))

    n = d.shape[0]
    return (p(d[i, j - 1], d[i, j], d[i, j + 1]) if 0 < j < n - 1 else 0.0,
            p(d[i - 1, j], d[i, j], d[i + 1, j]) if 0 < i < n - 1 else 0.0)


def _coarse_shift(prev: np.ndarray, cur: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """Gemeinsame Verschiebung auf halber Auflösung (fängt schnellere Schwenks), Mittelpunkt für die feine Suche."""
    p2, c2 = prev[::2, ::2], cur[::2, ::2]
    shifts = []
    for x, y in pts[:20] / 2:
        xi, yi = int(round(x)), int(round(y))
        if not (2 <= xi < p2.shape[1] - 2 and 2 <= yi < p2.shape[0] - 2):
            continue
        tpl = p2[yi - 2:yi + 3, xi - 2:xi + 3]
        if tpl.std() < 2:
            continue
        d = _ssd(tpl, c2, xi, yi, 8)
        if d is None or d.min() > MATCH_MAX:
            continue
        i, j = np.unravel_index(int(np.argmin(d)), d.shape)
        shifts.append((j - 8, i - 8))
    return np.median(np.array(shifts), axis=0) * 2 if shifts else np.zeros(2)


def track_start(g: np.ndarray, pts: np.ndarray) -> dict:
    """Blöcke der Punkte im Bild, in dem das Wort an die Wand kommt (Bezug für die ganze Verfolgung)."""
    tpl = np.zeros((len(pts), 2 * PATCH + 1, 2 * PATCH + 1), np.float32)
    off = np.zeros((len(pts), 2), np.float32)
    h, w = g.shape
    for k, (x, y) in enumerate(pts):
        xi, yi = int(round(x)), int(round(y))
        if PATCH <= xi < w - PATCH and PATCH <= yi < h - PATCH:
            tpl[k] = g[yi - PATCH:yi + PATCH + 1, xi - PATCH:xi + PATCH + 1]
            off[k] = (x - xi, y - yi)
    return {"tpl": tpl, "off": off}


def track(prev: np.ndarray, cur: np.ndarray, pts: np.ndarray, st: dict | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Punkte von ``prev`` nach ``cur`` verfolgen, genauer als ein Pixel. Rückgabe (neue Punkte, gültig).

    Jeder Punkt wird mit seinem Block aus dem Anfangsbild gesucht (``st`` aus track_start; ohne ``st``: Blöcke aus
    ``prev``), nicht mit dem Block aus dem Vorbild: so summieren sich keine Rundungsfehler. Vorher (Block aus dem
    Vorbild, nur ganze Pixel auf 1/4 Auflösung) wurde jede Bewegung je Bild auf ganze Pixel gerundet: gemessen an
    bekannten Verschiebungen 30 und 60 px/s -> 0 px (Wort stand still, Nutzer: "bewegt sich nicht mit der Kamera"),
    180 px/s -> +33 %, 300 px/s -> -20 %, Zulaufen auf die Wand (Vergrößerung 1,27) -> 1,00. Jetzt jeweils auf
    1-5 px genau. Passt der Anfangsblock nicht mehr, fällt der Punkt weg (Rückgabe: vermutete Stelle, gültig=False).
    Gemessen und verworfen: ihn dann von Bild zu Bild weiterzuverfolgen und den Block neu zu setzen (holte
    vorbeilaufende Gegner und die Waffe als Punkte zurück, das Wort fror früher ein).

    Reichweite: Die Blocksuche reicht um den groben Startpunkt (halbe Auflösung) etwa 80 px je Bild bei 1080. Findet
    sie weniger als 80 % der Punkte, werden die stärksten Verschiebungen der Gesamtbewegung (Phasenkorrelation) als
    Startpunkt probiert; es gilt der mit den meisten gefundenen Punkten. Gemessen an Hin- und Her-Schwenks mit
    bekannter Verschiebung: vorher ab 120 px je Bild verloren (Fehler 34-424 px), jetzt bis 200 px je Bild exakt."""
    if st is None:
        st = track_start(prev, pts)
    base = _coarse_shift(prev, cur, pts)
    new, ok = _match_all(st, cur, pts, base)
    if ok.mean() < 0.8:  # schneller Schwenk über die Reichweite der Suche hinaus: Gesamtbewegung als Startpunkt
        tried = [base]
        for cand in _global_shifts(prev, cur, pts):
            if min(np.abs(cand - t).max() for t in tried) <= 2:
                continue
            tried.append(cand)
            n2, ok2 = _match_all(st, cur, pts, cand)
            if ok2.sum() > ok.sum():
                new, ok = n2, ok2
    return new, ok


def _match_all(st: dict, cur: np.ndarray, pts: np.ndarray, base: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Jeden Punkt um ``pts + base`` suchen. Nicht gefundene Punkte: an der vermuteten Stelle (pts + base)."""
    h, w = cur.shape
    new = (pts + base).astype(np.float64)
    ok = np.zeros(len(pts), bool)
    c, m = np.rint(pts + base).astype(int), SEARCH + PATCH
    use = np.nonzero((c[:, 0] >= m) & (c[:, 0] < w - m) & (c[:, 1] >= m) & (c[:, 1] < h - m) &
                     (st["tpl"].std(axis=(1, 2)) >= 2))[0]  # Suchbereich im Bild, Block mit Struktur
    if not len(use):
        return new.astype(np.float32), ok
    for k, d in zip(use, _ssd_all(st["tpl"][use], cur, c[use, 0], c[use, 1], SEARCH)):
        i, j = np.unravel_index(int(np.argmin(d)), d.shape)
        if d[i, j] > MATCH_MAX:  # verdeckt, zu stark verändert: Punkt fällt weg
            continue
        sx, sy = _subpixel(d, i, j)
        new[k] = (c[k, 0] + j - SEARCH + sx + st["off"][k][0], c[k, 1] + i - SEARCH + sy + st["off"][k][1])
        ok[k] = PATCH <= new[k][0] < w - PATCH and PATCH <= new[k][1] < h - PATCH
    return new.astype(np.float32), ok


def _global_shifts(prev: np.ndarray, cur: np.ndarray, pts: np.ndarray, k: int = 3) -> list[np.ndarray]:
    """Die k stärksten Verschiebungen des Bereichs um die Punkte von ``prev`` nach ``cur`` (Phasenkorrelation:
    findet auch große Sprünge, mehrere Spitzen, weil Waffe und Einblendungen mit 0 dagegenhalten)."""
    h, w = cur.shape
    m = 32
    x0, y0 = int(max(pts[:, 0].min() - m, 0)), int(max(pts[:, 1].min() - m, 0))
    x1, y1 = int(min(pts[:, 0].max() + m, w)), int(min(pts[:, 1].max() + m, h))
    if x1 - x0 < 64 or y1 - y0 < 64:
        return []
    a, b = prev[y0:y1, x0:x1], cur[y0:y1, x0:x1]
    win = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    r = np.fft.fft2((b - b.mean()) * win) * np.conj(np.fft.fft2((a - a.mean()) * win))
    c = np.fft.ifft2(r / (np.abs(r) + 1e-9)).real
    out = []
    for _ in range(k):
        y, x = np.unravel_index(int(np.argmax(c)), c.shape)
        out.append(np.array([x - c.shape[1] if x > c.shape[1] // 2 else x,
                             y - c.shape[0] if y > c.shape[0] // 2 else y], np.float64))
        c[max(y - 3, 0):y + 4, max(x - 3, 0):x + 4] = -np.inf
    return out


MAX_PERSP = 1.3  # eine Seite des Worts höchstens so viel höher als die andere, sonst wirken Buchstaben verzerrt
MAX_SLOPE = 0.45  # Neigung der Schrift höchstens so stark


def limit_perspective(top: float, bot: float, qw: float, qh: float) -> tuple[float, float]:
    """Neigung der Ober- und Unterkante begrenzen. Laufen sie stark auseinander, wird ein Ende des Worts winzig und
    das andere riesig (gesehen bei "INFORMATION"). Die gemeinsame Neigung bleibt, nur der Unterschied wird kleiner."""
    mean = max(-MAX_SLOPE, min(MAX_SLOPE, (top + bot) / 2))
    maxd = 2 * qh * (MAX_PERSP - 1) / ((MAX_PERSP + 1) * qw)  # Höhe links/rechts = qh ± (top-bot)*qw/2
    diff = max(-maxd, min(maxd, top - bot))
    return mean + diff / 2, mean - diff / 2


def place(g: np.ndarray, aspect: float) -> dict | None:
    """Wand im Spielbild suchen und das Wort-Viereck dort festlegen (kleine Auflösung, Koordinaten im Quadrat)."""
    size = g.shape[0]
    best = None
    # Bereich ums Fadenkreuz (Bildmitte) bleibt frei: dort passiert der Kill (Nutzer: Wörter verdeckten Kills).
    # Seiten reichen nur bis 40 % / ab 60 % der Breite, die breite Fläche nur im oberen Teil (bis 38 % der Höhe).
    regions = {"left": (0.02, 0.40, 0.12, 0.62), "right": (0.60, 0.98, 0.12, 0.62), "wide": (0.08, 0.92, 0.10, 0.38)}  # oben bleibt Platz für den Killfeed-Eintrag
    found = {}
    for side, (fa, fb, ya, yb) in regions.items():
        x0, x1 = int(size * fa), int(size * fb)
        y0, y1 = int(size * ya), int(size * yb)
        pts = corners(g, (x0, y0, x1, y1))
        if len(pts) < MIN_POINTS * 2:
            continue
        sl = edge_slopes(g, (x0, y0, x1, y1))
        if sl is None:
            continue
        found[side] = (len(pts), side, (x0, y0, x1, y1), sl, pts)
    if not found:
        return None
    # breite Fläche bevorzugen, wenn sie genug Halt bietet: das Wort wird dort groß (gemessen am Nutzer-Video: links/
    # rechts allein ergab Wörter mit nur 31 % der Bildbreite, gute Wände blieben ungenutzt)
    side_best = max((v for k, v in found.items() if k != "wide"), key=lambda v: v[0], default=None)
    wide = found.get("wide")
    best = wide if wide and (side_best is None or wide[0] >= 1.2 * side_best[0]) else (side_best or wide)
    _, side, (x0, y0, x1, y1), (top, bot), pts = best
    qw = (x1 - x0) * (0.80 if side == "wide" else 0.85)
    qh = min(qw / aspect, (y1 - y0) * (0.6 if side == "wide" else 0.35))
    qw = qh * aspect
    top, bot = limit_perspective(top, bot, qw, qh)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    xl, xr = cx - qw / 2, cx + qw / 2
    quad = np.array([[xl, cy - qh / 2 - top * qw / 2], [xr, cy - qh / 2 + top * qw / 2],
                     [xr, cy + qh / 2 + bot * qw / 2], [xl, cy + qh / 2 - bot * qw / 2]], np.float32)
    # Punkte rund um das Viereck verfolgen (dieselbe Wand)
    m = size * 0.03  # Rand: das Wort ragt nie über das Spielbild hinaus
    sh = np.array([max(0.0, m - quad[:, 0].min()) - max(0.0, quad[:, 0].max() - (size - m)),
                   max(0.0, m - quad[:, 1].min()) - max(0.0, quad[:, 1].max() - (size - m))], np.float32)
    quad = quad + sh
    xl, xr = quad[:, 0].min(), quad[:, 0].max()
    pad = qw * 0.5
    near = pts[(pts[:, 0] > xl - pad) & (pts[:, 0] < xr + pad) & (pts[:, 1] > quad[:, 1].min() - pad) &
               (pts[:, 1] < quad[:, 1].max() + pad)]
    if len(near) < MIN_POINTS:
        return None
    return {"quad": quad, "pts": near, "side": side}


def _area(q: np.ndarray) -> float:
    """Fläche eines Vierecks (Gaußsche Trapezformel)."""
    x, y = q[:, 0], q[:, 1]
    return float(abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2)


def _warp(word: "Image.Image", quad_full: np.ndarray, frame: "Image.Image", alpha: float,
          clip: tuple[int, int, int, int] | None = None) -> None:
    """Wort-Bild perspektivisch auf das Viereck (volle Auflösung, Bildkoordinaten) legen, nur innerhalb ``clip``
    (Spielbild): mit der Wand aus dem Bild laufende Wörter werden am Rand abgeschnitten wie die Wand selbst."""
    from PIL import Image

    x0, y0 = np.floor(quad_full.min(axis=0)).astype(int)
    x1, y1 = np.ceil(quad_full.max(axis=0)).astype(int)
    cx0, cy0, cx1, cy1 = clip or (0, 0, frame.width, frame.height)
    x0, y0 = max(x0, cx0), max(y0, cy0)
    x1, y1 = min(x1, cx1), min(y1, cy1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return
    w, h = word.size
    # PIL braucht die Abbildung Ziel -> Quelle
    hm = homography(quad_full - [x0, y0], np.array([[0, 0], [w, 0], [w, h], [0, h]], np.float32))
    if hm is None:
        return
    patch = word.transform((x1 - x0, y1 - y0), Image.PERSPECTIVE, tuple(hm.flatten()[:8]), Image.BICUBIC)
    if alpha < 1:
        a = patch.getchannel("A").point(lambda v: int(v * alpha))
        patch.putalpha(a)
    frame.alpha_composite(patch, (int(x0), int(y0)))


def inner_box(im: "Image.Image") -> tuple[float, float, float, float]:
    """Teil des Wort-Bilds, der auf die Wand gepasst wird (beim 3D-Schild ohne Tiefe und Leuchten)."""
    v = im.info.get("inner") if hasattr(im, "info") else None
    if v:
        try:
            x0, y0, x1, y1 = (float(p) for p in v.split(","))
            return x0, y0, x1, y1
        except ValueError:
            pass
    return 0.0, 0.0, float(im.width), float(im.height)


def word_aspect(im: "Image.Image") -> float:
    x0, y0, x1, y1 = inner_box(im)
    return (x1 - x0) / max(y1 - y0, 1.0)


def full_quad(im: "Image.Image", quad: np.ndarray) -> np.ndarray:
    """Viereck für das ganze Bild, wenn ``quad`` nur den inneren Teil (Vorderseite) trägt."""
    x0, y0, x1, y1 = inner_box(im)
    if (x0, y0, x1, y1) == (0.0, 0.0, float(im.width), float(im.height)):
        return quad
    hm = homography(np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], np.float32), quad)
    if hm is None:
        return quad
    return apply_h(hm, np.array([[0, 0], [im.width, 0], [im.width, im.height], [0, im.height]], np.float32)).astype(
        np.float32)


REFIND_PX = 12.0   # so nah (1/4-Auflösung) an der mitgeführten Lage gilt eine wiedergefundene Wand als dieselbe


def camera_move(prev: np.ndarray, cur: np.ndarray) -> tuple[float, np.ndarray] | None:
    """Bewegung des ganzen Spielbilds von ``prev`` nach ``cur`` (Größe, Verschiebung) aus Ecken im ganzen Bild. Ohne
    Killfeed-Streifen oben und ohne das untere rechte Viertel (Waffe). None, wenn nichts zusammenpasst (Blitz)."""
    h, w = cur.shape
    pts = corners(prev, (PATCH + 1, TOP_BAND, w - PATCH - 1, h - PATCH - 1), n=120)
    if len(pts):
        pts = pts[~((pts[:, 0] > w * 0.55) & (pts[:, 1] > h * 0.55))][:70]
    if len(pts) < 2 * MIN_POINTS:
        return None
    new, ok = track(prev, cur, pts)
    if ok.sum() < 2 * MIN_POINTS:
        return None
    sim = similarity(pts[ok], new[ok])
    if sim is None or sim[2] > 4.0:  # nahe und ferne Flächen laufen verschieden schnell: etwas Streuung ist normal
        return None
    return sim[0], sim[1]


class Follow:
    """Ein Wort an einer Wand, Bild für Bild (Koordinaten der kleinen Auflösung). ``wall`` False: keine Wand."""

    def __init__(self, g: np.ndarray, game: np.ndarray, aspect: float, fps: float, avoid: list | None = None,
                 moves: list | None = None):
        pl = place_on_wall(g, game[::SCALE, ::SCALE], aspect, full=game, **({"avoid": avoid} if avoid else {}),
                           **({"moves": moves} if moves else {}))
        self.wall, self.fps, self.miss = pl is not None, fps, 0
        if pl:
            self.quad0 = self.q = pl["quad"]
            self.pts0, self.pts = pl["pts"], pl["pts"].copy()
            self.trk = track_start(g, pl["pts"])

    def step(self, prev: np.ndarray, g: np.ndarray) -> np.ndarray:
        """Ein Bild weiter: neue Lage des Worts."""
        old = self.pts
        # nur die in diesem Bild gefundenen Punkte zählen; ausgefallene bleiben im Spiel (fester Block aus dem
        # Anfangsbild, z. B. nach einem Blitz wieder auffindbar)
        self.pts, ok = track(prev, g, self.pts, self.trk)
        q, moved = None, None
        sim = similarity(self.pts0[ok], self.pts[ok])
        if sim is None or sim[2] > 3.0:
            # Kamera dreht sich: die Wand ändert ihre Perspektive, Verschiebung + Größe reicht nicht mehr. Dann volle
            # Perspektiv-Abbildung aus den verfolgten Punkten (Wort bleibt im Winkel der Wand).
            hm, frac = ransac_h(self.pts0[ok], self.pts[ok], tol=2.0)
            if hm is not None and frac >= 0.6:
                cand = apply_h(hm, self.quad0).astype(np.float32)
                if 0.5 < _area(cand) / max(_area(self.quad0), 1e-6) < 2.0:
                    q, moved = cand, apply_h(hm, self.pts0)
        else:
            # ohne Glättung: die Verfolgung zittert nur um ~0,1 px, eine Glättung aus dem Vorbild ließ das Wort bei
            # schnellen Schwenks eine halbe Bildbewegung hinterherlaufen (Nutzer-Clip 183020: bis 82 px)
            q, moved = self.quad0 * sim[0] + sim[1], self.pts0 * sim[0] + sim[1]
        cam = None
        if q is None or self.miss > HOLD_S * self.fps:
            cam = camera_move(prev, g)
        if q is not None and self.miss > HOLD_S * self.fps:  # länger ohne Halt: nur an der erwarteten Stelle wieder annehmen
            want = self.q * cam[0] + cam[1] if cam else self.q
            if np.abs(q.mean(axis=0) - want.mean(axis=0)).max() > REFIND_PX:
                q = None
        if q is None:
            # Kein Halt an der Wand (verdeckt, Blitz, Wand läuft aus dem Bild): das Wort bewegt sich mit der Kamera
            # weiter und verlässt mit seiner Wand das Bild. Vorher blieb es nach 0,2 s am Bildschirm kleben und
            # wanderte so mit der Kamera mit (Nutzer: "Wörter an Wände sollen fixe Punkte haben").
            self.miss += 1
            if cam:
                self.q, self.pts = self.q * cam[0] + cam[1], (old * cam[0] + cam[1]).astype(np.float32)
            else:
                self.pts = old
            return self.q
        self.q, self.miss = q, 0
        if not ok.all():  # ausgefallene Punkte dort suchen, wo die Wand jetzt ist
            self.pts[~ok] = moved[~ok]
        return self.q


def shown_share(q: np.ndarray, size: int) -> float:
    """Anteil des Worts (Rahmen des Vierecks, kleine Auflösung), der im Spielbild liegt."""
    x0, y0, x1, y1 = *q.min(axis=0), *q.max(axis=0)
    w, h = min(x1, size) - max(x0, 0), min(y1, size) - max(y0, 0)
    return float(max(w, 0) * max(h, 0) / max((x1 - x0) * (y1 - y0), 1e-6))


FULL_SHARE = 0.97  # so viel vom Wort im Spielbild gilt als ganz zu sehen
EDGE_COST = 0.1    # Platz an der Wand, an dem das Wort aus dem Bild läuft, während es noch gesungen wird


def seen_worst(q: np.ndarray, moves: list, size: int) -> float:
    """Kleinster sichtbarer Anteil eines Worts, das im ersten Bild bei ``q`` liegt, wenn sich die Wand wie ``moves``
    (Abbildungen ab dem ersten Bild) bewegt."""
    return min((shown_share(apply_h(h, q), size) for h in moves), default=1.0)


def trace(src: str, a: float, b: float, aspect: float, box_y: int, box: int, fps: int, box_x: int = 0,
          avoid: list | None = None, full: float | None = None) -> dict | None:
    """Wand für ein Wort im ersten Bild ab ``a`` suchen und bis ``b`` verfolgen. Rückgabe {"n0": erstes Bild, "quads":
    Lage je Bild (kleine Auflösung)} oder None ohne Wand. Auswahl und Einblendung nutzen dieselbe Bahn: vorher prüfte
    die Auswahl ein zwei Bilder späteres Bild und die Einblendung fand eine andere Wand (Wort lag unter dem Text).
    ``full``: bis dahin (Zeit im Video) soll das Wort ganz im Bild sein. Schiebt die Kamera es vorher hinaus, wird mit
    der jetzt bekannten Bewegung der Wand ein Platz gesucht, an dem es ganz zu sehen bleibt (Nutzer-Clip 2026-12-22:
    3 von 6 Wand-Wörtern am Bildrand abgeschnitten)."""
    n0 = int(np.ceil(a * fps - 1e-6))
    n = max(int(np.ceil(b * fps - 1e-6)) - n0, 1)
    dec = subprocess.Popen(["ffmpeg", "-v", "error", *(["-ss", f"{(n0 - 0.5) / fps:.5f}"] if n0 else []), "-i", src,
                            "-frames:v", str(n), "-vf", f"crop={box}:{box}:{box_x}:{box_y}", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    fo, prev, quads, first, grays = None, None, [], None, []
    try:
        for _ in range(n):
            raw = dec.stdout.read(box * box * 3)
            if len(raw) < box * box * 3:
                break
            game = np.frombuffer(raw, np.uint8).reshape(box, box, 3)
            g = _gray(game)
            if fo is None:
                fo = Follow(g, game, aspect, fps, avoid)
                if not fo.wall:
                    return None
                quads.append(fo.q)
                first = game
            else:
                quads.append(fo.step(prev, g))
            prev = g
            grays.append(g)
    finally:
        dec.kill()
        dec.stdout.close()
        dec.wait()
    if not quads:
        return None
    size = box // SCALE
    k = min(int(np.ceil((full - a) * fps)), len(quads)) if full is not None else 0

    def worst(qs):
        return min((shown_share(q, size) for q in qs[:k]), default=1.0)

    if k > 1 and worst(quads) < FULL_SHARE:
        moves = [h for h in (homography(quads[0], q) for q in [*quads[1:k:3], quads[k - 1]]) if h is not None]
        fo = Follow(grays[0], first, aspect, fps, avoid, moves)
        if fo.wall and np.abs(fo.q - quads[0]).max() > 1.0:
            other = [fo.q] + [fo.step(p, g) for p, g in zip(grays, grays[1:])]
            if worst(other) > worst(quads) + 0.02:
                quads = other
    return {"n0": n0, "quads": quads}


def apply(src: str, out: str, words: list[dict], box_y: int, box: int, fps: int, flat_y: int,
          enc: list[str], size: tuple[int, int] = (1080, 1920), box_x: int = 0) -> dict:
    """Wörter auf Wände legen. ``words``: [{"a", "b", "png", "path"}] (Zeiten im Video, Bild des Worts, Bahn aus
    ``trace``; ohne Bahn wird sie hier gesucht). Ton wird unverändert übernommen. Rückgabe: wie viele an der Wand
    klebten und wie viele flach standen."""
    from PIL import Image

    w_out, h_out = size
    imgs = {i: Image.open(w["png"]).convert("RGBA") for i, w in enumerate(words)}
    paths = {i: w["path"] if w.get("path") else trace(src, w["a"], w["b"], word_aspect(imgs[i]), box_y, box, fps, box_x)
             for i, w in enumerate(words)}
    stats = {"wall": sum(p is not None for p in paths.values()), "flat": sum(p is None for p in paths.values())}
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           stdout=subprocess.PIPE)
    encp = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w_out}x{h_out}",
                             "-r", str(fps), "-i", "-", "-i", src, "-map", "0:v", "-map", "1:a", "-c:a", "copy",
                             *enc, out], stdin=subprocess.PIPE)
    n_frame, row, clip = 0, w_out * 3, (box_x, box_y, box_x + box, box_y + box)
    try:
        while True:
            raw = dec.stdout.read(row * h_out)
            if len(raw) < row * h_out:
                break
            t, frame = n_frame / fps, None
            for i, w in enumerate(words):
                if not (w["a"] <= t + 1e-6 < w["b"]):
                    continue
                if frame is None:
                    frame = Image.fromarray(np.frombuffer(raw, np.uint8).reshape(h_out, w_out, 3)).convert("RGBA")
                k = min(1.0, max(t - w["a"], 0.0) / 0.08)  # kurzes Einblenden
                p = paths[i]
                if p is None:  # keine Wand: nur bis zum nächsten Wort (nicht über die Textspur)
                    if t >= w.get("own", w["b"]):
                        continue
                    sc = min(0.7, w_out * 0.6 / imgs[i].width)
                    small = imgs[i].resize((int(imgs[i].width * sc), int(imgs[i].height * sc)), Image.BICUBIC)
                    frame.alpha_composite(small, ((w_out - small.width) // 2, flat_y - small.height // 2))
                    continue
                q = p["quads"][min(max(n_frame - p["n0"], 0), len(p["quads"]) - 1)]
                c = q.mean(axis=0)
                qf = ((q - c) * (0.85 + 0.15 * k) + c) * SCALE + [box_x, box_y]
                if w["b"] > w.get("own", w["b"]):  # stehen geblieben, während der Text weiterläuft: weich ausblenden
                    k = min(k, max((w["b"] - t) / 0.1, 0.0))
                _warp(imgs[i], full_quad(imgs[i], qf.astype(np.float32)), frame, k, clip)
            encp.stdin.write(raw if frame is None else np.asarray(frame.convert("RGB")).tobytes())
            n_frame += 1
    finally:
        encp.stdin.close()
        encp.wait()
        dec.stdout.close()
        dec.wait()
    if encp.returncode:
        raise RuntimeError("Wand-Text: Kodieren fehlgeschlagen")
    return stats


def available() -> bool:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


__all__ = ["apply", "place", "track", "ransac_h", "homography", "edge_slopes", "corners", "available", "Path"]


# --- Wand als Fläche (Nutzer: Wörter sollen wie im Vorbild "TALK" groß im richtigen Winkel auf einer Wand stehen) ---
CELL = 9            # Zellgröße in Pixeln der kleinen Auflösung (270 px Spielbild -> 30 x 30 Zellen)
COLOR_TOL = 28.0    # Farbabstand, bis zu dem benachbarte Zellen zur selben Fläche gehören
MIN_WALL_CELLS = 18
CALM_PCT = 75        # Zellen mit weniger Kanten als dieser Anteil aller Zellen gelten als ruhig (Wandfläche)
HORIZON = 0.5       # Höhe des Horizonts im Spielbild (Blick meist waagrecht): dort laufen Wandkanten zusammen
PERSP_MAX = 2.2     # eine Seite des Worts höchstens so viel höher als die andere


def wall_regions(rgb: np.ndarray, g: np.ndarray) -> list[dict]:
    """Glatte, einfarbige Flächen im Spielbild (Wände). Raster aus Zellen: ruhige Zellen (wenig Kanten) mit ähnlicher
    Farbe werden verbunden. Ausgeschlossen: Bildmitte (Fadenkreuz), Himmel (hell-blau am oberen Rand), Boden (ganz
    unter dem Horizont), unteres rechtes Viertel (Waffe), oberer Rand (Killfeed)."""
    size = g.shape[0]
    n = size // CELL
    gy, gx = np.gradient(g)
    mag = np.hypot(gx, gy)[: n * CELL, : n * CELL].reshape(n, CELL, n, CELL).mean(axis=(1, 3))
    col = rgb[: n * CELL, : n * CELL].astype(np.float32).reshape(n, CELL, n, CELL, 3).mean(axis=(1, 3))
    calm = mag <= max(np.percentile(mag, CALM_PCT), 3.0)
    yy, xx = np.mgrid[0:n, 0:n]
    fx, fy = (xx + 0.5) / n, (yy + 0.5) / n
    blocked = ((np.abs(fx - 0.5) < 0.12) & (np.abs(fy - 0.5) < 0.16)) | (fy < 0.08) | ((fx > 0.55) & (fy > 0.62))
    calm &= ~blocked
    lab = -np.ones((n, n), int)
    regs = []
    for sy in range(n):
        for sx in range(n):
            if not calm[sy, sx] or lab[sy, sx] >= 0:
                continue
            k = len(regs)
            stack, cells = [(sy, sx)], []
            lab[sy, sx] = k
            ref = col[sy, sx].copy()
            while stack:
                y, x = stack.pop()
                cells.append((y, x))
                for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    v, u = y + dy, x + dx
                    if 0 <= v < n and 0 <= u < n and calm[v, u] and lab[v, u] < 0 and \
                            np.abs(col[v, u] - ref).max() <= COLOR_TOL and np.abs(col[v, u] - col[y, x]).max() <= COLOR_TOL * 0.6:
                        lab[v, u] = k
                        stack.append((v, u))
            c = np.array(cells)
            mean = col[c[:, 0], c[:, 1]].mean(axis=0)
            regs.append({"cells": c, "color": mean, "k": k})
    out = []
    for r in regs:
        c = r["cells"]
        if len(c) < MIN_WALL_CELLS:
            continue
        ys = (c[:, 0] + 0.5) / n
        rr, gg, bb = r["color"]
        lum = 0.299 * rr + 0.587 * gg + 0.114 * bb
        # Himmel: hell und bläulich, oder sehr hell und oben am Rand (der oberste Rand ist gesperrt, daher Zeile 1)
        if (bb > rr + 25 and lum > 140) or (c[:, 0].min() <= 1 and lum > 200):
            continue
        if ys.min() > HORIZON + 0.08:  # nur Boden
            continue
        if ys.max() < HORIZON - 0.25 and c[:, 0].min() <= 1:  # nur Himmel / Decke ganz oben
            continue
        r["mask"] = lab == r["k"]
        out.append(r)
    return out


def _fit_line(x: np.ndarray, y: np.ndarray) -> tuple[float, float] | None:
    """Gerade y = a*x + b, robust (zweimal ohne die schlechtesten 25 %)."""
    if len(x) < 4:
        return None
    keep = np.ones(len(x), bool)
    for _ in range(2):
        a, b = np.polyfit(x[keep], y[keep], 1)
        err = np.abs(y - (a * x + b))
        keep = err <= max(np.percentile(err, 75), 1.0)
        if keep.sum() < 4:
            break
    return float(a), float(b)


AVOID_COST = 0.5  # ein Platz unter der Textzeile oder am Fadenkreuz zählt nur so viel seiner Fläche


def wall_quad(reg: dict, size: int, aspect: float, avoid: list | None = None,
              moves: list | None = None) -> tuple[np.ndarray, float] | None:
    """Wort-Viereck in einer Fläche: Ober- und Unterkante der Fläche je Spalte messen, als Geraden anpassen. Beide
    Geraden laufen zum selben Fluchtpunkt auf dem Horizont; das Wort liegt zwischen ihnen und hat deren Neigung.
    ``avoid``: Rechtecke (x0, y0, x1, y1), die möglichst frei bleiben (Textzeile, Fadenkreuz): dort muss das Wort
    weg, sobald der Text weiterläuft. ``moves``: Bewegung der Wand in den nächsten Bildern; Plätze, an denen das Wort
    dabei aus dem Bild läuft, nur wenn es keinen anderen gibt. Rückgabe: Viereck (links oben, rechts oben, rechts unten, links unten) und
    Fläche des Worts (mit Abzug)."""
    m = reg["mask"]
    n = m.shape[0]
    cols = [u for u in range(n) if m[:, u].any()]
    if len(cols) < 4:
        return None
    xs, tops, bots = [], [], []
    for u in cols:
        rows = np.where(m[:, u])[0]
        # längstes zusammenhängendes Stück in dieser Spalte
        br = np.split(rows, np.where(np.diff(rows) > 1)[0] + 1)
        seg = max(br, key=len)
        if len(seg) < 2:
            continue
        xs.append((u + 0.5) * CELL)
        tops.append(seg[0] * CELL)
        bots.append((seg[-1] + 1) * CELL)
    xs, tops, bots = map(np.asarray, (xs, tops, bots))
    if len(xs) < 4:
        return None
    hz = size * HORIZON
    ft, fb = _fit_line(xs, tops), _fit_line(xs, bots)
    if ft is None or fb is None:
        return None
    # Kante am Bildrand oder an der gesperrten Mitte ist keine echte Wandkante: dann die andere Kante nehmen und den
    # Fluchtpunkt auf den Horizont legen
    top_real = np.median(tops) > CELL * 1.5
    bot_real = np.median(bots) < size - CELL * 1.5
    def through_vp(line, x_ref):
        a, b = line
        if abs(a) < 1e-3:
            return None
        vx = (hz - b) / a  # Schnittpunkt mit dem Horizont
        return vx
    vx = None
    if top_real and bot_real:
        at, bt_ = ft
        ab, bb_ = fb
        vy = None
        if abs(at - ab) > 1e-4:
            vx = (bb_ - bt_) / (at - ab)
            vy = at * vx + bt_
        # Waagrechte Wandkanten laufen auf den Horizont zu. Liegt der Schnittpunkt weit davon weg, ist eine der
        # Kanten keine Wandkante (z. B. zackiger Dachrand): dann nur die gleichmäßigere Kante nehmen.
        if vy is not None and abs(vy - hz) > size * 0.3:
            rt = np.median(np.abs(tops - (at * xs + bt_)))
            rb = np.median(np.abs(bots - (ab * xs + bb_)))
            if rt <= rb:
                bot_real = False
            else:
                top_real = False
            line = ft if top_real else fb
            vx = through_vp(line, xs.mean())
    else:
        line = ft if top_real else (fb if bot_real else None)
        if line is not None:
            vx = through_vp(line, xs.mean())
        elif reg.get("vx") is not None:  # weder Ober- noch Unterkante im Bild: Fluchtpunkt aus der Tiefenkarte
            vx = reg["vx"]
    x0, x1 = max(xs.min() - CELL / 2, size * 0.05), min(xs.max() + CELL / 2, size * 0.95)  # Rand fürs Leuchten
    if x1 - x0 < size * 0.15:
        return None

    def tb(x):  # Ober- und Unterkante der Fläche bei x (bezogen auf den Fluchtpunkt)
        t, b = ft[0] * x + ft[1], fb[0] * x + fb[1]
        if vx is not None and not (top_real and bot_real):
            # beide Kanten durch (vx, hz): Steigung je Kante aus ihrer mittleren Höhe
            xm = xs.mean()
            tm, bm = np.median(tops), np.median(bots)
            if abs(xm - vx) > 1:
                t = hz + (tm - hz) * (x - vx) / (xm - vx)
                b = hz + (bm - hz) * (x - vx) / (xm - vx)
        return t, b
    # Wort-Breite und Lage: so breit wie möglich bei passender Höhe (Wort füllt die Wand wie im Vorbild)
    best = None
    for frac in (0.95, 0.85, 0.75, 0.65, 0.55, 0.45):
        # höchstens 55 % der Bildbreite: ferne Häuserfronten verschmelzen sonst zu einer Riesenfläche
        w = min((x1 - x0) * frac, size * 0.55)
        for pos in (0.5, 0.3, 0.7, 0.15, 0.85):
            xl = x0 + (x1 - x0 - w) * pos
            xr = xl + w
            tl, bl = tb(xl)
            tr, br_ = tb(xr)
            hl, hr = bl - tl, br_ - tr
            if hl <= 4 or hr <= 4:
                continue
            ratio = max(hl, hr) / min(hl, hr)
            if ratio > PERSP_MAX:
                continue
            # Höhe des Worts aus dem Seitenverhältnis (in der Mitte gemessen), höchstens 80 % der Wandhöhe
            hm = (hl + hr) / 2
            hw = min(w / aspect, hm * 0.8)
            if hw < size * 0.07:
                continue
            f = hw / hm
            # senkrecht mittig auf der Wand, sonst höher oder tiefer; Mitte des Worts nicht unter 64 % der Bildhöhe
            for f0 in ((1 - f) / 2, *((0.8 * (1 - f), 0.2 * (1 - f)) if avoid else ())):
                q = np.array([[xl, tl + f0 * hl], [xr, tr + f0 * hr], [xr, tr + (f0 + f) * hr],
                              [xl, tl + (f0 + f) * hl]], np.float32)
                # zu steil wirkt falsch (gesehen an zackigen Kanten): mittlere Neigung höchstens MAX_SLOPE
                if abs(((q[1, 1] - q[0, 1]) + (q[2, 1] - q[3, 1])) / 2 / w) > MAX_SLOPE:
                    continue
                # Breite passt nur, wenn das Wort nicht schmaler gedrückt würde als es ist
                if w > hw * aspect * 1.35:
                    continue
                if q[:, 1].mean() > size * 0.66 or q[:, 1].min() < size * 0.06:
                    continue
                area = float(w * hw)
                (qx0, qy0), (qx1, qy1) = q.min(axis=0), q.max(axis=0)
                if any(qx0 < x1_ and x0_ < qx1 and qy0 < y1_ and y0_ < qy1 for x0_, y0_, x1_, y1_ in avoid or ()):
                    area *= AVOID_COST
                if best is not None and area <= best[1]:
                    continue
                if moves:
                    share = seen_worst(q, moves, size)
                    if share < FULL_SHARE:
                        area *= EDGE_COST * max(share, 0.01)
                        if best is not None and area <= best[1]:
                            continue
                # Viereck muss in der Fläche liegen (mind. 85 % der Zellen unter dem Wort gehören dazu)
                yy, xx = np.mgrid[0:n, 0:n]
                cx, cy = (xx + 0.5) * CELL, (yy + 0.5) * CELL
                inside = _in_quad(q, cx, cy)
                if inside.sum() < 3 or m[inside].mean() < 0.85:
                    continue
                best = (q, area)
        if best is not None and not avoid and not moves:
            break
    return best


def _in_quad(q: np.ndarray, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Liegen die Punkte im (konvexen) Viereck?"""
    s = None
    for i in range(4):
        (ax, ay), (bx, by) = q[i], q[(i + 1) % 4]
        c = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
        s = (c >= 0) if s is None else (s & (c >= 0))
    return s


# Punkte für die Verfolgung: nur solche, die sich mit der Wand bewegen. Nutzer-Clip 2026-12-16 ("you see"): die
# stärksten Ecken lagen auf Türrahmen, Raum hinter der Tür, Bodenkante und Rauch; läuft der Spieler, bewegen sich
# diese Flächen anders als die Wand (Parallaxe), die Abbildung passte nicht mehr und das Wort fror nach 0,2 s am
# Bildschirm fest. Testbank (künstliche Wörter, Deckung der Wandstruktur unter dem Wort, Korrelation): ohne Filter
# und alte Verfolgung im Mittel deutlich schlechter, siehe STATUS.
TOP_BAND = 30      # oberer Rand (1/4-Auflösung): dort liegt der eingeblendete Killfeed (fest am Bildschirm)
PLANE_TOL = 0.04   # Abstand der Disparität eines Punkts zur Ebene der Wand (wie das Zusammenfassen in depth_regions)


def on_plane(d: np.ndarray, reg: dict, pts: np.ndarray) -> np.ndarray:
    """Liegen die Punkte in der Ebene der Wandfläche ``reg``? Disparität einer senkrechten Wand ist linear in x
    (siehe depth_regions); Punkte davor (Waffe, Boden vorne) oder dahinter (Durchgang, Himmel) fallen raus."""
    ys, xs = np.nonzero(np.repeat(np.repeat(reg["mask"], CELL, 0), CELL, 1))
    if len(xs) < 2:
        return np.ones(len(pts), bool)
    a, b = np.polyfit(xs.astype(np.float64), d[ys, xs].astype(np.float64), 1)
    xi = np.clip(pts[:, 0].astype(int), 0, d.shape[1] - 1)
    yi = np.clip(pts[:, 1].astype(int), 0, d.shape[0] - 1)
    return np.abs(d[yi, xi] - (a * xi + b)) < PLANE_TOL


def place_on_wall(g: np.ndarray, rgb: np.ndarray, aspect: float, full: np.ndarray | None = None,
                  avoid: list | None = None, moves: list | None = None) -> dict | None:
    """Größte passende Wandfläche suchen und das Wort darauf legen; Punkte rundherum für die Verfolgung.
    ``full``: Spielbild in voller Auflösung; damit werden Wände über die Tiefenkarte gefunden (sonst über Farbe)."""
    size = g.shape[0]
    cands = []
    d = depth_map(full, size) if full is not None else None
    regs = depth_regions(d, rgb) if d is not None else wall_regions(rgb, g)
    for reg in regs:
        r = wall_quad(reg, size, aspect, avoid, moves)
        if r is not None:
            cands.append((r[1], r[0], reg))
    if not cands:
        return None
    _, quad, reg = max(cands, key=lambda c: c[0])
    pad = (quad[:, 0].max() - quad[:, 0].min()) * 0.6
    x0, x1 = int(max(quad[:, 0].min() - pad, 0)), int(min(quad[:, 0].max() + pad, size))
    y0, y1 = int(max(quad[:, 1].min() - pad, 0)), int(min(quad[:, 1].max() + pad, size))
    pts = corners(g, (x0, y0, x1, y1), n=200)
    pts = pts[pts[:, 1] >= TOP_BAND] if len(pts) else pts
    if d is not None and len(pts):
        pts = pts[on_plane(d, reg, pts)]
    pts = pts[:60]
    if len(pts) < MIN_POINTS:
        return None
    return {"quad": quad, "pts": pts, "side": "wall"}


# --- Wände über eine Tiefenkarte (Depth Anything V2 Small, Apache-2.0, als ONNX über onnxruntime) ---
# Die Tiefe zeigt jede Wand als Ebene, auch Steinmauern und Kisten, unabhängig von Farbe und Muster. Für eine
# senkrechte Wand ändert sich die Disparität (1/Tiefe) nur nach links/rechts, nicht nach oben/unten; der Boden ändert
# sich nach unten. Gemessen an Nutzer-Clips: Wand-Zellen Steigung oben/unten ≈ 0, Boden 0,008-0,012 je Pixel.
DEPTH_URL = ("https://github.com/fabio-sim/Depth-Anything-ONNX/releases/download/v2.0.0/"
             "depth_anything_v2_vits.onnx")
DEPTH_SHA256 = "d2b11a11c1d4a12b47608fa65a17ee9a4c605b55ee1730c8e3b526304f2562be"
DEPTH_FILE = Path(__file__).resolve().parent.parent / "data" / "models" / "depth_anything_v2_vits.onnx"
DEPTH_NOTE = ""  # warum die Tiefe nicht verfügbar ist (Anzeige)
_DEPTH: dict = {}


def _depth_session():
    """ONNX-Sitzung laden; das Modell (~100 MB) beim ersten Mal herunterladen und prüfen. None ohne onnxruntime."""
    global DEPTH_NOTE
    if "s" in _DEPTH:
        return _DEPTH["s"]
    _DEPTH["s"] = None
    try:
        import onnxruntime as ort
    except ImportError:
        DEPTH_NOTE = "onnxruntime nicht installiert: Wände nur über Farbe gesucht"
        return None
    try:
        if not DEPTH_FILE.exists():
            import hashlib
            import urllib.request

            DEPTH_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = DEPTH_FILE.with_suffix(".part")
            urllib.request.urlretrieve(DEPTH_URL, tmp)
            if hashlib.sha256(tmp.read_bytes()).hexdigest() != DEPTH_SHA256:
                tmp.unlink()
                DEPTH_NOTE = "Tiefenmodell: Prüfsumme falsch, nicht verwendet"
                return None
            tmp.rename(DEPTH_FILE)
        so = ort.SessionOptions()
        so.log_severity_level = 3
        _DEPTH["s"] = ort.InferenceSession(str(DEPTH_FILE), so, providers=["CPUExecutionProvider"])
    except Exception as e:  # noqa: BLE001 - ohne Tiefe weiter mit der Farb-Suche
        DEPTH_NOTE = f"Tiefenmodell nicht verfügbar: {str(e)[:120]}"
        return None
    return _DEPTH["s"]


def depth_map(rgb: np.ndarray, size: int) -> np.ndarray | None:
    """Disparität (nah = groß) des Spielbilds, ``size`` x ``size``, robust auf 0..1 normiert (Himmel ≈ 0).
    Waffe unten rechts wird bei der Normierung nicht mitgezählt."""
    from PIL import Image

    s = _depth_session()
    if s is None:
        return None
    im = Image.fromarray(np.ascontiguousarray(rgb)).convert("RGB").resize((518, 518), Image.BICUBIC)
    x = (np.asarray(im, np.float32) / 255.0 - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    d = s.run(None, {s.get_inputs()[0].name: x.transpose(2, 0, 1)[None].astype(np.float32)})[0]
    d = np.asarray(Image.fromarray(np.squeeze(d).astype(np.float32)).resize((size, size), Image.BILINEAR))
    ref = d[:, : int(size * 0.55)]
    lo, hi = np.percentile(ref, 2), np.percentile(ref, 90)
    return np.clip((d - lo) / max(hi - lo, 1e-6), 0, 1.5).astype(np.float32)


def depth_regions(d: np.ndarray, rgb: np.ndarray | None = None) -> list[dict]:
    """Senkrechte ebene Flächen aus der Tiefenkarte: je Zelle eine Ebene anpassen (Steigung links/rechts, oben/unten),
    Zellen ohne Steigung nach oben/unten verbinden, wenn Steigung und Tiefe zusammenpassen."""
    size = d.shape[0]
    n = size // CELL
    yy, xx = np.mgrid[0:CELL, 0:CELL].astype(np.float32)
    A = np.stack([xx.ravel(), yy.ravel(), np.ones(CELL * CELL, np.float32)], 1)
    pinv = np.linalg.pinv(A)
    blocks = d[: n * CELL, : n * CELL].reshape(n, CELL, n, CELL).transpose(0, 2, 1, 3).reshape(n, n, CELL * CELL)
    p = blocks @ pinv.T  # (n, n, 3): gx, gy, c
    gx, gy = p[..., 0], p[..., 1]
    fit = p @ A.T
    res = np.sqrt(((fit - blocks) ** 2).mean(axis=2))
    mean = blocks.mean(axis=2)
    vy, vx_ = np.mgrid[0:n, 0:n]
    fx, fy = (vx_ + 0.5) / n, (vy + 0.5) / n
    blocked = ((np.abs(fx - 0.5) < 0.12) & (np.abs(fy - 0.5) < 0.16)) | (fy < 0.08) | ((fx > 0.55) & (fy > 0.62))
    wall = (res < 0.02) & (mean > 0.06) & (np.abs(gy) < 0.0025) & (np.abs(gy) < 0.5 * np.abs(gx) + 0.0015) & ~blocked
    if rgb is not None:  # Himmel (hell-bläulich) nie als Wand, auch wenn das Modell ihn nah schätzt
        col = rgb[: n * CELL, : n * CELL].astype(np.float32).reshape(n, CELL, n, CELL, 3).mean(axis=(1, 3))
        lum = col @ np.array([0.299, 0.587, 0.114], np.float32)
        wall &= ~((col[..., 2] > col[..., 0] + 25) & (lum > 140))
    lab = -np.ones((n, n), int)
    out = []
    for sy in range(n):
        for sx in range(n):
            if not wall[sy, sx] or lab[sy, sx] >= 0:
                continue
            k = len(out)
            stack, cells = [(sy, sx)], []
            lab[sy, sx] = k
            while stack:
                y, x = stack.pop()
                cells.append((y, x))
                for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    v, u = y + dy, x + dx
                    if not (0 <= v < n and 0 <= u < n) or not wall[v, u] or lab[v, u] >= 0:
                        continue
                    g = (gx[y, x] + gx[v, u]) / 2
                    expect = mean[y, x] + g * CELL * dx
                    if abs(gx[v, u] - gx[y, x]) < 0.004 and abs(mean[v, u] - expect) < 0.04:
                        lab[v, u] = k
                        stack.append((v, u))
            c = np.array(cells)
            if len(c) < MIN_WALL_CELLS:
                out.append(None)
                continue
            # Fluchtpunkt aus der Tiefe: Disparität einer senkrechten Wand fällt linear zum Fluchtpunkt hin auf 0
            xs = (c[:, 1] + 0.5) * CELL
            ms = mean[c[:, 0], c[:, 1]]
            vxp = None
            if np.ptp(xs) > CELL * 2:
                a_, b_ = np.polyfit(xs, ms, 1)
                if abs(a_) > 5e-4:
                    vxp = float(-b_ / a_)
            out.append({"cells": c, "mask": lab == k, "vx": vxp, "k": k})
    return [r for r in out if r is not None]


# Waffe vor dem Text (Vorbild: Messer schwingt vor dem Wort durch). Die Waffe in der Hand ist im Bild das nächste
# Objekt: in der Tiefenkarte ganz vorn, scharf abgesetzt gegen alles daneben, und hängt immer am unteren Bildrand.
VIEW_NEAR = 0.78   # so nah mindestens (0 = fernster, 1 = nächster Bildpunkt, robust normiert)
VIEW_STEP = 0.25   # so viel näher als der Rest derselben Bildzeile (Boden und Wände steigen sanft an)
VIEW_BOTTOM = 0.06  # Waffe reicht bis in die unteren 6 % des Bilds


def depth_raw(rgb: np.ndarray) -> np.ndarray | None:
    """Disparität 518 x 518 (Modellauflösung) des ganzen Bilds, robust auf 0..1 normiert (nah = 1). None ohne
    Tiefenmodell."""
    from PIL import Image

    s = _depth_session()
    if s is None:
        return None
    im = Image.fromarray(np.ascontiguousarray(rgb)).convert("RGB")
    if im.size != (518, 518):
        im = im.resize((518, 518), Image.BICUBIC)
    x = (np.asarray(im, np.float32) / 255.0 - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    d = np.squeeze(s.run(None, {s.get_inputs()[0].name: x.transpose(2, 0, 1)[None].astype(np.float32)})[0])
    lo, hi = np.percentile(d, 2), np.percentile(d, 99.7)
    return np.clip((d - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)


def _reach_bottom(m: np.ndarray, rows: int) -> np.ndarray:
    """Teile der Maske, die zusammenhängend (4er-Nachbarschaft) bis in die unteren ``rows`` Zeilen reichen."""
    seed = np.zeros_like(m)
    seed[-rows:] = m[-rows:]
    for _ in range(4 * max(m.shape)):
        g = seed.copy()
        g[1:] |= seed[:-1]
        g[:-1] |= seed[1:]
        g[:, 1:] |= seed[:, :-1]
        g[:, :-1] |= seed[:, 1:]
        g &= m
        if np.array_equal(g, seed):
            break
        seed = g
    return seed


def viewmodel_mask(d: np.ndarray, r0: int = 0, r1: int | None = None) -> np.ndarray:
    """Weiche Maske (0..1) der Waffe/Hände in den Zeilen r0..r1 der Tiefenkarte ``d`` (0..1, nah = 1): sehr nah,
    deutlich näher als der Rest der Zeile und am unteren Bildrand hängend (Boden ist zwar unten nah, steigt aber
    sanft an und liegt unter dem Text; nahe Wände füllen die Zeile und fallen über den Zeilen-Median raus)."""
    r1 = d.shape[0] if r1 is None else r1
    k = 4  # Zusammenhang auf einem Viertel der Auflösung prüfen (schnell genug)
    small = d[::k, ::k] > VIEW_NEAR - 0.04
    rows = max(1, int(small.shape[0] * VIEW_BOTTOM))
    comp = _reach_bottom(small, rows)
    # Nahes, das vom oberen Bildrand bis in den Textbereich reicht, ist eine Wand oder Kante, keine Waffe (Waffe und
    # Hände hängen nur von unten ins Bild). Nutzer-Clip 2026-12-15: Wand links von oben bis unten galt als Waffe, das
    # "I'" von "I'M COMING" stand dahinter und fehlte. Nur bis zum Ende des Textbereichs suchen, sonst läuft die Suche
    # über den nahen Boden unten in die Waffe.
    upto = min(small.shape[0], -(-r1 // k) + 1)
    top = _reach_bottom(small[:upto][::-1], rows)[::-1] if upto > rows else None
    if top is not None:
        comp[:upto] &= ~top
    grow = comp.copy()  # eine Zelle Rand dazu, sonst schneidet das grobe Raster feine Klingenkanten ab
    grow[1:] |= comp[:-1]
    grow[:-1] |= comp[1:]
    grow[:, 1:] |= comp[:, :-1]
    grow[:, :-1] |= comp[:, 1:]
    if top is not None:  # der Rand darf nicht zurück auf die Wand wachsen
        grow[:upto] &= ~top
    comp = np.repeat(np.repeat(grow, k, 0), k, 1)[: d.shape[0], : d.shape[1]]
    band = d[r0:r1]
    med = np.median(band, axis=1, keepdims=True)
    soft = np.clip((band - VIEW_NEAR) / 0.06, 0, 1) * np.clip((band - med - VIEW_STEP + 0.05) / 0.1, 0, 1)
    return (soft * comp[r0:r1]).astype(np.float32)
