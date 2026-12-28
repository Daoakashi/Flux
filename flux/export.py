"""Copies exportées : filigrane visible (numéro d'export, compte, date, motif, empreinte de l'original).

L'original reste intact et gelé sur le PC ; seule la copie porte le filigrane. Le filigrane décourage la
diffusion hors du motif déclaré et permet de retrouver l'export au registre (avis juridique du 28/12/2026).
"""
import unicodedata

import cv2

from . import clips


def _ascii(texte):
    # les polices Hershey d'OpenCV ne connaissent que l'ASCII
    t = str(texte).replace("n°", "no").replace("·", "-").replace("…", "...")
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii")


def apposer(img, lignes):
    """Bandeau semi-opaque en bas + rappel discret en haut, à l'échelle de l'image (BGR, modifiée en place)."""
    h, w = img.shape[:2]
    echelle = max(0.35, w / 1600)
    ep = max(1, int(round(echelle * 2)))
    haut_ligne = int(28 * echelle) + 6
    bande = haut_ligne * len(lignes) + 8
    img[h - bande:h] = cv2.convertScaleAbs(img[h - bande:h], alpha=0.35)
    for i, ligne in enumerate(lignes):
        y = h - bande + 6 + haut_ligne * (i + 1) - 8
        cv2.putText(img, _ascii(ligne), (10, y), cv2.FONT_HERSHEY_SIMPLEX, echelle, (255, 255, 255), ep,
                    cv2.LINE_AA)
    for couleur, e in (((0, 0, 0), ep + 3), ((255, 255, 255), ep)):   # contour sombre : lisible sur fond clair
        cv2.putText(img, "COPIE EXPORTEE - NE PAS DIFFUSER", (10, int(30 * echelle) + 8), cv2.FONT_HERSHEY_SIMPLEX,
                    echelle * 0.9, couleur, e, cv2.LINE_AA)
    return img


def filigraner_image(source, destination, lignes):
    img = cv2.imread(source, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("photo illisible")
    apposer(img, lignes)
    if not cv2.imwrite(destination, img, [cv2.IMWRITE_JPEG_QUALITY, 90]):
        raise RuntimeError("écriture de la copie impossible")
    return destination


def filigraner_video(source, destination, lignes, max_images=9000):
    lecteur = cv2.VideoCapture(source)
    if not lecteur.isOpened():
        raise RuntimeError("vidéo illisible")
    fps = lecteur.get(cv2.CAP_PROP_FPS) or 10.0
    images = []
    try:
        while len(images) < max_images:
            ok, img = lecteur.read()
            if not ok:
                break
            images.append(apposer(img, lignes))
    finally:
        lecteur.release()
    if not images:
        raise RuntimeError("vidéo vide")
    clips.encoder(images, destination, fps)
    return destination
