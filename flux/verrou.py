"""Verrouillage de l'écran de Flux et code administrateur.

Après quelques minutes sans souris ni clavier (10 par défaut, Réglages › Verrouillage de l'écran), la fenêtre se
verrouille : plus aucun clic ni raccourci n'agit sur Flux tant que le code administrateur n'est pas saisi. Les caméras
peuvent rester visibles derrière (poste de surveillance). Le verrouillage se désactive dans les réglages.

Le code administrateur est le même que celui du mode kiosque (Ctrl+Alt+Maj+Q). Il est gardé sous forme d'empreinte
(PBKDF2-SHA256, jamais en clair) dans le dossier protégé de Flux ; s'il n'y en a pas encore, celui du kiosque
(/etc/flux-kiosque.json) est repris tel quel. Le changer dans les réglages met aussi à jour celui du kiosque.
"""
import hashlib
import hmac
import json
import os
import secrets
import time

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget

from . import kiosque
from .coffre import DOSSIER

FICHIER_CODE = os.path.join(DOSSIER, "code_admin.json")
ITERATIONS = 200000
LONGUEUR_MIN = 4


# --- code administrateur ------------------------------------------------------------------------------------------
def _lire(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("sel") and d.get("empreinte") else None
    except (OSError, ValueError, AttributeError):
        return None


def _empreinte(code, d):
    return hashlib.pbkdf2_hmac("sha256", str(code).encode("utf-8"), bytes.fromhex(d["sel"]),
                               int(d.get("iterations", ITERATIONS))).hex()


def _ecrire(d):
    os.makedirs(os.path.dirname(FICHIER_CODE), exist_ok=True)
    tmp = FICHIER_CODE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, FICHIER_CODE)
    try:
        os.chmod(FICHIER_CODE, 0o600)
    except OSError:
        pass


def code_defini():
    if _lire(FICHIER_CODE):
        return True
    d = _lire(kiosque.FICHIER_CODE)
    if d:  # premier usage : on reprend le code du kiosque, pour n'avoir qu'un seul code
        try:
            _ecrire({"sel": d["sel"], "empreinte": d["empreinte"], "iterations": int(d.get("iterations", ITERATIONS))})
        except OSError:
            pass
        return True
    return False


def verifier(code):
    if not code:
        return False
    d = _lire(FICHIER_CODE) or _lire(kiosque.FICHIER_CODE)
    if not d:
        return False
    try:
        return hmac.compare_digest(_empreinte(code, d), d["empreinte"])
    except (ValueError, KeyError, TypeError):
        return False


def definir(nouveau):
    """Enregistre le nouveau code (empreinte seulement). Le kiosque est mis à jour à part (droits administrateur)."""
    nouveau = str(nouveau or "")
    if len(nouveau) < LONGUEUR_MIN:
        raise ValueError(f"Le code doit faire au moins {LONGUEUR_MIN} caractères.")
    d = {"sel": secrets.token_hex(16), "iterations": ITERATIONS}
    d["empreinte"] = _empreinte(nouveau, d)
    _ecrire(d)


# --- fenêtre de changement du code -------------------------------------------------------------------------------
class DialogueCode(QDialog):
    """Définir ou changer le code administrateur (l'ancien est demandé s'il existe)."""

    def __init__(self, fen):
        from .widgets import Bouton, etiquette
        from .theme import C
        super().__init__(fen)
        self.fen = fen
        self.setWindowTitle("Code administrateur")
        self.setMinimumWidth(420)
        self.existe = code_defini()
        v = QVBoxLayout(self)
        v.setContentsMargins(22, 20, 22, 18)
        v.setSpacing(10)
        t = QLabel("Changer le code administrateur" if self.existe else "Définir le code administrateur")
        t.setObjectName("titre")
        v.addWidget(t)
        v.addWidget(etiquette("Ce code déverrouille l'écran de Flux et permet de quitter le mode kiosque. "
                              "Gardez-le pour les responsables du PC."))

        def champ(texte):
            c = QLineEdit()
            c.setEchoMode(QLineEdit.EchoMode.Password)
            c.setPlaceholderText(texte)
            v.addWidget(c)
            return c
        self.ancien = champ("Code actuel") if self.existe else None
        self.nouveau = champ(f"Nouveau code ({LONGUEUR_MIN} caractères minimum)")
        self.encore = champ("Confirmer le nouveau code")
        self.lbl = etiquette("", "aide")
        self.lbl.setStyleSheet(f"color: {C['danger']};")
        v.addWidget(self.lbl)
        h = QHBoxLayout()
        h.addStretch(1)
        b0 = Bouton("Annuler")
        b0.setAutoDefault(False)
        b0.clicked.connect(self.reject)
        b1 = Bouton("Enregistrer", "primaire")
        b1.setDefault(True)
        b1.clicked.connect(self._ok)
        h.addWidget(b0)
        h.addWidget(b1)
        v.addLayout(h)
        (self.ancien or self.nouveau).setFocus()

    def _ok(self):
        if self.ancien is not None and not verifier(self.ancien.text()):
            self.lbl.setText("Code actuel incorrect.")
            self.ancien.clear()
            self.ancien.setFocus()
            return
        if self.nouveau.text() != self.encore.text():
            self.lbl.setText("Les deux nouveaux codes ne sont pas identiques.")
            return
        try:
            definir(self.nouveau.text())
        except (ValueError, OSError) as e:
            self.lbl.setText(str(e))
            return
        self.code_choisi = self.nouveau.text()
        self.accept()


def changer_code(fen):
    """Ouvre la fenêtre ; met aussi à jour le code du kiosque s'il est installé (fenêtre d'autorisation du système)."""
    d = DialogueCode(fen)
    if d.exec() != QDialog.DialogCode.Accepted:
        return False
    fen.toast("Code administrateur enregistré.", "ok")
    try:
        fen.base.ajouter_action("Sécurité", "action", "Code administrateur changé", None)
    except Exception:  # noqa: BLE001
        pass
    if kiosque.installable() and kiosque.installe():
        from .taches import en_arriere_plan
        code = d.code_choisi

        def fini(r):
            ok, texte = r
            if not ok:
                fen.toast("Code du kiosque non mis à jour : " + (texte or "autorisation refusée").splitlines()[-1], "erreur")
        en_arriere_plan(lambda: kiosque.lancer("code", code=code), fini)
    return True


# --- verrouillage ---------------------------------------------------------------------------------------------------
ACTIVITE = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.KeyPress, QEvent.Type.Wheel,
            QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate}
BLOQUES = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick,
           QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride, QEvent.Type.Shortcut,
           QEvent.Type.Wheel, QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd,
           QEvent.Type.ContextMenu}


class EcranVerrou(QWidget):
    """Couvre toute la fenêtre. Caméras visibles : fond transparent, seul le bandeau du bas réagit."""

    def __init__(self, fen, verrou):
        """fen : la fenêtre à couvrir (Flux, ou un mur vidéo en plein écran)."""
        from .widgets import Bouton
        from .theme import C
        super().__init__(fen)
        self.verrou = verrou
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setObjectName("ecranVerrou")
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.addStretch(1)
        self.bandeau = QWidget()
        self.bandeau.setObjectName("bandeauVerrou")
        self.bandeau.setStyleSheet(f"#bandeauVerrou {{ background: {C['panneau']}; border-top: 1px solid {C['trait']}; }}")
        h = QHBoxLayout(self.bandeau)
        h.setContentsMargins(24, 14, 24, 14)
        h.setSpacing(12)
        titre = QLabel("🔒  Flux est verrouillé")
        titre.setStyleSheet(f"font-size: 16px; font-weight: 600; color: {C['texte']};")
        h.addWidget(titre)
        self.aide = QLabel("Code administrateur pour reprendre la main.")
        self.aide.setStyleSheet(f"color: {C['texte2']};")
        h.addWidget(self.aide, 1)
        self.code = QLineEdit()
        self.code.setEchoMode(QLineEdit.EchoMode.Password)
        self.code.setPlaceholderText("Code administrateur")
        self.code.setMinimumWidth(220)
        self.code.returnPressed.connect(self._essayer)
        h.addWidget(self.code)
        self.bouton = Bouton("Déverrouiller", "primaire")
        self.bouton.clicked.connect(self._essayer)
        h.addWidget(self.bouton)
        v.addWidget(self.bandeau)
        self.couleur_fond = C["fond"]

    def preparer(self, cameras_visibles):
        fond = "transparent" if cameras_visibles else self.couleur_fond
        self.setStyleSheet(f"#ecranVerrou {{ background: {fond}; }}")
        self.code.clear()
        self._message()

    def _message(self, texte="", erreur=False):
        from .theme import C
        attente = self.verrou.attente_restante()
        if attente > 0:
            texte = f"Trop d'erreurs : réessayez dans {attente} s."
            erreur = True
            QTimer.singleShot(1000, lambda: self.isVisible() and self._message())
        self.aide.setText(texte or "Code administrateur pour reprendre la main.")
        self.aide.setStyleSheet(f"color: {C['danger'] if erreur else C['texte2']};")
        self.code.setEnabled(attente <= 0)
        self.bouton.setEnabled(attente <= 0)
        if attente <= 0:
            self.code.setFocus()

    def _essayer(self):
        if self.verrou.essayer(self.code.text()):
            return
        self.code.clear()
        self._message("Code incorrect.", True)


class Verrou(QObject):
    """Surveille l'activité, verrouille après le délai choisi et bloque toute action tant que c'est verrouillé."""

    def __init__(self, fen):
        super().__init__(fen)
        self.fen, self.cfg = fen, fen.cfg
        self.verrouille = False
        self.derniere = time.monotonic()
        self.erreurs = 0
        self.bloque_jusqua = 0.0
        self.ecrans_murs = []
        self.ecran = EcranVerrou(fen, self)
        self.ecran.hide()
        QApplication.instance().installEventFilter(self)
        self.minuteur = QTimer(self)
        self.minuteur.timeout.connect(self._verifier)
        self.minuteur.start(5000)

    # réglages
    def actif(self):
        return bool(self.cfg.get("verrouillage.actif")) and code_defini()

    def delai(self):
        return max(1, int(self.cfg.get("verrouillage.delai") or 10)) * 60

    def attente_restante(self):
        return max(0, int(round(self.bloque_jusqua - time.monotonic())))

    def _verifier(self):
        if not self.verrouille and self.actif() and time.monotonic() - self.derniere >= self.delai():
            self.verrouiller()

    def verrouiller(self):
        if self.verrouille or not code_defini():
            return False
        # fermer les fenêtres ouvertes par-dessus (réglage en cours, boîte de dialogue) : rien ne reste accessible
        for _ in range(10):
            m = QApplication.activeModalWidget()
            if m is None or m is self.fen:
                break
            m.close()
        visibles = bool(self.cfg.get("verrouillage.cameras_visibles"))
        if visibles:
            try:
                self.fen.aller("cameras")
            except Exception:  # noqa: BLE001
                pass
        self.verrouille = True
        self.ecran.preparer(visibles)
        self.ecran.setGeometry(self.fen.rect())
        self.ecran.show()
        self.ecran.raise_()
        self.ecran.code.setFocus()
        # Mur vidéo en plein écran : il cache la fenêtre principale, le code doit pouvoir se taper dessus
        for mur in self._murs():
            e = EcranVerrou(mur, self)
            e.preparer(visibles)
            e.setGeometry(mur.rect())
            e.show()
            e.raise_()
            mur.activateWindow()
            e.code.setFocus()
            self.ecrans_murs.append(e)
        return True

    @staticmethod
    def _murs():
        return [w for w in QApplication.topLevelWidgets() if getattr(w, "est_mur", False) and w.isVisible()]

    def essayer(self, code):
        if self.attente_restante() > 0:
            return False
        if verifier(code):
            self.verrouille = False
            self.erreurs = 0
            self.ecran.hide()
            for e in self.ecrans_murs:
                try:
                    e.hide()
                    e.deleteLater()
                except RuntimeError:  # mur fermé entre-temps
                    pass
            self.ecrans_murs = []
            self.derniere = time.monotonic()
            return True
        self.erreurs += 1
        if self.erreurs >= 5:  # 30 s, puis 60, 120… (au plus 15 min)
            self.bloque_jusqua = time.monotonic() + min(900, 30 * 2 ** (self.erreurs - 5))
        try:
            self.fen.base.ajouter_action("Sécurité", "alerte", "Déverrouillage de l'écran : code incorrect", None)
        except Exception:  # noqa: BLE001
            pass
        return False

    def _dans_ecran(self, obj):
        w = obj if isinstance(obj, QWidget) else None
        while w is not None:
            if w.objectName() == "bandeauVerrou":
                return True
            w = w.parentWidget()
        return False

    def eventFilter(self, obj, e):
        t = e.type()
        if t in ACTIVITE:
            self.derniere = time.monotonic()
        if obj is self.fen and t == QEvent.Type.Resize and self.verrouille:
            self.ecran.setGeometry(self.fen.rect())
        if t == QEvent.Type.Resize and self.ecrans_murs and getattr(obj, "est_mur", False):
            for e2 in self.ecrans_murs:
                if e2.parentWidget() is obj:
                    e2.setGeometry(obj.rect())
        if self.verrouille and t == QEvent.Type.Shortcut:
            return True  # raccourcis (QShortcut n'est pas un widget) : aucun pendant le verrouillage
        if self.verrouille and t in BLOQUES and isinstance(obj, QWidget):
            if self._dans_ecran(obj):
                return False
            # clavier visuel (postes sans clavier) : il doit rester utilisable pour taper le code
            from .clavier import FenetreClavier
            if isinstance(obj.window(), FenetreClavier):
                return False
            return True
        return False
