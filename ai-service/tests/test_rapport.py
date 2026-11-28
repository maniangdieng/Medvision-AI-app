"""Tests du validateur, reconstruits à partir des erreurs relevées par l'hôpital sur l'évaluation des 10 examens."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from rapport import (concepts, construire_prompt, extraire_json, prompt_lecture, qualite_images,  # noqa: E402
                     rendre_texte, valider)


def obs(structure, normal, description, coupes=(), cote=""):
    return {"structure": structure, "coupes": list(coupes), "cote": cote, "normal": normal, "description": description}


# ── Examen 2 : scanner cérébral normal, l'ancien rapport concluait à un hématome sous-dural et une métastase ──
EXAMEN_2 = {
    "observations": [
        obs("Parenchyme cérébral", True, "Densité normale, différenciation substance blanche / grise conservée.", [3, 8]),
        obs("Système ventriculaire", True, "Ventricules de taille normale.", [3]),
        obs("Ligne médiane", True, "En place.", [3]),
        obs("Espaces extra-axiaux (sous-duraux et extra-duraux)", True, "Pas de collection.", [8]),
        obs("Sillons et espaces sous-arachnoïdiens", True, "Sillons normaux.", [8]),
    ],
    "anomalies": [{"libelle": "Hématome sous-dural", "observation_ref": 4, "confiance": "elevee"}],
    "conclusion": ["Hématome sous-dural gauche.", "Métastase cérébrale probable."],
    "recommandations": ["IRM cérébrale."],
}


def test_examen_2_normal_sans_pathologie_inventee():
    r, alertes, incoherent = valider(EXAMEN_2, "cerveau", "Scanner", [3, 8])
    assert r["anomalies"] == []
    assert r["conclusion"] == ["Pas d'anomalie visible sur les coupes fournies."]
    texte = rendre_texte(r, "Scanner", "cerveau", "", 10, [3, 8])
    assert "sous-dural" not in texte.split("**IMPRESSION DIAGNOSTIQUE**")[1].lower()
    assert "métastase" not in texte.lower()
    assert any("sans observation anormale" in a for a in alertes)


def test_contradiction_sillons_normaux_et_hematome():
    brut = json.loads(json.dumps(EXAMEN_2))
    brut["observations"].append(obs("Espaces extra-axiaux (sous-duraux et extra-duraux)", False,
                                    "Collection hyperdense en croissant de la convexité.", [8], "gauche"))
    brut["anomalies"] = [{"libelle": "Hématome sous-dural", "observation_ref": 5, "confiance": "elevee"}]
    r, alertes, incoherent = valider(brut, "cerveau", "Scanner", [3, 8])
    assert incoherent and r["incoherent"]
    assert "INCOHÉRENT" in rendre_texte(r, "Scanner", "cerveau", "", 10, [3, 8])


# ── Examen 10 : normal ; méningiome cité sur la coupe 9 jamais montrée au modèle, en double ──
EXAMEN_10 = {
    "observations": [
        obs("Parenchyme cérébral", False, "Lésion extra-axiale arrondie évoquant un méningiome.", [9]),
        obs("Système ventriculaire", True, "Normal.", [4, 14]),
    ],
    "anomalies": [{"libelle": "Méningiome", "observation_ref": 0, "confiance": "faible"},
                  {"libelle": "Méningiome", "observation_ref": 7, "confiance": "elevee"}],
    "conclusion": ["Méningiome de la convexité.", "Méningiome."],
    "recommandations": [],
}


def test_examen_10_coupe_non_vue_et_doublon():
    r, alertes, _ = valider(EXAMEN_10, "cerveau", "Scanner", [4, 14])
    assert all(9 not in o["coupes"] for o in r["observations"])
    assert any("Coupe 9" in a for a in alertes)
    assert r["anomalies"] == []                       # confiance faible : pas en conclusion, l'autre sans observation
    assert [a["libelle"] for a in r["a_verifier"]] == ["Méningiome"]
    # Ni « normal » affirmé, ni méningiome en conclusion (faux positif relevé par l'hôpital) : le doute est dit
    assert r["conclusion"][0].startswith("Aucune anomalie affirmée par l'IA")
    assert "méningiome" not in " ".join(r["conclusion"]).lower()
    assert "Image(s) douteuse(s)" in rendre_texte(r, "Scanner", "cerveau", "", 19, [4, 14])


# ── Examen 7 : dossier mixte, « anévrisme aortique + occlusion intestinale » sans rapport avec l'image ──
EXAMEN_7 = {
    "observations": [
        obs("Aorte et vaisseaux", True, "Aorte de calibre normal.", [3]),
        obs("Tube digestif", True, "Pas de distension des anses.", [3]),
        obs("Reins et voies urinaires", False, "Rein droit de taille normale, cavités légèrement dilatées.", [3], "droit"),
    ],
    "anomalies": [{"libelle": "Anévrisme de l'aorte abdominale", "observation_ref": 0, "confiance": "elevee"},
                  {"libelle": "Occlusion intestinale", "observation_ref": 1, "confiance": "moyenne"},
                  {"libelle": "Dilatation des cavités rénales droites", "observation_ref": 2, "confiance": "moyenne"}],
    "conclusion": ["Anévrisme aortique.", "Occlusion intestinale.", "Dilatation des cavités pyélocalicielles droites."],
    "recommandations": ["Avis urologique."],
}


def test_examen_7_labels_sans_lien_supprimes():
    r, alertes, _ = valider(EXAMEN_7, "abdomen", "Scanner", [3, 8])
    assert [a["libelle"] for a in r["anomalies"]] == ["Dilatation des cavités rénales droites"]
    assert r["conclusion"] == ["Dilatation des cavités pyélocalicielles droites."]
    texte = rendre_texte(r, "Scanner", "abdomen", "", 11, [3, 8],
                         alertes_dossier=["Dossier hétérogène : 4 image(s) d'une autre région exclues."])
    assert "anévrisme" not in texte.lower().split("**anomalies")[1]
    assert "Dossier hétérogène" in texte


def test_vocabulaire_irm_retire_du_scanner_et_technique_factuelle():
    brut = {"observations": [obs("Parenchyme cérébral", True, "Hyposignal T1 normal. Pas de lésion.", [2])],
            "anomalies": [], "conclusion": [], "recommandations": []}
    r, alertes, _ = valider(brut, "cerveau", "Scanner", [2])
    assert r["observations"][0]["description"] == "Pas de lésion."
    texte = rendre_texte(r, "Scanner", "cerveau", "", 10, [2])
    assert "T1" not in texte and "épaisseur" not in texte.lower()
    assert "coupes analysées : 2" in texte


def test_structures_manquantes_non_evaluables_rachis():
    brut = {"observations": [obs("Étage L4-L5", False, "Hernie discale foraminale.", [5], "droite")],
            "anomalies": [{"libelle": "Hernie discale L4-L5 foraminale droite", "observation_ref": 0,
                           "confiance": "elevee"}],
            "conclusion": ["Hernie discale L4-L5 foraminale droite."], "recommandations": []}
    r, _, incoherent = valider(brut, "rachis", "Scanner", [1, 5])
    noms = [o["structure"] for o in r["observations"]]
    for etage in ("Étage L1-L2", "Étage L3-L4", "Étage L5-S1"):
        assert etage in noms
    assert r["observations"][0]["cote"] == "droit"
    assert not incoherent


def test_cote_inconnu_devient_a_confirmer():
    brut = {"observations": [obs("Foie", False, "Masse du lobe droit.", [1], "antérieur")],
            "anomalies": [{"libelle": "Masse hépatique", "observation_ref": 0, "confiance": "elevee"}],
            "conclusion": ["Masse hépatique."], "recommandations": []}
    r, _, _ = valider(brut, "abdomen", "Scanner", [1])
    assert r["observations"][0]["cote"] == "à confirmer"
    assert "latéralité à confirmer" in rendre_texte(r, "Scanner", "abdomen", "", 10, [1])


def test_conclusion_normale_avec_anomalie_est_incoherente():
    brut = {"observations": [obs("Foie", False, "Volumineuse masse hépatique hétérogène.", [1])],
            "anomalies": [{"libelle": "Masse hépatique", "observation_ref": 0, "confiance": "elevee"}],
            "conclusion": ["Pas d'anomalie visible."], "recommandations": []}
    r, _, incoherent = valider(brut, "abdomen", "Scanner", [1])
    assert incoherent
    assert r["conclusion"] == ["Masse hépatique"]


def test_concepts_negations_et_effet_de_masse():
    assert concepts("Pas d'hématome sous-dural, sans effet de masse.") == set()
    assert "hematome_sous_dural" in concepts("Hématome sous-dural gauche de 8 mm.")
    assert "hernie_discale" in concepts("hernie discale foraminale droite")


def test_extraire_json_entoure_de_texte():
    t = 'Voici le rapport :\n```json\n{"observations": [], "anomalies": [], "conclusion": ["a {b}"]}\n```'
    assert extraire_json(t)["conclusion"] == ["a {b}"]
    assert extraire_json("pas de json") is None
    assert extraire_json('{"a": 1') is None


def test_prompt_contient_convention_et_coupes():
    p = construire_prompt("rachis", "Scanner", 10, [1, 5], indication="Lombosciatalgie L5 droite")
    assert "DROITE de l'image est le côté GAUCHE" in p
    assert "Étage L4-L5" in p and "Lombosciatalgie" in p and "1, 5" in p


def test_examen_9_observation_anormale_oubliee_dans_anomalies():
    """MedGemma décrit l'hyperdensité dans les observations mais laisse « anomalies » vide."""
    desc = "Hyperdensité dans le lobe temporal, possible hémorragie"
    brut = {"observations": [obs("Parenchyme cérébral", False, desc, [2, 3], "gauche"),
                             obs("Système ventriculaire", True, "Ventricules de taille normale", [2]),
                             obs("Espaces extra-axiaux (sous-duraux et extra-duraux)", False, desc, [2], "gauche")],
            "anomalies": [], "conclusion": ["Pas d'anomalie visible sur les coupes fournies."], "recommandations": []}
    r, alertes, incoherent = valider(brut, "cerveau", "Scanner", [2, 3])
    assert [a["libelle"] for a in r["anomalies"]] == [desc]  # une seule fois malgré les deux structures
    assert r["conclusion"] == [desc]
    assert incoherent and any("reprise" in a for a in alertes)


def test_extraire_json_crochet_oublie():
    """Sortie réelle de l'examen 9 : la liste des recommandations n'est pas refermée."""
    texte = ('JSON :\n{"observations": [{"structure": "Parenchyme cérébral", "normal": false, "description": "x"}],\n'
             ' "anomalies": [],\n "conclusion": ["Hématome"],\n "recommandations": ["Suivi"}\n}')
    obj = extraire_json(texte)
    assert obj["observations"][0]["structure"] == "Parenchyme cérébral"
    assert obj["recommandations"] == ["Suivi"]


def test_doute_ecrit_dans_la_conclusion_au_lieu_de_normal():
    """Une anomalie de confiance faible ne disparaît pas derrière « Pas d'anomalie »."""
    brut = {"observations": [obs("Parenchyme cérébral", False, "Hypodensité temporale, indéterminée", [4]),
                             obs("Fosse postérieure", None, "indéterminé", [4])],
            "anomalies": [{"libelle": "Hypodensité temporale", "observation_ref": 0, "confiance": "faible"}],
            "conclusion": ["Pas d'anomalie visible sur les coupes fournies."], "recommandations": []}
    r, _, _ = valider(brut, "cerveau", "Scanner", [4])
    assert r["conclusion"][0].startswith("Aucune anomalie affirmée par l'IA")
    assert [a["libelle"] for a in r["a_verifier"]] == ["Hypodensité temporale"]
    assert "Indéterminé à la lecture automatique : Fosse postérieure." in r["conclusion"]


def test_examen_1_doute_nomme_en_conclusion_avec_claude():
    """Moteur Claude : le débord discal de confiance faible est cité en conclusion, pas seulement en bas."""
    brut = {"anomalies": [{"structure": "Étage L4-L5", "coupes": [3, 5], "cote": "bilatéral", "confiance": "faible",
                           "description": "Débord discal postérieur diffus. Analyse gênée par l'obliquité."}],
            "normales": ["Canal rachidien"], "indeterminees": [], "conclusion": [], "recommandations": []}
    r, _, _ = valider(brut, "rachis", "Scanner", [3, 5], nommer_douteux=True)
    assert r["conclusion"][0].startswith("Aucune anomalie affirmée avec certitude")
    assert "Aspect douteux à confirmer — Étage L4-L5, bilatéral : Débord discal postérieur diffus." in r["conclusion"]
    texte = rendre_texte(r, "Scanner", "rachis", "", 2, [3, 5])
    assert "(Douteux, à confirmer) Débord discal" in texte
    assert "Image(s) douteuse(s) non retenues" not in texte


def test_reponse_a_la_question_gardee_meme_negative():
    brut = {"anomalies": [{"structure": "Étage L5-S1", "coupes": [1], "cote": "à confirmer", "confiance": "faible",
                           "description": "Possible discret débord discal."}],
            "normales": ["Canal rachidien"], "indeterminees": [],
            "conclusion": ["Réponse à la question : aucune hernie discale ni conflit radiculaire L5 droit visible."],
            "recommandations": []}
    r, _, _ = valider(brut, "rachis", "Scanner", [1], nommer_douteux=True)
    assert r["conclusion"][-1].startswith("Réponse à la question : aucune hernie")


def test_indication_absente_signalee():
    brut = {"anomalies": [], "normales": ["Parenchyme cérébral"], "indeterminees": [],
            "conclusion": ["Pas d'anomalie visible sur les coupes fournies."], "recommandations": []}
    r, _, _ = valider(brut, "cerveau", "Scanner", [1])
    sans = rendre_texte(r, "Scanner", "cerveau", "", 1, [1])
    assert "Non renseignée. L'absence d'indication clinique peut altérer le résultat" in sans
    assert "Indication clinique absente" in sans
    avec = rendre_texte(r, "Scanner", "cerveau", "Céphalées brutales", 1, [1])
    assert "altérer" not in avec


def test_aucune_structure_normale_lecture_non_concluante():
    brut = {"observations": [obs("Parenchyme cérébral", None, "indéterminé", [1])], "anomalies": [],
            "conclusion": ["Pas d'anomalie visible sur les coupes fournies."], "recommandations": []}
    r, _, _ = valider(brut, "cerveau", "Scanner", [1])
    assert r["conclusion"][0].startswith("Lecture automatique non concluante")


def test_qualite_images_mesuree():
    bonne = {"photo": True, "resolution": (867, 1156), "recadree": True, "nettete": 60, "contraste": 55}
    floue = {**bonne, "nettete": 2.7}
    appreciation, lignes = qualite_images([bonne, floue, {**bonne, "recadree": False, "ecartee": True}, bonne], 3)
    texte = "\n".join(lignes)
    assert appreciation == "moyenne"
    assert "1 floue(s) (n° 2)" in texte and "échoué sur les images n° 3" in texte and "lues par l'IA : 3/4" in texte
    assert qualite_images([floue, floue, bonne], 3)[0] == "insuffisante"
    assert qualite_images([{"photo": False, "nettete": 80, "contraste": 50}], 1)[0] == "bonne"
    r, _, _ = valider(EXAMEN_2, "cerveau", "Scanner", [3, 8])
    assert "**QUALITÉ DES IMAGES** : Moyenne." in rendre_texte(r, "Scanner", "cerveau", "", 3, [3, 8],
                                                               qualite=(appreciation, lignes))


def test_prompt_lecture_demande_de_ne_rien_inventer():
    p = prompt_lecture("cerveau", "Scanner", 10, [1, 2, 3])
    assert "indéterminé" in p and "COUPE n :" in p and "1, 2, 3" in p and "hyperdense" in p
    s = construire_prompt("cerveau", "Scanner", 10, [1, 2], lectures="COUPE 1 : hyperdensité temporale gauche.")
    assert "hyperdensité temporale gauche" in s and "je ne sais pas" in s


def test_json_coupe_faute_de_jetons_garde_les_elements_complets():
    """Examen 9 : le modèle recopie la lésion sous chaque structure et la réponse est coupée en plein nombre."""
    texte = ('{"observations": [\n {"structure": "Parenchyme cérébral", "coupes": [1, 2], "cote": "gauche", '
             '"normal": false, "description": "Zone hyperdense en croissant, temporale gauche."},\n'
             ' {"structure": "Fosse postérieure", "coupes": [1, 2, 3, 4, 5,')
    obj = extraire_json(texte)
    assert [o["structure"] for o in obj["observations"]] == ["Parenchyme cérébral"]


def test_format_court_une_ligne_par_lesion():
    lesion = "Zone hyperdense en croissant temporale gauche avec effet de masse"
    brut = {"anomalies": [
                {"structure": "Parenchyme cérébral", "coupes": [1, 2, 3], "cote": "gauche", "description": lesion,
                 "confiance": "moyenne"},
                {"structure": "Espaces extra-axiaux (sous-duraux et extra-duraux)", "coupes": [3, 4], "cote": "gauche",
                 "description": lesion, "confiance": "moyenne"}],
            "normales": ["Ligne médiane", "Parenchyme cérébral"], "indeterminees": ["Fosse postérieure"],
            "conclusion": ["Hématome temporal gauche."], "recommandations": ["Avis neurochirurgical."]}
    r, _, _ = valider(brut, "cerveau", "Scanner", [1, 2, 3, 4])
    obs_ = {o["structure"]: o for o in r["observations"]}
    assert len(r["anomalies"]) == 1                                   # recopie fusionnée
    assert obs_["Parenchyme cérébral"]["normal"] is False and obs_["Parenchyme cérébral"]["coupes"] == [1, 2, 3, 4]
    assert obs_["Ligne médiane"]["normal"] is True                     # la structure anormale n'est pas « normale »
    assert obs_["Fosse postérieure"]["normal"] is None
    assert obs_["Voûte et base du crâne"]["description"] == "non évaluable sur les coupes fournies"
    assert r["conclusion"][0] == "Hématome temporal gauche."
