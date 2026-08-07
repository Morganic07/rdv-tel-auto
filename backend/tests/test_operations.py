import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.config import Settings
from taxi.models import Chauffeur, Client, Course, StatutCourse
from taxi.operations import (
    FENETRE_RECHERCHE,
    MESSAGE_AUCUN_CHAUFFEUR,
    MESSAGE_MEME_ENDROIT,
    PAS_PROPOSITION,
    PROPOSITIONS_MAX,
    Disponibilites,
    HeurePasseeError,
    HorizonDepasseError,
    OperationError,
    Proposition,
    chercher_disponibilite,
)
from taxi.trajets import Point, ServiceTrajetsIndisponibleError

BASE = "https://osrm.test"
DEBUT_ROUTE = f"{BASE}/route/v1/driving/"

BASTILLE = Point(latitude=48.8532, longitude=2.3692)
GARE_DE_LYON = Point(latitude=48.8443, longitude=2.3743)
NATION = Point(latitude=48.8484, longitude=2.3958)
REPUBLIQUE = Point(latitude=48.8675, longitude=2.3634)


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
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
    """Toute route interrogée dure `duree_s`, sauf mention contraire."""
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
    osrm(600.0)

    with pytest.raises(HeurePasseeError):
        await chercher(session, MAINTENANT - timedelta(seconds=1))


@respx.mock
async def test_l_instant_present_est_accepte(
    session: AsyncSession, flotte: list[Chauffeur]
) -> None:
    """La borne du passé est inclusive elle aussi."""
    osrm(600.0)

    trouve = await chercher(session, MAINTENANT)

    assert trouve.propositions[0].debut == MAINTENANT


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
    with pytest.raises(ValueError, match="naïf"):
        await chercher(session, datetime(2026, 6, 3, 14, 0))


async def test_un_instant_de_reference_naif_est_refuse(
    session: AsyncSession,
) -> None:
    with pytest.raises(ValueError, match="naïf"):
        await chercher(session, a(14), instant_reference=datetime(2026, 6, 2, 12, 0))


@pytest.mark.parametrize("motif", [None, ""])
def test_une_liste_vide_sans_motif_est_irrepresentable(motif: str | None) -> None:
    """L'invariant du critère d'acceptation, tenu par le type lui-même.

    La chaîne vide autant que `None` : un motif qui ne se prononce pas ne dit
    rien au client, et c'est le fait de n'avoir rien à dire que l'invariant
    interdit — pas l'absence d'un champ.
    """
    with pytest.raises(ValueError, match="motif"):
        Disponibilites(propositions=(), motif=motif)


def test_un_motif_avec_des_propositions_est_refuse() -> None:
    proposition = Proposition(
        debut=a(14),
        duree=timedelta(minutes=10),
        chauffeur_id=1,
        chauffeur_nom="Karim",
    )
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
