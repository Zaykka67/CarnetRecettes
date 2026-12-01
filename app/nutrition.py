"""Calories et macros des ingrédients, d'après la table Ciqual 2025 (Anses).

Pour chaque ingrédient d'une recette on trouve l'aliment Ciqual correspondant et
le poids en grammes d'une « unité » de l'ingrédient (1 g, 1 c. à soupe, 1 œuf…).
Le navigateur fait ensuite le calcul en temps réel : grammes × valeurs / 100.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).with_name("ciqual.json")
SOURCE = "Table Ciqual 2025, Anses"


def norm(s: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()
    s = s.replace("œ", "oe").replace("æ", "ae").replace("’", "'")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9%' ]+", " ", s)
    return " ".join(s.split())


def sing(w: str) -> str:
    if len(w) > 3 and w.endswith(("s", "x")) and not w.endswith(("ss", "is")):
        return w[:-1]
    return w


def words(s: str) -> list[str]:
    return [sing(w) for w in norm(s).replace("'", " ").split()]


# --------------------------------------------------------------------------
# Correspondances fiables pour les ingrédients courants (mot-clé -> nom Ciqual)
# Le mot-clé le plus long trouvé dans le nom de l'ingrédient gagne.
# --------------------------------------------------------------------------
ALIASES = {
    # matières grasses
    "beurre": "Beurre à 80% MG minimum, doux",
    "beurre demi sel": "Beurre à 80% MG, demi-sel",
    "beurre sale": "Beurre à 80% MG, salé",
    "huile": "Huile végétale (aliment moyen)",
    "huile d'olive": "Huile d'olive vierge extra",
    "huile olive": "Huile d'olive vierge extra",
    "huile de tournesol": "Huile de tournesol",
    "huile de colza": "Huile de colza",
    "huile de sesame": "Huile de sésame",
    "margarine": "Matière grasse ou graisse végétale solide (type margarine) pour friture ou graisse à frire",
    # crèmerie
    "lait": "Lait demi-écrémé (aliment moyen)",
    "lait entier": "Lait entier (aliment moyen)",
    "lait ecreme": "Lait écrémé, UHT",
    "lait de coco": "Lait de coco",
    "creme": "Crème 30% MG, fluide, UHT",
    "creme fraiche": "Crème 30% MG, épaisse, rayon frais",
    "creme epaisse": "Crème 30% MG, épaisse, rayon frais",
    "creme fraiche epaisse": "Crème 30% MG, épaisse, rayon frais",
    "creme liquide": "Crème 30% MG, fluide, UHT",
    "creme fluide": "Crème 30% MG, fluide, UHT",
    "creme entiere": "Crème 30% MG, fluide, UHT",
    "creme legere": "Crème 12 à 20% MG, légère, fluide, rayon frais",
    "creme fraiche legere": "Crème 12 à 25% MG, légère, épaisse, rayon frais",
    "creme cuisine": "Crème 12 à 20% MG, légère, fluide, rayon frais",
    "oeuf": "Oeuf cru",
    "jaune d'oeuf": "Oeuf, jaune (jaune d'oeuf), cru",
    "jaune": "Oeuf, jaune (jaune d'oeuf), cru",
    "blanc d'oeuf": "Oeuf, blanc (blanc d'oeuf), cru",
    "yaourt": "Yaourt ou lait fermenté, nature",
    "yaourt grec": "Yaourt à la grecque nature",
    "fromage blanc": "Fromage blanc, nature, 2-3% MG",
    "skyr": "Fromage blanc, nature, 0% MG",
    "parmesan": "Parmesan",
    "parmigiano": "Parmesan",
    "grana padano": "Parmesan",
    "gruyere": "Gruyère, sans précision (origine France ou Suisse)",
    "emmental": "Emmental ou emmenthal",
    "emmental rape": "Emmental ou emmenthal, râpé",
    "fromage rape": "Mélange de fromages râpés (ex : spécial gratins, spécial pâtes, spécial pizzas…)",
    "comte": "Comté",
    "mozzarella": "Mozzarella au lait de vache",
    "burrata": "Mozzarella au lait de vache",
    "feta": "Feta, au lait de brebis 70% minimum et lait de chèvre 30% maximum",
    "chevre": "Fromage de chèvre bûche",
    "fromage de chevre": "Fromage de chèvre bûche",
    "camembert": "Camembert, sans précision sur le type de lait (pasteurisé ou cru)",
    "reblochon": "Reblochon",
    "mascarpone": "Mascarpone",
    "ricotta": "Ricotta",
    "boursin": "Fromage frais ou spécialité fromagère non affinée, nature, à tartiner, en barquette, non allégée en matière grasse",
    "fromage frais": "Fromage frais ou spécialité fromagère non affinée, nature, à tartiner, en barquette, non allégée en matière grasse",
    "philadelphia": "Fromage frais ou spécialité fromagère non affinée, nature, à tartiner, en barquette, non allégée en matière grasse",
    "st moret": "Fromage frais ou spécialité fromagère non affinée, nature, à tartiner, en barquette, non allégée en matière grasse",
    # épicerie
    "farine": "Farine de blé tendre ou froment T55 (pour pains)",
    "farine t45": "Farine de blé tendre ou froment T45 (pour pâtisserie)",
    "farine de mais": "Farine de maïs",
    "maizena": "Amidon de maïs ou fécule de maïs",
    "fecule de mais": "Amidon de maïs ou fécule de maïs",
    "fecule": "Fécule de pomme de terre",
    "sucre": "Sucre blanc",
    "sucre en poudre": "Sucre blanc",
    "sucre roux": "Sucre roux",
    "cassonade": "Sucre roux",
    "sucre glace": "Sucre blanc",
    "sucre vanille": "Sucre vanillé",
    "miel": "Miel",
    "levure chimique": "Levure chimique ou poudre à lever",
    "levure": "Levure chimique ou poudre à lever",
    "levure de boulanger": "Levure de boulanger fraîche",
    "cacao": "Cacao, sans sucres ajoutés, poudre soluble",
    "chocolat": "Chocolat noir 50 % de cacao environ, tablette",
    "chocolat noir": "Chocolat noir 50 % de cacao environ, tablette",
    "chocolat au lait": "Chocolat au lait, tablette",
    "pepite de chocolat": "Chocolat noir 50 % de cacao environ, tablette",
    "chapelure": "Chapelure",
    "pate": "Pâtes sèches, standard, crues",
    "pates": "Pâtes sèches, standard, crues",
    "spaghetti": "Pâtes sèches, standard, crues",
    "tagliatelle": "Pâtes sèches, aux oeufs, crues",
    "penne": "Pâtes sèches, standard, crues",
    "fusilli": "Pâtes sèches, standard, crues",
    "macaroni": "Pâtes sèches, standard, crues",
    "coquillette": "Pâtes sèches, standard, crues",
    "orzo": "Pâtes sèches, standard, crues",
    "linguine": "Pâtes sèches, standard, crues",
    "lasagne": "Pâtes sèches, standard, crues",
    "nouille": "Pâtes sèches, standard, crues",
    "mini ravioli": "Pâtes fraîches farcies (ex : raviolis, tortellinis, ravioles du Dauphiné), au fromage, préemballées, crues",
    "ravioli": "Pâtes fraîches farcies (ex : raviolis, tortellinis, ravioles du Dauphiné), au fromage, préemballées, crues",
    "raviole": "Pâtes fraîches farcies (ex : raviolis, tortellinis, ravioles du Dauphiné), au fromage, préemballées, crues",
    "tortellini": "Pâtes fraîches farcies (ex : raviolis, tortellinis, ravioles du Dauphiné), au fromage, préemballées, crues",
    "gnocchi": "Gnocchi à la pomme de terre, à cuire",
    "riz": "Riz blanc, cru",
    "riz basmati": "Riz blanc, cru",
    "riz complet": "Riz complet, cru",
    "semoule": "Semoule de blé dur, crue",
    "quinoa": "Quinoa, cru",
    "lentille": "Lentille, bouillie/cuite à l'eau (aliment moyen)",
    "pois chiche": "Pois chiche, appertisé, égoutté",
    "haricot rouge": "Haricot rouge, appertisé, égoutté",
    "pate feuilletee": "Pâte feuilletée, pur beurre, préemballée, crue",
    "pate brisee": "Pâte brisée, pur beurre, préemballée, crue",
    "pate sablee": "Pâte sablée, préemballée, crue",
    "pate a pizza": "Pâte à pizza, préemballée, crue",
    "pain": "Pain blanc (par ex. : baguette, boule…)",
    "baguette": "Pain blanc (par ex. : baguette, boule…)",
    "pain de mie": "Pain de mie blanc, préemballé",
    "pain burger": "Pain pour burger ou hot dog (bun), préemballé",
    "bun": "Pain pour burger ou hot dog (bun), préemballé",
    "tortilla": "Tortilla souple (à garnir), à base de blé",
    "wrap": "Tortilla souple (à garnir), à base de blé",
    "bouillon": "Bouillon de légumes, déshydraté reconstitué",
    "cube de bouillon": "Bouillon de légumes, déshydraté",
    "bouillon cube": "Bouillon de légumes, déshydraté",
    "bouillon de volaille": "Bouillon de volaille, déshydraté reconstitué",
    "bouillon de boeuf": "Bouillon de boeuf, déshydraté reconstitué",
    "tomate pelee": "Tomate, pelée, appertisée, au jus, non égouttée",
    "tomates concassees": "Tomate, pelée, appertisée, au jus, non égouttée",
    "tomate concassee": "Tomate, pelée, appertisée, au jus, non égouttée",
    "pulpe de tomate": "Tomate, pelée, appertisée, au jus, non égouttée",
    "coulis de tomate": "Tomate, coulis, appertisé (purée de tomates mi-réduite à 11%)",
    "passata": "Tomate, coulis, appertisé (purée de tomates mi-réduite à 11%)",
    "sauce tomate": "Tomate, coulis, appertisé (purée de tomates mi-réduite à 11%)",
    "concentre de tomate": "Tomate, double concentré, appertisé",
    "puree de tomate": "Tomate, purée, appertisée",
    "bechamel": "Sauce béchamel au beurre, faite maison",
    "moutarde": "Moutarde",
    "mayonnaise": "Mayonnaise (70% MG min.), préemballée",
    "ketchup": "Ketchup, préemballé",
    "sauce soja": "Sauce soja, préemballée",
    "vinaigre": "Vinaigre",
    "vinaigre balsamique": "Vinaigre balsamique",
    "vin blanc": "Vin blanc sec",
    "vin rouge": "Vin rouge",
    "amande": "Amande, émondée, sans sel ajouté",
    "poudre d'amande": "Amande, émondée, sans sel ajouté",
    "noisette": "Noisette, sans sel ajouté",
    "noix": "Noix, cerneau, séchée",
    "noix de coco": "Noix de coco, chair, sèche",
    "noix de cajou": "Noix de cajou, grillée, sans sel ajouté",
    "pignon": "Pignon de pin",
    "pistache": "Pistache, grillée, sans sel ajouté",
    "thon en boite": "Thon, au naturel, appertisé, égoutté",
    "thon au naturel": "Thon, au naturel, appertisé, égoutté",
    "radis": "Radis rouge, cru",
    "raisin sec": "Raisin sec",
    "gelatine": "Gélatine, sèche",
    # légumes et fruits
    "oignon": "Oignon, cru",
    "oignon rouge": "Oignon rouge, cru",
    "echalote": "Échalote, crue",
    "ail": "Ail, cru",
    "gousse d'ail": "Ail, cru",
    "carotte": "Carotte, crue",
    "pomme de terre": "Pomme de terre, sans peau, crue",
    "patate douce": "Patate douce, crue",
    "tomate": "Tomate sans précision, crue (aliment moyen)",
    "tomate cerise": "Tomate cerise, crue",
    "courgette": "Courgette, chair et peau, crue",
    "poivron": "Poivron, vert, jaune ou rouge, cru",
    "aubergine": "Aubergine, crue",
    "champignon": "Champignon de Paris ou champignon de couche, cru",
    "poireau": "Poireau, cru",
    "potiron": "Potiron, cru",
    "potimarron": "Potimarron, chair sans peau, cru",
    "butternut": "Courge butternut (doubeurre), chair sans peau, crue",
    "courge": "Courge butternut (doubeurre), chair sans peau, crue",
    "epinard": "Épinard, cru",
    "brocoli": "Brocoli, cru",
    "chou fleur": "Chou-fleur, cru",
    "haricot vert": "Haricot vert, cru",
    "petit pois": "Petits pois, crus",
    "mais": "Maïs doux, appertisé, égoutté",
    "salade": "Laitue, crue",
    "laitue": "Laitue, crue",
    "citron": "Citron, chair sans peau, sans pépins, cru",
    "jus de citron": "Citron, chair sans peau, sans pépins, cru",
    "citron vert": "Citron vert ou lime, chair sans peau, sans pépins, cru",
    "pomme": "Pomme, chair et peau, crue",
    "banane": "Banane, chair sans peau, crue",
    "avocat": "Avocat, chair sans peau, sans noyau, cru",
    "gingembre": "Gingembre, racine fraîche",
    # viandes et poissons
    "lardon": "Lardon nature, cru",
    "lardon fume": "Lardon fumé, cru",
    "bacon": "Filet de bacon",
    "jambon": "Jambon cuit, supérieur",
    "jambon blanc": "Jambon cuit, supérieur",
    "jambon cru": "Jambon cru",
    "chorizo": "Chorizo",
    "poulet": "Poulet, filet sans peau cru",
    "blanc de poulet": "Poulet, filet sans peau cru",
    "filet de poulet": "Poulet, filet sans peau cru",
    "cuisse de poulet": "Poulet, cuisse, viande et peau crue",
    "dinde": "Dinde, escalope crue",
    "steak hache": "Boeuf, steak haché 15% MG cru",
    "viande hachee": "Boeuf, steak haché 15% MG cru",
    "boeuf hache": "Boeuf, steak haché 15% MG cru",
    "boeuf": "Boeuf, steak ou bifteck cru",
    "porc": "Porc, épaule crue",
    "filet mignon": "Porc, filet mignon cru",
    "saucisse": "Saucisse de Toulouse crue",
    "magret": "Canard, magret cru",
    "saumon": "Saumon, élevage, cru",
    "saumon fume": "Saumon fumé",
    "thon": "Thon, cru",
    "cabillaud": "Cabillaud, cru",
    "crevette": "Crevette, cuite",
    # aromates
    "persil": "Persil, frais",
    "basilic": "Basilic, frais",
    "ciboulette": "Ciboule ou ciboulette, fraîche",
    "coriandre": "Coriandre, fraiche",
    "menthe": "Menthe, fraîche",
    "aneth": "Aneth, frais",
    "thym": "Thym, séché",
    "romarin": "Romarin, séché",
    "herbes de provence": "Herbes de Provence, séchées",
    "origan": "Origan, séché",
    "laurier": "Laurier, feuille",
    "cumin": "Cumin, graine",
    "paprika": "Paprika, poudre",
    "curry": "Curry, poudre",
    "curcuma": "Curry, poudre",
    "cannelle": "Cannelle, poudre",
    "muscade": "Noix de muscade",
    "piment": "Poivre de Cayenne ou piment de Cayenne, poudre",
    "poivre": "Poivre noir, poudre",
}

# Ingrédients à 0 kcal ou négligeables : comptés à 0, sans alerte
ZERO = ("sel", "fleur de sel", "eau", "glacon", "sel et poivre", "sel poivre", "poivre du moulin")

# Poids moyen d'une pièce (quand il n'y a pas d'unité) — en grammes
PIECE = {
    "oeuf": 55, "jaune": 18, "jaune d'oeuf": 18, "blanc d'oeuf": 35,
    "oignon": 100, "oignon rouge": 100, "echalote": 30, "ail": 5, "gousse d'ail": 5,
    "carotte": 100, "pomme de terre": 150, "patate douce": 250, "tomate": 120, "tomate cerise": 15,
    "courgette": 200, "poivron": 150, "aubergine": 250, "poireau": 150, "champignon": 20,
    "potimarron": 1000, "butternut": 1000, "courge": 1000, "potiron": 1500, "brocoli": 400,
    "salade": 250, "laitue": 250, "citron": 100, "citron vert": 60, "jus de citron": 35,
    "pomme": 150, "banane": 120, "avocat": 150, "gingembre": 10,
    "blanc de poulet": 150, "filet de poulet": 150, "poulet": 150, "cuisse de poulet": 250,
    "dinde": 120, "steak hache": 125, "saucisse": 100, "magret": 350, "saumon": 125,
    "pave de saumon": 125, "filet mignon": 450, "jambon": 45, "jambon blanc": 45, "jambon cru": 15,
    "mozzarella": 125, "burrata": 125, "camembert": 250, "reblochon": 450, "chevre": 180, "yaourt": 125,
    "pate feuilletee": 230, "pate brisee": 230, "pate sablee": 230, "pate a pizza": 260,
    "pain burger": 75, "bun": 75, "tortilla": 40, "wrap": 60, "baguette": 250, "pain": 250,
    "cube de bouillon": 10, "bouillon cube": 10, "bouillon": 10, "laurier": 0.3,
}

# unité -> grammes par unité (masse ou volume ≈ eau)
UNIT_G = {"g": 1, "gr": 1, "gramme": 1, "kg": 1000, "mg": .001,
          "ml": 1, "cl": 10, "dl": 100, "l": 1000, "litre": 1000}
# densités pour les volumes (g par ml)
DENSITY = {"huile": .92, "farine": .55, "sucre": .85, "riz": .85, "miel": 1.4, "creme": 1.0, "beurre": .95}
SPOON = {  # unité (normalisée) -> ml
    "c a s": 15, "cas": 15, "cs": 15, "cuillere a soupe": 15, "cuilliere a soupe": 15,
    "c a c": 5, "cac": 5, "cc": 5, "cuillere a cafe": 5,
    "verre": 200, "tasse": 250, "bol": 350, "mug": 250,
}
OTHER_UNIT_G = {"pincee": .5, "noix": 15, "noisette": 5, "filet": 5, "trait": 5, "poignee": 30,
                "botte": 50, "brin": 1, "branche": 1, "feuille": 1, "tranche": 30, "sachet": 10,
                "boite": 400, "brique": 200, "pot": 125, "barquette": 200, "paquet": 250,
                "gousse": 5, "cube": 10, "bouquet": 30, "zeste": 2, "pave": 125, "morceau": 30}
# unités qui dépendent de l'ingrédient (g)
SPECIAL = {("sachet", "levure"): 11, ("sachet", "sucre vanille"): 7.5, ("tranche", "jambon"): 45,
           ("tranche", "pain de mie"): 25, ("tranche", "bacon"): 15, ("filet", "poulet"): 150,
           ("filet", "saumon"): 125, ("filet", "cabillaud"): 125, ("brique", "creme"): 200,
           ("pot", "creme"): 200, ("boite", "thon"): 140, ("boite", "mais"): 285, ("boite", "pois chiche"): 265,
           ("rouleau", "pate"): 230, ("boule", "mozzarella"): 125, ("pot", "yaourt"): 125}


@lru_cache(maxsize=1)
def foods():
    rows = json.loads(DATA.read_text(encoding="utf-8"))
    by_name = {r[1]: r for r in rows}
    idx = []
    for r in rows:
        head = r[1].split(",")[0]
        idx.append((r, set(words(head)), set(words(r[1]))))
    alias = {}
    for k, name in ALIASES.items():
        if name not in by_name:
            raise KeyError(f"Ciqual : aliment introuvable « {name} »")
        alias[" ".join(words(k))] = by_name[name]
    return rows, {r[0]: r for r in rows}, idx, alias


def food_dict(r) -> dict:
    return {"code": r[0], "name": r[1], "kcal": r[2], "p": r[3], "g": r[4], "l": r[5]}


def _find_key(ws: list[str], table: dict):
    """Plus longue suite de mots de l'ingrédient présente dans la table."""
    best = None
    n = len(ws)
    for size in range(min(n, 5), 0, -1):
        for i in range(n - size + 1):
            k = " ".join(ws[i:i + size])
            if k in table:
                return k
    return best


STOP = {"de", "d", "du", "des", "la", "le", "les", "l", "a", "au", "aux", "en", "et", "ou", "un", "une",
        "frais", "fraiche", "fraiches", "bio", "gros", "grosse", "petit", "petite", "bel", "belle", "beau",
        "moyen", "moyenne", "environ", "rape", "rapee", "hache", "hachee", "emince", "eminces", "coupe",
        "coupee", "decoupe", "cube", "des", "rondelle", "tranche", "fine", "fin", "finement", "pour",
        "the", "selon", "gout", "facultatif", "optionnel", "bonne", "bon", "qualite", "maison"}


ARTICLES = {"de", "d", "du", "des", "la", "le", "les", "l", "a", "au", "aux", "en", "et", "ou", "un", "une"}


def match(name: str):
    """Aliment Ciqual le plus probable pour un nom d'ingrédient (ou None)."""
    rows, by_code, idx, alias = foods()
    ws = words(name)
    k = _find_key(ws, alias)
    if k:
        return alias[k]
    key = [w for w in ws if w not in STOP and len(w) > 2]
    if not key:
        return None
    best, score = None, 0.0
    for r, head, full in idx:
        hit_head = sum(1 for w in key if w in head)
        if not hit_head:
            continue
        hit_full = sum(1 for w in key if w in full)
        s = hit_head * 3 + hit_full - 0.15 * len(full) - 0.5 * len(head - set(key))
        low = r[1].lower()
        if "cru" in low or "aliment moyen" in low:
            s += 1
        if any(x in low for x in ("préemballé", "sandwich", "pizza", "fait maison", "prélevé", "infantile")):
            s -= 2
        if s > score:
            best, score = r, s
    return best


def grams_per_unit(name: str, unit: str):
    """Poids en g de « 1 unité » de l'ingrédient. None = inconnu."""
    ws = words(name)
    joined = " ".join(ws)
    u = norm(unit)
    if not u and ws and sing(ws[0]) in OTHER_UNIT_G and len(ws) > 1:   # « botte de radis », « sachet de levure »
        u = ws[0]
    if not u:
        k = _find_key(ws, PIECE_N())
        return float(PIECE_N()[k]) if k else None
    dens = next((dv for dk, dv in DENSITY.items() if dk in ws), 1.0)
    if u in UNIT_G or sing(u) in UNIT_G:
        g = UNIT_G.get(u, UNIT_G.get(sing(u)))
        return g * dens if u in ("ml", "cl", "dl", "l", "litre") else float(g)
    us = " ".join(sing(w) for w in u.split())
    for k, ml in SPOON.items():
        if us == k or us.replace(" ", "") == k.replace(" ", ""):
            return ml * dens
    first = sing(u.split()[0])
    for (unit_k, ing_k), g in SPECIAL.items():
        if first == unit_k and (" " + ing_k + " ") in (" " + joined + " "):
            return float(g)
    if first in OTHER_UNIT_G:
        return float(OTHER_UNIT_G[first])
    return None


@lru_cache(maxsize=1)
def PIECE_N():
    return {" ".join(words(k)): v for k, v in PIECE.items()}


def is_zero(name: str) -> bool:
    n = " ".join(words(name))
    return n in {" ".join(words(z)) for z in ZERO} or n.startswith(("sel ", "poivre ")) and "poivron" not in n and len(n) < 25


def analyse(items: list[dict]) -> list[dict]:
    """[{qty, unit, name, food?, g1?}] -> [{food, g1, zero}] (même ordre)."""
    _, by_code, _, _ = foods()
    out = []
    for it in items[:120]:
        name = str(it.get("name") or "")[:200]
        unit = str(it.get("unit") or "")[:30]
        code = it.get("food")
        r = by_code.get(int(code)) if isinstance(code, (int, float, str)) and str(code).isdigit() else None
        zero = r is None and is_zero(name)
        if r is None and not zero:
            r = match(name + (" en boite" if norm(unit).startswith(("boite", "conserve")) else ""))
        g1 = it.get("g1")
        try:
            g1 = float(g1) if g1 not in (None, "") else None
        except (TypeError, ValueError):
            g1 = None
        if g1 is None:
            g1 = grams_per_unit(name, unit)
        out.append({"food": food_dict(r) if r else None, "g1": g1, "zero": zero})
    return out


def search(q: str, limit: int = 30) -> list[dict]:
    ws = [w for w in words(q) if w not in ARTICLES]
    res = _search(ws, limit)
    while not res and len(ws) > 1:      # « crème fraîche » : on relâche le dernier mot
        ws = ws[:-1]
        res = _search(ws, limit)
    _, _, _, alias = foods()
    k = _find_key(words(q), alias)       # la correspondance habituelle en premier
    if k and len(k.split()) >= len([w for w in words(q) if w not in ARTICLES]):
        top = food_dict(alias[k])
        res = [top] + [f for f in res if f["code"] != top["code"]]
    return res[:limit]


def _search(ws: list[str], limit: int) -> list[dict]:
    rows, _, idx, _ = foods()
    if not ws:
        return []
    res = []
    for r, head, full in idx:
        first = words(r[1])[0] if r[1] else ""
        if all(any(f.startswith(w) for f in full) for w in ws):
            s = (sum(3 for w in ws if any(h.startswith(w) for h in head)) + sum(2 for w in ws if w in full)
                 - 0.1 * len(full) + (1 if "cru" in r[1].lower() else 0) + (4 if first.startswith(ws[0]) else 0))
            res.append((s, r))
    res.sort(key=lambda x: -x[0])
    return [food_dict(r) for _, r in res[:limit]]
