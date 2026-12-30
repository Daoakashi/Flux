"""Fenêtre principale de Flux, écran de démarrage et lancement de l'application."""

import os
import queue
import sys
import time
from datetime import datetime

import shiboken6
from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, QRectF, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QLinearGradient, QPainter, QPainterPath, QShortcut
from PySide6.QtWidgets import (QApplication, QDialog, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QMainWindow,
                               QProgressBar, QStackedWidget, QStatusBar, QTextBrowser, QVBoxLayout,
                               QWidget)

from . import theme
from .base import ouvrir_base
from . import config as module_config
from .config import DOSSIER_MODELES, FICHIER_BASE, RACINE, Config, identite, niveau_effectif
from .page_cameras import PageCameras
from .page_journal import PageJournal
from .page_lecteur import PageLecteur
from .page_mobile import PageFluxLite
from .page_personnes import PagePersonnes
from .page_reglages import PageReglages
from .notifications import Notifieur
from .sources import PREFIXE_MAIL_OK, Mailer, slug
from .taches import Tache, en_arriere_plan
from .theme import C, T, couleur, dessiner_logo, icone_application, police, regler_logo
from .widgets import Bouton, BoutonNav, Logo, Toasts, etiquette
from .feedback import CREDITS_IA
from . import vision
from . import kiosque
from . import verrou

PAGES = [("cameras", "Caméras", "cameras"), ("lecteur", "Lecteur", "lecteur"), ("personnes", "Personnes", "personnes"),
         ("journal", "Journal", "journal"), ("frequentation", "Fréquentation", "frequentation"),
         ("mobile", "FluxLite", "telephone"), ("telesurveillance", "Télésurveillance", "bouclier"),
         ("plugins", "Plugins", "plugin"), ("reglages", "Réglages", "reglages")]


# ---------------------------------------------------------------------------
# Écran de démarrage
# ---------------------------------------------------------------------------
class Chargement(QObject):
    etape = Signal(str, float)
    fini = Signal(object)


class EcranDemarrage(QWidget):
    """Logo animé, nom, version et progression réelle du chargement (matériel, base, modèles)."""

    def __init__(self, ident=None):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.SplashScreen)
        self.ident = ident or identite()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(560, 340)
        self.texte = "Démarrage…"
        self.avance = 0.0
        self.cible = 0.0
        self.phase = 0.0
        self.t0 = time.time()
        self._t = QTimer(self)
        self._t.setInterval(16)
        self._t.timeout.connect(self._tic)
        self._t.start()
        ecran = QApplication.primaryScreen().availableGeometry()
        self.move(ecran.center().x() - self.width() // 2, ecran.center().y() - self.height() // 2)

    def _tic(self):
        self.phase += 0.06 if T.animations else 0
        self.avance += (self.cible - self.avance) * (0.12 if T.animations else 1)
        self.update()

    def etape(self, texte, avance):
        self.texte, self.cible = texte, avance

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(10, 10, -10, -10)
        for i in range(10, 0, -1):  # ombre douce
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 5))
            p.drawRoundedRect(r.adjusted(-i, -i + 4, i, i + 4), 22 + i, 22 + i)
        g = QLinearGradient(r.topLeft(), r.bottomRight())
        if T.theme == "sombre":
            g.setColorAt(0, QColor("#0E1A2E"))
            g.setColorAt(1, QColor("#081120"))
        else:
            g.setColorAt(0, QColor("#FFFFFF"))
            g.setColorAt(1, QColor("#EAF1FB"))
        chemin = QPainterPath()
        chemin.addRoundedRect(r, 22, 22)
        p.fillPath(chemin, g)
        p.setPen(couleur("trait"))
        p.drawPath(chemin)
        # apparition : léger glissé du logo
        a = min(1.0, (time.time() - self.t0) / 0.6) if T.animations else 1.0
        a = 1 - (1 - a) ** 3
        logo = QRectF(r.left() + 44, r.top() + 58 + 12 * (1 - a), 92, 92)
        p.setOpacity(a)
        dessiner_logo(p, logo, self.phase)
        p.setPen(couleur("texte"))
        p.setFont(police(52 if len(self.ident["nom"]) <= 8 else max(26, 52 - 3 * (len(self.ident["nom"]) - 8)), True))
        p.drawText(QRectF(logo.right() + 26, logo.top() - 4, r.right() - logo.right() - 40, 64), Qt.AlignmentFlag.AlignLeft |
                   Qt.AlignmentFlag.AlignVCenter, self.ident["nom"])
        p.setPen(couleur("texte2"))
        p.setFont(police(15))
        p.drawText(QRectF(logo.right() + 28, logo.top() + 58, r.right() - logo.right() - 40, 30), Qt.AlignmentFlag.AlignLeft |
                   Qt.AlignmentFlag.AlignVCenter, self.ident["sous_titre"])
        p.setOpacity(1)
        # progression
        barre = QRectF(r.left() + 44, r.bottom() - 70, r.width() - 88, 4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(couleur("trait"))
        p.drawRoundedRect(barre, 2, 2)
        p.setBrush(couleur("accent"))
        p.drawRoundedRect(QRectF(barre.left(), barre.top(), barre.width() * max(0.02, self.avance), 4), 2, 2)
        p.setPen(couleur("texte2"))
        p.setFont(police(12))
        p.drawText(QRectF(barre.left(), barre.bottom() + 10, barre.width() - 60, 22),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.texte)
        p.setPen(couleur("texte3"))
        p.drawText(QRectF(barre.left(), barre.bottom() + 10, barre.width(), 22),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.ident["texte_version"])

    def disparaitre(self, apres=None):
        self._fondu = QPropertyAnimation(self, b"windowOpacity", self)
        self._fondu.setDuration(T.ms(320))
        self._fondu.setStartValue(1.0)
        self._fondu.setEndValue(0.0)
        self._fondu.setEasingCurve(QEasingCurve.Type.InCubic)
        self._fondu.finished.connect(lambda: (self.close(), apres and apres()))
        self._fondu.start()
        if not T.animations:
            self.close()


def charger(signal_etape, cfg):
    """Préparation en arrière-plan pendant l'écran de démarrage."""
    debut = time.time()
    signal_etape("Ouverture de la base de données…", 0.15)
    base, abimee = ouvrir_base(FICHIER_BASE)
    if abimee:
        cfg.avertissement = " ".join(x for x in (cfg.avertissement, abimee) if x)
    base.purger(cfg.get("base.retention"))
    signal_etape("Détection de la carte graphique…", 0.35)
    info = vision.info_appareil()  # importe PyTorch : la partie la plus longue
    signal_etape(f"Calcul sur : {info['nom']}", 0.7)
    signal_etape("Chargement du moteur de détection…", 0.8)
    try:
        import ultralytics  # noqa: F401  (préchauffe l'import, les caméras démarrent ensuite plus vite)
        vision.sans_statistiques()
    except Exception:  # noqa: BLE001
        pass
    os.makedirs(DOSSIER_MODELES, exist_ok=True)
    presents = [f for f in os.listdir(DOSSIER_MODELES) if f.endswith((".pt", ".onnx", ".engine"))]
    signal_etape(f"{len(presents)} modèle(s) prêt(s)", 0.95)
    time.sleep(0.25)
    signal_etape("Prêt", 1.0)
    reste = (cfg.get("developpeur.duree_demarrage") if cfg.get("developpeur.actif") else 0) - (time.time() - debut)
    if reste > 0:
        time.sleep(reste)
    return base, info


# ---------------------------------------------------------------------------
# Fenêtre principale
# ---------------------------------------------------------------------------
class DialogueKiosque(QDialog):
    """Code administrateur pour quitter le mode kiosque. Trois erreurs : la fenêtre se ferme."""

    def __init__(self, fen, titre="Quitter le mode kiosque", texte=None, bouton="Quitter le kiosque"):
        from PySide6.QtWidgets import QLineEdit
        super().__init__(fen)
        self.fen = fen
        self.setWindowTitle(titre)
        self.setMinimumWidth(400)
        self.essais = 0
        v = QVBoxLayout(self)
        v.setContentsMargins(22, 20, 22, 18)
        v.setSpacing(10)
        t = QLabel(titre)
        t.setObjectName("titre")
        v.addWidget(t)
        v.addWidget(etiquette(texte or "Flux va se fermer et le PC reviendra à l'écran de connexion. Tapez le code "
                                       "administrateur choisi lors de l'activation du kiosque."))
        self.code = QLineEdit()
        self.code.setEchoMode(QLineEdit.EchoMode.Password)
        self.code.setPlaceholderText("Code administrateur")
        v.addWidget(self.code)
        self.lbl = etiquette("", "aide")
        self.lbl.setStyleSheet(f"color: {C['danger']};")
        v.addWidget(self.lbl)
        h = QHBoxLayout()
        h.addStretch(1)
        b0 = Bouton("Annuler")
        b0.clicked.connect(self.reject)
        b0.setAutoDefault(False)
        b1 = Bouton(bouton, "primaire")
        b1.setDefault(True)  # Entrée valide (une seule fois)
        b1.clicked.connect(self._ok)
        h.addWidget(b0)
        h.addWidget(b1)
        v.addLayout(h)
        self.code.setFocus()

    def _ok(self):
        if verrou.verifier(self.code.text()):  # même code que le verrouillage de l'écran
            self.accept()
            return
        self.essais += 1
        self.fen.cfg_journal_kiosque("Tentative de sortie du kiosque : code incorrect")
        self.code.clear()
        if self.essais >= 3:
            self.fen.toast("Code incorrect.", "erreur")
            self.reject()
        else:
            self.lbl.setText(f"Code incorrect ({3 - self.essais} essai{'s' if self.essais < 2 else ''} restant"
                             f"{'s' if self.essais < 2 else ''}).")


class APropos(QDialog):
    def __init__(self, fen):
        super().__init__(fen)
        self.fen = fen
        ident = identite(fen.cfg)
        self.setWindowTitle(f"À propos de {ident['nom']}")
        self.setMinimumSize(720, 540)
        v = QVBoxLayout(self)
        v.setContentsMargins(28, 26, 28, 22)
        v.setSpacing(8)
        h = QHBoxLayout()
        lg = Logo(64)
        h.addWidget(lg)
        h.addSpacing(12)
        b = QVBoxLayout()
        t = QLabel(ident["nom"])
        t.setObjectName("grand")
        b.addWidget(t)
        tv = ident["texte_version"]
        self.lbl_version = QLabel(f"{tv[0].upper() + tv[1:]} · {ident['sous_titre'].lower()}")
        self.lbl_version.setObjectName("soustitre")
        self.lbl_version.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_version.mousePressEvent = self._clic_version
        self._clics = []
        b.addWidget(self.lbl_version)
        h.addLayout(b, 1)
        v.addLayout(h)
        v.addSpacing(10)
        info = fen.info_appareil or {}
        s = fen.base.statistiques()
        lignes = [
            ("Calcul", info.get("nom", "en cours de détection…")),
            ("PyTorch", info.get("torch") or "—"),
            ("Base", f"{s['personnes']} personnes, {s['visages']} visages, {s['actions']} actions"),
            ("Dossier", RACINE),
            ("Modèles", "YOLO26 / YOLO11 / RT-DETR (Ultralytics), YuNet et SFace (OpenCV), HSEmotion, RapidOCR"),
        ]
        for k, val in lignes:
            l = QHBoxLayout()
            a = QLabel(k)
            a.setFixedWidth(90)
            a.setObjectName("soustitre")
            l.addWidget(a)
            l.addWidget(etiquette(val, "", True), 1)
            v.addLayout(l)
        v.addSpacing(8)
        v.addWidget(etiquette("Les visages et les plaques sont des données personnelles : informez les personnes filmées "
                              "et respectez les règles de conservation applicables (RGPD)."))
        v.addWidget(etiquette("© 2026 DMS Security · logiciel libre sous licence GNU AGPL-3.0 (textes dans le dossier "
                              "« juridique »). Flux a été conçu et développé avec l'aide d'outils d'intelligence "
                              "artificielle (assistant de programmation), sous la direction et la vérification de son "
                              "auteur. Les analyses d'images tournent sur ce PC : aucune image n'est envoyée à un "
                              "service d'IA."))
        v.addWidget(etiquette(CREDITS_IA))
        h2 = QHBoxLayout()
        bo = Bouton("Ouvrir le dossier", "discret", "dossier")
        bo.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(RACINE)))
        h2.addWidget(bo)
        bn = Bouton("Nouveautés", "discret")
        bn.clicked.connect(lambda: DialogueNouveautes(self).exec())
        h2.addWidget(bn)
        bm = Bouton("Mises à jour", "discret")
        bm.clicked.connect(lambda: fen.verifier_mises_a_jour(manuel=True))
        h2.addWidget(bm)
        bfb = Bouton("Feedback", "discret", "message")
        bfb.clicked.connect(lambda: (self.accept(), fen.feedback()))
        h2.addWidget(bfb)
        from .mise_a_jour import depot
        d = depot(fen.cfg)
        if d:
            bg = Bouton("GitHub", "discret", "lien")
            bg.setToolTip(f"https://github.com/{d}")
            bg.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(f"https://github.com/{d}")))
            h2.addWidget(bg)
        if fen.kiosque:  # pour les postes sans clavier : Ctrl+Alt+Maj+Q n'est pas accessible à la souris
            bk = Bouton("Quitter le kiosque", "discret")
            bk.setToolTip("Demande le code administrateur (le clavier visuel permet de le saisir à la souris)")
            bk.clicked.connect(lambda: (self.accept(), QTimer.singleShot(0, fen.quitter_kiosque)))
            h2.addWidget(bk)
        h2.addStretch(1)
        bf = Bouton("Fermer", "primaire")
        bf.clicked.connect(self.accept)
        h2.addWidget(bf)
        v.addSpacing(8)
        v.addLayout(h2)
        self.adjustSize()


    def _clic_version(self, _e):
        """Sept clics rapides sur la version : active ou désactive le mode développeur."""
        maintenant = time.time()
        self._clics = [t for t in self._clics if maintenant - t < 3] + [maintenant]
        cfg = self.fen.cfg
        reste = 7 - len(self._clics)
        if reste <= 0:
            self._clics = []
            actif = not cfg.get("developpeur.actif")
            cfg.set("developpeur.actif", actif)
            self.fen.toast("Mode développeur activé : Réglages › Développeur." if actif
                           else "Mode développeur désactivé.", "ok")
        elif reste <= 3:
            self.fen.toast(f"Encore {reste} clic(s) pour {'quitter' if cfg.get('developpeur.actif') else 'activer'} "
                           "le mode développeur.")


class DialogueNouveautes(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Nouveautés")
        self.resize(640, 560)
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 18, 20, 14)
        t = QTextBrowser()
        t.setOpenExternalLinks(True)
        try:
            with open(os.path.join(RACINE, "CHANGELOG.txt"), encoding="utf-8") as f:
                texte = f.read()
        except OSError:
            texte = "Journal des modifications introuvable (CHANGELOG.txt)."
        t.setPlainText(texte)
        v.addWidget(t, 1)
        h = QHBoxLayout()
        h.addStretch(1)
        b = Bouton("Fermer", "primaire")
        b.clicked.connect(self.accept)
        h.addWidget(b)
        v.addLayout(h)


class DialogueMaj(QDialog):
    """Nouvelle version disponible : notes, installation avec progression, redémarrage."""

    def __init__(self, fen, info):
        super().__init__(fen)
        self.fen, self.info = fen, info
        self.setWindowTitle("Mise à jour disponible")
        self.resize(620, 520)
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 22, 24, 16)
        v.setSpacing(10)
        t = QLabel(f"{identite(fen.cfg)['nom']} {info['libelle']} est disponible")
        t.setObjectName("titre")
        v.addWidget(t)
        v.addWidget(etiquette(f"Version installée : {module_config.libelle_version(module_config.APP_VERSION, module_config.APP_CANAL)}"
                              + (f" · publiée le {info['date'][:10]}" if info.get("date") else "")))
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(info.get("notes") or "_Pas de notes pour cette version._")
        v.addWidget(notes, 1)
        self.barre = QProgressBar()
        self.barre.setRange(0, 1000)
        self.barre.setTextVisible(False)
        self.barre.setFixedHeight(6)
        self.barre.hide()
        v.addWidget(self.barre)
        self.etat = etiquette("Vos réglages, la base de données et les modèles sont conservés ; le code actuel est "
                              "sauvegardé avant l'installation.")
        v.addWidget(self.etat)
        h = QHBoxLayout()
        self.b_ignorer = Bouton("Ignorer cette version", "fantome")
        self.b_ignorer.clicked.connect(self._ignorer)
        h.addWidget(self.b_ignorer)
        if str(info.get("page", "")).startswith("https://github.com/") and not getattr(fen, "kiosque", False):
            b = Bouton("Voir sur GitHub", "discret")
            b.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(info["page"])))
            h.addWidget(b)
        h.addStretch(1)
        self.b_plus_tard = Bouton("Plus tard", "discret")
        self.b_plus_tard.clicked.connect(self.reject)
        h.addWidget(self.b_plus_tard)
        self.b_installer = Bouton("Installer", "primaire")
        self.b_installer.clicked.connect(self._installer)
        h.addWidget(self.b_installer)
        v.addLayout(h)

    def _ignorer(self):
        self.fen.cfg.set("maj.ignoree", self.info["version"])
        self.reject()

    def _installer(self):
        from . import mise_a_jour
        for b in (self.b_installer, self.b_ignorer, self.b_plus_tard):
            b.setEnabled(False)
        self.barre.show()
        ch = Chargement()
        ch.etape.connect(lambda texte, a: (self.etat.setText(texte), self.barre.setValue(int(a * 1000))))
        self._ch = ch
        t = Tache(mise_a_jour.installer, self.fen.cfg, self.info, progression=ch.etape.emit)
        t.fini.connect(self._installe)
        t.echec.connect(self._echec)
        self._tache = t.lancer()

    def _echec(self, msg):
        self.etat.setText(f"Échec de la mise à jour : {msg}. Rien n'a été modifié si l'erreur est survenue avant "
                          "l'installation des fichiers ; sinon restaurez la sauvegarde du dossier « sauvegardes ».")
        self.etat.setStyleSheet(f"color: {C['danger']};")
        self.b_plus_tard.setEnabled(True)
        self.b_plus_tard.setText("Fermer")

    def _installe(self, res):
        self.b_plus_tard.setEnabled(True)
        self.b_plus_tard.setText("Redémarrer plus tard")
        texte = f"Version {res['version']} installée ({res['fichiers']} fichiers)."
        if res["dependances"]:
            # nouveaux modules : installés ici même, sans installer.bat (indispensable en mode kiosque)
            from . import mise_a_jour
            self.b_plus_tard.setEnabled(False)
            self.etat.setText(texte + " Installation des nouveaux modules…")
            self.barre.setValue(0)
            ch = Chargement()
            ch.etape.connect(lambda t_, a: (self.etat.setText(f"{texte} {t_}"), self.barre.setValue(int(a * 1000))))
            self._ch = ch
            t = Tache(mise_a_jour.installer_dependances, progression=ch.etape.emit)
            t.fini.connect(lambda r: self._modules_installes(texte, r, None))
            t.echec.connect(lambda e: self._modules_installes(texte, None, e))
            self._tache_dep = t.lancer()
            return
        self._pret(texte)

    def _modules_installes(self, texte, resume, erreur):
        self.b_plus_tard.setEnabled(True)
        if erreur:
            self.fen.log_systeme(f"Mise à jour : modules non installés ({erreur}). Nouvel essai au prochain démarrage.",
                                 "erreur")
            texte += (f" Les nouveaux modules n'ont pas pu être installés ({erreur}). Flux réessaiera tout seul au "
                      "prochain démarrage ; les fonctions qui en dépendent attendront.")
            self.etat.setStyleSheet(f"color: {C['attention']};")
        else:
            self.fen.log_systeme(f"Mise à jour : nouveaux modules installés. {resume}", "ok")
            texte += " Nouveaux modules installés."
        self.barre.setValue(1000)
        self._pret(texte)

    def _pret(self, texte):
        self.etat.setText(texte + " Redémarrez Flux pour l'utiliser.")
        self.b_installer.setText("Redémarrer maintenant")
        self.b_installer.setEnabled(True)
        self.b_installer.clicked.disconnect()
        self.b_installer.clicked.connect(self.fen.redemarrer)


class FenetrePrincipale(QMainWindow):
    signal_disque = Signal()  # le ménage du disque est terminé (pour rafraîchir Réglages › Espace disque)

    def __init__(self, cfg, base, info=None):
        super().__init__()
        self.cfg, self.base = cfg, base
        self.kiosque = kiosque.actif()
        self._sortie_kiosque = False
        self.info_appareil = info or {}
        from . import affichage
        affichage.installer(QApplication.instance())
        from .alarme import Alarme
        self.alarme = Alarme(cfg)
        from .clavier import GestionClavier
        self.clavier = GestionClavier(QApplication.instance(), cfg, self)
        self.setWindowIcon(icone_application())
        # Assez petit pour un portable 1366 × 768 agrandi à 125-150 % : les pages s'adaptent (barre réduite,
        # options sous la vidéo, barres d'outils sur deux lignes).
        self.setMinimumSize(760, 520)
        self.evenements = queue.Queue()
        self.mailer = Mailer(cfg, self.log_systeme)
        self.mailer.start()
        self.notifieur = Notifieur(cfg, self.log_systeme)
        self.notifieur.start()
        from .reprise import FileReprise
        self.reprise_serveur = FileReprise("serveur", self._refaire_serveur, self.log_systeme)
        self.cats_notifier = []
        self.categories_changees()
        self.etat_maj = ""
        self.cameras_au_redemarrage = False
        self.dernier_mail, self.supprimees = {}, {}
        self.index_journal_envoye = 0
        self.dernier_envoi_journal = time.time()
        self._derniere_erreur = None
        self._anims_pages = {}
        self._alertes_non_vues = 0
        self._application_prevue = False

        self._construire()
        self.toasts = Toasts(self.centralWidget())
        self.page_cameras.restaurer()
        self.page_mobile.initialiser()
        self.aller("cameras")
        self.maj_badge_fluxlite()
        self._geometrie()
        self.setWindowOpacity(cfg.get("apparence.opacite") / 100)
        cfg.abonner(self._reglage_change)
        self._raccourcis()
        # verrouillage de l'écran après inactivité (code administrateur, le même que pour le kiosque)
        self.verrou = verrou.Verrou(self)
        if cfg.avertissement:  # réglages ou base repris d'une copie : à dire clairement, une fois l'interface prête
            message = cfg.avertissement
            self.log_systeme(message, "erreur")
            QTimer.singleShot(1500, lambda: self.toasts.montrer(message, "erreur", 30000))
        if cfg.get("verrouillage.actif") and not verrou.code_defini():
            QTimer.singleShot(4000, lambda: self.toast(
                "Verrouillage de l'écran inactif : définissez le code administrateur (Réglages › Verrouillage de l'écran).",
                "info"))
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._rafraichir)
        self._timer.start()
        self._timer_stats = QTimer(self)
        self._timer_stats.setInterval(2000)
        self._timer_stats.timeout.connect(self._maj_barre_etat)
        self._timer_stats.start()
        self._maj_barre_etat()
        self.appliquer_identite()
        if cfg.get("maj.auto"):
            QTimer.singleShot(4000, lambda: self.verifier_mises_a_jour(manuel=False))
        # Flux tourne souvent des semaines sans redémarrer (kiosque, PC de magasin) : nouvelle recherche toutes les
        # 12 heures, sans fenêtre (seulement l'indication dans la barre d'état et une notification).
        self._timer_maj = QTimer(self)
        self._timer_maj.setInterval(12 * 3600 * 1000)
        self._timer_maj.timeout.connect(lambda: self.cfg.get("maj.auto") and self.verifier_mises_a_jour(periodique=True))
        self._timer_maj.start()
        from . import clips
        self._tache_purge = Tache(clips.purger, os.path.join(cfg.dossier_sortie(), "videos"),
                                  cfg.get("clips.conservation")).lancer()
        # Indicateur réseau (WiFi / câble) de la barre d'état
        self._timer_reseau = QTimer(self)
        self._timer_reseau.timeout.connect(self.maj_reseau)
        self._timer_reseau.start(30 * 1000)
        QTimer.singleShot(2000, self.maj_reseau)
        # Limite d'espace disque : les plus anciens enregistrements partent en premier
        self._timer_disque = QTimer(self)
        self._timer_disque.timeout.connect(self.menage_disque)
        self._timer_disque.start(max(1, int(cfg.get("stockage.intervalle") or 10)) * 60 * 1000)
        QTimer.singleShot(60 * 1000, self.menage_disque)
        m = cfg.section("mail")
        if m["actif"] and m["utilisateur"] and not m["mot_de_passe"]:
            self.log_systeme("Mails activés, mais le mot de passe n'est pas mémorisé : ressaisissez-le dans "
                             "Réglages › Alertes et mail.", "erreur")
        if int(__import__("cv2").__version__.split(".")[0]) >= 5:
            self.log_systeme("OpenCV 5 détecté : certaines fonctions ne sont pas encore compatibles. Installez la "
                             "version 4 avec : pip install \"opencv-python>=4.10,<5\"", "erreur")
        if not self.info_appareil:
            t = Tache(vision.info_appareil)
            t.fini.connect(self._info_recue)
            self._tache_info = t.lancer()

    # --- construction --------------------------------------------------------------
    def _construire(self):
        central = QWidget()
        central.setObjectName("fond")
        self.setCentralWidget(central)
        h = QHBoxLayout(central)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        self.barre = QWidget()
        self.barre.setObjectName("panneau")
        bv = QVBoxLayout(self.barre)
        bv.setContentsMargins(10, 16, 10, 14)
        bv.setSpacing(4)
        marque = QHBoxLayout()
        marque.setContentsMargins(8, 0, 0, 0)
        self.logo = Logo(34)
        marque.addWidget(self.logo)
        self.lbl_marque = QLabel(identite(self.cfg)["nom"])
        self.lbl_marque.setStyleSheet(f"font-size: {T.taille + 9}px; font-weight: 700;")
        marque.addWidget(self.lbl_marque)
        marque.addStretch(1)
        bv.addLayout(marque)
        bv.addSpacing(18)
        self.nav = {}
        for cle, lib, ic in PAGES:
            b = BoutonNav(lib, ic)
            b.clicked.connect(lambda _=False, k=cle: self.aller(k))
            bv.addWidget(b)
            self.nav[cle] = b
        bv.addStretch(1)
        self.b_theme = BoutonNav("Thème clair" if T.theme == "sombre" else "Thème sombre", "theme")
        self.b_theme.setCheckable(False)
        self.b_theme.clicked.connect(lambda: self.cfg.set("apparence.theme",
                                                          "clair" if self.cfg.get("apparence.theme") == "sombre" else "sombre"))
        bv.addWidget(self.b_theme)
        b_feedback = BoutonNav("Feedback", "message")
        b_feedback.setCheckable(False)
        b_feedback.setToolTip("Envoyer une idée, un problème ou une question à l'éditeur de Flux")
        b_feedback.clicked.connect(self.feedback)
        bv.addWidget(b_feedback)
        b_reseau = BoutonNav("Réseau", "wifi")
        b_reseau.setCheckable(False)
        b_reseau.setToolTip("Se connecter à un réseau WiFi (utile en mode kiosque, sans barre des tâches)")
        b_reseau.clicked.connect(self.ouvrir_reseau)
        bv.addWidget(b_reseau)
        b_info = BoutonNav("À propos", "info")
        b_info.setCheckable(False)
        b_info.clicked.connect(lambda: APropos(self).exec())
        bv.addWidget(b_info)
        self.boutons_bas = [self.b_theme, b_feedback, b_reseau, b_info]
        h.addWidget(self.barre)

        zone = QWidget()
        zv = QVBoxLayout(zone)
        zv.setContentsMargins(26, 18, 26, 14)
        self.pile = QStackedWidget()
        self.page_cameras = PageCameras(self)
        self.page_lecteur = PageLecteur(self)
        self.page_personnes = PagePersonnes(self)
        self.page_journal = PageJournal(self)
        self.page_mobile = PageFluxLite(self)
        from .central import AgentCentral
        self.central = AgentCentral(self)
        self.central.demarrer()  # attend sans rien envoyer tant que ce PC n'est pas relié à une console
        QTimer.singleShot(4000, self._verifier_modules)
        from .telesurveillance import Telesurveillance
        self.telesurveillance = Telesurveillance(self)
        self.telesurveillance.demarrer()
        from .page_telesurveillance import PageTelesurveillance
        self.page_telesurveillance = PageTelesurveillance(self)
        from .page_frequentation import PageFrequentation
        self.page_frequentation = PageFrequentation(self)
        from .plugins import Gestionnaire
        from .page_plugins import PagePlugins
        self.plugins = Gestionnaire(self)
        if getattr(self.page_mobile, "serveur", None) is not None:
            self.page_mobile.serveur.plugins = self.plugins  # routes /api/v1/plugins/… de FluxLite
        self.page_plugins = PagePlugins(self)
        self.page_reglages = PageReglages(self)
        self.pages = {"cameras": self.page_cameras, "lecteur": self.page_lecteur, "personnes": self.page_personnes,
                      "journal": self.page_journal, "frequentation": self.page_frequentation,
                      "mobile": self.page_mobile, "telesurveillance": self.page_telesurveillance,
                      "plugins": self.page_plugins, "reglages": self.page_reglages}
        for p in self.pages.values():
            self.pile.addWidget(p)
        zv.addWidget(self.pile)
        h.addWidget(zone, 1)
        QTimer.singleShot(0, self.plugins.charger_tous)  # vérifiés (signature) puis chargés en mémoire

        sb = QStatusBar()
        self.setStatusBar(sb)
        self.st_appareil = QLabel("Calcul : détection…")
        self.st_niveau = QLabel("")
        self.st_cameras = QLabel("")
        self.st_base = QLabel("")
        self.st_mail = QLabel("")
        self.st_notif = QLabel("")
        self.st_dev = QLabel("DEV")
        self.st_dev.setToolTip("Mode développeur actif")
        self.st_maj = QLabel("")
        self.st_maj.setCursor(Qt.CursorShape.PointingHandCursor)
        self.st_maj.mousePressEvent = lambda _e: self.info_maj and DialogueMaj(self, self.info_maj).exec()
        self.st_maj.hide()
        self.info_maj = None
        for w in (self.st_appareil, self.st_niveau, self.st_cameras, self.st_base):
            sb.addWidget(w)
        self.st_reseau = QLabel("")
        self.st_reseau.setCursor(Qt.CursorShape.PointingHandCursor)
        self.st_reseau.setToolTip("Réseau : cliquez pour choisir un WiFi")
        self.st_reseau.mousePressEvent = lambda _e: self.ouvrir_reseau()
        self.st_clavier = QLabel("⌨ Clavier")
        self.st_clavier.setCursor(Qt.CursorShape.PointingHandCursor)
        self.st_clavier.setToolTip("Ouvrir ou fermer le clavier visuel (écrire à la souris)")
        self.st_clavier.mousePressEvent = lambda _e: self.clavier.basculer()
        self.st_clavier.setVisible(self.kiosque or self.cfg.get("clavier.mode") != "non")
        sb.addPermanentWidget(self.st_clavier)
        if self.kiosque:  # raccourci à la souris : Ctrl+Alt+Maj+Q n'est pas tapable sans clavier physique
            self.st_quitter = QLabel("⏻ Quitter")
            self.st_quitter.setCursor(Qt.CursorShape.PointingHandCursor)
            self.st_quitter.setToolTip("Quitter le mode kiosque (code administrateur, saisi avec le clavier visuel)")
            self.st_quitter.mousePressEvent = lambda _e: QTimer.singleShot(0, self.quitter_kiosque)
            sb.addPermanentWidget(self.st_quitter)
        sb.addPermanentWidget(self.st_reseau)
        sb.addPermanentWidget(self.st_maj)
        sb.addPermanentWidget(self.st_notif)
        sb.addPermanentWidget(self.st_mail)
        sb.addPermanentWidget(self.st_dev)
        self._compacter()

    def _compacter(self):
        # Réduite si demandé, ou toute seule quand la fenêtre est étroite (petit écran, agrandissement du système)
        compact = bool(self.cfg.get("apparence.barre_compacte")) or self.width() < 1180
        if getattr(self, "_barre_compacte", None) == compact:
            return
        self._barre_compacte = compact
        for b in list(self.nav.values()) + self.boutons_bas:
            b.compact = compact
            b.updateGeometry()
        self.lbl_marque.setVisible(not compact)
        self.barre.setFixedWidth(76 if compact else 224)

    def _raccourcis(self):
        for seq, f in (("Ctrl+N", lambda: (self.aller("cameras"), self.page_cameras.nouvelle())),
                       ("Ctrl+O", lambda: (self.aller("lecteur"), self.page_lecteur.ouvrir_fichier())),
                       ("Ctrl+,", lambda: self.aller("reglages")),
                       ("F11", self._basculer_plein_ecran),
                       ("Ctrl+B", lambda: self.cfg.set("apparence.panneau_options",
                                                       not self.cfg.get("apparence.panneau_options"))),
                       ("Ctrl+F", lambda: (self.aller("personnes"), self.page_personnes.recherche.setFocus())),
                       ("Ctrl+L", self.verrouiller_maintenant)):
            QShortcut(QKeySequence(seq), self, activated=f)
        for i, (cle, _, _) in enumerate(PAGES):
            QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self, activated=lambda k=cle: self.aller(k))
        QShortcut(QKeySequence(Qt.Key.Key_Space), self.page_lecteur, activated=self.page_lecteur.basculer)
        if self.kiosque:
            QShortcut(QKeySequence("Ctrl+Alt+Shift+Q"), self, activated=self.quitter_kiosque)
            # En kiosque, un programme externe (lecteur vidéo, explorateur, navigateur) s'ouvrirait derrière la
            # fenêtre plein écran et resterait inaccessible : Flux garde tout pour lui.
            for schema in ("file", "http", "https"):
                try:
                    QDesktopServices.setUrlHandler(schema, self, "_url_kiosque")
                except (TypeError, ValueError):  # anciennes versions de PySide6 : nom en octets
                    QDesktopServices.setUrlHandler(schema, self, b"_url_kiosque")

    @Slot(QUrl)
    def _url_kiosque(self, url):
        chemin = url.toLocalFile() if url.isLocalFile() else ""
        if chemin.lower().endswith((".mp4", ".mkv", ".avi", ".mov", ".webm")) and os.path.isfile(chemin):
            self.ouvrir_video(chemin)
        else:
            self.toast("Mode kiosque : les autres programmes (navigateur, explorateur de fichiers) ne s'ouvrent "
                       "pas. Quittez le kiosque (Ctrl+Alt+Maj+Q) pour y accéder.", "info")

    def ouvrir_reseau(self):
        from .dialogue_reseau import DialogueReseau
        DialogueReseau(self).exec()
        self.maj_reseau()

    def maj_reseau(self):
        """Indicateur réseau de la barre d'état (lu dans un fil à part, toutes les 30 secondes)."""
        from . import reseau_wifi as rw
        if not rw.disponible()[0] or getattr(self, "_lecture_reseau", False):
            return
        self._lecture_reseau = True

        def ok(e):
            self._lecture_reseau = False
            if e.get("ssid"):
                sig = e.get("signal")
                self.st_reseau.setText(f"WiFi {e['ssid']}" + (f" {rw.barres(sig)}" if sig is not None else ""))
                self.st_reseau.setStyleSheet("")
            elif e.get("cable"):
                self.st_reseau.setText("Réseau : câble")
                self.st_reseau.setStyleSheet("")
            elif e.get("autre"):
                self.st_reseau.setText(f"Réseau : {e['autre']}")
                self.st_reseau.setStyleSheet("")
            else:
                self.st_reseau.setText("Pas de réseau")
                self.st_reseau.setStyleSheet(f"color: {C['danger']}; font-weight: 600;")

        def ko(_e):
            self._lecture_reseau = False

        en_arriere_plan(rw.etat, ok, ko)

    def feedback(self):
        from .feedback import DialogueFeedback
        DialogueFeedback(self, "Flux", module_config.libelle_version(module_config.APP_VERSION, module_config.APP_CANAL),
                         kiosque=self.kiosque).exec()

    def ouvrir_video(self, chemin):
        """Ouvre une vidéo enregistrée dans le Lecteur de Flux (fonctionne aussi en kiosque)."""
        from .page_lecteur import MULTIMEDIA
        if not MULTIMEDIA:
            if self.kiosque:
                self.toast("Le lecteur de Flux nécessite le paquet PySide6 complet (pip install PySide6).", "erreur")
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(chemin))
            return
        self.aller("lecteur")
        self.page_lecteur.champ.setText(chemin)
        self.page_lecteur.ouvrir(chemin)

    def _basculer_plein_ecran(self):
        if self.kiosque:  # le kiosque reste toujours en plein écran
            self.showFullScreen()
        elif self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def quitter_kiosque(self):
        """Ctrl+Alt+Maj+Q : demande le code administrateur, puis quitte le mode kiosque."""
        if not verrou.code_defini():
            self.toast("Aucun code administrateur : Réglages › Verrouillage de l'écran, ou « sudo bash kiosque.sh code ».", "erreur")
            return
        d = DialogueKiosque(self)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        self.cfg_journal_kiosque("Sortie du mode kiosque (administrateur)")
        kiosque.marquer_sortie()
        self._sortie_kiosque = True
        self.close()

    def cfg_journal_kiosque(self, texte):
        try:
            self.base.ajouter_action("Kiosque", "alerte", texte, None)
        except Exception:  # noqa: BLE001
            pass

    def _geometrie(self):
        """Taille et position mémorisées, toujours ramenées dans l'écran (petit écran, agrandissement, écran
        débranché depuis la dernière fois)."""
        g = self.cfg.fenetre
        ecran = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        largeur = int(g.get("largeur") or 1440)
        hauteur = int(g.get("hauteur") or 900)
        largeur = max(self.minimumWidth(), min(largeur, ecran.width()))
        hauteur = max(self.minimumHeight(), min(hauteur, ecran.height()))
        self.resize(largeur, hauteur)
        x, y = g.get("x"), g.get("y")
        if x is None or y is None or not ecran.adjusted(-40, -40, 40, 40).contains(int(x) + 60, int(y) + 20):
            x = ecran.x() + max(0, (ecran.width() - largeur) // 2)
            y = ecran.y() + max(0, (ecran.height() - hauteur) // 2)
        self.move(int(x), int(y))
        if not g.get("largeur") and (ecran.width() < 1300 or ecran.height() < 760):
            QTimer.singleShot(0, self.showMaximized)  # premier lancement sur un petit écran : plein cadre

    # --- navigation ---------------------------------------------------------------------
    def aller(self, cle):
        for k, b in self.nav.items():
            if b.isChecked() != (k == cle):
                b.setChecked(k == cle)
        page = self.pages[cle]
        if self.pile.currentWidget() is not page:
            self.pile.setCurrentWidget(page)
            self.fondu(page)
        if cle == "personnes":
            self.page_personnes.rafraichir(force=True)
        elif cle == "journal":
            self._alertes_non_vues = 0
            self.nav["journal"].compteur = 0
            self.nav["journal"].update()
            self.page_journal.rafraichir()
        elif cle == "mobile":
            self.maj_badge_fluxlite()
        elif cle == "frequentation":
            self.page_frequentation.actualiser_liste()
            self.page_frequentation.rafraichir()

    def _verifier_modules(self):
        """Démarrage : modules ajoutés par une mise à jour mais pas encore installés -> installation en arrière-plan,
        sans installer.bat (le mode kiosque n'a pas à être quitté)."""
        from . import mise_a_jour
        try:
            manquants = mise_a_jour.modules_manquants()
        except Exception:  # noqa: BLE001
            manquants = []
        if not manquants and not mise_a_jour.dependances_en_attente():
            return
        self.log_systeme("Mise à jour : installation des nouveaux modules en arrière-plan"
                         + (f" ({', '.join(manquants)})" if manquants else "") + "…", "info")

        def fini(resume):
            self.log_systeme(f"Mise à jour : nouveaux modules installés. {resume}", "ok")
            self.toast("Nouveaux modules installés : redémarrez Flux quand vous voulez pour en profiter.", "ok")

        def echec(e):
            self.log_systeme(f"Mise à jour : modules non installés ({e}). Nouvel essai au prochain démarrage.", "erreur")
        t = Tache(mise_a_jour.installer_dependances)
        t.fini.connect(fini)
        t.echec.connect(echec)
        self._tache_modules = t.lancer()

    def demander_code_kiosque(self, titre):
        """Mode kiosque : code administrateur demandé avant une modification sensible."""
        d = DialogueKiosque(self, titre, "Mode kiosque : tapez le code administrateur pour continuer.", "Valider")
        return d.exec() == QDialog.DialogCode.Accepted

    def maj_badge_fluxlite(self):
        """Pastille sur « FluxLite » : nombre de comptes qui attendent votre validation."""
        self.nav["mobile"].compteur = self.page_mobile.nb_en_attente()
        self.nav["mobile"].update()

    def fondu(self, widget):
        """Fondu d'apparition d'une page. Sûr même si l'on change de page très vite."""
        if not T.animations:
            return
        precedente = self._anims_pages.pop(id(widget), None)
        if precedente is not None and shiboken6.isValid(precedente):
            precedente.stop()
        eff = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(eff)  # remplace (et détruit) l'effet précédent
        a = QPropertyAnimation(eff, b"opacity", eff)  # l'animation vit et meurt avec son effet
        a.setDuration(T.ms(220))
        a.setStartValue(0.0)
        a.setEndValue(1.0)
        a.setEasingCurve(QEasingCurve.Type.OutCubic)

        def fin():
            self._anims_pages.pop(id(widget), None)
            if shiboken6.isValid(widget) and shiboken6.isValid(eff) and widget.graphicsEffect() is eff:
                widget.setGraphicsEffect(None)

        a.finished.connect(fin)
        self._anims_pages[id(widget)] = a
        a.start()

    def toast(self, texte, genre="info"):
        self.toasts.montrer(texte, genre)
        if genre in ("alerte", "erreur"):  # visible aussi sur un mur vidéo en plein écran
            for g in getattr(getattr(self, "page_cameras", None), "groupes", []):
                if getattr(g, "plein_ecran", None) is not None:
                    g.plein_ecran.toasts.montrer(texte, genre)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "toasts"):
            self.toasts.replacer()
        if all(hasattr(self, a) for a in ("nav", "boutons_bas", "lbl_marque", "barre")):
            self._compacter()

    # --- réglages -----------------------------------------------------------------------
    def _reglage_change(self, cle, valeur):
        if cle in ("apparence.disposition", "apparence.panneau_options"):
            self.page_cameras.appliquer_disposition()
            self.page_lecteur.appliquer_disposition()
            return
        if cle == "apparence.echelle":
            self.toast("Taille de l'interface : redémarrez Flux pour l'appliquer.")
            return
        if cle.startswith("apparence."):
            if cle == "apparence.opacite":
                self.setWindowOpacity(valeur / 100)
            elif cle == "apparence.barre_compacte":
                self._compacter()
            elif not self._application_prevue:  # regrouper les changements rapprochés (curseurs)
                self._application_prevue = True
                QTimer.singleShot(0, self.appliquer_apparence)
        if cle.startswith("detection.") or cle == "systeme.tcp_rtsp":
            self.page_cameras_niveaux()
        if cle in ("detection.moteur", "detection.appareil", "detection.boost"):  # nouveau moteur : relancer les caméras en marche
            actives = [p for p in self.page_cameras.pages if p.en_cours()]
            for p in actives:
                p.demarrer()
            if actives:
                self.toast(f"Moteur d'analyse changé : {len(actives)} caméra(s) relancée(s).")
        if cle.startswith(("mail.", "notif.", "telegram.", "whatsapp.", "sms.", "appel.", "ntfy.", "discord.",
                           "webhook.")):
            self._maj_barre_etat()
        if cle.startswith("developpeur."):
            self.appliquer_identite()
        if cle.startswith("fluxlite.") or cle in ("developpeur.nom_reseau", "developpeur.domaine",
                                                  "developpeur.duckdns_jeton", "developpeur.ports_standard"):
            self.page_mobile.reglage_change(cle)
        if cle.startswith("clavier.") and getattr(self, "clavier", None) is not None:
            self.clavier.reglages_changes()
            self.st_clavier.setVisible(self.kiosque or valeur != "non" if cle == "clavier.mode" else self.st_clavier.isVisible())
        if cle.startswith("horaire."):
            from .horaire import oublier_cache
            oublier_cache()
            self._maj_barre_etat()
        if cle.startswith("stockage."):
            QTimer.singleShot(1500, self.menage_disque)
        if cle == "detection.actif":
            self.page_cameras.p_detection.regler(bool(valeur))
            self.toast("Détection activée sur toutes les caméras." if valeur else
                       "Détection désactivée : les caméras restent affichées, sans alerte.", "ok" if valeur else "info")
            self._maj_barre_etat()

    def chemins_bases(self):
        from .config import FICHIER_BASE
        l = [FICHIER_BASE]
        srv = getattr(self.page_mobile, "serveur", None)
        if srv is not None:
            l.append(os.path.join(srv.dossier, "comptes.db"))
        return l

    def menage_disque(self, manuel=False):
        """Supprime les plus anciens enregistrements si Flux dépasse sa limite d'espace (dans un fil à part)."""
        if getattr(self, "_menage_en_cours", False):
            return
        from . import stockage
        cfg = self.cfg
        if not manuel and not (cfg.get("stockage.limite") or cfg.get("stockage.libre_min")):
            return
        self._menage_en_cours = True
        srv = getattr(self.page_mobile, "serveur", None)
        t = Tache(stockage.menage, cfg.dossier_sortie(), float(cfg.get("stockage.limite") or 0),
                  float(cfg.get("stockage.libre_min") or 0), self.base, getattr(srv, "comptes", None),
                  self.chemins_bases())

        def fini(r):
            self._menage_en_cours = False
            texte = stockage.texte_resume(r)
            if texte:
                self.log_systeme(texte, "info")
            elif manuel:
                self.toast("Espace disque : rien à supprimer, Flux est sous sa limite.", "ok")
            self.signal_disque.emit()

        def echec(e):
            self._menage_en_cours = False
            self.log_systeme(f"Espace disque : ménage impossible ({e}).", "erreur")

        t.fini.connect(fini)
        t.echec.connect(echec)
        self._tache_disque = t.lancer()

    def appliquer_identite(self):
        """Nom, titre, version et logo (personnalisables en mode développeur)."""
        ident = identite(self.cfg)
        regler_logo(ident["logo"])
        self.setWindowTitle(ident["titre"])
        self.lbl_marque.setText(ident["nom"])
        QApplication.setApplicationName(ident["nom"])
        self.setWindowIcon(icone_application())
        self.logo.update()
        dev = bool(self.cfg.get("developpeur.actif"))
        self.st_dev.setVisible(dev and bool(self.cfg.get("developpeur.badge")))
        self.st_dev.setStyleSheet(f"color: {C['attention']}; font-weight: 700; padding: 0 6px;")

    # --- catégories du journal et notifications ------------------------------------------
    def categories_changees(self):
        self.cats_notifier = [c for c in self.base.categories_journal() if c["notifier"]]

    @staticmethod
    def _sorte(e):
        """Sorte d'alerte, pour l'anti-spam : chaque flèche, zone ou panne a son propre délai."""
        return f"{e.get('type_action') or e.get('niveau')}|{e.get('ivs') or ''}"

    def _notifier(self, e):
        """Décide si un événement part en notification (alerte, liste noire, catégorie marquée)."""
        cfg = self.cfg
        if not cfg.get("notif.actif"):
            return
        quand = cfg.get("notif.quand")
        prioritaire = e.get("prioritaire", False)
        if e["niveau"] == "alerte" and (prioritaire or quand == "alertes"):
            self.notifieur.notifier(e["source"], e["texte"], e.get("jpeg"), prioritaire, sorte=self._sorte(e))
            return
        if not self.cats_notifier or e["niveau"] not in ("action", "alerte"):
            return
        pid = e.get("personne_id")
        fiche = self.base.personne(pid) if pid else None
        action = {"type": e.get("type_action") or ("alerte" if e["niveau"] == "alerte" else ""),
                  "camera": e["source"], "detail": e.get("detail") or e["texte"],
                  "personne": fiche["nom"] if fiche else None, "categorie_personne": fiche["categorie"] if fiche else None}
        from .base import correspond
        noms = [c["nom"] for c in self.cats_notifier if correspond(action, c["regles"])]
        if noms:
            self.notifieur.notifier(e["source"], e["texte"], e.get("jpeg"), False,
                                    {"categories": noms}, sorte=self._sorte(e))

    # --- vidéos des passages ------------------------------------------------------------------
    def _video_prete(self, e):
        info = e["video"]
        if info.get("manuel"):
            self.toast(f"{e['source']} · {e['texte']}", "ok")
            return  # vidéo demandée à la main : gardée sur le PC, pas envoyée
        if not self.cfg.get("clips.envoyer"):
            return
        texte = info["texte"]
        if not info.get("compatible"):
            self.log_systeme("Vidéo encodée sans ffmpeg : elle peut être illisible sur téléphone. Relancez "
                             f"{module_config.INSTALLATEUR} pour installer l'encodeur vidéo.", "erreur")
        canaux = self.notifieur.video(e["source"], texte, info["chemin"], info.get("prioritaire", False))
        if self.cfg.get("mail.actif") and self.cfg.get("clips.mail"):
            if info["taille"] > 20_000_000:
                self.log_systeme(f"Vidéo trop lourde pour un mail ({info['taille'] / 1e6:.0f} Mo).", "erreur")
            else:
                try:
                    with open(info["chemin"], "rb") as f:
                        octets = f.read()
                    corps = (f"{texte}\nCaméra : {e['source']}\nDate : {datetime.now():%d/%m/%Y à %H:%M:%S}\n"
                             f"Durée : {info['duree']:.0f} s\n")
                    self.mailer.envoyer(f"[{identite(self.cfg)['nom']}] Vidéo : {texte} - {e['source']}", corps,
                                        [(os.path.basename(info["chemin"]), octets)])
                except OSError as ex:
                    self.log_systeme(f"Vidéo illisible : {ex}", "erreur")
        if canaux:
            self.log_systeme(f"Vidéo envoyée par {', '.join(canaux)}", "info", e["source"])

    # --- mises à jour ----------------------------------------------------------------------
    def verifier_mises_a_jour(self, manuel=False, periodique=False):
        from . import mise_a_jour
        if getattr(self, "_verif_maj", None) is not None:
            return
        if manuel:
            self.toast("Recherche de mise à jour…")

        def fini(info):
            self._verif_maj = None
            self.info_maj = info
            if info is None:
                self.etat_maj = f"À jour (vérifié à {datetime.now():%H:%M})."
                self.st_maj.hide()
                if manuel:
                    self.toast("Flux est à jour.", "ok")
            else:
                self.etat_maj = f"Version {info['libelle']} disponible."
                self.st_maj.setText(f"⬆ Mise à jour {info['libelle']}")
                self.st_maj.setStyleSheet(f"color: {C['accent_vif']}; font-weight: 600; padding: 0 6px;")
                self.st_maj.show()
                if periodique:
                    if info["version"] != self.cfg.get("maj.ignoree"):
                        self.toast(f"Mise à jour {info['libelle']} disponible : cliquez sur « ⬆ Mise à jour » en bas "
                                   "de la fenêtre.", "info")
                elif manuel or info["version"] != self.cfg.get("maj.ignoree"):
                    DialogueMaj(self, info).exec()
            lbl = getattr(self.page_reglages, "lbl_maj", None)
            if lbl is not None:
                try:
                    lbl.setText(self.etat_maj)
                except RuntimeError:
                    pass

        def echec(msg):
            self._verif_maj = None
            self.etat_maj = f"Vérification impossible : {msg}"
            if manuel:
                self.toast(f"Mises à jour : {msg}", "erreur")

        from . import nuage
        if not mise_a_jour.depot(self.cfg) and not nuage.disponible(self.cfg):
            if manuel:
                self.toast("Indiquez le dépôt GitHub dans Réglages › Mises à jour.", "erreur")
                self.aller("reglages")
                self.page_reglages.aller("maj")
            return
        t = Tache(mise_a_jour.verifier, self.cfg)
        t.fini.connect(fini)
        t.echec.connect(echec)
        self._verif_maj = t.lancer()

    def redemarrer(self):
        import subprocess
        if self.kiosque:  # la session kiosque relance Flux elle-même (pas de deuxième Flux en parallèle)
            self._sortie_kiosque = True
            self.arret_propre()
            QApplication.exit(kiosque.CODE_REDEMARRER)
            return
        self.arret_propre()
        script = os.path.join(RACINE, "flux.py")
        executable = sys.executable
        if os.name == "nt" and executable.lower().endswith("python.exe"):
            pythonw = executable[:-10] + "pythonw.exe"
            executable = pythonw if os.path.isfile(pythonw) else executable
        subprocess.Popen([executable, script], cwd=RACINE, close_fds=True)
        QApplication.quit()

    def appliquer_apparence(self):
        self._application_prevue = False
        theme.appliquer(self.cfg)
        self.toasts.restyler()
        self.b_theme.setText("Thème clair" if T.theme == "sombre" else "Thème sombre")
        self.lbl_marque.setStyleSheet(f"font-size: {T.taille + 9}px; font-weight: 700;")
        self.page_personnes.nom.setStyleSheet(f"font-size: {T.taille + 6}px; font-weight: 600;")
        self.page_personnes.rafraichir(force=True)
        for w in self.findChildren(QWidget):
            w.updateGeometry()

    def page_cameras_niveaux(self):
        for p in self.page_cameras.pages:
            p.maj_niveau()
        self.page_lecteur.maj_niveau()
        self._maj_barre_etat()

    def _info_recue(self, info):
        self.info_appareil = info
        self._maj_barre_etat()

    def _maj_barre_etat(self):
        i = self.info_appareil
        if i:
            from .vision import NOMS_MOTEURS, moteur_effectif
            app = "cuda" if i.get("cuda") and self.cfg.get("detection.appareil") not in ("cpu", "intel_gpu") else "cpu"
            moteur = NOMS_MOTEURS.get(moteur_effectif(self.cfg, app), "PyTorch")
            nom = "Puce graphique Intel" if (app == "cpu" and moteur == "OpenVINO"
                                             and self.cfg.get("detection.appareil") == "intel_gpu") else i["nom"]
            if self.cfg.get("detection.boost") and not i.get("cuda"):
                moteur += " · Boost"
            self.st_appareil.setText(f"Calcul : {nom} · {moteur}" + ("" if i.get("cuda") or i.get("mps") else
                                                                    " (pas de carte NVIDIA)"))
        _, _, _, lib = niveau_effectif(self.cfg.get("detection.niveau"), self.cfg)
        from . import horaire as H
        plage = H.lire(self.cfg)
        dans = H.actif_maintenant(self.cfg)
        if plage["actif"] and getattr(self, "_dans_plage", None) is not None and dans != self._dans_plage \
                and self.cfg.get("detection.actif"):
            self.log_systeme(("Plage horaire : la détection reprend. " if dans else
                              "Plage horaire : la détection se met en pause (les images restent affichées). ")
                             + H.texte(plage) + ".", "info")
        self._dans_plage = dans
        if self.cfg.get("detection.actif") and not dans:
            p = H.prochain_changement(plage)
            self.st_niveau.setText("Hors plage horaire" + (f" · reprise à {p:%H:%M}" if p else ""))
            self.st_niveau.setStyleSheet(f"color: {C['attention']}; font-weight: 600;")
        elif self.cfg.get("detection.actif"):
            self.st_niveau.setText(f"Niveau : {lib}" + ("  ·  plage horaire" if plage["actif"] else ""))
            self.st_niveau.setStyleSheet("")
        else:
            self.st_niveau.setText("Détection désactivée")
            self.st_niveau.setStyleSheet(f"color: {C['attention']}; font-weight: 600;")
        pages = self.page_cameras.pages
        from .ameliorer import STATS
        STATS.cycle(self.cfg, pages)
        actives = sum(1 for p in pages if p.recoit_image())
        pannes = [p.nom for p in pages if p.voulue_sans_image()]
        self.st_cameras.setText(f"{actives}/{len(pages)} caméra(s) active(s)"
                                + (f"  ·  {len(pannes)} en panne : {', '.join(pannes[:3])}" if pannes else ""))
        self.st_cameras.setStyleSheet(f"color: {C['danger']}; font-weight: 600;" if pannes else "")
        if self.cfg.erreur_ecriture and self.cfg.erreur_ecriture != getattr(self, "_err_cfg", None):
            self.log_systeme(f"Réglages non enregistrés : {self.cfg.erreur_ecriture} (disque plein ou dossier protégé ?)",
                             "erreur")
        self._err_cfg = self.cfg.erreur_ecriture
        s = self.base.statistiques()
        self.st_base.setText(f"Base : {s['personnes']} personnes · {s['aujourdhui']} actions aujourd'hui")
        self.st_mail.setText(f"Mails → {self.cfg.get('mail.destinataire') or '(sans destinataire)'}"
                             if self.cfg.get("mail.actif") else "Mails désactivés")
        from .notifications import NOMS_CANAUX, canaux_actifs
        canaux = canaux_actifs(self.cfg) if self.cfg.get("notif.actif") else []
        self.st_notif.setText(("Notifications : " + ", ".join(NOMS_CANAUX[c] for c in canaux)) if canaux else "")

    # --- journal et mails ------------------------------------------------------------------
    def log_systeme(self, texte, niveau="info", source="Système"):
        """Utilisable depuis n'importe quel fil."""
        self.evenements.put({"heure": datetime.now().strftime("%H:%M:%S"), "source": source, "texte": texte,
                             "niveau": niveau, "chemin": None, "jpeg": None})

    def _journaliser(self, e):
        texte = e["texte"] + (f" (photo : {os.path.basename(e['chemin'])})" if e.get("chemin") else "")
        self.page_journal.ajouter(e["heure"], e["source"], texte, e["niveau"])
        if e["source"] == "Système" and texte.startswith(PREFIXE_MAIL_OK):
            return
        lignes = self.page_journal.lignes
        lignes.append(f"[{datetime.now():%d/%m %H:%M:%S}] [{e['source']}] {texte}")
        if len(lignes) > 20000:
            del lignes[:10000]
            self.index_journal_envoye = max(0, self.index_journal_envoye - 10000)
        try:
            dossier = self.cfg.dossier_sortie()
            os.makedirs(dossier, exist_ok=True)
            with open(os.path.join(dossier, "journal.log"), "a", encoding="utf-8") as f:
                f.write(lignes[-1] + "\n")
        except OSError:
            pass

    def envoyer_journal(self, auto):
        lignes = self.page_journal.lignes[self.index_journal_envoye:]
        if not lignes:
            if not auto:
                self.toast("Journal : rien de nouveau à envoyer.")
            return
        corps = "\n".join(lignes[-1000:])
        if len(lignes) > 1000:
            corps = f"({len(lignes) - 1000} lignes plus anciennes non incluses)\n" + corps
        fin = len(self.page_journal.lignes)

        def marquer():
            self.index_journal_envoye = max(self.index_journal_envoye, fin)

        self.mailer.envoyer(f"[{identite(self.cfg)['nom']}] Journal ({len(lignes)} ligne(s))", corps, au_succes=marquer)
        if not auto:
            self.toast("Envoi du journal en cours…")

    def _alerte_mail(self, source, texte, jpeg, prioritaire=False, sorte="alerte"):
        par_serveur = bool(self.cfg.get("mail.serveur_flux"))
        if not self.cfg.get("mail.actif") and not par_serveur:
            return
        maintenant = time.time()
        cle = (source, sorte)
        if prioritaire or not 0 <= maintenant - self.dernier_mail.get(cle, 0) < self.cfg.get("mail.delai") * 60:
            ignorees = self.supprimees.pop(cle, 0)
            corps = f"{texte}\nCaméra : {source}\nDate : {datetime.now():%d/%m/%Y à %H:%M:%S}\n"
            if ignorees:
                corps += (f"\n{ignorees} autre(s) alerte(s) pendant le délai d'attente "
                          f"({self.cfg.get('mail.delai'):g} min) n'ont pas déclenché de mail.\n")
            if self.cfg.get("mail.actif"):
                pieces = [(f"{slug(source)}_{datetime.now():%H%M%S}.jpg", jpeg)] if jpeg and self.cfg.get("mail.photo") else []
                self.mailer.envoyer(f"[{identite(self.cfg)['nom']}] {texte} - {source}", corps, pieces, garder=True)
            if par_serveur:
                self._alerte_par_serveur(source, texte + (f" (+{ignorees} autre(s) pendant le délai)" if ignorees else ""),
                                         prioritaire)
            self.dernier_mail[cle] = maintenant
        else:
            self.supprimees[cle] = self.supprimees.get(cle, 0) + 1

    def _alerte_par_serveur(self, source, texte, prioritaire):
        """Le serveur Flux envoie le mail (bot) aux personnes autorisées : requête signée par la clé de ce PC."""
        serveur = getattr(self.page_mobile, "serveur", None)
        enreg = getattr(serveur, "enregistreur", None) if serveur is not None else None
        if enreg is None or enreg.statut != "active":
            return
        from .taches import en_arriere_plan

        def fini(r):
            n = (r or {}).get("envoyes", 0) if isinstance(r, dict) else 0
            if n:
                self.log_systeme(f"Alerte envoyée par mail à {n} personne(s) (serveur Flux)", "info", source)

        corps = {"camera": source, "texte": texte[:300], "heure": int(time.time()), "prioritaire": bool(prioritaire)}

        def envoyer():
            try:
                return enreg.requete("/api/machine/alerte", corps)
            except Exception as e:  # noqa: BLE001
                if getattr(e, "code", 0) in (0, 429, 500, 502, 503, 504) and self.reprise_serveur.ajouter("serveur", corps):
                    raise RuntimeError(f"{e} ; elle partira dès que la connexion revient") from None
                raise

        def echec(texte_erreur):
            self.log_systeme(f"Alerte par mail (serveur Flux) non envoyée : {texte_erreur}", "erreur", source)
        en_arriere_plan(envoyer, fini, echec)

    def _refaire_serveur(self, _voie, corps):
        from .reprise import ErreurDefinitive
        enreg = getattr(getattr(self.page_mobile, "serveur", None), "enregistreur", None)
        if not self.cfg.get("mail.serveur_flux"):
            raise ErreurDefinitive("option désactivée")
        if enreg is None:
            raise RuntimeError("serveur FluxLite arrêté")
        try:
            enreg.requete("/api/machine/alerte", corps)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", 0) not in (0, 429, 500, 502, 503, 504):
                raise ErreurDefinitive(str(e)) from None
            raise

    # --- boucle d'affichage -------------------------------------------------------------------
    def _rafraichir(self):
        try:
            self._cycle()
        except Exception as e:  # noqa: BLE001  — une erreur ne doit jamais figer l'interface
            if str(e) != self._derniere_erreur:
                self._derniere_erreur = str(e)
                self.log_systeme(f"Erreur interne : {e}", "erreur")

    def _cycle(self):
        for _ in range(200):
            try:
                e = self.evenements.get_nowait()
            except queue.Empty:
                break
            if e.get("relecture"):  # vidéo revue dans le Lecteur : affichée en direct, jamais une vraie alerte
                self.page_journal.ajouter(e["heure"], e["source"], f"{e['texte']} (relecture)", e["niveau"])
                continue
            e = self.plugins.filtrer(e)  # un plugin peut modifier ou retenir l'événement (ex. secteur désarmé)
            if e is None:
                continue
            if e.get("silencieux"):  # ex. code de contrainte : rien de visible ici (ni journal, ni téléphones)
                self.central.evenement(e)
                try:
                    self.telesurveillance.evenement(e)
                except Exception as ex:  # noqa: BLE001
                    self.log_systeme(f"Télésurveillance : {ex}", "erreur")
                continue
            self._journaliser(e)
            self.page_mobile.evenement(e)
            self.central.evenement(e)
            try:
                self.telesurveillance.evenement(e)
            except Exception as ex:  # noqa: BLE001  — la télésurveillance ne doit jamais bloquer l'interface
                self.log_systeme(f"Télésurveillance : {ex}", "erreur")
            if e.get("source") == "FluxLite" and "à valider" in e.get("texte", ""):
                self.maj_badge_fluxlite()
            try:
                self._notifier(e)
            except Exception as ex:  # noqa: BLE001
                self.log_systeme(f"Notification : {ex}", "erreur")
            if e.get("ivs"):  # la flèche franchie clignote sur l'image de la caméra
                page_ivs = self.page_cameras.page_par_nom(e.get("source"))
                if page_ivs is not None:
                    page_ivs.video.ivs.signaler(e["ivs"])
            if e["niveau"] == "alerte":
                if e.get("alarme") or self.cfg.get("ivs.son_alertes"):
                    self.alarme.jouer()
                self.toast(f"{e['source']} · {e['texte']}", "alerte")
                self._alerte_mail(e["source"], e["texte"], e.get("jpeg"), e.get("prioritaire", False), self._sorte(e))
                if self.pile.currentWidget() is not self.page_journal:
                    self._alertes_non_vues += 1
                    self.nav["journal"].compteur = self._alertes_non_vues
                    self.nav["journal"].update()
            elif e["niveau"] == "video":
                self._video_prete(e)
            elif e["niveau"] == "erreur" or (e["niveau"] == "ok" and not e["texte"].startswith(PREFIXE_MAIL_OK)):
                self.toast(e["texte"] if e["source"] == "Système" else f"{e['source']} · {e['texte']}", e["niveau"])

        page = self.pile.currentWidget()
        etats = self.page_cameras.mise_a_jour(page is self.page_cameras)
        self.page_lecteur.mise_a_jour(page is self.page_lecteur)
        self.logo.animer(any(x in ("direct", "alerte") for x in etats))
        self.page_mobile.cycle()
        if page is self.page_personnes:
            self.page_personnes.rafraichir()

        intervalle = self.cfg.get("mail.journal_auto") * 60
        if self.cfg.get("mail.actif") and intervalle > 0 and time.time() - self.dernier_envoi_journal >= intervalle:
            self.dernier_envoi_journal = time.time()
            self.envoyer_journal(auto=True)

    # --- fermeture ------------------------------------------------------------------------------
    def verrouiller_maintenant(self):
        """Ctrl+L : verrouille tout de suite (code administrateur nécessaire)."""
        v = getattr(self, "verrou", None)
        if v is None:
            return
        if not verrou.code_defini():
            self.toast("Définissez d'abord le code administrateur : Réglages › Verrouillage de l'écran.", "erreur")
            return
        v.verrouiller()

    def closeEvent(self, e):
        v = getattr(self, "verrou", None)
        if v is not None and v.verrouille and not self._sortie_kiosque:
            e.ignore()  # fermer Flux arrêterait la surveillance : déverrouillez d'abord
            return
        if self.kiosque and not self._sortie_kiosque:
            e.ignore()
            self.showFullScreen()
            self.toast("Mode kiosque : Flux ne peut pas être fermé.", "info")
            return
        self.arret_propre()
        e.accept()

    def arret_propre(self):
        try:
            self.plugins.arreter_tous()
        except Exception:  # noqa: BLE001
            pass
        self._timer.stop()
        self._timer_stats.stop()
        if not self.isFullScreen() and not self.isMaximized():
            self.cfg.fenetre = {"largeur": self.width(), "hauteur": self.height(), "x": self.x(), "y": self.y()}
        if self.cameras_au_redemarrage:  # config.json modifié à la main : garder sa liste de caméras
            flux, groupes = list(self.cfg.flux), list(self.cfg.groupes)
            self.page_cameras.sauver()
            self.cfg.flux, self.cfg.groupes = flux, groupes
        else:
            self.page_cameras.sauver()  # avant l'arrêt, pour mémoriser les caméras actives
        self.page_lecteur.arreter()
        self.central.arreter()
        self.telesurveillance.arreter()
        self.page_mobile.fermer()
        self.page_cameras.tout_arreter()
        self.cfg.sauver()


def main():
    cfg = Config()
    from .boost import activer_extension_amd
    activer_extension_amd()  # accélération Radeon, si elle a été installée (Réglages › Détection)
    echelle = str(cfg.get("apparence.echelle") or "auto")
    if echelle != "auto" and not os.environ.get("QT_SCALE_FACTOR"):
        # Taille de l'interface choisie dans Réglages › Apparence : multiplie l'agrandissement du système
        os.environ["QT_SCALE_FACTOR"] = echelle
    if os.name == "nt":  # icône correcte dans la barre des tâches Windows
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Flux.Surveillance.2")
        except Exception:  # noqa: BLE001
            pass
    app = QApplication(sys.argv)
    ident = identite(cfg)
    regler_logo(ident["logo"])
    app.setApplicationName(ident["nom"])
    app.setApplicationVersion(module_config.APP_VERSION)
    app.setStyle("Fusion")
    from PySide6.QtCore import QLibraryInfo, QTranslator
    app.traducteur = QTranslator(app)  # boutons des fenêtres de Qt en français (« Oui / Non » au lieu de « Yes / No »)
    if app.traducteur.load("qtbase_fr", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(app.traducteur)
    app.setWindowIcon(icone_application())
    theme.appliquer(cfg, app)
    garde = {}

    def ouvrir(base, info):
        fen = FenetrePrincipale(cfg, base, info)
        garde["fenetre"] = fen
        if kiosque.actif():
            fen.showFullScreen()
        else:
            fen.show()
        return fen

    if cfg.get("apparence.ecran_demarrage"):
        ecran = EcranDemarrage(ident)
        ecran.show()
        ch = Chargement()
        ch.etape.connect(ecran.etape)

        def termine(resultat):
            base, info = resultat
            fen = ouvrir(base, info)
            fen.raise_()
            ecran.disparaitre()

        def echec(msg):
            ecran.etape(f"Erreur : {msg}", 1.0)
            QTimer.singleShot(2500, lambda: ouvrir(ouvrir_base(FICHIER_BASE)[0], {}))

        t = Tache(charger, ch.etape.emit, cfg)
        t.fini.connect(lambda r: QTimer.singleShot(150, lambda: termine(r)))
        t.echec.connect(echec)
        garde["tache"], garde["chargement"], garde["ecran"] = t.lancer(), ch, ecran
    else:
        ouvrir(ouvrir_base(FICHIER_BASE)[0], {})
    sys.exit(app.exec())
