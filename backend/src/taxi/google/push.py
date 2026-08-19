"""Le planning poussé vers l'agenda du chauffeur, hors du temps de parole.

Le backend décide, Google affiche (décision D2). Toute écriture qui a tenu en
base part donc vers l'agenda du chauffeur concerné — une course posée, décalée
ou annulée —, et c'est ce qu'il lit sur son téléphone à la place d'une interface
qu'on n'écrira pas.

**Hors du temps de parole**, et c'est un critère de la story, pas un confort :
le client patiente au téléphone pendant qu'on lui confirme sa course, et un
aller-retour vers Google s'entendrait comme un blanc. La poussée part donc en
tâche de fond, après que l'opération a rendu sa réponse. Le corollaire est
qu'elle **ne peut plus rien refuser** : ce qui échoue ici se journalise et
s'oublie, la course reste posée, et le client a déjà raccroché.

**Ce module n'est jamais appelé par une façade.** Les deux — REST et MCP —
traduisent une requête vers `operations.py` et rien d'autre ; y brancher la
poussée l'aurait écrite deux fois, et la seconde aurait fini par diverger.
C'est donc `operations` qui la déclenche, au même endroit pour tout le monde.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from taxi.config import Settings
from taxi.db import transaction_ecriture
from taxi.google import auth
from taxi.google.agenda import URL_CALENDRIERS
from taxi.google.appels import (
    RessourceAbsenteError,
    RessourceExistanteError,
    appeler,
)
from taxi.google.erreurs import AgendaIntrouvableError, GoogleError, JetonAbsentError
from taxi.models import Course, StatutCourse

_journal = logging.getLogger(__name__)

# Préfixe des identifiants d'événement. Google les veut en base32hex — les
# lettres `a` à `v` et les chiffres —, ce que « taxi » suivi d'un nombre
# respecte. L'identifiant est **calculé**, jamais tiré au sort : c'est lui qui
# rend la poussée rejouable, en faisant échouer une seconde création au lieu de
# poser un doublon dans l'agenda du chauffeur.
PREFIXE_EVENEMENT = "taxi"

# Les tâches de poussée en vol. Une référence est gardée parce que
# `asyncio.create_task` n'en garde aucune : sans cet ensemble, le ramasse-miettes
# peut collecter une tâche en cours et la poussée disparaît sans trace ni erreur
# — c'est écrit dans la documentation d'asyncio, et c'est le genre de perte qui
# ne se voit qu'en regardant l'agenda le lendemain.
_TACHES: set[asyncio.Task[None]] = set()


@dataclass(frozen=True, slots=True)
class Poussee:
    """Ce qu'une poussée a laissé dans l'agenda, et dans la course.

    `supprime` distingue l'annulation du reste : c'est le seul cas où la course
    garde sa ligne en base et perd sa place dans l'agenda.
    """

    course_id: int
    evenement_id: str
    empreinte: str
    supprime: bool


def identifiant_evenement(course_id: int) -> str:
    """Identifiant de l'événement Google d'une course, calculé et non tiré."""
    return f"{PREFIXE_EVENEMENT}{course_id}"


def empreinte_de(debut: datetime, fin: datetime) -> str:
    """Empreinte des horaires poussés, telle que la relecture la recalculera.

    **Seulement les horaires**, et c'est un choix. L'empreinte sert à la story
    6.3 : reconnaître, dans un événement relu chez Google, notre propre
    écriture, pour ne pas réagir à notre écho. Ce que le chauffeur peut changer
    et qui compte pour le planning, c'est l'heure et la durée — pas le titre ni
    la description, qu'il peut annoter sans que le planning bouge d'une minute.
    Y mettre le libellé ferait prendre une note personnelle pour un déplacement.

    Les instants sont ramenés en UTC avant d'être hachés : Google rend les
    dateTime dans le fuseau de l'agenda, si bien que la chaîne qu'il renvoie
    n'est jamais celle qu'on a envoyée. Comparer les représentations ferait voir
    une modification du chauffeur à chaque relecture, sur un événement que
    personne n'a touché — la boucle infinie que le risque n° 3 du PLAN nomme.
    """
    marque = f"{debut.astimezone(UTC).isoformat()}|{fin.astimezone(UTC).isoformat()}"
    return sha256(marque.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _ACourseAPousser:
    """Ce qu'il faut savoir d'une course pour l'écrire chez Google.

    Recopié hors de la session : les appels réseau qui suivent durent, et une
    relation ORM relue après la fermeture lèverait `MissingGreenlet` au milieu
    d'une tâche de fond, c'est-à-dire là où personne ne regarde.
    """

    course_id: int
    chauffeur_id: int
    agenda_id: str
    evenement_id: str | None
    annulee: bool
    debut: datetime
    fin: datetime
    depart: str
    destination: str
    prenom: str
    telephone: str


def programmer(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    *,
    settings: Settings | None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Lance la poussée d'une course en tâche de fond, et rend la main aussitôt.

    **Sans réglages, il n'y a pas de pont.** Les opérations du domaine acceptent
    un `settings` optionnel, et une bonne part des tests les appellent sans :
    le miroir est une fonction du déploiement, pas du planning, et une course
    posée sans configuration Google est une course posée. Même chose quand
    `GOOGLE_CLIENT_ID` est vide — c'est ainsi que le backend tourne sans Google,
    ce que la story 6.5 exige.

    Rien de ce qui se passe ensuite ne peut remonter jusqu'ici : la tâche
    attrape tout et journalise. Une exception laissée s'échapper d'une tâche de
    fond n'est signalée qu'au ramassage de l'objet, sous la forme d'un
    « Task exception was never retrieved » sans contexte.
    """
    if settings is None or not settings.google_client_id.strip():
        return
    tache = asyncio.create_task(
        _pousser_sans_bruit(fabrique, course_id, settings=settings, client=client)
    )
    _TACHES.add(tache)
    tache.add_done_callback(_TACHES.discard)


async def attendre_les_poussees() -> None:
    """Attend les poussées en vol. Pour l'arrêt du processus, et pour les tests.

    À l'arrêt, parce que le client HTTP partagé et le moteur de base sont fermés
    par le cycle de vie : une poussée encore en vol se réveillerait sur un
    client fermé et disparaîtrait sur une erreur qui ne désigne rien.

    Dans les tests, parce qu'une tâche de fond n'est pas observable autrement —
    et qu'un test qui ne l'attend pas mesure l'absence de son propre appel.
    """
    while _TACHES:
        await asyncio.gather(*tuple(_TACHES), return_exceptions=True)


async def _pousser_sans_bruit(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> None:
    """Pousse, et ne laisse jamais rien remonter à la boucle d'événements."""
    try:
        await pousser_une_course(fabrique, course_id, settings=settings, client=client)
    # `GoogleError` seule : `JetonAbsentError` en dérive, et l'énumérer à côté
    # donnerait à croire qu'elle vient d'ailleurs.
    except GoogleError as echec:
        # Attendu : Google en panne, jeton révoqué, agenda supprimé. La course
        # est posée, le client a raccroché, et l'agenda rattrapera au prochain
        # passage — c'est la story 6.5 qui en fera un rejeu.
        _journal.warning("Google : course %s non poussée (%s)", course_id, echec)
    except asyncio.CancelledError:
        # L'arrêt du processus. Se journalise et se propage : l'avaler ferait
        # croire à `attendre_les_poussees` que la tâche a fini son travail.
        _journal.warning("Google : poussée de la course %s annulée", course_id)
        raise
    except Exception:
        _journal.exception("Google : échec imprévu en poussant la course %s", course_id)


async def pousser_une_course(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> Poussee | None:
    """Écrit une course dans l'agenda de son chauffeur, ou dit pourquoi non.

    Rend `None` quand il n'y a rien à faire — course disparue, chauffeur sans
    agenda, chauffeur qui n'a pas autorisé l'accès. Ce ne sont pas des échecs :
    un chauffeur peut très bien travailler sans avoir branché son agenda, et le
    planning ne dépend de Google en rien.

    **Aucun appel réseau dans une transaction.** Les deux passes du dépôt : on
    lit ce qu'il faut, on ferme, on parle à Google, puis on rouvre pour écrire
    l'identifiant et l'empreinte. Le verrou d'écriture de SQLite tient cinq
    secondes ; un aller-retour vers Google tenu à l'intérieur ferait expirer une
    réservation concurrente sur un « database is locked ».
    """
    a_pousser = await _relire(fabrique, course_id)
    if a_pousser is None:
        return None

    try:
        jeton = await auth.jeton_acces(
            a_pousser.chauffeur_id, settings=settings, client=client
        )
    except JetonAbsentError:
        _journal.info(
            "Google : chauffeur %s sans autorisation, course %s non poussée",
            a_pousser.chauffeur_id,
            course_id,
        )
        return None

    if a_pousser.annulee:
        return await _retirer(fabrique, a_pousser, jeton=jeton, client=client)
    return await _ecrire(fabrique, a_pousser, settings, jeton=jeton, client=client)


async def _relire(
    fabrique: async_sessionmaker[AsyncSession], course_id: int
) -> _ACourseAPousser | None:
    """Charge la course et tout ce qui l'accompagne, en une fois."""
    async with fabrique() as session:
        course = await session.scalar(
            select(Course)
            .options(selectinload(Course.client), selectinload(Course.chauffeur))
            .where(Course.id == course_id)
        )
        if course is None:
            # La course a disparu entre l'écriture et la tâche de fond. Rien à
            # pousser, et rien d'alarmant : un `warning` parce que ça ne devrait
            # pas arriver, le dépôt ne supprimant aucune course.
            _journal.warning(
                "Google : course %s introuvable, rien à pousser", course_id
            )
            return None
        agenda_id = course.chauffeur.calendrier_google
        if not agenda_id:
            _journal.info(
                "Google : chauffeur %s sans agenda, course %s non poussée",
                course.chauffeur_id,
                course_id,
            )
            return None
        return _ACourseAPousser(
            course_id=course.id,
            chauffeur_id=course.chauffeur_id,
            agenda_id=agenda_id,
            evenement_id=course.evenement_google,
            annulee=course.statut is StatutCourse.ANNULEE,
            debut=course.debut,
            fin=course.fin,
            depart=course.depart,
            destination=course.destination,
            prenom=course.client.prenom,
            telephone=course.client.telephone,
        )


def _url_evenements(agenda_id: str) -> str:
    return f"{URL_CALENDRIERS}/{quote(agenda_id, safe='')}/events"


def _url_evenement(agenda_id: str, evenement_id: str) -> str:
    return f"{_url_evenements(agenda_id)}/{quote(evenement_id, safe='')}"


def _corps(a_pousser: _ACourseAPousser, reglages: Settings) -> dict[str, object]:
    """L'événement tel que le chauffeur le lira sur son téléphone.

    Le titre porte le prénom et le point de rendez-vous : c'est ce qui tient sur
    une ligne d'agenda, et c'est ce dont il a besoin à l'heure dite. `location`
    reprend le départ seul, parce que c'est le champ que son téléphone ouvre
    dans une application de navigation — y mettre les deux adresses lui ferait
    ouvrir un itinéraire vers un texte que rien ne sait lire.

    Les horaires portent leur fuseau : sans `timeZone`, Google interprète un
    `dateTime` sans offset dans celui du calendrier, et une heure d'été mal lue
    envoie le chauffeur une heure trop tard.
    """
    fuseau = reglages.compagnie_timezone
    description = (
        f"Client : {a_pousser.prenom} — {a_pousser.telephone}\n"
        f"Départ : {a_pousser.depart}\n"
        f"Destination : {a_pousser.destination}\n"
        f"Course n° {a_pousser.course_id}, posée par le standard téléphonique."
    )
    return {
        "summary": f"{a_pousser.prenom} — {a_pousser.depart}",
        "location": a_pousser.depart,
        "description": description,
        "start": {"dateTime": a_pousser.debut.isoformat(), "timeZone": fuseau},
        "end": {"dateTime": a_pousser.fin.isoformat(), "timeZone": fuseau},
    }


async def _ecrire(
    fabrique: async_sessionmaker[AsyncSession],
    a_pousser: _ACourseAPousser,
    reglages: Settings,
    *,
    jeton: str,
    client: httpx.AsyncClient | None,
) -> Poussee:
    """Crée l'événement, ou le remet dans l'état que la base décrit.

    Les deux branches convergent, et c'est voulu : une mise à jour dont
    l'événement a disparu — le chauffeur l'a effacé de son agenda — retombe sur
    la création. Sans cela, une course déplacée après un effacement ne
    reparaîtrait jamais, et le chauffeur aurait un planning amputé d'une course
    que le backend croit affichée.
    """
    evenement_id = a_pousser.evenement_id or identifiant_evenement(a_pousser.course_id)
    corps = _corps(a_pousser, reglages)

    if a_pousser.evenement_id:
        try:
            await appeler(
                "PATCH",
                _url_evenement(a_pousser.agenda_id, evenement_id),
                jeton_acces=jeton,
                client=client,
                json=corps,
                absence_toleree=True,
            )
        except RessourceAbsenteError:
            _journal.warning(
                "Google : événement %r effacé de l'agenda, il est reposé",
                evenement_id,
            )
            await _creer(a_pousser, evenement_id, corps, jeton=jeton, client=client)
    else:
        await _creer(a_pousser, evenement_id, corps, jeton=jeton, client=client)

    empreinte = empreinte_de(a_pousser.debut, a_pousser.fin)
    await _memoriser(fabrique, a_pousser.course_id, evenement_id, empreinte)
    _journal.info(
        "Google : course %s poussée vers l'agenda du chauffeur %s (%r)",
        a_pousser.course_id,
        a_pousser.chauffeur_id,
        evenement_id,
    )
    return Poussee(
        course_id=a_pousser.course_id,
        evenement_id=evenement_id,
        empreinte=empreinte,
        supprime=False,
    )


async def _creer(
    a_pousser: _ACourseAPousser,
    evenement_id: str,
    corps: dict[str, object],
    *,
    jeton: str,
    client: httpx.AsyncClient | None,
) -> None:
    """Pose l'événement sous son identifiant calculé, ou le met à jour s'il est là.

    Le conflit n'est pas une panne : il dit que Google a l'événement et que la
    base l'ignore — une écriture interrompue entre les deux. La conduite est
    alors la mise à jour, et surtout pas un second essai, qui échouerait à
    l'identique pour toujours.

    L'absence non plus n'est pas une panne, et c'est la story 6.5 qui l'a rendu
    nécessaire. L'URL visée ne nomme qu'une chose — l'agenda —, si bien qu'un
    404 y désigne l'agenda et rien d'autre : le chauffeur l'a supprimé de son
    compte. Traduite en indisponibilité de service, comme avant, cette réponse
    faisait suspendre le rejeu pour tous les chauffeurs à cause d'un seul, et
    toutes les quarante-cinq secondes, sur une panne qui n'existait pas.
    """
    try:
        await appeler(
            "POST",
            _url_evenements(a_pousser.agenda_id),
            jeton_acces=jeton,
            client=client,
            json={**corps, "id": evenement_id},
            conflit_tolere=True,
            absence_toleree=True,
        )
    except RessourceAbsenteError as absente:
        raise AgendaIntrouvableError(
            f"L'agenda {a_pousser.agenda_id!r} du chauffeur "
            f"{a_pousser.chauffeur_id} n'existe plus (HTTP {absente.code}) : "
            f"le chauffeur doit repasser par le lien d'autorisation."
        ) from absente
    except RessourceExistanteError:
        _journal.warning(
            "Google : événement %r déjà chez Google, il est mis à jour",
            evenement_id,
        )
        await appeler(
            "PATCH",
            _url_evenement(a_pousser.agenda_id, evenement_id),
            jeton_acces=jeton,
            client=client,
            json=corps,
        )


async def _retirer(
    fabrique: async_sessionmaker[AsyncSession],
    a_pousser: _ACourseAPousser,
    *,
    jeton: str,
    client: httpx.AsyncClient | None,
) -> Poussee | None:
    """Retire de l'agenda une course annulée, et oublie son événement.

    Une course annulée qui n'a jamais été poussée n'a rien à retirer : le cas
    arrive dès qu'un chauffeur branche son agenda après coup, et un `DELETE` sur
    un identifiant que Google ne connaît pas n'apprendrait rien à personne.
    """
    if not a_pousser.evenement_id:
        return None
    try:
        await appeler(
            "DELETE",
            _url_evenement(a_pousser.agenda_id, a_pousser.evenement_id),
            jeton_acces=jeton,
            client=client,
            absence_toleree=True,
            corps_attendu=False,
        )
    except RessourceAbsenteError:
        # Le chauffeur l'avait déjà effacé. C'est le résultat voulu.
        _journal.info(
            "Google : événement %r déjà absent de l'agenda", a_pousser.evenement_id
        )
    await _memoriser(fabrique, a_pousser.course_id, None, None)
    _journal.info(
        "Google : course %s retirée de l'agenda du chauffeur %s",
        a_pousser.course_id,
        a_pousser.chauffeur_id,
    )
    return Poussee(
        course_id=a_pousser.course_id,
        evenement_id=a_pousser.evenement_id,
        empreinte="",
        supprime=True,
    )


async def _memoriser(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    evenement_id: str | None,
    empreinte: str | None,
) -> None:
    """Note dans la course ce que Google en sait désormais.

    L'empreinte est ce qui rendra la relecture de la story 6.3 capable de
    distinguer notre écho d'une modification du chauffeur. L'écrire **après**
    l'appel, jamais avant : posée d'avance, elle décrirait une version que
    Google n'a peut-être pas reçue, et la relecture prendrait alors la vraie
    version pour une modification à adopter.
    """
    async with fabrique() as session, transaction_ecriture(session):
        course = await session.get(Course, course_id)
        if course is None:
            _journal.warning(
                "Google : course %s disparue avant d'être notée", course_id
            )
            return
        course.evenement_google = evenement_id
        course.empreinte_google = empreinte
