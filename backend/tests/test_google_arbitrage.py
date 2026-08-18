"""L'adoption d'une modification du chauffeur, ou son annulation.

Le critère de la story 6.4 tient en trois membres : un déplacement compatible
est **adopté en base** ; un déplacement qui crée un conflit est **annulé — et
l'événement retrouve sa place d'origine dans Google** ; le rejet est
**journalisé**.

Le troisième compte autant que les deux autres : sans trace, personne ne peut
comprendre après coup pourquoi un chauffeur a vu sa modification disparaître.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.db import transaction_ecriture
from taxi.google import agenda, arbitrage, auth, pull, push
from taxi.models import Chauffeur, Client, Course, EntreeJournal, StatutCourse

DEBUT = datetime(2026, 6, 3, 16, 0, tzinfo=UTC)
DUREE_S = 600
FIN = DEBUT + timedelta(seconds=DUREE_S)
# La veille des courses : l'arbitrage pose les bornes commerciales, et une
# course datée du passé de la machine serait rejetée pour cette raison-là plutôt
# que pour celle qu'un test interroge.
MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

BAN = "https://ban.test"
OSRM = "https://osrm.test"

AGENDA_ID = "c_9f3b@group.calendar.google.com"
AGENDA_ENCODE = AGENDA_ID.replace("@", "%40")
URL_EVENEMENTS = f"{agenda.URL_CALENDRIERS}/{AGENDA_ENCODE}/events"

DEPART = "12 Rue du Faubourg Saint-Antoine 75012 Paris"
DESTINATION = "Place Louis Armand 75012 Paris"


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fige l'horloge que lisent les bornes commerciales de l'arbitrage."""
    monkeypatch.setattr(arbitrage, "maintenant", lambda: MAINTENANT)


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "ban_base_url": BAN,
        "osrm_base_url": OSRM,
        "google_client_id": "client-de-test.apps.googleusercontent.com",
        "google_client_secret": "secret-de-l-application",  # pragma: allowlist secret
        "google_token_dir": tmp_path / "google",
        "compagnie_timezone": "Europe/Paris",
        "marge_repositionnement_min": 5,
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def poser_un_jeton(chauffeur_id: int, reglage: Settings) -> None:
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=chauffeur_id,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=datetime.now(UTC) + timedelta(hours=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )


async def un_chauffeur(
    sessions: async_sessionmaker[AsyncSession], nom: str = "Karim"
) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(nom=nom, calendrier_google=AGENDA_ID)
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def une_course(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    debut: datetime = DEBUT,
    statut: StatutCourse = StatutCourse.PREVUE,
    evenement: str | None = "taxi1",
    prenom: str = "Sonia",
    telephone: str = "+33600000001",
    depart_latitude: float = 48.8517,
    depart_longitude: float = 2.3757,
) -> int:
    async with sessions() as session:
        client = await session.scalar(
            select(Client).where(Client.telephone == telephone)
        )
        if client is None:
            client = Client(telephone=telephone, prenom=prenom)
            session.add(client)
            await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart=DEPART,
            depart_latitude=depart_latitude,
            depart_longitude=depart_longitude,
            destination=DESTINATION,
            destination_latitude=48.8443,
            destination_longitude=2.3743,
            debut=debut,
            duree_trajet_s=DUREE_S,
            statut=statut,
            evenement_google=evenement,
            empreinte_google=push.empreinte_de(
                debut, debut + timedelta(seconds=DUREE_S)
            ),
        )
        session.add(course)
        await session.commit()
        return course.id


def simuler_google() -> dict[str, respx.Route]:
    """Les écritures d'événements, et OSRM pour la règle de conflit."""
    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {"duration": float(DUREE_S), "distance": 2310.4, "legs": []}
                ],
                "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
            },
        )
    )
    return {
        "creation": respx.post(url__startswith=URL_EVENEMENTS).mock(
            return_value=httpx.Response(200, json={"id": "taxi1"})
        ),
        "mise_a_jour": respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
            return_value=httpx.Response(200, json={"id": "taxi1"})
        ),
        "suppression": respx.delete(url__startswith=f"{URL_EVENEMENTS}/").mock(
            return_value=httpx.Response(204)
        ),
    }


def deplacement(
    course_id: int,
    chauffeur_id: int,
    *,
    vers: datetime,
    depuis: datetime = DEBUT,
) -> pull.Modification:
    return pull.Modification(
        course_id=course_id,
        chauffeur_id=chauffeur_id,
        evenement_id="taxi1",
        genre=pull.Genre.DEPLACEE,
        ancien_debut=depuis,
        debut=vers,
        fin=vers + timedelta(seconds=DUREE_S),
    )


async def debut_en_base(
    sessions: async_sessionmaker[AsyncSession], course_id: int
) -> datetime:
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.debut


async def traces(
    sessions: async_sessionmaker[AsyncSession],
) -> list[EntreeJournal]:
    async with sessions() as session:
        lignes = await session.scalars(
            select(EntreeJournal).where(EntreeJournal.operation == arbitrage.OPERATION)
        )
        return list(lignes)


# --- Le premier membre du critère : l'adoption --------------------------------


@respx.mock
async def test_un_deplacement_compatible_est_adopte_en_base(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur avance sa course d'un quart d'heure, le planning est libre.

    Adopter veut dire deux choses, et les deux sont vérifiées : la base porte le
    nouvel horaire, et l'agenda est remis d'accord avec elle — sans quoi
    l'empreinte resterait celle de l'ancien horaire et la relecture suivante
    redécouvrirait la même modification, indéfiniment.

    **Un quart d'heure, et pas une demi-heure.** C'est ce qui rend le test
    discriminant : la course dure dix minutes et le repositionnement quinze de
    plus, si bien qu'à +15 min le nouveau créneau chevauche l'ancien. Sans
    `course_ignoree`, la course se déclarerait en conflit **avec elle-même** et
    rien ne serait jamais adopté ; mesuré, un déplacement de +30 min laissait
    passer cette faute-là sans qu'aucun test ne tombe.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    vers = DEBUT + timedelta(minutes=15)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=vers),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.ADOPTEE
    assert await debut_en_base(sessions_independantes, course_id) == vers
    assert routes["mise_a_jour"].call_count == 1
    envoye = json.loads(routes["mise_a_jour"].calls.last.request.content)
    assert envoye["start"]["dateTime"].startswith("2026-06-03T16:15:00")


@respx.mock
async def test_l_adoption_note_la_nouvelle_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans elle, la relecture suivante reverrait la modification qu'on vient
    d'adopter et la rejouerait sans fin — le risque n° 3 du PLAN, atteint par
    l'autre bout."""
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    vers = DEBUT + timedelta(minutes=30)

    await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=vers),
        settings=reglage,
    )

    async with sessions_independantes() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        assert course.empreinte_google == push.empreinte_de(
            vers, vers + timedelta(seconds=DUREE_S)
        )


# --- Le deuxième : le retour à l'état d'origine -------------------------------


@respx.mock
async def test_un_deplacement_en_conflit_est_annule_et_l_evenement_repose(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur pousse sa course sur une autre déjà posée.

    La règle de conflit refuse — c'est `planning.py` qui le dit, et ce module ne
    la réécrit pas —, la base ne bouge pas, et l'événement est **reposé à son
    horaire d'origine**. Sans cette dernière écriture, le chauffeur garderait
    sous les yeux l'horaire qu'il a choisi et croirait sa modification acceptée.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    # Une seconde course du même chauffeur, une heure plus tard : s'y superposer
    # est exactement ce que la règle de conflit interdit.
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=1),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(hours=1)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT
    envoye = json.loads(routes["mise_a_jour"].calls.last.request.content)
    assert envoye["start"]["dateTime"].startswith("2026-06-03T16:00:00")


@respx.mock
async def test_une_course_supprimee_de_l_agenda_y_est_reposee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le backend est la source de vérité : une course ne s'annule pas depuis
    l'agenda. L'événement effacé est recréé — la poussée s'en charge, un `PATCH`
    sur un événement absent retombant sur la création."""
    routes = simuler_google()
    routes["mise_a_jour"].mock(return_value=httpx.Response(404, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        pull.Modification(
            course_id=course_id,
            chauffeur_id=chauffeur_id,
            evenement_id="taxi1",
            genre=pull.Genre.SUPPRIMEE,
            ancien_debut=DEBUT,
        ),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert routes["creation"].call_count == 1
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_un_evenement_devenu_illisible_est_remis_d_equerre(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Passé en journée entière, l'événement ne dit plus d'heure.

    On ne peut rien adopter d'illisible, et le laisser tel quel laisserait le
    chauffeur croire que sa journée est libre.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        pull.Modification(
            course_id=course_id,
            chauffeur_id=chauffeur_id,
            evenement_id="taxi1",
            genre=pull.Genre.ILLISIBLE,
            ancien_debut=DEBUT,
        ),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert routes["mise_a_jour"].call_count == 1
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_une_duree_changee_par_le_chauffeur_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le début n'a pas bougé : le chauffeur a **étiré** l'événement.

    La durée est mesurée par OSRM et protège la course suivante ; l'adopter
    reviendrait à laisser un chauffeur redéfinir la marge de sécurité de son
    collègue. Aucune écriture en base, et l'agenda est remis d'équerre.

    **La fin est construite à la main**, et c'est tout le sujet : le raccourci
    `deplacement(...)` recalcule toujours `fin = début + durée du planning`, si
    bien qu'il ne décrit pas un étirement mais un événement identique au
    planning. Ce test-là passait sur un motif rendu par erreur, et c'est en
    apprenant à `arbitrage` à distinguer les deux cas qu'il est tombé.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        pull.Modification(
            course_id=course_id,
            chauffeur_id=chauffeur_id,
            evenement_id="taxi1",
            genre=pull.Genre.DEPLACEE,
            ancien_debut=DEBUT,
            debut=DEBUT,
            fin=DEBUT + timedelta(hours=1),
        ),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert "durée" in rendu.motif
    assert routes["mise_a_jour"].call_count == 1
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_un_horaire_hors_bornes_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur fait remonter l'événement dans le passé.

    **La règle de conflit ne voit rien à redire** — il n'y a pas de voisine
    hier —, et l'arbitrage adoptait donc un horaire que le téléphone refuse
    depuis toujours. Deux vérités pour un seul planning, alors que les bornes
    commerciales vivent déjà dans `operations`, à un appel près.

    L'horaire visé est **une heure avant l'instant courant**, et non « la veille
    de la course » : le premier jet visait le 2 juin 16 h, qui est encore devant
    quand il est 12 h le 2 juin. Le test passait au vert en adoptant, et
    j'aurais pris cela pour une réfutation de l'objection.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=MAINTENANT - timedelta(hours=1)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT
    # L'événement retrouve sa place, comme pour un conflit.
    envoye = json.loads(routes["mise_a_jour"].calls.last.request.content)
    assert envoye["start"]["dateTime"].startswith("2026-06-03T16:00:00")


@respx.mock
async def test_un_horaire_au_dela_de_l_horizon_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'autre borne commerciale : la compagnie ne prend rien au-delà de J+7.

    Le chauffeur peut faire glisser un événement de plusieurs semaines sans
    effort ; le planning n'a pas à l'accepter davantage que du téléphone.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=MAINTENANT + timedelta(days=40)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_une_reservation_prise_pendant_la_verification_fait_rejeter(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """**La seconde passe, sous le verrou** — le protocole du dépôt.

    La première vérification parle à OSRM, donc elle dure. Pendant ce temps, une
    réservation téléphonique peut prendre le créneau visé : elle relit le
    planning, y voit notre course encore à son ancienne heure, ne trouve aucun
    conflit et commite. Ne vérifier ensuite que « `debut` n'a pas bougé » ne
    voit rien de cette course-là — elle est neuve, la nôtre est intacte — et les
    deux se chevauchent chez le même chauffeur.

    La concurrence est reproduite là où elle se produit : **pendant** l'appel
    réseau, par un concurrent qui écrit en base au moment où OSRM répond.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    voisine = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=5),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )
    vers = DEBUT + timedelta(hours=2)
    posee = False

    async def repondre_puis_reserver(requete: httpx.Request) -> httpx.Response:
        nonlocal posee
        reponse = httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {"duration": float(DUREE_S), "distance": 2310.4, "legs": []}
                ],
                "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
            },
        )
        if not posee:
            posee = True
            # Le client au téléphone prend le créneau que le chauffeur visait.
            await une_course(
                sessions_independantes,
                chauffeur_id,
                debut=vers + timedelta(minutes=5),
                evenement="taxi3",
                telephone="+33600000003",
                prenom="Lea",
            )
        return reponse

    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(
        side_effect=repondre_puis_reserver
    )

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=vers),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT
    assert await debut_en_base(sessions_independantes, voisine) == DEBUT + timedelta(
        hours=5
    )
    # L'événement retourne à sa place : le chauffeur voit que son déplacement
    # n'a pas pris.
    envoye = json.loads(routes["mise_a_jour"].calls.last.request.content)
    assert envoye["start"]["dateTime"].startswith("2026-06-03T16:00:00")


# --- Le troisième : le rejet journalisé ---------------------------------------


@respx.mock
async def test_le_rejet_est_journalise_avec_son_motif(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """« Le rejet est journalisé », mot pour mot le critère de la story.

    La table `journal` est prévue pour cela depuis le lot 1 — sa docstring parle
    de « l'historique des arbitrages de synchronisation ». C'est le seul endroit
    où l'on pourra comprendre, deux jours plus tard, pourquoi la modification
    d'un chauffeur a disparu de son agenda.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=1),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )

    await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(hours=1)),
        settings=reglage,
    )

    lignes = await traces(sessions_independantes)
    assert len(lignes) == 1
    trace = lignes[0]
    assert trace.succes is False
    assert trace.course_id == course_id
    assert trace.reponse is not None and trace.reponse.startswith("rejetee : ")
    # Le motif vient de la règle de conflit, qui nomme le chauffeur et le temps
    # qui manque : c'est ce que l'exploitant lira.
    assert "Karim" in trace.reponse
    arguments = json.loads(trace.arguments)
    assert arguments["genre"] == "deplacee"
    assert arguments["ancien_debut"] == DEBUT.isoformat()


@respx.mock
async def test_l_adoption_est_journalisee_aussi(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Une adoption silencieuse rendrait impossible de comprendre pourquoi une
    course a changé d'heure sans que personne ne l'ait demandée au téléphone."""
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(minutes=30)),
        settings=reglage,
    )

    lignes = await traces(sessions_independantes)
    assert len(lignes) == 1
    assert lignes[0].succes is True
    assert lignes[0].reponse is not None and lignes[0].reponse.startswith("adoptee : ")


# --- Ce qu'on ne tranche pas --------------------------------------------------


@respx.mock
async def test_un_planning_qui_a_bouge_depuis_la_relecture_est_reporte(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le client a déplacé sa course pendant que le chauffeur touchait l'agenda.

    Ce qu'on a lu chez Google ne décrit plus rien de comparable. **Rien n'est
    fait**, ni en base ni chez Google : écrire l'horaire lu poserait dans
    l'agenda une version que personne n'a validée, et la passe suivante
    reprendra la question sur des données fraîches.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, debut=DEBUT + timedelta(hours=2)
    )

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(minutes=30)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REPORTEE
    # **Le motif, et pas seulement l'issue.** Une seconde garde rattrape ce cas
    # au moment d'écrire, si bien que l'issue reste `REPORTEE` même sans celle
    # d'ici — mesuré. Ce qui les distingue est le chemin parcouru : sans cette
    # garde-ci, OSRM est interrogé pour rien et le motif accuse l'arbitrage au
    # lieu de la relecture.
    assert rendu.motif == "le planning a changé depuis la relecture"
    assert routes["mise_a_jour"].call_count == 0
    assert routes["creation"].call_count == 0
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT + timedelta(
        hours=2
    )


@respx.mock
async def test_une_course_annulee_entre_temps_perd_son_evenement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le client a annulé pendant que le chauffeur déplaçait.

    Le planning fait foi : l'événement est retiré, et le chauffeur voit
    disparaître une course qu'il croyait avoir déplacée.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, statut=StatutCourse.ANNULEE
    )

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(minutes=30)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REJETEE
    assert routes["suppression"].call_count == 1


@respx.mock
async def test_osrm_muet_ne_fait_ni_adopter_ni_rejeter(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans durée de repositionnement, la règle de conflit ne peut pas conclure.

    Adopter poserait une course que personne ne peut assurer ; rejeter
    effacerait une modification peut-être légitime. On ne décide pas, et la
    modification reviendra à la passe suivante — l'empreinte n'ayant pas bougé.
    """
    routes = simuler_google()
    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(
        return_value=httpx.Response(503, json={})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=1),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(minutes=30)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REPORTEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT
    # **Rien n'est poussé non plus.** Remettre l'événement en place noterait au
    # passage sa nouvelle empreinte, et la relecture suivante n'y verrait plus
    # de modification : le déplacement du chauffeur serait perdu sans avoir
    # jamais été arbitré.
    assert routes["mise_a_jour"].call_count == 0
    assert routes["creation"].call_count == 0


@respx.mock
async def test_une_panne_d_osrm_pendant_la_seconde_passe_reporte_aussi(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La même inversion qu'en première passe, et elle y était restée.

    Une panne d'OSRM survenue pendant la vérification **rejouée sous le
    verrou** tombait dans le `except DicibleError` et faisait *rejeter* le
    déplacement. L'événement repartait à son ancienne heure avec son empreinte
    notée : la relecture suivante n'y voyait plus qu'un écho, et la
    modification du chauffeur était effacée pour de bon par une panne
    transitoire.

    **La condition qui compte est reproduite telle quelle** : pendant l'appel
    de la première passe, une réservation téléphonique pose une voisine plus
    proche, **à une adresse jamais interrogée**. La seconde passe doit donc
    mesurer un couple absent du cache — et c'est ce nouvel appel qui tombe sur
    la panne. Deux essais ratés avant celui-ci : une voisine à cinq heures
    d'écart ne fait rien mesurer du tout, et vider le cache depuis la réponse
    ne sert à rien, le résultat s'y inscrivant juste après.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=2, minutes=30),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )
    premiere_passe = True

    async def repondre(_requete: httpx.Request) -> httpx.Response:
        nonlocal premiere_passe
        if not premiere_passe:
            return httpx.Response(503, json={})
        premiere_passe = False
        await une_course(
            sessions_independantes,
            chauffeur_id,
            debut=DEBUT + timedelta(hours=2, minutes=25),
            evenement="taxi3",
            telephone="+33600000003",
            prenom="Lea",
            depart_latitude=48.8600,
            depart_longitude=2.3400,
        )
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {"duration": float(DUREE_S), "distance": 2310.4, "legs": []}
                ],
                "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
            },
        )

    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(side_effect=repondre)

    rendu = await arbitrage.arbitrer(
        sessions_independantes,
        deplacement(course_id, chauffeur_id, vers=DEBUT + timedelta(hours=2)),
        settings=reglage,
    )

    assert rendu.issue is arbitrage.Issue.REPORTEE
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT
    # **Et surtout rien n'est poussé** : c'est ce qui laisse la modification
    # revenir à la passe suivante au lieu d'être effacée par l'empreinte.
    assert routes["mise_a_jour"].call_count == 0
    assert routes["creation"].call_count == 0


@respx.mock
async def test_un_verrou_d_ecriture_tenu_n_arrete_pas_la_passe(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L'échec qui n'appartient à aucune famille du pont.

    `_adopter` écrit sous `transaction_ecriture` : si une réservation
    téléphonique tient le verrou plus de cinq secondes — cas que `deplacer`
    documente et rattrape —, SQLite rend « database is locked », une
    `OperationalError`. Elle n'est ni une `GoogleError` ni une `TrajetError` :
    elle traversait la garde, tuait la passe entière, et les modifications
    suivantes n'étaient jamais arbitrées.

    Mesuré : avec le filet restreint aux deux familles, ce test échoue en
    laissant l'exception remonter jusqu'à l'appelant.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    premiere = await une_course(sessions_independantes, chauffeur_id)
    seconde = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=3),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )
    verrou_tenu = True

    @asynccontextmanager
    async def verrou_occupe(session: AsyncSession) -> AsyncIterator[AsyncSession]:
        nonlocal verrou_tenu
        if verrou_tenu:
            verrou_tenu = False
            raise OperationalError(
                "BEGIN IMMEDIATE", {}, Exception("database is locked")
            )
        async with transaction_ecriture(session) as ouverte:
            yield ouverte

    monkeypatch.setattr(arbitrage, "transaction_ecriture", verrou_occupe)

    rendus = await arbitrage.arbitrer_les_modifications(
        sessions_independantes,
        [
            deplacement(premiere, chauffeur_id, vers=DEBUT + timedelta(minutes=15)),
            deplacement(
                seconde,
                chauffeur_id,
                vers=DEBUT + timedelta(hours=3, minutes=15),
                depuis=DEBUT + timedelta(hours=3),
            ),
        ],
        settings=reglage,
    )

    # La première est perdue — journalisée, sans issue —, la seconde est
    # arbitrée : c'est exactement ce que la garde promet.
    assert [rendu.issue for rendu in rendus] == [arbitrage.Issue.ADOPTEE]
    assert rendus[0].course_id == seconde
    assert await debut_en_base(sessions_independantes, premiere) == DEBUT


@respx.mock
async def test_l_echec_d_une_modification_n_arrete_pas_les_suivantes(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un événement qui résiste ne doit pas priver les autres courses de leur
    arbitrage — la même garde que dans la relecture, à l'étage du dessus.

    **La première modification doit vraiment lever**, et c'est ce que le premier
    jet ne faisait pas : il désignait une course inexistante, ce qui rend un
    report tranquille et ne parcourt jamais le `except`. Mesuré — retirer la
    garde laissait le test vert. Ici, c'est la poussée qui échoue sur un 503,
    donc une erreur du pont, celle-là même que la boucle doit encaisser.
    """
    routes = simuler_google()
    routes["mise_a_jour"].mock(
        side_effect=[
            httpx.Response(503, json={}),
            httpx.Response(200, json={"id": "taxi2"}),
        ]
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    premiere = await une_course(sessions_independantes, chauffeur_id)
    seconde = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=3),
        evenement="taxi2",
        telephone="+33600000002",
        prenom="Malik",
    )
    relecture = pull.Relecture(
        chauffeur_id=chauffeur_id,
        modifications=[
            deplacement(premiere, chauffeur_id, vers=DEBUT + timedelta(minutes=15)),
            deplacement(
                seconde,
                chauffeur_id,
                vers=DEBUT + timedelta(hours=3, minutes=15),
                depuis=DEBUT + timedelta(hours=3),
            ),
        ],
    )

    rendus = await arbitrage.arbitrer_les_modifications(
        sessions_independantes, relecture.modifications, settings=reglage
    )

    # La première n'a pas d'issue : sa poussée a échoué après l'écriture en
    # base. La seconde est arbitrée normalement, ce qui est tout l'objet de la
    # garde.
    assert [rendu.issue for rendu in rendus] == [arbitrage.Issue.ADOPTEE]
    assert rendus[0].course_id == seconde
    # L'adoption de la première tient quand même : l'agenda rattrapera au
    # prochain passage, le planning n'a pas à attendre Google.
    assert await debut_en_base(sessions_independantes, premiere) == DEBUT + timedelta(
        minutes=15
    )
