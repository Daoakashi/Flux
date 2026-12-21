"""Serveur FluxLite : relie l'application Android FluxLite à ce PC.

Chaque PC qui fait tourner Flux sert aussi de petit serveur privé pour les comptes de ses clients :

    Entreprise A ── Client 1A, Client 2A
    Entreprise B ── Client 1B, Client 2B

Une entreprise voit seulement les caméras que vous lui attribuez (page FluxLite de Flux).

Sécurité
--------
* Tout passe en HTTPS (TLS 1.2 minimum). Le certificat est créé une seule fois, au premier démarrage, avec une clé
  privée qui ne quitte jamais ce PC.
* La « clé du serveur » affichée dans Flux est l'empreinte de cette clé publique. Le téléphone la demande une fois
  et refuse ensuite tout serveur qui ne présente pas exactement la même clé : impossible d'intercepter ou de
  détourner la connexion, même sur un Wi-Fi public, même avec un faux certificat.
* La clé est rangée dans le dossier « fluxlite » à côté de Flux, que les mises à jour ne touchent jamais : elle ne
  change pas d'une version à l'autre.
* Mots de passe : jamais stockés, seulement leur empreinte scrypt salée. Jetons de session : 256 bits, stockés
  sous forme d'empreinte, révocables, expirés automatiquement.
* Trop d'essais de connexion ratés : l'adresse et le compte sont bloqués 15 minutes.

Ce module n'utilise pas Qt : il tourne dans ses propres fils et lit les caméras par un « fournisseur » (voir
FournisseurVide) que l'interface met à jour.
"""

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import securite_comptes as sc

VERSION_API = 4  # 2 : pilotage à distance · 3 : caméras, niveau de scan et délais (Flux Remote)
# 4 : mot de passe provisoire (à changer à la 1re connexion), double authentification, mot de passe oublié,
#     administrateurs de PC Flux (gestion des comptes depuis FluxLite)
VERSION_CGU = "2026-10"   # à changer quand les conditions d'utilisation de l'application changent
PORT_DEFAUT = 47810
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # base32 de Crockford : pas de I, L, O, U (aucune confusion)
TAILLE_CORPS_MAX = 64 * 1024
ESSAIS_MAX = 5
BLOCAGE = 15 * 60
NIVEAUX_JOURNAL = ("alerte", "action", "video")
RE_MAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")

# Interface web (navigateur) : https://<adresse du PC>:<port>/
DOSSIER_WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
FICHIERS_WEB = {"": ("index.html", "text/html; charset=utf-8"),
                "app.js": ("app.js", "text/javascript; charset=utf-8"),
                "app.css": ("app.css", "text/css; charset=utf-8"),
                "icone.svg": ("icone.svg", "image/svg+xml"),
                "manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json")}
COOKIE_WEB = "flux_web"
ENTETES_WEB = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; "
                               "connect-src 'self' https:; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'none'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cross-Origin-Opener-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
}


class ErreurServeur(Exception):
    pass


# ---------------------------------------------------------------------------
# Outils
# ---------------------------------------------------------------------------
def base32_crockford(octets):
    bits, n, sortie = 0, 0, []
    for o in octets:
        n = (n << 8) | o
        bits += 8
        while bits >= 5:
            bits -= 5
            sortie.append(ALPHABET[(n >> bits) & 31])
    if bits:
        sortie.append(ALPHABET[(n << (5 - bits)) & 31])
    return "".join(sortie)


def normaliser_cle(texte):
    """« fx7k-2m… » -> « FX7K2M… » (tolère espaces, tirets, minuscules, O pour 0, I et L pour 1)."""
    t = re.sub(r"[\s\-_.]", "", str(texte or "")).upper()
    return t.translate(str.maketrans({"O": "0", "I": "1", "L": "1", "U": "V"}))


def formater_cle(cle):
    return "-".join(cle[i:i + 4] for i in range(0, len(cle), 4))


def id_camera(nom):
    """Identifiant d'URL d'une caméra (le nom encodé : stable tant que la caméra n'est pas renommée)."""
    return base64.urlsafe_b64encode(nom.encode("utf-8")).decode().rstrip("=")


def nom_depuis_id(ident):
    try:
        return base64.urlsafe_b64decode(ident + "=" * (-len(ident) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def hacher_mot_de_passe(mdp):
    sel = secrets.token_bytes(16)
    h = hashlib.scrypt(mdp.encode("utf-8"), salt=sel, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$14$8$1${base64.b64encode(sel).decode()}${base64.b64encode(h).decode()}"


def hacher_provisoire(mdp):
    """Empreinte d'un mot de passe provisoire : calculée sur la forme normalisée (recopie tolérante)."""
    return sc.PREFIXE_PROVISOIRE + hacher_mot_de_passe(sc.normaliser_provisoire(mdp))


def verifier_mot_de_passe(mdp, stocke):
    if stocke.startswith(sc.PREFIXE_PROVISOIRE):
        return verifier_mot_de_passe(sc.normaliser_provisoire(mdp), stocke[len(sc.PREFIXE_PROVISOIRE):])
    try:
        _, ln, r, p, sel, h = stocke.split("$")
        calcule = hashlib.scrypt(mdp.encode("utf-8"), salt=base64.b64decode(sel), n=2 ** int(ln), r=int(r),
                                 p=int(p), dklen=32)
        return hmac.compare_digest(calcule, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


_HACHE_LEURRE = hacher_mot_de_passe(secrets.token_hex(8))  # même durée de calcul quand le compte n'existe pas


def masquer_mail(mail):
    """« anne.dupont@exemple.be » -> « an•••@exemple.be »"""
    nom, _, domaine = mail.partition("@")
    return f"{nom[:2]}•••@{domaine}"


def mot_de_passe_valide(mdp):
    if len(mdp or "") < 10:
        return "Le mot de passe doit faire au moins 10 caractères."
    if not re.search(r"[A-Za-zÀ-ÿ]", mdp) or not re.search(r"\d", mdp):
        return "Le mot de passe doit contenir au moins une lettre et un chiffre."
    if len(mdp) > 200:
        return "Mot de passe trop long."
    return None


def empreinte_jeton(jeton):
    return hashlib.sha256(jeton.encode()).hexdigest()


def adresses_locales():
    """Adresses IPv4 de ce PC sur le réseau local (pour les afficher à côté de la clé)."""
    vues = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # aucun paquet envoyé : sert seulement à choisir la bonne carte réseau
        vues.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in vues and not ip.startswith("127."):
                vues.append(ip)
    except OSError:
        pass
    return vues or ["127.0.0.1"]


# ---------------------------------------------------------------------------
# Identité du serveur : clé privée, certificat, clé d'appairage (créés une seule fois)
# ---------------------------------------------------------------------------
class Identite:
    def __init__(self, dossier):
        self.dossier = dossier
        os.makedirs(dossier, exist_ok=True)
        self.chemin_cle = os.path.join(dossier, "serveur_cle_privee.pem")
        self.chemin_cert = os.path.join(dossier, "serveur_certificat.pem")
        self.chemin_info = os.path.join(dossier, "serveur.json")
        if not (os.path.isfile(self.chemin_cle) and os.path.isfile(self.chemin_cert)):
            self._creer()
        self.info = self._lire_info()
        self.cle = self._calculer_cle()

    def _creer(self):
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.x509.oid import NameOID
        except ImportError:
            raise ErreurServeur("le module « cryptography » manque : relancez l'installateur de Flux "
                                "(ou : pip install cryptography)") from None
        import datetime
        prive = ec.generate_private_key(ec.SECP256R1())
        ident = secrets.token_hex(6)
        nom = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Flux {ident}"),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Flux - FluxLite")])
        maintenant = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(nom).issuer_name(nom).public_key(prive.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(maintenant - datetime.timedelta(days=1))
                .not_valid_after(maintenant + datetime.timedelta(days=365 * 30))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(prive, hashes.SHA256()))
        octets_cle = prive.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())
        # Écriture atomique, droits restreints au compte de l'utilisateur
        for chemin, octets, prive_ in ((self.chemin_cle, octets_cle, True),
                                       (self.chemin_cert, cert.public_bytes(serialization.Encoding.PEM), False)):
            tmp = chemin + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if prive_ else 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(octets)
            os.replace(tmp, chemin)
        self._ecrire_info({"id": ident, "cree_le": time.time()})

    def _lire_info(self):
        try:
            with open(self.chemin_info, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and d.get("id"):
                return d
        except (OSError, ValueError):
            pass
        d = {"id": secrets.token_hex(6), "cree_le": time.time()}
        self._ecrire_info(d)
        return d

    def _ecrire_info(self, d):
        tmp = self.chemin_info + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, self.chemin_info)

    def spki_der(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        with open(self.chemin_cert, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        return cert.public_key().public_bytes(serialization.Encoding.DER,
                                              serialization.PublicFormat.SubjectPublicKeyInfo)

    def mettre_a_jour_noms(self, noms, ips):
        """Inscrit dans le certificat les noms (flux.local, domaine personnalisé…) et les adresses de ce PC. La clé
        privée ne change pas : la clé d'appairage et les téléphones déjà reliés restent valables."""
        try:
            import datetime
            import ipaddress
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
        except ImportError:
            return False
        with open(self.chemin_cert, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        voulus_dns = sorted({n.lower() for n in noms if n})
        voulus_ip = sorted({ip for ip in ips if ip})
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            actuels_dns = sorted(n.lower() for n in san.get_values_for_type(x509.DNSName))
            actuels_ip = sorted(str(i) for i in san.get_values_for_type(x509.IPAddress))
        except x509.ExtensionNotFound:
            actuels_dns, actuels_ip = [], []
        if actuels_dns == voulus_dns and actuels_ip == voulus_ip:
            return False
        with open(self.chemin_cle, "rb") as f:
            prive = serialization.load_pem_private_key(f.read(), password=None)
        maintenant = datetime.datetime.now(datetime.timezone.utc)
        noms_san = [x509.DNSName(n) for n in voulus_dns] + [x509.IPAddress(ipaddress.ip_address(i)) for i in voulus_ip]
        nouveau = (x509.CertificateBuilder().subject_name(cert.subject).issuer_name(cert.subject)
                   .public_key(prive.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(maintenant - datetime.timedelta(days=1))
                   .not_valid_after(maintenant + datetime.timedelta(days=365 * 30))
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.SubjectAlternativeName(noms_san), critical=False)
                   .sign(prive, hashes.SHA256()))
        tmp = self.chemin_cert + ".tmp"
        with open(tmp, "wb") as f:
            f.write(nouveau.public_bytes(serialization.Encoding.PEM))
        os.replace(tmp, self.chemin_cert)
        return True

    def _calculer_cle(self):
        """32 caractères = 160 bits de l'empreinte SHA-256 de la clé publique (ce que le téléphone vérifie)."""
        return base32_crockford(hashlib.sha256(self.spki_der()).digest()[:20])

    @property
    def cle_affichee(self):
        return formater_cle(self.cle)

    def contexte_tls(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.chemin_cert, self.chemin_cle)
        try:
            ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
        except ssl.SSLError:
            pass
        return ctx

    def signer(self, donnees):
        """Signature ECDSA-SHA256 avec la clé privée du serveur (preuve d'identité auprès du relais)."""
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        with open(self.chemin_cle, "rb") as f:
            prive = serialization.load_pem_private_key(f.read(), password=None)
        return prive.sign(donnees, ec.ECDSA(hashes.SHA256()))

    def lien_appairage(self, adresses, port, nom, relais=""):
        """Contenu du QR code : ouvre FluxLite avec l'adresse et la clé déjà remplies.
        relais : adresse d'un relais choisi à la main (vide = celle publiée sur le site, que l'appli lit elle-même)."""
        d = {"h": ",".join(adresses), "p": port, "k": self.cle, "n": nom}
        if relais:
            d["r"] = relais
        return f"fluxlite://appairer?{urllib.parse.urlencode(d)}"


# ---------------------------------------------------------------------------
# Transfert de comptes d'un PC Flux à un autre (fichier chiffré par mot de passe)
# ---------------------------------------------------------------------------
ENTETE_TRANSFERT = b"FLUXCOMPTES1"
EXTENSION_TRANSFERT = ".fluxcomptes"


def _cle_transfert(mot_de_passe, sel):
    return hashlib.scrypt(mot_de_passe.encode("utf-8"), salt=sel, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024,
                          dklen=32)


def exporter_comptes(comptes, ids, mot_de_passe, serveur=""):
    """Fichier de transfert : comptes choisis (avec l'empreinte de leur mot de passe, jamais le mot de passe) et le
    nom de leur entreprise, chiffrés en AES-256-GCM avec une clé tirée du mot de passe de transfert (scrypt)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(mot_de_passe or "") < 8:
        raise ErreurServeur("le mot de passe du fichier doit faire au moins 8 caractères")
    liste = []
    for cid in ids:
        c = comptes._un("SELECT c.*, e.nom AS entreprise FROM comptes c LEFT JOIN entreprises e "
                        "ON e.id = c.entreprise_id WHERE c.id = ?", (cid,))
        if c:
            liste.append({k: c.get(k) for k in ("mail", "nom", "prenom", "societe", "statut", "hash", "pilotage",
                                                 "entreprise", "cgu_version", "cgu_le", "cree_le")})
    donnees = json.dumps({"format": 1, "serveur": serveur, "date": time.time(), "comptes": liste},
                         ensure_ascii=False).encode("utf-8")
    sel, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    chiffre = AESGCM(_cle_transfert(mot_de_passe, sel)).encrypt(nonce, donnees, ENTETE_TRANSFERT)
    return ENTETE_TRANSFERT + sel + nonce + chiffre


def lire_transfert(octets, mot_de_passe):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    n = len(ENTETE_TRANSFERT)
    if not octets.startswith(ENTETE_TRANSFERT) or len(octets) < n + 28 + 16:
        raise ErreurServeur("ce fichier n'est pas un transfert de comptes Flux")
    sel, nonce, chiffre = octets[n:n + 16], octets[n + 16:n + 28], octets[n + 28:]
    try:
        d = json.loads(AESGCM(_cle_transfert(mot_de_passe, sel)).decrypt(nonce, chiffre, ENTETE_TRANSFERT))
    except InvalidTag:
        raise ErreurServeur("mot de passe incorrect, ou fichier abîmé") from None
    if not isinstance(d, dict) or d.get("format") != 1 or not isinstance(d.get("comptes"), list):
        raise ErreurServeur("version de fichier inconnue : mettez Flux à jour")
    return d


def importer_comptes(comptes, donnees, remplacer=False):
    """Ajoute les comptes du transfert. Une adresse déjà présente est ignorée, ou mise à jour si `remplacer`
    (nom, prénom, mot de passe, droit de pilotage). Les entreprises manquantes sont créées sans caméra : vous
    choisissez ensuite leurs caméras dans la page FluxLite. Renvoie (ajoutés, mis à jour, ignorés)."""
    ajoutes = maj = ignores = 0
    for c in donnees.get("comptes", []):
        mail = str(c.get("mail") or "").strip()
        h = str(c.get("hash") or "")
        if not RE_MAIL.match(mail) or not (h.startswith("scrypt$") or h.startswith(sc.PREFIXE_PROVISOIRE + "scrypt$")):
            ignores += 1
            continue
        eid = None
        if c.get("entreprise"):
            e = next((x for x in comptes.entreprises() if x["nom"].lower() == str(c["entreprise"]).lower()), None)
            eid = e["id"] if e else comptes.creer_entreprise(str(c["entreprise"])[:80])
        existant = comptes.compte_par_mail(mail)
        if existant:
            if not remplacer:
                ignores += 1
                continue
            comptes._x("UPDATE comptes SET nom = ?, prenom = ?, hash = ?, pilotage = ? WHERE id = ?",
                       (str(c.get("nom") or existant["nom"])[:60], str(c.get("prenom") or existant["prenom"])[:60],
                        h, int(bool(c.get("pilotage"))), existant["id"]))
            if eid and not existant.get("entreprise_id"):
                comptes.modifier_compte(existant["id"], entreprise_id=eid)
            maj += 1
            continue
        statut = c.get("statut") if c.get("statut") in STATUTS else "attente"
        comptes._x("INSERT INTO comptes (mail, nom, prenom, societe, entreprise_id, statut, hash, cree_le, appareil, "
                   "version_app, cgu_version, cgu_le, pilotage) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (mail[:254], str(c.get("nom") or "")[:60], str(c.get("prenom") or "")[:60],
                    str(c.get("societe") or "")[:80], eid, statut, h, float(c.get("cree_le") or time.time()), "",
                    "transfert", c.get("cgu_version"), c.get("cgu_le"), int(bool(c.get("pilotage")))))
        ajoutes += 1
    return ajoutes, maj, ignores


# ---------------------------------------------------------------------------
# Base des comptes
# ---------------------------------------------------------------------------
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entreprises (
    id INTEGER PRIMARY KEY, nom TEXT NOT NULL UNIQUE COLLATE NOCASE, cameras TEXT NOT NULL DEFAULT '[]',
    toutes INTEGER NOT NULL DEFAULT 0, cree_le REAL NOT NULL);
CREATE TABLE IF NOT EXISTS comptes (
    id INTEGER PRIMARY KEY, mail TEXT NOT NULL UNIQUE COLLATE NOCASE, nom TEXT NOT NULL, prenom TEXT NOT NULL,
    societe TEXT NOT NULL DEFAULT '', entreprise_id INTEGER REFERENCES entreprises(id) ON DELETE SET NULL,
    statut TEXT NOT NULL DEFAULT 'attente', hash TEXT NOT NULL, cree_le REAL NOT NULL, derniere_connexion REAL,
    derniere_ip TEXT, appareil TEXT, version_app TEXT, cgu_version TEXT, cgu_le REAL);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, compte_id INTEGER NOT NULL REFERENCES comptes(id) ON DELETE CASCADE,
    jeton TEXT NOT NULL UNIQUE, cree_le REAL NOT NULL, expire_le REAL NOT NULL, activite REAL NOT NULL,
    appareil TEXT, ip TEXT);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY, heure REAL NOT NULL, camera TEXT NOT NULL, texte TEXT NOT NULL, niveau TEXT NOT NULL,
    prioritaire INTEGER NOT NULL DEFAULT 0, photo BLOB);
CREATE INDEX IF NOT EXISTS journal_camera ON journal(camera, id);
CREATE INDEX IF NOT EXISTS sessions_compte ON sessions(compte_id);
CREATE TABLE IF NOT EXISTS cles_appareils (
    id INTEGER PRIMARY KEY, compte_id INTEGER NOT NULL REFERENCES comptes(id) ON DELETE CASCADE,
    nom TEXT NOT NULL, cle TEXT NOT NULL, empreinte TEXT NOT NULL, cree_le REAL NOT NULL, dernier_usage REAL);
CREATE TABLE IF NOT EXISTS codes_mail (
    id INTEGER PRIMARY KEY, compte_id INTEGER NOT NULL REFERENCES comptes(id) ON DELETE CASCADE,
    nature TEXT NOT NULL, empreinte TEXT NOT NULL, cree_le REAL NOT NULL, expire_le REAL NOT NULL,
    essais INTEGER NOT NULL DEFAULT 0);
"""
# Colonnes ajoutées après Flux 0.8 (anciennes bases mises à niveau au démarrage)
COLONNES_COMPTES = {
    "pilotage": "INTEGER NOT NULL DEFAULT 0",
    "role": "TEXT NOT NULL DEFAULT 'utilisateur'",     # utilisateur | admin (administrateur de ce PC Flux)
    "provisoire_expire": "REAL",                       # mot de passe provisoire : valable jusqu'à
    "totp": "TEXT",                                    # secret de l'appli d'authentification (chiffré)
    "totp_pas": "INTEGER NOT NULL DEFAULT 0",          # dernier code accepté (pas de réutilisation)
    "double_mail": "INTEGER NOT NULL DEFAULT 0",       # double authentification par code e-mail
    "secours": "TEXT",                                 # empreintes des codes de secours (JSON)
}
ROLES = {"utilisateur": "Utilisateur", "admin": "Administrateur"}
STATUTS = {"attente": "En attente", "actif": "Actif", "suspendu": "Suspendu"}


class Comptes:
    def __init__(self, chemin):
        self._c = sqlite3.connect(chemin, check_same_thread=False, timeout=30)
        self._c.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._c.execute("PRAGMA journal_mode=WAL")
            self._c.execute("PRAGMA foreign_keys=ON")
            self._c.executescript(SCHEMA_SQL)
            colonnes = {r[1] for r in self._c.execute("PRAGMA table_info(comptes)")}
            for nom, definition in COLONNES_COMPTES.items():
                if nom not in colonnes:
                    self._c.execute(f"ALTER TABLE comptes ADD COLUMN {nom} {definition}")
            self._c.commit()

    def _x(self, sql, args=(), commit=True):
        with self._lock:
            cur = self._c.execute(sql, args)
            if commit:
                self._c.commit()
            return cur

    def _un(self, sql, args=()):
        with self._lock:
            r = self._c.execute(sql, args).fetchone()
            return dict(r) if r else None

    def _tous(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._c.execute(sql, args).fetchall()]

    # --- entreprises -------------------------------------------------------------
    def entreprises(self):
        lignes = self._tous("SELECT e.*, (SELECT COUNT(*) FROM comptes c WHERE c.entreprise_id = e.id) AS nb "
                            "FROM entreprises e ORDER BY e.nom COLLATE NOCASE")
        for e in lignes:
            e["cameras"] = json.loads(e["cameras"] or "[]")
            e["toutes"] = bool(e["toutes"])
        return lignes

    def entreprise(self, eid):
        e = self._un("SELECT * FROM entreprises WHERE id = ?", (eid,))
        if e:
            e["cameras"] = json.loads(e["cameras"] or "[]")
            e["toutes"] = bool(e["toutes"])
        return e

    def creer_entreprise(self, nom, cameras=(), toutes=False):
        nom = nom.strip()
        if not nom:
            raise ErreurServeur("nom d'entreprise vide")
        try:
            return self._x("INSERT INTO entreprises (nom, cameras, toutes, cree_le) VALUES (?, ?, ?, ?)",
                           (nom[:80], json.dumps(list(cameras)), int(toutes), time.time())).lastrowid
        except sqlite3.IntegrityError:
            raise ErreurServeur(f"l'entreprise « {nom} » existe déjà") from None

    def modifier_entreprise(self, eid, nom=None, cameras=None, toutes=None):
        e = self.entreprise(eid)
        if not e:
            return
        try:
            self._x("UPDATE entreprises SET nom = ?, cameras = ?, toutes = ? WHERE id = ?",
                    ((nom or e["nom"]).strip()[:80], json.dumps(list(e["cameras"] if cameras is None else cameras)),
                     int(e["toutes"] if toutes is None else toutes), eid))
        except sqlite3.IntegrityError:
            raise ErreurServeur(f"l'entreprise « {nom} » existe déjà") from None

    def supprimer_entreprise(self, eid):
        self._x("DELETE FROM entreprises WHERE id = ?", (eid,))

    def camera_renommee(self, ancien, nouveau):
        for e in self.entreprises():
            if ancien in e["cameras"]:
                self.modifier_entreprise(e["id"], cameras=[nouveau if c == ancien else c for c in e["cameras"]])
        self._x("UPDATE journal SET camera = ? WHERE camera = ?", (nouveau, ancien))

    # --- comptes -----------------------------------------------------------------
    def comptes(self):
        return self._tous("SELECT c.id, c.mail, c.nom, c.prenom, c.societe, c.entreprise_id, c.statut, c.cree_le, "
                          "c.derniere_connexion, c.derniere_ip, c.appareil, c.version_app, c.cgu_version, c.cgu_le, "
                          "c.pilotage, c.role, c.provisoire_expire, c.totp IS NOT NULL AS totp, c.double_mail, "
                          "(SELECT COUNT(*) FROM cles_appareils k WHERE k.compte_id = c.id) AS cles, "
                          "e.nom AS entreprise, (SELECT COUNT(*) FROM sessions s WHERE s.compte_id = c.id "
                          "AND s.expire_le > ?) AS sessions "
                          "FROM comptes c LEFT JOIN entreprises e ON e.id = c.entreprise_id "
                          "ORDER BY c.statut = 'attente' DESC, c.nom COLLATE NOCASE, c.prenom COLLATE NOCASE",
                          (time.time(),))

    def compte(self, cid):
        return self._un("SELECT c.*, e.nom AS entreprise FROM comptes c LEFT JOIN entreprises e "
                        "ON e.id = c.entreprise_id WHERE c.id = ?", (cid,))

    def compte_par_mail(self, mail):
        return self._un("SELECT * FROM comptes WHERE mail = ?", (mail.strip(),))

    def creer_compte(self, mail, mdp, nom, prenom, societe="", statut="attente", entreprise_id=None, appareil="",
                     version_app="", cgu_version=None, pilotage=False, provisoire_heures=None, role="utilisateur"):
        """provisoire_heures : mot de passe provisoire (créé par un responsable), valable ce nombre d'heures et à
        changer à la première connexion."""
        h = hacher_provisoire(mdp) if provisoire_heures else hacher_mot_de_passe(mdp)
        expire = time.time() + provisoire_heures * 3600 if provisoire_heures else None
        try:
            return self._x("INSERT INTO comptes (mail, nom, prenom, societe, entreprise_id, statut, hash, cree_le, "
                           "appareil, version_app, cgu_version, cgu_le, pilotage, provisoire_expire, role) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (mail.strip()[:254], nom.strip()[:60], prenom.strip()[:60], societe.strip()[:80],
                            entreprise_id, statut, h, time.time(), appareil[:120],
                            version_app[:40], cgu_version, time.time() if cgu_version else None,
                            int(bool(pilotage)), expire, role if role in ROLES else "utilisateur")).lastrowid
        except sqlite3.IntegrityError:
            raise ErreurServeur("un compte existe déjà avec cette adresse mail") from None

    def modifier_compte(self, cid, **champs):
        permis = {"nom", "prenom", "statut", "entreprise_id", "societe", "derniere_connexion", "derniere_ip",
                  "appareil", "version_app", "cgu_version", "cgu_le", "pilotage", "role", "totp", "totp_pas",
                  "double_mail", "secours"}
        champs = {k: v for k, v in champs.items() if k in permis}
        if champs:
            self._x(f"UPDATE comptes SET {', '.join(k + ' = ?' for k in champs)} WHERE id = ?",
                    (*champs.values(), cid))
        if champs.get("statut") == "suspendu":
            self.revoquer_sessions(cid)

    def changer_mot_de_passe(self, cid, mdp, provisoire_heures=None):
        """Mot de passe choisi par la personne, ou provisoire (réinitialisation par un responsable)."""
        if provisoire_heures:
            self._x("UPDATE comptes SET hash = ?, provisoire_expire = ? WHERE id = ?",
                    (hacher_provisoire(mdp), time.time() + provisoire_heures * 3600, cid))
        else:
            self._x("UPDATE comptes SET hash = ?, provisoire_expire = NULL WHERE id = ?",
                    (hacher_mot_de_passe(mdp), cid))

    def admins(self):
        return self._tous("SELECT id, mail, nom, prenom FROM comptes WHERE role = 'admin' AND statut = 'actif'")

    # --- double authentification ----------------------------------------------------
    def cles_appareils(self, cid):
        return self._tous("SELECT id, nom, cle, empreinte, cree_le, dernier_usage FROM cles_appareils "
                          "WHERE compte_id = ? ORDER BY cree_le", (cid,))

    def ajouter_cle(self, cid, nom, cle, empreinte):
        return self._x("INSERT INTO cles_appareils (compte_id, nom, cle, empreinte, cree_le) VALUES (?,?,?,?,?)",
                       (cid, nom[:60], cle, empreinte, time.time())).lastrowid

    def supprimer_cle(self, cid, kid):
        return self._x("DELETE FROM cles_appareils WHERE id = ? AND compte_id = ?", (kid, cid)).rowcount

    def cle_utilisee(self, kid):
        self._x("UPDATE cles_appareils SET dernier_usage = ? WHERE id = ?", (time.time(), kid))

    def enregistrer_code(self, cid, nature, empreinte, duree):
        self._x("DELETE FROM codes_mail WHERE compte_id = ? AND nature = ?", (cid, nature), commit=False)
        self._x("INSERT INTO codes_mail (compte_id, nature, empreinte, cree_le, expire_le) VALUES (?,?,?,?,?)",
                (cid, nature, empreinte, time.time(), time.time() + duree))

    def dernier_code(self, cid, nature):
        return self._un("SELECT * FROM codes_mail WHERE compte_id = ? AND nature = ? ORDER BY id DESC LIMIT 1",
                        (cid, nature))

    def verifier_code(self, cid, nature, empreinte):
        """Code e-mail : 5 essais maximum, usage unique."""
        c = self._un("SELECT * FROM codes_mail WHERE compte_id = ? AND nature = ? AND expire_le > ? "
                     "ORDER BY id DESC LIMIT 1", (cid, nature, time.time()))
        if not c or c["essais"] >= 5:
            return False
        if hmac.compare_digest(c["empreinte"], empreinte):
            self._x("DELETE FROM codes_mail WHERE compte_id = ? AND nature = ?", (cid, nature))
            return True
        self._x("UPDATE codes_mail SET essais = essais + 1 WHERE id = ?", (c["id"],))
        return False

    def retirer_deux_facteurs(self, cid):
        self._x("DELETE FROM cles_appareils WHERE compte_id = ?", (cid,), commit=False)
        self._x("UPDATE comptes SET totp = NULL, totp_pas = 0, double_mail = 0, secours = NULL WHERE id = ?", (cid,))

    def supprimer_compte(self, cid):
        self._x("DELETE FROM sessions WHERE compte_id = ?", (cid,), commit=False)
        self._x("DELETE FROM comptes WHERE id = ?", (cid,))

    # --- sessions ------------------------------------------------------------------
    def ouvrir_session(self, cid, duree_jours, appareil, ip):
        jeton = secrets.token_urlsafe(32)
        t = time.time()
        self._x("INSERT INTO sessions (compte_id, jeton, cree_le, expire_le, activite, appareil, ip) "
                "VALUES (?,?,?,?,?,?,?)", (cid, empreinte_jeton(jeton), t, t + duree_jours * 86400, t,
                                           appareil[:120], ip))
        return jeton

    def session(self, jeton):
        if not jeton or len(jeton) > 100:
            return None
        s = self._un("SELECT * FROM sessions WHERE jeton = ? AND expire_le > ?", (empreinte_jeton(jeton), time.time()))
        if s and time.time() - s["activite"] > 60:
            self._x("UPDATE sessions SET activite = ? WHERE id = ?", (time.time(), s["id"]))
        return s

    def sessions(self, cid):
        return self._tous("SELECT id, cree_le, expire_le, activite, appareil, ip FROM sessions "
                          "WHERE compte_id = ? AND expire_le > ? ORDER BY activite DESC", (cid, time.time()))

    def revoquer_session(self, sid, cid=None):
        if cid is None:
            self._x("DELETE FROM sessions WHERE id = ?", (sid,))
        else:
            self._x("DELETE FROM sessions WHERE id = ? AND compte_id = ?", (sid, cid))

    def revoquer_sessions(self, cid, sauf=None):
        self._x("DELETE FROM sessions WHERE compte_id = ? AND id != ?", (cid, sauf or -1))

    # --- journal ---------------------------------------------------------------------
    def ajouter_journal(self, heure, camera, texte, niveau, prioritaire, photo):
        return self._x("INSERT INTO journal (heure, camera, texte, niveau, prioritaire, photo) VALUES (?,?,?,?,?,?)",
                       (heure, camera, texte[:500], niveau, int(prioritaire), photo)).lastrowid

    def journal(self, cameras, avant=None, apres=None, limite=50, camera=None):
        if not cameras:
            return []
        if camera is not None:
            cameras = [c for c in cameras if c == camera]
            if not cameras:
                return []
        cond, args = [f"camera IN ({','.join('?' * len(cameras))})"], list(cameras)
        if avant:
            cond.append("id < ?")
            args.append(int(avant))
        if apres is not None:
            cond.append("id > ?")
            args.append(int(apres))
        ordre = "ASC" if apres is not None else "DESC"
        return self._tous(f"SELECT id, heure, camera, texte, niveau, prioritaire, photo IS NOT NULL AS photo "
                          f"FROM journal WHERE {' AND '.join(cond)} ORDER BY id {ordre} LIMIT ?",
                          (*args, max(1, min(200, int(limite)))))

    def photo_journal(self, jid):
        r = self._un("SELECT camera, photo FROM journal WHERE id = ?", (jid,))
        return r

    def dernier_journal(self):
        r = self._un("SELECT MAX(id) AS m FROM journal")
        return (r or {}).get("m") or 0

    def purger(self, jours_journal):
        t = time.time()
        self._x("DELETE FROM sessions WHERE expire_le < ?", (t,), commit=False)
        if jours_journal > 0:
            self._x("DELETE FROM journal WHERE heure < ?", (t - jours_journal * 86400,), commit=False)
        with self._lock:
            self._c.commit()

    def purger_journal_avant(self, ts):
        """Limite d'espace disque de Flux : alertes (et leur photo) plus anciennes que ts."""
        self._x("DELETE FROM journal WHERE heure < ?", (ts,))

    def fermer(self):
        with self._lock:
            self._c.close()


# ---------------------------------------------------------------------------
# Pilotage à distance (FluxLite 1.1) : seulement pour les comptes autorisés dans Flux
# ---------------------------------------------------------------------------
# (réglage, libellé, réglages qui doivent être remplis pour que le canal puisse fonctionner)
PILOTABLES = [
    ("notif.actif", "Notifications (tous les canaux)", ()),
    ("mail.actif", "Mails", ("mail.utilisateur", "mail.destinataire")),
    ("whatsapp.actif", "WhatsApp", ("whatsapp.numero",)),
    ("telegram.actif", "Telegram", ("telegram.jeton", "telegram.chat")),
    ("sms.actif", "SMS", ("sms.numero",)),
    ("appel.actif", "Appel téléphonique", ("appel.numero",)),
    ("ntfy.actif", "Notification push (ntfy)", ("ntfy.sujet",)),
    ("discord.actif", "Discord", ("discord.webhook",)),
    ("webhook.actif", "Webhook", ("webhook.url",)),
]
LIBELLES_PILOTAGE = {c: l for c, l, _ in PILOTABLES}
LIBELLES_PILOTAGE["detection.actif"] = "Détection (toutes les caméras)"
# Commandes ajoutées dans Flux 0.9.1 (Flux Remote) : type de valeur attendu pour chacune
LIBELLES_PILOTAGE.update({"detection.niveau": "Niveau de scan", "notif.delai": "Délai entre deux notifications",
                          "mail.delai": "Délai entre deux mails"})
LIBELLES_PILOTAGE["horaire"] = "Plage horaire de la détection"  # Flux 0.10.1 : {actif, debut, fin, jours}
COMMANDES_CAMERA = {"camera.detection": "détection", "camera.marche": "marche", "camera.clip": "vidéo"}
NIVEAUX_PILOTABLES = ["rapide", "equilibre", "precis", "maximum"]


def valeur_pilotage(cle, valeur):
    """Vérifie et convertit la valeur reçue pour une commande. Lève ErreurServeur si elle est invalide."""
    if cle == "horaire":
        from .horaire import valider
        try:
            return valider(valeur)
        except ValueError as e:
            raise ErreurServeur(f"Plage horaire : {e}.") from None
    if cle == "detection.niveau":
        if valeur not in NIVEAUX_PILOTABLES:
            raise ErreurServeur("Niveau de scan inconnu.")
        return valeur
    if cle in ("notif.delai", "mail.delai"):
        if isinstance(valeur, bool) or not isinstance(valeur, (int, float)) or not 0 <= valeur <= 1440:
            raise ErreurServeur("Délai invalide (0 à 1440 minutes).")
        return float(valeur)
    if not isinstance(valeur, bool):
        raise ErreurServeur("Valeur invalide.")
    return valeur


class PiloteVide:
    """Interface attendue par le serveur pour lire et changer les réglages de Flux.

    demander("etat", cameras=[noms autorisés]) -> {"detection": bool, "cameras": [...], "canaux": [...]}
    demander("regler", cle=…, valeur=bool, camera=nom ou None, auteur="Prénom Nom") -> nouvel état
    Flux exécute ces demandes dans le fil de l'interface (voir page_mobile.Pilote).
    """

    def demander(self, action, **parametres):
        raise ErreurServeur("Le pilotage à distance n'est pas disponible sur ce PC.")


# ---------------------------------------------------------------------------
# Caméras : ce que l'interface publie pour le serveur
# ---------------------------------------------------------------------------
class FournisseurVide:
    """Interface attendue par le serveur (l'interface de Flux en fournit une version branchée sur les caméras)."""

    def cameras(self):
        """[{nom, etat ('direct', 'alerte', 'chargement', 'arret'), personnes, resolution (l, h) ou None, fps}]"""
        return []

    def image(self, nom):
        """(image BGR numpy, annotations dict ou None) de la dernière image de la caméra, ou None."""
        return None


class CacheImages:
    """Encode en JPEG une seule fois par image et par taille, quel que soit le nombre de téléphones connectés."""

    def __init__(self, dessiner=None):
        self.dessiner = dessiner
        self._cache = {}
        self._lock = threading.Lock()

    def jpeg(self, fournisseur, nom, largeur, qualite, cadres):
        res = fournisseur.image(nom)
        if res is None:
            return None, None
        img, ann = res
        if img is None:
            return None, None
        cle = (nom, largeur, qualite, cadres)
        with self._lock:
            c = self._cache.get(cle)
            if c and c[0] is img:
                return c[1], id(img)
        import cv2
        h, w = img.shape[:2]
        sortie = img
        if cadres and ann and self.dessiner is not None:
            sortie = self.dessiner(img.copy(), ann)
        if w > largeur:
            sortie = cv2.resize(sortie, (largeur, max(2, int(h * largeur / w))), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", sortie, [cv2.IMWRITE_JPEG_QUALITY, int(qualite)])
        if not ok:
            return None, None
        octets = buf.tobytes()
        with self._lock:
            self._cache[cle] = (img, octets)
        return octets, id(img)


def miniature(jpeg, largeur=360):
    if not jpeg:
        return None
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        if w > largeur:
            img = cv2.resize(img, (largeur, int(h * largeur / w)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 72])
        return buf.tobytes() if ok else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Serveur
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Accès hors WiFi : connexion sortante au relais Flux
# ---------------------------------------------------------------------------
SITE_RELAIS = "https://daoakashi.github.io/flux-web/relais.json"
PROTOCOLE_RELAIS = "FLUXRELAIS/1"
PORT_RELAIS = 443
DOMAINE_PREUVE = b"FLUXRELAIS-HOTE-1:"
SILENCE_RELAIS = 90       # le relais envoie PING toutes les 25 s : sans nouvelle, on se reconnecte
RAFRAICHIR_SITE = 6 * 3600


class RefusRelais(Exception):
    """Le relais refuse ce PC (clé non autorisée, preuve refusée…) : inutile de réessayer tout de suite."""


def lire_adresse_relais(texte, port_defaut=PORT_RELAIS):
    """« relais.exemple.be », « relais.exemple.be:8443 », « 1.2.3.4:443 », « [2001:db8::1]:443 » -> (hôte, port).
    « wss://… » (relais sur Cloudflare) -> AdresseWs (même tuple, joint en WebSocket)."""
    from .pont_ws import lire_adresse_ws
    if str(texte or "").strip().lower().startswith(("wss://", "ws://")):
        return lire_adresse_ws(texte)
    t = str(texte or "").strip()
    for prefixe in ("https://", "http://", "fluxrelais://"):
        if t.lower().startswith(prefixe):
            t = t[len(prefixe):]
    t = t.split("/")[0].strip()
    if not t:
        return None
    if t.startswith("["):
        hote, _, reste = t[1:].partition("]")
        port = reste[1:] if reste.startswith(":") else ""
    elif t.count(":") == 1:
        hote, port = t.split(":")
    else:
        hote, port = t, ""
    try:
        port = int(port) if port else int(port_defaut)
    except ValueError:
        return None
    if not hote or not 0 < port < 65536 or not re.fullmatch(r"[A-Za-z0-9.\-:]+", hote):
        return None
    return hote, port


def texte_adresse(adresse):
    if not adresse:
        return ""
    if getattr(adresse, "ws", False):
        return adresse.texte()
    hote, port = adresse
    hote = f"[{hote}]" if ":" in hote else hote
    return hote if port == PORT_RELAIS else f"{hote}:{port}"


def _lire_ligne(sock, maximum=4096):
    """Lit une ligne octet par octet : rien n'est lu au-delà du « \\n » (la suite appartient à TLS)."""
    octets = bytearray()
    while len(octets) < maximum:
        b = sock.recv(1)
        if not b:
            raise ConnectionError("connexion fermée par le relais")
        if b == b"\n":
            return octets.decode("utf-8", "replace").strip()
        octets += b
    raise ConnectionError("réponse du relais trop longue")


class AgentRelais:
    """Garde le PC Flux joignable par Internet sans ouvrir de port : connexion sortante permanente au relais.

    Le relais ne fait que transmettre des octets chiffrés : chaque connexion relayée est remise au serveur HTTPS
    de FluxLite, qui fait la poignée de main TLS avec le téléphone exactement comme sur le WiFi (clé vérifiée,
    compte, mot de passe, droits). L'adresse IP réelle du téléphone, donnée par le relais, sert au blocage des
    essais ratés.
    """

    def __init__(self, serveur):
        self.serveur = serveur
        self.etat = "arret"        # arret, recherche, connexion, connecte, erreur
        self.message = ""
        self.adresse = None
        self.source = ""           # « site » ou « manuel »
        self.connecte_depuis = None
        self.relayees = 0
        self._perdu_depuis = None  # pour n'annoncer dans le journal que les vraies reprises, pas chaque micro-coupure
        self._arret = threading.Event()
        self._fil = None
        self._sock = None
        self._site = None          # (adresse, heure) lue sur le site
        self._fichier_site = os.path.join(serveur.dossier, "relais_site.json")

    # --- marche / arrêt -------------------------------------------------------------------
    def demarrer(self):
        if self.actif:
            return
        self._arret = threading.Event()  # un signal d'arrêt par fil : relancer n'attend jamais l'ancien fil
        self.etat, self.message = "recherche", "Recherche du relais…"
        self._fil = threading.Thread(target=self._boucle, args=(self._arret,), daemon=True, name="fluxlite-relais")
        self._fil.start()

    def arreter(self):
        self._arret.set()
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        self.etat, self.message, self.connecte_depuis = "arret", "", None

    def relancer(self):
        self.arreter()
        self.demarrer()

    @property
    def actif(self):
        return self._fil is not None and self._fil.is_alive() and not self._arret.is_set()

    # --- adresse du relais -------------------------------------------------------------------
    def adresse_manuelle(self):
        return lire_adresse_relais(self.serveur.r("relais_adresse", ""))

    def adresse_du_site(self, forcer=False):
        """Adresse publiée sur le site (relais.json), gardée en cache sur le disque pour démarrer sans Internet."""
        if self._site is None:
            try:
                with open(self._fichier_site, encoding="utf-8") as f:
                    d = json.load(f)
                self._site = (lire_adresse_relais(d.get("adresse")), float(d.get("heure", 0)))
            except (OSError, ValueError, AttributeError):
                self._site = (None, 0.0)
        adresse, heure = self._site
        if forcer or time.time() - heure > RAFRAICHIR_SITE or adresse is None and time.time() - heure > 300:
            try:
                import urllib.request
                with urllib.request.urlopen(SITE_RELAIS, timeout=15) as r:
                    d = json.loads(r.read(65536).decode("utf-8"))
                lue = None
                if isinstance(d, dict) and d.get("actif", True):  # « url » : relais Cloudflare (wss://…)
                    lue = lire_adresse_relais(d.get("url") or "") or \
                        lire_adresse_relais(d.get("hote") or "", d.get("port") or PORT_RELAIS)
                self._site = (lue, time.time())
                tmp = self._fichier_site + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"adresse": texte_adresse(lue), "heure": time.time()}, f)
                os.replace(tmp, self._fichier_site)
                adresse = lue
            except Exception:  # noqa: BLE001 - site injoignable : on garde la dernière adresse connue
                pass
        return adresse

    def adresse_nuage(self):
        """Relais du serveur Flux (Cloudflare) : wss://<serveur>/relais."""
        try:
            from . import nuage
            return lire_adresse_relais(nuage.adresse_relais(self.serveur.reglages))
        except Exception:  # noqa: BLE001 - réglages illisibles : pas de serveur Flux
            return None

    def adresse_annoncee(self):
        """Relais à indiquer aux téléphones (lien d'appairage, /info) : choisi à la main, sinon celui du serveur Flux.
        Vide = le téléphone prend celui publié sur le site."""
        return self.adresse_manuelle() or self.adresse_nuage()

    def trouver_adresse(self, forcer=False):
        manuelle = self.adresse_manuelle()
        if manuelle:
            return manuelle, "manuel"
        cloud = self.adresse_nuage()
        if cloud:
            return cloud, "nuage"
        return self.adresse_du_site(forcer), "site"

    # --- boucle de connexion ------------------------------------------------------------------
    def _boucle(self, arret):
        delai, echecs = 2.0, 0

        def etat(e, message):
            if not arret.is_set():  # un ancien fil (après relance) ne doit plus rien afficher
                self.etat, self.message = e, message

        while not arret.is_set():
            adresse, source = self.trouver_adresse(forcer=echecs >= 3)
            if arret.is_set():
                break
            self.adresse, self.source = adresse, source
            if adresse is None:
                etat("erreur", "Aucun relais publié sur le site pour l'instant. Indiquez l'adresse de votre relais "
                               "dans Réglages › FluxLite.")
                arret.wait(300)
                continue
            try:
                etat("connexion", f"Connexion au relais {texte_adresse(adresse)}…")
                self._session(adresse, arret, etat)
                delai, echecs = 2.0, 0
                etat("connexion", "Connexion au relais perdue, reconnexion…")
            except RefusRelais as e:
                etat("erreur", str(e))
                if not arret.is_set():
                    self.serveur.rappel(f"Relais : {e}", "erreur")
                arret.wait(600)
            except (OSError, ValueError) as e:
                echecs += 1
                etat("erreur", f"Relais injoignable ({texte_adresse(adresse)}) : {getattr(e, 'strerror', None) or e}")
                arret.wait(delai)
                delai = min(delai * 2, 60.0)
            finally:
                if not arret.is_set():
                    self.connecte_depuis = None

    def _connecter(self, adresse):
        if getattr(adresse, "ws", False):  # relais sur Cloudflare : WebSocket, vue comme une socket ordinaire
            from . import pont_ws
            return pont_ws.ouvrir(adresse, self.serveur.identite.cle, delai=15)
        s = socket.create_connection(adresse, timeout=15)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return s

    def _session(self, adresse, arret, etat):
        from .config import APP_VERSION
        s = self._connecter(adresse)
        if arret.is_set():
            s.close()
            return
        self._sock = s
        try:
            spki = base64.b64encode(self.serveur.identite.spki_der()).decode()
            nom = urllib.parse.quote(self.serveur.nom, safe="")
            s.sendall(f"{PROTOCOLE_RELAIS} HOTE {spki} {APP_VERSION or '?'} {nom}\n".encode())
            ligne = _lire_ligne(s)
            if ligne.startswith("ERREUR"):
                raise RefusRelais(ligne.split(" ", 2)[-1])
            if not ligne.startswith("DEFI "):
                raise ValueError("ce n'est pas un relais Flux")
            preuve = self.serveur.identite.signer(DOMAINE_PREUVE + base64.b64decode(ligne[5:]))
            s.sendall(b"PREUVE " + base64.b64encode(preuve) + b"\n")
            ligne = _lire_ligne(s)
            if ligne.startswith("ERREUR"):
                raise RefusRelais(ligne.split(" ", 2)[-1])
            if not ligne.startswith("OK"):
                raise ValueError("réponse inattendue du relais")
            etat("connecte", f"Joignable par Internet via {texte_adresse(adresse)}")
            self.connecte_depuis = time.time()
            if self._perdu_depuis is None or time.time() - self._perdu_depuis > 120:
                self.serveur.rappel(f"Accès hors WiFi actif (relais {texte_adresse(adresse)}).", "info")
            self._perdu_depuis = None
            # Relais Cloudflare : pas de PING du relais (il dort entre deux connexions), le pont WebSocket surveille
            # lui-même la liaison et ferme la socket si elle se perd.
            s.settimeout(None if getattr(adresse, "ws", False) else SILENCE_RELAIS)
            while not arret.is_set():
                ligne = _lire_ligne(s)
                if ligne == "PING":
                    s.sendall(b"PONG\n")
                elif ligne.startswith("OUVRIR "):
                    morceaux = ligne.split(" ")
                    if len(morceaux) >= 2:
                        ip = morceaux[2] if len(morceaux) > 2 else "relais"
                        threading.Thread(target=self._ouvrir, args=(adresse, morceaux[1], ip), daemon=True,
                                         name="fluxlite-relais-session").start()
        finally:
            if self.connecte_depuis is not None and self._perdu_depuis is None:
                self._perdu_depuis = time.time()
            if self._sock is s:
                self._sock = None
            try:
                s.close()
            except OSError:
                pass

    def _ouvrir(self, adresse, session, ip):
        """Ouvre la connexion de données demandée par le relais et la remet au serveur HTTPS."""
        httpd = self.serveur._httpd
        if httpd is None or not re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", session):
            return
        try:
            d = self._connecter(adresse)
        except OSError:
            return
        try:
            d.sendall(f"{PROTOCOLE_RELAIS} DONNEES {session}\n".encode())
            if _lire_ligne(d, 64) != "OK":
                raise ConnectionError("session refusée")
        except (OSError, ConnectionError):
            d.close()
            return
        self.relayees += 1
        ip = ip if re.fullmatch(r"[0-9A-Fa-f.:]{2,45}", ip) else "relais"
        httpd.process_request(d, (ip, 0))  # même traitement qu'une connexion du réseau local

    # --- état pour l'interface ----------------------------------------------------------------
    def resume(self):
        return {"etat": self.etat, "message": self.message, "adresse": texte_adresse(self.adresse),
                "source": self.source, "depuis": self.connecte_depuis, "relayees": self.relayees}


class ServeurFluxLite:
    """Démarre et arrête le serveur HTTPS ; garde comptes, sessions et journal.

    reglages : objet avec get(cle) (la Config de Flux), clés « fluxlite.* ».
    rappel(texte, niveau) : événements à afficher dans Flux (nouveau compte, erreurs…), appelé depuis n'importe
    quel fil.
    """

    def __init__(self, dossier, reglages, fournisseur=None, rappel=None, dessiner=None, version_flux="",
                 pilote=None):
        self.dossier = dossier
        self.pilote = pilote or PiloteVide()
        self.plugins = None        # gestionnaire des plugins de Flux (routes /api/v1/plugins/…)
        self.reglages = reglages
        self.fournisseur = fournisseur or FournisseurVide()
        self.rappel = rappel or (lambda texte, niveau="info": None)
        self.version_flux = version_flux
        self.identite = Identite(dossier)
        self.comptes = Comptes(os.path.join(dossier, "comptes.db"))
        self.images = CacheImages(dessiner)
        self._httpd = None
        self._fil = None
        self.erreur = ""
        self.port_actif = None
        self._nouveau = threading.Condition()
        self._dernier_id = self.comptes.dernier_journal()
        self._echecs = {}       # clé (ip ou mail) -> [heures des échecs]
        self._echecs_lock = threading.Lock()
        self.flux_ouverts = {}  # compte_id -> nombre de flux vidéo ouverts
        self._flux_lock = threading.Lock()
        self.connectes = {}     # compte_id -> heure de la dernière requête
        self.relais = AgentRelais(self)
        self.coffre = sc.Coffre(dossier)       # clé locale des secrets de double authentification
        self.defis = sc.Defis()                # défis de la clé du téléphone
        self.totp_en_attente = {}              # compte_id -> (secret, expiration) pendant l'activation
        # envoyer_mail(destinataire, sujet, corps) : fourni par Flux ; mail_pret() : mails réglés dans Flux
        self.envoyer_mail = None
        self.mail_pret = lambda: True
        self._mdns = None
        self._extras = []           # serveurs des ports 443 et 80
        self.port_standard = False  # l'interface web répond aussi sur le port 443
        self.erreur_ports = ""
        self._file_journal = queue.Queue()
        threading.Thread(target=self._boucle_journal, daemon=True, name="fluxlite-journal").start()

    def mail_dispo(self):
        """Codes par e-mail possibles (mot de passe oublié, double authentification)."""
        try:
            return self.envoyer_mail is not None and bool(self.mail_pret())
        except Exception:  # noqa: BLE001
            return False

    # --- réglages --------------------------------------------------------------------
    def r(self, cle, defaut=None):
        return self.reglage(f"fluxlite.{cle}", defaut)

    def reglage(self, cle, defaut=None):
        """Réglage quelconque de Flux (lecture seule, sûre entre fils)."""
        try:
            v = self.reglages.get(cle)
        except Exception:  # noqa: BLE001
            v = None
        return defaut if v is None else v

    @property
    def nom(self):
        return (self.r("nom", "") or "").strip() or f"Flux {self.identite.info['id'][:4].upper()}"

    # --- démarrage ----------------------------------------------------------------------
    def en_marche(self):
        return self._httpd is not None

    # --- réseau local : nom, ports standard, DuckDNS ----------------------------------------------
    def nom_local(self):
        """« flux.local » (ou le nom choisi), si le nom sur le réseau est activé."""
        if not self.r("nom_local", True):
            return ""
        if self._mdns is not None and self._mdns.nom:
            return self._mdns.nom
        from .reseau_local import nom_valide
        return nom_valide(self.reglage("developpeur.nom_reseau", "flux")) + ".local"

    def domaine(self):
        from .reseau_local import domaine_valide
        return domaine_valide(self.reglage("developpeur.domaine", ""))

    def adresses_web(self):
        """Adresses de l'interface web, de la plus pratique à la plus sûre : nom de domaine, nom local, IP."""
        port = self.port_actif or int(self.r("port", PORT_DEFAUT))
        suffixe = "" if self.port_standard else f":{port}"
        l = []
        if self.domaine():
            l.append(f"https://{self.domaine()}{suffixe}/")
        if self.nom_local():
            l.append(f"https://{self.nom_local()}{suffixe}/")
        l += [f"https://{ip}{suffixe}/" for ip in adresses_locales()]
        return l

    def _demarrer_reseau(self, ctx):
        from . import reseau_local as rl
        if self.r("nom_local", True):
            self._mdns = rl.RepondeurMDNS(self.reglage("developpeur.nom_reseau", "flux"), self.rappel)
            self._mdns.start()
        # ports 443 et 80 : adresse sans « :47810 »
        self.port_standard = False
        self.erreur_ports = ""
        choix = self.reglage("developpeur.ports_standard", "auto")
        if choix != "non" and self.port_actif != 443:
            try:
                h = _ServeurHTTPS(("0.0.0.0", 443), _Gestionnaire, ctx, self)
                self._extras.append(h)
                threading.Thread(target=h.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True,
                                 name="fluxlite-443").start()
                self.port_standard = True
            except OSError as e:
                if getattr(e, "errno", None) in (13, 10013):
                    self.erreur_ports = "ports réservés à l'administrateur"
                elif getattr(e, "errno", None) in (98, 10048):
                    self.erreur_ports = "port 443 déjà utilisé par un autre programme"
                else:
                    self.erreur_ports = str(e)
                if choix == "oui":
                    self.rappel(f"Adresse sans numéro de port impossible ({self.erreur_ports}).", "erreur")
        if choix != "non":
            try:
                h80 = _ServeurRedirection(("0.0.0.0", 80), self)
                self._extras.append(h80)
                threading.Thread(target=h80.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True,
                                 name="fluxlite-80").start()
            except OSError:
                pass
        # DuckDNS : monnom.duckdns.org -> adresse locale de ce PC
        if self.domaine().endswith(".duckdns.org") and self.reglage("developpeur.duckdns_jeton", ""):
            threading.Thread(target=self._boucle_duckdns, daemon=True, name="fluxlite-duckdns").start()

    def _boucle_duckdns(self):
        from . import reseau_local as rl
        derniere, httpd = None, self._httpd
        while self._httpd is httpd and httpd is not None:
            ips = rl.adresses_lan()
            if ips and ips[0] != derniere:
                ok, msg = rl.maj_duckdns(self.domaine(), self.reglage("developpeur.duckdns_jeton", ""), ips[0])
                if ok:
                    derniere = ips[0]
                    self.rappel(f"DuckDNS : {self.domaine()} pointe vers {ips[0]}.", "info")
                else:
                    self.rappel(f"DuckDNS : {msg}.", "erreur")
            for _ in range(600):
                if self._httpd is not httpd:
                    return
                time.sleep(1)

    def demarrer(self):
        self.arreter()
        port = int(self.r("port", PORT_DEFAUT))
        try:
            from . import reseau_local as rl
            noms = [rl.nom_valide(self.reglage("developpeur.nom_reseau", "flux")) + ".local", self.domaine(), "localhost"]
            self.identite.mettre_a_jour_noms(noms, adresses_locales() + ["127.0.0.1"])
        except Exception as e:  # noqa: BLE001 — un certificat sans noms fonctionne quand même
            self.rappel(f"Certificat : noms non ajoutés ({e}).", "erreur")
        try:
            ctx = self.identite.contexte_tls()
            httpd = _ServeurHTTPS(("0.0.0.0", port), _Gestionnaire, ctx, self)
        except OSError as e:
            self.erreur = (f"le port {port} est déjà utilisé : choisissez-en un autre (Réglages › FluxLite)"
                           if getattr(e, "errno", None) in (98, 10048) else str(e))
            raise ErreurServeur(self.erreur) from None
        self._httpd = httpd
        self.port_actif = port
        self.erreur = ""
        self._fil = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True,
                                     name="fluxlite-serveur")
        self._fil.start()
        try:
            self._demarrer_reseau(ctx)
        except Exception as e:  # noqa: BLE001 — l'adresse IP reste utilisable
            self.rappel(f"Réseau local : {e}", "erreur")
        self.comptes.purger(int(self.r("conservation_journal", 7)))
        if self.r("relais", True):
            self.relais.demarrer()
        return port

    def maj_relais(self):
        """Après un changement des réglages du relais."""
        if self.en_marche() and self.r("relais", True):
            self.relais.relancer()
        else:
            self.relais.arreter()

    def lien(self, adresses, port):
        annoncee = self.relais.adresse_annoncee()
        return self.identite.lien_appairage(adresses, port, self.nom, texte_adresse(annoncee) if annoncee else "")

    def arreter(self):
        self.relais.arreter()
        if self._mdns is not None:
            self._mdns.arreter()
            self._mdns = None
        for x in self._extras:
            x.arret = True
            try:
                x.shutdown()
                x.server_close()
            except OSError:
                pass
        self._extras = []
        self.port_standard = False
        h, self._httpd = self._httpd, None
        self.port_actif = None
        if h is not None:
            h.arret = True
            with self._nouveau:
                self._nouveau.notify_all()
            h.shutdown()
            h.server_close()

    def fermer(self):
        self.arreter()
        self._file_journal.put(None)

    # --- journal (appelé depuis l'interface) -------------------------------------------------
    def evenement(self, e):
        """Reçoit un événement du journal de Flux. Seules les alertes, actions et vidéos des caméras partent."""
        if e.get("niveau") not in NIVEAUX_JOURNAL or e.get("source") in (None, "", "Système"):
            return
        if e["niveau"] == "action" and not self.r("actions", False):
            return
        self._file_journal.put(e)

    def _boucle_journal(self):
        while True:
            e = self._file_journal.get()
            if e is None:
                return
            try:
                photo = miniature(e.get("jpeg")) if e["niveau"] == "alerte" else None
                jid = self.comptes.ajouter_journal(time.time(), e["source"], e.get("texte", ""), e["niveau"],
                                                   bool(e.get("prioritaire")), photo)
                with self._nouveau:
                    self._dernier_id = jid
                    self._nouveau.notify_all()
            except Exception as ex:  # noqa: BLE001
                self.rappel(f"Journal non enregistré ({ex})", "erreur")

    def attendre(self, depuis, delai):
        """Attend un événement plus récent que `depuis` (au plus `delai` secondes)."""
        fin = time.time() + delai
        with self._nouveau:
            while self._dernier_id <= depuis and self._httpd is not None:
                reste = fin - time.time()
                if reste <= 0:
                    break
                self._nouveau.wait(min(reste, 5))
            return self._dernier_id

    # --- caméras d'un compte ----------------------------------------------------------------
    def cameras_autorisees(self, compte):
        noms = [c["nom"] for c in self.fournisseur.cameras()]
        if not compte.get("entreprise_id"):
            return []
        e = self.comptes.entreprise(compte["entreprise_id"])
        if not e:
            return []
        if e["toutes"]:
            return noms
        return [n for n in noms if n in e["cameras"]]

    def noms_autorises_journal(self, compte):
        """Pour le journal : aussi les caméras attribuées mais fermées (leurs anciennes alertes restent lisibles)."""
        e = self.comptes.entreprise(compte["entreprise_id"]) if compte.get("entreprise_id") else None
        if not e:
            return []
        if e["toutes"]:
            return list({c["nom"] for c in self.fournisseur.cameras()} |
                        {r["camera"] for r in self.comptes._tous("SELECT DISTINCT camera FROM journal")})
        return list(e["cameras"])

    # --- anti-force brute ---------------------------------------------------------------------
    def bloque(self, *cles):
        t = time.time()
        with self._echecs_lock:
            for c in cles:
                vus = [x for x in self._echecs.get(c, []) if t - x < BLOCAGE]
                self._echecs[c] = vus
                if len(vus) >= ESSAIS_MAX:
                    return int(BLOCAGE - (t - vus[0])) + 1
        return 0

    def echec(self, *cles):
        with self._echecs_lock:
            for c in cles:
                self._echecs.setdefault(c, []).append(time.time())

    def reussite(self, *cles):
        with self._echecs_lock:
            for c in cles:
                self._echecs.pop(c, None)


class _ServeurHTTPS(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, adresse, gestionnaire, ctx, appli):
        self.ctx, self.appli, self.arret = ctx, appli, False
        super().__init__(adresse, gestionnaire)

    def finish_request(self, request, client_address):
        # La poignée de main TLS a lieu ici, dans le fil de la requête : un client lent ne bloque pas les autres.
        request.settimeout(20)
        # « http://… » tapé à la main (sans s) : le navigateur parle en clair. On le renvoie vers https au lieu de
        # fermer la connexion (page vide « ERR_EMPTY_RESPONSE »).
        try:
            premier = request.recv(1, socket.MSG_PEEK)
        except OSError:
            return
        if premier and premier[0] != 0x16:
            from .reseau_local import lire_requete_claire, reponse_redirection
            try:
                req = lire_requete_claire(request)
                if req[:4] in (b"GET ", b"HEAD", b"POST", b"PUT ", b"OPTI", b"PATC", b"DELE"):
                    request.sendall(reponse_redirection(req, self.server_address[1]))
            except OSError:
                pass
            return
        try:
            tls = self.ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        tls.settimeout(75)
        try:
            self.RequestHandlerClass(tls, client_address, self)
        finally:
            try:
                tls.close()
            except OSError:
                pass

    def handle_error(self, request, client_address):
        pass  # connexions coupées par le téléphone : normal, rien à signaler


class _ServeurRedirection(ThreadingHTTPServer):
    """Port 80 : tout est renvoyé vers https (port 443 s'il est ouvert, sinon le port de Flux)."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, adresse, appli):
        self.appli, self.arret = appli, False
        super().__init__(adresse, BaseHTTPRequestHandler)

    def finish_request(self, request, client_address):
        from .reseau_local import lire_requete_claire, reponse_redirection
        try:
            req = lire_requete_claire(request)
            if req:
                port = 443 if self.appli.port_standard else (self.appli.port_actif or PORT_DEFAUT)
                request.sendall(reponse_redirection(req, port))
        except OSError:
            pass

    def handle_error(self, request, client_address):
        pass


class _Gestionnaire(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FluxLite"
    sys_version = ""

    def log_message(self, *_):
        pass

    # --- réponses ------------------------------------------------------------------------
    @property
    def appli(self):
        return self.server.appli

    def entetes_cors(self):
        """L'interface web d'un autre PC Flux peut appeler ce serveur (directeur qui suit plusieurs sites). Le
        navigateur n'envoie alors aucun cookie : seule une session « Bearer » ouverte sur ce serveur est acceptée."""
        if getattr(self, "_cors", False):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition")

    def _envoyer(self, code, corps, type_="application/json; charset=utf-8", entetes=None):
        self.send_response(code)
        self.entetes_cors()
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(corps)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (entetes or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corps)

    def json(self, donnees, code=200, entetes=None):
        self._envoyer(code, json.dumps(donnees, ensure_ascii=False).encode("utf-8"), entetes=entetes)

    def erreur(self, code, message, **extra):
        self.json({"erreur": message, **extra}, code)

    def corps(self):
        self._corps_lu = True
        n = int(self.headers.get("Content-Length") or 0)
        if n > TAILLE_CORPS_MAX:
            raise ErreurServeur("requête trop grande")
        if n == 0:
            return {}
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ErreurServeur("requête illisible") from None
        if not isinstance(d, dict):
            raise ErreurServeur("requête illisible")
        return d

    @property
    def ip(self):
        return self.client_address[0]

    def cookie_web(self):
        """Jeton de session de l'interface web (cookie HttpOnly : le code de la page ne peut pas le lire)."""
        for morceau in self.headers.get("Cookie", "").split(";"):
            nom, _, valeur = morceau.strip().partition("=")
            if nom == COOKIE_WEB:
                return valeur.strip()
        return ""

    def entete_cookie(self, jeton, duree):
        return {"Set-Cookie": f"{COOKIE_WEB}={jeton}; Path=/; Max-Age={int(duree)}; Secure; HttpOnly; "
                              "SameSite=Strict"}

    def meme_origine(self):
        origine = self.headers.get("Origin")
        return not origine or origine == f"https://{self.headers.get('Host', '')}"

    def jeton_requete(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return self.cookie_web()

    def compte_connecte(self):
        """Renvoie (compte, session) ou envoie 401 et renvoie (None, None)."""
        auth = self.headers.get("Authorization", "")
        jeton = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not jeton:
            jeton = self.cookie_web()
            # Protection CSRF : un autre site ne peut pas ajouter cet en-tête à une requête vers ce PC, et une
            # requête venant d'une autre origine n'est jamais authentifiée par le cookie
            if jeton and ((self.command not in ("GET", "HEAD") and self.headers.get("X-Flux") != "web")
                          or not self.meme_origine()):
                self.erreur(403, "Requête refusée.")
                return None, None
            if jeton and not self.appli.r("web", True):
                self.erreur(403, "L'interface web est désactivée sur ce PC.")
                return None, None
        s = self.appli.comptes.session(jeton)
        if not s:
            self.erreur(401, "Session expirée : reconnectez-vous.")
            return None, None
        c = self.appli.comptes.compte(s["compte_id"])
        if not c or c["statut"] != "actif":
            self.appli.comptes.revoquer_session(s["id"])
            self.erreur(401, "Ce compte n'est plus actif. Contactez votre responsable.")
            return None, None
        self.appli.connectes[c["id"]] = time.time()
        return c, s

    # --- routage --------------------------------------------------------------------------
    def _traiter(self, methode):
        self._corps_lu = False
        try:
            self._router(methode)
        finally:
            self._vider_corps()

    def _vider_corps(self):
        """Corps envoyé mais pas lu par la route (déconnexion…) : on le lit quand même. Sinon, sur une connexion
        gardée ouverte (OkHttp, URLSession), il serait pris pour le début de la requête suivante (erreur 501)."""
        if self._corps_lu:
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > TAILLE_CORPS_MAX:
            self.close_connection = True
        elif n > 0:
            try:
                self.rfile.read(n)
            except OSError:
                self.close_connection = True

    def do_GET(self):
        self._traiter("GET")

    def do_POST(self):
        self._traiter("POST")

    def do_PATCH(self):
        self._traiter("PATCH")

    def do_DELETE(self):
        self._traiter("DELETE")

    def do_HEAD(self):
        self._router("HEAD")

    def do_OPTIONS(self):
        """Pré-vérification CORS du navigateur (interface web d'un autre PC Flux)."""
        if not self.path.startswith("/api/v1/") or not self.appli.r("web", True):
            return self.erreur(404, "Adresse inconnue.")
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def page_web(self, fichier):
        if not self.appli.r("web", True):
            return self.erreur(404, "L'interface web est désactivée sur ce PC (Réglages › FluxLite).")
        nom, type_ = FICHIERS_WEB[fichier]
        try:
            with open(os.path.join(DOSSIER_WEB, nom), "rb") as f:
                octets = f.read()
        except OSError:
            return self.erreur(404, "Interface web introuvable : réinstallez Flux.")
        self._envoyer(200, octets, type_, ENTETES_WEB)

    def _router(self, methode):
        self._cors = False
        url = urllib.parse.urlsplit(self.path)
        chemin = url.path.rstrip("/")
        self.q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        p = chemin.split("/")
        try:
            if methode in ("GET", "HEAD") and chemin.lstrip("/") in FICHIERS_WEB:
                return self.page_web(chemin.lstrip("/"))
            if not chemin.startswith("/api/v1"):
                return self.erreur(404, "Adresse inconnue.")
            self._cors = not self.meme_origine() and bool(self.appli.r("web", True))
            route = "/".join(p[3:])
            if methode == "GET" and route == "info":
                return self.info()
            if methode == "POST" and route == "inscription":
                return self.inscription()
            if methode == "POST" and route == "connexion":
                return self.connexion()
            if methode == "POST" and route == "connexion/code":
                return self.code_connexion()
            if methode == "POST" and route == "mot_de_passe_oublie":
                return self.mot_de_passe_oublie()
            if methode == "POST" and route == "mot_de_passe_oublie/valider":
                return self.mot_de_passe_oublie_valider()
            compte, session = self.compte_connecte()
            if compte is None:
                return
            if route == "deconnexion" and methode == "POST":
                self.appli.comptes.revoquer_session(session["id"])
                return self.json({"ok": True}, entetes=self.entete_cookie("", 0) if self.cookie_web() else None)
            if route == "compte":
                if methode == "GET":
                    return self.json(self._profil(compte, session))
                if methode == "PATCH":
                    return self.modifier_profil(compte, session)
                if methode == "DELETE":
                    return self.supprimer_compte(compte)
            if route == "compte/mot_de_passe" and methode == "POST":
                return self.changer_mdp(compte, session)
            if route == "compte/sessions/revoquer" and methode == "POST":
                d = self.corps()
                if d.get("id") == "autres":
                    self.appli.comptes.revoquer_sessions(compte["id"], sauf=session["id"])
                else:
                    self.appli.comptes.revoquer_session(int(d.get("id", 0)), compte["id"])
                return self.json(self._profil(compte, session))
            if route.startswith("compte/securite") or route.startswith("compte/totp") or \
                    route.startswith("compte/cles") or route in ("compte/double_mail", "compte/codes_secours"):
                return self.securite(compte, session, route, methode)
            if p[3:4] == ["admin"]:
                return self.admin(compte, p[4:], methode)
            if route == "compte/export" and methode == "GET":
                return self.exporter(compte)
            if route == "cameras" and methode == "GET":
                return self.cameras(compte)
            if len(p) == 6 and p[3] == "cameras" and methode == "GET":
                nom = nom_depuis_id(p[4])
                if nom is None or nom not in self.appli.cameras_autorisees(compte):
                    return self.erreur(404, "Caméra introuvable ou non autorisée.")
                if p[5] == "image":
                    return self.image(nom)
                if p[5] == "flux":
                    return self.flux(compte, nom)
            if route == "journal" and methode == "GET":
                return self.journal(compte)
            if len(p) == 6 and p[3] == "journal" and p[5] == "photo" and methode == "GET":
                return self.photo(compte, p[4])
            if route == "alertes/attente" and methode == "GET":
                return self.attente(compte)
            if route == "pilotage":
                if methode == "GET":
                    return self.pilotage(compte)
                if methode == "POST":
                    return self.piloter(compte)
            if len(p) >= 6 and p[3] == "plugins" and methode in ("GET", "POST"):
                return self.plugin(compte, p[4], "/".join(p[5:]), methode)
            return self.erreur(404, "Adresse inconnue.")
        except ErreurServeur as e:
            self.erreur(400, str(e))
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, TimeoutError):
            self.close_connection = True
        except (ValueError, TypeError, KeyError):
            self.erreur(400, "Requête invalide.")

    # --- routes publiques ---------------------------------------------------------------------
    def info(self):
        a = self.appli
        self.json({"application": "Flux", "nom": a.nom, "api": VERSION_API, "version_flux": a.version_flux,
                   "fonctions": ["pilotage", "pilotage_cameras", "niveau", "delais", "relais", "web",
                                "multi_serveurs", "plugins", "provisoire", "deux_facteurs", "mot_de_passe_oublie",
                                "admin"],
                   "mot_de_passe_oublie": a.mail_dispo(),
                   "plugins": a.plugins.mobiles() if a.plugins is not None else [],
                   "inscription": bool(a.r("inscription", True)),
                   "validation_manuelle": bool(a.r("validation_manuelle", True)), "cgu_version": VERSION_CGU,
                   "responsable": (a.r("responsable", "") or "").strip(), "contact": (a.r("contact", "") or "").strip(),
                   "conservation_journal": int(a.r("conservation_journal", 7)),
                   # relais choisi à la main (vide = celui du site) : l'appli le retient pour l'accès hors WiFi
                   "relais": texte_adresse(a.relais.adresse_annoncee()) if a.r("relais", True) else "",
                   "relais_actif": bool(a.r("relais", True)), "web": bool(a.r("web", True))})

    def inscription(self):
        a = self.appli
        if not a.r("inscription", True):
            return self.erreur(403, "Les inscriptions sont fermées sur ce serveur. Demandez un compte à votre "
                                    "responsable.")
        attente = a.bloque("insc:" + self.ip)
        if attente:
            return self.erreur(429, f"Trop de tentatives. Réessayez dans {-(-attente // 60)} min.")
        d = self.corps()
        mail, mdp = str(d.get("mail", "")).strip(), str(d.get("mot_de_passe", ""))
        nom, prenom = str(d.get("nom", "")).strip(), str(d.get("prenom", "")).strip()
        if not RE_MAIL.match(mail):
            return self.erreur(400, "Adresse mail invalide.")
        if not nom or not prenom:
            return self.erreur(400, "Indiquez votre nom et votre prénom.")
        probleme = mot_de_passe_valide(mdp)
        if probleme:
            return self.erreur(400, probleme)
        if d.get("cgu_version") != VERSION_CGU:
            return self.erreur(400, "Vous devez accepter les conditions d'utilisation en vigueur.",
                               cgu_version=VERSION_CGU)
        a.echec("insc:" + self.ip)  # compte aussi les inscriptions réussies : 5 par quart d'heure et par adresse
        societe = str(d.get("societe", "")).strip()
        statut, eid = "attente", None
        if not a.r("validation_manuelle", True):
            e = next((x for x in a.comptes.entreprises() if x["nom"].lower() == societe.lower()), None) \
                if societe else None
            if e:
                statut, eid = "actif", e["id"]
        a.comptes.creer_compte(mail, mdp, nom, prenom, societe, statut, eid, str(d.get("appareil", "")),
                               str(d.get("version_app", "")), VERSION_CGU)
        if statut == "attente":
            a.rappel(f"Nouveau compte à valider — {prenom} {nom} ({mail}"
                     f"{', ' + societe if societe else ''}).", "alerte_compte")
        else:
            a.rappel(f"Nouveau compte {prenom} {nom} ({mail}) ajouté à « {societe} ».", "info")
        self.json({"ok": True, "statut": statut,
                   "message": "Compte créé." if statut == "actif" else
                   "Compte créé. Il sera utilisable dès que votre responsable l'aura validé sur le PC Flux."}, 201)

    # --- connexion (API 4 : mot de passe provisoire, double authentification) -------------------------------
    def _methodes_2fa(self, c):
        m = []
        if c.get("totp"):
            m.append("totp")
        if self.appli.comptes.cles_appareils(c["id"]):
            m.append("cle")
        if c.get("double_mail") and self.appli.mail_dispo():
            m.append("mail")
        if m and c.get("secours"):
            m.append("secours")
        return m

    def _preuve_2fa(self, c, preuve, mail):
        """Vérifie la deuxième preuve d'identité. Renvoie un message d'erreur, ou None si elle est valable."""
        a = self.appli
        methode = str(preuve.get("methode", ""))
        code = str(preuve.get("code", ""))
        if methode == "totp" and c.get("totp"):
            secret = a.coffre.dechiffrer(c["totp"], f"totp:{c['id']}")
            pas = sc.verifier_totp(secret, code, c.get("totp_pas") or 0) if secret else 0
            if pas:
                a.comptes.modifier_compte(c["id"], totp_pas=pas)
                return None
            return "Code de l'appli d'authentification incorrect (vérifiez l'heure du téléphone)."
        if methode == "secours" and c.get("secours"):
            restants = json.loads(c["secours"])
            e = a.coffre.empreinte(code)
            trouve = next((x for x in restants if hmac.compare_digest(x, e)), None)
            if trouve:
                restants.remove(trouve)
                a.comptes.modifier_compte(c["id"], secours=json.dumps(restants))
                a.rappel(f"{c['prenom']} {c['nom']} s'est connecté avec un code de secours "
                         f"(il en reste {len(restants)}).", "info")
                return None
            return "Code de secours incorrect ou déjà utilisé."
        if methode == "mail" and c.get("double_mail"):
            if a.comptes.verifier_code(c["id"], "connexion", a.coffre.empreinte(code)):
                return None
            return "Code reçu par e-mail incorrect ou expiré."
        if methode == "cle":
            cles = {k["id"]: k for k in a.comptes.cles_appareils(c["id"])}
            k = cles.get(int(preuve.get("cle_id") or 0))
            defi = str(preuve.get("defi", ""))
            if k and a.defis.consommer(defi, c["id"], "cle") and sc.verifier_signature(
                    k["cle"], f"fluxlite-connexion:{defi}:{mail}".encode(), str(preuve.get("signature", ""))):
                a.comptes.cle_utilisee(k["id"])
                return None
            return "La clé de ce téléphone n'a pas été reconnue. Réessayez ou utilisez un autre moyen."
        return "Moyen de vérification inconnu."

    def connexion(self):
        a = self.appli
        d = self.corps()
        mail, mdp = str(d.get("mail", "")).strip().lower(), str(d.get("mot_de_passe", ""))
        capacites = set(d.get("capacites") or []) if isinstance(d.get("capacites"), list) else set()
        attente = a.bloque("ip:" + self.ip, "mail:" + mail)
        if attente:
            return self.erreur(429, f"Trop d'essais ratés. Réessayez dans {-(-attente // 60)} min.")
        c = a.comptes.compte_par_mail(mail) if mail else None
        if not verifier_mot_de_passe(mdp, c["hash"] if c else _HACHE_LEURRE) or not c:
            a.echec("ip:" + self.ip, "mail:" + mail)
            return self.erreur(401, "Adresse mail ou mot de passe incorrect.")
        if c["statut"] == "attente":
            a.reussite("ip:" + self.ip, "mail:" + mail)
            return self.erreur(403, "Votre compte attend la validation de votre responsable.", statut="attente")
        if c["statut"] == "suspendu":
            a.reussite("ip:" + self.ip, "mail:" + mail)
            return self.erreur(403, "Ce compte est suspendu. Contactez votre responsable.", statut="suspendu")
        web = d.get("web") is True
        if web and not a.r("web", True):
            return self.erreur(403, "L'interface web est désactivée sur ce PC.")

        # 1. Mot de passe provisoire : limité dans le temps, remplacé dès la première connexion
        provisoire = c["hash"].startswith(sc.PREFIXE_PROVISOIRE)
        if provisoire and c.get("provisoire_expire") and c["provisoire_expire"] < time.time():
            return self.erreur(403, "Ce mot de passe provisoire a expiré. Demandez-en un nouveau à votre responsable "
                                    "ou utilisez « Mot de passe oublié ».", statut="provisoire_expire")
        nouveau = str(d.get("nouveau_mot_de_passe", ""))
        if provisoire and "provisoire" in capacites and not nouveau:
            return self.json({"etape": "nouveau_mot_de_passe", "expire_le": c.get("provisoire_expire"),
                              "message": "Mot de passe provisoire accepté : choisissez votre mot de passe personnel."})

        # 2. Double authentification
        methodes = self._methodes_2fa(c)
        preuve = d.get("deux_facteurs") if isinstance(d.get("deux_facteurs"), dict) else None
        if methodes and not preuve:
            if "deux_facteurs" not in capacites:
                return self.erreur(403, "Ce compte est protégé par la double authentification : mettez à jour "
                                        "FluxLite ou Flux Remote pour vous connecter.", statut="mise_a_jour")
            rep = {"etape": "deux_facteurs", "methodes": methodes}
            if "cle" in methodes:
                rep["defi"] = a.defis.creer(c["id"], "cle")
                rep["cles"] = [{"id": k["id"], "nom": k["nom"], "empreinte": k["empreinte"]}
                               for k in a.comptes.cles_appareils(c["id"])]
            if "mail" in methodes:
                rep["mail_masque"] = masquer_mail(c["mail"])
            return self.json(rep)
        if methodes:
            probleme = self._preuve_2fa(c, preuve, mail)
            if probleme:
                a.echec("ip:" + self.ip, "mail:" + mail)
                return self.erreur(401, probleme, statut="deux_facteurs")

        # 3. Nouveau mot de passe (après la double authentification : un mot de passe volé ne suffit pas)
        if provisoire and nouveau:
            probleme = mot_de_passe_valide(nouveau)
            if probleme:
                return self.erreur(400, probleme, statut="nouveau_mot_de_passe")
            if verifier_mot_de_passe(nouveau, c["hash"]):
                return self.erreur(400, "Choisissez un mot de passe différent du mot de passe provisoire.",
                                   statut="nouveau_mot_de_passe")
            a.comptes.changer_mot_de_passe(c["id"], nouveau)
            a.comptes.revoquer_sessions(c["id"])
            a.rappel(f"{c['prenom']} {c['nom']} a remplacé son mot de passe provisoire.", "info")

        a.reussite("ip:" + self.ip, "mail:" + mail)
        appareil = str(d.get("appareil", ""))[:120]
        # « Se souvenir de moi » décoché : session courte (12 h) au lieu de la durée réglée dans Flux
        rester = d.get("rester_connecte", True) is not False
        jours = int(a.r("duree_session", 30)) if rester else 0.5
        jeton = a.comptes.ouvrir_session(c["id"], jours, appareil, self.ip)
        a.comptes.modifier_compte(c["id"], derniere_connexion=time.time(), derniere_ip=self.ip, appareil=appareil,
                                  version_app=str(d.get("version_app", ""))[:40])
        s = a.comptes.session(jeton)
        profil = self._profil(a.comptes.compte(c["id"]), s)
        if web:  # le navigateur garde le jeton dans un cookie HttpOnly, jamais visible par le code de la page
            return self.json({"compte": profil}, entetes=self.entete_cookie(jeton, int(jours * 86400)))
        self.json({"jeton": jeton, "compte": profil})

    def code_connexion(self):
        """Envoie le code de double authentification par e-mail (après vérification du mot de passe)."""
        a = self.appli
        d = self.corps()
        mail, mdp = str(d.get("mail", "")).strip().lower(), str(d.get("mot_de_passe", ""))
        attente = a.bloque("ip:" + self.ip, "mail:" + mail)
        if attente:
            return self.erreur(429, f"Trop d'essais ratés. Réessayez dans {-(-attente // 60)} min.")
        c = a.comptes.compte_par_mail(mail) if mail else None
        if not verifier_mot_de_passe(mdp, c["hash"] if c else _HACHE_LEURRE) or not c:
            a.echec("ip:" + self.ip, "mail:" + mail)
            return self.erreur(401, "Adresse mail ou mot de passe incorrect.")
        if not c.get("double_mail") or not a.mail_dispo():
            return self.erreur(400, "Le code par e-mail n'est pas activé pour ce compte.")
        return self._envoyer_code(c, "connexion", "Code de connexion FluxLite",
                                  "Votre code de connexion à {nom} : {code}\n\nIl est valable 10 minutes. "
                                  "Si vous n'avez pas essayé de vous connecter, changez votre mot de passe.", 600)

    def _envoyer_code(self, c, nature, sujet, modele, duree):
        a = self.appli
        dernier = a.comptes.dernier_code(c["id"], nature)
        if dernier and time.time() - dernier["cree_le"] < 60:
            return self.json({"ok": True, "mail_masque": masquer_mail(c["mail"]),
                              "message": "Un code vient d'être envoyé : patientez une minute avant d'en redemander."})
        code = sc.code_mail()
        a.comptes.enregistrer_code(c["id"], nature, a.coffre.empreinte(code), duree)
        try:
            a.envoyer_mail(c["mail"], sujet, modele.format(nom=a.nom, code=code))
        except Exception:  # noqa: BLE001
            return self.erreur(503, "Envoi du mail impossible pour le moment. Réessayez plus tard.")
        return self.json({"ok": True, "mail_masque": masquer_mail(c["mail"]),
                          "message": f"Code envoyé à {masquer_mail(c['mail'])}."})

    # --- mot de passe oublié ---------------------------------------------------------------------
    def mot_de_passe_oublie(self):
        """Toujours la même réponse (on ne révèle pas si l'adresse a un compte)."""
        a = self.appli
        d = self.corps()
        mail = str(d.get("mail", "")).strip().lower()
        attente = a.bloque("oubli:" + self.ip)
        if attente:
            return self.erreur(429, f"Trop de demandes. Réessayez dans {-(-attente // 60)} min.")
        a.echec("oubli:" + self.ip)   # 5 demandes par quart d'heure et par adresse IP
        if not a.mail_dispo():
            return self.json({"ok": True, "envoi": False,
                              "message": "Ce PC Flux ne peut pas envoyer d'e-mail. Demandez un mot de passe "
                                         "provisoire à votre responsable (page FluxLite de Flux)."})
        c = a.comptes.compte_par_mail(mail) if RE_MAIL.match(mail) else None
        if c and c["statut"] == "actif":
            dernier = a.comptes.dernier_code(c["id"], "oubli")
            if not dernier or time.time() - dernier["cree_le"] >= 60:
                code = sc.code_mail()
                a.comptes.enregistrer_code(c["id"], "oubli", a.coffre.empreinte(code), 900)
                try:
                    a.envoyer_mail(c["mail"], "Nouveau mot de passe FluxLite",
                                   f"Votre code pour choisir un nouveau mot de passe sur {a.nom} : {code}\n\n"
                                   "Il est valable 15 minutes. Si vous n'avez rien demandé, ignorez ce message : "
                                   "votre mot de passe actuel reste valable.")
                except Exception:  # noqa: BLE001
                    pass
                a.rappel(f"{c['prenom']} {c['nom']} a demandé un nouveau mot de passe (code envoyé par e-mail).",
                         "info")
        return self.json({"ok": True, "envoi": True,
                          "message": "Si cette adresse a un compte actif, un code vient d'y être envoyé "
                                     "(valable 15 minutes)."})

    def mot_de_passe_oublie_valider(self):
        a = self.appli
        d = self.corps()
        mail = str(d.get("mail", "")).strip().lower()
        attente = a.bloque("ip:" + self.ip, "mail:" + mail)
        if attente:
            return self.erreur(429, f"Trop d'essais ratés. Réessayez dans {-(-attente // 60)} min.")
        c = a.comptes.compte_par_mail(mail) if mail else None
        if not c or c["statut"] != "actif" or not a.comptes.verifier_code(c["id"], "oubli",
                                                                          a.coffre.empreinte(str(d.get("code", "")))):
            a.echec("ip:" + self.ip, "mail:" + mail)
            return self.erreur(400, "Code incorrect ou expiré.")
        nouveau = str(d.get("nouveau", ""))
        probleme = mot_de_passe_valide(nouveau)
        if probleme:
            return self.erreur(400, probleme)
        a.comptes.changer_mot_de_passe(c["id"], nouveau)
        a.comptes.revoquer_sessions(c["id"])
        a.reussite("ip:" + self.ip, "mail:" + mail)
        a.rappel(f"{c['prenom']} {c['nom']} a choisi un nouveau mot de passe (mot de passe oublié).", "info")
        self.json({"ok": True, "message": "Mot de passe changé : connectez-vous avec le nouveau. "
                                          "Vos appareils ont été déconnectés."})

    # --- compte ------------------------------------------------------------------------------
    def _profil(self, c, session):
        a = self.appli
        e = a.comptes.entreprise(c["entreprise_id"]) if c.get("entreprise_id") else None
        sessions = [{**s, "courante": s["id"] == session["id"]} for s in a.comptes.sessions(c["id"])]
        admin = c.get("role") == "admin"
        methodes = [m for m in self._methodes_2fa(c) if m != "secours"]
        return {"id": c["id"], "mail": c["mail"], "nom": c["nom"], "prenom": c["prenom"], "societe": c["societe"],
                "entreprise": e["nom"] if e else None, "statut": c["statut"], "cree_le": c["cree_le"],
                "derniere_connexion": c["derniere_connexion"], "cgu_version": c["cgu_version"],
                "cgu_a_jour": c["cgu_version"] == VERSION_CGU, "sessions": sessions, "serveur": a.nom,
                "pilotage": bool(c.get("pilotage")), "role": c.get("role") or "utilisateur", "admin": admin,
                # Ancienne appli connectée avec un mot de passe provisoire : à remplacer dans Compte
                "changer_mot_de_passe": c["hash"].startswith(sc.PREFIXE_PROVISOIRE),
                "provisoire_expire": c.get("provisoire_expire") if c["hash"].startswith(sc.PREFIXE_PROVISOIRE) else None,
                "deux_facteurs": methodes,
                "deux_facteurs_requis": self._deux_facteurs_requis(c) and not methodes,
                "demandes_en_attente": len([x for x in a.comptes.comptes() if x["statut"] == "attente"])
                if admin else 0}

    def _deux_facteurs_requis(self, c):
        politique = self.appli.r("double_auth", "facultative")
        return politique == "tous" or (politique == "admins" and c.get("role") == "admin")

    # --- sécurité du compte : double authentification ---------------------------------------------------
    def _mot_de_passe_confirme(self, c, d):
        """Les réglages de sécurité demandent le mot de passe actuel (téléphone prêté, session volée…)."""
        a = self.appli
        if a.bloque("mail:" + c["mail"].lower()):
            self.erreur(429, "Trop d'essais ratés. Réessayez plus tard.")
            return False
        complet = a.comptes.compte_par_mail(c["mail"])
        if not verifier_mot_de_passe(str(d.get("mot_de_passe", "")), complet["hash"]):
            a.echec("mail:" + c["mail"].lower())
            self.erreur(403, "Mot de passe incorrect.")
            return False
        return True

    def _etat_securite(self, c):
        a = self.appli
        c = a.comptes.compte(c["id"])
        secours = json.loads(c["secours"]) if c.get("secours") else []
        return {"totp": bool(c.get("totp")), "mail": bool(c.get("double_mail")),
                "mail_possible": a.mail_dispo(), "mail_masque": masquer_mail(c["mail"]),
                "cles": [{"id": k["id"], "nom": k["nom"], "empreinte": k["empreinte"], "cree_le": k["cree_le"],
                          "dernier_usage": k["dernier_usage"]} for k in a.comptes.cles_appareils(c["id"])],
                "codes_secours": len(secours), "requis": self._deux_facteurs_requis(c),
                "politique": a.r("double_auth", "facultative")}

    def _nouveaux_codes_secours(self, c):
        codes = sc.codes_secours()
        self.appli.comptes.modifier_compte(c["id"], secours=json.dumps([self.appli.coffre.empreinte(x)
                                                                        for x in codes]))
        return codes

    def securite(self, c, s, route, methode):
        a = self.appli
        if route == "compte/securite" and methode == "GET":
            return self.json(self._etat_securite(c))
        if methode != "POST":
            return self.erreur(404, "Adresse inconnue.")
        d = self.corps()
        if route == "compte/totp/preparer":
            secret = sc.secret_totp()
            a.totp_en_attente[c["id"]] = (secret, time.time() + 600)
            lien = sc.lien_totp(secret, c["mail"], f"FluxLite {a.nom}")
            return self.json({"secret": secret, "secret_groupe": " ".join(secret[i:i + 4] for i in range(0, 32, 4)),
                              "lien": lien, "qr_svg": sc.qr_svg(lien)})
        if not self._mot_de_passe_confirme(c, d):
            return
        codes = None
        if route == "compte/totp/activer":
            secret, fin = a.totp_en_attente.get(c["id"], (None, 0))
            if not secret or fin < time.time():
                return self.erreur(400, "Recommencez l'activation (le secret a expiré).")
            pas = sc.verifier_totp(secret, d.get("code"))
            if not pas:
                return self.erreur(400, "Code incorrect : vérifiez l'heure du téléphone et réessayez.")
            a.totp_en_attente.pop(c["id"], None)
            a.comptes.modifier_compte(c["id"], totp=a.coffre.chiffrer(secret, f"totp:{c['id']}"), totp_pas=pas)
            message = "Appli d'authentification activée."
        elif route == "compte/totp/desactiver":
            a.comptes.modifier_compte(c["id"], totp=None, totp_pas=0)
            message = "Appli d'authentification retirée."
        elif route == "compte/cles":
            empreinte = sc.cle_publique_valide(str(d.get("cle_publique", "")))
            if not empreinte:
                return self.erreur(400, "Clé de téléphone invalide.")
            if len(a.comptes.cles_appareils(c["id"])) >= 5:
                return self.erreur(400, "5 téléphones au maximum : retirez-en un d'abord.")
            nom = str(d.get("nom", "")).strip() or "Téléphone"
            a.comptes.ajouter_cle(c["id"], nom, str(d["cle_publique"]), empreinte)
            message = f"Clé de « {nom[:60]} » enregistrée : ce téléphone confirmera vos connexions."
        elif route == "compte/cles/supprimer":
            if not a.comptes.supprimer_cle(c["id"], int(d.get("id", 0))):
                return self.erreur(404, "Clé introuvable.")
            message = "Clé retirée."
        elif route == "compte/double_mail":
            actif = bool(d.get("actif"))
            if actif and not a.mail_dispo():
                return self.erreur(400, "Ce PC Flux ne peut pas envoyer d'e-mail (réglages des mails de Flux).")
            a.comptes.modifier_compte(c["id"], double_mail=int(actif))
            message = "Code par e-mail activé." if actif else "Code par e-mail désactivé."
        elif route == "compte/codes_secours":
            codes = self._nouveaux_codes_secours(c)
            message = "Nouveaux codes de secours : les anciens ne marchent plus."
        else:
            return self.erreur(404, "Adresse inconnue.")
        etat = self._etat_securite(c)
        # Premier moyen activé : codes de secours fournis d'office (téléphone perdu)
        if codes is None and (etat["totp"] or etat["cles"] or etat["mail"]) and not etat["codes_secours"]:
            codes = self._nouveaux_codes_secours(c)
            etat = self._etat_securite(c)
        if not (etat["totp"] or etat["cles"] or etat["mail"]):
            a.comptes.modifier_compte(c["id"], secours=None)
            etat = self._etat_securite(c)
        a.rappel(f"{c['prenom']} {c['nom']} : {message[0].lower() + message[1:]}", "info")
        self.json({**etat, "message": message, **({"codes_secours_nouveaux": codes} if codes else {})})

    # --- administrateurs de ce PC Flux (depuis FluxLite) ---------------------------------------------------
    def _compte_admin(self, x):
        return {"id": x["id"], "mail": x["mail"], "nom": x["nom"], "prenom": x["prenom"], "societe": x["societe"],
                "entreprise_id": x["entreprise_id"], "entreprise": x.get("entreprise"), "statut": x["statut"],
                "role": x.get("role") or "utilisateur", "pilotage": bool(x.get("pilotage")),
                "cree_le": x["cree_le"], "derniere_connexion": x["derniere_connexion"], "appareil": x["appareil"],
                "sessions": x.get("sessions", 0),
                "provisoire_expire": x.get("provisoire_expire"),
                "deux_facteurs": bool(x.get("totp") or x.get("cles") or x.get("double_mail"))}

    def admin(self, c, chemin, methode):
        """/api/v1/admin… : réservé aux comptes « Administrateur » de ce PC Flux. Chaque action est notée dans
        Flux. Le propriétaire du PC garde la main : il nomme et retire les administrateurs dans Flux."""
        a = self.appli
        if c.get("role") != "admin":
            return self.erreur(403, "Réservé aux administrateurs de ce PC Flux.")
        if self._deux_facteurs_requis(c) and not self._methodes_2fa(c):
            return self.erreur(403, "Activez d'abord la double authentification (Compte › Sécurité).",
                               statut="deux_facteurs_requis")
        if methode == "GET" and not chemin:
            comptes = [self._compte_admin(x) for x in a.comptes.comptes()]
            return self.json({"serveur": a.nom, "comptes": comptes,
                              "entreprises": [{"id": e["id"], "nom": e["nom"]} for e in a.comptes.entreprises()],
                              "attente": len([x for x in comptes if x["statut"] == "attente"]),
                              "provisoire_heures": int(a.r("provisoire_heures", 72))})
        if methode != "POST" or len(chemin) != 2 or chemin[0] != "comptes":
            return self.erreur(404, "Adresse inconnue.")
        try:
            cid = int(chemin[1])
        except ValueError:
            return self.erreur(404, "Compte introuvable.")
        x = a.comptes.compte(cid)
        if not x:
            return self.erreur(404, "Compte introuvable.")
        d = self.corps()
        action = str(d.get("action", ""))
        qui = f"{c['prenom']} {c['nom']} (administrateur, FluxLite)"
        cible = f"{x['prenom']} {x['nom']} ({x['mail']})"
        if cid == c["id"] and action in ("suspendre", "supprimer", "reinitialiser_2fa", "modifier"):
            return self.erreur(400, "Vous ne pouvez pas faire cela sur votre propre compte.")
        if x.get("role") == "admin" and cid != c["id"] and action in ("suspendre", "supprimer", "reinitialiser",
                                                                         "reinitialiser_2fa"):
            return self.erreur(403, "Un autre administrateur ne peut être modifié que dans Flux, sur le PC.")
        rep = {}
        if action == "valider":
            champs = {"statut": "actif"}
            if "entreprise_id" in d:
                champs["entreprise_id"] = int(d["entreprise_id"]) if d["entreprise_id"] else None
            a.comptes.modifier_compte(cid, **champs)
            texte = f"{qui} a validé le compte de {cible}."
        elif action == "refuser":
            if x["statut"] != "attente":
                return self.erreur(400, "Ce compte n'est pas en attente.")
            a.comptes.supprimer_compte(cid)
            texte = f"{qui} a refusé la demande de {cible}."
        elif action in ("suspendre", "reactiver"):
            a.comptes.modifier_compte(cid, statut="suspendu" if action == "suspendre" else "actif")
            texte = f"{qui} a {'suspendu' if action == 'suspendre' else 'réactivé'} le compte de {cible}."
        elif action == "modifier":
            champs = {}
            if "entreprise_id" in d:
                champs["entreprise_id"] = int(d["entreprise_id"]) if d["entreprise_id"] else None
            if "pilotage" in d:
                champs["pilotage"] = int(bool(d["pilotage"]))
            a.comptes.modifier_compte(cid, **champs)
            texte = f"{qui} a modifié les droits de {cible}."
        elif action == "reinitialiser":
            heures = int(a.r("provisoire_heures", 72))
            mdp = sc.mot_de_passe_provisoire()
            a.comptes.changer_mot_de_passe(cid, mdp, provisoire_heures=heures)
            a.comptes.revoquer_sessions(cid)
            rep = {"mot_de_passe_provisoire": mdp, "expire_le": time.time() + heures * 3600}
            texte = f"{qui} a créé un mot de passe provisoire pour {cible}."
        elif action == "deconnecter":
            a.comptes.revoquer_sessions(cid)
            texte = f"{qui} a déconnecté tous les appareils de {cible}."
        elif action == "reinitialiser_2fa":
            a.comptes.retirer_deux_facteurs(cid)
            a.comptes.revoquer_sessions(cid)
            texte = f"{qui} a retiré la double authentification de {cible}."
        elif action == "supprimer":
            a.comptes.supprimer_compte(cid)
            texte = f"{qui} a supprimé le compte de {cible}."
        else:
            return self.erreur(400, "Action inconnue.")
        a.rappel(texte, "alerte_compte" if action in ("supprimer", "reinitialiser_2fa") else "info")
        x = a.comptes.compte(cid)
        liste = {y["id"]: y for y in a.comptes.comptes()}
        self.json({"ok": True, "message": "C'est fait.",
                   "compte": self._compte_admin(liste[cid]) if cid in liste else None, **rep})

    def modifier_profil(self, c, s):
        d = self.corps()
        champs = {}
        for k in ("nom", "prenom"):
            if k in d:
                v = str(d[k]).strip()
                if not v:
                    return self.erreur(400, "Le nom et le prénom ne peuvent pas être vides.")
                champs[k] = v[:60]
        if d.get("cgu_version") == VERSION_CGU:
            champs.update(cgu_version=VERSION_CGU, cgu_le=time.time())
        self.appli.comptes.modifier_compte(c["id"], **champs)
        self.json(self._profil(self.appli.comptes.compte(c["id"]), s))

    def changer_mdp(self, c, s):
        d = self.corps()
        a = self.appli
        if a.bloque("mail:" + c["mail"].lower()):
            return self.erreur(429, "Trop d'essais ratés. Réessayez plus tard.")
        complet = a.comptes.compte_par_mail(c["mail"])
        if not verifier_mot_de_passe(str(d.get("ancien", "")), complet["hash"]):
            a.echec("mail:" + c["mail"].lower())
            return self.erreur(403, "Mot de passe actuel incorrect.")
        nouveau = str(d.get("nouveau", ""))
        probleme = mot_de_passe_valide(nouveau)
        if probleme:
            return self.erreur(400, probleme)
        a.comptes.changer_mot_de_passe(c["id"], nouveau)
        a.comptes.revoquer_sessions(c["id"], sauf=s["id"])  # les autres appareils doivent se reconnecter
        self.json({"ok": True, "message": "Mot de passe changé. Vos autres appareils ont été déconnectés."})

    def supprimer_compte(self, c):
        d = self.corps()
        complet = self.appli.comptes.compte_par_mail(c["mail"])
        if not verifier_mot_de_passe(str(d.get("mot_de_passe", "")), complet["hash"]):
            self.appli.echec("mail:" + c["mail"].lower())
            return self.erreur(403, "Mot de passe incorrect.")
        self.appli.comptes.supprimer_compte(c["id"])
        self.appli.rappel(f"{c['prenom']} {c['nom']} ({c['mail']}) a supprimé son compte.", "info")
        self.json({"ok": True, "message": "Votre compte et vos données ont été supprimés de ce serveur."})

    def exporter(self, c):
        """Droit d'accès et à la portabilité (RGPD, articles 15 et 20) : tout ce que ce serveur sait du compte."""
        a = self.appli
        complet = dict(a.comptes.compte(c["id"]))
        complet.pop("hash", None)
        donnees = {"export": "FluxLite", "date": time.time(), "serveur": a.nom, "compte": complet,
                   "sessions": a.comptes.sessions(c["id"]),
                   "note": "Le mot de passe n'est jamais stocké : seule son empreinte chiffrée l'est. Les alertes "
                           "des caméras ne sont pas des données de votre compte ; elles sont effacées après "
                           f"{int(a.r('conservation_journal', 7))} jour(s)."}
        self._envoyer(200, json.dumps(donnees, ensure_ascii=False, indent=2).encode("utf-8"),
                      entetes={"Content-Disposition": "attachment; filename=fluxlite-mes-donnees.json"})

    # --- caméras -------------------------------------------------------------------------------
    def cameras(self, c):
        autorisees = set(self.appli.cameras_autorisees(c))
        liste = []
        for cam in self.appli.fournisseur.cameras():
            if cam["nom"] in autorisees:
                res = cam.get("resolution")
                liste.append({"id": id_camera(cam["nom"]), "nom": cam["nom"], "etat": cam.get("etat", "arret"),
                              "personnes": int(cam.get("personnes", 0)), "fps": round(float(cam.get("fps", 0)), 1),
                              "resolution": f"{res[0]}×{res[1]}" if res else None,
                              "detection": bool(cam.get("detection", True))})
        from .horaire import actif_maintenant
        self.json({"cameras": liste, "serveur": self.appli.nom, "entreprise": bool(c.get("entreprise_id")),
                   "detection": bool(self.appli.reglage("detection.actif", True)),
                   "hors_plage": not actif_maintenant(self.appli.reglages),
                   "pilotage": bool(c.get("pilotage"))})

    # --- pilotage à distance ---------------------------------------------------------------------
    def _droit_pilotage(self, c):
        if not c.get("pilotage"):
            self.erreur(403, "Votre compte n'est pas autorisé à piloter Flux. Demandez ce droit à votre responsable.")
            return False
        return True

    def pilotage(self, c):
        if self._droit_pilotage(c):
            self.json(self.appli.pilote.demander("etat", cameras=self.appli.cameras_autorisees(c)))

    def piloter(self, c):
        if not self._droit_pilotage(c):
            return
        d = self.corps()
        cle = str(d.get("cle", ""))
        valeur = valeur_pilotage(cle, d.get("valeur"))
        autorisees = self.appli.cameras_autorisees(c)
        camera = None
        if cle in COMMANDES_CAMERA:
            camera = nom_depuis_id(str(d.get("camera", "")))
            if camera is None or camera not in autorisees:
                return self.erreur(404, "Caméra introuvable ou non autorisée.")
        elif cle not in LIBELLES_PILOTAGE:
            return self.erreur(400, "Ce réglage ne peut pas être piloté à distance.")
        etat = self.appli.pilote.demander("regler", cle=cle, valeur=valeur, camera=camera, cameras=autorisees,
                                          auteur=f"{c['prenom']} {c['nom']}")
        self.json(etat)

    # --- plugins (ex. clavier d'armement) ----------------------------------------------------------
    def plugin(self, c, ident, chemin, methode):
        """/api/v1/plugins/<id>/<chemin> : la demande est traitée par le plugin, dans le fil de l'interface de Flux.
        Réservé aux comptes qui ont le droit de pilotage ; le plugin applique ensuite ses propres règles (codes…)."""
        a = self.appli
        if a.plugins is None:
            return self.erreur(404, "Aucun plugin sur ce PC.")
        if not self._droit_pilotage(c):
            return
        if chemin == "attente" and methode == "GET":
            # Attente longue dans le fil HTTP (sans bloquer l'interface) : réveillée par ctx.signaler() du plugin
            if not any(x["id"] == ident for x in a.plugins.mobiles()):
                return self.erreur(404, "Ce plugin n'est pas installé ou pas activé sur le PC Flux.")
            try:
                version = int(self.q["version"]) if "version" in self.q else None
                delai = float(self.q.get("delai", 40))
            except ValueError:
                return self.erreur(400, "Paramètres invalides.")
            v = a.plugins.attendre_signal(ident, version, delai, lambda: self.server.arret)
            return self.json({"version": v})
        corps = self.corps() if methode == "POST" else {}
        compte = {"id": c["id"], "mail": c.get("mail", ""), "nom": f"{c.get('prenom', '')} {c.get('nom', '')}".strip(),
                  "cameras": list(a.cameras_autorisees(c)), "ip": self.ip}
        code, rep = a.pilote.demander("executer", f=lambda: a.plugins.api_mobile(ident, chemin, methode, corps, compte,
                                                                               dict(self.q)))
        if code >= 400:
            return self.erreur(code, rep.get("erreur", "Erreur du plugin."))
        self.json(rep)

    def _jpeg(self, nom, largeur=None):
        a = self.appli
        largeur = max(240, min(1920, int(largeur or a.r("largeur", 960))))
        return a.images.jpeg(a.fournisseur, nom, largeur, int(a.r("qualite", 70)), bool(a.r("cadres", True)))

    def image(self, nom):
        octets, _ = self._jpeg(nom, self.q.get("largeur"))
        if octets is None:
            return self.erreur(503, "Caméra arrêtée ou image pas encore disponible.")
        self._envoyer(200, octets, "image/jpeg")

    def flux(self, c, nom):
        """Flux vidéo MJPEG (une image JPEG après l'autre) jusqu'à ce que le téléphone coupe."""
        a = self.appli
        limite = int(a.r("flux_par_compte", 6))
        with a._flux_lock:
            if a.flux_ouverts.get(c["id"], 0) >= limite:
                return self.erreur(429, f"Trop de vidéos ouvertes en même temps (maximum {limite}).")
            a.flux_ouverts[c["id"]] = a.flux_ouverts.get(c["id"], 0) + 1
        try:
            fps = max(1.0, min(float(self.q.get("fps", a.r("fps", 8))), float(a.r("fps", 8))))
            self.send_response(200)
            self.entetes_cors()
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=fluxlite")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            dernier, t_verif, jeton = None, time.time(), self.jeton_requete()
            while not self.server.arret:
                debut = time.time()
                if debut - t_verif > 10:  # compte suspendu, session révoquée ou caméra retirée : on coupe
                    t_verif = debut
                    if not a.comptes.session(jeton) or nom not in a.cameras_autorisees(a.comptes.compte(c["id"]) or {}):
                        break
                octets, ident = self._jpeg(nom, self.q.get("largeur"))
                if octets is not None and ident != dernier:
                    dernier = ident
                    personnes = next((x.get("personnes", 0) for x in a.fournisseur.cameras() if x["nom"] == nom), 0)
                    self.wfile.write(b"--fluxlite\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(octets)).encode() + b"\r\nX-Personnes: " + str(personnes).encode()
                                     + b"\r\n\r\n" + octets + b"\r\n")
                    self.wfile.flush()
                time.sleep(max(0.01, 1.0 / fps - (time.time() - debut)))
        finally:
            with a._flux_lock:
                a.flux_ouverts[c["id"]] = max(0, a.flux_ouverts.get(c["id"], 1) - 1)

    # --- journal ---------------------------------------------------------------------------------
    def journal(self, c):
        noms = self.appli.noms_autorises_journal(c)
        camera = nom_depuis_id(self.q["camera"]) if self.q.get("camera") else None
        lignes = self.appli.comptes.journal(noms, self.q.get("avant"), None, self.q.get("limite", 50), camera)
        for l_ in lignes:
            l_["camera_id"] = id_camera(l_["camera"])
            l_["prioritaire"], l_["photo"] = bool(l_["prioritaire"]), bool(l_["photo"])
        self.json({"journal": lignes, "dernier": self.appli.comptes.dernier_journal()})

    def photo(self, c, jid):
        r = self.appli.comptes.photo_journal(int(jid))
        if not r or not r["photo"] or r["camera"] not in self.appli.noms_autorises_journal(c):
            return self.erreur(404, "Photo introuvable.")
        self._envoyer(200, bytes(r["photo"]), "image/jpeg", {"Cache-Control": "private, max-age=86400"})

    def attente(self, c):
        """Attente longue (jusqu'à 50 s) des nouvelles alertes : utilisée par le service de notifications du
        téléphone. Renvoie les événements plus récents que « depuis »."""
        delai = max(0, min(50, int(self.q.get("delai", 40))))
        if "depuis" not in self.q:  # premier appel : on renvoie seulement le point de départ
            return self.json({"evenements": [], "dernier": self.appli.comptes.dernier_journal()})
        depuis = max(0, int(self.q["depuis"]))
        noms = self.appli.noms_autorises_journal(c)
        fin = time.time() + delai
        while True:
            lignes = self.appli.comptes.journal(noms, None, depuis, 50) if noms else []
            if lignes or time.time() >= fin or self.server.arret:
                break
            self.appli.attendre(max(depuis, self.appli._dernier_id), fin - time.time())
            if time.time() >= fin:
                lignes = self.appli.comptes.journal(noms, None, depuis, 50) if noms else []
                break
        for l_ in lignes:
            l_["camera_id"] = id_camera(l_["camera"])
            l_["prioritaire"], l_["photo"] = bool(l_["prioritaire"]), bool(l_["photo"])
        dernier = lignes[-1]["id"] if lignes else depuis
        self.json({"evenements": lignes, "dernier": dernier})
