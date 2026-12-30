"""Page Caméras : un onglet par flux, ajout de caméras (webcam, RTSP, fichier, lien web, ONVIF)."""

import os
import time
from datetime import datetime
from urllib.parse import unquote, urlparse

import cv2
import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QScrollArea, QSplitter, QStackedWidget, QTabBar,
                               QVBoxLayout,
                               QWidget)

from . import onvif
from .config import BETA_SANS_BIOMETRIE, NIVEAUX, niveau_effectif
from .sources import Detecteur, dessiner, est_lien_web, slug
from .page_groupes import DialogueGroupe, PageGroupe  # noqa: F401
from .taches import en_arriere_plan
from .ivs import fleches_options
from .vision import copie_zone, point_dans_zone, zones_options
from .widgets import (Bouton, BoutonX, Interrupteur, LabelElide, OutilsZone, Pastille, Rangee, Repliable, VueVideo, Voyant,
                      etiquette, ligne_option, separateur)

CHOIX_NIVEAUX = [("global", "Réglage global")] + [(k, v["nom"]) for k, v in NIVEAUX.items()] + [
    ("personnalise", "Personnalisé")]


def texte_niveau(cle, cfg):
    if cle == "global":
        cle = cfg.get("detection.niveau")
        prefixe = "Réglage global : "
    else:
        prefixe = ""
    if cle == "personnalise":
        m, taille, _, _ = niveau_effectif("personnalise", cfg)
        return f"{prefixe}modèle {os.path.basename(m)} · {taille} px (modifiable dans Réglages › Détection)."
    n = NIVEAUX.get(cle, NIVEAUX["equilibre"])
    return f"{prefixe}{n['nom']} — {n['texte']}"


def decouper_zone(img, ann, zone):
    """Recadre l'image sur une zone (coordonnées 0-1) et ramène les détections dans ce repère.
    zone : dict {"rect"[, "points"]} ou simple rectangle (x1, y1, x2, y2). Pour une forme libre, l'image est
    recadrée sur le rectangle qui l'entoure et l'extérieur de la forme est assombri."""
    if not isinstance(zone, dict):
        zone = {"rect": tuple(zone)}
    rect = zone["rect"]
    h, w = img.shape[:2]
    x0, y0 = int(rect[0] * w), int(rect[1] * h)
    x1, y1 = max(int(rect[2] * w), x0 + 2), max(int(rect[3] * h), y0 + 2)
    crop = img[y0:y1, x0:x1]
    if zone.get("points") and crop.size:
        masque = np.zeros(crop.shape[:2], np.uint8)
        cv2.fillPoly(masque, [np.array([[x * w - x0, y * h - y0] for x, y in zone["points"]], np.int32)], 255)
        sombre = (crop * 0.35).astype(crop.dtype)  # copie : l'image d'origine (partagée) n'est pas modifiée
        crop = np.where(masque[..., None] > 0, crop, sombre)
    if not ann:
        return crop, ann
    cw, ch = x1 - x0, y1 - y0

    def dedans(b):
        return point_dans_zone((b[0] + b[2]) / 2 / w, (b[1] + b[3]) / 2 / h, zone)

    def decaler(b):
        return [b[0] - x0, b[1] - y0, b[2] - x0, b[3] - y0]

    sortie = {"w": cw, "h": ch}
    for cle in ("personnes", "vehicules", "plaques"):
        sortie[cle] = [tuple(decaler(b)) + tuple(b[4:]) for b in ann.get(cle, []) if dedans(b)]
    sortie["visages"] = [dict(v, box=decaler(v["box"])) for v in ann.get("visages", []) if dedans(v["box"])]
    sortie["pistes"] = [dict(p, box=decaler(p["box"])) for p in ann.get("pistes", []) if dedans(p["box"])]
    return crop, sortie


class PageFlux(QWidget):
    """Une caméra : vidéo, détections, réglages propres."""

    def __init__(self, page, nom, source, params=None):
        super().__init__()
        self.page, self.fen = page, page.fen
        self.cfg, self.base = self.fen.cfg, self.fen.base
        p = params or {}
        self.nom = nom
        self.cle = f"flux-{id(self)}"
        self.detecteur = None
        self._img_ref = None
        self._titre = None
        self.voyant_onglet = Voyant(10)
        self.onvif = dict(p["onvif"]) if p.get("onvif") else None
        self._client_onvif = None
        zones = [copie_zone(z) for z in zones_options(p)]
        self.o = {"niveau": p.get("niveau", "global"), "detection": bool(p.get("detection", True)),
                  "visages": bool(p.get("visages", False)),
                  "expressions": bool(p.get("expressions", False)) and not BETA_SANS_BIOMETRIE, "plaques": bool(p.get("plaques", False)),
                  "lire_plaques": bool(p.get("lire_plaques", False)), "enregistrer": bool(p.get("enregistrer", False)), "zones": zones,
                  "fleches": fleches_options(p)}
        self._construire(source)
        if self.onvif:
            self._charger_profils()

    # --- construction -----------------------------------------------------------
    def _construire(self, source):
        racine = QHBoxLayout(self)
        racine.setContentsMargins(0, 10, 0, 0)
        racine.setSpacing(0)
        # Vidéo et panneau des options dans un séparateur : à droite, à gauche ou sous la vidéo (Réglages ›
        # Apparence), largeur réglable à la souris, panneau masquable (bouton en haut à droite ou Ctrl+B).
        self.separateur = QSplitter(Qt.Orientation.Horizontal)
        self.separateur.setChildrenCollapsible(False)
        self.separateur.setHandleWidth(14)
        racine.addWidget(self.separateur)
        self._mode = None

        self.w_video = QWidget()
        gauche = QVBoxLayout(self.w_video)
        gauche.setContentsMargins(0, 0, 0, 0)
        gauche.setSpacing(12)
        entete = QHBoxLayout()
        entete.setSpacing(10)
        self._entete = entete
        self.voyant = Voyant(14)
        entete.addWidget(self.voyant)
        bloc = QVBoxLayout()
        bloc.setSpacing(0)
        self.titre = LabelElide(self.nom)
        self.titre.setObjectName("titre")
        self.sous_titre = LabelElide("Arrêté")
        self.sous_titre.setObjectName("soustitre")
        bloc.addWidget(self.titre)
        bloc.addWidget(self.sous_titre)
        entete.addLayout(bloc, 1)
        # Pastilles et boutons : sur la ligne du titre si la place suffit, sinon sur une seconde ligne
        self.outils = QWidget()
        ho = QHBoxLayout(self.outils)
        ho.setContentsMargins(0, 0, 0, 0)
        ho.setSpacing(10)
        self.p_detection = Pastille("Détection", "o_personne")
        self.p_detection.setToolTip("Analyse de cette caméra (personnes, alertes). Désactivée : l'image reste "
                                    "affichée, sans alerte ni notification.")
        self.p_visages = Pastille("Visages", "o_visage")
        self.p_expr = Pastille("Expressions", "o_visage")
        self.p_plaques = Pastille("Plaques", "o_plaque")
        self.p_visages.setToolTip("Détecter les visages et reconnaître les personnes de la base")
        self.p_expr.setToolTip("Reconnaître l'expression de chaque visage (active aussi les visages)")
        self.p_expr.setVisible(not BETA_SANS_BIOMETRIE)  # bêta 0.16 : retiré (AI Act)
        self.p_plaques.setToolTip("Détecter les véhicules et leurs plaques d'immatriculation")
        for w in (self.p_detection, self.p_visages, self.p_expr, self.p_plaques):
            ho.addWidget(w)
        b_capture = Bouton("", "discret", "capture")
        b_capture.setToolTip("Enregistrer une capture d'écran annotée")
        b_capture.clicked.connect(self._capture)
        ho.addWidget(b_capture)
        b_clip = Bouton("", "discret", "video")
        b_clip.setToolTip("Enregistrer une courte vidéo maintenant (avec les secondes précédentes)")
        b_clip.clicked.connect(self._clip)
        ho.addWidget(b_clip)
        entete.addWidget(self.outils)
        self.b_panneau = Bouton("", "discret", "panneau")
        self.b_panneau.clicked.connect(
            lambda: self.cfg.set("apparence.panneau_options", not self.cfg.get("apparence.panneau_options")))
        entete.addWidget(self.b_panneau)
        gauche.addLayout(entete)
        self._ligne2 = QHBoxLayout()
        self._ligne2.setSpacing(10)
        self._ligne2.addStretch(1)
        gauche.addLayout(self._ligne2)
        self.video = VueVideo()
        self.video.message_vide = "Flux arrêté"
        self.video.definir_zones(self.o["zones"])
        self.video.zonesChangees.connect(self._zones_changees)
        self.video.zoneSelectionnee.connect(self._zone_choisie_sur_image)
        self.video.ivs.definir(self.o["fleches"])
        self.video.flechesChangees.connect(self._fleches_changees)
        self.video.flecheSelectionnee.connect(self._fleche_choisie_sur_image)
        self.video.flecheModeQuitte.connect(lambda: self.b_tracer.setChecked(False))
        gauche.addWidget(self.video, 1)
        self.w_video.setMinimumWidth(320)
        self.w_video.installEventFilter(self)  # largeur changée : pastilles sur une ou deux lignes
        self.separateur.addWidget(self.w_video)

        defil = QScrollArea()
        defil.setWidgetResizable(True)
        defil.setFrameShape(QScrollArea.Shape.NoFrame)
        defil.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        contenu = QWidget()
        col = QVBoxLayout(contenu)
        col.setContentsMargins(0, 0, 12, 8)
        col.setSpacing(10)

        col.addWidget(etiquette("SOURCE", "section"))
        ligne = QHBoxLayout()
        self.champ_source = QLineEdit(source)
        self.champ_source.setPlaceholderText("0, rtsp://…, lien YouTube, fichier")
        self.champ_source.setToolTip("Modifiable même pendant le flux : Entrée pour appliquer")
        self.champ_source.returnPressed.connect(self._source_validee)
        b_parcourir = Bouton("", "discret", "dossier")
        b_parcourir.clicked.connect(self._parcourir)
        ligne.addWidget(self.champ_source, 1)
        ligne.addWidget(b_parcourir)
        col.addLayout(ligne)
        self.b_marche = Bouton("Démarrer", "primaire", "lecture")
        self.b_marche.clicked.connect(self._basculer_marche)
        col.addWidget(self.b_marche)
        b_renommer = Bouton("Renommer la caméra…", "discret")
        b_renommer.clicked.connect(self._renommer)
        col.addWidget(b_renommer)

        if self.onvif:
            col.addSpacing(4)
            col.addWidget(separateur())
            col.addWidget(etiquette("CAMÉRA ONVIF", "section"))
            self.lbl_onvif = etiquette(self.onvif.get("xaddr", ""))
            col.addWidget(self.lbl_onvif)
            col.addWidget(QLabel("Profil vidéo"))
            self.combo_profil = QComboBox()
            self.combo_profil.addItem("Chargement des profils…", None)
            self.combo_profil.setEnabled(False)
            self.combo_profil.setToolTip("Changeable pendant que le flux tourne : il redémarre sur le nouveau profil")
            self.combo_profil.currentIndexChanged.connect(self._profil_choisi)
            col.addWidget(self.combo_profil)
            self.etat_onvif = etiquette("")
            col.addWidget(self.etat_onvif)
            h_onvif = QHBoxLayout()
            b_actualiser = Bouton("Actualiser", "discret")
            b_actualiser.clicked.connect(self._charger_profils)
            b_modif = Bouton("Modifier la connexion…", "discret", "reseau")
            b_modif.clicked.connect(self._modifier_onvif)
            h_onvif.addWidget(b_actualiser)
            h_onvif.addWidget(b_modif, 1)
            col.addLayout(h_onvif)

        col.addSpacing(4)
        col.addWidget(separateur())
        col.addWidget(etiquette("NIVEAU DE SCAN", "section"))
        self.combo_niveau = QComboBox()
        for k, lib in CHOIX_NIVEAUX:
            self.combo_niveau.addItem(lib, k)
        i = self.combo_niveau.findData(self.o["niveau"])
        self.combo_niveau.setCurrentIndex(max(0, i))
        col.addWidget(self.combo_niveau)
        self.lbl_niveau = etiquette("")
        col.addWidget(self.lbl_niveau)

        col.addSpacing(4)
        col.addWidget(separateur())
        col.addWidget(etiquette("OPTIONS", "section"))
        self.i_lire = Interrupteur()
        self.rep_lire = Repliable(ligne_option("Lire le texte des plaques", self.i_lire,
                                               "Reconnaissance optique. Les plaques sont des données personnelles."))
        col.addWidget(self.rep_lire)
        self.i_enreg = Interrupteur()
        col.addWidget(ligne_option("Enregistrer la vidéo annotée", self.i_enreg))

        self._construire_ivs(col)

        col.addSpacing(4)
        col.addWidget(separateur())
        col.addWidget(etiquette("ZONES", "section"))
        col.addWidget(etiquette("Dessinez une ou plusieurs zones sur l'image : la détection se limite aux zones, "
                                "chaque entrée et sortie est notée avec le nom de la zone, et chaque zone peut "
                                "s'afficher seule, agrandie, dans un groupe de caméras."))
        col.addWidget(OutilsZone(self.video))
        col.addWidget(etiquette("Cliquez sur une zone pour afficher ses points. Tirez un point pour déformer, le « + » "
                                "d'un côté (ou un double-clic) pour ajouter un point, Suppr pour le retirer. "
                                "Maj + glisser déplace la zone. Clic droit : renommer, supprimer, autres options."))
        self.liste_zones = QListWidget()
        self.liste_zones.setMaximumHeight(110)
        self.liste_zones.itemDoubleClicked.connect(lambda _it: self._renommer_zone())
        self.liste_zones.currentRowChanged.connect(self._zone_choisie_dans_liste)
        col.addWidget(self.liste_zones)
        h_z = QHBoxLayout()
        b_zr = Bouton("Renommer", "discret")
        b_zr.clicked.connect(self._renommer_zone)
        b_zs = Bouton("Supprimer", "discret")
        b_zs.clicked.connect(self._supprimer_zone)
        b_zt = Bouton("Tout effacer", "discret")
        b_zt.clicked.connect(lambda: self._appliquer_zones([]))
        for b in (b_zr, b_zs, b_zt):
            h_z.addWidget(b)
        col.addLayout(h_z)
        self._remplir_zones()
        col.addStretch(1)
        defil.setWidget(contenu)
        self.panneau = QWidget()
        self.panneau.setMinimumWidth(270)
        self.panneau.setMinimumHeight(160)
        droite = QVBoxLayout(self.panneau)
        droite.setContentsMargins(0, 0, 0, 0)
        droite.addWidget(defil, 1)
        b_fermer = Bouton("Fermer cette caméra", "danger")
        b_fermer.clicked.connect(lambda: self.page.fermer(self))
        droite.addWidget(b_fermer)
        self.separateur.addWidget(self.panneau)
        self.separateur.setStretchFactor(0, 1)
        self.separateur.setStretchFactor(1, 0)

        self.p_detection.regler(self.o["detection"])
        self.p_visages.regler(self.o["visages"])
        self.p_expr.regler(self.o["expressions"])
        self.p_plaques.regler(self.o["plaques"])
        self.i_lire.regler(self.o["lire_plaques"])
        self.i_enreg.regler(self.o["enregistrer"])
        self.rep_lire.ouvrir(self.o["plaques"], instantane=True)
        for w in (self.p_detection, self.p_visages, self.p_expr, self.p_plaques, self.i_lire, self.i_enreg):
            w.toggled.connect(self._sync)
        self.p_plaques.toggled.connect(self.rep_lire.ouvrir)
        self.combo_niveau.currentIndexChanged.connect(self._niveau_change)
        self._sync()
        self.appliquer_disposition()

    # --- disposition : panneau des options et barre d'outils -----------------------------------
    def appliquer_disposition(self):
        """Place le panneau des options selon Réglages › Apparence et la place disponible."""
        voulu = str(self.cfg.get("apparence.disposition") or "auto")
        mode = voulu if voulu != "auto" else ("droite" if self.width() >= 920 or not self.isVisible() else "dessous")
        visible = bool(self.cfg.get("apparence.panneau_options"))
        if mode != self._mode:
            self._mode = mode
            self.separateur.setOrientation(Qt.Orientation.Vertical if mode == "dessous" else Qt.Orientation.Horizontal)
            premier = self.panneau if mode == "gauche" else self.w_video
            if self.separateur.widget(0) is not premier:
                self.separateur.insertWidget(0, premier)
            i_video = self.separateur.indexOf(self.w_video)
            self.separateur.setStretchFactor(i_video, 1)
            self.separateur.setStretchFactor(1 - i_video, 0)
            total = max(400, self.separateur.width() if mode != "dessous" else self.separateur.height())
            panneau = 340 if mode != "dessous" else max(180, int(total * 0.38))
            tailles = [total - panneau, panneau]
            self.separateur.setSizes(tailles if i_video == 0 else tailles[::-1])
        self.panneau.setVisible(visible)
        self.b_panneau.definir_style("discret" if visible else "primaire")
        self.b_panneau.setToolTip(("Masquer" if visible else "Afficher") + " le panneau des options (Ctrl+B)")
        self._placer_outils()

    def _placer_outils(self):
        """Pastilles sur la ligne du titre si elles tiennent, sinon sur une seconde ligne."""
        besoin = self.outils.sizeHint().width() + self.b_panneau.sizeHint().width() + 200
        bas = self.w_video.width() < besoin
        dans_entete = self._entete.indexOf(self.outils) >= 0
        if bas and dans_entete:
            self._entete.removeWidget(self.outils)
            self._ligne2.insertWidget(0, self.outils)
        elif not bas and not dans_entete:
            self._ligne2.removeWidget(self.outils)
            self._entete.insertWidget(self._entete.indexOf(self.b_panneau), self.outils)

    def eventFilter(self, objet, e):
        if objet is self.w_video and e.type() == e.Type.Resize:
            QTimer.singleShot(0, self._placer_outils)
        return super().eventFilter(objet, e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if not getattr(self, "_disposition_prevue", False):
            self._disposition_prevue = True

            def appliquer():
                self._disposition_prevue = False
                self.appliquer_disposition()
            QTimer.singleShot(0, appliquer)

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self.appliquer_disposition)

    # --- actions ----------------------------------------------------------------------
    def _parcourir(self):
        chemin, _ = QFileDialog.getOpenFileName(self, "Choisir une vidéo", "",
                                                "Vidéos (*.mp4 *.avi *.mkv *.mov *.webm);;Tous les fichiers (*.*)")
        if chemin:
            self.champ_source.setText(chemin)

    def _basculer_marche(self):
        self.arreter() if self.en_cours() else self.demarrer()

    def demarrer(self):
        self.arreter(sauver=False)
        source = self.champ_source.text().strip()
        if not source:
            self.fen.toast("Indiquez une source.", "erreur")
            return
        self._sync()
        self.video.effacer()
        self._img_ref = None
        self.voulue = True  # « doit tourner » : reste vrai si la caméra s'arrête toute seule
        self.detecteur = Detecteur(self.nom, source, self.o, self.cfg, self.base, self.fen.evenements)
        self.detecteur.start()
        self.b_marche.setText("Arrêter")
        self.b_marche.definir_style("discret")
        self.b_marche.definir_icone("pause")
        self.page.sauver()

    def arreter(self, sauver=True):
        self.voulue = False
        if self.detecteur is not None:
            self.detecteur.arreter()
            self.detecteur = None
            self.video.effacer()
            self._img_ref = None
            self.b_marche.setText("Démarrer")
            self.b_marche.definir_style("primaire")
            self.b_marche.definir_icone("lecture")
            if sauver:
                self.page.sauver()

    def en_cours(self):
        return self.detecteur is not None and self.detecteur.is_alive()

    def recoit_image(self):
        return self.detecteur is not None and self.detecteur.recoit_image()

    def voulue_sans_image(self):
        """Devrait tourner mais ne donne aucune image depuis plus de 15 s."""
        d = self.detecteur
        if not getattr(self, "voulue", False) or self.recoit_image() or not (self.en_cours() or self._relancable()):
            self._t_noir = None
            return False
        if getattr(self, "_t_noir", None) is None:
            self._t_noir = time.monotonic()
        return time.monotonic() - self._t_noir > 15 and d is not None

    def _relancable(self):
        """Caméra (webcam ou réseau) arrêtée toute seule, par opposition à un fichier ou une vidéo terminée."""
        from .sources import est_lien_web
        src = self.champ_source.text().strip()
        return getattr(self, "voulue", False) and (src.isdigit() or ("://" in src and not est_lien_web(src)))

    def surveiller(self):
        """Relance une caméra qui s'est arrêtée toute seule (modèle pas encore téléchargé, webcam rebranchée…)."""
        if self.en_cours() or not self._relancable():
            self._t_mort = None
            return
        if getattr(self, "_t_mort", None) is None:
            self._t_mort = time.monotonic()
        elif time.monotonic() - self._t_mort >= 30:
            self._t_mort = None
            self.demarrer()

    def _niveau_change(self):
        self.o["niveau"] = self.combo_niveau.currentData()
        self.lbl_niveau.setText(texte_niveau(self.o["niveau"], self.cfg))
        if self.en_cours():  # le modèle change : on relance proprement
            self.demarrer()
        else:
            self.page.sauver()

    def maj_niveau(self):
        self.lbl_niveau.setText(texte_niveau(self.combo_niveau.currentData(), self.cfg))

    def _capture(self):
        d = self.detecteur
        if d is None or d.derniere_image is None:
            self.fen.toast("Démarrez la caméra pour faire une capture.")
            return
        with d.lock:
            img, ann = d.derniere_image.copy(), d.annotations
        dossier = self.cfg.dossier_sortie()
        os.makedirs(dossier, exist_ok=True)
        chemin = os.path.join(dossier, datetime.now().strftime("capture_%Y%m%d_%H%M%S_") + slug(self.nom) + ".jpg")
        from .confidentialite import proteger
        img = proteger(img, ann, self.cfg)  # têtes floutées si l'option est cochée
        cv2.imwrite(chemin, dessiner(img.copy(), ann) if ann else img)
        self.fen.toast(f"Capture enregistrée : {os.path.basename(chemin)}", "ok")

    def _clip(self):
        d = self.detecteur
        if d is None or not self.en_cours() or d.derniere_image is None:
            self.fen.toast("Démarrez la caméra pour enregistrer une vidéo.")
            return
        d.clips.declencher("manuel", "Vidéo enregistrée à la main", force=True)
        avant, apres = self.cfg.get("clips.avant"), self.cfg.get("clips.apres")
        self.fen.toast(f"Enregistrement d'une vidéo ({avant:g} s avant + {apres:g} s après)…")

    # --- IVS : flèches de franchissement ------------------------------------------------------
    def _construire_ivs(self, col):
        col.addSpacing(4)
        col.addWidget(separateur())
        col.addWidget(etiquette("IVS · FRANCHISSEMENT", "section"))
        col.addWidget(etiquette("1. « Tracer des flèches », puis glissez sur l'image dans le SENS du passage à "
                                "surveiller, de A vers B (ex. A « Rayon » → B « Sortie de secours »).\n"
                                "2. Une personne qui part de la zone verte (côté A) et arrive dans la zone orange "
                                "(côté B) est signalée. Le sens inverse ne déclenche rien.\n"
                                "3. Élargissez la zone si des passages sont ratés, rétrécissez-la si elle touche "
                                "une allée voisine. La détection doit être active."))
        self.b_tracer = Bouton("Tracer des flèches", "discret", "fleche")
        self.b_tracer.setCheckable(True)
        self.b_tracer.setToolTip("Glissez sur l'image de A vers B. Tirez un bout pour le déplacer, le trait pour "
                                 "déplacer la flèche. Clic droit : renommer, inverser, alarme, supprimer.")
        self.b_tracer.toggled.connect(self._mode_trace)
        col.addWidget(self.b_tracer)
        self.liste_fleches = QListWidget()
        self.liste_fleches.setMaximumHeight(96)
        self.liste_fleches.currentRowChanged.connect(self._fleche_choisie_dans_liste)
        self.liste_fleches.itemDoubleClicked.connect(lambda _it: self._renommer_fleche("nom"))
        col.addWidget(self.liste_fleches)
        self.w_fleche = QWidget()
        g = QGridLayout(self.w_fleche)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(6)
        self.champ_a, self.champ_b = QLineEdit(), QLineEdit()
        for ligne, (lib, ch, cle) in enumerate((("Point A", self.champ_a, "nom_a"), ("Point B", self.champ_b, "nom_b"))):
            ch.setMaxLength(40)
            ch.setPlaceholderText("A" if cle == "nom_a" else "B")
            ch.editingFinished.connect(lambda c=cle, w=ch: self._modifier_fleche(**{c: w.text().strip() or c[-1].upper()}))
            g.addWidget(QLabel(lib), ligne, 0)
            g.addWidget(ch, ligne, 1)
        self.case_alarme = QCheckBox("Activer l'alarme (alerte + son sur ce PC)")
        self.case_alarme.toggled.connect(lambda c: self._modifier_fleche(alarme=bool(c)))
        g.addWidget(self.case_alarme, 2, 0, 1, 2)
        from PySide6.QtWidgets import QSlider
        self.curseur_largeur = QSlider(Qt.Orientation.Horizontal)
        self.curseur_largeur.setRange(3, 40)
        self.curseur_largeur.setToolTip("Largeur de la zone autour de la flèche dans laquelle une personne est suivie.")
        self.lbl_largeur = QLabel("")
        self.curseur_largeur.valueChanged.connect(lambda v_: self.lbl_largeur.setText(f"{v_ * 2} %"))
        self.curseur_largeur.sliderReleased.connect(lambda: self._modifier_fleche(largeur=self.curseur_largeur.value() / 100))
        g.addWidget(QLabel("Largeur de la zone"), 3, 0)
        hl = QHBoxLayout()
        hl.addWidget(self.curseur_largeur, 1)
        hl.addWidget(self.lbl_largeur)
        g.addLayout(hl, 3, 1)
        g.setColumnStretch(1, 1)
        col.addWidget(self.w_fleche)
        h = Rangee(espacement=6)
        for texte, f in (("Renommer", lambda: self._renommer_fleche("nom")), ("Inverser", self._inverser_fleche),
                         ("Supprimer", self._supprimer_fleche), ("Tester l'alarme", lambda: self.fen.alarme.jouer(repetitions=1))):
            b = Bouton(texte, "discret")
            b.clicked.connect(f)
            h.addWidget(b)
            if texte != "Tester l'alarme":
                self._boutons_fleche = getattr(self, "_boutons_fleche", []) + [b]
        col.addLayout(h)
        self._remplir_fleches()

    def _mode_trace(self, actif):
        self.video.ivs.regler_actif(actif)
        self.b_tracer.setText("Terminer le tracé" if actif else "Tracer des flèches")
        if actif:
            self.video.setFocus()

    def _remplir_fleches(self):
        sel = self.video.ivs.sel
        self.liste_fleches.blockSignals(True)
        self.liste_fleches.clear()
        for f in self.o["fleches"]:
            self.liste_fleches.addItem(f"{f['nom']}   ·   {f['nom_a']} → {f['nom_b']}"
                                       + ("   ·   alarme" if f["alarme"] else ""))
        if not self.o["fleches"]:
            self.liste_fleches.addItem("Aucune flèche")
        if sel is not None and sel < len(self.o["fleches"]):
            self.liste_fleches.setCurrentRow(sel)
        self.liste_fleches.blockSignals(False)
        self._maj_fiche_fleche()

    def _fleche_courante(self):
        i = self.video.ivs.sel
        return i if i is not None and i < len(self.o["fleches"]) else None

    def _maj_fiche_fleche(self):
        i = self._fleche_courante()
        f = self.o["fleches"][i] if i is not None else None
        self.w_fleche.setEnabled(f is not None)
        for b in getattr(self, "_boutons_fleche", []):
            b.setEnabled(f is not None)
        for w, v in ((self.champ_a, f["nom_a"] if f else ""), (self.champ_b, f["nom_b"] if f else "")):
            if not w.hasFocus():
                w.setText(v)
        self.case_alarme.blockSignals(True)
        self.case_alarme.setChecked(bool(f and f["alarme"]))
        self.case_alarme.blockSignals(False)
        self.curseur_largeur.blockSignals(True)
        self.curseur_largeur.setValue(int(round((f["largeur"] if f else 0.12) * 100)))
        self.curseur_largeur.blockSignals(False)
        self.lbl_largeur.setText(f"{self.curseur_largeur.value() * 2} %")

    def _fleches_changees(self, fleches):
        self.o["fleches"] = [dict(f) for f in fleches]
        self._remplir_fleches()
        self.page.sauver()

    def _fleche_choisie_sur_image(self, i):
        self.liste_fleches.blockSignals(True)
        self.liste_fleches.setCurrentRow(i if 0 <= i < len(self.o["fleches"]) else -1)
        self.liste_fleches.blockSignals(False)
        self._maj_fiche_fleche()

    def _fleche_choisie_dans_liste(self, i):
        self.video.ivs.selectionner(i if 0 <= i < len(self.o["fleches"]) else None, emettre=False)
        self._maj_fiche_fleche()

    def _modifier_fleche(self, **champs):
        i = self._fleche_courante()
        if i is not None and any(self.o["fleches"][i].get(k) != v for k, v in champs.items()):
            self.video.ivs.modifier(i, **champs)

    def _renommer_fleche(self, champ):
        i = self._fleche_courante()
        if i is not None:
            self.video.ivs.renommer(i, champ)

    def _inverser_fleche(self):
        i = self._fleche_courante()
        if i is not None:
            self.video.ivs.inverser(i)

    def _supprimer_fleche(self):
        i = self._fleche_courante()
        if i is not None:
            self.video.ivs.supprimer(i)

    # --- zones ------------------------------------------------------------------------------
    def _remplir_zones(self):
        self.liste_zones.blockSignals(True)
        self.liste_zones.clear()
        for z in self.o["zones"]:
            x1, y1, x2, y2 = z["rect"]
            forme = f"forme à {len(z['points'])} points" if z.get("points") else "rectangle"
            self.liste_zones.addItem(f"{z['nom']}   ·   {forme}, {round((x2 - x1) * 100)} × {round((y2 - y1) * 100)} %")
        if not self.o["zones"]:
            self.liste_zones.addItem("Aucune zone : toute l'image est analysée")
        sel = self.video._sel
        if sel is not None and sel < len(self.o["zones"]):
            self.liste_zones.setCurrentRow(sel)
        self.liste_zones.blockSignals(False)

    def _zone_choisie_sur_image(self, i):
        self.liste_zones.blockSignals(True)
        self.liste_zones.setCurrentRow(i if 0 <= i < len(self.o["zones"]) else -1)
        self.liste_zones.blockSignals(False)

    def _zone_choisie_dans_liste(self, i):
        self.video.selectionner_zone(i if 0 <= i < len(self.o["zones"]) else -1)

    def _zones_changees(self, zones):
        """Appelée par la vue vidéo (dessin, renommage, suppression au clic droit)."""
        anciennes = self.o["zones"]
        self.o["zones"] = [copie_zone(z) for z in zones]
        self._remplir_zones()
        self.page.zones_modifiees(self, anciennes, self.o["zones"])
        self.page.sauver()

    def _appliquer_zones(self, zones):
        self.video.definir_zones(zones)
        self._zones_changees(self.video.zones())

    def _zone_courante(self):
        i = self.liste_zones.currentRow()
        return i if 0 <= i < len(self.o["zones"]) else None

    def _renommer_zone(self):
        i = self._zone_courante()
        if i is None:
            return
        nom, ok = QInputDialog.getText(self, "Renommer la zone", "Nom de la zone :", text=self.o["zones"][i]["nom"])
        nom = nom.strip()
        if ok and nom:
            if any(z["nom"] == nom for j, z in enumerate(self.o["zones"]) if j != i):
                self.fen.toast("Une autre zone porte déjà ce nom.", "erreur")
                return
            zones = [dict(z) for z in self.o["zones"]]
            zones[i]["nom"] = nom
            self._appliquer_zones(zones)

    def _supprimer_zone(self):
        i = self._zone_courante()
        if i is not None:
            self._appliquer_zones([z for j, z in enumerate(self.o["zones"]) if j != i])

    def rect_zone(self, nom):
        return next((tuple(z["rect"]) for z in self.o["zones"] if z["nom"] == nom), None)

    def zone_par_nom(self, nom):
        return next((z for z in self.o["zones"] if z["nom"] == nom), None)

    # --- source, nom et ONVIF (modifiables pendant le flux) ---------------------------------
    def _source_validee(self):
        if self.en_cours():
            self.demarrer()
            self.fen.toast(f"{self.nom} : nouvelle source appliquée.")
        else:
            self.page.sauver()

    def _renommer(self):
        nom, ok = QInputDialog.getText(self, "Renommer la caméra", "Nom de la caméra :", text=self.nom)
        nom = nom.strip()
        if ok and nom and nom != self.nom:
            self.page.renommer_camera(self, nom)

    def _mot_de_passe_onvif(self):
        try:
            return unquote(urlparse(self.champ_source.text().strip()).password or "")
        except ValueError:
            return ""

    def _charger_profils(self):
        if not self.onvif:
            return
        from .taches import en_arriere_plan
        self.etat_onvif.setText("Connexion à la caméra…")
        self.combo_profil.setEnabled(False)
        # Rappels = méthodes de ce widget (et non des lambdas) : Qt les exécute dans le fil de l'interface.
        self._client_en_cours = onvif.ClientOnvif(self.onvif.get("xaddr", ""), self.onvif.get("utilisateur", ""),
                                                  self._mot_de_passe_onvif())
        en_arriere_plan(self._client_en_cours.connecter, self._profils_recus, self._erreur_onvif)

    def _vivant(self):
        try:
            import shiboken6
            return shiboken6.isValid(self) and self.page is not None
        except Exception:  # noqa: BLE001
            return True

    def _profils_recus(self, profils):
        if not self._vivant():
            return
        self._client_onvif = self._client_en_cours
        self.combo_profil.blockSignals(True)
        self.combo_profil.clear()
        for p in profils:
            self.combo_profil.addItem(f"{p['nom']} · {p['largeur']}×{p['hauteur']} · {p['encodage']}", p["jeton"])
        i = self.combo_profil.findData(self.onvif.get("profil"))
        self.combo_profil.setCurrentIndex(max(0, i))
        self.combo_profil.blockSignals(False)
        self.combo_profil.setEnabled(True)
        self.etat_onvif.setText(f"Connecté · {len(profils)} profil(s). Changer de profil redémarre le flux.")

    def _erreur_onvif(self, msg):
        if not self._vivant():
            return
        self.etat_onvif.setText(f"Profils indisponibles : {msg}")
        self.combo_profil.setEnabled(self._client_onvif is not None)

    def _profil_choisi(self, _i=None):
        jeton = self.combo_profil.currentData()
        if not jeton or self._client_onvif is None or jeton == self.onvif.get("profil"):
            return
        from .taches import en_arriere_plan
        self.combo_profil.setEnabled(False)
        self.etat_onvif.setText("Changement de profil…")
        self._jeton_en_cours = jeton
        en_arriere_plan(self._client_onvif.adresse_flux, self._profil_applique, self._erreur_onvif, jeton)

    def _profil_applique(self, uri):
        if not self._vivant():
            return
        self.onvif["profil"] = self._jeton_en_cours
        self.champ_source.setText(uri)
        self.combo_profil.setEnabled(True)
        self.etat_onvif.setText(f"Profil « {self.combo_profil.currentText().split(' · ')[0]} » appliqué.")
        if self.en_cours():
            self.demarrer()
        else:
            self.page.sauver()

    def _modifier_onvif(self):
        d = DialogueOnvif(self, self.cfg, self.nom, modification={
            "xaddr": self.onvif.get("xaddr", ""), "utilisateur": self.onvif.get("utilisateur", ""),
            "mot_de_passe": self._mot_de_passe_onvif(), "profil": self.onvif.get("profil")})
        if d.exec() != QDialog.DialogCode.Accepted or not d.resultat:
            return
        nom, source, params = d.resultat
        self.onvif = dict(params["onvif"])
        self.lbl_onvif.setText(self.onvif.get("xaddr", ""))
        self.champ_source.setText(source)
        if nom and nom != self.nom:
            self.page.renommer_camera(self, nom)
        self._charger_profils()
        if self.en_cours():
            self.demarrer()
        else:
            self.page.sauver()
        self.fen.toast(f"{self.nom} : connexion ONVIF mise à jour.", "ok")

    def regler_detection(self, actif):
        """Depuis FluxLite (pilotage à distance) : même effet qu'un clic sur la pastille."""
        self.p_detection.regler(bool(actif))
        self._sync()

    def _sync(self, *_):
        self.o["detection"] = self.p_detection.isChecked()
        self.o["expressions"] = self.p_expr.isChecked() and not BETA_SANS_BIOMETRIE
        self.o["visages"] = self.p_visages.isChecked() or self.o["expressions"]
        self.o["plaques"] = self.p_plaques.isChecked()
        self.o["lire_plaques"] = self.i_lire.isChecked() and self.o["plaques"]
        self.o["enregistrer"] = self.i_enreg.isChecked()
        self.lbl_niveau.setText(texte_niveau(self.combo_niveau.currentData(), self.cfg))
        self.page.sauver()

    def exporter(self):
        return {"nom": self.nom, "source": self.champ_source.text().strip(), "niveau": self.o["niveau"],
                "detection": self.o["detection"], "visages": self.p_visages.isChecked(), "expressions": self.o["expressions"],
                "plaques": self.o["plaques"], "lire_plaques": self.i_lire.isChecked(),
                "zones": [dict(z) for z in self.o["zones"]], "actif": self.en_cours() or self._relancable(), "enregistrer": self.o["enregistrer"],
                "fleches": [dict(f) for f in self.o["fleches"]],
                "onvif": self.onvif}

    # --- rafraîchissement ----------------------------------------------------------------
    def alimenter_vue(self, vue, zone=None, titre=None):
        """Envoie l'image courante dans une vignette de mur vidéo (VueVideo compacte). Renvoie l'état.
        zone = nom d'une zone : la vignette montre seulement cette partie de l'image, agrandie."""
        d = self.detecteur
        titre = titre or self.nom
        zone_d = self.zone_par_nom(zone) if zone else None
        rect = tuple(zone_d["rect"]) if zone_d else None
        if zone and rect is None:
            if vue._image is not None:
                vue.effacer()
            vue.message_vide = "Zone supprimée"
            vue.regler_etat("arret", "", [], 0.0, [titre])
            return "arret"
        if d is None:
            if vue._image is not None:
                vue.effacer()
            vue._ref_img = vue._ref_ann = None
            vue.regler_etat("arret", "", [], 0.0, [titre])
            return "arret"
        actif = self.en_cours()
        with d.lock:
            img, ann, fps, heure = d.derniere_image, d.annotations, d.fps, d.heure_image
        if zone_d is not None and img is not None:
            img, ann = decouper_zone(img, ann, zone_d)
        nb_p = len((ann or {}).get("personnes", []))
        if not actif:
            etat, statut = "arret", d.statut
        elif d.charge or img is None:
            etat, statut = "chargement", d.statut
        elif nb_p:
            etat, statut = "alerte", f"{nb_p} personne{'s' if nb_p > 1 else ''}"
        else:
            etat, statut = "direct", "En direct"
        source_img = d.derniere_image
        if img is not None and source_img is not getattr(vue, "_ref_img", None):
            vue._ref_img, vue._ref_ann = source_img, d.annotations
            vue.definir_image(img, ann or {}, heure)
        elif d.annotations is not None and d.annotations is not getattr(vue, "_ref_ann", None):
            vue._ref_ann = d.annotations
            vue.definir_annotations(ann or {})
        res = d.resolution
        if res and rect is not None:
            res = (round(res[0] * (rect[2] - rect[0])), round(res[1] * (rect[3] - rect[1])))
        vue.regler_etat(etat, statut if etat != "arret" else "", [], fps,
                        [titre] + ([f"{res[0]}×{res[1]}"] if res else []))
        return etat

    def mise_a_jour(self, visible):
        d = self.detecteur
        actif = self.en_cours()
        etat, statut, nb_p = "arret", "Arrêté", 0
        compteurs, badges, fps = [], [], 0.0
        if d is not None:
            with d.lock:
                img, ann, fps, heure = d.derniere_image, d.annotations, d.fps, d.heure_image
            ann = ann or {}
            nb_p = len(ann.get("personnes", []))
            if actif:
                if d.charge or img is None:
                    etat, statut = "chargement", d.statut
                elif nb_p:
                    etat, statut = "alerte", f"{nb_p} personne{'s' if nb_p > 1 else ''}"
                else:
                    etat, statut = "direct", "En direct"
            else:
                statut = d.statut
            compteurs = [("Personnes", nb_p, "o_personne")]
            if self.o["visages"]:
                compteurs.append(("Visages", len(ann.get("visages", [])), "o_visage"))
                connus = sum(1 for p in ann.get("pistes", []) if p.get("personne") and p["personne"][2] != "inconnu")
                if connus:
                    compteurs.append(("Reconnues", connus, "succes"))
            if self.o["plaques"]:
                compteurs += [("Véhicules", len(ann.get("vehicules", [])), "o_vehicule"),
                              ("Plaques", len(ann.get("plaques", [])), "o_plaque")]
            if actif and d.resolution:
                badges.append(f"{d.resolution[0]}×{d.resolution[1]}")
            if actif and d.pipeline.libelle_niveau:
                badges.append(d.pipeline.libelle_niveau)
            if ann.get("basse_lumiere"):
                badges.append("Basse lumière")
            if actif and d.detection_coupee:
                from .horaire import actif_maintenant
                badges.append("Hors plage horaire" if not actif_maintenant(self.cfg) else "Détection désactivée")
            if visible and img is not None and img is not self._img_ref:
                self._img_ref = img
                self._ann_ref = d.annotations
                self.video.definir_image(img, ann, heure)
            elif visible and d.annotations is not None and d.annotations is not getattr(self, "_ann_ref", None):
                self._ann_ref = d.annotations
                self.video.definir_annotations(ann)
        self.voyant_onglet.regler(etat)
        self.voyant.regler(etat)
        if visible:
            self.video.regler_etat(etat, statut if etat != "arret" else "", compteurs, fps, badges)
            if etat in ("direct", "alerte") and d is not None:
                delai = getattr(self.video, "delai_affichage", 0.0)
                res = f"{d.resolution[0]}×{d.resolution[1]} · " if d.resolution else ""
                from .horaire import actif_maintenant
                analyse = ("hors plage horaire" if d.detection_coupee and not actif_maintenant(self.cfg) else
                           "détection désactivée" if d.detection_coupee else
                           "analyse en veille (rien ne bouge)" if d.veille else
                           f"analyse {d.pipeline.temps_analyse * 1000:.0f} ms ({d.fps_analyse:.0f}/s)")
                moteur = {"openvino": " · OpenVINO", "onnx": " · ONNX"}.get(d.pipeline.moteur, "")
                if d.pipeline.boost is not None:
                    moteur = " · Boost"
                self.sous_titre.setText(f"{statut} · {res}{fps:.0f} img/s · {analyse}{moteur}")
                self.sous_titre.setToolTip(f"Délai d'affichage : {delai * 1000:.0f} ms")
            else:
                self.sous_titre.setText(statut)
        titre = self.nom + (f"  ·  {nb_p}" if actif and nb_p else "")
        if titre != self._titre:
            self._titre = titre
            self.page.titre_onglet(self, titre)
        return etat


# ---------------------------------------------------------------------------
# Fenêtres d'ajout
# ---------------------------------------------------------------------------
class DialogueFlux(QDialog):
    def __init__(self, parent, nom_defaut):
        super().__init__(parent)
        self.setWindowTitle("Ajouter une caméra")
        self.setMinimumWidth(500)
        self.resultat = None
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 24, 26, 22)
        v.setSpacing(10)
        t = QLabel("Ajouter une caméra")
        t.setObjectName("grand")
        v.addWidget(t)
        v.addWidget(etiquette("Webcam, caméra réseau (RTSP/HTTP), fichier vidéo ou lien web (YouTube en direct…). "
                              "Pour une caméra ONVIF, utilisez plutôt « Caméra ONVIF »."))
        v.addSpacing(6)
        v.addWidget(QLabel("Nom"))
        self.nom = QLineEdit(nom_defaut)
        v.addWidget(self.nom)
        v.addWidget(QLabel("Source"))
        h = QHBoxLayout()
        self.source = QLineEdit("0")
        self.source.setPlaceholderText("0, rtsp://utilisateur:mdp@192.168.1.20:554/stream1, fichier, lien…")
        b = Bouton("Parcourir…", "discret", "dossier")
        b.clicked.connect(self._parcourir)
        h.addWidget(self.source, 1)
        h.addWidget(b)
        v.addLayout(h)
        self.indice = etiquette("")
        v.addWidget(self.indice)
        self.source.textChanged.connect(self._indice)
        self._indice()
        v.addSpacing(10)
        h2 = QHBoxLayout()
        h2.addStretch(1)
        b_annuler = Bouton("Annuler")
        b_annuler.clicked.connect(self.reject)
        b_ok = Bouton("Ajouter et démarrer", "primaire")
        b_ok.clicked.connect(self._ok)
        b_ok.setDefault(True)
        h2.addWidget(b_annuler)
        h2.addWidget(b_ok)
        v.addLayout(h2)

    def _indice(self):
        s = self.source.text().strip()
        if s.isdigit():
            t = f"Webcam n° {s} de cet ordinateur."
        elif s.lower().startswith("rtsp"):
            t = "Flux RTSP d'une caméra réseau."
        elif est_lien_web(s):
            t = "Lien web : la vidéo sera trouvée automatiquement (yt-dlp)."
        elif os.path.isfile(s):
            t = "Fichier vidéo."
        else:
            t = "Adresse directe d'un flux vidéo." if "://" in s else ""
        self.indice.setText(t)

    def _parcourir(self):
        chemin, _ = QFileDialog.getOpenFileName(self, "Choisir une vidéo", "",
                                                "Vidéos (*.mp4 *.avi *.mkv *.mov *.webm);;Tous les fichiers (*.*)")
        if chemin:
            self.source.setText(chemin)

    def _ok(self):
        source = self.source.text().strip()
        if not source:
            self.source.setFocus()
            return
        self.resultat = (self.nom.text().strip() or "Caméra", source, {})
        self.accept()


class DialogueOnvif(QDialog):
    """Recherche les caméras ONVIF du réseau, se connecte et choisit le profil vidéo."""

    def __init__(self, parent, cfg, nom_defaut, modification=None):
        super().__init__(parent)
        self.cfg = cfg
        self.modification = modification
        self.setWindowTitle("Caméra ONVIF")
        self.setMinimumWidth(560)
        self.resultat = None
        self.client = None
        self.profils = []
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 24, 26, 22)
        v.setSpacing(10)
        t = QLabel("Caméra ONVIF")
        t.setObjectName("grand")
        v.addWidget(t)
        v.addWidget(etiquette("Recherchez les caméras de votre réseau ou saisissez leur adresse, puis connectez-vous "
                              "avec l'identifiant de la caméra."))
        h = QHBoxLayout()
        self.b_rechercher = Bouton("Rechercher sur le réseau", "discret", "reseau")
        self.b_rechercher.clicked.connect(self._rechercher)
        h.addWidget(self.b_rechercher)
        self.lbl_recherche = etiquette("", "soustitre")
        h.addWidget(self.lbl_recherche, 1)
        v.addLayout(h)
        self.liste = QListWidget()
        self.liste.setMaximumHeight(130)
        self.liste.itemClicked.connect(lambda it: self.adresse.setText(it.data(Qt.ItemDataRole.UserRole)))
        v.addWidget(self.liste)
        v.addWidget(QLabel("Adresse de la caméra"))
        self.adresse = QLineEdit()
        self.adresse.setPlaceholderText("192.168.1.20  ou  192.168.1.20:8080  ou  http://…/onvif/device_service")
        v.addWidget(self.adresse)
        h2 = QHBoxLayout()
        c1, c2 = QVBoxLayout(), QVBoxLayout()
        c1.addWidget(QLabel("Identifiant"))
        self.user = QLineEdit("admin")
        c1.addWidget(self.user)
        c2.addWidget(QLabel("Mot de passe"))
        self.mdp = QLineEdit()
        self.mdp.setEchoMode(QLineEdit.EchoMode.Password)
        c2.addWidget(self.mdp)
        h2.addLayout(c1)
        h2.addLayout(c2)
        v.addLayout(h2)
        self.b_connecter = Bouton("Se connecter", "discret")
        self.b_connecter.clicked.connect(self._connecter)
        v.addWidget(self.b_connecter)
        self.etat = etiquette("")
        v.addWidget(self.etat)
        v.addWidget(QLabel("Profil vidéo"))
        self.combo_profil = QComboBox()
        self.combo_profil.setEnabled(False)
        v.addWidget(self.combo_profil)
        v.addWidget(QLabel("Nom dans Flux"))
        self.nom = QLineEdit(nom_defaut)
        v.addWidget(self.nom)
        v.addSpacing(8)
        h3 = QHBoxLayout()
        h3.addStretch(1)
        b_annuler = Bouton("Annuler")
        b_annuler.clicked.connect(self.reject)
        self.b_ok = Bouton("Appliquer" if modification else "Ajouter et démarrer", "primaire")
        self.b_ok.setEnabled(False)
        self.b_ok.clicked.connect(self._ok)
        h3.addWidget(b_annuler)
        h3.addWidget(self.b_ok)
        v.addLayout(h3)
        if modification:  # caméra existante (même en marche) : on reprend ses réglages et on se reconnecte
            t.setText("Modifier la caméra ONVIF")
            self.adresse.setText(modification.get("xaddr", ""))
            self.user.setText(modification.get("utilisateur", ""))
            self.mdp.setText(modification.get("mot_de_passe", ""))
            if self.adresse.text():
                self._connecter()

    def _rechercher(self):
        self.b_rechercher.setEnabled(False)
        self.lbl_recherche.setText("Recherche en cours…")
        self.liste.clear()
        en_arriere_plan(onvif.decouvrir, self._trouvees, self._erreur_recherche, self.cfg.get("onvif.delai_recherche"))

    def _trouvees(self, cameras):
        self.b_rechercher.setEnabled(True)
        self.lbl_recherche.setText(f"{len(cameras)} caméra(s) trouvée(s)" if cameras else
                                   "Aucune caméra n'a répondu. Vérifiez qu'elle est sur le même réseau et que l'ONVIF "
                                   "est activé dans ses réglages.")
        for c in cameras:
            it = QListWidgetItem(f"{c['nom']}   ·   {c['ip']}" + (f"   ·   {c['modele']}" if c["modele"] else ""))
            it.setData(Qt.ItemDataRole.UserRole, c["xaddr"])
            self.liste.addItem(it)
        if len(cameras) == 1:
            self.adresse.setText(cameras[0]["xaddr"])
            if self.nom.text().startswith("Caméra"):
                self.nom.setText(cameras[0]["nom"])

    def _erreur_recherche(self, msg):
        self.b_rechercher.setEnabled(True)
        self.lbl_recherche.setText(f"Recherche impossible : {msg}")

    def _connecter(self):
        if not self.adresse.text().strip():
            self.adresse.setFocus()
            return
        self.client = onvif.ClientOnvif(self.adresse.text(), self.user.text().strip(), self.mdp.text())
        self.b_connecter.setEnabled(False)
        self.etat.setText("Connexion…")
        en_arriere_plan(self.client.connecter, self._connecte, self._erreur_connexion)

    def _connecte(self, profils):
        self.b_connecter.setEnabled(True)
        self.profils = profils
        self.combo_profil.clear()
        for p in profils:
            self.combo_profil.addItem(f"{p['nom']} · {p['largeur']}×{p['hauteur']} · {p['encodage']}", p["jeton"])
        choix = onvif.choisir_profil(profils, self.cfg.get("onvif.profil"))
        actuel = (self.modification or {}).get("profil")
        i = self.combo_profil.findData(actuel) if actuel else -1
        self.combo_profil.setCurrentIndex(i if i >= 0 else self.combo_profil.findData(choix["jeton"]))
        self.combo_profil.setEnabled(True)
        self.b_ok.setEnabled(True)
        self.etat.setText(f"Connecté · {len(profils)} profil(s) vidéo.")

    def _erreur_connexion(self, msg):
        self.b_connecter.setEnabled(True)
        self.etat.setText(f"Échec : {msg}")

    def _ok(self):
        self.b_ok.setEnabled(False)
        self.etat.setText("Récupération de l'adresse du flux…")
        en_arriere_plan(self.client.adresse_flux, self._uri, self._erreur_connexion, self.combo_profil.currentData())

    def _uri(self, uri):
        self.resultat = (self.nom.text().strip() or "Caméra ONVIF", uri,
                         {"onvif": {"xaddr": self.client.xaddr, "utilisateur": self.client.utilisateur,
                                    "profil": self.combo_profil.currentData()}})
        self.accept()


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
class PageCameras(QWidget):
    def __init__(self, fen):
        super().__init__()
        self.fen, self.cfg = fen, fen.cfg
        self.pages = []
        self.groupes = []
        self._restauration = True
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        haut = QHBoxLayout()
        titre = QLabel("Caméras")
        titre.setObjectName("titre_page")
        haut.addWidget(titre)
        haut.addSpacing(16)
        self.barre = QTabBar()
        self.barre.setMovable(True)
        self.barre.setExpanding(False)
        self.barre.setDrawBase(False)
        self.barre.setUsesScrollButtons(True)
        self.barre.setElideMode(Qt.TextElideMode.ElideRight)
        self.barre.currentChanged.connect(self._onglet_change)
        self.barre.tabMoved.connect(lambda *_: self.sauver())
        haut.addWidget(self.barre, 1)
        self.p_detection = Pastille("Détection", "succes")
        self.p_detection.point_colore = False
        self.p_detection.setToolTip("Détection sur toutes les caméras. Désactivée : les images restent affichées, "
                                    "sans analyse ni alerte. Aussi pilotable depuis FluxLite.")
        self.p_detection.regler(bool(self.cfg.get("detection.actif")))
        self.p_detection.toggled.connect(lambda etat: self.cfg.set("detection.actif", bool(etat)))
        haut.addWidget(self.p_detection)
        haut.addSpacing(6)
        self.b_ajouter = Bouton("Ajouter", "primaire", "plus")
        menu = QMenu(self)
        menu.addAction("Caméra, fichier ou lien…", self.nouvelle)
        menu.addAction("Caméra ONVIF…", self.nouvelle_onvif)
        menu.addSeparator()
        menu.addAction("Groupe de caméras (plusieurs vues)…", self.nouveau_groupe)
        self.b_ajouter.clicked.connect(lambda: menu.exec(self.b_ajouter.mapToGlobal(self.b_ajouter.rect().bottomLeft())))
        haut.addWidget(self.b_ajouter)
        v.addLayout(haut)
        self.pile = QStackedWidget()
        self.vide = self._page_vide()
        self.pile.addWidget(self.vide)
        v.addWidget(self.pile, 1)

    def _page_vide(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.addStretch(2)
        t = QLabel("Aucune caméra")
        t.setObjectName("grand")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = etiquette("Ajoutez une webcam, une caméra réseau, une caméra ONVIF, un fichier ou un lien vidéo.",
                      "soustitre")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h = QHBoxLayout()
        h.addStretch(1)
        b1 = Bouton("Caméra, fichier ou lien", "primaire", "plus")
        b1.clicked.connect(self.nouvelle)
        b2 = Bouton("Caméra ONVIF", "discret", "reseau")
        b2.clicked.connect(self.nouvelle_onvif)
        h.addWidget(b1)
        h.addWidget(b2)
        h.addStretch(1)
        v.addWidget(t)
        v.addWidget(s)
        v.addSpacing(12)
        v.addLayout(h)
        v.addStretch(3)
        return w

    def restaurer(self):
        for p in self.cfg.flux:
            self.ajouter(p.get("nom", "Caméra"), p.get("source", "0"), p, demarrer=p.get("actif", False))
        for g in self.cfg.groupes:
            self._ajouter_groupe(g.get("nom", "Groupe"), [str(n) for n in g.get("cameras", [])],
                                 g.get("colonnes", 0))
        self._restauration = False
        if self.pages or self.groupes:
            self.barre.setCurrentIndex(0)
        else:
            self.pile.setCurrentWidget(self.vide)

    # --- onglets -------------------------------------------------------------------
    def _page(self, cle):
        return next((p for p in self.pages + self.groupes if p.cle == cle), None)

    def page_par_nom(self, nom):
        """La caméra (PageFlux) portant ce nom, ou None."""
        return next((p for p in self.pages if p.nom == nom), None)

    def noms_cameras(self):
        return [p.nom for p in self.ordonnees() if isinstance(p, PageFlux)]

    def entrees_disponibles(self):
        """Pour les groupes : chaque caméra, suivie de chacune de ses zones (« Caméra › Zone »)."""
        from .page_groupes import entree
        sortie = []
        for p in self.ordonnees():
            if isinstance(p, PageFlux):
                sortie.append(p.nom)
                sortie += [entree(p.nom, z["nom"]) for z in p.o["zones"]]
        return sortie

    def renommer_camera(self, page, nom):
        ancien = page.nom
        nom = self._nom_unique(nom)
        page.nom = nom
        page.titre.setText(nom)
        page._titre = None
        d = page.detecteur
        if d is not None:
            d.nom = d.pipeline.nom = d.clips.nom = nom
        for g in self.groupes:
            g.camera_renommee(ancien, nom)
        mobile = getattr(self.fen, "page_mobile", None)
        if mobile is not None:  # FluxLite : les entreprises gardent l'accès à la caméra renommée
            mobile.camera_renommee(ancien, nom)
        self.sauver()
        self.fen.toast(f"« {ancien} » renommée en « {nom} ».", "ok")

    def zones_modifiees(self, page, anciennes, nouvelles):
        """Garde les groupes à jour quand une zone est renommée ou supprimée."""
        noms_nouveaux = {z["nom"] for z in nouvelles}
        renommees = {}
        if len(anciennes) == len(nouvelles):
            for a, n in zip(anciennes, nouvelles):
                if a["nom"] != n["nom"] and list(a["rect"]) == list(n["rect"]) and a.get("points") == n.get("points"):
                    renommees[a["nom"]] = n["nom"]
        for g in self.groupes:
            for a, n in renommees.items():
                g.zone_renommee(page.nom, a, n)
            for z in anciennes:
                if z["nom"] not in noms_nouveaux and z["nom"] not in renommees:
                    g.zone_supprimee(page.nom, z["nom"])

    def etat_camera(self, nom):
        p = self.page_par_nom(nom)
        d = p.detecteur if p is not None else None
        if d is None or not p.en_cours():
            return "arret"
        return "chargement" if d.charge or d.derniere_image is None else "direct"

    def ouvrir_camera(self, nom):
        p = self.page_par_nom(nom)
        if p is not None:
            self.fen.aller("cameras")
            self.barre.setCurrentIndex(self._index(p))

    def _index(self, page):
        for i in range(self.barre.count()):
            if self.barre.tabData(i) == page.cle:
                return i
        return -1

    def ordonnees(self):
        """Caméras et groupes, dans l'ordre des onglets."""
        return [p for p in (self._page(self.barre.tabData(i)) for i in range(self.barre.count())) if p]

    def titre_onglet(self, page, titre):
        i = self._index(page)
        if i >= 0:
            self.barre.setTabText(i, titre)

    def _onglet_change(self, i):
        page = self._page(self.barre.tabData(i)) if i >= 0 else None
        if page is not None:
            self.pile.setCurrentWidget(page)
            self.fen.fondu(page)

    def _nom_unique(self, nom):
        noms = {p.nom for p in self.pages}
        if nom not in noms:
            return nom
        i = 2
        while f"{nom} {i}" in noms:
            i += 1
        return f"{nom} {i}"

    def nouvelle(self):
        d = DialogueFlux(self, f"Caméra {len(self.pages) + 1}")
        if d.exec() == QDialog.DialogCode.Accepted and d.resultat:
            nom, source, params = d.resultat
            page = self.ajouter(nom, source, params, demarrer=True)
            self.barre.setCurrentIndex(self._index(page))

    # --- groupes -------------------------------------------------------------------
    def nouveau_groupe(self):
        noms = self.noms_cameras()
        if not noms:
            self.fen.toast("Ajoutez d'abord au moins une caméra, puis créez un groupe.")
            return
        d = DialogueGroupe(self, self.entrees_disponibles(), f"Groupe {len(self.groupes) + 1}", noms, 0)
        if d.exec() == QDialog.DialogCode.Accepted and d.resultat:
            nom, cameras, colonnes = d.resultat
            g = self._ajouter_groupe(nom, cameras, colonnes)
            self.barre.setCurrentIndex(self._index(g))
            self.sauver()

    def _ajouter_groupe(self, nom, cameras, colonnes):
        g = PageGroupe(self, nom, cameras, colonnes)
        self.groupes.append(g)
        self.pile.addWidget(g)
        self.barre.blockSignals(True)
        i = self.barre.addTab(g.nom)
        self.barre.setTabData(i, g.cle)
        self.barre.setTabButton(i, QTabBar.ButtonPosition.LeftSide, g.voyant_onglet)
        bx = BoutonX()
        bx.clicked.connect(lambda: self.supprimer_groupe(g))
        self.barre.setTabButton(i, QTabBar.ButtonPosition.RightSide, bx)
        self.barre.blockSignals(False)
        if self.barre.currentIndex() == i:
            self._onglet_change(i)
        return g

    def supprimer_groupe(self, g, confirmer=True):
        if confirmer and QMessageBox.question(
                self, "Supprimer le groupe", f"Supprimer le groupe « {g.nom} » ?\nLes caméras ne sont pas arrêtées.") != \
                QMessageBox.StandardButton.Yes:
            return
        g.fermer_fenetres()
        i = self._index(g)
        self.groupes.remove(g)
        if i >= 0:
            self.barre.removeTab(i)
        self.pile.removeWidget(g)
        g.deleteLater()
        if not self.pages and not self.groupes:
            self.pile.setCurrentWidget(self.vide)
        self.sauver()

    def nouvelle_onvif(self):
        d = DialogueOnvif(self, self.cfg, f"Caméra {len(self.pages) + 1}")
        if d.exec() == QDialog.DialogCode.Accepted and d.resultat:
            nom, source, params = d.resultat
            page = self.ajouter(nom, source, params, demarrer=True)
            self.barre.setCurrentIndex(self._index(page))

    def appliquer_disposition(self):
        """Réglages › Apparence (place et affichage du panneau des options) : toutes les caméras ouvertes."""
        for p in self.pages:
            p.appliquer_disposition()

    def ajouter(self, nom, source, params=None, demarrer=False):
        page = PageFlux(self, self._nom_unique(nom), source, params)
        self.pages.append(page)
        self.pile.addWidget(page)
        self.barre.blockSignals(True)
        i = self.barre.addTab(page.nom)
        self.barre.setTabData(i, page.cle)
        self.barre.setTabButton(i, QTabBar.ButtonPosition.LeftSide, page.voyant_onglet)
        bx = BoutonX()
        bx.clicked.connect(lambda: self.fermer(page))
        self.barre.setTabButton(i, QTabBar.ButtonPosition.RightSide, bx)
        self.barre.blockSignals(False)
        if self.barre.currentIndex() == i:
            self._onglet_change(i)
        if demarrer:
            page.demarrer()
        self.sauver()
        return page

    def fermer(self, page, confirmer=True):
        if confirmer and QMessageBox.question(self, "Fermer la caméra", f"Fermer « {page.nom} » ?") != \
                QMessageBox.StandardButton.Yes:
            return
        page.arreter(sauver=False)
        for g in self.groupes:
            g.camera_supprimee(page.nom)
        i = self._index(page)
        self.pages.remove(page)
        if i >= 0:
            self.barre.removeTab(i)
        self.pile.removeWidget(page)
        page.deleteLater()
        if not self.pages and not self.groupes:
            self.pile.setCurrentWidget(self.vide)
        self.sauver()

    def sauver(self):
        if self._restauration:
            return
        ordre = self.ordonnees()
        self.cfg.flux = [p.exporter() for p in ordre if isinstance(p, PageFlux)]
        self.cfg.groupes = [{"nom": g.nom, "cameras": list(g.cameras), "colonnes": g.colonnes}
                            for g in ordre if isinstance(g, PageGroupe)]
        self.cfg.sauver()

    def mise_a_jour(self, page_visible):
        courante = self.pile.currentWidget()
        for p in self.pages:
            p.surveiller()
        etats = [p.mise_a_jour(page_visible and p is courante) for p in self.pages]
        for g in self.groupes:
            g.mise_a_jour(page_visible and g is courante)
        return etats

    def tout_arreter(self):
        for g in self.groupes:
            g.fermer_fenetres()
        detecteurs = [p.detecteur for p in self.pages if p.detecteur is not None]
        for p in self.pages:
            p.arreter(sauver=False)
        for d in detecteurs:
            d.join(timeout=3)
