"""Le client raccroche en cours d'appel — story 7.1.

Le critère tient en une phrase : *un appel interrompu avant confirmation ne
laisse aucune course fantôme en base*. Encore faut-il savoir ce que le backend
voit d'un raccroché, et la réponse mesurée est : **rien du tout**.

Douze `POST /courses` dont la connexion est coupée en cours de route, contre le
vrai serveur, ont posé douze courses. Aucune tâche annulée, aucune ligne de
journal d'accès — uvicorn ne peut pas écrire la réponse, donc il ne la
journalise pas —, et le corps de la requête va jusqu'au bout. Le client, lui, a
raccroché en croyant n'avoir rien réservé, et un chauffeur part le lendemain
pour personne.

D'où la garde de `_refuser_si_raccroche`, et d'où ce fichier : il éprouve la
règle dans le domaine, son câblage dans la façade REST, et ce qu'elle ne couvre
pas.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx
import uvicorn
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# Repris plutôt que recopiés, comme `test_mcp_server` le fait déjà de
# `test_api` : le harnais du client MCP décrit le même environnement, et deux
# copies divergeraient au premier réglage changé.
from test_api import simuler_services
from test_mcp_server import ouvrir_mcp, structure

from taxi import api, mcp_server, operations
from taxi.api import APPELANT_PARTI, MESSAGE_PANNE, creer_app
from taxi.config import Settings
from taxi.erreurs import AppelantPartiError
from taxi.mcp_server import URL_MCP
from taxi.models import Chauffeur, Client, Course, EntreeJournal, StatutCourse
from taxi.operations import (
    AppelRaccrocheError,
    Proposition,
    annuler,
    deplacer,
    reserver,
)

BAN = "https://ban.test"
OSRM = "https://osrm.test"
RECHERCHE = f"{BAN}/search/"
JETON = "jeton-de-test"
PORTEUR = f"Bearer {JETON}"

MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
DEBUT = datetime(2026, 6, 3, 14, 0, tzinfo=UTC)
DUREE_S = 600

FAUBOURG_DIT = "12 rue du faubourg saint antoine paris"
REPUBLIQUE_DITE = "place de la republique paris"
FAUBOURG_RENDU = "12 Rue du Faubourg Saint-Antoine 75012 Paris"
REPUBLIQUE_RENDUE = "Place de la République 75011 Paris"


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": JETON,
        "ban_base_url": BAN,
        "osrm_base_url": OSRM,
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def simuler_les_services(
    *, attendre: tuple[asyncio.Event, asyncio.Event] | None = None
) -> None:
    """La BAN et OSRM, réduits au strict nécessaire de ce fichier.

    Deux adresses distinctes, sans quoi départ et destination tomberaient au même
    point et toute réservation se ferait refuser avant d'atteindre la garde —
    le test mesurerait alors ce refus-là.

    `attendre` retient OSRM : le premier événement dit au test que la requête est
    entrée, le second l'autorise à ressortir. C'est ce qui permet de raccrocher à
    un moment **choisi** plutôt qu'espéré, sur le seul appel du parcours qui dure
    en conditions réelles.
    """
    table = {
        "faubourg": (FAUBOURG_RENDU, 48.8517, 2.3757, "75012"),
        "republique": (REPUBLIQUE_RENDUE, 48.8675, 2.3634, "75011"),
    }

    def repondre(requete: httpx.Request) -> httpx.Response:
        demande = requete.url.params["q"].lower()
        for motif, (libelle, lat, lon, code) in table.items():
            if motif in demande:
                return httpx.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "features": [
                            {
                                "type": "Feature",
                                "geometry": {
                                    "type": "Point",
                                    "coordinates": [lon, lat],
                                },
                                "properties": {
                                    "label": libelle,
                                    "score": 0.96,
                                    "postcode": code,
                                    "city": "Paris",
                                    "type": "housenumber",
                                },
                            }
                        ],
                    },
                )
        raise AssertionError(f"libellé non prévu : {demande!r}")

    itineraire = httpx.Response(
        200,
        json={
            "code": "Ok",
            "routes": [{"duration": float(DUREE_S), "distance": 2310.4, "legs": []}],
            "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
        },
    )

    async def router(_requete: httpx.Request) -> httpx.Response:
        if attendre is not None:
            atteint, feu_vert = attendre
            atteint.set()
            await feu_vert.wait()
        return itineraire

    respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)
    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(side_effect=router)


async def un_chauffeur(fabrique: async_sessionmaker[AsyncSession]) -> int:
    async with fabrique() as session:
        chauffeur = Chauffeur(nom="Karim")
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def une_course(
    fabrique: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> int:
    async with fabrique() as session:
        client = Client(telephone="+33600000001", prenom="Sonia")
        session.add(client)
        await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart=FAUBOURG_RENDU,
            depart_latitude=48.8517,
            depart_longitude=2.3757,
            destination=REPUBLIQUE_RENDUE,
            destination_latitude=48.8675,
            destination_longitude=2.3634,
            debut=DEBUT,
            duree_trajet_s=DUREE_S,
            statut=StatutCourse.PREVUE,
        )
        session.add(course)
        await session.commit()
        return course.id


async def compter(fabrique: async_sessionmaker[AsyncSession], modele: Any) -> int:
    async with fabrique() as session:
        return await session.scalar(select(func.count()).select_from(modele)) or 0


async def etat(
    fabrique: async_sessionmaker[AsyncSession], course_id: int
) -> tuple[StatutCourse, datetime]:
    async with fabrique() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.statut, course.debut


def proposition(chauffeur_id: int) -> Proposition:
    return Proposition(
        debut=DEBUT,
        duree=timedelta(seconds=DUREE_S),
        chauffeur_id=chauffeur_id,
        chauffeur_nom="Karim",
    )


def corps_de_reservation(chauffeur_id: int) -> bytes:
    """La demande telle que l'agent l'envoie, sur un créneau réellement à venir.

    L'heure est calculée sur l'horloge de la machine et non figée comme dans le
    reste du fichier : la route REST ne prend pas d'`instant_reference`, et une
    date en dur se ferait refuser pour heure passée dès le lendemain de son
    écriture — un refus métier que le test lirait comme la garde de la story.
    Mesuré : c'est exactement ce qu'il a fait au premier jet, en rendant 409.
    """
    debut = (datetime.now(UTC) + timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    return (
        b'{"telephone": "+33600000009", "prenom": "Lea",'
        b' "depart": "12 rue du faubourg saint antoine paris",'
        b' "destination": "place de la republique paris",'
        b' "creneau": {"debut": "'
        + debut.strftime("%Y-%m-%dT%H:%M:%S").encode()
        + b'", "chauffeur_id": '
        + str(chauffeur_id).encode()
        + b', "chauffeur_nom": "Karim"}}'
    )


async def parti() -> bool:
    return True


async def present() -> bool:
    return False


# --- La règle, dans le domaine -----------------------------------------------


@respx.mock
async def test_un_raccroche_ne_pose_aucune_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le critère de la story, à l'endroit exact où il se joue."""
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(AppelRaccrocheError):
        await reserver(
            sessions_independantes,
            "+33600000009",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition(chauffeur_id),
            settings=reglages(),
            instant_reference=MAINTENANT,
            raccroche=parti,
        )

    assert await compter(sessions_independantes, Course) == 0
    # Le client non plus : la fiche se crée sous le même verrou que la course, et
    # une fiche seule serait la trace d'une conversation qui n'a rien produit.
    assert await compter(sessions_independantes, Client) == 0


@respx.mock
async def test_un_raccroche_ne_deplace_pas_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La course reste à l'heure que le client connaît, pas à celle qu'il a
    demandée sans en entendre la confirmation."""
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    with pytest.raises(AppelRaccrocheError):
        await deplacer(
            sessions_independantes,
            course_id,
            DEBUT + timedelta(hours=2),
            telephone="+33600000001",
            settings=reglages(),
            instant_reference=MAINTENANT,
            raccroche=parti,
        )

    assert await etat(sessions_independantes, course_id) == (
        StatutCourse.PREVUE,
        DEBUT,
    )


@respx.mock
async def test_un_raccroche_n_annule_pas_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le cas qui se discute, et que la règle tranche quand même.

    Ne pas annuler laisse un chauffeur partir pour un client qui voulait
    décommander. L'invariant l'emporte : après l'appel, le client sait toujours
    exactement où en est sa course, et il peut rappeler. Une annulation appliquée
    sans témoin lui laisserait, elle, un doute que rien ne lève.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    with pytest.raises(AppelRaccrocheError):
        await annuler(
            sessions_independantes,
            course_id,
            telephone="+33600000001",
            settings=reglages(),
            instant_reference=MAINTENANT,
            raccroche=parti,
        )

    statut, _ = await etat(sessions_independantes, course_id)
    assert statut is StatutCourse.PREVUE


@respx.mock
async def test_un_appelant_toujours_la_reserve_normalement(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage, et il n'est pas décoratif : une garde qui refuserait toujours
    ferait passer les trois tests ci-dessus sans rien prouver."""
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    reservation = await reserver(
        sessions_independantes,
        "+33600000009",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition(chauffeur_id),
        settings=reglages(),
        instant_reference=MAINTENANT,
        raccroche=present,
    )

    assert reservation.debut == DEBUT
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_une_sonde_en_panne_laisse_la_reservation_aboutir(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Une sonde qui échoue dit qu'on ne sait pas, pas que l'appelant est parti.

    Refuser sur ce doute annulerait des réservations que le client attend — le
    contraire du but. L'échec part au journal : sans cette ligne, une sonde
    cassée rendrait la garde inerte sans que rien ne le signale, et la story
    serait réputée tenue par un code qui ne fait plus rien.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async def sonde_cassee() -> bool:
        raise RuntimeError("le canal de réception est fermé")

    with caplog.at_level("ERROR"):
        reservation = await reserver(
            sessions_independantes,
            "+33600000009",
            "Léa",
            FAUBOURG_DIT,
            REPUBLIQUE_DITE,
            proposition(chauffeur_id),
            settings=reglages(),
            instant_reference=MAINTENANT,
            raccroche=sonde_cassee,
        )

    assert reservation.debut == DEBUT
    assert await compter(sessions_independantes, Course) == 1
    assert "Sonde de raccroché en échec" in caplog.text


@respx.mock
async def test_un_rejeu_d_une_course_deja_posee_n_est_pas_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La garde est placée avant l'écriture, donc après le contrôle de rejeu.

    Un second appel portant la même clé ne pose rien : il rend la réservation
    d'origine. Refuser là serait refuser une lecture, et surtout inverser la
    règle — la garde existe pour que la base ne change pas sans témoin, pas pour
    faire échouer ce qui ne la change pas.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    commun: dict[str, Any] = {
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-4242",
    }
    premiere = await reserver(
        sessions_independantes,
        "+33600000009",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition(chauffeur_id),
        raccroche=present,
        **commun,
    )

    rejeu = await reserver(
        sessions_independantes,
        "+33600000009",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition(chauffeur_id),
        raccroche=parti,
        **commun,
    )

    assert rejeu.course_id == premiere.course_id
    assert await compter(sessions_independantes, Course) == 1


@respx.mock
async def test_un_rejeu_de_deplacement_n_est_pas_refuse_non_plus(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La troisième écriture, et la seule que ce fichier ne tenait pas.

    `deplacer` a la forme de `reserver` : la clé se lit deux fois — hors
    transaction, puis sous le verrou — et la garde de raccroché se place
    **entre** les deux. Remonter cette garde au-dessus de la première lecture
    ferait refuser un rejeu parfaitement légitime, avec un journal disant « rien
    n'est posé » d'une course déjà déplacée au premier appel. L'exploitant
    compterait un appel perdu qui ne l'était pas.

    Rien ne couvrait ce cas : le rejeu était éprouvé sur `reserver` et sur
    `annuler`, jamais sur `deplacer`. Le trou est le même que celui refermé sur
    `annuler` pendant la 7.1, et il s'était rouvert d'un cran plus loin —
    l'emplacement de la garde y diffère justement d'une opération à l'autre,
    donc rien ne se déduit d'une opération voisine.

    La seconde heure vaut la première : ce qui est rejoué est le **même**
    déplacement, avec la même clé. Deux heures différentes seraient deux
    demandes, l'empreinte diffèrerait, et le second appel serait refusé pour
    réemploi de clé — le test mesurerait ce refus-là au lieu de la garde.

    **`rejeu == premier` distingue une lecture mémorisée d'une écriture
    rejouée**, et c'est `ancien_debut` qui le permet : il est relevé sur la
    course *avant* la mise à jour. Le premier appel le fixe à l'heure d'origine ;
    une écriture rejouée trouverait la course déjà déplacée et rendrait la
    nouvelle heure. La docstring de `deplacer` nomme déjà cette propriété.

    Aucun compte de courses ici, à la différence du test jumeau sur `reserver` :
    `deplacer` ne pose jamais de course, le compte vaut 1 quoi qu'il arrive, et
    une écriture rejouée mettrait de toute façon à jour la même ligne. L'y
    asserter aurait été une ligne qu'aucune mutation ne peut tuer.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    nouvelle_heure = DEBUT + timedelta(hours=2)
    commun: dict[str, Any] = {
        "telephone": "+33600000001",
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-1789",
    }
    premier = await deplacer(
        sessions_independantes,
        course_id,
        nouvelle_heure,
        raccroche=present,
        **commun,
    )

    rejeu = await deplacer(
        sessions_independantes,
        course_id,
        nouvelle_heure,
        raccroche=parti,
        **commun,
    )

    assert rejeu == premier
    # Le premier appel a bien déplacé la course : sans cette ligne, l'égalité
    # ci-dessus pourrait comparer deux appels n'ayant rien fait ni l'un ni
    # l'autre.
    assert await etat(sessions_independantes, course_id) == (
        StatutCourse.PREVUE,
        nouvelle_heure,
    )


@respx.mock
async def test_un_rejeu_d_annulation_n_est_pas_refuse_non_plus(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La même règle sur `annuler`, dont l'emplacement de la garde diffère.

    Elle y lit sa clé **sous le verrou**, là où les deux autres la lisent hors
    transaction : la garde a donc dû descendre avec la lecture. Placée avant, un
    rejeu d'annulation était refusé — rien n'était écrit, mais le journal disait
    « rien n'est posé » d'une course annulée depuis le premier appel, et
    l'exploitant comptait un appel perdu qui ne l'était pas. Divergence
    invisible : le test de rejeu ne couvrait que `reserver`.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    commun: dict[str, Any] = {
        "telephone": "+33600000001",
        "settings": reglages(),
        "instant_reference": MAINTENANT,
        "cle_idempotence": "appel-7",
    }
    premiere = await annuler(
        sessions_independantes, course_id, raccroche=present, **commun
    )

    rejeu = await annuler(sessions_independantes, course_id, raccroche=parti, **commun)

    assert rejeu == premiere
    statut, _ = await etat(sessions_independantes, course_id)
    assert statut is StatutCourse.ANNULEE


@respx.mock
async def test_une_annulation_avec_cle_est_refusee_sous_le_verrou(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le second emplacement de la garde, celui du chemin avec clé.

    Une clé jamais vue n'est pas un rejeu : il n'y a rien à rendre, et la garde
    doit refuser. Sans ce test, l'emplacement tardif ne serait couvert par
    aucun — celui du rejeu ressort avant de l'atteindre, et celui sans clé
    emprunte l'autre chemin.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    with pytest.raises(AppelRaccrocheError):
        await annuler(
            sessions_independantes,
            course_id,
            telephone="+33600000001",
            settings=reglages(),
            instant_reference=MAINTENANT,
            cle_idempotence="appel-jamais-vue",
            raccroche=parti,
        )

    statut, _ = await etat(sessions_independantes, course_id)
    assert statut is StatutCourse.PREVUE


@respx.mock
async def test_une_annulation_sans_cle_ne_demande_jamais_le_verrou(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuser tôt n'est pas un raffinement : c'est ce qui protège les autres.

    Entrer dans `transaction_ecriture` demande le verrou d'écriture exclusif, que
    `busy_timeout` fait attendre jusqu'à cinq secondes. Un appelant déjà parti
    qui l'attendrait tiendrait ce délai sur les appelants encore en ligne, et
    ressortirait sur `TropDeDemandesError` — un motif faux, et pas une ligne pour
    dire qu'il avait raccroché.

    Sans clé il n'y a aucun rejeu à reconnaître, donc rien qui oblige à attendre.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    verrous: list[int] = []
    vraie_transaction = operations.transaction_ecriture

    def compter_les_verrous(session: Any) -> Any:
        verrous.append(1)
        return vraie_transaction(session)

    monkeypatch.setattr(operations, "transaction_ecriture", compter_les_verrous)

    with pytest.raises(AppelRaccrocheError):
        await annuler(
            sessions_independantes,
            course_id,
            telephone="+33600000001",
            settings=reglages(),
            instant_reference=MAINTENANT,
            raccroche=parti,
        )

    assert verrous == []


@respx.mock
async def test_sans_sonde_le_comportement_d_avant_est_conserve(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Une façade qui ne sait rien de son appelant n'a pas à inventer.

    `raccroche` est facultative, et son absence ne doit pas être lue comme un
    départ : ce serait refuser toutes les écritures d'un appelant parfaitement
    présent.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    reservation = await reserver(
        sessions_independantes,
        "+33600000009",
        "Léa",
        FAUBOURG_DIT,
        REPUBLIQUE_DITE,
        proposition(chauffeur_id),
        settings=reglages(),
        instant_reference=MAINTENANT,
    )

    assert reservation.debut == DEBUT


# --- Le câblage de la façade REST, sur un vrai serveur et une vraie prise ------
#
# **Un serveur pour de bon, et pas une application appelée en direct.** Le
# premier jet de ce fichier pilotait l'ASGI à la main, avec un `receive` qui
# rendait le corps puis `http.disconnect` : `is_disconnected` y répondait
# « toujours là », et les deux tests concluaient que le câblage ne marchait pas.
# Il marche — mesuré contre uvicorn, où la sonde bascule bien. Ce qui diffère est
# l'ordonnancement : `is_disconnected` interroge le canal dans un `CancelScope`
# déjà annulé, si bien que le résultat dépend entièrement de savoir si le
# `receive` rend sans jamais suspendre. Celui d'uvicorn le fait quand la
# connexion est tombée ; un `receive` écrit à la main, sous le contexte anyio de
# Starlette, ne le fait pas.
#
# Un double qui répond faux sur la question même que le test pose ne se rattrape
# pas en l'ajustant : il se remplace par la chose réelle.


@asynccontextmanager
async def serveur(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    port: int = 0,
    **surcharges: object,
) -> AsyncIterator[int]:
    """Un uvicorn dans la boucle du test, et le port qu'il écoute.

    Dans le même processus, donc `respx` continue de couvrir la BAN et OSRM :
    un serveur séparé les laisserait partir sur le vrai réseau.

    Port 0 par défaut : c'est le système qui en choisit un libre. Un numéro en
    dur ferait échouer la suite dès qu'une autre exécution tourne en parallèle,
    et l'échec ne dirait pas pourquoi.

    **La façade MCP, elle, exige un port connu d'avance.** Son allowlist d'hôtes
    est construite à partir de `backend_port` : sur un port tiré au sort après
    coup, l'en-tête `Host` ne correspond plus et le transport rend 421 avant même
    de lire le jeton — mesuré. Le test qui coupe une prise MCP prend donc un port
    de la fixture `unused_tcp_port` et le passe **aux deux**, ici et aux réglages.

    `surcharges` passe aux réglages : `test_agendas_apres_incident` rejoue le
    même montage avec Google branché, pour regarder ce qu'un raccroché laisse
    dans l'agenda du chauffeur. Un second serveur recopié là-bas aurait divergé
    de celui-ci au premier réglage changé.
    """
    configuration = uvicorn.Config(
        creer_app(fabrique=fabrique, settings=reglages(**surcharges)),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="on",
    )
    serveur_uvicorn = uvicorn.Server(configuration)
    tache = asyncio.create_task(serveur_uvicorn.serve())
    try:
        while not serveur_uvicorn.started:
            await asyncio.sleep(0.01)
        yield int(serveur_uvicorn.servers[0].sockets[0].getsockname()[1])
    finally:
        serveur_uvicorn.should_exit = True
        await tache


def requete_brute(corps: bytes, port: int) -> bytes:
    """Le POST tel qu'il part sur le fil, écrit à la main.

    À la main parce qu'aucun client HTTP n'accepte d'abandonner une requête déjà
    envoyée en gardant la main sur l'instant exact du départ — et c'est cet
    instant-là que le test doit choisir.
    """
    entetes = (
        f"POST /courses HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: {PORTEUR}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(corps)}\r\n"
        f"Connection: close\r\n\r\n"
    )
    return entetes.encode() + corps


@respx.mock
async def test_la_facade_rest_ne_pose_rien_quand_l_appelant_raccroche(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le critère de la story, joué sur un vrai serveur et une vraie coupure.

    C'est le seul test qui prouve le **fil** entre la façade et la règle : le
    domaine a les siens, la garde aussi, et un `raccroche=` oublié dans `api.py`
    les laisserait tous verts.

    La coupure est placée par un feu vert plutôt que par une durée : OSRM ne
    répond qu'une fois la prise fermée, donc la requête est forcément encore en
    vol au moment où le client s'en va. Un `sleep` calibré ferait le même effet
    la plupart du temps, et l'inverse le jour où la machine intégrant est
    chargée — un test qui se trompe une fois sur cinquante est pire qu'absent.
    """
    atteint = asyncio.Event()
    feu_vert = asyncio.Event()
    simuler_les_services(attendre=(atteint, feu_vert))
    chauffeur_id = await un_chauffeur(sessions_independantes)

    caplog.set_level("WARNING", logger="taxi.api")
    async with serveur(sessions_independantes) as port:
        lecteur, ecrivain = await asyncio.open_connection("127.0.0.1", port)
        ecrivain.write(requete_brute(corps_de_reservation(chauffeur_id), port))
        await ecrivain.drain()
        # La requête est entrée dans OSRM : plus rien ne peut la faire aboutir
        # avant que le test le décide.
        await asyncio.wait_for(atteint.wait(), timeout=5)
        ecrivain.close()
        # Le temps que la boucle voie la fin de fil. Sans cette pause, la sonde
        # est interrogée avant qu'uvicorn ait noté le départ, et répond
        # « toujours là » — le test passerait alors sur un code correct.
        await asyncio.sleep(0.2)
        feu_vert.set()
        # La réponse ne peut plus arriver : la prise est fermée. On attend que le
        # serveur ait fini d'exécuter la requête, ce que la fin du bloc garantit.
        with suppress(Exception):
            await asyncio.wait_for(lecteur.read(), timeout=5)

    assert await compter(sessions_independantes, Course) == 0
    assert await compter(sessions_independantes, Client) == 0
    async with sessions_independantes() as session:
        entrees = list(await session.scalars(select(EntreeJournal)))
    # L'exploitant doit pouvoir compter les appels perdus avant l'écriture :
    # c'est le seul chiffre qui dise si le standard raccroche ses clients.
    assert [(e.operation, e.succes, e.course_id) for e in entrees] == [
        ("reserver", False, None)
    ]
    # La réponse part dans une prise fermée : **la ligne de journal est le seul
    # témoin observable**. Elle doit venir du gestionnaire dédié — un
    # avertissement qui nomme le chemin — et non de `_sur_panne`, qui écrirait
    # une trace complète en `error` et enverrait l'exploitant chercher un défaut
    # là où il n'y a qu'un appel interrompu. Sans cette assertion, le
    # gestionnaire pouvait disparaître sans qu'un test rougisse.
    ligne = next(e for e in caplog.records if e.name == "taxi.api")
    assert ligne.levelname == "WARNING"
    assert "raccroch" in ligne.getMessage()
    assert "/courses" in ligne.getMessage()
    # Et le domaine a dit la sienne, en amont : les deux ensemble racontent où
    # l'appel s'est arrêté, ce qu'aucune ne dit seule.
    assert any(
        e.name == "taxi.operations" and "raccroch" in e.getMessage()
        for e in caplog.records
    )


@respx.mock
async def test_le_meme_appel_mene_a_terme_pose_bien_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage du test ci-dessus, et il n'est pas facultatif.

    Sans lui, une requête mal formée — un en-tête oublié, un corps refusé par la
    validation — donnerait « aucune course en base » pour une raison qui n'a rien
    à voir avec le raccroché, et le test précédent passerait au vert sans rien
    prouver. Ici la même requête, sur le même serveur, va jusqu'au bout.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with serveur(sessions_independantes) as port:
        lecteur, ecrivain = await asyncio.open_connection("127.0.0.1", port)
        ecrivain.write(requete_brute(corps_de_reservation(chauffeur_id), port))
        await ecrivain.drain()
        reponse = await asyncio.wait_for(lecteur.read(), timeout=10)
        ecrivain.close()

    assert b"201 Created" in reponse, reponse[:200]
    assert await compter(sessions_independantes, Course) == 1


# --- Les six points d'écriture, et le fil qui y mène --------------------------
#
# **Deux façades, trois opérations d'écriture : six câblages, tous obligatoires.**
# La relecture adverse en a trouvé un oublié — la façade MCP, celle que l'agent
# vocal appelle depuis la story 5.2 — et la mutation en a ensuite trouvé cinq
# autres que rien ne tenait. `raccroche` est facultative : un câblage retiré rend
# exactement l'ancien comportement, sans qu'un test rougisse et sans une ligne de
# journal. C'est le mode de défaillance le plus silencieux de toute la story, et
# il ne se voit que d'ici.
#
# Ce qui est vérifié est le **fil**, pas le mécanisme : la sonde arrive au
# domaine, et c'est bien celle de la requête HTTP en cours, pas un objet
# fabriqué. Que cette sonde-là empêche l'écriture est prouvé plus haut, sur un
# vrai serveur et une vraie coupure — qu'aucun transport en mémoire ne sait
# reproduire.

ECRITURES = ("reserver", "deplacer", "annuler")


@pytest.fixture
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Le « maintenant » des deux façades, figé la veille des créneaux.

    Les routes REST et les outils MCP ne prennent pas d'`instant_reference` : sans
    cela, les dates en dur de ces tests se feraient refuser pour heure passée, et
    le refus se lirait comme un défaut de câblage.

    Non `autouse` : les tests du serveur réel, eux, datent leurs créneaux sur
    l'horloge de la machine et seraient refusés pour horizon dépassé.
    """
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)
    monkeypatch.setattr(api, "maintenant", lambda: MAINTENANT)


def espionner(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Retient la sonde reçue par chacune des trois opérations d'écriture."""
    prises: dict[str, list[Any]] = {nom: [] for nom in ECRITURES}
    for nom in ECRITURES:
        vraie = getattr(operations, nom)

        def espion(*args: Any, _nom: str = nom, _vraie: Any = vraie, **nommes: Any):
            prises[_nom].append(nommes.get("raccroche"))
            return _vraie(*args, **nommes)

        monkeypatch.setattr(operations, nom, espion)
    return prises


def exiger_des_sondes_vivantes(prises: dict[str, list[Any]], facade: str) -> None:
    """Chaque opération a reçu la sonde de la requête HTTP en cours.

    `__self__` et `__func__` plutôt qu'un simple « non nul » : une façade pourrait
    transmettre n'importe quel appelable — un `lambda: False`, un reste de double
    — et la garde serait alors branchée sur rien du tout.
    """
    for nom in ECRITURES:
        sondes = prises[nom]
        assert sondes, f"{facade} : {nom} n'a pas été appelée"
        sonde = sondes[0]
        assert sonde is not None, f"{facade} : {nom} est appelée sans sonde"
        assert isinstance(getattr(sonde, "__self__", None), Request), (
            f"{facade} : la sonde de {nom} n'est pas liée à une requête"
        )
        assert sonde.__func__ is Request.is_disconnected


@asynccontextmanager
async def ouvrir_rest(
    fabrique: async_sessionmaker[AsyncSession],
) -> AsyncIterator[httpx.AsyncClient]:
    app = creer_app(fabrique=fabrique, settings=reglages())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://rest.test",
            headers={"Authorization": PORTEUR},
        ) as appelant,
    ):
        yield appelant


@respx.mock
async def test_les_trois_routes_rest_transmettent_la_sonde(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    horloge_figee: None,
) -> None:
    """Réserver, déplacer, annuler : les trois routes, pas seulement la première."""
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    prises = espionner(monkeypatch)

    async with ouvrir_rest(sessions_independantes) as appelant:
        posee = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000009",
                "prenom": "Lea",
                "depart": FAUBOURG_DIT,
                "destination": REPUBLIQUE_DITE,
                "creneau": {
                    "debut": "2026-06-03T16:00:00",
                    "chauffeur_id": chauffeur_id,
                    "chauffeur_nom": "Karim",
                },
            },
        )
        assert posee.status_code == 201, posee.text
        course_id = posee.json()["course_id"]
        deplacee = await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": course_id,
                "telephone": "+33600000009",
                "nouvelle_heure": "2026-06-03T18:00:00",
            },
        )
        assert deplacee.status_code == 200, deplacee.text
        annulee = await appelant.post(
            "/courses/annulation",
            json={"course_id": course_id, "telephone": "+33600000009"},
        )
        assert annulee.status_code == 200, annulee.text

    exiger_des_sondes_vivantes(prises, "REST")


@respx.mock
async def test_les_trois_outils_mcp_transmettent_la_sonde(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    horloge_figee: None,
) -> None:
    """**C'est cette façade-ci qui sert en production**, depuis la story 5.2.

    Le premier jet de la story ne câblait que les routes REST. Le critère aurait
    alors été tenu par la porte que personne n'emprunte, et la course fantôme
    serait restée entière sur celle que Dograh appelle.
    """
    simuler_services()
    async with sessions_independantes() as session:
        session.add(Chauffeur(nom="Karim"))
        await session.commit()
    prises = espionner(monkeypatch)

    async with ouvrir_mcp(sessions_independantes) as session_mcp:
        catalogue = await session_mcp.list_tools()
        posee = await session_mcp.call_tool(
            "reserver_course",
            {
                "telephone": "0639987654",
                "prenom": "Alice",
                "depart": "12 rue du Faubourg Saint-Antoine Paris",
                "destination": "rue Armand Carrel Paris",
                "debut": "2026-06-03T16:00:00",
                "chauffeur_id": 1,
                "chauffeur_nom": "Karim",
            },
        )
        rendu = posee.structured_content or {}
        course = rendu.get("result", rendu)
        assert "course_id" in course, course
        course_id = course["course_id"]
        deplacee = await session_mcp.call_tool(
            "deplacer_course",
            {
                "course_id": course_id,
                "telephone": "0639987654",
                "nouvelle_heure": "2026-06-03T18:00:00",
            },
        )
        assert deplacee.is_error is False, deplacee
        annulee = await session_mcp.call_tool(
            "annuler_course",
            {"course_id": course_id, "telephone": "0639987654"},
        )
        assert annulee.is_error is False, annulee

    # Le contexte est **injecté par le SDK**, jamais demandé au client : il ne
    # doit apparaître dans aucun schéma publié, sinon les prompts de la story 5.2
    # décriraient un paramètre que l'agent n'a aucun moyen de fournir.
    publies = {
        outil.name: set((outil.input_schema or {}).get("properties", {}))
        for outil in catalogue.tools
    }
    assert not any("contexte" in champs for champs in publies.values()), publies

    exiger_des_sondes_vivantes(prises, "MCP")


@pytest.mark.parametrize(
    ("pose", "attendu"),
    [
        (None, "NoneType"),
        (object(), "object"),
    ],
    ids=["rien-attaché", "objet-inattendu"],
)
def test_un_transport_sans_requete_http_ne_donne_aucune_sonde(
    pose: object, attendu: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Un transport stdio n'a pas de connexion à surveiller, et c'est très bien.

    La question « l'appelant est-il parti ? » n'y veut rien dire, et y inventer
    une réponse ferait refuser des écritures parfaitement légitimes. Le contrôle
    de type est donc une garde, pas une précaution de style — sans lui, l'objet
    du transport, quel qu'il soit, serait appelé comme une sonde.

    **Mais ce désarmement doit se dire.** Rendre `None` en silence retire la
    garde de toute la story sans qu'aucun test ne rougisse : c'est ici que le
    contrôle se fait, pas dans un chemin que la suite exerce. Les deux formes que
    prend le désarmement sont éprouvées — rien d'attaché, cas documenté du
    transport stdio, et un objet d'un autre type, celui qu'un changement du SDK
    produirait —, et l'avertissement doit **nommer ce qu'il a reçu** : c'est la
    seule chose qui permette de distinguer les deux au dépouillement.
    """

    class ContexteSansHttp:
        request_context = SimpleNamespace(request=pose)

    caplog.set_level("WARNING", logger="taxi.mcp_server")

    assert mcp_server.raccroche_de(cast(Any, ContexteSansHttp())) is None

    lignes = [e.getMessage() for e in caplog.records if e.name == "taxi.mcp_server"]
    assert len(lignes) == 1, lignes
    assert "désarmée" in lignes[0]
    assert attendu in lignes[0], lignes[0]


def test_aucun_middleware_de_starlette_n_aveugle_la_sonde() -> None:
    """Le lien le plus fragile de la story, et il ne se voit nulle part ailleurs.

    `BaseHTTPMiddleware` réenveloppe le canal de réception dans une tâche à lui :
    `http.disconnect` n'atteint plus la requête que la route tient, et
    `is_disconnected` répond « toujours là » pour toujours. Mesuré sur un uvicorn
    réel — un middleware qui ne fait *rien d'autre* que relayer suffit à
    supprimer la garde entière.

    Rien ne relie donc ce choix au critère « aucune course fantôme » : quelqu'un
    ajoutera un `@app.middleware("http")` pour journaliser, pour compter, pour
    poser un en-tête, et la story tombera sans qu'un seul test rougisse — celui
    du serveur réel ne rougirait pas non plus, il n'irait simplement jamais
    jusqu'à la garde. D'où cette assertion structurelle, la seule qui parle du
    choix lui-même plutôt que de son effet.

    Ce n'est **pas** une interdiction générale : ce qui est interdit ici est
    d'en poser un devant les routes d'écriture. Un middleware ASGI pur — comme
    `GardeDuJeton`, converti pour cette raison précise — ne pose aucun problème.
    """
    app = creer_app(fabrique=None, settings=reglages())
    coupables = [
        couche.cls.__name__
        for couche in app.user_middleware
        if issubclass(couche.cls, BaseHTTPMiddleware)
    ]
    assert not coupables, (
        f"{coupables} dérive(nt) de BaseHTTPMiddleware, qui aveugle "
        "`Request.is_disconnected` et supprime la garde de la story 7.1"
    )


# Le nom que `_tracer` inscrit en base pour chaque outil. Écrit ici plutôt que
# dérivé du nom de l'outil : c'est la correspondance elle-même qu'on veut tenir,
# et un `outil.removesuffix("_course")` la reconstruirait au lieu de la vérifier.
OPERATION_TRACEE = {
    "reserver_course": "reserver",
    "deplacer_course": "deplacer",
    "annuler_course": "annuler",
}


@pytest.mark.parametrize(
    "outil", ["reserver_course", "deplacer_course", "annuler_course"]
)
@respx.mock
async def test_un_raccroche_par_mcp_rend_un_refus_et_non_une_erreur_du_sdk(
    outil: str,
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    horloge_figee: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ce que l'agent reçoit quand l'appelant est parti, sur la façade en service.

    `AppelRaccrocheError` n'est pas une `DicibleError` : sans rattrapage propre,
    elle échappe au `except` de l'outil et le SDK l'emballe en « Error executing
    tool reserver_course: … ». Le prompt ordonne de lire le motif tel quel — le
    client entendrait donc une phrase française précédée d'un préfixe anglais,
    et rien ne la distinguerait d'une panne. C'est précisément ce que le modèle
    `Refuse` existe pour éviter, et la façade REST avait reçu son gestionnaire
    dédié quand celle-ci n'avait rien.

    **Les trois outils d'écriture, et pas seulement le premier.** Le rattrapage
    est posé trois fois. Avant ce paramétrage, n'en éprouver qu'un laissait les
    deux autres rendre le préfixe anglais sans qu'un test rougisse : retirer
    celui de `deplacer_course` gardait la suite verte. Depuis, chaque rattrapage
    tue son seul cas — les trois mutations ont été jouées.

    La sonde est forcée à « parti » plutôt que jouée par une vraie coupure : ce
    test-ci porte sur **ce que la façade rend** une fois la garde déclenchée. Que
    la sonde bascule pour de bon sur ce transport est une autre question, et elle
    n'est pas tenue ici — c'est le point P04 du carnet de revue.

    Ce qu'il vérifie, et la seconde ligne est celle qui le distingue d'un test
    décoratif : le résultat n'est pas une erreur du SDK ; le refus est **celui de
    la panne** et non n'importe quelle `DicibleError` ; la course n'a pas bougé,
    ni en nombre ni en statut ni en heure ; une ligne de journal nomme l'outil ;
    et la base porte **une** entrée en échec, sans `course_id`, sous le nom
    d'opération attendu. Les deux dernières ne font pas double emploi : la ligne
    de journal dépend de la configuration de l'exploitant, la trace en base est
    le témoin durable.
    """
    simuler_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    avant = await etat(sessions_independantes, course_id)

    arguments: dict[str, Any] = {
        "reserver_course": {
            "telephone": "0639987654",
            "prenom": "Alice",
            "depart": "12 rue du Faubourg Saint-Antoine Paris",
            "destination": "rue Armand Carrel Paris",
            # Deux heures après la course déjà posée : sans cet écart, le
            # planning refuserait pour chevauchement et le test lirait ce
            # refus-là comme celui de la garde.
            "debut": "2026-06-03T18:00:00",
            "chauffeur_id": chauffeur_id,
            "chauffeur_nom": "Karim",
        },
        "deplacer_course": {
            "course_id": course_id,
            "telephone": "+33600000001",
            "nouvelle_heure": "2026-06-03T18:00:00",
        },
        "annuler_course": {
            "course_id": course_id,
            "telephone": "+33600000001",
        },
    }[outil]

    async def toujours_parti() -> bool:
        return True

    monkeypatch.setattr(mcp_server, "raccroche_de", lambda _contexte: toujours_parti)
    caplog.set_level("WARNING", logger="taxi.mcp_server")

    async with ouvrir_mcp(sessions_independantes) as session_mcp:
        resultat = await session_mcp.call_tool(outil, arguments)

    assert resultat.is_error is False
    rendu = structure(resultat)
    assert "refus" in rendu, rendu
    assert "Error executing tool" not in rendu["refus"]
    assert "course_id" not in rendu
    # **Le contenu du refus, et pas seulement sa présence.** Sans cette ligne, le
    # test passe sur n'importe quelle `DicibleError` — et il l'a fait : le
    # premier montage envoyait deux adresses que le double de la BAN rend au
    # même point, le planning refusait « le départ et la destination sont au
    # même endroit », la garde ne s'était jamais déclenchée, et les trois
    # assertions ci-dessus étaient vertes.
    assert rendu["refus"] == MESSAGE_PANNE, rendu

    # Rien n'a bougé : ni course de plus, ni statut, ni heure. C'est tout l'objet
    # de la garde, et les trois outils s'y mesurent de la même façon.
    assert await compter(sessions_independantes, Course) == 1
    assert await etat(sessions_independantes, course_id) == avant

    lignes = [e.getMessage() for e in caplog.records if e.name == "taxi.mcp_server"]
    assert any("raccroch" in ligne and outil in ligne for ligne in lignes), lignes

    # **La trace en base, et pas seulement la ligne de journal.** Celle-ci est
    # éphémère — elle dépend de la configuration du journal chez l'exploitant —,
    # celle-là est le témoin durable, et c'est elle que la façade REST asserte
    # sur le même événement. Mesuré avant de l'écrire : un raccroché laisse bien
    # une entrée, l'opération nommée et `succes` à faux.
    async with sessions_independantes() as session:
        traces = list(await session.scalars(select(EntreeJournal)))
    ecritures = [t for t in traces if not t.succes]
    assert len(ecritures) == 1, [(t.operation, t.succes) for t in traces]
    assert ecritures[0].course_id is None
    # **L'opération est assertée, pas seulement affichée.** Le second argument
    # d'un `assert` n'est évalué que sur échec : le mettre dans le message de la
    # ligne ci-dessus ne vérifie rien quand le test passe. Sans cette ligne,
    # intervertir les noms d'opération entre `deplacer_course` et
    # `annuler_course` laisse les trois paramétrages verts — mesuré —, et la
    # trace relue six mois plus tard nomme la mauvaise opération.
    assert ecritures[0].operation == OPERATION_TRACEE[outil]


# --- Le raccroché sur la façade MCP, prise coupée pour de bon ------------------


async def poignee_de_main_mcp(port: int) -> str:
    """Ouvre une session MCP par HTTP et rend son identifiant.

    À la main plutôt qu'avec le client du SDK : celui-ci tient la connexion et ne
    la lâche pas quand on le lui demande. Or c'est l'instant exact de la coupure
    que ce test doit choisir — le même motif que côté REST, où aucun client HTTP
    n'accepte d'abandonner une requête déjà envoyée.

    Deux appels : `initialize`, qui rend l'identifiant de session dans un
    en-tête, puis `notifications/initialized`, sans lequel le serveur refuse
    l'appel d'outil qui suit.
    """
    base = f"http://127.0.0.1:{port}{URL_MCP}"
    entetes = {
        "Authorization": PORTEUR,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        ouverte = await client.post(
            base,
            headers=entetes,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert ouverte.status_code == 200, ouverte.text
        session_id = ouverte.headers["mcp-session-id"]
        await client.post(
            base,
            headers={**entetes, "mcp-session-id": session_id},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
    return session_id


def appel_mcp_brut(chauffeur_id: int, port: int, session_id: str) -> bytes:
    """Un `tools/call` de `reserver_course`, tel qu'il part sur le fil.

    L'heure est calculée sur l'horloge de la machine, comme `corps_de_reservation`
    et pour la même raison mesurée : une date en dur se fait refuser pour heure
    passée dès le lendemain de son écriture, et le test lirait ce refus-là comme
    la garde. Ici l'erreur serait pire — la réponse partirait avant même
    d'atteindre OSRM, donc avant que la coupure ne puisse être placée.
    """
    debut = (datetime.now(UTC) + timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    corps = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "reserver_course",
                "arguments": {
                    "telephone": "0639987654",
                    "prenom": "Alice",
                    "depart": FAUBOURG_DIT,
                    "destination": REPUBLIQUE_DITE,
                    "debut": debut.strftime("%Y-%m-%dT%H:%M:%S"),
                    "chauffeur_id": chauffeur_id,
                    "chauffeur_nom": "Karim",
                },
            },
        }
    ).encode()
    entetes = (
        f"POST {URL_MCP} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: {PORTEUR}\r\n"
        f"Content-Type: application/json\r\n"
        f"Accept: application/json, text/event-stream\r\n"
        f"mcp-session-id: {session_id}\r\n"
        f"Content-Length: {len(corps)}\r\n"
        f"Connection: close\r\n\r\n"
    )
    return entetes.encode() + corps


@respx.mock
async def test_la_facade_mcp_ne_pose_rien_quand_l_appelant_raccroche(
    sessions_independantes: async_sessionmaker[AsyncSession],
    unused_tcp_port: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """**Le critère de la story, sur la porte que la production emprunte.**

    Le test voisin qui coupe une prise porte sur REST ; celui qui éprouve MCP
    force la sonde par un `monkeypatch`. Ni l'un ni l'autre ne disait ce qui
    était pourtant la question : `Request.is_disconnected` bascule-t-elle quand
    on coupe une prise **sur le transport Streamable HTTP**, qui consomme
    lui-même le canal ASGI et pourrait très bien ne jamais relayer
    `http.disconnect` jusqu'à la requête que l'outil tient ?

    La réponse est oui, et elle est mesurée ici. Elle ne se déduisait pas : la
    story 7.1 a justement découvert qu'un `BaseHTTPMiddleware` suffit à rendre la
    sonde aveugle sans qu'un seul test rougisse.

    **Le port est connu d'avance**, et il le faut : l'allowlist d'hôtes du
    transport MCP se construit sur `backend_port`, donc un port tiré au sort
    après le montage de l'application ferait rendre 421 avant même la lecture du
    jeton. La fixture `unused_tcp_port` le donne aux deux.

    La coupure est posée par un feu vert et non par une durée : OSRM ne rend la
    main qu'une fois la prise fermée, donc la requête est forcément encore en vol
    au moment du raccroché.
    """
    atteint = asyncio.Event()
    feu_vert = asyncio.Event()
    simuler_les_services(attendre=(atteint, feu_vert))
    respx.route(host="127.0.0.1").pass_through()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    caplog.set_level("WARNING", logger="taxi.mcp_server")

    async with serveur(
        sessions_independantes, port=unused_tcp_port, backend_port=unused_tcp_port
    ) as port:
        session_id = await poignee_de_main_mcp(port)
        lecteur, ecrivain = await asyncio.open_connection("127.0.0.1", port)
        ecrivain.write(appel_mcp_brut(chauffeur_id, port, session_id))
        await ecrivain.drain()
        # La requête est entrée dans OSRM : plus rien ne peut la faire aboutir
        # avant que le test le décide.
        await asyncio.wait_for(atteint.wait(), timeout=10)
        ecrivain.close()
        # Le temps que la boucle voie la fin de fil, comme côté REST.
        await asyncio.sleep(0.2)
        feu_vert.set()
        with suppress(Exception):
            await asyncio.wait_for(lecteur.read(), timeout=10)

    assert await compter(sessions_independantes, Course) == 0
    assert await compter(sessions_independantes, Client) == 0

    # La réponse part dans une prise fermée : les témoins observables sont la
    # trace en base et les deux lignes de journal, l'une du domaine, l'autre de
    # la façade. Aucune ne dépend de ce que le client reçoit.
    async with sessions_independantes() as session:
        traces = list(await session.scalars(select(EntreeJournal)))
    assert [(t.operation, t.succes) for t in traces] == [("reserver", False)]
    lignes = [e.getMessage() for e in caplog.records if e.name == "taxi.mcp_server"]
    assert any(
        "raccroch" in ligne and "reserver_course" in ligne for ligne in lignes
    ), lignes


# --- La propriété, et non la classe qui la porte ------------------------------


class EchecHorsDuDomaineError(AppelantPartiError):
    """Un membre d'`AppelantPartiError` qu'aucune façade ne connaît par son nom.

    Elle est déclarée ici, dans un fichier de tests, et c'est tout l'intérêt :
    aucun module de `taxi` ne peut l'avoir énumérée. Elle tient le rôle du module
    qui, demain, lèvera « l'appelant est parti » ailleurs que dans `operations`.

    Elle ne fait pas doublon avec les tests d'`AppelRaccrocheError` juste
    au-dessus : ceux-là éprouvent le comportement de la garde, celui-ci éprouve
    que les façades l'attrapent par la propriété. Les deux tombent sur des
    mutations différentes.
    """


# Le message du double, choisi distinct de celui que lève `_refuser_si_raccroche`
# — « L'appelant a raccroché avant l'écriture : cet appel de … n'a rien écrit. »
# C'est cette différence que les deux tests assertent, et elle n'est pas
# décorative : un 499, le message de panne et une ligne « raccroché » sont
# exactement ce qu'un **vrai** raccroché produit. Le jour où le `monkeypatch` ne
# prendrait plus — une façade important `reserver` par son nom plutôt que par son
# module —, les deux tests resteraient verts sans avoir rien éprouvé de la
# propriété. C'est le mode d'échec de P03, mesuré sur cet epic.
PARTI_D_AILLEURS = "l'appelant a quitté la ligne"


async def _partir_avant_l_ecriture(*_args: Any, **_nommes: Any) -> Any:
    """Remplace `operations.reserver` : l'appelant s'en va, rien n'est écrit."""
    raise EchecHorsDuDomaineError(PARTI_D_AILLEURS)


@respx.mock
async def test_la_facade_rest_relaie_la_propriete_et_pas_une_classe(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    horloge_figee: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Un appelant parti levé par un tiers ne devient pas une panne.

    Le gestionnaire était enregistré sur `operations.AppelRaccrocheError`, la
    classe du domaine. Tout autre membre de la propriété tombait donc dans
    `_sur_panne` : 500, trace `error`, et l'exploitant qui cherche un défaut là
    où un client a simplement raccroché.

    Ce que ce test tue, mesuré : ré-enregistrer le gestionnaire sur la classe du
    domaine fait tomber l'échec dans `_sur_panne`, qui écrit
    « Échec non dicible sur /courses » en `error` — le contraire exact de ce que
    la story veut — puis `ServerErrorMiddleware` relève l'exception. Sous
    `ASGITransport`, elle traverse donc le client de test avant qu'un code
    d'état soit lu, et c'est par là que le test meurt ; derrière uvicorn, le
    même chemin rend 500.

    L'assertion sur l'absence de `error` ne fait pas doublon pour autant : elle
    tient l'autre versant, un gestionnaire qui rendrait bien 499 tout en
    journalisant comme une panne. Elle ne s'exécute simplement pas sur la
    mutation ci-dessus, l'exception étant relevée avant.
    """
    simuler_les_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    monkeypatch.setattr(operations, "reserver", _partir_avant_l_ecriture)
    caplog.set_level("WARNING", logger="taxi.api")

    async with ouvrir_rest(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000021",
                "prenom": "Lea",
                "depart": FAUBOURG_DIT,
                "destination": REPUBLIQUE_DITE,
                "creneau": {
                    "debut": "2026-06-03T16:00:00",
                    "chauffeur_id": chauffeur_id,
                    "chauffeur_nom": "Karim",
                },
            },
        )

    # Aucun compte de courses ici, à la différence du test de bout en bout : le
    # double lève avant d'ouvrir une session, donc la base est vide quoi que
    # fasse la façade. L'assertion aurait été verte sur les deux mutations.
    assert reponse.status_code == APPELANT_PARTI, reponse.text
    assert reponse.json()["message"] == MESSAGE_PANNE

    lignes = [e for e in caplog.records if e.name == "taxi.api"]
    dits = [e.getMessage() for e in lignes]
    assert not [e for e in lignes if e.levelname == "ERROR"], dits
    # `PARTI_D_AILLEURS` et non « raccroché » : c'est ce qui distingue l'échec
    # levé par le double de celui qu'aurait levé la garde du domaine, et donc ce
    # qui empêche le test de passer sur un montage où le double n'a pas pris.
    assert any(("/courses" in d and PARTI_D_AILLEURS in d) for d in dits), dits


@respx.mock
async def test_la_facade_mcp_relaie_la_propriete_et_pas_une_classe(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    horloge_figee: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le même tiers, sur la façade que la production emprunte.

    Ses trois `except` nommaient `operations.AppelRaccrocheError` : un autre
    membre de la propriété repartait donc emballé par le SDK, « Error executing
    tool reserver_course: … », que le prompt fait lire tel quel. Le rattrapage
    par la propriété est ce qui referme les deux façades d'un seul coup.

    La ligne de journal est assertée sur le message du double, pour la raison
    dite à `PARTI_D_AILLEURS` : le refus rendu, lui, est le même mot pour mot
    que celui d'un vrai raccroché, et ne prouverait donc rien à lui seul.
    """
    simuler_services()
    chauffeur_id = await un_chauffeur(sessions_independantes)
    monkeypatch.setattr(operations, "reserver", _partir_avant_l_ecriture)
    caplog.set_level("WARNING", logger="taxi.mcp_server")

    async with ouvrir_mcp(sessions_independantes) as session_mcp:
        resultat = await session_mcp.call_tool(
            "reserver_course",
            {
                "telephone": "0639987654",
                "prenom": "Alice",
                "depart": "12 rue du Faubourg Saint-Antoine Paris",
                "destination": "rue Armand Carrel Paris",
                "debut": "2026-06-03T18:00:00",
                "chauffeur_id": chauffeur_id,
                "chauffeur_nom": "Karim",
            },
        )

    assert resultat.is_error is False
    rendu = structure(resultat)
    assert "Error executing tool" not in str(rendu), rendu
    assert rendu["refus"] == MESSAGE_PANNE, rendu

    dits = [e.getMessage() for e in caplog.records if e.name == "taxi.mcp_server"]
    assert any(("reserver_course" in d and PARTI_D_AILLEURS in d) for d in dits), dits
