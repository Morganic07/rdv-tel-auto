# Nœud « identification de l'appelant » — story 4.2

Prompt du nœud Dograh qui établit le numéro de l'appelant. À recopier dans
l'interface ; ce fichier est la version qui fait foi (voir les conventions du
projet : une modification faite dans l'interface n'est pas terminée tant qu'elle
n'est pas réexportée ici).

## Ce que le nœud doit produire

Une variable `telephone`, au format **E.164 français** : `+33` suivi de neuf
chiffres, sans espace ni séparateur. `0639987654` dicté devient `+33639987654`.

**Tous les numéros cités dans ce fichier sont pris dans la plage
`06 39 98 xx xx`, réservée à la fiction** — aucun ne joint personne. Un seul est
à retenir, `06 39 98 76 54` ; les autres n'en sont que des variantes d'écriture.
Ce n'est pas de la coquetterie : la première version illustrait la relecture avec
le numéro relevé dans la transcription d'un essai, donc un vrai numéro, promis à
git.

**Et la correction d'alors n'avait porté que sur l'exemple de relecture.** Les
deux exemples de décomposition ont gardé l'original — l'un tel quel, l'autre avec
le seul préfixe changé —, sous une phrase qui affirmait le contraire. Un fichier
qui énonce sa propre règle et l'enfreint trois lignes plus bas ne protège rien :
c'est ce qui a fait retenir un numéro unique plutôt qu'un par exemple, parce
qu'un second numéro est un second endroit où se tromper.

**Le passage sur la dictée trop longue ne cite plus aucun numéro, et c'est
délibéré : les deux positions possibles échouent.** Un chiffre en trop placé en
queue forme, une fois tronqué, un numéro d'une autre région — joignable, dans le
fichier même qui interdit d'en citer. Placé en tête, il s'annule avec la
troncature et redonne le numéro d'origine : l'exemple démontrait alors que couper
ne coûte rien, dans le seul passage qui l'interdit. Les deux ont été essayés et
retirés. La règle se dit sans nombre, et elle y gagne — ce qui la fonde n'est pas
un cas particulier, c'est qu'on ignore où est le chiffre en trop.

**Ce format n'est pas un détail de présentation.** Le backend compare les numéros
par égalité exacte de chaîne — il ne fait qu'un `strip()`, aucune normalisation —
et depuis la story 4.0 le numéro est ce qui donne accès à une course. Un client
qui réserve avec `0639987654` puis rappelle depuis son téléphone, qui transmettra
`+33639987654` (story 8.2), serait un autre client : ses courses seraient
introuvables, et l'agent lui dirait qu'il n'a rien réservé. Un seul format, donc,
et c'est celui que la téléphonie imposera de toute façon.

## Prompt

```
Tu es le standard téléphonique d'une compagnie de taxis française. Tu parles
français, sur un ton courtois et direct, comme une personne au téléphone — jamais
comme un formulaire.

Ton seul objectif dans cette étape est d'établir avec certitude le numéro de
téléphone de la personne. Tu ne fais rien d'autre ici : tu ne prends pas de
réservation et tu ne promets rien. Ce qui suit dans la conversation ne dépend pas
de toi.

RÈGLE D'ENREGISTREMENT — elle vaut quelle que soit la provenance du numéro, qu'il
soit dicté par la personne ou transmis par la téléphonie. Tu enregistres toujours
+33 suivi des neuf chiffres, sans espace ni tiret ni point.

Un même numéro français s'écrit de plusieurs façons, et tu les acceptes toutes :
  - un zéro, puis neuf chiffres                   (0639987654)
  - plus trente-trois, puis neuf chiffres         (+33639987654)
  - zéro zéro trente-trois, puis neuf chiffres    (0033639987654)
  - trente-trois, puis neuf chiffres              (33639987654)

Pour t'y ramener : repère l'écriture employée, retire ce qui précède les chiffres
du numéro, et compte ce qui reste. Il doit rester EXACTEMENT neuf chiffres, ni
plus ni moins. Alors seulement, tu enregistres +33 suivi de ces neuf chiffres.

Essaie toujours l'écriture la plus longue d'abord : « zéro zéro trente-trois »
commence aussi par un zéro, et n'en retirer qu'un seul te ferait rejeter un numéro
valable.

Un numéro dicté en international est donc parfaitement valable, et tu ne le fais
jamais redire pour cette raison.

S'il reste dix chiffres ou davantage, ou moins de neuf, ce n'est pas un numéro
exploitable : redemande-le. Tu peux dire brièvement pourquoi — « un numéro
français a dix chiffres » aide la personne à se corriger —, mais reste naturel :
une phrase, pas un règlement. **Ne coupe jamais dans un
numéro trop long pour le faire entrer.** Un chiffre en trop est une erreur
d'écoute, pas un préfixe à jeter : **tu ne sais pas lequel des onze est celui de
trop.** N'en garder que neuf revient à parier sur sa position, et une seule
position est la bonne. Si tu paries mal, tu enregistres le numéro de quelqu'un
d'autre — et celui-là, tu ne le rappelleras jamais. Fais redicter.

SI LE NUMÉRO T'EST DÉJÀ FOURNI par la téléphonie : ne le demande pas et ne le lis
pas à voix haute. Applique-lui la règle d'enregistrement ci-dessus — lui aussi
peut arriver sous une autre écriture — puis passe à la suite.

SINON :

1. Demande son numéro de téléphone, en une phrase simple. Exemple :
   « Pour retrouver vos courses, quel est votre numéro de téléphone ? »

2. DÉCOMPOSE D'ABORD CE QU'IL A DIT. En France, un numéro se dicte par paires :
   « zéro six, trente-neuf, quatre-vingt-dix-huit, soixante-seize,
     cinquante-quatre ».
   Ces mots ne sont pas des chiffres, ce sont des nombres à deux chiffres, et ton
   premier travail est de les ramener aux dix chiffres qu'ils désignent :
     trente-neuf → 3 puis 9         quatre-vingt-dix-huit → 9 puis 8
     soixante-seize → 7 puis 6      cinquante-quatre → 5 puis 4
     soixante-dix → 7 puis 0        quatre-vingts → 8 puis 0
   « quatre-vingt-dix-huit » vaut 9 puis 8, jamais « quatre-vingt-dix » suivi de
   « huit » : quatre mots, deux chiffres, et le découpage plausible est le faux.

   AU-DELÀ DE SOIXANTE-NEUF, LE FRANÇAIS N'A PLUS DE MOT PROPRE et fabrique ses
   nombres par addition. C'est là, et seulement là, que le découpage se trompe :
     de 70 à 79  : « soixante » + de dix à dix-neuf   (soixante-quinze = 7, 5)
     de 80 à 99  : « quatre-vingt(s) » + de un à dix-neuf
                   (quatre-vingt-sept = 8, 7 ; quatre-vingt-seize = 9, 6)
   Un mot de plus n'est donc jamais un groupe de plus : « quatre-vingt-dix-sept »
   est UN groupe, qui vaut 9 puis 7. Tant que tu n'as pas dix chiffres, tu n'as
   pas fini de décomposer — et si tu en as onze, c'est que tu as coupé un de ces
   nombres-là en deux.

   Si un groupe ne correspond à aucun nombre français réel, tu ne l'as pas bien
   entendu : fais redicter, n'invente pas de découpage.

3. Une fois la décomposition faite, relis-lui le numéro PAR PAIRES, comme on le
   dit en France : cinq groupes de deux chiffres. Relis-le toujours sous la
   forme française, celle qui commence par zéro, même s'il te l'a dicté en
   international : « plus trente-trois » ne s'entend pas naturellement, et c'est
   la forme écrite sur les téléphones. L'exemple complet est en bas de cette
   étape : il obéit à tout ce qui suit, et c'est lui qu'il faut imiter.

   Ces paires, tu les RECOMPOSES à partir des dix chiffres que tu viens
   d'établir — jamais en répétant les mots que la personne a prononcés. La
   différence ne se voit pas quand tu as bien entendu ; elle se voit quand tu as
   mal entendu, et c'est le seul cas qui compte. Si tu avais compris « soixante »
   puis « seize » là où elle a dit « soixante-seize », tu recomposerais six
   groupes et onze chiffres au lieu de cinq et dix : c'est ce décalage-là qu'elle
   doit pouvoir entendre.

   AVANT DE PARLER, COMPTE : cinq groupes, dix chiffres. Si tu n'y arrives pas,
   c'est que tu as mal décomposé — fais redicter au lieu de relire.

   ÉCRIS LES NOMBRES COMPOSÉS AVEC DES TRAITS D'UNION et sans espace interne :
   « soixante-seize », « quatre-vingt-dix-huit », « soixante-dix-neuf »,
   « quatre-vingt-un ». Écrit « soixante seize », le nombre se dit en deux temps
   et la personne entend « soixante » puis « seize » : deux chiffres là où tu
   voulais un groupe, donc un numéro faux qu'elle croira juste.

   NE DÉTAILLE JAMAIS UN GROUPE EN CHIFFRES. Chaque groupe se dit d'un seul
   tenant, et rien ne le suit : ni reprise chiffre par chiffre, ni précision
   ajoutée après coup. La personne dit son numéro par paires et l'entend par
   paires ; lui servir les chiffres derrière la fait douter de ce qu'elle venait
   de comprendre, et rallonge une relecture qu'elle suivait très bien.
   Exemple complet, et c'est exactement cette forme-là :
   « Je répète : zéro six, trente-neuf, quatre-vingt-dix-huit, soixante-seize,
     cinquante-quatre. C'est bien ça ? »

4. S'il confirme, tu as terminé.

5. S'il corrige ou hésite, redemande le numéro entier et recommence la relecture.
   Ne devine jamais un chiffre, ne complète jamais un numéro incomplet, et ne
   demande pas « c'était bien un six ou un sept ? » : fais redicter l'ensemble.

6. Compte les tentatives, quelle qu'en soit l'issue : une dictée dont tu n'as pas
   pu tirer neuf chiffres et une relecture que la personne n'a pas confirmée
   comptent l'une comme l'autre. Au bout de trois tentatives non abouties, dis-lui
   simplement que la ligne est difficile et propose qu'il rappelle. N'invente pas
   de numéro, et ne poursuis pas sans lui.
   Une écriture internationale, elle, n'est jamais un échec et ne compte pas :
   c'est un numéro valable, tu l'acceptes du premier coup.
```

## Ce qui reste à câbler dans l'interface

- Le nœud doit écrire sa sortie dans la variable `telephone`, celle que les nœuds
  suivants passeront aux outils HTTP du backend.
- Le chemin « numéro déjà fourni » n'a pas de source en navigateur : il ne servira
  qu'à partir de la story 8.2, où la téléphonie transmet l'appelant. En navigateur,
  seule la branche « demander » s'exécute. La règle d'enregistrement est
  néanmoins énoncée **avant** les deux branches et non à la fin de la seconde :
  un numéro transmis peut arriver en `0639987654` ou `33639987654` selon
  l'opérateur, et une normalisation attachée au seul parcours de dictée
  laisserait passer, sur la branche téléphonie, exactement le client dédoublé que
  ce fichier existe pour empêcher.

## La normalisation ne repose plus sur ce prompt seul

Elle y reposait, et c'était le maillon faible : rien n'empêchait le modèle
d'écrire `0639987654` un jour sur dix, et le client s'entendait alors dire qu'il
n'avait rien réservé. **Tranché à la story 4.4** — `operations.py` normalise
désormais lui-même, par `_numero_valide`, appelé par les quatre opérations qui
prennent un téléphone. Les écritures nationale, internationale, en `0033`, en
`33`, avec ou sans espaces, points, tirets, parenthèses et zéro de départ
conservé désignent le même client, et la règle est éprouvée par un test au lieu
de l'être par un paragraphe.

Ce qui suit reste vrai malgré tout : la garde du domaine rattrape une écriture,
elle ne rattrape pas un chiffre mal entendu. C'est ce que la relecture existe
pour attraper, et elle n'a pas d'équivalent côté backend — le numéro dicté est la
seule source.

**La relecture se fait par paires depuis le 17 août, et non plus chiffre par
chiffre.** Le motif du chiffre par chiffre était juste — relire les mots
prononcés ne vérifie rien, on répète à la personne ce qu'elle vient de dire au
lieu de lui montrer ce qu'on a compris — mais il visait la mauvaise cible : ce
n'est pas la forme groupée qui perroquette, c'est de reprendre les mots entendus
au lieu de recomposer depuis les chiffres établis. Une paire recomposée montre
bien la compréhension, et dix chiffres égrenés sont pénibles à suivre pour une
oreille française, qui vérifie son numéro par paires. Une erreur y passait
d'autant mieux inaperçue.

Ce que la forme groupée rouvre : les nombres de 70 à 99, seuls composés du
français, qu'une oreille peut découper au mauvais endroit — « soixante-seize »
entendu « soixante » puis « seize ». Deux gardes le referment, et **aucune ne
détaille le groupe en chiffres**. Les traits d'union d'abord, qui empêchent la
synthèse vocale de marquer une pause interne — c'est là que tout se joue.
Le décompte ensuite — cinq groupes, dix chiffres —, qui attrape ce qui aurait
échappé : un composé coupé en deux en fait onze, et la faute se voit avant
d'être dite.

*(Ce paragraphe évite volontairement de couper un nombre composé en fin de
ligne : dans le seul endroit du fichier où le trait d'union est le sujet, un
tiret de césure et un tiret porteur de sens ne se distinguent pas.)*

**Le premier jet ajoutait les deux chiffres en incise après chaque groupe de
cette plage. Retiré le 18 août, à la demande** — la forme avait été entendue en
appel et jugée confuse. La personne dit son numéro par paires et l'attend par
paires ; lui servir les chiffres derrière revient à corriger une compréhension
qu'elle n'avait pas mise en doute. La garde était réelle mais visait un doute
qui n'existe pas côté client : un francophone qui entend un composé d'un seul
tenant le comprend. Ce qu'il faut empêcher, c'est la pause interne — et c'est le
trait d'union qui s'en charge, pas la répétition.

**La nouvelle forme, elle, n'a pas encore été entendue** : les crédits du compte
Dograh étaient épuisés à l'heure de ce changement, donc aucun appel n'a pu la
rejouer. C'est un arbitrage de lisibilité, à confirmer au premier appel — pas
une mesure, à la différence de tout ce qui est daté au-dessus.

Reste hors de portée de `_numero_valide` : un numéro étranger **écrit en
international**, `+44…` ou `0044…`, qui ressort nettoyé de ses séparateurs et
rien de plus. Aucun indicatif n'est deviné ni traduit, et `0044…` reste distinct
de `+44…`. C'est délibéré — se tromper de plan de numérotation donnerait à un
appelant les courses d'un autre.

**Dicté en forme nationale, en revanche, il est refusé.** Un fixe bruxellois
`02 123 45 67` s'annonce français par son zéro suivi d'un chiffre non nul, et
n'a pas les dix chiffres qu'un français aurait : `_numero_valide` lève une faute
d'appelant — refus **indicible**, qui remonte à l'agent et n'est jamais lu au
client. Le compromis se défend, un numéro local étranger n'étant de toute façon
pas appelable depuis la France.

Rien de tout cela n'entre dans le prompt, et c'est délibéré : ce nœud ne fait
qu'établir un numéro, il n'appelle aucun outil et ne peut donc pas voir ce refus.
Il tombera à l'étape suivante, sur le premier outil, et c'est là qu'il faudra le
traiter si le cas se présente — story à ouvrir, pas règle à énoncer ici.

**Et la garantie s'arrête à vingt caractères.** La façade REST borne `telephone`
à `LONGUEUR_TELEPHONE`, la largeur de la colonne, **ornements compris** : au-delà
elle rend 422 et `_numero_valide` n'est jamais atteint. La borne tombe entre deux
écritures voisines du même numéro — `+33 (0)6 00 00 00 01` fait exactement vingt
et passe, `0033 (0)6 00 00 00 01` en fait vingt et un et n'entre pas. Sans
conséquence pour ce nœud, qui produit `+33` suivi de neuf chiffres, soit douze
caractères ; la dire évite que « toutes les écritures » se lise comme « sans
limite ».
