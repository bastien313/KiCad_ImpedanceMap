"""Analyse combinée : un même signal qui traverse des composants série (condensateur de liaison,
inductance de mode commun, ferrite, résistance série) change de net à chaque composant. On relie
ces nets en une CHAÎNE analysée comme un seul tracé.

Principe (sans toucher au moteur) : un `BoardModel` dérivé où
  * les nets de la chaîne sont renommés en un net virtuel (pistes, vias, pads, zones) : le cuivre des
    différents tronçons est alors vu comme le même conducteur dans les coupes ;
  * chaque composant traversé devient un tronçon virtuel (`Seg.component`) entre l'extrémité de la
    piste d'entrée (dans le pad d'entrée) et celle de la piste de sortie (dans le pad de sortie). Ce
    tronçon n'a pas de cuivre (exclu des coupes) et ses points ne sont pas calculés.

On ne connaît pas la nature du composant : son effet est un MODÈLE choisi par l'utilisateur
(`COMPONENT_MODELS`), appliqué par signal.py (cascade) et pair.py (longueurs) :
  * "line"        : ligne adaptée à l'impédance cible, de la longueur pad à pad (délai, sans réflexion) ;
  * "transparent" : entrée et sortie confondues (ni délai ni réflexion, longueur exclue).
Dans les deux cas les PADS du composant restent du cuivre du net : leur effet capacitif est vu par
les coupes (modèle localisé « pad ») comme pour n'importe quel pad sur le trajet.

Composants retenus : au plus 4 pads (passifs 2 bornes, selfs de mode commun). Pour 3–4 pads sur les
nets de la chaîne, l'entrée et la sortie d'un enroulement sont supposées EN FACE l'une de l'autre de
part et d'autre du corps (axe principal des pads) : c'est le câblage des selfs de mode commun usuelles.

Paire : la chaîne partenaire est trouvée par les noms (suffixes P/N, +/−, _P/_N, y compris dans
« Net-(U1-TX+) ») puis vérifiée par ses propres composants. Les nets d'un même brin peuvent changer de
polarité nominale (ex. SSTX+ → C1_TX1N : croisement voulu dans la self de mode commun) : c'est
signalé, pas corrigé.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from shapely.geometry import Point

from .board_model import BoardModel, PadObj, Pt, Seg
from .targets import Target, z_from_netclass

COMPONENT_MODELS = {
    "line": "ligne adaptée (longueur pad à pad à l'impédance cible : délai, pas de réflexion)",
    "transparent": "transparent (entrée et sortie confondues : ni délai ni réflexion)",
}
MAX_COMPONENT_PADS = 4
_POL_TOKENS = [("_P", "_N"), ("_p", "_n"), ("+", "-"), ("P", "N"), ("p", "n")]
_TRAIL = ")]}>"


@dataclass
class Bridge:
    ref: str
    net_a: str
    net_b: str
    pad_a: PadObj
    pad_b: PadObj


@dataclass
class Chain:
    nets: List[str]
    bridges: List[Bridge]                     # bridges[i] relie nets[i] et nets[i+1]
    notes: List[str] = field(default_factory=list)

    @property
    def refs(self) -> List[str]:
        return [b.ref for b in self.bridges]


# ---------------------------------------------------------------------------- noms
def short_name(net: str) -> str:
    """« /USB 3.0 Host/C1_TX1N » -> « C1_TX1N » (le chemin de feuille n'aide pas à lire la chaîne)."""
    return net.rstrip("/").split("/")[-1] if "/" in net and not net.startswith("Net-(") else net


def polarity(net: str) -> Optional[Tuple[str, str, Tuple[str, str]]]:
    """(base, "P"|"N", (tok_p, tok_n)) en ignorant les fermetures finales « ) ] } > »."""
    core = net.rstrip(_TRAIL)
    tail = net[len(core):]
    for pos, neg in _POL_TOKENS:
        if core.endswith(pos) and len(core) > len(pos):
            return core[: -len(pos)] + "\x00" + tail, "P", (pos, neg)
        if core.endswith(neg) and len(core) > len(neg):
            return core[: -len(neg)] + "\x00" + tail, "N", (pos, neg)
    return None


def partner_name(net: str, candidates) -> Optional[str]:
    """Net de polarité opposée (même base) parmi `candidates`, ou None."""
    pol = polarity(net)
    if not pol:
        return None
    base, p, (pos, neg) = pol
    head, tail = base.split("\x00")
    other = head + (neg if p == "P" else pos) + tail
    return other if other in candidates else None


# ---------------------------------------------------------------------------- composants
def _component_of(pad: PadObj) -> str:
    return pad.ref.rsplit(".", 1)[0] if "." in pad.ref else ""


def _pads_by_component(bm: BoardModel) -> Dict[str, List[PadObj]]:
    out: Dict[str, List[PadObj]] = {}
    for p in bm.pads:
        ref = _component_of(p)
        if ref:
            out.setdefault(ref, []).append(p)
    return out


def _across_pairs(pads: Sequence[PadObj]) -> List[Tuple[PadObj, PadObj]]:
    """Appariement entrée/sortie des pads d'un composant à 3–4 pads : de part et d'autre de l'axe
    principal, en face l'un de l'autre (même coordonnée transversale)."""
    P = np.array([p.pos for p in pads])
    c = P.mean(axis=0)
    cov = np.cov((P - c).T) if len(pads) > 1 else np.eye(2)
    w, v = np.linalg.eigh(cov)
    u = v[:, int(np.argmax(w))]
    t = np.array([-u[1], u[0]])
    side = [(float((q - c) @ u), float((q - c) @ t)) for q in P]
    plus = [i for i, (a, _) in enumerate(side) if a > 0]
    minus = [i for i, (a, _) in enumerate(side) if a <= 0]
    out, used = [], set()
    for i in plus:
        cand = [j for j in minus if j not in used and pads[j].net != pads[i].net]
        if not cand:
            continue
        j = min(cand, key=lambda j: abs(side[j][1] - side[i][1]))
        used.add(j)
        out.append((pads[i], pads[j]))
    return out


def component_links(bm: BoardModel, nets) -> List[Bridge]:
    """Composants (≤ 4 pads) qui relient deux nets de `nets` : un pont par entrée/sortie."""
    nets = set(nets)
    out: List[Bridge] = []
    for ref, pads in sorted(_pads_by_component(bm).items()):
        if len(pads) > MAX_COMPONENT_PADS:
            continue
        on = [p for p in pads if p.net in nets]
        if len({p.net for p in on}) < 2:
            continue
        pairs = [(on[0], on[1])] if len(on) == 2 else _across_pairs(on)
        for a, b in pairs:
            if a.net != b.net:
                out.append(Bridge(ref, a.net, b.net, a, b))
    return out


# ---------------------------------------------------------------------------- chaînes
def _order_chain(nets: List[str], links: List[Bridge], bm: BoardModel) -> Optional[Chain]:
    adj: Dict[str, List[Bridge]] = {n: [] for n in nets}
    for b in links:
        adj[b.net_a].append(b)
        adj[b.net_b].append(b)
    notes = []
    if any(len(v) > 2 for v in adj.values()):
        return None
    ends = [n for n in nets if len(adj[n]) == 1]
    if len(nets) > 1 and len(ends) != 2:
        return None                                   # boucle
    big = _pads_by_component(bm)

    def score(n):                                     # extrémité sur le plus gros composant (CI source)
        refs = {_component_of(p) for p in bm.pads if p.net == n} - {b.ref for b in adj[n]}
        return max((len(big.get(r, [])) for r in refs), default=0)

    start = max(sorted(ends), key=score) if ends else nets[0]
    order, bridges, used = [start], [], set()
    cur = start
    while True:
        nxt = [b for b in adj[cur] if id(b) not in used]
        if not nxt:
            break
        b = nxt[0]
        used.add(id(b))
        if b.net_a != cur:
            b = Bridge(b.ref, b.net_b, b.net_a, b.pad_b, b.pad_a)
        bridges.append(b)
        cur = b.net_b
        order.append(cur)
    if len(order) != len(nets):
        return None
    return Chain(order, bridges, notes)


def find_chains(bm: BoardModel, nets: Sequence[str]) -> Tuple[List[Chain], List[str], List[str]]:
    """Chaînes formées par les nets choisis.

    Retourne (chaînes de ≥ 2 nets, nets restés seuls, notes). Deux composants en parallèle entre les
    deux mêmes nets : seul le premier est retenu (noté).
    """
    nets = [n for n in dict.fromkeys(nets) if n]
    links = component_links(bm, nets)
    notes: List[str] = []
    seen: Dict[Tuple[str, str], Bridge] = {}
    uniq = []
    for b in links:
        k = tuple(sorted((b.net_a, b.net_b)))
        if k in seen:
            notes.append(f"{b.ref} en parallèle de {seen[k].ref} entre {short_name(k[0])} et {short_name(k[1])} : ignoré")
            continue
        seen[k] = b
        uniq.append(b)
    # composantes connexes
    parent = {n: n for n in nets}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for b in uniq:
        parent[find(b.net_a)] = find(b.net_b)
    groups: Dict[str, List[str]] = {}
    for n in nets:
        groups.setdefault(find(n), []).append(n)
    chains, alone = [], []
    for g in groups.values():
        if len(g) == 1:
            alone.append(g[0])
            continue
        ch = _order_chain(g, [b for b in uniq if b.net_a in g], bm)
        if ch is None:
            notes.append("nets " + ", ".join(short_name(n) for n in g) + " : composants en étoile ou en boucle, "
                         "pas une chaîne linéaire — analysés séparément")
            alone.extend(g)
            continue
        chains.append(ch)
    return chains, alone, notes


def partner_chain(bm: BoardModel, chain: Chain, routed) -> Tuple[Optional[Chain], List[str]]:
    """Chaîne du brin opposé (paire), trouvée par les noms puis par ses composants."""
    partners = [partner_name(n, routed) for n in chain.nets]
    if any(p is None for p in partners):
        miss = [short_name(n) for n, p in zip(chain.nets, partners) if p is None]
        return None, [f"pas de net partenaire (P/N) pour {', '.join(miss)} : chaîne analysée en simple"]
    chains, alone, notes = find_chains(bm, partners)
    if len(chains) != 1 or alone or len(chains[0].nets) != len(chain.nets):
        return None, notes + ["brin partenaire " + ", ".join(short_name(p) for p in partners) +
                              " : composants non trouvés ou chaîne différente — analysé en simple"]
    other = chains[0]
    if other.nets != partners:
        if other.nets[::-1] == partners:
            other = Chain(partners, [Bridge(b.ref, b.net_b, b.net_a, b.pad_b, b.pad_a) for b in other.bridges[::-1]],
                          other.notes)
        else:
            return None, notes + ["brin partenaire dans un ordre différent : analysé en simple"]
    return other, notes


# ---------------------------------------------------------------------------- board dérivé
def _end_in_pad(bm: BoardModel, net: str, pad: PadObj) -> Tuple[Optional[Pt], Optional[str]]:
    """Extrémité de piste du net à l'intérieur du pad (la plus proche du centre) et sa couche."""
    best, bd = (None, None), float("inf")
    for s in bm.segs:
        if s.net != net or s.component:
            continue
        g = pad.shapes.get(s.layer)
        if g is None:
            continue
        zone = g.buffer(1e-6)
        for p in (s.start, s.end):
            if zone.contains(Point(p)):
                d = math.hypot(p[0] - pad.pos[0], p[1] - pad.pos[1])
                if d < bd:
                    best, bd = (p, s.layer), d
    return best


def chain_name(nets: Sequence[str]) -> str:
    # « ▸ » est dans DejaVu Sans (figures matplotlib du rapport), pas « ⛓ »
    return "Chaîne " + " ▸ ".join(short_name(n) for n in nets)


def _bridge_segs(bm: BoardModel, chain: Chain, vnet: str) -> Tuple[List[Seg], List[str]]:
    segs, notes = [], []
    for b in chain.bridges:
        a, la = _end_in_pad(bm, b.net_a, b.pad_a)
        c, lc = _end_in_pad(bm, b.net_b, b.pad_b)
        if a is None or c is None:
            miss = b.pad_a.ref if a is None else b.pad_b.ref
            notes.append(f"{b.ref} : aucune piste n'arrive dans le pad {miss} — tracé coupé à cet endroit")
            continue
        layer = la or lc
        w = min((s.width for s in bm.segs if s.net in (b.net_a, b.net_b) and s.layer == layer and not s.component),
                default=1e-4)
        segs.append(Seg(f"component:{b.ref}:{b.pad_a.ref}>{b.pad_b.ref}", vnet, layer, w, a, c, component=b.ref))
    return segs, notes


def merge_chains(bm: BoardModel, strands: Sequence[Tuple[Chain, str]]) -> Tuple[BoardModel, List[str]]:
    """BoardModel dérivé : nets de chaque chaîne renommés en son net virtuel, ponts ajoutés."""
    rename: Dict[str, str] = {}
    for ch, v in strands:
        for n in ch.nets:
            rename[n] = v
    R = lambda n: rename.get(n, n)                                  # noqa: E731
    segs = [dataclasses.replace(s, net=R(s.net)) if s.net in rename else s for s in bm.segs]
    notes: List[str] = []
    for ch, v in strands:
        extra, nt = _bridge_segs(bm, ch, v)
        segs += extra
        notes += nt
    vias = [dataclasses.replace(x, net=R(x.net)) if x.net in rename else x for x in bm.vias]
    pads = [dataclasses.replace(x, net=R(x.net)) if x.net in rename else x for x in bm.pads]
    zones = [dataclasses.replace(x, net=R(x.net)) if x.net in rename else x for x in bm.zones]
    nc_of, nc_all = dict(bm.netclass_of), dict(bm.netclass_all)
    for ch, v in strands:
        # netclass du tronçon le plus long qui n'est pas « Default »
        L = {n: sum(s.length for s in bm.segs if s.net == n) for n in ch.nets}
        ranked = sorted(ch.nets, key=lambda n: -L[n])
        cls = next((bm.netclass_of.get(n) for n in ranked if bm.netclass_of.get(n, "Default") != "Default"),
                   bm.netclass_of.get(ranked[0], "Default"))
        nc_of[v] = cls
        nc_all[v] = list(dict.fromkeys(c for n in ranked for c in bm.netclass_all.get(n, [bm.netclass_of.get(n, "")])
                                       if c))
    out = dataclasses.replace(bm, segs=segs, vias=vias, pads=pads, zones=zones, netclass_of=nc_of,
                              netclass_all=nc_all, warnings=list(bm.warnings), _layer_cache={}, _zone_cache={})
    return out, notes


def chain_targets(bm: BoardModel, nets: Sequence[str], *, model: str = "line", z_single: float = 50.0,
                  z_diff: float = 100.0, tol: float = 0.10, pair_detection: bool = True,
                  z_from_class: bool = True) -> Tuple[BoardModel, List[Target], List[str], List[str]]:
    """Analyse combinée des nets choisis.

    Retourne (board dérivé, cibles « chaîne », nets non chaînés à analyser normalement, notes).
    Les nets choisis peuvent ne couvrir qu'un brin (le partenaire est cherché) ou les deux.
    """
    if model not in COMPONENT_MODELS:
        raise ValueError(f"modèle de composant inconnu : {model} ({', '.join(COMPONENT_MODELS)})")
    routed = {s.net for s in bm.segs if s.net}
    chains, alone, notes = find_chains(bm, [n for n in nets if n in routed])
    strands: List[Tuple[Chain, str]] = []
    specs = []                                          # (kind, chaîne P, chaîne N|None)
    taken = set()
    for ch in chains:
        if id(ch) in taken:
            continue
        taken.add(id(ch))
        other = None
        if pair_detection:
            # l'autre brin est-il déjà parmi les chaînes choisies ?
            partners = [partner_name(n, routed) for n in ch.nets]
            mate = next((c for c in chains if id(c) not in taken and set(c.nets) == set(partners)), None)
            if mate is not None:
                taken.add(id(mate))
            other, nt = partner_chain(bm, ch, routed)
            notes += nt
        p_ch, n_ch = ch, other
        if other is not None:
            pol = polarity(ch.nets[0])
            if pol and pol[1] == "N":                   # le brin « P » est celui dont le 1er net est P
                p_ch, n_ch = other, ch
            for k, n in enumerate(p_ch.nets):
                pk = polarity(n)
                if pk and pk[1] == "N":
                    via = p_ch.bridges[k - 1].ref if k > 0 else "?"
                    notes.append(f"inversion de polarité dans {via} : {short_name(n)} (nommé N) est sur le brin de "
                                 f"{short_name(p_ch.nets[0])} — normal si voulu (l'USB 3 et le PCIe corrigent la "
                                 f"polarité d'une voie), à vérifier sinon")
                    break
        specs.append(("pair" if n_ch else "single", p_ch, n_ch))
        strands.append((p_ch, chain_name(p_ch.nets)))
        if n_ch:
            strands.append((n_ch, chain_name(n_ch.nets)))
    if not specs:
        return bm, [], alone, notes
    bm2, nt = merge_chains(bm, strands)
    notes += nt
    targets: List[Target] = []
    for kind, p_ch, n_ch in specs:
        vp = chain_name(p_ch.nets)
        cls = bm2.netclass_of.get(vp, "")
        zt = z_diff if kind == "pair" else z_single
        if z_from_class:
            for c in bm2.netclass_all.get(vp, [cls]):
                z = z_from_netclass(c)
                if z:
                    zt, cls = z, c
                    break
        info = {"model": model, "model_label": COMPONENT_MODELS[model],
                "p": list(p_ch.nets), "n": list(n_ch.nets) if n_ch else [],
                "components_p": p_ch.refs, "components_n": n_ch.refs if n_ch else []}
        if kind == "pair":
            label = f"{chain_name(p_ch.nets)} (P/N)"
            targets.append(Target("pair", (vp, chain_name(n_ch.nets)), label, zt, tol, cls, "chaîne", chain=info))
        else:
            targets.append(Target("single", (vp,), chain_name(p_ch.nets), zt, tol, cls, "chaîne", chain=info))
    return bm2, targets, alone, notes


def component_intervals(path) -> List[Tuple[float, float, str]]:
    """[(s0, s1, réf)] des tronçons « composant » d'un chemin (abscisses curvilignes, m)."""
    out, acc = [], 0.0
    for e in path.elems:
        L = e.seg.length
        if e.seg.component:
            out.append((acc, acc + L, e.seg.component))
        acc += L
    return out


def excluded_before(intervals, s: float) -> float:
    """Longueur des tronçons « composant » situés avant l'abscisse s (partie traversée comprise)."""
    return sum(max(0.0, min(s, b) - a) for a, b, _ in intervals)


def combined_targets(bm: BoardModel, nets: Sequence[str], *, model: str = "line", z_single: float = 50.0,
                     z_diff: float = 100.0, tol: float = 0.10, pair_detection: bool = True,
                     z_from_class: bool = True) -> Tuple[BoardModel, List[Target], List[str]]:
    """Cibles d'une analyse combinée : chaînes à travers les composants + nets restés seuls (cibles
    habituelles). Retourne (board à analyser, cibles, notes). Le board renvoyé est à passer au moteur
    ET au rapport (nets de chaîne renommés)."""
    from .targets import build_targets
    bm2, targets, alone, notes = chain_targets(bm, nets, model=model, z_single=z_single, z_diff=z_diff, tol=tol,
                                               pair_detection=pair_detection, z_from_class=z_from_class)
    in_chain = {n for t in targets for n in (t.chain or {}).get("p", []) + (t.chain or {}).get("n", [])}
    rest = [n for n in alone if n not in in_chain]
    if rest:
        targets += [t for t in build_targets(bm2, nets=rest, z_single=z_single, z_diff=z_diff, tol=tol,
                                             pair_detection=pair_detection, z_from_class=z_from_class)
                    if not set(t.nets) & in_chain]
    if not any(t.chain for t in targets):
        notes.append("analyse combinée : aucun composant série (≤ 4 pads) ne relie les nets choisis")
    return bm2, targets, notes
