"""Page FluxLite : relie les téléphones Android (application FluxLite) à ce PC.

À gauche : le serveur (marche/arrêt, adresses, clé du serveur et QR code d'appairage).
À droite : les comptes des clients (validation, entreprise, suspension, mot de passe, suppression) et les entreprises
(caméras visibles par chacune).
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
class DialogueCompte(QDialog):
    """Création d'un compte par le responsable (sans passer par le téléphone)."""

    def __init__(self, parent, entreprises, heures=72):
        super().__init__(parent)
        self.heures = heures
        self.setWindowTitle("Nouveau compte FluxLite")
        self.setMinimumWidth(420)
        v = QVBoxLayout(self)
        f = QFormLayout()
        self.prenom, self.nom, self.mail = QLineEdit(), QLineEdit(), QLineEdit()
        self.entreprise = QComboBox()
        self.entreprise.addItem("Aucune (aucune caméra visible)", None)
        for e in entreprises:
            self.entreprise.addItem(e["nom"], e["id"])
        self.mdp = QLineEdit(mot_de_passe_provisoire())
        self.mdp.setReadOnly(True)
        self.mdp.setFont(QFont("monospace", 13))
        b_copier = Bouton("Copier", "discret")
        b_copier.clicked.connect(lambda: (QGuiApplication.clipboard().setText(self.mdp.text()),
                                          b_copier.setText("Copié ✓")))
        b_autre = Bouton("Autre", "discret")
        b_autre.clicked.connect(lambda: (self.mdp.setText(mot_de_passe_provisoire()), b_copier.setText("Copier")))
        ligne_mdp = QHBoxLayout()
        ligne_mdp.addWidget(self.mdp, 1)
        ligne_mdp.addWidget(b_copier)
        ligne_mdp.addWidget(b_autre)
        self.pilotage = QCheckBox("Autoriser le pilotage à distance")
        self.pilotage.setToolTip(TEXTE_PILOTAGE)
        self.admin = QCheckBox("Administrateur de ce PC Flux")
        self.admin.setToolTip("Depuis FluxLite, il accepte les demandes de connexion, gère les comptes et crée des "
                              "mots de passe provisoires. Chaque action est notée dans le journal de Flux.")
        f.addRow("Prénom", self.prenom)
        f.addRow("Nom", self.nom)
        f.addRow("Mail", self.mail)
        f.addRow("Entreprise", self.entreprise)
        f.addRow("Mot de passe provisoire", ligne_mdp)
        f.addRow("", self.pilotage)
        f.addRow("", self.admin)
        v.addLayout(f)
        v.addWidget(etiquette(f"Communiquez ce mot de passe à la personne par un moyen sûr. Il est valable "
                              f"{heures} h (jusqu'au {fin_provisoire(heures)}) et ne sert qu'une fois : à sa première "
                              "connexion, FluxLite lui fait choisir son propre mot de passe. Majuscules, espaces et "
                              "tirets n'ont pas d'importance. Le compte est actif tout de suite."))
        self.lbl = etiquette("", "aide")
        self.lbl.setStyleSheet(f"color: {C['danger']};")
        v.addWidget(self.lbl)
        h = QHBoxLayout()
        h.addStretch(1)
        b0 = Bouton("Annuler")
        b0.clicked.connect(self.reject)
        b1 = Bouton("Créer le compte", "primaire")
        b1.clicked.connect(self._ok)
        h.addWidget(b0)
        h.addWidget(b1)
        v.addLayout(h)
        self.resultat = None

    def _ok(self):
        mail, mdp = self.mail.text().strip(), self.mdp.text()
        if not self.prenom.text().strip() or not self.nom.text().strip():
            self.lbl.setText("Indiquez le prénom et le nom.")
        elif not ms.RE_MAIL.match(mail):
            self.lbl.setText("Adresse mail invalide.")
        else:
            self.resultat = (mail, mdp, self.nom.text().strip(), self.prenom.text().strip(),
                             self.entreprise.currentData(), self.pilotage.isChecked(), self.admin.isChecked())
            self.accept()


class DialogueExportComptes(QDialog):
    """Choix des comptes à copier vers un autre PC Flux, et mot de passe du fichier."""

    def __init__(self, parent, comptes):
        super().__init__(parent)
        self.setWindowTitle("Transférer des comptes vers un autre PC Flux")
        self.setMinimumSize(520, 520)
        v = QVBoxLayout(self)
        v.addWidget(etiquette("Les comptes choisis sont copiés dans un fichier chiffré, avec leur mot de passe (sous "
                              "forme d'empreinte, jamais en clair), leur entreprise et leur droit de pilotage. Sur "
                              "l'autre PC Flux : page FluxLite › Transférer › Importer. Les personnes se connectent "
                              "ensuite avec le même mail et le même mot de passe, sans recréer de compte."))
        self.liste = QListWidget()
        for c in comptes:
            it = QListWidgetItem(f"{c['prenom']} {c['nom']} · {c['mail']}"
                                 + (f" · {c['entreprise']}" if c.get("entreprise") else "")
                                 + ("" if c["statut"] == "actif" else f" ({ms.STATUTS.get(c['statut'], c['statut'])})"))
            it.setData(Qt.ItemDataRole.UserRole, c["id"])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if c["statut"] == "actif" else Qt.CheckState.Unchecked)
            self.liste.addItem(it)
        v.addWidget(self.liste, 1)
        h = QHBoxLayout()
        for texte, etat in (("Tout cocher", Qt.CheckState.Checked), ("Tout décocher", Qt.CheckState.Unchecked)):
            b = Bouton(texte, "fantome")
            b.clicked.connect(lambda _=False, e=etat: [self.liste.item(i).setCheckState(e)
                                                      for i in range(self.liste.count())])
            h.addWidget(b)
        h.addStretch(1)
        v.addLayout(h)
        f = QFormLayout()
        self.mdp, self.mdp2 = QLineEdit(), QLineEdit()
        for c in (self.mdp, self.mdp2):
            c.setEchoMode(QLineEdit.EchoMode.Password)
        f.addRow("Mot de passe du fichier", self.mdp)
        f.addRow("Confirmer", self.mdp2)
        v.addLayout(f)
        v.addWidget(etiquette("Au moins 8 caractères. Il sera demandé à l'import : transmettez-le séparément du "
                              "fichier (par téléphone, par exemple)."))
        self.lbl = etiquette("", "aide")
        self.lbl.setStyleSheet(f"color: {C['danger']};")
        v.addWidget(self.lbl)
        h = QHBoxLayout()
        h.addStretch(1)
        b0 = Bouton("Annuler")
        b0.clicked.connect(self.reject)
        b1 = Bouton("Enregistrer le fichier…", "primaire", "telecharger")
        b1.clicked.connect(self._ok)
        h.addWidget(b0)
        h.addWidget(b1)
        v.addLayout(h)
        self.ids = []

    def _ok(self):
        self.ids = [self.liste.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.liste.count())
                    if self.liste.item(i).checkState() == Qt.CheckState.Checked]
        if not self.ids:
            self.lbl.setText("Cochez au moins un compte.")
        elif len(self.mdp.text()) < 8:
            self.lbl.setText("Le mot de passe du fichier doit faire au moins 8 caractères.")
        elif self.mdp.text() != self.mdp2.text():
            self.lbl.setText("Les deux mots de passe diffèrent.")
        else:
            self.accept()


class DialogueValidation(QDialog):
    def __init__(self, parent, compte, entreprises):
        super().__init__(parent)
        self.setWindowTitle("Valider le compte")
        self.setMinimumWidth(420)
        v = QVBoxLayout(self)
        t = QLabel(f"{compte['prenom']} {compte['nom']}")
        t.setObjectName("titre")
        v.addWidget(t)
        v.addWidget(etiquette(f"{compte['mail']}"
                              f"{' · société indiquée : ' + compte['societe'] if compte['societe'] else ''}"
                              f"\nInscrit le {date_courte(compte['cree_le'])}"
                              f"{' depuis ' + compte['appareil'] if compte.get('appareil') else ''}", "soustitre"))
        v.addSpacing(8)
        v.addWidget(QLabel("Rattacher à l'entreprise :"))
        self.combo = QComboBox()
        for e in entreprises:
            self.combo.addItem(e["nom"], e["id"])
        self.combo.addItem("➕ Nouvelle entreprise…", "nouvelle")
        if compte["societe"]:
            i = self.combo.findText(compte["societe"], Qt.MatchFlag.MatchFixedString)
            if i >= 0:
                self.combo.setCurrentIndex(i)
            elif not entreprises:
                self.combo.setCurrentIndex(self.combo.count() - 1)
        v.addWidget(self.combo)
        self.nouvelle = QLineEdit(compte["societe"])
        self.nouvelle.setPlaceholderText("Nom de la nouvelle entreprise")
        v.addWidget(self.nouvelle)
        self.combo.currentIndexChanged.connect(lambda *_: self.nouvelle.setVisible(self.combo.currentData() == "nouvelle"))
        self.nouvelle.setVisible(self.combo.currentData() == "nouvelle")
        v.addWidget(etiquette("Le compte verra seulement les caméras attribuées à cette entreprise (onglet "
                              "Entreprises)."))
        self.pilotage = QCheckBox("Autoriser le pilotage à distance")
        self.pilotage.setToolTip(TEXTE_PILOTAGE)
        v.addWidget(self.pilotage)
        h = QHBoxLayout()
        h.addStretch(1)
        b0 = Bouton("Annuler")
        b0.clicked.connect(self.reject)
        b1 = Bouton("Valider le compte", "primaire")
        b1.clicked.connect(self.accept)
        h.addWidget(b0)
        h.addWidget(b1)
        v.addLayout(h)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
class PageFluxLite(QWidget):
    def __init__(self, fen):
        super().__init__()
        self.fen, self.cfg = fen, fen.cfg
        self.serveur = None
        self.erreur_init = ""
        self.fournisseur = FournisseurCameras(fen.page_cameras)
        self.pilote = Pilote(self)
        self._entreprise_courante = None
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
            # Codes FluxLite (mot de passe oublié, double authentification) par les mails réglés dans Flux
            self.serveur.envoyer_mail = lambda a, sujet, corps: self.fen.mailer.envoyer(sujet, corps, destinataire=a)
            self.serveur.mail_pret = lambda: getattr(self.fen, "mailer", None) is not None and self.fen.mailer.pret()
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
        if niveau == "alerte_compte":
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
        v.addWidget(etiquette("Vos clients voient les caméras et reçoivent les alertes sur leur téléphone Android, "
                              "avec l'application FluxLite. Les échanges sont chiffrés de bout en bout et liés à la "
                              "clé de ce PC.", "soustitre"))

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

        # --- colonne comptes / entreprises ------------------------------------------
        self.onglets = QTabWidget()
        self.onglets.addTab(self._onglet_comptes(), "Comptes")
        self.onglets.addTab(self._onglet_entreprises(), "Entreprises")
        split.addWidget(self.onglets)
        split.setStretchFactor(1, 1)
        v.addWidget(split, 1)

    def _onglet_comptes(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        h = QHBoxLayout()
        self.filtre = QLineEdit()
        self.filtre.setPlaceholderText("Rechercher un nom, un mail, une entreprise…")
        self.filtre.textChanged.connect(self._remplir_comptes)
        h.addWidget(self.filtre, 1)
        self.b_valider = Bouton("Valider", "primaire")
        self.b_valider.clicked.connect(self._valider)
        h.addWidget(self.b_valider)
        b = Bouton("Nouveau compte", "discret", "plus")
        b.clicked.connect(self._nouveau_compte)
        h.addWidget(b)
        self.b_transfert = Bouton("Transférer", "discret", "reseau")
        self.b_transfert.setToolTip("Copier des comptes vers un autre PC Flux, ou importer ceux d'un autre PC : les "
                                    "personnes gardent leur mail et leur mot de passe.")
        self.b_transfert.clicked.connect(self._menu_transfert)
        h.addWidget(self.b_transfert)
        v.addLayout(h)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["Statut", "Prénom", "Nom", "Mail", "Entreprise", "Pilotage",
                                              "Société indiquée",
                                              "Dernière connexion", "Appareil"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu_compte)
        self.table.cellDoubleClicked.connect(lambda *_: self._menu_compte(None))
        self.table.itemSelectionChanged.connect(self._selection_compte)
        v.addWidget(self.table, 1)
        self.lbl_comptes = etiquette("Clic droit sur un compte : valider, changer d'entreprise, suspendre, "
                                     "réinitialiser le mot de passe, déconnecter, supprimer.")
        v.addWidget(self.lbl_comptes)
        return w

    def _onglet_entreprises(self):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 8, 0, 0)
        g = QVBoxLayout()
        self.liste_ent = QListWidget()
        self.liste_ent.setMaximumWidth(280)
        self.liste_ent.currentItemChanged.connect(lambda *_: self._entreprise_choisie())
        g.addWidget(self.liste_ent, 1)
        hb = QHBoxLayout()
        b = Bouton("Nouvelle", "primaire", "plus")
        b.clicked.connect(self._nouvelle_entreprise)
        hb.addWidget(b)
        self.b_ren_ent = Bouton("Renommer")
        self.b_ren_ent.clicked.connect(self._renommer_entreprise)
        hb.addWidget(self.b_ren_ent)
        self.b_sup_ent = Bouton("Supprimer", "danger")
        self.b_sup_ent.clicked.connect(self._supprimer_entreprise)
        hb.addWidget(self.b_sup_ent)
        g.addLayout(hb)
        h.addLayout(g)
        d = QVBoxLayout()
        self.lbl_ent = QLabel("Choisissez une entreprise")
        self.lbl_ent.setObjectName("titre")
        d.addWidget(self.lbl_ent)
        self.lbl_ent_info = etiquette("", "soustitre")
        d.addWidget(self.lbl_ent_info)
        self.chk_toutes = QCheckBox("Toutes les caméras, y compris celles ajoutées plus tard")
        self.chk_toutes.toggled.connect(self._cameras_entreprise_changees)
        d.addWidget(self.chk_toutes)
        s = QLabel("CAMÉRAS VISIBLES")
        s.setObjectName("section")
        d.addWidget(s)
        self.liste_cam = QListWidget()
        self.liste_cam.itemChanged.connect(lambda *_: self._cameras_entreprise_changees())
        d.addWidget(self.liste_cam, 1)
        d.addWidget(etiquette("Les comptes de l'entreprise voient ces caméras et reçoivent leurs alertes. Le "
                              "changement s'applique tout de suite, y compris aux vidéos déjà ouvertes."))
        h.addLayout(d, 1)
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
        self.qr.definir(self.serveur.lien(adresses, port))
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
        if self.isVisible() and self.serveur is not None and not self.table.hasFocus():
            self._remplir_comptes()

    def showEvent(self, e):
        super().showEvent(e)
        self.recharger()

    def recharger(self):
        if self.serveur is None:
            return
        self._remplir_comptes()
        self._remplir_entreprises()
        if hasattr(self.fen, "maj_badge_fluxlite") and hasattr(self.fen, "nav"):
            self.fen.maj_badge_fluxlite()

    def nb_en_attente(self):
        if self.serveur is None:
            return 0
        return sum(1 for c in self.serveur.comptes.comptes() if c["statut"] == "attente")

    # --- comptes ---------------------------------------------------------------------------
    def _remplir_comptes(self):
        if self.serveur is None:
            return
        selection = self._compte_selectionne()
        filtre = self.filtre.text().strip().lower()
        comptes = self.serveur.comptes.comptes()
        actifs = {cid for cid, t in self.serveur.connectes.items() if time.time() - t < 120}
        lignes = [c for c in comptes if not filtre or filtre in " ".join(
            str(c.get(k) or "") for k in ("prenom", "nom", "mail", "entreprise", "societe")).lower()]
        self.table.setRowCount(len(lignes))
        for i, c in enumerate(lignes):
            statut = ms.STATUTS.get(c["statut"], c["statut"]) + (" · en ligne" if c["id"] in actifs else "")
            if c.get("role") == "admin":
                statut += " · admin"
            if c.get("totp") or c.get("double_mail") or c.get("cles"):
                statut += " · 2FA"
            if c.get("provisoire_expire"):
                statut += (" · provisoire expiré" if c["provisoire_expire"] < time.time() else
                           f" · provisoire jusqu'au {date_courte(c['provisoire_expire'])}")
            valeurs = [statut, c["prenom"], c["nom"], c["mail"], c["entreprise"] or "—",
                       "Autorisé" if c.get("pilotage") else "—", c["societe"] or "—",
                       date_courte(c["derniere_connexion"]),
                       " · ".join(x for x in (c.get("appareil"), c.get("version_app")) if x) or "—"]
            for j, val in enumerate(valeurs):
                it = QTableWidgetItem(val)
                it.setData(Qt.ItemDataRole.UserRole, c["id"])
                if j == 0:
                    it.setForeground(QColor(C[COULEURS_STATUT.get(c["statut"], "texte2")]))
                self.table.setItem(i, j, it)
            if c["id"] == selection:
                self.table.selectRow(i)
        attente = sum(1 for c in comptes if c["statut"] == "attente")
        self.onglets.setTabText(0, f"Comptes ({len(comptes)})" + (f" · {attente} à valider" if attente else ""))
        self._selection_compte()

    def _compte_selectionne(self):
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 else None
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    def _selection_compte(self):
        cid = self._compte_selectionne()
        c = self.serveur.comptes.compte(cid) if (cid and self.serveur) else None
        self.b_valider.setEnabled(bool(c and c["statut"] == "attente"))

    def _menu_compte(self, pos):
        cid = self._compte_selectionne()
        if cid is None or self.serveur is None:
            return
        c = self.serveur.comptes.compte(cid)
        m = QMenu(self)
        if c["statut"] == "attente":
            m.addAction("Valider le compte…", self._valider)
        sous = m.addMenu("Entreprise")
        for e in self.serveur.comptes.entreprises():
            a = sous.addAction(e["nom"], lambda eid=e["id"]: self._changer_entreprise(cid, eid))
            a.setCheckable(True)
            a.setChecked(e["id"] == c["entreprise_id"])
        sous.addSeparator()
        sous.addAction("Aucune", lambda: self._changer_entreprise(cid, None))
        a = m.addAction("Autoriser le pilotage à distance",
                        lambda: self._pilotage(c, not c.get("pilotage")))
        a.setCheckable(True)
        a.setChecked(bool(c.get("pilotage")))
        a.setToolTip(TEXTE_PILOTAGE)
        if c["statut"] == "actif":
            m.addAction("Suspendre le compte", lambda: self._statut(cid, "suspendu"))
        elif c["statut"] == "suspendu":
            m.addAction("Réactiver le compte", lambda: self._statut(cid, "actif"))
        a = m.addAction("Administrateur de ce PC Flux", lambda: self._role(c, c.get("role") != "admin"))
        a.setCheckable(True)
        a.setChecked(c.get("role") == "admin")
        m.addSeparator()
        m.addAction("Réinitialiser le mot de passe…", lambda: self._reinitialiser(c))
        if c.get("totp") or c.get("double_mail") or self.serveur.comptes.cles_appareils(c["id"]):
            m.addAction("Retirer la double authentification…", lambda: self._retirer_2fa(c))
        m.addAction("Déconnecter tous ses appareils", lambda: self._deconnecter(c))
        m.addAction("Détails…", lambda: self._details(c))
        m.addSeparator()
        m.addAction("Supprimer le compte…", lambda: self._supprimer_compte(c))
        m.exec(self.table.viewport().mapToGlobal(pos) if pos is not None else self.cursor().pos())

    # --- transfert de comptes entre PC Flux --------------------------------------------------------
    def _menu_transfert(self):
        m = QMenu(self)
        m.addAction("Exporter des comptes vers un autre PC Flux…", self._exporter_comptes)
        m.addAction("Importer des comptes d'un autre PC Flux…", self._importer_comptes)
        m.exec(self.b_transfert.mapToGlobal(self.b_transfert.rect().bottomLeft()))

    def _exporter_comptes(self):
        from PySide6.QtWidgets import QFileDialog
        if self.serveur is None:
            return
        comptes = self.serveur.comptes.comptes()
        if not comptes:
            return self.fen.toast("Aucun compte à transférer.", "info")
        d = DialogueExportComptes(self, comptes)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        nom = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in self.serveur.nom).strip("-") or "Flux"
        chemin, _ = QFileDialog.getSaveFileName(
            self, "Enregistrer le transfert de comptes",
            os.path.join(os.path.expanduser("~"), f"comptes-{nom}-{datetime.now():%Y%m%d}{ms.EXTENSION_TRANSFERT}"),
            f"Transfert de comptes Flux (*{ms.EXTENSION_TRANSFERT})")
        if not chemin:
            return
        if not chemin.endswith(ms.EXTENSION_TRANSFERT):
            chemin += ms.EXTENSION_TRANSFERT
        try:
            octets = ms.exporter_comptes(self.serveur.comptes, d.ids, d.mdp.text(), self.serveur.nom)
            with open(chemin, "wb") as f:
                f.write(octets)
        except (OSError, ms.ErreurServeur) as e:
            return self.fen.toast(f"Export impossible : {e}", "erreur")
        self.fen.toast(f"{len(d.ids)} compte(s) exporté(s) dans {os.path.basename(chemin)}.", "ok")

    def _importer_comptes(self):
        from PySide6.QtWidgets import QFileDialog
        if self.serveur is None:
            return
        chemin, _ = QFileDialog.getOpenFileName(self, "Importer des comptes", os.path.expanduser("~"),
                                                f"Transfert de comptes Flux (*{ms.EXTENSION_TRANSFERT});;Tous (*)")
        if not chemin:
            return
        mdp, ok = QInputDialog.getText(self, "Importer des comptes", "Mot de passe du fichier :",
                                       QLineEdit.EchoMode.Password)
        if not ok:
            return
        try:
            with open(chemin, "rb") as f:
                donnees = ms.lire_transfert(f.read(), mdp)
        except (OSError, ms.ErreurServeur) as e:
            return self.fen.toast(f"Import impossible : {e}", "erreur")
        liste = donnees["comptes"]
        deja = [c for c in liste if self.serveur.comptes.compte_par_mail(str(c.get("mail", "")))]
        boite = QMessageBox(self)
        boite.setWindowTitle("Importer des comptes")
        boite.setText(f"{len(liste)} compte(s) venant de « {donnees.get('serveur') or 'un autre PC Flux'} »"
                      + (f", dont {len(deja)} déjà présent(s) ici." if deja else "."))
        boite.setInformativeText("Les entreprises manquantes sont créées sans caméra : choisissez ensuite leurs "
                                 "caméras dans l'onglet Entreprises.")
        b_aj = boite.addButton("Importer les nouveaux", QMessageBox.ButtonRole.AcceptRole)
        b_tout = boite.addButton("Importer et mettre à jour les existants", QMessageBox.ButtonRole.ApplyRole) \
            if deja else None
        boite.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
        boite.exec()
        if boite.clickedButton() not in (b_aj, b_tout) or boite.clickedButton() is None:
            return
        ajoutes, maj, ignores = ms.importer_comptes(self.serveur.comptes, donnees,
                                                    remplacer=boite.clickedButton() is b_tout)
        self._remplir_comptes()
        if hasattr(self, "_remplir_entreprises"):
            self._remplir_entreprises()
        self.fen.toast(f"Import terminé : {ajoutes} ajouté(s), {maj} mis à jour, {ignores} ignoré(s).", "ok")

    def _valider(self):
        cid = self._compte_selectionne()
        if cid is None:
            return
        c = self.serveur.comptes.compte(cid)
        d = DialogueValidation(self, c, self.serveur.comptes.entreprises())
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        eid = d.combo.currentData()
        try:
            if eid == "nouvelle":
                eid = self.serveur.comptes.creer_entreprise(d.nouvelle.text())
            self.serveur.comptes.modifier_compte(cid, statut="actif", entreprise_id=eid,
                                                 pilotage=int(d.pilotage.isChecked()))
        except ms.ErreurServeur as e:
            self.fen.toast(str(e), "erreur")
            return
        self.fen.toast(f"Compte de {c['prenom']} {c['nom']} validé.", "ok")
        self.recharger()
        if eid and not self.serveur.comptes.entreprise(eid)["cameras"] and \
                not self.serveur.comptes.entreprise(eid)["toutes"]:
            self.fen.toast("Cette entreprise n'a encore aucune caméra : choisissez-les dans l'onglet Entreprises.")

    def _changer_entreprise(self, cid, eid):
        self.serveur.comptes.modifier_compte(cid, entreprise_id=eid)
        self.recharger()

    def _pilotage(self, c, autoriser):
        if autoriser and QMessageBox.question(
                self, "Pilotage à distance", f"Autoriser {c['prenom']} {c['nom']} à piloter Flux ?\n\n{TEXTE_PILOTAGE}") \
                != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.modifier_compte(c["id"], pilotage=int(autoriser))
        self.recharger()

    def _statut(self, cid, statut):
        self.serveur.comptes.modifier_compte(cid, statut=statut)
        self.recharger()

    def _reinitialiser(self, c):
        mdp = mot_de_passe_provisoire()
        heures = int(self.cfg.get("fluxlite.provisoire_heures") or 72)
        if QMessageBox.question(self, "Réinitialiser le mot de passe",
                                f"Créer un mot de passe provisoire pour {c['prenom']} {c['nom']} ?\nSes appareils "
                                "seront déconnectés. Sa double authentification reste active.") \
                != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.changer_mot_de_passe(c["id"], mdp, provisoire_heures=heures)
        self.serveur.comptes.revoquer_sessions(c["id"])
        QGuiApplication.clipboard().setText(mdp)
        self.recharger()
        QMessageBox.information(self, "Mot de passe provisoire",
                                f"Mot de passe provisoire (copié dans le presse-papiers) :\n\n{mdp}\n\n"
                                f"Valable jusqu'au {fin_provisoire(heures)}, une seule fois : à sa connexion, "
                                "FluxLite lui fait choisir son propre mot de passe. Transmettez-le par un moyen sûr ; "
                                "il ne sera plus affiché.")

    def _role(self, c, admin):
        if admin and QMessageBox.question(
                self, "Administrateur",
                f"Nommer {c['prenom']} {c['nom']} administrateur de ce PC Flux ?\n\nDepuis FluxLite, il pourra accepter "
                "les demandes de connexion, suspendre ou réactiver des comptes, changer leur entreprise et leur droit "
                "de pilotage, et créer des mots de passe provisoires. Il ne pourra pas modifier les autres "
                "administrateurs. Chaque action est notée dans le journal de Flux.") != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.modifier_compte(c["id"], role="admin" if admin else "utilisateur")
        self.recharger()

    def _retirer_2fa(self, c):
        if QMessageBox.question(self, "Double authentification",
                                f"Retirer la double authentification de {c['prenom']} {c['nom']} (téléphone perdu, "
                                "appli d'authentification effacée…) ?\nSes appareils seront déconnectés ; il pourra "
                                "la réactiver dans FluxLite › Compte › Sécurité.") != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.retirer_deux_facteurs(c["id"])
        self.serveur.comptes.revoquer_sessions(c["id"])
        self.recharger()

    def _deconnecter(self, c):
        self.serveur.comptes.revoquer_sessions(c["id"])
        self.fen.toast(f"{c['prenom']} {c['nom']} : tous les appareils sont déconnectés.", "ok")

    def _details(self, c):
        sessions = self.serveur.comptes.sessions(c["id"])
        texte = (f"{c['prenom']} {c['nom']} — {c['mail']}\nStatut : {ms.STATUTS.get(c['statut'])}\n"
                 f"Entreprise : {c['entreprise'] or 'aucune'} (société indiquée : {c['societe'] or '—'})\n"
                 f"Pilotage à distance : {'autorisé' if c.get('pilotage') else 'non'}\n"
                 f"Rôle : {ms.ROLES.get(c.get('role') or 'utilisateur')}\n"
                 f"Double authentification : {', '.join(x for x, ok in (('appli', c.get('totp')), ('e-mail', c.get('double_mail')), ('clé du téléphone', self.serveur.comptes.cles_appareils(c['id']))) if ok) or 'non'}\n"
                 + (f"Mot de passe provisoire valable jusqu'au {date_courte(c['provisoire_expire'])}\n"
                    if c.get("provisoire_expire") else "") +
                 f"Créé le : {date_courte(c['cree_le'])}\n"
                 f"Conditions d'utilisation acceptées : version {c['cgu_version'] or '—'} le {date_courte(c['cgu_le'])}\n"
                 f"Dernière connexion : {date_courte(c['derniere_connexion'])} depuis {c['derniere_ip'] or '—'}\n"
                 f"Appareil : {c['appareil'] or '—'} · FluxLite {c['version_app'] or '—'}\n\n"
                 f"Sessions ouvertes : {len(sessions)}\n" +
                 "\n".join(f"  • {s['appareil'] or 'Appareil'} — {s['ip']} — actif {date_courte(s['activite'])}"
                           for s in sessions))
        QMessageBox.information(self, "Compte FluxLite", texte)

    def _supprimer_compte(self, c):
        if QMessageBox.question(self, "Supprimer le compte",
                                f"Supprimer définitivement le compte de {c['prenom']} {c['nom']} ({c['mail']}) ?") \
                != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.supprimer_compte(c["id"])
        self.recharger()

    def _nouveau_compte(self):
        if self.serveur is None:
            return
        heures = int(self.cfg.get("fluxlite.provisoire_heures") or 72)
        d = DialogueCompte(self, self.serveur.comptes.entreprises(), heures)
        if d.exec() != QDialog.DialogCode.Accepted or not d.resultat:
            return
        mail, mdp, nom, prenom, eid, pilotage, admin = d.resultat
        try:
            self.serveur.comptes.creer_compte(mail, mdp, nom, prenom, "", "actif", eid, pilotage=pilotage,
                                              provisoire_heures=heures, role="admin" if admin else "utilisateur")
        except ms.ErreurServeur as e:
            self.fen.toast(str(e), "erreur")
            return
        QGuiApplication.clipboard().setText(mdp)
        self.fen.toast(f"Compte créé pour {prenom} {nom}. Mot de passe copié dans le presse-papiers.", "ok")
        self.recharger()

    # --- entreprises ---------------------------------------------------------------------
    def _remplir_entreprises(self):
        courante = self._entreprise_courante
        self.liste_ent.blockSignals(True)
        self.liste_ent.clear()
        for e in self.serveur.comptes.entreprises():
            it = QListWidgetItem(f"{e['nom']}  ·  {e['nb']} compte{'s' if e['nb'] > 1 else ''}")
            it.setData(Qt.ItemDataRole.UserRole, e["id"])
            self.liste_ent.addItem(it)
            if e["id"] == courante:
                self.liste_ent.setCurrentItem(it)
        self.liste_ent.blockSignals(False)
        if self.liste_ent.currentItem() is None and self.liste_ent.count():
            self.liste_ent.setCurrentRow(0)
        self._entreprise_choisie()

    def _entreprise_choisie(self):
        it = self.liste_ent.currentItem()
        e = self.serveur.comptes.entreprise(it.data(Qt.ItemDataRole.UserRole)) if it and self.serveur else None
        self._entreprise_courante = e["id"] if e else None
        for w in (self.b_ren_ent, self.b_sup_ent, self.chk_toutes, self.liste_cam):
            w.setEnabled(e is not None)
        self._maj_bloquee = True
        self.liste_cam.clear()
        if e is None:
            self.lbl_ent.setText("Aucune entreprise" if not self.liste_ent.count() else "Choisissez une entreprise")
            self.lbl_ent_info.setText("Créez une entreprise pour chaque client (ex. « Magasin Centre »), puis "
                                      "choisissez les caméras qu'elle peut voir.")
            self.chk_toutes.setChecked(False)
            self._maj_bloquee = False
            return
        self.lbl_ent.setText(e["nom"])
        membres = [c for c in self.serveur.comptes.comptes() if c["entreprise_id"] == e["id"]]
        self.lbl_ent_info.setText(", ".join(f"{c['prenom']} {c['nom']}" for c in membres) or "Aucun compte pour "
                                  "l'instant.")
        self.chk_toutes.setChecked(e["toutes"])
        noms = self.fen.page_cameras.noms_cameras()
        for nom in noms + [n for n in e["cameras"] if n not in noms]:
            it = QListWidgetItem(nom if nom in noms else f"{nom} (caméra fermée)")
            it.setData(Qt.ItemDataRole.UserRole, nom)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if (e["toutes"] or nom in e["cameras"]) else Qt.CheckState.Unchecked)
            if e["toutes"]:
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.liste_cam.addItem(it)
        self._maj_bloquee = False

    def _cameras_entreprise_changees(self):
        if self._maj_bloquee or self._entreprise_courante is None:
            return
        cams = [self.liste_cam.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.liste_cam.count())
                if self.liste_cam.item(i).checkState() == Qt.CheckState.Checked]
        toutes = self.chk_toutes.isChecked()
        e = self.serveur.comptes.entreprise(self._entreprise_courante)
        if toutes and not e["toutes"]:
            cams = e["cameras"]  # garder la sélection précédente si on décoche « toutes » plus tard
        self.serveur.comptes.modifier_entreprise(self._entreprise_courante, cameras=cams, toutes=toutes)
        if toutes != e["toutes"]:
            self._entreprise_choisie()

    def _nouvelle_entreprise(self):
        nom, ok = QInputDialog.getText(self, "Nouvelle entreprise", "Nom de l'entreprise (client) :")
        if not ok or not nom.strip():
            return
        try:
            self._entreprise_courante = self.serveur.comptes.creer_entreprise(nom)
        except ms.ErreurServeur as e:
            self.fen.toast(str(e), "erreur")
            return
        self.recharger()

    def _renommer_entreprise(self):
        e = self.serveur.comptes.entreprise(self._entreprise_courante) if self._entreprise_courante else None
        if not e:
            return
        nom, ok = QInputDialog.getText(self, "Renommer l'entreprise", "Nouveau nom :", text=e["nom"])
        if ok and nom.strip():
            try:
                self.serveur.comptes.modifier_entreprise(e["id"], nom=nom)
            except ms.ErreurServeur as ex:
                self.fen.toast(str(ex), "erreur")
            self.recharger()

    def _supprimer_entreprise(self):
        e = self.serveur.comptes.entreprise(self._entreprise_courante) if self._entreprise_courante else None
        if not e:
            return
        if QMessageBox.question(self, "Supprimer l'entreprise",
                                f"Supprimer « {e['nom']} » ? Ses comptes sont gardés mais ne verront plus aucune "
                                "caméra.") != QMessageBox.StandardButton.Yes:
            return
        self.serveur.comptes.supprimer_entreprise(e["id"])
        self._entreprise_courante = None
        self.recharger()

    def _copier(self, texte):
        if texte:
            QGuiApplication.clipboard().setText(texte)
            self.fen.toast("Copié dans le presse-papiers.", "ok")
