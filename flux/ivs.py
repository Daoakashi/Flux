"""IVS (analyse vidéo intelligente) : flèches de franchissement.

Une flèche va d'un point A à un point B (coordonnées 0-1 de l'image). Une personne dont le cadre touche le
couloir de la flèche et qui la suit dans ce sens (du côté de A jusqu'au bout B) déclenche un « franchissement » :
inscrit au journal, et, si l'alarme de la flèche est cochée, une alerte avec un son sur le PC.
Le sens inverse (B vers A) ne déclenche rien : c'est le passage non désiré qu'on surveille
(ex. A « Rayon » → B « Sortie de secours »).
"""
import math

MAX_FLECHES = 12
LARGEUR_DEFAUT = 0.12   # demi-largeur du couloir, en part de la largeur de l'image
DEBUT, FIN = 0.33, 0.67  # « côté A » : premier tiers de la flèche ; « arrivé à B » : dernier tiers


def _point(v):
    try:
        x, y = float(v[0]), float(v[1])
    except (TypeError, ValueError, IndexError):
        return None
    if math.isnan(x) or math.isnan(y):
        return None
    return (min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0))


def normaliser_fleche(f, i=0):
    """Flèche propre {"nom", "a", "b", "nom_a", "nom_b", "alarme", "largeur"} ou None si invalide."""
    if not isinstance(f, dict):
        return None
    a, b = _point(f.get("a")), _point(f.get("b"))
    if a is None or b is None or math.hypot(b[0] - a[0], b[1] - a[1]) < 0.02:
        return None
    try:
        largeur = float(f.get("largeur", LARGEUR_DEFAUT))
    except (TypeError, ValueError):
        largeur = LARGEUR_DEFAUT
    return {
        "nom": (str(f.get("nom") or "").strip() or f"Flèche {i + 1}")[:60],
        "a": a, "b": b,
        "nom_a": (str(f.get("nom_a") or "").strip() or "A")[:40],
        "nom_b": (str(f.get("nom_b") or "").strip() or "B")[:40],
        "alarme": bool(f.get("alarme", True)),
        "largeur": min(max(largeur, 0.02), 0.5),
    }


def fleches_options(o):
    fl = o.get("fleches") or []
    sortie = []
    for i, f in enumerate(fl[:MAX_FLECHES]):
        n = normaliser_fleche(f, i)
        if n:
            n["cle"] = i  # deux flèches peuvent porter le même nom : le suivi les distingue par leur numéro
            sortie.append(n)
    return sortie


def copie_fleche(f):
    c = dict(f)
    c["a"], c["b"] = tuple(f["a"]), tuple(f["b"])
    c.pop("cle", None)
    return c


def position(f, x, y, w=1.0, h=1.0):
    """Position d'un point (0-1) par rapport à la flèche : t (0 = A, 1 = B) et distance au trait,
    en part de la largeur de l'image (calcul en pixels pour respecter les proportions)."""
    ax, ay = f["a"][0] * w, f["a"][1] * h
    bx, by = f["b"][0] * w, f["b"][1] * h
    px, py = x * w, y * h
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 0:
        return 0.0, float("inf")
    t = ((px - ax) * dx + (py - ay) * dy) / l2
    d = abs((px - ax) * dy - (py - ay) * dx) / math.sqrt(l2)
    return t, d / max(w, 1e-9)


def distance_cadre(f, box, w=1.0, h=1.0):
    """Distance entre le trait de la flèche (droite AB) et le cadre d'une personne, en part de la largeur de
    l'image : 0 si la droite traverse le cadre. On regarde tout le corps, pas seulement les pieds : une flèche
    tracée à hauteur de table ou de porte fonctionne aussi."""
    x1, y1, x2, y2 = box
    ds = []
    for x, y in ((x1, y1), (x2, y1), (x1, y2), (x2, y2)):
        ax, ay = f["a"][0] * w, f["a"][1] * h
        bx, by = f["b"][0] * w, f["b"][1] * h
        dx, dy = bx - ax, by - ay
        lg = math.hypot(dx, dy) or 1e-9
        ds.append(((x * w - ax) * dy - (y * h - ay) * dx) / lg)
    if min(ds) <= 0 <= max(ds):
        return 0.0
    return min(abs(d) for d in ds) / max(w, 1e-9)


class SuiviFleches:
    """Avancement de chaque personne suivie le long de chaque flèche (dans le fil d'analyse d'une caméra).

    Règle : une personne déclenche la flèche quand, dans le couloir, elle a été vue assez près de A (avancement
    ≤ DEPART) puis atteint le dernier tiers (≥ FIN) en ayant avancé d'au moins PROGRES_MIN dans le sens A → B.
    Tout le trajet de la piste compte, y compris avant qu'elle soit confirmée ; une piste qui change de numéro
    (personne masquée un instant) reprend l'avancement de l'ancienne ; une personne qui revient côté A peut
    déclencher de nouveau. Deux personnes qui passent ensemble déclenchent chacune (pas de fusion par position :
    tout le monde déclenche au même endroit, à la fin de la flèche) ; un changement de numéro de piste ne fait pas de
    doublon car la nouvelle piste hérite aussi de « déjà signalée »."""

    DEPART = 0.45          # vue au plus à 45 % de la flèche…
    PROGRES_MIN = 0.30     # …et avancée d'au moins 30 % de sa longueur vers B
    HERITAGE_S = 3.0       # une piste perdue depuis moins de 3 s peut transmettre son avancement…
    HERITAGE_DIST = 0.25   # …à une nouvelle piste apparue à moins de 25 % de la largeur de l'image (masquée ~1 s en marchant)

    def __init__(self):
        self.etats = {}    # (piste, flèche) -> {"tmin", "fait", "point", "vu", "n"}
        self.perdus = []   # [(flèche, état, instant)] pistes disparues récemment

    @staticmethod
    def _dans_couloir(f, x, y, demi_l, w, h):
        t, d = position(f, x, y, w, h)
        return -0.15 <= t <= 1.15 and d <= f["largeur"] + demi_l, t

    def mettre_a_jour(self, piste_id, box, fleches, w, h, historique=None, maintenant=None):
        """box : cadre actuel (x1, y1, x2, y2 en 0-1). historique : [(x, y, t)] des centres en pixels depuis la
        naissance de la piste (Piste.centres). Renvoie les flèches franchies à cet instant."""
        import time as _t
        maintenant = _t.monotonic() if maintenant is None else maintenant
        franchies = []
        W, H = max(w, 1e-9), max(h, 1e-9)
        x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        demi_l = max(0.0, (box[2] - box[0]) / 2) * 0.5  # tolérance : un quart de la largeur du cadre
        points = [(px / W, py / H) for px, py, *_ in (historique or [])]
        for f in fleches:
            cle = (piste_id, f.get("cle", f["nom"]))
            e = self.etats.get(cle)
            if e is None:
                e = {"tmin": None, "fait": False, "point": (x, y), "vu": maintenant, "n": 0}
                self._heriter(f, e, points[0] if points else (x, y), maintenant)
                self.etats[cle] = e
            # points du trajet pas encore vus (analyse espacée, piste confirmée après coup), puis l'instant présent
            nouveaux = points[e["n"]:] if points else []
            e["n"] = len(points)
            dedans_maintenant = distance_cadre(f, box, w, h) <= f["largeur"]
            for (px, py) in nouveaux + [(x, y)]:
                ok, t = self._dans_couloir(f, px, py, demi_l, w, h)
                if (px, py) == (x, y):
                    ok = ok or (dedans_maintenant and -0.15 <= t <= 1.15)  # à côté de la flèche, pas au-delà
                if not ok:
                    continue
                if e["fait"]:
                    if t <= DEBUT:   # revenue côté A : un nouveau passage pourra compter
                        e["fait"], e["tmin"] = False, t
                    continue
                e["tmin"] = t if e["tmin"] is None else min(e["tmin"], t)
                if t >= FIN and e["tmin"] <= self.DEPART and t - e["tmin"] >= self.PROGRES_MIN:
                    e["fait"] = True
                    franchies.append(f)
            e["point"], e["vu"] = (x, y), maintenant
        return franchies

    def _heriter(self, f, e, point, maintenant):
        meilleur = None
        for nom, ancien, quand in self.perdus:
            if nom != f.get("cle", f["nom"]) or maintenant - quand > self.HERITAGE_S:
                continue
            d = math.hypot(point[0] - ancien["point"][0], point[1] - ancien["point"][1])
            if d <= self.HERITAGE_DIST and (meilleur is None or d < meilleur[0]):
                meilleur = (d, ancien)
        if meilleur:
            e["tmin"], e["fait"] = meilleur[1]["tmin"], meilleur[1]["fait"]

    def oublier(self, pistes_actives, maintenant=None):
        import time as _t
        maintenant = _t.monotonic() if maintenant is None else maintenant
        actives = set(pistes_actives)
        for (pid, nom), e in self.etats.items():
            if pid not in actives:
                self.perdus.append((nom, e, e["vu"]))
        self.perdus = [x for x in self.perdus if maintenant - x[2] <= self.HERITAGE_S]
        self.etats = {k: v for k, v in self.etats.items() if k[0] in actives}
