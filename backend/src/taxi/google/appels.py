"""Parler à Google : une requête, et la traduction de son refus.

Sorti d'`agenda.py` à la story 6.2, quand la poussée des courses a eu besoin des
mêmes appels que la création d'un agenda. Les recopier aurait fait deux
traductions d'erreur à tenir, et c'est celle-ci qui décide de la conduite —
redemander l'autorisation, traiter une absence, ou réessayer plus tard. Deux
exemplaires auraient divergé au premier code d'erreur ajouté, et la divergence
se serait vue en exploitation : un chauffeur relancé pour un quota dépassé.

Le découpage du paquet suit donc les trois questions du pont : ce module parle,
`agenda.py` tient les calendriers, `push.py` y écrit les courses.
"""

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from taxi.google.erreurs import (
    AutorisationRefuseeError,
    ServiceGoogleIndisponibleError,
)

_journal = logging.getLogger(__name__)

# Personne n'attend au téléphone pendant ces appels : le chauffeur autorise à
# froid, et la poussée part une fois le client raccroché. Le délai est donc plus
# large que les 5 secondes de la BAN, qui, elle, se paie sur un blanc en ligne.
DELAI_REPONSE_S = 10.0


class RessourceAbsenteError(Exception):
    """Détail interne du pont : Google dit que cet objet n'existe pas (ou plus).

    **Elle porte le code HTTP**, parce que deux situations très différentes se
    présentent sous la même forme : 404, l'objet demandé n'existe pas — un
    agenda que le chauffeur a supprimé —, et 410, ce qui existait a disparu,
    ce que la relecture reçoit quand son jeton de synchronisation est trop
    vieux. Les confondre faisait tenter un balayage complet sur un agenda
    absent, donc une requête vouée à l'échec toutes les quarante-cinq
    secondes, précédée d'un avertissement qui annonçait un jeton périmé alors
    que le jeton n'était pour rien dans l'affaire.

    Les appelants qui n'ont pas à faire la différence — la poussée, la
    vérification d'un agenda — l'attrapent sans regarder ce code.

    Volontairement hors de la famille `GoogleError`, et jamais rendue à un
    appelant du pont : l'absence n'est pas un échec. Un agenda supprimé depuis
    le compte du chauffeur se recrée, un événement qu'il a effacé se repose. Ce
    qui sort des modules qui l'attrapent est un booléen ou une action, pas une
    exception.

    Elle n'est levée **que là où l'absence est une réponse attendue** —
    `absence_toleree`. Sur une création, un 404 ne dit pas « cet objet
    n'existe pas », il dit que la requête est partie quelque part où l'on ne
    comprend pas ce qu'elle demande.
    """

    def __init__(self, code: int) -> None:
        super().__init__(f"Google : ressource absente (HTTP {code})")
        self.code = code


class RessourceExistanteError(Exception):
    """Détail interne du pont : Google dit que cet objet existe déjà.

    Un seul cas la produit, et il est réel : le pont pose les événements sous un
    identifiant qu'il calcule lui-même à partir du numéro de course. Si
    l'écriture en base échoue après que Google a créé l'événement — arrêt du
    processus entre les deux —, la course repart sans identifiant d'événement,
    et la tentative suivante essaie de créer ce que Google a déjà.

    Sans elle, cette course-là ne se pousserait plus **jamais** : chaque
    tentative rendrait un 409, traduit en panne, et l'agenda resterait figé sur
    une version périmée sans que rien ne le dise. Ce qui sort du module qui
    l'attrape est une mise à jour.
    """


@dataclass(frozen=True, slots=True)
class _Tolerances:
    """Ce que l'appelant sait interpréter lui-même, plutôt que de le subir.

    Réunies en un objet parce qu'elles voyageaient en trois booléens positionnels
    à la file : `(…, json, False, True, False)` ne se relit pas, et deux d'entre
    eux intervertis auraient fait tolérer une absence là où l'on attendait un
    corps — sans que `mypy` y voie quoi que ce soit, les trois étant des `bool`.
    """

    absence: bool
    conflit: bool
    corps_attendu: bool


async def appeler(
    methode: str,
    url: str,
    *,
    jeton_acces: str,
    client: httpx.AsyncClient | None,
    json: dict[str, Any] | None = None,
    parametres: dict[str, Any] | None = None,
    absence_toleree: bool = False,
    conflit_tolere: bool = False,
    corps_attendu: bool = True,
) -> dict[str, Any]:
    """Appelle l'API Calendar et rend la charge JSON, ou traduit le refus.

    `parametres` est la chaîne de requête, que la relecture de la story 6.3
    emploie seule — jeton de synchronisation, bornes, pagination. Elle passe par
    `httpx` plutôt que par une URL assemblée à la main : un jeton de
    synchronisation est opaque et peut porter n'importe quel caractère, et le
    concaténer sans l'encoder produirait une requête que Google lit de travers,
    donc un balayage complet à chaque passage.

    `corps_attendu` existe pour la suppression d'un événement, à laquelle Google
    répond `204 No Content` : exiger un objet JSON de cette réponse-là ferait
    échouer une suppression qui a réussi, et le pont réessaierait indéfiniment
    d'effacer un événement déjà effacé.
    """
    tolerances = _Tolerances(
        absence=absence_toleree, conflit=conflit_tolere, corps_attendu=corps_attendu
    )
    if client is None:
        async with httpx.AsyncClient() as propre:
            return await _appeler_avec(
                propre, methode, url, jeton_acces, json, parametres, tolerances
            )
    return await _appeler_avec(
        client, methode, url, jeton_acces, json, parametres, tolerances
    )


async def _appeler_avec(
    client: httpx.AsyncClient,
    methode: str,
    url: str,
    jeton_acces: str,
    corps: dict[str, Any] | None,
    parametres: dict[str, Any] | None,
    tolerances: _Tolerances,
) -> dict[str, Any]:
    try:
        reponse = await client.request(
            methode,
            url,
            headers={"Authorization": f"Bearer {jeton_acces}"},
            json=corps,
            params=parametres,
            timeout=DELAI_REPONSE_S,
        )
    except httpx.HTTPError as erreur:
        _journal.warning("Google : appel %s %s en échec (%s)", methode, url, erreur)
        raise ServiceGoogleIndisponibleError("Google ne répond pas.") from erreur

    if reponse.is_error:
        _lever_pour(reponse, methode, url, tolerances)

    if not tolerances.corps_attendu:
        return {}

    try:
        charge = reponse.json()
    except ValueError as erreur:
        raise ServiceGoogleIndisponibleError(
            "Google a répondu quelque chose d'illisible."
        ) from erreur
    if not isinstance(charge, dict):
        raise ServiceGoogleIndisponibleError(
            "Google a répondu autre chose qu'un objet JSON."
        )
    return charge


def _lever_pour(
    reponse: httpx.Response, methode: str, url: str, tolerances: _Tolerances
) -> None:
    """Traduit un refus de l'API Calendar, selon ce qu'il faut en faire.

    Trois conduites, comme au point d'entrée des jetons : redemander
    l'autorisation (le jeton ne vaut plus, ou la portée ne suffit pas), traiter
    l'absence, ou réessayer plus tard. Le message de Google n'est pas relayé —
    il cite l'objet demandé.
    """
    code = reponse.status_code
    _journal.warning("Google : réponse %s pour %s %s", code, methode, url)
    if tolerances.absence and code in (httpx.codes.NOT_FOUND, httpx.codes.GONE):
        raise RessourceAbsenteError(code)
    if tolerances.conflit and code == httpx.codes.CONFLICT:
        raise RessourceExistanteError
    if code == httpx.codes.UNAUTHORIZED:
        raise AutorisationRefuseeError(
            "Google refuse le jeton d'accès : l'autorisation est à redemander "
            "au chauffeur."
        )
    if code == httpx.codes.FORBIDDEN:
        raise AutorisationRefuseeError(
            "Google refuse l'accès à l'agenda : portée insuffisante ou quota "
            "dépassé ; l'autorisation est à redemander avec la portée "
            "attendue."
        )
    raise ServiceGoogleIndisponibleError(f"Google a refusé la demande (HTTP {code}).")
