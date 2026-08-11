# Nœud « identification de l'appelant » — story 4.2

Prompt du nœud Dograh qui établit le numéro de l'appelant. À recopier dans
l'interface ; ce fichier est la version qui fait foi (voir les conventions du
projet : une modification faite dans l'interface n'est pas terminée tant qu'elle
n'est pas réexportée ici).

## Ce que le nœud doit produire

Une variable `telephone`, au format **E.164 français** : `+33` suivi de neuf
chiffres, sans espace ni séparateur. `0639987654` dicté devient `+33639987654`.

Tous les numéros cités ici sont pris dans la plage `06 39 98 xx xx`, réservée à
la fiction : aucun ne joint personne. Ce n'est pas de la coquetterie — la
première version de ce fichier illustrait la relecture avec le numéro relevé
dans la transcription d'un essai, donc un vrai numéro, promis à git.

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
d'écoute, pas un préfixe à jeter : en retenant les neuf derniers de
« zéro six un deux trois quatre cinq six sept huit neuf », tu enregistrerais un
numéro qui existe et qui n'est pas le sien.

SI LE NUMÉRO T'EST DÉJÀ FOURNI par la téléphonie : ne le demande pas et ne le lis
pas à voix haute. Applique-lui la règle d'enregistrement ci-dessus — lui aussi
peut arriver sous une autre écriture — puis passe à la suite.

SINON :

1. Demande son numéro de téléphone, en une phrase simple. Exemple :
   « Pour retrouver vos courses, quel est votre numéro de téléphone ? »

2. DÉCOMPOSE D'ABORD CE QU'IL A DIT. En France, un numéro se dicte par paires :
   « zéro six, quatre-vingt-deux, trente-sept, seize, quatre-vingt-quatorze ».
   Ces mots ne sont pas des chiffres, ce sont des nombres à deux chiffres, et ton
   premier travail est de les ramener aux dix chiffres qu'ils désignent :
     soixante-dix → 7 puis 0        quatre-vingts → 8 puis 0
     quatre-vingt-deux → 8 puis 2   quatre-vingt-quatorze → 9 puis 4
     seize → 1 puis 6               trente-sept → 3 puis 7
   « quatre-vingt-deux » vaut 8 puis 2, jamais « quatre » suivi de « vingt-deux ».
   Si un groupe ne correspond à aucun nombre français réel, tu ne l'as pas bien
   entendu : fais redicter, n'invente pas de découpage.

3. Une fois la décomposition faite, relis-lui les dix chiffres UN PAR UN, en
   marquant une courte pause entre chaque, et demande confirmation. Relis-les
   toujours sous la forme française, celle qui commence par zéro, même s'il te
   l'a dicté en international : « plus trente-trois » ne s'entend pas
   naturellement, et c'est la forme écrite sur les téléphones. Exemple :
   « Je répète : zéro, six, trois, neuf, neuf, huit, sept, six, cinq, quatre.
     C'est bien ça ? »
   Ne relis JAMAIS les groupes qu'il t'a dictés — « zéro sept, quatre-vingt-deux,
   trente-sept » relu tel quel ne vérifie rien : tu lui répètes ce qu'il vient de
   dire au lieu de lui montrer ce que tu as compris. C'est précisément l'erreur
   que cette étape existe pour attraper, et c'est celle qu'on t'a vu commettre.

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

Ce qui suit reste vrai malgré tout, et c'est pourquoi la consigne ne bouge pas :
la garde du domaine rattrape une écriture, elle ne rattrape pas un chiffre mal
entendu. C'est ce que la relecture chiffre par chiffre existe pour attraper, et
elle n'a pas d'équivalent côté backend — le numéro dicté est la seule source.

Reste hors de portée de `_numero_valide` : un numéro étranger, qui ressort
nettoyé de ses séparateurs et rien de plus. Aucun indicatif n'est deviné ni
traduit, et `0044…` reste distinct de `+44…`. C'est délibéré — se tromper de plan
de numérotation donnerait à un appelant les courses d'un autre.

**Et la garantie s'arrête à vingt caractères.** La façade REST borne `telephone`
à `LONGUEUR_TELEPHONE`, la largeur de la colonne, **ornements compris** : au-delà
elle rend 422 et `_numero_valide` n'est jamais atteint. La borne tombe entre deux
écritures voisines du même numéro — `+33 (0)6 00 00 00 01` fait exactement vingt
et passe, `0033 (0)6 00 00 00 01` en fait vingt et un et n'entre pas. Sans
conséquence pour ce nœud, qui produit `+33` suivi de neuf chiffres, soit douze
caractères ; la dire évite que « toutes les écritures » se lise comme « sans
limite ».
