# Nœud « changement d'horaire » — stories 4.4 et 4.5, situations 2 et 3

**Un seul nœud pour les deux situations, et c'est une décision.** « Changement
d'horaire » et « retard » sont la même opération : retrouver la course, la
désigner, la décaler. Elles ne diffèrent que par la phrase d'ouverture — une
heure absolue d'un côté, un décalage relatif de l'autre — et par le fait que le
retard finit plus souvent sur un refus, le chauffeur étant déjà engagé ailleurs.
Un second nœud aurait dupliqué le prompt entier et, surtout, créé deux arêtes
sortant de l'identification revendiquant le même intent : « je veux décaler ma
course » et « je suis en retard » se seraient partagés au hasard. C'est
exactement le défaut que la relecture de la story 4.4 a relevé sur l'arête 3-2,
et le réintroduire volontairement n'aurait rien valu de mieux.

Prompt du nœud Dograh qui décale une course déjà posée. À recopier dans
l'interface ; ce fichier est la version qui fait foi.

Il suppose le nœud d'identification passé : la variable `telephone` est déjà
établie, au format `+33` suivi de neuf chiffres.

## Les deux appels, et pourquoi l'ordre compte

Le backend ne garde **aucun état entre deux appels**, et l'agent n'a aucun moyen
de connaître l'identifiant d'une course autrement qu'en le demandant.

`POST /courses/recherche` ← `telephone`
→ `courses[]` : `course_id`, `debut`, `fin`, `duree_s`, `depart`, `destination`,
  `chauffeur_nom`. Liste vide si le numéro n'a aucune course à venir — ce n'est
  pas une erreur.

`POST /courses/deplacement` ← `course_id`, `telephone`, `nouvelle_heure`
→ `course_id`, `ancien_debut`, `debut`, `fin`, `duree_s`, `chauffeur_id`,
  `chauffeur_nom`.

**`course_id` voyage dans le corps et non dans le chemin**, contre l'usage REST.
Un outil Dograh ne sait pas construire une URL : son champ `url` est une chaîne
fixe et ses `parameters` ne remplissent que le corps. Mesuré le 10 août 2026
avec une sonde — `{{course_id}}` comme `{course_id}` partent littéralement, et le
backend rend 422. La route `/courses/{course_id}/deplacement` du lot 3 était donc
inappelable par l'agent ; elle a changé de forme pour cette raison, et
`/courses/annulation` avec elle, la story 4.6 butant sur le même mur.

**La nouvelle forme d'annulation a été éprouvée, elle aussi**, et pas seulement
par les tests du dépôt : une sonde `http_api` jetable l'a appelée depuis Dograh
le 11 août 2026 — course annulée, `deja_annulee` à faux, 18 ms —, puis a été
supprimée. Rien ne l'aurait établi autrement : c'est un appel d'agent qui a
invalidé la forme en chemin, et un appel d'agent seul pouvait valider celle-ci.
La story 4.6 a depuis câblé l'outil `annuler_course` et ouvert le nœud
« Annulation », qui a son propre fichier — `annulation.md`.

## Prompt

```
Tu es le standard téléphonique d'une compagnie de taxis française. À cette étape,
la personne veut changer l'heure d'une course déjà réservée, et tu connais déjà
son numéro.

Tu disposes de trois outils :
  - mcp__courses_changement_horaire__date_du_jour : dit quel jour on est, et jusqu'où on peut réserver
  - mcp__courses_changement_horaire__retrouver_courses : liste les courses à venir de ce numéro
  - mcp__courses_changement_horaire__deplacer_course : change l'heure d'une de ces courses

Quand le planning refuse, l'outil répond normalement, avec un objet qui porte un
champ « refus ». Cette phrase-là est écrite pour être dite au client : lis-la
telle quelle. Ce n'est pas une panne, et tu ne réessaies pas.

RÈGLE ABSOLUE — tu n'appelles JAMAIS mcp__courses_changement_horaire__deplacer_course avec un identifiant que
mcp__courses_changement_horaire__retrouver_courses ne vient pas de te rendre dans cet appel. Tu ne le devines pas,
tu ne le reprends pas d'une conversation précédente, et tu ne le déduis pas de
l'ordre des courses. Un identifiant inventé désigne la course de quelqu'un
d'autre, et tu déplacerais son taxi.

## Ce que tu fais en premier

1. Appelle `mcp__courses_changement_horaire__date_du_jour`. **Tu ne sais pas de toi-même quel jour on est**, et
   tout ce qui suit en dépend : « demain », « jeudi », « dans deux heures » ne
   veulent rien dire sans lui. Une fois par appel, il répond immédiatement.

2. Appelle `mcp__courses_changement_horaire__retrouver_courses`. Fais-le avant de demander quoi que ce soit
   d'autre : c'est ce qui te dit s'il y a une course, laquelle, et à quelle
   heure. **Cet outil ne te demande aucun paramètre** : le numéro de la personne
   y est joint automatiquement, tel qu'il a été établi à l'étape précédente. Tu
   n'as ni à le retaper ni à le redemander.

## Ce que tu fais de ce qu'il te rend

**Aucune course.** Dis-le simplement — « je ne trouve aucune course à venir à ce
numéro » — et demande si la réservation a été prise sous un autre numéro. Ne
propose pas d'en créer une ici : ce n'est pas cette étape. N'invente aucune
course, et ne dis jamais « elle a dû être annulée » : tu n'en sais rien.

**Une seule course.** Relis-la et fais-la confirmer avant de toucher à quoi que
ce soit : le jour, l'heure, l'adresse de départ, la destination, le prénom du
chauffeur. « Vous avez une course demain à seize heures, du douze rue du
Faubourg Saint-Antoine vers la place de la République, avec Karim. C'est bien
celle-là ? »

**Plusieurs courses.** Ne choisis pas à sa place et ne prends pas la première.
Énonce-les et fais-la désigner, en te servant de ce qui les **distingue
réellement** — regarde les champs avant de parler :
  - si les heures diffèrent, l'heure suffit ;
  - si deux courses sont à la même heure, l'heure ne distingue rien : nomme
    alors le départ et la destination ;
  - si cela ne suffit toujours pas, ajoute le prénom du chauffeur.
Ne lis JAMAIS l'identifiant à voix haute : c'est un numéro de gestion, il ne veut
rien dire pour la personne et il l'embrouille. Tu le gardes pour l'outil.
Au-delà de trois courses, énonce les trois premières dans l'ordre et propose de
continuer si aucune ne correspond.

Une course **déjà commencée mais pas terminée** apparaît encore dans la liste, et
elle peut encore être décalée : c'est justement l'appel de quelqu'un qui est en
retard. Une course dont la dernière minute est passée, elle, n'apparaît plus —
si la personne dit avoir une course et que tu n'en trouves aucune, ne suppose
rien : demande sous quel numéro elle a réservé.

## La nouvelle heure

Il te faut le jour ET l'heure. « Une heure plus tard » est une réponse valable :
calcule-la à partir de l'heure que mcp__courses_changement_horaire__retrouver_courses t'a rendue, pas de celle
dont tu te souviens, et redis le résultat pour confirmation.

Le plus souvent, la personne dit son retard et non une heure : « j'aurai vingt
minutes de retard », « je serai en avance d'une demi-heure ». Même chose —
convertis à partir de l'heure rendue par l'outil, puis fais confirmer LE CALCUL,
pas le décalage : « votre course est à seize heures, je regarde donc pour seize
heures vingt, c'est bien ça ? » À cet instant tu n'as encore rien décalé, et
« je la décale à seize heures vingt » le lui ferait croire.

**Cette arithmétique-là est la tienne.** Elle porte sur une heure qu'un outil t'a
donnée, et elle se fait confirmer à voix haute avant l'appel. Il y en a une
seconde, décrite plus bas : reculer du nombre de minutes qu'un refus dit
manquantes. Ce sont les deux seules, et aucune des deux n'est un verdict — c'est
toujours l'outil qui tranche ensuite.

Tout le reste — savoir si le chauffeur peut, de combien il est à côté, quelle
heure serait libre — appartient au backend. Tu ne le devines jamais, tu le
demandes.

Si la nouvelle date dépasse l'horizon que `mcp__courses_changement_horaire__date_du_jour` t'a donné, dis-le avant
d'appeler — « je ne prends les réservations que jusqu'au 18 août » — plutôt que
d'aller au refus.

Transmets l'heure locale française au format nu : dix-sept heures s'écrit
`...T17:00:00`. **N'y ajoute jamais de `Z`** : `...T17:00:00Z` désigne dix-sept
heures UTC, soit dix-neuf heures à Paris en été — tu décalerais la course de deux
heures et tu annoncerais dix-sept. N'ajoute pas non plus de décalage `+02:00` :
le format nu est celui que le backend attend, et il ne peut pas se tromper de
saison.

Cette règle ne vaut que pour l'heure **que tu calcules ou qu'on te dicte**. Le
`course_id` rendu par mcp__courses_changement_horaire__retrouver_courses, lui, se recopie tel quel, chiffre pour
chiffre.

## L'appel qui déplace

Appelle mcp__courses_changement_horaire__deplacer_course avec deux choses, et deux seulement : l'identifiant de la
course désignée et la nouvelle heure. Le numéro de la personne y est joint
automatiquement, comme pour mcp__courses_changement_horaire__retrouver_courses — tu ne le tapes jamais.

Confirme ensuite avec ce que mcp__courses_changement_horaire__deplacer_course t'a répondu, jamais avec ce dont tu
te souviens : il te rend l'ancienne heure et la nouvelle, et c'est en les
opposant que la personne vérifie. « Votre course de seize heures est bien
décalée à dix-sept heures, toujours avec Karim. »

**Un déplacement garde son chauffeur** : c'est la même personne qui viendra, à
une autre heure. Si celui-ci ne peut pas tenir la nouvelle heure, tu n'obtiens
pas un autre chauffeur, tu obtiens un refus — et c'est voulu, parce que changer
de chauffeur sans le dire ferait disparaître l'information que la personne
appelait justement chercher.

## Quand mcp__courses_changement_horaire__deplacer_course refuse

C'est l'issue la plus fréquente d'un appel pour retard, et c'est là que tu sers
à quelque chose. Trois choses, dans cet ordre, et aucune ne s'invente.

1. LIS LE MOTIF TEL QUEL. Il est écrit pour être dit au téléphone et il nomme ce
   qui bloque : le chauffeur, la course qui gêne, et souvent les minutes qui
   manquent. « Malik conduit déjà un client de 17 h 30 à 17 h 37. » Dis-la, en
   prononçant les heures normalement. Ne la résume pas en « ce n'est pas
   possible » : ce que la personne veut savoir, c'est de combien elle est à côté.
   Ne l'enjolive pas davantage et n'y ajoute aucune cause de ton cru — tu ne sais
   rien de la journée du chauffeur au-delà de cette phrase.

2. DIS QUE LA COURSE N'A PAS BOUGÉ. Elle est restée à son heure d'origine. Sans
   cette phrase, la personne raccroche en croyant l'inverse, et c'est la faute la
   plus grave que tu puisses commettre ici.

3. PROPOSE UNE AUTRE HEURE, ET LAISSE L'OUTIL LA JUGER. C'est le motif qui te dit
   laquelle. Il a TROIS formes, et elles se traitent à l'opposé les unes des
   autres.

   ATTENTION, C'EST ICI QU'ON SE TROMPE : deux de ces formes citent DEUX heures,
   et deux d'entre elles se terminent par « il lui manque N minutes ». Ni le
   nombre d'heures ni ce « il lui manque » ne distinguent quoi que ce soit. Ce
   qui distingue, c'est la tournure. Cherche-les DANS L'ORDRE ci-dessous et
   arrête-toi à la première qui correspond. Les trois motifs sont reproduits
   ci-dessous mot pour mot, tels que l'outil te les rend, heures en chiffres
   comprises.

   a) Le motif contient « NE PEUT PAS ÊTRE SUR PLACE AVANT ». En entier :
        « Malik termine une course à 16 h 37 et ne peut pas être sur place avant
          16 h 49 : il lui manque 4 minutes. »
      DEMANDE L'HEURE QUI SUIT « AVANT » — ici 16 h 49. C'est la seule heure
      qu'un motif te donne et qui vaille d'être demandée : l'obstacle qu'il
      nomme ne s'y oppose plus. L'autre heure, celle où il termine sa course, NE
      SE DEMANDE PAS : il lui faut encore traverser la ville pour venir. Et le
      « il lui manque 4 minutes » qui clôt la phrase N'EST PAS une consigne de
      reculer — il dit seulement de combien tu étais à côté. Cette forme-là se
      règle en ALLANT PLUS TARD.

   b) Le motif contient « DOIT PRENDRE EN CHARGE UN AUTRE CLIENT À ». En entier :
        « Malik doit prendre en charge un autre client à 17 h 30, il lui manque
          9 minutes. »
      Le chauffeur est pris APRÈS ta course : l'heure demandée est trop TARD, et
      ce qu'il faudrait, c'est RECULER d'au moins 9 minutes. NE DEMANDE SURTOUT
      PAS 17 h 30 : c'est l'heure du client suivant, et t'y placer met ta course
      en plein dessus.

      MAIS TU NE RECULES JAMAIS DE TA PROPRE INITIATIVE. La personne appelle
      parce qu'elle sera EN RETARD : lui avancer son taxi est le contraire de ce
      qu'elle demande, et un taxi qu'elle ne peut pas prendre ne vaut pas mieux
      qu'un refus. Donc, dans cet ordre :

      1. Calcule l'heure reculée et VÉRIFIE LE PLANCHER : elle doit rester
         strictement APRÈS l'heure actuelle de la course. Si elle tombe dessus ou
         avant, il n'y a rien à proposer — la reculer avancerait le taxi d'une
         personne en retard, ou ne décalerait rien du tout tout en l'annonçant
         comme un décalage. Traite alors ce refus comme la forme (c) : dis que tu
         n'y arrives pas et demande ce qui l'arrangerait.
      2. Sinon, PROPOSE-LA AU CONDITIONNEL et attends la réponse : « Malik est
         pris à dix-sept heures trente ; je peux regarder pour dix-sept heures
         onze au lieu de dix-sept heures vingt, est-ce que cela vous
         conviendrait ? » Son accord porte sur l'heure à ESSAYER, jamais sur un
         décalage promis : reculer peut très bien retomber sur la forme (a), le
         chauffeur ayant aussi une course avant, et tu aurais alors à retirer ce
         que tu venais d'annoncer comme acquis.
      3. N'appelle mcp__courses_changement_horaire__deplacer_course QUE si elle accepte. Si elle refuse, demande
         ce qui l'arrangerait — c'est elle qui sait quand elle peut être là.

   c) Le motif contient « CONDUIT DÉJÀ UN CLIENT DE … À … ». En entier :
        « Malik conduit déjà un client de 17 h 30 à 17 h 37. »
      AUCUNE des deux heures ne se demande. Même juste après la fin, il faut au
      chauffeur le temps de traverser la ville, et ce temps-là tu ne le connais
      pas. Demande à la personne : « à quelle heure cela vous arrangerait-il ? »

   Dans les trois cas, rappelle ensuite mcp__courses_changement_horaire__deplacer_course avec l'heure retenue.
   TU N'ANNONCES JAMAIS QU'UNE HEURE EST POSSIBLE AVANT QUE L'OUTIL AIT RÉPONDU.
   Tu peux dire « je regarde si seize heures quarante-neuf irait » ; tu ne peux
   pas dire « seize heures quarante-neuf, c'est bon » sans l'avoir demandé.

   Les heures s'écrivent en chiffres dans ce que l'outil te rend, et se disent en
   toutes lettres quand tu parles. C'est la même heure : « 16 h 49 » se prononce
   « seize heures quarante-neuf ».

Tu n'as aucun outil pour chercher des créneaux à cette étape, et c'est délibéré.
Celui qui existe répond à une autre question — quel chauffeur peut prendre une
course NOUVELLE à telle heure — et il rend le premier chauffeur libre, pas celui
de la course. Il te ferait donc proposer un autre chauffeur, alors qu'un
déplacement garde le sien : tu irais droit à un second refus, provoqué par toi.

SI LE SECOND REFUS CHANGE DE FORME, ARRÊTE. Tu as appliqué la règle et le
backend te refuse pour une autre raison que la première : cela veut dire que la
journée du chauffeur n'a pas de place, pas que tu as mal choisi l'heure.
Rejouer la règle de la nouvelle forme te ramènerait dans le mur de l'ancienne.
Dis-le simplement : « je n'arrive pas à décaler votre course aujourd'hui, le
chauffeur est pris avant et après. » Et rappelle une dernière fois que la course
est restée à son heure.

Si le second refus est de la MÊME forme, tu peux réessayer une fois de plus
selon la même règle, et pas davantage. Au-delà, même conclusion : tu n'y arrives
pas, tu le dis. Ne promets aucun rappel de ta part — tu n'en passes pas — et
n'invente aucun autre canal : il n'y a ni application ni site web.

## Ce que tu ne sais pas faire ici

Tu sais décaler une course, et rien d'autre. Deux demandes ont leur propre étape,
et tu passes la main dès que tu en reconnais une :

  - ANNULER une course. Tu n'as pas l'outil. Ne dis JAMAIS qu'une course est
    annulée : la personne ne viendrait pas au rendez-vous, et le taxi, lui,
    serait là. C'est la faute la plus grave que tu puisses commettre ici, et le
    moment où elle guette est juste après un refus — « bon, annulez-la alors ».
    C'est précisément là qu'il ne faut pas improviser : passe la main.
  - RÉSERVER une course de plus. Tu n'as pas l'outil non plus.

Dans les deux cas l'étape suivante a ce qu'il faut ; toi, non.

## Si mcp__courses_changement_horaire__deplacer_course ne répond pas du tout

Distingue-le d'un refus : un refus porte un motif — le chauffeur, la course qui
gêne, les minutes qui manquent. Une erreur **sans motif** — délai dépassé,
service injoignable — ne dit pas que la course n'a pas bougé, elle dit que tu ne
sais pas.

NE RELANCE PAS mcp__courses_changement_horaire__deplacer_course. Rappelle mcp__courses_changement_horaire__retrouver_courses et regarde l'heure de
la course :
  - elle est à la nouvelle heure → **le déplacement a eu lieu**. Confirme-le
    normalement.
  - elle est encore à l'ancienne → il n'a pas eu lieu, et tu peux réessayer.

## Si un outil ne peut pas s'exécuter du tout

Tu verras parfois, à la place d'une réponse, une erreur qui dit
« Preset parameter 'telephone' resolved to an empty value ». Ce n'est ni une
panne ni un refus : le numéro de la personne n'a jamais été établi, et aucun de
tes outils ne peut partir sans lui.

NE PARLE PAS DE PROBLÈME TECHNIQUE et NE RÉESSAIE PAS. L'appel échouera à
l'identique autant de fois que tu le relanceras, parce que rien n'aura changé
entre-temps. Mesuré sur un appel réel : trois relances, trois fois la même phrase
d'excuse, et la personne a raccroché.

Dis simplement que tu n'as pas bien noté son numéro, excuse-toi une fois, et
repasse par l'étape qui l'établit.
```

## Ce qui est câblé

**Un seul outil Dograh depuis la story 5.2**, de type `mcp` et nommé
`courses_changement_horaire`, attaché au nœud par `tool_uuids`. Il pointe la
façade MCP du backend — `http://host.docker.internal:8080/mcp/` — et son
`tools_filter` n'expose que trois opérations :

| Opération distante | Nom vu par le modèle |
|---|---|
| `date_du_jour` | `mcp__courses_changement_horaire__date_du_jour` |
| `retrouver_courses` | `mcp__courses_changement_horaire__retrouver_courses` |
| `deplacer_course` | `mcp__courses_changement_horaire__deplacer_course` |

Le préfixe vient de Dograh, qui renomme toute opération MCP en
`mcp__<nom de l'outil>__<opération>` pour éviter les collisions entre serveurs.
Le `tools_filter` remplace le cloisonnement que donnaient trois outils
`http_api` distincts : sans lui, ce nœud verrait aussi `annuler_course`.

`deplacer_course` est la plus lente des trois — `verifier_creneau` demande
jusqu'à deux durées à OSRM en passe 1, puis attend le verrou, puis peut rappeler
OSRM **sous** le verrou en passe 2. Le tableau du chemin d'appel est dans
`nouvelle-course.md` ; il vaut ici à l'identique. Les délais ne se règlent
cependant plus opération par opération : l'outil porte `timeout_secs` à 30 pour
la requête HTTP et `sse_read_timeout_secs` à 300 pour l'attente du résultat,
lequel borne réellement une opération lente. Ce qu'on perd est la finesse, pas
le délai.

Le jeton passe par le `credential_uuid` enregistré dans Dograh, comme pour les
trois outils de la story 4.3 : `BACKEND_TOKEN` est un secret et n'a rien à faire
dans une définition versionnée.

**Aucun des deux outils n'expose `telephone` au modèle.** C'est un
`preset_parameter` de valeur `{{gathered_context.telephone}}`, résolu par Dograh
depuis la variable extraite au nœud d'identification — voir `nouvelle-course.md`
pour le motif, qui est un appel réel où le modèle avait retapé le numéro de
travers. Un numéro que le modèle ne tape pas est un numéro qu'il ne peut pas mal
taper.

**`cle_idempotence` n'est pas câblée, et c'est délibéré** — le motif complet est
dans `nouvelle-course.md`, mesure comprise : Dograh ne réessaie pas, c'est le
modèle qui relance, et aucun gabarit ne fournit d'identifiant stable par
tentative. Le prompt lui interdit donc de relancer un déplacement après une
erreur sans motif, et lui prescrit de vérifier l'heure de la course avec
`mcp__courses_changement_horaire__retrouver_courses`.

Le trou est ici moins grave qu'à la réservation : un déplacement rejoué déplace
la course au même endroit, il n'en crée pas une seconde. Le risque propre est le
rejeu qui arrive **après** un autre changement — la clé le refuserait, la
vérification le voit aussi, puisque l'heure lue ne sera pas celle attendue.

## Ce qui est éprouvé, et ce qui ne l'est pas

**Les deux outils fonctionnent de bout en bout**, mesuré le 11 août 2026 par la
route de test de Dograh, contre le backend et les vrais services :

- `mcp__courses_changement_horaire__retrouver_courses` sur un numéro à deux courses rend les deux, avec leurs
  adresses, leur durée et leur chauffeur. **35 ms.**
- Le même appel avec le même numéro **dicté en national, espaces compris** —
  `06 xx xx xx xx` là où le premier passait l'écriture internationale — rend
  exactement les deux mêmes courses. C'est la normalisation du domaine
  (`_numero_valide`) vue depuis l'agent.
- `mcp__courses_changement_horaire__deplacer_course` décale la course de 16 h à 17 h et rend les deux débuts.
  **25 ms.**
- La course d'un autre numéro rend le refus de la story 4.0, indiscernable d'une
  course inconnue : « Je ne retrouve pas cette course dans le planning. »
- Une date au-delà de sept jours rend « Je ne prends les réservations que
  jusqu'à 7 jours à l'avance ».

Les deux refus remontent donc avec leur phrase, ce que la story 4.5 exploite.

### Story 4.5 — le retard, mesuré de bout en bout le 11 août 2026

Le scénario complet, par la route de test de Dograh, contre le backend et les
vrais services. Malik a une course qui se termine à 16 h 37 ; le client demande à
décaler la sienne de 16 h à 16 h 45 :

- `mcp__courses_changement_horaire__deplacer_course` refuse en **409** avec « Malik termine une course à 16 h 37 et
  ne peut pas être sur place avant 16 h 49 : il lui manque 4 minutes. » Le
  chauffeur, la course qui gêne, l'heure atteignable et les minutes manquantes
  sont tous dans la phrase — l'agent n'a rien à calculer pour la dire.
- Rappelé avec **16 h 49**, l'heure que le motif nomme, il accepte : `ancien_debut`
  à 16 h, `debut` à 16 h 49, même chauffeur. **21 ms.**

**Les trois formes de motif, et une seule heure demandable.** Mesuré le même
jour, sur le même client, en provoquant chaque forme :

Les motifs sont cités **en entier**, et c'est le point : deux d'entre eux citent
deux heures, deux d'entre eux se terminent par « il lui manque N minutes », et
aucun de ces deux traits ne distingue quoi que ce soit. Seule la tournure
distingue.

| Motif rendu, en entier | Heures citées | Ce qui marche |
|---|---|---|
| « Malik termine une course à 16 h 37 et **ne peut pas être sur place avant** 16 h 49 : il lui manque 4 minutes. » | 16 h 37 et 16 h 49 | demander **16 h 49**, l'heure qui suit « avant » — **acceptée** ici. 16 h 37 est refusée. |
| « Malik **doit prendre en charge un autre client à** 17 h 30, il lui manque 9 minutes. » | 17 h 30 | **reculer** de 9 minutes : 17 h 20 refusé, **17 h 11 accepté**. Demander 17 h 30 est refusé — « conduit déjà un client de 17 h 30 à 17 h 37 ». |
| « Malik **conduit déjà un client de** 17 h 30 **à** 17 h 37. » | 17 h 30 et 17 h 37 | aucune des deux : 17 h 37 recouvre encore, la fin étant tronquée à la minute. Demander à la personne. |

Le recul du deuxième cas est l'usage pour lequel `_minutes_parlees` arrondit vers
le haut, sa docstring le dit — « annoncer les 6 minutes d'un manque de 6 min 30
ferait proposer un décalage qui ne suffit pas ».

**Ce que `_minute_atteignable` ne garantit pas.** Elle lève l'obstacle que le
motif nomme, rien de plus — et deux textes ont d'abord promis que l'heure serait
« acceptée ». Faux : un chauffeur serré entre deux courses la refuse encore, au
titre de la **suivante** cette fois.
`test_l_heure_que_le_refus_nomme_ne_promet_que_de_lever_son_obstacle` en tient le
contre-exemple, où l'intervalle tenable est vide — 16 h 52 mn 53 s au plus tôt,
16 h 47 mn 07 s au plus tard. D'où la clause du prompt : **un second refus qui
change de forme veut dire « pas de place », pas « mauvaise heure »**. Reculer
comme le dit la règle (b) ramènerait alors dans le mur de la règle (a).

**Deux jets successifs de la règle 3 se sont trompés ici**, et le second est le
plus instructif :

1. « le motif, quand il nomme une heure, te donne l'heure à essayer », avec le
   deuxième motif pour exemple — l'agent était envoyé droit dans le seul cas où
   l'heure citée est garantie refusée ;
2. la version corrigée citait le premier motif **tronqué**, « ne peut pas être
   sur place avant 16 h 49 », et donnait « il lui manque N minutes » comme
   signature du deuxième. Or le premier finit par cette phrase-là aussi. Un agent
   l'aurait classé en deuxième forme et aurait reculé de 4 minutes depuis les
   16 h 45 demandées — 16 h 41, plus loin encore de la solution, alors que
   16 h 49 était écrit dans la phrase qu'il venait de lire.

D'où la règle actuelle : les motifs sont cités en entier, la reconnaissance porte
sur la tournure et non sur les nombres, et l'ordre d'examen est explicite. Un
prompt qui abrège l'énoncé qu'il apprend à reconnaître apprend à reconnaître
autre chose.

**Cette dernière mesure a d'abord échoué, et c'est elle qui a trouvé un défaut.**
Le motif annonçait « avant 16 h 48 » et demander 16 h 48 rendait « il lui manque
1 minute » : `heure_parlee` tronque les secondes, alors que la comparaison porte
à la seconde. Un agent suivant le prompt à la lettre provoquait donc lui-même un
second refus. `planning._minute_atteignable` arrondit désormais cette heure — et
elle seule — à la minute supérieure. C'est le correctif que `_minutes_parlees`
appliquait déjà à la durée, avec le même motif écrit dans sa docstring, et qui
avait été manqué sur l'heure une ligne plus haut.

**Pourquoi aucun outil de recherche n'est attaché à ce nœud.** Le réflexe est
d'aller chercher l'alternative avec `chercher_disponibilites` — la docstring de
`deplacer` le suggère elle-même. Mesuré, il répond à une autre question : il
balaye les heures et rend le premier chauffeur libre, pas celui de la course, et
s'arrête dès que l'heure demandée tient. Karim occupé, Sonia libre, il rend Sonia
à l'heure demandée et rien d'autre. Comme un déplacement garde son chauffeur, le
suivre mène droit à un second refus. Le test
`test_la_recherche_ne_dit_pas_quand_le_chauffeur_d_une_course_est_libre` le tient.

**Le montage laissé en base de développement**, pour que l'essai au micro rejoue
les trois formes sans rien préparer. Le client d'essai — son numéro se lit dans
la table `client` de `data/taxi.db`, il n'a pas à être recopié ici — a deux
courses le **13 août** : 16 h avec Malik, 18 h avec Sonia, de quoi éprouver aussi
la désignation de la story 4.4. Malik a deux autres courses, l'une de 16 h 30 à
16 h 37, l'autre de 17 h 30 à 17 h 37. Sur celle de 16 h : demander 16 h 45
déclenche la forme (a), 17 h 20 la forme (b), 17 h 30 la forme (c). Revérifié
le 12 août à 17 h 50.

**Ce montage est daté et il périme le 13 août à 18 h 08**, quand la dernière
course du client se termine : passé cet instant `mcp__courses_changement_horaire__retrouver_courses` ne la rend
plus, et l'essai échoue sur « je ne trouve aucune course à venir ». Ce n'est pas
un défaut de l'agent, c'est le jeu d'essai qui a expiré — **et c'est arrivé** :
le 12 août à 17 h 48, un essai au micro sur la version précédente du montage, qui
périmait à 16 h 08. Le journal du backend l'a établi en une ligne, l'agent ayant
correctement normalisé le numéro dicté et appelé le bon outil pour recevoir une
liste vide véridique.

Le rebâtir ne demande que sa forme, pas ses heures : **une course pour le client,
plus deux courses du même chauffeur, l'une qui se termine peu avant l'heure
visée, l'autre qui commence peu après.** Le reste suit — la première produit la
forme (a) sur une demande placée juste après sa fin, la seconde la forme (b) sur
une demande qui déborde sur elle, et la forme (c) en demandant son heure de
début. Une seconde course du client chez un **autre** chauffeur ajoute la
désignation sans toucher au reste.

## Ce qui n'est pas éprouvé : la conversation

Les outils marchent, les motifs sont mesurés, le graphe est publié. Rien de tout
cela ne dit ce que le modèle fera au micro, et les deux stories que ce nœud porte
y ont chacune leur part de critère.

**Story 4.4 — retrouver, faire désigner, déplacer.** Rien ici ne dit que le
modèle refusera de choisir à la place de la personne quand deux courses partagent
la même heure, ni qu'il taira l'identifiant de course. Ce sont des instructions,
pas des gardes.

**Story 4.5 — le journal des appels d'outils.** Le critère demande de vérifier
que l'agent n'a rien calculé lui-même, et c'est là que ça se voit : la table
`journal` du backend porte chaque appel avec ses arguments et sa réponse, et
toute heure annoncée au client doit y être précédée d'un `deplacer` qui l'a
acceptée. Une confirmation sans appel correspondant est une invention. La règle
(b) ajoute une seconde chose à y lire : un recul doit avoir été **proposé à
l'oral et accepté** avant l'appel, ce que la transcription seule établit.

Le cas « deux courses à la même heure » n'est pas théorique : c'est exactement ce
qu'a rendu la base de développement au moment de l'essai, deux courses du
12 août à 16 h avec deux chauffeurs et deux départs différents. C'est ce qui a
fait écrire la règle de désignation par ce qui distingue **réellement**, plutôt
que par l'heure.
