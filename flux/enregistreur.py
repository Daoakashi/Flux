"""Flux 0.16 : le PC est un enregistreur, les comptes sont sur le serveur principal (Flux Central).

- Le PC s'inscrit tout seul auprès du serveur avec sa clé (celle du QR code) et signe chacune de ses requêtes.
- Tant qu'il n'a pas de détenteur, il affiche un CODE DE PRISE DE POSSESSION (12 caractères, 24 h, usage unique).
  La clé du QR n'est pas un secret : seul quelqu'un devant l'écran du PC peut lire ce code.
- Toutes les 30 s, le serveur renvoie la LISTE D'ACCÈS signée (membres, rôles, droits). Le PC la fait respecter
  lui-même, même sans Internet, jusqu'à son expiration (24 h).
- Pour se connecter, FluxLite présente un LAISSEZ-PASSER signé par le serveur (24 h) et prouve qu'il possède la clé de
  son appareil en signant un défi. Le PC vérifie tout hors ligne avec la clé publique du serveur livrée dans Flux.
- « Réinitialiser la propriété » (sur le PC) : tous les accès tombent et un nouveau code s'affiche (revente, perte).
"""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request

from . import securite_comptes as sc

DOMAINE_MACHINE = "FLUXMACHINE-1"
FICHIER_CONFIANCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "confiance_comptes.json")
INTERVALLE = 30

# Mêmes clés que le serveur (src/comptes.js : DROITS)
DROITS = {
    "direct": "Voir les caméras en direct",
    "journal": "Voir le journal et ses photos",
    "alertes": "Recevoir les alertes",
    "pilotage": "Régler la détection et les notifications",
    "commandes": "Allumer ou éteindre les caméras, lancer une vidéo",
    "armement": "Armer et désarmer l'alarme",
    "reglages": "Voir les réglages et l'état du PC",
    "exporter": "Exporter photos et vidéos (police, preuve, droit d'accès)",
}
ROLES = {"detenteur": "Détenteur", "admin": "Administrateur", "membre": "Membre"}
STATUTS = {"hors_ligne": "Serveur injoignable", "attente": "En attente d'activation (bêta fermée)",
           "active": "Activé", "suspendue": "Services à distance suspendus", "inconnu": "Pas encore inscrit"}


class ErreurEnregistreur(Exception):
    def __init__(self, message, code=0, statut=""):
        super().__init__(message)
        self.code = code
        self.statut = statut


def b64url(octets):
    return base64.urlsafe_b64encode(octets).decode().rstrip("=")


def deb64url(texte):
    return base64.urlsafe_b64decode(texte + "=" * (-len(texte) % 4))


def droits_complets():
    return {"cameras": "*", **{k: True for k in DROITS}}


def verifier_jeton(texte, prefixe, cles):
    """« PREFIXE.corps.signature » (ES256, signature brute r||s). Renvoie le contenu, ou lève ErreurEnregistreur."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    morceaux = str(texte or "").split(".")
    if len(morceaux) != 3 or morceaux[0] != prefixe:
        raise ErreurEnregistreur("jeton mal formé")
    try:
        d = json.loads(deb64url(morceaux[1]))
        sig = deb64url(morceaux[2])
    except (ValueError, TypeError):
        raise ErreurEnregistreur("jeton mal formé") from None
    spki = cles.get(str(d.get("kid", "")))
    if not spki or len(sig) != 64:
        raise ErreurEnregistreur("jeton signé par une clé inconnue")
    cle = serialization.load_der_public_key(deb64url(spki))
    if not isinstance(cle, ec.EllipticCurvePublicKey):
        raise ErreurEnregistreur("clé du serveur invalide")
    der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    try:
        cle.verify(der, f"{morceaux[0]}.{morceaux[1]}".encode(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise ErreurEnregistreur("signature du jeton invalide") from None
    return d


def cles_livrees():
    """Clés publiques du serveur livrées avec Flux (écrites par la publication) : {kid: spki base64url}."""
    try:
        with open(FICHIER_CONFIANCE, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): str(v) for k, v in (d.get("cles") or {}).items()} if isinstance(d, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


class Enregistreur:
    """Lien entre ce PC et le serveur principal. infos() -> {nom, version, adresses, port, cameras}."""

    def __init__(self, dossier, identite, adresse_central, infos, rappel=None):
        self.dossier = dossier
        self.identite = identite
        self.adresse_central = adresse_central
        self.infos = infos
        self.rappel = rappel or (lambda texte, niveau="info": None)
        self.fichier = os.path.join(dossier, "enregistreur.json")
        self._verrou = threading.RLock()
        self._arret = threading.Event()
        self._reveil = threading.Event()
        self._fil = None
        self.derniere_erreur = ""
        self.dernier_contact = 0.0
        self.etat = self._lire()
        self._defis = {}
        self._acces = None
        self._charger_acces()

    # --- état local -----------------------------------------------------------------------------------
    def _lire(self):
        try:
            with open(self.fichier, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _ecrire(self):
        os.makedirs(self.dossier, exist_ok=True)
        tmp = self.fichier + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.etat, f, indent=2)
        os.replace(tmp, self.fichier)

    def cles(self):
        """Clés de confiance : celles livrées avec Flux ; à défaut (version de développement) la première reçue."""
        livrees = cles_livrees()
        return livrees or dict(self.etat.get("cles_apprises") or {})

    def _charger_acces(self):
        brut = self.etat.get("acces")
        if not brut:
            return
        try:
            d = verifier_jeton(brut, "FLA1", self.cles())
            if d.get("mach") == self.identite.cle:
                self._acces = d
        except ErreurEnregistreur:
            self._acces = None

    @property
    def statut(self):
        if not self.adresse_central():
            return "hors_ligne"
        return self.etat.get("statut") or "inconnu"

    @property
    def acces(self):
        """Liste d'accès en vigueur (ou None si absente ou expirée)."""
        a = self._acces
        if a and a.get("exp", 0) > time.time():
            return a
        return None

    @property
    def epoque(self):
        return int((self._acces or {}).get("ep") or self.etat.get("epoque") or 1)

    def membres(self):
        a = self.acces
        return list(a.get("membres", [])) if a else []

    def detenteur(self):
        return next((m for m in self.membres() if m.get("role") == "detenteur"), None)

    @property
    def bloques(self):
        return set(int(x) for x in self.etat.get("bloques", []))

    def bloquer(self, compte_id, oui=True):
        """Coupe tout de suite un compte sur CE PC, même sans Internet (en plus du retrait sur le serveur)."""
        with self._verrou:
            b = self.bloques
            if oui:
                b.add(int(compte_id))
            else:
                b.discard(int(compte_id))
            self.etat["bloques"] = sorted(b)
            self._ecrire()

    def code_prise(self):
        """Code de prise de possession à afficher sur le PC : (code, expire_le) ou (None, None)."""
        p = self.etat.get("prise") or {}
        if p.get("expire_le", 0) > time.time() and p.get("code"):
            try:
                from . import coffre
                return coffre.dechiffrer(p["code"], "prise"), p["expire_le"]
            except Exception:  # noqa: BLE001
                return p.get("code_clair"), p["expire_le"]
        return None, None

    # --- requêtes signées vers le serveur ------------------------------------------------------------
    def requete(self, chemin, corps=None, inscription=False, delai=20):
        base = self.adresse_central()
        if not base:
            raise ErreurEnregistreur("aucun serveur Flux réglé")
        texte = json.dumps(corps or {}, ensure_ascii=False).encode()
        ts = str(int(time.time()))
        nonce = secrets.token_hex(16)
        message = (f"{DOMAINE_MACHINE}\nPOST\n{chemin}\n{ts}\n{nonce}\n"
                   f"{b64url(hashlib.sha256(texte).digest())}").encode()
        entetes = {"Content-Type": "application/json", "User-Agent": "Flux-enregistreur",
                   "X-FM-Horodatage": ts, "X-FM-Nonce": nonce,
                   "X-FM-Signature": base64.b64encode(self.identite.signer(message)).decode()}
        if not inscription:
            entetes["X-FM-Cle"] = self.identite.cle
        req = urllib.request.Request(base.rstrip("/") + chemin, data=texte, method="POST", headers=entetes)
        try:
            with urllib.request.urlopen(req, timeout=delai) as r:
                return json.loads(r.read(1024 * 1024) or b"{}")
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read(65536) or b"{}")
            except ValueError:
                d = {}
            raise ErreurEnregistreur(d.get("erreur") or f"le serveur a répondu {e.code}", e.code, d.get("code", "")) from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            raise ErreurEnregistreur(f"serveur injoignable ({getattr(e, 'reason', e)})") from None

    def _infos(self):
        try:
            i = dict(self.infos() or {})
        except Exception:  # noqa: BLE001
            i = {}
        return {"nom": str(i.get("nom", ""))[:80], "version": str(i.get("version", ""))[:40],
                "adresses": [a for a in i.get("adresses", []) if isinstance(a, str)][:8],
                "port": i.get("port"), "cameras": [str(c)[:120] for c in i.get("cameras", [])][:200]}

    def inscrire(self):
        spki = base64.b64encode(self.identite.spki_der()).decode()
        d = self.requete("/api/machine/inscription", {"spki": spki, **self._infos()}, inscription=True)
        with self._verrou:
            self.etat["statut"] = d.get("statut", "attente")
            self.etat["inscrit"] = True
            cp = d.get("cle_publique") or {}
            if cp.get("kid") and cp.get("spki") and not cles_livrees():
                # version sans clé livrée (développement) : la première clé reçue est gardée et jamais remplacée
                apprises = dict(self.etat.get("cles_apprises") or {})
                if not apprises:
                    self.etat["cles_apprises"] = {cp["kid"]: cp["spki"]}
            self._ecrire()
        return d

    def battement(self):
        if not self.etat.get("inscrit"):
            self.inscrire()
        try:
            d = self.requete("/api/machine/battement", self._infos())
        except ErreurEnregistreur as e:
            if e.statut == "inconnu":
                self.etat["inscrit"] = False
                self.inscrire()
                d = self.requete("/api/machine/battement", self._infos())
            else:
                raise
        acces = verifier_jeton(d.get("acces"), "FLA1", self.cles())
        if acces.get("mach") != self.identite.cle:
            raise ErreurEnregistreur("liste d'accès destinée à un autre PC")
        ancien = self.detenteur()
        with self._verrou:
            ancien_statut = self.etat.get("statut")
            self._acces = acces
            self.etat.update({"acces": d["acces"], "statut": d.get("statut", "attente"), "epoque": acces.get("ep", 1)})
            if d.get("detenteur") and self.etat.get("prise"):
                self.etat.pop("prise", None)  # code utilisé : on ne l'affiche plus
            self._ecrire()
        self.dernier_contact = time.time()
        self.derniere_erreur = ""
        if ancien_statut != d.get("statut") and d.get("statut") == "active":
            self.rappel("Enregistreur activé par DMS Security : son propriétaire peut en prendre possession.", "info")
        nouveau = self.detenteur()
        if nouveau and (not ancien or ancien.get("id") != nouveau.get("id")):
            self.rappel(f"Nouveau détenteur de ce PC Flux : {nouveau.get('nom')} ({nouveau.get('email')}).", "alerte")
        # pas de détenteur et pas de code valable : on en prépare un (affiché sur le PC)
        if not d.get("detenteur") and (not d.get("prise_en_attente") or not self.code_prise()[0]):
            self.nouveau_code()
        return d

    def nouveau_code(self, reinitialiser=False):
        """Publie un nouveau code de prise de possession. reinitialiser=True : tous les accès tombent."""
        code = sc.mot_de_passe_provisoire()
        d = self.requete("/api/machine/prise", {"code": code, "reinitialiser": bool(reinitialiser)})
        try:
            from . import coffre
            stocke = {"code": coffre.chiffrer(code, "prise")}
        except Exception:  # noqa: BLE001
            stocke = {"code_clair": code, "code": ""}
        with self._verrou:
            self.etat["prise"] = {**stocke, "expire_le": d.get("expire_le", time.time() + 86400)}
            if reinitialiser:
                self.etat["epoque"] = self.epoque + 1   # les laissez-passer de l'ancienne époque sont refusés
                self.etat["bloques"] = []
                self._acces = None
                self.etat.pop("acces", None)
            self._ecrire()
        if reinitialiser:
            self.rappel("Propriété réinitialisée : tous les accès FluxLite sont retirés. Un nouveau code est affiché.",
                        "alerte")
            self._reveil.set()
        return code

    def gerer_membres(self, action, **champs):
        """Gestion depuis le PC (admin physique) : liste, inviter, modifier, retirer, invitation_annuler."""
        return self.requete("/api/machine/membres", {"action": action, **champs})

    # --- boucle -----------------------------------------------------------------------------------------
    def demarrer(self):
        if self._fil and self._fil.is_alive():
            return
        self._arret.clear()
        self._fil = threading.Thread(target=self._boucle, name="flux-enregistreur", daemon=True)
        self._fil.start()

    def arreter(self):
        self._arret.set()
        self._reveil.set()

    def reveiller(self):
        self._reveil.set()

    def _boucle(self):
        attente = 2
        while not self._arret.is_set():
            try:
                if self.adresse_central():
                    self.battement()
                attente = INTERVALLE
            except ErreurEnregistreur as e:
                self.derniere_erreur = str(e)
                attente = min(300, max(INTERVALLE, attente * 2))
            except Exception as e:  # noqa: BLE001
                self.derniere_erreur = f"erreur inattendue : {e}"
                attente = 120
            self._reveil.wait(attente)
            self._reveil.clear()

    # --- connexion d'un téléphone -------------------------------------------------------------------------
    def nouveau_defi(self):
        t = time.time()
        with self._verrou:
            self._defis = {k: v for k, v in self._defis.items() if v > t}
            if len(self._defis) > 500:
                raise ErreurEnregistreur("trop de connexions en cours", 429)
            defi = secrets.token_urlsafe(24)
            self._defis[defi] = t + 120
        return defi

    def verifier_acces(self, laissez_passer, cle_appareil, defi, signature, version_app=""):
        """Vérifie un laissez-passer et la preuve de l'appareil. Renvoie le « compte » (droits compris)."""
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        with self._verrou:
            echeance = self._defis.pop(str(defi or ""), 0)
        if echeance < time.time():
            raise ErreurEnregistreur("défi inconnu ou expiré : réessayez", 401)
        lp = verifier_jeton(laissez_passer, "FLP1", self.cles())
        t = time.time()
        if lp.get("mach") != self.identite.cle:
            raise ErreurEnregistreur("laissez-passer d'un autre enregistreur", 403)
        if not (lp.get("iat", 0) - 300 <= t < lp.get("exp", 0)):
            raise ErreurEnregistreur("laissez-passer expiré : reconnectez FluxLite à Internet", 401, "laissez_passer")
        if int(lp.get("ep", 0)) != self.epoque:
            raise ErreurEnregistreur("la propriété de ce PC a été réinitialisée : accès retiré", 403, "revoque")
        try:
            brut = base64.b64decode(str(cle_appareil or ""), validate=True)
            cle = serialization.load_der_public_key(brut)
        except (ValueError, TypeError):
            raise ErreurEnregistreur("clé de l'appareil invalide", 400) from None
        if b64url(hashlib.sha256(brut).digest()) != lp.get("cnf"):
            raise ErreurEnregistreur("ce laissez-passer appartient à un autre appareil", 403)
        try:
            sig = base64.b64decode(str(signature or ""))
            message = f"fluxlite-acces:{defi}:{self.identite.cle}".encode()
            try:
                cle.verify(sig, message, ec.ECDSA(hashes.SHA256()))       # FluxLite : DER
            except (InvalidSignature, ValueError):
                if len(sig) != 64:
                    raise
                # navigateur (WebCrypto) : signature brute r||s
                cle.verify(utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                           message, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError, TypeError):
            raise ErreurEnregistreur("preuve de l'appareil invalide", 403) from None
        sub = int(lp.get("sub", 0))
        if sub in self.bloques:
            raise ErreurEnregistreur("accès bloqué sur ce PC", 403, "revoque")
        compte = self.compte_depuis(lp)
        if not self.detenteur():
            self.reveiller()     # propriétaire tout neuf (laissez-passer plus récent que la liste) : synchroniser tout de suite
        a = self.acces
        # Liste d'accès fraîche : elle fait foi (retrait, nouvelle version des droits)… sauf si le laissez-passer est
        # plus récent qu'elle (membre invité il y a moins de 30 s : le serveur ne délivre plus rien après un retrait)
        if a is not None and int(lp.get("iat", 0)) <= int(a.get("iat", 0)):
            m = next((x for x in a.get("membres", []) if int(x.get("id", 0)) == sub), None)
            if m is None:
                raise ErreurEnregistreur("vous n'avez plus accès à cet enregistreur", 403, "revoque")
            if int(m.get("rev", 0)) > int(lp.get("rev", 0)):
                raise ErreurEnregistreur("vos droits ont changé : nouveau laissez-passer nécessaire", 401, "laissez_passer")
            compte = self.compte_depuis({**lp, **m, "sub": sub})
        compte["iat"] = int(lp.get("iat", 0))
        compte["expire_le"] = float(lp["exp"])
        compte["version_app"] = str(version_app or "")[:20]
        return compte

    @staticmethod
    def compte_depuis(d):
        role = d.get("role", "membre")
        droits = droits_complets() if role in ("detenteur", "admin") else dict(d.get("droits") or {})
        # « exporter » : jamais implicite pour un admin, jamais pour un membre (le serveur Flux décide, le PC vérifie)
        droits["exporter"] = role == "detenteur" or (role == "admin" and bool((d.get("droits") or {}).get("exporter")))
        nom = str(d.get("nom") or d.get("email") or "")
        return {"id": int(d.get("sub") or d.get("id")), "mail": d.get("email", ""), "prenom": nom, "nom": "",
                "role": role, "droits": droits, "rev": int(d.get("rev", 0)), "statut": "actif",
                "pilotage": bool(droits.get("pilotage")), "admin": role in ("detenteur", "admin"),
                "ep": int(d.get("ep", 0)), "dfa": bool(d.get("dfa"))}

    def compte_actuel(self, compte):
        """Droits à jour d'un compte connecté (liste d'accès fraîche), ou None s'il n'a plus accès."""
        if int(compte["id"]) in self.bloques or int(compte.get("ep", 0)) != self.epoque:
            return None
        a = self.acces
        if a is None or int(compte.get("iat", 0)) > int(a.get("iat", 0)):
            return compte if compte.get("expire_le", 0) > time.time() else None
        m = next((x for x in a.get("membres", []) if int(x.get("id", 0)) == int(compte["id"])), None)
        if m is None:
            return None
        nouveau = self.compte_depuis({**m, "sub": compte["id"]})
        nouveau["expire_le"] = compte.get("expire_le", 0)
        nouveau["iat"] = compte.get("iat", 0)
        nouveau["ep"] = compte.get("ep", 0)
        return nouveau
