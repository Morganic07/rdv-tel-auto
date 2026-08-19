"""Le rejeu des écritures que Google n'a pas reçues.

Le second membre du critère de la story 6.5. Le premier — Google en panne
n'empêche ni la réservation, ni le déplacement, ni l'annulation — est éprouvé
par la façade, dans `test_google_push.py` : c'est ce que l'agent vocal reçoit
qui compte, pas ce que la base contient.

**Aucune horloge figée ici**, contrairement au reste du pont. Ce qui est mesuré
est un écart au présent — la fenêtre arrière, le répit accordé à la poussée
ordinaire —, et le figer obligerait à figer aussi `maj_le`, que la base pose
elle-même à chaque écriture. Les instants sont donc construits au moment du
test, relativement à `datetime.now(UTC)`.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import agenda, auth, push, rattrapage
from taxi.google.erreurs import GoogleError
from taxi.models import Chauffeur, Client, Course, StatutCourse

DUREE_S = 600
DEPART = "12 Rue du Faubourg Saint-Antoine 75012 Paris"
DESTINATION = "Place Louis Armand 75012 Paris"

AGENDA_A = "c_aaa@group.calendar.google.com"
AGENDA_B = "c_bbb@group.calendar.google.com"


def url_evenements(agenda_id: str) -> str:
    return f"{agenda.URL_CALENDRIERS}/{agenda_id.replace('@', '%40')}/events"


def reglages(tmp_path: Path) -> Settings:
    return Settings.charger(
        backend_token="jeton-de-test",
        google_client_id="client-de-test.apps.googleusercontent.com",
        google_client_secret="secret-de-l-application",  # pragma: allowlist secret
        google_token_dir=tmp_path / "google",
        compagnie_timezone="Europe/Paris",
    )


def poser_un_jeton(
    chauffeur_id: int,
    reglage: Settings,
    *,
    expire_dans: timedelta = timedelta(hours=1),
) -> None:
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=chauffeur_id,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=datetime.now(UTC) + expire_dans,
            portee=auth.PORTEE,
        ),
        reglage,
    )


async def un_chauffeur(
    sessions: async_sessionmaker[AsyncSession],
    nom: str = "Karim",
    *,
    calendrier: str | None = AGENDA_A,
) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(nom=nom, calendrier_google=calendrier)
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def une_course(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    debut: datetime | None = None,
    maj_le: datetime | None = None,
    statut: StatutCourse = StatutCourse.PREVUE,
    evenement: str | None = None,
    empreinte: str | None = None,
    telephone: str = "+33600000001",
    duree_s: int = DUREE_S,
) -> int:
    """Une course posée à la main, avec son retard décrit explicitement.

    `maj_le` est daté de dix minutes en arrière par défaut, faute de quoi le
    répit accordé à la poussée ordinaire écarterait toutes les courses de ce
    fichier et chaque test mesurerait ce répit-là.
    """
    instant = datetime.now(UTC)
    async with sessions() as session:
        client = Client(telephone=telephone, prenom="Sonia")
        session.add(client)
        await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart=DEPART,
            depart_latitude=48.8517,
            depart_longitude=2.3757,
            destination=DESTINATION,
            destination_latitude=48.8443,
            destination_longitude=2.3743,
            debut=debut if debut is not None else instant + timedelta(hours=4),
            duree_trajet_s=duree_s,
            statut=statut,
            evenement_google=evenement,
            empreinte_google=empreinte,
            maj_le=maj_le if maj_le is not None else instant - timedelta(minutes=10),
        )
        session.add(course)
        await session.commit()
        return course.id


def empreinte_a_jour(debut: datetime) -> str:
    return push.empreinte_de(debut, debut + timedelta(seconds=DUREE_S))


async def relire(
    sessions: async_sessionmaker[AsyncSession], course_id: int
) -> tuple[str | None, str | None]:
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.evenement_google, course.empreinte_google


def simuler_google(
    agenda_id: str = AGENDA_A,
    *,
    creation: httpx.Response | None = None,
) -> dict[str, respx.Route]:
    base = url_evenements(agenda_id)
    return {
        "creation": respx.post(url__startswith=base).mock(
            return_value=creation or httpx.Response(200, json={"id": "taxi1"})
        ),
        "mise_a_jour": respx.patch(url__startswith=f"{base}/").mock(
            return_value=httpx.Response(200, json={"id": "taxi1"})
        ),
        "suppression": respx.delete(url__startswith=f"{base}/").mock(
            return_value=httpx.Response(204)
        ),
    }


# --- Ce qui est en retard, et ce qui ne l'est pas -----------------------------


@respx.mock
async def test_une_course_jamais_poussee_est_repoussee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le cas de la coupure : la poussée d'origine a échoué et s'est oubliée."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [course_id]
    assert rendu.reportees == []
    assert routes["creation"].call_count == 1
    evenement, empreinte = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"
    assert empreinte


@respx.mock
async def test_une_course_deja_dans_l_agenda_n_est_pas_repoussee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le régime nominal : le rejeu tourne toutes les quarante-cinq secondes et
    ne doit produire aucun appel quand tout est d'accord."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    debut = datetime.now(UTC) + timedelta(hours=4)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=debut,
        evenement="taxi1",
        empreinte=empreinte_a_jour(debut),
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == []
    assert rendu.reportees == []
    assert sum(route.call_count for route in routes.values()) == 0


@respx.mock
async def test_une_course_deplacee_pendant_la_panne_est_repoussee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'empreinte périmée : l'agenda porte encore l'ancienne heure.

    C'est le cas que l'absence d'empreinte ne couvre pas — la course a bien été
    poussée un jour, et c'est le déplacement qui n'est pas passé.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    debut = datetime.now(UTC) + timedelta(hours=4)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=debut,
        evenement="taxi1",
        empreinte=empreinte_a_jour(debut - timedelta(minutes=30)),
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [course_id]
    assert routes["mise_a_jour"].call_count == 1
    assert routes["creation"].call_count == 0
    _, empreinte = await relire(sessions_independantes, course_id)
    assert empreinte == empreinte_a_jour(debut)


@respx.mock
async def test_une_annulation_qui_n_a_pas_atteint_google_est_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le retard le plus visible pour le chauffeur : une course décommandée qui
    reste affichée sur son téléphone."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        statut=StatutCourse.ANNULEE,
        evenement="taxi1",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [course_id]
    assert routes["suppression"].call_count == 1
    assert await relire(sessions_independantes, course_id) == (None, None)


@respx.mock
async def test_une_annulation_deja_retiree_n_est_pas_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Une course annulée sans identifiant d'événement est en règle.

    Sans cette distinction, toute course annulée serait éternellement en retard
    — son empreinte ne décrira jamais plus ses horaires — et le rejeu enverrait
    une suppression par passe et par annulation, pour toujours.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        statut=StatutCourse.ANNULEE,
        evenement=None,
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == []
    assert rendu.reportees == []
    assert sum(route.call_count for route in routes.values()) == 0


@respx.mock
async def test_une_course_ecrite_a_l_instant_n_est_pas_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le répit laissé à la poussée ordinaire, qui travaille peut-être encore.

    Sans lui, chaque réservation partirait deux fois vers Google — une fois par
    la tâche de fond, une fois par le rejeu de la passe suivante.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(sessions_independantes, chauffeur_id, maj_le=datetime.now(UTC))

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == []
    assert routes["creation"].call_count == 0


@respx.mock
async def test_une_course_du_passe_n_est_plus_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Trois heures en arrière : personne ne conduira cette course, et la
    poursuivre coûterait un appel par passe, indéfiniment."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=datetime.now(UTC) - timedelta(hours=3),
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == []
    assert routes["creation"].call_count == 0


@respx.mock
async def test_une_course_commencee_il_y_a_une_heure_est_encore_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'autre côté de la même borne : le chauffeur a encore cette course sous
    les yeux, et c'est celle-là qu'il lui faut à jour."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=datetime.now(UTC) - timedelta(hours=1),
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [course_id]
    assert routes["creation"].call_count == 1


@respx.mock
async def test_une_course_longue_encore_en_route_est_rejouee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La fenêtre porte sur la fin de la course, pas sur son début.

    Commencée il y a trois heures, elle roule encore pour trois autres : le
    chauffeur l'a sous les yeux, et c'est celle-là qui doit être juste. Bornée
    sur le début, elle serait tombée hors du rejeu — alors que la relecture, dont
    le `timeMin` borne la fin des événements chez Google, la voit toujours.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=datetime.now(UTC) - timedelta(hours=3),
        duree_s=6 * 3600,
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [course_id]
    assert routes["creation"].call_count == 1


@respx.mock
async def test_un_chauffeur_sans_agenda_n_est_jamais_en_retard(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Travailler sans avoir branché son agenda est un état normal, pas un
    retard : le planning ne dépend de Google en rien."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, calendrier=None)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(sessions_independantes, chauffeur_id)

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == []
    assert rendu.reportees == []
    assert routes["creation"].call_count == 0


# --- Ce qui se réessaie, et ce qui ne se réessaiera pas -----------------------


@respx.mock
async def test_google_muet_arrete_la_passe_a_la_premiere_course(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Insister sur une panne globale ferait une passe de trois minutes.

    Vingt courses à dix secondes d'expiration chacune, pendant lesquelles la
    relecture des agendas n'a pas lieu. Ce qui reste part à la passe suivante.
    """
    routes = simuler_google(creation=httpx.Response(503, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    premiere = await une_course(
        sessions_independantes, chauffeur_id, debut=instant + timedelta(hours=1)
    )
    seconde = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=2),
        telephone="+33600000002",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.interrompu
    assert rendu.rejouees == []
    assert rendu.reportees == [premiere, seconde]
    assert routes["creation"].call_count == 1


@respx.mock
async def test_un_agenda_supprime_ecarte_son_chauffeur_et_pas_les_autres(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le défaut que la story 6.5 a dû corriger dans la poussée.

    Un agenda supprimé ressortait en indisponibilité de service — la création
    d'un événement ne tolérant pas le 404 —, si bien que le rejeu l'aurait pris
    pour une coupure et aurait suspendu la passe entière. Un chauffeur qui range
    son agenda aurait privé tous les autres de leur planning.
    """
    absent = simuler_google(AGENDA_A, creation=httpx.Response(404, json={}))
    present = simuler_google(AGENDA_B)
    reglage = reglages(tmp_path)
    sans_agenda = await un_chauffeur(sessions_independantes, "Karim")
    avec_agenda = await un_chauffeur(sessions_independantes, "Lea", calendrier=AGENDA_B)
    poser_un_jeton(sans_agenda, reglage)
    poser_un_jeton(avec_agenda, reglage)
    instant = datetime.now(UTC)
    perdue = await une_course(
        sessions_independantes, sans_agenda, debut=instant + timedelta(hours=1)
    )
    perdue_aussi = await une_course(
        sessions_independantes,
        sans_agenda,
        debut=instant + timedelta(hours=2),
        telephone="+33600000002",
    )
    epargnee = await une_course(
        sessions_independantes,
        avec_agenda,
        debut=instant + timedelta(hours=3),
        telephone="+33600000003",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert not rendu.interrompu
    assert rendu.rejouees == [epargnee]
    assert rendu.reportees == [perdue, perdue_aussi]
    # Une seule tentative pour le chauffeur écarté : la seconde course aurait
    # échoué à l'identique, et le journal aurait répété la même ligne.
    assert absent["creation"].call_count == 1
    assert present["creation"].call_count == 1


@respx.mock
async def test_un_chauffeur_sans_autorisation_est_ecarte_pour_la_passe(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aucun jeton : rien à écrire, et rien à écrire pour aucune de ses courses.

    Sans l'écart, chaque passe redemanderait le jeton absent une fois par
    course, et le journal porterait une ligne par course et par passe pour un
    chauffeur qui n'a simplement pas encore autorisé.

    Ce qui se compte ici est donc la **demande de jeton**, et non l'appel à
    Google : il n'y en a aucun dans les deux cas, si bien qu'un compteur de
    requêtes HTTP ne distingue pas le code qui écarte de celui qui n'écarte
    pas. Mesuré — la première version de ce test survivait au retrait de
    l'écart.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    demandes = 0
    vraie_demande = auth.jeton_acces

    async def compter(*args: object, **reste: object) -> str:
        nonlocal demandes
        demandes += 1
        return await vraie_demande(*args, **reste)  # type: ignore[arg-type]

    monkeypatch.setattr(auth, "jeton_acces", compter)
    instant = datetime.now(UTC)
    premiere = await une_course(
        sessions_independantes, chauffeur_id, debut=instant + timedelta(hours=1)
    )
    seconde = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=2),
        telephone="+33600000002",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert demandes == 1
    assert rendu.rejouees == []
    assert rendu.reportees == [premiere, seconde]
    assert not rendu.interrompu
    assert routes["creation"].call_count == 0


@respx.mock
async def test_une_application_refusee_par_google_arrete_aussi_la_passe(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le `client_secret` tourné sans redéploiement : global et permanent.

    Google refuse l'application elle-même, donc le rafraîchissement du jeton de
    chaque chauffeur. Classer ce refus par chauffeur ferait une tentative par
    chauffeur et par passe, sur une panne qu'aucune d'elles ne réparera.
    """
    routes = simuler_google()
    refus = respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(400, json={"error": "invalid_client"})
    )
    reglage = reglages(tmp_path)
    premier = await un_chauffeur(sessions_independantes, "Karim")
    second = await un_chauffeur(sessions_independantes, "Lea", calendrier=AGENDA_B)
    poser_un_jeton(premier, reglage, expire_dans=timedelta(seconds=-1))
    poser_un_jeton(second, reglage, expire_dans=timedelta(seconds=-1))
    instant = datetime.now(UTC)
    a_lui = await une_course(
        sessions_independantes, premier, debut=instant + timedelta(hours=1)
    )
    a_elle = await une_course(
        sessions_independantes,
        second,
        debut=instant + timedelta(hours=2),
        telephone="+33600000002",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.interrompu
    assert rendu.reportees == [a_lui, a_elle]
    assert refus.call_count == 1
    assert routes["creation"].call_count == 0


@respx.mock
async def test_un_echec_imprevu_du_pont_ne_coute_qu_une_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le filet, et il se teste avec un double parce qu'il n'a pas de cause.

    Aucun chemin du pont ne mène ici aujourd'hui : tout ce qu'il lève est soit
    global, soit propre à un chauffeur. Le filet existe pour la promesse faite à
    `synchronisation.une_passe` — le rejeu ne lève rien —, et un membre ajouté
    demain à la famille `GoogleError` doit coûter une course, pas la relecture
    de tous les agendas. C'est cette conduite-là qui est éprouvée, pas une
    erreur en particulier.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    refusee = await une_course(
        sessions_independantes, chauffeur_id, debut=instant + timedelta(hours=1)
    )
    suivante = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=2),
        telephone="+33600000002",
    )
    vraie_poussee = push.pousser_une_course

    async def une_fois_en_erreur(
        fabrique: async_sessionmaker[AsyncSession], course_id: int, **reste: object
    ) -> push.Poussee | None:
        if course_id == refusee:
            raise GoogleError("un échec que le pont ne sait pas encore nommer")
        return await vraie_poussee(fabrique, course_id, **reste)  # type: ignore[arg-type]

    monkeypatch.setattr(push, "pousser_une_course", une_fois_en_erreur)

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.echouees == [refusee]
    assert rendu.rejouees == [suivante]
    assert not rendu.interrompu
    assert routes["creation"].call_count == 1


# --- L'ordre et le plafond ----------------------------------------------------


@respx.mock
async def test_les_courses_les_plus_proches_partent_d_abord(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur a besoin de la course de ce matin avant celle de la semaine
    prochaine. Les courses sont posées à l'envers pour que l'ordre d'insertion
    ne puisse pas rendre le tri par hasard."""
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    tardive = await une_course(
        sessions_independantes, chauffeur_id, debut=instant + timedelta(days=3)
    )
    mediane = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(days=1),
        telephone="+33600000002",
    )
    proche = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=1),
        telephone="+33600000003",
    )

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert rendu.rejouees == [proche, mediane, tardive]


@respx.mock
async def test_le_plafond_borne_une_passe_et_reporte_le_reste(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Vingt écritures par passe, et le reste dit — pas avalé.

    Le plafond est écrit en clair ici plutôt que lu depuis la constante : avec
    la constante, une mutation de sa valeur glisserait dans l'assertion et le
    test resterait vert sur un plafond devenu tout autre.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    posees = [
        await une_course(
            sessions_independantes,
            chauffeur_id,
            debut=instant + timedelta(minutes=30 * (rang + 1)),
            telephone=f"+336000{rang:05d}",
        )
        for rang in range(23)
    ]

    rendu = await rattrapage.rattraper(sessions_independantes, settings=reglage)

    assert routes["creation"].call_count == 20
    assert rendu.rejouees == posees[:20]
    assert rendu.reportees == posees[20:]


# --- Montage ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statut", "evenement", "empreinte_perimee", "attendu"),
    [
        (StatutCourse.PREVUE, None, True, True),
        (StatutCourse.PREVUE, "taxi1", False, False),
        (StatutCourse.ANNULEE, "taxi1", False, True),
        (StatutCourse.ANNULEE, None, False, False),
        # La chaîne vide compte comme l'absence, parce que c'est ainsi que la
        # poussée la lit. Dire l'inverse ferait une course éternellement en
        # retard que la poussée n'a rien à retirer — et son `None` écarterait
        # le chauffeur à chaque passe.
        (StatutCourse.ANNULEE, "", False, False),
        (StatutCourse.TERMINEE, None, True, False),
    ],
)
@respx.mock
async def test_le_tri_du_retard_ne_retient_que_ce_qui_manque(
    sessions_independantes: async_sessionmaker[AsyncSession],
    statut: StatutCourse,
    evenement: str | None,
    empreinte_perimee: bool,
    attendu: bool,
) -> None:
    """Les cinq états possibles d'une course, vus par le tri seul.

    Sans appel réseau : ce qui est éprouvé ici est la requête et la comparaison
    d'empreinte, pas la poussée. `TERMINEE` en fait partie parce qu'elle est
    écartée par SQL et non par la comparaison — un statut retiré de la clause
    passerait inaperçu partout ailleurs.
    """
    chauffeur_id = await un_chauffeur(sessions_independantes)
    debut = datetime.now(UTC) + timedelta(hours=4)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=debut,
        statut=statut,
        evenement=evenement,
        empreinte=None if empreinte_perimee else empreinte_a_jour(debut),
    )

    retards = await rattrapage.courses_en_retard(sessions_independantes)

    assert [retard.course_id for retard in retards] == ([course_id] if attendu else [])
