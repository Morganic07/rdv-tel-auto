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
- [x] **2.2 `reserver`**
      Crée la course dans une transaction en écriture immédiate ; deux réservations
      lancées en parallèle sur le même créneau donnent une réussite et un refus,
      jamais deux réussites. Test de concurrence réel exigé.
- [x] **2.3 `retrouver_courses`**
      Rend les courses à venir d'un numéro, triées ; un numéro inconnu rend une
      liste vide sans erreur.
- [x] **2.4 `deplacer` avec refus motivé**
      Un décalage compatible passe ; un décalage qui mord sur la course suivante est
      refusé avec le nom du chauffeur, l'heure de la course suivante et les minutes
      manquantes. C'est ce message que l'agent lira au client.
- [x] **2.5 `annuler`**
      La course passe en annulée et son créneau redevient immédiatement disponible,
      vérifié par une recherche de disponibilité qui le propose à nouveau.
- [x] **2.6 Idempotence**
      Deux appels d'écriture portant la même clé d'idempotence rendent le même
      résultat sans créer de doublon.

## Lot 3 — Exposition REST

`backend/src/taxi/api.py`

- [x] **3.1 Les cinq opérations en REST**
      Chaque opération répond en JSON avec un schéma déclaré ; les erreurs métier
      rendent un message lisible par un humain, pas une trace technique.
- [x] **3.2 Authentification par jeton**
      Sans `Authorization: Bearer`, toute route rend 401 ; le jeton n'apparaît dans
      aucun journal.
- [x] **3.3 Journal des appels d'outils**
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
- [ ] **7.7 Les gardes qu'aucun test ne casse**
      Le seuil de rattachement n'est éprouvé nulle part entre 2 km et 900 km : le
      porter à 100 km laisse la suite verte, mesuré. Ajouter un test qui refuse
      2 500 m écrits en clair — avec la constante, la valeur glisserait avec la
      mutation. Et `heure_parlee`, seul chemin de `planning.py` qui convertit un
      fuseau, dit « 2 h 30 » pour 00 h 30 comme pour 01 h 30 UTC le 25 octobre
      2026 : figer ces deux phrases par un test.
      Deux affirmations d'`operations.py` que rien ne tient non plus. Le coût
      annoncé — « 28 appels à OSRM » sur un planning saturé, plafond de l'ordre
      de la cinquantaine — n'est établi par aucune assertion sur
      `route.call_count` : il glissera si `PAS_PROPOSITION`, `FENETRE_RECHERCHE`
      ou la taille de la flotte changent, sans que rien ne le dise. Et le
      `sort_keys` de `_empreinte` est inerte tant que les trois charges sont des
      littéraux d'ordre fixe : il ne protégera qu'une charge construite
      dynamiquement, et cette protection-là n'est pas observable aujourd'hui.
      `TropDeDemandesError` n'a aucune preuve de bout en bout : sept tests
      remplacent `transaction_ecriture` par un talon qui lève à l'entrée, donc
      `_verrou_occupe` ne voit jamais qu'une exception synthétique. Ils prouvent
      la traduction, pas le déclencheur — ne pas les compter comme couverture
      d'un vrai `database is locked`.
      Troisième garde, ajoutée à la revue de fin du lot 2, et celle-ci n'est
      **pas** à corriger : l'`order_by(Chauffeur.id)` de `_premier_disponible`
      survit à sa suppression et y survivra toujours. `Chauffeur.id` est un
      `INTEGER PRIMARY KEY`, donc un alias de `rowid` — vérifié en insérant trois
      chauffeurs dans le désordre (3, 1, 2), la requête rend (1, 2, 3) avec ou
      sans le tri. Un test écrit là passerait quoi qu'il arrive, y compris sur un
      code ayant perdu sa garantie. La limite est documentée dans la docstring de
      `_premier_disponible` ; ne pas la « couvrir » par un test qui ne prouverait
      rien.
      Quatrième garde, venue de la story 3.2, et **pas** à corriger non plus : le
      `secrets.compare_digest` du middleware d'`api.py` ne protège que d'une fuite
      de temps. Un `==` sur les mêmes octets rend exactement les mêmes réponses,
      aux mêmes codes, avec les mêmes messages : aucun test fonctionnel ne peut
      les distinguer, et la suite entière reste verte si on le remplace. Le mesurer
      demanderait des milliers d'appels chronométrés et rendrait un verdict
      statistique tributaire de la charge de la machine — un test instable qui
      dirait « lent » plutôt que « faux ». Ne pas écrire ce test ; ne pas retirer
      l'appel. Ce qui est éprouvé, en revanche, ce sont les deux encodages qui
      l'entourent — `presente.encode("latin-1")` d'un côté, le jeton configuré de
      l'autre —, chacun par un test qui tombe si on l'enlève.
      Cinquième garde, venue de la story 3.3 : `_consigner` écrit sa trace par un
      `session.commit()` ordinaire et **non** par `db.transaction_ecriture`. Les
      deux rendent exactement la même ligne ; ce qui les sépare est le moment où
      le verrou d'écriture de SQLite est pris — à l'entrée pour le second, au
      commit pour le premier. Avec `transaction_ecriture`, `/disponibilites` et
      `/courses/recherche`, qui ne modifient rien, passeraient par le verrou
      exclusif à chaque appel, et un `reserver` concurrent pourrait y épuiser son
      `busy_timeout` — le client s'entendrait alors dire « trop de demandes
      arrivent en même temps » à cause de la journalisation. Aucun test ne
      distingue les deux formes : il faudrait mesurer une contention, ce qui
      rendrait un verdict tributaire de la charge de la machine. Ne pas écrire ce
      test ; ne pas remettre `transaction_ecriture` ici.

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

---

## Dette relevée à la revue de fin du lot 2

Quinze constats que les revues de fin du lot 2 ont établis — quatorze par la revue
de qualité, un par le scan de sécurité — et qui ne relèvent pas du lot 2 : aucun
n'est atteignable aujourd'hui, chacun le devient dans un lot précis.
**Volontairement sans case à cocher** — ce ne sont pas des stories, et les compter
comme telles ferait mentir l'avancement.

Rattachés au lot qui les rend atteignables, à lire au moment d'y entrer.

**Lot 3 — Exposition REST**

- `_chauffeur` lève une `ValueError` sur un identifiant inconnu, en se justifiant
  par la provenance : « la `Proposition` vient de ce module ». Faux dès que
  `reserver` est exposé en HTTP — elle sera reconstruite depuis du JSON.
  `CourseIntrouvableError` existe pour exactement ce raisonnement sur `course_id`.
- `Adresse` n'a pas de `__post_init__` : ses coordonnées ne sont validées nulle
  part. Une latitude de 999 se construit, puis `Point` lève
  `DemandeTrajetInvalideError`, qui n'est pas dicible — donc 500 sur une saisie
  client. Un `__post_init__` sur `Adresse` ferme les deux chemins d'un coup.
- Téléphone et prénom vides sont des `ValueError`, alors qu'ils viennent d'une
  transcription vocale — plus « extérieurs » qu'un `course_id`, que le module
  classe pourtant en refus dicible. Le lot 3 les traduira en 500, et l'agent
  n'aura rien à dire là où « pouvez-vous répéter votre prénom ? » suffirait.
- `operation` est une chaîne libre répétée huit fois dans `operations.py`, et le
  couple `(operation, classe de résultat)` passe en deux paramètres indépendants :
  rien n'interdit `("annuler", Reservation)`. Une faute de frappe sur un seul des
  huit littéraux désactive l'idempotence **en silence**. Un `StrEnum` et un
  dictionnaire vers la classe ferment les deux — `StatutCourse` a déjà l'idiome.
- `CourseNonDeplacableError` porte deux causes — annulée, terminée — que seule la
  chaîne du message sépare. `ConflitCreneauError` fait l'inverse et bien, avec
  `course_id` et `manque` en attributs.
- `CleReutiliseeError` porte deux causes de nature opposée : clé réemployée d'une
  opération à l'autre (bug de l'appelant) et arguments changés (client qui se
  ravise en cours d'appel, comportement métier ordinaire). Le second n'a
  aujourd'hui aucune phrase dicible.
- **Aucune opération ne lie l'appelant au client.** `annuler` et `deplacer`
  prennent un `course_id` nu, `retrouver_courses` un téléphone simplement affirmé,
  et `_course` charge la ligne par clé primaire sans prédicat sur `client_id`.
  Quatorze des trente candidats du scan de sécurité disaient cela ; tous ont été
  rejetés faute de source contrôlable par un attaquant — la forme est réelle, le
  chemin d'attaque n'ouvre qu'avec `api.py`. **La story 3.2 ne le couvre pas** :
  un jeton de service authentifie l'agent, pas le client, et les identifiants de
  course sont des entiers séquentiels — celui qui détient le jeton énumère les
  courses des autres. Le lot 3 doit trancher sur quoi repose la propriété d'une
  course : le téléphone de l'appelant vérifié par la téléphonie, ou rien.

**Lot 4 — Agent vocal**

- `Deplacement` n'a pas d'équivalent à `deja_annulee`. Sans clé d'idempotence, un
  déplacement rejoué rend `ancien_debut == debut`, et l'agent lit « votre course
  de 15 heures est décalée à 15 heures » — le seul résultat du module qu'il ne
  peut pas énoncer.
- `Adresse.douteuse` est calculé par `adresses.py` et lu par personne. Le
  consommateur prévu est l'agent, qui appelle la BAN avant de chercher un créneau.
  Mais `reserver`, qui se dit « frontière qui ne fait pas confiance », accepte une
  adresse douteuse sans un mot ni une ligne de journal.

**Lot 6 — Pont Google**

- `Creneau` exige un fuseau mais pas UTC, et `fin` calcule `debut + duree` — de
  l'arithmétique en heure murale, soit le bug de changement d'heure que
  `chercher_disponibilite` documente comme mesuré. L'invariant est tenu par les
  appelants, pas par le type ; le pont lira des événements datés en Europe/Paris.
- `_decoder` reconstruit les résultats mémorisés depuis du JSON écrit par un
  déploiement antérieur, sans garde : `JSONDecodeError`, `KeyError` sur un champ
  retiré, `TypeError` sur un champ ajouté. Ces trois erreurs tombent
  exclusivement sur le chemin de rejeu — le client qui rappelle après une ligne
  coupée, c'est-à-dire la situation que l'idempotence existe pour adoucir.
  Toute évolution des dataclasses de résultat déclenche le cas.

**Lot 7 — Résistance aux erreurs**

- `except IntegrityError` traduit **toutes** les contraintes de `Course` en « ce
  créneau vient d'être pris » — six `CheckConstraint` et deux clés étrangères
  comprises — pendant que le journal annonce une collision d'index jamais
  constatée. Non atteignable aujourd'hui, les invariants amont fermant le chemin,
  mais la garantie repose sur trois autres fichiers et aucun test ne la tient.
  `_verrou_occupe` fait la discrimination symétrique trois lignes plus bas.
- Un balayage tronqué par le budget est indiscernable d'un planning plein :
  `Disponibilites` ne porte aucun marqueur, et le motif rendu est la phrase exacte
  qu'un balayage complet aurait produite. OSRM dégradé, et le client s'entend
  répondre un « non » définitif sur un créneau peut-être libre. Un champ
  `balayage_tronque` et un motif distinct.
- `_Intervalle` ne tient aucun invariant : les cinq dataclasses de résultat
  acceptent une durée négative et un début naïf. C'est l'endroit unique et gratuit
  où poser « durée ≥ 1 s et début aware », partagé par cinq types — et le seul
  rempart sur le chemin de `_decoder`, qui les construit sans validation.

**Lot 8 — Mise en ligne**

- La table `idempotence` n'est jamais purgée : ni TTL ni ménage, et `cree_le`
  n'est lu nulle part. Volume négligeable en v1, à ne pas oublier au déploiement.
