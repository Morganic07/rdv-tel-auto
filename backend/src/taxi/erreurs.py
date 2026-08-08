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
