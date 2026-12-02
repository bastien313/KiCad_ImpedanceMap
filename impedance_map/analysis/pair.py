"""Symétrie d'une paire différentielle : longueurs P / N, skew intra-paire et où il s'accumule.

Le skew (écart de temps de propagation entre P et N) convertit une partie du signal différentiel en
mode commun : l'œil se ferme et le rayonnement (CEM) augmente. C'est, avec Zdiff et les
discontinuités, le point principal d'une paire.

  * longueurs : chemins principaux (le plus long) de P et de N, dans le plan (fûts de vias non comptés) ;
  * délai : Δt = ΔL · √εeff / c, εeff = médiane de εeff en mode impair sur les points calculés
    (3,0 à défaut) ;
  * écart cumulé ΔL(s) = s_P − s_N(s), s_N = abscisse sur le brin N du point en face de s (projection) :
    il montre les virages et détours qui créent le déséquilibre, donc où le compenser (au plus près
    de la cause, idéalement). La projection n'a de sens que là où les deux brins cheminent côte à
    côte : ΔL est MESURÉ aux points où P et N sont PARALLÈLES (≤ 5°) et à l'écartement typique de la
    paire (0,5 à 1,5 × la distance médiane). Ailleurs (éventail d'entrée de pad, via, coin, serpentin,
    composant traversé) il est INTERPOLÉ entre les points mesurés voisins, avec deux ancres : (0, 0)
    au départ et (L_P, écart total) à l'arrivée. La courbe monte donc progressivement dans un virage
    ou un serpentin et finit exactement sur l'écart total (plus de pics de projection).
  * conversion de mode due au seul skew (signal.py) : |Scd21| ≈ |sin(π f Δt)| à la fréquence clé.
  * analyse combinée (chaîne à travers des composants) : avec le modèle « transparent », la longueur
    pad à pad des composants traversés est retirée des longueurs et des abscisses ; avec « line » elle
    compte (ligne adaptée). Elle est donnée à part dans les deux cas.
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
from shapely.geometry import LineString, Point

from ..extraction.chains import component_intervals, excluded_before
from .discontinuities import main_path_id

C_LIGHT = 299_792_458.0


PARALLEL_MAX_DEG = 5.0          # P et N considérés côte à côte sous cet angle


def _tangent_at(line: LineString, s: float, h: float = 2e-5):
    """Direction unitaire de `line` à l'abscisse s (différence centrée sur ±h, bornée aux extrémités)."""
    a = line.interpolate(max(0.0, s - h))
    b = line.interpolate(min(line.length, s + h))
    dx, dy = b.x - a.x, b.y - a.y
    n = math.hypot(dx, dy)
    return (dx / n, dy / n) if n > 0 else None


def _line(path) -> Optional[LineString]:
    pts, _, _ = path.polyline()
    return LineString(pts) if len(pts) > 1 else None


def pair_symmetry(target, p_paths, n_paths, samples) -> Optional[dict]:
    if not p_paths or not n_paths:
        return None
    p_main = next(p for p in p_paths if p.path_id == main_path_id(p_paths))
    n_main = next(p for p in n_paths if p.path_id == main_path_id(n_paths))
    chain = getattr(target, "chain", None) or {}
    transparent = chain.get("model") == "transparent"
    iv_p, iv_n = component_intervals(p_main), component_intervals(n_main)
    cp, cn = sum(b - a for a, b, _ in iv_p), sum(b - a for a, b, _ in iv_n)
    lp, ln = p_main.length, n_main.length
    if transparent:                     # composants « transparents » : entrée et sortie confondues
        lp, ln = lp - cp, ln - cn
    eps = [s.result["eps_eff_odd"] for s in samples
           if s.valid and s.result and math.isfinite(s.result.get("eps_eff_odd", float("nan")))]
    e = float(np.median(eps)) if eps else 3.0
    dl = lp - ln
    out = {"p_net": target.nets[0], "n_net": target.nets[1], "len_p_mm": lp * 1e3, "len_n_mm": ln * 1e3,
           "delta_mm": dl * 1e3, "eps_eff": e, "skew_ps": dl * math.sqrt(e) / C_LIGHT * 1e12,
           "layers_p": sorted({x.seg.layer for x in p_main.elems if not x.seg.component}),
           "layers_n": sorted({x.seg.layer for x in n_main.elems if not x.seg.component}),
           "curve_s_mm": [], "curve_delta_mm": []}
    if iv_p or iv_n:
        out["components"] = {"model": chain.get("model", "line"), "len_p_mm": cp * 1e3, "len_n_mm": cn * 1e3,
                             "refs_p": [r for _, _, r in iv_p], "refs_n": [r for _, _, r in iv_n],
                             "counted": not transparent}
    nl = _line(n_main)
    if nl is None:
        return out
    pts = sorted([s for s in samples if s.path_id == p_main.path_id and s.net == target.nets[0]
                  and math.isfinite(s.nx)], key=lambda s: s.s)
    # sens de parcours du brin N par rapport au brin P (les chemins sont construits indépendamment)
    pp, _, _ = p_main.polyline()
    npl, _, _ = n_main.polyline()
    straight = math.dist(pp[0], npl[0]) + math.dist(pp[-1], npl[-1])
    crossed = math.dist(pp[0], npl[-1]) + math.dist(pp[-1], npl[0])
    flip = crossed < straight
    Ln_geom = nl.length
    if flip:
        iv_n = [(Ln_geom - b, Ln_geom - a, r) for a, b, r in iv_n][::-1]

    # 1) points MESURÉS : là où les brins cheminent côte à côte (parallèles, écartement typique) ; ailleurs
    #    (éventail d'entrée de pad, via, coin, serpentin, composant) le point « en face » n'a pas de sens et
    #    la projection créait des pics artificiels.
    dist = [math.hypot(s.x - s.nx, s.y - s.ny) for s in pts]
    ref = [d for d, s in zip(dist, pts) if s.valid]
    d_ref = float(np.median(ref)) if ref else float(np.median(dist)) if dist else 0.0
    sin_max = math.sin(math.radians(PARALLEL_MAX_DEG))
    anchors = []                                     # (s_P géométrique, ΔL)
    for s, d in zip(pts, dist):
        if not (0.5 * d_ref - 1e-6 <= d <= 1.5 * d_ref + 1e-6):
            continue
        sn = nl.project(Point(s.nx, s.ny))
        tn = _tangent_at(nl, sn)
        if tn is None or abs(s.tx * tn[1] - s.ty * tn[0]) > sin_max:
            continue
        if flip:
            sn = Ln_geom - sn
        sp_, sn_ = s.s, sn
        if transparent:
            sp_, sn_ = sp_ - excluded_before(iv_p, sp_), sn_ - excluded_before(iv_n, sn_)
        anchors.append((s.s, sp_ - sn_))
    # 2) courbe complète : départ (0, 0) et arrivée (L_P, écart total) + points mesurés ; entre deux points
    #    mesurés l'écart est INTERPOLÉ linéairement : il monte progressivement dans un virage, un serpentin
    #    ou un éventail, au lieu d'un saut (la valeur exacte n'existe qu'aux points mesurés).
    Lp_geom = p_main.length
    xs = np.array([0.0] + [a for a, _ in anchors] + [Lp_geom])
    ys = np.array([0.0] + [b for _, b in anchors] + [dl])
    grid = sorted({0.0, Lp_geom} | {s.s for s in pts if 0.0 <= s.s <= Lp_geom})
    measured = {round(a, 12) for a, _ in anchors}
    curve = np.interp(grid, xs, ys)
    out["curve_s_mm"] = [g * 1e3 for g in grid]
    out["curve_delta_mm"] = [float(v) * 1e3 for v in curve]
    out["curve_measured"] = [round(g, 12) in measured for g in grid]
    if anchors:
        # part de l'écart créée hors de la partie couplée (extrémités : sorties de boîtier, connecteur)
        out["uncoupled_delta_mm"] = out["delta_mm"] - (anchors[-1][1] - anchors[0][1]) * 1e3
    # plus forte variation entre deux points mesurés consécutifs (où le déséquilibre se crée)
    if len(anchors) > 1:
        a = np.array(anchors)
        jumps = np.abs(np.diff(a[:, 1]))
        k = int(np.argmax(jumps))
        out["worst_step_mm"] = float(jumps[k] * 1e3)
        out["worst_step_at_mm"] = float(0.5 * (a[k, 0] + a[k + 1, 0]) * 1e3)
    return out
