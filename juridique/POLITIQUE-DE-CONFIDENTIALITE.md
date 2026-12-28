# Politique de confidentialité de DMS Security

*Version 1.1 du 28 décembre 2026.*

Cette politique concerne les données que **DMS Security**, éditeur de Flux, traite lui-même.

Les images des caméras, les vidéos, la base des visages, le journal des alertes et le registre des exports **ne sont pas** traités par DMS Security : ils restent sur le PC Flux de chaque client, qui en est le responsable du traitement. Pour ces données, adressez-vous à l'entreprise qui exploite les caméras. Son nom est affiché dans les applications.

Les **comptes Flux** (FluxLite, page web) sont gérés par DMS Security **pour le compte** de ces clients (sous-traitant, article 28 RGPD) : voir la section dédiée ci-dessous et l'accord de sous-traitance.

## Responsable

DMS Security, [adresse À COMPLÉTER], dms.security.list@gmail.com.

## Données traitées

| Quoi | D'où | Pourquoi | Base légale | Durée |
|---|---|---|---|---|
| Messages de **Feedback** : adresse mail, contenu, version du programme et du système | Bouton Feedback (mail) | Répondre, corriger les problèmes, améliorer les programmes | Intérêt légitime | 3 ans après le dernier échange |
| Tickets **GitHub** | Bouton Feedback (GitHub) | Idem, de façon publique | Intérêt légitime | Tant que le ticket existe ; publié par GitHub selon sa propre politique |
| Clients et prospects : nom, société, coordonnées, factures | Contrats, devis | Exécution du contrat, comptabilité | Contrat, obligation légale | Durée du contrat + 7 ans (obligations comptables belges) |
| **Relais Flux** : adresse IP de connexion, clé publique du PC Flux, nombre de connexions, horaires | Connexions au relais (Cloudflare) | Acheminer les connexions, protéger le service contre les abus | Intérêt légitime, contrat | En mémoire pendant la connexion ; journal technique de 7 jours au plus |
| **Mises à jour et inscription des enregistreurs** : clé publique du PC, nom, version, adresses réseau, nombre de caméras, adresse IP | Serveur Flux (Cloudflare) | Proposer les nouvelles versions signées, activer la bêta, relier un PC à son propriétaire | Contrat, intérêt légitime | Tant que l'enregistreur est inscrit |

## Comptes Flux (pour le compte des clients)

| Quoi | Pourquoi | Durée |
|---|---|---|
| Nom, prénom, mail, empreinte du mot de passe, secret de double authentification chiffré, appareils connectés, enregistreurs et droits | Connexion, partage des accès décidé par le propriétaire de l'enregistreur | Jusqu'à la suppression du compte (bouton dans FluxLite) ; comptes non confirmés : 7 jours |
| Journal de sécurité : connexions, changements de mot de passe ou de droits, adresse IP | Sécurité, preuve en cas d'abus | 1 an |
| Mails envoyés : codes, invitations, alertes (nom de caméra et texte court, jamais d'image) | Fonctionnement du service | Selon le fournisseur de mails |

Stockage : Cloudflare, base des comptes dans l'Union européenne.

Le relais **ne peut pas lire** le contenu qu'il transporte : les images, les mots de passe et les alertes sont chiffrés de bout en bout entre l'application et le PC Flux.

Les programmes n'envoient **aucune** statistique d'utilisation, aucune image et aucune donnée de caméra à DMS Security ni à un service d'intelligence artificielle.

## Destinataires et transferts

- GitHub, Inc. (États-Unis) : hébergement du code, du site et des téléchargements. Transferts encadrés par le cadre de protection des données UE–États-Unis (Data Privacy Framework) auquel GitHub adhère.
- Cloudflare, Inc. : serveur Flux (comptes, base dans l'UE), relais, mises à jour. Accord de traitement de Cloudflare (clauses contractuelles types) et Data Privacy Framework.
- Fournisseur de messagerie (actuellement Google, Gmail) pour le Feedback et les mails du serveur Flux. [À REMPLACER par Google Workspace avec avenant de traitement, ou un prestataire de mails établi dans l'UE.]
- Comptable et autorités, lorsque la loi l'impose.

## Vos droits

Vous pouvez demander l'accès, la rectification, l'effacement, la limitation, la portabilité de vos données, ou vous opposer à leur traitement, en écrivant à dms.security.list@gmail.com. Vous pouvez introduire une plainte auprès de l'Autorité de protection des données : https://www.autoriteprotectiondonnees.be (ou la CNIL en France).
