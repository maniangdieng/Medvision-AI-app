"""
Moteur Claude (API Anthropic) : remplace MedGemma pour la lecture des coupes, si MOTEUR_IA=claude.

Une seule requête : toutes les coupes gardées, chacune suivie de son numéro, puis la consigne. Claude rend
d'un coup la lecture coupe par coupe et le JSON court du compte rendu (même format que la synthèse MedGemma),
imposé par un schéma (sortie structurée) : plus de JSON tronqué ni de crochets oubliés.
Le reste de la chaîne ne change pas : validateur, qualité des images et mise en forme de rapport.py.

Sans GPU ni torch : ce module peut tourner sur n'importe quel poste (clé dans ANTHROPIC_API_KEY).
Seules des coupes recadrées (sans le bandeau des noms) et anonymes sont envoyées à l'API.
"""
import base64
import io
import json
import os

import rapport as R

MODELE = os.environ.get("CLAUDE_MODELE", "claude-opus-5-5")
EFFORT = os.environ.get("CLAUDE_EFFORT", "high")
# Toutes les images du dossier sont lues : 100 = maximum d'images par requête de l'API
MAX_LECTURE = int(os.environ.get("CLAUDE_MAX_IMAGES", "100"))
COTES = ["droit", "gauche", "bilatéral", "à confirmer"]

_client = None


def _client_api():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic()  # ANTHROPIC_API_KEY lue dans l'environnement
    return _client


def _jpeg_base64(image):
    tampon = io.BytesIO()
    image.convert("RGB").save(tampon, format="JPEG", quality=90)
    return base64.standard_b64encode(tampon.getvalue()).decode("ascii")


# Rectangle autour d'une lésion, en millièmes de l'image (0 = bord gauche/haut, 1000 = bord droit/bas)
_BOITE = {"coupe": {"type": "integer"}, "x_min": {"type": "integer"}, "y_min": {"type": "integer"},
          "x_max": {"type": "integer"}, "y_max": {"type": "integer"}}


def schema(cle_region):
    """Schéma du JSON court de rapport.normaliser, plus la lecture coupe par coupe (traçabilité)."""
    structures = R.STRUCTURES_REGIONS.get(cle_region, R.STRUCTURES_REGIONS["general"])
    liste = {"type": "array", "items": {"type": "string", "enum": structures}}
    textes = {"type": "array", "items": {"type": "string"}}
    objet = lambda proprietes: {"type": "object", "properties": proprietes,  # noqa: E731
                                "required": list(proprietes), "additionalProperties": False}
    return objet({
        "lecture": {"type": "array", "items": objet({"coupe": {"type": "integer"}, "description": {"type": "string"}})},
        "anomalies": {"type": "array", "items": objet({
            "structure": {"type": "string", "enum": structures},
            "coupes": {"type": "array", "items": {"type": "integer"}},
            "cote": {"type": "string", "enum": COTES},
            "description": {"type": "string"},
            "confiance": {"type": "string", "enum": ["faible", "moyenne", "elevee"]},
            "reperes": {"type": "array", "items": objet(_BOITE)},
        })},
        "normales": liste,
        "indeterminees": liste,
        "conclusion": textes,
        "recommandations": textes,
    })


def _regle_indication(indication, question):
    """Indication ou question connue : le radiologue cherche d'abord ce qui l'expliquerait, et répond."""
    if not (indication.strip() or question.strip()):
        return ("6. L'indication clinique n'est pas renseignée : analyse toutes les structures avec la même "
                "attention, sans présumer de ce qui est recherché.")
    return ("6. INDICATION / QUESTION : examine d'abord, coupe par coupe, les structures qui pourraient l'expliquer "
            "(pour une radiculalgie : disques, récessus latéraux et foramens des étages concernés, du côté indiqué ; "
            "pour un déficit neurologique : le territoire correspondant). Dans la conclusion, réponds explicitement : "
            "une ligne commençant par « Réponse à la question : », anomalie expliquant l'indication présente "
            "(siège, côté) ou non visible sur ces coupes. "
            "L'indication oriente ton regard, elle ne prouve rien : n'affirme que ce que tu vois.")


def prompt_claude(cle_region, modalite, nb_images, coupes_vues, indication="", patient_info="", question="",
                  alertes_dossier=(), photos=True):
    coupes = ", ".join(str(c) for c in coupes_vues)
    questions = R.QUESTIONS_LECTURE.get(cle_region, "Que vois-tu d'anormal (densité, masse, collection, asymétrie) ?")
    source = ("des photographies d'écran prises au téléphone (reflets, moiré et flou possibles), recadrées sur "
              "l'anatomie" if photos else "des coupes exportées du scanner")
    return f"""Tu es radiologue senior. Ci-dessus : les coupes {coupes} d'un dossier de {nb_images} image(s),
{source}. Chaque image est suivie de son numéro.

{R._contexte(cle_region, modalite, indication, patient_info, question, alertes_dossier)}

RÈGLES
1. Convention radiologique : la DROITE de l'image est le côté GAUCHE du patient, et inversement.
   Si le côté n'est pas sûr (photo inclinée, repère absent) : "à confirmer".
2. {R.REGLE_HONNETETE} Dire « je ne sais pas » vaut mieux qu'inventer : une structure que tu ne peux pas juger
   va dans "indeterminees" ; un aspect douteux est une anomalie de confiance "faible".
3. Une variante anatomique, un artefact de photo (reflet, moiré) ou un volume partiel n'est pas une anomalie.
4. N'invente aucune technique : pas de séquence IRM sur un scanner, pas d'épaisseur de coupe, pas d'injection
   si elle n'est pas évidente.
5. {R.CONSIGNES_REGIONS.get(cle_region, "Décris chaque lésion : siège, densité, taille approximative, effet de masse.")}
{_regle_indication(indication, question)}

À RENDRE
- "lecture" : pour chaque coupe, 1 à 3 phrases qui répondent, en regardant l'image, à : {questions}
- "anomalies" : UNE entrée par lésion (toutes ses coupes dans "coupes", uniquement parmi {coupes}), au plus 5.
  "description" : densité, siège, taille, effet de masse ; nomme la lésion si l'aspect est typique.
  "reperes" : sur 1 à 3 coupes où la lésion se voit le mieux, le rectangle qui l'entoure, en millièmes de
  l'image (x de 0 = bord gauche à 1000 = bord droit, y de 0 = haut à 1000 = bas), un peu plus large que la
  lésion. Il sert au radiologue à retrouver ce que tu as vu : liste vide si tu ne peux pas la situer.
- "normales" : les structures que tu as pu juger normales ; "indeterminees" : celles que tu ne peux pas juger.
  Une structure non visible sur les coupes est omise.
- "conclusion" : le diagnostic principal en une ou deux lignes (ou "Pas d'anomalie visible sur les coupes
  fournies." s'il n'y a aucune anomalie) ; réponds à la question du médecin s'il y en a une.
- "recommandations" : conduite à tenir (avis spécialisé, examen complémentaire), sans excès.
Français médical uniquement."""


def _appeler(messages, max_tokens, effort, schema_sortie, systeme=None):
    """Requête à l'API Claude avec sortie structurée ; erreurs traduites en HTTPException lisibles."""
    from fastapi import HTTPException
    import anthropic
    options = {"system": systeme} if systeme else {}
    try:
        # fallbacks "default" : si les classifieurs de sécurité refusent la requête (faux positif possible sur
        # de l'imagerie médicale), l'API la rejoue sur le modèle de repli recommandé au lieu d'échouer.
        with _client_api().beta.messages.stream(
            model=MODELE,
            max_tokens=max_tokens,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema_sortie}},
            messages=messages,
            **options,
        ) as flux:
            reponse = flux.get_final_message()
    except anthropic.AuthenticationError:
        raise HTTPException(503, "Clé ANTHROPIC_API_KEY absente ou invalide sur le service IA.")
    except anthropic.APIStatusError as e:
        if "credit balance" in str(e.message).lower():
            raise HTTPException(503, "Crédit de l'API Claude épuisé : analyse impossible. "
                                     "Recharger le compte sur console.anthropic.com (Plans & Billing).")
        raise HTTPException(502, f"API Claude : erreur {e.status_code} — {str(e.message)[:200]}")
    except anthropic.APIConnectionError:
        raise HTTPException(503, "API Claude injoignable (connexion Internet du service IA).")
    if reponse.stop_reason == "refusal":
        raise HTTPException(502, "Claude a refusé de répondre (refus de sécurité).")
    return reponse


def lire(images, coupes_lues, cle, modalite, nb_images, indication="", patient_info="", question="",
         alertes_dossier=(), photos=True):
    """Appel à l'API : retourne (json du compte rendu, texte de la lecture, sortie brute)."""
    from fastapi import HTTPException
    contenu = []
    for n in coupes_lues:  # même disposition que pour MedGemma : image puis son numéro
        contenu += [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": _jpeg_base64(images[n - 1][0])}},
                    {"type": "text", "text": f"COUPE {n}"}]
    contenu.append({"type": "text", "text": prompt_claude(cle, modalite, nb_images, coupes_lues, indication,
                                                          patient_info, question, alertes_dossier, photos)})
    reponse = _appeler(messages=[{"role": "user", "content": contenu}], max_tokens=16000, effort=EFFORT,
                       schema_sortie=schema(cle))
    texte = next((b.text for b in reponse.content if b.type == "text"), "")
    u = reponse.usage
    print(f"{reponse.model} : {u.input_tokens} jetons lus, {u.output_tokens} rédigés ({reponse.stop_reason})")
    try:
        brut = json.loads(texte)
    except json.JSONDecodeError:  # réponse coupée (max_tokens) : réparation de rapport.py
        brut = R.extraire_json(texte)
    if not isinstance(brut, dict):
        raise HTTPException(502, "Claude n'a pas produit de compte rendu structuré exploitable.")
    lecture = "\n".join(f"COUPE {x.get('coupe')} : {x.get('description', '')}"
                        for x in brut.pop("lecture", None) or [] if isinstance(x, dict))
    return brut, lecture, texte


def generer_rapport(images, gardes, cle, modalite, indication="", patient_info="", question="",
                    alertes_dossier=(), photos=True, prompt_test="", nb_coupes=0, infos=()):
    """Même contrat que app.generer_rapport : (texte, rapport_json, alertes, coupes_lues, json_brut, sortie)."""
    nb = len(images)
    gardes = list(gardes)
    maxi = nb_coupes or MAX_LECTURE
    if len(gardes) > maxi:  # coupes réparties sur le dossier
        gardes = sorted({gardes[round(k * (len(gardes) - 1) / max(maxi - 1, 1))] for k in range(maxi)})
    lues = [i + 1 for i in gardes]
    brut, lecture, sortie = lire(images, lues, cle, modalite, nb, indication, patient_info, question,
                                 alertes_dossier, photos)
    # Les repères (rectangles) ne font pas partie du compte rendu : mis à part avant la validation
    sans_reperes = {**brut, "anomalies": [{k: v for k, v in a.items() if k != "reperes"}
                                          for a in brut.get("anomalies") or [] if isinstance(a, dict)]}
    valide, alertes, _ = R.valider(sans_reperes, cle, modalite, lues, nommer_douteux=True)
    qualite = R.qualite_images(list(infos), len(lues)) if infos else None
    texte = R.rendre_texte(valide, modalite, cle, indication, nb, lues, alertes_dossier, photos, qualite)
    return texte, valide, alertes, lues, brut, f"LECTURE :\n{lecture}\n\nJSON :\n{sortie}"


def _boite(b):
    """Rectangle borné à l'image et remis dans l'ordre ; None s'il est vide ou absurde."""
    try:
        x0, y0, x1, y1 = (max(0, min(1000, int(b[k]))) for k in ("x_min", "y_min", "x_max", "y_max"))
    except (KeyError, TypeError, ValueError):
        return None
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    if x1 - x0 < 5 or y1 - y0 < 5 or (x1 - x0) * (y1 - y0) > 900_000:  # point, ou image entière
        return None
    return [x0, y0, x1, y1]


def extraire_reperes(brut, coupes_lues):
    """Repères de chaque anomalie : [{coupe, boite [x0, y0, x1, y1] en millièmes, structure, ...}]."""
    vues, out = set(coupes_lues), []
    for i, a in enumerate((brut or {}).get("anomalies") or []):
        if not isinstance(a, dict):
            continue
        for r in a.get("reperes") or []:
            boite = _boite(r) if isinstance(r, dict) else None
            if boite and r.get("coupe") in vues:
                out.append({"anomalie": i, "coupe": int(r["coupe"]), "boite": boite,
                            "structure": str(a.get("structure") or ""), "cote": str(a.get("cote") or ""),
                            "confiance": str(a.get("confiance") or ""),
                            "description": str(a.get("description") or "")[:400]})
    return out


def jpeg_base64(image, qualite=85):
    tampon = io.BytesIO()
    image.convert("RGB").save(tampon, format="JPEG", quality=qualite)
    return base64.standard_b64encode(tampon.getvalue()).decode("ascii")


# ─────────────────────────────────────────────────────────────────────────────
# Discussion avec le radiologue, après le compte rendu
# ─────────────────────────────────────────────────────────────────────────────
EFFORT_CHAT = os.environ.get("CLAUDE_EFFORT_CHAT", "medium")
MAX_IMAGES_CHAT = int(os.environ.get("CLAUDE_MAX_IMAGES_CHAT", "20"))

SYSTEME_CHAT = """Tu es l'IA de radiologie qui a lu ce dossier et proposé le compte rendu. Un radiologue te pose \
des questions pour contrôler ton analyse avant de la valider : où tu as vu une anomalie, sur quelle coupe, \
comment tu as raisonné, ce que tu as éliminé.

Règles :
- Appuie-toi sur les coupes jointes (chacune suivie de son numéro) et sur ta lecture initiale. Sois factuel : \
siège, coupe, aspect, taille approximative, côté (la droite de l'image est la gauche du patient).
- « Comment as-tu procédé » : décris ta démarche réelle (structures passées en revue, signes recherchés, \
pourquoi tu as retenu ou écarté une hypothèse), sans inventer d'outil ni de mesure que tu n'as pas faits.
- Si le radiologue conteste un point, réexamine l'image honnêtement : reconnais une erreur si c'en est une.
- Si une coupe demandée n'est pas jointe, dis-le ; ne décris jamais une image que tu ne vois pas.
- Tu aides au contrôle, tu ne remplaces pas le radiologue : c'est lui qui conclut et valide.

Réponse (JSON) :
- "reponse" : texte en français médical, concis (quelques phrases ou une courte liste).
- "coupes" : les coupes à montrer au radiologue pour qu'il vérifie (au plus 4), chacune avec une légende \
courte et, si tu peux situer ce dont tu parles, des rectangles en millièmes de l'image (x de 0 = gauche à \
1000 = droite, y de 0 = haut à 1000 = bas), un peu plus larges que la zone. Liste vide si rien à montrer."""


def schema_chat():
    objet = lambda proprietes: {"type": "object", "properties": proprietes,  # noqa: E731
                                "required": list(proprietes), "additionalProperties": False}
    boite = objet({k: v for k, v in _BOITE.items() if k != "coupe"} | {"libelle": {"type": "string"}})
    return objet({
        "reponse": {"type": "string"},
        "coupes": {"type": "array", "items": objet({
            "coupe": {"type": "integer"}, "legende": {"type": "string"},
            "boites": {"type": "array", "items": boite}})},
    })


def _contexte_chat(ctx):
    reperes = "\n".join(f"- coupe {r['coupe']} : {r['structure']} ({r['cote']}), rectangle {r['boite']}"
                        for r in ctx.get("reperes") or []) or "aucun"
    return f"""DOSSIER : {ctx.get('modalite') or 'imagerie'} — région {ctx.get('region') or 'non précisée'}.
Indication : {ctx.get('indication') or 'non renseignée'}. Question du prescripteur : {ctx.get('question') or 'aucune'}.
Coupes analysées : {', '.join(map(str, ctx.get('coupes_analysees') or [])) or 'inconnues'}.

TA LECTURE INITIALE, COUPE PAR COUPE :
{(ctx.get('lecture') or 'non conservée').strip()[:20000]}

REPÈRES QUE TU AS DONNÉS (millièmes de l'image) :
{reperes}

COMPTE RENDU ACTUEL (éventuellement corrigé par le radiologue) :
{(ctx.get('rapport') or '').strip()[:12000]}"""


def discuter(contexte, coupes, historique, question):
    """Répond à une question du radiologue.
    contexte : region, modalite, indication, question, lecture, rapport, reperes, coupes_analysees
    coupes : [(numéro, jpeg base64)] ; historique : [{"role": "user"|"assistant", "contenu": str}].
    Retourne {"reponse": str, "coupes": [{"coupe", "legende", "boites": [{"boite", "libelle"}]}]}."""
    from fastapi import HTTPException
    bloc = []
    for n, jpeg in coupes[:MAX_IMAGES_CHAT]:
        bloc += [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": jpeg}},
                 {"type": "text", "text": f"COUPE {n}"}]
    # Point de cache après les images et le contexte : stables d'une question à l'autre, ils ne sont payés
    # plein tarif qu'une fois ; les questions suivantes les relisent depuis le cache.
    bloc.append({"type": "text", "text": _contexte_chat(contexte), "cache_control": {"type": "ephemeral"}})

    tours = [m for m in historique if m.get("contenu")] + [{"role": "user", "contenu": question}]
    messages = []
    for m in tours:
        role = "assistant" if m["role"] == "assistant" else "user"
        if messages and messages[-1]["role"] == role:  # deux messages de suite du même côté : fusionnés
            messages[-1]["content"].append({"type": "text", "text": m["contenu"]})
        else:
            messages.append({"role": role, "content": [{"type": "text", "text": m["contenu"]}]})
    if messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": []})
    messages[0]["content"] = bloc + messages[0]["content"]

    reponse = _appeler(messages=messages, max_tokens=8000, effort=EFFORT_CHAT, schema_sortie=schema_chat(),
                       systeme=SYSTEME_CHAT)
    u = reponse.usage
    print(f"Discussion : {u.input_tokens} jetons lus (+{getattr(u, 'cache_read_input_tokens', 0) or 0} en cache), "
          f"{u.output_tokens} rédigés")
    texte = next((b.text for b in reponse.content if b.type == "text"), "")
    try:
        brut = json.loads(texte)
    except json.JSONDecodeError:
        brut = R.extraire_json(texte)
    if not isinstance(brut, dict) or not str(brut.get("reponse") or "").strip():
        raise HTTPException(502, "Claude n'a pas produit de réponse exploitable.")
    disponibles = set(contexte.get("coupes_analysees") or []) | {n for n, _ in coupes}
    montrees = []
    for c in brut.get("coupes") or []:
        if not isinstance(c, dict) or c.get("coupe") not in disponibles:
            continue
        boites = [{"boite": b, "libelle": str(x.get("libelle") or "")[:80]}
                  for x in c.get("boites") or [] if isinstance(x, dict) for b in [_boite(x)] if b]
        montrees.append({"coupe": int(c["coupe"]), "legende": str(c.get("legende") or "")[:200], "boites": boites})
    return {"reponse": str(brut["reponse"]).strip(), "coupes": montrees[:4]}
