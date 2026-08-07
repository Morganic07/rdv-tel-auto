# AVANCEMENT

Architecture et décisions : `PLAN.md`. Conventions et commandes : voir les instructions locales du projet.

Une story se coche uniquement quand son critère d'acceptation est vérifié pour de
vrai — test qui passe, appel qui aboutit, planning constaté. Pas sur lecture du code.

Les lots sont séquentiels et touchent des fichiers disjoints : un lot ne démarre pas
avant que le précédent soit entièrement coché.

---

## Lot 1 — Socle métier

`backend/src/taxi/{config,db,models,adresses,trajets,planning}.py`

- [x] **1.1 Squelette et configuration**
      `uv run pytest` s'exécute sur un test vide ; `ruff` et `mypy` passent ;
      la configuration est lue depuis l'environnement et échoue au démarrage si
      `BACKEND_TOKEN` est absent.
- [x] **1.2 Modèle de données**
      Les tables chauffeur, client, course et journal existent ; SQLite est en mode
      WAL ; un jeu de trois chauffeurs se charge par une commande d'amorçage.
- [x] **1.3 Adresses par la BAN**
      « 12 rue du faubourg saint antoine paris » rend l'adresse normalisée, ses
      coordonnées et un score ; un score sous le seuil est signalé comme douteux ;
      les appels réseau sont simulés dans les tests.
- [x] **1.4 Durées de trajet par OSRM**
      Deux points rendent une durée typée en `timedelta` ; le même couple ne
      déclenche qu'un seul appel réseau grâce au cache ; une panne d'OSRM lève une
      erreur explicite et non un silence.
- [x] **1.5 Règle de conflit** *(le cœur — story la plus importante du projet)*
      Une course occupe son chauffeur de la prise en charge jusqu'à l'arrivée, plus
      le trajet vers la course suivante, plus le tampon. Trois cas couverts par des
      tests : créneau libre, chevauchement direct, et chevauchement par marge de
      repositionnement insuffisante. Le refus nomme la course en cause et le temps
      qui manque.

## Lot 2 — Les cinq opérations

`backend/src/taxi/operations.py`

- [x] **2.1 `chercher_disponibilite`**
      Rend les créneaux possibles avec le chauffeur pressenti, ou une liste vide
      motivée ; refuse une demande au-delà de l'horizon J+7.
- [ ] **2.2 `reserver`**
      Crée la course dans une transaction en écriture immédiate ; deux réservations
      lancées en parallèle sur le même créneau donnent une réussite et un refus,
      jamais deux réussites. Test de concurrence réel exigé.
- [ ] **2.3 `retrouver_courses`**
      Rend les courses à venir d'un numéro, triées ; un numéro inconnu rend une
      liste vide sans erreur.
- [ ] **2.4 `deplacer` avec refus motivé**
      Un décalage compatible passe ; un décalage qui mord sur la course suivante est
      refusé avec le nom du chauffeur, l'heure de la course suivante et les minutes
      manquantes. C'est ce message que l'agent lira au client.
- [ ] **2.5 `annuler`**
      La course passe en annulée et son créneau redevient immédiatement disponible,
      vérifié par une recherche de disponibilité qui le propose à nouveau.
- [ ] **2.6 Idempotence**
      Deux appels d'écriture portant la même clé d'idempotence rendent le même
      résultat sans créer de doublon.

## Lot 3 — Exposition REST

`backend/src/taxi/api.py`

- [ ] **3.1 Les cinq opérations en REST**
      Chaque opération répond en JSON avec un schéma déclaré ; les erreurs métier
      rendent un message lisible par un humain, pas une trace technique.
- [ ] **3.2 Authentification par jeton**
      Sans `Authorization: Bearer`, toute route rend 401 ; le jeton n'apparaît dans
      aucun journal.
- [ ] **3.3 Journal des appels d'outils**
      Chaque invocation est tracée avec ses arguments, sa réponse et sa durée, ce qui
      permet de rejouer une conversation après coup.

## Lot 4 — Agent vocal en navigateur

`agent/workflow.json`, `agent/prompts/`, `deploy/docker-compose.yml`

- [ ] **4.1 Dograh en local**
      `docker compose up` démarre la pile ; un agent décroche en français dans le
      panneau de test et tient une conversation d'accueil.
- [ ] **4.2 Identification de l'appelant**
      L'agent obtient le numéro : automatiquement au téléphone, en le demandant et le
      faisant confirmer chiffre par chiffre en navigateur.
- [ ] **4.3 Branche « nouvelle course »** *(situation 1)*
      Une conversation complète pose une course réelle en base. Chaque adresse est
      validée par la BAN et relue à voix haute pour confirmation ; sous le score
      minimum, l'agent demande le code postal plutôt que de faire répéter à
      l'identique.
- [ ] **4.4 Branche « changement d'horaire »** *(situation 2)*
      L'agent retrouve la réservation par le numéro, la fait désigner si le client en
      a plusieurs, et la déplace.
- [ ] **4.5 Branche « retard »** *(situation 3)*
      Sur refus du backend, l'agent restitue le motif au client — le chauffeur, la
      course suivante, le temps qui manque — et propose une alternative. Il ne
      calcule rien lui-même : à vérifier dans le journal des appels d'outils.
- [ ] **4.6 Branche « annulation »** *(situation 4)*
      La course est annulée, et un appel suivant peut réserver le créneau libéré.
- [ ] **4.7 Définition du workflow versionnée**
      `agent/workflow.json` reflète le graphe en production et permet de recréer
      l'agent depuis zéro sur une installation vierge.

## Lot 5 — Façade MCP

`backend/src/taxi/mcp_server.py`

- [ ] **5.1 Serveur MCP**
      Les cinq opérations sont exposées en Streamable HTTP avec jeton *Bearer* ; un
      client MCP quelconque découvre le catalogue et appelle une opération.
- [ ] **5.2 Bascule dans Dograh**
      Les outils REST des nœuds sont remplacés par les outils MCP ; les quatre
      situations du lot 4 repassent à l'identique.

## Lot 6 — Pont Google bidirectionnel

`backend/src/taxi/google/`

- [ ] **6.1 OAuth et agendas**
      Chaque chauffeur autorise l'accès une fois ; son jeton est stocké hors dépôt ;
      un agenda dédié lui est associé.
- [ ] **6.2 Poussée vers Google**
      Une course créée apparaît dans l'agenda du bon chauffeur en moins de dix
      secondes, avec adresse et client ; l'écriture est hors du temps de parole.
- [ ] **6.3 Relecture incrémentale et filtrage de l'écho**
      La relecture par `syncToken` détecte les modifications du chauffeur et **ignore
      les écritures du backend lui-même**. Test explicite : une poussée suivie d'une
      relecture ne déclenche aucune action. Sans ce test, la story n'est pas finie.
- [ ] **6.4 Adoption ou rollback**
      Un déplacement compatible fait par le chauffeur est adopté en base ; un
      déplacement qui crée un conflit est annulé — l'événement retrouve sa place
      d'origine dans Google — et le rejet est journalisé.
- [ ] **6.5 Reprise après indisponibilité de Google**
      Google en panne n'empêche ni la réservation, ni le déplacement, ni l'annulation.
      Les écritures en attente sont rejouées au retour du service.

## Lot 7 — Résistance aux erreurs

`backend/src/taxi/`, `agent/prompts/`

- [ ] **7.1 Raccroché en cours de conversation**
      Un appel interrompu avant confirmation ne laisse aucune course fantôme en base.
- [ ] **7.2 Adresse incompréhensible**
      Après trois tentatives infructueuses, l'agent bascule vers un repli — point de
      repère, ou promesse de rappel — sans boucler indéfiniment.
- [ ] **7.3 Backend lent ou indisponible**
      L'agent tient la conversation, prévient le client et ne raccroche pas
      brutalement ; il n'invente jamais une confirmation qu'il n'a pas obtenue.
- [ ] **7.4 Deux appels sur le même créneau, en conditions réelles**
      Deux conversations menées en parallèle sur le même créneau : une réservation
      aboutit, l'autre s'entend proposer autre chose.
- [ ] **7.5 Recette des quatre situations**
      Un scénario écrit par situation, rejoué de bout en bout, avec le résultat
      attendu en base et dans les agendas.
- [ ] **7.6 Lieu nommé par son usage**
      « gare de lyon paris » rend « Rue de Lyon 75012 Paris », score 0,74, donc
      `douteuse=False` sur une adresse fausse — « gare du nord » (0,45) et « tour
      eiffel » (0,41) sont eux signalés. La relecture de 4.3 est inconditionnelle
      mais ne dit pas ce qu'elle restitue : l'agent relit le libellé de la BAN —
      voie, code postal, commune —, jamais l'adresse dictée, et lève l'ambiguïté
      par une question. Rejoué sur les trois requêtes.
- [ ] **7.7 Les deux gardes du lot 1 qu'aucun test ne casse**
      Le seuil de rattachement n'est éprouvé nulle part entre 2 km et 900 km : le
      porter à 100 km laisse la suite verte, mesuré. Ajouter un test qui refuse
      2 500 m écrits en clair — avec la constante, la valeur glisserait avec la
      mutation. Et `heure_parlee`, seul chemin de `planning.py` qui convertit un
      fuseau, dit « 2 h 30 » pour 00 h 30 comme pour 01 h 30 UTC le 25 octobre
      2026 : figer ces deux phrases par un test.

## Lot 8 — Téléphonie et mise en ligne

`deploy/`

- [ ] **8.1 Déploiement sur VPS**
      La pile tourne sur un serveur distant en HTTPS, avec les secrets hors dépôt.
- [ ] **8.2 Numéro français et appels entrants**
      Un appel vers le numéro déclenche l'agent ; le numéro de l'appelant est
      transmis au backend.
- [ ] **8.3 Recette téléphonique**
      Les quatre situations rejouées depuis un vrai téléphone, agendas Google à jour.
      **La v1 est finie ici.**
