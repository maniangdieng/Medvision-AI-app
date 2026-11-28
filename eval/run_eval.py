"""
Banc d'évaluation reproductible : à lancer avant et après chaque modification du service IA.

1) Analyser des examens (appel direct du service IA, sans passer par le backend) :
   python eval/run_eval.py analyser --url https://xxx.trycloudflare.com --cle "$AI_API_KEY" \
          --zips ../evaluation/zips --refs ../evaluation/references.json --sortie ../evaluation/resultats/v15
2) Noter un ou plusieurs lots (JSON du service, ou anciens comptes rendus texte .md/.txt) :
   python eval/run_eval.py noter --refs ../evaluation/references.json \
          --lots avant=../evaluation/resultats/v1 apres=../evaluation/resultats/v15

Référence (JSON) : {"1": {"region": "rachis", "anomalies": [{"concept": "hernie_discale", "cote": "droit"}]}, ...}
Les concepts sont ceux de ai-service/rapport.py (CONCEPTS). Un examen sans anomalie de référence est « normal ».
Sorties : <lot>/metriques.csv par examen, et resume.md comparant les lots.
"""
import argparse
import csv
import json
import pathlib
import re
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "ai-service"))
from rapport import PARENTS, concepts, sans_accents  # noqa: E402


def avec_parents(cs):
    return set(cs) | {PARENTS[c] for c in cs if c in PARENTS}


def cote_de(texte):
    t = sans_accents(texte or "")
    if "bilateral" in t:
        return "bilatéral"
    d, g = bool(re.search(r"\bdroit", t)), bool(re.search(r"\bgauche", t))
    return "droit" if d and not g else "gauche" if g and not d else ""


# ─── Lecture des prédictions ────────────────────────────────────────────────
def predictions_json(r):
    """Anomalies retenues du JSON validé : [(concepts, côté)]."""
    rj, obs = r["rapport_json"], r["rapport_json"]["observations"]
    out = []
    for a in rj["anomalies"]:
        o = obs[a["observation_ref"]]
        out.append((avec_parents(concepts(a["libelle"] + " " + o["description"])), o["cote"] or cote_de(a["libelle"])))
    return out, bool(rj.get("incoherent"))


def predictions_texte(texte):
    """Ancien format texte : lignes numérotées de ANOMALIES DÉTECTÉES et IMPRESSION DIAGNOSTIQUE."""
    out = []
    for rubrique in ("ANOMALIES D", "IMPRESSION DIAGNOSTIQUE"):
        m = re.search(r"\*\*" + rubrique + r"[^*]*\*\*\s*:?(.*?)(?=\n\*\*|\Z)", texte, re.S)
        for ligne in (m.group(1).splitlines() if m else []):
            ligne = ligne.strip(" -*\t")
            cs = concepts(ligne)
            if cs and not re.search(r"aucune anomalie", sans_accents(ligne)):
                out.append((avec_parents(cs), cote_de(ligne)))
    # La même lésion figure dans les deux rubriques : on ne la compte qu'une fois
    uniques = {}
    for cs, cote in out:
        uniques.setdefault(frozenset(cs), (cs, cote))
    return list(uniques.values()), False


def charger_lot(dossier):
    """{numéro d'examen: (prédictions, incohérent, durée)} depuis examen_NN.json ou des .md/.txt numérotés."""
    lot = {}
    for f in sorted(pathlib.Path(dossier).iterdir()):
        n = re.search(r"(\d+)", f.stem)
        if not n:
            continue
        if f.suffix == ".json":
            r = json.loads(f.read_text(encoding="utf-8"))
            if "rapport_json" not in r:
                continue
            preds, inc = predictions_json(r)
            lot[int(n.group(1))] = (preds, inc, r.get("duree_s"))
        elif f.suffix in (".md", ".txt") and int(n.group(1)) not in lot:  # le JSON, plus précis, prime
            preds, inc = predictions_texte(f.read_text(encoding="utf-8"))
            lot[int(n.group(1))] = (preds, inc, None)
    return lot


# ─── Notation ───────────────────────────────────────────────────────────────
def noter_examen(ref, preds):
    attendues = ref["anomalies"]
    trouvees, cotes_ok, cotes_total = 0, 0, 0
    utilisees = set()
    for a in attendues:
        for k, (cs, cote) in enumerate(preds):
            if a["concept"] in cs:
                trouvees += 1
                utilisees.add(k)
                if a.get("cote"):
                    cotes_total += 1
                    cotes_ok += cote == a["cote"]
                break
    refs = avec_parents({a["concept"] for a in attendues})
    # Faux positif : une anomalie prédite sans aucun rapport avec la référence
    fp = sum(1 for k, (cs, _) in enumerate(preds) if k not in utilisees and not (cs & refs))
    return {"attendues": len(attendues), "trouvees": trouvees, "faux_positifs": fp, "predites": len(preds),
            "cotes_ok": cotes_ok, "cotes_total": cotes_total, "normal": not attendues,
            "normal_ok": (not attendues) and not preds}


def noter_lot(refs, lot, sortie):
    lignes = []
    for n, ref in sorted(((k, v) for k, v in refs.items() if k.isdigit()), key=lambda x: int(x[0])):
        if ref.get("a_completer") or int(n) not in lot:
            continue
        preds, inc, duree = lot[int(n)]
        m = noter_examen(ref, preds)
        lignes.append({"examen": int(n), "region": ref["region"], **m, "incoherent": inc, "duree_s": duree})
    with open(pathlib.Path(sortie) / "metriques.csv", "w", newline="", encoding="utf-8") as f:
        if lignes:
            w = csv.DictWriter(f, fieldnames=list(lignes[0]))
            w.writeheader()
            w.writerows(lignes)
    att = sum(x["attendues"] for x in lignes)
    normaux = [x for x in lignes if x["normal"]]
    cot = sum(x["cotes_total"] for x in lignes)
    durees = [x["duree_s"] for x in lignes if x["duree_s"]]
    pct = lambda a, b: f"{100 * a / b:.0f} %" if b else "—"
    return {
        "examens notés": len(lignes),
        "sensibilité (anomalies de référence retrouvées)": pct(sum(x["trouvees"] for x in lignes), att),
        "spécificité (examens normaux rendus normaux)": pct(sum(x["normal_ok"] for x in normaux), len(normaux)),
        "faux positifs sur examens normaux": sum(x["faux_positifs"] for x in normaux),
        "faux positifs au total": sum(x["faux_positifs"] for x in lignes),
        "exactitude de la latéralité": pct(sum(x["cotes_ok"] for x in lignes), cot),
        "comptes rendus incohérents": pct(sum(x["incoherent"] for x in lignes), len(lignes)),
        "durée moyenne par examen": f"{sum(durees) / len(durees):.0f} s" if durees else "—",
    }


# ─── Analyse via le service IA ──────────────────────────────────────────────
def analyser(args):
    import requests
    refs = json.loads(pathlib.Path(args.refs).read_text(encoding="utf-8"))
    sortie = pathlib.Path(args.sortie)
    sortie.mkdir(parents=True, exist_ok=True)
    print(requests.get(f"{args.url}/health", timeout=30).json())
    for z in sorted(pathlib.Path(args.zips).glob("examen_*.zip")):
        n = int(re.search(r"(\d+)", z.stem).group(1))
        if args.examens and n not in args.examens:
            continue
        ref = refs.get(str(n), {})
        t0 = time.time()
        cle = {"X-API-Key": args.cle}
        # Tâche de fond : le tunnel Cloudflare coupe les requêtes de plus de 100 s
        donnees = {"region": ref.get("region", ""), "modalite": ref.get("modalite", "Scanner"),
                   "indication": ref.get("indication", "") if args.avec_indication else "", "nb_coupes": args.nb_coupes}
        if args.prompt_local:
            # Prompt de lecture construit avec le rapport.py LOCAL : on essaie une variante sans redémarrer le serveur
            import zipfile
            from rapport import prompt_lecture
            nb = sum(1 for i in zipfile.ZipFile(z).infolist() if not i.is_dir())
            donnees["prompt_test"] = prompt_lecture(ref.get("region", "general"), donnees["modalite"], nb,
                                                    ["<<COUPES>>"], donnees["indication"])
        r = requests.post(f"{args.url}/analyze/tache", headers=cle,
                          files={"files": (z.name, z.read_bytes(), "application/zip")}, data=donnees, timeout=120)
        if r.status_code != 200:
            print(f"examen {n} : erreur {r.status_code} {r.text[:200]}")
            continue
        tache = r.json()["tache"]
        while True:
            time.sleep(5)
            try:
                etat = requests.get(f"{args.url}/tache/{tache}", headers=cle, timeout=60).json()
            except requests.RequestException:
                continue  # coupure passagère du tunnel
            if etat.get("etat") != "en_cours":
                break
        if etat.get("etat") != "termine":
            print(f"examen {n} : erreur {etat.get('code')} {etat.get('detail')}")
            continue
        res = etat["resultat"]
        res["duree_s"] = round(time.time() - t0, 1)
        (sortie / f"examen_{n:02d}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        (sortie / f"examen_{n:02d}_compte_rendu.txt").write_text(res["rapport"], encoding="utf-8")
        print(f"examen {n} : {res['duree_s']} s, coupes {res['coupes_analysees']}, "
              f"{len(res['rapport_json']['anomalies'])} anomalie(s), {len(res['alertes_validation'])} correction(s)")


def noter(args):
    refs = json.loads(pathlib.Path(args.refs).read_text(encoding="utf-8"))
    resultats = {}
    for lot in args.lots:
        nom, _, dossier = lot.partition("=")
        resultats[nom] = noter_lot(refs, charger_lot(dossier), dossier)
    noms = list(resultats)
    lignes = ["| Métrique | " + " | ".join(noms) + " |", "|---|" + "---|" * len(noms)]
    for cle in resultats[noms[0]]:
        lignes.append(f"| {cle} | " + " | ".join(str(resultats[n][cle]) for n in noms) + " |")
    resume = "\n".join(lignes)
    pathlib.Path(args.refs).with_name("resume_evaluation.md").write_text(resume + "\n", encoding="utf-8")
    print(resume)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="cmd", required=True)
    a = s.add_parser("analyser")
    a.add_argument("--url", required=True)
    a.add_argument("--cle", required=True)
    a.add_argument("--zips", required=True)
    a.add_argument("--refs", required=True)
    a.add_argument("--sortie", required=True)
    a.add_argument("--examens", type=lambda v: [int(x) for x in v.split(",")], default=None)
    a.add_argument("--avec-indication", action="store_true", help="transmettre l'indication de la référence")
    a.add_argument("--prompt-local", action="store_true", help="envoyer le prompt du rapport.py local (essai)")
    a.add_argument("--nb-coupes", type=int, default=0, help="coupes montrées à MedGemma (0 = réglage du serveur)")
    n = s.add_parser("noter")
    n.add_argument("--refs", required=True)
    n.add_argument("--lots", nargs="+", required=True, help="nom=dossier")
    args = p.parse_args()
    analyser(args) if args.cmd == "analyser" else noter(args)
