"""L'exposition REST des cinq opérations.

Ce qui se vérifie ici n'est pas le planning — `test_operations.py` et
`test_planning.py` s'en chargent — mais la traduction : un corps JSON devient un
appel d'opération, un résultat devient un schéma déclaré, et un refus devient une
phrase qu'un agent vocal peut lire au client.

Les deux frontières que la façade porte en propre y ont chacune leurs tests :
celle des heures, où un instant sans fuseau se lit dans celui de la compagnie, et
celle des échecs, où `DicibleError` passe et tout le reste devient une panne
muette.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import httpx
import pytest
import respx
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from taxi import api, dependances, operations
from taxi.api import (
    JETON_PORTEUR,
    MESSAGE_DEMANDE_ILLISIBLE,
    MESSAGE_DEMANDE_INEXPLOITABLE,
    MESSAGE_NON_AUTHENTIFIE,
    MESSAGE_PANNE,
    creer_app,
)
from taxi.config import Settings
from taxi.models import Chauffeur, Client, Course, EntreeJournal, StatutCourse
from taxi.operations import (
    MESSAGE_CHAUFFEUR_INCONNU,
    MESSAGE_COURSE_INTROUVABLE,
    MESSAGE_MEME_ENDROIT,
    MESSAGE_PROPOSITION_INCOHERENTE,
    MESSAGE_REJEU_PERIME,
)
from taxi.trajets import MESSAGE_INDISPONIBLE, vider_cache

BAN = "https://ban.test"
RECHERCHE = f"{BAN}/search/"
OSRM = "https://osrm.test"
DEBUT_ROUTE = f"{OSRM}/route/v1/driving/"

# L'hôte du client de test. Il ne sort jamais : `respx` le laisse passer vers le
# transport ASGI, qui est l'application elle-même.
HOTE_API = "backend.test"

# Deux valeurs de montage pour les tests qui éprouvent un modèle de réponse sans
# passer par une route — leur contenu n'importe pas, seule leur forme compte.
ADRESSE_RENDUE = api.AdresseNormalisee(
    libelle="12 Rue du Faubourg Saint-Antoine 75012 Paris",
    code_postal="75012",
    ville="Paris",
    score=0.96,
    douteuse=False,
)
CRENEAU_RENDU = api.CreneauPropose(
    debut=datetime(2026, 6, 3, 16, 0, tzinfo=UTC),
    fin=datetime(2026, 6, 3, 16, 10, tzinfo=UTC),
    duree_s=600,
    chauffeur_id=1,
    chauffeur_nom="Karim",
)

BASTILLE = "12 rue du faubourg saint antoine paris"
GARE_DE_LYON = "place louis armand paris"

# Toute recherche part d'un « maintenant » fixe : sans lui, l'horizon de
# réservation glisse avec l'horloge de la machine et les tests deviennent datés.
MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)


def a(heure: int, minute: int = 0) -> datetime:
    """Instant UTC du 3 juin 2026 — Paris est alors à UTC+2."""
    return datetime(2026, 6, 3, heure, minute, tzinfo=UTC)


def heure_locale(heure: int, minute: int = 0, seconde: int = 0) -> str:
    """La même heure, telle que l'API la rend : locale, offset compris."""
    return f"2026-06-03T{heure:02d}:{minute:02d}:{seconde:02d}+02:00"


# Le jeton que l'API attend dans tous les tests, et l'en-tête qui le porte.
# Nommé plutôt que recopié : c'est la seule valeur dont un test d'authentification
# doit pouvoir montrer qu'elle n'apparaît nulle part ailleurs.
JETON = "jeton-de-test"
PORTEUR = {"Authorization": f"Bearer {JETON}"}


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": JETON,
        "ban_base_url": BAN,
        "osrm_base_url": OSRM,
        "marge_repositionnement_min": 5,
        "horizon_reservation_jours": 7,
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def correspondance(
    *,
    label: str,
    longitude: float,
    latitude: float,
    score: float = 0.96,
    granularite: str = "housenumber",
) -> dict[str, Any]:
    return {
        "type": "Feature",
        # La BAN suit GeoJSON : [longitude, latitude].
        "geometry": {"type": "Point", "coordinates": [longitude, latitude]},
        "properties": {
            "label": label,
            "score": score,
            "postcode": "75012",
            "city": "Paris",
            # « housenumber » est la valeur nominale : une adresse précise. Un
            # test la fait varier pour éprouver la règle du point de prise en
            # charge, qui ne regarde que ce champ-là.
            "type": granularite,
        },
    }


FAUBOURG = correspondance(
    label="12 Rue du Faubourg Saint-Antoine 75012 Paris",
    longitude=2.3757,
    latitude=48.8517,
)
ARMAND = correspondance(
    label="Place Louis Armand 75012 Paris", longitude=2.3743, latitude=48.8443
)


# Le même départ que `FAUBOURG`, au même endroit et sous le même libellé : seul
# le score change, et il passe sous le `ban_score_minimum` de 0,6. C'est la
# variable unique du test qui s'en sert.
FAUBOURG_DOUTEUX = correspondance(
    label="12 Rue du Faubourg Saint-Antoine 75012 Paris",
    longitude=2.3757,
    latitude=48.8517,
    score=0.45,
)


def _ban_rendant(depart: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    """Deux adresses distinctes, choisies sur le libellé demandé.

    Une réponse unique ferait tomber toutes les recherches sur
    `MESSAGE_MEME_ENDROIT` : le départ et la destination seraient au même point.

    Le départ est paramétré parce qu'un test fait varier sa qualité. Recopier
    l'aiguillage pour en changer un champ ferait deux versions à tenir, et la
    seconde divergerait au premier libellé ajouté ici.
    """

    def repondre(requete: httpx.Request) -> httpx.Response:
        demande = requete.url.params["q"].lower()
        trouvee = ARMAND if "armand" in demande else depart
        return httpx.Response(
            200, json={"type": "FeatureCollection", "features": [trouvee]}
        )

    return repondre


_reponse_ban = _ban_rendant(FAUBOURG)


def simuler_services(
    duree_s: float = 600.0,
    *,
    reponse_ban: Callable[[httpx.Request], httpx.Response] = _reponse_ban,
) -> respx.Route:
    """BAN et OSRM simulés, et l'application laissée joignable.

    `reponse_ban` se remplace plutôt que de se doubler par un second
    `respx.get` : une route posée après celle-ci sur la même URL prendrait le
    pas en restant vide, et le test échouerait sur une réponse illisible au lieu
    de ce qu'il interroge — le même piège que celui décrit ci-dessous pour OSRM.

    `assert_all_mocked` reste actif : une URL sortante que ces routes ne couvrent
    pas fait échouer le test au lieu de partir sur le réseau. L'hôte de l'API est
    déclaré en `pass_through` parce que `respx` intercepte tous les clients
    `httpx`, y compris celui qui parle au transport ASGI.

    Rend la route OSRM, pour les tests qui comptent les appels. La redemander par
    un second `respx.get` en poserait une nouvelle, vide, qui prendrait le pas
    sur celle-ci : le test échouerait alors sur une réponse illisible au lieu du
    compteur qu'il interroge.
    """
    respx.get(url__startswith=RECHERCHE).mock(side_effect=reponse_ban)
    itineraires = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [{"duration": duree_s, "distance": 2310.4, "legs": []}],
                "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
            },
        )
    )
    respx.route(host=HOTE_API).pass_through()
    return itineraires


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fige le « maintenant » que les opérations lisent faute d'instant fourni.

    L'API n'expose pas `instant_reference` : ce paramètre existe pour les tests
    des opérations, et une route qui se laisserait dicter l'heure courante par
    son appelant laisserait poser des courses dans le passé. C'est donc l'horloge
    du module qui est remplacée, et non le contrat de l'API.
    """
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)


@pytest.fixture
async def flotte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> list[int]:
    """Trois chauffeurs actifs, rendus par identifiant."""
    async with sessions_independantes() as session:
        chauffeurs = [Chauffeur(nom=nom) for nom in ("Karim", "Sonia", "Malik")]
        session.add_all(chauffeurs)
        await session.commit()
        return [chauffeur.id for chauffeur in chauffeurs]


@asynccontextmanager
async def ouvrir_api(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    remonter_les_pannes: bool = True,
    porteur: dict[str, str] | None = None,
    **surcharges: object,
) -> AsyncIterator[httpx.AsyncClient]:
    """Une application prête à recevoir, avec son cycle de vie déroulé.

    Le cycle de vie compte : c'est lui qui pose la fabrique, les réglages et le
    client HTTP dans l'état de l'application. Le transport ASGI de `httpx` ne le
    déroule pas de lui-même.

    `remonter_les_pannes` reprend `raise_app_exceptions` : Starlette relaie
    l'exception après avoir appelé le gestionnaire, ce qui empêche de lire la
    réponse qu'il a produite.

    `porteur` remplace l'en-tête d'authentification par défaut ; `{}` ouvre un
    client qui n'en porte aucun. Le passer ici et non à l'appel est ce qui rend
    le test honnête : `httpx` **fusionne** les en-têtes d'une requête avec ceux
    du client, si bien qu'un `headers={}` à l'appel ne retire rien et laisse
    partir le jeton par défaut. Mesuré — les six premiers tests « sans jeton »
    passaient un jeton valable et attendaient un 401.
    """
    app = creer_app(fabrique=fabrique, settings=reglages(**surcharges))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(
            app=app, raise_app_exceptions=remonter_les_pannes
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=f"http://{HOTE_API}",
            # Porté par défaut : tous les tests qui ne parlent pas
            # d'authentification décrivent un appelant en règle. Ceux qui en
            # parlent le remplacent ou le retirent, explicitement.
            headers=PORTEUR if porteur is None else porteur,
        ) as appelant:
            yield appelant


async def compter_courses(fabrique: async_sessionmaker[AsyncSession]) -> int:
    async with fabrique() as session:
        total = await session.scalar(select(func.count()).select_from(Course))
    return int(total or 0)


async def chercher_un_creneau(
    appelant: httpx.AsyncClient, *, heure: str = "2026-06-03T16:00:00"
) -> dict[str, Any]:
    """Rend la première proposition, telle que l'agent la recevrait."""
    trouve = await appelant.post(
        "/disponibilites",
        json={
            "depart": BASTILLE,
            "destination": GARE_DE_LYON,
            "heure_souhaitee": heure,
        },
    )
    assert trouve.status_code == 200, trouve.text
    propositions = trouve.json()["propositions"]
    assert propositions, trouve.text
    premiere: dict[str, Any] = propositions[0]
    return premiere


async def reserver_le_creneau(
    appelant: httpx.AsyncClient,
    creneau: dict[str, Any],
    *,
    telephone: str = "+33600000001",
    cle: str | None = None,
) -> httpx.Response:
    """Poste la réservation, la proposition étant recopiée telle quelle.

    C'est le contrat de la façade — le backend ne garde aucun état entre deux
    appels —, et la fabriquer à la main dans chaque test éprouverait un chemin
    que personne n'emprunte. La réponse est rendue brute : les tests de refus en
    ont besoin autant que ceux du cas nominal.
    """
    corps: dict[str, Any] = {
        "telephone": telephone,
        "prenom": "Léa",
        "depart": BASTILLE,
        "destination": GARE_DE_LYON,
        "creneau": creneau,
    }
    if cle is not None:
        corps["cle_idempotence"] = cle
    return await appelant.post("/courses", json=corps)


async def poser_une_course(
    appelant: httpx.AsyncClient,
    *,
    heure: str = "2026-06-03T16:00:00",
    telephone: str = "+33600000001",
) -> dict[str, Any]:
    """Enchaîne recherche puis réservation, comme l'agent le fera."""
    creneau = await chercher_un_creneau(appelant, heure=heure)
    pose = await reserver_le_creneau(appelant, creneau, telephone=telephone)
    assert pose.status_code == 201, pose.text
    resultat: dict[str, Any] = pose.json()
    return resultat


# --- Le critère d'acceptation : cinq opérations, un schéma par réponse -------


@respx.mock
async def test_la_recherche_rend_les_creneaux_et_les_adresses_normalisees(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """La réponse porte tout ce que l'agent doit dire : l'adresse et l'heure."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    charge = reponse.json()
    assert charge["depart"]["libelle"] == "12 Rue du Faubourg Saint-Antoine 75012 Paris"
    assert charge["depart"]["ville"] == "Paris"
    assert charge["depart"]["douteuse"] is False
    assert charge["destination"]["libelle"] == "Place Louis Armand 75012 Paris"
    assert charge["motif"] is None
    assert charge["propositions"] == [
        {
            "debut": heure_locale(16),
            "fin": heure_locale(16, 10),
            "duree_s": 600,
            "chauffeur_id": flotte[0],
            "chauffeur_nom": "Karim",
        }
    ]
    # Les coordonnées ne sortent pas : l'agent n'en fait rien, et aucune route
    # n'en accepte en retour.
    assert "latitude" not in charge["depart"]


@pytest.mark.parametrize(
    ("propositions", "motif"),
    [
        ([], None),
        ([CRENEAU_RENDU], "Aucun chauffeur n'est en service."),
        # Les deux couples à motif vide, et c'est sur eux que tout se joue : le
        # domaine y est **asymétrique** — `motif is not None` pour le premier
        # refus, la véracité pour le second. Sans ces deux cas, une condition
        # condensée passe le test en divergeant du domaine. Mesuré : avec
        # `bool(propositions) == bool(motif)`, `([], "")` devient accepté ici et
        # refusé par `Disponibilites`.
        ([], ""),
        ([CRENEAU_RENDU], ""),
    ],
    ids=["ni l'un ni l'autre", "les deux", "motif vide seul", "motif vide et créneau"],
)
def test_la_reponse_de_recherche_refuse_le_couple_que_le_domaine_interdit(
    propositions: list[Any], motif: str | None
) -> None:
    """Le contrat publié doit valoir le contrat tenu.

    `Disponibilites` rend le couple `([], None)` irreprésentable côté domaine —
    l'agent n'aurait rien à dire au client. Le modèle de réponse en reproduisait
    la forme sans la règle : le schéma OpenAPI annonçait une liste possiblement
    vide **et** un motif possiblement nul, un état que le backend ne produit
    jamais. Or c'est ce schéma que les prompts de l'agent lisent.

    Éprouvé sur le modèle et non à travers une route : aucune route ne peut
    produire ces couples, puisque `Disponibilites` les refuse en amont. C'est
    exactement pourquoi le modèle mentait sans que rien ne tombe.
    """
    with pytest.raises(ValidationError):
        api.DisponibilitesRendues(
            depart=ADRESSE_RENDUE,
            destination=ADRESSE_RENDUE,
            propositions=propositions,
            motif=motif,
        )


@respx.mock
async def test_une_adresse_sous_le_seuil_est_rendue_douteuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`douteuse`, `score` et `code_postal` n'étaient tuables par rien.

    La seule assertion qui les concernait était `douteuse is False`, qui passe
    aussi bien sur un `douteuse=False` écrit en dur ; `score` et `code_postal`
    n'étaient assertés nulle part. Or `douteuse` est le champ dont la story 4.3
    fait sa condition — sous le seuil, l'agent doit réclamer le code postal au
    lieu de faire répéter la même phrase.

    Une seule variable : le score du départ, 0,45 contre le `ban_score_minimum`
    de 0,6. Le libellé et les coordonnées sont ceux de `FAUBOURG`, et la
    destination reste au score nominal — c'est elle qui établit que le verdict
    suit le score de chaque adresse et non un état partagé par la réponse.

    Sans `flotte` : la recherche rend ses adresses normalisées qu'il y ait un
    chauffeur ou non, et poser la fixture laisserait croire que le verdict
    dépend du planning. Vérifié en la retirant — le test passe à l'identique.
    """
    simuler_services(reponse_ban=_ban_rendant(FAUBOURG_DOUTEUX))

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    charge = reponse.json()
    assert charge["depart"]["douteuse"] is True
    assert charge["depart"]["score"] == 0.45
    # Distinct de `ville`, qui vaut « Paris » : une inversion des deux champs
    # ferait tomber cette ligne.
    assert charge["depart"]["code_postal"] == "75012"
    assert charge["destination"]["douteuse"] is False
    assert charge["destination"]["score"] == 0.96


@respx.mock
async def test_la_fin_proposee_s_accorde_avec_la_duree_annoncee(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """OSRM rend des fractions de seconde ; la réponse n'a pas le droit d'en avoir.

    Relevé sur le service public : 150,3 s pour un trajet parisien. Rendre
    `duree_s: 150` avec une fin à `14:02:30.300000` fait une réponse qui se
    contredit — l'agent qui calcule l'arrivée depuis la durée et celui qui lit la
    fin n'annoncent pas la même heure au client. Les autres tests simulaient une
    durée ronde et ne pouvaient pas le voir.
    """
    simuler_services(150.3)

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)

    assert creneau["duree_s"] == 150
    assert creneau["debut"] == heure_locale(16)
    assert creneau["fin"] == heure_locale(16, 2, 30)
    assert "." not in creneau["fin"]


@respx.mock
async def test_la_recherche_sans_creneau_rend_le_motif_a_dire(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Liste vide et motif : l'agent a toujours quelque chose à répondre."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["propositions"] == []
    assert reponse.json()["motif"] == "Aucun chauffeur n'est en service en ce moment."


@respx.mock
async def test_la_recherche_sur_un_planning_sature_nomme_la_plage_balayee(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """L'autre motif — celui d'un planning plein — ne traversait pas la façade.

    Le test ci-dessus omet la fixture `flotte` : il éprouve une **base vide**,
    dont le motif est « Aucun chauffeur n'est en service en ce moment. », rendu
    avant tout balayage. Le cas de la story est l'autre : des chauffeurs en
    service, tous occupés, et une phrase qui nomme la plage réellement essayée.
    Les deux sortent de deux lignes différentes d'`operations.py`, et une seule
    était éprouvée à travers l'API — remplacer la seconde par la première ne
    faisait rien tomber.

    Une seule variable par rapport au cas nominal : le planning. Mêmes adresses,
    même heure, même flotte — chaque chauffeur porte une course qui recouvre les
    deux heures balayées, de sorte qu'aucun des neuf candidats ne tienne.

    Ce que ce test n'établit pas : la règle de conflit, qui vit dans
    `planning.py` et y a ses tests, ni le découpage des candidats. Il tient que
    la phrase du refus vide arrive telle quelle dans le corps JSON, et laquelle
    des deux.
    """
    simuler_services()

    depart_longitude, depart_latitude = FAUBOURG["geometry"]["coordinates"]
    arrivee_longitude, arrivee_latitude = ARMAND["geometry"]["coordinates"]
    async with sessions_independantes() as session:
        client = Client(telephone="+33600000009", prenom="Témoin")
        session.add(client)
        await session.flush()
        for chauffeur_id in flotte:
            session.add(
                Course(
                    client_id=client.id,
                    chauffeur_id=chauffeur_id,
                    depart=BASTILLE,
                    depart_latitude=depart_latitude,
                    depart_longitude=depart_longitude,
                    destination=GARE_DE_LYON,
                    destination_latitude=arrivee_latitude,
                    destination_longitude=arrivee_longitude,
                    # De 15 h 30 à 18 h 30 locales : la fenêtre de recherche
                    # entière est recouverte, premier et dernier candidat compris.
                    debut=a(13, 30),
                    duree_trajet_s=3 * 3600,
                )
            )
        await session.commit()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["propositions"] == []
    assert (
        reponse.json()["motif"]
        == "Aucun chauffeur n'est libre entre 16 heures et 18 heures."
    )


@respx.mock
async def test_la_reservation_rend_la_course_posee(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)

    assert posee["debut"] == heure_locale(16)
    assert posee["fin"] == heure_locale(16, 10)
    assert posee["duree_s"] == 600
    assert posee["chauffeur_id"] == flotte[0]
    assert posee["chauffeur_nom"] == "Karim"
    assert await compter_courses(sessions_independantes) == 1


@respx.mock
async def test_la_recherche_de_courses_rend_celles_du_numero(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le numéro voyage dans le corps, jamais dans l'URL."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json() == {
        "courses": [
            {
                "course_id": posee["course_id"],
                "debut": heure_locale(16),
                "fin": heure_locale(16, 10),
                "duree_s": 600,
                "depart": "12 Rue du Faubourg Saint-Antoine 75012 Paris",
                "destination": "Place Louis Armand 75012 Paris",
                "chauffeur_nom": "Karim",
            }
        ]
    }


@respx.mock
async def test_un_numero_inconnu_rend_une_liste_vide_et_non_une_erreur(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33699999999"}
        )

    assert reponse.status_code == 200
    assert reponse.json() == {"courses": []}


@respx.mock
async def test_le_deplacement_rend_l_ancien_et_le_nouveau_debut(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """L'agent oppose les deux heures : « votre course de 16 h passe à 17 h »."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": posee["course_id"],
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T17:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json() == {
        "course_id": posee["course_id"],
        "ancien_debut": heure_locale(16),
        "debut": heure_locale(17),
        "fin": heure_locale(17, 10),
        "duree_s": 600,
        "chauffeur_id": flotte[0],
        "chauffeur_nom": "Karim",
    }


@respx.mock
async def test_l_annulation_libere_le_creneau_et_se_redit_a_l_identique(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Annuler deux fois réussit deux fois, et le créneau est reproposé.

    Le statut en base ne suffit pas à établir le critère de la story 2.5 : ce qui
    compte est que la recherche repropose l'horaire. Un `annuler` qui basculerait
    le statut sans que la règle de conflit cesse de compter la course comme
    occupante laisserait ce test vert sans le second appel à `/disponibilites`.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        premiere = await appelant.post(
            "/courses/annulation",
            json={"course_id": posee["course_id"], "telephone": "+33600000001"},
        )
        seconde = await appelant.post(
            "/courses/annulation",
            json={"course_id": posee["course_id"], "telephone": "+33600000001"},
        )
        rendu = await chercher_un_creneau(appelant)

    assert premiere.status_code == 200, premiere.text
    assert premiere.json()["deja_annulee"] is False
    assert premiere.json()["debut"] == heure_locale(16)
    assert seconde.status_code == 200
    assert seconde.json()["deja_annulee"] is True

    # Le créneau de 16 h est de nouveau proposé, et par le chauffeur qui l'a
    # rendu : c'est bien celui-là qui a été libéré.
    assert rendu["debut"] == heure_locale(16)
    assert rendu["chauffeur_id"] == posee["chauffeur_id"]

    async with sessions_independantes() as session:
        course = await session.get(Course, posee["course_id"])
        assert course is not None
        assert course.statut is StatutCourse.ANNULEE


@respx.mock
async def test_l_annulation_rend_la_course_entiere_et_pas_seulement_son_debut(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """`CourseAnnulee` n'était assertie que sur `deja_annulee` et `debut`.

    `fin`, `duree_s`, `chauffeur_id` et `chauffeur_nom` n'étaient tuables par
    rien : les remplacer par une valeur fausse dans `CourseAnnulee.depuis`
    laissait la suite verte, alors que `CourseDeplacee` et `CourseAVenir` sont
    couvertes par égalité de dictionnaire complet. L'égalité est ce qui compte
    ici — elle tombe aussi sur un champ ajouté que personne n'aurait déclaré,
    et c'est le document dont l'agent tire ses signatures d'outils.

    Le chauffeur est celui de la réservation, et il est relu depuis la réponse
    posée plutôt que recopié de `flotte` : ce que le test tient, c'est que
    l'annulation redit **la même course**, pas qu'elle nomme le premier
    chauffeur de la base.

    Ce que ce test n'établit pas : la libération du créneau ni le second appel,
    qui ont leur test juste au-dessus. Une seule variable ici, la forme de la
    réponse.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": posee["course_id"], "telephone": "+33600000001"},
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json() == {
        "course_id": posee["course_id"],
        "debut": heure_locale(16),
        "fin": heure_locale(16, 10),
        "duree_s": 600,
        "chauffeur_id": posee["chauffeur_id"],
        "chauffeur_nom": posee["chauffeur_nom"],
        "deja_annulee": False,
    }


async def test_les_cinq_operations_ont_un_schema_declare(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le critère « schéma déclaré » se lit dans le document OpenAPI.

    Il n'est pas décoratif : c'est de lui que Dograh dérive la signature des
    outils qu'il appelle, et un champ absent du schéma est un champ que l'agent
    ne saura pas remplir.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.get("/openapi.json")

    assert reponse.status_code == 200
    schema = reponse.json()
    assert set(schema["paths"]) == {
        "/disponibilites",
        "/courses",
        "/courses/recherche",
        "/courses/deplacement",
        "/courses/annulation",
        # Sixième chemin, et non sixième opération : il ne lit ni n'écrit rien
        # du domaine, il rend l'horloge. Il est là parce que l'agent vocal n'a
        # aucun autre moyen de savoir quel jour on est.
        "/maintenant",
        # Les deux du pont Google (lot 6), et l'agent vocal n'en appelle aucune :
        # la première s'adresse à l'exploitant, la seconde au navigateur d'un
        # chauffeur. Elles figurent quand même au document, parce que le
        # document décrit l'API et non le seul agent — et parce que les
        # découvrir ici est ce qui obligerait à se demander pourquoi, le jour où
        # quelqu'un les ajouterait sans le dire.
        "/google/autorisation",
        "/google/callback",
    }
    reponses_reservation = schema["paths"]["/courses"]["post"]["responses"]
    assert "201" in reponses_reservation
    assert "409" in reponses_reservation
    modeles = schema["components"]["schemas"]
    assert set(modeles["CourseReservee"]["properties"]) == {
        "course_id",
        "debut",
        "fin",
        "duree_s",
        "chauffeur_id",
        "chauffeur_nom",
    }
    assert modeles["Refus"]["properties"]["message"]["type"] == "string"


@respx.mock
async def test_la_facade_demande_la_precision_pour_le_depart_seulement(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """C'est la façade qui sait lequel des deux bouts est le point de rendez-vous.

    `rechercher_adresse` ne peut pas le deviner : elle voit deux libellés. Le
    drapeau `prise_en_charge` est donc posé ici, et ce test est le seul endroit
    qui vérifie qu'il l'est. Sans lui, le retirer de la route ne cassait rien —
    mesuré : les 540 tests restaient verts, alors que la garde de la story 4.3
    avait disparu.

    Le montage rend la MÊME voie pour les deux adresses, à un score excellent :
    seule leur place dans la course les distingue. Une rue entière n'est pas un
    endroit où attendre quelqu'un ; c'en est un où le déposer.
    """
    voie = correspondance(
        label="Rue du Faubourg Saint-Antoine 75011 Paris",
        longitude=2.3757,
        latitude=48.8517,
        score=0.98,
        granularite="street",
    )
    simuler_services(reponse_ban=_ban_rendant(voie))

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 200, reponse.text
    corps = reponse.json()
    assert corps["depart"]["douteuse"] is True
    assert corps["destination"]["douteuse"] is False


@respx.mock
async def test_maintenant_rend_l_heure_de_la_compagnie_pas_l_utc(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L'instant est choisi pour que les deux fuseaux ne soient pas le même jour.

    23 h 30 UTC le 11 août, c'est 1 h 30 le 12 à Paris. Une route qui rendrait
    l'UTC dirait « mardi 11 » — et l'agent, qui ne sait rien d'autre, résoudrait
    « demain » sur un jour de retard. C'est tout l'intérêt de la route : une
    seule horloge, celle que le client a en tête.
    """
    monkeypatch.setattr(
        api, "maintenant", lambda: datetime(2026, 8, 11, 23, 30, tzinfo=UTC)
    )

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.get("/maintenant")

    assert reponse.status_code == 200, reponse.text
    assert reponse.json() == {
        "date": "2026-08-12",
        "heure": "01:30",
        "jour_semaine": "mercredi",
        # Sept jours plus loin, la borne que la recherche fait respecter. Elle
        # porte son heure : la garde est un instant, pas une journée.
        "horizon_maximum": "2026-08-19",
        "horizon_maximum_heure": "01:30",
    }


@respx.mock
@pytest.mark.parametrize(
    "fige",
    [
        datetime(2026, 6, 3, 11, 37, tzinfo=UTC),
        datetime(2026, 10, 20, 11, 37, tzinfo=UTC),
        datetime(2027, 3, 25, 11, 37, tzinfo=UTC),
    ],
    ids=["hors-bascule", "recul-d-automne", "avance-de-printemps"],
)
async def test_l_horizon_annonce_est_celui_que_la_recherche_accepte(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
    monkeypatch: pytest.MonkeyPatch,
    fige: datetime,
) -> None:
    """Ce que `/maintenant` promet, `/disponibilites` doit le tenir.

    Le premier jet ne rendait que la date de l'horizon, et la promesse était
    fausse d'une journée : à 13 h 37, il annonçait « jusqu'au 18 août » alors que
    la garde s'arrête au 18 à 13 h 37. Une demande le 18 au soir était refusée
    après avoir été dite possible.

    L'heure de l'après-midi est choisie exprès : à minuit, date et instant
    coïncideraient et le défaut ne se verrait pas.

    **Les deux horloges sont gelées, et il le faut.** `api` et `operations`
    importent chacun `maintenant` : n'en geler qu'une fait comparer l'horizon
    annoncé par la première à la garde appliquée par la seconde, sur deux instants
    sans rapport. Le premier jet de ce test ne gelait que celle d'`api` et
    échouait sur un refus qui ne prouvait rien.

    **Les deux dates de bascule viennent du point 3 du carnet E1**, et sans elles
    ce test ne pouvait pas voir le défaut : la façade additionnait les sept jours
    sur un instant **déjà converti** en heure de la compagnie, soit de
    l'arithmétique en heure murale, quand le domaine les ajoute en UTC. Les deux
    ne divergent qu'à un changement d'heure — le 3 juin, elles donnent le même
    instant à la seconde près. Mesuré : le 20 octobre à midi UTC, la façade
    annonçait une borne à 14 h là où la garde refusait au-delà de 13 h, une heure
    de fausse promesse ; le 25 mars, l'écart joue en sens inverse et coûte une
    heure de créneaux qui étaient acceptables.
    """
    simuler_services()
    monkeypatch.setattr(api, "maintenant", lambda: fige)
    monkeypatch.setattr(operations, "maintenant", lambda: fige)

    async with ouvrir_api(sessions_independantes) as appelant:
        horloge = (await appelant.get("/maintenant")).json()
        # Reconstruit par arithmétique de date et non par découpage de chaîne :
        # « 23:59 » plus une minute donnait « 23:60 », refusé par la validation
        # du corps. Le test tombait alors sur un 422 au lieu de la garde, et
        # aurait signalé un défaut qui n'était pas celui qu'il vise.
        limite = datetime.fromisoformat(
            f"{horloge['horizon_maximum']}T{horloge['horizon_maximum_heure']}:00"
        )
        reponses = [
            await appelant.post(
                "/disponibilites",
                json={
                    "depart": BASTILLE,
                    "destination": GARE_DE_LYON,
                    "heure_souhaitee": instant.isoformat(),
                },
            )
            for instant in (limite, limite + timedelta(minutes=1))
        ]

    accepte, au_dela = reponses
    assert accepte.status_code == 200, accepte.text
    # Une minute plus tard, la garde refuse : c'est ce qui prouve que la borne
    # annoncée est exactement la borne appliquée, et non une journée entière.
    assert au_dela.status_code == 409, au_dela.text
    assert "7 jours" in au_dela.json()["message"]


@respx.mock
async def test_maintenant_ne_laisse_aucune_trace_au_journal(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le journal sert à rejouer une conversation ; lire l'horloge n'en fait pas partie.

    La décision est écrite dans la route ; sans ce test, l'y brancher un jour
    passerait inaperçu et noierait les invocations qui comptent.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        assert (await appelant.get("/maintenant")).status_code == 200

    assert await lire_journal(sessions_independantes) == []


# Les cinq opérations et le code qu'elles rendent lorsqu'elles aboutissent. La
# liste des chemins est écrite à la main, comme `ROUTES` plus bas : c'est
# `test_les_cinq_operations_ont_un_schema_declare` qui la confronte à ce que
# l'application expose réellement.
OPERATIONS_ET_SUCCES = {
    "/disponibilites": "200",
    "/courses": "201",
    "/courses/recherche": "200",
    "/courses/deplacement": "200",
    "/courses/annulation": "200",
}


@pytest.mark.parametrize(
    ("chemin", "succes"), sorted(OPERATIONS_ET_SUCCES.items()), ids=lambda v: str(v)
)
async def test_chaque_operation_declare_ses_refus_autant_que_son_succes(
    sessions_independantes: async_sessionmaker[AsyncSession],
    chemin: str,
    succes: str,
) -> None:
    """Deux routes sur cinq n'avaient aucune assertion de schéma.

    `test_les_cinq_operations_ont_un_schema_declare` ne lit les `responses` que
    de `/courses`, et `test_le_schema_declare_le_jeton_qu_il_faut_presenter` ne
    boucle que sur trois chemins : retirer `responses=REPONSES_REFUS` du
    déplacement ou de l'annulation ne faisait rien tomber. Or c'est de ce
    document que l'agent vocal dérive la signature de ses outils, et un code
    d'échec absent du schéma est un code qu'il ne saura pas traiter.

    **L'égalité, et non l'inclusion.** Le 422 est le seul des quatre que FastAPI
    déclare de lui-même, du fait de la validation du corps : une assertion qui se
    contenterait de le chercher passerait sur une route dépouillée de ses
    `responses`. Ce qui discrimine est l'ensemble complet — 401, 409, 422, 500,
    et le succès propre à la route.

    Ce que ce test n'établit pas : que ces codes soient ceux que la route rend
    vraiment. Chacun a son test de comportement ailleurs dans ce fichier ; ici on
    tient la déclaration, qui peut diverger de l'implémentation sans que rien ne
    l'empêche.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        schema = (await appelant.get("/openapi.json")).json()

    assert set(schema["paths"][chemin]["post"]["responses"]) == {
        succes,
        "401",
        "409",
        "422",
        "500",
    }


# --- Les refus : une phrase à lire, jamais une trace -------------------------


@respx.mock
async def test_un_deplacement_en_conflit_rend_le_motif_a_lire_au_client(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """C'est le message de la story 2.4 qui doit ressortir, tel quel.

    La course de 16 h qu'on pousse à 16 h 50 finirait à 17 h ; Karim doit être à
    17 h 05 sur une autre course, à dix minutes de route plus cinq de tampon. Le
    refus nomme le chauffeur, l'heure suivante et les minutes qui manquent.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        async with sessions_independantes() as session:
            course = await session.get(Course, posee["course_id"])
            assert course is not None
            session.add(
                Course(
                    client_id=course.client_id,
                    chauffeur_id=course.chauffeur_id,
                    depart=course.destination,
                    depart_latitude=course.destination_latitude,
                    depart_longitude=course.destination_longitude,
                    destination=course.depart,
                    destination_latitude=course.depart_latitude,
                    destination_longitude=course.depart_longitude,
                    debut=a(15, 5),
                    duree_trajet_s=600,
                )
            )
            await session.commit()

        reponse = await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": posee["course_id"],
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T16:50:00",
            },
        )

    assert reponse.status_code == 409, reponse.text
    message = reponse.json()["message"]
    assert "Karim" in message
    assert "minute" in message
    # Une phrase, pas une trace : ni nom de classe, ni pile d'appels.
    assert "Error" not in message
    assert reponse.json().keys() == {"message"}


@respx.mock
async def test_une_course_inconnue_est_un_refus_et_non_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": 4242, "telephone": "+33600000001"},
        )

    assert reponse.status_code == 409
    assert reponse.json() == {"message": MESSAGE_COURSE_INTROUVABLE}


@respx.mock
@pytest.mark.parametrize(
    ("chemin", "corps"),
    [
        ("deplacement", {"nouvelle_heure": "2026-06-03T17:00:00"}),
        ("annulation", {}),
    ],
    ids=["deplacement", "annulation"],
)
async def test_la_course_d_un_autre_numero_est_introuvable_par_la_route(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
    chemin: str,
    corps: dict[str, Any],
) -> None:
    """La garde de propriété (4.0) traverse la façade sans se reformuler.

    Même code et même message que la course inconnue du test précédent : côté
    REST aussi, les deux refus sont indiscernables. Un 403 les séparerait — et un
    403 sur un identifiant qu'on énumère dit « celle-ci existe ».
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            f"/courses/{chemin}",
            json={
                "course_id": posee["course_id"],
                "telephone": "+33699999999",
                **corps,
            },
        )

    assert reponse.status_code == 409, reponse.text
    assert reponse.json() == {"message": MESSAGE_COURSE_INTROUVABLE}


@respx.mock
@pytest.mark.parametrize(
    ("chemin", "corps"),
    [
        ("deplacement", {"nouvelle_heure": "2026-06-03T17:00:00"}),
        ("annulation", {}),
    ],
    ids=["deplacement", "annulation"],
)
async def test_les_deux_routes_exigent_le_numero(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
    chemin: str,
    corps: dict[str, Any],
) -> None:
    """Sans numéro, la demande est inexploitable — pas servie sans garde.

    Le champ est obligatoire dans le corps : s'il devenait optionnel, l'omettre
    suffirait à contourner la propriété, et c'est le seul contournement qui ne
    demande pas même de connaître un autre numéro.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            f"/courses/{chemin}", json={"course_id": posee["course_id"], **corps}
        )

    assert reponse.status_code == 422, reponse.text
    assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


@respx.mock
@pytest.mark.parametrize(
    ("chemin", "corps"),
    [
        ("deplacement", {"nouvelle_heure": "2026-06-03T17:00:00"}),
        ("annulation", {}),
    ],
    ids=["deplacement", "annulation"],
)
async def test_les_deux_routes_exigent_la_course(
    sessions_independantes: async_sessionmaker[AsyncSession],
    chemin: str,
    corps: dict[str, Any],
) -> None:
    """`course_id` a quitté le chemin ; il faut donc que le corps l'exige.

    Tant qu'il était un segment d'URL, l'omettre rendait 404 sans rien coder.
    Dans le corps, c'est Pydantic qui le tient : rendu optionnel, il vaudrait
    `None`, et tous les autres tests continueraient de passer puisqu'ils le
    fournissent tous. C'est la garde que le déménagement a créée.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            f"/courses/{chemin}", json={"telephone": "+33600000001", **corps}
        )

    assert reponse.status_code == 422, reponse.text
    assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


@respx.mock
@pytest.mark.parametrize(
    ("ecriture", "attendu"),
    [
        ("0600000001", 200),
        ("+33 (0)6 00 00 00 01", 200),
        ("0033 (0)6 00 00 00 01", 422),
    ],
    ids=["national", "orne-vingt-caracteres", "orne-vingt-et-un"],
)
async def test_la_facade_borne_le_telephone_avant_de_le_normaliser(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
    ecriture: str,
    attendu: int,
) -> None:
    """La normalisation du domaine vue depuis la seule porte qu'emprunte l'agent.

    `test_toutes_les_ecritures_d_un_numero_retrouvent_la_meme_course` appelle
    `retrouver_courses` directement et ne dit donc rien de ce que la façade
    laisse passer. Or elle borne avant de transmettre : `Telephone` vaut au plus
    `LONGUEUR_TELEPHONE`, soit 20 caractères, **ornements compris** — c'est la
    largeur de la colonne, et `Chauffeur.telephone` la partage.

    Les trois cas désignent le même numéro et la borne tombe entre les deux
    derniers : `+33 (0)6 00 00 00 01` fait exactement 20 et passe,
    `0033 (0)6 00 00 00 01` fait 21 et n'atteint jamais `_numero_valide`. La
    garantie « toutes les écritures désignent le même client » vaut donc à
    l'intérieur de cette borne, et le dire est le seul moyen qu'elle ne se lise
    pas comme sans limite.

    Sans conséquence pour l'agent, qui envoie `+33` suivi de neuf chiffres, soit
    douze caractères. Relever la borne demanderait de toucher la colonne.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": ecriture}
        )

    assert reponse.status_code == attendu, reponse.text
    if attendu == 200:
        assert [c["course_id"] for c in reponse.json()["courses"]] == [
            posee["course_id"]
        ]
    else:
        assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


@respx.mock
async def test_un_chauffeur_invente_est_un_refus_et_non_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """La proposition revient de l'extérieur : son identifiant peut être faux.

    Sans le refus dicible posé au lot 3, cette réservation rendait 500 — une
    panne annoncée au client alors que le planning va très bien.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000001",
                "prenom": "Léa",
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "creneau": {
                    "debut": "2026-06-03T16:00:00",
                    "chauffeur_id": 9999,
                    "chauffeur_nom": "Personne",
                },
            },
        )

    assert reponse.status_code == 409, reponse.text
    assert reponse.json() == {"message": MESSAGE_CHAUFFEUR_INCONNU}
    assert await compter_courses(sessions_independantes) == 0


@respx.mock
async def test_un_nom_qui_contredit_l_identifiant_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """L'agent a annoncé un chauffeur au client : c'est celui-là qui doit rouler.

    Une proposition recopiée d'une autre recherche porte un couple incohérent.
    Sans ce refus, la course partait chez Sonia après un « ce sera Karim » — la
    réponse rendant le nom lu en base, personne n'avait de quoi s'en apercevoir.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        assert creneau["chauffeur_nom"] == "Karim"
        creneau["chauffeur_id"] = flotte[1]
        reponse = await reserver_le_creneau(appelant, creneau)

    assert reponse.status_code == 409, reponse.text
    assert reponse.json() == {"message": MESSAGE_PROPOSITION_INCOHERENTE}
    assert await compter_courses(sessions_independantes) == 0


@respx.mock
async def test_un_rejeu_ne_demande_rien_a_osrm(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le rejeu rend la course mémorisée sans mesurer quoi que ce soit.

    La ligne a coupé avant que la réponse arrive, l'agent rejoue. Si la durée
    était mesurée avant le contrôle de rejeu, un OSRM indisponible à cet instant
    ferait répondre « le service d'itinéraire ne répond pas » à propos d'une
    course qui est au planning — un refus sur une réservation qui a abouti,
    c'est-à-dire la réponse trompeuse que la clé existe pour supprimer.

    Le compteur est ce qui l'établit : le cache de `trajets.py` masquerait la
    différence si l'on se contentait de regarder la réponse.
    """
    itineraires = simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        assert premiere.status_code == 201, premiere.text
        # Le cache est vidé comme le ferait un redémarrage entre les deux appels
        # — le cas d'usage même du rejeu. Sans cela, la mesure serait gratuite et
        # le compteur ne dirait rien.
        vider_cache()
        appels_avant = itineraires.call_count
        seconde = await reserver_le_creneau(appelant, creneau, cle="appel-42")

    assert seconde.status_code == 201, seconde.text
    assert seconde.json() == premiere.json()
    assert itineraires.call_count == appels_avant


@respx.mock
async def test_un_rejeu_aboutit_meme_si_la_ban_est_en_panne(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le pendant du test ci-dessus, côté adresses — et il manquait.

    La façade résolvait les deux libellés **avant** d'entrer dans
    `operations.reserver`, donc avant la lecture de la clé d'idempotence. Sur un
    rejeu, une BAN indisponible faisait répondre 409 « le service d'adresses ne
    répond pas » à propos d'une course déjà au planning ; l'agent enchaînait sur
    une nouvelle recherche et posait un doublon sous une autre clé. Le trou n'a
    été vu par aucun test pendant tout le lot 3 : `test_un_rejeu_ne_demande_rien_a_osrm`
    ne compte que les appels à OSRM, jamais ceux à la BAN.

    La BAN tombe **après** la première réservation, ce qui reproduit la panne
    survenue entre l'appel et le rappel du client. Le compteur complète le code de
    retour : un 201 seul se contenterait d'une BAN en état de marche, alors que ce
    qui est en cause est qu'on ne l'interroge plus du tout.

    `respx.get` sur un motif déjà simulé rend **la même route**, compteur compris
    — d'où l'écart mesuré plutôt qu'un zéro absolu. Le redemander sans `.mock()`
    la remet à vide et casse la recherche : mesuré, la première `/disponibilites`
    rendait alors « le service d'adresses a répondu quelque chose
    d'incompréhensible ».

    Rien sur OSRM ici, ni la purge du cache de durées qui l'accompagnerait : dans
    `reserver`, les deux résolutions d'adresse précèdent la mesure, donc un
    court-circuit d'idempotence rompu ferait tomber le statut et le compteur BAN
    avant qu'OSRM soit seulement atteint. Une assertion qui ne peut pas échouer
    seule donne l'apparence de la rigueur sans rien tenir. Le rejeu face à OSRM a
    son propre test, juste au-dessus, avec sa propre purge.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        assert premiere.status_code == 201, premiere.text

        # La BAN n'est mémorisée nulle part — `adresses.py` interroge le service
        # à chaque appel —, donc la couper suffit : il n'y a pas de cache à purger
        # pour que la panne se voie.
        ban_en_panne = respx.get(url__startswith=RECHERCHE).mock(
            return_value=httpx.Response(503)
        )
        appels_ban_avant = ban_en_panne.call_count
        seconde = await reserver_le_creneau(appelant, creneau, cle="appel-42")

    assert seconde.status_code == 201, seconde.text
    assert seconde.json() == premiere.json()
    assert ban_en_panne.call_count == appels_ban_avant, (
        "un rejeu ne doit rien demander à la BAN : la course est déjà au planning"
    )
    assert await compter_courses(sessions_independantes) == 1


@respx.mock
async def test_un_rejeu_dont_la_course_a_ete_annulee_est_refuse_et_non_confirme(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """`RejeuPerimeError` ne traversait jamais HTTP, et c'est un 409.

    Le contrôle de rejeu a deux issues, et elles sont classées à l'opposé :
    `CleReutiliseeError` est une faute de l'appelant — 422 muet, éprouvé deux
    fois plus bas —, `RejeuPerimeError` est un refus **dicible** — 409, avec une
    phrase à lire au client. La seconde est couverte six fois dans
    `test_operations.py` et ne l'était pas une seule à travers la façade : son
    code de retour n'était établi par rien, alors que c'est là-dessus que l'agent
    décide s'il parle ou s'il se tait.

    Le scénario est celui que la classe décrit : la ligne coupe après la
    réservation, le client rappelle et annule, puis l'agent rejoue sa
    réservation. Rendre le résultat mémorisé ferait confirmer « votre course est
    bien réservée » à propos d'une ligne `ANNULEE`.

    L'annulation passe par la façade, sans clé d'idempotence : c'est la façon
    dont un client annule, et une écriture faite à la main en base éprouverait un
    chemin que personne n'emprunte.

    Ce que ce test n'établit pas : la garde elle-même, ni ses autres formes — la
    course déplacée entre les deux appels, le second contrôle sous le verrou. Ils
    sont dans `test_operations.py`. Ici on tient le classement du refus et la
    phrase qui en sort.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        assert premiere.status_code == 201, premiere.text
        annulation = await appelant.post(
            "/courses/annulation",
            json={
                "course_id": premiere.json()["course_id"],
                "telephone": "+33600000001",
            },
        )
        assert annulation.status_code == 200, annulation.text
        rejeu = await reserver_le_creneau(appelant, creneau, cle="appel-42")

    assert rejeu.status_code == 409, rejeu.text
    assert rejeu.json() == {"message": MESSAGE_REJEU_PERIME}
    # Ni la panne muette, ni le 422 de l'autre issue du même contrôle.
    assert MESSAGE_PANNE not in rejeu.text
    assert MESSAGE_DEMANDE_INEXPLOITABLE not in rejeu.text
    # Le rejeu n'a rien reposé : la course annulée reste la seule.
    assert await compter_courses(sessions_independantes) == 1


@respx.mock
async def test_une_cle_reemployee_n_annonce_pas_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le client change d'avis pendant l'appel et l'agent rejoue la même clé.

    Rien n'est en panne : c'est l'agent qui a un bug, et `CleReutiliseeError`
    reste indicible pour cette raison. Mais la laisser tomber dans le 500
    générique annoncerait un backend en panne, soit une cause inventée — ce que
    le projet interdit explicitement. Elle dérive de `FauteAppelantError`, la
    propriété d'`erreurs.py` sur laquelle la façade enregistre son 422 ; c'est
    cette famille qui est éprouvée ici, à travers son seul membre que les alias
    Pydantic laissent passer.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        seize_heures = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, seize_heures, cle="appel-42")
        autre_demande = dict(seize_heures, debut="2026-06-03T17:00:00+02:00")
        seconde = await reserver_le_creneau(appelant, autre_demande, cle="appel-42")

    assert premiere.status_code == 201, premiere.text
    assert seconde.status_code == 422, seconde.text
    assert seconde.json() == {"message": MESSAGE_DEMANDE_INEXPLOITABLE}
    assert MESSAGE_PANNE not in seconde.text
    # La première course tient, et la seconde n'a rien écrit.
    assert await compter_courses(sessions_independantes) == 1


@respx.mock
async def test_une_cle_reemployee_d_une_operation_a_l_autre_est_refusee_de_meme(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """L'autre réemploi : la même clé pour réserver puis pour annuler."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        posee = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        assert posee.status_code == 201, posee.text
        reponse = await appelant.post(
            "/courses/annulation",
            json={
                "course_id": posee.json()["course_id"],
                "telephone": "+33600000001",
                "cle_idempotence": "appel-42",
            },
        )

    assert reponse.status_code == 422, reponse.text
    assert reponse.json() == {"message": MESSAGE_DEMANDE_INEXPLOITABLE}


@respx.mock
async def test_une_adresse_introuvable_remonte_la_phrase_de_la_ban(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """`AdresseIntrouvableError` est dicible : elle traverse sans reformulation."""
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200, json={"type": "FeatureCollection", "features": []}
        )
    )
    respx.route(host=HOTE_API).pass_through()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": "rue qui n'existe pas",
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 409
    assert "rue qui n'existe pas" in reponse.json()["message"]


@respx.mock
async def test_une_ban_hors_service_est_un_refus_a_dire_et_non_une_panne_muette(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """La panne franche d'un service externe ne traversait jamais la façade.

    `ServiceAdressesIndisponibleError` est dicible : la compagnie préfère que
    l'agent dise « le service d'adresses ne répond pas » plutôt que la phrase
    muette du 500, qui n'apprend rien à un client à qui l'on va demander de
    rappeler. Rien ne le tenait à travers HTTP — seule
    `AdresseIntrouvableError`, une réponse **réussie** et vide, était éprouvée
    ici, et elle sort d'une tout autre ligne d'`adresses.py`.

    Une seule variable : le statut que rend la BAN. La destination, l'heure et la
    flotte sont celles du cas nominal, et OSRM répond normalement — c'est son
    compteur resté à zéro qui dit que le refus vient bien du service d'adresses
    et non d'un enchaînement plus loin.

    503 plutôt que 400 : ce dernier est le seul statut qu'`adresses.py` classe
    autrement, en « faire répéter l'adresse », et l'employer ici éprouverait
    l'autre branche.

    Ce que ce test n'établit pas : les onze autres chemins qui lèvent cette
    classe — corps illisible, score hors bornes, coordonnée inexploitable. Ils
    sont dans `test_adresses.py` ; ici on tient le code de retour et le fait que
    la phrase arrive entière.
    """
    itineraires = simuler_services(
        reponse_ban=lambda requete: httpx.Response(503),
    )

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 409, reponse.text
    message = reponse.json()["message"]
    assert "service d'adresses" in message
    # Une phrase, pas une trace, et pas la panne muette du 500.
    assert "Error" not in message
    assert MESSAGE_PANNE not in reponse.text
    assert reponse.json().keys() == {"message"}
    assert itineraires.call_count == 0, (
        "le refus doit tomber sur les adresses, avant tout calcul d'itinéraire"
    )


@respx.mock
async def test_un_osrm_hors_service_est_un_refus_a_dire_et_non_une_panne_muette(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le pendant du test ci-dessus, côté itinéraires, et il manquait aussi.

    `ServiceTrajetsIndisponibleError` est l'autre classe dicible du lot 1 : elle
    hérite de `TrajetError` pour dire d'où vient l'échec et de `DicibleError`
    pour dire ce qu'on en fait. Rien ne tenait cette seconde moitié à travers la
    façade — la retirer de l'héritage rendait 500 sans qu'aucun test bronche.

    Une seule variable : le statut que rend OSRM. La BAN répond normalement, et
    la flotte est celle du cas nominal.

    La route d'itinéraire est reconfigurée **par l'objet rendu**, jamais par un
    second `respx.get` sur le même motif : celui-ci rendrait la même route et son
    compteur, et la redemander sans `.mock()` la viderait — le test échouerait
    alors sur une réponse illisible plutôt que sur ce qu'il interroge.

    Ce que ce test n'établit pas : les autres formes de panne d'OSRM — corps
    illisible, code d'erreur, durée hors bornes —, ni le classement de
    `ItineraireIntrouvableError`, qui est un refus d'une tout autre nature.
    """
    itineraires = simuler_services()
    itineraires.mock(return_value=httpx.Response(500))

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": "2026-06-03T16:00:00",
            },
        )

    assert reponse.status_code == 409, reponse.text
    assert reponse.json() == {"message": MESSAGE_INDISPONIBLE}
    assert MESSAGE_PANNE not in reponse.text
    assert itineraires.call_count > 0, "OSRM n'a même pas été interrogé"


async def test_une_panne_ne_dit_rien_de_la_panne(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Une erreur indicible devient 500, muette au client et bavarde au journal."""

    async def tomber(*args: object, **kwargs: object) -> None:
        raise RuntimeError("colonne inconnue : statut_v2")

    monkeypatch.setattr(operations, "annuler", tomber)

    async with ouvrir_api(
        sessions_independantes, remonter_les_pannes=False
    ) as appelant:
        with caplog.at_level(logging.ERROR, logger="taxi.api"):
            reponse = await appelant.post(
                "/courses/annulation",
                json={"course_id": 1, "telephone": "+33600000001"},
            )

    assert reponse.status_code == 500
    assert reponse.json() == {"message": MESSAGE_PANNE}
    assert "statut_v2" not in reponse.text
    # L'exploitant, lui, doit pouvoir la retrouver.
    assert "statut_v2" in caplog.text


@pytest.mark.parametrize(
    "cause", ["planning", "adresse", "itinéraire", "base de données", "réseau"]
)
def test_le_message_de_panne_ne_nomme_aucune_cause(cause: str) -> None:
    """Le contenu du message, et pas seulement son transport.

    Les tests qui l'emploient importent la constante et la comparent à
    elle-même : ils passent quelle que soit la phrase. Mesuré — la remplacer par
    « je ne parviens pas à joindre le planning » laissait les 486 tests verts,
    et c'est exactement la formulation que la revue E1 a relevée.

    Ce gestionnaire attrape tout ce qui n'est ni dicible ni faute d'appelant :
    une erreur SQLAlchemy, un bug de la façade, une panne de déploiement.
    Nommer un sous-système, c'est inventer une cause et la faire lire à voix
    haute au client dans tous les cas où elle est fausse — ce que le projet
    interdit sous le nom de repli.
    """
    assert cause not in MESSAGE_PANNE.lower()


async def test_une_demande_illisible_ne_renvoie_pas_ce_qu_elle_a_recu(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """422 sans écho : le rapport de pydantic cite les valeurs reçues.

    Renvoyer ce détail ferait ressortir un numéro de téléphone par une route qui
    vient de le refuser. Il part au journal, où le développeur de l'agent le lit.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post("/courses/recherche", json={"telephone": "   "})

    assert reponse.status_code == 422
    assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


@pytest.mark.parametrize(
    ("methode", "chemin", "code"), [("GET", "/nawak", 404), ("GET", "/courses", 405)]
)
async def test_une_erreur_de_routage_parle_la_meme_langue_que_les_autres(
    sessions_independantes: async_sessionmaker[AsyncSession],
    methode: str,
    chemin: str,
    code: int,
) -> None:
    """Starlette rend `{"detail": "Not Found"}` — anglais, et un autre champ.

    L'agent lit `message`, et il doit le lire quel que soit le code : c'est ce
    que `Refus` promet. Relevé en lançant l'API pour de vrai ; aucun test ne
    regardait ce qui sort d'une URL ou d'une méthode fautive.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.request(methode, chemin)

    assert reponse.status_code == code
    assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


async def test_un_echec_serveur_relaye_en_http_n_accuse_pas_l_appelant(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le message suit le code, il ne le contredit pas.

    `_sur_erreur_http` conservait le statut de l'exception et rendait toujours
    « je n'ai pas compris la demande ». Sur 404 et 405 c'est juste ; sur un 5xx,
    l'appelant s'entendait reprocher sa demande pour une faute du backend — le
    repli qui invente une réponse, appliqué à l'envers.

    Aucun chemin du dépôt ne lève un `HTTPException` en 5xx aujourd'hui : la
    dépendance injectée ici tient lieu du middleware ou de la dépendance qui le
    ferait demain. C'est aussi pourquoi la garde valait une ligne plutôt qu'une
    discussion.
    """

    def tomber() -> None:
        raise StarletteHTTPException(status_code=503, detail="dépendance en vrac")

    app = creer_app(fabrique=sessions_independantes, settings=reglages())
    # `reglages_de` a quitté `api` pour `dependances` au lot 6, quand les routes
    # du pont Google ont eu besoin des mêmes trois valeurs sans pouvoir importer
    # la façade. C'est la même fonction, au même endroit du graphe.
    app.dependency_overrides[dependances.reglages_de] = tomber
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url=f"http://{HOTE_API}", headers=PORTEUR
        ) as appelant:
            with caplog.at_level(logging.ERROR, logger="taxi.api"):
                reponse = await appelant.post(
                    "/courses/recherche", json={"telephone": "+33600000001"}
                )

    assert reponse.status_code == 503
    assert reponse.json() == {"message": MESSAGE_PANNE}
    # L'exploitant doit pouvoir la retrouver, le client n'en entend rien.
    assert "dépendance en vrac" in caplog.text
    assert "dépendance en vrac" not in reponse.text


async def test_un_identifiant_de_chauffeur_absurde_est_refuse_avant_tout_appel(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Zéro ne peut désigner personne : inutile d'aller le demander à la base.

    Le refus tombe sans consulter ni la BAN ni OSRM — la simulation n'est
    d'ailleurs pas installée ici, et un appel sortant ferait échouer le test.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses",
            json={
                "telephone": "+33600000001",
                "prenom": "Léa",
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "creneau": {
                    "debut": "2026-06-03T16:00:00",
                    "chauffeur_id": 0,
                    "chauffeur_nom": "Karim",
                },
            },
        )

    assert reponse.status_code == 422
    assert reponse.json() == {"message": MESSAGE_DEMANDE_ILLISIBLE}


@respx.mock
async def test_reserver_le_meme_endroit_est_un_refus_et_non_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le trou qu'a ouvert le recalcul de la durée, et que la garde referme.

    `/disponibilites` refuse déjà les deux points confondus, mais rien n'oblige
    l'agent à l'appeler avant `/courses`. La durée rendue serait alors nulle, et
    `Creneau` la refuserait par `ValueError` — un 500 sur une demande que le
    backend sait parfaitement qualifier.
    """
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200, json={"type": "FeatureCollection", "features": [FAUBOURG]}
        )
    )
    respx.route(host=HOTE_API).pass_through()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await reserver_le_creneau(
            appelant,
            {
                "debut": "2026-06-03T16:00:00",
                "chauffeur_id": flotte[0],
                "chauffeur_nom": "Karim",
            },
        )

    assert reponse.status_code == 409, reponse.text
    assert reponse.json() == {"message": MESSAGE_MEME_ENDROIT}
    assert await compter_courses(sessions_independantes) == 0


@respx.mock
async def test_une_duree_dictee_par_l_appelant_ne_decide_de_rien(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """La durée écrite vient d'OSRM, quoi que le corps de la requête raconte.

    Reprise de l'appelant, un « 60 » recopié à la place de « 600 » ferait écrire
    une course réputée finie à 16 h 01 alors que le chauffeur roule jusqu'à
    16 h 10 : le créneau de 16 h 05 serait accordé au même chauffeur, et deux
    courses se chevaucheraient sans que rien ne le trahisse. C'est le
    chevauchement que la transaction en écriture immédiate et l'index unique
    existent pour empêcher — et qu'aucun des deux ne voit, puisque la ligne
    écrite ment sur sa propre durée.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        menteur = dict(creneau, duree_s=60)
        pose = await reserver_le_creneau(appelant, menteur)

    assert pose.status_code == 201, pose.text
    assert pose.json()["duree_s"] == 600
    async with sessions_independantes() as session:
        course = await session.get(Course, pose.json()["course_id"])
        assert course is not None
        assert course.duree_trajet_s == 600


# --- La frontière des heures -------------------------------------------------


@respx.mock
async def test_une_heure_sans_fuseau_est_lue_a_l_heure_de_la_compagnie(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """« 16 h » dit au téléphone est 16 h à Paris, soit 14 h UTC.

    Sans cette lecture, l'instant serait pris pour de l'UTC et la course posée
    deux heures plus tard — un décalage que rien dans la réponse ne trahirait,
    puisqu'elle redirait « 16 heures ».
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant, heure="2026-06-03T16:00:00")

    async with sessions_independantes() as session:
        course = await session.get(Course, posee["course_id"])
        assert course is not None
        assert course.debut == a(14)


@respx.mock
async def test_une_heure_avec_fuseau_est_respectee_telle_quelle(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Un appelant qui porte son offset n'est pas réinterprété."""
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant, heure="2026-06-03T14:00:00+00:00")

    assert posee["debut"] == heure_locale(16)
    async with sessions_independantes() as session:
        course = await session.get(Course, posee["course_id"])
        assert course is not None
        assert course.debut == a(14)


# --- La concurrence traverse la façade ---------------------------------------


@respx.mock
async def test_deux_reservations_simultanees_donnent_une_reussite_et_un_refus(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Le critère de la story 2.2, éprouvé cette fois à travers HTTP.

    La façade n'ajoute aucune section critique — elle ne fait que passer sa
    fabrique à `reserver` —, mais c'est ce qu'il faut établir plutôt que
    supposer : deux requêtes concurrentes partagent le même processus, la même
    fabrique et le même client HTTP, et aucun de ces partages n'est visible à la
    lecture de la route.

    **Il n'y a pas de barrière ici, et c'est le fruit d'une mesure.** Une version
    précédente en posait une sur la deuxième session de chaque tâche et comptait
    ses passages, en annonçant que les deux écritures se croisaient à l'instant
    précis du verrou. Trois mutations l'ont démentie : barrière déplacée sur la
    passe de lecture, sur celle du journal, puis **retirée entièrement** — le test
    restait vert à chaque fois. Il ne prouvait donc rien de plus que sans elle, et
    son compteur `franchies` ne tombait que si l'on désactivait l'échafaudage
    soi-même. Un rendez-vous qui ne discrimine rien vaut moins que pas de
    rendez-vous : il donne l'apparence de la rigueur.

    **Ce qui est mesuré : la portée totale de chaque tâche**, de sa première
    session ouverte à sa dernière fermée, et le fait que les deux se recouvrent.
    C'est la seule forme de concurrence que ce test puisse établir, et elle suffit
    à son objet — la façade mène les deux requêtes de front au lieu de les mettre
    en file, ce qu'un partage mal fait du client HTTP ou de la fabrique
    produirait.

    Une version précédente mesurait le chevauchement des deux **passes
    d'écriture**, et il a fallu un échec intermittent pour voir qu'elle ne le
    pouvait pas : une exécution sur huit tombait, sur du code parfaitement
    correct. Deux raisons, et la seconde est la vraie. D'abord la course : OSRM et
    la BAN étant simulés, la passe d'écriture dure quelques millisecondes, et rien
    ne force la seconde tâche à y arriver avant que la première en sorte — quand
    l'ordonnanceur la faisait arriver une demi-milliseconde trop tard, le test
    échouait. Ensuite le fond : deux transactions d'écriture **ne peuvent pas** se
    chevaucher, `transaction_ecriture` ouvrant en `BEGIN IMMEDIATE`. Ce qui se
    chevauchait n'était donc pas les écritures mais les objets `AsyncSession`,
    dont l'un passait son temps à attendre le verrou.

    **Ce que ce test n'établit pas**, et qu'il ne faut pas lui prêter : aucune
    garde prise isolément, ni la collision au point exact du verrou. Mesuré par
    mutation — retirer `BEGIN IMMEDIATE`, ou la re-vérification sous verrou, ou la
    traduction de l'`IntegrityError` le laisse vert, parce que chacune rattrape ce
    que l'autre laisse passer. Il ne tombe que si plus aucune ne tient. C'est
    `test_deux_reservations_en_parallele_sur_le_meme_creneau`, dans
    `test_operations.py`, qui isole chaque garde avec la barrière qu'il faut ;
    ici on vérifie le contrat observable de la façade — une réussite, un refus
    **dicible**, une seule course, et deux traces.

    Un seul chauffeur, pour que le second appel n'ait aucun repli.
    """
    simuler_services()
    async with sessions_independantes() as session:
        await session.execute(delete(Chauffeur).where(Chauffeur.id != flotte[0]))
        await session.commit()

    rangs: dict[Any, int] = {}
    # Bornes d'ouverture et de fermeture de chaque session, rangées **par tâche**
    # et non par rang. C'est la seule preuve de concurrence que ce test puisse
    # produire, et elle est mesurée, pas mise en scène.
    intervalles: dict[Any, list[tuple[float, float]]] = {}

    def fabrique_suivie() -> Any:
        tache = asyncio.current_task()
        rangs[tache] = rangs.get(tache, 0) + 1
        session = sessions_independantes()

        @asynccontextmanager
        async def suivie() -> AsyncIterator[AsyncSession]:
            entree = monotonic()
            try:
                async with session as ouverte:
                    yield ouverte
            finally:
                intervalles.setdefault(tache, []).append((entree, monotonic()))

        return suivie()

    async with ouvrir_api(sessions_independantes) as recherche:
        creneau = await chercher_un_creneau(recherche)

    async with ouvrir_api(fabrique_suivie) as appelant:
        # Le délai fait échouer bruyamment plutôt que suspendre la suite si une
        # tâche reste bloquée sur le verrou d'écriture.
        async with asyncio.timeout(15):
            premiere, seconde = await asyncio.gather(
                reserver_le_creneau(appelant, creneau, telephone="+33600000001"),
                reserver_le_creneau(appelant, creneau, telephone="+33600000002"),
            )

    # Montage : chaque tâche ouvre exactement trois sessions — vérification,
    # écriture, trace. La mesure ci-dessous les agrège, donc elle survivrait à une
    # quatrième ; ce que cette assertion tient, c'est que les deux tâches sont
    # bien allées au bout du même chemin. Deux tâches dont l'une aurait échoué tôt
    # se recouvriraient aussi, et le test passerait sur un demi-parcours.
    assert set(rangs.values()) == {3}, (
        f"parcours incomplet ou chemin changé : {rangs.values()} sessions "
        "par tâche au lieu de 3"
    )
    # Les deux traitements se recouvrent : la façade mène les requêtes de front,
    # elle ne les met pas en file. La mesure porte sur la durée de vie **totale**
    # de chaque tâche — de sa première session ouverte à sa dernière fermée — et
    # non sur ses passes d'écriture prises isolément : celles-là sont sérialisées
    # par construction, `transaction_ecriture` ouvrant en `BEGIN IMMEDIATE`.
    assert len(intervalles) == 2, f"deux tâches attendues, {len(intervalles)} vues"
    portees = [
        (min(d for d, _ in bornes), max(f for _, f in bornes))
        for bornes in intervalles.values()
    ]
    (debut_a, fin_a), (debut_b, fin_b) = portees
    assert debut_b < fin_a and debut_a < fin_b, (
        f"les deux traitements ne se recouvrent pas : {portees} — "
        "la façade a sérialisé les deux requêtes"
    )

    codes = sorted([premiere.status_code, seconde.status_code])
    assert codes == [201, 409], (premiere.text, seconde.text)
    assert await compter_courses(sessions_independantes) == 1

    refus = premiere if premiere.status_code == 409 else seconde
    # Un refus à lire au client, pas un « database is locked ».
    assert set(refus.json()) == {"message"}
    assert "locked" not in refus.text

    # Les deux réservations laissent leur trace, celle qui gagne comme celle qui
    # perd : c'est sous concurrence que le journal sert le plus, et une trace
    # avalée par le verrou disparaîtrait sans que la réponse ne s'en ressente.
    # Seules les traces de `reserver` sont comptées — la recherche du créneau, en
    # amont, a laissé la sienne.
    issues = [
        trace.succes
        for trace in await lire_journal(sessions_independantes)
        if trace.operation == "reserver"
    ]
    assert sorted(issues) == [False, True]


# --- L'idempotence traverse la façade ----------------------------------------


@respx.mock
async def test_deux_reservations_de_meme_cle_rendent_la_meme_course(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """La clé passe par le corps, et l'agent qui réessaie ne double rien.

    C'est le **même** appel qui est rejoué, proposition comprise : un agent qui
    réessaie n'a pas relancé sa recherche entre-temps. La relancer donnerait
    d'ailleurs une autre proposition — le premier chauffeur est désormais occupé
    — et donc une autre demande, que la clé refuserait à bon droit.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        seconde = await reserver_le_creneau(appelant, creneau, cle="appel-42")

    assert premiere.status_code == 201, premiere.text
    assert seconde.status_code == 201, seconde.text
    assert premiere.json() == seconde.json()
    assert await compter_courses(sessions_independantes) == 1


@respx.mock
async def test_une_cle_bordee_d_espaces_reste_la_meme_cle(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """« appel-42 » recopié avec un espace reste le même appel.

    C'est le cas que `_cle_valide` décrit : un champ JSON recopié à la main. La
    validation nettoie avant de transmettre, donc les deux demandes portent la
    même clé — sans quoi la seconde poserait une deuxième course, ou se verrait
    refuser le créneau que la première vient d'obtenir.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        creneau = await chercher_un_creneau(appelant)
        premiere = await reserver_le_creneau(appelant, creneau, cle="appel-42")
        seconde = await reserver_le_creneau(appelant, creneau, cle="  appel-42  ")

    assert premiere.status_code == 201, premiere.text
    assert seconde.status_code == 201, seconde.text
    assert premiere.json()["course_id"] == seconde.json()["course_id"]
    assert await compter_courses(sessions_independantes) == 1


# --- L'authentification par jeton --------------------------------------------

# Les cinq opérations, plus le document qui les décrit : ce que « toute route »
# recouvre. La liste est écrite à la main et confrontée à `app.routes` par
# `test_aucune_route_n_echappe_a_la_garde` — sinon une route ajoutée plus tard
# resterait ouverte sans que rien ne le dise.
ROUTES = [
    # Les cinq opérations, l'horloge, et le document qui les décrit.
    ("POST", "/disponibilites"),
    ("POST", "/courses"),
    ("POST", "/courses/recherche"),
    ("POST", "/courses/deplacement"),
    ("POST", "/courses/annulation"),
    ("GET", "/maintenant"),
    ("GET", "/openapi.json"),
    # Les trois pages de documentation en font partie. Les exclure au motif
    # qu'elles ne montrent rien sans le document serait un raisonnement, pas une
    # mesure : si l'une était exemptée un jour, rien ici ne tomberait.
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    # La façade MCP du lot 5, montée dans cette application faute de second port
    # joignable depuis Dograh. Le middleware la couvre comme le reste — c'est
    # même la première vérification du jeton, le `TokenVerifier` du SDK étant la
    # seconde. Un POST sans jeton doit donc rendre 401 ici aussi, et non la
    # réponse d'erreur du protocole MCP.
    ("POST", "/mcp"),
    # L'émission d'un lien d'autorisation Google (lot 6) : elle s'adresse à
    # l'exploitant, donc elle est fermée comme les cinq opérations.
    ("POST", "/google/autorisation"),
]

# **La seule route ouverte du dépôt**, et elle est nommée pour que l'exception
# se voie. Google y renvoie le chauffeur depuis son navigateur, qui ne portera
# jamais le jeton de service — l'y mettre supposerait de le confier au
# chauffeur, c'est-à-dire de le publier. Sa garde est l'état à usage unique de
# `taxi.google.auth`, éprouvé dans `test_google_routes.py`.
#
# Elle figure ici et non dans `ROUTES` parce que le contrat n'est pas le même :
# ce qu'on vérifie d'elle est qu'elle ne rende **pas** 401.
ROUTES_OUVERTES = [
    ("GET", "/google/callback"),
]


@pytest.mark.parametrize(("methode", "chemin"), ROUTES)
async def test_sans_jeton_toute_route_rend_401(
    sessions_independantes: async_sessionmaker[AsyncSession],
    methode: str,
    chemin: str,
) -> None:
    """Le critère de la story, route par route.

    `/openapi.json` en fait partie : il publie la surface entière de l'API, et le
    laisser ouvert livrerait à qui n'a pas le jeton la liste de ce qu'il faut
    essayer. C'est aussi pourquoi la garde est un middleware — une dépendance
    globale ne couvre que les routes déclarées, et FastAPI monte celle-ci de son
    côté.

    Aucune simulation de la BAN ni d'OSRM : le refus doit tomber avant que la
    moindre requête sortante ne parte. Un appel réseau ferait échouer le test.
    """
    async with ouvrir_api(sessions_independantes, porteur={}) as appelant:
        reponse = await appelant.request(methode, chemin, json={})

    assert reponse.status_code == 401, reponse.text
    assert reponse.json() == {"message": MESSAGE_NON_AUTHENTIFIE}
    # Exigé par la RFC 7235 : un 401 dit comment s'authentifier.
    assert reponse.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(("methode", "chemin"), ROUTES_OUVERTES)
async def test_une_route_ouverte_l_est_deliberement(
    sessions_independantes: async_sessionmaker[AsyncSession],
    methode: str,
    chemin: str,
) -> None:
    """L'autre bord de la garde, et il compte autant.

    Une exemption ajoutée par mégarde au middleware ne ferait tomber aucun des
    tests ci-dessus : ils vérifient que des routes sont fermées, jamais qu'une
    seule est ouverte. La liste `ROUTES_OUVERTES` est confrontée à l'application
    par le test de montage ci-dessous, si bien qu'une route qui s'exempterait
    sans être inscrite ici y serait vue.

    Ce qui se vérifie n'est pas le succès — le retour est écarté faute d'état
    valable — mais le fait que le refus soit celui de la route et non celui du
    jeton.
    """
    async with ouvrir_api(sessions_independantes, porteur={}) as appelant:
        reponse = await appelant.request(methode, chemin)

    assert reponse.status_code != 401, reponse.text


def _chemins_exposes(routes: object) -> set[str]:
    """Tous les chemins de l'application, sous-routeurs compris.

    **La récursion est le correctif, et elle vient d'une mesure.** Depuis
    FastAPI 0.141, `include_router` n'aplatit plus les routes dans
    `app.routes` : il y pose un objet `_IncludedRouter` unique, sans attribut
    `path`, qui garde les siennes dans `original_router`. La version plate de
    ce test voyait donc onze chemins et déclarait la couverture complète, alors
    que les deux routes du pont Google venaient d'être montées sans qu'aucune
    ligne ne tombe — exactement la défaillance silencieuse que ce test existe
    pour empêcher, et il y avait succombé.
    """
    trouves: set[str] = set()
    for route in routes:  # type: ignore[attr-defined]
        chemin = getattr(route, "path", None)
        if chemin is not None:
            trouves.add(chemin)
            continue
        inclus = getattr(route, "original_router", None)
        if inclus is not None:
            trouves |= _chemins_exposes(inclus.routes)
    return trouves


async def test_aucune_route_n_echappe_a_la_garde(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage : les deux listes ci-dessus doivent couvrir ce que l'app expose.

    Sans cette confrontation, une sixième opération ajoutée au lot 3.3 resterait
    hors de `ROUTES`, donc non éprouvée, et le test précédent continuerait de
    passer en affichant une couverture complète.

    Les routes ouvertes entrent dans la comparaison au même titre que les
    autres : ce que la confrontation garantit est qu'aucun chemin n'existe sans
    avoir été rangé d'un côté ou de l'autre — fermé, ou ouvert et dit tel.
    """
    app = creer_app(fabrique=sessions_independantes, settings=reglages())
    exposees = _chemins_exposes(app.routes)
    # Comparaison directe : plus aucune route n'a de segment variable depuis que
    # `course_id` voyage dans le corps, donc plus de motif à reconstituer.
    couvertes = {chemin for _, chemin in ROUTES + ROUTES_OUVERTES}

    assert exposees == couvertes, (
        f"non éprouvées : {exposees - couvertes} ; "
        f"éprouvées mais inexistantes : {couvertes - exposees}"
    )


@pytest.mark.parametrize(
    "presente",
    [
        "",
        "Bearer",
        "Bearer ",
        f"Basic {JETON}",
        JETON,
        f"Bearer {JETON}x",
        f"Bearer {JETON[:-1]}",
        f"Bearer {JETON.upper()}",
    ],
)
async def test_un_jeton_qui_n_est_pas_le_bon_ne_passe_pas(
    sessions_independantes: async_sessionmaker[AsyncSession],
    presente: str,
) -> None:
    """Les huit façons de présenter autre chose que le jeton attendu.

    Les trois dernières sont les voisins immédiats du bon jeton : le jeton
    correct suivi d'un caractère, le jeton amputé du dernier, et le jeton en
    capitales — ceux qu'une comparaison relâchée sur le préfixe, sur la longueur
    ou sur la casse laisserait passer.
    """
    async with ouvrir_api(
        sessions_independantes, porteur={"Authorization": presente}
    ) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 401, reponse.text
    assert reponse.json() == {"message": MESSAGE_NON_AUTHENTIFIE}


async def test_un_jeton_hors_ascii_est_refuse_et_non_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """`secrets.compare_digest` lève `TypeError` sur une chaîne hors ASCII.

    Sans encodage préalable, ce seul octet rendait 500 — une panne offerte à qui
    n'a même pas de jeton à présenter, et qui dit à l'attaquant qu'il a trouvé un
    chemin non prévu.

    L'en-tête est monté en octets bruts : `httpx` refuse d'encoder une `str` hors
    ASCII, alors que HTTP transporte des octets et que Starlette les décode en
    latin-1. Le passer en `str` ferait échouer le test dans le client, sans
    jamais atteindre l'application — un test vert qui n'aurait rien éprouvé.
    """
    async with ouvrir_api(sessions_independantes, porteur={}) as appelant:
        reponse = await appelant.post(
            "/courses/recherche",
            json={"telephone": "+33600000001"},
            headers=[(b"authorization", "Bearer é".encode("latin-1"))],
        )

    assert reponse.status_code == 401, reponse.text
    assert reponse.json() == {"message": MESSAGE_NON_AUTHENTIFIE}


async def test_un_jeton_configure_hors_ascii_authentifie_quand_meme(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le miroir du test précédent : l'accent est dans `BACKEND_TOKEN`.

    Starlette décode les en-têtes en latin-1 ; la configuration, elle, donne une
    `str` Python. Ré-encoder le jeton présenté en UTF-8 comparait alors
    `b'cl\\xc3\\x83\\xc2\\xa9'` à `b'cl\\xc3\\xa9'` — deux suites d'octets tirées
    des mêmes octets reçus — et un client parfaitement correct se voyait refuser
    pour toujours. Le message étant muet par construction, rien n'aurait mis
    l'exploitant sur la voie.

    `secrets.token_urlsafe` ne produit que de l'ASCII, donc le cas est peu
    probable ; son mode d'échec, lui, est total et silencieux.
    """
    accentue = "clé-de-la-compagnie"
    async with ouvrir_api(
        sessions_independantes, porteur={}, backend_token=accentue
    ) as appelant:
        reponse = await appelant.post(
            "/courses/recherche",
            json={"telephone": "+33600000001"},
            # Les octets qu'un client correct met sur le fil : de l'UTF-8.
            headers=[(b"authorization", f"Bearer {accentue}".encode())],
        )

    assert reponse.status_code == 200, reponse.text


async def test_un_jeton_configure_avec_des_espaces_ouvre_quand_meme(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La conséquence, du côté de la façade, du nettoyage fait dans `config.py`.

    Mesuré sur l'API réelle avant correction, `BACKEND_TOKEN=" jeton "` : 401 au
    jeton exact **comme** au jeton nettoyé. Plus aucune valeur n'ouvrait la
    porte, parce que `_jeton_presente` nettoie ce qu'il reçoit et que la
    configuration gardait ses espaces — les deux ne pouvaient plus coïncider.
    Un espace de bord dans un `.env` édité à la main suffisait à condamner
    l'API, en silence.

    Le test se tient ici en plus de `test_config.py` : c'est la façade qui subit
    la panne, et c'est elle qu'on veut voir répondre 200.
    """
    async with ouvrir_api(
        sessions_independantes, backend_token=f"  {JETON}  "
    ) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 200, reponse.text


async def test_un_jeton_valable_borde_d_espaces_dans_l_entete_ouvre_quand_meme(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le miroir du test précédent, côté en-tête reçu — et il manquait.

    `_jeton_presente` fait `entete.partition(" ")` puis `valeur.strip()`, et ce
    `strip` n'était tué par rien : sur tous les cas éprouvés jusqu'ici il ne
    changeait pas le verdict. `"Bearer "` donne `""`, qui échoue de toute façon
    la comparaison ; un jeton faux reste faux qu'on le nettoie ou non. Il ne
    décide que d'un cas, celui-ci : un jeton **valable** bordé d'espaces dans
    l'en-tête, qui sans lui rendrait 401 sur un appel parfaitement correct.

    Le doublement de l'espace après le schéma est délibéré : `partition` coupe au
    premier, donc le second reste en tête de la valeur, et un `strip` qui ne
    porterait que sur la fin ne le retirerait pas. Les deux bords sont ainsi
    éprouvés par le même appel, qui ne fait varier qu'une chose — la façon dont
    le jeton est présenté.

    Ce que ce test n'établit pas : le nettoyage du jeton **configuré**, qui vit
    dans `config.py` et a son propre test juste au-dessus. Ce sont deux gardes
    distinctes, et les confondre en laisserait une sans témoin.
    """
    async with ouvrir_api(
        sessions_independantes, porteur={"Authorization": f"Bearer  {JETON} "}
    ) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 200, reponse.text


@pytest.mark.parametrize("schema", ["Bearer", "bearer", "BEARER"])
async def test_le_nom_du_schema_est_insensible_a_la_casse(
    sessions_independantes: async_sessionmaker[AsyncSession], schema: str
) -> None:
    """La RFC 7235 le déclare insensible, et des clients envoient `bearer`.

    Le refuser rendrait 401 sur un appel parfaitement correct, et le message ne
    dirait pas pourquoi — c'est le genre de refus qu'on cherche pendant une
    heure.
    """
    async with ouvrir_api(
        sessions_independantes, porteur={"Authorization": f"{schema} {JETON}"}
    ) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 200, reponse.text


async def test_une_route_inconnue_sans_jeton_ne_dit_pas_qu_elle_est_inconnue(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """401 et non 404 : sans jeton, on n'apprend pas quelles routes existent.

    C'est une conséquence du choix du middleware, qui s'exécute avant le
    routage. Avec le jeton, le 404 revient — l'information est due à qui a le
    droit d'appeler.
    """
    async with ouvrir_api(sessions_independantes, porteur={}) as anonyme:
        sans = await anonyme.get("/nawak")
    async with ouvrir_api(sessions_independantes) as appelant:
        avec = await appelant.get("/nawak")

    assert sans.status_code == 401
    assert avec.status_code == 404


async def test_le_jeton_n_apparait_dans_aucun_journal(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """L'autre moitié du critère, et celle qu'on oublie.

    Trois appels : un en règle, un sans jeton, un avec un jeton faux. Le journal
    doit porter la trace des refus — l'exploitant a besoin de voir qu'on frappe à
    la porte — sans jamais porter la valeur attendue ni celle qui a été
    présentée. Un journal qui recopie le jeton le publie à qui lit les fichiers,
    et un jeton faux recopié est souvent le vrai, mal collé.
    """
    faux = "jeton-vole-par-un-tiers"

    demande = {"telephone": "+33600000001"}
    with caplog.at_level(logging.DEBUG):
        async with ouvrir_api(sessions_independantes) as en_regle:
            await en_regle.post("/courses/recherche", json=demande)
        async with ouvrir_api(sessions_independantes, porteur={}) as anonyme:
            await anonyme.post("/courses/recherche", json=demande)
        async with ouvrir_api(
            sessions_independantes, porteur={"Authorization": f"Bearer {faux}"}
        ) as voleur:
            refus = await voleur.post("/courses/recherche", json=demande)

    assert refus.status_code == 401
    assert JETON not in caplog.text
    assert faux not in caplog.text
    # Le refus se voit quand même : c'est ce qui distingue « discret » de
    # « silencieux », et le second est interdit par les conventions du projet.
    assert "/courses/recherche" in caplog.text
    # Ni dans la réponse, tant qu'à faire.
    assert JETON not in refus.text
    assert faux not in refus.text


async def test_le_schema_declare_le_jeton_qu_il_faut_presenter(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Un schéma qui décrirait une API ouverte serait un schéma faux.

    La garde étant un middleware, FastAPI ne peut pas la déduire : la déclaration
    est ajoutée à la main, donc elle peut diverger. Ce test est ce qui l'en
    empêche.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        schema = (await appelant.get("/openapi.json")).json()

    assert schema["components"]["securitySchemes"] == {
        JETON_PORTEUR: {"type": "http", "scheme": "bearer"}
    }
    assert schema["security"] == [{JETON_PORTEUR: []}]
    # Et le 401 fait partie du contrat de chaque opération.
    for chemin in ("/disponibilites", "/courses", "/courses/recherche"):
        assert "401" in schema["paths"][chemin]["post"]["responses"]


def test_declarer_le_jeton_n_ampute_pas_le_reste_du_schema() -> None:
    """Ajouter la sécurité ne doit rien retirer de ce que FastAPI produit.

    Reconstruire le document en rappelant `get_openapi` à la main obligerait à
    reproduire les arguments que FastAPI lui passe, et perdrait en silence tout
    ce qu'on oublie. `routes` en premier : l'omettre vide `paths` sans un mot —
    c'est `test_les_cinq_operations_ont_un_schema_declare` qui le rattrape.

    `servers` est l'autre perte, et c'est celle que ce test tient. Ne pas se
    fier au `root_path` pour la rattraper : deux mécanismes distincts s'y
    croisent. `FastAPI.openapi()` passe `servers=self.servers` à `get_openapi`,
    et la route `/openapi.json` se contente d'**ajouter** le `root_path` à ce
    qu'elle reçoit — elle ne restaure jamais ce que le premier a laissé tomber.
    Mesuré avec `app.servers = [{"url": "https://prod.example.com"}]` et un
    wrapper amputant : sous `root_path=/api`, la réponse rend `[{"url": "/api"}]`
    seul, et l'adresse de production a disparu du document dont un client se
    génère.

    Le test appelle donc `app.openapi()` directement, sans passer par la route :
    c'est le chemin où `servers` se perd, et celui que le `root_path` ne masque
    pas. Il est posé avant le premier appel, FastAPI mettant le document en cache
    dès qu'il l'a calculé une fois.
    """
    app = creer_app()
    app.servers = [{"url": "/api"}]

    schema = app.openapi()

    assert schema["servers"] == [{"url": "/api"}]
    assert schema["info"]["summary"] == app.summary
    # Sans quoi le test passerait aussi sur un schéma qui a perdu la sécurité.
    assert schema["security"] == [{JETON_PORTEUR: []}]


# --- Le journal des appels d'outils ------------------------------------------


async def lire_journal(
    fabrique: async_sessionmaker[AsyncSession],
) -> list[EntreeJournal]:
    """Les traces, dans l'ordre où elles ont été écrites."""
    async with fabrique() as session:
        lignes = await session.scalars(select(EntreeJournal).order_by(EntreeJournal.id))
        return list(lignes.all())


@respx.mock
async def test_chaque_operation_laisse_sa_trace(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Les cinq opérations, dans l'ordre d'une conversation, et cinq traces.

    C'est le critère de la story : rejouer une conversation après coup suppose
    que **chaque** invocation ait laissé sa ligne, pas seulement celles qui
    écrivent. Une recherche de disponibilité qui ne rendrait rien est justement
    ce qu'on veut pouvoir relire quand le client dit « on m'a répondu qu'il n'y
    avait personne ».

    L'opération est nommée du vocabulaire métier et non du chemin HTTP : c'est
    ce nom que la façade MCP emploiera pour le même appel.

    Les trois champs que la story nomme sont assertés **sur les cinq**, pas sur
    une seule. Mesuré : ce test ne regardait que `operation` et `succes`, et
    `test_une_trace_porte_ses_arguments_sa_reponse_et_sa_duree` ne lit
    `reponse` que sur `deplacer` — supprimer `trace.reponse = rendu` des quatre
    autres routes laissait la suite verte, alors que « sa réponse » est un des
    trois champs du critère.

    Même trou sur la colonne `course_id` : seul `deplacer` l'éprouvait. Elle est
    ici confrontée aux deux autres opérations qui nomment une course, et à sa
    valeur nulle sur les deux qui n'en nomment aucune — c'est cette dernière qui
    dit que la colonne suit l'opération et non l'ordre d'écriture.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        await appelant.post("/courses/recherche", json={"telephone": "+33600000001"})
        await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": posee["course_id"],
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T17:00:00",
            },
        )
        await appelant.post(
            "/courses/annulation",
            json={"course_id": posee["course_id"], "telephone": "+33600000001"},
        )

    traces = await lire_journal(sessions_independantes)

    assert [trace.operation for trace in traces] == [
        "chercher_disponibilite",
        "reserver",
        "retrouver_courses",
        "deplacer",
        "annuler",
    ]
    assert all(trace.succes for trace in traces)

    # `is not None` est ici le discriminant exact : `_consigner` écrit `None`
    # quand la route n'a pas posé `trace.reponse`. Un `assert all(...)` sur la
    # valeur brute passerait sur une chaîne vide.
    assert all(trace.reponse is not None for trace in traces)
    assert all(json.loads(trace.arguments) for trace in traces)

    par_operation = {trace.operation: trace for trace in traces}
    assert par_operation["reserver"].course_id == posee["course_id"]
    assert par_operation["deplacer"].course_id == posee["course_id"]
    assert par_operation["annuler"].course_id == posee["course_id"]
    assert par_operation["chercher_disponibilite"].course_id is None
    assert par_operation["retrouver_courses"].course_id is None


@respx.mock
async def test_une_trace_porte_ses_arguments_sa_reponse_et_sa_duree(
    sessions_independantes: async_sessionmaker[AsyncSession], flotte: list[int]
) -> None:
    """Les trois champs que la story nomme, sur un appel qui aboutit.

    Le `course_id` entre dans les arguments : sans lui, la trace d'un
    déplacement ne dirait pas quelle course a bougé, et le rejeu serait
    impossible. La colonne `course_id`, elle, ne se remplit qu'au succès — elle
    porte une clé étrangère, et un identifiant inventé ferait échouer l'écriture
    de la trace même qui l'intéresse.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await poser_une_course(appelant)
        await appelant.post(
            "/courses/deplacement",
            json={
                "course_id": posee["course_id"],
                "telephone": "+33600000001",
                "nouvelle_heure": "2026-06-03T17:00:00",
            },
        )

    trace = (await lire_journal(sessions_independantes))[-1]

    assert trace.operation == "deplacer"
    arguments = json.loads(trace.arguments)
    assert arguments["course_id"] == posee["course_id"]
    assert arguments["nouvelle_heure"] == "2026-06-03T17:00:00"
    assert trace.reponse is not None
    assert json.loads(trace.reponse)["debut"] == heure_locale(17)
    assert trace.duree_ms is not None and trace.duree_ms >= 0
    assert trace.course_id == posee["course_id"]
    # `is not None` passait sur n'importe quel fuseau, alors que la convention du
    # dépôt est l'UTC explicite : c'est en UTC que les instants sont stockés, et
    # une trace relue dans un autre fuseau ferait mentir le journal d'une heure
    # deux fois par an.
    assert trace.horodatage.tzinfo is UTC


async def test_la_duree_tracee_est_une_duree_en_millisecondes(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """La durée est l'un des trois champs que la story nomme, et le seul non pincé.

    `assert duree_ms >= 0` se contentait de n'importe quelle formule positive :
    une constante, un compte en secondes, une lecture d'horloge absolue. Mesuré —
    remplacer le calcul par `duree_ms = 0` laissait la suite entière verte.

    L'horloge du module est remplacée par deux instants connus : c'est la seule
    façon d'asserter une valeur exacte plutôt qu'un encadrement, et de faire
    porter le test sur une seule variable.
    """
    instants = iter([0.0, 0.25])
    monkeypatch.setattr(api, "monotonic", lambda: next(instants))

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses/recherche", json={"telephone": "+33600000001"}
        )

    assert reponse.status_code == 200, reponse.text
    trace = (await lire_journal(sessions_independantes))[0]
    assert trace.duree_ms == 250


@pytest.mark.parametrize(
    ("champ", "longueur", "code"),
    [
        # `Client.telephone` est un `String(20)` unique et indexé.
        ("telephone", 20, 200),
        ("telephone", 21, 422),
    ],
)
async def test_les_bornes_de_longueur_sont_celles_des_colonnes(
    sessions_independantes: async_sessionmaker[AsyncSession],
    champ: str,
    longueur: int,
    code: int,
) -> None:
    """SQLite ne fait rien respecter d'un `String(20)`, la validation si.

    Sans cette borne, un téléphone de mille caractères s'écrirait tel quel dans
    une colonne déclarée à vingt, et la ligne deviendrait irretrouvable pour tous
    les appels suivants — qui chercheront le numéro réel. Mesuré : supprimer les
    cinq `Field(max_length=…)` laissait les 458 tests verts. Ce n'est plus vrai
    des quatre autres bornes, que `test_chaque_alias_refuse_ce_qui_depasse_sa_borne`
    tue désormais une par une ; celle-ci reste la seule éprouvée **à travers une
    route**, c'est-à-dire avec la traduction en 422 que la façade en fait.

    Le test porte sur la **frontière** et non sur la démesure : un corps de mille
    caractères survivrait à une mutation qui remplacerait 20 par 500.

    Le bourrage est un `9` et non un `3`, et ce n'est pas indifférent : `+333…`
    s'annonce français par son indicatif sans en avoir la forme, et
    `_numero_valide` le refuse désormais en 422 — le cas mesuré du 12 août 2026.
    Ce test tomberait alors pour la mauvaise raison, en disant « borne » là où le
    refus dirait « numéro malformé ». Un chiffre qui ne compose aucun indicatif
    laisse la borne seule en cause.
    """
    valeur = "+" + "9" * (longueur - 1)
    assert len(valeur) == longueur

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post("/courses/recherche", json={champ: valeur})

    assert reponse.status_code == code, reponse.text


# Les cinq validateurs de chaîne de la façade, chacun avec la borne qu'il
# déclare. La liste est écrite à la main, et c'est voulu : elle dit ce que le
# test croit protéger, et un alias ajouté sans y figurer se voit à la lecture.
ALIAS_ET_BORNES: list[tuple[Any, int]] = [
    (api.Telephone, 20),
    (api.Prenom, 80),
    (api.Libelle, 300),
    (api.NomChauffeur, 80),
    (api.CleIdempotence, 80),
]
NOMS_D_ALIAS = ["telephone", "prenom", "libelle", "chauffeur_nom", "cle_idempotence"]


@pytest.mark.parametrize(("alias", "borne"), ALIAS_ET_BORNES, ids=NOMS_D_ALIAS)
def test_chaque_alias_refuse_ce_qui_depasse_sa_borne(alias: Any, borne: int) -> None:
    """Les cinq bornes, pas seulement celle du téléphone.

    Le test HTTP ci-dessus est paramétré sur `telephone` seul, alors que sa
    docstring parle des cinq : retirer le `max_length` de `Prenom`, `Libelle`,
    `NomChauffeur` ou `CleIdempotence` laissait la suite entière verte. La
    conséquence est celle que l'autre décrit — une écriture hors gabarit dans une
    colonne déclarée, et une ligne irretrouvable pour les appels suivants.

    Éprouvé sur l'alias plutôt qu'à travers une route : chacun sert dans un corps
    différent, et monter cinq requêtes complètes ferait varier la route en même
    temps que la borne. `TypeAdapter` valide l'annotation seule, donc une
    variable par cas.

    La valeur est faite d'un seul caractère : `max_length` compte les caractères,
    et un accent ou un espace y ajouterait une question à laquelle ce test ne
    répond pas.

    Les cinq bornes sont écrites en dur ici, et devront le rester : le jour où
    `api.py` les importera d'un endroit unique — c'est le constat I11 —, les
    importer ici aussi ferait comparer une valeur à elle-même. Ce test doit dire
    ce que les bornes **valent**, pas d'où elles viennent.
    """
    adaptateur = TypeAdapter(alias)

    assert adaptateur.validate_python("x" * borne) == "x" * borne
    with pytest.raises(ValidationError):
        adaptateur.validate_python("x" * (borne + 1))


@pytest.mark.parametrize(
    "alias", [alias for alias, _ in ALIAS_ET_BORNES], ids=NOMS_D_ALIAS
)
def test_chaque_alias_nettoie_ses_bords_et_refuse_le_vide(alias: Any) -> None:
    """Le nettoyage n'était tué que sur `Telephone` et `CleIdempotence`.

    Le retirer de `Prenom`, `Libelle` ou `NomChauffeur` ne faisait rien tomber.
    Il est porté par `strip_whitespace=True` et `min_length=1` de `_texte`, qui
    ont remplacé un `AfterValidator` au traitement de S19. Ce test impose aux
    cinq alias le même comportement de frontière ; ce que chacun protège en aval,
    en revanche, diffère, et il faut le dire pour ne pas laisser croire à une
    garde uniforme.

    **Le refus du vide.** Sur `Telephone`, `Prenom` et `CleIdempotence`, `" "`
    descendrait jusqu'aux opérations, qui lèvent une `FauteAppelantError` — un
    422 aussi, mais sans le détail des champs que Pydantic met au journal. Sur
    `Libelle` et `NomChauffeur`, non : le domaine les rattrape en refus dicibles,
    `DemandeAdresseInvalideError` et `PropositionInvalideError`, tous deux rendus
    en 409 avec une phrase correcte.

    **Le nettoyage des bords.** Sa portée a rétréci à la revue E1 :
    `_chauffeur_propose` normalise désormais les deux côtés de sa comparaison,
    donc le retirer de `NomChauffeur` ne rouvre plus le chauffeur irréservable. Il
    reste décisif sur `CleIdempotence`, où `"appel-42 "` et `"appel-42"` doivent
    désigner le même rejeu, et sur `Telephone`, qui est la clé de recherche d'un
    client. Sur `Prenom`, `Libelle` et `NomChauffeur`, il ne tient plus qu'une
    frontière uniforme — ce qui vaut d'être imposé, mais ne protège aucun défaut
    nommé.

    La valeur reste courte pour ne pas dupliquer
    `test_chaque_alias_borne_la_valeur_nettoyee_et_non_la_brute`, qui éprouve
    l'interaction des deux gardes : depuis S19, la borne juge la valeur
    **nettoyée**, et c'est lui qui le tient.
    """
    adaptateur = TypeAdapter(alias)

    assert adaptateur.validate_python("  valeur  ") == "valeur"
    with pytest.raises(ValidationError):
        adaptateur.validate_python("   ")


@pytest.mark.parametrize(("alias", "borne"), ALIAS_ET_BORNES, ids=NOMS_D_ALIAS)
def test_chaque_alias_borne_la_valeur_nettoyee_et_non_la_brute(
    alias: Any, borne: int
) -> None:
    """L'ordre des deux gardes, et il était inversé.

    `Field(max_length=…)` juge la valeur **brute** en Pydantic v2 ; un
    `AfterValidator` de nettoyage ne passe qu'ensuite. Une clé de 80 caractères
    suivie d'un espace était donc refusée en 422 pour dépassement, alors qu'elle
    en vaut 80 une fois nettoyée — et la docstring du nettoyage promettait
    pourtant que `"appel-42 "` et `"appel-42"` sont une seule et même clé.

    `StringConstraints(strip_whitespace=True, …)` nettoie d'abord. Ce test le
    tient : une valeur pile à la borne, bordée d'espaces, doit passer et rendre
    sa forme nettoyée. Avec l'ancien ordre elle levait `string_too_long`.
    """
    adaptateur = TypeAdapter(alias)
    pile = "x" * borne

    assert adaptateur.validate_python(f"  {pile}  ") == pile
    # Et la borne s'applique quand même, sur la valeur nettoyée : le nettoyage
    # ne doit pas devenir un moyen de la contourner.
    with pytest.raises(ValidationError):
        adaptateur.validate_python(f"  {'x' * (borne + 1)}  ")


@respx.mock
async def test_un_refus_laisse_une_trace_qui_nomme_sa_cause(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Ce sont les appels qui échouent qu'on relit le plus.

    La trace doit survivre au refus : l'opération annule sa transaction, et une
    trace écrite dedans disparaîtrait avec — le journal ne garderait alors que
    les appels réussis, c'est-à-dire l'inverse de ce qu'on vient y chercher.

    Elle nomme la classe autant que le message : « CourseIntrouvableError » dit
    d'où vient le refus là où sa phrase ne dit que ce que le client a entendu.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": 4242, "telephone": "+33600000001"},
        )

    assert reponse.status_code == 409
    traces = await lire_journal(sessions_independantes)

    assert len(traces) == 1
    assert traces[0].operation == "annuler"
    assert traces[0].succes is False
    assert traces[0].reponse is not None
    assert "CourseIntrouvableError" in traces[0].reponse
    assert MESSAGE_COURSE_INTROUVABLE in traces[0].reponse
    # La course demandée n'existe pas : la colonne reste vide, l'identifiant
    # n'est lisible que dans les arguments.
    assert traces[0].course_id is None
    assert json.loads(traces[0].arguments)["course_id"] == 4242


async def test_une_panne_indicible_laisse_aussi_sa_trace(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """« Chaque invocation », y compris celles qui partent en 500.

    Une panne est justement l'appel qu'on vient relire : le client s'est entendu
    dire qu'on ne pouvait pas le servir, et la réponse ne dit rien de la cause —
    par construction. Sans la trace, il ne resterait que la pile dans le journal
    applicatif, sans les arguments qui l'ont provoquée.

    `raise_app_exceptions=False` parce que Starlette relaie l'exception après
    avoir appelé le gestionnaire : c'est la trace qui nous intéresse, pas la
    remontée.
    """

    async def tomber(*args: object, **kwargs: object) -> None:
        raise RuntimeError("colonne inconnue : statut_v2")

    monkeypatch.setattr(operations, "annuler", tomber)

    async with ouvrir_api(
        sessions_independantes, remonter_les_pannes=False
    ) as appelant:
        reponse = await appelant.post(
            "/courses/annulation",
            json={"course_id": 7, "telephone": "+33600000001"},
        )

    assert reponse.status_code == 500
    traces = await lire_journal(sessions_independantes)

    assert len(traces) == 1
    assert traces[0].operation == "annuler"
    assert traces[0].succes is False
    assert traces[0].reponse == "RuntimeError: colonne inconnue : statut_v2"
    assert json.loads(traces[0].arguments)["course_id"] == 7


async def test_une_demande_illisible_ne_laisse_pas_de_trace(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le journal trace des invocations, et une demande refusée n'en est pas une.

    La validation rejette le corps avant que la route ne s'exécute : aucune
    opération n'a été appelée, il n'y a donc ni arguments valides à consigner,
    ni durée à mesurer. Le refus se voit dans le journal applicatif, où
    `_sur_demande_illisible` l'écrit.
    """
    async with ouvrir_api(sessions_independantes) as appelant:
        reponse = await appelant.post("/courses/recherche", json={"telephone": "  "})

    assert reponse.status_code == 422
    assert await lire_journal(sessions_independantes) == []


async def test_un_appel_refuse_faute_de_jeton_ne_laisse_pas_de_trace(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le journal trace des appels d'outils, pas des tentatives d'intrusion.

    La garde d'authentification s'exécute avant le routage : aucune opération
    n'a été invoquée, il n'y a donc rien à rejouer. Le refus se voit dans le
    journal applicatif, où la story 3.2 l'a mis — pas dans une table que l'on
    relit pour reconstituer une conversation, et qu'un balayage d'URL
    remplirait sans rien apprendre à personne.
    """
    async with ouvrir_api(sessions_independantes, porteur={}) as anonyme:
        reponse = await anonyme.post("/courses/recherche", json={"telephone": "+33"})

    assert reponse.status_code == 401
    assert await lire_journal(sessions_independantes) == []


@respx.mock
async def test_une_trace_impossible_a_ecrire_ne_prive_pas_le_client_de_sa_reponse(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Une panne de journal reste une panne de journal.

    Retirer au client la réponse qu'il a obtenue parce que la table a disparu
    ferait d'un incident d'exploitation une panne de service. L'échec part au
    journal applicatif — il ne disparaît pas en silence, ce que les conventions
    du projet interdisent.

    La table est réellement supprimée plutôt que `_consigner` remplacé : c'est
    l'écriture qui doit échouer, et `_consigner` porte justement le `try` qu'on
    veut éprouver. Le remplacer aurait testé son absence.
    """
    async with sessions_independantes() as session:
        await session.execute(text("DROP TABLE journal"))
        await session.commit()

    with caplog.at_level(logging.ERROR, logger="taxi.api"):
        async with ouvrir_api(sessions_independantes) as appelant:
            reponse = await appelant.post(
                "/courses/recherche", json={"telephone": "+33600000001"}
            )

    assert reponse.status_code == 200, reponse.text
    assert reponse.json() == {"courses": []}
    assert "Trace de retrouver_courses non écrite" in caplog.text


async def test_une_trace_reussie_sans_reponse_est_signalee(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le seul silence que `_consigner` ne couvrait pas.

    `Trace` laisse représentable « réussi, et rien à dire » : rien n'oblige une
    route à poser `trace.reponse`, et celle qui l'oublie écrit une ligne réussie
    et muette — indistinguable d'une réponse volontairement vide. Le type ne peut
    pas mieux : `Trace` se remplit au fur et à mesure, et l'oubli n'est visible
    qu'à la fin. C'est donc un avertissement qui nomme le cas.

    Éprouvé sur `_consigner` directement, sans passer par une route : aucune des
    cinq ne produit ce cas, et en fabriquer une qui le produise reviendrait à
    écrire le bug pour le tester. Le témoin — une trace qui, elle, porte sa
    réponse — établit que l'avertissement suit la condition et n'est pas posé
    sans elle.
    """
    with caplog.at_level(logging.WARNING, logger="taxi.api"):
        await api._consigner(
            sessions_independantes,
            "retrouver_courses",
            {"telephone": "+33600000001"},
            api.Trace(),
            debut=monotonic(),
            echec=None,
        )
    assert "sans réponse" in caplog.text

    caplog.clear()
    portante = api.Trace()
    portante.reponse = CRENEAU_RENDU
    with caplog.at_level(logging.WARNING, logger="taxi.api"):
        await api._consigner(
            sessions_independantes,
            "retrouver_courses",
            {"telephone": "+33600000001"},
            portante,
            debut=monotonic(),
            echec=None,
        )
    assert "sans réponse" not in caplog.text


async def test_un_appel_annule_ne_tente_pas_d_ecrire_de_trace(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le client raccroche : la trace ne s'écrit pas, mais le silence est nommé.

    Sous anyio, une annulation est re-livrée à chaque point d'attente tant que
    le scope n'est pas quitté : tenter l'écriture relèverait `CancelledError` au
    premier `await`, et celle-ci traverserait le `except Exception` de
    `_consigner`, qui ne voit pas les `BaseException`. Ni trace, ni ligne
    d'échec — exactement le silence que sa docstring promet de ne jamais
    produire.

    Le gestionnaire est appelé directement : reproduire un raccroché à travers
    le transport ASGI dépendrait d'un ordonnancement qu'aucun test ne maîtrise,
    et prouverait moins que ce bloc-ci.
    """
    with (
        caplog.at_level(logging.WARNING, logger="taxi.api"),
        pytest.raises(asyncio.CancelledError),
    ):
        async with api._tracer(sessions_independantes, "reserver", {}):
            raise asyncio.CancelledError

    assert await lire_journal(sessions_independantes) == []
    assert "Appel de reserver annulé" in caplog.text


async def test_une_reponse_illisible_par_pydantic_ne_fait_pas_tomber_l_appel(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La sérialisation de la trace est dans le `try`, pas devant.

    Hors de lui, un modèle que pydantic ne saurait pas rendre ferait tomber un
    appel **qui a réussi** : l'opération est finie, la réponse est construite, et
    c'est la journalisation qui la retirerait au client. La promesse de
    `_consigner` — n'empêcher jamais la réponse de partir — ne tient que si tout
    ce qui peut lever se trouve derrière la garde.
    """

    class Recalcitrante(BaseModel):
        model_config = {"arbitrary_types_allowed": True}
        objet: object = object()

    with caplog.at_level(logging.ERROR, logger="taxi.api"):
        async with api._tracer(sessions_independantes, "reserver", {}) as trace:
            trace.reponse = Recalcitrante()

    assert await lire_journal(sessions_independantes) == []
    assert "Trace de reserver non écrite" in caplog.text


async def test_une_annulation_pendant_l_ecriture_de_la_trace_laisse_une_ligne(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """L'autre fenêtre, plus étroite d'un `await`, et tout aussi muette.

    Les deux appels à `_consigner` sont hors du `try` de `_tracer` : une
    annulation qui tombe pendant l'insertion — le client raccroche à l'instant
    où la réponse part — ne rencontre aucune garde. Elle traverse le
    `except Exception` de `_consigner`, qui ne voit pas les `BaseException`, et
    repart sans laisser ni ligne en base, ni ligne au journal applicatif.

    La fabrique lève à l'ouverture de session, ce qui place l'annulation au
    premier point d'attente de l'écriture — là où anyio la re-livrerait.
    """

    def fabrique_annulee() -> AsyncSession:
        raise asyncio.CancelledError

    with (
        caplog.at_level(logging.WARNING, logger="taxi.api"),
        pytest.raises(asyncio.CancelledError),
    ):
        async with api._tracer(fabrique_annulee, "annuler", {}):  # type: ignore[arg-type]
            pass

    assert await lire_journal(sessions_independantes) == []
    assert "Trace de annuler abandonnée : appel annulé" in caplog.text


async def test_une_annulation_qui_efface_un_echec_le_laisse_au_journal(
    sessions_independantes: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """L'annulation **remplace** l'exception qu'on était en train de tracer.

    Sur le chemin d'échec, `_tracer` attrape l'erreur métier puis appelle
    `_consigner` ; si le client raccroche à cet instant, la `CancelledError`
    repart à la place de l'erreur d'origine — qui n'atteint alors ni la table, ni
    les gestionnaires de la façade. Sans `exc_info`, le seul témoin de l'appel
    serait une ligne disant qu'on a raccroché, et un défaut du backend
    concomitant d'un raccroché disparaîtrait sans laisser de trace.
    """

    def fabrique_annulee() -> AsyncSession:
        raise asyncio.CancelledError

    with (
        caplog.at_level(logging.WARNING, logger="taxi.api"),
        pytest.raises(asyncio.CancelledError),
    ):
        async with api._tracer(fabrique_annulee, "reserver", {}):  # type: ignore[arg-type]
            raise RuntimeError("index ux_course_chauffeur_debut_prevue corrompu")

    assert "Trace de reserver abandonnée" in caplog.text
    # L'échec d'origine survit à l'annulation qui l'a effacé.
    assert "ux_course_chauffeur_debut_prevue corrompu" in caplog.text


# --- Le montage lui-même -----------------------------------------------------


def test_construire_l_application_ne_lit_pas_la_configuration() -> None:
    """`api.app` existe sans `BACKEND_TOKEN`, et c'est délibéré.

    `test_erreurs.py` importe tous les modules du paquet sans configuration.
    Construire les réglages à l'import ferait échouer sa découverte — et, en
    exploitation, la panne se déclarerait à l'import plutôt qu'au démarrage, là
    où le message de `ConfigurationError` est lisible.
    """
    app = creer_app()

    assert not hasattr(app.state, "reglages")
