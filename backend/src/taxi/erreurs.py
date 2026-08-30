"""La frontière entre ce qui se dit au client et ce qui se corrige.

Un agent vocal lit à voix haute ce qui lui remonte. C'est l'invariant le plus
conséquent du projet — plus qu'aucune règle de planning, parce qu'il décide de
ce qu'un client entend au téléphone — et il vivait jusqu'ici dans des
commentaires.

Le dépôt comptait quatre familles d'échec sans ancêtre commun : `OperationError`,
`ConflitCreneauError` et `ChauffeurIndisponibleError` de `planning`, `AdresseError`
et `TrajetError`. Toutes portant des messages destinés au client — sauf
`TrajetError`, famille technique dont un membre ne l'est pas — et aucune
attrapable d'un seul `except`. La façade REST du lot 3 et celle du MCP du lot 5
auraient donc énuméré la même liste, à la main, chacune de son côté — ce que les
conventions du projet nomment un bug de conception. Et le jour où un module
ajoute un refus, il tombe dans le `except Exception` de la façade, ou nulle part.

**Dicible est une propriété, pas une famille.** D'où l'héritage multiple dans
`trajets.py` plutôt qu'un déplacement des classes : `TrajetError` dit d'où vient
l'échec, `DicibleError` dit ce qu'on en fait. Les deux axes sont indépendants,
et une seule classe du dépôt les sépare — `DemandeTrajetInvalideError`, qui
appartient à la première et non à la seconde.

Ce module ne dépend de rien, pour que tout puisse dépendre de lui.
"""


class DicibleError(RuntimeError):
    """Son message est rédigé pour être lu à voix haute à un client.

    Le contrat porte sur le **message**, pas sur la gravité : « Karim doit
    prendre en charge un autre client à 14 h 55, il lui manque 7 minutes » en
    est une, `ConflictError: overlap detected` n'en serait pas une même en
    décrivant le même refus.

    Ce qui n'en dérive pas se corrige et ne s'énonce jamais : une `ValueError`
    de programmation, une trace SQLAlchemy, une coordonnée hors bornes. Une
    façade peut donc écrire `except DicibleError` pour ce qu'elle relaie, et
    laisser le reste remonter en 500 — c'est-à-dire à l'exploitant, pas au
    client.

    Le test `test_erreurs.py` tient l'inventaire à jour : toute exception du
    dépôt y est classée d'un côté ou de l'autre, et une nouvelle classe non
    rangée fait échouer la suite. Sans lui, cette hiérarchie se dégraderait au
    premier module ajouté — c'est exactement ainsi que les quatre familles
    d'origine ont divergé.
    """


class FauteAppelantError(ValueError):
    """L'appelant a mal formé sa demande. Indicible, mais ce n'est pas une panne.

    Troisième propriété, et elle manquait. « Dicible » et « indicible » ne
    suffisent pas : un téléphone vide, un instant sans fuseau, une clé
    d'idempotence réemployée sont des fautes de l'appelant — l'agent vocal, ou
    la façade qui le sert. Elles ne se lisent pas au client, qui n'y peut rien,
    mais les faire tomber dans le 500 générique annonce un backend en panne alors
    que rien ne l'est. C'est inventer une cause, ce que le projet interdit
    ailleurs sous le nom de repli — et ce que la façade REST faisait mot pour mot
    jusqu'à la revue E1, en nommant le planning dans un message rendu pour
    n'importe quel échec.

    **Hérite de `ValueError` à dessein.** C'est ce qu'elles étaient toutes avant
    d'avoir un nom, et ce que dit leur nature : une valeur inacceptable. Les
    façades y répondent par un 4xx, l'exploitant les trouve au journal, et le
    client entend une phrase qui ne prétend rien savoir.

    Ce qui n'entre **pas** ici : les invariants internes, que personne ne peut
    déclencher depuis l'extérieur. `Disponibilites.__post_init__` refusant un
    couple incohérent, `_chauffeur` sur un identifiant que ce module vient de
    lire — ce sont des bugs du dépôt, et un 500 est la bonne réponse.

    Sans cette classe, la propriété existait quand même : la façade REST
    énumérait `CleReutiliseeError` par son nom dans un `add_exception_handler`,
    et la façade MCP du lot 5 aurait dû énumérer la même liste — le bug de
    conception que ce module existe pour supprimer. Elle est ici inspectable,
    donc `test_erreurs.py` la tient.
    """


class AppelantPartiError(RuntimeError):
    """Personne n'entendra la réponse : l'appelant a quitté la ligne.

    Quatrième propriété, et la dernière du module. Elle ne dit ni que le message
    se lit au client — il n'y a plus de client —, ni que l'appelant s'est trompé,
    ni que le backend est en panne. Elle dit ce qu'une façade doit en faire :
    journaliser pour l'exploitant, ne rien annoncer, et surtout ne pas laisser
    l'échec tomber dans le gestionnaire de panne, qui écrirait une trace `error`
    et déclarerait un backend malade à chaque appel interrompu.

    **Elle est ici, et non dans `operations`, pour la raison qui a fait ce
    module.** La façade REST enregistrait son gestionnaire sur
    `operations.AppelRaccrocheError` et la façade MCP nommait la même classe à
    ses trois outils d'écriture : deux façades allant chercher dans le domaine
    une information de classement, et une liste à tenir à la main des deux côtés.
    C'est mot pour mot ce que `DicibleError` a supprimé pour les refus et
    `FauteAppelantError` juste au-dessus pour les fautes d'appelant. Un module
    qui lèverait demain le même genre d'échec — une écriture longue abandonnée
    ailleurs que dans `operations` — serait relayé sans qu'on touche à une
    façade.

    Le membre du dépôt est `operations.AppelRaccrocheError`, qui reste dans le
    domaine : c'est lui qui sait *quand* l'appelant est parti et ce que l'appel
    avait écrit à ce moment-là. Cette classe-ci ne sait que ce qu'on en fait.
    """
