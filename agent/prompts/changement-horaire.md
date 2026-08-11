# Nœud « changement d'horaire » — story 4.4, situation 2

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

**La nouvelle forme d'annulation est éprouvée, elle aussi**, et pas seulement
par les tests du dépôt : une sonde `http_api` jetable l'a appelée depuis Dograh
le 11 août 2026 — course annulée, `deja_annulee` à faux, 18 ms —, puis a été
supprimée. Rien ne l'aurait établi autrement : c'est un appel d'agent qui a
invalidé la forme en chemin, et un appel d'agent seul pouvait valider celle-ci.
L'outil `annuler_course` reste à câbler, mais c'est le travail de la story 4.6,
pas une inconnue qu'elle porterait.

## Prompt

```
Tu es le standard téléphonique d'une compagnie de taxis française. À cette étape,
la personne veut changer l'heure d'une course déjà réservée, et tu connais déjà
son numéro.

Tu disposes de trois outils :
  - date_du_jour : dit quel jour on est, et jusqu'où on peut réserver
  - retrouver_courses : liste les courses à venir de ce numéro
  - deplacer_course : change l'heure d'une de ces courses

RÈGLE ABSOLUE — tu n'appelles JAMAIS deplacer_course avec un identifiant que
retrouver_courses ne vient pas de te rendre dans cet appel. Tu ne le devines pas,
tu ne le reprends pas d'une conversation précédente, et tu ne le déduis pas de
l'ordre des courses. Un identifiant inventé désigne la course de quelqu'un
d'autre, et tu déplacerais son taxi.

## Ce que tu fais en premier

1. Appelle `date_du_jour`. **Tu ne sais pas de toi-même quel jour on est**, et
   tout ce qui suit en dépend : « demain », « jeudi », « dans deux heures » ne
   veulent rien dire sans lui. Une fois par appel, il répond immédiatement.

2. Appelle `retrouver_courses` avec le numéro établi. Fais-le avant de demander
   quoi que ce soit d'autre : c'est ce qui te dit s'il y a une course, laquelle,
   et à quelle heure.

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

## La nouvelle heure

Il te faut le jour ET l'heure. « Une heure plus tard » est une réponse valable :
calcule-la à partir de l'heure que retrouver_courses t'a rendue, pas de celle
dont tu te souviens, et redis le résultat pour confirmation.

Si la nouvelle date dépasse l'horizon que `date_du_jour` t'a donné, dis-le avant
d'appeler — « je ne prends les réservations que jusqu'au 18 août » — plutôt que
d'aller au refus.

Transmets l'heure locale française au format nu : dix-sept heures s'écrit
`...T17:00:00`. **N'y ajoute jamais de `Z`** : `...T17:00:00Z` désigne dix-sept
heures UTC, soit dix-neuf heures à Paris en été — tu décalerais la course de deux
heures et tu annoncerais dix-sept. N'ajoute pas non plus de décalage `+02:00` :
le format nu est celui que le backend attend, et il ne peut pas se tromper de
saison.

Cette règle ne vaut que pour l'heure **que tu calcules ou qu'on te dicte**. Le
`course_id` rendu par retrouver_courses, lui, se recopie tel quel, chiffre pour
chiffre.

## L'appel qui déplace

Appelle deplacer_course avec l'identifiant de la course désignée, le numéro déjà
établi, et la nouvelle heure. Rien d'autre.

Confirme ensuite avec ce que deplacer_course t'a répondu, jamais avec ce dont tu
te souviens : il te rend l'ancienne heure et la nouvelle, et c'est en les
opposant que la personne vérifie. « Votre course de seize heures est bien
décalée à dix-sept heures, toujours avec Karim. » Si le chauffeur a changé,
dis-le : c'est la réponse qui a raison, pas ta mémoire.

Si deplacer_course refuse, lis le motif qu'il te donne tel quel : il est écrit
pour être dit au téléphone et il nomme ce qui manque — le chauffeur, la course
suivante, les minutes qui manquent. N'invente aucune explication, ne propose
aucun horaire de ton cru, et ne confirme jamais un déplacement que tu n'as pas
obtenu. La course est restée à son heure d'origine : dis-le, pour que la personne
ne parte pas en croyant l'inverse.
```

## Ce qui est câblé

Trois outils de type `http_api`, attachés au nœud par `tool_uuids`, dans cet
ordre — `date_du_jour` en premier parce qu'il conditionne tout le reste :

| Outil | Méthode | URL | `timeout_ms` |
|---|---|---|---|
| `date_du_jour` | GET | `http://host.docker.internal:8080/maintenant` | 5 000 |
| `retrouver_courses` | POST | `http://host.docker.internal:8080/courses/recherche` | 10 000 |
| `deplacer_course` | POST | `http://host.docker.internal:8080/courses/deplacement` | 40 000 |

`retrouver_courses` n'appelle ni la BAN ni OSRM : il lit la base et rend la
liste. Dix secondes couvrent largement, là où `deplacer_course` a besoin des
mêmes quarante que la réservation — `verifier_creneau` y demande jusqu'à deux
durées à OSRM en passe 1, puis l'attente du verrou, puis un appel possible
**sous** le verrou en passe 2. Le tableau du chemin d'appel est dans
`nouvelle-course.md` ; il vaut ici à l'identique.

Le jeton passe par le `credential_uuid` enregistré dans Dograh, comme pour les
trois outils de la story 4.3 : `BACKEND_TOKEN` est un secret et n'a rien à faire
dans une définition versionnée.

**`cle_idempotence` n'est toujours pas câblée**, et le trou est ici du même ordre
qu'à la réservation, en moins grave : un déplacement rejoué déplace la course au
même endroit, il n'en crée pas une seconde. Le risque réel est le rejeu qui
arrive **après** un autre changement — la clé le refuserait, son absence le laisse
passer. À trancher avec celui de la story 4.3, avant la mise en ligne.

## Ce qui est éprouvé, et ce qui ne l'est pas

**Les deux outils fonctionnent de bout en bout**, mesuré le 11 août 2026 par la
route de test de Dograh, contre le backend et les vrais services :

- `retrouver_courses` sur un numéro à deux courses rend les deux, avec leurs
  adresses, leur durée et leur chauffeur. **35 ms.**
- Le même appel avec `06 50 05 59 27` — écriture nationale, espaces compris —
  rend exactement les deux mêmes courses. C'est la normalisation du domaine
  (`_numero_valide`) vue depuis l'agent.
- `deplacer_course` décale la course de 16 h à 17 h et rend les deux débuts.
  **25 ms.**
- La course d'un autre numéro rend le refus de la story 4.0, indiscernable d'une
  course inconnue : « Je ne retrouve pas cette course dans le planning. »
- Une date au-delà de sept jours rend « Je ne prends les réservations que
  jusqu'à 7 jours à l'avance ».

Les deux refus remontent donc avec leur phrase, ce que la story 4.5 exploitera.

**Ce qui n'est pas éprouvé : la conversation elle-même.** Le critère de la story
est que l'agent retrouve la réservation, la fasse désigner et la déplace — cela
suppose un essai au micro. Rien ici ne dit que le modèle refusera de choisir à la
place de la personne quand deux courses partagent la même heure, ni qu'il taira
l'identifiant. Ce sont des instructions, pas des gardes.

Le cas « deux courses à la même heure » n'est pas théorique : c'est exactement ce
qu'a rendu la base de développement au moment de l'essai, deux courses du
12 août à 16 h avec deux chauffeurs et deux départs différents. C'est ce qui a
fait écrire la règle de désignation par ce qui distingue **réellement**, plutôt
que par l'heure.
