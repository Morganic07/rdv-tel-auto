import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi import adresses
from taxi.adresses import Adresse, rechercher_adresse
from taxi.config import Settings
from taxi.erreurs import DicibleError, FauteAppelantError
from taxi.models import (
    Chauffeur,
    Client,
    Course,
    OperationIdempotente,
    StatutCourse,
)
from taxi.operations import (
    FENETRE_RECHERCHE,
    MESSAGE_AUCUN_CHAUFFEUR,
    MESSAGE_CHAUFFEUR_INCONNU,
    MESSAGE_COURSE_ANNULEE,
    MESSAGE_COURSE_INTROUVABLE,
    MESSAGE_COURSE_TERMINEE_ANNULATION,
    MESSAGE_COURSE_TERMINEE_DEPLACEMENT,
    MESSAGE_CRENEAU_PRIS,
    MESSAGE_MEME_ENDROIT,
    MESSAGE_PROPOSITION_INCOHERENTE,
    MESSAGE_TRAJET_INCALCULABLE,
    MESSAGE_TROP_DE_DEMANDES,
    PAS_PROPOSITION,
    PROPOSITIONS_MAX,
    RETARD_TOLERE,
    Annulation,
    CourseIntrouvableError,
    CourseNonAnnulableError,
    CourseNonDeplacableError,
    CreneauPrisError,
    Deplacement,
    Disponibilites,
    HeurePasseeError,
    HorizonDepasseError,
    OperationError,
    Proposition,
    PropositionInvalideError,
    RejeuPerimeError,
    Reservation,
    TropDeDemandesError,
    annuler,
    chercher_disponibilite,
    deplacer,
    horizon_de_reservation,
    reserver,
    retrouver_courses,
)
from taxi.planning import ChauffeurIndisponibleError, ConflitCreneauError
from taxi.trajets import Point, ServiceTrajetsIndisponibleError

BASE = "https://osrm.test"
DEBUT_ROUTE = f"{BASE}/route/v1/driving/"
BAN = "https://ban.test"
RECHERCHE = f"{BAN}/search/"

BASTILLE = Point(latitude=48.8532, longitude=2.3692)
GARE_DE_LYON = Point(latitude=48.8443, longitude=2.3743)
NATION = Point(latitude=48.8484, longitude=2.3958)
REPUBLIQUE = Point(latitude=48.8675, longitude=2.3634)


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "ban_base_url": BAN,
        "osrm_base_url": BASE,
        "marge_repositionnement_min": 5,
        "horizon_reservation_jours": 7,
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def itineraire(duree_s: float) -> dict[str, Any]:
    return {
        "code": "Ok",
        "routes": [{"duration": duree_s, "distance": 2310.4, "legs": []}],
        "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
    }


def _segment(depart: Point, destination: Point) -> str:
    """Couple de points tel qu'il apparaît dans l'URL OSRM : longitude d'abord.

    Reconstruit ici plutôt qu'importé de `trajets.py` : un test qui emprunterait
    le formateur du code testé passerait au vert même si ce formateur changeait
    d'ordre ou de précision.
    """
    return (
        f"{depart.longitude:.6f},{depart.latitude:.6f}"
        f";{destination.longitude:.6f},{destination.latitude:.6f}"
    )


def osrm(duree_s: float = 600.0) -> respx.Route:
    """Toute route interrogée dure `duree_s`, sauf mention contraire.

    Pose aussi le double de la BAN. Depuis le lot 3, `reserver` résout ses
    adresses lui-même — après avoir lu sa clé d'idempotence —, donc la moitié des
    tests de ce fichier en a besoin, et l'oublier fait échouer sur une URL non
    simulée plutôt que sur ce que le test interroge. Les tests qui veulent une
    BAN particulière reposent `ban(...)` par-dessus.
    """
    ban()
    return respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(duree_s))
    )


def a(heure: int, minute: int = 0) -> datetime:
    """Instant UTC du 3 juin 2026 — Paris est alors à UTC+2."""
    return datetime(2026, 6, 3, heure, minute, tzinfo=UTC)


# La veille : toute recherche part d'un « maintenant » fixe, sinon l'horizon
# glisse avec l'horloge de la machine et les tests deviennent datés.
MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
async def client_en_base(session: AsyncSession) -> Client:
    client = Client(telephone="+33600000001", prenom="Léa")
    session.add(client)
    await session.flush()
    return client


@pytest.fixture
async def flotte(session: AsyncSession) -> list[Chauffeur]:
    """Trois chauffeurs actifs, dans l'ordre d'identifiant."""
    chauffeurs = [Chauffeur(nom=nom) for nom in ("Karim", "Sonia", "Malik")]
    session.add_all(chauffeurs)
    await session.flush()
    return chauffeurs


@pytest.fixture
def poser(session: AsyncSession, client_en_base: Client) -> Callable[..., Any]:
    async def _poser(
        chauffeur: Chauffeur,
        debut: datetime,
        duree_min: int,
        depart: Point = BASTILLE,
        destination: Point = GARE_DE_LYON,
        *,
        statut: StatutCourse = StatutCourse.PREVUE,
    ) -> Course:
        course = Course(
            client_id=client_en_base.id,
            chauffeur_id=chauffeur.id,
            depart="départ",
            depart_latitude=depart.latitude,
            depart_longitude=depart.longitude,
            destination="destination",
            destination_latitude=destination.latitude,
            destination_longitude=destination.longitude,
            debut=debut,
            duree_trajet_s=duree_min * 60,
            statut=statut,
        )
        session.add(course)
        await session.flush()
        return course

    return _poser


async def chercher(
    session: AsyncSession, heure: datetime, **kwargs: Any
) -> Disponibilites:
    """Recherche NATION → RÉPUBLIQUE, avec le « maintenant » figé des tests."""
    parametres: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
    }
    parametres.update(kwargs)
    return await chercher_disponibilite(
        session, NATION, REPUBLIQUE, heure, **parametres
    )


# --- Le critère d'acceptation, ses trois branches ----------------------------


@respx.mock
async def test_creneau_libre_propose_l_heure_demandee(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """Planning vide : l'heure demandée est proposée telle quelle, et seule.

    Seule, parce que le client a demandé cette heure-là et l'obtient : lui lire
    « 16 heures, 16 h 15 ou 16 h 30 » ferait passer une réponse exacte pour un
    choix à faire. Les replis ne servent qu'à rattraper un refus.
    """
    osrm(600.0)

    trouve = await chercher(session, a(14))

    assert trouve.motif is None
    assert len(trouve.propositions) == 1
    assert trouve.propositions[0].debut == a(14)
    assert trouve.propositions[0].duree == timedelta(minutes=10)
    # Le premier de la liste, l'ordre étant celui des identifiants.
    assert trouve.propositions[0].chauffeur_nom == "Karim"


@respx.mock
async def test_le_chauffeur_pressenti_est_celui_qui_est_libre(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Karim occupé à cette heure-là, c'est Sonia qui est proposée."""
    osrm(600.0)
    # 14 h → 15 h : recouvre le créneau demandé de plein fouet.
    await poser(flotte[0], a(14), 60)

    trouve = await chercher(session, a(14))

    assert trouve.propositions[0].debut == a(14)
    assert trouve.propositions[0].chauffeur_nom == "Sonia"


@respx.mock
async def test_heure_demandee_prise_partout_decale_au_pas_suivant(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Les trois chauffeurs occupés jusqu'à 14 h 10 : on propose 14 h 15.

    Course de 13 h 30 à 14 h 10 pour chacun. Le créneau demandé va de 14 h à
    14 h 10 : chevauchement direct, refusé. Le candidat suivant part à 14 h 15,
    et la marge exigée vaut 10 min de repositionnement + 5 min de tampon, soit
    disponible à 14 h 25 — encore trop tôt. Le suivant, 14 h 30, passe.
    """
    osrm(600.0)
    for chauffeur in flotte:
        await poser(chauffeur, a(13, 30), 40)

    trouve = await chercher(session, a(14))

    assert trouve.motif is None
    assert trouve.propositions[0].debut == a(14, 30)


@respx.mock
async def test_plage_entierement_prise_rend_une_liste_vide_motivee(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Aucun créneau tenable sur toute la fenêtre : liste vide, motif dicible."""
    osrm(600.0)
    # De 13 h à 18 h : couvre l'heure demandée et les deux heures suivantes.
    for chauffeur in flotte:
        await poser(chauffeur, a(13), 300)

    trouve = await chercher(session, a(14))

    assert trouve.propositions == ()
    assert trouve.motif is not None
    # Les heures sont dites en heure locale : Paris est à UTC+2 le 3 juin.
    assert trouve.motif == "Aucun chauffeur n'est libre entre 16 heures et 18 heures."


@respx.mock
async def test_aucun_chauffeur_en_service_est_un_motif_distinct(
    session: AsyncSession,
) -> None:
    """Flotte vide : le motif ne parle pas de plage horaire, il n'y en a pas."""
    osrm(600.0)

    trouve = await chercher(session, a(14))

    assert trouve.propositions == ()
    assert trouve.motif == MESSAGE_AUCUN_CHAUFFEUR


@respx.mock
async def test_chauffeur_desactive_n_est_jamais_propose(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """`actif` est lu à la sélection, pas seulement comme dernière barrière."""
    osrm(600.0)
    for chauffeur in flotte:
        chauffeur.actif = False
    await session.flush()

    trouve = await chercher(session, a(14))

    assert trouve.propositions == ()
    assert trouve.motif == MESSAGE_AUCUN_CHAUFFEUR


# --- L'horizon de réservation ------------------------------------------------


@respx.mock
async def test_au_dela_de_l_horizon_est_refuse(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    osrm(600.0)
    trop_loin = MAINTENANT + timedelta(days=7, seconds=1)

    with pytest.raises(HorizonDepasseError) as refus:
        await chercher(session, trop_loin)

    assert "7 jours" in str(refus.value)


@respx.mock
async def test_un_horizon_d_un_jour_se_dit_au_singulier(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """`horizon_reservation_jours=1` est admis par la configuration (ge=1).

    Le refus est lu à voix haute : « 1 jours à l'avance » est la même faute que
    « 1 heures », que `heure_parlee` s'attache justement à éviter.
    """
    osrm(600.0)
    un_jour = reglages(horizon_reservation_jours=1)

    with pytest.raises(HorizonDepasseError) as refus:
        await chercher(
            session, MAINTENANT + timedelta(days=1, seconds=1), settings=un_jour
        )

    assert "1 jour à l'avance" in str(refus.value)
    assert "1 jours" not in str(refus.value)


@respx.mock
async def test_l_horizon_lui_meme_est_accepte(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """La borne est inclusive : J+7 pile passe, J+7 plus une seconde non.

    Sans ce test, remplacer `>` par `>=` dans la garde ne casserait rien.
    """
    osrm(600.0)
    pile = MAINTENANT + timedelta(days=7)

    trouve = await chercher(session, pile)

    assert trouve.propositions[0].debut == pile


@pytest.mark.parametrize(
    ("etiquette", "instant"),
    [
        # Sept jours plus tard, ces trois instants franchissent respectivement
        # rien, le recul d'automne et l'avance de printemps.
        ("hors bascule", datetime(2026, 6, 3, 11, 37, tzinfo=UTC)),
        ("recul d'automne", datetime(2026, 10, 20, 11, 37, tzinfo=UTC)),
        ("avance de printemps", datetime(2027, 3, 25, 11, 37, tzinfo=UTC)),
    ],
    ids=["hors-bascule", "recul-d-automne", "avance-de-printemps"],
)
def test_l_horizon_s_ajoute_en_utc_quel_que_soit_le_fuseau_recu(
    etiquette: str, instant: datetime
) -> None:
    """Le même instant, présenté dans deux fuseaux, donne la même borne.

    `horizon_de_reservation` ramène son argument en UTC avant d'ajouter les sept
    jours, et cette ligne-là n'était tenue par rien : tous ses appelants
    passaient déjà de l'UTC, si bien que la retirer laissait la suite entière
    verte. Elle compte pourtant — ajouter un `timedelta` à un instant porté par
    un fuseau à heure d'été fait de l'arithmétique en heure **murale**, et c'est
    exactement la faute que la façade commettait avant le point 3 du carnet E1 :
    une heure de fausse promesse à l'automne, une heure de pessimisme au
    printemps.

    Le test compare deux présentations du **même** instant, pas deux instants :
    si l'addition se faisait sur l'horloge murale, la version parisienne
    dériverait d'une heure aux deux bascules, et pas à la troisième date. C'est
    ce qui distingue une vraie garde d'un `astimezone` décoratif.
    """
    reglages_ = reglages()

    depuis_utc = horizon_de_reservation(instant, settings=reglages_)
    depuis_paris = horizon_de_reservation(
        instant.astimezone(ZoneInfo("Europe/Paris")), settings=reglages_
    )

    assert depuis_utc == depuis_paris, etiquette
    assert depuis_utc == instant + timedelta(days=7)


@respx.mock
async def test_l_horizon_borne_aussi_les_alternatives(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Rien au-delà de l'horizon n'est proposé, même en repli.

    L'heure demandée tombe cinq minutes avant la limite et est occupée : le pas
    suivant, à un quart d'heure, dépasserait l'horizon. La recherche n'a donc
    qu'un seul candidat, et son motif le dit au singulier.
    """
    osrm(600.0)
    juste_avant = MAINTENANT + timedelta(days=7) - timedelta(minutes=5)
    for chauffeur in flotte:
        await poser(chauffeur, juste_avant - timedelta(hours=1), 120)

    trouve = await chercher(session, juste_avant)

    assert trouve.propositions == ()
    assert trouve.motif is not None
    assert trouve.motif.startswith("Aucun chauffeur n'est libre à ")
    assert " entre " not in trouve.motif


@respx.mock
async def test_une_heure_passee_est_refusee(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """Au-delà du retard toléré, l'heure est bien derrière nous."""
    osrm(600.0)

    with pytest.raises(HeurePasseeError):
        await chercher(session, MAINTENANT - RETARD_TOLERE - timedelta(seconds=1))


@respx.mock
@pytest.mark.parametrize(
    ("intitule", "decalage"),
    [
        ("l'instant présent", timedelta()),
        # Le vrai cas d'usage : l'agent passe `maintenant()`, quelques
        # microsecondes s'écoulent, et l'heure demandée est déjà derrière.
        ("une microseconde de retard", timedelta(microseconds=-1)),
        ("le retard toléré pile", -RETARD_TOLERE),
    ],
)
async def test_un_taxi_tout_de_suite_reste_cherchable(
    session: AsyncSession,
    flotte: list[Chauffeur],
    intitule: str,
    decalage: timedelta,
) -> None:
    """« Je voudrais un taxi tout de suite » est le cas le plus courant.

    Sans tolérance, il était refusé : mesuré, `chercher_disponibilite` levait
    `HeurePasseeError` sur une demande formée à l'instant même.
    """
    osrm(600.0)

    trouve = await chercher(session, MAINTENANT + decalage)

    assert trouve.propositions[0].debut == MAINTENANT + decalage


# --- Ce qui n'est pas une absence de disponibilité ---------------------------


@respx.mock
async def test_osrm_en_panne_ne_devient_pas_une_liste_vide(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """« Je ne sais pas » ne se dit pas « je n'ai personne »."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(503, json={"code": "Error"})
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await chercher(session, a(14))


@respx.mock
async def test_un_repositionnement_sans_route_n_ecarte_que_ce_chauffeur(
    session: AsyncSession,
    flotte: list[Chauffeur],
    poser: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Karim ne peut pas rejoindre le départ ; Sonia part d'ailleurs et le peut.

    C'est le seul cas où une erreur de trajet n'interrompt pas la recherche : elle
    porte sur la jambe de repositionnement d'un chauffeur précis, et ne dit rien
    des autres. La distinguer d'une panne est tout l'objet de la branche.
    """
    # Enregistrée avant la route générale : respx retient la première qui matche.
    respx.get(url__startswith=DEBUT_ROUTE + _segment(GARE_DE_LYON, NATION)).mock(
        return_value=httpx.Response(400, json={"code": "NoRoute"})
    )
    osrm(600.0)
    # Karim finit à 13 h 50 gare de Lyon, d'où aucune route ne mène à Nation.
    await poser(flotte[0], a(13), 50, BASTILLE, GARE_DE_LYON)

    with caplog.at_level("WARNING", logger="taxi.operations"):
        trouve = await chercher(session, a(14))

    assert trouve.propositions[0].debut == a(14)
    assert trouve.propositions[0].chauffeur_nom == "Sonia"
    # Une adresse qu'aucune route ne dessert est une anomalie de données : elle
    # est écartée, mais pas en silence.
    assert "Karim" in caplog.text


@respx.mock
async def test_depart_et_destination_confondus_sont_refuses(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """Durée nulle : légitime pour un repositionnement, pas pour une course."""
    osrm(0.0)

    # Le même point des deux côtés, et non le couple habituel : c'est la
    # situation que le message décrit, autant que le test la reproduise.
    with pytest.raises(OperationError) as refus:
        await chercher_disponibilite(
            session,
            NATION,
            NATION,
            a(14),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_MEME_ENDROIT


# --- Bornes et invariants ----------------------------------------------------


@respx.mock
async def test_le_nombre_de_propositions_est_borne(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """L'heure demandée refusée, les replis passent — et s'arrêtent à trois.

    Course de 13 h 55 à 14 h 05 pour chacun. Le créneau demandé, 14 h à 14 h 10,
    la chevauche. Le candidat de 14 h 15 est refusé lui aussi : 14 h 05 plus
    10 min de repositionnement plus 5 de tampon donne 14 h 20. À partir de
    14 h 30 tout passe, et la fenêtre offre encore six candidats — seuls les
    trois premiers sortent.
    """
    osrm(600.0)
    for chauffeur in flotte:
        await poser(chauffeur, a(13, 55), 10)

    trouve = await chercher(session, a(14))

    assert len(trouve.propositions) == PROPOSITIONS_MAX
    attendus = [a(14, 30) + PAS_PROPOSITION * rang for rang in range(PROPOSITIONS_MAX)]
    assert [proposition.debut for proposition in trouve.propositions] == attendus


@respx.mock
async def test_la_recherche_ne_remonte_jamais_avant_l_heure_demandee(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Un trou juste avant l'heure demandée n'est pas proposé."""
    osrm(600.0)
    # Occupés de 14 h à 17 h : rien de tenable dans la fenêtre, alors qu'il y a
    # tout l'espace voulu avant 14 h.
    for chauffeur in flotte:
        await poser(chauffeur, a(14), 180)

    trouve = await chercher(session, a(14))

    assert trouve.propositions == ()


@respx.mock
async def test_un_budget_epuise_arrete_le_balayage_sans_mentir(
    session: AsyncSession,
    flotte: list[Chauffeur],
    poser: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Budget nul : seule l'heure demandée est essayée, et le motif le dit.

    Le motif doit nommer la plage **réellement** balayée. Annoncer « entre
    16 heures et 18 heures » après n'avoir regardé que 16 heures promettrait un
    travail qui n'a pas eu lieu — et ferait renoncer un client à une heure qui
    était peut-être libre.
    """
    osrm(600.0)
    # Occupés de 13 h à 18 h : rien ne passe, ni à l'heure demandée ni après.
    for chauffeur in flotte:
        await poser(chauffeur, a(13), 300)

    with caplog.at_level("WARNING", logger="taxi.operations"):
        trouve = await chercher(session, a(14), budget=timedelta(0))

    assert trouve.propositions == ()
    # 16 heures de Paris, seule plage essayée — et non « entre 16 et 18 heures ».
    assert trouve.motif == "Aucun chauffeur n'est libre à 16 heures."
    # Un balayage tronqué est un contrôle auquel on renonce : jamais en silence.
    assert "1 candidat(s) essayé(s) sur 9" in caplog.text


@respx.mock
@pytest.mark.parametrize(
    "budget",
    [
        pytest.param(timedelta(0), id="budget-nul"),
        # Déjà dépassé à l'entrée — ce que verra un appelant qui aura consommé
        # son délai ailleurs. Sans budget négatif, la garde « toujours essayer
        # l'heure demandée » n'est jamais sollicitée : le temps écoulé au premier
        # candidat est inférieur à la microseconde, donc `timedelta` l'arrondit à
        # zéro, et zéro n'est pas strictement supérieur à zéro.
        pytest.param(timedelta(seconds=-1), id="budget-deja-depasse"),
    ],
)
async def test_l_heure_demandee_est_essayee_quel_que_soit_le_budget(
    session: AsyncSession, flotte: list[Chauffeur], budget: timedelta
) -> None:
    """Un budget épuisé ne doit pas rendre un refus sans avoir rien regardé."""
    osrm(600.0)

    trouve = await chercher(session, a(14), budget=budget)

    assert trouve.propositions[0].debut == a(14)


@respx.mock
async def test_le_budget_couvre_aussi_l_appel_de_duree_de_course(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Un OSRM lent consomme le budget avant même que le balayage commence.

    C'est le seul test où OSRM prend du temps. Sans lui, la position du
    chronomètre est indémontrable : tous les autres appels sont instantanés, donc
    le démarrer avant ou après l'appel de durée de course donne le même résultat.

    Ici l'appel dure 100 ms pour un budget de 50. Chronomètre placé avant, le
    budget est déjà dépassé au deuxième candidat et seule l'heure demandée aura
    été essayée. Placé après, le balayage entier passe — et le client attend la
    somme des deux sans que rien ne la borne.

    Les chauffeurs sont pris de 13 h à 18 h : le chevauchement court-circuite
    avant tout appel de repositionnement, donc le seul appel lent est bien celui
    de la durée de course.
    """

    async def lent(_requete: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return httpx.Response(200, json=itineraire(600.0))

    respx.get(url__startswith=DEBUT_ROUTE).mock(side_effect=lent)
    for chauffeur in flotte:
        await poser(chauffeur, a(13), 300)

    trouve = await chercher(session, a(14), budget=timedelta(milliseconds=50))

    assert trouve.motif == "Aucun chauffeur n'est libre à 16 heures."


@respx.mock
async def test_le_pas_reste_absolu_au_changement_d_heure(
    session: AsyncSession, flotte: list[Chauffeur], poser: Callable[..., Any]
) -> None:
    """Une heure demandée en heure de Paris, la nuit du passage à l'heure d'été.

    Paris avance de 02 h à 03 h dans la nuit du 29 mars 2026. Ajouter un
    `timedelta` à un instant porté par ce fuseau calcule en heure MURALE : les
    candidats 03 h 00 +02:00 et suivants valent 01 h 00 UTC et suivants, soit
    **avant** le candidat 02 h 45 +01:00 qui valait 01 h 45 UTC. Quatre candidats
    rejouent alors des instants déjà écartés, et la recherche ne trouve rien là
    où trois créneaux sont libres.

    Les trois chauffeurs sont pris de 00 h 45 à 01 h 45 UTC, ce qui pousse la
    recherche au-delà du repli — c'est précisément là que le décalage frappe.
    """
    osrm(600.0)
    veille = datetime(2026, 3, 28, 12, 0, tzinfo=UTC)
    demandee = datetime(2026, 3, 29, 1, 45, tzinfo=ZoneInfo("Europe/Paris"))
    assert demandee.astimezone(UTC) == datetime(2026, 3, 29, 0, 45, tzinfo=UTC)
    for chauffeur in flotte:
        await poser(chauffeur, datetime(2026, 3, 29, 0, 45, tzinfo=UTC), 60)

    trouve = await chercher(session, demandee, instant_reference=veille)

    debuts = [proposition.debut for proposition in trouve.propositions]
    assert debuts == [
        datetime(2026, 3, 29, 2, 0, tzinfo=UTC),
        datetime(2026, 3, 29, 2, 15, tzinfo=UTC),
        datetime(2026, 3, 29, 2, 30, tzinfo=UTC),
    ]
    # La propriété, dite pour elle-même : le temps avance, toujours du même pas.
    ecarts = {suivant - precedent for precedent, suivant in pairwise(debuts)}
    assert ecarts == {PAS_PROPOSITION}


@respx.mock
async def test_le_fuseau_du_maintenant_ne_change_pas_l_horizon(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """Le même instant, écrit en UTC ou en heure de Paris, donne le même verdict.

    La semaine choisie enjambe le passage à l'heure d'été. Sans normalisation,
    l'horizon se calcule en heure murale : sept jours après le 26 mars 12 h
    Paris donne le 2 avril 12 h Paris, soit 10 h UTC — une heure plus tôt que
    les sept jours absolus, qui tombent à 11 h UTC. Une demande à 10 h 30 UTC
    est alors refusée d'un côté et acceptée de l'autre, pour le même instant
    présent.
    """
    osrm(600.0)
    reference = datetime(2026, 3, 26, 11, 0, tzinfo=UTC)
    en_paris = reference.astimezone(ZoneInfo("Europe/Paris"))
    assert reference == en_paris, "le même instant, deux écritures"
    demandee = reference + timedelta(days=7) - timedelta(minutes=30)

    depuis_utc = await chercher(session, demandee, instant_reference=reference)
    depuis_paris = await chercher(session, demandee, instant_reference=en_paris)

    assert depuis_utc.propositions[0].debut == demandee
    assert depuis_paris.propositions == depuis_utc.propositions


async def test_un_instant_naif_est_une_faute_de_programmation(
    session: AsyncSession,
) -> None:
    """`ValueError`, donc pas rattrapée par l'agent : elle se corrige."""
    with pytest.raises(FauteAppelantError, match="naïf"):
        await chercher(session, datetime(2026, 6, 3, 14, 0))


async def test_un_instant_de_reference_naif_est_refuse(
    session: AsyncSession,
) -> None:
    with pytest.raises(FauteAppelantError, match="naïf"):
        await chercher(session, a(14), instant_reference=datetime(2026, 6, 2, 12, 0))


@pytest.mark.parametrize("motif", [None, ""])
def test_une_liste_vide_sans_motif_est_irrepresentable(motif: str | None) -> None:
    """L'invariant du critère d'acceptation, tenu par le type lui-même.

    La chaîne vide autant que `None` : un motif qui ne se prononce pas ne dit
    rien au client, et c'est le fait de n'avoir rien à dire que l'invariant
    interdit — pas l'absence d'un champ.
    """
    # `ValueError` nue, et le test le dit : `Disponibilites` est construite par
    # ce module, jamais par un appelant. Un couple incohérent est un bug d'ici,
    # pas une faute d'appelant — c'est ce que cette assertion sépare, et sans
    # elle une conversion en masse de la famille passerait inaperçue.
    with pytest.raises(ValueError, match="motif"):
        Disponibilites(propositions=(), motif=motif)


def test_un_motif_avec_des_propositions_est_refuse() -> None:
    proposition = Proposition(
        debut=a(14),
        duree=timedelta(minutes=10),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
    # `ValueError` nue, et le test le dit : `Disponibilites` est construite par
    # ce module, jamais par un appelant. Un couple incohérent est un bug d'ici,
    # pas une faute d'appelant — c'est ce que cette assertion sépare, et sans
    # elle une conversion en masse de la famille passerait inaperçue.
    with pytest.raises(ValueError, match="motif"):
        Disponibilites(propositions=(proposition,), motif="quelque chose")


def test_la_fin_d_une_proposition_est_son_debut_plus_sa_duree() -> None:
    proposition = Proposition(
        debut=a(14),
        duree=timedelta(minutes=25),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
    assert proposition.fin == a(14, 25)


def test_la_fenetre_est_un_multiple_du_pas() -> None:
    """Sinon le dernier candidat tomberait avant la fin annoncée de la fenêtre."""
    assert timedelta() == FENETRE_RECHERCHE % PAS_PROPOSITION


# --- Story 2.2 : reserver ----------------------------------------------------

FAUBOURG = Adresse(
    libelle="12 Rue du Faubourg Saint-Antoine 75012 Paris",
    latitude=NATION.latitude,
    longitude=NATION.longitude,
    score=0.98,
    code_postal="75012",
    ville="Paris",
    douteuse=False,
)
REPUBLIQUE_ADRESSE = Adresse(
    libelle="Place de la République 75003 Paris",
    latitude=REPUBLIQUE.latitude,
    longitude=REPUBLIQUE.longitude,
    score=0.95,
    code_postal="75003",
    ville="Paris",
    douteuse=False,
)


GARE_DE_LYON_ADRESSE = Adresse(
    libelle="Gare de Lyon 75012 Paris",
    latitude=GARE_DE_LYON.latitude,
    longitude=GARE_DE_LYON.longitude,
    score=0.94,
    code_postal="75012",
    ville="Paris",
    douteuse=False,
)


# Ce que le client dicte, et ce que `reserver` reçoit depuis le lot 3. Les
# `Adresse` ci-dessus sont désormais ce que la BAN **rend** sur ces libellés —
# elles ne franchissent plus la signature.
FAUBOURG_DIT = "12 rue du faubourg saint antoine paris"
REPUBLIQUE_DITE = "place de la republique paris"
GARE_DE_LYON_DITE = "gare de lyon paris"


def _feature(adresse: Adresse) -> dict[str, Any]:
    """Une correspondance BAN qui, relue par `adresses.py`, rend cette `Adresse`.

    Le `type` est dérivé du **motif du doute** plutôt que fixé : c'est la
    granularité qui porte le doute à score élevé — une commune rendue pour une
    voie inconnue —, et coder « housenumber » en dur rendrait impossible de
    simuler ce cas.

    Dérivé du motif et non plus du seul booléen `douteuse`, depuis la story 7.2 :
    les motifs ne viennent pas tous de la même granularité, et un montage qui
    annonçait `voie_sans_numero` obtenait en retour une commune, donc
    `commune_seule`. Le montage décrivait alors une réponse que la BAN ne produit
    pas, sans qu'aucune assertion ne s'en aperçoive.

    `sans_rapport` et `voie_incertaine` demandent en plus un score dans une
    plage : la granularité seule ne suffit pas à les produire, et c'est à
    l'appelant de le poser. Les `AssertionError` ci-dessous refusent le montage
    incohérent plutôt que de rendre une correspondance qui dirait autre chose que
    ce qu'on lui demande.

    **Les deux bornes ont changé avec la story 7.6**, qui a coupé en deux
    l'intervalle sous le seuil des voies. Une voie sous `ban_score_minimum` —
    0,6 — est `sans_rapport` : la BAN a accroché des mots. Une voie entre 0,6 et
    `ban_score_minimum_voie` — 0,8 — est `voie_incertaine` : une rue réelle, dont
    on n'est pas sûr qu'elle soit la bonne. Avant, tout l'intervalle sous 0,8
    portait le premier motif, et un montage à 0,7 s'annonçait `sans_rapport`.

    **Ce garde ne couvre pas `voie_sans_numero`, et ne le peut pas.** Ce motif-là
    ne naît pas de la seule réponse : `voie_sans_numero = voie and prise_en_charge`,
    et le bout de la course dépend de qui interroge, pas de ce qu'on fabrique
    ici. Un montage qui l'annonce pour une **destination** rend donc une adresse
    parfaitement sûre, sans motif, en silence — c'est exactement le montage muet
    que la story 7.2 a retiré du test paramétré. Un montage qui annonce ce motif
    doit donc porter sur un départ, et le vérifier lui-même : la seule façon de
    s'en assurer est d'asserter l'égalité avec ce que `rechercher_adresse` rend.
    """
    ordinaire = reglages().ban_score_minimum
    des_voies = reglages().ban_score_minimum_voie
    if adresse.motif_du_doute == adresses.SANS_RAPPORT:
        assert adresse.score < ordinaire, (
            f"montage impossible : {adresse.score} ne peut pas être « sans "
            f"rapport », dont le seuil vaut {ordinaire}"
        )
    if adresse.motif_du_doute == adresses.VOIE_INCERTAINE:
        assert ordinaire <= adresse.score < des_voies, (
            f"montage impossible : {adresse.score} ne peut pas être « voie "
            f"incertaine », qui vit entre {ordinaire} et {des_voies}"
        )
    granularite = {
        None: "housenumber",
        adresses.COMMUNE_SEULE: "municipality",
        adresses.VOIE_SANS_NUMERO: "street",
        adresses.VOIE_INCERTAINE: "street",
        adresses.SANS_RAPPORT: "street",
    }[adresse.motif_du_doute]
    return {
        "type": "Feature",
        # La BAN suit GeoJSON : [longitude, latitude].
        "geometry": {
            "type": "Point",
            "coordinates": [adresse.longitude, adresse.latitude],
        },
        "properties": {
            "label": adresse.libelle,
            "score": adresse.score,
            "postcode": adresse.code_postal,
            "city": adresse.ville,
            "type": granularite,
        },
    }


@respx.mock
async def test_le_double_refuse_un_montage_que_la_ban_ne_produirait_pas() -> None:
    """Le garde de `_feature`, et sa borne exacte.

    Il porte une règle — un montage doit décrire une réponse possible — que rien
    d'autre ne tient : un garde faux passerait inaperçu jusqu'à faire échouer, un
    jour, un montage parfaitement correct sous le motif « impossible ».

    **Les deux bornes sont éprouvées des deux côtés, et par un aller-retour.**
    Décréter qu'un score est légitime ne prouve rien ; ce qui le prouve est que
    la correspondance fabriquée, relue par `adresses.py`, rende le motif annoncé.
    C'est aussi la seule façon de voir que la coupure de la story 7.6 est
    effective : avant elle, 0,7 sur une voie rendait `sans_rapport`.
    """
    entre_les_seuils = replace(
        FAUBOURG, score=0.7, douteuse=True, motif_du_doute=adresses.VOIE_INCERTAINE
    )
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [_feature(entre_les_seuils)],
            },
        )
    )
    relue = await rechercher_adresse(
        FAUBOURG_DIT, prise_en_charge=True, settings=reglages()
    )
    assert relue.motif_du_doute == adresses.VOIE_INCERTAINE

    tout_en_bas = replace(
        FAUBOURG, score=0.5, douteuse=True, motif_du_doute=adresses.SANS_RAPPORT
    )
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200,
            json={"type": "FeatureCollection", "features": [_feature(tout_en_bas)]},
        )
    )
    relue = await rechercher_adresse(
        FAUBOURG_DIT, prise_en_charge=True, settings=reglages()
    )
    assert relue.motif_du_doute == adresses.SANS_RAPPORT

    # Les trois montages que la BAN ne produirait pas, un par borne franchie.
    impossibles = [
        replace(
            FAUBOURG, score=0.7, douteuse=True, motif_du_doute=adresses.SANS_RAPPORT
        ),
        replace(
            FAUBOURG, score=0.5, douteuse=True, motif_du_doute=adresses.VOIE_INCERTAINE
        ),
        replace(
            FAUBOURG, score=0.85, douteuse=True, motif_du_doute=adresses.VOIE_INCERTAINE
        ),
    ]
    for montage in impossibles:
        with pytest.raises(AssertionError, match="montage impossible"):
            _feature(montage)


def ban(**rendus: Adresse) -> respx.Route:
    """La BAN, qui rend sur chaque libellé dicté l'adresse attendue.

    Une réponse unique ferait tomber toute réservation sur `MESSAGE_MEME_ENDROIT`
    : le départ et la destination seraient au même point.

    `rendus` remplace un libellé par une autre adresse — pour éprouver une
    révision du référentiel, ou une correspondance douteuse — sans avoir à
    remonter tout le double.
    """
    table = {
        "faubourg": rendus.get("faubourg", FAUBOURG),
        "republique": rendus.get("republique", REPUBLIQUE_ADRESSE),
        "gare de lyon": rendus.get("gare_de_lyon", GARE_DE_LYON_ADRESSE),
    }

    def repondre(requete: httpx.Request) -> httpx.Response:
        demande = requete.url.params["q"].lower()
        for motif, adresse in table.items():
            if motif in demande:
                return httpx.Response(
                    200,
                    json={"type": "FeatureCollection", "features": [_feature(adresse)]},
                )
        raise AssertionError(f"libellé non prévu par le double BAN : {demande!r}")

    return respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)


def proposition_a(
    heure: datetime, chauffeur_id: int, nom: str = "Karim"
) -> Proposition:
    return Proposition(
        debut=heure,
        duree=timedelta(minutes=10),
        chauffeur_id=chauffeur_id,
        chauffeur_nom=nom,
    )


async def poser_la_flotte(fabrique: async_sessionmaker[AsyncSession]) -> list[int]:
    """Trois chauffeurs actifs dans une base sur fichier, et leurs identifiants."""
    async with fabrique() as session:
        chauffeurs = [Chauffeur(nom=n) for n in ("Karim", "Sonia", "Malik")]
        session.add_all(chauffeurs)
        await session.commit()
        return [c.id for c in chauffeurs]


async def compter(fabrique: async_sessionmaker[AsyncSession], modele: Any) -> int:
    async with fabrique() as session:
        return await session.scalar(select(func.count()).select_from(modele)) or 0


@respx.mock
async def test_reserver_pose_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le cas nominal : la course existe en base et la confirmation la décrit."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    reservation = await reserver(
        sessions_independantes,
        "+33600000009",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert isinstance(reservation, Reservation)
    assert reservation.debut == a(14)
    assert reservation.fin == a(14, 10)
    assert reservation.chauffeur_nom == "Karim"
    async with sessions_independantes() as session:
        course = await session.scalar(select(Course))
        assert course is not None
        assert course.id == reservation.course_id
        assert course.chauffeur_id == karim
        assert course.debut == a(14)
        assert course.duree_trajet_s == 600
        assert course.statut is StatutCourse.PREVUE
        # Le libellé stocké est celui que l'agent relira, pas des coordonnées.
        assert course.depart == FAUBOURG.libelle
        assert course.destination == REPUBLIQUE_ADRESSE.libelle


@respx.mock
@pytest.mark.parametrize(
    ("doutee", "temoin"), [("départ", "destination"), ("destination", "départ")]
)
async def test_une_adresse_douteuse_laisse_un_avertissement_nommant_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
    doutee: str,
    temoin: str,
) -> None:
    """`douteuse` était calculé par `adresses.py` et lu par personne.

    `reserver` se dit « frontière qui ne fait pas confiance » et posait la course
    sans un mot : la BAN qui rend le centre de la commune pour une voie inconnue
    faisait écrire « Paris » là où le client avait dit « 12 rue du Faubourg
    Saint-Antoine », et rien ne permettait de le retrouver après coup.
    `adresses.py` journalise bien le doute, mais en `info` et sans identifiant de
    course — les deux moitiés du fait ne se rejoignaient nulle part.

    Le score reste à 0,98 : une seule variable, `douteuse`. C'est aussi le cas
    réel le plus gênant, celui que la granularité déclenche — la BAN rend
    `type: municipality` avec un score excellent, et le score seul ne trahit rien.

    Un avertissement, pas un refus : la story 7.6 a mesuré `douteuse=False` sur
    une adresse fausse et 0,45 sur une adresse juste. La branche de rattrapage
    appartient à l'agent, story 4.3.

    Paramétré sur les deux rôles, et pas seulement le départ : la boucle qui
    journalise a deux entrées, et un test qui n'en éprouve qu'une laisse retirer
    l'autre sans rien casser. Le rôle sain sert de témoin dans chaque cas.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    # Le doute est posé dans le double de la BAN : depuis le lot 3, `reserver`
    # résout lui-même et un appelant ne peut plus lui tendre une adresse.
    if doutee == "départ":
        # `commune_seule` et non `voie_sans_numero` : le test fait varier le
        # bout de la course, et une voie sans numéro n'est douteuse qu'en prise
        # en charge — la branche « destination » ne douterait alors de rien, et
        # ce test-ci mesurerait cette absence de doute au lieu de l'avertissement
        # qu'il annonce. La commune, elle, est douteuse aux deux bouts.
        attendue = replace(
            FAUBOURG, douteuse=True, motif_du_doute=adresses.COMMUNE_SEULE
        )
        ban(faubourg=attendue)
    else:
        attendue = replace(
            REPUBLIQUE_ADRESSE,
            douteuse=True,
            motif_du_doute=adresses.COMMUNE_SEULE,
        )
        ban(republique=attendue)

    with caplog.at_level("WARNING", logger="taxi.operations"):
        reservation = await reserver(
            sessions_independantes,
            "+33600000009",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert f"Course {reservation.course_id}" in caplog.text
    assert f"({doutee})" in caplog.text
    assert attendue.libelle in caplog.text
    assert f"score {attendue.score:.2f}" in caplog.text
    # L'autre rôle est sain : une ligne, pas deux. Sans cette assertion, un
    # avertissement posé sans condition passerait aussi bien.
    assert f"({temoin})" not in caplog.text


@respx.mock
async def test_reserver_signale_une_voie_sans_numero_au_depart_seulement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`reserver` doit dire à la BAN lequel des deux libellés est le point d'attente.

    Sans ce test, retirer `prise_en_charge=True` de `reserver` ne cassait rien —
    mesuré : la suite entière restait verte. La règle vivait dans `adresses.py`
    et personne ne vérifiait qu'on la lui demandait ici.

    Le double rend la MÊME voie pour les deux bouts, à un score excellent : c'est
    donc uniquement leur rôle qui les sépare. Une rue entière n'est pas un
    endroit où attendre quelqu'un ; c'en est un où le déposer.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    def voie(adresse: Adresse) -> dict[str, Any]:
        brut = _feature(adresse)
        brut["properties"]["type"] = "street"
        brut["properties"]["score"] = 0.98
        return brut

    def repondre(requete: httpx.Request) -> httpx.Response:
        demande = requete.url.params["q"].lower()
        adresse = FAUBOURG if "faubourg" in demande else REPUBLIQUE_ADRESSE
        return httpx.Response(
            200, json={"type": "FeatureCollection", "features": [voie(adresse)]}
        )

    respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)

    with caplog.at_level("WARNING", logger="taxi.operations"):
        await reserver(
            sessions_independantes,
            "+33600000009",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert "(départ)" in caplog.text
    # La destination porte exactement la même voie au même score : si elle est
    # signalée aussi, c'est que le drapeau ne distingue plus rien.
    assert "(destination)" not in caplog.text


@respx.mock
async def test_un_rejeu_ne_resignale_pas_l_adresse_douteuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La ligne dit « posée » : elle ne vaut que pour une course réellement posée.

    Le rejeu sort de `reserver` par le `return connu` du contrôle d'idempotence,
    bien avant la boucle qui journalise — il ne repose aucune course, il n'a donc
    rien à signaler. Sans ce test, remonter la boucle au-dessus de ce retour ferait
    écrire « Course 7 posée » à chaque rappel du client, sur une course posée une
    seule fois, et personne ne le verrait : la suite entière resterait verte.

    Une seule ligne attendue pour deux appels — c'est le décompte qui discrimine,
    pas la présence.
    """
    osrm(600.0)
    # `commune_seule` : `FAUBOURG` porte un score de 0,98, qu'aucun seuil de la
    # configuration ne met « sans rapport ». Le montage le prétendait, et le
    # double le lui accordait — il décrivait une réponse que la BAN ne produit
    # pas, sans qu'aucune assertion ne s'en aperçoive.
    ban(
        faubourg=replace(FAUBOURG, douteuse=True, motif_du_doute=adresses.COMMUNE_SEULE)
    )
    karim = (await poser_la_flotte(sessions_independantes))[0]

    async def poser() -> None:
        await reserver(
            sessions_independantes,
            "+33600000009",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    with caplog.at_level("WARNING", logger="taxi.operations"):
        await poser()
        await poser()

    assert caplog.text.count("adresse douteuse") == 1, caplog.text
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_deux_reservations_en_parallele_sur_le_meme_creneau(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le cœur de la story : une réussite, un refus, jamais deux réussites.

    Base sur fichier et sessions indépendantes — obligatoire. La fixture
    `session` ouvre la base en mémoire avec `StaticPool` : toutes les sessions y
    partagent une connexion, donc une transaction, et ce test y passerait au vert
    sur un code qui accepte les deux réservations en production.

    **La barrière n'est pas une commodité, c'est le test.** Sans elle, mesuré :
    la seconde tâche n'entre en passe 2 qu'à 23 ms, quand la première tient le
    verrou depuis 21 ms et le rendra à 25 — les deux ne se croisent jamais, et le
    test rejoue le cas séquentiel que le test suivant couvre déjà. Trois
    mutations qui cassent le contrat lui survivaient, dont le remplacement de
    `BEGIN IMMEDIATE` par une transaction différée.

    La barrière libère les deux tâches au même instant, passe 1 finie de part et
    d'autre : chacune a vu le planning vide, chacune s'apprête à écrire.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    proposition = proposition_a(a(14), karim)

    barriere = asyncio.Barrier(2)
    rangs: dict[Any, int] = {}

    def fabrique_synchronisee() -> Any:
        """La deuxième session d'une tâche n'ouvre qu'une fois l'autre arrivée.

        La barrière se pose ici, et non autour de `transaction_ecriture`, parce
        qu'une mutation qui remplacerait cette dernière emporterait la barrière
        avec elle : le test redeviendrait séquentiel et laisserait passer
        précisément le défaut qu'il traque. Ouvrir une deuxième session, en
        revanche, est ce que fait toute variante de la passe d'écriture.
        """
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 2:
            return session

        @asynccontextmanager
        async def au_signal() -> AsyncIterator[AsyncSession]:
            await barriere.wait()
            async with session as ouverte:
                yield ouverte

        return au_signal()

    async def tenter(numero: str, prenom: str) -> Any:
        return await reserver(
            fabrique_synchronisee,
            numero,
            prenom,
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    # Le délai fait échouer bruyamment plutôt que suspendre la suite si une tâche
    # n'atteint jamais la barrière.
    async with asyncio.timeout(15):
        issues = await asyncio.gather(
            tenter("+33600000001", "Léa"),
            tenter("+33600000002", "Paul"),
            return_exceptions=True,
        )

    reussites = [i for i in issues if isinstance(i, Reservation)]
    refus = [i for i in issues if isinstance(i, Exception)]
    assert len(reussites) == 1, f"attendu une seule réussite, obtenu {issues}"
    assert len(refus) == 1
    # Et pas n'importe quel refus : celui que la règle nomme. `CreneauPrisError`
    # dirait que la vérification sous verrou n'a pas eu lieu et que seul l'index
    # a rattrapé ; une `OperationalError` dirait que le verrou était différé.
    assert isinstance(refus[0], ConflitCreneauError), f"refus inattendu : {refus[0]!r}"
    # La preuve qui compte : une seule ligne en base.
    assert await compter(sessions_independantes, Course) == 1
    # La propriété structurelle, sans quoi tout ce qui précède se contente d'être
    # vrai par accident : deux sessions par tâche, donc deux passes. Fusionner la
    # vérification et l'écriture dans une seule session laisse `rangs` à 1, la
    # barrière n'est jamais franchie, et les tâches se sérialisent — les trois
    # assertions ci-dessus tiennent alors sur un code qui viole le contrat.
    assert sorted(rangs.values()) == [2, 2], f"passes ouvertes : {rangs.values()}"


@respx.mock
async def test_un_creneau_pris_entre_les_deux_passes_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Séquentiel, mais même défaut : la première passe ne suffit jamais."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    with pytest.raises(ConflitCreneauError):
        await reserver(
            sessions_independantes,
            "+33600000002",
            "Paul",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_l_index_unique_rattrape_ce_que_la_regle_laisserait_passer(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le filet de dernier recours, éprouvé en neutralisant la règle.

    `ux_course_chauffeur_debut_prevue` existe pour rattraper ce qui passerait
    malgré la transaction. Tant que la règle fonctionne, il n'est jamais atteint ;
    l'aveugler est la seule façon de vérifier qu'il tient.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    async def aveugle(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("taxi.operations.verifier_creneau", aveugle)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(CreneauPrisError) as refus,
    ):
        await reserver(
            sessions_independantes,
            "+33600000002",
            "Paul",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_CRENEAU_PRIS
    assert "Collision rattrapée par l'index unique" in caplog.text
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_un_chauffeur_retire_du_service_entre_temps_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le client a mis trente secondes à dire oui ; le chauffeur n'est plus là."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, karim)
        assert chauffeur is not None
        chauffeur.actif = False
        await session.commit()

    with pytest.raises(ChauffeurIndisponibleError):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


@respx.mock
async def test_le_client_est_cree_une_fois_et_son_prenom_n_est_pas_ecrase(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Deux courses du même numéro : un seul client, et le prénom d'origine."""
    osrm(600.0)
    identifiants = await poser_la_flotte(sessions_independantes)

    await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), identifiants[0]),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )
    await reserver(
        sessions_independantes,
        "+33600000001",
        "Leah",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(18), identifiants[1], "Sonia"),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert await compter(sessions_independantes, Client) == 1
    async with sessions_independantes() as session:
        client = await session.scalar(select(Client))
        assert client is not None
        assert client.prenom == "Léa"


@respx.mock
async def test_la_duree_est_tronquee_a_la_seconde_avant_verification(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """OSRM rend des microsecondes ; la colonne est un entier.

    Vérifier une durée et en écrire une autre laisserait la course en base
    différer de celle qui a été jugée tenable. La troncature se fait donc en
    amont, et la confirmation annonce la durée réellement stockée.

    La durée mesurée est celle d'OSRM, pas celle de la proposition — depuis le
    lot 3, `reserver` mesure la sienne et ignore le champ reçu. Le test le dit en
    donnant à la proposition une durée qui n'a rien à voir : c'est la seconde
    fractionnaire du service qui doit se retrouver tronquée en base.
    """
    osrm(150.3)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    proposition = Proposition(
        debut=a(14),
        duree=timedelta(hours=3),
        chauffeur_id=karim,
        chauffeur_nom="Karim",
    )

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition,
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.duree == timedelta(seconds=150)
    assert reservation.fin == a(14) + timedelta(seconds=150)
    async with sessions_independantes() as session:
        course = await session.scalar(select(Course))
        assert course is not None
        assert course.duree_trajet_s == 150
        assert course.fin == reservation.fin


@pytest.mark.parametrize(
    ("telephone", "prenom", "motif"),
    [
        ("", "Léa", "téléphone"),
        ("   ", "Léa", "téléphone"),
        ("+33600000001", "", "prénom"),
    ],
)
async def test_un_appelant_sans_identite_est_une_faute_de_programmation(
    sessions_independantes: async_sessionmaker[AsyncSession],
    telephone: str,
    prenom: str,
    motif: str,
) -> None:
    """`ValueError`, donc jamais lue au client : l'agent tient ces deux champs."""
    karim = (await poser_la_flotte(sessions_independantes))[0]

    with pytest.raises(FauteAppelantError, match=motif):
        await reserver(
            sessions_independantes,
            telephone,
            prenom,
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


def test_une_proposition_a_l_instant_naif_ne_se_construit_pas() -> None:
    """Le refus est celui du type, et il n'y a plus rien à appeler.

    Il vivait dans `reserver`, et ce test s'appelait « refusé avant tout appel » :
    il montait une base, simulait OSRM et comptait ses appels pour établir que le
    refus tombait tôt. La garde est montée dans `Proposition.__post_init__` — elle
    porte sur le type, donc sur toutes les façades —, et la construction elle-même
    échoue désormais.

    **Tout l'échafaudage est parti avec le compteur.** Celui-ci resterait à zéro
    même sans aucune garde, puisqu'il n'y a plus d'appel à `reserver` du tout ; le
    garder aurait donné l'apparence d'une mesure. Le double d'OSRM et la base
    n'avaient plus rien à servir, et le nom promettait une propriété que le corps
    n'établit plus. Reste ce qui est vrai : la construction refuse, et le refus
    est une faute d'appelant, pas une panne.
    """
    with pytest.raises(FauteAppelantError, match="naïf"):
        Proposition(
            debut=datetime(2026, 6, 3, 14, 0),
            duree=timedelta(minutes=10),
            chauffeur_id=1,
            chauffeur_nom="Karim",
        )


def test_une_proposition_au_chauffeur_absurde_ne_se_construit_pas() -> None:
    """La seconde garde du type, celle que la façade REST tenait seule.

    `Field(ge=1)` de `api.py` refuse déjà `chauffeur_id: 0` en 422, et il reste —
    mais c'est un `Field` de modèle Pydantic, donc une garde de route. La façade
    MCP du lot 5 n'en aura pas, et sans cette garde-ci un identifiant absurde
    partirait jusqu'à la base pour en revenir en « je ne retrouve pas ce chauffeur
    au planning » : une phrase dicible, lue au client, sur un appel que l'agent a
    mal formé.
    """
    with pytest.raises(FauteAppelantError, match="absurde"):
        Proposition(
            debut=a(14),
            duree=timedelta(minutes=10),
            chauffeur_id=0,
            chauffeur_nom="Karim",
        )


@respx.mock
@pytest.mark.parametrize(
    ("heure", "refus"),
    [
        (MAINTENANT + timedelta(days=7, seconds=1), HorizonDepasseError),
        (MAINTENANT - timedelta(hours=2), HeurePasseeError),
    ],
    ids=["horizon", "passe"],
)
async def test_une_demande_hors_bornes_est_refusee_sans_appeler_osrm(
    sessions_independantes: async_sessionmaker[AsyncSession],
    heure: datetime,
    refus: type[Exception],
) -> None:
    """Deux bornes qui ne regardent que l'heure de départ, donc aucun réseau.

    Les juger après la mesure de durée ferait entendre « le service de calcul
    d'itinéraire ne répond pas » à un client dont la demande n'était de toute
    façon pas recevable — une cause inventée, lue à voix haute — et paierait un
    aller-retour à chaque demande absurde.

    C'est `route.call_count` qui l'établit : `pytest.raises(HorizonDepasseError)`
    seul passerait aussi bien avec les bornes posées après OSRM, puisque le refus
    finirait par tomber.
    """
    route = osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    with pytest.raises(refus):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(heure, karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert route.call_count == 0
    assert await compter(sessions_independantes, Course) == 0


@respx.mock
async def test_une_proposition_qui_nomme_un_chauffeur_inconnu_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Un refus rédigé, et non plus une `ValueError`.

    Le test attendait `ValueError` tant que `chercher_disponibilite` était le
    seul producteur de `Proposition` : l'identifiant venait de ce module, donc un
    identifiant faux était un bug. Le lot 3 a périmé ce raisonnement, comme la
    docstring de `_chauffeur` l'annonçait — l'API reconstruit la proposition
    depuis du JSON, et le `chauffeur_id` devient une donnée d'appelant. Un 500
    annoncerait une panne là où le planning va très bien.

    **Et le refus tombe avant OSRM.** Une proposition qui ne désigne personne n'a
    pas à coûter un appel réseau, ni à s'entendre répondre une panne
    d'itinéraire à la place de son vrai motif. Le simulacre est posé pour que le
    compteur ait un sens, pas parce que le code en aurait besoin.
    """
    await poser_la_flotte(sessions_independantes)
    route = osrm(600.0)

    with pytest.raises(PropositionInvalideError, match=MESSAGE_CHAUFFEUR_INCONNU):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), 9999),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert route.call_count == 0


@respx.mock
async def test_une_proposition_dont_le_nom_contredit_l_identifiant_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le nom n'est pas décoratif : il doit désigner le même chauffeur que l'id.

    Le chauffeur est celui que l'agent vient d'annoncer au client. Sans cette
    confrontation, une proposition recopiée d'une autre recherche posait la
    course chez Sonia après « ce sera Karim » — et la réponse, qui rend le nom
    lu en base, le disait sans que personne n'ait de quoi s'en apercevoir avant
    l'arrivée du taxi.
    """
    osrm(600.0)
    identifiants = await poser_la_flotte(sessions_independantes)
    sonia = identifiants[1]

    with pytest.raises(PropositionInvalideError, match=MESSAGE_PROPOSITION_INCOHERENTE):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), sonia, "Karim"),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


@respx.mock
async def test_un_nom_de_chauffeur_borde_d_espaces_reste_reservable(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La comparaison de noms portait sur des octets bruts, d'un seul côté nettoyés.

    Le `strip` qui la rendait praticable vivait dans un alias Pydantic d'`api.py`,
    donc dans la couche HTTP. Deux conséquences, et la seconde était atteignable
    dès qu'un nom entrait en base autrement que par `amorcage.py` : la façade MCP
    du lot 5 qui oublierait ce `strip` ferait entendre « cette proposition ne
    correspond pas au planning » sur des appels corrects, et un chauffeur
    enregistré `" Karim "` était purement irréservable — `unique=True` ne
    rapproche pas les deux graphies, elles coexistent.

    Le nom est écrit ici **en contournant l'ORM**, par un `INSERT` textuel : le
    `@validates` de `Chauffeur` nettoie à l'écriture, et passer par lui rendrait
    le montage impossible. C'est la situation réelle — un import d'exploitant, une
    reprise de données — et c'est le seul chemin par lequel elle se reproduit.
    """
    osrm(600.0)
    async with sessions_independantes() as session:
        await session.execute(
            text("INSERT INTO chauffeur (nom, actif) VALUES (' Karim ', 1)")
        )
        await session.commit()
        karim = await session.scalar(select(Chauffeur.id))
        brut = await session.scalar(select(Chauffeur.nom))
    assert karim is not None
    assert brut == " Karim ", "le montage doit poser un nom réellement bordé"

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        # Ce que l'agent recopie : le nom tel que la façade le lui a nettoyé.
        proposition_a(a(14), karim, "Karim"),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.chauffeur_id == karim
    assert await compter(sessions_independantes, Course) == 1
    # Le nom rendu est celui de la base, bordures comprises : `reserver` relit
    # `chauffeur.nom` pour son résultat et ne le nettoie pas. Figé ici plutôt que
    # laissé flottant — c'est ce que l'agent relirait au client, et le corriger
    # serait une décision, pas un détail.
    assert reservation.chauffeur_nom == " Karim "


@respx.mock
async def test_un_nom_recopie_avec_des_espaces_reste_accepte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le pendant du test précédent, côté appelant, et il compte autant.

    Les deux `.strip()` de `_chauffeur_propose` sont indépendants : le test
    ci-dessus salit la base et ne tue que celui qui porte sur `chauffeur.nom`.
    Mesuré — retirer le seul `proposition.chauffeur_nom.strip()` laissait les 480
    tests verts. Une mutation qui retire les deux d'un coup ne le voit pas : elle
    tombe pour la mauvaise raison et masque le mutant survivant.

    Le chemin est réel dès le lot 5 : la façade REST nettoie `chauffeur_nom` par
    son alias Pydantic, donc aucun appel HTTP ne peut l'atteindre, mais une façade
    MCP qui n'a pas cet alias transmet la valeur telle qu'elle vient de l'agent.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim, " Karim "),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.chauffeur_nom == "Karim"
    assert await compter(sessions_independantes, Course) == 1


async def test_un_chauffeur_ecrit_par_l_orm_a_son_nom_nettoye(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La comparaison répare l'existant ; ce `@validates` ferme la porte d'entrée.

    Sans lui, `" Karim "` et `"Karim"` sont deux lignes distinctes malgré
    `unique=True` — et le dépôt n'a aucune migration pour rattraper la première.
    """
    async with sessions_independantes() as session:
        session.add(Chauffeur(nom="  Karim  "))
        await session.commit()

    async with sessions_independantes() as session:
        assert await session.scalar(select(Chauffeur.nom)) == "Karim"


def test_la_fin_d_une_reservation_est_son_debut_plus_sa_duree() -> None:
    reservation = Reservation(
        course_id=1,
        debut=a(14),
        duree=timedelta(minutes=25),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
    assert reservation.fin == a(14, 25)


@respx.mock
async def test_un_verrou_inaccessible_se_dit_au_lieu_de_remonter(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`database is locked` ne doit jamais atteindre le téléphone.

    La seconde passe peut appeler OSRM sous le verrou quand une course voisine
    inédite est apparue pendant l'attente — voir la docstring de `reserver`.
    Pendant cet appel, un troisième appelant épuise son `busy_timeout`. Le cas
    est trop étroit pour être provoqué de façon fiable ; ce qui se teste, c'est
    la traduction, en faisant lever le verrou lui-même.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    @asynccontextmanager
    async def verrou_inaccessible(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", verrou_inaccessible)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(TropDeDemandesError) as refus,
    ):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_TROP_DE_DEMANDES
    assert "Verrou d'écriture inaccessible" in caplog.text
    # Rien n'a été écrit : le refus est honnête.
    assert await compter(sessions_independantes, Course) == 0


@respx.mock
async def test_une_voisine_apparue_entre_les_passes_ne_fait_rien_echapper(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le chemin où la passe 2 doit interroger OSRM sous le verrou.

    Karim reçoit, entre les deux passes, une course qui se termine juste avant le
    créneau et **ailleurs** que tout ce que la passe 1 a calculé. Son
    repositionnement est donc un couple de points inédit : la vérification rejouée
    part en réseau à l'intérieur de la transaction. Ce qui doit en sortir est un
    refus rédigé — jamais une erreur SQLAlchemy.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    rangs: dict[Any, int] = {}

    def fabrique_avec_intrus() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 2:
            return session

        @asynccontextmanager
        async def apres_intrusion() -> AsyncIterator[AsyncSession]:
            # Commitée depuis une autre session, comme le ferait un appel
            # concurrent qui aurait gagné le verrou juste avant nous.
            async with sessions_independantes() as intruse:
                client = Client(telephone="+33699999999", prenom="Intrus")
                intruse.add(client)
                await intruse.flush()
                intruse.add(
                    Course(
                        client_id=client.id,
                        chauffeur_id=karim,
                        depart="ailleurs",
                        depart_latitude=BASTILLE.latitude,
                        depart_longitude=BASTILLE.longitude,
                        destination="ailleurs encore",
                        destination_latitude=GARE_DE_LYON.latitude,
                        destination_longitude=GARE_DE_LYON.longitude,
                        debut=a(13, 40),
                        duree_trajet_s=900,
                    )
                )
                await intruse.commit()
            async with session as ouverte:
                yield ouverte

        return apres_intrusion()

    with pytest.raises(ConflitCreneauError):
        await reserver(
            fabrique_avec_intrus,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    # La course de l'intrus, et rien d'autre : la nôtre n'a pas été posée.
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
@pytest.mark.parametrize("annulee", [True, False], ids=["annulée", "témoin"])
async def test_la_passe_1_voit_une_annulation_commitee_pendant_son_appel_reseau(
    sessions_independantes: async_sessionmaker[AsyncSession],
    annulee: bool,
) -> None:
    """Le bloc de lecture retient une connexion du pool, pas un verrou ni un instantané.

    C'est ce qui autorise `reserver` à tenir ses appels réseau — deux à la BAN,
    un à OSRM, plus ceux du repositionnement quand il y a une voisine — dans un
    seul `async with fabrique() as lecture`. Le pilote SQLite n'ouvre de
    transaction qu'avant une écriture : un `SELECT` de la passe 1 ne fige donc
    rien, et la vérification qui suit les appels lit le planning tel qu'il est à
    cet instant, pas tel qu'il était à l'ouverture du bloc.

    Écrit parce que c'est la prémisse d'un arbitrage, et qu'une prémisse mesurée
    une fois se périme sans bruit : le jour où la passe 1 prendrait une vraie
    transaction, elle refuserait sur une course annulée depuis, ou ferait expirer
    l'écrivain concurrent sur `database is locked`. Vérifié par mutation — un
    `BEGIN IMMEDIATE` posé dans ce bloc fait tomber ce test, et lui seul des 176
    de ce fichier.

    Le témoin est l'autre moitié : sans l'annulation, le même montage refuse. Une
    seule variable les sépare, l'annulation commitée pendant l'appel réseau.
    """
    ban()
    karim = (await poser_la_flotte(sessions_independantes))[0]
    voisine = await poser_course(sessions_independantes, "+33600000002", karim, a(14))
    annulations: list[int] = []

    async def repondre_apres_annulation(_requete: httpx.Request) -> httpx.Response:
        # Commitée depuis une autre session pendant que le bloc de lecture est
        # ouvert : le client de la course voisine annule au téléphone à la
        # seconde où celui-ci confirme la sienne.
        if annulee and not annulations:
            async with sessions_independantes() as concurrente:
                course = await concurrente.get(Course, voisine)
                assert course is not None
                course.statut = StatutCourse.ANNULEE
                await concurrente.commit()
            annulations.append(voisine)
        return httpx.Response(200, json=itineraire(600.0))

    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=repondre_apres_annulation
    )

    async def poser() -> Reservation:
        return await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    if annulee:
        reservation = await poser()
        assert reservation.debut == a(14)
        # La voisine annulée, et la nôtre : le créneau était rendu.
        assert await compter(sessions_independantes, Course) == 2
    else:
        with pytest.raises(ConflitCreneauError):
            await poser()
        assert await compter(sessions_independantes, Course) == 1

    # Montage : l'unique appel à OSRM est celui de la mesure de durée, tenu dans
    # le bloc de lecture. Sans lui, l'annulation ne serait pas commitée là où le
    # test la veut, et les deux branches vaudraient pour de mauvaises raisons.
    assert route.call_count == 1
    assert annulations == ([voisine] if annulee else [])


@respx.mock
@pytest.mark.parametrize(
    ("intitule", "decalage", "attendue"),
    [
        ("hier", timedelta(days=-1), HeurePasseeError),
        (
            "juste au-delà du retard toléré",
            -RETARD_TOLERE - timedelta(seconds=1),
            HeurePasseeError,
        ),
        ("au-delà de l'horizon", timedelta(days=7, seconds=1), HorizonDepasseError),
    ],
)
async def test_une_proposition_rancie_ou_hors_horizon_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession],
    intitule: str,
    decalage: timedelta,
    attendue: type[Exception],
) -> None:
    """`reserver` rejoue les bornes de `chercher_disponibilite`.

    Une proposition rancit : l'agent en propose une à 14 h 10, le client hésite
    six minutes, et la course partirait dans le passé. Mesuré avant correctif —
    une course d'hier et une à J+30 étaient acceptées, `reserver` ne vérifiant
    que le planning. C'est aussi la frontière publique de l'API du lot 3.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    with pytest.raises(attendue):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(MAINTENANT + decalage, karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


@respx.mock
@pytest.mark.parametrize(
    ("decalage", "intitule"),
    [
        (-RETARD_TOLERE, "le retard toléré pile"),
        (timedelta(days=7), "l'horizon pile"),
    ],
)
async def test_les_deux_bornes_de_reserver_sont_inclusives(
    sessions_independantes: async_sessionmaker[AsyncSession],
    decalage: timedelta,
    intitule: str,
) -> None:
    """Sans ce test, remplacer `<` par `<=` ne casserait rien."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(MAINTENANT + decalage, karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.debut == MAINTENANT + decalage


@respx.mock
async def test_une_base_mal_en_point_ne_se_dit_pas_saturee(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`OperationalError` couvre bien plus que le verrou.

    Une table absente ou un disque plein donnent la même classe d'erreur. Les
    traduire tous en « trop de demandes » dirait au client une saturation là où
    il y a une erreur de déploiement, et l'exploitant n'aurait qu'une phrase
    rassurante pour la trouver. Celles-là doivent continuer de remonter.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    @asynccontextmanager
    async def base_absente(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("SELECT", {}, Exception("no such table: course"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", base_absente)

    with pytest.raises(OperationalError, match="no such table"):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )


@respx.mock
async def test_reserver_accepte_encore_une_proposition_a_peine_rancie(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le temps que le client dise oui, la proposition a vieilli de deux minutes.

    C'est la contrepartie de `test_une_proposition_rancie_ou_hors_horizon_est_refusee` :
    la garde doit refuser hier, pas le délai d'une confirmation téléphonique.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(MAINTENANT - timedelta(minutes=2), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.debut == MAINTENANT - timedelta(minutes=2)


@respx.mock
async def test_l_enchainement_tout_de_suite_va_de_bout_en_bout(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Chercher « maintenant » puis réserver ce qui a été proposé.

    Les deux gardes se parlent : ce que la recherche propose, la réservation
    doit l'accepter. Sans la tolérance, la recherche refusait déjà, et avec une
    tolérance posée d'un seul côté, la réservation aurait rejeté sa propre
    proposition.
    """
    osrm(600.0)
    await poser_la_flotte(sessions_independantes)

    async with sessions_independantes() as session:
        trouve = await chercher_disponibilite(
            session,
            NATION,
            REPUBLIQUE,
            MAINTENANT,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )
    assert trouve.propositions, trouve.motif

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        trouve.propositions[0],
        settings=reglages(),
        # Le client a mis dix secondes à dire oui.
        instant_reference=MAINTENANT + timedelta(seconds=10),
    )

    assert reservation.debut == MAINTENANT
    assert await compter(sessions_independantes, Course) == 1


async def test_un_instant_de_reference_naif_est_refuse_par_reserver(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`astimezone` sur un naïf suppose l'heure locale : deux heures d'écart."""
    karim = (await poser_la_flotte(sessions_independantes))[0]

    with pytest.raises(FauteAppelantError, match="naïf"):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=datetime(2026, 6, 2, 12, 0),
        )


@respx.mock
async def test_une_course_deja_terminee_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le retard toléré couvre un départ en retard, jamais une course achevée.

    Mesuré avant correctif : une course de deux minutes partie il y a quatre —
    donc finie depuis deux — était acceptée, et le client s'entendait confirmer
    un trajet terminé avant qu'il ne dise oui. Quatre minutes tiennent dans les
    cinq tolérées ; c'est la fin qui tranche, pas le début.
    """
    osrm(120.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    partie = Proposition(
        debut=MAINTENANT - timedelta(minutes=4),
        duree=timedelta(minutes=2),
        chauffeur_id=karim,
        chauffeur_nom="Karim",
    )
    assert partie.fin < MAINTENANT, "le montage doit décrire une course finie"
    assert partie.debut > MAINTENANT - RETARD_TOLERE, (
        "le départ doit tenir dans le retard toléré, sinon c'est l'autre garde "
        "qui refuse et ce test ne prouve rien"
    )

    with pytest.raises(HeurePasseeError):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            partie,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


@respx.mock
async def test_une_course_en_cours_reste_reservable(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bout : partie en retard mais pas finie, elle passe."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    en_cours = Proposition(
        debut=MAINTENANT - timedelta(minutes=4),
        duree=timedelta(minutes=10),
        chauffeur_id=karim,
        chauffeur_nom="Karim",
    )
    assert en_cours.fin > MAINTENANT

    reservation = await reserver(
        sessions_independantes,
        "+33600000001",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        en_cours,
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.debut == MAINTENANT - timedelta(minutes=4)


@respx.mock
async def test_la_recherche_ne_propose_pas_un_creneau_deja_termine(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """Ce que la recherche propose, la réservation doit pouvoir l'accepter.

    Course de deux minutes demandée quatre minutes en arrière : le premier
    candidat serait terminé avant d'être énoncé, et `reserver` le refuserait.
    La recherche l'écarte et propose le suivant.
    """
    osrm(120.0)

    trouve = await chercher(session, MAINTENANT - timedelta(minutes=4))

    assert trouve.propositions
    for proposition in trouve.propositions:
        assert proposition.fin > MAINTENANT, f"créneau déjà fini : {proposition}"
    # Le premier candidat écarté, c'est le pas suivant qui sort.
    assert trouve.propositions[0].debut == MAINTENANT - timedelta(minutes=4) + (
        PAS_PROPOSITION
    )


@respx.mock
async def test_une_course_finissant_a_la_seconde_presente_est_refusee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La borne de fin est inclusive : une course qui s'achève maintenant est finie.

    Sans ce test, remplacer `<=` par `<` ne casserait rien — et `fin == instant`
    est un cas qu'un appelant atteint exactement, contrairement au dépassement
    de budget qui se mesure sur une horloge continue.
    """
    osrm(120.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    pile = Proposition(
        debut=MAINTENANT - timedelta(minutes=2),
        duree=timedelta(minutes=2),
        chauffeur_id=karim,
        chauffeur_nom="Karim",
    )
    assert pile.fin == MAINTENANT

    with pytest.raises(HeurePasseeError):
        await reserver(
            sessions_independantes,
            "+33600000001",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            pile,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert await compter(sessions_independantes, Course) == 0


# --- Story 2.3 : retrouver_courses --------------------------------------------


async def poser_course(
    fabrique: async_sessionmaker[AsyncSession],
    telephone: str,
    chauffeur_id: int,
    debut: datetime,
    duree_min: int = 10,
    *,
    statut: StatutCourse = StatutCourse.PREVUE,
    destination: str = "Place de la Nation 75012 Paris",
) -> int:
    """Pose une course directement en base et rend son identifiant."""
    async with fabrique() as session:
        client = await session.scalar(
            select(Client).where(Client.telephone == telephone)
        )
        if client is None:
            client = Client(telephone=telephone, prenom="Léa")
            session.add(client)
            await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart="12 Rue du Faubourg Saint-Antoine 75012 Paris",
            depart_latitude=NATION.latitude,
            depart_longitude=NATION.longitude,
            destination=destination,
            destination_latitude=REPUBLIQUE.latitude,
            destination_longitude=REPUBLIQUE.longitude,
            debut=debut,
            duree_trajet_s=duree_min * 60,
            statut=statut,
        )
        session.add(course)
        await session.commit()
        return course.id


async def test_un_numero_inconnu_rend_une_liste_vide(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Une réponse, pas un incident : l'agent dit « aucune réservation »."""
    await poser_la_flotte(sessions_independantes)

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33699999999", instant_reference=MAINTENANT
        )

    assert trouvees == ()


async def test_les_courses_sont_rendues_triees(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Posées dans le désordre, rendues de la plus proche à la plus lointaine.

    Les durées diffèrent, et pas par coquetterie : celle de 23 heures part avant
    la course de J+1 mais finit après elle. Trier sur la fin donnerait donc un
    autre ordre — avec des durées égales, les deux tris coïncident et le test ne
    prouverait pas lequel des deux a été écrit.
    """
    karim, sonia = (await poser_la_flotte(sessions_independantes))[:2]
    # La course de 23 h va sur Sonia : sur Karim, elle recouvrirait celle de J+1
    # et le planning décrirait un état que `verifier_creneau` tient pour
    # impossible. La discrimination des deux tris ne dépend que des instants.
    posees = (
        (timedelta(days=2), 10, karim),
        (timedelta(hours=3), 23 * 60, sonia),
        (timedelta(days=1), 10, karim),
    )
    for decalage, duree_min, chauffeur in posees:
        await poser_course(
            sessions_independantes,
            "+33600000001",
            chauffeur,
            MAINTENANT + decalage,
            duree_min=duree_min,
        )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    debuts = [course.debut for course in trouvees]
    assert debuts == [
        MAINTENANT + timedelta(hours=3),
        MAINTENANT + timedelta(days=1),
        MAINTENANT + timedelta(days=2),
    ]
    # Le montage doit bien discriminer les deux tris, sinon l'assertion
    # ci-dessus est vraie par accident.
    fins = [course.fin for course in trouvees]
    assert fins != sorted(fins), "durées mal choisies : les deux tris coïncident"


async def test_une_course_en_cours_est_encore_retrouvee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """« À venir » se lit « pas encore terminée », et non « pas encore partie ».

    Un client qui rappelle à 14 h 05 au sujet de sa course de 14 h doit la
    retrouver. Filtrer sur le départ lui répondrait qu'il n'a aucune course, à
    l'instant précis où il en a une.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        MAINTENANT - timedelta(minutes=5),
        duree_min=20,
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert len(trouvees) == 1
    assert trouvees[0].debut == MAINTENANT - timedelta(minutes=5)
    assert trouvees[0].fin > MAINTENANT


async def test_une_course_terminee_n_est_plus_rendue(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bout de la même frontière : finie, elle n'est plus à déplacer."""
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        MAINTENANT - timedelta(minutes=30),
        duree_min=10,
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert trouvees == ()


async def test_une_course_finissant_a_la_seconde_presente_n_est_plus_rendue(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La borne est exclusive : une course qui s'achève maintenant est derrière.

    Sans ce test, remplacer `>` par `>=` ne casserait rien.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        MAINTENANT - timedelta(minutes=10),
        duree_min=10,
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert trouvees == ()


@pytest.mark.parametrize("statut", [StatutCourse.ANNULEE, StatutCourse.TERMINEE])
async def test_seules_les_courses_prevues_sont_rendues(
    sessions_independantes: async_sessionmaker[AsyncSession],
    statut: StatutCourse,
) -> None:
    """Une course annulée a rendu son créneau ; une terminée n'est plus à déplacer."""
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        MAINTENANT + timedelta(hours=3),
        statut=statut,
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert trouvees == ()


async def test_les_courses_d_un_autre_numero_ne_remontent_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le filtre porte sur le numéro, pas sur le chauffeur ni sur l'heure."""
    karim, sonia = (await poser_la_flotte(sessions_independantes))[:2]
    await poser_course(
        sessions_independantes, "+33600000001", karim, MAINTENANT + timedelta(hours=3)
    )
    await poser_course(
        sessions_independantes, "+33600000002", sonia, MAINTENANT + timedelta(hours=4)
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert len(trouvees) == 1
    assert trouvees[0].debut == MAINTENANT + timedelta(hours=3)


async def test_la_course_trouvee_porte_de_quoi_la_faire_designer(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Libellés d'adresse et nom du chauffeur : ce que l'agent lit au client.

    Le chauffeur est chargé d'avance — les relations sont en `raise_on_sql`, et
    le lire hors session lèverait au moment où l'agent formule sa phrase.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        MAINTENANT + timedelta(hours=3),
        duree_min=25,
        destination="Gare de Lyon 75012 Paris",
    )

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    course = trouvees[0]
    assert course.course_id == course_id
    assert course.depart == "12 Rue du Faubourg Saint-Antoine 75012 Paris"
    assert course.destination == "Gare de Lyon 75012 Paris"
    assert course.chauffeur_nom == "Karim"
    assert course.duree == timedelta(minutes=25)
    assert course.fin == MAINTENANT + timedelta(hours=3, minutes=25)


@pytest.mark.parametrize("numero", ["", "   "])
async def test_un_numero_vide_est_une_faute_de_programmation(
    sessions_independantes: async_sessionmaker[AsyncSession], numero: str
) -> None:
    """Vide n'est pas inconnu : l'agent tient toujours le numéro de l'appelant.

    Rendre une liste vide ferait dire « vous n'avez aucune course » sur un bug
    de l'appelant, ce qui est un mensonge.
    """
    async with sessions_independantes() as session:
        with pytest.raises(FauteAppelantError, match="téléphone"):
            await retrouver_courses(session, numero, instant_reference=MAINTENANT)


async def test_un_instant_de_reference_naif_est_refuse_par_retrouver(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions_independantes() as session:
        with pytest.raises(FauteAppelantError, match="naïf"):
            await retrouver_courses(
                session, "+33600000001", instant_reference=datetime(2026, 6, 2, 12, 0)
            )


async def test_deux_courses_a_la_meme_seconde_sortent_dans_un_ordre_stable(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Un client peut commander deux taxis pour la même heure, deux personnes.

    L'index unique porte sur (chauffeur, début) : rien n'interdit deux courses
    du même client au même instant sur deux chauffeurs. `sorted` étant stable,
    sans départage leur ordre serait celui rendu par la base — le plan de
    requête dont on vient justement de sortir le tri. Deux appels identiques
    énonceraient les courses dans un ordre différent.
    """
    karim, sonia = (await poser_la_flotte(sessions_independantes))[:2]
    meme_heure = MAINTENANT + timedelta(hours=3)
    # Posées à l'envers de l'ordre des identifiants de course.
    second = await poser_course(
        sessions_independantes,
        "+33600000001",
        sonia,
        meme_heure,
        destination="Place de la Nation 75012 Paris",
    )
    premier = await poser_course(
        sessions_independantes,
        "+33600000001",
        karim,
        meme_heure,
        destination="Gare de Lyon 75012 Paris",
    )
    assert second < premier, "le montage doit poser l'identifiant le plus bas en second"

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+33600000001", instant_reference=MAINTENANT
        )

    assert [course.debut for course in trouvees] == [meme_heure, meme_heure]
    assert [course.course_id for course in trouvees] == [second, premier]


# --- Story 2.4 : deplacer -----------------------------------------------------

# Toutes les courses posées par `poser_course` vont de NATION à RÉPUBLIQUE, et
# `osrm(600.0)` fait durer dix minutes n'importe quel trajet. Le repositionnement
# entre deux courses vaut donc dix minutes, la marge cinq : une course en libère
# une autre quinze minutes après sa fin. Les instants des montages ci-dessous
# sont calculés sur cette arithmétique-là.
DEPLACEMENT_TELEPHONE = "+33600000001"


async def relire(fabrique: async_sessionmaker[AsyncSession], course_id: int) -> Course:
    async with fabrique() as session:
        course = await session.get(Course, course_id)
        assert course is not None, f"course {course_id} disparue"
        return course


async def deplacer_vers(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    heure: datetime,
    **kw: Any,
) -> Deplacement:
    parametres: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        # Le propriétaire par défaut est celui de `poser_course` dans ces
        # montages ; un test qui éprouve la garde de propriété passe le sien.
        "telephone": DEPLACEMENT_TELEPHONE,
    }
    parametres.update(kw)
    return await deplacer(fabrique, course_id, heure, **parametres)


@respx.mock
async def test_un_decalage_compatible_passe(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le premier bras du critère : la course change d'heure, et rien d'autre.

    Karim a une autre course à 15 h qu'il faut continuer de pouvoir assurer :
    déplacée à 14 h, celle du client finit à 14 h 10, et Karim est sur place à
    14 h 25 — trente-cinq minutes d'avance. Le décalage passe.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await poser_course(sessions_independantes, "+33600000002", karim, a(15))

    deplacement = await deplacer_vers(sessions_independantes, course_id, a(14))

    assert isinstance(deplacement, Deplacement)
    assert deplacement.course_id == course_id
    assert deplacement.ancien_debut == a(10)
    assert deplacement.debut == a(14)
    assert deplacement.fin == a(14, 10)
    assert deplacement.duree == timedelta(minutes=10)
    assert deplacement.chauffeur_id == karim
    assert deplacement.chauffeur_nom == "Karim"

    course = await relire(sessions_independantes, course_id)
    assert course.debut == a(14)
    # Ce que déplacer ne touche pas : le trajet, sa durée, le chauffeur, le statut.
    assert course.duree_trajet_s == 600
    assert course.chauffeur_id == karim
    assert course.statut is StatutCourse.PREVUE
    assert course.destination == "Place de la Nation 75012 Paris"


@respx.mock
async def test_un_decalage_qui_mord_sur_la_suivante_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le second bras du critère, et la phrase que l'agent lira au client.

    Karim prend un autre client à 15 h UTC, soit 17 heures à Paris. La course
    déplacée à 14 h 42 finirait à 14 h 52 ; dix minutes de repositionnement et
    cinq de marge le rendent disponible à 15 h 07 — sept minutes trop tard.

    Les trois éléments que la story exige sont vérifiés dans le message lui-même,
    et non seulement sur les attributs : c'est le message qui est lu à voix haute.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    suivante = await poser_course(sessions_independantes, "+33600000002", karim, a(15))

    with pytest.raises(ConflitCreneauError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(14, 42))

    message = str(refus.value)
    assert "Karim" in message, message
    # 15 h UTC dite à l'heure de la compagnie : la conversion se fait à la
    # frontière, et c'est cette frontière-là que le client entend.
    assert "17 heures" in message, message
    assert "7 minutes" in message, message
    assert refus.value.course_id == suivante
    assert refus.value.manque == timedelta(minutes=7)

    # Rien n'a bougé : le refus est honnête.
    course = await relire(sessions_independantes, course_id)
    assert course.debut == a(10)


@respx.mock
async def test_la_course_deplacee_ne_se_declare_pas_en_conflit_avec_elle_meme(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Sans `course_ignoree`, tout petit décalage serait refusé.

    Une course d'une heure décalée de dix minutes recouvre son ancienne place :
    la règle y verrait un chevauchement et répondrait « Karim conduit déjà un
    client de 16 heures à 17 heures » — c'est-à-dire cette course-ci. Le refus
    serait incompréhensible pour le client, qui parle justement de celle-là.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14), duree_min=60
    )

    deplacement = await deplacer_vers(sessions_independantes, course_id, a(14, 10))

    assert deplacement.debut == a(14, 10)
    assert deplacement.ancien_debut == a(14)
    course = await relire(sessions_independantes, course_id)
    assert course.debut == a(14, 10)


@respx.mock
async def test_une_course_deja_posee_ailleurs_bloque_toujours(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bord de `course_ignoree` : elle n'aveugle que la course déplacée.

    Sans ce test, ignorer *toutes* les courses passerait au vert. Sonia n'entre
    pas en jeu : le déplacement ne change pas de chauffeur.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await poser_course(sessions_independantes, "+33600000002", karim, a(14))

    with pytest.raises(ConflitCreneauError):
        await deplacer_vers(sessions_independantes, course_id, a(14, 5))

    assert (await relire(sessions_independantes, course_id)).debut == a(10)


@respx.mock
async def test_deplacer_une_course_inconnue_se_dit_au_client(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'identifiant vient de l'extérieur : un refus rédigé, pas une `ValueError`."""
    osrm(600.0)
    await poser_la_flotte(sessions_independantes)

    with pytest.raises(CourseIntrouvableError) as refus:
        await deplacer_vers(sessions_independantes, 9999, a(14))

    assert str(refus.value) == MESSAGE_COURSE_INTROUVABLE


@respx.mock
@pytest.mark.parametrize(
    ("statut", "message"),
    [
        (StatutCourse.ANNULEE, MESSAGE_COURSE_ANNULEE),
        (StatutCourse.TERMINEE, MESSAGE_COURSE_TERMINEE_DEPLACEMENT),
    ],
)
async def test_une_course_qui_n_est_plus_prevue_ne_se_deplace_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
    statut: StatutCourse,
    message: str,
) -> None:
    """Le statut tranche seul, et chacun a son motif.

    Posées dans le futur exprès : si seule l'heure était contrôlée, ces deux
    courses-là passeraient. Une annulée a rendu son créneau — il n'y a plus rien
    à décaler, il faut réserver ; une terminée est derrière.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        a(14),
        statut=statut,
    )

    with pytest.raises(CourseNonDeplacableError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(16))

    assert str(refus.value) == message
    assert (await relire(sessions_independantes, course_id)).debut == a(14)


@respx.mock
async def test_une_course_dont_l_heure_est_passee_ne_se_deplace_plus(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Rien ne fait encore basculer une course en `TERMINEE` : l'heure tranche.

    Sans ce contrôle-ci, une course d'hier restée `PREVUE` se serait déplacée.
    Même frontière que `retrouver_courses`, qui ne la rend déjà plus.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT - timedelta(minutes=30),
    )

    with pytest.raises(CourseNonDeplacableError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(14))

    assert str(refus.value) == MESSAGE_COURSE_TERMINEE_DEPLACEMENT


@respx.mock
async def test_une_course_en_cours_se_deplace_encore(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bout : partie mais pas finie, elle se décale.

    C'est le client qui rappelle parce qu'il est en retard. `retrouver_courses`
    la lui rend encore ; ce que la recherche rend, le déplacement doit l'accepter.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT - timedelta(minutes=5),
        duree_min=20,
    )

    deplacement = await deplacer_vers(
        sessions_independantes, course_id, MAINTENANT + timedelta(minutes=30)
    )

    assert deplacement.debut == MAINTENANT + timedelta(minutes=30)
    assert deplacement.ancien_debut == MAINTENANT - timedelta(minutes=5)


@respx.mock
@pytest.mark.parametrize(
    ("intitule", "decalage", "attendue"),
    [
        ("hier", timedelta(days=-1), HeurePasseeError),
        (
            "juste au-delà du retard toléré",
            -RETARD_TOLERE - timedelta(seconds=1),
            HeurePasseeError,
        ),
        ("au-delà de l'horizon", timedelta(days=7, seconds=1), HorizonDepasseError),
    ],
)
async def test_deplacer_rejoue_les_bornes_de_reserver(
    sessions_independantes: async_sessionmaker[AsyncSession],
    intitule: str,
    decalage: timedelta,
    attendue: type[Exception],
) -> None:
    """Déplacer, c'est réécrire un créneau : les mêmes trois bornes s'appliquent.

    Sans elles, l'agent aurait pu décaler une course à hier ou à J+30 — ce que
    `reserver` refuse déjà, et qui n'a pas plus de sens ici.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    with pytest.raises(attendue):
        await deplacer_vers(sessions_independantes, course_id, MAINTENANT + decalage)

    assert (await relire(sessions_independantes, course_id)).debut == a(14)


@respx.mock
async def test_un_deplacement_vers_un_creneau_deja_fini_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le départ tient dans le retard toléré, la fin non : c'est la fin qui tranche.

    Course de deux minutes reculée de quatre : elle partirait dans les cinq
    minutes tolérées, mais serait déjà terminée quand le client l'entend
    confirmer. Sans ce test, remplacer `<=` par `<` ne casserait rien.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        a(14),
        duree_min=2,
    )
    cible = MAINTENANT - timedelta(minutes=4)
    assert cible > MAINTENANT - RETARD_TOLERE, (
        "le départ doit tenir dans le retard toléré, sinon c'est l'autre borne "
        "qui refuse et ce test ne prouve rien"
    )

    with pytest.raises(HeurePasseeError):
        await deplacer_vers(sessions_independantes, course_id, cible)

    assert (await relire(sessions_independantes, course_id)).debut == a(14)


@respx.mock
async def test_un_chauffeur_retire_du_service_ne_prend_pas_le_nouveau_creneau(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le déplacement ne change pas de chauffeur : le sien parti, c'est un refus."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, karim)
        assert chauffeur is not None
        chauffeur.actif = False
        await session.commit()

    with pytest.raises(ChauffeurIndisponibleError):
        await deplacer_vers(sessions_independantes, course_id, a(14))

    assert (await relire(sessions_independantes, course_id)).debut == a(10)


@pytest.mark.parametrize("champ", ["nouvelle_heure", "instant_reference"])
async def test_un_instant_naif_est_refuse_par_deplacer(
    sessions_independantes: async_sessionmaker[AsyncSession], champ: str
) -> None:
    """`astimezone` sur un naïf suppose l'heure locale : deux heures d'écart."""
    naif = datetime(2026, 6, 3, 14, 0)
    heure = naif if champ == "nouvelle_heure" else a(14)
    reference = naif if champ == "instant_reference" else MAINTENANT

    with pytest.raises(FauteAppelantError, match="naïf"):
        await deplacer(
            sessions_independantes,
            1,
            heure,
            telephone=DEPLACEMENT_TELEPHONE,
            settings=reglages(),
            instant_reference=reference,
        )


@respx.mock
async def test_deux_deplacements_en_parallele_vers_le_meme_creneau(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La séquence en deux passes, éprouvée réellement : une réussite, un refus.

    Base sur fichier et sessions indépendantes — obligatoire. La fixture
    `session` partage une connexion, donc une transaction : ce test y passerait
    au vert sur un code qui déplace les deux courses en production.

    Même barrière que pour `reserver`, et posée au même endroit : à l'ouverture
    de la seconde session de chaque tâche, et non autour de
    `transaction_ecriture` — une mutation qui emporterait cette dernière
    emporterait la barrière avec elle, et le test redeviendrait séquentiel.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    premiere = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(9)
    )
    seconde = await poser_course(sessions_independantes, "+33600000002", karim, a(20))

    barriere = asyncio.Barrier(2)
    rangs: dict[Any, int] = {}

    def fabrique_synchronisee() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 2:
            return session

        @asynccontextmanager
        async def au_signal() -> AsyncIterator[AsyncSession]:
            await barriere.wait()
            async with session as ouverte:
                yield ouverte

        return au_signal()

    # Chaque tâche présente le numéro propriétaire de sa course : deux clients
    # distincts visent le même créneau. Les faire déplacer par le même numéro
    # ferait refuser la seconde en passe 1 (garde 4.0), et la barrière à deux
    # participants ne serait jamais franchie — le test expirerait au lieu de
    # mesurer la concurrence.
    async def tenter(course_id: int, telephone: str) -> Any:
        return await deplacer(
            fabrique_synchronisee,
            course_id,
            a(14),
            telephone=telephone,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    async with asyncio.timeout(15):
        issues = await asyncio.gather(
            tenter(premiere, DEPLACEMENT_TELEPHONE),
            tenter(seconde, "+33600000002"),
            return_exceptions=True,
        )

    reussites = [i for i in issues if isinstance(i, Deplacement)]
    refus = [i for i in issues if isinstance(i, Exception)]
    assert len(reussites) == 1, f"attendu un seul déplacement, obtenu {issues}"
    assert len(refus) == 1
    # Et pas n'importe quel refus : celui que la règle nomme. `CreneauPrisError`
    # dirait que la vérification sous verrou n'a pas eu lieu et que seul l'index
    # a rattrapé ; une `OperationalError` dirait que le verrou était différé.
    assert isinstance(refus[0], ConflitCreneauError), f"refus inattendu : {refus[0]!r}"

    # La preuve qui compte : une seule course à 14 h, l'autre à sa place d'origine.
    debuts = {
        (await relire(sessions_independantes, premiere)).debut,
        (await relire(sessions_independantes, seconde)).debut,
    }
    assert a(14) in debuts
    assert debuts in ({a(14), a(9)}, {a(14), a(20)}), debuts
    # La propriété structurelle : deux sessions par tâche, donc deux passes.
    # Fusionner vérification et écriture laisserait `rangs` à 1, la barrière ne
    # serait jamais franchie, et les tâches se sérialiseraient — tout ce qui
    # précède tiendrait alors sur un code qui viole le contrat.
    assert sorted(rangs.values()) == [2, 2], f"passes ouvertes : {rangs.values()}"


@respx.mock
async def test_l_index_unique_rattrape_aussi_un_deplacement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le filet de dernier recours, éprouvé en aveuglant la règle.

    Tant que `verifier_creneau` fonctionne, l'index n'est jamais atteint sur ce
    chemin : le neutraliser est la seule façon de vérifier que le déplacement le
    traduit en refus dicible plutôt qu'en `IntegrityError`.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await poser_course(sessions_independantes, "+33600000002", karim, a(14))

    async def aveugle(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("taxi.operations.verifier_creneau", aveugle)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(CreneauPrisError) as refus,
    ):
        await deplacer_vers(sessions_independantes, course_id, a(14))

    assert str(refus.value) == MESSAGE_CRENEAU_PRIS
    assert "Collision rattrapée par l'index unique" in caplog.text
    assert (await relire(sessions_independantes, course_id)).debut == a(10)


@respx.mock
async def test_un_verrou_inaccessible_se_dit_aussi_au_deplacement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`database is locked` ne doit jamais atteindre le téléphone."""
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    @asynccontextmanager
    async def verrou_inaccessible(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", verrou_inaccessible)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(TropDeDemandesError) as refus,
    ):
        await deplacer_vers(sessions_independantes, course_id, a(14))

    assert str(refus.value) == MESSAGE_TROP_DE_DEMANDES
    assert "Verrou d'écriture inaccessible" in caplog.text
    assert (await relire(sessions_independantes, course_id)).debut == a(10)


@respx.mock
async def test_une_base_mal_en_point_ne_se_dit_pas_saturee_au_deplacement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Une table absente porte la même classe d'erreur que le verrou.

    La traduire en « trop de demandes » dirait une saturation là où il y a une
    erreur de déploiement, et l'exploitant n'aurait qu'une phrase rassurante pour
    la trouver.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    @asynccontextmanager
    async def base_absente(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("SELECT", {}, Exception("no such table: course"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", base_absente)

    with pytest.raises(OperationalError, match="no such table"):
        await deplacer_vers(sessions_independantes, course_id, a(14))


@respx.mock
async def test_une_course_annulee_entre_les_deux_passes_ne_se_deplace_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La passe 2 relit la course, elle ne transporte pas celle de la passe 1.

    Le pont Google du lot 6 et `annuler` écrivent tous deux sur cette ligne
    pendant que le client hésite au téléphone. Un objet ORM détaché dirait l'état
    d'avant, et le déplacement écraserait une annulation.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    rangs: dict[Any, int] = {}

    def fabrique_avec_annulation() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 2:
            return session

        @asynccontextmanager
        async def apres_annulation() -> AsyncIterator[AsyncSession]:
            async with sessions_independantes() as intruse:
                course = await intruse.get(Course, course_id)
                assert course is not None
                course.statut = StatutCourse.ANNULEE
                await intruse.commit()
            async with session as ouverte:
                yield ouverte

        return apres_annulation()

    with pytest.raises(CourseNonDeplacableError) as refus:
        await deplacer(
            fabrique_avec_annulation,
            course_id,
            a(14),
            telephone=DEPLACEMENT_TELEPHONE,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_COURSE_ANNULEE
    course = await relire(sessions_independantes, course_id)
    assert course.debut == a(10)
    assert course.statut is StatutCourse.ANNULEE


def test_la_fin_d_un_deplacement_porte_sur_le_nouveau_creneau() -> None:
    """Deux instants de début, un seul compte : `fin` se lit sur `debut`."""
    deplacement = Deplacement(
        course_id=1,
        ancien_debut=a(10),
        debut=a(14),
        duree=timedelta(minutes=25),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
    assert deplacement.fin == a(14, 25)


@respx.mock
async def test_une_duree_raccourcie_entre_les_passes_fait_refuser_le_creneau(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Les bornes se rejouent sous le verrou, et ce n'est pas de la redondance.

    La passe 2 relit la course : sa durée peut avoir changé — c'est ce que fera
    le pont Google du lot 6 quand le chauffeur corrigera un événement. La fin du
    créneau change avec elle, et un créneau que la passe 1 voyait encore devant
    nous peut être entièrement derrière au moment d'écrire.

    Ici, une course de dix minutes reculée de quatre finit six minutes après
    l'instant présent : la passe 1 l'accepte. Ramenée à deux minutes pendant
    l'attente, elle finit deux minutes avant, et la passe 2 doit refuser plutôt
    que d'écrire une course achevée avant d'être confirmée.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT + timedelta(hours=3),
        duree_min=10,
    )
    cible = MAINTENANT - timedelta(minutes=4)
    # Vérifié avant l'acte, et non après : si le montage est faux, c'est lui que
    # le rapport doit désigner, pas l'absence du refus qu'il ne provoquait pas.
    assert cible + timedelta(minutes=10) > MAINTENANT, "la passe 1 doit accepter"
    assert cible + timedelta(minutes=2) <= MAINTENANT, "la passe 2 doit refuser"
    assert cible > MAINTENANT - RETARD_TOLERE, (
        "le départ doit tenir dans le retard toléré, sinon c'est l'autre borne "
        "qui refuse dès la passe 1 et ce test ne prouve rien"
    )
    rangs: dict[Any, int] = {}

    def fabrique_avec_raccourcissement() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 2:
            return session

        @asynccontextmanager
        async def apres_raccourcissement() -> AsyncIterator[AsyncSession]:
            async with sessions_independantes() as intruse:
                course = await intruse.get(Course, course_id)
                assert course is not None
                course.duree_trajet_s = 120
                await intruse.commit()
            async with session as ouverte:
                yield ouverte

        return apres_raccourcissement()

    with pytest.raises(HeurePasseeError):
        await deplacer(
            fabrique_avec_raccourcissement,
            course_id,
            cible,
            telephone=DEPLACEMENT_TELEPHONE,
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    course = await relire(sessions_independantes, course_id)
    assert course.debut == MAINTENANT + timedelta(hours=3)


@respx.mock
async def test_une_heure_impossible_est_refusee_sans_prendre_le_verrou(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ce que la passe 1 apporte, et que le résultat seul ne montre pas.

    Les bornes sont contrôlées dans les deux passes. La seconde est celle qui
    tranche — `test_une_duree_raccourcie_entre_les_passes_fait_refuser_le_creneau`
    l'établit —, et la retirer changerait une réponse. La première ne change
    aucune réponse : elle évite de prendre le verrou d'écriture pour un refus
    qu'on savait déjà rendre, pendant qu'un autre appel attend son tour.

    C'est là-dessus que ce test porte, faute de quoi la garde de la passe 1
    survivrait à sa propre suppression : `transaction_ecriture` est remplacée par
    une sentinelle, et c'est le refus métier qui doit sortir, pas elle.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    @asynccontextmanager
    async def verrou_interdit(_session: AsyncSession) -> AsyncIterator[None]:
        raise AssertionError("le verrou a été pris pour un refus déjà acquis")
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", verrou_interdit)

    with pytest.raises(HeurePasseeError):
        await deplacer_vers(
            sessions_independantes, course_id, MAINTENANT - timedelta(days=1)
        )


@respx.mock
async def test_un_decalage_qui_mord_sur_la_precedente_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre branche de la règle, que la story ne cite pas mais qui existe.

    Le client n'appelle pas seulement pour retarder sa course : il l'avance
    aussi, et elle vient alors buter sur celle d'avant. Karim finit sa course de
    13 h à 13 h 10 ; dix minutes de route et cinq de marge le mettent sur place à
    13 h 25. Avancer la course à 13 h 20 lui prend cinq minutes qu'il n'a pas.

    Sans ce test, seule la branche « course suivante » était exercée sur le
    chemin de `deplacer`, et le message de l'autre n'avait jamais été lu.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    precedente = await poser_course(
        sessions_independantes, "+33600000002", karim, a(13)
    )
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(18)
    )

    with pytest.raises(ConflitCreneauError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(13, 20))

    message = str(refus.value)
    assert "Karim" in message, message
    # 13 h 10 UTC et 13 h 25 UTC, dites à l'heure de la compagnie.
    assert "15 h 10" in message, message
    assert "15 h 25" in message, message
    assert "5 minutes" in message, message
    assert refus.value.course_id == precedente
    assert refus.value.manque == timedelta(minutes=5)

    assert (await relire(sessions_independantes, course_id)).debut == a(18)


@respx.mock
async def test_deplacer_vers_l_heure_qu_elle_a_deja_est_accepte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le client répète l'heure qu'il a déjà : c'est un accord, pas un conflit.

    Le cas se produira — l'agent vocal reformule, le client confirme en donnant
    l'heure de sa course. Répondre « Karim conduit déjà un client » serait le
    refus le plus absurde du système, la course en cause étant la sienne.
    C'est `course_ignoree` qui l'évite ; l'index unique, lui, ne se déclenche pas,
    la ligne n'étant pas réécrite.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    deplacement = await deplacer_vers(sessions_independantes, course_id, a(14))

    assert deplacement.debut == a(14)
    assert deplacement.ancien_debut == a(14)
    assert (await relire(sessions_independantes, course_id)).debut == a(14)


# --- Story 2.5 : annuler ------------------------------------------------------

# `@respx.mock` sans `osrm(...)` n'est pas un oubli : c'est l'assertion. `annuler`
# ne parle à personne — pas de créneau à juger tenable, seulement un statut à
# faire basculer —, et c'est ce qui l'autorise à tenir dans une seule transaction
# verrouillée. Déclarer une route ferait répondre poliment un `annuler` qui se
# mettrait à appeler OSRM, et le jour où ça arrive le bloc verrouillé devient
# lent : on retombe sur le `database is locked` que tout le projet évite. Sans
# route, respx fait échouer toute requête sortante, et la régression se voit.
#
# Les seuls tests de cette section qui en déclarent une sont ceux qui passent
# aussi par `reserver`, `chercher_disponibilite` ou `deplacer`.


async def poser_karim_seul(fabrique: async_sessionmaker[AsyncSession]) -> int:
    """Un seul chauffeur actif, ce qu'exige le critère de la story.

    Avec la flotte de trois, une recherche sur un créneau pris par Karim est
    servie par Sonia : la disponibilité ne bouge pas, et l'annulation n'aurait
    rien à démontrer. Seul, Karim rend l'observation concluante — le créneau est
    indisponible avant, disponible après, et rien d'autre n'a changé.
    """
    async with fabrique() as session:
        chauffeur = Chauffeur(nom="Karim")
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


@respx.mock
async def test_annuler_libere_le_creneau_pour_la_recherche_suivante(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le critère de la story, constaté par où il demande à l'être.

    Pas sur le statut en base — ce serait relire ce qu'on vient d'écrire —, mais
    par une recherche de disponibilité qui repropose l'horaire. C'est la seule
    observation qui prouve que la règle de conflit a bien cessé de compter cette
    course, et non qu'une colonne a changé de valeur.

    Avant l'annulation, la recherche à 14 h repousse à 14 h 30 : la course de
    14 h à 14 h 10 occupe Karim, et il lui faut dix minutes de repositionnement
    plus cinq de marge. Après, elle rend 14 h.
    """
    osrm(600.0)
    karim = await poser_karim_seul(sessions_independantes)
    reservation = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    async with sessions_independantes() as session:
        occupe = await chercher_disponibilite(
            session,
            NATION,
            REPUBLIQUE,
            a(14),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )
    # Le montage doit bien rendre le créneau indisponible, sinon l'assertion
    # d'après est vraie avant même qu'on ait annulé quoi que ce soit.
    assert occupe.propositions, occupe.motif
    assert occupe.propositions[0].debut == a(14, 30), (
        "le créneau demandé devait être pris avant l'annulation"
    )

    annulation = await annuler(
        sessions_independantes,
        reservation.course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert isinstance(annulation, Annulation)
    assert annulation.deja_annulee is False
    async with sessions_independantes() as session:
        libre = await chercher_disponibilite(
            session,
            NATION,
            REPUBLIQUE,
            a(14),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )
    assert libre.propositions[0].debut == a(14), (
        "le créneau annulé devait redevenir disponible immédiatement"
    )
    assert libre.propositions[0].chauffeur_id == karim


@respx.mock
async def test_l_annulation_decrit_la_course_retiree(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Ce que l'agent redit au client pour qu'il sache laquelle a disparu."""
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14), duree_min=25
    )

    annulation = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert annulation.course_id == course_id
    assert annulation.debut == a(14)
    assert annulation.duree == timedelta(minutes=25)
    assert annulation.fin == a(14, 25)
    assert annulation.chauffeur_id == karim
    assert annulation.chauffeur_nom == "Karim"
    course = await relire(sessions_independantes, course_id)
    assert course.statut is StatutCourse.ANNULEE
    # Annuler ne déplace ni n'efface : le créneau reste lisible dans l'historique.
    assert course.debut == a(14)
    assert course.duree_trajet_s == 25 * 60


@respx.mock
async def test_annuler_deux_fois_reussit_deux_fois(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La ligne a coupé, le client rappelle et redemande la même chose.

    Répondre par une erreur ferait traiter à l'agent un faux échec là où le monde
    est déjà dans l'état voulu. Les deux appels rendent le même créneau ;
    `deja_annulee` est ce qui distingue les deux phrases à prononcer.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    premiere = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )
    seconde = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert premiere.deja_annulee is False
    assert seconde.deja_annulee is True
    # Le reste doit être identique : c'est bien la même course qu'on décrit.
    assert seconde.course_id == premiere.course_id
    assert seconde.debut == premiere.debut
    assert seconde.duree == premiere.duree
    assert seconde.chauffeur_nom == premiere.chauffeur_nom


@respx.mock
async def test_une_course_annulee_d_hier_se_confirme_encore(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'ordre des gardes, et il n'est pas indifférent.

    Le client rappelle le lendemain au sujet d'une course qu'il avait annulée.
    Contrôler l'heure avant le statut lui répondrait « cette course est déjà
    terminée » — faux d'un trajet qui n'a jamais eu lieu. Une course annulée le
    reste, quelle que soit l'heure qu'il est.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT - timedelta(days=1),
        statut=StatutCourse.ANNULEE,
    )

    annulation = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert annulation.deja_annulee is True


@respx.mock
@pytest.mark.parametrize(
    ("intitule", "debut", "statut"),
    [
        ("passée à l'heure", MAINTENANT - timedelta(minutes=30), StatutCourse.PREVUE),
        ("marquée terminée", a(14), StatutCourse.TERMINEE),
    ],
)
async def test_une_course_terminee_ne_s_annule_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
    intitule: str,
    debut: datetime,
    statut: StatutCourse,
) -> None:
    """L'annuler ne rendrait aucun créneau : le trajet a eu lieu.

    Les deux cas sont posés séparément parce qu'ils contrôlent deux choses : rien
    ne fait encore basculer une course en `TERMINEE`, donc l'heure doit trancher
    seule ; et une course marquée terminée dans le futur ne doit pas passer
    pour autant.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, debut, statut=statut
    )

    with pytest.raises(CourseNonAnnulableError) as refus:
        await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_COURSE_TERMINEE_ANNULATION
    assert (await relire(sessions_independantes, course_id)).statut is statut


@respx.mock
async def test_une_course_en_cours_s_annule_encore(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bout de la frontière : le taxi n'est pas encore arrivé.

    Même lecture de « à venir » que `retrouver_courses` et `deplacer` : partie
    mais pas finie, elle s'annule.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT - timedelta(minutes=5),
        duree_min=20,
    )

    annulation = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert annulation.deja_annulee is False
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.ANNULEE


@respx.mock
async def test_annuler_une_course_inconnue_se_dit_au_client(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'identifiant vient de l'extérieur : un refus rédigé, pas une `ValueError`."""
    await poser_la_flotte(sessions_independantes)

    with pytest.raises(CourseIntrouvableError) as refus:
        await annuler(
            sessions_independantes,
            9999,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_COURSE_INTROUVABLE


@respx.mock
async def test_un_instant_de_reference_naif_est_refuse_par_annuler(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`astimezone` sur un naïf suppose l'heure locale : deux heures d'écart."""
    with pytest.raises(FauteAppelantError, match="naïf"):
        await annuler(
            sessions_independantes,
            1,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=datetime(2026, 6, 2, 12, 0),
        )


@respx.mock
async def test_annuler_ne_depend_pas_de_la_disponibilite_du_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Karim a quitté le service ; ses clients doivent pouvoir annuler.

    `reserver` et `deplacer` refusent tous deux un chauffeur inactif, et pour de
    bonnes raisons : ils lui confient une course. Annuler fait l'inverse — la lui
    retire —, et par symétrie mal placée on pourrait ajouter ici le même contrôle.
    Ce serait enfermer le client : sa course resterait au planning d'un chauffeur
    qui ne roule plus, et il n'aurait aucun moyen de s'en défaire.

    Rien dans `annuler` ne lit `actif` aujourd'hui. Ce test est là pour que ça se
    voie le jour où quelqu'un l'ajoute.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, karim)
        assert chauffeur is not None
        chauffeur.actif = False
        await session.commit()

    annulation = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    assert annulation.deja_annulee is False
    assert annulation.chauffeur_nom == "Karim"
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.ANNULEE


@respx.mock
async def test_une_course_annulee_ne_se_deplace_plus(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Les deux opérations s'accordent : annulée, elle sort du planning.

    `deplacer` la refuse en disant qu'il faut réserver, et non en la décalant
    dans un planning où elle ne compte plus.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    with pytest.raises(CourseNonDeplacableError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(16))

    assert str(refus.value) == MESSAGE_COURSE_ANNULEE


@respx.mock
async def test_une_course_annulee_ne_remonte_plus_pour_le_client(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'agent ne doit pas la relire au client comme une course à venir."""
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    await poser_course(sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(18))

    await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    async with sessions_independantes() as session:
        restantes = await retrouver_courses(
            session, DEPLACEMENT_TELEPHONE, instant_reference=MAINTENANT
        )

    assert [course.debut for course in restantes] == [a(18)]


class SessionQuiSAttarde:
    """Session qui s'attarde après sa première lecture, verrou en main.

    Artifice de test, et l'inverse de ce que la production s'autorise : c'est
    justement parce que `db.transaction_ecriture` interdit tout ce qui est lent
    dans son bloc qu'une fenêtre de lecture concurrente ne s'ouvre jamais d'elle
    même. Pour éprouver le verrou, il faut la forcer.

    Tout est délégué à la vraie session ; seule la première lecture est suivie
    d'une pause, pendant laquelle l'autre tâche a tout le temps d'aller lire le
    même statut — si le verrou le lui permet. « Première lecture » se compte sur
    `get` et `scalar` ensemble : voir `_apres_lecture`, qui dit pourquoi les deux
    sont nécessaires.

    `lue` est signalé **depuis l'intérieur**, entre la lecture et la pause. C'est
    ce qui rend l'observation déterministe : signaler depuis la tâche appelante,
    avant l'appel, ne dit rien de l'endroit où elle en est, et l'autre tâche peut
    prendre le verrou la première. Le test décrirait alors une situation qu'il ne
    provoque qu'une fois sur deux.

    `lue` est obligatoire : sans lui la classe n'a pas d'usage, et un paramètre
    optionnel aurait laissé une branche que rien n'exécute.
    """

    def __init__(self, vraie: AsyncSession, delai: float, lue: asyncio.Event) -> None:
        self._vraie = vraie
        self._delai = delai
        self._lue = lue
        self._premiere_lecture = True

    def __getattr__(self, nom: str) -> Any:
        return getattr(self._vraie, nom)

    async def _apres_lecture(self) -> None:
        """S'attarde une fois, après la lecture qui décide.

        `annuler` lit trois fois sous le verrou — la clé mémorisée s'il y en a
        une, la course, puis le chauffeur — et par deux chemins différents :
        `scalar` pour la course depuis la garde de propriété (4.0), `get` pour
        le chauffeur. Intercepter `get` seul laissait donc la pause glisser sur
        la lecture du chauffeur, après la décision : le test restait valide, la
        fenêtre s'ouvrant toujours sous le verrou et avant l'écriture, mais le
        commentaire qui la situait était devenu faux.

        Le compteur est commun aux deux méthodes, et c'est ce qui compte : la
        pause suit la **première** lecture, quel que soit le chemin qu'elle
        emprunte. Une clé d'idempotence ajoutée à ce test la ferait porter sur
        la relecture de clé, ce qui reste avant la lecture du statut.
        """
        if self._premiere_lecture:
            self._premiere_lecture = False
            self._lue.set()
            await asyncio.sleep(self._delai)

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        resultat = await self._vraie.get(*args, **kwargs)
        await self._apres_lecture()
        return resultat

    async def scalar(self, *args: Any, **kwargs: Any) -> Any:
        resultat = await self._vraie.scalar(*args, **kwargs)
        await self._apres_lecture()
        return resultat


@respx.mock
async def test_deux_annulations_concurrentes_ne_lisent_pas_le_meme_statut(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le verrou d'écriture est pris à l'entrée, et c'est vérifiable.

    Base sur fichier et sessions indépendantes — obligatoire. La fixture
    `session` partage une connexion, donc une transaction : les deux tâches y
    seraient sérialisées d'office et le test passerait sur un code faux.

    **Ce que la première version de ce test ne prouvait pas.** Deux appels
    lâchés en parallèle derrière une barrière rendaient bien une seule annulation
    fraîche — mais aussi quand on remplaçait `BEGIN IMMEDIATE` par une
    transaction ordinaire. Mesuré : la mutation survivait. L'ordonnanceur
    asyncio suffisait à sérialiser les deux blocs, et le test constatait sa
    politesse, pas le verrou.

    Il faut donc ouvrir la fenêtre de force. La première tâche s'attarde après
    sa lecture, verrou en main. Avec `BEGIN IMMEDIATE`, la seconde ne peut pas
    même lire : elle attend son tour, et voit une course déjà annulée. Sans lui,
    elle lit `PREVUE` pendant l'attente et répond à son tour « c'est fait à
    l'instant » — deux fois la même nouvelle, à deux appelants qui n'en
    attendaient qu'une.

    La pause est très inférieure au `busy_timeout` de cinq secondes : la seconde
    tâche attend, elle n'expire pas.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    lue = asyncio.Event()

    @asynccontextmanager
    async def session_lente() -> AsyncIterator[Any]:
        async with sessions_independantes() as ouverte:
            yield SessionQuiSAttarde(ouverte, delai=0.4, lue=lue)

    async def qui_s_attarde() -> Any:
        return await annuler(
            session_lente,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    async def qui_suit() -> Any:
        # Ne démarre qu'une fois la première dans sa transaction et sa lecture
        # faite : c'est la seconde qu'on observe, et l'ordre inverse ne dirait
        # rien. Attendre un signal posé avant l'appel ne suffirait pas — il ne
        # dit pas où en est l'autre tâche, qui peut n'avoir pas encore ouvert sa
        # session.
        await lue.wait()
        return await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    async with asyncio.timeout(15):
        issues = await asyncio.gather(
            qui_s_attarde(), qui_suit(), return_exceptions=True
        )

    annulations = [i for i in issues if isinstance(i, Annulation)]
    assert len(annulations) == 2, f"les deux appels devaient aboutir : {issues}"
    fraiches = [issue for issue in annulations if not issue.deja_annulee]
    assert len(fraiches) == 1, (
        f"une seule tâche devait changer le monde, {len(fraiches)} l'ont fait ; "
        "à deux, elles ont lu « prévue » en même temps et le verrou n'était pas "
        "exclusif"
    )
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.ANNULEE


@respx.mock
async def test_un_verrou_inaccessible_se_dit_aussi_a_l_annulation(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`database is locked` ne doit jamais atteindre le téléphone.

    Annuler ne tient rien de lent sous le verrou, mais un `reserver` concurrent,
    lui, le peut : c'est le cas étroit que sa docstring décrit. La saturation
    vient d'ailleurs et se dit quand même.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    @asynccontextmanager
    async def verrou_inaccessible(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", verrou_inaccessible)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(TropDeDemandesError) as refus,
    ):
        await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_TROP_DE_DEMANDES
    assert "Verrou d'écriture inaccessible" in caplog.text
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.PREVUE


@respx.mock
async def test_une_base_mal_en_point_ne_se_dit_pas_saturee_a_l_annulation(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Une table absente porte la même classe d'erreur que le verrou."""
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    @asynccontextmanager
    async def base_absente(_session: AsyncSession) -> AsyncIterator[None]:
        raise OperationalError("SELECT", {}, Exception("no such table: course"))
        yield  # pragma: no cover — jamais atteint, exigé par le décorateur

    monkeypatch.setattr("taxi.operations.transaction_ecriture", base_absente)

    with pytest.raises(OperationalError, match="no such table"):
        await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )


@respx.mock
async def test_une_course_finissant_a_la_seconde_presente_ne_s_annule_plus(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La borne de fin est inclusive : achevée à l'instant, elle est derrière.

    Sans ce test, remplacer `<=` par `<` ne casserait rien — et `fin == instant`
    est un cas qu'un appelant atteint exactement. Même borne que celle que
    `reserver` et `deplacer` tiennent déjà.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        karim,
        MAINTENANT - timedelta(minutes=10),
        duree_min=10,
    )
    course = await relire(sessions_independantes, course_id)
    assert course.fin == MAINTENANT, "le montage doit poser une fin à l'instant pile"

    with pytest.raises(CourseNonAnnulableError):
        await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.PREVUE


@respx.mock
async def test_le_creneau_libere_est_reellement_reservable(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Proposé ne suffit pas : il faut que la réservation aboutisse.

    `ux_course_chauffeur_debut_prevue` porte sur (chauffeur, début). S'il n'était
    pas partiel sur `prevue`, la course annulée continuerait d'occuper la place
    dans l'index : la recherche proposerait le créneau — elle ne lit que le
    statut — et `reserver` échouerait ensuite sur `CreneauPrisError`, après que
    l'agent a annoncé l'horaire au client. Le pire enchaînement possible.

    C'est le seul chemin qui éprouve la clause `sqlite_where` du modèle, et il
    passe par l'annulation.
    """
    osrm(600.0)
    karim = await poser_karim_seul(sessions_independantes)
    premiere = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )
    await annuler(
        sessions_independantes,
        premiere.course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )

    seconde = await reserver(
        sessions_independantes,
        "+33600000002",
        "Paul",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert seconde.debut == a(14)
    assert seconde.chauffeur_id == karim
    assert seconde.course_id != premiere.course_id
    # Les deux lignes coexistent, l'une annulée et l'autre prévue, au même
    # instant et sur le même chauffeur : c'est précisément ce que l'index partiel
    # autorise et que l'index plein aurait refusé.
    assert await compter(sessions_independantes, Course) == 2


def test_la_fin_d_une_annulation_est_son_debut_plus_sa_duree() -> None:
    annulation = Annulation(
        course_id=1,
        debut=a(14),
        duree=timedelta(minutes=25),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
    assert annulation.fin == a(14, 25)
    assert annulation.deja_annulee is False


# --- Story 2.6 : idempotence --------------------------------------------------

# Le rejeu n'est pas une hypothèse d'école : l'agent vocal perd le fil, la ligne
# coupe entre l'écriture et la réponse, le client répète. Ce que ces tests
# éprouvent est ce que l'agent lira au second appel.


@respx.mock
async def test_reserver_rejoue_avec_la_meme_cle_ne_cree_pas_de_doublon(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le critère de la story, sur l'opération où le rejeu fait le plus de dégâts.

    Sans clé, le second appel ne crée pas seulement une deuxième course : il se
    heurte au créneau que le premier vient d'occuper et s'entend refuser « ce
    créneau vient d'être pris » — à propos de la course du client lui-même.
    C'est ce que le test suivant établit, pour que celui-ci ne prouve pas une
    évidence.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    premier = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )
    rejeu = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )

    assert rejeu == premier, "le rejeu doit rendre la réservation d'origine"
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_sans_cle_le_rejeu_se_voit_refuser_sa_propre_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Ce que la clé évite, constaté plutôt qu'affirmé.

    Sans ce test, la story se réduirait à « deux appels rendent le même
    résultat » — vrai, mais qui ne dit pas ce qu'on a gagné. Le rejeu sans clé ne
    crée pas de doublon ici : il échoue, sur le créneau que le premier appel a
    posé. L'agent lirait au client un refus portant sur sa propre réservation.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    with pytest.raises(ConflitCreneauError):
        await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )


@respx.mock
async def test_le_rejeu_d_une_reservation_ne_paie_pas_osrm(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La clé est lue avant la passe 1, et ça s'observe.

    Reconnaître un rejeu ne doit pas coûter les appels réseau qu'on cherchait
    justement à ne pas repayer — c'est le client qui patiente au téléphone
    pendant ce temps. Sans cette lecture anticipée, le compteur monterait.
    """
    route = osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    async def poser() -> Any:
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    await poser()
    appels_apres_le_premier = route.call_count
    await poser()

    assert route.call_count == appels_apres_le_premier, (
        "le rejeu a interrogé OSRM alors que la clé était déjà connue"
    )


@respx.mock
async def test_deplacer_rejoue_rend_le_meme_ancien_debut(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le déplacement est déjà idempotent en base, et faux dans sa réponse.

    Rejoué sans clé, le second appel est accepté — la course est à l'heure
    demandée, donc le créneau tient — mais `ancien_debut` vaut alors la nouvelle
    heure, et l'agent lit « votre course de 16 heures est décalée à 16 heures ».
    L'état final est bon, la phrase est absurde. C'est cela que la clé répare, et
    c'est pour cela que l'assertion porte sur `ancien_debut` et non sur la base.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    premier = await deplacer_vers(
        sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
    )
    rejeu = await deplacer_vers(
        sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
    )

    assert premier.ancien_debut == a(10)
    assert rejeu == premier
    # Sans la clé, le rejeu passerait aussi — et mentirait sur l'ancienne heure.
    sans_cle = await deplacer_vers(sessions_independantes, course_id, a(14))
    assert sans_cle.ancien_debut == a(14), (
        "le montage doit montrer ce que la clé évite ; s'il refuse, ce test ne "
        "prouve plus rien"
    )


@respx.mock
async def test_annuler_rejoue_ne_se_dit_pas_deja_annulee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La clé distingue le rejeu de la seconde demande.

    Sans elle, le second appel rend `deja_annulee` à vrai, et l'agent répond
    « c'était déjà annulé » à un appelant qui n'a jamais reçu la première
    réponse : il en conclura que quelqu'un d'autre s'en est chargé. Avec la clé,
    c'est le même appel qui revient, donc la même réponse.

    Les deux comportements coexistent, et c'est voulu : `deja_annulee` sans clé
    décrit le client qui rappelle, avec clé il décrirait le réseau qui bafouille.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    premier = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
        cle_idempotence="appel-9",
    )
    rejeu = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
        cle_idempotence="appel-9",
    )

    assert premier.deja_annulee is False
    assert rejeu == premier
    # Sans clé, le même second appel décrit une seconde demande, pas un rejeu.
    seconde_demande = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )
    assert seconde_demande.deja_annulee is True


@respx.mock
async def test_une_cle_reemployee_pour_une_autre_operation_est_un_bug(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`ValueError`, donc jamais lue au client : c'est l'appelant qui se trompe.

    Rendre malgré tout le résultat mémorisé serait le pire des choix — l'agent
    confirmerait une réservation à quelqu'un qui demandait une annulation.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    reservation = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )

    with pytest.raises(FauteAppelantError, match="réemployée par"):
        await annuler(
            sessions_independantes,
            reservation.course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    # Rien n'a bougé : le refus a précédé toute écriture.
    assert (
        await relire(sessions_independantes, reservation.course_id)
    ).statut is StatutCourse.PREVUE


async def _rejeu_tardif(
    fabrique: async_sessionmaker[AsyncSession],
    proposition: Proposition,
    plus_tard: datetime,
) -> None:
    """Pose la course tôt, vérifie qu'un appel neuf est refusé plus tard, rejoue.

    Le refus intermédiaire n'est pas décoratif : sans lui, le rejeu réussirait
    peut-être parce qu'aucune borne n'est franchie, et le test ne prouverait rien.
    """
    premier = await reserver(
        fabrique,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition,
        settings=reglages(),
        instant_reference=a(13, 50),
        cle_idempotence="appel-42",
    )
    with pytest.raises(HeurePasseeError):
        await reserver(
            fabrique,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition,
            settings=reglages(),
            instant_reference=plus_tard,
        )

    rejeu = await reserver(
        fabrique,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition,
        settings=reglages(),
        instant_reference=plus_tard,
        cle_idempotence="appel-42",
    )

    assert rejeu == premier
    assert await compter(fabrique, Course) == 1


@respx.mock
async def test_un_rejeu_apres_le_depart_rend_encore_la_reservation(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Les bornes jugent une demande neuve, pas un fait accompli.

    La course est posée à 14 h, la ligne coupe avant la confirmation, l'agent
    rejoue à 14 h 16 — mais le départ est passé depuis plus que le retard toléré.
    Si les bornes s'appliquaient au rejeu, il s'entendrait répondre « cette heure
    est déjà passée » à propos d'une course qui existe au nom du client, soit
    exactement la réponse trompeuse que la clé existe pour supprimer.

    Ce cas-ci franchit la **première** borne. Le test suivant vise la seconde, et
    il faut deux montages distincts : la première borne court-circuite l'autre
    dès que le départ est passé de plus de cinq minutes.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    plus_tard = a(14, 16)
    assert a(14) < plus_tard - RETARD_TOLERE, "le montage doit franchir la borne 1"

    await _rejeu_tardif(sessions_independantes, proposition_a(a(14), karim), plus_tard)


@respx.mock
async def test_un_rejeu_sur_une_course_finie_rend_encore_la_reservation(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre borne, et elle n'est atteignable qu'avec une course brève.

    Pour l'évaluer, il faut passer la première : le départ doit tenir dans les
    cinq minutes tolérées, et la course être finie malgré tout. Avec les dix
    minutes de `proposition_a`, c'est impossible — les deux conditions exigent
    une durée inférieure au retard toléré. D'où cette course de deux minutes,
    rejouée quatre minutes après son départ.
    """
    osrm(120.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    brève = Proposition(
        debut=a(14),
        duree=timedelta(minutes=2),
        chauffeur_id=karim,
        chauffeur_nom="Karim",
    )
    plus_tard = a(14, 4)
    assert a(14) >= plus_tard - RETARD_TOLERE, (
        "le départ doit tenir dans le retard toléré, sinon c'est la borne 1 qui "
        "refuse et ce test double le précédent"
    )
    assert brève.fin <= plus_tard, "la course doit être finie : c'est la borne 2"

    await _rejeu_tardif(sessions_independantes, brève, plus_tard)


@respx.mock
async def test_une_cle_reemployee_avec_d_autres_arguments_est_un_bug(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Une clé vaut par demande, jamais par appel téléphonique.

    L'appelant du lot 3 dérivera naturellement la clé de l'identifiant d'appel —
    et un client qui se ravise en cours de conversation déclenche alors deux
    `reserver` de même clé et de destinations différentes. Sans contrôle, le
    second rendrait silencieusement la première réservation : aucune course vers
    la nouvelle destination, et une confirmation qui ne porte ni départ ni
    arrivée pour trahir l'écart. L'agent lirait au client un créneau exact pour
    une destination qu'il vient d'abandonner.

    Le même raisonnement que pour `operation`, et il vaut mot pour mot ici : le
    refus doit remonter à l'appelant, pas s'arranger en silence.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )

    with pytest.raises(FauteAppelantError, match="idempotence"):
        await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            # Le client s'est ravisé : même appel, autre destination. L'heure ne
            # change PAS — sinon `debut` discriminerait à la place de la
            # destination, et retirer celle-ci de l'empreinte passerait au vert.
            GARE_DE_LYON_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    assert await compter(sessions_independantes, Course) == 1


@respx.mock
@pytest.mark.parametrize(
    "champ", ["telephone", "prenom", "depart", "destination", "debut", "chauffeur"]
)
async def test_chaque_argument_de_reserver_entre_dans_l_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession], champ: str
) -> None:
    """Un seul champ change à la fois, sinon le test ne dit pas lequel compte.

    Mesuré : avec un test qui changeait la destination **et** le créneau, retirer
    la destination de l'empreinte ne cassait rien — l'autre champ discriminait à
    sa place. Le contrôle paraissait couvert et ne l'était pas.

    Chaque cas ci-dessous laisse tout identique sauf un argument, et vérifie que
    la clé est refusée. Il faut donc que chaque champ entre dans l'empreinte pour
    que la paramétrisation entière passe.
    """
    osrm(600.0)
    karim, sonia = (await poser_la_flotte(sessions_independantes))[:2]
    origine: dict[str, Any] = {
        "telephone": DEPLACEMENT_TELEPHONE,
        "prenom": "Léa",
        "depart": FAUBOURG_DIT,
        "destination": REPUBLIQUE_DITE,
        "debut": a(14),
        "chauffeur": (karim, "Karim"),
    }
    # Les deux formulations désignent la même adresse pour la BAN — le double la
    # reconnaît sur « faubourg » et « republique » —, et elles n'en restent pas
    # moins deux demandes distinctes. C'est ce montage qui éprouve I1 : ce qui
    # entre dans l'empreinte est ce que le client a dicté, jamais ce que la BAN en
    # a dérivé. Si l'empreinte portait le libellé résolu, ces deux appels
    # deviendraient un rejeu et le test tomberait.
    autre: dict[str, Any] = {
        "telephone": "+33600000002",
        "prenom": "Paul",
        "depart": "12 faubourg saint antoine, paris 12e",
        "destination": "republique, place, paris",
        "debut": a(16),
        "chauffeur": (sonia, "Sonia"),
    }
    for cle, attendue in (("depart", FAUBOURG), ("destination", REPUBLIQUE_ADRESSE)):
        for source in (origine, autre):
            resolue = await rechercher_adresse(source[cle], settings=reglages())
            assert resolue == attendue, (
                "les deux formulations doivent résoudre vers la même adresse, "
                "sinon c'est la résolution qui discrimine et non le libellé dicté"
            )

    async def poser(arguments: dict[str, Any]) -> Reservation:
        identifiant, nom = arguments["chauffeur"]
        return await reserver(
            sessions_independantes,
            arguments["telephone"],
            arguments["prenom"],
            arguments["depart"],
            arguments["destination"],
            proposition_a(arguments["debut"], identifiant, nom),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    await poser(origine)
    modifie = {**origine, champ: autre[champ]}
    assert modifie != origine, "le montage doit bien changer quelque chose"

    with pytest.raises(FauteAppelantError, match="idempotence"):
        await poser(modifie)


@respx.mock
async def test_l_heure_visee_par_deplacer_entre_dans_l_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Rejouer « décale à 15 h » puis demander 16 h n'est pas le même rejeu.

    Sans `nouvelle_heure` dans l'empreinte, le second appel rendrait le
    déplacement vers 15 h : l'agent confirmerait 15 h à un client qui vient de
    demander 16 h, et la course ne bougerait pas. Mesuré — la mutation survivait
    à toute la suite.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await deplacer_vers(
        sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
    )

    with pytest.raises(FauteAppelantError, match="idempotence"):
        await deplacer_vers(
            sessions_independantes, course_id, a(16), cle_idempotence="appel-7"
        )

    assert (await relire(sessions_independantes, course_id)).debut == a(14)


@respx.mock
async def test_la_course_visee_par_annuler_entre_dans_l_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La même clé sur deux courses différentes n'est pas un rejeu.

    Sans `course_id` dans l'empreinte, le second appel rendrait l'annulation de
    la première course — et la seconde resterait au planning pendant que l'agent
    confirme au client qu'elle est annulée. Mesuré : la mutation survivait.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    premiere = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    seconde = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(18)
    )
    await annuler(
        sessions_independantes,
        premiere,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
        cle_idempotence="appel-9",
    )

    with pytest.raises(FauteAppelantError, match="idempotence"):
        await annuler(
            sessions_independantes,
            seconde,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
            cle_idempotence="appel-9",
        )

    assert (await relire(sessions_independantes, seconde)).statut is StatutCourse.PREVUE


@respx.mock
@pytest.mark.parametrize(
    ("champ", "valeur"),
    [
        ("score", 0.9806390909090907),
        # Le doute et son motif voyagent ensemble depuis la story 7.2 :
        # `Adresse` refuse le couple incohérent, et c'est voulu — un doute sans
        # motif ne dit pas à l'agent quelle question poser. Le motif est
        # celui que le double produit : il rend `municipality` sur une
        # adresse douteuse, d'où `commune_seule` et pas un autre.
        ("doute", (True, adresses.COMMUNE_SEULE)),
        ("code_postal", "75011"),
        ("ville", "PARIS"),
        ("latitude", REPUBLIQUE.latitude + 0.00002),
        ("longitude", REPUBLIQUE.longitude + 0.00002),
        # Le libellé, depuis le lot 3. Il était le seul champ que ce test devait
        # épargner tant que l'empreinte portait ce que la BAN rendait ; c'est
        # maintenant le libellé **dicté** qui identifie la demande, donc une
        # révision du référentiel — « Rue » devenu « rue », un arrondissement
        # ajouté — ne fait plus une autre course.
        ("libelle", "Place de la République, 75003 Paris"),
    ],
)
async def test_le_jugement_de_la_ban_n_entre_pas_dans_l_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession],
    champ: str,
    valeur: object,
) -> None:
    """La BAN peut réviser son avis sans que la demande change d'un mot.

    Constaté en conditions réelles : le score n'est pas « 0,98 » mais
    `0.9806390909090908`, un flottant à seize décimales que rien n'oblige à
    rester le même d'une version du service public à l'autre. `code_postal` et
    `ville` sont dérivés de la même résolution.

    Les coordonnées sont là pour la même raison : deux centièmes de milliseconde
    d'arc, soit quelques mètres, c'est l'ordre de grandeur d'un géocodage affiné.
    La course n'en est pas une autre.

    Si ces valeurs entraient dans l'empreinte, un rejeu suivant une simple
    re-résolution se verrait refuser — avec un message accusant l'appelant
    d'avoir réemployé sa clé, alors qu'il redemande exactement la même course.
    Ce qui compte, et que ce test n'atteint pas, est le libellé **dicté** :
    `test_chaque_argument_de_reserver_entre_dans_l_empreinte` l'éprouve, sur deux
    formulations que la BAN résout vers la même adresse.

    La révision est posée **dans le double de la BAN**, entre les deux appels, et
    non passée en argument : depuis le lot 3, `reserver` résout lui-même, et un
    appelant ne peut plus lui tendre une adresse. C'est la situation réelle — le
    référentiel a bougé entre l'appel et le rappel du client.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    async def poser() -> Reservation:
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    premier = await poser()
    revision: dict[str, Any] = (
        {"douteuse": valeur[0], "motif_du_doute": valeur[1]}
        if champ == "doute"
        else {champ: valeur}
    )
    revisee = replace(REPUBLIQUE_ADRESSE, **revision)
    assert revisee != REPUBLIQUE_ADRESSE, "le montage doit bien réviser quelque chose"
    ban(republique=revisee)
    assert await rechercher_adresse(REPUBLIQUE_DITE, settings=reglages()) == revisee, (
        "le double doit réellement rendre l'adresse révisée"
    )

    rejeu = await poser()

    assert rejeu == premier, "une révision de la BAN ne fait pas une autre demande"
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_la_meme_demande_dans_un_autre_fuseau_reste_un_rejeu(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'empreinte porte sur l'instant, pas sur son écriture.

    14 h UTC et 16 h à Paris sont le même instant. Sans la remise en UTC dans
    `_empreinte`, deux écritures du même horaire donneraient deux empreintes, et
    un rejeu parfaitement légitime serait refusé comme un réemploi — le contraire
    de ce que la story demande.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    paris = ZoneInfo("Europe/Paris")

    premier = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )
    rejeu = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14).astimezone(paris), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-42",
    )

    assert rejeu == premier
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_deux_cles_distinctes_posent_deux_courses(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bord : la clé ne doit pas confondre deux demandes différentes.

    Sans ce test, mémoriser le premier résultat quelle que soit la clé passerait
    au vert — et le client qui commande deux taxis n'en obtiendrait qu'un.
    """
    osrm(600.0)
    karim, sonia = (await poser_la_flotte(sessions_independantes))[:2]

    premier = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-1",
    )
    second = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), sonia, "Sonia"),
        settings=reglages(),
        instant_reference=MAINTENANT,
        cle_idempotence="appel-2",
    )

    assert second.course_id != premier.course_id
    assert await compter(sessions_independantes, Course) == 2


@respx.mock
async def test_deux_rejeux_simultanes_ne_posent_qu_une_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le rejeu arrive aussi en parallèle : l'agent réessaie avant d'abandonner.

    Base sur fichier et sessions indépendantes — obligatoire. Les deux tâches
    passent la lecture d'avant-passe sans rien trouver, puis se présentent
    ensemble au verrou. C'est la relecture sous transaction, et la clé primaire
    de `idempotence`, qui tranchent : une seule course, un seul résultat, rendu
    deux fois.

    Sans la relecture sous verrou, la seconde tâche irait jusqu'à l'écriture et
    récolterait `ConflitCreneauError` — un refus portant sur la course que sa
    jumelle vient de poser pour le même client.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    barriere = asyncio.Barrier(2)
    rangs: dict[Any, int] = {}

    def fabrique_synchronisee() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 3:
            return session

        @asynccontextmanager
        async def au_signal() -> AsyncIterator[AsyncSession]:
            await barriere.wait()
            async with session as ouverte:
                yield ouverte

        return au_signal()

    async def tenter() -> Any:
        return await reserver(
            fabrique_synchronisee,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    async with asyncio.timeout(15):
        issues = await asyncio.gather(tenter(), tenter(), return_exceptions=True)

    reussites = [i for i in issues if isinstance(i, Reservation)]
    assert len(reussites) == 2, f"les deux rejeux devaient aboutir : {issues}"
    assert reussites[0] == reussites[1], (
        "les deux appels doivent décrire la même course"
    )
    assert await compter(sessions_independantes, Course) == 1
    # La propriété structurelle : trois sessions par tâche — la relecture de clé,
    # la passe 1, puis l'écriture. Sans la première, `rangs` resterait à 2 et la
    # barrière ne s'ouvrirait jamais au bon moment.
    assert sorted(rangs.values()) == [3, 3], f"sessions ouvertes : {rangs.values()}"


# --- Revue de fin de lot : le rejeu d'une course disparue ---------------------


@respx.mock
async def test_reserver_rejoue_ne_confirme_pas_une_course_annulee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """« Il ne confirme jamais une course qu'il n'a pas obtenue. »

    Reproduit avant correctif : on réserve avec une clé, on annule, on rejoue —
    et le rejeu rendait la réservation mémorisée, identique à la première, à
    propos d'une ligne `ANNULEE`. L'agent lisait « votre course est bien
    réservée » sur une course que le client venait de décommander.

    D9 dit « un second appel identique rend le même résultat », pas « quel que
    soit l'état du planning ». Rendre le cache périmé, c'est respecter la lettre
    de la règle contre son objet.

    L'assertion de montage n'est pas décorative : si l'annulation échouait, le
    rejeu serait légitime et le test passerait sans rien prouver.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    args: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-42",
    }
    reservation = await reserver(
        sessions_independantes,
        DEPLACEMENT_TELEPHONE,
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition_a(a(14), karim),
        **args,
    )
    await annuler(
        sessions_independantes,
        reservation.course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )
    assert (
        await relire(sessions_independantes, reservation.course_id)
    ).statut is StatutCourse.ANNULEE, "le montage doit bien annuler la course"

    with pytest.raises(RejeuPerimeError):
        await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            **args,
        )

    # Le refus n'a rien réécrit : la course reste annulée, aucune n'est créée.
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_deplacer_rejoue_ne_confirme_pas_une_course_annulee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Même trou dans `deplacer`, et par le même chemin.

    Sa pré-lecture de clé court-circuite `_course_deplacable`, donc un
    déplacement rejoué se confirmait sur une course annulée entre-temps —
    « votre course est bien décalée à 16 heures », alors qu'elle n'est plus au
    planning.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await deplacer_vers(
        sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
    )
    await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
    )
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.ANNULEE, "le montage doit bien annuler la course"

    with pytest.raises(RejeuPerimeError):
        await deplacer_vers(
            sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
        )


@respx.mock
async def test_un_rejeu_dont_la_course_tient_toujours_reste_servi(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre bord : la garde ne doit pas casser le rejeu nominal.

    Sans ce test, refuser TOUT rejeu passerait au vert sur les deux précédents —
    et l'idempotence, qui est l'objet même de la story 2.6, disparaîtrait sans
    qu'aucune assertion ne bronche.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    args: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-42",
    }

    async def poser() -> Reservation:
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            **args,
        )

    premier = await poser()
    rejeu = await poser()

    assert rejeu == premier
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_annuler_rejoue_reste_servi_malgre_la_course_annulee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`annuler` ne porte pas la garde, et c'est délibéré.

    Son résultat mémorisé décrit une course annulée — elle le reste. Lui
    appliquer le même contrôle qu'à `reserver` refuserait tous ses rejeux, alors
    qu'ils sont vrais par nature.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    args: dict[str, Any] = {
        "telephone": DEPLACEMENT_TELEPHONE,
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-9",
    }

    premier = await annuler(sessions_independantes, course_id, **args)
    rejeu = await annuler(sessions_independantes, course_id, **args)

    assert rejeu == premier
    assert premier.deja_annulee is False


@respx.mock
async def test_une_cle_apparue_pendant_la_passe_1_est_relue_sous_le_verrou(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La relecture de clé sous le verrou n'est pas une redite de la première.

    Mesuré : retirer la garde de la pré-lecture fait échouer un test, retirer
    celle du verrou n'en faisait échouer aucun. Elle n'est pas atteignable par un
    rejeu ordinaire — la pré-lecture répond et sort avant d'ouvrir la moindre
    transaction. Il faut que la clé **apparaisse pendant la passe 1**, ce qui est
    exactement ce que fait un appel jumeau qui gagne la course.

    Le montage : notre appel ne trouve rien à la pré-lecture ; pendant qu'il
    interroge OSRM, un jumeau pose la course avec la même clé, puis le client
    l'annule. Sous le verrou, notre appel retrouve donc une clé connue dont la
    course n'est plus au planning — et doit refuser au lieu de confirmer.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    args: dict[str, Any] = {"settings": reglages(), "instant_reference": MAINTENANT}
    rangs: dict[Any, int] = {}

    def fabrique_avec_jumeau() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        # La troisième est celle de l'écriture : c'est là que la clé est relue.
        if rangs[tache] < 3:
            return session

        @asynccontextmanager
        async def apres_le_jumeau() -> AsyncIterator[AsyncSession]:
            jumeau = await reserver(
                sessions_independantes,
                DEPLACEMENT_TELEPHONE,
                "Léa",
                FAUBOURG_DIT,
                REPUBLIQUE_DITE,
                proposition_a(a(14), karim),
                cle_idempotence="appel-42",
                **args,
            )
            await annuler(
                sessions_independantes,
                jumeau.course_id,
                telephone=DEPLACEMENT_TELEPHONE,
                instant_reference=MAINTENANT,
            )
            async with session as ouverte:
                yield ouverte

        return apres_le_jumeau()

    with pytest.raises(RejeuPerimeError):
        await reserver(
            fabrique_avec_jumeau,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            cle_idempotence="appel-42",
            **args,
        )

    # Sans cette assertion, un refus venu de la pré-lecture passerait pour un
    # refus venu du verrou, et le test doublerait le précédent.
    assert max(rangs.values()) == 3, f"sessions ouvertes : {rangs.values()}"
    # Le jumeau a posé une course et une seule ; notre appel n'a rien écrit.
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_deplacer_relit_aussi_sa_cle_sous_le_verrou(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le jumeau du test précédent, pour `deplacer`.

    Écrit parce que la revue de fin de lot a relevé le motif : `reserver` et
    `annuler` ont reçu le traitement complet de l'idempotence, `deplacer` les
    deux tiers. Sa garde sous verrou survivait à sa propre suppression tant que
    seul `reserver` était couvert.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    rangs: dict[Any, int] = {}

    def fabrique_avec_jumeau() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 3:
            return session

        @asynccontextmanager
        async def apres_le_jumeau() -> AsyncIterator[AsyncSession]:
            await deplacer_vers(
                sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
            )
            await annuler(
                sessions_independantes,
                course_id,
                telephone=DEPLACEMENT_TELEPHONE,
                instant_reference=MAINTENANT,
            )
            async with session as ouverte:
                yield ouverte

        return apres_le_jumeau()

    with pytest.raises(RejeuPerimeError):
        await deplacer(
            fabrique_avec_jumeau,
            course_id,
            a(14),
            telephone=DEPLACEMENT_TELEPHONE,
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-7",
        )

    assert max(rangs.values()) == 3, f"sessions ouvertes : {rangs.values()}"
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.ANNULEE


@respx.mock
@pytest.mark.parametrize("operation", ["reserver", "deplacer"])
async def test_un_rejeu_ne_confirme_pas_un_horaire_qui_a_bouge(
    sessions_independantes: async_sessionmaker[AsyncSession], operation: str
) -> None:
    """La course n'a pas disparu : elle a changé d'heure. C'est aussi un mensonge.

    Reproduit avant correctif : on réserve à 14 h avec une clé, un appel
    ultérieur décale la course à 16 h, puis on rejoue. La course est bien
    `PREVUE`, donc une garde qui ne regarde que le statut laissait passer — et
    l'agent lisait « votre course de 14 heures est bien réservée » sur un
    planning qui disait 16 h.

    C'est la même fausse confirmation que celle du rejeu sur course annulée,
    revenue par la porte que la première garde était censée fermer. D'où la
    comparaison du créneau, et pas seulement du statut : `deplacer` et le pont
    Google du lot 6 écrivent tous deux sur ces colonnes.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    args: dict[str, Any] = {"settings": reglages(), "instant_reference": MAINTENANT}

    if operation == "reserver":
        pose = await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            cle_idempotence="appel-42",
            **args,
        )
        course_id = pose.course_id
    else:
        course_id = await poser_course(
            sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
        )
        await deplacer_vers(
            sessions_independantes, course_id, a(14), cle_idempotence="appel-42"
        )

    # Un appel ultérieur, sans la clé, décale la course. Le statut ne change pas.
    await deplacer_vers(sessions_independantes, course_id, a(18))
    course = await relire(sessions_independantes, course_id)
    assert course.statut is StatutCourse.PREVUE, (
        "le montage doit laisser la course au planning, sinon c'est la garde de "
        "statut qui refuse et ce test ne prouve rien de neuf"
    )
    assert course.debut == a(18)

    with pytest.raises(RejeuPerimeError):
        if operation == "reserver":
            await reserver(
                sessions_independantes,
                DEPLACEMENT_TELEPHONE,
                "Léa",
                FAUBOURG_DIT,
                REPUBLIQUE_DITE,
                proposition_a(a(14), karim),
                cle_idempotence="appel-42",
                **args,
            )
        else:
            await deplacer_vers(
                sessions_independantes, course_id, a(14), cle_idempotence="appel-42"
            )


@respx.mock
async def test_un_rejeu_ne_confirme_pas_une_duree_qui_a_change(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La troisième branche de la garde : ni le statut, ni l'heure, la durée.

    Aucune opération du lot 2 ne modifie `duree_trajet_s` — c'est le pont Google
    du lot 6 qui le fera, quand un chauffeur corrigera un événement. La durée est
    donc écrite ici directement en base, comme le fait déjà
    `test_une_duree_raccourcie_entre_les_passes_fait_refuser_le_creneau`.

    Sans ce test, la comparaison de durée survivait à sa propre suppression : la
    garde aurait perdu un tiers de sa portée sans qu'aucune assertion ne bronche,
    et le lot 6 aurait hérité d'une protection qu'il croyait avoir. La fin de la
    course est ce que l'agent annonce autant que son début.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    args: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-42",
    }

    async def poser() -> Reservation:
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            **args,
        )

    pose = await poser()
    async with sessions_independantes() as session:
        course = await session.get(Course, pose.course_id)
        assert course is not None
        course.duree_trajet_s = 1800
        await session.commit()

    course = await relire(sessions_independantes, pose.course_id)
    assert course.statut is StatutCourse.PREVUE and course.debut == pose.debut, (
        "seule la durée doit avoir changé, sinon une autre branche de la garde "
        "refuse et ce test ne prouve rien"
    )

    with pytest.raises(RejeuPerimeError):
        await poser()


@respx.mock
async def test_la_course_visee_par_deplacer_entre_dans_l_empreinte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La même clé sur deux courses différentes n'est pas un rejeu.

    Sans `course_id` dans l'empreinte, le second appel rendrait le déplacement de
    la première course : l'agent confirmerait « c'est décalé à 14 heures » à un
    client dont la seconde course n'a pas bougé d'une minute.

    Les deux appels visent **la même heure**, et c'est tout le montage. Faire
    varier l'heure en plus laisserait `nouvelle_heure` discriminer à la place de
    `course_id` : le test passerait au vert sur l'empreinte mutilée.

    Le `match` porte sur « d'autres arguments » et non sur « idempotence », que
    les deux messages de `CleReutiliseeError` portent l'un comme l'autre.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    premiere = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    seconde = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(18)
    )
    assert premiere != seconde, "deux courses distinctes, sinon rien n'est prouvé"

    await deplacer_vers(
        sessions_independantes, premiere, a(14), cle_idempotence="appel-7"
    )

    with pytest.raises(FauteAppelantError, match="d'autres arguments"):
        await deplacer_vers(
            sessions_independantes, seconde, a(14), cle_idempotence="appel-7"
        )

    assert (await relire(sessions_independantes, seconde)).debut == a(18)


@respx.mock
async def test_deux_rejeux_simultanes_ne_deplacent_qu_une_fois(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le rejeu arrive aussi en parallèle, et `deplacer` doit y survivre.

    Base sur fichier et sessions indépendantes — obligatoire. Les deux tâches
    passent la lecture d'avant-passe sans rien trouver, franchissent la passe 1,
    puis se présentent ensemble au verrou. C'est la relecture de clé sous
    transaction qui tranche.

    Sans elle, la seconde tâche irait jusqu'au bout et `_memoriser` heurterait la
    clé primaire de `idempotence` : `IntegrityError` au commit, hors du
    `except IntegrityError` qui n'entoure que le `flush` de la course — ni
    `TropDeDemandesError`, ni refus en français, une trace lue au téléphone.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    barriere = asyncio.Barrier(2)
    rangs: dict[Any, int] = {}

    def fabrique_synchronisee() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()
        if rangs[tache] < 3:
            return session

        @asynccontextmanager
        async def au_signal() -> AsyncIterator[AsyncSession]:
            await barriere.wait()
            async with session as ouverte:
                yield ouverte

        return au_signal()

    async def tenter() -> Any:
        return await deplacer(
            fabrique_synchronisee,
            course_id,
            a(14),
            telephone=DEPLACEMENT_TELEPHONE,
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-7",
        )

    async with asyncio.timeout(15):
        issues = await asyncio.gather(tenter(), tenter(), return_exceptions=True)

    reussites = [i for i in issues if isinstance(i, Deplacement)]
    assert len(reussites) == 2, f"les deux rejeux devaient aboutir : {issues}"
    assert reussites[0] == reussites[1], "les deux doivent décrire le même déplacement"
    assert reussites[0].ancien_debut == a(10), (
        "le rejeu doit rendre l'heure d'avant le déplacement, pas celle que sa "
        "jumelle vient de poser"
    )
    assert (await relire(sessions_independantes, course_id)).debut == a(14)
    # Trois sessions par tâche : relecture de clé, passe 1, écriture. Sans clé,
    # `deplacer` n'en ouvre que deux ; un seuil à 2 poserait la barrière sur la
    # passe 1 et le test cesserait de mesurer ce qui se joue sous le verrou.
    assert sorted(rangs.values()) == [3, 3], f"sessions ouvertes : {rangs.values()}"


@respx.mock
async def test_un_rejeu_sur_une_course_finie_rend_encore_le_deplacement(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La course déplacée est finie quand le rejeu arrive : il aboutit quand même.

    Sans la lecture de clé avant la passe 1, `_course_deplacable` répondrait
    « cette course est déjà terminée » à propos d'un déplacement qui a réussi.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(15)
    )

    premier = await deplacer_vers(
        sessions_independantes,
        course_id,
        a(14),
        instant_reference=a(13, 50),
        cle_idempotence="appel-7",
    )
    plus_tard = a(14, 16)
    with pytest.raises(CourseNonDeplacableError, match="terminée"):
        await deplacer_vers(
            sessions_independantes, course_id, a(14), instant_reference=plus_tard
        )

    rejeu = await deplacer_vers(
        sessions_independantes,
        course_id,
        a(14),
        instant_reference=plus_tard,
        cle_idempotence="appel-7",
    )

    assert rejeu == premier
    assert rejeu.ancien_debut == a(15)


@respx.mock
async def test_un_rejeu_apres_l_heure_du_depart_rend_encore_le_deplacement(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre garde que la clé court-circuite : les bornes commerciales.

    Le test précédent bute sur `_course_deplacable`, celui-ci sur
    `_verifier_bornes` — deux gardes distinctes de la passe 1. Il faut donc une
    course assez longue pour n'être pas finie au moment du rejeu, sinon c'est la
    première qui refuse et ce test double le précédent.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(16), duree_min=60
    )

    premier = await deplacer_vers(
        sessions_independantes,
        course_id,
        a(14),
        instant_reference=a(13, 50),
        cle_idempotence="appel-7",
    )
    plus_tard = a(14, 30)
    assert a(14) < plus_tard - RETARD_TOLERE, "le montage doit franchir la borne"
    assert a(14) + timedelta(minutes=60) > plus_tard, (
        "la course ne doit pas être finie, sinon c'est `_course_deplacable` qui "
        "refuse et ce test double le précédent"
    )
    with pytest.raises(HeurePasseeError):
        await deplacer_vers(
            sessions_independantes, course_id, a(14), instant_reference=plus_tard
        )

    rejeu = await deplacer_vers(
        sessions_independantes,
        course_id,
        a(14),
        instant_reference=plus_tard,
        cle_idempotence="appel-7",
    )

    assert rejeu == premier
    assert rejeu.ancien_debut == a(16)


# --- Revue de fin de lot : « même endroit » et clé vide -----------------------


@respx.mock
async def test_deux_points_distincts_ne_sont_pas_dits_au_meme_endroit(
    session: AsyncSession,
    flotte: list[Chauffeur],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OSRM rend zéro pour deux adresses distinctes : ce n'est pas le client.

    `trajets.py` documente ce faux positif comme déjà observé, sur une course
    dont les deux bouts sont distants de 900 mètres — OSRM rattache chaque point
    au nœud routier le plus proche, et deux adresses de la même rue peuvent s'y
    confondre. Le contrôle a migré de `trajets.py` vers ici ; sans le trancher
    sur les coordonnées, le faux positif aurait migré avec lui.

    Le client s'entendait alors contredire sur sa propre demande, par une phrase
    catégorique et sans recours — et rien n'était journalisé.
    """
    osrm(0.0)

    with (
        caplog.at_level("WARNING", logger="taxi.operations"),
        pytest.raises(OperationError) as refus,
    ):
        await chercher(session, a(14))

    assert str(refus.value) == MESSAGE_TRAJET_INCALCULABLE
    assert str(refus.value) != MESSAGE_MEME_ENDROIT, (
        "deux points distincts ne doivent pas s'entendre dire qu'ils sont au "
        "même endroit"
    )
    # L'anomalie est côté OSRM : sans cette trace, l'exploitant ne verrait jamais
    # passer le cas, et le client resterait seul avec un refus inexpliqué.
    assert "durée nulle entre deux points distincts" in caplog.text


@respx.mock
async def test_le_meme_point_est_refuse_sans_interroger_osrm(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """L'autre bord : le vrai « même endroit » est tranché avant tout appel.

    Il n'y a rien à demander à OSRM pour savoir que deux coordonnées identiques
    le sont. Sans route déclarée, respx fait échouer toute requête sortante :
    c'est l'assertion.
    """
    with pytest.raises(OperationError) as refus:
        await chercher_disponibilite(
            session,
            NATION,
            NATION,
            a(14),
            settings=reglages(),
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_MEME_ENDROIT


@respx.mock
@pytest.mark.parametrize("cle", ["", "   "])
async def test_une_cle_d_idempotence_vide_est_une_faute_de_programmation(
    sessions_independantes: async_sessionmaker[AsyncSession], cle: str
) -> None:
    """Vide n'est pas absent : la chaîne vide deviendrait une clé partagée.

    Les trois opérations testent `is not None`, donc `""` passait et devenait
    clé primaire. Deux appels sans rapport que le lot 3 transmettrait avec un
    en-tête vide auraient partagé la même — et le second aurait reçu soit une
    `ValueError` indicible, soit la réservation d'un autre appelant.

    Le module valide pourtant `telephone` et `prenom` contre ce cas exact, dix
    lignes plus haut dans la même fonction.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    with pytest.raises(FauteAppelantError, match="idempotence vide"):
        await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence=cle,
        )
    with pytest.raises(FauteAppelantError, match="idempotence vide"):
        await deplacer_vers(
            sessions_independantes, course_id, a(14), cle_idempotence=cle
        )
    with pytest.raises(FauteAppelantError, match="idempotence vide"):
        await annuler(
            sessions_independantes,
            course_id,
            telephone=DEPLACEMENT_TELEPHONE,
            instant_reference=MAINTENANT,
            cle_idempotence=cle,
        )

    # Aucune trace n'a été écrite : le refus précède toute transaction.
    assert await compter(sessions_independantes, OperationIdempotente) == 0


@respx.mock
async def test_une_cle_entouree_d_espaces_reste_le_meme_rejeu(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """« appel-42 » et « appel-42 » sont la même demande, pas deux.

    La clé sert de clé primaire : sans normalisation, un espace de bord — dans un
    en-tête HTTP recopié à la main, par exemple — donnait deux lignes distinctes,
    et le rejeu posait la seconde course que la clé existe pour empêcher.

    `reserver` normalise déjà `telephone` et `prenom` de la même façon ; la clé
    était le seul argument dont on lisait la forme brute après l'avoir nettoyée
    pour décider.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    async def poser(cle: str) -> Reservation:
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence=cle,
        )

    premier = await poser("appel-42")
    rejeu = await poser("  appel-42  ")

    assert rejeu == premier, "un espace de bord ne fait pas une autre demande"
    assert await compter(sessions_independantes, Course) == 1
    async with sessions_independantes() as session:
        trace = await session.get(OperationIdempotente, "appel-42")
        assert trace is not None, "la clé est stockée nettoyée"


@respx.mock
@pytest.mark.parametrize("role", ["depart", "destination"])
async def test_un_libelle_borde_d_espaces_reste_la_meme_demande(
    sessions_independantes: async_sessionmaker[AsyncSession], role: str
) -> None:
    """Le pendant du test ci-dessus, sur les libellés dictés.

    Depuis le lot 3, `reserver` prend des libellés et les fait entrer dans son
    empreinte. Le nettoyage qu'il leur applique était sans test : mesuré, le
    retirer laissait les 483 tests verts. Sans lui, `" Bastille "` et
    `"Bastille"` font deux empreintes pour une seule demande, et le rejeu du
    second s'entend refuser sa propre course avec le message qui accuse
    l'appelant d'avoir réemployé sa clé — le mode d'échec que le lot 3 vient de
    fermer, rouvert par la porte d'à côté.

    Le chemin n'est pas atteignable par la façade REST, dont l'alias `Libelle`
    nettoie déjà ; il l'est dès qu'une seconde façade appelle `reserver`, et la
    garde vit dans le domaine précisément pour cela.

    Paramétré sur les deux rôles : les deux `strip` sont indépendants, et un test
    qui n'éprouve que le départ laisse retirer celui de la destination sans rien
    casser — mesuré.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]

    async def poser(*, borde: bool) -> Reservation:
        libelles = {"depart": FAUBOURG_DIT, "destination": REPUBLIQUE_DITE}
        if borde:
            libelles[role] = f"  {libelles[role]}  "
        return await reserver(
            sessions_independantes,
            DEPLACEMENT_TELEPHONE,
            "Léa",
            libelles["depart"],
            libelles["destination"],
            proposition_a(a(14), karim),
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-42",
        )

    premier = await poser(borde=False)
    rejeu = await poser(borde=True)

    assert rejeu == premier, "un espace de bord ne fait pas une autre adresse"
    assert await compter(sessions_independantes, Course) == 1


# --- Story 4.0 : la propriété d'une course ----------------------------------
#
# Le numéro d'un tiers, jamais celui du propriétaire. Les identifiants de course
# sont des entiers séquentiels : c'est en les énumérant qu'un appelant atteint
# les courses des autres, et ces tests-là partent de la même position.
AUTRE_TELEPHONE = "+33699999999"


@respx.mock
async def test_la_course_d_un_autre_numero_ne_se_deplace_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le premier bras du critère : `deplacer` refuse la course d'autrui.

    Une seule chose varie, le numéro présenté — même course, même heure visée,
    même montage que le déplacement qui réussit juste au-dessus. Sans la garde,
    l'appel aboutit et la course d'un tiers change d'heure.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    # Assertion de montage : la course existe et part bien de 10 h. Sans elle,
    # un refus prouverait seulement qu'il n'y avait rien à déplacer.
    assert (await relire(sessions_independantes, course_id)).debut == a(10)

    with pytest.raises(CourseIntrouvableError) as refus:
        await deplacer_vers(
            sessions_independantes, course_id, a(14), telephone=AUTRE_TELEPHONE
        )

    assert str(refus.value) == MESSAGE_COURSE_INTROUVABLE
    assert (await relire(sessions_independantes, course_id)).debut == a(10), (
        "la course d'autrui ne devait pas bouger"
    )


@respx.mock
async def test_la_course_d_un_autre_numero_ne_s_annule_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le second bras, et le plus coûteux : annuler la course d'autrui la retire.

    Un déplacement subi se rattrape — la course est toujours là. Une annulation
    subie fait manquer le taxi, et le client ne l'apprend qu'à l'heure du départ.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.PREVUE

    with pytest.raises(CourseIntrouvableError) as refus:
        await annuler(
            sessions_independantes,
            course_id,
            telephone=AUTRE_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert str(refus.value) == MESSAGE_COURSE_INTROUVABLE
    assert (
        await relire(sessions_independantes, course_id)
    ).statut is StatutCourse.PREVUE, "la course d'autrui devait rester au planning"


@respx.mock
async def test_le_refus_de_propriete_est_indiscernable_d_une_course_inconnue(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le troisième bras : les deux refus ne se distinguent par rien de dicible.

    Un refus propre — « cette course n'est pas la vôtre » — confirmerait que
    l'identifiant désigne une course réelle. Comme ils se suivent, il suffirait
    de compter à partir de 1 pour cartographier le planning de la compagnie.

    La comparaison porte sur la classe **et** sur le message, parce que c'est
    tout ce que l'appelant reçoit : `_sur_refus_dicible` ne rend que ce texte.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    inexistante = course_id + 404
    async with sessions_independantes() as session:
        assert await session.get(Course, inexistante) is None, (
            "le montage exige un identifiant qui ne désigne vraiment rien"
        )

    with pytest.raises(CourseIntrouvableError) as sur_celle_d_autrui:
        await annuler(
            sessions_independantes,
            course_id,
            telephone=AUTRE_TELEPHONE,
            instant_reference=MAINTENANT,
        )
    with pytest.raises(CourseIntrouvableError) as sur_l_inexistante:
        await annuler(
            sessions_independantes,
            inexistante,
            telephone=AUTRE_TELEPHONE,
            instant_reference=MAINTENANT,
        )

    assert type(sur_celle_d_autrui.value) is type(sur_l_inexistante.value)
    assert str(sur_celle_d_autrui.value) == str(sur_l_inexistante.value)


@respx.mock
async def test_le_numero_entre_dans_l_empreinte_de_deplacer(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Un rejeu sous la même clé, d'un autre numéro, ne rend pas le résultat d'autrui.

    **Une seule variable : le numéro.** Même clé, même course, même heure visée
    — sans quoi le `course_id` ou l'heure suffirait à distinguer les deux
    empreintes, et le test passerait au vert avec un numéro retiré de
    l'empreinte. C'est le piège relevé trois fois au lot 2.

    Sans le numéro dans l'empreinte, le second appel trouve l'empreinte
    identique, saute la garde de propriété — la clé se lit avant elle — et rend
    le `Deplacement` d'autrui : l'agent énonce à un tiers l'heure et le chauffeur
    d'une course qui n'est pas la sienne.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    premier = await deplacer_vers(
        sessions_independantes, course_id, a(14), cle_idempotence="appel-7"
    )
    assert premier.ancien_debut == a(10), "le montage doit bien avoir déplacé"

    # `match` sur « d'autres arguments » et non sur « idempotence », que les deux
    # messages de `CleReutiliseeError` portent : c'est l'arbitrage du test frère
    # sur `course_id`. Sans lui, une régression basculant la comparaison sur
    # `trace.operation` laisserait ce test vert sur la mauvaise branche.
    with pytest.raises(FauteAppelantError, match="d'autres arguments"):
        await deplacer_vers(
            sessions_independantes,
            course_id,
            a(14),
            telephone=AUTRE_TELEPHONE,
            cle_idempotence="appel-7",
        )


@respx.mock
async def test_le_numero_entre_dans_l_empreinte_d_annuler(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Même garde pour `annuler`, et une seule variable : le numéro.

    Sans elle, le rejeu d'un tiers reçoit l'`Annulation` d'autrui — course,
    horaire et chauffeur compris — sur une course qu'il n'a jamais pu voir.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )
    premier = await annuler(
        sessions_independantes,
        course_id,
        telephone=DEPLACEMENT_TELEPHONE,
        instant_reference=MAINTENANT,
        cle_idempotence="appel-9",
    )
    assert premier.deja_annulee is False, "le montage doit bien avoir annulé"

    # Voir le test frère : « d'autres arguments » désigne la seule branche que
    # ce montage doit atteindre.
    with pytest.raises(FauteAppelantError, match="d'autres arguments"):
        await annuler(
            sessions_independantes,
            course_id,
            telephone=AUTRE_TELEPHONE,
            instant_reference=MAINTENANT,
            cle_idempotence="appel-9",
        )


@respx.mock
async def test_un_espace_de_bord_sur_le_numero_ne_change_pas_le_proprietaire(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`reserver` normalise déjà le numéro ; la garde doit s'aligner.

    Sinon un numéro dicté avec une espace de bord — ce que produit une
    recopie — rendrait sa propre course introuvable à son propriétaire.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    deplacement = await deplacer_vers(
        sessions_independantes,
        course_id,
        a(14),
        telephone=f"  {DEPLACEMENT_TELEPHONE}  ",
    )

    assert deplacement.course_id == course_id


@respx.mock
async def test_un_espace_de_bord_sur_le_numero_n_empeche_pas_d_annuler(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le même alignement pour `annuler`, et il ne va pas de soi.

    La route REST nettoie déjà le numéro — `Telephone` porte
    `strip_whitespace=True` —, donc aucun appel HTTP ne peut faire remonter un
    numéro bordé jusqu'ici : le `strip()` d'`annuler` survivrait à sa propre
    suppression sans ce test. Il ne sera plus vrai à la façade MCP du lot 5, qui
    appellera `operations` sans passer par ces modèles.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14)
    )

    annulation = await annuler(
        sessions_independantes,
        course_id,
        telephone=f"  {DEPLACEMENT_TELEPHONE}  ",
        instant_reference=MAINTENANT,
    )

    assert annulation.course_id == course_id
    assert annulation.deja_annulee is False


@respx.mock
@pytest.mark.parametrize("numero", ["", "   "], ids=["vide", "espaces"])
@pytest.mark.parametrize("operation", ["deplacer", "annuler"])
async def test_un_numero_vide_ne_se_dit_pas_au_client(
    sessions_independantes: async_sessionmaker[AsyncSession],
    operation: str,
    numero: str,
) -> None:
    """Un numéro absent est un bug de l'appelant, pas une nouvelle pour le client.

    Sans cette garde, le numéro vide descend jusqu'à la requête, n'y trouve aucun
    client et ressort en `CourseIntrouvableError` — un refus **dicible**, que
    l'agent lit à voix haute : « Je ne retrouve pas cette course dans le
    planning. » Le client s'entend dire que sa réservation a disparu, alors que
    l'appelant n'a simplement envoyé aucun numéro.

    `reserver` et `retrouver_courses` tranchent déjà ainsi, chacune avec son
    message. La façade REST ne peut pas produire le cas — `Telephone` porte
    `min_length=1` après nettoyage —, mais la façade MCP du lot 5 appellera ces
    fonctions sans passer par ces modèles.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    with pytest.raises(FauteAppelantError, match="téléphone vide"):
        if operation == "deplacer":
            await deplacer_vers(
                sessions_independantes, course_id, a(14), telephone=numero
            )
        else:
            await annuler(
                sessions_independantes,
                course_id,
                telephone=numero,
                instant_reference=MAINTENANT,
            )


# --- Story 4.4 : un seul numéro, plusieurs écritures -------------------------


@pytest.mark.parametrize(
    "ecriture",
    [
        "0639987654",
        "+33639987654",
        "0033639987654",
        "33639987654",
        "06 39 98 76 54",
        "06.39.98.76.54",
        "(0)6-39-98-76-54",
        "+33 (0)6 39 98 76 54",
        "0033 (0)6 39 98 76 54",
    ],
    ids=[
        "national",
        "international",
        "double-zero",
        "sans-prefixe",
        "espaces",
        "points",
        "parentheses-tirets",
        "zero-de-depart-conserve",
        "double-zero-et-zero-de-depart",
    ],
)
async def test_toutes_les_ecritures_d_un_numero_retrouvent_la_meme_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
    ecriture: str,
) -> None:
    """La normalisation vaut dans le domaine, pas seulement dans le prompt.

    C'est la décision que la story 4.2 laissait ouverte « avant la 4.4 » : tant
    qu'elle vivait dans le prompt du nœud d'identification, elle reposait sur le
    modèle et rien ne la tenait. Un client qui réserve en `0639987654` puis
    rappelle depuis son téléphone, qui transmettra `+33639987654` (story 8.2),
    serait un autre client — et la story 4.4 est la première où cela s'entend :
    l'agent lui dirait qu'il n'a rien réservé.

    Aucun de ces cas ne discrimine l'**ordre** des alternatives du motif : il
    n'a aucun effet, `fullmatch` revenant en arrière jusqu'à ce que le motif
    entier s'accorde. Mesuré en les remettant dans l'ordre inverse — les neuf
    cas restent verts. Ce qu'ils discriminent est la présence de chaque
    écriture, et c'est tout ce qu'il y a à discriminer.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(sessions_independantes, "+33639987654", karim, a(14))

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, ecriture, instant_reference=MAINTENANT
        )

    assert [course.debut for course in trouvees] == [a(14)]


async def test_un_numero_etranger_ne_recoit_pas_d_indicatif_invente(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La limite de la normalisation, énoncée plutôt que subie.

    Les ornements tombent — c'est du nettoyage, pas de l'interprétation —, mais
    aucun indicatif n'est ajouté ni traduit : `0044…` et `+44…` restent deux
    numéros distincts. Deviner que le premier désigne le second demanderait de
    connaître le plan de numérotation de chaque pays, et se tromper donnerait à
    un appelant les courses d'un autre. Mieux vaut deux écritures séparées qu'un
    rapprochement inventé.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(sessions_independantes, "+442071234567", karim, a(14))

    async with sessions_independantes() as session:
        avec_espaces = await retrouver_courses(
            session, "+44 20 7123 4567", instant_reference=MAINTENANT
        )
        avec_double_zero = await retrouver_courses(
            session, "00442071234567", instant_reference=MAINTENANT
        )

    assert [course.debut for course in avec_espaces] == [a(14)]
    assert avec_double_zero == ()


@respx.mock
@pytest.mark.parametrize(
    ("malforme", "motif"),
    [
        # Toutes les fautes sont jouées sur le numéro de fiction du dépôt,
        # `06 39 98 76 54` — c'est la **forme** de la faute que le test
        # discrimine, jamais les chiffres. Le paramétrage citait le numéro d'un
        # appel réel ; le remplacer ne coûte rien et le fichier cesse d'être un
        # endroit où il se lit.
        ("+336399876541", r"par « \+33 ».*12 chiffres sur 13 caractères"),
        ("+3363998765", "malformé"),
        ("+33", "malformé"),
        ("0033639987654321", r"par « 0033 »"),
        # Les cinq suivants passaient au travers de la première garde, qui
        # n'attrapait que `+33`/`0033` **suivis de chiffres** — point 2 du carnet
        # E1. Les trois derniers sont des sorties ordinaires d'une transcription
        # vocale : une lettre pour un chiffre, un O pour un zéro.
        ("06399876541", r"par « 06 »"),
        ("063998765", "malformé"),
        ("+33abc", "malformé"),
        ("0639987654X", "malformé"),
        ("06 39 98 76 5O", r"par « 06 ».*9 chiffres sur 10 caractères"),
    ],
    ids=[
        "un-chiffre-de-trop",
        "un-de-moins",
        "indicatif-seul",
        "bien-trop-long",
        "national-un-de-trop",
        "national-un-de-moins",
        "lettres-apres-l-indicatif",
        "lettre-en-fin",
        "un-O-pour-un-zero",
    ],
)
async def test_un_numero_annonce_francais_et_malforme_ne_se_dit_pas_au_client(
    sessions_independantes: async_sessionmaker[AsyncSession],
    malforme: str,
    motif: str,
) -> None:
    """Le cas mesuré du 12 août 2026, sur un appel réel au micro.

    L'agent avait correctement extrait le numéro — la relecture chiffre par
    chiffre était juste, et `retrouver_courses` avait rendu les deux courses —
    puis l'a **retapé** en composant l'appel à `deplacer`, avec un chiffre de
    trop. Dix chiffres après l'indicatif au lieu de neuf :
    `_numero_valide` ne reconnaissait pas cette forme, la laissait passer
    telle quelle, aucun client ne correspondait, et le refus qui remontait était
    `CourseIntrouvableError` — **dicible**, donc lu à voix haute. Le client s'est
    entendu dire « je ne retrouve pas cette course dans le planning » sur une
    course bien présente.

    Même raisonnement que la garde du numéro vide de la story 4.0 : ce qui est
    une faute de l'appelant ne doit pas devenir une nouvelle pour le client. La
    cause première est traitée ailleurs — le numéro ne se retape plus, il vient
    de la variable extraite —, mais la façade MCP du lot 5 n'aura pas ce
    garde-fou-là, et un chiffre de travers ne doit jamais faire disparaître une
    course.

    **Les cinq derniers cas viennent du point 2 du carnet E1** : la première
    garde n'attrapait que `+33`/`0033` **suivis de chiffres**, si bien que la
    faute mesurée dictée en national et tout numéro portant une lettre revenaient
    par la porte qu'elle ferme. Un « O » pour un zéro n'a rien d'exotique quand
    la source est une transcription vocale. Ce qui décide est désormais
    l'annonce, pas la forme du reste.

    **Quatre cas resserrent le motif sur ce que le message affirme**, et pas
    seulement sur le mot « malformé » — qui ne vient d'aucune des expressions qui
    le composent. Deux choses y sont tenues, chacune parce qu'une mutation la
    tuait sans faire tomber un seul test :

    - *le décompte*, qui prétend distinguer « un chiffre de trop » d'« une lettre
      au milieu » : remplacer le compte de chiffres par la longueur totale
      laissait les neuf cas verts. Les deux valeurs choisies s'opposent terme à
      terme, 12/13 contre 9/10 ;
    - *l'annonce citée*, qui dit à l'appelant ce qui a été reconnu : la remplacer
      par un littéral laissait tout vert. Les trois annonces possibles — `+33`,
      `0033`, `0[1-9]` — sont désormais épinglées chacune sur un cas.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    with pytest.raises(FauteAppelantError, match=motif) as faute:
        await deplacer_vers(
            sessions_independantes, course_id, a(14), telephone=malforme
        )

    # Le discriminant : indicible, donc jamais lu au client. Un
    # `CourseIntrouvableError` passerait `raises` sur le message mais pas ici.
    assert not isinstance(faute.value, DicibleError)


@respx.mock
async def test_un_numero_etranger_reste_lisible_malgre_la_garde_du_francais(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La garde ne doit pas emporter ce qui n'a jamais prétendu être français.

    Trois annonces la déclenchent : `+33`, `0033`, et un zéro suivi d'un chiffre
    **non nul**. Ce dernier est sans ambiguïté parce que `00` est le préfixe
    international : `00442071234567` commence bien par un zéro sans être
    national, et c'est le second caractère qui tranche. Sans cette distinction,
    tout numéro international écrit en `00…` serait déclaré « français malformé »,
    ce qui est faux et refuserait un client réel — c'est ce que ce test tient.

    `33` nu reste hors de la liste : sans `+` ni `00` devant, il peut ouvrir un
    numéro local ailleurs.

    **Ce que `0[1-9]` coûte, et c'est assumé** : tout numéro étranger dicté en
    forme nationale est désormais refusé, quelle que soit sa longueur. Un fixe
    bruxellois, `02 123 45 67`, ressortait tel quel avant — il pouvait donc
    servir de clé, à condition d'avoir réservé sous la même écriture — et lève
    maintenant une `FauteAppelantError`. Le cas est éprouvé plus bas, pour que la
    décision soit figée par un test et non par un commentaire.

    Le compromis se défend : ces numéros ne sont pas appelables depuis la France,
    et le refus est **indicible** — il remonte à l'appelant, pas au client. La
    forme qui marche est l'internationale, que ce test couvre.

    **Limite plus ancienne, et de sens inverse** : un numéro local étranger de
    dix chiffres commençant par `0` — un mobile belge — est pris pour un français
    et normalisé en `+33…`. C'est `_NUMERO_FRANCAIS` qui le fait, pas la garde,
    et depuis la story 4.4. Le distinguer demanderait de connaître le plan de
    numérotation de chaque pays.
    """
    karim = (await poser_la_flotte(sessions_independantes))[0]
    await poser_course(sessions_independantes, "+442071234567", karim, a(14))

    async with sessions_independantes() as session:
        trouvees = await retrouver_courses(
            session, "+44 20 7123 4567", instant_reference=MAINTENANT
        )
        muet = await retrouver_courses(
            session, "00442071234567", instant_reference=MAINTENANT
        )

    assert [course.debut for course in trouvees] == [a(14)]
    assert muet == ()

    # Le prix de `0[1-9]`, figé ici plutôt que laissé au commentaire : un fixe
    # bruxellois dicté en national s'annonce français sans l'être, et se fait
    # refuser. Neuf chiffres, donc `_NUMERO_FRANCAIS` n'accorde pas ; `02` suffit
    # à déclencher la garde. Avant elle, il ressortait tel quel.
    async with sessions_independantes() as session:
        with pytest.raises(FauteAppelantError, match="malformé"):
            await retrouver_courses(
                session, "02 123 45 67", instant_reference=MAINTENANT
            )


@respx.mock
async def test_la_propriete_d_une_course_survit_au_changement_d_ecriture(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La garde de la story 4.0 lue à travers la normalisation.

    `retrouver_courses` seul ne suffirait pas à l'établir : c'est `_course` qui
    porte le prédicat de propriété, et il compare le numéro à sa façon. Un
    déplacement demandé sous l'écriture nationale sur une course posée en
    international doit passer — sans quoi l'agent retrouverait la course à
    l'étape précédente et se verrait refuser de la déplacer, ce qui est le pire
    des deux : il l'a annoncée au client.
    """
    osrm(600.0)
    karim = (await poser_la_flotte(sessions_independantes))[0]
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )

    deplacement = await deplacer_vers(
        sessions_independantes, course_id, a(14), telephone="06 00 00 00 01"
    )

    assert deplacement.course_id == course_id
    assert deplacement.debut == a(14)


# --- Story 4.5 : ce que la recherche ne sait pas dire -------------------------


@respx.mock
async def test_la_recherche_ne_dit_pas_quand_le_chauffeur_d_une_course_est_libre(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Pourquoi le prompt du retard interdit `chercher_disponibilites`.

    La story 4.5 demande qu'un refus s'accompagne d'une alternative, et jamais
    d'une alternative inventée. Le réflexe est d'aller la chercher avec l'outil
    qui rend des créneaux — c'est ce que la docstring de `deplacer` suggère elle
    aussi (« l'agent enchaînera sur `chercher_disponibilite` »). **Mesuré ici :
    cet outil répond à une autre question.**

    Il balaye les *heures*, pas les *chauffeurs* : `_premier_disponible` rend le
    premier libre et la boucle s'arrête dès que l'heure demandée tient. Karim
    occupé, Sonia libre, la recherche rend donc Sonia à l'heure demandée, une
    proposition et une seule — et pas un mot sur le moment où Karim, lui, serait
    libre.

    Or un déplacement **garde son chauffeur**, par décision explicite de
    `deplacer`. Suivre cette proposition mène donc à un second refus, celui-là
    provoqué par l'agent : c'est la vérification qui suit, et elle est le vrai
    sujet du test. Sans elle, la première moitié se lirait comme une curiosité.

    La seconde raison — la recherche compte la course qu'on déplace comme un
    obstacle — a son test à elle, juste en dessous : ici les cinq heures qui
    séparent la course du créneau cherché l'empêchent de jouer.
    """
    osrm(600.0)
    karim, _, _ = await poser_la_flotte(sessions_independantes)
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    # Karim recouvre 15 h de plein fouet : le déplacement à cette heure est
    # impossible pour lui, et pour lui seul.
    await poser_course(sessions_independantes, "+33699999999", karim, a(14, 40), 40)

    async with sessions_independantes() as session:
        trouve = await chercher(session, a(15))

    assert trouve.motif is None
    assert [(p.debut, p.chauffeur_nom) for p in trouve.propositions] == [
        (a(15), "Sonia")
    ]

    # Et suivre cette proposition ne déplace rien : le chauffeur ne change pas.
    with pytest.raises(ConflitCreneauError):
        await deplacer_vers(
            sessions_independantes, course_id, trouve.propositions[0].debut
        )


@respx.mock
async def test_la_recherche_compte_comme_obstacle_la_course_qu_on_veut_deplacer(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La seconde raison d'écarter `chercher_disponibilites`, exercée pour de bon.

    Elle n'a pas de `course_ignoree` — ce paramètre n'existe que pour le
    déplacement —, donc elle compte la course qu'on cherche à libérer parmi les
    obstacles de son propre chauffeur. Elle est pessimiste sur le seul chauffeur
    qui compte ici, et le contre-exemple est direct : **la recherche écarte Karim
    à 15 h, et `deplacer` y met la course de Karim sans broncher.**

    Le montage : la course du client va de 14 h 45 à 14 h 55 ; le créneau cherché
    part à 15 h. Repositionnement dix minutes, marge cinq — Karim ne serait libre
    qu'à 15 h 10 tant qu'on compte cette course-là, et la recherche propose Sonia.
    `deplacer`, qui l'ignore, ne trouve plus aucune voisine et accepte.

    Le test précédent ne pouvait pas l'établir : sa course est à 10 h, cinq heures
    avant le créneau, donc jamais contraignante. Retirer `course_ignoree` de
    `_courses_voisines` l'aurait laissé vert — c'est ici que la clause meurt.
    """
    osrm(600.0)
    karim, _, _ = await poser_la_flotte(sessions_independantes)
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(14, 45)
    )

    async with sessions_independantes() as session:
        trouve = await chercher(session, a(15))

    assert [(p.debut, p.chauffeur_nom) for p in trouve.propositions] == [
        (a(15), "Sonia")
    ]

    # Le même créneau, le même chauffeur écarté par la recherche — et pourtant
    # le déplacement passe, parce que l'obstacle était la course elle-même.
    deplacement = await deplacer_vers(sessions_independantes, course_id, a(15))

    assert deplacement.debut == a(15)
    assert deplacement.chauffeur_id == karim


@respx.mock
async def test_l_heure_que_le_refus_nomme_n_est_pas_tronquee(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La seule alternative que le prompt du retard a le droit de proposer.

    N'ayant pas d'outil de recherche à cette étape, l'agent tire l'heure de
    repli du motif lui-même — « ne peut pas être sur place avant 16 h 53 ». Cette
    phrase n'est donc plus seulement informative : elle est une instruction, et
    il faut au moins que **l'obstacle qu'elle nomme cesse de s'y opposer**. C'est
    tout ce qui est vérifié ici ; le test suivant montre que ce n'est pas la même
    chose qu'« acceptée », et le nom de celui-ci l'a d'abord prétendu.

    Elle ne l'était pas. `heure_parlee` tronque les secondes : disponible à
    16 h 52 mn 53 s, le refus annonçait « pas avant 16 h 52 », et demander
    16 h 52 se faisait refuser une seconde fois. Mesuré le 11 août 2026 contre le
    vrai backend, par l'outil Dograh : « avant 16 h 48 » puis, à 16 h 48, « il lui
    manque 1 minute ». `_minute_atteignable` arrondit vers le haut.

    L'arithmétique du montage : la course qui gêne finit à 14 h 40 UTC, le
    repositionnement dure 473 s — sept minutes cinquante-trois —, la marge cinq
    minutes. Le chauffeur est donc disponible à 14 h 52 mn 53 s UTC, soit
    16 h 52 mn 53 s à Paris ; la minute atteignable est 16 h 53. Les secondes
    viennent d'OSRM et non de la course, dont la durée est en minutes pleines :
    sans elles, la troncature ne se verrait pas et ce test passerait à vide.
    """
    osrm(473.0)
    karim, _, _ = await poser_la_flotte(sessions_independantes)
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await poser_course(sessions_independantes, "+33699999999", karim, a(14, 30))

    with pytest.raises(ConflitCreneauError) as refus:
        await deplacer_vers(sessions_independantes, course_id, a(14, 45))

    assert "sur place avant 16 h 53" in str(refus.value)

    # L'autre côté de la borne, sans quoi « 16 h 53 » pourrait être vrai par
    # hasard : la minute tronquée, elle, est bien refusée. C'est la phrase que
    # l'agent aurait prononcée avant le correctif.
    with pytest.raises(ConflitCreneauError):
        await deplacer_vers(sessions_independantes, course_id, a(14, 52))

    # Et l'heure annoncée aboutit — ici, où elle n'a que cet obstacle-là.
    deplacement = await deplacer_vers(sessions_independantes, course_id, a(14, 53))

    assert deplacement.debut == a(14, 53)


@respx.mock
async def test_l_heure_que_le_refus_nomme_ne_promet_que_de_lever_son_obstacle(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La borne de la garantie précédente, et elle avait été surestimée.

    `_minute_atteignable` fait que l'heure annoncée n'est plus refusée **par la
    course précédente**. Elle ne promet rien de plus, et deux textes affirmaient
    le contraire — la docstring de la fonction (« il faut donc que cette heure-là
    soit acceptée si on la demande, et c'est ce que cette fonction garantit ») et
    le prompt du nœud (« la seule heure qu'un motif te donne qui soit acceptée »).

    Contre-exemple : un chauffeur serré entre deux courses. La précédente le rend
    disponible à 16 h 52 mn 53 s, donc « pas avant 16 h 53 » ; mais à 16 h 53 la
    course finirait trop tard pour celle de 17 h 10. Le refus revient, sous
    l'autre forme.

    L'intervalle tenable est ici **vide** — 16 h 52 mn 53 s au plus tôt,
    16 h 47 mn 07 s au plus tard —, et c'est le vrai enseignement pour l'agent :
    quand le second refus change de forme, ce n'est pas qu'il a mal choisi
    l'heure, c'est que la journée du chauffeur n'a pas de place. Reculer comme le
    dit la règle (b) le ramènerait dans le mur de la règle (a).
    """
    osrm(473.0)
    karim, _, _ = await poser_la_flotte(sessions_independantes)
    course_id = await poser_course(
        sessions_independantes, DEPLACEMENT_TELEPHONE, karim, a(10)
    )
    await poser_course(sessions_independantes, "+33699999999", karim, a(14, 30))
    await poser_course(sessions_independantes, "+33699999999", karim, a(15, 10))

    with pytest.raises(ConflitCreneauError) as premier:
        await deplacer_vers(sessions_independantes, course_id, a(14, 45))

    assert "sur place avant 16 h 53" in str(premier.value)

    with pytest.raises(ConflitCreneauError) as second:
        await deplacer_vers(sessions_independantes, course_id, a(14, 53))

    # Même course, heure annoncée, et pourtant refus — d'une autre forme.
    assert "doit prendre en charge un autre client à 17 h 10" in str(second.value)
