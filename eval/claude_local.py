"""
Moteur Claude sur le banc d'évaluation, sans serveur ni GPU : même prétraitement que le service IA
(recadrage des photos, mesures de qualité), puis moteur_claude.generer_rapport. Sorties au format de
run_eval.py (examen_NN.json + compte rendu), notables ensuite avec `run_eval.py noter`.

   python eval/claude_local.py --zips ../evaluation/zips --refs ../evaluation/references.json \
          --sortie ../evaluation/resultats/claude [--examens 2,5,9]

Clé : ANTHROPIC_API_KEY dans l'environnement, ou dans le .env à la racine du projet.
Pas de contrôle de région BioMedCLIP ici : toutes les images du dossier sont lues.
"""
import argparse
import io
import json
import os
import pathlib
import re
import sys
import time
import zipfile

RACINE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RACINE / "ai-service"))
from PIL import Image as PILImage, ImageOps  # noqa: E402

import moteur_claude  # noqa: E402
from pretraitement import carre_noir, mesures_qualite, recadrer_photo  # noqa: E402

EXT_IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def charger_cle():
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    env = RACINE / ".env"
    for ligne in env.read_text(encoding="utf-8").splitlines() if env.exists() else []:
        if ligne.startswith("ANTHROPIC_API_KEY="):
            os.environ["ANTHROPIC_API_KEY"] = ligne.split("=", 1)[1].strip().strip('"')
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY introuvable (environnement ou .env)")


def photos_du_zip(chemin):
    """[(image 896 px, nom)] et infos de qualité, dans l'ordre du ZIP (comme app.charger_fichier)."""
    images, infos = [], []
    with zipfile.ZipFile(chemin) as z:
        for i in z.infolist():
            if i.is_dir() or os.path.splitext(i.filename.lower())[1] not in EXT_IMAGES:
                continue
            img = ImageOps.exif_transpose(PILImage.open(io.BytesIO(z.read(i)))).convert("RGB")
            q = {"photo": True, "resolution": img.size, "ecartee": False}
            img, q["recadree"] = recadrer_photo(img)
            img = carre_noir(img)
            img.thumbnail((896, 896), PILImage.LANCZOS)
            images.append((img, os.path.basename(i.filename)))
            infos.append({**q, **mesures_qualite(img)})
    return images, infos


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--zips", required=True)
    p.add_argument("--refs", required=True)
    p.add_argument("--sortie", required=True)
    p.add_argument("--examens", type=lambda v: [int(x) for x in v.split(",")], default=None)
    args = p.parse_args()
    charger_cle()
    refs = json.loads(pathlib.Path(args.refs).read_text(encoding="utf-8"))
    sortie = pathlib.Path(args.sortie)
    sortie.mkdir(parents=True, exist_ok=True)
    for z in sorted(pathlib.Path(args.zips).glob("examen_*.zip")):
        n = int(re.search(r"(\d+)", z.stem).group(1))
        if args.examens and n not in args.examens:
            continue
        ref = refs.get(str(n), {})
        images, infos = photos_du_zip(z)
        t0 = time.time()
        try:
            texte, valide, alertes, lues, brut, brute = moteur_claude.generer_rapport(
                images, range(len(images)), ref.get("region", "general"), ref.get("modalite", "Scanner"),
                indication=ref.get("indication", ""), question=ref.get("question", ""), infos=infos)
        except Exception as e:  # HTTPException du moteur : on passe à l'examen suivant
            print(f"examen {n} : erreur {getattr(e, 'detail', e)}")
            continue
        res = {"rapport": texte, "rapport_json": valide, "alertes_validation": alertes, "sortie_brute": brut,
               "sortie_modele": brute, "coupes_analysees": lues, "nb_images": len(images),
               "modele": moteur_claude.MODELE, "duree_s": round(time.time() - t0, 1)}
        (sortie / f"examen_{n:02d}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        (sortie / f"examen_{n:02d}_compte_rendu.txt").write_text(texte, encoding="utf-8")
        print(f"examen {n} : {res['duree_s']} s, {len(lues)} coupes, {len(valide['anomalies'])} anomalie(s)", flush=True)


if __name__ == "__main__":
    main()
