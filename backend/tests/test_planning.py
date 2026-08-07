from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.config import Settings
from taxi.models import DUREE_COURSE_MAX_S, Chauffeur, Client, Course, StatutCourse
from taxi.planning import (
    FENETRE_LECTURE,
    ConflitCreneauError,
    Creneau,
    _heure_parlee,
    verifier_creneau,
)
from taxi.trajets import DUREE_MAX_S, Point, ServiceTrajetsIndisponibleError

BASE = "https://osrm.test"
DEBUT_ROUTE = f"{BASE}/route/v1/driving/"

BASTILLE = Point(latitude=48.8532, longitude=2.3692)
GARE_DE_LYON = Point(latitude=48.8443, longitude=2.3743)
NATION = Point(latitude=48.8484, longitude=2.3958)
REPUBLIQUE = Point(latitude=48.8675, longitude=2.3634)
MONTPARNASSE = Point(latitude=48.8412, longitude=2.3200)


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "osrm_base_url": BASE,
        "marge_repositionnement_min": 5,
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def itineraire(duree_s: float) -> dict[str, Any]:
    return {
        "code": "Ok",
        "routes": [{"duration": duree_s, "distance": 2310.4, "legs": []}],
        "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
    }


def osrm(duree_s: float = 600.0) -> respx.Route:
    """Toute route interrogée dure `duree_s`, sauf mention contraire."""
    return respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(duree_s))
    )


@pytest.fixture
async def flotte(session: AsyncSession) -> tuple[Chauffeur, Client]:
    chauffeur = Chauffeur(nom="Karim")
    client = Client(telephone="+33600000001", prenom="Léa")
    session.add_all([chauffeur, client])
    await session.flush()
    return chauffeur, client


@pytest.fixture
def poser(
    session: AsyncSession, flotte: tuple[Chauffeur, Client]
) -> Callable[..., Any]:
    chauffeur, client = flotte

    async def _poser(
        debut: datetime,
        duree_min: int,
        depart: Point = BASTILLE,
        destination: Point = GARE_DE_LYON,
        *,
        statut: StatutCourse = StatutCourse.PREVUE,
        pour: Chauffeur | None = None,
    ) -> Course:
        course = Course(
            client_id=client.id,
            chauffeur_id=(pour or chauffeur).id,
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


def a(heure: int, minute: int = 0) -> datetime:
    """Instant UTC du 3 juin 2026 — Paris est alors à UTC+2."""
    return datetime(2026, 6, 3, heure, minute, tzinfo=UTC)


def creneau(debut: datetime, duree_min: int = 20) -> Creneau:
    return Creneau(
        debut=debut,
        duree=timedelta(minutes=duree_min),
        depart=NATION,
        destination=REPUBLIQUE,
    )


# --- Les trois cas du critère d'acceptation ----------------------------------


@respx.mock
async def test_un_creneau_libre_passe(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Planning vide : rien ne s'oppose au créneau, et rien n'est demandé à OSRM."""
    chauffeur, _ = flotte
    route = osrm()

    await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    assert not route.called


@respx.mock
async def test_un_chevauchement_direct_est_refuse(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Deux courses sur la même plage : aucun repositionnement n'y changera rien."""
    chauffeur, _ = flotte
    osrm()
    await poser(a(10), 40)

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session, chauffeur, creneau(a(10, 20)), settings=reglages()
        )

    assert "conduit déjà un client" in str(leve.value)
    assert leve.value.manque == timedelta()


@respx.mock
async def test_une_marge_de_repositionnement_insuffisante_est_refusee(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Les courses ne se touchent pas à l'horloge, et pourtant nul ne les enchaîne.

    Le créneau va de 10 h à 10 h 20. Il faut ensuite 12 minutes pour rejoindre
    le départ de la course suivante, plus 5 de marge : le chauffeur n'y est
    qu'à 10 h 37, alors qu'elle démarre à 10 h 30. Il manque 7 minutes.
    """
    chauffeur, _ = flotte
    osrm(12 * 60)
    await poser(a(10, 30), 30, depart=MONTPARNASSE)

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    assert leve.value.manque == timedelta(minutes=7)


# --- Le refus, tel qu'il sera lu au client ------------------------------------


@respx.mock
async def test_le_refus_nomme_le_chauffeur_l_heure_et_le_temps_qui_manque(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """C'est cette phrase que l'agent vocal lit au téléphone, telle quelle."""
    chauffeur, _ = flotte
    osrm(12 * 60)
    suivante = await poser(a(12, 55), 30, depart=MONTPARNASSE)

    # Créneau de 12 h 25 à 12 h 45, puis 12 min de route et 5 de marge : prêt à
    # 13 h 02 pour une course qui part à 12 h 55.
    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session, chauffeur, creneau(a(12, 25)), settings=reglages()
        )

    # 12 h 55 UTC se dit « 14 h 55 » à Paris en juin.
    assert str(leve.value) == (
        "Karim doit prendre en charge un autre client à 14 h 55, "
        "il lui manque 7 minutes."
    )
    assert leve.value.course_id == suivante.id


@respx.mock
async def test_la_course_precedente_contraint_aussi(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le chauffeur doit venir d'ailleurs : le trajet de retour compte autant."""
    chauffeur, _ = flotte
    osrm(20 * 60)
    precedente = await poser(a(9), 30, destination=MONTPARNASSE)

    # Course d'avant terminée à 9 h 30, 20 min pour venir, 5 de marge : le
    # chauffeur n'est sur place qu'à 9 h 55, pour un client attendu à 9 h 45.
    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session, chauffeur, creneau(a(9, 45)), settings=reglages()
        )

    assert "termine une course" in str(leve.value)
    assert leve.value.course_id == precedente.id
    assert leve.value.manque == timedelta(minutes=10)


@respx.mock
async def test_un_enchainement_tenable_passe(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """La marge exacte suffit : la règle refuse le trop juste, pas le juste."""
    chauffeur, _ = flotte
    osrm(15 * 60)
    await poser(a(9), 30, destination=MONTPARNASSE)

    # Fin à 9 h 30 + 15 min de route + 5 de marge = 9 h 50.
    await verifier_creneau(session, chauffeur, creneau(a(9, 50)), settings=reglages())


@respx.mock
async def test_l_heure_pleine_et_midi_se_disent_sans_zero(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """« 15 h 00 » prononcé sonne comme une annonce de gare."""
    chauffeur, _ = flotte
    osrm(30 * 60)
    await poser(a(13), 30, depart=MONTPARNASSE)  # 15 h à Paris

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session, chauffeur, creneau(a(12, 30)), settings=reglages()
        )

    assert "à 15 heures," in str(leve.value)


@respx.mock
async def test_le_manque_est_arrondi_a_la_minute_superieure(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Annoncer 6 minutes pour un manque de 6 min 30 ferait refuser deux fois.

    Prêt à 10 h 37 min 30 pour une course qui part à 10 h 30 : il manque
    7 min 30, qui s'annoncent 8.
    """
    chauffeur, _ = flotte
    osrm(12 * 60 + 30)
    await poser(a(10, 30), 30, depart=MONTPARNASSE)

    with pytest.raises(ConflitCreneauError, match="8 minutes"):
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())


# --- Ce qui ne doit pas bloquer ----------------------------------------------


@respx.mock
async def test_une_course_annulee_libere_son_creneau(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """C'est tout l'objet de l'annulation : le créneau redevient proposable."""
    chauffeur, _ = flotte
    osrm()
    await poser(a(10), 40, statut=StatutCourse.ANNULEE)

    await verifier_creneau(session, chauffeur, creneau(a(10, 20)), settings=reglages())


@respx.mock
async def test_la_course_deplacee_ne_se_bloque_pas_elle_meme(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Sans cette exclusion, tout déplacement de moins d'une durée serait refusé."""
    chauffeur, _ = flotte
    osrm()
    course = await poser(a(10), 40)

    await verifier_creneau(
        session,
        chauffeur,
        creneau(a(10, 10)),
        settings=reglages(),
        course_ignoree=course.id,
    )


@respx.mock
async def test_la_course_d_un_autre_chauffeur_ne_bloque_pas(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    chauffeur, _ = flotte
    autre = Chauffeur(nom="Sonia")
    session.add(autre)
    await session.flush()
    osrm()
    await poser(a(10), 40, pour=autre)

    await verifier_creneau(session, chauffeur, creneau(a(10, 20)), settings=reglages())


@respx.mock
async def test_seules_les_voisines_immediates_sont_interrogees(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Deux appels au maximum : le client patiente au téléphone pendant ce temps.

    Les courses plus lointaines sont tenues par leur propre voisine, pas par le
    créneau demandé — les interroger coûterait sans rien décider.
    """
    chauffeur, _ = flotte
    route = osrm(60)
    await poser(a(6), 30)
    await poser(a(8), 30)
    await poser(a(12), 30)
    await poser(a(14), 30)

    await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    assert route.call_count == 2


# --- Ce qui ne doit jamais passer en silence ---------------------------------


@respx.mock
async def test_une_panne_osrm_ne_fait_pas_accepter_le_creneau(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Sans durée de repositionnement, la règle ne peut pas conclure.

    Accepter « par défaut » poserait une course que personne ne peut assurer, et
    le client ne l'apprendrait qu'en voyant le taxi ne pas venir.
    """
    chauffeur, _ = flotte
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=httpx.ConnectError("injoignable")
    )
    await poser(a(9), 30, destination=MONTPARNASSE)

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())


@pytest.mark.parametrize(
    ("heure_locale", "minute", "attendu"),
    [
        (0, 0, "minuit"),
        (0, 30, "0 h 30"),
        (1, 0, "1 heure"),
        (1, 15, "1 h 15"),
        (12, 0, "midi"),
        (12, 40, "12 h 40"),
        (13, 0, "13 heures"),
        (23, 59, "23 h 59"),
    ],
)
def test_chaque_heure_se_dit_en_francais_correct(
    heure_locale: int, minute: int, attendu: str
) -> None:
    """La compagnie roule 24 h sur 24 : minuit et une heure finiront par tomber.

    Vérifié avant correction : « 0 heures » pour minuit, et « 1 heures » avec un
    pluriel fautif. Deux phrases lues à voix haute à un client au téléphone.
    """
    paris = ZoneInfo("Europe/Paris")
    local = datetime(2026, 6, 3, heure_locale, minute, tzinfo=paris)

    assert _heure_parlee(local.astimezone(UTC), paris) == attendu


@respx.mock
async def test_un_chauffeur_absent_de_la_base_ne_fait_pas_accepter_tout(
    session: AsyncSession, poser: Callable[..., Any]
) -> None:
    """`chauffeur_id = NULL` ne rapproche aucune ligne : le planning paraît vide.

    Sans cette garde, vérifier un créneau pour un chauffeur non persisté accepte
    n'importe quoi — le pire des silences, puisqu'il ressemble à un succès.
    """
    osrm()

    with pytest.raises(ValueError, match="n'est pas en base"):
        await verifier_creneau(
            session, Chauffeur(nom="Fantôme"), creneau(a(10)), settings=reglages()
        )


@pytest.mark.parametrize("duree_min", [0, -30])
def test_un_creneau_de_duree_nulle_ou_negative_est_refuse(duree_min: int) -> None:
    """Une fin antérieure au début ne chevauche plus rien : tout serait accepté."""
    with pytest.raises(ValueError, match="nulle ou négative"):
        Creneau(
            debut=a(10),
            duree=timedelta(minutes=duree_min),
            depart=NATION,
            destination=REPUBLIQUE,
        )


def test_un_creneau_sur_un_instant_naif_est_refuse() -> None:
    """Le refus tombe à la construction, pas dans une requête SQL bien plus loin."""
    with pytest.raises(ValueError, match="instant naïf"):
        Creneau(
            debut=datetime(2026, 6, 3, 10),
            duree=timedelta(minutes=20),
            depart=NATION,
            destination=REPUBLIQUE,
        )


async def test_la_base_refuse_une_course_plus_longue_que_la_fenetre(
    session: AsyncSession, poser: Callable[..., Any]
) -> None:
    """La fenêtre de lecture ne tient que si aucune course ne peut la déborder.

    Vérifié avant la contrainte : une course de 30 h laissait accepter un créneau
    qu'elle recouvrait, la fenêtre ne remontant pas assez loin pour la voir.
    """
    with pytest.raises(IntegrityError, match="duree_trajet_bornee"):
        await poser(a(0), 30 * 60)


def test_la_fenetre_de_lecture_couvre_la_plus_longue_course_possible() -> None:
    """Réduire la fenêtre sans réduire la durée maximale rouvre le trou en silence."""
    assert timedelta(seconds=DUREE_COURSE_MAX_S) <= FENETRE_LECTURE


def test_une_duree_acceptee_par_osrm_tient_dans_une_course() -> None:
    """L'inégalité va dans un seul sens, et l'égalité d'aujourd'hui n'est pas la règle.

    Ce qu'OSRM peut rendre doit pouvoir être stocké : une borne de trajet plus
    haute que celle de la table ferait échouer la réservation sur une contrainte
    d'intégrité, là où le client attend une phrase. L'inverse est sans danger,
    donc exiger l'égalité figerait un réglage sans rien protéger de plus.
    """
    assert DUREE_MAX_S <= DUREE_COURSE_MAX_S


@respx.mock
async def test_une_course_a_la_duree_maximale_est_encore_vue(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le cas limite exact : une course d'une journée pile doit rester visible."""
    chauffeur, _ = flotte
    osrm(60)
    await poser(a(0), DUREE_COURSE_MAX_S // 60)  # finit 24 h plus tard

    with pytest.raises(ConflitCreneauError, match="conduit déjà"):
        await verifier_creneau(
            session,
            chauffeur,
            Creneau(
                debut=datetime(2026, 6, 3, 23, tzinfo=UTC),
                duree=timedelta(minutes=20),
                depart=NATION,
                destination=REPUBLIQUE,
            ),
            settings=reglages(),
        )


@respx.mock
async def test_une_course_qui_englobe_le_creneau_est_vue(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le créneau tient entièrement dans une course déjà posée."""
    chauffeur, _ = flotte
    osrm()
    await poser(a(9), 180)

    with pytest.raises(ConflitCreneauError, match="conduit déjà"):
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())


@respx.mock
async def test_une_course_tres_anterieure_contraint_encore(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Une course de plusieurs heures finit tard : la fenêtre doit la voir.

    Charger le planning sur une plage trop étroite laisserait passer le cas, et
    c'est celui d'un long trajet province qui déborde sur l'après-midi.
    """
    chauffeur, _ = flotte
    osrm(60)
    await poser(a(4), 350, destination=MONTPARNASSE)  # finit à 9 h 50

    with pytest.raises(ConflitCreneauError, match="termine une course"):
        await verifier_creneau(
            session, chauffeur, creneau(a(9, 55)), settings=reglages()
        )


@respx.mock
async def test_la_marge_est_celle_de_la_configuration(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Une marge portée à 20 minutes doit refuser ce que 5 acceptait."""
    chauffeur, _ = flotte
    osrm(15 * 60)
    await poser(a(9), 30, destination=MONTPARNASSE)

    await verifier_creneau(session, chauffeur, creneau(a(9, 50)), settings=reglages())

    with pytest.raises(ConflitCreneauError):
        await verifier_creneau(
            session,
            chauffeur,
            creneau(a(9, 50)),
            settings=reglages(marge_repositionnement_min=20),
        )


@respx.mock
async def test_le_repositionnement_part_du_bon_point(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le retour part de la destination de la course d'avant, pas de son départ.

    Confondre les deux donne une durée plausible et fausse : c'est exactement le
    genre d'erreur qu'aucun test de bornes ne rattrape.
    """
    chauffeur, _ = flotte
    route = osrm(60)
    await poser(a(9), 30, depart=BASTILLE, destination=MONTPARNASSE)

    await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    chemin = str(route.calls.last.request.url.path)
    # MONTPARNASSE en premier — « longitude,latitude » —, NATION en second.
    assert chemin.endswith("/2.320000,48.841200;2.395800,48.848400")
