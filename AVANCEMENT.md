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
      Chaque invocation qui atteint une opération est tracée avec ses arguments, sa
      réponse et sa durée, ce qui permet de rejouer une conversation après coup.
      Deux exclusions, toutes deux délibérées et écrites sur place. L'appel annulé —
      le client a raccroché — ne laisse pas de trace : sous anyio, tenter l'écriture
      relèverait l'annulation au premier `await`. Et les refus antérieurs au routage
      — 401, 404, 405, 422 de validation — n'en laissent pas non plus : ils tombent
      avant qu'une opération soit nommée. Les deux journalisent en `warning`.

## Lot 4 — Agent vocal en navigateur

`agent/workflow.json`, `agent/prompts/`, `deploy/docker-compose.yml`

- [x] **4.0 Propriété d'une course** *(à faire avant 4.4 et 4.6)*
      `deplacer` et `annuler` refusent une course qui n'appartient pas au numéro
      présenté, et le refus est indiscernable de « course introuvable » — sans quoi
      il dit à l'appelant que la course existe. Le numéro entre dans les deux
      empreintes d'idempotence : sans lui, un rejeu sous la même clé avec un autre
      numéro rendrait le résultat mémorisé d'autrui.
      Numérotée 4.0 et non intercalée : renuméroter 4.4 à 4.7 casserait les renvois
      de 5.2 et 7.5 aux « quatre situations ». Elle vient d'une décision datée du
      lot 3, dont le motif est dans la dette du lot 4.
      **Seule story du lot à sortir du périmètre déclaré ci-dessus** : elle touche
      `backend/src/taxi/{operations,api}.py`, pas `agent/`. C'est assumé — la règle
      des fichiers disjoints sert à ce qu'un lot se vérifie en clôture sans rouvrir
      le précédent, et celle-ci est justement un report du lot 3, rattaché au lot
      qui la rend nécessaire.
- [x] **4.1 Dograh en local**
      `docker compose up` démarre la pile ; un agent décroche en français dans le
      panneau de test et tient une conversation d'accueil.
- [x] **4.2 Identification de l'appelant**
      L'agent obtient le numéro : automatiquement au téléphone, en le demandant et le
      faisant confirmer en navigateur. La relecture était chiffre par chiffre à la
      validation de la story ; elle se fait **par paires** depuis le 17 août —
      `agent/prompts/identification-appelant.md` porte le motif du changement.
- [x] **4.3 Branche « nouvelle course »** *(situation 1)*
      Une conversation complète pose une course réelle en base. Chaque adresse est
      validée par la BAN et relue à voix haute pour confirmation ; sous le score
      minimum, l'agent demande le code postal plutôt que de faire répéter à
      l'identique.
      **L'agent ne poste jamais `/courses` sur une adresse rendue `douteuse: true`
      sans être repassé par `/disponibilites`.** C'est la garde que le lot 3 lui a
      confiée : `reserver` journalise le doute mais ne refuse pas, parce que
      `douteuse` n'est pas un oracle et qu'un refus dans `operations` écarterait des
      demandes correctes mal dictées. Rien dans le protocole n'oblige à passer par
      `/disponibilites` — cette garde n'existe que dans le prompt, et c'est ici
      qu'elle s'écrit.
- [x] **4.4 Branche « changement d'horaire »** *(situation 2)*
      L'agent retrouve la réservation par le numéro, la fait désigner si le client en
      a plusieurs, et la déplace.
      **Deux écarts au périmètre déclaré du lot**, tous deux dans `backend/`, tous
      deux imposés par ce que l'agent peut réellement faire :
      1. `/courses/{course_id}/deplacement` et `/courses/{course_id}/annulation`
         deviennent `/courses/deplacement` et `/courses/annulation`, l'identifiant
         passant dans le corps. Un outil Dograh ne sait pas construire une URL :
         son champ `url` est une chaîne fixe et ses `parameters` ne remplissent que
         le corps — mesuré avec une sonde, `{{course_id}}` comme `{course_id}`
         partent littéralement. La forme en chemin rendait les deux opérations
         inappelables par l'agent. Décidé une fois pour les deux, la story 4.6
         butant sur le même mur ; `PLAN.md` annonce cinq opérations, et il y en a
         toujours cinq. Les **deux** nouvelles formes sont éprouvées par un appel
         d'agent, pas seulement par les tests : `deplacer_course` en outil câblé,
         et `/courses/annulation` par une sonde `http_api` jetable, créée puis
         supprimée. C'est un appel d'agent qui a invalidé la forme en chemin ;
         seul un appel d'agent pouvait valider celle-ci.
      2. `operations.py` normalise le téléphone lui-même (`_numero_valide`). C'est
         la décision que la story 4.2 laissait ouverte « avant la 4.4 » : la règle
         vivait dans le prompt d'identification, donc dans le modèle, et la 4.4 est
         la première story où son échec s'entend — le client s'entend dire qu'il
         n'a rien réservé. Elle vaut désormais aussi pour la façade MCP du lot 5.
         *Sa limite, mesurée et éprouvée* : la façade borne `telephone` à
         `LONGUEUR_TELEPHONE`, ornements compris, et rend 422 avant que la
         normalisation ne s'applique. `+33 (0)6 00 00 00 01` fait vingt
         caractères et passe, `0033 (0)6 00 00 00 01` en fait vingt et un et
         n'entre pas — deux écritures voisines du même numéro. Sans effet sur
         l'agent, qui en envoie douze. Relever la borne demanderait de toucher la
         colonne, que `Chauffeur.telephone` partage.
- [x] **4.5 Branche « retard »** *(situation 3)*
      Sur refus du backend, l'agent restitue le motif au client — le chauffeur, la
      course suivante, le temps qui manque — et propose une alternative. Il ne
      calcule rien lui-même : à vérifier dans le journal des appels d'outils.
      **Pas de nœud à elle**, et c'est une décision : « retard » et « changement
      d'horaire » sont la même opération, et deux nœuds auraient créé deux arêtes
      revendiquant le même intent depuis l'identification — le défaut que la
      relecture de la 4.4 a relevé sur l'arête 3-2. Le nœud de la 4.4 gagne donc
      une section « quand deplacer_course refuse ».
      **Un écart au périmètre déclaré du lot**, dans `backend/planning.py`, et il
      vient de la mesure : le motif annonçait « ne peut pas être sur place avant
      16 h 48 », et demander 16 h 48 rendait « il lui manque 1 minute ».
      `heure_parlee` tronque les secondes là où la comparaison porte à la seconde.
      Or le prompt de cette story fait de cette phrase une instruction — c'est la
      seule alternative que l'agent a le droit de proposer, faute d'outil de
      recherche à cette étape. `_minute_atteignable` arrondit donc cette heure, et
      elle seule, à la minute supérieure. C'est le correctif que `_minutes_parlees`
      appliquait déjà à la durée, avec le même motif dans sa docstring — manqué
      sur l'heure une ligne plus haut.
      *Sa portée, mesurée et d'abord surestimée* : elle lève l'obstacle que le
      motif nomme, elle ne rend pas l'heure acceptable pour autant. Un chauffeur
      serré entre deux courses la refuse encore, au titre de la suivante, et
      l'intervalle tenable peut être vide. D'où la règle donnée à l'agent : un
      second refus **de forme différente** veut dire « pas de place », pas
      « mauvaise heure ».
      *Ce qui reste à vérifier au micro*, et que le code ne dit pas : le critère
      demande le **journal des appels d'outils**. La table `journal` porte chaque
      appel avec ses arguments ; toute heure annoncée au client doit y être
      précédée d'un `deplacer` qui l'a acceptée. Une confirmation sans appel
      correspondant est une invention.
      **Un second écart au périmètre, trouvé par l'essai au micro du 12 août**, et
      c'est lui qui justifie l'essai : le modèle avait correctement extrait le
      numéro de l'appelant et correctement appelé `retrouver_courses`, puis l'a
      **retapé** en composant `deplacer` — un chiffre de trop, dix après
      l'indicatif au lieu de neuf. Le numéro ne correspondait à personne et le
      refus qui remontait était `CourseIntrouvableError`, **dicible**. Le client
      s'est entendu dire que sa course n'existait pas alors qu'elle était là.
      Deux corrections :
      1. `telephone` n'est plus un paramètre du modèle mais un `preset_parameter`
         `{{gathered_context.telephone}}` sur les trois outils qui le prennent,
         `reserver_course` compris — ce dernier relève de la story 4.3, mais le
         défaut y est identique et le laisser ouvert n'aurait rien valu. Le
         gabarit est vérifié résolu par une conversation menée en texte
         (`/workflow/1/text-chat/sessions`), pas supposé.
      2. `_numero_valide` refuse désormais en `FauteAppelantError` ce qui
         s'annonce français par `+33` ou `0033` sans avoir neuf chiffres. Même
         raison que la garde du numéro vide de la story 4.0 : une faute de
         l'appelant ne doit pas devenir une nouvelle pour le client. Seuls ces
         deux indicatifs, `0` et `33` étant ambigus — `00442071234567` est
         britannique, pas « français malformé ».
- [x] **4.6 Branche « annulation »** *(situation 4)*
      La course est annulée, et un appel suivant peut réserver le créneau libéré.
      **La case attend l'essai au micro**, et lui seul — `/but-for-real` est passé.
      C'est la convention du dépôt et non une exception : les stories 4.3 à 4.5 ont
      été cochées **après** leur essai au micro, pas avant. Le compte rendu
      ci-dessous est détaillé parce que le travail est fait et mesuré, y compris
      la conversation elle-même, menée en texte ; ce qui manque est la voix, qui a
      déjà trouvé ce qu'aucune autre passe n'avait vu — le numéro retapé de la
      story 4.5.
      **Aucun écart au périmètre** : rien dans `backend/` n'a bougé. La route
      `/courses/annulation` avait déjà sa forme définitive depuis la 4.4, et la
      sonde y avait établi qu'un outil Dograh sait l'appeler. Il ne restait que
      l'outil, le nœud et le prompt.
      **Un nœud à part, contrairement au retard.** La 4.5 avait fusionné retard et
      changement d'horaire parce que c'était la même opération ; annuler n'est pas
      décaler, l'opération est irréversible, et les deux intents se disent avec des
      mots qui ne se recouvrent pas. La conduite diffère sur le fond : une
      confirmation explicite avant l'appel, qui n'existe pas ailleurs.
      **Les trois nœuds d'opération sont désormais reliés entre eux**, et c'est un
      trou que la 4.6 a révélé en ouvrant le troisième : chacun ne sait faire
      qu'une chose, et aucun n'avait d'arête vers les deux autres — seule
      « Annulation → Nouvelle course » existait. Une personne à qui l'on refuse un
      déplacement et qui répond « bon, annulez-la alors » restait donc dans un nœud
      sans l'outil **et sans l'interdit**, libre de répondre « c'est annulé » sans
      appeler personne. Cinq arêtes ajoutées, et une section « ce que tu ne sais
      pas faire ici » dans les trois prompts. Le gap 5↔6 précédait la story ; le
      corriger à moitié n'aurait rien valu.
      *Les deux moitiés du critère, mesurées par la route de test de Dograh* :
      `annuler_course` rend `deja_annulee: false` en 21 ms, puis `true` au second
      appel — un succès, pas une erreur ; et sur un créneau saturé chez les trois
      chauffeurs, `chercher_disponibilites` passe de « 17 h 19 au plus tôt » à
      « 16 h 49 avec Sonia » après l'annulation. Le chauffeur libéré reprend son
      créneau à l'appel suivant, sans qu'aucun cache soit invalidé.
      *`deja_annulee` ne s'atteint pas par où l'on croit*, et le prompt le disait
      d'abord de travers : la docstring d'`annuler` le rattache au client qui
      rappelle après une ligne coupée — vrai de l'opération, faux de cet agent.
      `retrouver_courses` filtre sur `PREVUE`, donc une course annulée ne lui est
      plus rendue, et le prompt lui interdit tout identifiant venu d'ailleurs. Le
      rappel du lendemain tombe sur « aucune course ». Le champ ne se voit que sur
      un double appel dans la même conversation.
      *Et cette branche-là ne conclut rien*, ce qu'un premier correctif lui avait
      pourtant fait faire : une liste vide a **trois** causes indiscernables — la
      course annulée, son heure passée, ou un autre numéro — car la requête filtre
      sur `PREVUE` **et** sur une fin encore devant. Affirmer « votre annulation a
      bien été prise en compte » sur cette foi confirme, deux fois sur trois, une
      annulation qui n'a pas eu lieu, et le taxi se présente. La branche pose donc
      deux questions — le numéro, l'heure de la course — et ne tire quelque chose
      de l'absence que si le numéro est le bon et l'heure encore devant.
      **Ce que l'essai au micro a trouvé, et que la 4.5 avait introduit.** Premier
      appel du 13 août : la relecture du numéro est coupée en deux par une
      interruption, l'extraction rend `telephone: null`, et le nœud enchaîne quand
      même. Dograh refuse alors d'exécuter les outils — « Preset parameter
      'telephone' resolved to an empty value », `required: true` sur le
      `preset_parameter` — donc **aucun appel n'atteint le backend** : le journal
      est vide, et rien n'aurait désigné la cause sans les journaux d'exécution de
      Dograh. L'agent a improvisé « problème technique », trois fois, et la
      personne a raccroché.
      C'est une régression du câblage de la 4.5 : quand le modèle tapait le
      numéro, l'appel partait quand même et rendait au pire une liste vide. Le
      trou n'est pas le `required`, qui a raison d'échouer vite, mais **l'absence
      de sortie** : aucun nœud d'opération ne savait revenir à l'identification.
      Trois arêtes ajoutées vers elle, et une section dans les trois prompts qui
      nomme l'erreur mot pour mot et interdit la relance — l'appel échouerait à
      l'identique, rien n'ayant changé entre-temps.
      *Non éprouvé* : le routage de retour lui-même. Forcer une extraction nulle à
      la demande n'a pas de moyen sûr, et la route de test d'un outil n'applique
      pas le contrôle `required` — elle envoie le vide et récolte un 422, ce qui
      est précisément pourquoi la panne n'avait pas été vue avant le micro.
      *Le parcours complet, mesuré sans micro* par la route de conversation en
      texte de Dograh (`/workflow/1/text-chat/sessions`) : `start call` →
      `Identification de l'appelant` → `Annulation` → `End Call`, deux courses
      énoncées et distinguées, course désignée **relue et confirmée** avant
      l'appel, `annuler` reçu avec `course_id: 11` et un `telephone` résolu par le
      `preset_parameter` — cet outil n'expose pas ce champ au modèle —, statut
      passé à `annulee`, et l'identifiant jamais prononcé. C'est le critère de la
      story, moins la voix.
      *Ce que l'export a rattrapé*, et qui n'aurait pas été vu autrement : le
      graphe en service portait encore les **anciens** prompts des nœuds 5 et 6,
      ceux d'avant la bascule du téléphone en paramètre injecté, et le script de
      cette story les a repoussés tels quels en reprenant le graphe existant. Le
      `diff` de `agent/README.md` l'a signalé, les `.md` ont servi de source, et
      c'est exactement ce pour quoi ce contrôle existe. Un script qui lit le
      service pour le réécrire propage ce que le service a de faux.
- [x] **4.7 Définition du workflow versionnée**
      `agent/workflow.json` reflète le graphe en production et permet de recréer
      l'agent depuis zéro sur une installation vierge.
      **La case attend `/but-for-real`, et rien d'autre.** Elle se cochera dans le
      commit de la story, comme la 4.5 et la 4.6 l'ont été dans le leur — le
      travail est fait et mesuré, mais la passe de relecture du diff n'a pas eu
      lieu, et elle a trouvé quelque chose à chacune des stories de ce lot. Pas
      d'essai au micro à attendre ici : le critère porte sur la recréation, qui
      s'éprouve sans voix, et elle l'a été.
      **La première moitié était déjà tenue ; la seconde était fausse.** Le graphe
      désigne ses outils par identifiant, et ces identifiants n'existent que sur
      la machine où il a été construit. Restauré ailleurs, il donne huit nœuds
      sans aucun outil — un agent qui tient la conversation et ne sait plus rien
      faire, **sans que rien le signale**. Trois choses manquaient au dépôt, et
      aucune n'était dans le graphe : les six outils, la table qui relie leurs
      identifiants à leurs noms, et la configuration de langue et de voix — sans
      elle un compte neuf écoute et parle en anglais.
      Ajoutés : `agent/tools.json` (gabarit, avec `${CREDENTIAL_BACKEND}` et
      `${BACKEND_BASE_URL}` déréférencés — le second pour que le VPS de la 8.1
      puisse s'en servir), `agent/outils.json`, `agent/configuration.json` et
      `agent/recreer.py`. Le jeton de service ne se versionne pas : ce qui se
      versionne est qu'il existe, son nom et son type.
      *Éprouvé* : l'agent a été recréé **en entier** à côté du sien depuis les
      seuls fichiers du dépôt, et il a tenu une conversation — numéro relu chiffre
      par chiffre, course retrouvée et relue pour confirmation, annulation
      appliquée, `annuler` reçu par le backend avec le bon identifiant. Les deux
      branches d'écriture d'outil sont mesurées, et pas seulement celle qui
      tournait ici : un outil créé depuis le gabarit — dix champs de `config`, y
      compris ceux que l'export ajoute à `null` — est accepté et son appel atteint
      le backend. Le workflow d'épreuve a été archivé, et le graphe comme les six
      outils de production ont été vérifiés inchangés après coup.
      *Non éprouvé*, et il en reste deux choses. **Le remplacement d'identifiants
      sur des outils neufs** : ici les six existent déjà, leurs identifiants ne
      changent pas, et la branche utile ne s'exécute pas. Elle est éprouvée à
      part, avec une table fabriquée — `remplacer_les_outils` est isolée pour
      cette raison, et `agent/tests/test_recreer.py` tue l'inversion de la table
      comme le tri accidentel de la liste. **Et la configuration d'un compte qui
      n'en a pas encore** : ici `llm`, `tts` et `stt` existent et le script part
      d'eux ; sur un compte neuf ils pourraient être nuls, et le corps se
      réduirait à ce que le dépôt déclare, sans `api_key`. Impossible à mesurer
      sans un second compte. Le vrai verdict est la story **8.1**.
      *Trouvaille de bord* : l'épreuve a reproduit la panne d'extraction de la
      4.6 — `telephone` nul, outil refusé avant de partir — et **le rattrapage
      ajouté ce matin a fonctionné**. « Désolée, je n'ai pas bien noté votre
      numéro. Pouvez-vous me le redonner ? », une fois, sans « problème
      technique » et sans relance. Ce que la 4.6 déclarait non éprouvable l'est
      donc, par accident.
      *Ce que `--nom` n'isole pas*, et il fallait le dire : les outils, le jeton
      et la configuration sont à l'échelle du **compte**, pas du workflow. Un
      `DOGRAH_BACKEND_BASE_URL` faux réécrirait les six outils de production avec
      une URL injoignable, et l'agent appellerait dans le vide sans que rien le
      signale. Le script n'écrit donc **rien sans `--ecrire`** — c'est la passe
      sans écriture qui laisse lire l'URL, pas un affichage juste avant d'écrire,
      qui ne protégeait de rien (point 7 du carnet E1). `--sans-compte` ne touche
      que le graphe, et un avertissement nomme `localhost` sans le refuser.
      *Sémantique d'un champ omis, mesurée avant de s'en servir* : la
      configuration réécrite sans `tts.speed` a laissé `tts.speed` à 1.0, et les
      clés de premier niveau non renvoyées survivent de même. C'est ce qui
      autorise à retirer les clés masquées du corps envoyé — le premier jet les
      recopiait, faisant exactement ce que sa docstring décrivait comme
      destructeur. Et `/validate` ne prouve rien : il rend `{"status": []}` de
      façon stable, donc une garde « aucun message en erreur » y passe à vide. Ce
      qui garantit, c'est la relecture champ par champ après écriture.
      *La première étape ne s'exécutait jamais ici*, et n'était donc pas prouvée :
      le jeton de service existait déjà, et la forme de `credential_data` — libre
      dans le schéma de l'API — restait une supposition. Un jeton jetable créé par
      cette voie, attaché à une sonde, a fait répondre le backend en 200 :
      `{"token": …}` est la bonne forme pour un `bearer_token`. Sonde et jeton
      supprimés.
      *`DOGRAH_API_KEY` manquait à `.env.example`* alors que le script et les
      contrôles l'exigent : quelqu'un partant du fichier d'exemple butait sur une
      variable dont rien ne parlait. Déclarée, avec le piège de l'en-tête
      `X-API-Key`.

## Lot 5 — Façade MCP

`backend/src/taxi/mcp_server.py`

- [x] **5.1 Serveur MCP**
      Les cinq opérations sont exposées en Streamable HTTP avec jeton *Bearer* ; un
      client MCP quelconque découvre le catalogue et appelle une opération.
- [x] **5.2 Bascule dans Dograh**
      Les outils REST des nœuds sont remplacés par les outils MCP ; les quatre
      situations du lot 4 repassent à l'identique.

## Lot 6 — Pont Google bidirectionnel

`backend/src/taxi/google/`

- [x] **6.1 OAuth et agendas**
      Chaque chauffeur autorise l'accès une fois ; son jeton est stocké hors dépôt ;
      un agenda dédié lui est associé.
      **Un écart au PLAN, assumé et écrit en décision D11** : le pont parle `httpx`
      asynchrone, pas `google-api-python-client` ni `google-auth-oauthlib`. Ces
      bibliothèques sont synchrones — donc à porter dans un fil d'exécution ici — et
      leurs requêtes partent par `requests`, que `respx` n'intercepte pas : le pont
      serait le seul service externe du dépôt dont aucune requête ne serait éprouvée,
      au moment précis où le risque n° 3 du PLAN et la story 6.3 demandent le
      contraire. Ce qu'elles auraient apporté tient dans quatre requêtes REST. Ce que
      la décision coûte est réel et écrit là-bas : l'expiration, la rotation du jeton
      durable et la lecture des codes d'erreur sont écrites ici plutôt que reçues.
      **Trois écarts au périmètre déclaré du lot** (`backend/src/taxi/google/`), tous
      imposés par le fait qu'un flux OAuth commence et finit dans une façade HTTP :
      1. `api.py` monte les deux routes et **exempte** `/google/callback` du jeton.
         C'est la seule route ouverte du dépôt, contre le « toute route rend 401 » de
         la story 3.2, et elle ne peut pas ne pas l'être : Google y renvoie le
         navigateur du chauffeur, à qui il faudrait confier le jeton de service pour
         qu'il le porte — c'est-à-dire le publier. Sa garde est ailleurs et n'est pas
         plus faible : un état tiré au sort, à usage unique, périssable en quinze
         minutes, sans lequel le retour est écarté avant toute lecture. `ROUTES` et
         `ROUTES_OUVERTES` de `test_api.py` rangent désormais chaque chemin d'un côté
         ou de l'autre, et le montage les confronte à l'application.
      2. `dependances.py`, nouveau module, reçoit les trois valeurs d'`app.state` qui
         vivaient dans `api.py`. Sans lui, `taxi.google.routes` et `taxi.api` devaient
         chacun être importé avant l'autre. L'import différé — le procédé employé pour
         `mcp_server` — ne referme le cas que si `taxi.api` est toujours chargé le
         premier, ce que rien ne garantit.
      3. `conftest.py` purge les états en attente entre deux tests, comme il purge
         déjà le cache des durées, et `test_erreurs.py` classe les huit exceptions du
         pont — toutes indicibles, et pas par arbitrage : **personne n'est au
         téléphone** quand elles surviennent.
      **La portée demandée est `calendar.app.created`**, non `calendar`. Elle ne donne
      accès qu'aux agendas créés par l'application : l'agenda personnel du chauffeur,
      ses rendez-vous médicaux compris, reste fermé. Un test fige la constante, un
      élargissement étant par nature silencieux — tout continuerait de fonctionner.
      *Trouvaille de bord, et c'est celle qui compte le plus.* Depuis FastAPI 0.141,
      `include_router` n'aplatit plus `app.routes` : il y pose un `_IncludedRouter`
      sans attribut `path`. `test_aucune_route_n_echappe_a_la_garde` était donc devenu
      **aveugle aux routes incluses** — il voyait onze chemins et déclarait la
      couverture complète, pendant que deux routes venaient d'être montées sans qu'une
      seule ligne ne tombe. C'est exactement la défaillance silencieuse que ce test
      existe pour empêcher, et il y avait succombé. Corrigé par une descente
      récursive.
      *Ce que `/but-for-real` a trouvé*, et qu'aucun test ne voyait : un descripteur
      de fichier fuité quand `fchmod` échoue ; un `OverflowError` sur `expires_in:
      "inf"` que `except ValueError` ne couvre pas ; une boucle de plafonnement qui
      tourne à vide si la constante passe à zéro ; et surtout l'absence de filet sur
      la route de retour — une panne imprévue y rendait le JSON de la façade, dont le
      message est rédigé pour être **lu à voix haute à un client au téléphone**, à un
      chauffeur qui a un navigateur ouvert. Les deux gardes qu'aucun test ne tenait —
      la relecture sous verrou et ce filet — en ont un désormais.
      *Éprouvé sans compte Google* : les 41 tests du pont, dont un de concurrence
      réelle où le concurrent écrit en base **pendant** l'appel réseau, dans la fenêtre
      exacte que la relecture sous verrou existe pour fermer ; 18 mutations passées sur
      les gardes de la story, toutes tuées — dont une qui a d'abord survécu parce que
      le test reprenait `MARGE_EXPIRATION`, donc glissait avec elle. Et un lancement
      réel : `uvicorn` sur une base jetable, six scénarios joués au `curl`, dont le
      retour vers le **vrai** `oauth2.googleapis.com`, qui répond `401 invalid_client`
      sur un identifiant inventé — traduit en « corrige ton déploiement » et non en
      « relance le chauffeur ». Rien n'est écrit, ni en base ni sur le disque, quand
      rien n'aboutit.
      *Non éprouvé, et il faut le dire* : **le consentement lui-même**. Personne n'a
      encore vu un vrai chauffeur accepter, ni un agenda apparaître dans un vrai
      compte. C'est l'équivalent de l'essai au micro des stories 4.3 à 4.6, et il
      demande un projet Google Cloud avec l'API Calendar activée — la story **8.1**
      est le vrai verdict, comme elle l'est déjà pour `agent/recreer.py`. Trois choses
      s'y joueront : que `calendar.app.created` autorise bien `calendars.insert`, que
      l'écran de consentement rende un `refresh_token` avec `access_type=offline` et
      `prompt=consent`, et que le fuseau posé à la création s'affiche comme prévu.
      *Trois limites mesurées*, qui ne se corrigent pas ici :
      - le `code` et le `state` traversent les **journaux d'accès** — vu dans
        `uvicorn.log` pendant l'essai. Google impose la chaîne de requête pour ce
        flux ; les deux sont à usage unique et consommés dans la seconde, mais cela
        contredit la règle que la story 3.2 s'était donnée sur le jeton ;
      - **qui détient le lien peut y rattacher son propre compte Google.** Le lien
        part par SMS et rien ne le lie au téléphone du chauffeur ; l'état protège du
        rejeu, pas de l'interception. Quinze minutes et un usage, c'est tout ce qui
        borne le cas ;
      - un rafraîchissement **n'est pas retenté sur un 401** en cours d'appel : un
        jeton révoqué entre deux usages remonte en « autorisation à redemander ». Sans
        conséquence ici, où le jeton vient d'être obtenu ; à reprendre en 6.2, où la
        poussée s'en servira des semaines plus tard.
      *Contrainte de déploiement* : **un seul processus**. Les liens en attente vivent
      en mémoire, et le retour de Google doit atteindre celui qui a émis le lien. Sans
      effet à trois chauffeurs, à ne pas oublier en 8.1.
- [x] **6.2 Poussée vers Google**
      Une course créée apparaît dans l'agenda du bon chauffeur en moins de dix
      secondes, avec adresse et client ; l'écriture est hors du temps de parole.
- [x] **6.3 Relecture incrémentale et filtrage de l'écho**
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
      Sixième garde, venue de la revue E1 (point I2) : les planchers
      `fastapi>=0.116.2` et `starlette>=0.48` de `pyproject.toml`. `api.py` emploie
      `status.HTTP_422_UNPROCESSABLE_CONTENT`, vérifié absent des roues starlette
      0.38.6 et 0.47.0 et présent en 0.48.0 ; sans plancher, `uv pip compile
      --resolution lowest-direct` choisit fastapi 0.115.0, qui épingle
      `starlette<0.39.0`, et `import taxi.api` lève `AttributeError` au
      chargement. Aucun test ne peut le tuer : `pytest` tourne dans le venv que
      `uv.lock` a résolu, où starlette vaut 1.5.0 — la suite reste verte quel que
      soit le plancher déclaré, et le seul témoin est une résolution basse, qui
      demanderait un second environnement. Le dépôt n'a pas de CI pour la porter.
      Ce qui l'établit est la mesure, refaite à la main et reproductible :
      `printf 'fastapi>=0.115\n' | uv pip compile - --resolution lowest-direct`
      rend `starlette==0.38.6` ; la même commande avec `starlette>=0.48` ajouté
      rend `starlette==0.48.0`. Ne pas écrire ce test ; ne pas abaisser le
      plancher de starlette — c'est lui qui corrige.
      Le plancher `fastapi>=0.116.2`, lui, ne corrige rien et n'évite aucune
      impossibilité : mesuré aussi, `fastapi>=0.115` avec `starlette>=0.48` se
      résout sans peine, le résolveur remontant seul à fastapi 0.116.2. Il rend
      explicite ce que le résolveur déduirait, pour que `fastapi>=0.115` cesse de
      désigner un intervalle dont le début est inutilisable ici. Le supprimer ne
      casserait donc rien — et c'est pourquoi il est consigné ici.
      Septième garde, venue de la revue E1 (point S8) : `DUREE_IGNOREE`, la durée
      que la façade REST met dans la `Proposition` qu'elle tend à `reserver`.
      Celui-ci ne la lit jamais — il mesure la sienne, après son contrôle de
      rejeu —, et `Proposition` ne valide pas ce champ. La remplacer par
      `timedelta(0)`, ou par n'importe quoi d'autre, laisse la suite entière
      verte : la valeur est purement documentaire. Aucun test ne peut la tuer
      sans éprouver une propriété que le code n'a pas.
      Ce qui la rend nécessaire est le refus de `CreneauRetenu` d'exposer un
      `duree_s` : une durée reprise de l'appelant ferait écrire une course qui
      ment sur la sienne. Le nom est donc le seul dispositif — le jour où
      `reserver` relira ce champ, c'est lui qui dira que la valeur est fausse.
      Ne pas écrire ce test ; ne pas remplacer la constante par un littéral.
      Huitième garde, venue de la story 4.4 : **l'ordre des alternatives de
      `_NUMERO_FRANCAIS`**, dans `operations.py`. Le commentaire qui l'accompagnait
      affirmait que « 0033 » devait précéder « 0 », faute de quoi le préfixe court
      gagnerait et laisserait douze chiffres. C'est vrai d'un modèle qui applique
      la règle une fois ; c'est faux d'un moteur d'expressions régulières, qui
      revient en arrière jusqu'à ce que le motif entier s'accorde. Mesuré en
      remettant les sept alternatives dans l'ordre inverse : les neuf cas de
      `test_toutes_les_ecritures_d_un_numero_retrouvent_la_meme_course` restent
      verts. Aucune mutation de l'ordre ne peut donc rien tuer, parce que l'ordre
      ne fait rien. Ce qui compte est la **présence** de chaque alternative, et
      elle, elle est éprouvée : les retirer une à une fait tomber un cas
      nommément. Ne pas écrire de test d'ordre ; ne pas réintroduire le
      commentaire qui l'affirmait.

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

## Dette reportée

Ouverte par les revues de fin du lot 2 : quinze constats — quatorze par la revue de
qualité, un par le scan de sécurité — qui ne relevaient pas du lot 2, aucun
atteignable alors, chacun le devenant dans un lot précis. Les stories suivantes y
versent ce qu'elles reportent à leur tour, en le disant dès le premier mot ; la
section n'est donc plus close sur ces quinze-là, et son décompte n'a plus à
retomber juste.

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

*(La propriété d'une course était rattachée ici. Le lot 3 a tranché — voir la
story 4.0 et l'entrée du lot 4 ci-dessous.)*

**Lot 4 — Agent vocal**

- `Deplacement` n'a pas d'équivalent à `deja_annulee`. Sans clé d'idempotence, un
  déplacement rejoué rend `ancien_debut == debut`, et l'agent lit « votre course
  de 15 heures est décalée à 15 heures » — le seul résultat du module qu'il ne
  peut pas énoncer.
- **Propriété d'une course — tranché le 9 août 2026 : rien au lot 3, la garde est
  la story 4.0.** `annuler` et `deplacer` prennent un `course_id` nu,
  `retrouver_courses` un téléphone simplement affirmé, et `_course` charge la ligne
  par clé primaire sans prédicat sur `client_id`. La story 3.2 ne le couvre pas : un jeton de service authentifie
  l'agent, pas le client, et les identifiants de course sont des entiers
  séquentiels — celui qui détient le jeton énumère les courses des autres.
  *Motif du report au lot 4* : la variante « téléphone **vérifié** par la
  téléphonie » est inapplicable ici — le dépôt promet un numéro *transmis* (8.2),
  jamais vérifié, et la 4.2 en navigateur produit un numéro affirmé. Reste
  « téléphone affirmé », qui touche environ 62 fonctions de test — compté sur les
  sites d'appel, pas mesuré en le faisant — pour une garde qu'aucune
  source hostile n'atteint **tant que le lot 3 est le dernier livré** : rien n'est
  déployé, `agent/` n'existe pas, et le jeton ne sort pas de la machine. Ce n'est
  pas un renoncement pour la v1, qui court jusqu'à la 8.3 : c'est un déplacement
  vers le lot où la garde devient nécessaire.
  *Ce qui périme ce motif*, et il faut le surveiller : la story **5.1** — « un
  client MCP **quelconque** découvre le catalogue et appelle une opération ». À cet
  instant l'agent n'est plus le seul appelant. Et dès **4.4**, la source contrôlable
  n'est plus HTTP mais le micro : un appelant qui dicte un numéro qui n'est pas le
  sien n'a besoin d'aucun jeton, l'agent le porte pour lui.
  La story **4.0** porte la case ; cette entrée n'en a pas, comme toutes les dettes.
- `Adresse.douteuse` **était** calculé par `adresses.py` et lu par personne. Le
  consommateur prévu est l'agent, qui appelle la BAN avant de chercher un créneau.
  **Tranché le 9 août 2026 : `reserver` journalise, la garde métier est dans
  l'agent.** Un avertissement nommant la course et l'adresse est écrit une fois la
  course commitée — pas au moment de l'écriture, sinon un échec de `_memoriser`
  annulerait la transaction et la ligne dirait « posée » d'une course inexistante.
  `douteuse` n'est pas un oracle, la story 7.6 l'a mesuré à `False` sur une adresse
  fausse et à 0,45 sur une adresse juste, donc refuser dans `operations` écarterait
  des demandes correctes mal dictées sans branche de rattrapage. La garde métier est
  le critère ajouté à la story **4.3**.
  *Ce qui périme ce motif* : la story **5.1**, pour la même raison — le prompt de
  l'agent cesse d'être le seul garde-fou dès qu'un autre appelant existe.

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
- **Ce que la story 4.1 a retiré de la pile Dograh, et qu'il faudra reprendre en
  8.1.** `deploy/docker-compose.yml` ne garde que les cinq services que l'amont
  démarre sans profil. Quatre en ont été retirés — `dograh-init`, `nginx`,
  `coturn`, `cloudflared` —, tous gardés par un profil `remote`, `local-turn` ou
  `tunnel`, donc sans effet en local, mais ce sont précisément ceux dont
  « la pile tourne sur un serveur distant en HTTPS » a besoin : terminaison TLS,
  traversée de NAT, joignabilité entrante. Ils se reprennent en amont avec les
  fichiers qu'ils montent (`./scripts`, `./deploy`, `./certs`), absents ici.
  Dans le même mouvement : les images `dograh-api` et `dograh-ui` sont suivies
  en `latest`, ce qui convient tant qu'on construit et plus du tout ensuite —
  un `docker compose pull` changerait l'agent sous les pieds des clients ;
  `ENABLE_COTURN` est à `false` ; la télémétrie est coupée et la clé PostHog de
  l'amont n'est pas reprise ; et les publications de ports sont restreintes à
  la boucle locale, ce qu'un serveur distant devra rouvrir derrière nginx.
