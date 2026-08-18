"""L'agenda dédié d'un chauffeur : le créer une fois, et l'y rattacher.

Un agenda **dédié**, et non l'agenda principal du chauffeur : c'est ce qui rend
le pont réversible. Le chauffeur le masque d'un clic, le backend y écrit sans
jamais toucher à ses rendez-vous personnels, et la relecture du lot 6.3 n'a
qu'un calendrier à parcourir plutôt que toute une vie privée. C'est aussi la
seule forme compatible avec la portée demandée à l'autorisation
(`calendar.app.created`), qui ne donne accès qu'aux agendas créés par
l'application elle-même.

L'identifiant de cet agenda vit dans `Chauffeur.calendrier_google`, colonne
prévue dès le lot 1 pour cette story.
"""

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings, get_settings
from taxi.db import transaction_ecriture
from taxi.google.erreurs import (
    AutorisationRefuseeError,
    ChauffeurInconnuError,
    ServiceGoogleIndisponibleError,
)
from taxi.models import Chauffeur

_journal = logging.getLogger(__name__)

# Point d'entrée des calendriers. Constante et non réglage, pour la même raison
# que les URL d'OAuth : un jeton d'accès part dans l'en-tête de ces requêtes.
URL_CALENDRIERS = "https://www.googleapis.com/calendar/v3/calendars"

# Personne n'attend au téléphone : voir `auth.DELAI_REPONSE_S`.
DELAI_REPONSE_S = 10.0

# Ce que le chauffeur verra dans la liste de ses agendas. Le prénom y figure
# parce qu'un compte Google peut porter plusieurs agendas de ce genre — un
# chauffeur qui remplace un collègue, un essai de déploiement.
GABARIT_RESUME = "Taxi — {nom}"

DESCRIPTION = (
    "Courses attribuées par le standard téléphonique. Déplacer ou supprimer un "
    "événement ici modifie le planning ; le standard peut refuser la "
    "modification et la remettre en place."
)


class AgendaAbsentError(Exception):
    """Détail interne : Google dit que ce calendrier n'existe pas (ou plus).

    Volontairement hors de la famille `GoogleError` : elle ne traverse pas ce
    module. Ce qui en sort est un booléen, parce que « l'agenda n'est plus là »
    n'est pas un échec du pont — c'est un état que le chauffeur a le droit de
    produire depuis son compte.

    Et elle n'est levée que là où l'absence est une réponse attendue : sur une
    création, un 404 ne veut pas dire « l'agenda n'existe pas », il veut dire
    que la requête est partie quelque part où l'on ne comprend pas ce qu'on
    demande. La laisser s'échapper de là ferait sortir du module une exception
    que personne n'attrape.
    """


@dataclass(frozen=True, slots=True)
class Association:
    """L'agenda du chauffeur, et s'il a fallu le créer à cette occasion.

    `cree` sert la page de retour et le journal : « votre agenda a été créé »
    n'est pas « votre agenda était déjà là », et une autorisation refaite ne
    doit pas laisser croire qu'un second agenda est apparu.
    """

    calendrier_id: str
    cree: bool


async def assurer_un_agenda(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    nom: str,
    jeton_acces: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> Association:
    """Rend l'agenda dédié du chauffeur, en le créant s'il n'y en a pas.

    Idempotente, et c'est le critère de la story : un chauffeur qui repasse par
    le lien d'autorisation ne se retrouve pas avec deux agendas. L'identifiant
    déjà en base est confronté à Google plutôt que cru sur parole — le chauffeur
    a pu supprimer l'agenda depuis son compte, et le pont écrirait alors dans le
    vide, chaque poussée échouant sur un 404 sans que rien ne dise pourquoi.

    **Aucun appel réseau dans la transaction.** `transaction_ecriture` prend le
    verrou d'écriture dès son ouverture, et `busy_timeout` vaut cinq secondes :
    un appel à Google tenu à l'intérieur ferait expirer une réservation
    concurrente sur un « database is locked » que l'agent vocal ne sait pas
    dire. Les deux passes du dépôt, ici comme dans `operations.py`.
    """
    reglages = settings or get_settings()

    async with sessions() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        if chauffeur is None:
            raise ChauffeurInconnuError(
                f"Aucun chauffeur d'identifiant {chauffeur_id}."
            )
        connu = chauffeur.calendrier_google

    if connu:
        if await agenda_existe(connu, jeton_acces=jeton_acces, client=client):
            return Association(calendrier_id=connu, cree=False)
        _journal.warning(
            "Google : l'agenda %r du chauffeur %s n'existe plus, il est recréé",
            connu,
            chauffeur_id,
        )

    calendrier_id = await creer_un_agenda(
        nom, jeton_acces=jeton_acces, settings=reglages, client=client
    )

    async with sessions() as session, transaction_ecriture(session):
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        if chauffeur is None:
            raise ChauffeurInconnuError(
                f"Aucun chauffeur d'identifiant {chauffeur_id}."
            )
        # Relu sous le verrou : deux autorisations menées de front créeraient
        # deux agendas, et le second écraserait la référence du premier —
        # sur lequel des courses peuvent déjà être posées. Le premier arrivé
        # l'emporte donc, et celui qu'on vient de créer est signalé comme
        # orphelin plutôt que supprimé en silence.
        if chauffeur.calendrier_google and chauffeur.calendrier_google != connu:
            _journal.warning(
                "Google : agenda %r créé pour rien, le chauffeur %s a reçu "
                "%r entre-temps ; à supprimer à la main",
                calendrier_id,
                chauffeur_id,
                chauffeur.calendrier_google,
            )
            return Association(calendrier_id=chauffeur.calendrier_google, cree=False)
        chauffeur.calendrier_google = calendrier_id

    _journal.info(
        "Google : agenda %r associé au chauffeur %s", calendrier_id, chauffeur_id
    )
    return Association(calendrier_id=calendrier_id, cree=True)


async def creer_un_agenda(
    nom: str,
    *,
    jeton_acces: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Crée un agenda secondaire au nom du chauffeur et rend son identifiant.

    Le fuseau posé est celui de la compagnie : sans lui, Google prend celui du
    compte du chauffeur, et un chauffeur dont le téléphone est resté à l'heure
    d'un autre pays verrait ses courses décalées — l'affichage seulement, mais
    c'est cet affichage qui lui dit quand partir.
    """
    reglages = settings or get_settings()
    charge = await _appeler(
        "POST",
        URL_CALENDRIERS,
        jeton_acces=jeton_acces,
        client=client,
        json={
            "summary": GABARIT_RESUME.format(nom=nom),
            "description": DESCRIPTION,
            "timeZone": reglages.compagnie_timezone,
        },
    )
    calendrier_id = str(charge.get("id") or "")
    if not calendrier_id:
        raise ServiceGoogleIndisponibleError(
            "Google a créé un agenda sans en rendre l'identifiant."
        )
    return calendrier_id


async def agenda_existe(
    calendrier_id: str,
    *,
    jeton_acces: str,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Dit si l'agenda est toujours là, du côté de Google.

    Un agenda absent est une réponse, pas un échec : le chauffeur a le droit de
    supprimer l'agenda de son compte, et le pont le recrée. Toute autre panne
    remonte — répondre « absent » sur une coupure réseau ferait créer un second
    agenda à chaque incident.

    **L'identifiant est encodé avant d'entrer dans l'URL.** Google le demande —
    un identifiant d'agenda secondaire ressemble à
    `…@group.calendar.google.com` — et c'est aussi ce qui empêche une valeur
    relue de la base de désigner un autre point d'entrée : un `../` dans cette
    colonne, et la requête part ailleurs que sur le calendrier qu'elle nomme.
    """
    try:
        await _appeler(
            "GET",
            f"{URL_CALENDRIERS}/{quote(calendrier_id, safe='')}",
            jeton_acces=jeton_acces,
            client=client,
            absence_toleree=True,
        )
    except AgendaAbsentError:
        return False
    return True


async def _appeler(
    methode: str,
    url: str,
    *,
    jeton_acces: str,
    client: httpx.AsyncClient | None,
    json: dict[str, Any] | None = None,
    absence_toleree: bool = False,
) -> Any:
    """Appelle l'API Calendar et rend la charge JSON, ou traduit le refus."""
    if client is None:
        async with httpx.AsyncClient() as propre:
            return await _appeler_avec(
                propre, methode, url, jeton_acces, json, absence_toleree
            )
    return await _appeler_avec(client, methode, url, jeton_acces, json, absence_toleree)


async def _appeler_avec(
    client: httpx.AsyncClient,
    methode: str,
    url: str,
    jeton_acces: str,
    corps: dict[str, Any] | None,
    absence_toleree: bool,
) -> Any:
    try:
        reponse = await client.request(
            methode,
            url,
            headers={"Authorization": f"Bearer {jeton_acces}"},
            json=corps,
            timeout=DELAI_REPONSE_S,
        )
    except httpx.HTTPError as erreur:
        _journal.warning("Google : appel %s %s en échec (%s)", methode, url, erreur)
        raise ServiceGoogleIndisponibleError("Google ne répond pas.") from erreur

    if reponse.is_error:
        _lever_pour(reponse, methode, url, absence_toleree)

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
    reponse: httpx.Response, methode: str, url: str, absence_toleree: bool
) -> None:
    """Traduit un refus de l'API Calendar, selon ce qu'il faut en faire.

    Trois conduites, comme au point d'entrée des jetons : redemander
    l'autorisation (le jeton ne vaut plus, ou la portée ne suffit pas), traiter
    l'absence de l'agenda, ou réessayer plus tard. Le message de Google n'est
    pas relayé — il cite l'objet demandé.
    """
    code = reponse.status_code
    _journal.warning("Google : réponse %s pour %s %s", code, methode, url)
    if absence_toleree and code in (httpx.codes.NOT_FOUND, httpx.codes.GONE):
        raise AgendaAbsentError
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
