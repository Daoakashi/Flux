"""Page FluxLite : relie les téléphones (application FluxLite 2) à ce PC, qui est un ENREGISTREUR (Flux 0.16).

À gauche : le serveur (marche/arrêt, adresses, clé du PC et QR code d'appairage, accès hors WiFi).
À droite : le propriétaire (code de prise de possession), les personnes qui ont accès et leurs droits, le journal
des accès (qui a regardé quoi) et les téléphones connectés. Les comptes eux-mêmes sont sur le serveur Flux.
"""

import os
import queue
import threading
import time
from datetime import datetime

from PySide6.QtCore import QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
                               QMessageBox, QScrollArea, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
                               QVBoxLayout, QWidget)

from . import enregistreur as er
from . import mobile_serveur as ms
from . import securite_comptes as sc
from .config import RACINE

RESEAU_LOCAL = {"fluxlite.nom_local", "developpeur.nom_reseau", "developpeur.domaine", "developpeur.duckdns_jeton",
                "developpeur.ports_standard"}
from .theme import C, T, couleur
from .taches import en_arriere_plan
from .widgets import Bouton, Interrupteur, Rangee, etiquette

TEXTE_PILOTAGE = ("Depuis FluxLite, ce compte pourra activer ou désactiver la détection (de ses caméras ou de "
                  "tout le PC) et les notifications de Flux : mails, WhatsApp, Telegram, SMS… Réservé aux "
                  "responsables de confiance. Chaque action est notée dans le journal.")
DOSSIER = os.path.join(RACINE, "fluxlite")  # protégé : jamais remplacé par les mises à jour (clé du serveur)
COULEURS_STATUT = {"attente": "attention", "actif": "succes", "suspendu": "danger"}


def date_courte(t):
    if not t:
        return "—"
    d = datetime.fromtimestamp(t)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%d/%m/%Y %H:%M")


def mot_de_passe_provisoire():
    """« K7QH-M3PX-W9TD » : sans caractère ambigu, tolérant aux fautes de recopie (voir securite_comptes)."""
    return sc.mot_de_passe_provisoire()


def fin_provisoire(heures):
    return datetime.fromtimestamp(time.time() + heures * 3600).strftime("%d/%m/%Y à %H:%M")


# ---------------------------------------------------------------------------
# Caméras vues par le serveur
# ---------------------------------------------------------------------------
class FournisseurCameras(ms.FournisseurVide):
    """Instantané des caméras, mis à jour par le fil de l'interface et lu par les fils du serveur."""

    def __init__(self, page_cameras):
        self.pc = page_cameras
        self._liste, self._detecteurs = [], {}
        self._t = 0.0

    def publier(self, force=False):
        """Appelée par l'interface (fil principal) : copie l'état des caméras pour le serveur."""
        if not force and time.time() - self._t < 0.25:
            return
        self._t = time.time()
        liste, detecteurs = [], {}
        for p in self.pc.pages:
            d = p.detecteur
            actif = p.en_cours()
            etat, personnes, fps, res = "arret", 0, 0.0, None
            if d is not None and actif:
                ann = d.annotations or {}
                personnes = len(ann.get("personnes", []))
                fps, res = d.fps, d.resolution
                etat = "chargement" if (d.charge or d.derniere_image is None) else ("alerte" if personnes else "direct")
                detecteurs[p.nom] = d
            liste.append({"nom": p.nom, "etat": etat, "personnes": personnes, "fps": fps, "resolution": res,
                          "detection": bool(p.o.get("detection", True))})
        self._liste, self._detecteurs = liste, detecteurs  # remplacements atomiques

    def cameras(self):
        return list(self._liste)

    def image(self, nom):
        d = self._detecteurs.get(nom)
        if d is None:
            return None
        with d.lock:
            img, ann = d.derniere_image, d.annotations
        return img, ann


# ---------------------------------------------------------------------------
# Pilotage à distance : les demandes des téléphones sont exécutées dans le fil de l'interface
# ---------------------------------------------------------------------------
class Pilote(ms.PiloteVide):
    def __init__(self, page):
        self.page = page
        self.file = queue.Queue()

    def demander(self, action, **parametres):
        """Appelée par un fil du serveur : attend que l'interface ait traité la demande (5 s au plus)."""
        fini, resultat = threading.Event(), {}
        self.file.put((action, parametres, fini, resultat))
        if not fini.wait(5):
            raise ms.ErreurServeur("Flux ne répond pas pour l'instant (fenêtre occupée). Réessayez.")
        if "erreur" in resultat:
            raise ms.ErreurServeur(resultat["erreur"])
        return resultat["valeur"]

    def traiter(self):
        """Fil de l'interface, à chaque cycle."""
        while True:
            try:
                action, prm, fini, resultat = self.file.get_nowait()
            except queue.Empty:
                return
            try:
                if action == "executer":  # supervision centrale : lecture de l'état dans le fil de l'interface
                    resultat["valeur"] = prm["f"]()
                    fini.set()
                    continue
                if action == "regler":
                    self._regler(**{k: prm[k] for k in ("cle", "valeur", "camera", "auteur")})
                resultat["valeur"] = self.etat(prm.get("cameras") or [])
            except ms.ErreurServeur as e:
                resultat["erreur"] = str(e)
            except Exception as e:  # noqa: BLE001
                resultat["erreur"] = f"erreur interne ({e})"
            fini.set()

    def etat(self, autorisees):
        cfg = self.page.cfg
        pages = {p.nom: p for p in self.page.fen.page_cameras.pages}
        cameras = [{"id": ms.id_camera(n), "nom": n, "detection": bool(pages[n].o.get("detection", True)),
                    "en_marche": pages[n].en_cours()} for n in autorisees if n in pages]
        canaux = [{"cle": cle, "nom": lib, "actif": bool(cfg.get(cle)),
                   "configure": all(str(cfg.get(r) or "").strip() for r in requis)}
                  for cle, lib, requis in ms.PILOTABLES]
        from .config import NIVEAUX
        try:
            stats = self.page.fen.base.statistiques()
        except Exception:  # noqa: BLE001
            stats = {}
        info = getattr(self.page.fen, "info_appareil", {}) or {}
        from . import horaire as H
        plage = H.lire(cfg)
        return {"detection": bool(cfg.get("detection.actif")), "cameras": cameras, "canaux": canaux,
                "horaire": plage, "horaire_texte": H.texte(plage), "hors_plage": not H.dans_plage(plage),
                "niveau": cfg.get("detection.niveau"),
                "niveaux": [{"cle": k, "nom": NIVEAUX[k]["nom"], "texte": NIVEAUX[k]["texte"]} for k in ms.NIVEAUX_PILOTABLES],
                "delais": {"notif.delai": cfg.get("notif.delai"), "mail.delai": cfg.get("mail.delai")},
                "statistiques": {"personnes": stats.get("personnes", 0), "actions_aujourdhui": stats.get("aujourdhui", 0)},
                "calcul": info.get("nom", ""), "carte_nvidia": bool(info.get("cuda"))}

    def _regler(self, cle, valeur, camera, auteur):
        cfg, fen = self.page.cfg, self.page.fen
        if cle in ms.COMMANDES_CAMERA:
            page = fen.page_cameras.page_par_nom(camera)
            if page is None:
                raise ms.ErreurServeur("Caméra introuvable.")
            if cle == "camera.detection":
                page.regler_detection(valeur)
                sujet = f"détection de « {camera} »"
            elif cle == "camera.marche":
                if valeur and not page.en_cours():
                    page.demarrer()
                elif not valeur and page.en_cours():
                    page.arreter()
                sujet = f"caméra « {camera} »"
            else:  # camera.clip : vidéo enregistrée sur le PC (secondes d'avant comprises)
                if not page.en_cours():
                    raise ms.ErreurServeur("Démarrez d'abord la caméra.")
                page._clip()
                texte = f"Pilotage à distance — {auteur} a demandé une vidéo de « {camera} »."
                fen.log_systeme(texte, "info", "FluxLite")
                return
        elif cle == "detection.niveau":
            cfg.set(cle, valeur)
            fen.page_cameras_niveaux()
            from .config import NIVEAUX
            texte = f"Pilotage à distance — {auteur} a choisi le niveau de scan {NIVEAUX[valeur]['nom']}."
            fen.log_systeme(texte, "info", "FluxLite")
            fen.toast(texte)
            return
        elif cle == "horaire":
            from . import horaire as H
            H.enregistrer(cfg, valeur)
            texte = f"Pilotage à distance — {auteur} a réglé la plage horaire de la détection : {H.texte(valeur)}."
            fen.log_systeme(texte, "info", "FluxLite")
            fen.toast(texte)
            return
        elif cle in ("notif.delai", "mail.delai"):
            cfg.set(cle, valeur)
            texte = (f"Pilotage à distance — {auteur} a réglé « {ms.LIBELLES_PILOTAGE[cle]} » sur {valeur:g} min.")
            fen.log_systeme(texte, "info", "FluxLite")
            fen.toast(texte)
            return
        else:
            requis = next((r for c, _, r in ms.PILOTABLES if c == cle), ())
            if valeur and not all(str(cfg.get(r) or "").strip() for r in requis):
                raise ms.ErreurServeur(f"{ms.LIBELLES_PILOTAGE[cle]} : pas encore configuré sur le PC Flux.")
            cfg.set(cle, valeur)
            sujet = ms.LIBELLES_PILOTAGE[cle]
        verbe = ("démarré" if valeur else "arrêté") if cle == "camera.marche" else ("activé" if valeur else "désactivé")
        texte = f"Pilotage à distance — {auteur} a {verbe} : {sujet}."
        fen.log_systeme(texte, "info", "FluxLite")
        fen.toast(texte)


# ---------------------------------------------------------------------------
# QR code d'appairage
# ---------------------------------------------------------------------------
class CodeQR(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.matrice = None
        self.setFixedSize(188, 188)

    def definir(self, texte):
        try:
            import segno
            q = segno.make(texte, error="m", micro=False)
            self.matrice = [list(r) for r in q.matrix]
        except Exception:  # noqa: BLE001  — segno absent : on affiche seulement la clé en texte
            self.matrice = None
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        r = QRectF(self.rect())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        p.drawRoundedRect(r, T.rayon, T.rayon)
        if not self.matrice:
            p.setPen(couleur("texte3"))
            p.drawText(r.adjusted(12, 12, -12, -12), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       "QR code indisponible (module « segno » manquant). Saisissez la clé à la main.")
            return
        n = len(self.matrice)
        marge = 4
        cote = (min(r.width(), r.height()) - 2 * 10) / (n + 2 * marge)
        x0 = r.center().x() - cote * (n + 2 * marge) / 2 + cote * marge
        y0 = r.center().y() - cote * (n + 2 * marge) / 2 + cote * marge
        p.setBrush(QColor("#0A1220"))
        for y, ligne in enumerate(self.matrice):
            for x, v in enumerate(ligne):
                if v:
                    p.drawRect(QRectF(x0 + x * cote, y0 + y * cote, cote + 0.4, cote + 0.4))


# ---------------------------------------------------------------------------
# Dialogues
# ---------------------------------------------------------------------------
class DialogueDroits(QDialog):
    """Inviter une personne (adresse mail) ou modifier ses droits : rôle, droits, caméras."""

    def __init__(self, parent, cameras, droits=None, role="membre", mail=None):
        super().__init__(parent)
        self.inviter = mail is None
        self.setWindowTitle("Inviter une personne" if self.inviter else f"Droits de {mail}")
        self.setMinimumWidth(520)
        self.resultat = None
        droits = droits or {}
        v = QVBoxLayout(self)
        f = QFormLayout()
        self.mail = QLineEdit(mail or "")
        self.mail.setPlaceholderText("adresse@exemple.be")
        self.mail.setReadOnly(not self.inviter)
        f.addRow("Adresse mail", self.mail)
        self.role = QComboBox()
        self.role.addItem("Membre : les droits cochés ci-dessous", "membre")
        self.role.addItem("Administrateur : tout voir et gérer les membres", "admin")
        self.role.setCurrentIndex(1 if role == "admin" else 0)
        self.role.currentIndexChanged.connect(self._role_change)
        f.addRow("Rôle", self.role)
        v.addLayout(f)
        self.cases = {}
        s_ = QLabel("DROITS")
        s_.setObjectName("section")
        v.addWidget(s_)
        for cle, libelle in er.DROITS.items():
            c = QCheckBox(libelle)
            c.setChecked(bool(droits.get(cle, cle == "direct" and self.inviter)))
            self.cases[cle] = c
            v.addWidget(c)
        s_ = QLabel("CAMÉRAS")
        s_.setObjectName("section")
        v.addWidget(s_)
        self.toutes = QCheckBox("Toutes les caméras, y compris celles ajoutées plus tard")
        self.toutes.setChecked(droits.get("cameras", "*" if self.inviter else []) == "*")
        v.addWidget(self.toutes)
        self.liste = QListWidget()
        voulues = droits.get("cameras") if isinstance(droits.get("cameras"), list) else []
        for nom in cameras:
            it = QListWidgetItem(nom)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if nom in voulues else Qt.CheckState.Unchecked)
            self.liste.addItem(it)
        self.liste.setMaximumHeight(160)
        v.addWidget(self.liste)
        self.toutes.toggled.connect(lambda x: self.liste.setEnabled(not x))
        self.liste.setEnabled(not self.toutes.isChecked())
        v.addWidget(etiquette("La reconnaissance des émotions et l'identification des visages ne sont jamais "
                              "partagées (AI Act, RGPD). Chaque accès est noté dans le journal des accès de ce PC."))
        self.lbl = etiquette("", "erreur")
        v.addWidget(self.lbl)
        h = QHBoxLayout()
        h.addStretch(1)
        b = Bouton("Annuler")
        b.clicked.connect(self.reject)
        h.addWidget(b)
        b = Bouton("Envoyer l'invitation" if self.inviter else "Enregistrer", "primaire")
        b.clicked.connect(self._ok)
        h.addWidget(b)
        v.addLayout(h)
        self._role_change()

    def _role_change(self):
        admin = self.role.currentData() == "admin"
        for c in self.cases.values():
            c.setEnabled(not admin)
        self.toutes.setEnabled(not admin)
        self.liste.setEnabled(not admin and not self.toutes.isChecked())

    def _ok(self):
        mail = self.mail.text().strip().lower()
        if self.inviter and ("@" not in mail or "." not in mail.split("@")[-1]):
            self.lbl.setText("Adresse mail invalide.")
            return
        droits = {k: c.isChecked() for k, c in self.cases.items()}
        if self.toutes.isChecked():
            droits["cameras"] = "*"
        else:
            droits["cameras"] = [self.liste.item(i).text() for i in range(self.liste.count())
                                 if self.liste.item(i).checkState() == Qt.CheckState.Checked]
        role = self.role.currentData()
        if role == "membre" and not any(v for k, v in droits.items() if k != "cameras"):
            self.lbl.setText("Cochez au moins un droit.")
            return
        self.resultat = (mail, role, droits)
        self.accept()


def resume_droits(role, droits):
    if role in ("detenteur", "admin"):
        return "Tout"
    courts = {"direct": "Direct", "journal": "Journal", "alertes": "Alertes", "pilotage": "Réglages détection",
              "commandes": "Caméras marche/arrêt", "armement": "Alarme", "reglages": "Voir réglages"}
    return ", ".join(v for k, v in courts.items() if droits.get(k)) or "Aucun"


def resume_cameras(droits):
    c = droits.get("cameras")
    return "Toutes" if c == "*" else (", ".join(c) if c else "Aucune")


class PageFluxLite(QWidget):
    def __init__(self, fen):
        super().__init__()
        self.fen, self.cfg = fen, fen.cfg
        self.serveur = None
        self.erreur_init = ""
        self.fournisseur = FournisseurCameras(fen.page_cameras)
        self.pilote = Pilote(self)
        self._membres = None        # dernière liste reçue du serveur (membres + invitations)
        self._maj_bloquee = False
        self._construire()
        self._timer = QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self._rafraichir_etat)
        self._timer.start()
        self._timer_relais = QTimer(self)
        self._timer_relais.setSingleShot(True)
        self._timer_relais.timeout.connect(lambda: self.serveur and (self.serveur.maj_relais(), self._rafraichir_etat()))

    # --- serveur ---------------------------------------------------------------------
    def initialiser(self):
        """Crée l'identité (clé, certificat) au premier lancement et démarre le serveur s'il est activé."""
        try:
            from .config import APP_VERSION
            from .sources import dessiner
            self.serveur = ms.ServeurFluxLite(DOSSIER, self.cfg, self.fournisseur, self._rappel, dessiner,
                                              APP_VERSION, self.pilote)
            self.serveur.plugins = getattr(self.fen, "plugins", None)
        except Exception as e:  # noqa: BLE001
            self.erreur_init = str(e)
            self.fen.log_systeme(f"FluxLite indisponible : {e}", "erreur")
            self._rafraichir_etat()
            return
        self.fournisseur.publier(force=True)
        if self.cfg.get("fluxlite.actif"):
            self.demarrer()
        self._rafraichir_identite()
        self.recharger()

    def _rappel(self, texte, niveau="info"):
        """Depuis les fils du serveur : vers le journal de Flux (et une notification à l'écran)."""
        if niveau == "alerte":
            self.fen.log_systeme(texte, "ok", "FluxLite")
            QTimer.singleShot(0, self.recharger)
        elif niveau == "alerte_compte":
            self.fen.log_systeme(texte, "ok", "FluxLite")
            QTimer.singleShot(0, self.recharger)
        else:
            self.fen.log_systeme(texte, niveau if niveau in ("info", "ok", "erreur") else "info", "FluxLite")

    def demarrer(self):
        if self.serveur is None:
            return
        try:
            port = self.serveur.demarrer()
            self.fen.log_systeme(f"Serveur FluxLite démarré (port {port}).", "info", "FluxLite")
        except ms.ErreurServeur as e:
            self.fen.log_systeme(str(e), "erreur", "FluxLite")
        self._rafraichir_etat()
        self._rafraichir_identite()

    def arreter(self):
        if self.serveur is not None and self.serveur.en_marche():
            self.serveur.arreter()
            self.fen.log_systeme("Serveur FluxLite arrêté.", "info", "FluxLite")
        self._rafraichir_etat()

    def fermer(self):
        if self.serveur is not None:
            self.serveur.fermer()

    def reglage_change(self, cle):
        if self.serveur is None:
            return
        if cle in RESEAU_LOCAL:  # nom sur le réseau, domaine, ports : le serveur repart (après la frappe)
            if self.serveur.en_marche():
                if not hasattr(self, "_timer_reseau"):
                    self._timer_reseau = QTimer(self)
                    self._timer_reseau.setSingleShot(True)
                    self._timer_reseau.timeout.connect(lambda: (self.demarrer(), self._rafraichir_identite()))
                self._timer_reseau.start(1500)
            return
        if not cle.startswith("fluxlite."):
            return
        if cle == "fluxlite.actif":
            self.demarrer() if self.cfg.get(cle) else self.arreter()
            self.inter.blockSignals(True)
            self.inter.regler(bool(self.cfg.get(cle)))
            self.inter.blockSignals(False)
        elif cle == "fluxlite.port" and self.serveur.en_marche():
            self.demarrer()
        elif cle in ("fluxlite.nom", "fluxlite.web"):
            self._rafraichir_identite()
        elif cle in ("fluxlite.relais", "fluxlite.relais_adresse"):
            # l'adresse se tape lettre par lettre : on attend une pause avant de relancer la connexion
            self._timer_relais.start(0 if cle == "fluxlite.relais" else 1500)
            self.inter_relais.blockSignals(True)
            self.inter_relais.regler(bool(self.cfg.get("fluxlite.relais")))
            self.inter_relais.blockSignals(False)
            self._rafraichir_identite()
            self._rafraichir_etat()

    # --- appelé à chaque cycle de l'interface -----------------------------------------------
    def evenement(self, e):
        if self.serveur is not None:
            self.serveur.evenement(e)

    def cycle(self):
        self.pilote.traiter()
        if self.serveur is not None and self.serveur.en_marche():
            self.fournisseur.publier()

    def camera_renommee(self, ancien, nouveau):
        if self.serveur is not None:
            self.serveur.comptes.camera_renommee(ancien, nouveau)
            self.recharger()

    # --- construction -------------------------------------------------------------------
    def _construire(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        haut = QHBoxLayout()
        t = QLabel("FluxLite")
        t.setObjectName("titre_page")
        haut.addWidget(t)
        haut.addSpacing(12)
        self.lbl_etat = QLabel("")
        haut.addWidget(self.lbl_etat)
        haut.addStretch(1)
        v.addLayout(haut)
        v.addWidget(etiquette("Ce PC est un enregistreur : son propriétaire et les personnes qu'il invite voient les "
                              "caméras et reçoivent les alertes avec l'application FluxLite 2. Les comptes sont sur le "
                              "serveur Flux ; les images, elles, ne quittent ce PC que chiffrées de bout en bout.",
                              "soustitre"))

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)

        # --- colonne serveur -------------------------------------------------
        gauche = QWidget()
        gauche.setObjectName("carte")
        gv = QVBoxLayout(gauche)
        gv.setContentsMargins(18, 16, 18, 16)
        gv.setSpacing(8)
        ligne = QHBoxLayout()
        lab = QLabel("Serveur FluxLite")
        lab.setObjectName("titre")
        ligne.addWidget(lab, 1)
        self.inter = Interrupteur()
        self.inter.regler(bool(self.cfg.get("fluxlite.actif")))
        self.inter.toggled.connect(lambda etat: self.cfg.set("fluxlite.actif", bool(etat)))
        ligne.addWidget(self.inter)
        gv.addLayout(ligne)
        self.lbl_serveur = etiquette("", "aide")
        gv.addWidget(self.lbl_serveur)
        gv.addSpacing(4)
        s = QLabel("CLÉ DU SERVEUR")
        s.setObjectName("section")
        gv.addWidget(s)
        self.lbl_cle = QLabel("—")
        f = QFont("Consolas")
        f.setStyleHint(QFont.StyleHint.Monospace)
        f.setPixelSize(T.taille + 4)
        f.setBold(True)
        self.lbl_cle.setFont(f)
        self.lbl_cle.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_cle.setWordWrap(True)
        self.lbl_cle.setStyleSheet(f"color: {C['accent_vif']}; letter-spacing: 1px;")
        gv.addWidget(self.lbl_cle)
        gv.addWidget(etiquette("Créée une seule fois sur ce PC et conservée par les mises à jour. Le téléphone la "
                               "vérifie à chaque connexion : un autre ordinateur ne peut pas se faire passer pour "
                               "celui-ci."))
        hb = Rangee()
        b = Bouton("Copier la clé")
        b.clicked.connect(lambda: self._copier(self.serveur.identite.cle_affichee if self.serveur else ""))
        hb.addWidget(b)
        b = Bouton("Copier l'adresse")
        b.clicked.connect(lambda: self._copier(self._adresse()))
        hb.addWidget(b)
        hb.addStretch(1)
        gv.addLayout(hb)
        b = Bouton("Lien pour Flux Remote", "fantome", "lien")
        b.setToolTip("Copie l'adresse, le port et la clé en un seul lien : collez-le dans Flux Remote sur un autre "
                     "ordinateur.")
        b.clicked.connect(lambda: self.serveur and self._copier(
            self.serveur.lien(ms.adresses_locales(), self.cfg.get("fluxlite.port"))))
        gv.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)
        gv.addSpacing(6)
        s = QLabel("APPAIRER UN TÉLÉPHONE")
        s.setObjectName("section")
        gv.addWidget(s)
        hq = QHBoxLayout()
        self.qr = CodeQR()
        hq.addWidget(self.qr)
        hq.addSpacing(8)
        self.lbl_adresses = etiquette("", "aide")
        hq.addWidget(self.lbl_adresses, 1)
        gv.addLayout(hq)
        gv.addWidget(etiquette("Dans FluxLite, touchez « Scanner le QR code ». Le même appairage sert sur le WiFi "
                               "et hors WiFi."))
        gv.addSpacing(6)
        s = QLabel("INTERFACE WEB")
        s.setObjectName("section")
        self._widgets_web = [s]
        gv.addWidget(s)
        self.lbl_web = etiquette("", "aide")
        self.lbl_web.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        gv.addWidget(self.lbl_web)
        hw = Rangee()
        self.b_web_ouvrir = Bouton("Ouvrir", "fantome", "lien")
        self.b_web_ouvrir.setToolTip("Ouvre l'interface web de Flux dans le navigateur de ce PC.")
        self.b_web_ouvrir.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self._adresse_web(local=True))))
        hw.addWidget(self.b_web_ouvrir)
        self.b_web_copier = Bouton("Copier l'adresse web")
        self.b_web_copier.clicked.connect(lambda: self._copier(self._adresse_web()))
        hw.addWidget(self.b_web_copier)
        self.b_pare_feu = Bouton("Autoriser dans le pare-feu", "discret", "bouclier")
        self.b_pare_feu.setToolTip("Si un autre appareil du réseau n'arrive pas à ouvrir Flux : autorise ses ports dans "
                                   "le pare-feu de ce PC (une seule fois, avec la confirmation d'un administrateur).")
        self.b_pare_feu.clicked.connect(self._autoriser_pare_feu)
        hw.addWidget(self.b_pare_feu)
        self.b_ports = Bouton("Autoriser l'adresse sans port", "discret")
        self.b_ports.setToolTip("Linux : permet à Flux d'écouter sur les ports 80 et 443 (https://flux.local sans "
                                "« :47810 »). Demande le mot de passe administrateur une seule fois.")
        self.b_ports.clicked.connect(self._autoriser_ports)
        self.b_ports.hide()
        hw.addWidget(self.b_ports)
        hw.addStretch(1)
        gv.addLayout(hw)
        self.lbl_pare_feu = etiquette("", "aide")
        gv.addWidget(self.lbl_pare_feu)
        gv.addSpacing(6)
        ligne = QHBoxLayout()
        s = QLabel("ACCÈS HORS WIFI")
        s.setObjectName("section")
        ligne.addWidget(s, 1)
        self.inter_relais = Interrupteur()
        self.inter_relais.regler(bool(self.cfg.get("fluxlite.relais")))
        self.inter_relais.toggled.connect(lambda etat: self.cfg.set("fluxlite.relais", bool(etat)))
        ligne.addWidget(self.inter_relais)
        gv.addLayout(ligne)
        self.lbl_relais = QLabel("")
        self.lbl_relais.setWordWrap(True)
        gv.addWidget(self.lbl_relais)
        gv.addWidget(etiquette("Les téléphones et Flux Remote joignent ce PC depuis n'importe où (4G, autre site) "
                               "par le relais Flux : rien à ouvrir dans la box. Les échanges restent chiffrés de bout "
                               "en bout, le relais ne voit ni les images ni les mots de passe."))
        gv.addStretch(1)
        b = Bouton("Réglages FluxLite…", "fantome", "reglages")
        b.clicked.connect(lambda: (self.fen.aller("reglages"), self.fen.page_reglages.aller("fluxlite")))
        gv.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)
        defil = QScrollArea()
        defil.setWidgetResizable(True)
        defil.setFrameShape(QScrollArea.Shape.NoFrame)
        defil.setWidget(gauche)
        defil.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        defil.setMinimumWidth(400)
        defil.setMaximumWidth(520)
        split.addWidget(defil)

        # --- colonne propriétaire / accès ------------------------------------------
        self.onglets = QTabWidget()
        self.onglets.addTab(self._onglet_acces(), "Propriétaire et accès")
        self.onglets.addTab(self._onglet_journal(), "Journal des accès")
        self.onglets.addTab(self._onglet_connectes(), "Connectés")
        self.onglets.currentChanged.connect(lambda *_: self.recharger())
        split.addWidget(self.onglets)
        split.setStretchFactor(1, 1)
        v.addWidget(split, 1)

    def _tableau(self, colonnes):
        t = QTableWidget(0, len(colonnes))
        t.setHorizontalHeaderLabels(colonnes)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        t.setAlternatingRowColors(True)
        t.setShowGrid(False)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        t.horizontalHeader().setStretchLastSection(True)
        return t

    def _onglet_acces(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        self.lbl_enreg = etiquette("", "soustitre")
        v.addWidget(self.lbl_enreg)
        # code de prise de possession (seulement tant qu'il n'y a pas de détenteur)
        self.carte_code = QWidget()
        self.carte_code.setObjectName("carte")
        cv = QVBoxLayout(self.carte_code)
        cv.setContentsMargins(16, 12, 16, 12)
        s_ = QLabel("CODE DE PRISE DE POSSESSION")
        s_.setObjectName("section")
        cv.addWidget(s_)
        self.lbl_code = QLabel("—")
        f = QFont("Consolas")
        f.setStyleHint(QFont.StyleHint.Monospace)
        f.setPixelSize(T.taille + 16)
        f.setBold(True)
        self.lbl_code.setFont(f)
        self.lbl_code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_code.setStyleSheet(f"color: {C['accent_vif']}; letter-spacing: 3px;")
        cv.addWidget(self.lbl_code)
        self.lbl_code_aide = etiquette("")
        cv.addWidget(self.lbl_code_aide)
        hb = Rangee()
        self.b_code = Bouton("Nouveau code", "discret")
        self.b_code.clicked.connect(lambda: self._action(lambda: self.serveur.enregistreur.nouveau_code(),
                                                         "Nouveau code affiché."))
        hb.addWidget(self.b_code)
        hb.addStretch(1)
        cv.addLayout(hb)
        v.addWidget(self.carte_code)
        # membres
        h = QHBoxLayout()
        s_ = QLabel("PERSONNES QUI ONT ACCÈS")
        s_.setObjectName("section")
        h.addWidget(s_, 1)
        self.b_inviter = Bouton("Inviter…", "primaire", "plus")
        self.b_inviter.clicked.connect(self._inviter)
        h.addWidget(self.b_inviter)
        b = Bouton("Actualiser", "discret")
        b.clicked.connect(self._charger_membres)
        h.addWidget(b)
        v.addLayout(h)
        self.table = self._tableau(["Rôle", "Nom", "Mail", "Droits", "Caméras", "Double auth.", "Sur ce PC"])
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu_membre)
        self.table.cellDoubleClicked.connect(lambda *_: self._menu_membre(None))
        v.addWidget(self.table, 1)
        v.addWidget(etiquette("Clic droit sur une personne : modifier ses droits, la retirer, ou la bloquer tout de "
                              "suite sur ce PC (même sans Internet). Un changement s'applique en 30 secondes, y "
                              "compris aux vidéos déjà ouvertes."))
        hb = Rangee()
        b = Bouton("Réinitialiser la propriété…", "danger")
        b.setToolTip("Revente du PC, détenteur parti ou compte perdu : tous les accès sont retirés et un nouveau code "
                     "de prise de possession s'affiche ici.")
        b.clicked.connect(self._reinitialiser_propriete)
        hb.addWidget(b)
        hb.addStretch(1)
        v.addLayout(hb)
        return w

    def _onglet_journal(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        v.addWidget(etiquette("Qui a regardé quoi, et quand (connexions, vidéos en direct, journal, réglages). Gardé un "
                              "an sur ce PC. À présenter en cas de contrôle (loi caméras) ; réservé à la sécurité, "
                              "pas au contrôle du travail des employés (CCT n° 68)."))
        self.table_journal = self._tableau(["Date", "Personne", "Rôle", "Action", "Détail"])
        v.addWidget(self.table_journal, 1)
        return w

    def _onglet_connectes(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        self.table_sessions = self._tableau(["Personne", "Rôle", "Appareil", "Adresse", "Depuis", "Accès jusqu'au"])
        v.addWidget(self.table_sessions, 1)
        hb = Rangee()
        b = Bouton("Déconnecter", "discret")
        b.clicked.connect(self._deconnecter_session)
        hb.addWidget(b)
        hb.addStretch(1)
        v.addLayout(hb)
        return w

    # --- état ------------------------------------------------------------------------------
    def _adresse(self):
        port = self.cfg.get("fluxlite.port")
        return f"{ms.adresses_locales()[0]}:{port}"

    def _adresse_web(self, local=False):
        port = self.cfg.get("fluxlite.port")
        if local:
            return f"https://127.0.0.1:{port}/"
        if self.serveur is not None and self.serveur.en_marche():
            return self.serveur.adresses_web()[0]
        return f"https://{ms.adresses_locales()[0]}:{port}/"

    def _ports_pare_feu(self):
        p = [int(self.cfg.get("fluxlite.port"))]
        if self.cfg.get("developpeur.ports_standard") != "non":
            p += [443, 80]
        return p

    def _rafraichir_web(self):
        actif = bool(self.cfg.get("fluxlite.web"))
        self.b_web_ouvrir.setEnabled(actif)
        self.b_web_copier.setEnabled(actif)
        if not actif:
            self.lbl_web.setText("Désactivée (Réglages › FluxLite › Interface web).")
            return
        srv = self.serveur if self.serveur is not None and self.serveur.en_marche() else None
        adresses = srv.adresses_web() if srv else [self._adresse_web()]
        lignes = "\n".join(adresses[:4])
        note_nom = ""
        if srv and srv.nom_local():
            note_nom = (f"\n\n« {srv.nom_local()} » fonctionne sur les PC Windows 10/11, Mac, iPhone et Linux du réseau. "
                        "Sur Android, utilisez l'adresse en chiffres (ou un nom DuckDNS, Réglages › Développeur).")
        if srv and not srv.port_standard and srv.erreur_ports and self.cfg.get("developpeur.ports_standard") != "non":
            note_nom += f"\nAdresse sans « :{srv.port_actif} » indisponible : {srv.erreur_ports}."
        self.lbl_web.setText("Dans le navigateur d'un PC, d'une tablette ou d'un téléphone du même réseau :\n"
                             f"{lignes}{note_nom}\n\nMêmes comptes que FluxLite. À la première visite, le "
                             "navigateur prévient que le certificat est « non reconnu » : c'est normal, il est créé "
                             "par ce PC. Choisissez « Avancé › Continuer » (ou « Accepter le risque »).")
        import sys as _sys
        from . import reseau_local as rl
        besoin_ports = (_sys.platform.startswith("linux") and srv is not None and not srv.port_standard
                        and "administrateur" in (srv.erreur_ports or "")
                        and (rl.premier_port_libre_linux() or 1024) > 80)
        self.b_ports.setVisible(bool(besoin_ports))
        if not getattr(self, "_pare_feu_lu", False):
            self._pare_feu_lu = True
            en_arriere_plan(lambda: rl.etat_pare_feu(self._ports_pare_feu()), self._afficher_pare_feu)

    def _afficher_pare_feu(self, e):
        self._pare_feu = e
        self.lbl_pare_feu.setText(e.get("texte", ""))
        self.b_pare_feu.setVisible(e.get("systeme") in ("Windows", "ufw", "firewalld") and e.get("regle") is not True)

    def _autoriser_pare_feu(self):
        from . import reseau_local as rl
        e = getattr(self, "_pare_feu", None) or {}
        self.b_pare_feu.setEnabled(False)
        self.fen.toast("Confirmez l'autorisation dans la fenêtre du système…")

        def fini(r):
            ok, msg = r
            self.b_pare_feu.setEnabled(True)
            self.fen.toast(msg, "ok" if ok else "erreur")
            self.fen.log_systeme(f"Pare-feu : {msg}", "info" if ok else "erreur")
            self._pare_feu_lu = False
            self._rafraichir_web()

        en_arriere_plan(lambda: rl.autoriser_pare_feu(e.get("systeme"), self._ports_pare_feu()), fini)

    def _autoriser_ports(self):
        from . import reseau_local as rl

        def fini(r):
            ok, msg = r
            self.fen.toast(msg, "ok" if ok else "erreur")
            self.fen.log_systeme(f"Ports 80 et 443 : {msg}", "info" if ok else "erreur")
            if ok and self.serveur is not None and self.serveur.en_marche():
                self.demarrer()
                self._rafraichir_identite()

        en_arriere_plan(rl.autoriser_ports_linux, fini)

    def _rafraichir_identite(self):
        self._rafraichir_web()
        if self.serveur is None:
            return
        port = self.cfg.get("fluxlite.port")
        adresses = ms.adresses_locales()
        self.lbl_cle.setText(self.serveur.identite.cle_affichee)
        self._qr_prise = self.serveur.enregistreur.code_prise()[0] if not self.serveur.enregistreur.detenteur() else None
        self.qr.definir(self.serveur.lien(adresses, port, avec_prise=True))
        nom_local = self.serveur.nom_local() if self.serveur.en_marche() else ""
        self.lbl_adresses.setText(f"Nom : {self.serveur.nom}\n\nAdresse sur ce réseau :\n"
                                  + "\n".join(f"{a}:{port}" for a in adresses)
                                  + (f"\n{nom_local}:{port}" if nom_local else ""))

    def _rafraichir_etat(self):
        if self.serveur is None:
            texte, c = (f"Indisponible : {self.erreur_init}" if self.erreur_init else "Préparation…"), "danger"
        elif self.serveur.en_marche():
            n = sum(1 for t in self.serveur.connectes.values() if time.time() - t < 120)
            flux = sum(self.serveur.flux_ouverts.values())
            texte = f"● En marche · {n} téléphone(s) actif(s)" + (f" · {flux} vidéo(s) ouverte(s)" if flux else "")
            c = "succes"
        elif self.serveur.erreur:
            texte, c = f"● Erreur : {self.serveur.erreur}", "danger"
        else:
            texte, c = "● Arrêté", "texte3"
        self.lbl_etat.setText(texte)
        self.lbl_etat.setStyleSheet(f"color: {C[c]}; font-weight: 600;")
        self.lbl_serveur.setText("Les téléphones peuvent se connecter." if self.serveur and self.serveur.en_marche()
                                 else "Activez le serveur pour que les téléphones puissent se connecter.")
        self._rafraichir_relais()

    def _rafraichir_relais(self):
        if self.serveur is None or not self.cfg.get("fluxlite.relais"):
            texte, c = "● Désactivé : seulement sur le même réseau (WiFi).", "texte3"
        elif not self.serveur.en_marche():
            texte, c = "● En attente du serveur FluxLite.", "texte3"
        else:
            r = self.serveur.relais.resume()
            if r["etat"] == "connecte":
                origine = {"site": "relais du site", "nuage": "serveur Flux"}.get(r["source"], "votre relais")
                texte = (f"● Joignable par Internet · {origine} {r['adresse']}"
                         + (f" · {r['relayees']} connexion(s) relayée(s)" if r["relayees"] else ""))
                c = "succes"
            elif r["etat"] == "erreur":
                texte, c = f"● {r['message']}", "danger"
            else:
                texte, c = f"● {r['message'] or 'Connexion au relais…'}", "attention"
        self.lbl_relais.setText(texte)
        self.lbl_relais.setStyleSheet(f"color: {C[c]}; font-weight: 600;")
        if self.isVisible() and self.serveur is not None:
            self._rafraichir_enregistreur()

    def showEvent(self, e):
        super().showEvent(e)
        self.recharger()

    def recharger(self):
        if self.serveur is None:
            return
        self._rafraichir_enregistreur()
        i = self.onglets.currentIndex()
        if i == 0:
            self._charger_membres()
        elif i == 1:
            self._remplir_journal()
        else:
            self._remplir_sessions()
        if hasattr(self.fen, "maj_badge_fluxlite") and hasattr(self.fen, "nav"):
            self.fen.maj_badge_fluxlite()

    def nb_en_attente(self):
        return 0

    # --- enregistreur et propriétaire ---------------------------------------------------------------
    def _rafraichir_enregistreur(self):
        e = self.serveur.enregistreur
        statut = e.statut
        det = e.detenteur()
        lignes = [f"Serveur Flux : {er.STATUTS.get(statut, statut)}"]
        if e.derniere_erreur:
            lignes.append(f"Dernière erreur : {e.derniere_erreur}")
        if det:
            lignes.append(f"Détenteur : {det.get('nom')} ({det.get('email')})")
        elif statut == "attente":
            lignes.append("Bêta fermée : DMS Security doit activer ce PC avant qu'on puisse en prendre possession.")
        if e.acces is None and det:
            lignes.append("Hors ligne : les accès connus restent valables 24 h au plus.")
        self.lbl_enreg.setText("\n".join(lignes))
        code, expire = e.code_prise()
        if getattr(self, "_qr_prise", None) != (None if det else code):
            self._rafraichir_identite()          # le QR porte le code tant qu'il n'y a pas de propriétaire
        self.carte_code.setVisible(not det)
        if not det:
            self.lbl_code.setText(code or "…")
            self.lbl_code_aide.setText(
                ("Dans FluxLite 2 : « Ajouter un enregistreur » et scannez le QR code : vous devenez propriétaire, "
                 "rien à saisir. Ce code (aussi dans le QR) sert si vous l'ajoutez à la main ou depuis l'interface web. "
                 f"Valable une seule fois, jusqu'au {date_courte(expire)}. Tant que ce PC n'a pas de propriétaire, "
                 "ne montrez le QR code qu'au futur propriétaire."
                 if code else "Le code s'affiche dès que ce PC joint le serveur Flux."))
        self.b_inviter.setEnabled(bool(det))

    def _action(self, f, ok_texte="", apres=None):
        """Requête au serveur Flux hors du fil de l'interface, puis message et rechargement."""
        def succes(r):
            if ok_texte or (isinstance(r, dict) and r.get("message")):
                self.fen.toast(ok_texte or r.get("message"), "ok")
            if apres:
                apres(r)
            self.serveur.enregistreur.reveiller()
            QTimer.singleShot(1500, self.recharger)

        def erreur(texte):
            QMessageBox.warning(self, "Serveur Flux", texte)
        en_arriere_plan(f, succes, erreur)

    def _charger_membres(self):
        if self.serveur is None or not self.serveur.enregistreur.detenteur():
            self._membres = None
            self._remplir_membres()
            return
        en_arriere_plan(lambda: self.serveur.enregistreur.gerer_membres("liste"),
                        lambda d: (setattr(self, "_membres", d), self._remplir_membres()),
                        lambda _t: self._remplir_membres())

    def _remplir_membres(self):
        e = self.serveur.enregistreur
        if self._membres is not None:
            membres = self._membres.get("membres", [])
            invitations = self._membres.get("invitations", [])
        else:  # hors ligne : la dernière liste d'accès signée
            membres = [{"compte_id": m["id"], "id": m.get("membre_id"), "role": m["role"], "prenom": m.get("nom"),
                        "nom": "", "email": m.get("email"), "droits": m.get("droits", {}), "deux_facteurs": None}
                       for m in e.membres()]
            invitations = []
        connectes = {s["compte"]["id"] for s in self.serveur.sessions_ouvertes()}
        bloques = e.bloques
        lignes = [("membre", m) for m in membres] + [("invitation", i) for i in invitations]
        self.table.setRowCount(len(lignes))
        for r, (genre, m) in enumerate(lignes):
            if genre == "membre":
                etat = ("Bloqué" if m["compte_id"] in bloques else "En ligne" if m["compte_id"] in connectes else "—")
                valeurs = [er.ROLES.get(m["role"], m["role"]), f"{m.get('prenom', '')} {m.get('nom', '')}".strip(),
                           m.get("email", ""), resume_droits(m["role"], m["droits"]), resume_cameras(m["droits"]),
                           "—" if m.get("deux_facteurs") is None else ("Oui" if m["deux_facteurs"] else "Non"), etat]
            else:
                valeurs = [f"Invité ({er.ROLES.get(m['role'], m['role']).lower()})", "—", m["email"],
                           resume_droits(m["role"], m["droits"]), resume_cameras(m["droits"]), "—",
                           f"Invitation jusqu'au {date_courte(m['expire_le'])}"]
            for j, val in enumerate(valeurs):
                it = QTableWidgetItem(str(val))
                it.setData(Qt.ItemDataRole.UserRole, (genre, m))
                if j == 0 and m.get("role") == "detenteur":
                    it.setForeground(QColor(C["accent_vif"]))
                if j == 6 and val == "Bloqué":
                    it.setForeground(QColor(C["danger"]))
                self.table.setItem(r, j, it)
        self.onglets.setTabText(0, f"Propriétaire et accès ({len(membres)})")

    def _cameras(self):
        return [c["nom"] for c in self.fournisseur.cameras()]

    def _inviter(self):
        d = DialogueDroits(self, self._cameras())
        if d.exec() != QDialog.DialogCode.Accepted or not d.resultat:
            return
        mail, role, droits = d.resultat
        self._action(lambda: self.serveur.enregistreur.gerer_membres("inviter", email=mail, role=role, droits=droits))

    def _menu_membre(self, pos):
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 else None
        if it is None:
            return
        genre, m = it.data(Qt.ItemDataRole.UserRole)
        e = self.serveur.enregistreur
        menu = QMenu(self)
        if genre == "invitation":
            menu.addAction("Annuler l'invitation", lambda: self._action(
                lambda: e.gerer_membres("invitation_annuler", id=m["id"]), "Invitation annulée."))
        elif m["role"] == "detenteur":
            a = menu.addAction("Détenteur : changez-le avec « Réinitialiser la propriété » ou depuis FluxLite")
            a.setEnabled(False)
        else:
            if m.get("id"):
                menu.addAction("Modifier les droits…", lambda: self._modifier(m))
                menu.addAction("Retirer l'accès…", lambda: self._retirer(m))
            bloque = m["compte_id"] in e.bloques
            menu.addAction("Débloquer sur ce PC" if bloque else "Bloquer tout de suite sur ce PC",
                           lambda: self._bloquer(m, not bloque))
        menu.exec(self.table.viewport().mapToGlobal(pos) if pos is not None else self.cursor().pos())

    def _modifier(self, m):
        d = DialogueDroits(self, self._cameras(), m["droits"], m["role"], m["email"])
        if d.exec() != QDialog.DialogCode.Accepted or not d.resultat:
            return
        _, role, droits = d.resultat
        self._action(lambda: self.serveur.enregistreur.gerer_membres("modifier", membre_id=m["id"], role=role,
                                                                     droits=droits))

    def _retirer(self, m):
        if QMessageBox.question(self, "Retirer l'accès", f"Retirer l'accès de {m['email']} à ce PC Flux ?\nSes vidéos "
                                "ouvertes sont coupées dans les 30 secondes.") != QMessageBox.StandardButton.Yes:
            return
        self._action(lambda: self.serveur.enregistreur.gerer_membres("retirer", membre_id=m["id"]))

    def _bloquer(self, m, oui):
        self.serveur.enregistreur.bloquer(m["compte_id"], oui)
        if oui:
            self.serveur.fermer_sessions(m["compte_id"])
        self.fen.toast(f"{m['email']} {'bloqué' if oui else 'débloqué'} sur ce PC.", "ok")
        self._remplir_membres()

    def _reinitialiser_propriete(self):
        texte, ok = QInputDialog.getText(
            self, "Réinitialiser la propriété",
            "Tous les accès FluxLite à ce PC seront retirés (détenteur compris) et un nouveau code de prise de "
            "possession s'affichera. L'enregistrement continue.\n\nÀ faire en cas de revente, de départ du détenteur "
            "ou de compte perdu.\n\nTapez RÉINITIALISER pour confirmer :")
        if not ok or texte.strip().upper() not in ("RÉINITIALISER", "REINITIALISER"):
            return

        def faire():
            code = self.serveur.enregistreur.nouveau_code(reinitialiser=True)
            self.serveur.fermer_sessions()
            return code
        self._action(faire, "Propriété réinitialisée : un nouveau code est affiché.",
                     lambda _c: setattr(self, "_membres", None))

    # --- journal des accès et connectés ---------------------------------------------------------------
    def _remplir_journal(self):
        actions = {"connexion": "Connexion", "direct": "Vidéo en direct", "journal": "Journal", "photo": "Photo",
                   "reglage": "Réglage"}
        lignes = self.serveur.lire_journal_acces(1000)
        self.table_journal.setRowCount(len(lignes))
        for r, x in enumerate(lignes):
            for j, val in enumerate([datetime.fromtimestamp(x["t"]).strftime("%d/%m/%Y %H:%M:%S"),
                                     f"{x.get('nom') or ''} ({x.get('mail')})", er.ROLES.get(x.get("role"), ""),
                                     actions.get(x["action"], x["action"]), x.get("detail", "")]):
                self.table_journal.setItem(r, j, QTableWidgetItem(str(val)))

    def _remplir_sessions(self):
        sessions = self.serveur.sessions_ouvertes()
        self.table_sessions.setRowCount(len(sessions))
        for r, s_ in enumerate(sessions):
            c = s_["compte"]
            for j, val in enumerate([f"{c.get('prenom')} ({c.get('mail')})", er.ROLES.get(c["role"], c["role"]),
                                     s_.get("appareil") or "—", s_.get("ip") or "—", date_courte(s_["cree_le"]),
                                     date_courte(c.get("expire_le"))]):
                it = QTableWidgetItem(str(val))
                it.setData(Qt.ItemDataRole.UserRole, c["id"])
                self.table_sessions.setItem(r, j, it)
        self.onglets.setTabText(2, f"Connectés ({len(sessions)})")

    def _deconnecter_session(self):
        r = self.table_sessions.currentRow()
        it = self.table_sessions.item(r, 0) if r >= 0 else None
        if it is not None:
            self.serveur.fermer_sessions(it.data(Qt.ItemDataRole.UserRole))
            self._remplir_sessions()

    def _copier(self, texte):
        if texte:
            QGuiApplication.clipboard().setText(texte)
            self.fen.toast("Copié dans le presse-papiers.", "ok")
