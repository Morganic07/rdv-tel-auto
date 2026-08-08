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
    PORTEE_LECTURE,
    ChauffeurIndisponibleError,
    ConflitCreneauError,
    Creneau,
    _minutes_parlees,
    heure_parlee,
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
    # `None` et non zéro : un recouvrement ne se répare pas en décalant, et
    # `deplacer` doit pouvoir distinguer les deux cas.
    assert leve.value.manque is None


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

    assert heure_parlee(local.astimezone(UTC), paris) == attendu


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


async def test_la_base_refuse_une_course_plus_longue_que_la_portee(
    session: AsyncSession, poser: Callable[..., Any]
) -> None:
    """La portée de lecture ne tient que si aucune course ne peut la déborder.

    Vérifié avant la contrainte : une course de 30 h laissait accepter un créneau
    qu'elle recouvrait, la portée ne remontant pas assez loin pour la voir.
    """
    with pytest.raises(IntegrityError, match="duree_trajet_bornee"):
        await poser(a(0), 30 * 60)


@respx.mock
async def test_une_course_commencee_hors_portee_contraint_encore(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """La lecture filtre sur le début des courses, mais c'est la fin qui contraint.

    Une course commencée il y a plus d'une journée peut finir juste avant le
    créneau : elle est alors la voisine immédiate, et c'est le trajet depuis sa
    destination qui décide. Reculer de la seule durée maximale d'une course
    l'écartait de la lecture.

    Mesuré avant correction : acceptée, et pas un seul appel à OSRM.
    """
    chauffeur, _ = flotte
    route = osrm(3 * 3600)  # trois heures pour venir
    creneau_debut = datetime(2026, 6, 5, 12, tzinfo=UTC)
    # Commence 25 h avant le créneau, dure 23 h : elle finit 2 h avant lui.
    debut_course = creneau_debut - timedelta(hours=25)
    precedente = await poser(debut_course, 23 * 60, destination=MONTPARNASSE)

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session,
            chauffeur,
            Creneau(
                debut=creneau_debut,
                duree=timedelta(minutes=20),
                depart=NATION,
                destination=REPUBLIQUE,
            ),
            settings=reglages(),
        )

    assert route.call_count == 1
    assert leve.value.course_id == precedente.id
    # Fin à 10 h, 3 h de route, 5 min de marge : disponible à 13 h 05 pour midi.
    assert leve.value.manque == timedelta(hours=1, minutes=5)


@respx.mock
async def test_une_marge_large_recule_d_autant_la_lecture(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """La marge entre dans la portée, elle ne peut donc pas être une constante.

    Elle se règle par l'environnement sans borne haute. Réglée à 24 h, elle rend
    bloquante une course qui finit 36 h avant le créneau — laquelle sort de la
    portée si on ne l'y ajoute pas, et le créneau serait accepté.
    """
    chauffeur, _ = flotte
    osrm(20 * 3600)  # 20 h de repositionnement
    creneau_debut = datetime(2026, 6, 8, 12, tzinfo=UTC)
    debut_course = creneau_debut - timedelta(hours=60)
    await poser(debut_course, DUREE_COURSE_MAX_S // 60, destination=MONTPARNASSE)

    with pytest.raises(ConflitCreneauError, match="termine une course"):
        await verifier_creneau(
            session,
            chauffeur,
            Creneau(
                debut=creneau_debut,
                duree=timedelta(minutes=20),
                depart=NATION,
                destination=REPUBLIQUE,
            ),
            settings=reglages(marge_repositionnement_min=24 * 60),
        )


def test_la_portee_couvre_une_course_maximale_suivie_du_pire_repositionnement() -> None:
    """Les deux bornes s'additionnent : la course la plus longue, puis la route.

    L'assertion précédente ne comparait la portée qu'à la durée d'une course.
    Elle protégeait bien contre une réduction de la constante, mais elle
    certifiait un invariant qui n'était pas celui dont la règle a besoin : le
    trajet de repositionnement manquait au compte.
    """
    assert timedelta(seconds=DUREE_COURSE_MAX_S + DUREE_MAX_S) <= PORTEE_LECTURE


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
    """Une course de plusieurs heures finit tard : la portée doit la voir.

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


def test_un_creneau_plus_long_que_le_maximum_admis_est_refuse() -> None:
    """Vérifié puis refusé à l'écriture est le pire des deux mondes.

    La table borne la durée d'une course ; sans cette garde, `verifier_creneau`
    acceptait un créneau de 40 h et l'insertion tombait ensuite sur une erreur
    d'intégrité — après que le client a entendu « c'est bon ».
    """
    with pytest.raises(ValueError, match="au-delà du maximum"):
        Creneau(
            debut=a(10),
            duree=timedelta(seconds=DUREE_COURSE_MAX_S + 1),
            depart=NATION,
            destination=REPUBLIQUE,
        )


def test_un_creneau_a_la_duree_maximale_passe() -> None:
    """La borne est inclusive, comme celle de la table."""
    creneau_limite = Creneau(
        debut=a(10),
        duree=timedelta(seconds=DUREE_COURSE_MAX_S),
        depart=NATION,
        destination=REPUBLIQUE,
    )

    assert creneau_limite.fin == a(10) + timedelta(seconds=DUREE_COURSE_MAX_S)


# --- Les bornes exactes : l'enchaînement dos à dos ----------------------------


@respx.mock
async def test_une_course_finissant_pile_a_l_heure_du_creneau_contraint(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le cas le plus fréquent d'un planning de taxi, et le moins testé.

    Fin à 10 h pile pour un créneau à 10 h : ce n'est pas un chevauchement — les
    intervalles se touchent sans se recouvrir — mais c'est bien la voisine
    immédiate, et il faut le temps d'aller la rejoindre. Traiter la borne comme
    un chevauchement donnerait la mauvaise phrase ; l'exclure des précédentes
    ferait accepter le créneau sans aucune marge de repositionnement.
    """
    chauffeur, _ = flotte
    osrm(15 * 60)
    await poser(a(9), 60, destination=MONTPARNASSE)  # 9 h → 10 h pile

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    assert "termine une course" in str(leve.value)
    assert leve.value.manque == timedelta(minutes=20)


@respx.mock
async def test_une_course_commencant_pile_a_la_fin_du_creneau_contraint(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Symétrique du précédent, côté aval : elle démarre quand le créneau finit."""
    chauffeur, _ = flotte
    osrm(15 * 60)
    await poser(a(10, 20), 30, depart=MONTPARNASSE)  # le créneau finit à 10 h 20

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    assert "doit prendre en charge" in str(leve.value)
    assert leve.value.manque == timedelta(minutes=20)


@respx.mock
async def test_la_marge_exacte_suffit_aussi_cote_suivante(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """La règle refuse le trop juste, pas le juste — des deux côtés.

    Le pendant amont était testé, celui-ci non : la règle aurait pu refuser un
    créneau qui tient au pied près.
    """
    chauffeur, _ = flotte
    osrm(15 * 60)
    # Créneau 10 h → 10 h 20, puis 15 min de route et 5 de marge : prêt à 10 h 40.
    await poser(a(10, 40), 30, depart=MONTPARNASSE)

    await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())


# --- Le trajet aller, que rien ne vérifiait ----------------------------------


@respx.mock
async def test_l_aller_va_vers_le_depart_de_la_course_suivante(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le pendant aval de `test_le_repositionnement_part_du_bon_point`.

    Le mock rend la même durée pour toute URL : sans assertion sur le chemin, ni
    le sens du trajet ni l'identité des points n'ont d'effet observable. Viser la
    destination de la course suivante au lieu de son départ donnerait une durée
    plausible et fausse.
    """
    chauffeur, _ = flotte
    route = osrm(60)
    await poser(a(12), 30, depart=MONTPARNASSE, destination=BASTILLE)

    await verifier_creneau(session, chauffeur, creneau(a(10)), settings=reglages())

    chemin = str(route.calls.last.request.url.path)
    # RÉPUBLIQUE (destination du créneau) puis MONTPARNASSE (départ de la suivante).
    assert chemin.endswith("/2.363400,48.867500;2.320000,48.841200")


# --- Ce qui ne bloque pas -----------------------------------------------------


@respx.mock
async def test_une_course_terminee_libere_son_creneau(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le docstring annonce annulées ET terminées ; seule l'annulée était testée."""
    chauffeur, _ = flotte
    osrm()
    await poser(a(10), 40, statut=StatutCourse.TERMINEE)

    await verifier_creneau(session, chauffeur, creneau(a(10, 20)), settings=reglages())


# --- Le temps qui manque, tel qu'il se dit -----------------------------------


@respx.mock
async def test_le_chevauchement_nomme_la_course_en_cause(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """`deplacer` s'en servira ; le champ était vérifié pour les deux autres cas."""
    chauffeur, _ = flotte
    osrm()
    course = await poser(a(10), 40)

    with pytest.raises(ConflitCreneauError) as leve:
        await verifier_creneau(
            session, chauffeur, creneau(a(10, 20)), settings=reglages()
        )

    assert leve.value.course_id == course.id


@pytest.mark.parametrize(
    ("secondes", "attendu"),
    [
        # Zéro n'arrive pas par `verifier_creneau`, qui ne lève que si le manque
        # est strictement positif. Le plancher est donc une garde de la fonction
        # elle-même, et c'est ici qu'elle se teste : « 0 minutes » serait un refus
        # sans motif chiffrable, lu à voix haute à un client.
        (0, "1 minute"),
        (1, "1 minute"),
        (59, "1 minute"),
        (60, "1 minute"),
        (61, "2 minutes"),
    ],
)
def test_un_manque_inferieur_a_la_minute_s_annonce_quand_meme(
    secondes: int, attendu: str
) -> None:
    """« 0 minutes » serait un refus sans motif, « 1 minutes » une faute d'accord.

    L'arrondi vers le haut est justifié en long dans le module ; le seul test qui
    l'exerçait partait de 7 min 30, loin des bornes qui comptent.
    """
    assert _minutes_parlees(timedelta(seconds=secondes)) == attendu


def test_l_heure_se_dit_juste_en_hiver_comme_en_ete() -> None:
    """Tous les tests horaires tenaient sur une seule date de juin.

    13 h UTC se dit « 15 heures » en été et « 14 heures » en hiver : figer le
    décalage laissait passer une annonce fausse d'une heure tout l'hiver.
    """
    paris = ZoneInfo("Europe/Paris")
    ete = datetime(2026, 6, 3, 13, tzinfo=UTC)
    hiver = datetime(2026, 1, 14, 13, tzinfo=UTC)

    assert heure_parlee(ete, paris) == "15 heures"
    assert heure_parlee(hiver, paris) == "14 heures"


@respx.mock
async def test_l_aller_retour_du_meme_client_passe(
    session: AsyncSession, flotte: tuple[Chauffeur, Client], poser: Callable[..., Any]
) -> None:
    """Le cas le plus banal du métier : déposer un client, puis le reprendre.

    Le repositionnement va alors de la destination de la course d'avant vers le
    départ du créneau — deux points identiques, pour lesquels OSRM rend zéro.
    Refuser cette durée nulle dans `trajets.py` a été essayé : le client qui
    rappelait pour son retour s'entendait dire « le départ et la destination sont
    au même endroit », à propos d'une course dont les deux bouts sont distants de
    900 mètres. Zéro est ici la réponse juste.
    """
    chauffeur, _ = flotte
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(0.0))
    )
    await poser(a(8), 30, depart=BASTILLE, destination=GARE_DE_LYON)

    # Le retour part d'où la course précédente s'est arrêtée.
    await verifier_creneau(
        session,
        chauffeur,
        Creneau(
            debut=a(14),
            duree=timedelta(minutes=30),
            depart=GARE_DE_LYON,
            destination=BASTILLE,
        ),
        settings=reglages(),
    )

    assert route.call_count == 1


@respx.mock
async def test_un_chauffeur_hors_service_ne_prend_aucun_creneau(
    session: AsyncSession, poser: Callable[..., Any]
) -> None:
    """`actif` était une colonne qui mentait : déclarée, jamais lue.

    Le modèle pose la désactivation comme la seule façon de retirer un chauffeur
    qui porte des courses. Sans lecture, il restait réservable — et le refus doit
    être distinct du conflit, puisqu'aucun décalage n'y changerait rien.
    """
    repos = Chauffeur(nom="Sonia", actif=False)
    session.add(repos)
    await session.flush()
    route = osrm()

    with pytest.raises(ChauffeurIndisponibleError, match="ne prend pas de course"):
        await verifier_creneau(session, repos, creneau(a(10)), settings=reglages())

    assert not route.called


def test_un_creneau_plus_court_qu_une_seconde_est_refuse() -> None:
    """Pendant bas de la borne haute, et pour la même raison.

    `duree_trajet_s` est un entier de secondes : une demi-seconde s'y écrit zéro,
    que la contrainte `duree_trajet_positive` refuse. Sans cette borne, le créneau
    était vérifié puis rejeté à l'écriture.
    """
    with pytest.raises(ValueError, match="inférieure à la seconde"):
        Creneau(
            debut=a(10),
            duree=timedelta(milliseconds=500),
            depart=NATION,
            destination=REPUBLIQUE,
        )


@pytest.mark.parametrize("manque", [timedelta(), timedelta(seconds=-30)])
def test_un_temps_manquant_nul_ou_negatif_est_refuse(manque: timedelta) -> None:
    """L'invariant que la docstring de `ConflitCreneauError` énonce.

    Elle dit « `manque` vaut None sur un chevauchement, et jamais zéro », et
    nomme le bug que ça éviterait : « `deplacer` aurait proposé un décalage
    nul ». L'`__init__` se contentait pourtant d'affecter.

    Les trois sites d'appel respectent la règle aujourd'hui, mais `manque` est
    calculé par une soustraction d'instants — rien ne garantit sa stricte
    positivité si les gardes en amont évoluent. `Creneau` applique déjà la même
    discipline à sa durée.
    """
    with pytest.raises(ValueError, match="temps manquant"):
        ConflitCreneauError("peu importe", course_id=3, manque=manque)


def test_un_chevauchement_porte_un_manque_absent_et_non_nul() -> None:
    """L'autre bord : None reste accepté, c'est l'encodage du chevauchement.

    Sans ce test, refuser `None` en même temps que zéro passerait au vert sur le
    précédent et casserait la branche de chevauchement de `verifier_creneau`.
    """
    refus = ConflitCreneauError("chevauchement", course_id=3, manque=None)
    assert refus.manque is None
