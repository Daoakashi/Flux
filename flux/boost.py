"""Boost matériel : fait travailler toutes les puces utiles du PC (processeur, puce graphique, NPU), pas seulement NVIDIA.

Désactivé par défaut (Réglages › Détection › Boost matériel). Trois leviers, tous mesurés sur la machine elle-même :
  1. modèles INT8 livrés avec Flux (YOLO26n et YOLO26s) : 2 à 3 fois plus rapides sur un processeur ordinaire ;
  2. la bonne puce : OpenVINO pour les processeurs Intel/AMD, les puces graphiques et cartes Arc Intel et les NPU Intel,
     ONNX Runtime (DirectML sous Windows, MIGraphX sous Linux) pour les cartes et puces graphiques AMD Radeon ;
  3. plusieurs images à la fois : chaque caméra n'attend plus que les autres aient fini, et chaque image part vers la
     puce qui la rendra le plus tôt.

Une puce qui tombe en panne est écartée et ses images passent ailleurs : la surveillance ne s'arrête pas.
Une carte NVIDIA garde le moteur habituel (PyTorch CUDA).
"""

import json
import os
import platform
import queue
import subprocess
import sys
import tempfile
import threading
import time

import cv2
import numpy as np

from .config import DOSSIER_MODELES, RACINE
from .vision import erreur_courte

DOSSIER_INT8 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "modeles_int8")
DOSSIER_AMD = os.path.join(RACINE, "modeles", "acceleration_amd")
FICHIER_MESURES = os.path.join(DOSSIER_MODELES, "boost.json")
FORMAT_MESURES = 2
REPOS_PANNE = 300.0  # secondes avant de redonner sa chance à une puce en panne
MODELES_INT8 = ("yolo26n", "yolo26s")

DELAIS_MESURE = {"cpu": 40.0, "gpu": 60.0, "npu": 90.0}  # au-delà, la puce est écartée (préparation comprise)
DELAI_IMAGE = 10.0  # une puce qui ne rend pas une image dans ce délai est considérée en panne

_LOCK = threading.Lock()
_VERROU_TEST = threading.Lock()  # une seule mesure à la fois : deux en même temps se fausseraient
_DEMANDES = {}


# ---------------------------------------------------------------------------
# Matériel
# ---------------------------------------------------------------------------
def activer_extension_amd():
    """DirectML est livré dans une variante d'ONNX Runtime : installée à part, elle ne remplace rien et se retire en
    supprimant le dossier. À appeler avant tout « import onnxruntime »."""
    if os.path.isdir(os.path.join(DOSSIER_AMD, "onnxruntime")) and DOSSIER_AMD not in sys.path:
        sys.path.insert(0, DOSSIER_AMD)
        return True
    return False


def commande_installation_amd():
    return [sys.executable, "-m", "pip", "install", "--upgrade", "--no-deps", "--disable-pip-version-check",
            "--target", DOSSIER_AMD, "onnxruntime-directml"]


def radeon_presente():
    """Windows : une carte ou puce graphique AMD, et aucune NVIDIA (lu dans le registre, sans lancer de programme)."""
    if os.name != "nt":
        return False
    import winreg
    noms = []
    cle = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    for i in range(16):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{cle}\\{i:04d}") as k:
                noms.append(str(winreg.QueryValueEx(k, "DriverDesc")[0]).lower())
        except OSError:
            continue
    return any("radeon" in n or "amd" in n for n in noms) and not any("nvidia" in n for n in noms)


def nom_processeur():
    try:
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for ligne in f:
                if ligne.lower().startswith(("model name", "hardware")):
                    return ligne.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "Processeur"


def puces():
    """Puces utilisables : [{id, moteur, nom, genre}] ; genre = cpu, gpu ou npu."""
    liste = []
    try:
        import openvino as ov
        coeur = ov.Core()
        for d in coeur.available_devices:
            genre = d.split(".")[0].lower()
            if genre not in ("cpu", "gpu", "npu"):
                continue
            try:
                nom = str(coeur.get_property(d, "FULL_DEVICE_NAME")).strip()
            except Exception:  # noqa: BLE001
                nom = d
            if genre == "gpu" and "nvidia" in nom.lower():
                continue
            liste.append({"id": d, "moteur": "openvino", "nom": nom, "genre": genre})
    except Exception:  # noqa: BLE001  — OpenVINO absent ou pilote cassé
        pass
    try:
        import onnxruntime as ort
        for fournisseur in ("DmlExecutionProvider", "MIGraphXExecutionProvider"):
            # une puce graphique Intel passe déjà par OpenVINO, plus rapide que DirectML
            if fournisseur in ort.get_available_providers() and not any(p["genre"] == "gpu" for p in liste):
                nom = "Carte ou puce graphique " + ("(DirectML)" if fournisseur.startswith("Dml") else "AMD (MIGraphX)")
                liste.append({"id": fournisseur, "moteur": "onnx", "nom": nom, "genre": "gpu"})
    except Exception:  # noqa: BLE001
        pass
    return liste


# ---------------------------------------------------------------------------
# Préparation des images et lecture des résultats (communes à toutes les puces)
# ---------------------------------------------------------------------------
def cadrer(im, taille):
    """Image réduite et centrée dans un carré gris. Renvoie (image, échelle, décalage x, décalage y)."""
    h, w = im.shape[:2]
    r = min(taille / h, taille / w)
    nw, nh = max(1, round(w * r)), max(1, round(h * r))
    if (nw, nh) != (w, h):
        im = cv2.resize(im, (nw, nh), interpolation=cv2.INTER_LINEAR)
    x, y = (taille - nw) // 2, (taille - nh) // 2
    if (nw, nh) != (taille, taille):
        im = cv2.copyMakeBorder(im, y, taille - nh - y, x, taille - nw - x, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    return im, r, x, y


def lire_sortie(sortie, conf, iou, classes, r, dx, dy, w, h):
    """Sortie brute (1, 4 + classes, N) -> cadres, scores, classes dans l'image d'origine."""
    p = sortie[0]
    notes = p[4:]
    k = notes.argmax(0)
    s = notes[k, np.arange(notes.shape[1])]
    garde = s > conf
    if classes is not None:
        garde &= np.isin(k, classes)
    if not garde.any():
        return [], [], []
    b, s, k = p[:4, garde].T, s[garde], k[garde]
    xywh = np.concatenate([b[:, :2] - b[:, 2:] / 2, b[:, 2:]], 1)
    idx = np.asarray(cv2.dnn.NMSBoxesBatched(xywh.tolist(), s.tolist(), k.tolist(), float(conf), float(iou))).reshape(-1)
    x1 = np.clip((xywh[idx, 0] - dx) / r, 0, w)
    y1 = np.clip((xywh[idx, 1] - dy) / r, 0, h)
    x2 = np.clip((xywh[idx, 0] + xywh[idx, 2] - dx) / r, 0, w)
    y2 = np.clip((xywh[idx, 1] + xywh[idx, 3] - dy) / r, 0, h)
    return np.stack([x1, y1, x2, y2], 1).tolist(), s[idx].tolist(), k[idx].tolist()


class _Liste(list):
    def tolist(self):
        return list(self)


class Resultat:
    """Même forme que les résultats d'Ultralytics lus par Flux (r.boxes.xyxy / conf / cls)."""

    def __init__(self, boites, scores, cls):
        self.boxes = self
        self.xyxy, self.conf, self.cls = _Liste(boites), _Liste(scores), _Liste(cls)


# ---------------------------------------------------------------------------
# Une voie = un modèle chargé sur une puce, capable de traiter plusieurs images à la fois
# ---------------------------------------------------------------------------
class Voie:
    def __init__(self, puce, fichier, precision, taille, debit=True):
        self.puce, self.precision, self.taille = puce, precision, taille
        self.nom, self.genre = puce["nom"], puce["genre"]
        self.ms = 0.0        # durée d'une image (moyenne glissante, attente comprise dans la puce)
        self.en_cours = 0
        self.panne_jusqua = 0.0
        self.pannes = 0
        self.faites = 0
        if puce["moteur"] == "openvino":
            self._charger_openvino(fichier, debit)
        else:
            self._charger_onnx(fichier)

    def _charger_openvino(self, fichier, debit):
        import openvino as ov
        from openvino.preprocess import ColorFormat, PrePostProcessor
        coeur = ov.Core()
        modele = coeur.read_model(fichier)
        sortie = modele.output(0).get_partial_shape()
        if len(modele.outputs) != 1 or len(sortie) != 3 or not 5 <= sortie[1].get_length() < sortie[2].get_length():
            raise ValueError("modèle non pris en charge par le boost")
        # conversion des couleurs et mise à l'échelle faites dans la puce : moins de travail pour le processeur
        ppp = PrePostProcessor(modele)
        ppp.input().tensor().set_element_type(ov.Type.u8).set_layout(ov.Layout("NHWC")).set_color_format(ColorFormat.BGR)
        ppp.input().model().set_layout(ov.Layout("NCHW"))
        ppp.input().preprocess().convert_element_type(ov.Type.f32).convert_color(ColorFormat.RGB).scale(255.0)
        options = {"PERFORMANCE_HINT": "THROUGHPUT" if debit else "LATENCY"}
        if self.genre != "cpu":  # la compilation pour une puce graphique ou un NPU est longue : gardée sur le disque
            options["CACHE_DIR"] = dossier_cache(self.puce["id"], self.precision)
        compile_ = coeur.compile_model(ppp.build(), self.puce["id"], options)
        try:
            n = int(compile_.get_property("OPTIMAL_NUMBER_OF_INFER_REQUESTS"))
        except Exception:  # noqa: BLE001
            n = 1
        self.places = max(1, min(n, 8))
        self._libres = queue.Queue()
        for _ in range(self.places):
            self._libres.put(compile_.create_infer_request())

    def _charger_onnx(self, fichier):
        import onnxruntime as ort
        o = ort.SessionOptions()
        o.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if self.puce["id"] == "DmlExecutionProvider":  # exigé par DirectML
            o.enable_mem_pattern = False
            o.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        session = ort.InferenceSession(fichier, o, providers=[self.puce["id"]])
        if self.puce["id"] not in session.get_providers():
            raise RuntimeError("la puce graphique a refusé le modèle")
        forme = session.get_outputs()[0].shape
        if len(session.get_outputs()) != 1 or len(forme) != 3 or not 5 <= forme[1] < forme[2]:
            raise ValueError("modèle non pris en charge par le boost")
        self._entree = session.get_inputs()[0].name
        self.places = 1  # une session DirectML ne traite qu'une image à la fois
        self._libres = queue.Queue()
        self._libres.put(session)

    def calculer(self, carre):
        """Une image déjà cadrée (taille × taille, BGR 8 bits) -> sortie brute (copiée)."""
        try:
            outil = self._libres.get(timeout=DELAI_IMAGE)
        except queue.Empty:
            raise TimeoutError("puce bloquée") from None
        bloque = False
        try:
            t = time.perf_counter()
            if self.puce["moteur"] == "openvino":
                outil.start_async([np.ascontiguousarray(carre)[None]])
                if not outil.wait_for(int(DELAI_IMAGE * 1000)):
                    bloque = True  # cette place n'est plus réutilisée
                    raise TimeoutError(f"aucune réponse en {DELAI_IMAGE:.0f} s")
                sortie = outil.get_output_tensor(0).data.copy()
            else:
                x = cv2.dnn.blobFromImage(carre, 1 / 255.0, swapRB=True)
                sortie = outil.run(None, {self._entree: x})[0]
            ms = (time.perf_counter() - t) * 1000
        finally:
            if not bloque:
                self._libres.put(outil)
        self.ms = 0.9 * self.ms + 0.1 * ms if self.ms else ms
        self.faites += 1
        return sortie

    def attente(self):
        """Quand cette voie rendrait-elle une image de plus ? (ms)"""
        return (self.ms or 1.0) * (1 + self.en_cours // self.places)

    def mesurer(self, duree=0.8):
        """(ms pour une image seule, images par seconde quand toutes les places travaillent)."""
        carre = np.random.randint(0, 255, (self.taille, self.taille, 3), np.uint8)
        for _ in range(3):  # premières images toujours lentes
            self.calculer(carre)
        temps = []
        fin = time.perf_counter() + duree / 2
        while time.perf_counter() < fin or len(temps) < 3:
            t = time.perf_counter()
            self.calculer(carre)
            temps.append((time.perf_counter() - t) * 1000)
        n, verrou = [0], threading.Lock()
        debut = time.perf_counter()
        fin = debut + duree

        def travail():
            while time.perf_counter() < fin:
                self.calculer(carre)
                with verrou:
                    n[0] += 1
        fils = [threading.Thread(target=travail, daemon=True) for _ in range(self.places + 1)]
        for f in fils:
            f.start()
        for f in fils:
            f.join()
        temps.sort()
        self.ms = temps[len(temps) // 2]
        return self.ms, n[0] / (time.perf_counter() - debut)


class MoteurBoost:
    """Partagé par toutes les caméras qui utilisent le même modèle."""

    def __init__(self, voies, emettre=None):
        self.voies, self.taille = voies, voies[0].taille
        self.emettre = emettre
        self._verrou = threading.Lock()

    def _choisir(self, exclues):
        t = time.time()
        bonnes = [v for v in self.voies if v not in exclues and v.panne_jusqua <= t]
        if not bonnes:  # tout est en panne : on retente quand même plutôt que d'arrêter la surveillance
            bonnes = [v for v in self.voies if v not in exclues]
        rapides = [v for v in bonnes if v.genre != "cpu"]
        # le processeur sert déjà à décoder les caméras : il n'analyse que s'il est seul, ou si les puces sont débordées
        if rapides:
            v = min(rapides, key=Voie.attente)
            cpu = [c for c in bonnes if c.genre == "cpu" and c.attente() * 1.5 < v.attente()]
            return cpu[0] if cpu else v
        return min(bonnes, key=Voie.attente) if bonnes else None

    def _une(self, im, conf, iou, classes):
        carre, r, dx, dy = cadrer(im, self.taille)
        exclues, derniere = [], None
        while True:
            with self._verrou:
                v = self._choisir(exclues)
                if v is None:
                    raise derniere or RuntimeError("aucune puce disponible")
                v.en_cours += 1
            try:
                sortie = v.calculer(carre)
                v.pannes, v.panne_jusqua = 0, 0.0
            except Exception as e:  # noqa: BLE001
                derniere = e
                exclues.append(v)
                nouvelle = v.panne_jusqua <= time.time()
                v.pannes += 1
                v.panne_jusqua = time.time() + REPOS_PANNE * min(v.pannes, 12)
                if nouvelle and self.emettre:
                    self.emettre(f"{v.nom} ne répond plus ({erreur_courte(e)}) : l'analyse continue sur une autre puce.",
                                 "erreur")
                continue
            finally:
                with self._verrou:
                    v.en_cours -= 1
            h, w = im.shape[:2]
            return Resultat(*lire_sortie(sortie, conf, iou, classes, r, dx, dy, w, h))

    def predire(self, images, conf, iou, classes):
        classes = None if classes is None else list(classes)
        if len(images) == 1:
            return [self._une(images[0], conf, iou, classes)]
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(min(len(images), 4)) as pool:  # découpage 2×2 : les morceaux en parallèle
            return list(pool.map(lambda im: self._une(im, conf, iou, classes), images))

    def resume(self):
        return " + ".join(f"{court(v.nom)}{' INT8' if v.precision == 'INT8' else ''}" for v in self.voies)


def court(nom):
    import re
    nom = re.sub(r"\((R|TM|iGPU|dGPU)\)|CPU|Processor|with .*|@.*", "", nom, flags=re.I)
    return " ".join(nom.split())


# ---------------------------------------------------------------------------
# Choix des voies : tout est mesuré sur ce PC, puis retenu
# ---------------------------------------------------------------------------
def fichiers_modele(chemin_pt, taille, emettre=None, onnx=False):
    """{précision: fichier} pour un modèle : INT8 livré avec Flux s'il existe, et la conversion habituelle."""
    from .vision import exporter_modele
    base = os.path.splitext(os.path.basename(chemin_pt))[0].lower()
    if onnx:
        return {"FP32": exporter_modele(chemin_pt, "onnx", taille, emettre)}
    f = {}
    int8 = os.path.join(DOSSIER_INT8, f"{base}_{taille}.xml")
    if base in MODELES_INT8 and os.path.isfile(int8) and os.path.isfile(int8[:-4] + ".bin"):
        f["INT8"] = int8
    dossier = exporter_modele(chemin_pt, "openvino", taille, emettre)
    f["FP32"] = next(os.path.join(dossier, x) for x in sorted(os.listdir(dossier)) if x.endswith(".xml"))
    return f


def _signature(liste, base, taille):
    versions = []
    for m in ("openvino", "onnxruntime"):
        try:
            from importlib.metadata import version
            versions.append(version(m))
        except Exception:  # noqa: BLE001
            versions.append("-")
    return "|".join([str(FORMAT_MESURES), nom_processeur(), str(os.cpu_count()), base, str(taille), *versions,
                     *(f"{p['id']}={p['nom']}" for p in liste)])


def _lire_mesures():
    try:
        with open(FICHIER_MESURES, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _garder_mesures(cle, lignes):
    d = _lire_mesures()
    d[cle] = lignes
    try:
        os.makedirs(DOSSIER_MODELES, exist_ok=True)
        tmp = FICHIER_MESURES + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1, ensure_ascii=False)
        os.replace(tmp, FICHIER_MESURES)
    except OSError:
        pass


def dossier_cache(puce_id, precision):
    return os.path.join(DOSSIER_MODELES, "cache_boost", f"{puce_id}_{precision}".replace(".", "_"))


def _mesurer_a_part(puce, fichier, precision, taille, arret=None):
    """Mesure dans un programme séparé : une puce trop lente est arrêtée net, et un pilote qui plante n'emporte pas
    Flux. Renvoie {ms, ips, places}."""
    delai = DELAIS_MESURE.get(puce["genre"], 60.0)
    with tempfile.TemporaryDirectory(prefix="flux_boost_", ignore_cleanup_errors=True) as d:
        sortie = os.path.join(d, "r.json")
        demande = json.dumps({"puce": puce, "fichier": fichier, "precision": precision, "taille": int(taille),
                              "sortie": sortie, "modeles": DOSSIER_MODELES})
        p = subprocess.Popen([sys.executable, "-m", "flux.boost", demande], cwd=RACINE, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        fin = time.time() + delai
        while p.poll() is None:
            stop = arret is not None and arret.is_set()
            if stop or time.time() > fin:
                p.kill()
                p.wait()
                if puce["genre"] != "cpu":  # préparation interrompue : ne pas garder un fichier à moitié écrit
                    import shutil
                    shutil.rmtree(dossier_cache(puce["id"], precision), ignore_errors=True)
                if stop:
                    raise InterruptedError("mesure arrêtée")
                raise TimeoutError(f"trop lente à préparer (plus de {delai:.0f} s)")
            time.sleep(0.05)
        try:
            with open(sortie, encoding="utf-8") as f:
                r = json.load(f)
        except (OSError, ValueError):
            raise RuntimeError(f"le pilote de cette puce a planté (code {p.returncode})") from None
    if r.get("erreur"):
        raise RuntimeError(r["erreur"])
    return r


def _programme_mesure(demande):
    """Partie exécutée dans le programme séparé (python -m flux.boost)."""
    global DOSSIER_MODELES
    d = json.loads(demande)
    DOSSIER_MODELES = d["modeles"]
    try:
        if d["puce"]["moteur"] == "onnx":
            activer_extension_amd()
        v = Voie(d["puce"], d["fichier"], d["precision"], d["taille"])
        ms, ips = v.mesurer()
        r = {"ms": round(ms, 1), "ips": round(ips, 1), "places": v.places}
    except Exception as e:  # noqa: BLE001
        r = {"erreur": erreur_courte(e)}
    with open(d["sortie"], "w", encoding="utf-8") as f:
        json.dump(r, f)
        f.flush()
    os._exit(0)  # sans attendre la fermeture du pilote


def tester(chemin_pt, taille, progres=None, emettre=None, forcer=False, arret=None):
    """Mesure chaque puce avec chaque précision. Renvoie [{puce, precision, ms, ips, erreur}] (gardé sur le disque)."""
    with _VERROU_TEST:
        return _tester(chemin_pt, taille, progres, emettre, forcer, arret)


def _tester(chemin_pt, taille, progres, emettre, forcer, arret):
    if progres:
        progres("recherche des puces")
    liste = puces()
    base = os.path.splitext(os.path.basename(chemin_pt))[0].lower()
    cle = _signature(liste, base, taille)
    if not forcer:
        connues = _lire_mesures().get(cle)
        if connues and all(os.path.isfile(x["fichier"]) for x in connues if x.get("fichier")):
            return connues
    lignes = []
    for p in liste:
        try:
            fichiers = fichiers_modele(chemin_pt, taille, emettre, onnx=p["moteur"] == "onnx")
        except Exception as e:  # noqa: BLE001
            lignes.append({"puce": p, "precision": "-", "ms": 0, "ips": 0, "erreur": erreur_courte(e)})
            continue
        for precision, fichier in fichiers.items():
            if progres:
                progres(f"{court(p['nom'])} · {precision}")
            ligne = {"puce": p, "precision": precision, "fichier": fichier, "ms": 0, "ips": 0}
            try:
                ligne.update(_mesurer_a_part(p, fichier, precision, taille, arret))
            except InterruptedError:
                raise
            except Exception as e:  # noqa: BLE001
                ligne["erreur"] = erreur_courte(e)
                if isinstance(e, TimeoutError):  # l'autre précision serait aussi longue : puce suivante
                    lignes.append(ligne)
                    break
            lignes.append(ligne)
    _garder_mesures(cle, lignes)
    return lignes


def retenir(lignes):
    """Meilleure précision par puce, de la plus rapide à la plus lente. L'INT8 (un peu moins précis) n'est pris que s'il
    fait gagner au moins 15 %. Une puce graphique ou un NPU plus lent que le processeur est inutile : écarté."""
    par_puce = {}
    for x in lignes:
        if x.get("erreur") or not x["ips"]:
            continue
        a = par_puce.get(x["puce"]["id"])
        score = x["ips"] * (1.0 if x["precision"] != "INT8" else 1 / 1.15)
        if a is None or score > a[0]:
            par_puce[x["puce"]["id"]] = (score, x)
    choix = [x for _, x in par_puce.values()]
    cpu = max((x["ips"] for x in choix if x["puce"]["genre"] == "cpu"), default=0)
    choix = [x for x in choix if x["puce"]["genre"] == "cpu" or x["ips"] >= 0.7 * cpu]
    return sorted(choix, key=lambda x: -x["ips"])


class Demande:
    """Boost demandé par une ou plusieurs caméras : préparé en arrière-plan, `pret` est levé quand c'est fini."""

    def __init__(self):
        self.pret = threading.Event()
        self.moteur = self.erreur = None


def demander(chemin_pt, taille, emettre=None):
    """Renvoie tout de suite une Demande, partagée par les caméras qui utilisent ce modèle."""
    cle = (os.path.abspath(chemin_pt), int(taille))
    with _LOCK:
        d = _DEMANDES.get(cle)
        if d is not None and not (d.pret.is_set() and d.moteur is None):  # un échec passé est retenté
            return d
        d = _DEMANDES[cle] = Demande()

    def preparer():
        try:
            d.moteur = _construire(chemin_pt, int(taille), emettre)
        except Exception as e:  # noqa: BLE001
            d.erreur = e
        d.pret.set()
    threading.Thread(target=preparer, daemon=True, name="flux-boost").start()
    return d


def oublier():
    """Après une nouvelle mesure : les prochaines caméras lancées reprennent les choix à jour."""
    with _LOCK:
        for cle in [c for c, d in _DEMANDES.items() if d.pret.is_set()]:
            del _DEMANDES[cle]


def _construire(chemin_pt, taille, emettre):
    if emettre and not _lire_mesures():
        emettre("Boost matériel : mesure des puces de ce PC (une seule fois). Les caméras marchent pendant ce temps.",
                "info")
    voies = []
    for x in retenir(tester(chemin_pt, taille, emettre=emettre)):
        try:
            v = Voie(x["puce"], x["fichier"], x["precision"], taille)
            v.calculer(np.zeros((taille, taille, 3), np.uint8))  # première image, toujours lente, hors des caméras
            v.ms = float(x["ms"])
            voies.append(v)
        except Exception as e:  # noqa: BLE001
            if emettre:
                emettre(f"{court(x['puce']['nom'])} écartée du boost : {erreur_courte(e)}", "erreur")
    if not voies:
        raise RuntimeError("aucune puce ne sait lancer ce modèle avec le boost")
    cv2.setNumThreads(1)  # un fil par caméra : un tiers de calcul en moins pour les images et les vidéos
    return MoteurBoost(voies, emettre)


def cameras_estimees(lignes, analyses_par_s=6.0):
    """Nombre de caméras tenables à 6 analyses par seconde chacune (40 % de marge), puces retenues additionnées."""
    choix = retenir(lignes)
    accel = [x["ips"] for x in choix if x["puce"]["genre"] != "cpu"]
    total = sum(accel) if accel else sum(x["ips"] for x in choix)
    return int(total * 0.6 / analyses_par_s)


if __name__ == "__main__":
    _programme_mesure(sys.argv[1])
