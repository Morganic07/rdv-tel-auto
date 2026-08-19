"""La poussée du planning vers l'agenda du chauffeur.

Le critère de la story 6.2 tient en trois membres, et chacun a ses tests ici :
une course posée **apparaît dans l'agenda du bon chauffeur**, avec l'adresse et
le client ; l'écriture est **hors du temps de parole** ; et elle arrive en moins
de dix secondes.

Les deux premiers sont les seuls qui se prouvent. Le troisième ne se mesure
qu'en face du vrai service — ce qu'un `respx` qui répond en microsecondes ne
dira jamais —, et le test qui le porte le dit lui-même.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi import operations
from taxi.api import creer_app
from taxi.config import Settings
from taxi.google import agenda, auth, push
from taxi.models import Chauffeur, Client, Course, StatutCourse

MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
DEBUT = datetime(2026, 6, 3, 16, 0, tzinfo=UTC)
DUREE_S = 600

JETON = "jeton-de-test"
PORTEUR = {"Authorization": f"Bearer {JETON}"}
HOTE_API = "backend.test"
BAN = "https://ban.test"
OSRM = "https://osrm.test"

AGENDA_ID = "c_9f3b@group.calendar.google.com"
AGENDA_ENCODE = AGENDA_ID.replace("@", "%40")
URL_EVENEMENTS = f"{agenda.URL_CALENDRIERS}/{AGENDA_ENCODE}/events"

DEPART = "12 Rue du Faubourg Saint-Antoine 75012 Paris"
DESTINATION = "Place Louis Armand 75012 Paris"


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": JETON,
        "ban_base_url": BAN,
        "osrm_base_url": OSRM,
        "google_client_id": "client-de-test.apps.googleusercontent.com",
        "google_client_secret": "secret-de-l-application",  # pragma: allowlist secret
        "google_token_dir": tmp_path / "google",
        "compagnie_timezone": "Europe/Paris",
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def poser_un_jeton(chauffeur_id: int, reglage: Settings) -> None:
    """Un jeton d'accès valable une heure, écrit là où le pont le cherche.

    L'échéance est prise sur l'horloge réelle et non sur `MAINTENANT` : c'est
    `auth.jeton_acces` qui la lit, et ces tests ne figent pas son horloge — un
    jeton daté de 2026 y passerait pour expiré et déclencherait un
    rafraîchissement qu'aucune route ne simule.
    """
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
    sessions: async_sessionmaker[AsyncSession],
    nom: str = "Karim",
    *,
    calendrier: str | None = AGENDA_ID,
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
    statut: StatutCourse = StatutCourse.PREVUE,
    evenement: str | None = None,
    debut: datetime = DEBUT,
) -> int:
    async with sessions() as session:
        client = Client(telephone="+33600000001", prenom="Sonia")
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
            debut=debut,
            duree_trajet_s=DUREE_S,
            statut=statut,
            evenement_google=evenement,
        )
        session.add(course)
        await session.commit()
        return course.id


async def relire(
    sessions: async_sessionmaker[AsyncSession], course_id: int
) -> tuple[str | None, str | None]:
    """L'identifiant d'événement et l'empreinte notés sur la course."""
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.evenement_google, course.empreinte_google


def simuler_google(
    *,
    creation: httpx.Response | Callable[[httpx.Request], Any] | None = None,
    mise_a_jour: httpx.Response | None = None,
) -> dict[str, respx.Route]:
    """Les trois verbes du pont sur les événements, et rien d'autre."""
    creer = respx.post(url__startswith=URL_EVENEMENTS)
    if callable(creation):
        creer.mock(side_effect=creation)
    else:
        creer.mock(return_value=creation or httpx.Response(200, json={"id": "taxi1"}))
    patcher = respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=mise_a_jour or httpx.Response(200, json={"id": "taxi1"})
    )
    supprimer = respx.delete(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(204)
    )
    return {"creation": creer, "mise_a_jour": patcher, "suppression": supprimer}


# --- L'événement écrit chez Google -------------------------------------------


@respx.mock
async def test_une_course_posee_apparait_avec_son_adresse_et_son_client(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le premier membre du critère, vu depuis la requête envoyée à Google.

    Le titre porte le prénom et le point de rendez-vous — c'est ce qui tient sur
    une ligne d'agenda —, `location` le départ seul, parce que c'est le champ
    que le téléphone du chauffeur ouvre dans une application de navigation.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    poussee = await push.pousser_une_course(
        sessions_independantes, course_id, settings=reglage
    )

    assert poussee is not None
    assert routes["creation"].call_count == 1
    envoye = json.loads(routes["creation"].calls.last.request.content)
    assert envoye["id"] == f"taxi{course_id}"
    assert envoye["summary"] == f"Sonia — {DEPART}"
    assert envoye["location"] == DEPART
    assert "Sonia" in envoye["description"]
    assert "+33600000001" in envoye["description"]
    assert DESTINATION in envoye["description"]
    assert envoye["start"] == {
        "dateTime": DEBUT.isoformat(),
        "timeZone": "Europe/Paris",
    }
    assert envoye["end"] == {
        "dateTime": (DEBUT + timedelta(seconds=DUREE_S)).isoformat(),
        "timeZone": "Europe/Paris",
    }


@respx.mock
async def test_l_evenement_part_dans_l_agenda_du_bon_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """« Du bon chauffeur » est la moitié du critère, et rien ne le tenait.

    Deux chauffeurs, deux agendas : la course de l'un ne doit pas s'écrire dans
    l'agenda de l'autre. L'URL est le seul endroit où ce choix se voit.
    """
    autre_agenda = "c_autre@group.calendar.google.com"
    respx.post(url__startswith=agenda.URL_CALENDRIERS).mock(
        return_value=httpx.Response(200, json={"id": "taxi1"})
    )
    reglage = reglages(tmp_path)
    karim = await un_chauffeur(sessions_independantes, "Karim", calendrier=AGENDA_ID)
    sonia = await un_chauffeur(sessions_independantes, "Sonia", calendrier=autre_agenda)
    poser_un_jeton(karim, reglage)
    poser_un_jeton(sonia, reglage)
    course_id = await une_course(sessions_independantes, sonia)

    await push.pousser_une_course(sessions_independantes, course_id, settings=reglage)

    envoyee = respx.calls.last.request.url
    assert autre_agenda.replace("@", "%40") in str(envoyee)
    assert AGENDA_ENCODE not in str(envoyee)


@respx.mock
async def test_l_empreinte_des_horaires_est_notee_pour_la_relecture(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans elle, la story 6.3 prendrait notre propre écriture pour celle du
    chauffeur, et le pont réagirait à son écho jusqu'à la boucle infinie."""
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    await push.pousser_une_course(sessions_independantes, course_id, settings=reglage)

    evenement, empreinte = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"
    assert empreinte == push.empreinte_de(DEBUT, DEBUT + timedelta(seconds=DUREE_S))


def test_l_empreinte_ne_depend_pas_de_la_facon_d_ecrire_l_heure() -> None:
    """Google rend les horaires dans le fuseau de l'agenda, jamais tels qu'envoyés.

    Comparer les représentations ferait voir une modification du chauffeur à
    chaque relecture, sur un événement que personne n'a touché.
    """
    fin = DEBUT + timedelta(seconds=DUREE_S)
    # Le même instant, écrit comme Google le rendrait : 18 h à Paris plutôt que
    # 16 h UTC. Le fuseau est nommé et non pris sur la machine — sur une machine
    # réglée en UTC, `astimezone()` rendrait la même chaîne et le test
    # passerait sans rien comparer.
    a_paris = DEBUT.astimezone(ZoneInfo("Europe/Paris"))
    assert a_paris.isoformat() != DEBUT.isoformat()
    assert push.empreinte_de(DEBUT, fin) == push.empreinte_de(a_paris, fin)


# --- Les trois écritures du planning -----------------------------------------


@respx.mock
async def test_un_deplacement_met_l_evenement_a_jour_sans_en_creer_un_second(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un agenda qui garde l'ancienne heure envoie le chauffeur au mauvais moment."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1"
    )

    await push.pousser_une_course(sessions_independantes, course_id, settings=reglage)

    assert routes["creation"].call_count == 0
    assert routes["mise_a_jour"].call_count == 1


@respx.mock
async def test_une_annulation_retire_l_evenement_et_l_oublie(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Une course annulée qui reste affichée envoie le chauffeur chez quelqu'un
    qui a décommandé."""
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

    poussee = await push.pousser_une_course(
        sessions_independantes, course_id, settings=reglage
    )

    assert poussee is not None
    assert poussee.supprime is True
    assert routes["suppression"].call_count == 1
    assert await relire(sessions_independantes, course_id) == (None, None)


@respx.mock
async def test_une_annulation_sans_evenement_n_appelle_personne(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le cas arrive dès qu'un chauffeur branche son agenda après coup : rien
    n'a été poussé, il n'y a rien à retirer."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, statut=StatutCourse.ANNULEE
    )

    assert (
        await push.pousser_une_course(
            sessions_independantes, course_id, settings=reglage
        )
        is None
    )
    assert routes["suppression"].call_count == 0


# --- Ce que le chauffeur peut faire de son côté ------------------------------


@respx.mock
async def test_un_evenement_efface_par_le_chauffeur_est_repose(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans cette bascule, une course déplacée après un effacement ne
    reparaîtrait jamais : le chauffeur aurait un planning amputé d'une course
    que le backend croit affichée."""
    routes = simuler_google(mise_a_jour=httpx.Response(404, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1"
    )

    await push.pousser_une_course(sessions_independantes, course_id, settings=reglage)

    assert routes["mise_a_jour"].call_count == 1
    assert routes["creation"].call_count == 1


@respx.mock
async def test_un_evenement_deja_chez_google_est_mis_a_jour(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'écriture en base a échoué après que Google a créé l'événement.

    Sans la bascule, cette course-là ne se pousserait plus **jamais** : chaque
    tentative rendrait un 409, traduit en panne, et l'agenda resterait figé sur
    une version périmée sans que rien ne le dise.
    """
    routes = simuler_google(creation=httpx.Response(409, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    await push.pousser_une_course(sessions_independantes, course_id, settings=reglage)

    assert routes["creation"].call_count == 1
    assert routes["mise_a_jour"].call_count == 1
    evenement, _ = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"


@respx.mock
async def test_un_evenement_deja_absent_ne_fait_pas_echouer_l_annulation(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur l'avait déjà effacé : c'est le résultat voulu, pas un échec."""
    simuler_google()
    respx.delete(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(404, json={})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        statut=StatutCourse.ANNULEE,
        evenement="taxi1",
    )

    poussee = await push.pousser_une_course(
        sessions_independantes, course_id, settings=reglage
    )

    assert poussee is not None
    assert await relire(sessions_independantes, course_id) == (None, None)


# --- Quand il n'y a pas de pont ----------------------------------------------


@respx.mock
async def test_un_chauffeur_sans_agenda_ne_declenche_aucun_appel(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un chauffeur peut travailler sans avoir branché son agenda.

    Aucune route n'est déclarée : un appel sortant ferait échouer le test.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, calendrier=None)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    assert (
        await push.pousser_une_course(
            sessions_independantes, course_id, settings=reglage
        )
        is None
    )


@respx.mock
async def test_un_chauffeur_sans_autorisation_ne_declenche_aucun_appel(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'agenda est connu, mais le jeton n'a jamais été obtenu — ou a été
    supprimé du disque. Rien à pousser, et rien d'alarmant."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    assert (
        await push.pousser_une_course(
            sessions_independantes, course_id, settings=reglage
        )
        is None
    )


@respx.mock
async def test_sans_configuration_google_le_domaine_ne_programme_rien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """C'est ainsi que le backend tourne sans Google, ce que la 6.5 exige — et
    ce qui laisse les tests du lot 2 appeler les opérations sans pont."""
    reglage = reglages(tmp_path, google_client_id="")
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    push.programmer(sessions_independantes, course_id, settings=reglage)
    push.programmer(sessions_independantes, course_id, settings=None)

    # **Aucune tâche lancée**, et c'est cela qu'il faut regarder. Se contenter
    # de vérifier que rien n'est écrit ne prouvait rien : mesuré en retirant la
    # garde, la tâche partait, échouait faute de route simulée, son échec était
    # journalisé — et la course n'avait toujours pas d'événement. Le test
    # passait au vert sur le code qu'il devait condamner.
    assert not push._TACHES
    await push.attendre_les_poussees()
    assert await relire(sessions_independantes, course_id) == (None, None)


@respx.mock
async def test_google_en_panne_laisse_la_course_posee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La poussée part après la réponse au client : elle ne peut plus rien
    refuser. Ce qui échoue se journalise et s'oublie."""
    simuler_google(creation=httpx.Response(503, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    push.programmer(sessions_independantes, course_id, settings=reglage)
    await push.attendre_les_poussees()

    assert await relire(sessions_independantes, course_id) == (None, None)
    async with sessions_independantes() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        assert course.statut is StatutCourse.PREVUE


# --- Le bout en bout, par la façade REST -------------------------------------


@asynccontextmanager
async def ouvrir_api(
    fabrique: async_sessionmaker[AsyncSession], tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    app = creer_app(fabrique=fabrique, settings=reglages(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url=f"http://{HOTE_API}", headers=PORTEUR
        ) as appelant:
            yield appelant


def simuler_les_services() -> None:
    """La BAN, OSRM et l'application joignable, comme dans `test_api.py`."""
    respx.get(url__startswith=f"{BAN}/search/").mock(
        side_effect=lambda requete: httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "Point",
                            "coordinates": (
                                [2.3743, 48.8443]
                                if "armand" in requete.url.params["q"].lower()
                                else [2.3757, 48.8517]
                            ),
                        },
                        "properties": {
                            "label": (
                                DESTINATION
                                if "armand" in requete.url.params["q"].lower()
                                else DEPART
                            ),
                            "score": 0.96,
                            "postcode": "75012",
                            "city": "Paris",
                            "type": "housenumber",
                        },
                    }
                ],
            },
        )
    )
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
    respx.route(host=HOTE_API).pass_through()


@pytest.fixture
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)


@respx.mock
async def test_une_reservation_par_l_api_atteint_l_agenda(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    """Le critère de la story, de la requête de l'agent à l'appel chez Google."""
    routes = simuler_google()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000001",
                "prenom": "Sonia",
                "depart": "12 rue du faubourg saint antoine paris",
                "destination": "place louis armand paris",
                "creneau": {
                    "debut": "2026-06-03T18:00:00+02:00",
                    "chauffeur_id": chauffeur_id,
                    "chauffeur_nom": "Karim",
                },
            },
        )
        assert reponse.status_code == 201, reponse.text
        course_id = reponse.json()["course_id"]
        await push.attendre_les_poussees()

    assert routes["creation"].call_count == 1
    assert json.loads(routes["creation"].calls.last.request.content)["id"] == (
        f"taxi{course_id}"
    )
    evenement, empreinte = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"
    assert empreinte


@respx.mock
async def test_l_ecriture_est_hors_du_temps_de_parole(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    """Le deuxième membre du critère, et il se prouve par un blocage.

    Google est fait attendre sur un verrou que le test tient. Si la poussée
    était dans le temps de parole, la réservation ne rendrait jamais sa réponse
    et ce test expirerait : c'est exactement ce qu'entendrait le client au
    téléphone, un blanc qui ne finit pas.

    La confirmation part donc avant, et la course n'a pas encore d'événement au
    moment où l'agent la lit — ce qui est sans conséquence pour lui : il ne
    connaît de Google que ce que le chauffeur en verra.
    """
    libere = asyncio.Event()

    async def attendre_le_verrou(_requete: httpx.Request) -> httpx.Response:
        await libere.wait()
        return httpx.Response(200, json={"id": "taxi1"})

    simuler_google(creation=attendre_le_verrou)
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await asyncio.wait_for(
            appelant.post(
                "/courses",
                json={
                    "telephone": "+33600000001",
                    "prenom": "Sonia",
                    "depart": "12 rue du faubourg saint antoine paris",
                    "destination": "place louis armand paris",
                    "creneau": {
                        "debut": "2026-06-03T18:00:00+02:00",
                        "chauffeur_id": chauffeur_id,
                        "chauffeur_nom": "Karim",
                    },
                },
            ),
            timeout=5,
        )
        assert reponse.status_code == 201, reponse.text
        course_id = reponse.json()["course_id"]
        # La réponse est partie, Google attend encore : rien n'est noté.
        assert await relire(sessions_independantes, course_id) == (None, None)

        libere.set()
        await push.attendre_les_poussees()

    evenement, _ = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"


@respx.mock
async def test_une_annulation_par_l_api_retire_l_evenement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    """`annuler` a reçu `settings` et `client` pour cette seule ligne.

    Sans eux, l'annulation n'a pas de réglages, donc pas de pont : la course
    disparaît du planning et reste affichée sur le téléphone du chauffeur.
    """
    routes = simuler_google()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1", debut=DEBUT
    )

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": course_id, "telephone": "+33600000001"},
        )
        assert reponse.status_code == 200, reponse.text
        await push.attendre_les_poussees()

    assert routes["suppression"].call_count == 1
    assert await relire(sessions_independantes, course_id) == (None, None)


@respx.mock
async def test_un_deplacement_par_l_api_met_l_agenda_a_jour(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    """La troisième écriture du planning, par la route que l'agent appelle.

    Elle a son test à part parce que les trois lignes de déclenchement sont
    indépendantes : mesuré en retirant celle de `deplacer`, toute la suite
    restait verte — le déplacement était éprouvé au niveau du pont, jamais
    depuis l'opération qui doit le déclencher. Un chauffeur aurait gardé
    l'ancienne heure sous les yeux sans que rien ne tombe.
    """
    routes = simuler_google()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1"
    )

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": course_id,
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T19:00:00+02:00",
            },
        )
        assert reponse.status_code == 200, reponse.text
        await push.attendre_les_poussees()

    assert routes["mise_a_jour"].call_count == 1
    envoye = json.loads(routes["mise_a_jour"].calls.last.request.content)
    assert envoye["start"]["dateTime"].startswith("2026-06-03T17:00:00")
    _, empreinte = await relire(sessions_independantes, course_id)
    assert empreinte == push.empreinte_de(
        datetime(2026, 6, 3, 17, 0, tzinfo=UTC),
        datetime(2026, 6, 3, 17, 0, tzinfo=UTC) + timedelta(seconds=DUREE_S),
    )


@respx.mock
async def test_l_agenda_est_a_jour_bien_avant_dix_secondes(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le troisième membre du critère, et ce test dit ce qu'il ne prouve pas.

    Le délai mesuré ici est celui du dépôt, pas celui de Google : `respx`
    répond en microsecondes, et aucune latence réseau n'entre dans la mesure.
    Ce qui est éprouvé est qu'aucune attente n'est introduite entre l'écriture
    en base et l'appel — pas de file d'attente à intervalle, pas de sommeil.
    Les dix secondes du critère ne se vérifieront qu'en face du vrai service,
    au déploiement de la story 8.1.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    depart = asyncio.get_running_loop().time()
    push.programmer(sessions_independantes, course_id, settings=reglage)
    await push.attendre_les_poussees()
    ecoule = asyncio.get_running_loop().time() - depart

    assert ecoule < 10.0
    evenement, _ = await relire(sessions_independantes, course_id)
    assert evenement == f"taxi{course_id}"


# --- Story 6.5 : Google en panne n'empêche aucune opération ------------------
#
# Le premier membre du critère, et il se prouve par la façade : ce qui compte
# est ce que l'agent vocal reçoit, pas ce que la base contient. Une opération
# qui écrirait correctement en base et rendrait 500 laisserait l'agent dire au
# client que sa course n'a pas pu être posée, alors qu'elle l'est.
#
# Les trois routes sont éprouvées séparément parce que les trois déclenchements
# sont indépendants — mesuré à la story 6.2, où retirer la ligne de `deplacer`
# laissait toute la suite verte.


def simuler_google_en_panne() -> respx.Route:
    """Tout le point d'entrée Calendar en 503, quel que soit le verbe.

    Une seule route attrape-tout plutôt que les trois verbes : ce qui est décrit
    ici est une panne du service, et une panne ne choisit pas ses méthodes. Elle
    est rendue pour que le test puisse vérifier qu'elle a **bien été appelée** —
    sans quoi il passerait au vert sur un chemin qui ne parle jamais à Google,
    et ne prouverait rien du tout.
    """
    return respx.route(url__startswith=agenda.URL_CALENDRIERS).mock(
        return_value=httpx.Response(503, json={})
    )


async def etat_en_base(
    sessions: async_sessionmaker[AsyncSession], course_id: int
) -> tuple[StatutCourse, datetime]:
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.statut, course.debut


@respx.mock
async def test_google_en_panne_n_empeche_pas_de_reserver(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    panne = simuler_google_en_panne()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000001",
                "prenom": "Sonia",
                "depart": "12 rue du faubourg saint antoine paris",
                "destination": "place louis armand paris",
                "creneau": {
                    "debut": "2026-06-03T18:00:00+02:00",
                    "chauffeur_id": chauffeur_id,
                    "chauffeur_nom": "Karim",
                },
            },
        )
        assert reponse.status_code == 201, reponse.text
        course_id = reponse.json()["course_id"]
        await push.attendre_les_poussees()

    # Exactement un, et pas « au moins un » : la poussée ne réessaie pas dans le
    # temps de parole, c'est le rejeu de `rattrapage.py` qui s'en charge plus
    # tard. Un compteur lâche laisserait passer une boucle de reprise ici, où
    # elle tiendrait la tâche de fond ouverte pendant tout l'incident.
    assert panne.call_count == 1
    statut, _ = await etat_en_base(sessions_independantes, course_id)
    assert statut is StatutCourse.PREVUE
    # L'agenda n'a rien reçu, et la course ne le cache pas : c'est ce défaut
    # d'empreinte que le rejeu de `rattrapage.py` lit pour la repousser.
    assert await relire(sessions_independantes, course_id) == (None, None)


@respx.mock
async def test_google_en_panne_n_empeche_pas_de_deplacer(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    panne = simuler_google_en_panne()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1"
    )

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": course_id,
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T19:00:00+02:00",
            },
        )
        assert reponse.status_code == 200, reponse.text
        await push.attendre_les_poussees()

    # Exactement un, et pas « au moins un » : la poussée ne réessaie pas dans le
    # temps de parole, c'est le rejeu de `rattrapage.py` qui s'en charge plus
    # tard. Un compteur lâche laisserait passer une boucle de reprise ici, où
    # elle tiendrait la tâche de fond ouverte pendant tout l'incident.
    assert panne.call_count == 1
    _, debut = await etat_en_base(sessions_independantes, course_id)
    assert debut == datetime(2026, 6, 3, 17, 0, tzinfo=UTC)


@respx.mock
async def test_google_en_panne_n_empeche_pas_d_annuler(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    horloge_figee: None,
) -> None:
    panne = simuler_google_en_panne()
    simuler_les_services()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, evenement="taxi1"
    )

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": course_id, "telephone": "+33600000001"},
        )
        assert reponse.status_code == 200, reponse.text
        await push.attendre_les_poussees()

    # Exactement un, et pas « au moins un » : la poussée ne réessaie pas dans le
    # temps de parole, c'est le rejeu de `rattrapage.py` qui s'en charge plus
    # tard. Un compteur lâche laisserait passer une boucle de reprise ici, où
    # elle tiendrait la tâche de fond ouverte pendant tout l'incident.
    assert panne.call_count == 1
    statut, _ = await etat_en_base(sessions_independantes, course_id)
    assert statut is StatutCourse.ANNULEE
    # L'événement n'a pas pu être retiré, donc il n'est pas oublié : le garder
    # est ce qui permettra au rejeu de savoir qu'il reste à effacer.
    evenement, _ = await relire(sessions_independantes, course_id)
    assert evenement == "taxi1"


async def test_aucune_poussee_ne_survit_a_la_fin_d_un_test(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage : une tâche oubliée fuirait d'un test à l'autre.

    Elle se réveillerait sur une base fermée, dans une boucle qui n'est plus la
    sienne, et l'échec se lirait à un endroit sans rapport avec sa cause.
    """
    assert not push._TACHES


async def test_les_courses_sans_agenda_restent_lisibles(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage du reste du fichier : `une_course` doit poser une course lisible
    par le planning, sans quoi tous les tests ci-dessus mesureraient un montage
    faux plutôt que la poussée."""
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    async with sessions_independantes() as session:
        course = await session.scalar(select(Course).where(Course.id == course_id))
        assert course is not None
        assert course.fin == DEBUT + timedelta(seconds=DUREE_S)
        assert course.statut is StatutCourse.PREVUE
