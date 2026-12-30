"""Décodage des caméras par la puce graphique (Réglages › Système › Décodage des caméras). Désactivé par défaut.

Ordre des essais : OpenCV (D3D11 sous Windows, toutes marques), puis ffmpeg (VAAPI sous Linux : Intel et AMD ; CUDA :
NVIDIA). Chaque essai doit rendre une vraie image : au moindre doute, on revient au décodage habituel par le processeur.
"""
import glob
import os
import shutil
import subprocess
import threading

import cv2
import numpy as np

_ETAT = {"methode": None, "echecs": set()}  # méthodes déjà ratées sur ce PC : plus réessayées jusqu'au redémarrage
_LOCK = threading.Lock()
_VERROU_ESSAI = threading.Lock()


def _ffmpegs():
    """Linux : le ffmpeg du système d'abord (relié aux pilotes installés), puis celui livré avec Flux."""
    from .clips import executable_ffmpeg
    vus = []
    for exe in (shutil.which("ffmpeg"), executable_ffmpeg()):
        if exe and exe not in vus:
            vus.append(exe)
    return vus


class LecteurFFmpeg:
    """Remplace cv2.VideoCapture : ffmpeg décode (sur la puce graphique) et rend les images par un tube."""

    def __init__(self, exe, src, largeur, hauteur, fps, options_entree, materiel):
        self.w, self.h, self.fps = largeur, hauteur, fps
        self._octets = largeur * hauteur * 3 // 2
        filtre = "hwdownload,format=nv12" if materiel else "format=nv12"
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", *materiel, *options_entree, "-i", src, "-an", "-sn",
               "-vf", filtre, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "nv12", "-"]
        self._p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                   bufsize=0, **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        try:  # Linux : tube de 1 Mo, seize fois moins d'allers-retours
            import fcntl
            fcntl.fcntl(self._p.stdout.fileno(), 1031, 1 << 20)  # F_SETPIPE_SZ
        except (ImportError, OSError):
            pass
        self._tampon = bytearray(self._octets)
        self._vue = memoryview(self._tampon)

    def read(self):
        lu = 0
        while lu < self._octets:
            try:
                n = self._p.stdout.readinto(self._vue[lu:])
            except (OSError, ValueError):
                return False, None
            if not n:
                return False, None
            lu += n
        nv12 = np.frombuffer(self._tampon, np.uint8).reshape(self.h * 3 // 2, self.w)
        return True, cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)

    def isOpened(self):
        return self._p.poll() is None

    def get(self, propriete):
        return {cv2.CAP_PROP_FPS: self.fps, cv2.CAP_PROP_FRAME_WIDTH: self.w,
                cv2.CAP_PROP_FRAME_HEIGHT: self.h}.get(propriete, 0.0)

    def release(self):
        try:
            self._p.kill()
            self._p.wait(timeout=3)
            self._p.stdout.close()
        except (OSError, subprocess.TimeoutExpired):
            pass


def _materiels():
    """[(nom, options)] des accélérations ffmpeg à essayer sur ce PC."""
    liste = []
    if os.name != "nt":
        for noeud in sorted(glob.glob("/dev/dri/renderD*")):
            liste.append((f"vaapi {os.path.basename(noeud)}",
                          ["-hwaccel", "vaapi", "-hwaccel_device", noeud, "-hwaccel_output_format", "vaapi"]))
        if os.path.exists("/proc/driver/nvidia/version"):
            liste.append(("cuda", ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]))
    return liste


def _lire_avec_delai(cap, delai=15.0):
    """Première image, sans jamais bloquer la caméra plus de `delai` secondes."""
    r = [(False, None)]

    def lire():
        r[0] = cap.read()
    t = threading.Thread(target=lire, daemon=True)
    t.start()
    t.join(delai)
    if t.is_alive():
        cap.release()
        return False, None
    return r[0]


def ouvrir(src, normal):
    """Ouvre `src` avec OpenCV, décodé par la puce graphique quand OpenCV sait le faire (Windows), sinon par le
    processeur. `normal` : fonction(parametres) -> cv2.VideoCapture. Ne fait rien de plus long qu'une ouverture simple."""
    if "opencv" in _ETAT["echecs"]:
        return normal([])
    cap = normal([cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_ANY])
    if not cap.isOpened():
        cap.release()
        return normal([])
    if int(cap.get(cv2.CAP_PROP_HW_ACCELERATION)) > 0:
        _ETAT["methode"] = "puce graphique"
    else:  # caméra joignable, mais OpenCV décode par le processeur
        _ETAT["echecs"].add("opencv")
    return cap


def rater(cle):
    with _LOCK:
        _ETAT["echecs"].add(cle)


def remplacant(src, cap, options="", schema=""):
    """Fonction à lancer en arrière-plan pendant que `cap` affiche déjà la caméra : elle essaie ffmpeg sur la puce
    graphique et renvoie un lecteur qui a rendu une vraie image, ou None. None tout de suite s'il n'y a rien à essayer."""
    if not isinstance(cap, cv2.VideoCapture) or not cap.isOpened() or "opencv" not in _ETAT["echecs"]:
        return None
    essais = [(nom, exe, materiel) for nom, materiel in _materiels() for exe in _ffmpegs()
              if (nom, exe) not in _ETAT["echecs"]]
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not essais or w < 2 or h < 2 or w % 2 or h % 2:
        return None
    entree = []
    if schema in ("rtsp", "rtsps") and "rtsp_transport;tcp" in options:
        entree += ["-rtsp_transport", "tcp"]
    if "nobuffer" in options:
        entree += ["-fflags", "nobuffer", "-flags", "low_delay"]

    def essayer():
        for nom, exe, materiel in essais:
            with _VERROU_ESSAI:  # une caméra à la fois : ce qui rate pour l'une n'est pas refait par les autres
                if (nom, exe) in _ETAT["echecs"]:
                    continue
                lecteur = LecteurFFmpeg(exe, src, w, h, fps, entree, materiel)
                lecteur.cle = (nom, exe)
                ok, _ = _lire_avec_delai(lecteur, 10.0)
                if ok:
                    _ETAT["methode"] = nom
                    return lecteur
                lecteur.release()
                rater((nom, exe))
        return None
    return essayer
