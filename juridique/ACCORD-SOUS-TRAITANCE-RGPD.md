# Accord de sous-traitance (RGPD, article 28)

*Modèle à signer entre le Client et DMS Security lorsque DMS Security intervient sur des données personnelles du Client. Exemples : installation sur place, maintenance à distance, aide à l'export d'images pour la police.*

**Entre** [NOM DU CLIENT], [adresse, n° BCE], ci-après « le Responsable du traitement »,
**et** DMS Security, [adresse, n° BCE], ci-après « le Sous-traitant ».

## 1. Objet

Le Sous-traitant traite des données personnelles pour le compte du Responsable du traitement, uniquement pour exécuter les prestations décrites dans le contrat de vente et de support relatif au système Flux.

## 2. Description du traitement

- **Nature des opérations**
  - Gestion des comptes Flux des utilisateurs désignés par le Responsable (serveur Flux de DMS Security) : création, connexion, double authentification, invitations, droits sur les enregistreurs, envoi des mails (codes, invitations, alertes sans image), journal de sécurité des comptes.
  - Relais chiffré de bout en bout entre les applications et le PC Flux (le Sous-traitant ne peut pas lire les images transportées).
  - Installation et paramétrage de Flux.
  - Diagnostic et maintenance, sur place ou à distance avec l'accord du Responsable à chaque intervention.
  - Aide à l'extraction d'images sur instruction écrite (la fonction « Exporter » de Flux inscrit chaque export au registre du PC).
- **Catégories de personnes** : personnes filmées (clients, visiteurs, personnel), utilisateurs des applications FluxLite, Flux Remote et web.
- **Catégories de données**
  - Images et vidéos.
  - Journal des détections et des alertes.
  - Comptes des utilisateurs (sur le serveur Flux de DMS Security) : nom, prénom, mail, empreinte du mot de passe, secret de double authentification chiffré, appareils, adresses IP et dates de connexion, droits, journal de sécurité (un an).
  - Registre des exports (sur le PC Flux du Responsable) : auteur, date, motif, référence, destinataire, empreinte.
  - Le cas échéant : gabarits de visages (données biométriques) et plaques d'immatriculation, si le Responsable a activé ces fonctions.
- **Durée** : celle du contrat. Les comptes sont effacés à la demande de l'utilisateur (bouton dans FluxLite) ou en fin de contrat. Les interventions sont ponctuelles et le Sous-traitant ne conserve aucune copie d'image après une intervention.
- **Lieu** : les images, vidéos, gabarits et journaux restent sur le PC Flux du Responsable. Les comptes sont stockés chez Cloudflare dans l'Union européenne.

## 2 bis. Sous-traitants ultérieurs autorisés

| Sous-traitant | Rôle | Localisation des données | Garanties |
|---|---|---|---|
| Cloudflare, Inc. et ses filiales | Hébergement du serveur Flux (comptes, base D1), relais chiffré, mises à jour | Base des comptes dans l'UE ; société établie aux États-Unis | Accord de traitement de Cloudflare (clauses contractuelles types), Data Privacy Framework |
| Fournisseur de mails : [À COMPLÉTER — Google Workspace avec son avenant de traitement des données, ou prestataire de mails établi dans l'UE] | Envoi des codes, invitations et alertes (sans image) | [À COMPLÉTER] | [À COMPLÉTER] |

Le Sous-traitant informe le Responsable de tout changement prévu de cette liste au moins 30 jours à l'avance ; le Responsable peut s'y opposer pour un motif lié à la protection des données.

## 3. Obligations du Sous-traitant

Le Sous-traitant s'engage à :
1. traiter les données **uniquement sur instruction documentée** du Responsable, y compris pour un transfert hors de l'Union européenne. Il informe immédiatement le Responsable s'il estime qu'une instruction viole la réglementation ;
2. garantir la **confidentialité** : les personnes qu'il autorise à intervenir sont tenues au secret ;
3. prendre les **mesures de sécurité** de l'article 32 :
   - accès à distance seulement sur demande et pendant la durée de l'intervention ;
   - postes de travail chiffrés, mots de passe forts, double authentification sur ses comptes ;
   - aucune copie des images ni des bases du Client hors de son système, sauf instruction écrite ;
4. ne pas recourir à un **autre sous-traitant** que ceux de la section 2 bis sans autorisation écrite préalable du Responsable, et leur imposer les mêmes obligations (article 28.4). Le relais Flux n'accède pas au contenu des images (chiffrement de bout en bout) ;
5. **aider le Responsable** à répondre aux demandes d'exercice des droits des personnes, et à réaliser son analyse d'impact (AIPD) ;
6. notifier au Responsable toute **violation de données** dont il a connaissance, dans les meilleurs délais et au plus tard **48 heures** après l'avoir découverte, avec les informations utiles ;
7. au terme des prestations, **supprimer** toute donnée éventuellement en sa possession et le confirmer par écrit ;
8. mettre à disposition les informations nécessaires pour démontrer le respect de cet accord, et permettre des audits raisonnables, à la charge du Responsable, moyennant un préavis de 30 jours.

## 4. Obligations du Responsable du traitement

Le Responsable :
- fournit au Sous-traitant des instructions claires ;
- veille à la licéité des traitements : base légale, déclaration des caméras, information des personnes, analyse d'impact pour la biométrie ;
- conserve la maîtrise des accès à son PC Flux.

## 5. Responsabilité

Chaque partie répond des dommages causés par sa propre violation du RGPD (article 82), dans les limites prévues au contrat principal, sauf faute grave ou intentionnelle.

## 6. Droit applicable

Droit belge. Cet accord fait partie intégrante du contrat principal et prend fin avec lui.

Fait à [lieu], le [date], en deux exemplaires.

| Pour le Responsable du traitement | Pour le Sous-traitant (DMS Security) |
|---|---|
| Nom, fonction, signature | Nom, fonction, signature |
