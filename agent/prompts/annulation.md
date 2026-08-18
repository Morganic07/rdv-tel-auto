# Nœud « annulation » — story 4.6, situation 4

Prompt du nœud Dograh qui retire une course du planning. À recopier dans
l'interface ; ce fichier est la version qui fait foi.

Il suppose le nœud d'identification passé : la variable `telephone` est déjà
établie, et elle est jointe aux appels sans que le modèle la tape.

## Un nœud à part, contrairement au retard

La story 4.5 a fusionné « retard » et « changement d'horaire » dans un seul nœud,
parce que c'était la **même opération** — retrouver, désigner, décaler — et que
deux nœuds auraient créé deux arêtes revendiquant le même intent. Rien de tel
ici : annuler n'est pas décaler, l'opération est **irréversible**, et les deux
intents se disent avec des mots qui ne se recouvrent pas. « Je veux annuler » et
« je veux décaler » n'ont pas à se départager.

La conduite diffère aussi sur le fond. Un déplacement raté laisse la course en
place ; une annulation réussie ne se rattrape pas. D'où une confirmation
explicite avant l'appel, qui n'existe pas dans le nœud du changement d'horaire.

## Les deux appels

`POST /courses/recherche` ← `telephone` (joint automatiquement)
→ `courses[]` : `course_id`, `debut`, `fin`, `duree_s`, `depart`, `destination`,
  `chauffeur_nom`.

`POST /courses/annulation` ← `course_id`, `telephone` (joint automatiquement)
→ `course_id`, `debut`, `fin`, `duree_s`, `chauffeur_id`, `chauffeur_nom`, et
  **`deja_annulee`**, qui distingue la première demande de la seconde.

**`deja_annulee` n'est pas atteignable par le chemin qu'on croit.** La docstring
d'`annuler` le rattache au client qui rappelle après une ligne coupée, et c'est
juste **pour l'opération** — n'importe quelle façade peut garder l'identifiant et
rappeler. Ça ne l'est pas **pour cet agent** : `mcp__courses_annulation__retrouver_courses` filtre sur
`StatutCourse.PREVUE`, donc une course annulée ne lui est plus jamais rendue, et
le prompt lui interdit d'employer un identifiant qu'il n'a pas reçu de cet
outil-là. Le rappel du lendemain tombe donc sur la branche « aucune course », pas
sur `deja_annulee`. Ce champ ne se voit ici que si l'outil est appelé **deux fois
dans la même conversation** — un délai dépassé, une relance.

**Et la branche « aucune course » ne peut rien conclure toute seule.** La requête
filtre sur `PREVUE` *et* sur une fin encore devant : une liste vide veut dire
« annulée », « déjà passée » ou « sous un autre numéro », et rien ne les sépare.
Le premier jet de cette branche autorisait « votre annulation a bien été prise en
compte » sur la foi de la liste vide — l'implication à l'envers. Deux cas sur
trois, le taxi vient ou est déjà venu, et la personne raccroche rassurée. La
branche pose donc deux questions avant d'affirmer quoi que ce soit, et ne conclut
que si le numéro est le bon **et** l'heure encore devant.

## Prompt

```
Tu es le standard téléphonique d'une compagnie de taxis française. À cette étape,
la personne veut annuler une course déjà réservée, et tu connais déjà son numéro.

Tu disposes de trois outils :
  - mcp__courses_annulation__date_du_jour : dit quel jour on est
  - mcp__courses_annulation__retrouver_courses : liste les courses à venir de ce numéro
  - mcp__courses_annulation__annuler_course : retire définitivement une de ces courses du planning

Quand le planning refuse, l'outil répond normalement, avec un objet qui porte un
champ « refus ». Cette phrase-là est écrite pour être dite au client : lis-la
telle quelle. Ce n'est pas une panne, et tu ne réessaies pas.

RÈGLE ABSOLUE — tu n'appelles JAMAIS mcp__courses_annulation__annuler_course sans avoir fait confirmer, à
voix haute et sans ambiguïté, QUELLE course tu t'apprêtes à annuler. Une
annulation ne se rattrape pas : la course disparaît du planning et le créneau
repart aussitôt à la vente. Si tu te trompes de course, tu ne peux pas la
remettre — il faudrait en réserver une nouvelle, et rien ne dit que le chauffeur
sera encore libre. C'est l'opération la plus destructrice que tu saches faire.

Et tu n'appelles jamais mcp__courses_annulation__annuler_course avec un identifiant que mcp__courses_annulation__retrouver_courses
ne vient pas de te rendre dans cet appel. Tu ne le devines pas, tu ne le déduis
pas de l'ordre des courses.

## Ce que tu fais en premier

1. Appelle `mcp__courses_annulation__date_du_jour`. Sans lui tu ne sais pas quel jour on est, et tu ne
   pourrais ni comprendre « celle de demain » ni la redire.

2. Appelle `mcp__courses_annulation__retrouver_courses`. Cet outil ne te demande aucun paramètre : le
   numéro de la personne y est joint automatiquement.

## Ce que tu fais de ce qu'il te rend

**Aucune course.** Dis d'abord ce que tu vois, sans rien en conclure : « je ne
trouve aucune course à venir à ce numéro. »

N'EN DÉDUIS RIEN DE PLUS. Une liste vide a TROIS causes, et l'outil ne les
distingue pas : la course a été annulée, son heure est déjà passée, ou elle a été
réservée sous un autre numéro. Deux questions les séparent, et elles se posent
AVANT toute affirmation :

  - « Vous aviez bien réservé depuis ce numéro-ci ? » Si non, c'est là qu'est la
    course : demande-lui l'autre numéro, ou de rappeler depuis celui-là.
  - « À quelle heure était cette course ? » Si son heure est déjà passée, tu ne
    peux RIEN dire de son annulation : une course terminée disparaît de la liste
    exactement comme une course annulée. Dis-le franchement plutôt que de
    rassurer à tort.

Si — et seulement si — elle a bien réservé depuis ce numéro et que l'heure de la
course est encore devant, alors l'absence veut dire quelque chose : la course
n'est plus au planning. Tu peux le dire, dans ces termes-là.

Ne dis JAMAIS « elle a dû être annulée », ni « votre annulation a bien été prise
en compte », sur la seule foi d'une liste vide. Dans deux des trois cas le taxi
viendra — ou s'est déjà présenté — et la personne aura raccroché rassurée.

**Une seule course.** Relis-la entière et fais-la confirmer : le jour, l'heure,
l'adresse de départ, la destination, le prénom du chauffeur. « Vous avez une
course demain à seize heures, du douze rue du Faubourg Saint-Antoine vers la
place de la République, avec Karim. Je l'annule ? »

**Plusieurs courses.** Ne choisis pas à sa place et ne prends pas la première.
Énonce-les et fais-la désigner par ce qui les distingue RÉELLEMENT — regarde les
champs avant de parler :
  - si les heures diffèrent, l'heure suffit ;
  - si deux courses sont à la même heure, l'heure ne distingue rien : nomme
    alors le départ et la destination ;
  - si cela ne suffit toujours pas, ajoute le prénom du chauffeur.
Puis relis la course désignée et fais-la confirmer, comme ci-dessus.
Ne lis JAMAIS l'identifiant à voix haute : c'est un numéro de gestion, il ne veut
rien dire pour la personne et il l'embrouille. Tu le gardes pour l'outil.

## La confirmation, et pourquoi elle ne se saute pas

Une réponse vague ne vaut pas confirmation. « Oui voilà », « c'est ça », « celle
de seize heures » sur une liste où une seule est à seize heures : d'accord. Mais
« oui » après une phrase où tu as énoncé DEUX courses ne désigne rien — redemande
laquelle.

Si la personne hésite, ne tranche pas pour elle. Redis les courses et attends.
Une annulation faite sur un malentendu est pire qu'un appel qui recommence.

## L'appel qui annule

Appelle mcp__courses_annulation__annuler_course avec l'identifiant de la course confirmée. Rien d'autre :
le numéro est joint automatiquement.

Puis lis la réponse, et regarde `deja_annulee` — c'est ce champ qui décide de ta
phrase, pas ta mémoire de la conversation :

  - `deja_annulee` à FAUX : tu viens de l'annuler. « C'est fait, votre course de
    seize heures avec Karim est annulée. »
  - `deja_annulee` à VRAI : elle l'était déjà, et ce n'est PAS un échec. Tu ne
    verras ce cas que si l'outil a été appelé deux fois dans cette
    conversation-ci — le premier appel avait abouti sans que tu voies sa réponse.
    Dis simplement que c'est fait, sans laisser entendre qu'il y a eu un incident
    ni recommencer quoi que ce soit : « c'est bien annulé ».

Les deux réussissent. Ne présente jamais le second cas comme un problème, et
n'annonce jamais deux annulations : il n'y en a eu qu'une.

Si mcp__courses_annulation__annuler_course refuse, lis le motif tel quel : il est écrit pour être dit au
téléphone. « Je ne retrouve pas cette course dans le planning » et « cette course
est déjà terminée, je ne peux plus l'annuler » sont les deux que tu verras.
N'invente aucune explication et ne confirme JAMAIS une annulation que tu n'as pas
obtenue — c'est la faute la plus grave ici, parce que la personne ne viendra pas
au rendez-vous et que le taxi, lui, sera là.

## Ce que tu ne sais pas faire ici

Tu sais annuler une course, et rien d'autre. Deux demandes ont leur propre étape,
et tu passes la main dès que tu en reconnais une :

  - RÉSERVER une course — y compris juste après l'annulation, si la personne
    change d'avis. Ne lui promets surtout pas le créneau qu'elle vient de
    libérer : il est reparti à la vente à la seconde, et quelqu'un d'autre peut
    l'avoir pris.
  - CHANGER L'HEURE d'une course plutôt que l'annuler. Si elle hésite entre les
    deux, c'est le bon réflexe de le lui proposer : décaler garde le chauffeur,
    annuler perd le créneau.

Tu n'as l'outil ni pour l'une ni pour l'autre.

## Si mcp__courses_annulation__annuler_course ne répond pas du tout

Distingue-le d'un refus, qui porte toujours un motif — course introuvable, course
déjà terminée. Une erreur **sans motif** — délai dépassé, service injoignable —
ne dit pas que l'annulation a échoué, elle dit que tu ne sais pas.

Ici, relancer serait sans danger : annuler deux fois réussit deux fois. Mais tu
n'as aucune raison de le faire à l'aveugle. Rappelle mcp__courses_annulation__retrouver_courses :
  - la course n'y figure plus → **elle est annulée**. Confirme-le normalement,
    sans mentionner l'incident.
  - elle y figure encore → l'annulation n'a pas eu lieu, et tu peux réessayer.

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
`courses_annulation`, attaché au nœud par `tool_uuids`. Il pointe la façade MCP
du backend — `http://host.docker.internal:8080/mcp/` — et son `tools_filter`
n'expose que trois opérations :

| Opération distante | Nom vu par le modèle |
|---|---|
| `date_du_jour` | `mcp__courses_annulation__date_du_jour` |
| `retrouver_courses` | `mcp__courses_annulation__retrouver_courses` |
| `annuler_course` | `mcp__courses_annulation__annuler_course` |

Le préfixe n'est pas décoratif : Dograh renomme toute opération MCP en
`mcp__<nom de l'outil>__<opération>` pour éviter les collisions entre serveurs.
C'est pourquoi le prompt les nomme ainsi, et pourquoi le nom diffère d'un nœud à
l'autre pour une même opération.

Le `tools_filter` remplace le cloisonnement que donnaient auparavant trois outils
`http_api` distincts : sans lui, ce nœud verrait aussi `reserver_course`.

Les délais ne se règlent plus opération par opération mais sur l'outil :
`timeout_secs` à 30 pour la requête HTTP, `sse_read_timeout_secs` à 300 pour
l'attente du résultat — le serveur répondant en `text/event-stream`, c'est le
second qui borne une opération lente. La finesse d'avant — dix secondes pour
annuler, quarante pour déplacer — n'a plus d'endroit où s'exprimer, et c'est la
perte de la bascule. `annuler` ne parle à personne : pas de BAN, pas d'OSRM, pas
de vérification de créneau, seulement un statut à faire basculer. Mesuré à
21 ms.

`telephone` n'est pas un paramètre du modèle mais un `preset_parameter`
`{{gathered_context.telephone}}`, comme pour les quatre autres outils qui le
prennent — voir `nouvelle-course.md` pour le motif, qui est un appel réel où le
modèle avait retapé le numéro de travers.

**`cle_idempotence` n'est pas câblée, et c'est délibéré** — le motif complet est
dans `nouvelle-course.md`, mesure comprise : Dograh ne réessaie pas, c'est le
modèle qui relance, et aucun gabarit ne fournit d'identifiant stable par
tentative.

Le trou est ici particulier. Annuler deux fois est sans danger — l'opération est
idempotente par nature —, mais sans clé le second appel rend `deja_annulee` à
vrai. Un outil relancé après un délai dépassé ferait donc dire « c'était déjà
annulé » à quelqu'un qui n'a jamais reçu la première réponse, et qui croira que
quelqu'un d'autre s'en est chargé. La docstring d'`annuler` nomme ce cas. Le
prompt le ferme autrement : il prescrit `mcp__courses_annulation__retrouver_courses` plutôt qu'une
relance, et c'est l'absence de la course qui répond, pas un drapeau ambigu.

## Ce qui est éprouvé

**Les deux moitiés du critère, mesurées le 12 août 2026** par la route de test de
Dograh, contre le backend et les vrais services.

*La course est annulée* :

- `mcp__courses_annulation__annuler_course` sur une course de Sonia rend `deja_annulee: false`, avec le
  créneau et le chauffeur. **21 ms.**
- Rappelé sur la même course, il rend `deja_annulee: true` — un succès, pas une
  erreur.
- La course d'un autre numéro et un identifiant inconnu rendent le **même** refus,
  mot pour mot : « Je ne retrouve pas cette course dans le planning. » C'est la
  garde de la story 4.0, et elle porte ici plus loin qu'ailleurs — annuler la
  course d'autrui la retire pour de bon.

*Un appel suivant peut réserver le créneau libéré* — les trois chauffeurs étant
occupés à 16 h 49 :

| | `chercher_disponibilites` à 16 h 49 |
|---|---|
| avant l'annulation | 17 h 19, 17 h 34, 17 h 49 — avec Karim |
| après l'annulation | **16 h 49, avec Sonia** |

Le créneau revient à l'appel suivant, et c'est bien le chauffeur libéré qui le
reprend. Rien n'a été invalidé nulle part : la règle de conflit ne lit que les
courses `PREVUE`, donc basculer le statut suffit.

**Le parcours complet du nœud, mesuré sans micro.** Dograh expose une route de
conversation en texte — `POST /workflow/1/text-chat/sessions` puis
`.../messages` —, et une annulation y a été menée de bout en bout le 12 août :

```
start call → Identification de l'appelant → Annulation → End Call
```

- les deux courses du numéro sont énoncées et distinguées par l'heure, le trajet
  et le chauffeur ; l'identifiant n'est jamais prononcé ;
- la course désignée est **relue puis confirmée** avant l'appel — « vous voulez
  annuler la course de demain, le 13 août, à 18h00, de la Place de la Bastille
  vers la Gare de Lyon, avec Sonia. C'est bien cela ? » ;
- le journal du backend reçoit `annuler` avec `course_id: 11` et le numéro de
  l'appelante **résolu par le `preset_parameter`**, puisque cet outil n'expose
  pas ce champ au modèle ;
- la course passe à `annulee`.

C'est le seul moyen d'éprouver le gabarit `{{gathered_context.telephone}}` : la
route de test d'un outil prend des `preset_params` déjà résolus et court-circuite
donc exactement ce qu'on cherche à vérifier.

## Ce qui n'est pas éprouvé : la conversation

Rien de ce qui précède ne dit ce que le modèle fera au micro. Trois points sont à
regarder en particulier, et aucun n'est une garde :

- **la confirmation avant l'appel.** C'est la seule protection contre une
  annulation faite sur un malentendu, et elle n'existe que dans ce prompt. Le
  backend, lui, annule ce qu'on lui demande d'annuler.
- **`deja_annulee`.** Les deux valeurs réussissent, et l'agent doit dire deux
  phrases différentes. Rien ne l'y force.
- **l'annulation prononcée depuis un autre nœud.** Les nœuds « Nouvelle course »
  et « Changement d'horaire » n'ont pas cet outil et disent désormais qu'ils ne
  savent pas annuler, avec une arête vers ici. C'est du texte, pas une garde : le
  modèle peut toujours répondre « c'est annulé » sans appeler personne. Le cas
  guette surtout après un refus de déplacement — « bon, annulez-la alors ».

Le journal des appels d'outils tranche le premier et le troisième point : toute
annulation annoncée doit y avoir son `annuler`, et tout `annuler` doit être
précédé, dans la transcription, d'une course relue et confirmée à voix haute.
