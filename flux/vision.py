"""Moteur de vision de Flux : modèles partagés, niveaux de scan, basse lumière, visages, plaques, suivi.

Tout ce qui est lourd (PyTorch, ONNX) est importé à la demande dans les fils de détection,
pour que l'interface s'ouvre instantanément.
"""

import math
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request

import cv2
import numpy as np

from .config import BETA_SANS_BIOMETRIE

from .config import DOSSIER_MODELES, niveau_effectif

CLASSES_VEHICULES = (2, 3, 5, 7)  # voiture, moto, bus, camion (COCO)
# oiseau, chat, chien, cheval, mouton, vache, éléphant, ours, zèbre, girafe (COCO)
CLASSES_ANIMAUX = (14, 15, 16, 17, 18, 19, 20, 21, 22, 23)
NOMS_ANIMAUX = {14: "oiseau", 15: "chat", 16: "chien", 17: "cheval", 18: "mouton", 19: "vache", 20: "éléphant",
                21: "ours", 22: "zèbre", 23: "girafe"}
NOMS_VEHICULES = {2: "Voiture", 3: "Moto", 5: "Bus", 7: "Camion"}
EXPRESSIONS_FR = {
    "Anger": "Colère", "Contempt": "Mépris", "Disgust": "Dégoût", "Fear": "Peur",
    "Happiness": "Joie", "Neutral": "Neutre", "Sadness": "Tristesse", "Surprise": "Surprise",
}
URL_ZOO = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
MODELES_VISAGE = {
    "yunet": ("face_detection_yunet_2023mar.onnx", URL_ZOO + "face_detection_yunet/face_detection_yunet_2023mar.onnx"),
    "sface": ("face_recognition_sface_2021dec.onnx",
              URL_ZOO + "face_recognition_sface/face_recognition_sface_2021dec.onnx"),
}
INDICES = {
    "expressions": "pip install hsemotion-onnx onnxruntime onnx",
    "ocr": "pip install rapidocr-onnxruntime",
}


def sans_accents(texte):
    return "".join(c for c in unicodedata.normalize("NFD", texte) if unicodedata.category(c) != "Mn")


def iou(a, b):
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def erreur_courte(e, longueur=200):
    """Message d'erreur sans les chemins internes d'OpenVINO, qui cachaient la vraie cause dans le journal."""
    brut = " ".join(str(e).split())
    net = re.sub(r"Exception from \S+?:\d+:|Check '.*?' failed at \S+?:\d+:", " ", brut)
    return (" ".join(net.split()) or brut or e.__class__.__name__)[:longueur]


def nms(boites, scores, seuil):
    """Suppression des doublons sans dépendre de torch (utilisée pour fusionner passes et tuiles)."""
    if not boites:
        return []
    b = np.asarray(boites, dtype=float)
    s = np.asarray(scores, dtype=float)
    ordre = s.argsort()[::-1]
    gardes = []
    while ordre.size:
        i = ordre[0]
        gardes.append(int(i))
        if ordre.size == 1:
            break
        xx1 = np.maximum(b[i, 0], b[ordre[1:], 0])
        yy1 = np.maximum(b[i, 1], b[ordre[1:], 1])
        xx2 = np.minimum(b[i, 2], b[ordre[1:], 2])
        yy2 = np.minimum(b[i, 3], b[ordre[1:], 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        aire = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
        u = aire[i] + aire[ordre[1:]] - inter
        ordre = ordre[1:][inter / np.maximum(u, 1e-9) <= seuil]
    return gardes


# ---------------------------------------------------------------------------
# Matériel et modèles partagés
# ---------------------------------------------------------------------------
_LOCK = threading.Lock()
_MODELES = {}
_AUX = {}
_INFO_APPAREIL = {}


def info_appareil():
    """Décrit le matériel de calcul (importe torch : à appeler hors du fil de l'interface)."""
    if _INFO_APPAREIL:
        return dict(_INFO_APPAREIL)
    info = {"cuda": False, "nom": "Processeur (CPU)", "torch": None, "mps": False}
    try:
        import torch
        info["torch"] = torch.__version__
        if torch.cuda.is_available():
            info["cuda"] = True
            info["nom"] = torch.cuda.get_device_name(0)
            info["memoire_go"] = round(torch.cuda.get_device_properties(0).total_memory / 1e9, 1)
        elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            info["mps"] = True
            info["nom"] = "Apple Silicon (MPS)"
    except Exception as e:  # noqa: BLE001
        info["erreur"] = str(e)
    _INFO_APPAREIL.update(info)
    return dict(info)


_THREADS_REGLES = []


def _limiter_threads_cpu():
    """Sur processeur, PyTorch prend tous les cœurs et affame le décodage vidéo : on laisse un cœur libre sur les
    petits processeurs (4 cœurs ou moins), deux au-delà."""
    if _THREADS_REGLES:
        return
    _THREADS_REGLES.append(True)
    try:
        import torch
        n = os.cpu_count() or 2
        torch.set_num_threads(max(1, n - 1 if n <= 4 else n - 2))
    except Exception:  # noqa: BLE001
        pass


def _regler_gpu():
    """Carte NVIDIA : noyaux cuDNN choisis pour la taille d'image (plus rapides après la première analyse)."""
    if "gpu" in _THREADS_REGLES:
        return
    _THREADS_REGLES.append("gpu")
    try:
        import torch
        torch.backends.cudnn.benchmark = True
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    except Exception:  # noqa: BLE001
        pass


def appareil(choix):
    info = info_appareil()
    if choix not in ("cpu", "intel_gpu") and info["cuda"]:
        _regler_gpu()
        return "cuda:0"
    if choix == "auto" and info.get("mps"):
        return "mps"
    _limiter_threads_cpu()
    return "cpu"


def chemin_modele(nom):
    """Les modèles connus sont rangés (et téléchargés) dans le dossier « modeles »."""
    if os.path.isabs(nom) or os.path.sep in nom or "/" in nom:
        return nom
    os.makedirs(DOSSIER_MODELES, exist_ok=True)
    return os.path.join(DOSSIER_MODELES, nom)


def options_precision(demi):
    """Demi-précision (FP16) : « quantize » dans les versions récentes d'Ultralytics, « half » avant."""
    if not demi:
        return {}
    try:
        from ultralytics.cfg import DEFAULT_CFG_DICT
        if "quantize" in DEFAULT_CFG_DICT:
            return {"quantize": 16}
    except Exception:  # noqa: BLE001
        pass
    return {"half": True}


def sans_statistiques():
    """Désactive l'envoi de statistiques anonymes d'Ultralytics (en mémoire seulement : aucun fichier modifié)."""
    try:
        from ultralytics.utils import events as ev
        ev.events.enabled = False
    except Exception:  # noqa: BLE001
        pass


MODELE_OFFICIEL = re.compile(r"^(yolo(v?\d+|26)[nsmlx]?(-\w+)?|rtdetr-[lx])\.pt$", re.I)
_VERROU_TELECHARGEMENT = threading.Lock()


def modele_valide(chemin):
    """Un modèle PyTorch (.pt) est une archive zip : un fichier tronqué ou corrompu ne l'est pas."""
    import zipfile
    try:
        return os.path.getsize(chemin) > 100_000 and zipfile.is_zipfile(chemin)
    except OSError:
        return False


def _tags_ultralytics():
    tags = []
    try:
        import ultralytics
        majeur, mineur = ultralytics.__version__.split(".")[:2]
        tags.append(f"v{majeur}.{mineur}.0")
    except Exception:  # noqa: BLE001
        pass
    return tags + [t for t in ("v8.4.0", "v8.3.0") if t not in tags]


def assurer_modele(nom, rappel=None):
    """Garantit qu'un modèle officiel est présent et intact dans « modeles » (supprime les fichiers tronqués
    d'un téléchargement interrompu, puis télécharge depuis zéro avec plusieurs essais)."""
    chemin = chemin_modele(nom)
    base = os.path.basename(chemin)
    if os.path.dirname(chemin) != DOSSIER_MODELES or not MODELE_OFFICIEL.match(base):
        return chemin  # modèle personnel : laissé tel quel
    with _VERROU_TELECHARGEMENT:
        if modele_valide(chemin):
            return chemin
        for reste in (chemin, chemin + ".part", chemin + ".tmp", os.path.join(os.getcwd(), base)):
            if os.path.isfile(reste) and not (reste != chemin and reste.endswith(".pt") and modele_valide(reste)):
                try:
                    os.remove(reste)  # fichier incomplet : c'est lui qui provoquait l'erreur 416
                except OSError:
                    pass
        erreurs = []
        for tag in _tags_ultralytics():
            url = f"https://github.com/ultralytics/assets/releases/download/{tag}/{base}"
            for essai in range(3):
                try:
                    telecharger(url, chemin, rappel)
                    if modele_valide(chemin):
                        return chemin
                    os.remove(chemin)
                    erreurs.append("fichier reçu incomplet")
                except urllib.error.HTTPError as e:
                    erreurs.append(f"HTTP {e.code}")
                    if e.code == 404:
                        break  # pas dans cette version des modèles : essayer la suivante
                except Exception as e:  # noqa: BLE001
                    erreurs.append(expliquer_erreur_reseau(e))
                time.sleep(1.5 * (essai + 1))
        raise RuntimeError(f"téléchargement de {base} impossible ({erreurs[-1] if erreurs else 'erreur inconnue'}). "
                           f"Vérifiez la connexion, ou téléchargez le fichier depuis github.com/ultralytics/assets/"
                           f"releases et placez-le dans le dossier « modeles ».")


# ---------------------------------------------------------------------------
# Moteurs d'analyse : PyTorch, OpenVINO (processeurs Intel et AMD, puces graphiques Intel), ONNX Runtime
# ---------------------------------------------------------------------------
NOMS_MOTEURS = {"pytorch": "PyTorch", "openvino": "OpenVINO", "onnx": "ONNX Runtime"}
_VERROU_EXPORT = threading.Lock()


def module_present(nom):
    import importlib.util
    try:
        return importlib.util.find_spec(nom) is not None
    except (ImportError, ValueError):
        return False


def moteur_effectif(cfg, appareil_):
    """Choix du moteur. Automatique : PyTorch sur carte graphique, OpenVINO sur processeur (1,5 à 3 fois plus rapide
    que PyTorch sur un processeur Intel ou AMD), PyTorch si OpenVINO n'est pas installé."""
    choix = cfg.get("detection.moteur")
    if choix == "openvino":
        return "openvino" if module_present("openvino") else "pytorch"
    if choix == "onnx":
        return "onnx" if module_present("onnxruntime") else "pytorch"
    if choix == "pytorch" or str(appareil_).startswith(("cuda", "mps")):
        return "pytorch"
    import platform
    if module_present("openvino") and platform.machine().lower() in ("amd64", "x86_64", "aarch64", "arm64"):
        return "openvino"
    return "pytorch"


_NOMS_OPENVINO = {}


def appareil_openvino(genre):
    """Nom à donner à Ultralytics pour que le calcul aille VRAIMENT sur la puce voulue ("cpu" ou "gpu"). Beaucoup de
    versions 8.4 comprennent « cpu » comme « au choix d'OpenVINO » et partent sur la puce graphique Intel ; les plus
    récentes disent « xpu » au lieu de « intel:gpu »."""
    if not _NOMS_OPENVINO:
        recent = False
        try:
            import ultralytics
            f = os.path.join(os.path.dirname(ultralytics.__file__), "nn", "backends", "openvino.py")
            if os.path.isfile(f):
                with open(f, encoding="utf-8") as fichier:
                    recent = '"XPU"' in fichier.read()
        except Exception:  # noqa: BLE001
            pass
        _NOMS_OPENVINO.update({"cpu": "cpu", "gpu": "xpu"} if recent else {"cpu": "intel:cpu", "gpu": "intel:gpu"})
    return _NOMS_OPENVINO[genre]


def chemin_optimise(chemin, moteur, taille):
    base = os.path.splitext(chemin)[0]
    return f"{base}_{taille}_openvino_model" if moteur == "openvino" else f"{base}_{taille}.onnx"


def optimise_valide(cible, moteur):
    if moteur == "openvino":
        return os.path.isdir(cible) and any(f.endswith(".xml") for f in os.listdir(cible)) and any(
            f.endswith(".bin") for f in os.listdir(cible))
    return os.path.isfile(cible) and os.path.getsize(cible) > 100_000


def exporter_modele(chemin, moteur, taille, emettre=None):
    """Convertit une fois pour toutes un modèle .pt pour OpenVINO ou ONNX (rangé à côté, dans « modeles »)."""
    import shutil
    cible = chemin_optimise(chemin, moteur, taille)
    with _VERROU_EXPORT:
        if optimise_valide(cible, moteur):
            return cible
        if emettre:
            emettre(f"Optimisation de {os.path.basename(chemin)} pour ce processeur ({NOMS_MOTEURS[moteur]}) : "
                    f"une seule fois, environ une minute…", "info")
        from ultralytics import RTDETR, YOLO
        sans_statistiques()
        classe = RTDETR if os.path.basename(chemin).lower().startswith("rtdetr") else YOLO
        options = dict(format=moteur, imgsz=int(taille), dynamic=False, batch=1, device="cpu", verbose=False)
        if moteur == "onnx":
            options["simplify"] = False  # évite une dépendance supplémentaire (onnxslim)
        sortie = classe(chemin).export(**options)
        sortie = str(sortie).rstrip("/\\")
        if not os.path.exists(sortie):
            raise RuntimeError("conversion sans résultat")
        if os.path.abspath(sortie) != os.path.abspath(cible):
            if os.path.isdir(cible):
                shutil.rmtree(cible, ignore_errors=True)
            elif os.path.exists(cible):
                os.remove(cible)
            shutil.move(sortie, cible)
        if not optimise_valide(cible, moteur):
            raise RuntimeError("modèle converti incomplet")
        return cible


def obtenir_detecteur_optimise(nom, rappel=None, moteur="pytorch", taille=640, emettre=None):
    """Comme obtenir_detecteur, avec le moteur demandé. Retourne (modèle, verrou, moteur réellement utilisé).
    En cas d'échec de la conversion, repli silencieux (message dans le journal) sur PyTorch."""
    chemin = assurer_modele(nom, rappel)
    if moteur != "pytorch" and chemin.lower().endswith(".pt"):
        try:
            cible = exporter_modele(chemin, moteur, taille, emettre)
        except Exception as e:  # noqa: BLE001
            if emettre:
                emettre(f"Optimisation {NOMS_MOTEURS.get(moteur, moteur)} impossible ({str(e)[:160]}) : "
                        f"analyse avec PyTorch.", "erreur")
            moteur = "pytorch"
        else:
            with _LOCK:
                if cible not in _MODELES:
                    from ultralytics import RTDETR, YOLO
                    sans_statistiques()
                    classe = RTDETR if os.path.basename(chemin).lower().startswith("rtdetr") else YOLO
                    _MODELES[cible] = (classe(cible, task="detect"), threading.Lock())
                return (*_MODELES[cible], moteur)
    modele, verrou = obtenir_detecteur(nom, rappel)
    return modele, verrou, "pytorch"


MAX_POINTS_ZONE = 200


def _points_valides(pts):
    """Liste de points (x, y) 0-1 d'une forme libre, ou None si la forme est inutilisable."""
    try:
        sortie = [(min(max(float(p[0]), 0.0), 1.0), min(max(float(p[1]), 0.0), 1.0)) for p in pts][:MAX_POINTS_ZONE]
    except (TypeError, ValueError, IndexError):
        return None
    return sortie if len(sortie) >= 3 else None


def boite_points(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def normaliser_zone(z, i=0):
    """Zone propre : {"nom", "rect": (x1, y1, x2, y2)} et, pour une forme libre (lasso, carré déformé),
    "points": [(x, y), …]. "rect" est alors le rectangle qui entoure la forme : tout ce qui ne connaît que les
    rectangles (recadrage de l'analyse, groupes, détection de mouvement) continue de fonctionner."""
    if not isinstance(z, dict):
        return None
    nom = str(z.get("nom") or f"Zone {i + 1}")
    pts = _points_valides(z["points"]) if z.get("points") else None
    if pts:
        return {"nom": nom, "rect": boite_points(pts), "points": pts}
    if not z.get("rect"):
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in z["rect"])
    except (TypeError, ValueError):
        return None
    return {"nom": nom, "rect": (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))}


def copie_zone(z):
    """Copie d'une zone prête à être enregistrée en JSON (listes au lieu de tuples)."""
    c = {"nom": z["nom"], "rect": [float(v) for v in z["rect"]]}
    if z.get("points"):
        c["points"] = [[round(float(x), 5), round(float(y), 5)] for x, y in z["points"]]
    return c


def contour_zone(z):
    """Contour d'une zone : les points de la forme libre, ou les quatre coins du rectangle."""
    if z.get("points"):
        return [tuple(p) for p in z["points"]]
    x1, y1, x2, y2 = z["rect"]
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def point_dans_zone(x, y, z):
    """Vrai si le point (x, y) (coordonnées 0-1) est dans la zone (rectangle ou forme libre)."""
    x1, y1, x2, y2 = z["rect"]
    if not (x1 <= x <= x2 and y1 <= y <= y2):
        return False
    pts = z.get("points")
    if not pts:
        return True
    dedans, n = False, len(pts)
    xj, yj = pts[-1]
    for k in range(n):  # lancer de rayon (règle pair-impair)
        xi, yi = pts[k]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            dedans = not dedans
        xj, yj = xi, yi
    return dedans


def zones_options(o):
    """Zones d'une source : liste {"nom", "rect": (x1, y1, x2, y2)[, "points"]} (coordonnées 0-1).
    Lit aussi l'ancien format « zone » (un seul rectangle)."""
    zs = o.get("zones")
    if zs:
        return [n for n in (normaliser_zone(z, i) for i, z in enumerate(zs)) if n]
    z = o.get("zone")
    return [{"nom": "Zone 1", "rect": tuple(z)}] if z else []


def rectangle_utile(zones, fleches=None):
    """Rectangle (0-1) qui contient toutes les zones et tous les couloirs de flèches."""
    rects = [z["rect"] for z in zones]
    for f in fleches or []:
        (ax, ay), (bx, by), g = f["a"], f["b"], f["largeur"] + 0.05
        rects.append((min(ax, bx) - g, min(ay, by) - 2 * g, max(ax, bx) + g, max(ay, by) + 2 * g))
    return (max(0.0, min(r[0] for r in rects)), max(0.0, min(r[1] for r in rects)),
            min(1.0, max(r[2] for r in rects)), min(1.0, max(r[3] for r in rects)))


def obtenir_detecteur(nom, rappel=None):
    """Un exemplaire de chaque modèle de détection, partagé par tous les flux (avec un verrou)."""
    chemin = assurer_modele(nom, rappel)
    with _LOCK:
        if chemin not in _MODELES:
            from ultralytics import RTDETR, YOLO
            sans_statistiques()
            classe = RTDETR if os.path.basename(chemin).lower().startswith("rtdetr") else YOLO
            _MODELES[chemin] = (classe(chemin), threading.Lock())
        return _MODELES[chemin]


def _ouvrir_url(req, delai=60):
    """urlopen, avec repli sur les certificats de « certifi » quand ceux de Windows sont périmés
    (erreur « CERTIFICATE_VERIFY_FAILED » sur les PC peu mis à jour ou derrière un antivirus qui filtre HTTPS)."""
    import ssl
    try:
        return urllib.request.urlopen(req, timeout=delai)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLError):
            raise
        try:
            import certifi
        except ImportError:
            raise e from None
        return urllib.request.urlopen(req, timeout=delai, context=ssl.create_default_context(cafile=certifi.where()))


def expliquer_erreur_reseau(e):
    """Message compréhensible pour une erreur de téléchargement."""
    import ssl
    raison = getattr(e, "reason", e)
    texte = str(raison)
    if isinstance(raison, ssl.SSLError) or "CERTIFICATE" in texte.upper():
        return ("certificat de sécurité refusé : mettez Windows à jour (Windows Update), ou désactivez l'analyse HTTPS "
                "de l'antivirus le temps du téléchargement")
    if isinstance(e, urllib.error.HTTPError):
        return f"le serveur a répondu {e.code}"
    if isinstance(raison, (TimeoutError,)) or "timed out" in texte:
        return "délai dépassé : connexion trop lente ou bloquée par un pare-feu"
    if "getaddrinfo" in texte or "Name or service" in texte or "11001" in texte:
        return "pas d'accès à Internet (adresse introuvable) : vérifiez la connexion ou le proxy"
    if "10013" in texte or "10060" in texte or "10061" in texte or "refused" in texte.lower():
        return "connexion bloquée (pare-feu, antivirus ou proxy d'entreprise)"
    return texte


def telecharger(url, destination, rappel=None):
    """Téléchargement simple avec fichier temporaire (jamais de modèle à moitié écrit)."""
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    tmp = destination + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "Flux"})  # jamais de reprise partielle (Range)
    try:
        with _ouvrir_url(req) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            lu = 0
            while True:
                bloc = r.read(1 << 16)
                if not bloc:
                    break
                f.write(bloc)
                lu += len(bloc)
                if rappel and total:
                    rappel(lu / total)
        if total and lu != total:
            raise OSError(f"téléchargement interrompu ({lu // 1_000_000} Mo sur {total // 1_000_000} Mo)")
        os.replace(tmp, destination)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return destination


def fichier_visage(cle):
    nom, url = MODELES_VISAGE[cle]
    chemin = os.path.join(DOSSIER_MODELES, nom)
    if not os.path.isfile(chemin):
        telecharger(url, chemin)
    return chemin


def obtenir_reconnaisseur():
    if BETA_SANS_BIOMETRIE:
        raise RuntimeError("identification des visages retirée de la bêta 0.16 (RGPD art. 9)")
    with _LOCK:
        if "sface" not in _AUX:
            _AUX["sface"] = (cv2.FaceRecognizerSF.create(fichier_visage("sface"), ""), threading.Lock())
        return _AUX["sface"]


def obtenir_expression():
    if BETA_SANS_BIOMETRIE:
        raise RuntimeError("expressions du visage retirées de la bêta 0.16 (AI Act)")
    with _LOCK:
        if "expression" not in _AUX:
            from hsemotion_onnx.facial_emotions import HSEmotionRecognizer
            _AUX["expression"] = (HSEmotionRecognizer(model_name="enet_b0_8_best_vgaf"), threading.Lock())
        return _AUX["expression"]


def obtenir_ocr():
    """RapidOCR : ancien paquet « rapidocr-onnxruntime » (Python ≤ 3.12) ou nouveau « rapidocr » (3.13+)."""
    with _LOCK:
        if "ocr" not in _AUX:
            try:
                from rapidocr_onnxruntime import RapidOCR
                _AUX["ocr"] = (RapidOCR(), threading.Lock())
            except ImportError:
                from rapidocr import RapidOCR
                moteur = RapidOCR()

                def ocr(img):  # même format de sortie que l'ancien paquet : [[boîte, texte, score], ...]
                    r = moteur(img)
                    if getattr(r, "txts", None) is None:
                        return None, None
                    return [[b, t, s] for b, t, s in zip(np.asarray(r.boxes).tolist(), r.txts, r.scores)], None

                _AUX["ocr"] = (ocr, threading.Lock())
        return _AUX["ocr"]


# ---------------------------------------------------------------------------
# Basse lumière
# ---------------------------------------------------------------------------
def luminance(img):
    petite = cv2.resize(img, (64, 36), interpolation=cv2.INTER_AREA)
    return float(cv2.cvtColor(petite, cv2.COLOR_BGR2GRAY).mean())


def ameliorer_basse_lumiere(img, debruitage=10, contraste=1.8, fine=False):
    """Image de nuit éclaircie pour la détection (voir flux/basse_lumiere.py). Garde la taille d'origine."""
    from .basse_lumiere import ameliorer
    return ameliorer(img, debruitage, contraste, fine)


# ---------------------------------------------------------------------------
# Plaques
# ---------------------------------------------------------------------------
def trouver_plaque_classique(crop):
    """Localise une plaque dans l'image d'un véhicule : rectangle clair, de proportions typiques,
    contenant du texte sombre (beaucoup de contours verticaux). Retourne (x1, y1, x2, y2, score)."""
    h, w = crop.shape[:2]
    if w < 60 or h < 40:
        return None
    echelle = 480.0 / w if w > 480 else 1.0
    img = cv2.resize(crop, None, fx=echelle, fy=echelle, interpolation=cv2.INTER_AREA) if echelle != 1.0 else crop
    H, W = img.shape[:2]
    y0 = int(H * 0.25)
    gris = cv2.GaussianBlur(cv2.cvtColor(img[y0:], cv2.COLOR_BGR2GRAY), (3, 3), 0)
    sx = np.absolute(cv2.Sobel(gris, cv2.CV_32F, 1, 0, ksize=3))
    sy = np.absolute(cv2.Sobel(gris, cv2.CV_32F, 0, 1, ksize=3))
    p98 = float(np.percentile(gris, 98))
    if p98 < 90:
        return None
    meilleur = None
    for f in (0.85, 0.72, 0.60):
        clair = (gris > f * p98).astype("uint8") * 255
        k = max(3, W // 100)
        clair = cv2.morphologyEx(clair, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
        clair = cv2.morphologyEx(clair, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
        for c in cv2.findContours(clair, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
            if cv2.contourArea(c) < 0.004 * W * H:
                continue
            (_, _), (rw, rh), _ = cv2.minAreaRect(c)
            rw, rh = max(rw, rh), max(1.0, min(rw, rh))
            ar = rw / rh
            if not 1.8 <= ar <= 6.8 or not 0.10 * W <= rw <= 0.80 * W:
                continue
            remplissage = cv2.contourArea(c) / (rw * rh)
            if remplissage < 0.60:
                continue
            x, y, cw, ch = cv2.boundingRect(c)
            zone = gris[y:y + ch, x:x + cw]
            fond = float(np.percentile(zone, 85))
            encre = float((zone < 0.65 * fond).mean())
            if not 0.06 <= encre <= 0.55:
                continue
            tx = float(sx[y:y + ch, x:x + cw].mean()) / 255.0
            ty = float(sy[y:y + ch, x:x + cw].mean()) / 255.0
            if tx < 0.05:
                continue
            score = remplissage * min(1.0, tx * 6) * min(1.0, (tx / max(ty, 1e-3)) / 1.1) * (
                1.0 if 3.0 <= ar <= 5.6 else 0.75)
            if meilleur is None or score > meilleur[0]:
                meilleur = (score, x, y, cw, ch)
    if meilleur is None or meilleur[0] < 0.44:
        return None
    score, x, y, cw, ch = meilleur
    mx_, my_ = int(0.02 * cw), int(0.05 * ch)
    return (max(0, int((x - mx_) / echelle)), max(0, int((y + y0 - my_) / echelle)),
            min(w, int((x + cw + mx_) / echelle)), min(h, int((y + y0 + ch + my_) / echelle)), score)


def normaliser_plaque(texte):
    t = re.sub(r"[^A-Z0-9]", "", sans_accents(texte).upper())
    if 4 <= len(t) <= 9 and any(c.isdigit() for c in t) and any(c.isalpha() for c in t):
        return t
    return None


def lire_plaque(crop, ocr, confiance_min=0.6):
    h, w = crop.shape[:2]
    if w < 8 or h < 4:
        return None
    if w < 240:
        f = 240.0 / w
        crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    crop = cv2.copyMakeBorder(crop, 12, 12, 12, 12, cv2.BORDER_REPLICATE)
    resultat, _ = ocr(crop)
    if not resultat:
        return None
    morceaux = sorted(resultat, key=lambda r: min(p[0] for p in r[0]))
    texte = normaliser_plaque("".join(str(r[1]) for r in morceaux))
    confiance = sum(float(r[2]) for r in morceaux) / len(morceaux)
    return (texte, confiance) if texte and confiance >= confiance_min else None


# ---------------------------------------------------------------------------
# Suivi des personnes (un traqueur par source)
# ---------------------------------------------------------------------------
class Piste:
    _compteur = 0

    def __init__(self, box, conf, t):
        Piste._compteur += 1
        self.id = Piste._compteur
        self.box = list(box)
        self.conf = conf
        self.conf_max = conf  # meilleure confiance vue sur cette piste
        self.debut = t
        self.vue = t
        self.vues = 1
        self.confirmee = False
        self.centres = [((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, t)]
        self.votes = {}  # personne_id -> score cumulé
        self.personne = None  # (id, nom, categorie) une fois identifiée
        self.expr_votes = {}
        self.dans_zone = None
        self.dans_zones = {}  # nom de zone -> dedans (multi-zones)
        self.immobile_depuis = t
        self.ancre = None  # position de référence pour « immobile depuis… »
        self.stationnement_signale = False
        self.signalee = False   # apparition inscrite (avec des zones : seulement une fois entrée dans l'une d'elles)
        self.hors_depuis = None  # instant où la personne a quitté toutes les zones
        self.alerte_envoyee = False
        self.alerte_liste_noire = None  # id de la fiche déjà signalée (liste noire)
        self.meilleur_visage = None  # (taille, embedding, miniature)
        self.inconnu_cree = False
        self.animal = None  # None = pas encore vérifié ; sinon nom de l'animal (fausse personne écartée) ou ""

    def distance(self):
        d = 0.0
        for (x1, y1, _), (x2, y2, _) in zip(self.centres, self.centres[1:]):
            d += math.hypot(x2 - x1, y2 - y1)
        return d

    def expression_dominante(self):
        return max(self.expr_votes, key=self.expr_votes.get) if self.expr_votes else None


class Traqueur:
    """Associe les détections d'une analyse à l'autre (IoU puis distance des centres)."""

    def __init__(self):
        self.pistes = []

    @staticmethod
    def _prevue(p, t):
        """Cadre où la piste devrait être à l'instant t (vitesse des dernières positions, au plus 1,5 s d'avance) :
        deux personnes qui marchent côte à côte, masquées un instant, ne s'échangent plus leurs numéros."""
        if len(p.centres) < 2:
            return p.box
        (xa, ya, ta), (xb, yb, tb) = p.centres[-min(len(p.centres), 4)], p.centres[-1]
        if tb - ta <= 1e-3:
            return p.box
        dt = min(max(0.0, t - p.vue), 1.5)
        dx, dy = (xb - xa) / (tb - ta) * dt, (yb - ya) / (tb - ta) * dt
        return (p.box[0] + dx, p.box[1] + dy, p.box[2] + dx, p.box[3] + dy)

    def mettre_a_jour(self, detections, t, delai_perte):
        libres = list(range(len(self.pistes)))
        associees = []
        prevues = {i: self._prevue(p, t) for i, p in enumerate(self.pistes)}
        for (x1, y1, x2, y2, conf) in sorted(detections, key=lambda d: -d[4]):
            box = (x1, y1, x2, y2)
            meilleur, score_max = None, 0.2
            cx, cy, diag = (x1 + x2) / 2, (y1 + y2) / 2, math.hypot(x2 - x1, y2 - y1)
            for i in libres:
                p = self.pistes[i]
                pb = prevues[i]
                s = max(iou(box, p.box), iou(box, pb))
                if s < 0.2:  # repli : proximité des centres (déplacements rapides, analyse espacée)
                    px, py = (pb[0] + pb[2]) / 2, (pb[1] + pb[3]) / 2
                    d = math.hypot(cx - px, cy - py)
                    s = 0.21 * max(0.0, 1 - d / max(diag * 0.6, 1)) if d < diag * 0.6 else 0
                if s > score_max:
                    score_max, meilleur = s, i
            if meilleur is not None:
                libres.remove(meilleur)
                p = self.pistes[meilleur]
                # Déplacement mesuré depuis une position de référence, pas d'une image à la suivante : sinon, plus le
                # PC analyse vite, plus une personne qui marche paraît immobile.
                if p.ancre is None:
                    p.ancre = ((p.box[0] + p.box[2]) / 2, (p.box[1] + p.box[3]) / 2)
                if math.hypot(cx - p.ancre[0], cy - p.ancre[1]) > diag * 0.25:
                    p.ancre = (cx, cy)
                    p.immobile_depuis = t
                    p.stationnement_signale = False
                p.box, p.conf, p.vue = list(box), conf, t
                p.conf_max = max(getattr(p, "conf_max", conf), conf)
                p.vues += 1
                p.centres.append((cx, cy, t))
                if len(p.centres) > 300:
                    p.centres = p.centres[::2]
                associees.append(p)
            else:
                p = Piste(box, conf, t)
                self.pistes.append(p)
                associees.append(p)
        perdues = [p for p in self.pistes if t - p.vue > delai_perte]
        self.pistes = [p for p in self.pistes if t - p.vue <= delai_perte]
        return associees, perdues


# ---------------------------------------------------------------------------
# Pipeline d'analyse (un par source : caméra ou lecteur)
# ---------------------------------------------------------------------------
class Pipeline:
    """Analyse une image : personnes, véhicules, plaques, visages, identité, expressions, suivi.

    `emettre(texte, niveau, image=None, **extra)` remonte les événements (journal, alertes) ;
    `base` (facultative) enregistre personnes et actions.
    """

    def __init__(self, nom, cfg, options, emettre, base=None):
        self.nom = nom
        self.cfg = cfg
        self.o = options  # réglages propres à la source (niveau, visages, plaques, zone...)
        self.emettre = emettre
        self.base = base
        self.traqueur = Traqueur()
        self._pret = {}
        self._indispo = set()
        self._cache_plaques = []
        self._plaques_vues = {}
        self._yunet = None
        self._haar = None
        self._version_base = -1
        self._matrice = None
        self._ids = []
        self._infos = {}
        self.basse_lumiere_active = False
        self.libelle_niveau = ""
        self.appareil = "cpu"
        self.temps_analyse = 0.0
        self.erreur_modele = None
        self.amelioration_fine = False
        self.moteur = "pytorch"
        self.boost = None  # moteur « Boost matériel » (flux/boost.py), None = moteur habituel
        self._boost_attendu = None  # boost en préparation : l'analyse tourne sur le moteur habituel en attendant
        self._gpu_refusee = False  # la puce graphique Intel a échoué : processeur jusqu'au prochain chargement
        self._faibles = []
        self._zs = []
        self._fl = []
        from .ivs import SuiviFleches
        self.suivi_ivs = SuiviFleches()

    # --- ressources -------------------------------------------------------------
    def _ressource(self, cle, fabrique, libelle):
        if cle in self._indispo:
            return None
        if cle not in self._pret:
            self.emettre(f"Chargement du module « {libelle} »…", "info")
            try:
                self._pret[cle] = fabrique()
            except Exception as e:  # noqa: BLE001
                self._indispo.add(cle)
                indice = INDICES.get(cle)
                self.emettre(f"« {libelle} » indisponible : {e}" + (f". Essayez : {indice}" if indice else ""),
                             "erreur")
                return None
        return self._pret[cle]

    def preparer(self):
        """Charge le modèle de détection du niveau choisi. Retourne False en cas d'échec."""
        niveau = self.o.get("niveau") or self.cfg.get("detection.niveau")
        if niveau == "global":
            niveau = self.cfg.get("detection.niveau")
        fichier, self.taille, self.tuiles, self.libelle_niveau = niveau_effectif(niveau, self.cfg)
        qualite = self.cfg.get("basse_lumiere.qualite")
        self.amelioration_fine = qualite == "fine" or (qualite == "auto" and niveau in ("precis", "maximum"))
        self.appareil = appareil(self.cfg.get("detection.appareil"))
        t0 = time.time()
        if not modele_valide(chemin_modele(fichier)) and MODELE_OFFICIEL.match(os.path.basename(fichier)):
            self.emettre(f"Téléchargement du modèle {os.path.basename(fichier)}… (une seule fois)", "info")
        paliers = set()
        self.boost = self._boost_attendu = None
        self._gpu_refusee = False

        def progression(f):
            palier = int(f * 4)  # 25 %, 50 %, 75 %
            if 0 < palier < 4 and palier not in paliers:
                paliers.add(palier)
                self.emettre(f"Téléchargement de {os.path.basename(fichier)} : {palier * 25} %", "info")

        try:
            self.modele, self.verrou, self.moteur = obtenir_detecteur_optimise(
                fichier, progression, moteur_effectif(self.cfg, self.appareil), self.taille, self.emettre)
        except Exception as e:  # noqa: BLE001
            texte = str(e)
            if os.name == "nt" and ("c10.dll" in texte or "WinError 126" in texte or "DLL load failed" in texte):
                texte = ("PyTorch ne démarre pas car Microsoft Visual C++ manque sur ce PC. Relancez installer.bat "
                         "(il l'installe) ou installez https://aka.ms/vs/17/release/vc_redist.x64.exe, puis redémarrez")
            self.erreur_modele = texte
            self.emettre(f"Impossible de charger le modèle {fichier} : {texte}", "erreur")
            return False
        if self.cfg.get("detection.boost") and self.appareil == "cpu":
            # jamais d'attente ici : la caméra démarre avec le moteur habituel, le boost prend le relais quand il est prêt
            from . import boost
            self._boost_attendu = boost.demander(assurer_modele(fichier), self.taille, self.emettre)
            self._prendre_boost()
            if self.boost is not None:
                return True
        calcul = "carte graphique" if self.appareil.startswith("cuda") else (
            "puce graphique Intel" if self._sur_puce_intel() else "processeur")
        self.emettre(f"Niveau {self.libelle_niveau} prêt ({time.time() - t0:.0f} s) · calcul sur {calcul} "
                     f"({NOMS_MOTEURS.get(self.moteur, self.moteur)})"
                     + (" · boost en préparation, la caméra marche déjà" if self._boost_attendu else ""), "info")
        return True

    def _prendre_boost(self):
        """Passe au boost dès qu'il est prêt (vérifié avant chaque analyse, sans attendre)."""
        d = self._boost_attendu
        if d is None or not d.pret.is_set():
            return
        self._boost_attendu = None
        if d.moteur is not None:
            self.boost = d.moteur
            self.emettre(f"Boost matériel actif : {self.boost.resume()}", "info")
        else:
            self.emettre(f"Boost matériel indisponible ({erreur_courte(d.erreur)}) : moteur habituel.", "info")

    # --- outils -----------------------------------------------------------------------
    @staticmethod
    def _dans_rect(box, w, h, zone):
        """Vrai si le centre du cadre est dans la zone (rectangle, forme libre, ou ancien tuple de rectangle)."""
        if not isinstance(zone, dict):
            zone = {"rect": zone}
        return point_dans_zone((box[0] + box[2]) / 2 / w, (box[1] + box[3]) / 2 / h, zone)

    def _dans_zone(self, box, w, h):
        """Vrai si le centre du cadre est dans au moins une zone (ou s'il n'y a pas de zone)."""
        if not self._zs:
            return True
        return any(self._dans_rect(box, w, h, z) for z in self._zs)

    def _region_utile(self, W, H):
        """Rectangle englobant les zones (+ marge) : l'analyse se fait sur ce recadrage, donc en plus haute
        résolution pour les personnes de la zone, et plus vite. None = image entière."""
        if not self._zs or not self.cfg.get("detection.recadrage_zones"):
            return None
        x1, y1, x2, y2 = rectangle_utile(self._zs, getattr(self, "_fl", None))
        mx, my = 0.08 * (x2 - x1) + 0.02, 0.08 * (y2 - y1) + 0.02
        x1, y1, x2, y2 = max(0.0, x1 - mx), max(0.0, y1 - my), min(1.0, x2 + mx), min(1.0, y2 + my)
        if (x2 - x1) * (y2 - y1) > 0.7:
            return None  # zones presque partout : inutile
        r = (int(x1 * W), int(y1 * H), int(x2 * W), int(y2 * H))
        return r if r[2] - r[0] >= 64 and r[3] - r[1] >= 64 else None

    def _sur_puce_intel(self):
        return (self.moteur == "openvino" and not self._gpu_refusee
                and self.cfg.get("detection.appareil") == "intel_gpu")

    def _appareil_inference(self):
        if self.moteur == "openvino":
            return appareil_openvino("gpu" if self._sur_puce_intel() else "cpu")
        return self.appareil

    def _confiance_modele(self):
        """Suivi renforcé : le modèle rend aussi les détections faibles, gardées seulement sur une piste existante."""
        conf = float(self.cfg.get("detection.confiance"))
        return min(conf, max(0.12, conf * 0.4)) if self.cfg.get("detection.suivi_renforce") else conf

    def _predire(self, images, classes, conf=None):
        conf = self.cfg.get("detection.confiance") if conf is None else conf
        self._prendre_boost()
        if self.boost is not None:
            try:
                return self.boost.predire(images, conf, self.cfg.get("detection.iou"), classes)
            except Exception as e:  # noqa: BLE001  — toutes les puces en panne : moteur habituel
                self.boost = None
                self.emettre(f"Boost matériel arrêté ({erreur_courte(e)}) : l'analyse continue avec le moteur habituel.",
                             "erreur")
        demi = self.moteur == "pytorch" and self.appareil.startswith("cuda") and self.cfg.get("detection.demi_precision")
        options = dict(conf=conf, iou=self.cfg.get("detection.iou"), classes=classes,
                       imgsz=self.taille, device=self._appareil_inference(), verbose=False, **options_precision(demi))
        with self.verrou:
            if self.moteur == "pytorch":
                return self.modele(images, **options)
            # modèles convertis : une image à la fois (taille fixe, lot de 1)
            try:
                return [self.modele(im, **options)[0] for im in images]
            except Exception as e:  # noqa: BLE001
                if not self._sur_puce_intel():
                    raise
                self._gpu_refusee = True
                self.emettre(f"La puce graphique Intel a refusé l'analyse ({erreur_courte(e)}) : calcul sur le "
                             f"processeur.", "erreur")
                options["device"] = self._appareil_inference()
                return [self.modele(im, **options)[0] for im in images]

    def _detecter(self, img, classes):
        """Détection sur l'image entière (ou sur le recadrage des zones), plus des tuiles 2×2 au niveau Maximum."""
        H, W = img.shape[:2]
        roi = self._region_utile(W, H)
        ox, oy = (roi[0], roi[1]) if roi else (0, 0)
        if roi:
            img = img[roi[1]:roi[3], roi[0]:roi[2]]
            H, W = img.shape[:2]
        regions = [(0, 0, W, H)]
        if self.tuiles and W >= 400 and H >= 300:
            tw, th = int(W * 0.6), int(H * 0.6)
            regions += [(x, y, x + tw, y + th) for y in (0, H - th) for x in (0, W - tw)]
        resultats = self._predire([img[y1:y2, x1:x2] for (x1, y1, x2, y2) in regions], classes,
                                  self._confiance_modele())
        boites, scores, cls = [], [], []
        for (x1, y1, _, _), r in zip(regions, resultats):
            x1, y1 = x1 + ox, y1 + oy
            for b, c, k in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist()):
                boites.append([b[0] + x1, b[1] + y1, b[2] + x1, b[3] + y1])
                scores.append(c)
                cls.append(int(k))
        return boites, scores, cls

    # --- analyse principale --------------------------------------------------------------
    # --- animaux ------------------------------------------------------------------------------
    @staticmethod
    def _ecarter_animaux(personnes, boites, scores, cls):
        """Retire les « personnes » qui sont en fait un animal détecté au même endroit (même analyse)."""
        animaux = [(boites[i], scores[i]) for i, k in enumerate(cls) if k in CLASSES_ANIMAUX]
        if not animaux:
            return personnes
        gardees = []
        for p in personnes:
            aire_p = max(1.0, (p[2] - p[0]) * (p[3] - p[1]))
            ecartee = False
            for b, s in animaux:
                if s < 0.7 * p[4]:
                    continue
                inter = max(0.0, min(p[2], b[2]) - max(p[0], b[0])) * max(0.0, min(p[3], b[3]) - max(p[1], b[1]))
                aire_a = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
                # l'inclusion seule ne suffit pas : un petit chien aux pieds de son maître n'est pas son maître
                if inter / (aire_p + aire_a - inter) >= 0.4 or (
                        inter / min(aire_p, aire_a) >= 0.75 and min(aire_p, aire_a) >= 0.5 * max(aire_p, aire_a)):
                    ecartee = True
                    break
            if not ecartee:
                gardees.append(p)
        return gardees

    def _rattraper(self, personnes, faibles, t):
        """Détections faibles qui prolongent une piste confirmée que rien d'autre n'explique dans cette image."""
        gardees = []
        for p in self.traqueur.pistes:
            if not p.confirmee or p.animal:
                continue
            prevue = self.traqueur._prevue(p, t)
            if any(iou(q, prevue) >= 0.3 or iou(q, p.box) >= 0.3 for q in personnes):
                continue
            s, f = max(((max(iou(q, prevue), iou(q, p.box)), q) for q in faibles if q not in gardees),
                       default=(0.0, None))
            if s >= 0.45:
                gardees.append(f)
        return gardees

    def _verifier_animal(self, frame, box):
        """Deuxième avis sur une nouvelle personne : le modèle réexamine le recadrage, agrandi, avec toutes les
        classes. Renvoie le nom de l'animal s'il l'emporte sur « personne », sinon "". Une fois par piste."""
        try:
            H, W = frame.shape[:2]
            x1, y1, x2, y2 = (int(v) for v in box[:4])
            mx, my = int((x2 - x1) * 0.2), int((y2 - y1) * 0.2)
            crop = frame[max(0, y1 - my):min(H, y2 + my), max(0, x1 - mx):min(W, x2 + mx)]
            if crop.size == 0 or min(crop.shape[:2]) < 16:
                return ""
            r = self._predire([crop], [0, *CLASSES_ANIMAUX])[0]
            meilleur_p, meilleur_a, nom = 0.0, 0.0, ""
            ch, cw = crop.shape[:2]
            for b, s, k in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist()):
                if (b[2] - b[0]) * (b[3] - b[1]) < 0.25 * cw * ch:
                    continue  # autre objet, trop petit pour être celui qu'on vérifie
                k = int(k)
                if k == 0:
                    meilleur_p = max(meilleur_p, s)
                elif k in CLASSES_ANIMAUX and s > meilleur_a:
                    meilleur_a, nom = s, NOMS_ANIMAUX.get(k, "animal")
            return nom if meilleur_a >= 0.3 and meilleur_a >= 0.9 * meilleur_p else ""
        except Exception:  # noqa: BLE001  — en cas de doute, on garde la personne
            return ""

    def analyser(self, frame, t=None):
        t = time.time() if t is None else t
        debut = time.time()
        h, w = frame.shape[:2]
        self._zs = zones_options(self.o)
        from .ivs import fleches_options
        self._fl = fleches_options(self.o)
        veut_plaques = bool(self.o.get("plaques"))
        sans_animaux = bool(self.cfg.get("detection.ignorer_animaux"))
        classes = [0] + (list(CLASSES_VEHICULES) if veut_plaques else []) + (
            list(CLASSES_ANIMAUX) if sans_animaux else [])

        # Basse lumière
        mode = self.cfg.get("basse_lumiere.mode")
        lum = luminance(frame)
        sombre = mode == "toujours" or (mode == "auto" and lum < self.cfg.get("basse_lumiere.seuil"))
        amelioree = None
        if sombre:
            amelioree = ameliorer_basse_lumiere(frame, self.cfg.get("basse_lumiere.debruitage"),
                                                self.cfg.get("basse_lumiere.contraste"), fine=self.amelioration_fine)
        if sombre != self.basse_lumiere_active:
            self.basse_lumiere_active = sombre
            self.emettre("Mode basse lumière activé" if sombre else "Mode basse lumière désactivé", "info")

        if amelioree is not None and self.cfg.get("basse_lumiere.double_passe"):
            b1, s1, c1 = self._detecter(frame, classes)
            b2, s2, c2 = self._detecter(amelioree, classes)
            boites, scores, cls = b1 + b2, s1 + s2, c1 + c2
        else:
            boites, scores, cls = self._detecter(amelioree if amelioree is not None else frame, classes)

        personnes, vehicules, faibles = [], [], []
        conf_min = float(self.cfg.get("detection.confiance"))
        seuil_iou = self.cfg.get("detection.iou")
        for groupe in (0, *CLASSES_VEHICULES):
            idx = [i for i, k in enumerate(cls) if k == groupe]
            for j in nms([boites[i] for i in idx], [scores[i] for i in idx], seuil_iou):
                i = idx[j]
                x1, y1, x2, y2 = (int(v) for v in boites[i])
                # Les personnes hors des zones sont suivies aussi (entrées, sorties, flèches), sans alerte de zone
                if groupe != 0 and not self._dans_zone((x1, y1, x2, y2), w, h):
                    continue
                if scores[i] < conf_min:  # suivi renforcé : seulement pour une personne déjà suivie
                    if groupe == 0:
                        faibles.append((x1, y1, x2, y2, float(scores[i])))
                elif groupe == 0:
                    personnes.append((x1, y1, x2, y2, float(scores[i])))
                elif veut_plaques:
                    vehicules.append((x1, y1, x2, y2, float(scores[i]), groupe))
        if faibles:
            personnes += self._rattraper(personnes, faibles, t)
        if sans_animaux:
            personnes = self._ecarter_animaux(personnes, boites, scores, cls)
        taille_min = float(self.cfg.get("detection.taille_min_personne") or 0) / 100.0
        if taille_min > 0:  # trop petit pour être une personne à cet endroit (chat, oiseau au loin…)
            personnes = [p for p in personnes if (p[3] - p[1]) >= taille_min * h]

        source_visages = amelioree if amelioree is not None else frame
        visages = self._analyser_visages(source_visages, w, h) if (
            self.o.get("visages") or self.o.get("expressions")) else []
        plaques = self._analyser_plaques(frame, vehicules, t) if veut_plaques else []

        pistes = self._suivre(personnes, visages, frame, t)
        if sans_animaux:  # pistes reconnues comme animaux après vérification : plus affichées comme personnes
            animaux = {tuple(int(v) for v in q.box[:4]) for q in self.traqueur.pistes if q.animal}
            if animaux:
                personnes = [p for p in personnes if tuple(int(v) for v in p[:4]) not in animaux]
        if self._zs:  # affichage, comptage et état « alerte » : seulement ce qui est dans une zone
            personnes = [p for p in personnes if self._dans_zone(p[:4], w, h)]
        seuil_sur = float(self.cfg.get("detection.confiance_confirmation") or 0)
        if seuil_sur > 0:  # silhouettes douteuses jamais confirmées : ni cadre ni compteur à l'écran
            sures = {tuple(int(v) for v in q.box[:4]) for q in self.traqueur.pistes if q.confirmee}
            personnes = [p for p in personnes if p[4] >= seuil_sur or tuple(int(v) for v in p[:4]) in sures]
        # Un « visage » qui n'appartient à aucune personne détectée est souvent un faux positif (main, flou) :
        # on ne le garde que s'il est très net.
        if personnes:
            visages = [v for v in visages if v.get("piste") is not None or v["score"] >= 0.92]
        self.temps_analyse = time.time() - debut
        affichee = amelioree if (amelioree is not None and self.cfg.get("basse_lumiere.afficher")) else None
        return {"w": w, "h": h, "personnes": personnes, "vehicules": vehicules, "plaques": plaques,
                "visages": visages, "pistes": pistes, "zones": [dict(z) for z in self._zs],
                "zone": self._zs[0]["rect"] if self._zs else None, "basse_lumiere": sombre,
                "luminance": lum, "image_affichee": affichee}

    # --- visages ------------------------------------------------------------------------
    def _detecter_visages(self, img, w, h):
        taille_min = self.cfg.get("visages.taille_min")
        if self.cfg.get("visages.detecteur") == "yunet" and "yunet" not in self._indispo:
            if self._yunet is None:
                try:
                    self._yunet = cv2.FaceDetectorYN.create(fichier_visage("yunet"), "", (320, 320),
                                                            self.cfg.get("visages.score_min"), 0.3, 5000)
                except Exception as e:  # noqa: BLE001
                    self._indispo.add("yunet")
                    self.emettre(f"YuNet indisponible ({e}) : détecteur Haar utilisé.", "erreur")
            if self._yunet is not None:
                # YuNet est plus rapide et aussi précis sur une image réduite à ~960 px
                f = min(1.0, 960.0 / max(w, h))
                petite = cv2.resize(img, None, fx=f, fy=f) if f < 1 else img
                self._yunet.setInputSize((petite.shape[1], petite.shape[0]))
                self._yunet.setScoreThreshold(self.cfg.get("visages.score_min"))
                _, res = self._yunet.detect(petite)
                sortie = []
                for r in ([] if res is None else res):
                    r = r.copy()
                    r[:14] /= f
                    x, y, fw, fh = r[:4]
                    if fw >= taille_min:
                        sortie.append(r)
                return sortie
        if "haar" in self._indispo:
            return []
        if self._haar is None:
            if not hasattr(cv2, "CascadeClassifier"):  # absent d'OpenCV 5
                self._indispo.add("haar")
                self.emettre("Détecteur Haar indisponible avec OpenCV 5 : installez opencv-python<5 ou utilisez YuNet.",
                             "erreur")
                return []
            self._haar = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
        gris = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        return [np.array([x, y, fw, fh] + [0] * 10 + [0.9], dtype=np.float32)
                for (x, y, fw, fh) in self._haar.detectMultiScale(gris, 1.1, 6, minSize=(taille_min, taille_min))]

    def _base_a_jour(self):
        if self.base is None:
            return
        v = self.base.version
        if v != self._version_base:
            self._version_base = v
            self._matrice, self._ids, self._infos = self.base.matrice_empreintes()
            self._revalider_pistes()

    def _revalider_pistes(self):
        """Après un renommage, une fusion ou une suppression dans la page Personnes : met à jour les personnes suivies."""
        for p in self.traqueur.pistes:
            if p.votes:
                votes = {}
                for pid, s in p.votes.items():
                    nouveau = self.base.resoudre(pid)
                    if nouveau is not None:
                        votes[nouveau] = votes.get(nouveau, 0) + s
                p.votes = votes
            if p.personne is None:
                continue
            pid = self.base.resoudre(p.personne[0])
            if pid is None:
                p.personne = None  # fiche supprimée : la personne redevient anonyme pour ce passage
            else:
                p.personne = (pid, *self._infos.get(pid, p.personne[1:]))

    def identifier(self, empreinte):
        """Retourne (personne_id, similarité) de la personne la plus proche, ou (None, meilleure similarité)."""
        self._base_a_jour()
        if self._matrice is None or not len(self._ids):
            return None, 0.0
        e = empreinte.reshape(-1).astype(np.float32)
        e = e / (np.linalg.norm(e) + 1e-9)
        sims = self._matrice @ e
        i = int(np.argmax(sims))
        s = float(sims[i])
        return (self._ids[i], s) if s >= self.cfg.get("visages.seuil") else (None, s)

    def _analyser_visages(self, img, w, h):
        brut = [r for r in self._detecter_visages(img, w, h) if self._dans_zone(
            (r[0], r[1], r[0] + r[2], r[1] + r[3]), w, h)]
        brut.sort(key=lambda r: -r[2])
        brut = brut[:8]
        sortie = []
        reco = None
        if not BETA_SANS_BIOMETRIE and self.cfg.get("visages.reconnaissance") and brut and brut[0][4:14].any():
            reco = self._ressource("sface", obtenir_reconnaisseur, "Reconnaissance des visages")
        fer = self._ressource("expressions", obtenir_expression, "Expressions du visage") if (
            self.o.get("expressions") and brut and not BETA_SANS_BIOMETRIE) else None
        for r in brut:
            x, y, fw, fh = (float(v) for v in r[:4])
            box = [int(x), int(y), int(x + fw), int(y + fh)]
            v = {"box": box, "score": float(r[14]), "personne": None, "similarite": 0.0, "expression": None,
                 "proba": 0.0, "empreinte": None, "miniature": None}
            if reco is not None and r[4:14].any():
                modele, verrou = reco
                try:
                    with verrou:
                        aligne = modele.alignCrop(img, r)
                        emp = modele.feature(aligne)
                    v["empreinte"] = emp.reshape(-1).astype(np.float32)
                    v["miniature"] = aligne
                    pid, s = self.identifier(v["empreinte"])
                    v["similarite"] = s
                    if pid is not None:
                        v["personne"] = (pid, *self._infos.get(pid, ("?", "connu")))
                except Exception:  # noqa: BLE001
                    pass
            if fer is not None:
                modele, verrou = fer
                m = int(0.15 * fw)
                crop = img[max(0, int(y) - m):int(y + fh) + m, max(0, int(x) - m):int(x + fw) + m]
                if crop.size:
                    try:
                        with verrou:
                            emo, scores = modele.predict_emotions(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB), logits=False)
                        k = int(np.argmax(scores))
                        nom = modele.idx_to_class[k]
                        v["expression"], v["proba"] = EXPRESSIONS_FR.get(nom, nom), float(scores[k])
                    except Exception:  # noqa: BLE001
                        pass
            sortie.append(v)
        return sortie

    # --- plaques ----------------------------------------------------------------------
    def _analyser_plaques(self, frame, vehicules, t):
        h, w = frame.shape[:2]
        plaques = []
        if "plaques_pt" not in self._pret:
            from .config import RACINE
            chemin = os.path.join(RACINE, "plaques.pt")
            self._pret["plaques_pt"] = None
            if os.path.isfile(chemin):
                try:
                    self._pret["plaques_pt"] = obtenir_detecteur(chemin)
                    self.emettre("Modèle de plaques « plaques.pt » chargé", "info")
                except Exception as e:  # noqa: BLE001
                    self.emettre(f"plaques.pt illisible : {e}", "erreur")
        pm = self._pret["plaques_pt"]
        if pm is not None:
            modele, verrou = pm
            with verrou:
                res = modele(frame, conf=max(0.25, self.cfg.get("detection.confiance") * 0.6), device=self.appareil,
                             verbose=False)[0]
            for b in res.boxes:
                x1, y1, x2, y2 = map(int, b.xyxy[0].tolist())
                if self._dans_zone((x1, y1, x2, y2), w, h):
                    plaques.append([x1, y1, x2, y2, None])
        else:
            for v in sorted(vehicules, key=lambda v: -(v[2] - v[0]) * (v[3] - v[1]))[:6]:
                x1, y1, x2, y2 = (max(0, v[0]), max(0, v[1]), min(w, v[2]), min(h, v[3]))
                trouve = trouver_plaque_classique(frame[y1:y2, x1:x2])
                if trouve:
                    plaques.append([x1 + trouve[0], y1 + trouve[1], x1 + trouve[2], y1 + trouve[3], None])

        if self.o.get("lire_plaques") and plaques:
            res = self._ressource("ocr", obtenir_ocr, "Lecture des plaques")
            if res is not None:
                ocr, verrou = res
                relecture = self.cfg.get("plaques.relecture")
                self._cache_plaques[:] = [c for c in self._cache_plaques if t - c[2] < relecture]
                lectures = 0
                for p in plaques:
                    deja = next((c for c in self._cache_plaques if iou(p[:4], c[0]) > 0.3), None)
                    if deja is not None:
                        p[4] = deja[1]
                        deja[0], deja[2] = p[:4], t
                    elif lectures < 1:  # une lecture par analyse : l'OCR est coûteux
                        lectures += 1
                        crop = frame[max(0, p[1]):p[3], max(0, p[0]):p[2]]
                        with verrou:
                            lu = lire_plaque(crop, ocr, self.cfg.get("plaques.confiance_lecture")) if crop.size else None
                        if lu:
                            p[4] = lu[0]
                            self._cache_plaques.append([p[:4], lu[0], t])
                            if t - self._plaques_vues.get(lu[0], 0) > 60:
                                self._plaques_vues[lu[0]] = t
                                self.emettre(f"Plaque lue : {lu[0]}", "info", type_action="plaque", detail=lu[0],
                                             image=crop)
                                if lu[0] in self.plaques_interdites() and self.cfg.get("alertes.liste_noire"):
                                    self.emettre(f"LISTE NOIRE : plaque {lu[0]} détectée", "alerte", image=frame,
                                                 prioritaire=True, type_action="liste_noire", plaque=lu[0])
        return [tuple(p) for p in plaques]

    # --- suivi, identité et actions -----------------------------------------------------
    def _suivre(self, personnes, visages, frame, t):
        self._base_a_jour()
        delai = self.cfg.get("detection.delai_absence")
        pistes, perdues = self.traqueur.mettre_a_jour(personnes, t, delai)
        h, w = frame.shape[:2]
        confirmation = self.cfg.get("detection.confirmation")
        enregistrer = self.base is not None and self.cfg.get("base.actions")

        # Rattacher chaque visage à la personne qui le contient (haut du corps)
        for v in visages:
            cx, cy = (v["box"][0] + v["box"][2]) / 2, (v["box"][1] + v["box"][3]) / 2
            meilleure = None
            for p in pistes:
                x1, y1, x2, y2 = p.box
                if x1 <= cx <= x2 and y1 <= cy <= y1 + 0.6 * (y2 - y1):
                    if meilleure is None or (x2 - x1) < (meilleure.box[2] - meilleure.box[0]):
                        meilleure = p
            v["piste"] = meilleure.id if meilleure else None
            if meilleure is None:
                continue
            if v["expression"]:
                meilleure.expr_votes[v["expression"]] = meilleure.expr_votes.get(v["expression"], 0) + v["proba"]
            if v["personne"]:
                pid = v["personne"][0]
                meilleure.votes[pid] = meilleure.votes.get(pid, 0) + v["similarite"]
            taille = v["box"][2] - v["box"][0]
            if v["empreinte"] is not None and (meilleure.meilleur_visage is None or taille > meilleure.meilleur_visage[0]):
                meilleure.meilleur_visage = (taille, v["empreinte"], v["miniature"], v["similarite"])

        for p in pistes:
            seuil_sur = float(self.cfg.get("detection.confiance_confirmation") or 0)
            if not p.confirmee and p.vues >= confirmation and p.conf_max < seuil_sur:
                continue  # silhouette encore douteuse (animal, ombre…) : on attend une détection plus sûre
            if not p.confirmee and p.vues >= confirmation and self.cfg.get("detection.ignorer_animaux"):
                if p.animal is None:  # une seule vérification par piste, au moment de la confirmer
                    p.animal = self._verifier_animal(frame, p.box)
                    if p.animal:
                        self.emettre(f"Animal ignoré ({p.animal}) : pas compté comme une personne", "info")
                if p.animal:
                    continue
            if not p.confirmee and p.vues >= confirmation:
                p.confirmee = True
            if not p.confirmee:
                continue
            en_zone = self._dans_zone(p.box, w, h)
            if en_zone:
                p.hors_depuis = None
                if not p.signalee:
                    p.signalee = True
                    if self._zs and p.dans_zones:  # déjà suivie hors de la zone : sa présence commence maintenant
                        p.debut = p.immobile_depuis = t
                    self._action(p, "apparition", "Apparition", frame, enregistrer)
                self._resoudre_identite(p, frame, enregistrer, t)
            for z in self._zs:
                dedans = self._dans_rect(p.box, w, h, z)
                avant = p.dans_zones.get(z["nom"])
                if avant is not None and dedans != avant:
                    if len(self._zs) == 1:
                        texte = "Entrée dans la zone" if dedans else "Sortie de la zone"
                    else:
                        texte = f"Entrée dans « {z['nom']} »" if dedans else f"Sortie de « {z['nom']} »"
                    self._action(p, "zone", texte, frame, enregistrer)
                p.dans_zones[z["nom"]] = dedans
            if self._fl:
                self._verifier_fleches(p, frame, w, h, enregistrer)
            if not en_zone:  # hors des zones : seulement les entrées, les sorties et les flèches
                if p.signalee:
                    p.hors_depuis = p.hors_depuis or t
                    if t - p.hors_depuis > delai:  # partie pour de bon : un retour comptera comme un nouveau passage
                        self._depart(p, p.hors_depuis, w, enregistrer)
                        p.signalee = p.alerte_envoyee = p.stationnement_signale = False
                continue
            if not p.stationnement_signale and t - p.immobile_depuis >= self.cfg.get("base.stationnement"):
                p.stationnement_signale = True
                self._action(p, "stationnement", f"Immobile depuis {t - p.immobile_depuis:.0f} s", frame, enregistrer)
            if (p.personne is not None and p.personne[2] == "liste_noire" and p.alerte_liste_noire != p.personne[0]
                    and self.cfg.get("alertes.liste_noire")):
                p.alerte_liste_noire = p.personne[0]
                self._alerter(p, frame, liste_noire=True)
            declencheur = self.cfg.get("alertes.declencheur")
            identifiee = p.personne is not None and p.personne[2] != "inconnu"
            delai_ecoule = t - p.debut >= self.cfg.get("alertes.delai_identification")
            if not p.alerte_envoyee and declencheur == "toutes" and (identifiee or delai_ecoule or not (
                    self.o.get("visages") and self.cfg.get("visages.reconnaissance") and not BETA_SANS_BIOMETRIE)):
                self._alerter(p, frame)  # attend la reconnaissance pour donner le nom dans l'alerte
            if not p.alerte_envoyee and declencheur == "inconnues" and (
                    t - p.debut >= self.cfg.get("alertes.delai_identification")) and (
                    p.personne is None or p.personne[2] == "inconnu"):
                self._alerter(p, frame)

        if self._fl:
            self.suivi_ivs.oublier(q.id for q in self.traqueur.pistes)
        for p in perdues:
            if p.signalee:
                self._depart(p, p.vue, w, enregistrer)

        sortie = []
        for p in pistes:
            if p.confirmee and self._dans_zone(p.box, w, h):
                sortie.append({"id": p.id, "box": p.box, "personne": p.personne})
        return sortie

    def _depart(self, p, fin, w, enregistrer):
        detail = f"Présence {max(0.0, fin - p.debut):.0f} s, déplacement {p.distance() / max(w, 1) * 100:.0f} % de l'image"
        if p.expression_dominante():
            detail += f", expression dominante : {p.expression_dominante()}"
        self._action(p, "depart", detail, None, enregistrer)

    def _verifier_fleches(self, p, frame, w, h, enregistrer):
        """IVS : la personne a-t-elle suivi une flèche de A vers B ? (tout son cadre compte, pas seulement les pieds)"""
        W, H = max(w, 1), max(h, 1)
        cadre = (p.box[0] / W, p.box[1] / H, p.box[2] / W, p.box[3] / H)
        for f in self.suivi_ivs.mettre_a_jour(p.id, cadre, self._fl, w, h, historique=p.centres):
            detail = f"Franchissement {f['nom_a']} → {f['nom_b']} ({f['nom']})"
            if f["alarme"]:
                self.emettre(f"IVS : {self._nom_piste(p)} · {detail}", "alerte", image=frame, type_action="ivs",
                             detail=detail, ivs=f["nom"], alarme=True,
                             personne_id=p.personne[0] if p.personne else None)
            else:
                self._action(p, "ivs", detail, frame, enregistrer)

    def _resoudre_identite(self, p, frame, enregistrer, t):
        if not p.votes and self.base is not None and p.meilleur_visage is not None and not p.inconnu_cree and (
                self.cfg.get("visages.inconnus_auto") and p.personne is None and t - p.debut >= 1.0):
            taille, emp, mini, sim = p.meilleur_visage
            if taille >= self.cfg.get("visages.taille_enrolement"):
                pid, nom = self.base.creer_inconnu(emp, mini)
                p.inconnu_cree = True
                p.personne = (pid, nom, "inconnu")
                self._base_a_jour()
                self._action(p, "identification", f"Nouveau visage enregistré : {nom}", frame, enregistrer)
                return
        if not p.votes:
            return
        pid = max(p.votes, key=p.votes.get)
        if p.votes[pid] < 0.8:  # au moins ~2 visages concordants
            return
        if p.personne is None or p.personne[0] != pid:
            nom, categorie = self._infos.get(pid, ("?", "connu"))
            p.personne = (pid, nom, categorie)
            if self.base is not None:
                self.base.vue(pid)
            self._action(p, "identification", f"Identifiée : {nom}", frame, enregistrer)
            if categorie == "surveille" and self.cfg.get("alertes.declencheur") == "surveillees":
                self._alerter(p, frame)
            # Enrichir la base avec un bon visage (variété d'angles et d'éclairages), sans dériver
            if self.base is not None and p.meilleur_visage is not None:
                taille, emp, mini, sim = p.meilleur_visage
                if taille >= self.cfg.get("visages.taille_enrolement") and sim < 0.75:
                    self.base.ajouter_visage(pid, emp, mini, self.cfg.get("visages.max_par_personne"),
                                             source=self.nom)

    def _nom_piste(self, p):
        return p.personne[1] if p.personne else f"Personne #{p.id}"

    def _action(self, p, type_, detail, frame, enregistrer):
        texte = f"{self._nom_piste(p)} · {detail}" if type_ != "apparition" else f"{self._nom_piste(p)} apparaît"
        mini = None
        if frame is not None:
            x1, y1, x2, y2 = (max(0, int(v)) for v in p.box)
            mini = frame[y1:y2, x1:x2]
        self.emettre(texte, "action", type_action=type_, detail=detail, image=mini,
                     personne_id=p.personne[0] if p.personne else None, piste=p.id, enregistrer=enregistrer)

    def _alerter(self, p, frame, liste_noire=False):
        p.alerte_envoyee = True
        qui = self._nom_piste(p)
        if liste_noire:
            self.emettre(f"LISTE NOIRE : {qui} détecté(e)", "alerte", image=frame, prioritaire=True,
                         type_action="liste_noire", personne_id=p.personne[0] if p.personne else None)
            return
        self.emettre(f"Alerte : {qui} détecté(e)", "alerte", image=frame, personne_id=p.personne[0] if p.personne else None)

    def plaques_interdites(self):
        brut = self.cfg.get("plaques.liste_noire") or ""
        return {n for n in (normaliser_plaque(x) for x in re.split(r"[,;\s]+", brut)) if n}
