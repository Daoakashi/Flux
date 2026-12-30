"""Sources vidéo de Flux : caméras (webcam, RTSP, ONVIF, fichiers, liens web) et envoi de mails."""

import os
import queue
import re
import shutil
import smtplib
import socket
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import urlparse

import cv2
import numpy as np

from .ameliorer import SITE, STATS, famille_erreur
from .vision import NOMS_VEHICULES, Pipeline, sans_accents

EXTENSIONS_MEDIA = (".mp4", ".mkv", ".avi", ".mov", ".webm", ".m3u8", ".ts", ".flv", ".mjpg", ".mjpeg", ".m4v",
                    ".mpd", ".wmv")
PREFIXE_MAIL_OK = "Mail envoyé"


def slug(texte):
    return "".join(c if c.isalnum() else "_" for c in texte)


# ---------------------------------------------------------------------------
# Liens web (YouTube, Instagram, ...) via yt-dlp
# ---------------------------------------------------------------------------
def est_lien_web(source):
    """Vrai pour une page web (YouTube, Instagram...) qu'il faut résoudre ; faux pour un flux direct."""
    s = source.strip().lower()
    if not s.startswith(("http://", "https://")):
        return False
    chemin = urlparse(s).path
    return not chemin.endswith(EXTENSIONS_MEDIA) and "/video.cgi" not in chemin and "mjpg" not in chemin


def options_ytdlp(cfg, telechargement=False, dossier=None, progression=None, analyse=False):
    qualite = cfg.get("lecteur.qualite")
    h = "" if qualite == "max" else f"[height<=?{qualite}]"
    video = "[vcodec!=?none][vcodec!=?images][ext!=?mhtml]"  # « ? » : accepte un codec inconnu  # jamais les planches d'aperçu (storyboards)
    if analyse:  # caméra : l'analyse n'a besoin que de l'image, le son est inutile
        fmt = f"bv*{h}{video}/bv*{video}/b{video}/b"
    elif telechargement and shutil.which("ffmpeg"):
        fmt = f"bv*{h}+ba/b{h}/b"  # meilleure image + meilleur son, fusionnés par ffmpeg
    elif telechargement:
        fmt = f"b{h}{video}[acodec!=?none]/b{video}[acodec!=?none]/b"  # sans ffmpeg : fichier unique
    else:  # une seule URL avec image ET son si possible ; sinon l'image seule (lecture sans son)
        fmt = f"b{h}{video}[acodec!=?none]/b{video}[acodec!=?none]/bv*{h}{video}/bv*{video}/b"
    o = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "format": fmt, "socket_timeout": 20}
    navigateur = cfg.get("lecteur.cookies")
    if navigateur and navigateur != "aucun":
        o["cookiesfrombrowser"] = (navigateur,)
    if telechargement:
        o["outtmpl"] = os.path.join(dossier, "%(title).80s [%(id)s].%(ext)s")
        if shutil.which("ffmpeg"):
            o["merge_output_format"] = "mp4"
        if progression:
            o["progress_hooks"] = [progression]
    return o


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def conseil_youtube(msg):
    """YouTube exige désormais un moteur JavaScript (Deno) et les composants yt-dlp-ejs."""
    m = msg.lower()
    if any(x in m for x in ("format is not available", "javascript runtime", "js runtime", "sign in to confirm",
                            "challenge", "n challenge", "only images are available")):
        manque = [] if shutil.which("deno") else ["Deno (relancez " + ("installer.bat" if os.name == "nt" else "installer.sh") + ")"]
        manque.append('yt-dlp à jour avec ses composants : pip install -U "yt-dlp[default]"')
        return " — YouTube a besoin de : " + " ; ".join(manque) + "."
    return ""


def resoudre_lien(url, cfg, telecharger_dans=None, progression=None, analyse=False):
    """Retourne {titre, url, direct, duree, fichier, extracteur}. Lève une exception claire en cas d'échec."""
    try:
        import yt_dlp
    except ImportError as e:
        raise RuntimeError("Le module yt-dlp n'est pas installé (pip install yt-dlp).") from e
    telecharger = telecharger_dans is not None
    with yt_dlp.YoutubeDL(options_ytdlp(cfg, telecharger, telecharger_dans, progression, analyse)) as y:
        try:
            info = y.extract_info(url, download=False)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = next(e for e in info["entries"] if e)
            en_direct = bool(info.get("is_live")) or info.get("live_status") == "is_live" or (
                not info.get("duration") and "m3u8" in str(info.get("protocol", "")))  # HLS sans durée = direct
            if info.get("live_status") == "is_upcoming":
                raise RuntimeError("Ce direct n'a pas encore commencé. Réessayez à l'heure prévue.")
            if telecharger and not en_direct:  # un direct ne se télécharge pas : il ne finirait jamais
                info = y.process_ie_result(info, download=True)
            else:
                telecharger = False
        except yt_dlp.utils.DownloadError as e:
            msg = ANSI.sub("", str(e)).replace("ERROR: ", "").strip()
            if any(x in msg.lower() for x in ("will begin", "premieres in", "is upcoming", "live event will")):
                raise RuntimeError("Ce direct n'a pas encore commencé. Réessayez à l'heure prévue.") from e
            if "youtu" in url.lower():
                msg += conseil_youtube(msg)
            if "login" in msg.lower() or "cookies" in msg.lower() or "instagram" in url.lower():
                msg += " — Pour Instagram et les vidéos privées, choisissez votre navigateur dans " \
                       "Réglages › Lecteur vidéo › Cookies du navigateur."
            raise RuntimeError(msg) from e
        fichier = None
        if telecharger:
            fichier = info.get("requested_downloads", [{}])[0].get("filepath") or y.prepare_filename(info)
        flux = info.get("url")
        if not flux and info.get("requested_formats"):
            flux = info["requested_formats"][0].get("url")
        sans_son = (info.get("acodec") == "none" or (info.get("requested_formats") and len(info["requested_formats"]) == 1
                    and info["requested_formats"][0].get("acodec") == "none"))
        return {"titre": info.get("title") or url, "sans_son": bool(sans_son and not telecharger), "url": fichier or flux, "direct": en_direct,
                "duree": info.get("duration"), "fichier": fichier, "extracteur": info.get("extractor_key", "")}


# ---------------------------------------------------------------------------
# Mails (dans un fil dédié : l'interface ne se fige jamais)
# ---------------------------------------------------------------------------
class Mailer(threading.Thread):
    def __init__(self, cfg, log):
        super().__init__(daemon=True)
        self.file = queue.Queue()
        self.cfg = cfg
        self.log = log  # log(texte, niveau)
        from .reprise import FileReprise
        self.reprise = FileReprise("mails", self._refaire, log)
        if self.reprise.en_attente():
            self.reprise.start()

    def _refaire(self, _voie, d):
        from .reprise import ErreurDefinitive
        if not self.cfg.get("mail.actif"):
            raise ErreurDefinitive("mails désactivés")
        try:
            self._envoi(d["sujet"], d["corps"], d["pieces"])
        except Exception as e:  # noqa: BLE001
            if not self._temporaire(e):
                raise ErreurDefinitive(str(e)) from None
            raise

    @staticmethod
    def _temporaire(e):
        """Coupure du réseau ou serveur occupé (à refaire), et non mot de passe ou adresse refusés."""
        if isinstance(e, smtplib.SMTPResponseException):
            return 400 <= e.smtp_code < 500
        if isinstance(e, (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError, ssl.SSLCertVerificationError)):
            return False
        return isinstance(e, OSError)

    def envoyer(self, sujet, corps, pieces=None, au_succes=None, destinataire=None, garder=False):
        """destinataire : adresse précise (codes FluxLite) ; par défaut le destinataire des alertes.
        garder : une alerte qui ne part pas (Internet coupé) est renvoyée plus tard."""
        self.file.put((sujet, corps, pieces or [], au_succes, destinataire, garder))

    def pret(self):
        """Mails réglés (serveur SMTP) : FluxLite peut envoyer des codes."""
        m = self.cfg.section("mail")
        return bool(m.get("serveur"))

    def run(self):
        while True:
            sujet, corps, pieces, au_succes, destinataire, garder = self.file.get()
            try:
                self._envoi(sujet, corps, pieces, destinataire)
            except Exception as e:  # noqa: BLE001
                garde = garder and self._temporaire(e) and self.reprise.ajouter(
                    "mail", {"sujet": sujet, "corps": corps, "pieces": [list(p) for p in pieces]})
                self.log(f"Échec d'envoi du mail : {e}"
                         + (". L'alerte partira dès que la connexion revient." if garde else ""), "erreur")
                continue
            if au_succes:
                au_succes()
            self.log(f"{PREFIXE_MAIL_OK} : {sujet}", "ok")

    def _envoi(self, sujet, corps, pieces, destinataire=None):
        m = self.cfg.section("mail")
        if not m["serveur"] or not (destinataire or m["destinataire"]):
            raise ValueError("paramètres mail incomplets (serveur ou destinataire)")
        msg = EmailMessage()
        msg["Subject"] = sujet
        msg["From"] = m["expediteur"] or m["utilisateur"]
        msg["To"] = destinataire or m["destinataire"]
        msg.set_content(corps)
        for nom, octets in pieces:
            if nom.lower().endswith(".mp4"):
                msg.add_attachment(octets, maintype="video", subtype="mp4", filename=nom)
            else:
                msg.add_attachment(octets, maintype="image", subtype="jpeg", filename=nom)
        contexte = ssl.create_default_context()
        if m["securite"] == "SSL":
            with smtplib.SMTP_SSL(m["serveur"], int(m["port"]), timeout=30, context=contexte) as s:
                self._login_envoi(s, m, msg)
        else:
            with smtplib.SMTP(m["serveur"], int(m["port"]), timeout=30) as s:
                if m["securite"] == "STARTTLS":
                    s.starttls(context=contexte)
                self._login_envoi(s, m, msg)

    @staticmethod
    def _login_envoi(s, m, msg):
        if m["utilisateur"]:
            s.login(m["utilisateur"], m["mot_de_passe"])
        s.send_message(msg)


# ---------------------------------------------------------------------------
# Dessin des détections sur les photos (alertes, enregistrements)
# ---------------------------------------------------------------------------
COULEURS_PHOTO = {"personne": (255, 170, 47), "visage": (250, 139, 167), "vehicule": (244, 114, 182),
                  "plaque": (36, 165, 245), "zone": (36, 165, 245)}


def dessiner(img, ann):
    h, w = img.shape[:2]
    zones = ann.get("zones") or ([{"nom": "", "rect": ann["zone"]}] if ann.get("zone") else [])
    for z in zones:
        x1, y1, x2, y2 = z["rect"]
        if z.get("points"):  # forme libre (lasso, carré déformé)
            pts = np.array([[int(x * w), int(y * h)] for x, y in z["points"]], np.int32)
            cv2.polylines(img, [pts], True, COULEURS_PHOTO["zone"], 2, cv2.LINE_AA)
            xt, yt = min(((int(x * w), int(y * h)) for x, y in z["points"]), key=lambda p: (p[1], p[0]))
        else:
            cv2.rectangle(img, (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h)), COULEURS_PHOTO["zone"], 2)
            xt, yt = int(x1 * w), int(y1 * h)
        if z.get("nom") and len(zones) > 1:
            cv2.putText(img, sans_accents(z["nom"]), (xt + 4, yt + 18), cv2.FONT_HERSHEY_SIMPLEX,
                        0.55, COULEURS_PHOTO["zone"], 2)

    def cadre(box, c, texte):
        x1, y1, x2, y2 = (int(v) for v in box[:4])
        cv2.rectangle(img, (x1, y1), (x2, y2), c, 2)
        if texte:
            cv2.putText(img, sans_accents(texte), (x1, max(15, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, c, 2)

    noms = {p["id"]: p["personne"][1] for p in ann.get("pistes", []) if p.get("personne")}
    pistes = ann.get("pistes", [])
    for p in ann.get("personnes", []):
        nom = next((noms.get(t["id"]) for t in pistes if list(t["box"]) == list(p[:4])), None)
        cadre(p, COULEURS_PHOTO["personne"], nom or f"personne {p[4]:.0%}")
    for v in ann.get("vehicules", []):
        cadre(v, COULEURS_PHOTO["vehicule"], NOMS_VEHICULES.get(v[5], "vehicule").lower())
    for pl in ann.get("plaques", []):
        cadre(pl, COULEURS_PHOTO["plaque"], pl[4] or "plaque")
    for f in ann.get("visages", []):
        t = f["personne"][1] if f.get("personne") else ""
        if f.get("expression"):
            t = f"{t} {f['expression'].lower()}".strip()
        cadre(f["box"], COULEURS_PHOTO["visage"], t or "visage")
    return img


# ---------------------------------------------------------------------------
# Lecture continue des sources en direct
# ---------------------------------------------------------------------------
SCHEMAS_DIRECTS = ("rtsp", "rtsps", "rtmp", "rtmps", "udp", "rtp", "srt")
DELAI_OUVERTURE_MS = 10000  # une caméra muette est abandonnée après 10 s (30 s d'origine), puis réessayée


class _OptionsPartagees:
    """Les options FFmpeg d'OpenCV passent par une variable d'environnement commune à tout le programme. Les caméras
    qui veulent les mêmes options s'ouvrent en même temps ; seules des options différentes attendent leur tour."""

    NOM = "OPENCV_FFMPEG_CAPTURE_OPTIONS"

    def __init__(self):
        self._cond = threading.Condition()
        self._n, self._valeur, self._ancien = 0, None, None

    def prendre(self, valeur):
        with self._cond:
            while self._n and self._valeur != valeur:
                self._cond.wait()
            if not self._n:
                self._ancien, self._valeur = os.environ.get(self.NOM), valeur
                self._poser(valeur)
            self._n += 1

    def rendre(self):
        with self._cond:
            self._n -= 1
            if not self._n:
                self._poser(self._ancien)
                self._cond.notify_all()

    def _poser(self, valeur):
        if valeur:
            os.environ[self.NOM] = valeur
        else:
            os.environ.pop(self.NOM, None)


_OPTIONS_FFMPEG = _OptionsPartagees()


def options_ffmpeg(cfg, schema):
    """Options FFmpeg d'OpenCV : RTSP en TCP et mode faible latence (pas de mémoire tampon réseau)."""
    o = []
    if schema in ("rtsp", "rtsps") and cfg.get("systeme.tcp_rtsp"):
        o.append("rtsp_transport;tcp")
    if cfg.get("systeme.faible_latence") and schema in SCHEMAS_DIRECTS:
        o += ["fflags;nobuffer", "flags;low_delay"]
    return "|".join(o)


def camera_repond(src, connexion=4.0, reponse=8.0):
    """Petite question à la caméra avant de l'ouvrir. OpenCV ouvre les caméras une par une : une caméra muette y
    bloquerait toutes les autres jusqu'à 30 s. Ici, chaque caméra attend dans son propre fil."""
    u = urlparse(src)
    ports = {"rtsp": 554, "rtsps": 322, "http": 80, "https": 443}
    if u.scheme.lower() not in ports or not u.hostname:
        return True  # autre protocole (udp, srt…) : rien à demander
    try:
        with socket.create_connection((u.hostname, u.port or ports[u.scheme.lower()]), timeout=connexion) as s:
            if u.scheme.lower() == "rtsp":
                s.settimeout(reponse)
                adresse = f"rtsp://{u.netloc.rsplit('@', 1)[-1]}{u.path}"  # jamais le mot de passe
                s.sendall(f"OPTIONS {adresse} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: Flux\r\n\r\n".encode("utf-8"))
                s.recv(64)
        return True
    except ConnectionResetError:
        return True  # elle a répondu, à sa façon : OpenCV tranchera
    except (OSError, ValueError):
        return False


def ouvrir_capture(src, cfg):
    """cv2.VideoCapture avec les bonnes options. Webcams : pilote par défaut de Windows (comme avant 0.3.2),
    DirectShow seulement en repli ou si choisi dans les réglages (certaines webcams y donnent une image brouillée)."""
    if src.isdigit():
        index = int(src)
        choix = cfg.get("systeme.webcam")
        if os.name == "nt":
            ordre = {"dshow": [cv2.CAP_DSHOW], "msmf": [cv2.CAP_MSMF]}.get(choix, [cv2.CAP_ANY, cv2.CAP_DSHOW])
        else:
            ordre = [cv2.CAP_ANY]
        cap = None
        for api in ordre:
            cap = cv2.VideoCapture(index, api)
            if cap.isOpened():
                break
        return cap  # pas de réglage de mémoire tampon : LectureContinue jette déjà les images en retard
    if "://" not in src:
        return cv2.VideoCapture(src)
    schema = src.split("://", 1)[0].lower()
    # Caméra web (http) : certaines n'acceptent qu'une connexion, la question n'est posée qu'après un premier échec
    if (schema in ("rtsp", "rtsps") or src in _MUETTES) and not camera_repond(src):
        return cv2.VideoCapture()  # fermée : l'appelant réessaiera
    cap = _ouvrir_reseau(src, cfg, schema)
    (_MUETTES.discard if cap.isOpened() else _MUETTES.add)(src)
    return cap


_MUETTES = set()  # adresses qui n'ont pas répondu au dernier essai


def _ouvrir_reseau(src, cfg, schema):
    delais = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, DELAI_OUVERTURE_MS] if schema in SCHEMAS_DIRECTS else []
    _OPTIONS_FFMPEG.prendre(options_ffmpeg(cfg, schema) or "")
    try:
        if cfg.get("systeme.decodage") == "auto":
            from . import decodage
            return decodage.ouvrir(src, lambda p: cv2.VideoCapture(src, cv2.CAP_FFMPEG, delais + p))
        return cv2.VideoCapture(src, cv2.CAP_FFMPEG, delais)
    finally:
        _OPTIONS_FFMPEG.rendre()


class LectureContinue:
    """Lit une source en direct sans arrêt dans un fil dédié et ne garde que l'image la plus récente.

    Sans cela, quand l'analyse est plus lente que la caméra, les images s'empilent dans la mémoire tampon
    et l'affichage prend de plus en plus de retard sur le direct (RTSP, YouTube en direct, webcam)."""

    def __init__(self, cap, delai_coupure=12.0, rappel=None, remplacant=None):
        self.cap = cap
        self._remplacant = None  # lecteur par la puce graphique, prêt à prendre le relais
        self._t_relais = 0.0
        self.delai_coupure = delai_coupure
        self.rappel = rappel  # rappel(image, heure) à chaque image reçue : affichage immédiat, sans attendre l'analyse
        self.heure = 0.0
        self._cond = threading.Condition()
        self._image = None
        self._n = 0
        self._lu = 0
        self.ignorees = 0
        self.fin = False
        self._fil = threading.Thread(target=self._boucle, daemon=True, name="flux-lecture")
        self._fil.start()
        if remplacant is not None:
            threading.Thread(target=self._chercher_relais, args=(remplacant,), daemon=True,
                             name="flux-decodage").start()

    def _chercher_relais(self, remplacant):
        try:
            lecteur = remplacant()
        except Exception:  # noqa: BLE001  — le processeur continue de décoder
            return
        if lecteur is None:
            return
        with self._cond:
            if not self.fin:
                self._remplacant = lecteur
                return
        lecteur.release()  # caméra arrêtée entre-temps

    def _prendre_relais(self):
        with self._cond:
            nouveau, self._remplacant = self._remplacant, None
            if nouveau is None:
                return
            ancien, self.cap = self.cap, nouveau
            self._t_relais = time.time()
        ancien.release()

    def _boucle(self):
        echecs = 0
        while not self.fin:
            if self._remplacant is not None:
                self._prendre_relais()
            ok, image = self.cap.read()
            if ok and self.rappel is not None:
                try:
                    self.rappel(image, time.time())
                except Exception:  # noqa: BLE001
                    pass
            with self._cond:
                if ok:
                    echecs = 0
                    self.heure = time.time()
                    if self._n > self._lu:
                        self.ignorees += 1  # l'image précédente n'a pas été analysée : on la remplace
                    self._image = image
                    self._n += 1
                else:
                    echecs += 1
                    if echecs == 25 and self._t_relais and time.time() - self._t_relais < 60:
                        from . import decodage  # la puce graphique a lâché aussitôt : processeur à la reconnexion
                        decodage.rater(self.cap.cle)
                    if echecs >= 25:  # flux coupé
                        self.fin = True
                self._cond.notify_all()
            if not ok:
                time.sleep(0.05)

    def read(self):
        limite = time.time() + self.delai_coupure
        with self._cond:
            while self._n == self._lu and not self.fin:
                reste = limite - time.time()
                if reste <= 0:
                    return False, None
                self._cond.wait(reste)
            if self._n == self._lu:
                return False, None
            self._lu = self._n
            return True, self._image

    def isOpened(self):
        return self.cap.isOpened()

    def get(self, propriete):
        return self.cap.get(propriete)

    def release(self):
        with self._cond:
            self.fin = True
            reserve, self._remplacant = self._remplacant, None
        if reserve is not None:
            reserve.release()
        if not isinstance(self.cap, cv2.VideoCapture):  # décodage par ffmpeg : l'arrêter débloque la lecture
            self.cap.release()
            self._fil.join(timeout=3)
            return
        self._fil.join(timeout=3)
        if self._fil.is_alive():  # lecture bloquée par le réseau : la fermer maintenant ferait planter OpenCV
            threading.Thread(target=lambda: (self._fil.join(), self.cap.release()), daemon=True,
                             name="flux-fermeture").start()
        else:
            self.cap.release()


DUREE_MORCEAU = 300  # secondes par fichier d'enregistrement manuel


# ---------------------------------------------------------------------------
# Fil de capture et d'analyse d'une caméra
# ---------------------------------------------------------------------------
class Detecteur(threading.Thread):
    """Lit une source, l'analyse et publie la dernière image + ses détections pour l'interface."""

    def __init__(self, nom, source, options, cfg, base, file_evenements):
        super().__init__(daemon=True, name=f"flux-{nom}")
        self.nom, self.source, self.o, self.cfg, self.base = nom, source, options, cfg, base
        self.evenements = file_evenements
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.derniere_image = None
        self.annotations = None
        self.fps = 0.0
        self.statut = "Préparation…"
        self.charge = True
        self.writer = None
        self.titre_source = None
        self._en_attente = []
        self.heure_image = 0.0  # heure de réception de l'image affichée (mesure du délai d'affichage)
        self.fps_analyse = 0.0
        self._image_amelioree = False  # l'analyse fournit l'image éclaircie à afficher (basse lumière)
        from .basse_lumiere import AmelioreurAffichage
        self._ecran_nuit = AmelioreurAffichage()  # éclaircit chaque image affichée (rapide, pleine résolution)
        self._t_directe = 0.0
        self.resolution = None  # (largeur, hauteur) du flux, affichée dans l'interface
        self.veille = False     # analyse en pause : image vide et immobile
        self.detection_coupee = False  # détection désactivée (globalement ou pour cette caméra)
        self._ref_mouvement = None
        self._t_analyse = 0.0
        self._t_debut_analyse = 0.0
        self._echecs_analyse = 0
        self.relecture = False       # Lecteur vidéo : rien n'est enregistré ni envoyé (voir Analyseur)
        self._perdue_depuis = None   # caméra réseau sans image depuis cet instant
        self._perte_signalee = False
        self._essai_enreg = 0.0      # prochain essai d'enregistrement après un dossier inaccessible
        self._t_enreg = 0.0
        self._n_enreg = 0
        self.pipeline = Pipeline(nom, cfg, options, self._recevoir, base)
        from .clips import EnregistreurClips
        self.clips = EnregistreurClips(nom, cfg, self._clip_fini)
        from .frequentation import Collecteur
        self.frequentation = Collecteur(nom, base, cfg)  # carte de chaleur et statistiques (anonymes)

    def _clip_fini(self, info):
        """Appelée depuis le fil d'encodage quand une vidéo est prête."""
        heure = datetime.now().strftime("%H:%M:%S")
        if "erreur" in info:
            self.evenements.put({"heure": heure, "source": self.nom, "texte": f"Vidéo non enregistrée : {info['erreur']}",
                                 "niveau": "erreur", "chemin": None, "jpeg": None, "personne_id": None})
            return
        nom = os.path.basename(info["chemin"])
        poids = f"{info['taille'] / 1e6:.1f} Mo" if info["taille"] >= 1e6 else f"{info['taille'] / 1e3:.0f} Ko"
        avant = f", dont {info['avant']:.0f} s avant la détection" if info.get("avant", 0) >= 0.5 else ""
        texte = f"Vidéo enregistrée ({info['duree']:.0f} s{avant}, {poids}) : {nom}"
        if self.base is not None and self.cfg.get("base.actions"):
            try:
                self.base.ajouter_action(self.nom, "video", f"{info['texte']} — {nom}")
            except Exception:  # noqa: BLE001
                pass
        self.evenements.put({"heure": heure, "source": self.nom, "texte": texte, "niveau": "video", "chemin": None,
                             "jpeg": None, "personne_id": None, "prioritaire": info["prioritaire"], "video": info})

    def _declencher_clip(self, niveau, texte, extra):
        choix = self.cfg.get("clips.declencheur")
        prioritaire = bool(extra.get("prioritaire"))
        if niveau == "alerte" and (choix in ("alertes", "passages") or prioritaire):
            self.clips.declencher("alerte", texte, prioritaire)
        elif choix == "passages" and niveau == "action" and extra.get("type_action") == "apparition":
            self.clips.declencher("passage", texte)

    def _nuit_a_l_ecran(self):
        """« Afficher l'image améliorée » : seulement quand l'analyse a jugé l'image sombre."""
        return (bool(self.cfg.get("basse_lumiere.afficher")) and self.pipeline.basse_lumiere_active
                and self.detection_active())

    def _pour_ecran(self, image):
        if self._nuit_a_l_ecran():
            try:
                image = self._ecran_nuit.appliquer(image, float(self.cfg.get("basse_lumiere.contraste")))
            except Exception:  # noqa: BLE001  — l'affichage ne doit jamais s'arrêter
                pass
        from .confidentialite import actif_ecran, proteger
        if actif_ecran(self.cfg):  # têtes floutées aussi à l'écran et dans FluxLite
            image = proteger(image, self.annotations, self.cfg, detecter=False, marge=0.45)
        return image

    def _image_directe(self, image, heure):
        """Appelée par le fil de lecture pour chaque image d'un direct : affichage immédiat, même de nuit
        (l'image est éclaircie ici, en quelques ms, au lieu d'attendre l'analyse)."""
        if self.stop_event.is_set():
            return
        image = self._pour_ecran(image)
        with self.lock:
            self.derniere_image = image
            self.heure_image = heure
            self.resolution = (image.shape[1], image.shape[0])
            if self._t_directe:
                fps = 1.0 / max(heure - self._t_directe, 1e-6)
                self.fps = 0.9 * self.fps + 0.1 * fps if self.fps else fps
            self._t_directe = heure
            ann = self.annotations
        self.clips.ajouter(image, heure, ann)

    # --- événements venant du pipeline -------------------------------------------
    def _recevoir(self, texte, niveau, image=None, **extra):
        self._en_attente.append((texte, niveau, image, extra))

    def _publier(self, texte, niveau="info", image=None, ann=None, **extra):
        if self.relecture:
            # Vidéo revue dans le Lecteur : simple ligne dans « Événements en direct ». Ni photo, ni clip, ni base, ni
            # alerte vers les téléphones, les mails, la centrale ou les plugins (fenetre._cycle).
            self.evenements.put({"heure": datetime.now().strftime("%H:%M:%S"), "source": self.nom, "texte": texte,
                                 "niveau": "info" if niveau in ("alerte", "action") else niveau, "chemin": None,
                                 "jpeg": None, "personne_id": None, "relecture": True})
            return
        chemin = octets = None
        if image is not None:  # confidentialité : têtes floutées avant tout enregistrement ou envoi
            from .confidentialite import proteger
            image = proteger(image, ann, self.cfg)
        if image is not None and niveau == "alerte":
            photo = dessiner(image.copy(), ann) if ann else image
            ok, buf = cv2.imencode(".jpg", photo, [cv2.IMWRITE_JPEG_QUALITY, 85])
            octets = buf.tobytes() if ok else None
            if octets and self.cfg.get("alertes.photo"):
                try:
                    dossier = self.cfg.dossier_sortie()
                    os.makedirs(dossier, exist_ok=True)
                    chemin = os.path.join(dossier, datetime.now().strftime("alerte_%Y%m%d_%H%M%S_%f_")
                                          + slug(self.nom) + ".jpg")
                    with open(chemin, "wb") as f:
                        f.write(octets)
                except OSError:
                    chemin = None
        try:
            if extra.get("type_action") != "camera_perdue":  # aucune image à enregistrer
                self._declencher_clip(niveau, texte, extra)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._enregistrer_base(texte, niveau, image, extra)
        except Exception as e:  # noqa: BLE001  — la base ne doit jamais arrêter une caméra
            if str(e) != getattr(self, "_erreur_base", None):
                self._erreur_base = str(e)
                self.evenements.put({"heure": datetime.now().strftime("%H:%M:%S"), "source": self.nom,
                                     "texte": f"Base de données : {e} (la caméra continue)", "niveau": "erreur",
                                     "chemin": None, "jpeg": None, "personne_id": None})
        self.evenements.put({"heure": datetime.now().strftime("%H:%M:%S"), "source": self.nom, "texte": texte,
                             "niveau": niveau, "chemin": chemin, "jpeg": octets,
                             "personne_id": extra.get("personne_id"), "prioritaire": bool(extra.get("prioritaire")),
                             "type_action": extra.get("type_action"), "detail": extra.get("detail", texte),
                             "ivs": extra.get("ivs"), "alarme": bool(extra.get("alarme")), "tele": extra.get("tele")})


    def _enregistrer_base(self, texte, niveau, image, extra):
        if self.base is not None and extra.get("enregistrer") and niveau == "action":
            self.base.ajouter_action(self.nom, extra.get("type_action", "info"), extra.get("detail", texte),
                                     extra.get("personne_id"), extra.get("piste"),
                                     image if self.cfg.get("base.miniatures") else None)
        if self.base is not None and niveau == "alerte" and self.cfg.get("base.actions"):
            self.base.ajouter_action(self.nom, extra.get("type_action") if extra.get("type_action") in ("liste_noire", "ivs")
                                     else "alerte",
                                     texte, extra.get("personne_id"), None,
                                     image if self.cfg.get("base.miniatures") else None)
        if self.base is not None and extra.get("type_action") == "plaque" and self.cfg.get("base.actions"):
            self.base.ajouter_action(self.nom, "plaque", extra.get("detail", texte), None, None,
                                     image if self.cfg.get("base.miniatures") else None)

    def _vider_attente(self, frame=None, ann=None):
        attente, self._en_attente = self._en_attente, []
        for texte, niveau, image, extra in attente:
            self._publier(texte, niveau, image, ann, **extra)

    # --- ouverture de la source --------------------------------------------------------
    def _ouvrir(self):
        src = self.source.strip()
        if src.isdigit():
            cap = ouvrir_capture(src, self.cfg)
            self.est_direct = True
            return LectureContinue(cap, rappel=self._image_directe) if cap.isOpened() else cap
        direct = False
        if est_lien_web(src):
            self.statut = "Résolution du lien…"
            info = resoudre_lien(src, self.cfg, analyse=True)
            self.titre_source = info["titre"]
            if info["direct"] != getattr(self, "_annonce_direct", None):
                self._annonce_direct = info["direct"]
                self._publier(f"Lien résolu : {info['titre']}" + (" · en direct" if info["direct"] else ""))
            self.est_direct_web = info["direct"]
            direct = info["direct"]
            src = info["url"]
        cap = ouvrir_capture(src, self.cfg)
        if cap.isOpened() and "://" in src and not direct:
            # Une vidéo en ligne annonce sa durée ; un direct (caméra, HLS, flux MJPEG…) non.
            schema = src.split("://", 1)[0].lower()
            direct = schema in SCHEMAS_DIRECTS or cap.get(cv2.CAP_PROP_FRAME_COUNT) <= 0
        self.est_direct = direct
        # Sources en direct : lecture continue, chaque image est affichée dès sa réception ; l'analyse prend
        # la plus récente quand elle est libre. Vidéos : lecture image par image au rythme de la vidéo.
        if not (direct and cap.isOpened()):
            return cap
        relais = None
        if self.cfg.get("systeme.decodage") == "auto" and "://" in src:
            from . import decodage
            schema = src.split("://", 1)[0].lower()
            relais = decodage.remplacant(src, cap, options_ffmpeg(self.cfg, schema) or "", schema)
        return LectureContinue(cap, rappel=self._image_directe, remplacant=relais)

    def _gerer_enregistrement(self, image, fps_source):
        maintenant = time.monotonic()
        if self.writer is not None and self.o.get("enregistrer") and maintenant - self._t_enreg >= DUREE_MORCEAU:
            self.writer.release()  # un fichier toutes les 5 min : une coupure de courant ne perd que le dernier
            self.writer = None
        if self.o.get("enregistrer") and image is not None and self.writer is None and maintenant >= self._essai_enreg:
            try:
                dossier = self.cfg.dossier_sortie()
                os.makedirs(dossier, exist_ok=True)
                nom = os.path.join(dossier, datetime.now().strftime("enreg_%Y%m%d_%H%M%S_") + slug(self.nom) + ".mp4")
                h, w = image.shape[:2]
                self._fps_enreg = float(min(fps_source or 15, 15))
                v = cv2.VideoWriter(nom, cv2.VideoWriter_fourcc(*"mp4v"), self._fps_enreg, (w, h))
                if not v.isOpened():
                    v.release()
                    raise OSError(f"écriture impossible dans {dossier}")
                self.writer, self._t_enreg, self._n_enreg = v, maintenant, 0
                self._publier(f"Enregistrement démarré : {os.path.basename(nom)}")
                self._echec_enreg = False
            except (OSError, cv2.error) as e:
                self._essai_enreg = maintenant + 30
                if not getattr(self, "_echec_enreg", False):
                    self._echec_enreg = True
                    self._publier(f"Enregistrement impossible : {e}. La caméra continue, nouvel essai toutes les 30 s.",
                                  "erreur")
        if self.o.get("enregistrer") and image is not None and self.writer is not None:
            # L'analyse n'a pas la cadence de la caméra : l'image est répétée ou sautée pour que la vidéo dure
            # vraiment le temps filmé.
            du = int((maintenant - self._t_enreg) * self._fps_enreg) + 1
            for _ in range(min(du - self._n_enreg, int(self._fps_enreg) * 5)):
                self.writer.write(image)
            self._n_enreg = max(self._n_enreg, du)
        if not self.o.get("enregistrer") and self.writer is not None:
            self.writer.release()
            self.writer = None
            self._publier("Enregistrement arrêté")

    # --- boucle ----------------------------------------------------------------------------
    def run(self):
        try:
            self._boucle()
        except Exception as e:  # noqa: BLE001
            self.statut = f"Erreur : {e}"
            self._publier(self.statut, "erreur")
        finally:
            self.charge = False
            self.clips.vider()
            try:
                self.frequentation.vider()
            except Exception:  # noqa: BLE001
                pass
            if self.writer is not None:
                self.writer.release()
                self.writer = None

    # --- économie de calcul : analyse en veille quand rien ne bouge ------------------------------
    def _mouvement_actif(self):
        choix = self.cfg.get("detection.mouvement")
        return choix == "toujours" or (choix == "auto" and not self.pipeline.appareil.startswith("cuda"))

    def _petite_image(self, frame):
        h, w = frame.shape[:2]
        from .vision import zones_options
        zs = zones_options(self.o)
        if zs:  # seul le mouvement dans les zones compte
            from .ivs import fleches_options
            from .vision import rectangle_utile
            x1, y1, x2, y2 = rectangle_utile(zs, fleches_options(self.o))
            frame = frame[int(y1 * h):max(int(y2 * h), int(y1 * h) + 2), int(x1 * w):max(int(x2 * w), int(x1 * w) + 2)]
        petite = cv2.resize(frame, (96, 72), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(cv2.cvtColor(petite, cv2.COLOR_BGR2GRAY), (5, 5), 0)

    def _analyse_utile(self, frame, ann):
        """Faut-il analyser cette image ? Non si la scène est vide, immobile, et analysée il y a moins de 2 s."""
        if ann is None or not self._mouvement_actif():
            return True
        if ann.get("personnes") or ann.get("vehicules") or ann.get("pistes"):
            return True  # quelqu'un est là : suivi normal
        if time.time() - self._t_analyse >= 2.0:
            return True
        petite = self._petite_image(frame)
        ref = self._ref_mouvement
        if ref is None or ref.shape != petite.shape:
            return True
        change = float((cv2.absdiff(petite, ref) > 18).mean())
        return change > 0.004  # plus de 0,4 % de l'image a changé

    def recoit_image(self):
        """La caméra donne-t-elle vraiment des images ? (barre d'état : une caméra en panne n'est pas « active »)"""
        return self.is_alive() and not self.charge and self.derniere_image is not None

    def _sans_image(self):
        """À appeler tant que la caméra ne répond pas : prévient une fois, après le délai réglé."""
        maintenant = time.monotonic()
        if self._perdue_depuis is None:
            self._perdue_depuis = maintenant
        delai = int(self.cfg.get("alertes.camera_perdue") or 0)
        if delai and not self._perte_signalee and maintenant - self._perdue_depuis >= delai:
            self._perte_signalee = True
            duree = int(maintenant - self._perdue_depuis)
            self._publier(f"Caméra perdue : aucune image depuis {duree} s (débranchée, en panne ou réseau coupé)",
                          "alerte", type_action="camera_perdue")

    def _image_revenue(self):
        if self._perte_signalee:
            duree = int(time.monotonic() - (self._perdue_depuis or time.monotonic()))
            texte = f"Caméra de nouveau en ligne après {duree // 60} min {duree % 60:02d} s"
            self._publier(texte, "ok", type_action="camera_perdue",
                          tele={"type": "camera_perdue", "sia": "UJ", "cid": "380", "retour": True})
            if self.base is not None and self.cfg.get("base.actions"):
                try:
                    self.base.ajouter_action(self.nom, "info", texte)
                except Exception:  # noqa: BLE001
                    pass
        self._perdue_depuis, self._perte_signalee = None, False

    def _attendre_camera(self, cap):
        """Réessaie d'ouvrir une caméra réseau (5 s, puis jusqu'à 30 s d'intervalle). None = arrêt demandé."""
        pause = 5
        while not cap.isOpened():
            self.charge = True
            self.statut = "Caméra injoignable, nouvel essai…"
            cap.release()
            fin = time.monotonic() + pause
            while time.monotonic() < fin:
                self._sans_image()
                if self.stop_event.wait(min(1.0, max(0.01, fin - time.monotonic()))):
                    return None
            pause = min(30, pause + 5)
            try:
                cap = self._ouvrir()
            except Exception:  # noqa: BLE001
                pass
        return cap

    def _analyser_sans_risque(self, frame):
        """Une erreur d'analyse (mémoire, pilote…) ne coupe plus la caméra : l'image continue, on réessaie, et le
        modèle est rechargé après cinq échecs d'affilée."""
        try:
            nouvelle = self.pipeline.analyser(frame)
            if self._echecs_analyse >= 5:
                self._publier("Analyse rétablie", "ok")
            self._echecs_analyse = 0
            return nouvelle
        except Exception as e:  # noqa: BLE001
            self._echecs_analyse += 1
            STATS.noter(f"erreur_analyse_{famille_erreur(e)}")
            if self._echecs_analyse in (1, 5) or self._echecs_analyse % 500 == 0:
                from .vision import erreur_courte
                self._publier(f"Erreur d'analyse : {erreur_courte(e)} (la caméra continue)", "erreur")
            if self._echecs_analyse % 50 == 5:
                try:
                    self.pipeline.preparer()
                except Exception:  # noqa: BLE001
                    pass
            self.stop_event.wait(min(2.0, 0.1 * self._echecs_analyse))
            return dict(self.annotations_vides(frame), detection_coupee=False)

    def _boucle(self):
        self.statut = "Chargement du modèle…"
        self._publier("Chargement de l'analyse (la première fois, les modèles se téléchargent)…")
        ok = self.pipeline.preparer()
        self._vider_attente()
        if not ok:
            self.statut = "Modèle indisponible"
            return
        self.statut = "Connexion au flux…"
        try:
            cap = self._ouvrir()
        except Exception as e:  # noqa: BLE001
            self.statut = "Lien impossible à lire"
            self._publier(f"{e}", "erreur")
            return
        src = self.source.strip()
        if not cap.isOpened():
            self.statut = "Impossible d'ouvrir le flux"
            self._publier("Impossible d'ouvrir le flux : vérifiez l'adresse, le réseau et les identifiants.", "erreur")
            if "://" not in src or est_lien_web(src):
                return
            cap = self._attendre_camera(cap)  # caméra réseau éteinte ou réseau pas prêt : nouvel essai régulier
            if cap is None:
                return

        est_fichier = not isinstance(cap, LectureContinue)  # fichier ou vidéo en ligne : rythme de la vidéo
        fps_source = cap.get(cv2.CAP_PROP_FPS) or 20
        if fps_source > 120:
            fps_source = 25
        self.statut = "En cours"
        self.charge = False
        self._publier("Flux démarré", "ok")

        n = 0
        ann = None
        perdu = False
        dernier = time.time()
        while not self.stop_event.is_set():
            debut = time.time()
            ok, frame = cap.read()
            if not ok:
                if est_fichier:
                    self.statut = "Fin de la vidéo"
                    self._publier(self.statut)
                    break
                if not perdu:
                    perdu = True
                    STATS.noter("coupures_camera")
                    self._publier("Flux perdu, reconnexion…", "erreur")
                self.statut = "Flux perdu, reconnexion…"
                self.charge = True
                self._sans_image()
                cap.release()
                self.stop_event.wait(5 if est_lien_web(src) else 2)  # un lien web est re-résolu : pas trop vite
                try:
                    cap = self._ouvrir()
                except Exception:  # noqa: BLE001
                    pass
                continue
            if perdu:
                perdu = False
                self.charge = False
                self._publier("Flux rétabli", "ok")
            if self._perdue_depuis is not None:
                self._image_revenue()
            self.statut = "En cours"
            n += 1
            self.resolution = (frame.shape[1], frame.shape[0])
            if not self.detection_active():
                # Détection coupée : l'image est affichée et enregistrée telle quelle, sans analyse ni alerte.
                self.detection_coupee = True
                self.veille = False
                ann = self.annotations_vides(frame)
                analyser = False
            else:
                if self.detection_coupee:
                    self.detection_coupee = False
                    ann = None  # reprise : nouvelle analyse tout de suite
                analyser = n % max(1, int(self.cfg.get("detection.une_image_sur"))) == 0 or n == 1 or ann is None
            cadence = int(self.cfg.get("detection.analyses_max") or 0)
            if analyser and cadence and ann is not None and time.time() - self._t_debut_analyse < 0.97 / cadence:
                analyser = False
            elif analyser and not self._analyse_utile(frame, ann):
                analyser = False
                self.veille = True
            if analyser:
                self._t_debut_analyse = time.time()
                ann = self._analyser_sans_risque(frame)
                self._vider_attente(frame, ann)
                try:
                    SITE.proposer(self.nom, frame, ann, self.cfg)  # rien sans site d'essai déclaré
                except Exception:  # noqa: BLE001
                    pass
                self._t_analyse = time.time()
                self.veille = False
                if self._mouvement_actif():
                    self._ref_mouvement = self._petite_image(frame)
            elif ann is not None:
                ann = dict(ann, image_affichee=None)
            try:
                self.frequentation.ajouter(ann, frame)
            except Exception:  # noqa: BLE001  — les statistiques ne doivent jamais arrêter une caméra
                pass

            if self.o.get("enregistrer"):
                from .confidentialite import proteger
                image_enreg = proteger(frame, ann, self.cfg, detecter=False, marge=0.45)
                self._gerer_enregistrement(dessiner(image_enreg.copy(), ann), fps_source)
            else:
                self._gerer_enregistrement(None, fps_source)

            maintenant = time.time()
            fps = 1.0 / max(maintenant - dernier, 1e-6)
            dernier = maintenant
            direct_continu = isinstance(cap, LectureContinue)
            # Direct : l'image affichée vient du fil de lecture (_image_directe), éclaircie au besoin, au rythme
            # de la caméra. Vidéo ou fichier : affichée ici, avec son analyse.
            self._image_amelioree = False
            with self.lock:
                self.annotations = ann
                self.fps_analyse = 0.9 * self.fps_analyse + 0.1 * fps if self.fps_analyse else fps
                if not direct_continu:
                    self.derniere_image = self._pour_ecran(frame)
                    self.heure_image = getattr(cap, "heure", 0.0) or debut
                    self.fps = self.fps_analyse
            if not direct_continu:
                self.clips.ajouter(self.derniere_image, time.time(), ann)
            if est_fichier:
                reste = 1.0 / fps_source - (time.time() - debut)
                if reste > 0:
                    time.sleep(reste)
        cap.release()

    def arreter(self):
        self.stop_event.set()

    def detection_active(self):
        """Interrupteur général (Réglages › Détection ou FluxLite), interrupteur de la caméra et plage horaire."""
        from .horaire import actif_maintenant
        return bool(self.cfg.get("detection.actif")) and bool(self.o.get("detection", True)) and actif_maintenant(self.cfg)

    def annotations_vides(self, frame):
        h, w = frame.shape[:2]
        zs = [dict(z) for z in getattr(self.pipeline, "_zs", [])]
        return {"w": w, "h": h, "personnes": [], "vehicules": [], "plaques": [], "visages": [], "pistes": [],
                "zones": zs, "zone": zs[0]["rect"] if zs else None, "basse_lumiere": False, "luminance": 0,
                "image_affichee": None, "detection_coupee": True}


class Analyseur(threading.Thread):
    """Analyse les images du lecteur vidéo : ne traite que la plus récente, jamais de retard qui s'accumule."""

    def __init__(self, nom, options, cfg, base, file_evenements):
        super().__init__(daemon=True, name="flux-lecteur")
        self.nom = nom
        self.cfg, self.base, self.evenements = cfg, base, file_evenements
        self.o = options
        self.stop_event = threading.Event()
        self._cond = threading.Condition()
        self._image = None
        self.lock = threading.Lock()
        self.annotations = None
        self.statut = "Préparation…"
        self.pret = False
        self._det = Detecteur(nom, "", options, cfg, base, file_evenements)  # réutilise publication et photos
        self._det.pipeline.nom = nom
        self._det.relecture = True

    def soumettre(self, frame):
        with self._cond:
            self._image = frame
            self._cond.notify()

    def run(self):
        d = self._det
        try:
            d._publier("Chargement de l'analyse vidéo…")
            ok = d.pipeline.preparer()
            d._vider_attente()
            if not ok:
                self.statut = "Modèle indisponible"
                return
            self.pret = True
            self.statut = "Analyse active"
            while not self.stop_event.is_set():
                with self._cond:
                    while self._image is None and not self.stop_event.is_set():
                        self._cond.wait(0.2)
                    frame, self._image = self._image, None
                if frame is None:
                    continue
                ann = d.pipeline.analyser(frame)
                d._vider_attente(frame, ann)
                with self.lock:
                    self.annotations = ann
        except Exception as e:  # noqa: BLE001
            self.statut = f"Erreur : {e}"
            d._publier(self.statut, "erreur")

    def arreter(self):
        self.stop_event.set()
        with self._cond:
            self._cond.notify()

    @property
    def pipeline(self):
        return self._det.pipeline

    def renommer(self, nom):
        self.nom = nom
        self._det.nom = nom
        self._det.pipeline.nom = nom
