#!/usr/bin/env python3
"""Construit le catalogue belge hors ligne de Semainier depuis l'export public SAM v2.

    python3 -I build_catalog.py --export full.zip --export-version 12865

L'export complet se télécharge sur le portail SAM. Seul le fichier AMP-*.xml
est lu, à la volée (environ 30 secondes, sans extraction sur disque).
Sont retenus les conditionnements en vigueur, commercialisés et munis d'un code CNK pour l'officine.

Le script est volontairement strict : il s'arrête, sans toucher à la base existante, si le format change,
si un champ attendu manque ou si le nombre de conditionnements chute.
Python standard uniquement, aucun accès au réseau.
"""

import argparse
import datetime
import os
import re
import sqlite3
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from pathlib import Path

DEFAULT_OUTPUT = Path("catalog.sqlite")
SCHEMA_VERSION = 1
SOURCE = "SAM v2 – Source authentique des médicaments (Belgique)"

# Seuils de sécurité, calés sur l'export 12865 du 28.12.2026 (10 179 conditionnements).
MIN_PACKS = 9_500
MAX_DROP = 0.05            # baisse maximale par rapport à la base remplacée
MAX_INVALID_GTIN = 0.005   # part de codes à 14 chiffres dont la clé est fausse
MIN_SHARES = {"gtin": 0.70, "leaflet": 0.80, "ingredients": 0.95, "suggested_units": 0.45}

NS_EXPORT = "{urn:be:fgov:ehealth:samws:v2:export}"
NS_COMMON = "{urn:be:fgov:ehealth:samws:v2:actual:common}"
NS_CORE = "{urn:be:fgov:ehealth:samws:v2:core}"
NS_REF = "{urn:be:fgov:ehealth:samws:v2:refdata}"
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class FormatError(Exception):
    """L'export n'a plus la forme attendue."""


def check(condition, message):
    if not condition:
        raise FormatError(message)


# --- Lecture du XML -----------------------------------------------------------------------------

def current(element, day):
    """Bloc <Data> de `element` en vigueur le `day` (bornes incluses), ou None. Un bloc peut être vide."""
    found = []
    for data in element.findall(NS_EXPORT + "Data"):
        start, end = data.get("from"), data.get("to")
        check(start and DATE.fullmatch(start), f"<Data> sans date « from » valide dans {element.tag}")
        check(end is None or DATE.fullmatch(end), f"date « to » illisible dans {element.tag} : {end}")
        if start <= day and (end is None or end >= day):
            found.append(data)
    check(len(found) <= 1, f"plusieurs blocs <Data> en vigueur dans {element.tag} {element.attrib}")
    return found[0] if found else None


def text(element, path):
    """Texte à `path`, espaces regroupés, ou None s'il manque ou s'il est vide."""
    value = element.findtext(path)
    return " ".join(value.split()) or None if value else None


def required(element, path, where):
    value = text(element, path)
    check(value, f"champ obligatoire absent ({path.rpartition('}')[2]}) pour {where}")
    return value


def number(value):
    return format(float(value), ".10g")


def unit_label(unit):
    """Unité UCUM de SAM en clair : « [iU]/{dose} » → « IU/dose », « ug » → « µg »."""
    unit = re.sub(r"\.(?=[\[{])", " ", unit)
    unit = unit.replace("[iU]", "IU").replace("{unit}", "U").replace("mL", "ml").replace("uL", "µl")
    unit = unit.replace("%{vol}", "% v/v").replace("%{Weight}", "% w/w")
    unit = re.sub(r"\bug\b", "µg", unit).replace("umol", "µmol").replace("'", "-")
    return re.sub(r"[\[\]{}]", "", unit).strip()


def strength(data):
    """Dosage lisible d'un principe actif, ou None."""
    node = data.find(NS_COMMON + "Strength")
    if node is None:
        return None
    operator = required(node, NS_COMMON + "Operator", "un dosage")
    quantity, second = node.find(NS_COMMON + "Quantity"), node.find(NS_COMMON + "SecondQuantity")
    check(quantity is not None and quantity.get("unit"), "dosage sans quantité ou sans unité")
    first, unit = number(quantity.text), unit_label(quantity.get("unit"))
    if operator == "Between":
        check(second is not None, "dosage « Between » sans seconde borne")
        second_unit = unit_label(second.get("unit"))
        low = first if second_unit == unit else f"{first} {unit}"
        return f"{low} à {number(second.text)} {second_unit}"
    check(operator in ("=", ">", ">=", "+/-"), f"opérateur de dosage inconnu : {operator}")
    prefix = {"=": "", ">": "> ", ">=": "≥ ", "+/-": "± "}[operator]
    suffix = f"/{number(second.text)} {unit_label(second.get('unit'))}" if second is not None else ""
    return f"{prefix}{first} {unit}{suffix}"


def substance(data):
    name = data.find(f"{NS_EXPORT}Substance/{NS_REF}Name")
    check(name is not None, "principe actif sans nom de substance")
    return required(name, NS_CORE + "Fr", "une substance"), text(name, NS_CORE + "Nl")


def read_ingredients(component, day, medicine_name):
    """[(nom FR, dosage ou None, noms à indexer)] des principes actifs, dans l'ordre de l'export."""
    result = []
    for item in component.findall(NS_EXPORT + "RealActualIngredient"):
        data = current(item, day)
        if data is None:
            continue
        kind = required(data, NS_COMMON + "Type", "un ingrédient")
        check(kind in ("ACTIVE_SUBSTANCE", "EXCIPIENT"), f"type d'ingrédient inconnu : {kind}")
        if kind == "EXCIPIENT":
            continue
        # SAM décrit le sel (bésilate d'amlodipine) et parfois son équivalent (amlodipine), chacun avec
        # son dosage. On montre celui dont le dosage est écrit dans le nom du médicament, donc sur la boîte.
        candidates = [data] + [e for e in (current(q, day) for q in item.findall(NS_EXPORT + "RealActualIngredientEquivalent"))
                               if e is not None]
        described = [(substance(c), strength(c)) for c in candidates]
        # Homéopathie : la dilution (« 5 CH ») remplace un pourcentage sans signification.
        dilution = text(data, f"{NS_COMMON}AdditionalInformation/{NS_CORE}Fr")
        chosen = next((d for d in described if d[1] and re.search(rf"(?<![\d.,]){re.escape(d[1])}", medicine_name)), None) \
            or next((d for d in described if d[1]), described[0])
        names = [n for (fr, nl), _ in described for n in (fr, nl) if n]
        result.append((chosen[0][0], dilution or chosen[1], names))
    return result


def counted_unit(form):
    """Unité comptable (valeur de `DoseUnit` côté Swift) pour une forme pharmaceutique, sinon None."""
    lowered = form.lower()
    if "en sachet" in lowered:
        return "sachet"
    if lowered.startswith("comprimé"):
        return "tablet"
    if lowered.startswith(("gélule", "capsule")) or lowered.endswith("en gélule"):
        return "capsule"
    if lowered.startswith("suppositoire"):
        return "suppository"
    if lowered.startswith(("patch", "emplâtre")):
        return "patch"
    if lowered.startswith(("pastille", "gomme à mâcher", "lyophilisat", "ovule", "film orodispersible")):
        return "unit"
    return None


def content_units(pack, day):
    """Nombre d'unités comptées dans la description structurée des contenants (une plaquette-mois pour
    « 3 x 28 (21 + 7) »), ou None."""
    total = 0.0
    for component in pack.findall(NS_EXPORT + "AmppComponent"):
        data = current(component, day)
        if data is None or text(data, NS_COMMON + "ContentType") != "ACTIVE_COMPONENT":
            continue
        multiplier = 1
        for node in data.findall(NS_COMMON + "ContentMultiplier"):
            multiplier *= int(node.text)
        for equivalent in component.findall(NS_EXPORT + "AmppComponentEquivalent"):
            content = current(equivalent, day)
            node = content.find(NS_COMMON + "Content") if content is not None else None
            if node is not None and node.get("unit") == "{unit}":
                total += multiplier * float(node.text)
    return total or None


def suggest_units(pack_text, forms, structured, multiplier):
    """(nombre, unité). Le nombre n'est donné que si le texte et la description structurée concordent."""
    units = {counted_unit(form) for form in forms}
    unit = units.pop() if len(units) == 1 else None
    if unit is None:
        oral_liquid = all(f.startswith(("Sirop", "Solution buvable", "Suspension buvable")) and "gouttes" not in f for f in forms)
        return None, "milliliter" if oral_liquid and re.match(r"\d+(\.\d+)? ml\b", pack_text) else None
    # « 60 », « 90 (3 x 30) », « 3 x 28 (21 + 7) », « 30 + 1 x Inhaler » ; jamais « 10 ml » ni « 12 x (1 + 6) ».
    match = re.match(r"(\d+)(?: x (\d+))?(?= \(| \+ \d+ x [A-Z]|$)", pack_text)
    if not match:
        return None, unit
    count = int(match[1]) * int(match[2] or 1)
    return (count if structured and count in (structured, structured * multiplier) else None), unit


def valid_gtin(code):
    digits = [int(c) for c in code]
    return any(digits) and sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(digits)) % 10 == 0


def valid_cnk(code):
    """Sept chiffres dont le dernier est une clé de Luhn (vérifié sur la totalité de l'export)."""
    if not re.fullmatch(r"\d{7}", code):
        return False
    total = 0
    for index, char in enumerate(reversed(code)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def read_pack(pack, day, stats):
    """Conditionnement retenu, ou None s'il n'est pas en vigueur, pas commercialisé ou sans CNK officine."""
    cti = pack.get("ctiExtended")
    check(cti, "conditionnement sans ctiExtended")
    data = current(pack, day)
    if data is None:
        return None
    sales = [d for d in (current(c, day) for c in pack.findall(NS_EXPORT + "Commercialization")) if d is not None]
    if not sales or any(d.find(NS_COMMON + "EndOfCommercialization") is not None for d in sales):
        return None

    cnks = []
    for product in pack.findall(NS_EXPORT + "Dmpp"):
        environment = product.get("deliveryEnvironment")
        check(environment in ("P", "A", "H", "R"), f"circuit de délivrance inconnu : {environment}")
        check(product.get("codeType") == "CNK", f"type de code inconnu : {product.get('codeType')}")
        valid = current(product, day)
        if environment == "P" and valid is not None:
            check(valid_cnk(product.get("code") or ""), f"code CNK invalide : {product.get('code')}")
            cnks.append((valid.get("from"), product.get("code")))
    if not cnks:
        return None
    # Le code le plus récent est affiché ; tous sont reconnus.
    cnks = list(dict.fromkeys(code for _, code in sorted(cnks, reverse=True)))

    gtins = []
    for node in data.findall(NS_COMMON + "FMDProductCode"):
        code = (node.text or "").strip()
        check(re.fullmatch(r"\d{14}", code), f"FMDProductCode inattendu pour {cti} : {code!r}")
        stats["codes à 14 chiffres"] += 1
        if not any(c != "0" for c in code):
            stats["codes fictifs (que des zéros), écartés"] += 1
        elif valid_gtin(code):
            gtins.append(code)
        else:
            stats["codes à clé fausse, écartés"] += 1
            print(f"  code écarté, clé fausse : {code} (CNK {cnks[0]})")

    problem = next((d for d in (current(s, day) for s in pack.findall(NS_EXPORT + "SupplyProblem")) if d is not None), None)
    until = text(problem, NS_COMMON + "ExpectedEndOn") if problem is not None else None
    check(until is None or DATE.fullmatch(until), f"date de fin de rupture illisible : {until}")
    leaflet = text(data, f"{NS_COMMON}LeafletLink/{NS_CORE}Fr")
    check(leaflet is None or leaflet.startswith(("https://", "http://")), f"lien de notice inattendu : {leaflet}")
    return {
        "cti": cti, "cnks": cnks, "gtins": list(dict.fromkeys(gtins)),
        "pack_text": required(data, f"{NS_COMMON}PackDisplayValue/{NS_CORE}Fr", cti),
        "structured_units": content_units(pack, day),
        "pack_multiplier": int(text(data, NS_COMMON + "PackMultiplier") or 1),
        "leaflet_fr": leaflet, "supply_problem": int(problem is not None), "supply_problem_until": until,
    }


def read_medicine(amp, day, stats):
    """Conditionnements retenus d'un médicament (<Amp>)."""
    data = current(amp, day)
    if data is None:
        return []
    packs = [p for p in (read_pack(x, day, stats) for x in amp.findall(NS_EXPORT + "Ampp")) if p]
    if not packs:
        return []
    code = amp.get("code")
    name = required(data, f"{NS_COMMON}Name/{NS_CORE}Fr", code)
    kind = required(data, NS_COMMON + "MedicineType", code)
    check(kind in ("ALLOPATHIC", "HOMEOPATHIC"), f"type de médicament inconnu : {kind}")

    forms, forms_nl, ingredients = [], [], []
    for component in amp.findall(NS_EXPORT + "AmpComponent"):
        component_data = current(component, day)
        if component_data is None:
            continue
        form = component_data.find(f"{NS_EXPORT}PharmaceuticalForm/{NS_REF}Name")
        check(form is not None, f"forme pharmaceutique absente pour {code}")
        forms.append(required(form, NS_CORE + "Fr", code))
        forms_nl.append(required(form, NS_CORE + "Nl", code))
        ingredients += read_ingredients(component, day, name)
    check(forms, f"aucun composant en vigueur pour {code}")
    forms, forms_nl = list(dict.fromkeys(forms)), list(dict.fromkeys(forms_nl))
    shown = list(dict.fromkeys((fr, dose) for fr, dose, _ in ingredients))

    for pack in packs:
        units, unit = suggest_units(pack["pack_text"], forms, pack.pop("structured_units"), pack.pop("pack_multiplier"))
        pack.update({
            "name_fr": name, "name_nl": required(data, f"{NS_COMMON}Name/{NS_CORE}Nl", code),
            "form_fr": " + ".join(forms), "form_nl": " + ".join(forms_nl),
            "ingredients_fr": " + ".join(fr for fr, _ in shown) or None,
            # Aligné sur ingredients_fr ; « – » : dosage non fourni par SAM.
            "strengths": " + ".join(dose or "–" for _, dose in shown) if any(dose for _, dose in shown) else None,
            "suggested_units": units, "suggested_unit": unit, "medicine_type": kind,
            "search_ingredients": " ".join(dict.fromkeys(n for _, _, names in ingredients for n in names)),
        })
    return packs


def read_export(path):
    """(identifiant de l'export, jour de référence, conditionnements, statistiques)."""
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if re.fullmatch(r"AMP-\d+\.xml", n)]
        check(len(names) == 1, f"un seul fichier AMP-*.xml attendu, trouvé : {names}")
        with archive.open(names[0]) as stream:
            events = ET.iterparse(stream, events=("start", "end"))
            _, root = next(events)
            check(root.tag == NS_EXPORT + "ExportActualMedicines", f"racine XML inattendue : {root.tag}")
            check((root.get("version") or "").split(".")[0] == "6", f"version de format non prise en charge : {root.get('version')}")
            sam_id = root.get("SamId") or ""
            match = re.fullmatch(r"E\.(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", sam_id)
            check(match, f"SamId illisible : {sam_id!r}")
            # Les périodes sont évaluées au jour de l'export, jamais au jour du lancement : résultat reproductible.
            day = "-".join(match.groups()[:3])
            exported_at = f"{day}T{':'.join(match.groups()[3:])}"
            packs, stats = [], Counter()
            for event, element in events:
                if event == "end" and element.tag == NS_EXPORT + "Amp":
                    stats["médicaments lus"] += 1
                    packs += read_medicine(element, day, stats)
                    root.clear()
    stats["conditionnements retenus"] = len(packs)
    return exported_at, day, packs, stats


# --- Regroupement et contrôles ------------------------------------------------------------------

def merge_duplicates(packs):
    """SAM répète parfois une même boîte sous deux autorisations. Même CNK et mêmes informations affichées :
    une seule ligne, qui garde tous les codes. Tout le reste est conservé tel quel."""
    merged = {}
    for pack in sorted(packs, key=lambda p: p["cti"]):
        key = (pack["cnks"][0], pack["name_fr"], pack["form_fr"], pack["pack_text"])
        first = merged.setdefault(key, pack)
        if first is not pack:
            for field in ("cnks", "gtins"):
                first[field] = list(dict.fromkeys(first[field] + pack[field]))
            first["leaflet_fr"] = first["leaflet_fr"] or pack["leaflet_fr"]
            if pack["supply_problem"] and not first["supply_problem"]:
                first["supply_problem"], first["supply_problem_until"] = 1, pack["supply_problem_until"]
    return list(merged.values())


def check_volume(packs, stats, output, accept_drop):
    total = len(packs)
    check(total >= MIN_PACKS, f"{total} conditionnements seulement, {MIN_PACKS} attendus au minimum")
    shares = {
        "gtin": sum(bool(p["gtins"]) for p in packs), "leaflet": sum(bool(p["leaflet_fr"]) for p in packs),
        "ingredients": sum(bool(p["ingredients_fr"]) for p in packs),
        "suggested_units": sum(p["suggested_units"] is not None for p in packs),
    }
    for field, count in shares.items():
        print(f"  {field} : {count} ({count / total:.1%})")
        check(count / total >= MIN_SHARES[field], f"trop peu de conditionnements avec « {field} » : {count} sur {total}")
    check(any(p["supply_problem"] for p in packs), "aucune rupture en cours : champ SupplyProblem disparu ?")
    invalid = stats["codes à clé fausse, écartés"]
    check(invalid <= MAX_INVALID_GTIN * stats["codes à 14 chiffres"], f"trop de codes à clé fausse : {invalid}")
    if output.exists() and not accept_drop:
        with sqlite3.connect(f"{output.resolve().as_uri()}?mode=ro", uri=True) as old:
            previous = old.execute("SELECT count(*) FROM pack").fetchone()[0]
        old.close()
        check(total >= previous * (1 - MAX_DROP), f"chute de {previous} à {total} conditionnements (--accept-drop pour l'accepter)")


# --- Écriture de la base ------------------------------------------------------------------------

UNIT_ALIASES = {"µg": "ug", "μg": "ug", "mcg": "ug", "microgramme": "ug", "microgrammes": "ug", "microgram": "ug",
                "ui": "iu", "ie": "iu"}


def search_text(value):
    """Forme indexée. DOIT rester identique à `SearchText.normalize` (Swift).
    « Dafalgan 1.000mg » → « dafalgan 1000 mg », « 2,5 mg » → « 2.5 mg ». Les accents sont ôtés par SQLite."""
    def join(match):
        groups = re.split("[.,]", match[0])
        # Trois chiffres après chaque séparateur : milliers (« 25.000 »), sinon décimales (« 2,5 »).
        thousands = groups[0][0] != "0" and len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])
        return f" {('' if thousands else chr(0)).join(groups)} "

    value = re.sub(r"[0-9]+(?:[.,][0-9]+)*", join, unicodedata.normalize("NFC", value).lower())
    value = "".join(c if c in "0123456789\0" or unicodedata.category(c)[0] in "LM" else " " for c in value)
    words = []
    for word in value.replace("\0", ".").split():
        if word == "000" and words and words[-1].isdecimal():
            words[-1] += word  # « 25 000 »
        else:
            words.append(UNIT_ALIASES.get(word, word))
    return " ".join(words)


SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE pack(
    id INTEGER PRIMARY KEY,          -- ordre alphabétique, sert au tri des résultats
    cti TEXT NOT NULL UNIQUE,        -- identifiant stable du conditionnement
    cnk TEXT NOT NULL,
    name_fr TEXT NOT NULL, name_nl TEXT NOT NULL,
    form_fr TEXT NOT NULL, form_nl TEXT NOT NULL,
    ingredients_fr TEXT, strengths TEXT,
    pack_text TEXT NOT NULL,
    suggested_units INTEGER, suggested_unit TEXT,
    medicine_type TEXT NOT NULL,
    leaflet_fr TEXT,
    supply_problem INTEGER NOT NULL, supply_problem_until TEXT
);
-- CNK (7 chiffres) et GTIN (14 chiffres) ; une boîte peut avoir plusieurs codes, un code plusieurs boîtes.
CREATE TABLE code(value TEXT NOT NULL, pack_id INTEGER NOT NULL REFERENCES pack(id), PRIMARY KEY(value, pack_id)) WITHOUT ROWID;
CREATE INDEX code_pack ON code(pack_id);
CREATE VIRTUAL TABLE pack_search USING fts5(name, ingredients, content='', columnsize=0,
    tokenize="unicode61 remove_diacritics 2 tokenchars '.'");
"""
COLUMNS = ["cti", "cnk", "name_fr", "name_nl", "form_fr", "form_nl", "ingredients_fr", "strengths", "pack_text",
           "suggested_units", "suggested_unit", "medicine_type", "leaflet_fr", "supply_problem", "supply_problem_until"]


def write_database(packs, meta, output):
    """Écrit à côté puis remplace d'un coup : une erreur laisse l'ancienne base intacte."""
    def order(pack):
        plain = "".join(c for c in unicodedata.normalize("NFD", search_text(pack["name_fr"])) if not unicodedata.combining(c))
        # Nombres comparés comme des nombres : 5 mg avant 10 mg.
        parts = [(0, float(w), "") if re.fullmatch(r"\d+(\.\d+)?", w) else (1, 0.0, w) for w in plain.split()]
        return parts, pack["form_fr"], pack["suggested_units"] or 0, pack["pack_text"], pack["cti"]

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    db = sqlite3.connect(temporary)
    try:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO meta VALUES(?, ?)", meta.items())
        for identifier, pack in enumerate(sorted(packs, key=order), start=1):
            row = {**pack, "cnk": pack["cnks"][0]}
            db.execute(f"INSERT INTO pack(id, {', '.join(COLUMNS)}) VALUES({', '.join('?' * (len(COLUMNS) + 1))})",
                       [identifier] + [row[c] for c in COLUMNS])
            db.executemany("INSERT INTO code VALUES(?, ?)", [(c, identifier) for c in pack["cnks"] + pack["gtins"]])
            names = " ".join(dict.fromkeys([search_text(pack["name_fr"]), search_text(pack["name_nl"])]))
            db.execute("INSERT INTO pack_search(rowid, name, ingredients) VALUES(?, ?, ?)",
                       (identifier, names, search_text(pack["search_ingredients"])))
        db.execute("INSERT INTO pack_search(pack_search) VALUES('optimize')")
        db.commit()
        db.execute("VACUUM")
        check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "base SQLite incohérente")
        found = db.execute("SELECT count(*) FROM pack_search WHERE pack_search MATCH 'name : \"mg\"'").fetchone()[0]
        check(found > 0, "l'index de recherche est vide")
    except BaseException:
        db.close()
        temporary.unlink(missing_ok=True)
        raise
    db.close()
    os.replace(temporary, output)


def main():
    parser = argparse.ArgumentParser(description="Construit le catalogue belge hors ligne depuis l'export SAM v2.")
    parser.add_argument("--export", type=Path, required=True, help="archive ZIP « full » du portail SAM")
    parser.add_argument("--export-version", required=True, help="numéro de version affiché sur le portail (absent du fichier)")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--accept-drop", action="store_true", help="accepter une baisse de plus de 5 %% du nombre de boîtes")
    options = parser.parse_args()
    try:
        check(re.fullmatch(r"\d+", options.export_version), "--export-version doit être un nombre")
        exported_at, day, packs, stats = read_export(options.export)
        packs = merge_duplicates(packs)
        stats["lignes après regroupement"] = len(packs)
        stats["ruptures en cours"] = sum(p["supply_problem"] for p in packs)
        for label, value in stats.items():
            print(f"  {label} : {value}")
        check_volume(packs, stats, options.output, options.accept_drop)
        write_database(packs, {
            "schema_version": str(SCHEMA_VERSION), "source": SOURCE, "export_version": options.export_version,
            "exported_at": exported_at, "export_date": day, "language": "fr",
            "generated_on": datetime.date.today().isoformat(), "pack_count": str(len(packs)),
        }, options.output)
    except (FormatError, ET.ParseError, zipfile.BadZipFile, zlib.error, OSError, sqlite3.Error, ValueError) as error:
        sys.exit(f"ÉCHEC, base inchangée : {error}")
    print(f"{options.output} : {len(packs)} conditionnements, {options.output.stat().st_size / 1e6:.1f} Mo")


if __name__ == "__main__":
    main()
