"""
Prétraitement des images avant MedGemma, sans modèle (testable sur n'importe quel poste).

- Photos d'écran : on ne garde que l'anatomie. Le bandeau d'onglets du logiciel (noms des patients),
  le cadre du moniteur, le mur et le bureau sont retirés par le recadrage.
- Scanner DICOM : fenêtrage en 3 canaux exactement comme le notebook CT officiel de MedGemma 1.5
  (Google-Health/medgemma, high_dimensional_ct_hugging_face.ipynb).
"""

import numpy as np
from PIL import Image as PILImage
from scipy import ndimage

# Notebook officiel : R = fenêtre large, V = parties molles, B = cerveau. MedGemma 1.5 a été entraîné sur
# des coupes encodées ainsi : elles apparaissent en couleur, c'est voulu.
FENETRES_CT = [(-1024, 1024), (-135, 215), (0, 80)]


def fenetrage_ct(hu: np.ndarray) -> np.ndarray:
    """Coupe en unités Hounsfield -> image RGB uint8, un fenêtrage par canal."""
    canaux = []
    for bas, haut in FENETRES_CT:
        c = (np.clip(hu, bas, haut).astype(np.float32) - bas) / (haut - bas) * 255.0
        canaux.append(c)
    return np.round(np.stack(canaux, axis=-1)).astype(np.uint8)


def echantillonner(n: int, nb_max: int) -> list:
    """Indices répartis uniformément sur tout le volume (formule du notebook officiel), sans doublon."""
    if n <= nb_max:
        return list(range(n))
    return sorted({int(round(i / nb_max * (n - 1))) for i in range(1, nb_max + 1)})


SEUIL_CLAIR = 62      # au-dessus : anatomie ; le fond de la visionneuse photographié va de 15 à 55 (reflets)
TAILLE_ANALYSE = 320  # le recadrage se calcule sur une miniature : rapide et insensible au moiré


def recadrer_photo(image: PILImage.Image, marge: float = 0.04):
    """Photo d'un écran -> zone anatomique seule. Retourne (image, recadrée ?).

    L'anatomie forme de grandes taches claires sur le fond noir de la visionneuse. Le bandeau d'onglets
    (noms des patients) est fin et très allongé, le mur et le bureau touchent le bord de la photo : ils sont
    écartés, comme les petites annotations. Si rien de fiable n'est trouvé, l'image reste entière."""
    img = image.convert("RGB")
    petit = img.copy()
    petit.thumbnail((TAILLE_ANALYSE, TAILLE_ANALYSE))
    rgb = np.asarray(petit, dtype=np.int16)
    gris = ndimage.gaussian_filter(rgb.mean(axis=-1).astype(np.float32), 1.5)
    h, w = gris.shape

    # Le scanner est en niveaux de gris ; les onglets, liserés et repères du logiciel sont en couleur
    couleur = ndimage.binary_dilation((rgb.max(axis=-1) - rgb.min(axis=-1)) > 28, iterations=1)
    clair = (gris > SEUIL_CLAIR) & ~couleur
    objets = ndimage.binary_fill_holes(ndimage.binary_closing(clair, iterations=2))
    objets = ndimage.binary_opening(objets, iterations=2)
    etiquettes, nb = ndimage.label(objets)
    if nb == 0:
        return img, False
    tailles = ndimage.sum(objets, etiquettes, range(1, nb + 1))
    boites = ndimage.find_objects(etiquettes)

    candidats = []
    for k, (taille, (sy, sx)) in enumerate(zip(tailles, boites), 1):
        bh, bw = sy.stop - sy.start, sx.stop - sx.start
        touche_bord = sy.start <= 1 or sx.start <= 1 or sy.stop >= h - 1 or sx.stop >= w - 1
        allonge = max(bw / max(bh, 1), bh / max(bw, 1)) > 5
        if touche_bord or allonge or taille < 0.01 * h * w:
            continue
        # Une coupe est posée sur le fond noir de la visionneuse ; le mur ou le bureau ne le sont pas
        objet = etiquettes == k
        anneau = ndimage.binary_dilation(objet, iterations=4) & ~objet
        if (gris[anneau] < SEUIL_CLAIR).mean() >= 0.6:
            candidats.append((taille, sy, sx))
    if not candidats:
        return img, False
    taille, ly, _ = max(candidats, key=lambda c: c[0])
    if taille < 0.04 * h * w:  # quelques taches : pas d'anatomie identifiable
        return img, False
    # Deux pieds ou deux jambes : côte à côte, donc à la même hauteur que le plus grand objet.
    # Le bandeau d'onglets (noms des patients) est au-dessus de l'anatomie : jamais retenu.
    retenus = [c for c in candidats
               if c[0] >= 0.25 * taille and min(c[1].stop, ly.stop) - max(c[1].start, ly.start) > 0]
    y0, y1 = min(c[1].start for c in retenus), max(c[1].stop for c in retenus)
    x0, x1 = min(c[2].start for c in retenus), max(c[2].stop for c in retenus)

    m = int(marge * max(h, w))
    sx_, sy_ = img.width / w, img.height / h
    boite = (max(0, int((x0 - m) * sx_)), max(0, int((y0 - m) * sy_)),
             min(img.width, int((x1 + m) * sx_)), min(img.height, int((y1 + m) * sy_)))
    return img.crop(boite), True


def carre_noir(image: PILImage.Image) -> PILImage.Image:
    """Centre l'image sur un fond noir carré : MedGemma redimensionne en 896x896 sans garder les proportions,
    une coupe allongée serait sinon déformée."""
    cote = max(image.size)
    fond = PILImage.new("RGB", (cote, cote), "black")
    fond.paste(image, ((cote - image.width) // 2, (cote - image.height) // 2))
    return fond


def mesures_qualite(image: PILImage.Image) -> dict:
    """Netteté (variance du laplacien) et contraste (écart-type) de l'anatomie, sur une image ramenée à 512 px.
    Le fond noir ajouté par carre_noir est exclu : il ferait croire à un contraste élevé."""
    img = image.convert("L")
    img.thumbnail((512, 512))
    g = np.asarray(img, dtype=np.float32)
    masque = ndimage.binary_erosion(g > 20, iterations=3)
    if masque.sum() < 0.05 * g.size:
        return {"nettete": 0.0, "contraste": 0.0}
    lap = ndimage.laplace(ndimage.gaussian_filter(g, 0.8))
    return {"nettete": round(float(lap[masque].var()), 1), "contraste": round(float(g[masque].std()), 1)}
