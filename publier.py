#!/usr/bin/env python3
"""Prépare une nouvelle version du catalogue si SAM en propose une.

    python3 publier.py --sortie publication --precedent precedent

`precedent` : fichiers de la dernière publication (peut être vide). Écrit dans `publication` la base et son manifeste,
ou rien si la dernière version est déjà publiée. Python standard uniquement.
"""

import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

BASE = "https://www.vas.ehealth.fgov.be/websamcivics/samcivics/download/"
XSD = 6
MANIFEST = "catalogue-1.json"  # 1 : version du schéma, attendue par l'app


def fetch(path):
    return urllib.request.urlopen(urllib.request.Request(BASE + path, headers={"User-Agent": "catalogue-builder"}), timeout=120)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sortie", type=Path, required=True)
    parser.add_argument("--precedent", type=Path, required=True)
    parser.add_argument("--export", type=Path, help="archive déjà téléchargée, pour un essai")
    options = parser.parse_args()

    with fetch(f"samv2-full-getLastVersion?xsd={XSD}") as response:
        version = response.read(64).decode("ascii").strip()
    if not version.isdigit():
        sys.exit(f"Numéro de version illisible : {version!r}")
    old_manifest = options.precedent / MANIFEST
    previous = json.loads(old_manifest.read_text()) if old_manifest.exists() else None
    if previous and int(previous["exportVersion"]) >= int(version):
        print(f"Export {version} : déjà publié.")
        return

    options.sortie.mkdir(parents=True, exist_ok=True)
    database = options.sortie / f"catalog-{version}.sqlite"
    if previous:
        # Le constructeur compare le nombre de boîtes avec la base qu'il remplace.
        shutil.copy(options.precedent / previous["file"], database)
    with tempfile.TemporaryDirectory() as folder:
        archive = options.export or Path(folder) / "full.zip"
        if not options.export:
            with fetch(f"samv2-download?type=FULL&xsd={XSD}&version={version}") as response, archive.open("wb") as file:
                shutil.copyfileobj(response, file)
        subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("build_catalog.py")), "--export", str(archive),
                        "--export-version", version, "--output", str(database)], check=True)

    db = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    meta = dict(db.execute("SELECT key, value FROM meta"))
    db.close()
    if previous and meta["export_date"] < previous["exportDate"]:
        sys.exit("Export plus ancien que la dernière publication.")
    content = database.read_bytes()
    (options.sortie / MANIFEST).write_text(json.dumps({
        "schemaVersion": meta["schema_version"], "exportVersion": version, "exportDate": meta["export_date"],
        "packCount": int(meta["pack_count"]), "file": database.name, "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }, indent=2) + "\n")
    print(f"Export {version} du {meta['export_date']} prêt.")


if __name__ == "__main__":
    main()
