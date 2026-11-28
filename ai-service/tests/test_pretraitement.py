import pathlib
import sys

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from pretraitement import carre_noir, echantillonner, fenetrage_ct, recadrer_photo  # noqa: E402


def test_fenetrage_ct_trois_canaux_du_notebook_officiel():
    hu = np.array([[-1024, 0, 40, 80, 215, 1024]], dtype=np.int16)
    rgb = fenetrage_ct(hu)
    assert rgb.shape == (1, 6, 3) and rgb.dtype == np.uint8
    assert rgb[0, 0].tolist() == [0, 0, 0]          # air : noir partout
    assert rgb[0, 5].tolist() == [255, 255, 255]    # os dense : blanc partout
    assert rgb[0, 3, 2] == 255 and rgb[0, 1, 2] == 0  # fenêtre cerveau 0-80 HU sur le bleu
    assert rgb[0, 4, 1] == 255                       # fenêtre parties molles -135/215 sur le vert


def test_echantillonnage_uniforme_sans_doublon():
    assert echantillonner(5, 10) == [0, 1, 2, 3, 4]
    idx = echantillonner(200, 8)
    assert len(idx) == 8 and idx[-1] == 199 and idx == sorted(set(idx))


def photo_ecran():
    """Faux cliché : mur clair en haut, bandeau d'onglets bleuté, fond noir et une « tête » grise au centre."""
    img = Image.new("RGB", (600, 800), (150, 148, 140))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 120, 599, 799], fill=(30, 30, 35))           # écran
    d.rectangle([20, 140, 580, 175], fill=(70, 80, 140))         # onglets (noms des patients)
    d.text((40, 150), "DIOP, IBRA  MM Lecture", fill=(230, 230, 240))
    d.ellipse([170, 300, 430, 600], fill=(235, 235, 235))        # crâne
    d.ellipse([190, 320, 410, 580], fill=(120, 120, 120))        # cerveau
    return img


def test_recadrage_retire_bandeau_et_mur():
    out, ok = recadrer_photo(photo_ecran())
    assert ok
    w, h = out.size
    assert 240 <= w <= 330 and 280 <= h <= 380               # autour du crâne seulement (+ marge)
    px = np.asarray(out)
    assert not ((px[..., 2].astype(int) - px[..., 0]) > 40).any()  # plus aucun pixel bleu du bandeau


def test_recadrage_impossible_renvoie_image_entiere():
    img = Image.new("RGB", (300, 300), (200, 200, 200))
    out, ok = recadrer_photo(img)
    assert not ok and out.size == (300, 300)


def test_carre_noir():
    assert carre_noir(Image.new("RGB", (100, 40), "white")).size == (100, 100)
