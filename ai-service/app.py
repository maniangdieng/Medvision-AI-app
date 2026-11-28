"""
MedVision IA — Service d'inférence (MedGemma 1.5 4B + BioMedCLIP)

- BioMedCLIP ne pose plus de diagnostic : il reconnaît la région de chaque image, pour écarter les images
  hors sujet (dossier mélangé) et le signaler au radiologue.
- MedGemma rédige un compte rendu en JSON, validé par rapport.py avant d'être mis en forme. La technique
  est écrite par le code (faits connus), jamais par le modèle.
Ce service ne garde AUCUNE donnée patient : il reçoit des images, renvoie un rapport, et oublie tout.

Lancement :
    MEDVISION_API_KEY=xxxx HF_TOKEN=hf_xxx uvicorn app:app --host 0.0.0.0 --port 8000
"""

import gc
import hashlib
import io
import os
import pathlib
import re
import secrets
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from typing import List, Optional

import numpy as np
import torch
import torch.nn.functional as F
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image as PILImage
from PIL import ImageOps
from pydantic import BaseModel

import moteur_claude  # léger (pas de torch) : sert aussi à la discussion, quel que soit le moteur de lecture
import rapport as R
from pretraitement import carre_noir, echantillonner, fenetrage_ct, mesures_qualite, recadrer_photo

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
# strip() : une espace ou un retour à la ligne collé dans le secret Colab suffit à tout refuser
API_KEY = os.environ.get("MEDVISION_API_KEY", "").strip()
HF_TOKEN = os.environ.get("HF_TOKEN")
MAX_IMAGES = int(os.environ.get("MAX_IMAGES", "40"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "50"))
# Coupes conservées d'une série DICOM avant le choix de celles montrées à MedGemma
MAX_SLICES = int(os.environ.get("MAX_SLICES", "40"))
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

BIOMEDCLIP_REPO = "microsoft/BiomedCLIP-PubMedBERT_256-vit_base_patch16_224"
# MedGemma 1.5 lit mieux le scanner que la v1. MEDGEMMA_MODEL_ID=google/medgemma-4b-it pour comparer.
MEDGEMMA_ID = os.environ.get("MEDGEMMA_MODEL_ID", "google/medgemma-1.5-4b-it")
MEDGEMMA_REPLI = "google/medgemma-4b-it"
# Moteur de lecture : « medgemma » (GPU local) ou « claude » (API Anthropic, voir moteur_claude.py)
MOTEUR_IA = os.environ.get("MOTEUR_IA", "medgemma").strip().lower()

if not API_KEY:
    # Pas de clé = refus de démarrer : on n'expose jamais un modèle médical ouvert.
    raise RuntimeError("MEDVISION_API_KEY doit être défini avant de lancer le service.")


def _nb_coeurs():
    """Cœurs réellement alloués. Dans un conteneur, os.cpu_count() voit souvent tous les cœurs
    de la machine hôte : torch lance alors des dizaines de threads qui se gênent."""
    if os.environ.get("TORCH_THREADS"):
        return int(os.environ["TORCH_THREADS"])
    try:
        quota, periode = open("/sys/fs/cgroup/cpu.max").read().split()
        if quota != "max":
            return max(1, int(quota) // int(periode))
    except (OSError, ValueError):
        pass
    return os.cpu_count() or 1


def _cpu_bf16_natif():
    """Le processeur calcule-t-il en bfloat16 nativement (AVX512-BF16 ou AMX) ? Sinon il l'émule, très lentement."""
    try:
        drapeaux = open("/proc/cpuinfo").read()
    except OSError:
        return False
    return "avx512_bf16" in drapeaux or "amx_bf16" in drapeaux


if DEVICE == "cpu":
    torch.set_num_threads(_nb_coeurs())
# MedGemma est publié en bfloat16. On le garde aussi sur T4 (bfloat16 émulé, un peu plus lent) : en float16,
# les activations de Gemma 3 débordent et le texte devient incohérent. MEDGEMMA_DTYPE=float16 pour essayer.
_DTYPES = {"bfloat16": torch.bfloat16, "float16": torch.float16, "float32": torch.float32}
DTYPE = _DTYPES.get(os.environ.get("MEDGEMMA_DTYPE", ""),
                    torch.bfloat16 if DEVICE == "cuda" or _cpu_bf16_natif() else torch.float32)
# Plafond de sécurité : le JSON d'un rapport complet (rachis : 10 structures) fait 800 à 1 300 jetons.
MAX_NOUVEAUX_TOKENS = int(os.environ.get("MAX_NOUVEAUX_TOKENS", "2000"))
# 1.0 = aucune pénalité : dans un JSON, guillemets et accolades se répètent forcément.
PENALITE_REPETITION = float(os.environ.get("PENALITE_REPETITION", "1.0"))
# « Prompt lookup decoding » : les mots suivants sont devinés en recopiant une suite déjà présente dans le prompt
# (noms des structures…) puis vérifiés par MedGemma en UNE passe. En décodage glouton, le texte est identique.
PROMPT_LOOKUP = int(os.environ.get("PROMPT_LOOKUP", "10"))
# Coupes montrées à MedGemma (256 jetons chacune). Repli automatique si la mémoire du GPU ne suffit pas.
# Sur un seul T4 (16 Go), la 3e coupe sature déjà la mémoire : on commence à 3 pour ne pas perdre de temps en replis.
IMAGES_MEDGEMMA = int(os.environ.get("IMAGES_MEDGEMMA", "0")) or (
    6 if DEVICE == "cuda" and sum(torch.cuda.get_device_properties(i).total_memory
                                  for i in range(torch.cuda.device_count())) > 20e9 else 3)  # Kaggle T4 x2 : 30 Go
# Débuts de réponse imposés : sans eux, MedGemma 1.5 « réfléchit » d'abord en anglais pendant des centaines
# de jetons (bloc <unused94>thought), jusqu'à couper la réponse utile.
DEBUT_LECTURE = "COUPE "
DEBUT_JSON = '{"anomalies": ['
# Toutes les coupes gardées sont lues (par lots de IMAGES_MEDGEMMA), au plus MAX_LECTURE
MAX_LECTURE = int(os.environ.get("MAX_LECTURE", "30"))
# Une image n'est écartée que si BioMedCLIP est sûr qu'elle montre une autre région
SEUIL_REGION = float(os.environ.get("SEUIL_REGION", "0.6"))
# Empreinte du code (les 3 fichiers), renvoyée par /health : permet de vérifier à distance que Colab ou Modal
# exécute bien la dernière version (un notebook Colab rouvert depuis une ancienne copie garde l'ancien code)
ICI = pathlib.Path(__file__).resolve().parent
VERSION = hashlib.sha1("".join(
    (ICI / f).read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    for f in ("app.py", "rapport.py", "pretraitement.py", "moteur_claude.py") if (ICI / f).exists()
).encode()).hexdigest()[:8]

# ─────────────────────────────────────────────────────────────────────────────
# Chargement des modèles
# ─────────────────────────────────────────────────────────────────────────────
# Contrôle de région par BioMedCLIP : indispensable pour MedGemma ; avec Claude, qui repère lui-même un dossier
# mélangé, il est désactivé par défaut (~1 Go de mémoire en moins sur un petit serveur sans GPU)
CONTROLE_REGION = os.environ.get("CONTROLE_REGION", "0" if MOTEUR_IA == "claude" else "1") == "1"
if CONTROLE_REGION:
    import open_clip  # noqa: E402

    # Chargement officiel « hf-hub: » : construit la bonne architecture (l'ancien notebook laissait
    # l'encodeur texte PubMedBERT aléatoire).
    print("Chargement BioMedCLIP...")
    biomedclip_model, _, biomedclip_preprocess = open_clip.create_model_and_transforms("hf-hub:" + BIOMEDCLIP_REPO)
    biomedclip_model = biomedclip_model.to(DEVICE).eval()
    biomedclip_tokenizer = open_clip.get_tokenizer("hf-hub:" + BIOMEDCLIP_REPO)
    print(f"BioMedCLIP chargé sur {DEVICE}")
if MOTEUR_IA != "claude":
    from transformers import AutoModelForImageTextToText, AutoProcessor  # noqa: E402


def _charger_medgemma(modele_id):
    print(f"Chargement {modele_id} ({str(DTYPE).replace('torch.', '')}, {DEVICE}, {torch.get_num_threads()} threads)...")
    processeur = AutoProcessor.from_pretrained(modele_id, token=HF_TOKEN)
    # Attention « sdpa » : en mode « eager », l'encodeur d'image (4 096 patchs par coupe en 896 px) matérialise
    # une matrice d'attention de ~1 Go par coupe et par couche. C'est ce qui saturait le T4 dès 3 coupes.
    try:
        modele = AutoModelForImageTextToText.from_pretrained(modele_id, token=HF_TOKEN, dtype=DTYPE, device_map="auto",
                                                             attn_implementation=os.environ.get("MEDGEMMA_ATTN", "sdpa"))
    except (ValueError, ImportError) as e:
        print(f"Attention sdpa indisponible ({str(e)[:160]}) : attention par défaut")
        modele = AutoModelForImageTextToText.from_pretrained(modele_id, token=HF_TOKEN, dtype=DTYPE, device_map="auto")
    print(f"Attention : {getattr(getattr(modele, 'config', None), '_attn_implementation', '?')}")
    return processeur, modele.eval()


if MOTEUR_IA == "claude":  # MedGemma n'est pas chargé : le service tourne sans GPU
    NOM_MODELE = moteur_claude.MODELE
    print(f"Moteur de lecture : {NOM_MODELE} (API Anthropic)")
else:
    try:
        medgemma_processor, medgemma_model = _charger_medgemma(MEDGEMMA_ID)
    except Exception as e:  # conditions d'utilisation de la 1.5 pas encore acceptées sur Hugging Face, le plus souvent
        if MEDGEMMA_ID == MEDGEMMA_REPLI:
            raise
        print(f"⚠️  {MEDGEMMA_ID} indisponible ({type(e).__name__}: {str(e)[:200]}) — repli sur {MEDGEMMA_REPLI}")
        MEDGEMMA_ID = MEDGEMMA_REPLI
        medgemma_processor, medgemma_model = _charger_medgemma(MEDGEMMA_ID)
    NOM_MODELE = MEDGEMMA_ID.split("/")[-1]
    print(f"{NOM_MODELE} chargé")

# Une seule inférence GPU à la fois : deux analyses simultanées sur un T4 = mémoire saturée pour les deux
VERROU_GPU = threading.Lock()

# ─────────────────────────────────────────────────────────────────────────────
# BioMedCLIP : région de chaque image (plus aucun diagnostic)
# ─────────────────────────────────────────────────────────────────────────────
DESCRIPTIONS_REGIONS = {
    "cerveau": ["axial CT scan of the brain", "CT image of the head showing the skull and brain"],
    "face": ["CT scan of the paranasal sinuses and facial bones", "CT of the orbits and maxillary sinuses"],
    "cou": ["CT scan of the neck with thyroid and larynx"],
    "rachis": ["CT scan of the lumbar spine with vertebrae and intervertebral discs",
               "axial CT of a lumbar vertebra and spinal canal"],
    "thorax": ["chest CT scan showing the lungs", "chest X-ray"],
    "abdomen": ["abdominal CT scan showing the liver and kidneys", "coronal CT of the abdomen"],
    "pelvis": ["CT scan of the pelvis with bladder and hip bones"],
    "os": ["CT scan of the feet bones", "CT scan of the legs or knees", "X-ray of a limb bone"],
    "vaisseaux": ["CT angiography of the aorta"],
    "sein": ["mammography of the breast"],
    "hors_sujet": ["photograph of a computer screen with text", "blank black image"],
}
# Régions voisines : une coupe de crâne montre souvent la face, un scanner abdominal le rachis, etc.
COMPATIBLES = {
    "cerveau": {"cerveau", "face", "cou"}, "face": {"face", "cerveau", "cou"}, "cou": {"cou", "face", "cerveau", "thorax"},
    "rachis": {"rachis", "abdomen", "pelvis", "thorax"}, "thorax": {"thorax", "vaisseaux", "rachis", "abdomen"},
    "abdomen": {"abdomen", "pelvis", "rachis", "vaisseaux"}, "pelvis": {"pelvis", "abdomen", "rachis", "os"},
    "vaisseaux": {"vaisseaux", "thorax", "abdomen", "pelvis"}, "os": {"os", "pelvis", "rachis"}, "sein": {"sein", "thorax"},
}
_LIBELLES = [(r, d) for r, ds in DESCRIPTIONS_REGIONS.items() for d in ds]
_vecteurs_regions = None


def _cle_region(partie_corps: str = "") -> str:
    """Valeur envoyée par le backend (thorax, cerveau…) ou texte libre -> clé de région."""
    pc = (partie_corps or "").lower().strip()
    if pc in R.NOMS_REGIONS:
        return pc
    if pc in ("général", "generale", ""):
        return "general"
    # Texte libre : « os » doit passer après rachis, sinon « colonne » ou « vertèbre » finiraient en os des membres
    for cle, mots in [("rachis", ["rachis", "vert", "colonne", "lombaire", "cervical", "dorsal", "disque", "spine"]),
                      ("face", ["sinus", "face", "orbite", "maxill", "rocher"]),
                      ("pelvis", ["bassin", "pelvi", "vessie", "prostate", "utérus", "uterus", "ovaire"]),
                      ("vaisseaux", ["angio", "vaisseau", "aorte", "artère", "artere", "veine", "embol"]),
                      ("sein", ["sein", "mammo", "breast"]), ("cou", ["thyro", "orl", "larynx", "neck"]),
                      ("thorax", ["thorax", "poumon", "chest", "pulm"]),
                      ("cerveau", ["cerveau", "crane", "crâne", "brain", "head", "neuro"]),
                      ("abdomen", ["abdomen", "abdomin", "foie", "rein", "hepat", "digestif"]),
                      ("os", ["genou", "hanche", "fracture", "membre", "pied", "jambe"])]:
        if any(m in pc for m in mots):
            return cle
    return "general"


@torch.inference_mode()
def region_image(image_pil):
    """Région la plus probable d'une image et sa probabilité (softmax sur toutes les descriptions)."""
    global _vecteurs_regions
    dev = next(biomedclip_model.parameters()).device
    if _vecteurs_regions is None:
        tokens = biomedclip_tokenizer([d for _, d in _LIBELLES]).to(dev)
        _vecteurs_regions = F.normalize(biomedclip_model.encode_text(tokens).float(), dim=-1)
    img_f = F.normalize(biomedclip_model.encode_image(biomedclip_preprocess(image_pil).unsqueeze(0).to(dev)).float(), dim=-1)
    probs = F.softmax((img_f @ _vecteurs_regions.T).squeeze(0) * 100.0, dim=-1).tolist()
    par_region = {}
    for (r, _), p in zip(_LIBELLES, probs):
        par_region[r] = par_region.get(r, 0.0) + p
    meilleure = max(par_region, key=par_region.get)
    return meilleure, round(par_region[meilleure], 3)


def controler_dossier(images, cle, exclure=True):
    """Écarte les images d'une autre région (dossier mélangé) — seulement si BioMedCLIP est sûr de lui
    et s'il reste la majorité du dossier. Retourne (indices gardés, détections, alertes).
    `exclure=False` (moteur Claude) : toutes les images sont lues, seule l'alerte est donnée."""
    if not CONTROLE_REGION:
        return list(range(len(images))), [], []
    detections, hors = [], []
    for i, (img, nom) in enumerate(images):
        try:
            r, p = region_image(img)
        except Exception as e:  # une image illisible ne bloque pas le dossier
            detections.append({"image": nom, "region": "inconnue", "erreur": str(e)[:120]})
            continue
        detections.append({"image": nom, "region": r, "confiance": p})
        if cle in COMPATIBLES and p >= SEUIL_REGION and r not in COMPATIBLES[cle]:
            hors.append((i, r))
    alertes = []
    gardes = [i for i in range(len(images)) if i not in {h[0] for h in hors}]
    if hors:
        details = ", ".join(f"image {i + 1} ({R.NOMS_REGIONS.get(r, 'hors sujet')})" for i, r in hors)
        if not exclure:
            alertes.append(f"Dossier hétérogène : {len(hors)} image(s) semblent montrer une autre région — {details}. "
                           "Toutes les images ont été lues ; vérifier qu'il s'agit du bon patient.")
            gardes = list(range(len(images)))
        elif len(gardes) >= len(images) / 2:
            alertes.append(f"Dossier hétérogène : {len(hors)} image(s) d'une autre région exclue(s) de l'analyse — {details}. "
                           "Vérifier qu'il s'agit du bon patient.")
        else:
            alertes.append(f"Dossier hétérogène : la majorité des images ne semble pas correspondre à la région demandée "
                           f"({details}). Région ou dossier à vérifier.")
            gardes = list(range(len(images)))
    return gardes, detections, alertes


# ─────────────────────────────────────────────────────────────────────────────
# MedGemma : compte rendu JSON -> validation -> texte
# ─────────────────────────────────────────────────────────────────────────────
def _choisir_coupes(gardes, nb):
    """Coupes réparties sur le dossier, sans ses extrémités (vertex, base du crâne, bas du volume : rarement
    les plus informatives). Avec 2 coupes : à 1/3 et 2/3 du dossier. Indices dans `images`."""
    n = len(gardes)
    if n <= nb:
        return list(gardes)
    return sorted({gardes[round((k + 1) / (nb + 1) * (n - 1))] for k in range(nb)})


@torch.inference_mode()
def generer_rapport(images, gardes, cle, modalite, indication="", patient_info="", question="",
                    alertes_dossier=(), photos=True, prompt_test="", nb_coupes=0, infos=()):
    """Retourne (texte, rapport_json, alertes, coupes_lues, json_brut, sortie_modele).
    1) Lecture : MedGemma décrit TOUTES les coupes gardées, par lots (la mémoire d'un T4 limite le nombre
       d'images par passage). 2) Synthèse, en texte seul : le JSON du compte rendu est établi à partir de
       l'ensemble des lectures. Numéros de coupe = position dans le dossier (1…n).
    `prompt_test` (essais sans redémarrer le serveur) remplace le prompt de lecture ; <<COUPES>> y devient
    la liste des coupes du lot."""
    nb = len(images)
    a_lire = _choisir_coupes(gardes, nb_coupes or MAX_LECTURE)
    taille, lectures, lues, k = IMAGES_MEDGEMMA, [], [], 0
    while k < len(a_lire):
        lot = a_lire[k:k + taille]
        coupes = [i + 1 for i in lot]
        prompt = (prompt_test.replace("<<COUPES>>", ", ".join(map(str, coupes))) if prompt_test.strip() else
                  R.prompt_lecture(cle, modalite, nb, coupes, indication, patient_info))
        contenu = []
        for i in lot:  # même disposition que le notebook CT officiel : image puis son numéro
            contenu += [{"type": "image", "image": images[i][0]}, {"type": "text", "text": f"COUPE {i + 1}"}]
        messages = [{"role": "user", "content": contenu + [{"type": "text", "text": prompt}]},
                    {"role": "assistant", "content": [{"type": "text", "text": DEBUT_LECTURE}]}]
        try:
            lectures.append((DEBUT_LECTURE + _generer(messages, 110 * len(lot) + 60)).strip())
        except torch.cuda.OutOfMemoryError:
            gc.collect()
            torch.cuda.empty_cache()
            if taille == 1:
                raise
            taille -= 1
            print(f"Mémoire GPU insuffisante pour {len(lot)} coupes : lots de {taille}")
            continue
        lues += coupes
        k += len(lot)
    lecture = "\n".join(lectures)

    prompt = R.construire_prompt(cle, modalite, nb, lues, indication, patient_info, question, alertes_dossier, lecture)
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]},
                {"role": "assistant", "content": [{"type": "text", "text": DEBUT_JSON}]}]
    sortie = DEBUT_JSON + _generer(messages)
    brut = R.extraire_json(sortie)
    if brut is None:  # une seconde chance, plus directive
        messages[0]["content"][-1]["text"] += "\n\nATTENTION : réponds IMPÉRATIVEMENT par l'objet JSON complet, sans texte autour."
        sortie = DEBUT_JSON + _generer(messages)
        brut = R.extraire_json(sortie)
    if brut is None:
        raise HTTPException(502, "Le modèle n'a pas produit de compte rendu structuré exploitable (2 essais).")
    valide, alertes, _ = R.valider(brut, cle, modalite, lues)
    qualite = R.qualite_images(list(infos), len(lues)) if infos else None
    texte = R.rendre_texte(valide, modalite, cle, indication, nb, lues, alertes_dossier, photos, qualite)
    return texte, valide, alertes, lues, brut, f"LECTURE :\n{lecture}\n\nJSON :\n{sortie}"


def _generer(messages, max_nouveaux=MAX_NOUVEAUX_TOKENS):
    suite = messages[-1]["role"] == "assistant"  # réponse déjà commencée : le modèle la poursuit
    inputs = medgemma_processor.apply_chat_template(
        messages, add_generation_prompt=not suite, continue_final_message=suite, tokenize=True,
        return_dict=True, return_tensors="pt",
    ).to(medgemma_model.device, dtype=DTYPE)
    input_len = inputs["input_ids"].shape[-1]
    t0 = time.perf_counter()
    options = dict(max_new_tokens=max_nouveaux, do_sample=False, repetition_penalty=PENALITE_REPETITION)
    outputs = None
    if PROMPT_LOOKUP:
        try:
            outputs = medgemma_model.generate(**inputs, **options, prompt_lookup_num_tokens=PROMPT_LOOKUP)
        except torch.cuda.OutOfMemoryError:
            raise
        except Exception as e:  # version de transformers ou cache du modèle incompatible : génération classique
            print(f"Prompt lookup indisponible ({type(e).__name__}: {str(e)[:160]}), génération classique")
    if outputs is None:
        outputs = medgemma_model.generate(**inputs, **options)
    nb = outputs.shape[-1] - input_len
    duree = time.perf_counter() - t0
    print(f"{NOM_MODELE} : {input_len} jetons lus, {nb} rédigés en {duree:.1f} s ({nb / duree:.1f} jetons/s)")
    texte = medgemma_processor.decode(outputs[0][input_len:], skip_special_tokens=True)
    texte = re.sub(r"<unused94>.*?(<unused95>|$)", "", texte, flags=re.S)  # raisonnement interne éventuel
    del inputs, outputs
    torch.cuda.empty_cache()
    return texte


# ─────────────────────────────────────────────────────────────────────────────
# Entrées : images, ZIP, NIfTI, DICOM
# ─────────────────────────────────────────────────────────────────────────────
EXT_IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
EXT_NIFTI = (".nii", ".nii.gz")
EXT_DICOM = (".dcm", ".dicom")


def redimensionner(image, taille=896):
    """896 px : la résolution d'entrée de MedGemma. Fond noir carré pour ne pas déformer la coupe."""
    img = carre_noir(image.convert("RGB"))
    img.thumbnail((taille, taille), PILImage.LANCZOS)
    return img


def photo_vers_pil(data_bytes):
    """Photo d'écran : orientation EXIF, recadrage sur l'anatomie (retire le bandeau des noms de patients).
    Retourne (image, infos de qualité connues seulement avant redimensionnement)."""
    img = ImageOps.exif_transpose(PILImage.open(io.BytesIO(data_bytes))).convert("RGB")
    infos = {"photo": True, "resolution": img.size}
    img, infos["recadree"] = recadrer_photo(img)
    return redimensionner(img), infos


def nifti_vers_coupes(data_bytes, nom, nb_coupes_max=MAX_SLICES):
    import nibabel as nib
    suffix = ".nii.gz" if nom.endswith(".gz") else ".nii"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(data_bytes)
        tmp.flush()
        data = nib.load(tmp.name).get_fdata()
    if data.ndim != 3:
        return []
    # Un NIfTI de scanner est en Hounsfield : même fenêtrage 3 canaux que le notebook officiel
    ct = data.min() < -500
    if not ct:
        vmin, vmax = data.min(), data.max()
        data = ((data - vmin) / (vmax - vmin) * 255 if vmax > vmin else np.zeros_like(data)).astype(np.uint8)
    coupes = []
    for idx in echantillonner(data.shape[2], nb_coupes_max):
        tranche = data[:, :, idx]
        img = PILImage.fromarray(fenetrage_ct(tranche) if ct else tranche)
        coupes.append((redimensionner(img), f"{nom}_coupe_{idx:03d}"))
    return coupes


def est_dicom(data_bytes):
    # Préambule DICOM standard : 128 octets puis « DICM ». Les PACS exportent souvent des fichiers sans extension.
    return len(data_bytes) > 132 and data_bytes[128:132] == b"DICM"


def _lire_dicom(data_bytes, pixels=True):
    import pydicom
    return pydicom.dcmread(io.BytesIO(data_bytes), force=True, stop_before_pixels=not pixels)


def _vers_uint8(arr):
    arr = arr.astype(np.float32)
    vmin, vmax = float(arr.min()), float(arr.max())
    arr = (arr - vmin) / (vmax - vmin) * 255 if vmax > vmin else np.zeros_like(arr)
    return arr.astype(np.uint8)


def _dicom_vers_pil(ds, arr):
    """Une image DICOM -> PIL. Scanner : unités Hounsfield puis fenêtrage 3 canaux du notebook officiel
    MedGemma 1.5. Autres modalités : fenêtrage choisi par l'appareil."""
    from pydicom.pixels import apply_modality_lut, apply_voi_lut
    if arr.ndim == 3 and arr.shape[-1] == 3:  # couleur (échographie, captures)
        return redimensionner(PILImage.fromarray(_vers_uint8(arr)))
    arr = apply_modality_lut(arr, ds)  # valeurs brutes -> unités réelles (Hounsfield en scanner)
    if str(ds.get("Modality", "")).upper() == "CT":
        return redimensionner(PILImage.fromarray(fenetrage_ct(arr)))
    if "WindowCenter" in ds or "VOILUTSequence" in ds:
        arr = apply_voi_lut(arr, ds)
    img = _vers_uint8(arr)
    if str(ds.get("PhotometricInterpretation", "")).upper() == "MONOCHROME1":
        img = 255 - img  # MONOCHROME1 : le blanc vaut 0, on inverse pour un affichage radiologique normal
    return redimensionner(PILImage.fromarray(img))


def dicom_vers_images(data_bytes, nom, nb_coupes_max=MAX_SLICES):
    ds = _lire_dicom(data_bytes)
    arr = ds.pixel_array
    nb_frames = int(ds.get("NumberOfFrames", 1) or 1)
    if nb_frames > 1:  # multi-frame : ciné, tomosynthèse, scanner enregistré en un seul fichier
        return [(_dicom_vers_pil(ds, arr[i]), f"{nom}_image_{i:03d}") for i in echantillonner(nb_frames, nb_coupes_max)]
    return [(_dicom_vers_pil(ds, arr), nom)]


def _position(ds):
    """Position de la coupe le long de l'axe du patient (plus fiable que le numéro d'instance)."""
    try:
        return float(ds.ImagePositionPatient[2])
    except Exception:
        return float(ds.get("InstanceNumber", 0) or 0)


def serie_dicom_vers_coupes(entrees, nb_coupes_max=MAX_SLICES):
    """DICOM trouvés dans un ZIP : regroupés par série, triés par position, échantillonnés uniformément."""
    series = {}
    for nom, data in entrees:
        try:
            ds = _lire_dicom(data, pixels=False)
        except Exception:
            continue
        series.setdefault(str(ds.get("SeriesInstanceUID", nom)), []).append((_position(ds), nom, data))
    out = []
    for coupes in series.values():
        coupes.sort(key=lambda c: c[0])
        for i in echantillonner(len(coupes), nb_coupes_max):
            _, nom, data = coupes[i]
            try:
                out.extend(dicom_vers_images(data, nom, nb_coupes_max=3))
            except Exception:
                continue  # compression non prise en charge, pixels absents (rapport structuré)…
    return out


def charger_fichier(nom, data_bytes):
    """Retourne une liste [(PIL, nom, infos)] à partir d'une image, d'un NIfTI, d'un DICOM ou d'un ZIP."""
    nom_l = nom.lower()
    if nom_l.endswith(".zip"):
        out, dicoms = [], []
        with zipfile.ZipFile(io.BytesIO(data_bytes)) as z:
            for info in z.infolist():
                n = info.filename
                if info.is_dir() or n.startswith("__MACOSX") or "/." in n:
                    continue
                if info.file_size > MAX_FILE_MB * 1024 * 1024:
                    continue
                base, data = os.path.basename(n), z.read(info)
                if base.lower().endswith(EXT_DICOM) or est_dicom(data):
                    dicoms.append((base, data))  # traités ensemble : il faut voir toute la série pour la trier
                    continue
                out.extend(charger_fichier(base, data))
                if len(out) >= MAX_IMAGES:
                    break
        if dicoms:
            out.extend((img, n, {"photo": False}) for img, n in serie_dicom_vers_coupes(dicoms))
        return out
    if nom_l.endswith(EXT_NIFTI):
        return [(img, n, {"photo": False}) for img, n in nifti_vers_coupes(data_bytes, nom)]
    if nom_l.endswith(EXT_DICOM) or est_dicom(data_bytes):
        try:
            return [(img, n, {"photo": False}) for img, n in dicom_vers_images(data_bytes, nom)]
        except Exception:
            return []
    if os.path.splitext(nom_l)[1] in EXT_IMAGES:
        try:
            img, infos = photo_vers_pil(data_bytes)
            return [(img, nom, infos)]
        except Exception:
            return []
    return []


# ─────────────────────────────────────────────────────────────────────────────
# API
# ─────────────────────────────────────────────────────────────────────────────
app = FastAPI(title="MedVision IA", version="3.0", docs_url=None, redoc_url=None)


def verifier_cle(x_api_key: Optional[str] = Header(default=None)):
    if not x_api_key or not secrets.compare_digest(x_api_key, API_KEY):
        raise HTTPException(status_code=401, detail="Clé API invalide")


@app.get("/health")
def health():
    vram = (torch.cuda.memory_reserved(0) / 1e9) if torch.cuda.is_available() else 0
    return {"status": "ok", "device": DEVICE, "version": VERSION, "vram_gb": round(vram, 1),
            "models": (["BiomedCLIP"] if CONTROLE_REGION else []) + [NOM_MODELE], "occupe": VERROU_GPU.locked()}


def analyser_fichiers(fichiers, region="", patient_label="", indication="", question="",
                      modalite="", patient_info="", prompt_test="", nb_coupes=0):
    """Cœur de l'analyse, sans FastAPI : partagé par la route /analyze (Colab, Docker)
    et par le moteur de modal_app.py. `fichiers` : liste de (nom, octets)."""
    images = []
    for nom, data in fichiers:
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            raise HTTPException(413, f"Fichier trop volumineux : {nom}")
        images.extend(charger_fichier(nom, data))
        if len(images) >= MAX_IMAGES:
            images = images[:MAX_IMAGES]
            break
    if not images:
        raise HTTPException(400, "Aucune image exploitable (PNG, JPG, DICOM, NIfTI ou ZIP).")
    photos = any(q["photo"] for _, _, q in images)
    infos = [{**q, **mesures_qualite(img)} for img, _, q in images]
    images = [(img, nom) for img, nom, _ in images]
    cle = _cle_region(region)
    modalite = modalite.strip() or "Imagerie (modalité non précisée)"

    with VERROU_GPU:
        t0 = time.perf_counter()
        gardes, detections, alertes_dossier = controler_dossier(images, cle, exclure=MOTEUR_IA != "claude")
        print(f"BioMedCLIP : {len(images)} image(s) en {time.perf_counter() - t0:.1f} s, {len(gardes)} gardée(s)")
        for i, q in enumerate(infos):
            q["ecartee"] = i not in gardes
        try:
            generer = moteur_claude.generer_rapport if MOTEUR_IA == "claude" else generer_rapport
            texte, valide, alertes, coupes, brut, sortie = generer(
                images, gardes, cle, modalite, indication, patient_info, question, alertes_dossier, photos,
                prompt_test, nb_coupes, infos)
        except torch.cuda.OutOfMemoryError:
            gc.collect()
            torch.cuda.empty_cache()
            raise HTTPException(503, "Mémoire GPU insuffisante — réessayez avec moins d'images.")
    print(f"Analyse complète en {time.perf_counter() - t0:.1f} s ; {len(alertes)} correction(s) du validateur")

    return {
        "rapport": texte,
        "nb_images": len(images),
        # Contexte interne, stocké pour traçabilité : région de chaque image et corrections du validateur
        "detections": detections,
        "rapport_json": valide,
        "alertes_validation": alertes,
        "sortie_brute": brut,  # JSON du modèle avant validation : pour mesurer ce que le validateur corrige
        "sortie_modele": sortie,  # texte complet (lecture coupe par coupe + JSON)
        "alertes_dossier": alertes_dossier,
        "coupes_analysees": coupes,
        # Repères des anomalies (rectangles en millièmes) et coupes telles que l'IA les a lues : le radiologue
        # retrouve ce que l'IA a vu, y compris pour un DICOM que le navigateur ne sait pas afficher
        "reperes": moteur_claude.extraire_reperes(brut, coupes) if MOTEUR_IA == "claude" else [],
        "coupes_images": [{"coupe": n, "nom": images[n - 1][1], "jpeg": moteur_claude.jpeg_base64(images[n - 1][0])}
                          for n in coupes],
        "modele": NOM_MODELE + (" + BioMedCLIP (contrôle de région)" if CONTROLE_REGION else ""),
        "genere_le": datetime.now().isoformat(),
    }


class CoupeChat(BaseModel):
    coupe: int
    jpeg: str  # JPEG en base64, tel que renvoyé par l'analyse


class MessageChat(BaseModel):
    role: str  # "user" | "assistant"
    contenu: str


class DemandeChat(BaseModel):
    question: str
    contexte: dict = {}
    coupes: List[CoupeChat] = []
    historique: List[MessageChat] = []


@app.post("/chat", dependencies=[Depends(verifier_cle)])
async def chat(d: DemandeChat):
    """Question du radiologue sur le compte rendu proposé (toujours via Claude, quel que soit le moteur)."""
    if not d.question.strip():
        raise HTTPException(400, "Question vide")
    return await run_in_threadpool(moteur_claude.discuter, d.contexte, [(c.coupe, c.jpeg) for c in d.coupes],
                                   [m.model_dump() for m in d.historique], d.question.strip()[:4000])


@app.post("/analyze", dependencies=[Depends(verifier_cle)])
async def analyze(
    files: List[UploadFile] = File(...),
    region: str = Form(""),
    patient_label: str = Form(""),
    indication: str = Form(""),
    question: str = Form(""),
    modalite: str = Form(""),
    patient_info: str = Form(""),
):
    fichiers = [(f.filename or "image", await f.read()) for f in files]
    # Hors de la boucle d'événements : /health répond pendant une analyse (et indique « occupe »)
    return await run_in_threadpool(analyser_fichiers, fichiers, region, patient_label, indication, question,
                                   modalite, patient_info)


# Analyse en tâche de fond : le tunnel Cloudflare gratuit coupe toute requête au bout de 100 s (erreur 524),
# or une analyse de 6 coupes sur T4 dure plus longtemps. Le client dépose, puis interroge /tache/{id}.
TACHES = {}
DUREE_VIE_TACHE = 3600


def _executer_tache(ident, *args):
    try:
        TACHES[ident].update(etat="termine", resultat=analyser_fichiers(*args))
    except HTTPException as e:
        TACHES[ident].update(etat="erreur", code=e.status_code, detail=e.detail)
    except Exception as e:  # toute erreur doit être rendue au client, sinon il attendrait indéfiniment
        TACHES[ident].update(etat="erreur", code=500, detail=f"{type(e).__name__}: {str(e)[:300]}")


@app.post("/analyze/tache", dependencies=[Depends(verifier_cle)])
async def analyze_tache(
    files: List[UploadFile] = File(...),
    region: str = Form(""),
    patient_label: str = Form(""),
    indication: str = Form(""),
    question: str = Form(""),
    modalite: str = Form(""),
    patient_info: str = Form(""),
    prompt_test: str = Form(""),
    nb_coupes: int = Form(0),
):
    fichiers = [(f.filename or "image", await f.read()) for f in files]
    maintenant = time.time()
    for k in [k for k, t in TACHES.items() if maintenant - t["cree"] > DUREE_VIE_TACHE]:
        del TACHES[k]  # résultats jamais relus : on ne garde rien plus d'une heure
    ident = secrets.token_urlsafe(12)
    TACHES[ident] = {"etat": "en_cours", "cree": maintenant}
    threading.Thread(target=_executer_tache, daemon=True,
                     args=(ident, fichiers, region, patient_label, indication, question, modalite, patient_info,
                           prompt_test, nb_coupes)).start()
    return {"tache": ident}


@app.get("/tache/{ident}", dependencies=[Depends(verifier_cle)])
def lire_tache(ident: str):
    t = TACHES.get(ident)
    if t is None:
        raise HTTPException(404, "Tâche inconnue ou expirée")
    if t["etat"] == "en_cours":
        return {"etat": "en_cours", "depuis_s": round(time.time() - t["cree"])}
    del TACHES[ident]  # rendu une seule fois, puis oublié
    return {k: v for k, v in t.items() if k != "cree"}
