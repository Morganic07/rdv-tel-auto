"""Relire les agendas, et reconnaître ce qu'on y a écrit soi-même.

Le chauffeur peut déplacer une course depuis son téléphone. Le backend s'en
aperçoit en relisant l'agenda toutes les `GOOGLE_SYNC_INTERVAL_S` secondes, par
appels **incrémentaux** : Google rend un `syncToken` à la fin d'un balayage, et
ne redonne ensuite que ce qui a changé depuis. C'est la décision D3 du PLAN, et
c'est plus simple que les notifications *push* de Google, qui exigeraient une
URL publique et un réabonnement hebdomadaire.

**Le filtrage de l'écho est le cœur de ce module**, et le risque n° 3 du PLAN.
Sans lui, le backend relit ses propres écritures, les prend pour des
modifications du chauffeur, réagit, réécrit, relit sa réaction — et la boucle ne
s'arrête jamais. Elle ne se manifeste pas par une erreur : par un agenda qui
clignote et un quota d'API épuisé. La parade est l'empreinte que la poussée note
sur la course : un événement dont les horaires donnent la même empreinte est le
nôtre, et il ne s'est rien passé.

**Ce module ne décide rien.** Il rend ce qu'il a vu — modifications, échos,
étrangers — et journalise. L'adoption ou le retour à l'état d'origine est la
story 6.4 ; l'y mêler ferait décider deux modules du même sujet.
"""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.db import transaction_ecriture
from taxi.google import auth, push
from taxi.google.agenda import URL_CALENDRIERS
from taxi.google.appels import RessourceAbsenteError, appeler
from taxi.google.erreurs import GoogleError, JetonAbsentError
from taxi.models import Chauffeur, Course, StatutCourse, maintenant

_journal = logging.getLogger(__name__)

# Ce que le balayage complet regarde, faute de jeton de synchronisation. Vers
# l'arrière parce qu'une course commencée il y a une heure peut encore être
# déplacée par son chauffeur.
FENETRE_ARRIERE = timedelta(hours=2)

# Vers l'avant, **bien au-delà de l'horizon de réservation**, et non aligné sur
# lui : `HORIZON_RESERVATION_JOURS` est un réglage commercial, qui peut être
# réduit un jour où des courses sont déjà posées plus loin. Une borne calquée
# dessus les rendrait alors invisibles à la relecture — le chauffeur les
# déplacerait sans que le planning en sache rien, ce qui est exactement le
# silence que ce module existe pour supprimer. Trente jours coûtent quelques
# événements de plus dans une réponse qu'on ne demande qu'au premier passage.
FENETRE_AVANT = timedelta(days=30)

# Google plafonne à 2500 ; 250 tient largement le planning d'une semaine pour
# trois chauffeurs, et garde les réponses petites.
EVENEMENTS_PAR_PAGE = 250

# Nombre de pages qu'un seul balayage accepte de suivre. Un garde-fou, pas une
# règle métier : sans lui, une réponse qui redonnerait toujours le même
# `nextPageToken` ferait tourner la relecture sans fin, dans une tâche de fond
# que personne ne regarde.
PAGES_MAX = 20

# La tâche de relecture périodique, quand elle tourne. Une seule par processus :
# deux boucles sur le même agenda consommeraient le même jeton de
# synchronisation et se voleraient leurs modifications.
_BOUCLE: asyncio.Task[None] | None = None


class Genre(StrEnum):
    """Ce que le chauffeur a fait de l'événement, vu du backend."""

    DEPLACEE = "deplacee"
    SUPPRIMEE = "supprimee"
    # L'événement existe encore mais ne dit plus d'heure exploitable : passé en
    # journée entière, ou privé de ses dates. C'est une modification, et le pont
    # ne sait pas la lire — la nommer vaut mieux que l'ignorer, parce qu'elle
    # laisse un chauffeur croire qu'il a changé quelque chose.
    ILLISIBLE = "illisible"


@dataclass(frozen=True, slots=True)
class Modification:
    """Une course que le chauffeur a touchée dans son agenda.

    `debut` et `fin` portent ce que l'agenda dit **maintenant**, et
    `ancien_debut` ce que le planning tient pour vrai. La story 6.4 comparera
    les deux pour adopter ou revenir en arrière ; ici, on se contente de les
    rapporter.
    """

    course_id: int
    chauffeur_id: int
    evenement_id: str
    genre: Genre
    ancien_debut: datetime
    debut: datetime | None = None
    fin: datetime | None = None


@dataclass(slots=True)
class Relecture:
    """Ce qu'une passe sur un agenda a trouvé.

    `echos` n'est pas décoratif : c'est le compteur qui dit que le filtrage
    fonctionne. À zéro modification et zéro écho, on ne sait pas si le pont est
    silencieux ou aveugle ; le test central de la story 6.3 lit ce champ-là.
    """

    chauffeur_id: int
    modifications: list[Modification] = field(default_factory=list)
    echos: int = 0
    etrangers: int = 0
    balayage_complet: bool = False


async def relire_les_agendas(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> list[Relecture]:
    """Relit l'agenda de chaque chauffeur qui en a un, l'un après l'autre.

    En série et non en parallèle : trois chauffeurs, une relecture toutes les
    quarante-cinq secondes, et chaque passe écrit un jeton de synchronisation en
    base. Les mener de front ferait se croiser ces écritures pour économiser
    quelques centaines de millisecondes que personne n'attend.

    L'échec d'un agenda n'arrête pas les autres : un chauffeur dont le jeton est
    révoqué ne doit pas priver les deux autres de leur synchronisation.
    """
    relectures: list[Relecture] = []
    for chauffeur_id in await _chauffeurs_relisables(fabrique):
        try:
            relectures.append(
                await relire_un_agenda(
                    fabrique, chauffeur_id, settings=settings, client=client
                )
            )
        except GoogleError as echec:
            _journal.warning(
                "Google : agenda du chauffeur %s non relu (%s)", chauffeur_id, echec
            )
    return relectures


async def relire_un_agenda(
    fabrique: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> Relecture:
    """Relit un agenda depuis son jeton, et classe ce qui en revient.

    Le jeton de synchronisation n'est écrit **qu'à la fin**, une fois les
    modifications classées : posé plus tôt, une panne au milieu du classement
    ferait repartir la relecture suivante d'après les changements qu'on vient
    de perdre — et le déplacement d'un chauffeur ne serait jamais vu.
    """
    async with fabrique() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        if chauffeur is None or not chauffeur.calendrier_google:
            return Relecture(chauffeur_id=chauffeur_id)
        agenda_id = chauffeur.calendrier_google
        jeton_sync = chauffeur.sync_token_google

    try:
        jeton = await auth.jeton_acces(chauffeur_id, settings=settings, client=client)
    except JetonAbsentError:
        _journal.info(
            "Google : chauffeur %s sans autorisation, agenda non relu", chauffeur_id
        )
        return Relecture(chauffeur_id=chauffeur_id)

    try:
        evenements, prochain_jeton, complet = await _balayer(
            agenda_id, jeton_sync, jeton_acces=jeton, client=client
        )
    except RessourceAbsenteError:
        # **L'agenda n'existe plus** : le chauffeur l'a supprimé de son compte.
        # Une réponse, pas une panne — la story 6.1 le recrée à la prochaine
        # autorisation. Rien n'est noté, ni jeton ni modification : il n'y avait
        # rien à lire, et le jeton qu'on garde resservira si l'agenda revient.
        #
        # La garde est **ici** parce que `RessourceAbsenteError` n'est pas de la
        # famille `GoogleError` : laissée sortir, elle échappait au filet de
        # `relire_les_agendas` et arrêtait la relecture de tous les chauffeurs
        # suivants, à cette passe comme aux suivantes. Un chauffeur qui range
        # son agenda privait les deux autres de leur synchronisation, sans autre
        # trace qu'un « passe de relecture en échec » qui ne nomme personne.
        _journal.warning(
            "Google : agenda %r du chauffeur %s introuvable, rien à relire",
            agenda_id,
            chauffeur_id,
        )
        return Relecture(chauffeur_id=chauffeur_id)
    relecture = await _classer(fabrique, chauffeur_id, evenements)
    relecture.balayage_complet = complet

    if prochain_jeton:
        await _noter_le_jeton(fabrique, chauffeur_id, prochain_jeton)
    else:
        # Google rend `nextSyncToken` sur la dernière page, et lui seul. Son
        # absence n'est pas une panne — une réponse tronquée par le plafond de
        # pages en est privée —, mais elle condamne la relecture suivante à
        # refaire un balayage complet, ce qui doit se voir.
        _journal.warning(
            "Google : relecture de l'agenda du chauffeur %s sans jeton de "
            "synchronisation, la suivante repartira de zéro",
            chauffeur_id,
        )

    if relecture.modifications:
        _journal.warning(
            "Google : %d modification(s) du chauffeur %s à arbitrer",
            len(relecture.modifications),
            chauffeur_id,
        )
    _journal.info(
        "Google : agenda du chauffeur %s relu (%s) — %d modification(s), "
        "%d écho(s), %d événement(s) étranger(s)",
        chauffeur_id,
        # Dit dans le journal, et pas seulement rendu à l'appelant : un
        # balayage complet qui revient à chaque passe est le symptôme d'un
        # jeton qu'on ne mémorise plus, et il ne se voit nulle part ailleurs —
        # la relecture continue de fonctionner, simplement elle repaie tout, à
        # chaque fois. Sans cette mention, le champ n'était lu que par les
        # tests.
        "balayage complet" if relecture.balayage_complet else "incrémental",
        len(relecture.modifications),
        relecture.echos,
        relecture.etrangers,
    )
    return relecture


async def _chauffeurs_relisables(
    fabrique: async_sessionmaker[AsyncSession],
) -> list[int]:
    """Les chauffeurs dont l'agenda est branché, dans l'ordre des identifiants."""
    async with fabrique() as session:
        lignes = await session.scalars(
            select(Chauffeur.id)
            .where(Chauffeur.calendrier_google.is_not(None))
            .order_by(Chauffeur.id)
        )
        return list(lignes)


async def _balayer(
    agenda_id: str,
    jeton_sync: str | None,
    *,
    jeton_acces: str,
    client: httpx.AsyncClient | None,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Rend les événements changés, le prochain jeton, et s'il a fallu tout relire.

    **Un jeton périmé n'est pas une panne.** Google le signale par un 410 —
    l'agenda a trop changé, ou le jeton est trop vieux — et la conduite qu'il
    documente est de recommencer par un balayage complet. Sans cette reprise, la
    synchronisation d'un chauffeur s'arrêterait définitivement sur une erreur
    que personne ne lit, et ses déplacements ne remonteraient plus jamais.
    """
    if jeton_sync:
        try:
            evenements, prochain = await _pages(
                agenda_id, _parametres_incrementaux(jeton_sync), jeton_acces, client
            )
            return evenements, prochain, False
        except RessourceAbsenteError as absence:
            # **410 seulement.** C'est le code par lequel Google déclare un
            # jeton de synchronisation trop vieux, et le seul qui justifie de
            # tout relire. Un 404 dit autre chose — l'agenda lui-même n'est
            # plus là — et retomber sur le balayage complet lui coûtait une
            # seconde requête vouée au même refus, toutes les quarante-cinq
            # secondes, précédée d'un avertissement qui accusait le jeton. On
            # le laisse remonter à la garde de `relire_un_agenda`, qui sait
            # qu'un agenda absent n'est pas une panne.
            if absence.code != httpx.codes.GONE:
                raise
            _journal.warning(
                "Google : jeton de synchronisation périmé pour %r, balayage complet",
                agenda_id,
            )

    evenements, prochain = await _pages(
        agenda_id, _parametres_complets(), jeton_acces, client
    )
    return evenements, prochain, True


def _parametres_incrementaux(jeton_sync: str) -> dict[str, Any]:
    """**Le jeton seul, et surtout pas de bornes de temps.**

    Google refuse `syncToken` accompagné de `timeMin` ou `timeMax` : les bornes
    sont celles du balayage qui a produit le jeton, et les redonner rend une
    erreur qui ressemble à un jeton invalide. `showDeleted` reste indispensable,
    faute de quoi un événement que le chauffeur efface disparaît sans laisser de
    trace — c'est-à-dire exactement la modification qu'on cherche.
    """
    return {
        "syncToken": jeton_sync,
        "showDeleted": "true",
        "singleEvents": "true",
        "maxResults": EVENEMENTS_PAR_PAGE,
    }


def _parametres_complets() -> dict[str, Any]:
    """Le premier balayage, borné à ce qui peut encore bouger."""
    instant = maintenant()
    return {
        "timeMin": (instant - FENETRE_ARRIERE).isoformat(),
        "timeMax": (instant + FENETRE_AVANT).isoformat(),
        "showDeleted": "true",
        "singleEvents": "true",
        "maxResults": EVENEMENTS_PAR_PAGE,
    }


async def _pages(
    agenda_id: str,
    parametres: dict[str, Any],
    jeton_acces: str,
    client: httpx.AsyncClient | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Suit la pagination et rassemble les événements d'un balayage."""
    url = f"{URL_CALENDRIERS}/{quote(agenda_id, safe='')}/events"
    evenements: list[dict[str, Any]] = []
    page: str | None = None
    prochain: str | None = None

    for _ in range(PAGES_MAX):
        charge = await appeler(
            "GET",
            url,
            jeton_acces=jeton_acces,
            client=client,
            absence_toleree=True,
            # La page suivante s'ajoute aux paramètres du balayage plutôt que de
            # les remplacer : Google exige de retrouver la même requête d'une
            # page à l'autre, jeton de synchronisation compris.
            parametres=parametres
            if page is None
            else {**parametres, "pageToken": page},
        )
        lus = charge.get("items")
        if isinstance(lus, list):
            evenements.extend(item for item in lus if isinstance(item, dict))
        prochain = charge.get("nextSyncToken") or None
        page = charge.get("nextPageToken") or None
        if not page:
            return evenements, prochain

    _journal.warning(
        "Google : balayage de %r interrompu au bout de %d pages", agenda_id, PAGES_MAX
    )
    # Pas de jeton rendu : il ne vaudrait que pour ce qu'on a lu, et la suite
    # serait perdue en silence. Le prochain passage refera un balayage complet.
    return evenements, None


async def _classer(
    fabrique: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    evenements: list[dict[str, Any]],
) -> Relecture:
    """Sépare nos échos des modifications du chauffeur, et le reste.

    Le rapprochement se fait par l'identifiant de l'événement, que la poussée
    **calcule** depuis le numéro de course : une suppression retire cet
    identifiant de la course en base, si bien que la retrouver par la colonne
    seule ne marcherait plus au moment précis où il faut reconnaître notre
    propre suppression.
    """
    relecture = Relecture(chauffeur_id=chauffeur_id)
    async with fabrique() as session:
        for evenement in evenements:
            evenement_id = str(evenement.get("id") or "")
            if not evenement_id:
                relecture.etrangers += 1
                continue
            course = await _course_de(session, evenement_id)
            if course is None or course.chauffeur_id != chauffeur_id:
                # Un événement créé à la main dans l'agenda dédié, ou la course
                # d'un autre chauffeur — impossible aujourd'hui, un agenda
                # n'appartenant qu'à un chauffeur, mais le vérifier coûte une
                # comparaison et évite d'attribuer un déplacement au mauvais
                # planning si la colonne venait à être réaffectée.
                relecture.etrangers += 1
                _journal.info(
                    "Google : événement %r sans course connue, ignoré", evenement_id
                )
                continue
            _ranger(relecture, evenement, course, evenement_id)
    return relecture


async def _course_de(session: AsyncSession, evenement_id: str) -> Course | None:
    """La course que cet événement représente, par la colonne ou par son nom."""
    course = await session.scalar(
        select(Course).where(Course.evenement_google == evenement_id)
    )
    if course is not None:
        return course
    course_id = _course_nommee(evenement_id)
    if course_id is None:
        return None
    return await session.get(Course, course_id)


def _course_nommee(evenement_id: str) -> int | None:
    """Le numéro de course qu'un identifiant d'événement porte, s'il en porte un.

    C'est l'envers de `push.identifiant_evenement`. Un identifiant qui ne suit
    pas cette forme vient d'ailleurs — le chauffeur a créé l'événement
    lui-même — et ne désigne aucune course.
    """
    if not evenement_id.startswith(push.PREFIXE_EVENEMENT):
        return None
    reste = evenement_id[len(push.PREFIXE_EVENEMENT) :]
    # `isascii()` avec `isdigit()`, et ce n'est pas une ceinture de plus :
    # `"²".isdigit()` vaut True quand `int("²")` lève. La `ValueError` sortirait
    # d'ici, traverserait le classement et tuerait la passe entière — pour un
    # caractère que Google ne produit pas, mais que rien n'empêche de trouver
    # dans un identifiant écrit à la main.
    #
    # L'autre façon de faire lever `int()` est une chaîne de plus de 4 300
    # chiffres (`sys.get_int_max_str_digits`, mesuré). Elle n'est pas
    # atteignable ici : Google borne un identifiant d'événement à 1 024
    # caractères, et `events.list` ne rend que ce qu'il a accepté.
    return int(reste) if reste.isascii() and reste.isdigit() else None


def _ranger(
    relecture: Relecture,
    evenement: dict[str, Any],
    course: Course,
    evenement_id: str,
) -> None:
    """Décide si cet événement est notre écho ou une modification du chauffeur."""
    if str(evenement.get("status") or "") == "cancelled":
        if course.statut is StatutCourse.ANNULEE:
            # Nous l'avons retiré nous-mêmes en annulant la course.
            relecture.echos += 1
            return
        relecture.modifications.append(
            Modification(
                course_id=course.id,
                chauffeur_id=course.chauffeur_id,
                evenement_id=evenement_id,
                genre=Genre.SUPPRIMEE,
                ancien_debut=course.debut,
            )
        )
        return

    debut = _instant(evenement.get("start"))
    fin = _instant(evenement.get("end"))
    if debut is None or fin is None:
        relecture.modifications.append(
            Modification(
                course_id=course.id,
                chauffeur_id=course.chauffeur_id,
                evenement_id=evenement_id,
                genre=Genre.ILLISIBLE,
                ancien_debut=course.debut,
            )
        )
        return

    if push.empreinte_de(debut, fin) == course.empreinte_google:
        # **Le filtrage de l'écho.** L'événement dit exactement ce que nous y
        # avons écrit : il ne s'est rien passé, et réagir ici relancerait une
        # poussée, donc une relecture, donc une réaction.
        relecture.echos += 1
        return

    relecture.modifications.append(
        Modification(
            course_id=course.id,
            chauffeur_id=course.chauffeur_id,
            evenement_id=evenement_id,
            genre=Genre.DEPLACEE,
            ancien_debut=course.debut,
            debut=debut,
            fin=fin,
        )
    )


def _instant(borne: Any) -> datetime | None:
    """Lit un `start` ou un `end` de Google, ou rend `None` s'il n'en est pas un.

    Un événement passé en journée entière porte `date` et non `dateTime` : il
    n'a plus d'heure, donc plus rien à comparer au planning. Rendre minuit
    serait inventer une réponse — le chauffeur n'a pas dit « à minuit », il a
    dit « ce jour-là ».
    """
    if not isinstance(borne, dict):
        return None
    brut = borne.get("dateTime")
    if not isinstance(brut, str):
        return None
    try:
        lu = datetime.fromisoformat(brut)
    except ValueError:
        _journal.warning("Google : horaire illisible dans un événement (%r)", brut)
        return None
    # Un `dateTime` sans offset n'existe pas dans les réponses de Google, qui
    # les rend toujours situés. S'il en venait un, le lire en UTC ferait dériver
    # la comparaison de deux heures en été — assez pour prendre un événement
    # intact pour un déplacement.
    if lu.tzinfo is None:
        _journal.warning("Google : horaire sans fuseau (%r), événement ignoré", brut)
        return None
    return lu.astimezone(UTC)


async def _noter_le_jeton(
    fabrique: async_sessionmaker[AsyncSession], chauffeur_id: int, jeton_sync: str
) -> None:
    """Mémorise où en est la relecture de cet agenda."""
    async with fabrique() as session, transaction_ecriture(session):
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        if chauffeur is None:
            return
        chauffeur.sync_token_google = jeton_sync


def demarrer_la_boucle(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings | None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Lance la relecture périodique, si le pont est configuré.

    Même garde que la poussée : sans identifiants Google, il n'y a pas de pont,
    et le backend tourne très bien sans — ce que la story 6.5 exige.
    """
    global _BOUCLE
    if settings is None or not settings.google_client_id.strip():
        return
    if _BOUCLE is not None and not _BOUCLE.done():
        _journal.warning("Google : la relecture périodique tourne déjà")
        return
    _BOUCLE = asyncio.create_task(_boucler(fabrique, settings=settings, client=client))


async def arreter_la_boucle() -> None:
    """Arrête la relecture périodique et attend qu'elle ait rendu la main.

    **L'annulation peut tomber au milieu d'une passe**, entre les événements lus
    et le jeton mémorisé, et c'est sans conséquence : le jeton s'écrit en une
    transaction, donc jamais à moitié, et la passe suivante repartira de
    l'ancien. Elle relira alors des modifications déjà vues — que la story 6.4
    comparera à l'état de la base, où elles n'auront rien changé. Perdre du
    travail est ici préférable à en inventer.
    """
    global _BOUCLE
    if _BOUCLE is None:
        return
    tache, _BOUCLE = _BOUCLE, None
    tache.cancel()
    # L'annulation attendue : c'est nous qui venons de la demander. La laisser
    # remonter la ferait apparaître dans l'arrêt du processus, qui n'a rien à en
    # faire — et `suppress` dit cela mieux qu'un `except … pass`, que les
    # conventions du dépôt interdisent par ailleurs.
    with suppress(asyncio.CancelledError):
        await tache


async def _boucler(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> None:
    """Relit tous les agendas, à intervalle régulier, jusqu'à l'arrêt.

    **L'attente vient d'abord.** Au démarrage, le pont n'a encore rien poussé et
    l'application finit de se monter ; relire tout de suite ne trouverait rien
    et ferait partir une requête pendant que le cycle de vie s'installe. C'est
    aussi ce qui laisse un test dérouler ce cycle sans qu'aucun appel sortant ne
    parte.

    Aucune erreur ne sort d'ici : une exception laissée s'échapper tuerait la
    tâche, et la synchronisation s'arrêterait pour de bon — en silence, jusqu'au
    prochain redémarrage.
    """
    intervalle = settings.google_sync_interval_s
    while True:
        await asyncio.sleep(intervalle)
        try:
            await relire_les_agendas(fabrique, settings=settings, client=client)
        except asyncio.CancelledError:
            raise
        except Exception:
            _journal.exception("Google : passe de relecture en échec")
