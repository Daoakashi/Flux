"""Envois à refaire : une alerte qui n'a pas pu partir (Internet coupé) est gardée sur le disque et renvoyée au retour
du réseau, avec son heure d'origine. Un fichier par envoi, lisible seulement par ce compte, effacé dès que c'est parti
ou trop ancien.
"""
import base64
import json
import os
import threading
import time
import uuid

from .config import RACINE

DOSSIER = os.path.join(RACINE, "fluxlite", "envois_en_attente")
DUREE = 24 * 3600   # au-delà, l'alerte n'a plus d'intérêt
MAXI = 300          # envois gardés au plus (les plus anciens sont abandonnés)


class ErreurDefinitive(Exception):
    """L'envoi est refusé et le restera (adresse fausse, mot de passe) : inutile de recommencer."""


def _coder(v):
    if isinstance(v, (bytes, bytearray)):
        return {"__octets__": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, dict):
        return {k: _coder(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_coder(x) for x in v]
    return v


def _decoder(v):
    if isinstance(v, dict):
        return base64.b64decode(v["__octets__"]) if "__octets__" in v else {k: _decoder(x) for k, x in v.items()}
    return [_decoder(x) for x in v] if isinstance(v, list) else v


class FileReprise(threading.Thread):
    """`envoyer(voie, donnees)` lève ErreurDefinitive pour abandonner, toute autre exception pour réessayer plus tard."""

    def __init__(self, nom, envoyer, log=None, pause=20.0):
        super().__init__(daemon=True, name=f"flux-reprise-{nom}")
        self.dossier = os.path.join(DOSSIER, nom)
        self.envoyer, self.log, self.pause = envoyer, log, pause
        self._reveil = threading.Event()
        self._verrou = threading.Lock()

    def ajouter(self, voie, donnees, duree=DUREE):
        el = {"voie": voie, "cree": time.time(), "expire": time.time() + duree, "donnees": _coder(donnees)}
        try:
            with self._verrou:
                os.makedirs(self.dossier, exist_ok=True)
                noms = self._noms()
                for ancien in noms[:max(0, len(noms) - MAXI + 1)]:
                    self._effacer(ancien)
                chemin = os.path.join(self.dossier, f"{time.time_ns():020d}-{uuid.uuid4().hex[:6]}.json")
                fd = os.open(chemin + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(el, f, ensure_ascii=False)
                os.replace(chemin + ".tmp", chemin)
        except (OSError, TypeError, ValueError):
            return False
        if not self.is_alive():
            try:
                self.start()
            except RuntimeError:
                pass
        self._reveil.set()
        return True

    def _noms(self):
        try:
            return sorted(n for n in os.listdir(self.dossier) if n.endswith(".json"))
        except OSError:
            return []

    def _effacer(self, nom):
        try:
            os.remove(os.path.join(self.dossier, nom))
        except OSError:
            pass

    def en_attente(self):
        return len(self._noms())

    def passer(self):
        """Un tour : renvoie le nombre d'envois réussis. Une voie qui échoue attend le tour suivant."""
        partis, bloquees = 0, set()
        for nom in self._noms():
            try:
                with open(os.path.join(self.dossier, nom), encoding="utf-8") as f:
                    el = json.load(f)
                voie = el["voie"]
            except (OSError, ValueError, KeyError, TypeError):
                self._effacer(nom)
                continue
            if time.time() > el.get("expire", 0):
                self._effacer(nom)
                continue
            if voie in bloquees:
                continue
            try:
                self.envoyer(voie, _decoder(el["donnees"]))
                partis += 1
                self._effacer(nom)
            except ErreurDefinitive:
                self._effacer(nom)
            except Exception:  # noqa: BLE001
                bloquees.add(voie)
        return partis

    def run(self):
        pause = self.pause
        while True:
            self._reveil.wait(None if not self._noms() else pause)
            self._reveil.clear()
            time.sleep(min(pause, self.pause))
            n = self.passer()
            if n:
                pause = self.pause
                if self.log:
                    self.log(f"Connexion revenue : {n} alerte(s) en attente envoyée(s).", "ok")
            else:
                pause = min(300.0, pause * 1.5)
            if not self._noms():
                pause = self.pause
