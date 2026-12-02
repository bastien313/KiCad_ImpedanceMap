"""Analyse combinée : paire qui traverse des condensateurs de liaison puis une self de mode commun
(cas d'une voie USB 3 SSTX : U ▸ C ▸ piste ▸ L ▸ connecteur), avec croisement de polarité dans la self.
Boards synthétiques, sans KiCad."""

import pytest
from shapely.geometry import Point, box

from impedance_map.analysis import AnalysisOptions, Engine
from impedance_map.analysis.signal import PRESETS, analyze_run
from impedance_map.extraction.board_model import BoardModel, PadObj, Seg, ZoneObj
from impedance_map.extraction.chains import (_across_pairs, combined_targets, find_chains, partner_name,
                                             polarity)
from impedance_map.stackup import jlcpcb_stackup

MM = 1e-3
W, GAP = 0.2 * MM, 0.15 * MM
PITCH = W + GAP


def _smd(ref, net, x, y, sx=0.5 * MM, sy=0.5 * MM, layer="F.Cu"):
    return PadObj(ref, net, (x, y), {layer: box(x - sx / 2, y - sy / 2, x + sx / 2, y + sy / 2)}, ref=ref, side="F")


def _chain_board():
    """Brin P : TXP_U (U1.1) ─C1─ TX_P ─L1(1→2)─ CONN_TXN (J1.1) ; brin N : TXN_U ─C2─ TX_N ─L1(4→3)─ CONN_TXP.
    Tout en F.Cu sur plan GND In1 ; condensateurs 1 mm pad à pad, self 2,7 mm pad à pad."""
    st = jlcpcb_stackup("JLC04161H-7628")
    yp, yn = 10 * MM, 10 * MM + PITCH
    segs, pads = [], []
    # tronçon 1 : U1 (x = 2) -> C1/C2 (entrée x = 6)
    for net, y in (("Net-(U1-TX+)", yp), ("Net-(U1-TX-)", yn)):
        segs.append(Seg(f"{net}a", net, "F.Cu", W, (2 * MM, y), (6 * MM, y)))
    pads += [_smd("U1.1", "Net-(U1-TX+)", 2 * MM, yp, 0.3 * MM, 0.2 * MM),
             _smd("U1.2", "Net-(U1-TX-)", 2 * MM, yn, 0.3 * MM, 0.2 * MM)]
    for k in range(3, 40):                                           # boîtier : beaucoup de pads (source)
        pads.append(_smd(f"U1.{k}", "", 1 * MM, (k - 3) * 0.4 * MM, 0.2 * MM, 0.2 * MM))
    # condensateurs C1 (P) et C2 (N), pads à x = 6 et 7 mm (0402 serré)
    pads += [_smd("C1.1", "Net-(U1-TX+)", 6 * MM, yp, 0.3 * MM, 0.25 * MM), _smd("C1.2", "TX_P", 7 * MM, yp, 0.3 * MM, 0.25 * MM),
             _smd("C2.1", "Net-(U1-TX-)", 6 * MM, yn, 0.3 * MM, 0.25 * MM), _smd("C2.2", "TX_N", 7 * MM, yn, 0.3 * MM, 0.25 * MM)]
    # tronçon 2 : C -> L1 (entrée x = 20)
    for net, y in (("TX_P", yp), ("TX_N", yn)):
        segs.append(Seg(f"{net}a", net, "F.Cu", W, (7 * MM, y), (20 * MM, y)))
    # self de mode commun : 1 (TX_P) en face de 2 (CONN_TXN), 4 (TX_N) en face de 3 (CONN_TXP)
    pads += [_smd("L1.1", "TX_P", 20 * MM, yp, 0.6 * MM, 0.3 * MM), _smd("L1.2", "CONN_TXN", 22.7 * MM, yp, 0.6 * MM, 0.3 * MM),
             _smd("L1.4", "TX_N", 20 * MM, yn, 0.6 * MM, 0.3 * MM), _smd("L1.3", "CONN_TXP", 22.7 * MM, yn, 0.6 * MM, 0.3 * MM)]
    # tronçon 3 : L1 -> connecteur J1 (x = 30)
    for net, y in (("CONN_TXN", yp), ("CONN_TXP", yn)):
        segs.append(Seg(f"{net}a", net, "F.Cu", W, (22.7 * MM, y), (30 * MM, y)))
    pads += [_smd("J1.1", "CONN_TXN", 30 * MM, yp, 0.3 * MM, 0.8 * MM), _smd("J1.2", "CONN_TXP", 30 * MM, yn, 0.3 * MM, 0.8 * MM)]
    for k in range(3, 9):
        pads.append(_smd(f"J1.{k}", "", 31 * MM, k * MM, 0.3 * MM, 0.8 * MM))
    zones = [ZoneObj("g", "GND", "plan", ["In1.Cu"], {"In1.Cu": box(0, 0, 40 * MM, 20 * MM)})]
    return BoardModel("chain", st, st.copper_names, segs=segs, pads=pads, zones=zones,
                      netclass_of={"TX_P": "USB3_90R", "TX_N": "USB3_90R"},
                      netclass_all={"TX_P": ["USB3_90R"], "TX_N": ["USB3_90R"]})


P_NETS = ["Net-(U1-TX+)", "TX_P", "CONN_TXN"]
N_NETS = ["Net-(U1-TX-)", "TX_N", "CONN_TXP"]


def test_polarity_names():
    assert polarity("Net-(U1-TX+)")[1] == "P" and polarity("CONN_TXN")[1] == "N"
    routed = {"Net-(U1-TX+)", "Net-(U1-TX-)", "CONN_TXN", "CONN_TXP"}
    assert partner_name("Net-(U1-TX+)", routed) == "Net-(U1-TX-)"
    assert partner_name("CONN_TXN", routed) == "CONN_TXP"


def test_common_mode_choke_pads_paired_across():
    bm = _chain_board()
    l1 = [p for p in bm.pads if p.ref.startswith("L1.")]
    pairs = {tuple(sorted((a.ref, b.ref))) for a, b in _across_pairs(l1)}
    assert pairs == {("L1.1", "L1.2"), ("L1.3", "L1.4")}


def test_find_chain_from_one_strand():
    bm = _chain_board()
    chains, alone, _ = find_chains(bm, P_NETS)
    assert not alone and len(chains) == 1
    ch = chains[0]
    assert ch.nets == P_NETS                         # départ côté U1 (composant à nombreux pads)
    assert ch.refs == ["C1", "L1"]


def test_combined_targets_pair_and_polarity_note():
    bm = _chain_board()
    bm2, tg, notes = combined_targets(bm, P_NETS, z_diff=90)
    assert len(tg) == 1 and tg[0].kind == "pair"
    t = tg[0]
    assert t.chain["p"] == P_NETS and t.chain["n"] == N_NETS
    assert t.chain["components_p"] == ["C1", "L1"] and t.chain["components_n"] == ["C2", "L1"]
    assert t.netclass == "USB3_90R" and t.z_target == 90
    assert any("inversion de polarité dans L1" in n for n in notes)
    # cuivre : les tronçons virtuels ne sont pas du cuivre, les pads des composants sont au net virtuel
    comp = [s for s in bm2.segs if s.component]
    assert {s.component for s in comp} == {"C1", "C2", "L1"} and len(comp) == 4
    lc = bm2.layer_copper("F.Cu")
    mid_c1 = (6.5 * MM, 10 * MM)
    assert not any(p.contains(Point(mid_c1)) for p in lc.parts)     # entre les pads de C1 : pas de cuivre
    assert {p.net for p in bm2.pads if p.ref == "C1.1"} == {t.nets[0]}


@pytest.fixture(scope="module")
def runs():
    out = {}
    for model in ("line", "transparent"):
        bm = _chain_board()
        bm2, tg, _ = combined_targets(bm, P_NETS, z_diff=90, model=model)
        r = Engine(bm2, bm2.stackup, AnalysisOptions(workers=1, persist_cache=False)).run(tg)
        analyze_run(r, PRESETS["USB 3.x Gen 1 (5 Gb/s)"])
        out[model] = r.targets[0]
    return out


def test_chain_is_one_path_with_components(runs):
    tr = runs["line"]
    comps = [e for e in tr.elements if e["type"] == "component"]
    assert [e["ref"] for e in comps] == ["C1", "L1"]
    assert comps[0]["length"] == pytest.approx(1 * MM, abs=1e-6)
    assert comps[1]["length"] == pytest.approx(2.7 * MM, abs=1e-6)
    # aucun point calculé entre les pads d'un composant
    for s in tr.samples:
        if 6 * MM < s.x < 7 * MM or 20 * MM < s.x < 22.7 * MM:
            assert s.status != "ok"
    assert any(s.reason.startswith("composant") for s in tr.samples)
    # pas de faux coin à l'entrée / sortie des composants
    assert not [e for e in tr.elements if e["type"] == "corner"]


def test_component_model_lengths(runs):
    line, tr_ = runs["line"], runs["transparent"]
    track = (4 + 13 + 7.3) * MM                               # pistes seules, par brin
    comp = (1 + 2.7) * MM
    assert line.pair["len_p_mm"] == pytest.approx((track + comp) / MM, abs=1e-3)
    assert tr_.pair["len_p_mm"] == pytest.approx(track / MM, abs=1e-3)
    assert abs(line.pair["delta_mm"]) < 1e-6 and abs(tr_.pair["delta_mm"]) < 1e-6
    assert line.pair["components"]["counted"] and not tr_.pair["components"]["counted"]
    # longueur électrique de la cascade : composants comptés (ligne adaptée) ou non (transparent)
    assert line.signal["length_mm"] - tr_.signal["length_mm"] == pytest.approx(comp / MM, abs=0.05)
    assert any(e["type"] == "component" and "ligne adaptée 90" in e["info"] for e in line.signal["elements"])
    assert any(e["type"] == "component" and "transparent" in e["info"] for e in tr_.signal["elements"])

