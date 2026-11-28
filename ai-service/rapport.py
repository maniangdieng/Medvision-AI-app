"""
Compte rendu structuré : prompt, lecture du JSON de MedGemma, validation, mise en forme.

Aucune dépendance aux modèles : tout ce fichier se teste sur un poste sans GPU (tests/test_rapport.py).
Le texte final n'est JAMAIS celui de MedGemma tel quel : il est reconstruit depuis le JSON validé, et la
rubrique TECHNIQUE ne contient que des faits connus (modalité, région, nombre d'images, coupes lues).
"""

import json
import re
import unicodedata

NOMS_REGIONS = {"thorax": "thorax", "cerveau": "cerveau / crâne", "abdomen": "abdomen",
                "os": "os / articulations", "rachis": "rachis (colonne vertébrale)",
                "face": "face, sinus et orbites", "cou": "cou (ORL, thyroïde)",
                "pelvis": "pelvis (bassin, vessie, organes génitaux)", "vaisseaux": "vaisseaux",
                "sein": "sein", "general": "examen général"}

# Structures à décrire une par une : le modèle doit en reprendre EXACTEMENT les noms, ce qui permet de
# vérifier qu'aucune n'est oubliée (les manquantes deviennent « non évaluable sur les coupes fournies »).
STRUCTURES_REGIONS = {
    "thorax": ["Parenchyme pulmonaire droit", "Parenchyme pulmonaire gauche", "Plèvre",
               "Cœur et péricarde", "Médiastin et hiles", "Cadre osseux et parties molles"],
    "cerveau": ["Parenchyme cérébral", "Système ventriculaire", "Ligne médiane",
                "Espaces extra-axiaux (sous-duraux et extra-duraux)", "Sillons et espaces sous-arachnoïdiens",
                "Fosse postérieure", "Voûte et base du crâne"],
    "abdomen": ["Foie", "Vésicule et voies biliaires", "Pancréas", "Rate", "Reins et voies urinaires",
                "Tube digestif", "Aorte et vaisseaux", "Péritoine (épanchement)", "Cadre osseux"],
    "os": ["Alignement", "Corticales et trame osseuse", "Interlignes articulaires", "Parties molles"],
    "rachis": ["Statique et alignement", "Corps vertébraux", "Canal rachidien",
               "Étage L1-L2", "Étage L2-L3", "Étage L3-L4", "Étage L4-L5", "Étage L5-S1",
               "Articulations sacro-iliaques", "Parties molles paravertébrales"],
    "face": ["Sinus maxillaire droit", "Sinus maxillaire gauche", "Sinus ethmoïdaux, frontaux et sphénoïdal",
             "Fosses nasales et cloison", "Orbites", "Os de la face", "Mastoïdes et rochers"],
    "cou": ["Thyroïde", "Aires ganglionnaires", "Pharynx et larynx", "Glandes salivaires", "Vaisseaux du cou"],
    "pelvis": ["Vessie", "Organes génitaux internes", "Rectum et sigmoïde", "Aires ganglionnaires pelviennes",
               "Épanchement pelvien", "Cadre osseux du bassin"],
    "vaisseaux": ["Aorte", "Branches artérielles principales", "Système veineux", "Organes visibles"],
    "sein": ["Densité mammaire", "Masses ou nodules", "Calcifications", "Peau et mamelon", "Creux axillaires"],
    "general": ["Structures anatomiques visibles", "Parties molles", "Cadre osseux"],
}

# Gabarit détaillé par région, ajouté au prompt
CONSIGNES_REGIONS = {
    "rachis": "Analyse OBLIGATOIRE étage par étage (L1-L2 à L5-S1) : pour chaque étage, disque (bombement, "
              "hernie et sa topographie : médiane, paramédiane, foraminale, extra-foraminale), foramens, racines, "
              "calibre du canal. Un étage absent des coupes est « non évaluable sur les coupes fournies ».",
    "cerveau": "Densités : hyperdense (sang frais, calcification), isodense, hypodense (œdème, ischémie ancienne, "
               "liquide). Un hématome sous-dural est une collection extra-axiale en croissant : décris son côté, "
               "son épaisseur et l'effet de masse.",
    "abdomen": "Pour une lésion d'organe : organe, segment ou pôle, taille, densité et rehaussement si injecté.",
}

# Questions posées coupe par coupe dans la LECTURE : sans elles, le modèle recopie la liste des structures
# en ajoutant « normal » à chacune, sans regarder l'image.
QUESTIONS_LECTURE = {
    "cerveau": "Y a-t-il une zone plus BLANCHE (hyperdense) que le cerveau voisin, dans le cerveau ou contre l'os ? "
               "Une zone plus SOMBRE (hypodense) ? Les deux hémisphères sont-ils symétriques ? "
               "Les ventricules sont-ils dilatés, comprimés ou déviés ?",
    "abdomen": "Un organe contient-il une masse ou une zone de densité différente ? Un organe est-il augmenté de "
               "volume ? Y a-t-il du liquide libre ?",
    "face": "Chaque sinus est-il clair (noir, rempli d'air) ou opacifié (gris) ? Droite et gauche sont-ils symétriques ?",
    "rachis": "À quel étage un disque déborde-t-il en arrière dans le canal, et de quel côté ? "
              "Le canal est-il rétréci ?",
}

TERMES_IRM = re.compile(r"\b(T1|T2|FLAIR|STIR|pond[ée]r[ée]e?s?|s[ée]quences?|diffusion|signal)\b", re.I)


def sans_accents(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if unicodedata.category(c) != "Mn")


def _contexte(cle_region, modalite, indication, patient_info, question="", alertes_dossier=()):
    region = NOMS_REGIONS.get(cle_region, "non précisée")
    alertes = "".join(f"\n- ATTENTION : {a}" for a in alertes_dossier)
    q = f'\nQuestion du médecin : "{question.strip()}" — réponds-y dans la conclusion.' if question.strip() else ""
    return f"""DONNÉES FIABLES
- Modalité : {modalite} ; région : {region}
- Patient : {patient_info.strip() or 'âge et sexe non renseignés'}
- Indication clinique : {indication.strip() or 'non renseignée'}{q}{alertes}"""


REGLE_HONNETETE = ("Tu n'inventes rien. Si l'image ne permet pas de répondre (flou, reflet, coupe hors sujet, doute), "
                   "écris « indéterminé ». Ne nomme une maladie que si l'aspect est typique ; sinon décris seulement "
                   "ce que tu vois (densité, taille, siège).")


def prompt_lecture(cle_region, modalite, nb_images, coupes_vues, indication="", patient_info=""):
    """Étape 1, par lot de coupes affichées : description libre, sans conclusion ni JSON."""
    coupes = ", ".join(str(c) for c in coupes_vues)
    questions = QUESTIONS_LECTURE.get(cle_region, "Que vois-tu d'anormal (densité, masse, collection, asymétrie) ?")
    return f"""Tu es radiologue senior. Ci-dessus : les coupes {coupes} d'un dossier de {nb_images} image(s)
(photographies d'écran ou export du scanner).

{_contexte(cle_region, modalite, indication, patient_info)}

RÈGLES
- Convention radiologique : la DROITE de l'image est le côté GAUCHE du patient. Côté incertain : « à confirmer ».
- {REGLE_HONNETETE}
- Pas de vocabulaire IRM (T1, T2, FLAIR…) sur un scanner.
{CONSIGNES_REGIONS.get(cle_region, "")}

Pour chaque coupe, écris « COUPE n : » puis 1 à 3 phrases qui répondent, en regardant l'image, à : {questions}
Indique où (côté, lobe ou organe) se trouve chaque anomalie vue. Ne rédige pas de conclusion."""


def construire_prompt(cle_region, modalite, nb_images, coupes_vues, indication="", patient_info="",
                      question="", alertes_dossier=(), lectures=""):
    """Étape 2, en texte seul : compte rendu JSON établi à partir de la lecture de TOUTES les coupes."""
    structures = STRUCTURES_REGIONS.get(cle_region, STRUCTURES_REGIONS["general"])
    liste = ", ".join(f'"{s}"' for s in structures)
    coupes = ", ".join(str(c) for c in coupes_vues)
    return f"""Tu es radiologue senior. Voici ta lecture, coupe par coupe, des coupes {coupes}
d'un dossier de {nb_images} image(s).

{_contexte(cle_region, modalite, indication, patient_info, question, alertes_dossier)}

LECTURE
{lectures.strip() or "(aucune)"}

RÈGLES
1. Ne cite jamais un numéro de coupe absent de la liste {coupes}.
2. Convention radiologique : la DROITE de l'image est le côté GAUCHE du patient, et inversement.
   Si le côté n'est pas sûr, écris "à confirmer".
3. N'invente aucune technique : pas de séquence IRM (T1, T2, FLAIR…) sur un scanner, pas d'épaisseur de coupe,
   pas d'injection si elle n'est pas évidente.
4. Tu ne reprends QUE ce qui figure dans la LECTURE. Dire « je ne sais pas » vaut mieux qu'inventer :
   une lecture « indéterminé » ou hésitante va dans "indeterminees", ou en anomalie de confiance "faible".
5. UNE ligne par lésion, même si elle est vue sur plusieurs coupes (toutes ses coupes dans "coupes").
   Ne répète jamais la même lésion pour plusieurs structures. Au plus 5 anomalies.
6. "structure" est l'un de ces noms exacts : {liste}.
   "normales" : seulement les structures que la lecture décrit normales. Les autres structures sont omises.
7. Si la lecture ne décrit aucune anomalie : "anomalies": [] et conclusion
   ["Pas d'anomalie visible sur les coupes fournies."]. Français médical uniquement.

Réponds UNIQUEMENT par ce JSON court :
{{"anomalies": [{{"structure": "<nom>", "coupes": [<numéros>], "cote": "<droit|gauche|bilatéral|à confirmer>", "description": "<lésion : densité, siège, taille, effet de masse>", "confiance": "<faible|moyenne|elevee>"}}],
 "normales": ["<nom>"],
 "indeterminees": ["<nom>"],
 "conclusion": ["<diagnostic principal>"],
 "recommandations": ["<conduite à tenir>"]}}"""



def normaliser(brut: dict) -> dict:
    """Format court de la synthèse (une ligne par lésion) -> format interne (une observation par structure).
    Le modèle 4B, à qui l'on demandait une observation par structure, recopiait la même lésion sous toutes les
    structures jusqu'à épuiser ses jetons. Un JSON déjà au format interne est rendu tel quel."""
    if "observations" in brut or not isinstance(brut, dict):
        return brut
    observations, anomalies, vues = [], [], {}
    for a in brut.get("anomalies") or []:
        if not isinstance(a, dict) or not str(a.get("description") or a.get("libelle") or "").strip():
            continue
        desc = str(a.get("description") or a.get("libelle")).strip()
        coupes = [c for c in a.get("coupes") or [] if isinstance(c, int)]
        if sans_accents(desc) in vues:  # même lésion recopiée : on fusionne les coupes
            o = observations[vues[sans_accents(desc)]]
            o["coupes"] = sorted(set(o["coupes"]) | set(coupes))
            continue
        vues[sans_accents(desc)] = len(observations)
        anomalies.append({"libelle": desc, "observation_ref": len(observations), "confiance": a.get("confiance")})
        observations.append({"structure": str(a.get("structure") or "").strip(), "coupes": coupes,
                             "cote": a.get("cote") or "", "normal": False, "description": desc})
    anormales = {sans_accents(o["structure"]) for o in observations}
    for cle, normal, desc in (("normales", True, "Aspect normal à la lecture."), ("indeterminees", None, "indéterminé")):
        for s in brut.get(cle) or []:
            if isinstance(s, str) and s.strip() and sans_accents(s) not in anormales:
                anormales.add(sans_accents(s))
                observations.append({"structure": s.strip(), "coupes": [], "cote": "", "normal": normal,
                                     "description": desc})
    return {"observations": observations, "anomalies": anomalies, "conclusion": brut.get("conclusion") or [],
            "recommandations": brut.get("recommandations") or []}


def _fermer(texte: str) -> str:
    """Referme les crochets oubliés (ex. `"recommandations": ["Suivi"}`) ou laissés ouverts par une coupure."""
    sortie, pile, chaine, echap = [], [], False, False
    fermant = {"{": "}", "[": "]"}
    for c in texte:
        if chaine:
            echap = c == "\\" and not echap
            chaine = not (c == '"' and not echap)
        elif c == '"':
            chaine = True
        elif c in fermant:
            pile.append(fermant[c])
        elif c in "}]":
            while pile and pile[-1] != c:
                sortie.append(pile.pop())
            if not pile:
                break
            pile.pop()
        sortie.append(c)
        if not pile and not chaine and c in "}]":
            break
    if chaine:
        sortie.append('"')
    sortie.extend(reversed(pile))
    return "".join(sortie)


def _reparer_json(texte: str):
    """Parse un JSON abîmé : crochet oublié, ou réponse coupée faute de jetons (on garde alors les éléments
    complets, en revenant à la dernière accolade fermée)."""
    try:
        return json.loads(_fermer(texte))
    except json.JSONDecodeError:
        pass
    fin = len(texte)
    for _ in range(60):
        fin = texte.rfind("}", 0, fin)
        if fin <= 0:
            return None
        try:
            return json.loads(_fermer(texte[:fin + 1]))
        except json.JSONDecodeError:
            continue
    return None


def extraire_json(texte: str):
    """Objet JSON du compte rendu (le modèle l'entoure parfois de ```json … ``` ou oublie un crochet)."""
    debut = texte.find("{")
    if debut != -1:
        obj = _reparer_json(texte[debut:])
        if isinstance(obj, dict) and ("observations" in obj or "anomalies" in obj):
            return obj
    while debut != -1:
        profondeur, chaine, echap = 0, False, False
        for i in range(debut, len(texte)):
            c = texte[i]
            if chaine:
                echap = c == "\\" and not echap
                if c == '"' and not echap:
                    chaine = False
                continue
            if c == '"':
                chaine = True
            elif c == "{":
                profondeur += 1
            elif c == "}":
                profondeur -= 1
                if profondeur == 0:
                    try:
                        obj = json.loads(texte[debut:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        break
        debut = texte.find("{", debut + 1)
    return None


# Termes pathologiques reconnus dans les conclusions, regroupés par concept (sans accents).
# Sert à vérifier qu'une conclusion ne parle pas d'une lésion absente des observations,
# et au banc d'évaluation pour apparier les anomalies avec la référence.
CONCEPTS = {
    "hematome_sous_dural": ["hematome sous-dural", "hematome sous dural", "sous-dural", "sous dural", "hsd"],
    "hematome_extra_dural": ["extra-dural", "extradural", "hed"],
    "hemorragie": ["hemorragi", "hematome intra", "hematome intraparenchymateux", "saignement", "hyperdensite spontanee"],
    "ischemie": ["avc", "ischemi", "infarctus", "accident vasculaire", "sequelle"],
    "atrophie": ["atrophie", "elargissement des sillons"],
    "hydrocephalie": ["hydrocephal", "dilatation ventriculaire", "ventriculomegalie"],
    "tumeur": ["tumeur", "masse", "processus expansif", "neoplas", "lesion tissulaire"],
    "meningiome": ["meningiome"],
    "metastase": ["metasta"],
    "abces": ["abces"],
    "hernie_discale": ["hernie discale", "hernie"],
    "bombement_discal": ["bombement", "protrusion", "debord discal"],
    "stenose_canal": ["stenose", "canal etroit", "retrecissement du canal"],
    "arthrose": ["arthrose", "osteophyt", "discopathie", "degeneratif"],
    "fracture": ["fracture", "tassement"],
    "sinusite": ["sinusite", "comblement", "epaississement muqueux", "opacification"],
    "masse_hepatique": ["masse hepatique", "lesion hepatique", "tumeur hepatique", "nodule hepatique", "hepatocarcinome", "chc"],
    "anevrisme": ["anevrisme"],
    "occlusion": ["occlusion"],
    "lithiase": ["lithiase", "calcul"],
    "ascite": ["ascite", "epanchement peritoneal"],
    "dilatation_cavites_renales": ["hydronephrose", "dilatation des cavites", "uretero-hydronephrose"],
    "splenomegalie": ["splenomegal"],
    "kyste": ["kyste"],
    "oedeme": ["oedeme"],
}
# Concepts « tissulaires » plus spécifiques : un méningiome est aussi une masse, etc.
PARENTS = {"meningiome": "tumeur", "metastase": "tumeur", "masse_hepatique": "tumeur", "hematome_sous_dural": "hemorragie",
           "hematome_extra_dural": "hemorragie", "hernie_discale": "bombement_discal"}
NEGATIONS = re.compile(r"\b(pas d[e'’]|sans\b|aucun|absence d[e'’]|ni\b|ni d[e'’])[^.;,]{0,40}$")


def concepts(texte: str) -> set:
    """Concepts pathologiques AFFIRMÉS dans le texte (« pas d'hématome » n'en contient aucun)."""
    t = sans_accents(texte).replace("effet de masse", "")  # « effet de masse » n'est pas une masse
    trouves = set()
    for concept, motifs in CONCEPTS.items():
        for m in motifs:
            for occ in re.finditer(re.escape(m), t):
                if not NEGATIONS.search(t[max(0, occ.start() - 60):occ.start()]):
                    trouves.add(concept)
    return trouves


def _avec_parents(cs: set) -> set:
    return cs | {PARENTS[c] for c in cs if c in PARENTS}


COTES = {"droit": "droit", "droite": "droit", "gauche": "gauche", "bilateral": "bilatéral", "bilaterale": "bilatéral",
         "median": "médian", "mediane": "médian"}


def _cote(v) -> str:
    v = sans_accents(str(v or "")).strip()
    if not v or v in ("-", "na", "n/a", "aucun", "sans objet"):
        return ""
    return COTES.get(v, "à confirmer")


def _nom_proche(nom: str, structures: list):
    n = sans_accents(nom)
    for s in structures:
        if sans_accents(s) == n or sans_accents(s) in n or n in sans_accents(s):
            return s
    return None


def valider(brut: dict, cle_region: str, modalite: str, coupes_vues: list, nommer_douteux: bool = False):
    """Nettoie le JSON du modèle. Retourne (rapport, alertes, incoherent).
    `nommer_douteux` (moteur Claude, qui n'invente pas d'anomalie sur les examens normaux) : les anomalies de
    confiance faible sont citées en conclusion comme « aspect douteux à confirmer ». Avec MedGemma, elles
    restent dans les seuls points à vérifier (il nommait des lésions inexistantes).

    - coupes citées hors de celles réellement montrées : retirées ;
    - anomalie sans observation anormale correspondante : supprimée ;
    - conclusion citant une lésion absente des anomalies retenues : ligne supprimée ;
    - observation « normale » contredite par une anomalie (ex. sillons normaux + hématome) : rapport incohérent ;
    - vocabulaire IRM dans un scanner : phrase retirée ;
    - structures attendues absentes : ajoutées en « non évaluable sur les coupes fournies »."""
    brut = normaliser(brut)
    alertes, incoherent = [], False
    scanner = "scanner" in sans_accents(modalite) or "tdm" in sans_accents(modalite)
    vues = set(coupes_vues)
    structures = STRUCTURES_REGIONS.get(cle_region, STRUCTURES_REGIONS["general"])

    observations = []
    for o in brut.get("observations") or []:
        if not isinstance(o, dict):
            continue
        desc = str(o.get("description") or "").strip()
        if scanner and TERMES_IRM.search(desc):
            phrases = [p for p in re.split(r"(?<=[.;])\s+", desc) if not TERMES_IRM.search(p)]
            alertes.append(f"Vocabulaire d'IRM retiré d'un compte rendu de scanner ({o.get('structure')}).")
            desc = " ".join(phrases).strip()
        coupes = []
        for c in o.get("coupes") or []:
            try:
                c = int(c)
            except (TypeError, ValueError):
                continue
            if c in vues:
                coupes.append(c)
            else:
                alertes.append(f"Coupe {c} citée mais non analysée : référence retirée.")
        normal = o.get("normal")
        normal = normal if isinstance(normal, bool) else None
        if not desc:
            desc, normal = "non évaluable sur les coupes fournies", None
        # Le modèle recopie souvent un même côté sur toutes les lignes : un côté n'a de sens que pour une anomalie
        cote = _cote(o.get("cote")) if normal is False else ""
        observations.append({"structure": str(o.get("structure") or "").strip() or "Structure non précisée",
                             "coupes": sorted(set(coupes)), "cote": cote,
                             "normal": normal, "description": desc})

    anomalies = []
    for a in brut.get("anomalies") or []:
        if not isinstance(a, dict) or not str(a.get("libelle") or "").strip():
            continue
        ref = a.get("observation_ref")
        try:
            ref = int(ref)
        except (TypeError, ValueError):
            ref = -1
        if not 0 <= ref < len(observations) or observations[ref]["normal"] is not False:
            alertes.append(f"Anomalie « {a['libelle']} » sans observation anormale correspondante : supprimée.")
            continue
        confiance = sans_accents(str(a.get("confiance") or "moyenne"))
        confiance = confiance if confiance in ("faible", "moyenne", "elevee") else "moyenne"
        anomalies.append({"libelle": str(a["libelle"]).strip(), "observation_ref": ref, "confiance": confiance})

    # Observation anormale oubliée dans « anomalies » (fréquent avec MedGemma) : elle n'est pas perdue
    citees = {a["observation_ref"] for a in anomalies}
    deja = {sans_accents(a["libelle"]) for a in anomalies}
    for i, o in enumerate(observations):
        if o["normal"] is False and i not in citees and sans_accents(o["description"]) not in deja:
            deja.add(sans_accents(o["description"]))
            anomalies.append({"libelle": o["description"], "observation_ref": i, "confiance": "moyenne"})
            alertes.append(f"Observation anormale « {o['structure']} » absente des anomalies : reprise.")

    # Les anomalies de confiance faible ne passent pas en conclusion : elles restent « à vérifier »
    retenues = [a for a in anomalies if a["confiance"] != "faible"]
    a_verifier = [a for a in anomalies if a["confiance"] == "faible"]
    textes_anormaux = " ".join(a["libelle"] + " " + observations[a["observation_ref"]]["description"] for a in retenues)
    autorises = _avec_parents(concepts(textes_anormaux))

    # Contradictions : une structure déclarée normale alors qu'une anomalie retenue la concerne
    for a in retenues:
        ca = _avec_parents(concepts(a["libelle"]))
        for o in observations:
            if o["normal"] is True and _avec_parents(concepts(o["description"])) & ca:
                incoherent = True
                alertes.append(f"Incohérence : « {o['structure']} » est décrite normale mais mentionne "
                               f"« {a['libelle']} ».")
        if "hematome_sous_dural" in ca:
            for o in observations:
                s = sans_accents(o["structure"])
                if o["normal"] is True and ("extra-axia" in s or "sillon" in s):
                    incoherent = True
                    alertes.append(f"Incohérence : hématome sous-dural signalé mais « {o['structure']} » "
                                   "décrite normale.")

    conclusion = []
    for ligne in brut.get("conclusion") or []:
        ligne = str(ligne).strip()
        if not ligne:
            continue
        hors = concepts(ligne) - autorises
        if hors:
            alertes.append(f"Conclusion retirée (lésion absente des observations) : « {ligne} ».")
            continue
        if retenues and re.search(r"pas d.anomalie|examen normal|aucune anomalie", sans_accents(ligne)):
            incoherent = True
            alertes.append(f"Incohérence : conclusion « {ligne} » alors que des anomalies sont retenues.")
            continue
        conclusion.append(ligne)
    if not retenues:
        conclusion = [c for c in conclusion if not concepts(c)] or ["Pas d'anomalie visible sur les coupes fournies."]
    elif not conclusion:
        conclusion = [a["libelle"] for a in retenues]

    # Ne pas conclure « normal » quand l'IA ne sait pas : le doute est écrit dans la conclusion
    indetermines = [o["structure"] for o in observations if o["normal"] is None and "indetermin" in sans_accents(o["description"])]
    douteux = [_douteux(a, observations[a["observation_ref"]]) for a in a_verifier] if nommer_douteux else []
    if not retenues:
        if douteux:
            conclusion = ["Aucune anomalie affirmée avec certitude par l'IA ; relecture indispensable.", *douteux]
        elif a_verifier:  # la lésion douteuse n'est pas nommée ici : elle figure dans les points à vérifier
            conclusion = ["Aucune anomalie affirmée par l'IA ; un aspect douteux est signalé dans les points "
                          "à vérifier — relecture indispensable."]
        elif not any(o["normal"] is True for o in observations):
            conclusion = ["Lecture automatique non concluante : l'IA ne peut ni affirmer ni exclure une anomalie."]
    elif douteux:
        conclusion += douteux
    # La réponse à la question du prescripteur est toujours gardée (même négative : « aucune hernie… »)
    reponses = [str(l).strip() for l in brut.get("conclusion") or []
                if re.match(r"r[ée]ponse", sans_accents(str(l).strip())) and str(l).strip() not in conclusion]
    conclusion += reponses
    if indetermines:
        conclusion.append("Indéterminé à la lecture automatique : " + ", ".join(indetermines) + ".")

    # Structures attendues manquantes : on le dit plutôt que de laisser croire qu'elles sont normales
    presentes = {_nom_proche(o["structure"], structures) for o in observations}
    for s in structures:
        if s not in presentes:
            observations.append({"structure": s, "coupes": [], "cote": "", "normal": None,
                                 "description": "non évaluable sur les coupes fournies"})

    recommandations = [str(r).strip() for r in brut.get("recommandations") or [] if str(r).strip()]
    rapport = {"observations": observations, "anomalies": retenues, "a_verifier": a_verifier,
               "conclusion": conclusion, "recommandations": recommandations, "incoherent": incoherent,
               "douteux_nommes": bool(douteux)}
    return rapport, alertes, incoherent


def _douteux(a, o):
    """Ligne de conclusion pour une anomalie de confiance faible : siège, côté et première phrase."""
    cote = f", {o['cote']}" if o.get("cote") and o["cote"] != "à confirmer" else ""
    phrase = re.split(r"(?<=[.;])\s", a["libelle"].strip())[0].rstrip(".;")
    return f"Aspect douteux à confirmer — {o['structure']}{cote} : {phrase}."


def technique(modalite, cle_region, nb_images, coupes_vues, recadrage=True):
    """Seulement des faits connus : jamais de séquence, d'épaisseur ni d'injection inventée."""
    t = (f"{modalite} — {NOMS_REGIONS.get(cle_region, 'région non précisée')}. {nb_images} image(s) transmise(s)"
         f"{' (photographies d’écran)' if recadrage else ''} ; coupes analysées : {', '.join(map(str, coupes_vues))}. "
         "Paramètres d'acquisition et injection non communiqués.")
    return t


SEUIL_FLOU = 8        # variance du laplacien (pretraitement.mesures_qualite) : calée sur les 116 photos de
SEUIL_NETTETE = 15    # l'évaluation (photo floue à 2,7 ; photos correctes à partir de ~12)
SEUIL_CONTRASTE = 25  # écart-type des niveaux de gris de l'anatomie (photos de l'évaluation : 35 à 70)


def qualite_images(infos, nb_lues):
    """Section « QUALITÉ DES IMAGES » : mesurée sur les images (pas écrite par le modèle).
    `infos` : une entrée par image transmise, {"photo", "resolution", "recadree", "nettete", "contraste", "ecartee"}.
    Retourne (appréciation, lignes)."""
    n = len(infos)
    if not n:
        return "non évaluable", ["Aucune image exploitable."]
    num = lambda cond: [i for i, q in enumerate(infos, 1) if cond(q)]
    floues = num(lambda q: q["nettete"] < SEUIL_FLOU)
    limites = num(lambda q: SEUIL_FLOU <= q["nettete"] < SEUIL_NETTETE)
    ternes = num(lambda q: q["contraste"] < SEUIL_CONTRASTE)
    photos = num(lambda q: q["photo"])
    non_recadrees = num(lambda q: q["photo"] and not q["recadree"])
    ecartees = num(lambda q: q.get("ecartee"))
    liste = lambda l: ", ".join(map(str, l))

    lignes = []
    if photos:
        res = sorted({q["resolution"] for q in infos if q["photo"] and q.get("resolution")})
        taille = f"{res[0][0]}×{res[0][1]}" + (f" à {res[-1][0]}×{res[-1][1]}" if len(res) > 1 else "") if res else "?"
        lignes.append(f"{len(photos)}/{n} photographie(s) d'écran ({taille} px) : qualité inférieure à un export "
                      "DICOM (reflets, moiré, perte de résolution).")
    if len(photos) < n:
        lignes.append(f"{n - len(photos)}/{n} image(s) issue(s) d'un export numérique (DICOM / NIfTI).")
    lignes.append(f"Netteté : {n - len(floues) - len(limites)} nette(s)"
                  + (f", {len(limites)} limite(s) (n° {liste(limites)})" if limites else "")
                  + (f", {len(floues)} floue(s) (n° {liste(floues)})" if floues else "") + ".")
    lignes.append("Contraste : " + (f"faible sur les images n° {liste(ternes)}." if ternes else "correct."))
    if photos:
        lignes.append("Recadrage automatique sur l'anatomie : "
                      + (f"échoué sur les images n° {liste(non_recadrees)}." if non_recadrees else "réussi sur toutes les photos."))
    if ecartees:
        lignes.append(f"Image(s) n° {liste(ecartees)} écartée(s) : autre région anatomique.")
    lignes.append(f"Images lues par l'IA : {nb_lues}/{n}.")

    mauvaises = len(set(floues) | set(ternes) | set(non_recadrees))
    if mauvaises > n / 2 or nb_lues == 0:
        appreciation = "insuffisante"
        lignes.append("Conclusions à interpréter avec une grande prudence ; un export DICOM est recommandé.")
    elif mauvaises or photos:
        appreciation = "moyenne"
    else:
        appreciation = "bonne"
    return appreciation, lignes


AVERTISSEMENT_INDICATION = ("L'absence d'indication clinique peut altérer le résultat : l'IA ne sait pas quelle "
                            "anomalie rechercher en priorité (côté d'une sciatique, suspicion d'AVC, traumatisme…).")


def rendre_texte(rapport, modalite, cle_region, indication, nb_images, coupes_vues, alertes_dossier=(),
                 photos=True, qualite=None):
    """Texte final (même plan que les comptes rendus précédents, lu tel quel par le backend et le PDF)."""
    def obs(o):
        details = []
        if o["coupes"]:
            details.append("coupe" + ("s " if len(o["coupes"]) > 1 else " ") + ", ".join(map(str, o["coupes"])))
        if o["cote"]:
            details.append(f"côté {o['cote']}" if o["cote"] != "à confirmer" else "latéralité à confirmer")
        return f"- {o['structure']}{' (' + ' ; '.join(details) + ')' if details else ''} : {o['description']}"

    anomalies = [f"{a['libelle']}" for a in rapport["anomalies"]]
    if rapport.get("douteux_nommes"):
        anomalies += [f"(Douteux, à confirmer) {a['libelle']}" for a in rapport["a_verifier"]]
    lignes = [
        f"**TYPE D'EXAMEN** : {modalite} — {NOMS_REGIONS.get(cle_region, 'région non précisée')}",
        f"**INDICATION CLINIQUE** : {indication.strip() or 'Non renseignée. ' + AVERTISSEMENT_INDICATION}",
        f"**TECHNIQUE** : {technique(modalite, cle_region, nb_images, coupes_vues, photos)}",
        *([f"**QUALITÉ DES IMAGES** : {qualite[0].capitalize()}.", *[f"- {l}" for l in qualite[1]]] if qualite else []),
        "**OBSERVATIONS** :", *[obs(o) for o in rapport["observations"]],
        "**ANOMALIES DÉTECTÉES** :",
        *([f"{i}. {a}" for i, a in enumerate(anomalies, 1)] or ["Aucune anomalie significative."]),
        "**IMPRESSION DIAGNOSTIQUE** :", *[f"{i}. {c}" for i, c in enumerate(rapport["conclusion"], 1)],
        "**RECOMMANDATIONS** :", *([f"- {r}" for r in rapport["recommandations"]]
                                   or ["- Corrélation clinique ; relecture par le radiologue."]),
    ]
    points = ([] if rapport.get("douteux_nommes") else
              [f"Image(s) douteuse(s) non retenues en conclusion : {a['libelle'].rstrip('.')}." for a in rapport["a_verifier"]])
    if not indication.strip():
        points.append("Indication clinique absente : " + AVERTISSEMENT_INDICATION[0].lower() + AVERTISSEMENT_INDICATION[1:])
    points += list(alertes_dossier)
    if rapport["incoherent"]:
        points.insert(0, "Compte rendu marqué INCOHÉRENT par le contrôle automatique : relecture attentive requise.")
    if points:
        lignes += ["**POINTS À VÉRIFIER PAR LE RADIOLOGUE** :", *[f"- {p}" for p in points]]
    return "\n".join(lignes)
