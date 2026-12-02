"""Serpentin (tortillon) : les jambes voisines du même tracé ne sont pas du cuivre « fusionné ».
Cas remonté d'un board réel (paire CSI-2 en accordéon, jambes à 0,36 mm) : la jambe voisine était
fusionnée au signal comme un pad (≈ 57 Ω sur 1,5 mm, cinq fois) et la TDR montrait 20 % de réflexion."""

import pytest
from shapely.geometry import box

from impedance_map.analysis import AnalysisOptions, Engine
from impedance_map.extraction.board_model import BoardModel, Seg, ZoneObj
from impedance_map.extraction.targets import build_targets
from impedance_map.stackup import jlcpcb_stackup

MM = 1e-3
W = 0.2 * MM


def _serpentine_board(pitch=0.56 * MM, legs=4, leg=4 * MM):
    """Piste F.Cu sur plan In1 : entrée droite, serpentin de `legs` jambes horizontales espacées de
    `pitch` (centre à centre) reliées par des retours verticaux, sortie droite."""
    st = jlcpcb_stackup("JLC04161H-7628")
    x0, y0 = 5 * MM, 10 * MM
    pts = [(1 * MM, y0), (x0, y0)]
    for k in range(legs):
        x_end = x0 + leg if k % 2 == 0 else x0
        y = y0 + k * pitch
        pts.append((x_end, y))
        if k < legs - 1:
            pts.append((x_end, y + pitch))
    pts.append((pts[-1][0] + (4 * MM if legs % 2 == 0 else -4 * MM), pts[-1][1]))
    segs = [Seg(f"s{k}", "SIG", "F.Cu", W, pts[k], pts[k + 1]) for k in range(len(pts) - 1)]
    zones = [ZoneObj("g", "GND", "plan", ["In1.Cu"], {"In1.Cu": box(0, 0, 30 * MM, 30 * MM)})]
    return BoardModel("serp", st, st.copper_names, segs=segs, zones=zones)


@pytest.fixture(scope="module")
def run():
    bm = _serpentine_board()
    r = Engine(bm, bm.stackup, AnalysisOptions(workers=1, persist_cache=False)).run(
        build_targets(bm, nets=["SIG"], z_single=50))
    return r.targets[0]


def test_legs_are_computed_not_merged(run):
    # milieu des jambes intérieures : calculé (voisins au repos), jamais « cuivre du même net »
    mid = [s for s in run.samples if 6.5 * MM < s.x < 7.5 * MM]
    assert mid and all(s.status == "ok" for s in mid), [(s.x, s.status, s.reason) for s in mid]
    assert not any(s.reason.startswith("cuivre du même net") for s in mid)
    assert any("autre portion du même tracé" in w for w in run.warnings)


def test_leg_impedance_close_to_isolated_line(run):
    iso = [s.z for s in run.samples if s.status == "ok" and s.x < 4.5 * MM]       # entrée, ligne isolée
    legs = [s.z for s in run.samples if s.status == "ok" and 6.5 * MM < s.x < 7.5 * MM]
    z_iso = sum(iso) / len(iso)
    # la jambe voisine à 0 V abaisse un peu Z (couplage), sans commune mesure avec une fusion en pad
    for z in legs:
        assert 0.85 * z_iso < z <= z_iso + 0.5
