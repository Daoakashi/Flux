"""
Sécurité des comptes FluxLite (téléphones, interface web, Flux Remote) :

* mots de passe provisoires faciles à recopier (pas de 0/O, 1/I/L), valables un temps limité, à usage unique ;
* double authentification : appli d'authentification (TOTP, RFC 6238), clé du téléphone (ECDSA P-256 gardée dans
  le coffre du téléphone, déverrouillée par empreinte ou visage), code par e-mail, codes de secours ;
* codes envoyés par e-mail (mot de passe oublié, double authentification).

Les secrets TOTP sont chiffrés (AES-256-GCM) avec une clé propre à ce PC (fichier « cle_comptes.bin ») ; codes de
secours et codes e-mail ne sont jamais stockés en clair (empreinte HMAC).
"""
import base64
import hashlib
import hmac
import os
import secrets
import struct
import threading
import time

# Alphabet sans caractères ambigus (ni 0/O, ni 1/I/L, ni U/V)
ALPHABET_PROVISOIRE = "23456789ABCDEFGHJKMNPQRSTWXYZ"
LONGUEUR_PROVISOIRE = 12           # 3 groupes de 4 : ~58 bits, empreinte scrypt et blocage après 5 essais
PREFIXE_PROVISOIRE = "prov$"       # marque l'empreinte d'un mot de passe provisoire (comparaison tolérante)


# --- mots de passe provisoires --------------------------------------------------------------------------------
def mot_de_passe_provisoire():
    """« K7QH-M3PX-W9TD » : lisible au téléphone, sans caractère ambigu."""
    s = "".join(secrets.choice(ALPHABET_PROVISOIRE) for _ in range(LONGUEUR_PROVISOIRE))
    return "-".join(s[i:i + 4] for i in range(0, LONGUEUR_PROVISOIRE, 4))


def normaliser_provisoire(texte):
    """Tolère les fautes de recopie : minuscules, espaces, tirets, O pour 0, I/L pour 1… (le mot de passe provisoire
    ne contient aucun de ces caractères ambigus, donc la tolérance ne réduit pas sa force)."""
    t = (texte or "").upper()
    t = t.replace("O", "0").replace("I", "1").replace("L", "1").replace("U", "V")
    return "".join(c for c in t if c.isalnum())


def ressemble_provisoire(texte):
    n = normaliser_provisoire(texte)
    return len(n) == LONGUEUR_PROVISOIRE


# --- TOTP (Google Authenticator, Microsoft Authenticator, 2FAS, Aegis…) -----------------------------------------
def secret_totp():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret_b32, compteur, chiffres=6):
    cle = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    mac = hmac.new(cle, struct.pack(">Q", compteur), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    v = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** chiffres)
    return str(v).zfill(chiffres)


def code_totp(secret_b32, t=None):
    return _hotp(secret_b32, int((t if t is not None else time.time()) // 30))


def verifier_totp(secret_b32, code, dernier_pas=0, t=None):
    """Renvoie le pas de temps accepté (pour refuser la réutilisation du même code), ou 0. Tolérance ±30 s."""
    code = "".join(c for c in str(code or "") if c.isdigit())
    if len(code) != 6:
        return 0
    pas = int((t if t is not None else time.time()) // 30)
    for p in (pas, pas - 1, pas + 1):
        if p > dernier_pas and hmac.compare_digest(_hotp(secret_b32, p), code):
            return p
    return 0


def lien_totp(secret_b32, compte, emetteur="FluxLite"):
    from urllib.parse import quote
    return (f"otpauth://totp/{quote(emetteur)}:{quote(compte)}?secret={secret_b32}&issuer={quote(emetteur)}"
            "&algorithm=SHA1&digits=6&period=30")


# --- codes de secours et codes e-mail -------------------------------------------------------------------------
def codes_secours(n=10):
    """Codes à usage unique « 7KQ4-M2XP », à garder sur papier si le téléphone est perdu."""
    return ["-".join(("".join(secrets.choice(ALPHABET_PROVISOIRE) for _ in range(8)))[i:i + 4] for i in (0, 4))
            for _ in range(n)]


def code_mail():
    return f"{secrets.randbelow(10 ** 6):06d}"


class Coffre:
    """Clé locale (32 octets) pour chiffrer les secrets TOTP et signer les empreintes des codes."""

    def __init__(self, dossier):
        self.chemin = os.path.join(dossier, "cle_comptes.bin")
        self._cle = None
        self._lock = threading.Lock()

    @property
    def cle(self):
        with self._lock:
            if self._cle is None:
                try:
                    with open(self.chemin, "rb") as f:
                        k = f.read()
                    if len(k) != 32:
                        raise OSError
                except OSError:
                    k = secrets.token_bytes(32)
                    fd = os.open(self.chemin, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(k)
                self._cle = k
            return self._cle

    def chiffrer(self, texte, contexte):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = secrets.token_bytes(12)
        c = AESGCM(self.cle).encrypt(nonce, texte.encode(), contexte.encode())
        return base64.b64encode(nonce + c).decode()

    def dechiffrer(self, donnees, contexte):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            brut = base64.b64decode(donnees)
            return AESGCM(self.cle).decrypt(brut[:12], brut[12:], contexte.encode()).decode()
        except Exception:  # noqa: BLE001
            return None

    def empreinte(self, texte):
        """Empreinte d'un code (secours, e-mail) : HMAC-SHA256 avec la clé locale, comparée en temps constant."""
        return hmac.new(self.cle, normaliser_provisoire(texte).encode(), hashlib.sha256).hexdigest()


# --- clé du téléphone (ECDSA P-256) ---------------------------------------------------------------------------
def cle_publique_valide(spki_b64):
    """Clé publique EC P-256 au format SubjectPublicKeyInfo (base64) -> empreinte courte, ou None."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        brut = base64.b64decode(spki_b64)
        cle = serialization.load_der_public_key(brut)
        if not isinstance(cle, ec.EllipticCurvePublicKey) or cle.curve.name != "secp256r1":
            return None
        return hashlib.sha256(brut).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return None


def verifier_signature(spki_b64, message, signature_b64):
    """Signature ECDSA-SHA256 (DER) faite par la clé du téléphone sur `message` (octets)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        cle = serialization.load_der_public_key(base64.b64decode(spki_b64))
        cle.verify(base64.b64decode(signature_b64), message, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


class Defis:
    """Défis à signer par la clé du téléphone (et étapes de connexion en cours) : à usage unique, 3 minutes."""

    DUREE = 180

    def __init__(self):
        self._d = {}
        self._lock = threading.Lock()

    def creer(self, compte_id, nature="cle"):
        jeton = secrets.token_urlsafe(32)
        with self._lock:
            t = time.time()
            self._d = {k: v for k, v in self._d.items() if v[2] > t}
            self._d[jeton] = (compte_id, nature, t + self.DUREE)
        return jeton

    def consommer(self, jeton, compte_id, nature="cle"):
        with self._lock:
            v = self._d.pop(str(jeton or ""), None)
        return bool(v) and v[0] == compte_id and v[1] == nature and v[2] > time.time()


def qr_svg(texte):
    """QR code en SVG (pour l'interface web), ou "" si le module segno manque."""
    try:
        import io
        import segno
        b = io.BytesIO()
        segno.make(texte, error="m", micro=False).save(b, kind="svg", scale=5, border=2, dark="#000", light="#fff",
                                                       xmldecl=False, svgns=True)
        return b.getvalue().decode()
    except Exception:  # noqa: BLE001
        return ""
