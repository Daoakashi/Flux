"""« Améliorer Flux » : deux aides facultatives, désactivées d'origine et indépendantes.

1. Statistiques techniques. Une fois par semaine, un petit rapport de chiffres (vitesse d'analyse, pannes, type de
   puce) part vers le serveur Flux. Ni image, ni nom, ni adresse, ni horaire de passage, ni identifiant du PC. Le
   contenu exact est affichable à tout moment.

2. Images d'un site d'essai. Pour entraîner le modèle, sur un lieu dont toutes les personnes filmées sont d'accord.
   Les images restent sur ce PC : Flux n'a AUCUNE fonction pour les envoyer. Elles s'exportent à la main dans une
   archive. Loi caméras du 21 mars 2007, art. 9 : seul le responsable du traitement a accès aux images ; un magasin ouvert
   au public ne doit donc pas activer cette collecte.
"""
import json
import os
import platform
import random
import re
import shutil
import threading
import time
import urllib.request
import zipfile

import cv2

from . import config
from .config import RACINE

DOSSIER = os.path.join(RACINE, "fluxlite")
FICHIER_COMPTEURS = os.path.join(DOSSIER, "ameliorer.json")
FICHIER_SITE = os.path.join(DOSSIER, "site_essai.json")
SEMAINE = 7 * 86400
DUREE_COLLECTE = 30 * 86400  # la collecte d'images s'arrête d'elle-même, et les images de plus de 30 jours s'effacent
IMAGES_MAX = 3000
FORMAT = 1
ENGAGEMENTS = [
    "Ce lieu n'est pas ouvert au public (bureau, local ou atelier d'essai).",
    "Toutes les personnes filmées savent que leurs images servent à entraîner un modèle, et elles ont donné leur accord.",
    "Une personne qui change d'avis peut le dire, et ses images seront effacées.",
    "Aucun mineur n'est filmé.",
]


def _lire(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _ecrire(chemin, d):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, chemin)


# --- 1. statistiques techniques ---------------------------------------------------------------------------------------
def famille_erreur(texte):
    """Seulement une famille d'erreur : le texte complet pourrait contenir un chemin, un nom ou une adresse."""
    t = str(texte).lower()
    for mot, famille in (("memory", "memoire"), ("mémoire", "memoire"), ("cuda", "cuda"), ("intel_gpu", "puce_intel"),
                         ("[gpu]", "puce_intel"), ("npu", "npu"), ("openvino", "openvino"), ("onnx", "onnx")):
        if mot in t:
            return famille
    return "autre"


def _tranche(n, bornes):
    for b in bornes:
        if n <= b:
            return f"<={b}"
    return f">{bornes[-1]}"


def _processeur():
    nom = ""
    try:
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                nom = winreg.QueryValueEx(k, "ProcessorNameString")[0]
        else:
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                nom = next((x.split(":", 1)[1] for x in f if x.startswith("model name")), "")
    except (OSError, StopIteration):
        pass
    return re.sub(r"\s+", " ", re.sub(r"[^\w .@()+-]", "", nom)).strip()[:60] or platform.machine()


class Statistiques:
    """Compteurs de la semaine. Rien n'est compté tant que l'option est désactivée."""

    def __init__(self):
        self._verrou = threading.Lock()
        self.cfg = None
        self._d = None
        self._t = 0.0
        self._envoi = False

    def actif(self):
        return self.cfg is not None and bool(self.cfg.get("ameliorer.statistiques"))

    def _donnees(self):
        if self._d is None:
            self._d = _lire(FICHIER_COMPTEURS)
        self._d.setdefault("depuis", time.time())
        for k in ("compteurs", "sommes"):
            if not isinstance(self._d.get(k), dict):
                self._d[k] = {}
        return self._d

    def noter(self, cle, n=1):
        if self.actif():
            with self._verrou:
                c = self._donnees()["compteurs"]
                c[cle] = c.get(cle, 0) + n

    def mesurer(self, cle, valeur):
        if self.actif():
            with self._verrou:
                s = self._donnees()["sommes"].setdefault(cle, [0, 0.0])
                s[0] += 1
                s[1] += float(valeur)

    def effacer(self):
        with self._verrou:
            self._d = {"depuis": time.time(), "compteurs": {}, "sommes": {}}
            try:
                _ecrire(FICHIER_COMPTEURS, self._d)
            except OSError:
                pass

    def rapport(self, cameras):
        """Contenu EXACT de l'envoi : c'est aussi ce que montre « Voir ce qui partirait »."""
        cfg = self.cfg
        with self._verrou:
            d = self._donnees()
            compteurs, sommes = dict(d["compteurs"]), {k: tuple(v) for k, v in d["sommes"].items()}
            jours = max(1, round((time.time() - d["depuis"]) / 86400))
        return {
            "format": FORMAT, "version": f"{config.APP_VERSION} {config.APP_CANAL}".strip(), "jours": min(jours, 60),
            "systeme": platform.system(), "processeur": _processeur(), "coeurs": os.cpu_count() or 0,
            "cameras": _tranche(cameras, (1, 4, 8, 16, 32)), "niveau": cfg.get("detection.niveau"),
            "boost": bool(cfg.get("detection.boost")), "decodage": cfg.get("systeme.decodage"),
            "suivi_renforce": bool(cfg.get("detection.suivi_renforce")),
            "moyennes": {k: round(s / n, 1) for k, (n, s) in sorted(sommes.items()) if n},
            "compteurs": dict(sorted(compteurs.items())),
        }

    def cycle(self, cfg, pages):
        """Appelé toutes les 2 s par l'interface ; une mesure par minute, un envoi par semaine."""
        self.cfg = cfg
        if not self.actif() or time.time() - self._t < 60:
            return
        self._t = time.time()
        for p in pages:
            d = p.detecteur
            if d is None or not p.recoit_image():
                continue
            self.noter("minutes_camera")
            if d.fps_analyse:
                self.mesurer("analyses_par_seconde", min(d.fps_analyse, 200))
            if getattr(d.pipeline, "temps_analyse", 0):
                self.mesurer("duree_analyse_ms", d.pipeline.temps_analyse * 1000)
            if d.resolution:
                self.noter(f"resolution_{_tranche(d.resolution[1], (480, 720, 1080, 1440))}")
        with self._verrou:
            d = self._donnees()
            pret = time.time() - d["depuis"] >= SEMAINE and time.time() >= d.get("pas_avant", 0)
            try:
                _ecrire(FICHIER_COMPTEURS, d)
            except OSError:
                pass
        if pret and not self._envoi:
            self._envoi = True
            r = self.rapport(len(pages))
            threading.Thread(target=self._envoyer, args=(r,), daemon=True, name="flux-ameliorer").start()

    def _envoyer(self, rapport):
        try:
            envoyer(self.cfg, rapport)
            self.effacer()
        except Exception:  # noqa: BLE001  — facultatif : jamais de message d'erreur, nouvel essai demain
            with self._verrou:
                self._donnees()["pas_avant"] = time.time() + 86400
        finally:
            self._envoi = False


def envoyer(cfg, rapport):
    """Envoi sans identifiant : ni clé du PC, ni signature, ni nom."""
    from . import nuage
    base = nuage.adresse(cfg)
    if not base:
        raise OSError("aucun serveur Flux")
    req = urllib.request.Request(base.rstrip("/") + "/api/ameliorer", data=json.dumps(rapport).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "Flux"})
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read(1000)


STATS = Statistiques()


# --- 2. images d'un site d'essai ----------------------------------------------------------------------------------------
class SiteEssai:
    """Collecte locale d'images pour l'entraînement. Active seulement après les engagements, caméra par caméra."""

    def __init__(self):
        self._verrou = threading.Lock()
        self._d = None
        self._prochaine = {}  # (caméra, raison) -> heure de la prochaine image
        self._n = None

    def etat(self):
        if self._d is None:
            self._d = _lire(FICHIER_SITE)
        return self._d

    def actif(self, camera=None):
        d = self.etat()
        return (bool(d.get("actif")) and d.get("engagements") == ENGAGEMENTS and time.time() < d.get("fin", 0)
                and (camera is None or camera in d.get("cameras", [])))

    def activer(self, responsable, cameras, engagements, flouter=False):
        if [str(e) for e in engagements] != ENGAGEMENTS:
            raise ValueError("Les quatre engagements doivent être cochés.")
        if len(responsable.strip()) < 3:
            raise ValueError("Indiquez le nom de la personne responsable de ce site d'essai.")
        if not cameras:
            raise ValueError("Choisissez au moins une caméra.")
        self._d = {"actif": True, "responsable": responsable.strip()[:80], "cameras": list(cameras),
                   "engagements": list(engagements), "flouter": bool(flouter), "debut": time.time(),
                   "fin": time.time() + DUREE_COLLECTE}
        _ecrire(FICHIER_SITE, self._d)

    def arreter(self):
        d = dict(self.etat(), actif=False)
        self._d = d
        _ecrire(FICHIER_SITE, d)

    @staticmethod
    def dossier(cfg):
        return os.path.join(cfg.dossier_sortie(), "entrainement")

    def images(self, cfg):
        liste = []
        for racine, _d, noms in os.walk(self.dossier(cfg)):
            liste += [os.path.join(racine, n) for n in noms if n.endswith(".jpg")]
        return sorted(liste)

    def proposer(self, camera, image, ann, cfg):
        """Garde quelques images utiles : personnes peu sûres (toutes les 20 s au plus), images témoins (10 min)."""
        if not self.actif(camera) or image is None:
            return None
        maintenant = time.time()
        confiances = [p[4] for p in (ann or {}).get("personnes", []) if len(p) > 4]
        raison = None
        if confiances and min(confiances) < 0.6 and maintenant >= self._prochaine.get((camera, "doute"), 0):
            raison, pause = "doute", 20
        elif maintenant >= self._prochaine.get((camera, "temoin"), 0):
            raison, pause = "temoin", 600
        if raison is None:
            return None
        self._prochaine[(camera, raison)] = maintenant + pause * random.uniform(0.8, 1.3)
        with self._verrou:
            if self._n is None:
                self.purger(cfg)
            if self._n >= IMAGES_MAX:
                return None
            if self.etat().get("flouter") or cfg.get("confidentialite.flouter"):
                from .confidentialite import boites_tetes, flouter
                image = flouter(image.copy(), boites_tetes(image, ann, "tetes", True), "flou")
            nom = re.sub(r"[^\w-]+", "_", camera)[:40] or "camera"
            d = os.path.join(self.dossier(cfg), nom)
            os.makedirs(d, exist_ok=True)
            chemin = os.path.join(d, time.strftime("%Y%m%d_%H%M%S_") + raison + ".jpg")
            ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if not ok:
                return None
            with open(chemin, "wb") as f:
                f.write(buf.tobytes())
            self._n += 1
        return chemin

    def purger(self, cfg):
        """Efface les images de plus de 30 jours et recompte."""
        n = 0
        for c in self.images(cfg):
            try:
                if time.time() - os.path.getmtime(c) > DUREE_COLLECTE:
                    os.remove(c)
                else:
                    n += 1
            except OSError:
                pass
        self._n = n
        return n

    def effacer(self, cfg):
        shutil.rmtree(self.dossier(cfg), ignore_errors=True)
        self._n = 0

    def exporter(self, cfg, destination):
        """Archive à importer dans l'atelier d'entraînement. Aucune détection de Flux n'y figure (étiquettes à refaire
        dans l'atelier, avec un modèle libre)."""
        images = self.images(cfg)
        if not images:
            raise ValueError("Aucune image à exporter.")
        base, d = self.dossier(cfg), self.etat()
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_STORED) as z:
            for c in images:
                z.write(c, os.path.relpath(c, base).replace(os.sep, "/"))
            z.writestr("site_essai.json", json.dumps({
                "format": 1, "responsable": d.get("responsable"), "engagements": d.get("engagements"),
                "debut": d.get("debut"), "exporte": time.time(), "images": len(images)}, ensure_ascii=False, indent=1))
        return len(images)


SITE = SiteEssai()
