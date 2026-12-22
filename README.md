# Flux

Surveillance vidéo intelligente pour Windows et Linux : détection des personnes et des véhicules (YOLO26, RT-DETR), reconnaissance des visages, lecture des plaques, zones, alertes par mail et sur téléphone, vidéos des passages, groupes de caméras.

**Site officiel : [daoakashi.github.io](https://daoakashi.github.io/flux-web)** · **Version actuelle : 0.16.0 bêta fermée** · [Notes de version](CHANGELOG.txt)

## Installation

1. Téléchargez la dernière version sur [le site](https://daoakashi.github.io/flux-web/telecharger.html) ou dans [Releases](https://github.com/Daoakashi/Flux/releases) : `Flux-x.y.z-windows.zip` pour Windows, `Flux-x.y.z-linux.zip` pour Linux. Décompressez-la dans un dossier à vous.
2. Lancez l'installateur de votre système :
   - **Windows** : double-clic sur `installer.bat`. Il installe Python, Microsoft Visual C++, PyTorch, les dépendances, Deno, ffmpeg et les modèles, puis crée un raccourci sur le bureau.
   - **Linux** (Linux Mint, Ubuntu, Debian) : ouvrez un terminal dans le dossier et tapez `bash installer.sh`. Il installe les paquets du système et les dépendances, puis crée une icône dans le menu et sur le bureau.
3. Lancez Flux avec le raccourci, ou avec `Flux.bat` (Windows) ou `./Flux.sh` (Linux).

Guides détaillés : [LISEZMOI.txt](LISEZMOI.txt) (Windows) et [LISEZMOI-LINUX.txt](LISEZMOI-LINUX.txt) (Linux).

## Mises à jour

Flux vérifie au démarrage le **serveur Flux** (Cloudflare) et, en secours, ce dépôt GitHub, puis propose les nouvelles versions : Réglages › Mises à jour. Les versions du serveur Flux sont **signées** : Flux vérifie la signature et l'empreinte de chaque archive avant de l'installer. Vos réglages, votre base de données, vos modèles et la clé FluxLite ne sont jamais remplacés. Si une version ajoute des modules Python, Flux les installe lui-même (pas besoin de relancer l'installateur, même en mode kiosque).

**Publier une version** : mettez à jour `version.json`, ajoutez les notes en haut de `CHANGELOG.txt`, puis onglet **Actions › Publier une version de Flux › Run workflow**. La version part sur GitHub et, si les secrets `FLUX_MAJ_CLE` et `PUBLICATION_TOKEN` et la variable `FLUX_NUAGE_URL` sont définis, sur le serveur Flux (créez-les avec Réglages › Développeur › « Secrets du serveur Flux »).

**Accès 4G** : hors WiFi, FluxLite et Flux Remote joignent le PC Flux par le relais du serveur Flux (Cloudflare), sans rien ouvrir sur la box. Le chiffrement reste de bout en bout.

## FluxLite (application Android)

Vos clients voient les caméras et reçoivent les alertes sur leur téléphone. Activez le serveur dans la page **FluxLite**, puis scannez le QR code depuis l'application. Chaque entreprise ne voit que les caméras que vous lui attribuez. Les mêmes comptes ouvrent aussi l'**interface web** : **`https://flux.local`** (ou `https://<adresse du PC>:47810`) dans n'importe quel navigateur du même réseau (adresses affichées dans la page FluxLite ; à la première visite, acceptez le certificat créé par ce PC). Si un autre appareil n'y arrive pas, bouton « Autoriser dans le pare-feu » de la page FluxLite. Nom réglable (et nom de domaine personnel, DuckDNS compris) dans Réglages › Développeur. Connexion chiffrée et liée à la clé de ce PC ; la clé est conservée par les mises à jour (dossier `fluxlite`, à sauvegarder).

## Télésurveillance (centrales tierces)

Onglet **Télésurveillance** : Flux transmet ses alertes en temps réel aux centrales de télésurveillance, dans les protocoles qu'elles utilisent déjà : **SIA DC-09** au format **SIA** ou **Contact ID**, TCP ou UDP, chiffrement AES avec la clé de la centrale, numéro de client, accusé de réception, récepteur de secours et supervision. Les images et vidéos sont déposées sur le serveur de la centrale (FTPS, SFTP, HTTPS, ou FTP/HTTP). Les alarmes non accusées attendent sur le disque et repartent dès que la centrale répond. À demander à la centrale : adresse IP et port du récepteur, protocole, numéro de client, clé AES et accès au serveur de fichiers.

## Configuration conseillée

- **Carte NVIDIA** : tous les niveaux de scan, y compris Précis et Maximum.
- **Sans carte graphique** (mini-PC, portable) : niveaux Rapide et Équilibré, avec le moteur OpenVINO choisi automatiquement.

## Données personnelles

Visages et plaques sont des données personnelles (RGPD). Informez les personnes filmées, limitez la durée de conservation et ne filmez pas au-delà de votre propriété. Flux fonctionne en local : aucune image ne quitte l'ordinateur, sauf les mails, notifications et centrales de télésurveillance que vous configurez.

## Juridique, licence et IA

Flux, FluxLite, Flux Remote, l'interface web et le relais sont des logiciels libres publiés par **DMS Security** sous licence **GNU AGPL-3.0** (`LICENSE`). Tous les textes juridiques sont dans le dossier [`juridique/`](juridique/LISEZMOI.md) :
- mentions légales et conditions de vente ;
- conditions d'utilisation des applications ;
- confidentialité et accord de sous-traitance RGPD ;
- obligations du client (loi caméras), modèles de registre, d'analyse d'impact et d'affiche ;
- règlement européen sur l'IA et licences tierces.

Flux a été conçu et développé avec l'aide d'outils d'intelligence artificielle, sous la direction et la vérification de son auteur ([`juridique/DECLARATION-IA.md`](juridique/DECLARATION-IA.md)). Les analyses d'images tournent sur le PC du client ; aucune image n'est envoyée à un service d'IA.

**Feedback** : bouton « Feedback » dans chaque programme, ou dms.security.list@gmail.com, ou un ticket sur GitHub.

