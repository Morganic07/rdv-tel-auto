"""La façade MCP, éprouvée par un vrai client MCP sur le vrai transport.

La story dit « un client MCP **quelconque** découvre le catalogue et appelle une
opération ». Appeler les fonctions d'outil en Python ne prouverait pas cela : ni
la négociation d'initialisation, ni le schéma publié, ni le jeton porté par le
transport n'y passeraient. Ces tests montent donc l'application Streamable HTTP
et parlent à travers `mcp.client` — le client du SDK, sur un transport ASGI qui
évite un vrai port sans rien retirer du protocole.

`httpx2` et non `httpx` : le SDK MCP 2.0 dépend du premier, et son client de
transport n'accepte que celui-là. Les deux cohabitent dans l'environnement, et
les confondre donne une erreur de type qui ne désigne pas la cause.

**Il n'y a donc pas de `pass_through` sur l'hôte du serveur**, à la différence de
`test_api`. `respx` intercepte les clients `httpx` — la BAN et OSRM, appelés par
le backend — et ne voit pas `httpx2`, par lequel passent les requêtes MCP.
Mesuré : retirer les sept lignes recopiées de `test_api` laisse les treize tests
verts, parce qu'elles ne laissaient passer rien qui fût intercepté.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import httpx2
import pytest
import respx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Repris de `test_api` plutôt que recopiés : le jeton, les réglages de test et
# les doubles de la BAN et d'OSRM décrivent le même environnement pour les deux
# façades. Deux copies divergeraient, et c'est justement la comparaison entre
# les deux façades que ces tests établissent.
from test_api import (
    JETON,
    MAINTENANT,
    heure_locale,
    reglages,
    simuler_services,
)

from taxi import api, operations
from taxi.api import creer_app
from taxi.mcp_server import CHEMIN_MCP, PORTEE, URL_MCP, JetonDeCompagnie
from taxi.models import Chauffeur, EntreeJournal

# L'hôte que le transport ASGI présente. Il figure dans l'allowlist du serveur
# parce que `dograh_backend_base_url` le désigne : sans cela le transport
# refuserait avant même de lire le jeton.
#
# Le port est celui de l'application, puisque la façade MCP y est montée. Le
# changer sans changer l'allowlist fait refuser tous les appels avant toute
# authentification, sur une erreur qui ne nomme pas le port.
HOTE = "mcp.test"
PORT = 8080
BASE = f"http://{HOTE}:{PORT}"


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Les deux horloges que la façade lit, et elles sont distinctes.

    `operations.maintenant` est celle des opérations, qui refusent une heure
    passée. `api.maintenant` est celle que lit `MaintenantRendu.depuis` —
    `api.py` importe le nom, donc le remplacer dans `operations` ne l'atteint
    pas. Que la façade MCP soit figée par ce second point est en soi la preuve
    qu'elle lit la même horloge que la façade REST, et non une copie.
    """
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)
    monkeypatch.setattr(api, "maintenant", lambda: MAINTENANT)


@pytest.fixture
async def flotte(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> list[int]:
    async with sessions_independantes() as session:
        chauffeurs = [Chauffeur(nom=nom) for nom in ("Karim", "Sonia", "Malik")]
        session.add_all(chauffeurs)
        await session.commit()
        return [chauffeur.id for chauffeur in chauffeurs]


@asynccontextmanager
async def ouvrir_mcp(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    jeton: str | None = JETON,
    **surcharges: object,
) -> AsyncIterator[ClientSession]:
    """Une session MCP initialisée, prête à lister et à appeler.

    Le cycle de vie est déroulé à la main : c'est lui qui démarre le gestionnaire
    de sessions du SDK, sans lequel toute requête échoue — et le transport ASGI
    ne le déroule pas de lui-même.

    `jeton=None` ouvre une session sans en-tête d'autorisation. Il est posé sur
    le client HTTP et non sur l'appel, pour la raison mesurée côté REST :
    `httpx` fusionne les en-têtes, si bien qu'un en-tête vide à l'appel ne retire
    rien.
    """
    app = creer_app(
        fabrique=fabrique,
        settings=reglages(dograh_backend_base_url=BASE, **surcharges),
    )
    entetes = {"Authorization": f"Bearer {jeton}"} if jeton is not None else {}
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=BASE,
            headers=entetes,
        ) as http,
        streamable_http_client(f"{BASE}{URL_MCP}", http_client=http) as flux,
    ):
        lecture, ecriture = flux[0], flux[1]
        async with ClientSession(lecture, ecriture) as session:
            await session.initialize()
            yield session


def structure(resultat: Any) -> Any:
    """Le contenu structuré d'un appel, déballé de l'enveloppe du SDK.

    L'enveloppe `{"result": …}` n'apparaît **que** pour les outils dont le type
    de retour est une union : le SDK y voit un schéma qui n'est pas un objet
    unique et le range sous une clé. `date_du_jour`, qui ne refuse jamais et rend
    un seul modèle, arrive donc à plat. La différence est visible du client, et
    c'est pour cela qu'elle est nommée ici plutôt que contournée en silence : le
    prompt de la story 5.2 lira l'une ou l'autre forme selon l'outil.
    """
    contenu = resultat.structured_content
    return contenu.get("result", contenu)


async def test_un_client_quelconque_decouvre_les_six_outils(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La découverte du catalogue, moitié du critère de la story.

    Six et non cinq : `date_du_jour` est là parce que la story 5.2 remplace les
    outils REST des nœuds, et que trois nœuds l'appellent en premier. Les noms
    sont ceux d'`agent/tools.json`, sans quoi la bascule serait une réécriture
    des prompts.
    """
    async with ouvrir_mcp(sessions_independantes) as session:
        catalogue = await session.list_tools()

    assert {outil.name for outil in catalogue.tools} == {
        "date_du_jour",
        "chercher_disponibilites",
        "reserver_course",
        "retrouver_courses",
        "deplacer_course",
        "annuler_course",
    }


async def test_le_catalogue_publie_de_quoi_appeler_sans_le_deviner(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """« Découvrir » suppose que le schéma suffise à composer l'appel.

    Un catalogue qui nommerait les outils sans décrire leurs paramètres
    obligerait le client à les connaître d'avance — ce que « quelconque »
    exclut.
    """
    async with ouvrir_mcp(sessions_independantes) as session:
        catalogue = await session.list_tools()

    annuler = next(o for o in catalogue.tools if o.name == "annuler_course")
    assert set(annuler.input_schema["required"]) == {"course_id", "telephone"}
    assert annuler.description
    # Le refus est dans le schéma de sortie : c'est ce qui dit au client qu'un
    # planning qui refuse n'est pas une panne.
    assert "Refuse" in str(annuler.output_schema)


async def test_une_operation_repond_par_le_transport(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'autre moitié du critère : appeler, et obtenir la réponse."""
    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool("date_du_jour", {})

    assert resultat.is_error is False
    assert structure(resultat)["date"] == "2026-06-02"
    # La borne vient du domaine, et la façade MCP la lit du même endroit que la
    # façade REST : sept jours après, à la même heure.
    assert structure(resultat)["horizon_maximum"] == "2026-06-09"


async def frapper(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    jeton: str | None,
    chemin: str = URL_MCP,
) -> httpx2.Response:
    """Une requête d'initialisation brute, sans passer par le client MCP.

    Le code de statut est lu directement plutôt qu'à travers le client : celui-ci
    enveloppe l'échec dans trois `ExceptionGroup` imbriqués dont le texte ne dit
    ni « 401 » ni « Unauthorized ». Une assertion sur ce texte passerait aussi
    bien sur une panne du serveur — elle prouverait « ça a échoué », pas « ça a
    été refusé ».
    """
    app = creer_app(fabrique=fabrique, settings=reglages(dograh_backend_base_url=BASE))
    entetes = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if jeton is not None:
        entetes["Authorization"] = f"Bearer {jeton}"
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=BASE
        ) as http,
    ):
        return await http.post(
            chemin,
            headers=entetes,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "essai", "version": "0"},
                },
            },
        )


async def test_sans_jeton_rien_ne_s_ouvre(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le jeton *Bearer* est la condition d'entrée, et il l'est au transport.

    Le refus tombe à l'initialisation, avant tout appel d'outil : un appelant
    sans jeton n'apprend même pas quels outils existent.
    """
    reponse = await frapper(sessions_independantes, jeton=None)

    assert reponse.status_code == 401
    # Exigé par la RFC 7235 sur tout 401, comme côté REST : il dit au client
    # comment s'authentifier au lieu de le laisser deviner.
    assert "Bearer" in reponse.headers.get("www-authenticate", "")


async def test_l_url_sans_slash_final_redirige_au_lieu_de_repondre(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le piège de la bascule, figé ici parce qu'il a coûté cher à diagnostiquer.

    La façade est montée sur `/mcp` et son routeur interne ne connaît que `/` :
    `/mcp` sans slash déclenche un 307 que le client du SDK ne suit pas — il rend
    « Unexpected content type » sur une réponse vide, une erreur qui ne désigne
    pas la cause. C'est pourquoi l'URL publiée est `URL_MCP`, slash compris.

    Ce test tombe si quelqu'un change le montage sans changer l'URL publiée, ou
    l'inverse.
    """
    redirige = await frapper(sessions_independantes, jeton=JETON, chemin=CHEMIN_MCP)
    assert redirige.status_code == 307
    assert redirige.headers["location"].endswith(URL_MCP)

    repond = await frapper(sessions_independantes, jeton=JETON, chemin=URL_MCP)
    assert repond.status_code == 200
    assert repond.headers["content-type"].startswith("text/event-stream")


async def test_un_jeton_faux_ne_vaut_pas_mieux_qu_aucun(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Les deux refus sont indiscernables, et c'est voulu.

    Distinguer « jeton absent » de « jeton faux » n'apprendrait rien à qui a le
    droit d'appeler, et tout à qui essaie de deviner.
    """
    reponse = await frapper(sessions_independantes, jeton="jeton-invente")

    assert reponse.status_code == 401


async def test_le_client_mcp_ne_s_initialise_pas_sans_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Et le refus atteint bien un vrai client, pas seulement le transport."""
    with pytest.raises(BaseException):  # noqa: B017 - groupes imbriqués du SDK
        async with ouvrir_mcp(sessions_independantes, jeton=None):
            pass


@respx.mock
async def test_une_course_se_pose_par_mcp_et_le_journal_la_nomme_comme_rest(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
) -> None:
    """Une écriture complète, et la trace qu'elle laisse.

    Le nom d'opération est celui de la façade REST — `reserver`, et non un nom
    tiré du protocole : `_tracer` le promettait avant que ce module existe, et
    c'est ce qui permet de relire un journal d'une traite quelle que soit la
    porte d'entrée.

    L'heure part sans offset, pour la raison mesurée sur la recherche : avec un
    offset, retirer la conversion de fuseau ne se verrait pas.
    """
    simuler_services()

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "reserver_course",
            {
                "telephone": "0639987654",
                "prenom": "Alice",
                "depart": "12 rue du Faubourg Saint-Antoine Paris",
                "destination": "rue Armand Carrel Paris",
                "debut": "2026-06-03T16:00:00",
                "chauffeur_id": flotte[0],
                "chauffeur_nom": "Karim",
            },
        )

    assert resultat.is_error is False
    pose = structure(resultat)
    assert pose["chauffeur_nom"] == "Karim"
    assert pose["debut"] == heure_locale(16)

    async with sessions_independantes() as lecture:
        lignes = (await lecture.scalars(select(EntreeJournal))).all()
    assert [ligne.operation for ligne in lignes] == ["reserver"]
    assert lignes[0].succes is True
    assert lignes[0].course_id == pose["course_id"]


@respx.mock
async def test_les_cinq_operations_s_enchainent_par_mcp(
    sessions_independantes: async_sessionmaker[AsyncSession],
    flotte: list[int],
) -> None:
    """Poser, retrouver, déplacer, annuler — le parcours complet du lot 4.

    Les deux façades exposent les mêmes cinq opérations ; celles que les tests
    ci-dessus n'appellent pas passent ici, sur une course réelle. Le déplacement
    porte une heure sans offset, seule forme qui éprouve la conversion de fuseau.
    """
    simuler_services()

    async with ouvrir_mcp(sessions_independantes) as session:
        pose = structure(
            await session.call_tool(
                "reserver_course",
                {
                    "telephone": "0639987654",
                    "prenom": "Alice",
                    "depart": "12 rue du Faubourg Saint-Antoine Paris",
                    "destination": "rue Armand Carrel Paris",
                    "debut": "2026-06-03T16:00:00",
                    "chauffeur_id": flotte[0],
                    "chauffeur_nom": "Karim",
                },
            )
        )

        trouvees = structure(
            await session.call_tool("retrouver_courses", {"telephone": "0639987654"})
        )
        assert [course["course_id"] for course in trouvees["courses"]] == [
            pose["course_id"]
        ]
        # Le numéro est retrouvé sous sa forme canonique : il a été dicté
        # `0639987654` et la course est cherchée sur `+33639987654`.
        assert trouvees["courses"][0]["depart"]

        deplacee = structure(
            await session.call_tool(
                "deplacer_course",
                {
                    "course_id": pose["course_id"],
                    "telephone": "0639987654",
                    "nouvelle_heure": "2026-06-03T17:30:00",
                },
            )
        )
        assert deplacee["ancien_debut"] == heure_locale(16)
        assert deplacee["debut"] == heure_locale(17, 30)

        annulee = structure(
            await session.call_tool(
                "annuler_course",
                {"course_id": pose["course_id"], "telephone": "0639987654"},
            )
        )
        assert annulee["deja_annulee"] is False
        assert annulee["debut"] == heure_locale(17, 30)

    async with sessions_independantes() as lecture:
        lignes = (await lecture.scalars(select(EntreeJournal))).all()
    assert [ligne.operation for ligne in lignes] == [
        "reserver",
        "retrouver_courses",
        "deplacer",
        "annuler",
    ]
    assert all(ligne.succes for ligne in lignes)


@respx.mock
async def test_un_refus_du_planning_arrive_sans_prefixe_anglais(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le cœur de la traduction, et il est mesuré plutôt que supposé.

    Le SDK enveloppe **toute** exception levée dans un outil :
    `Error executing tool <nom>: <message>`. Or ce message-ci est lu à voix haute
    à un client au téléphone, et le prompt dit de le lire tel quel. Un refus
    dicible ne passe donc pas par une exception : il rentre dans le résultat, que
    le SDK livre avec `is_error` à faux. Ce test tombe si quelqu'un « simplifie »
    en levant l'erreur.

    Le refus choisi est celui d'une course introuvable : il n'exige aucun montage
    et sa phrase est celle qu'entendrait le client.
    """
    simuler_services()

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "annuler_course",
            {"course_id": 4242, "telephone": "0639987654"},
        )

    assert resultat.is_error is False
    refus = structure(resultat)["refus"]
    assert refus == operations.MESSAGE_COURSE_INTROUVABLE
    assert "Error executing tool" not in refus


@respx.mock
async def test_un_refus_est_consigne_comme_un_echec(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Rendre le refus dans le résultat ne doit pas le faire passer pour réussi.

    C'est le risque propre à ce choix : l'exception est attrapée, et si elle
    l'était **dans** le bloc de trace, le journal dirait « réussi » sur un appel
    que le planning a refusé. Elle est donc attrapée à l'extérieur, comme la
    façade REST le fait par ses gestionnaires.
    """
    simuler_services()

    async with ouvrir_mcp(sessions_independantes) as session:
        await session.call_tool(
            "annuler_course",
            {"course_id": 4242, "telephone": "0639987654"},
        )

    async with sessions_independantes() as lecture:
        lignes = (await lecture.scalars(select(EntreeJournal))).all()
    assert [ligne.operation for ligne in lignes] == ["annuler"]
    assert lignes[0].succes is False


@respx.mock
async def test_une_demande_mal_formee_est_refusee_avant_le_domaine(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Les bornes des types sont publiées, donc elles s'appliquent au client.

    `course_id` est déclaré `ge=1` : un zéro est refusé par le schéma, sans
    qu'aucune opération soit appelée ni qu'aucune ligne de journal soit écrite.
    """
    simuler_services()

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "annuler_course",
            {"course_id": 0, "telephone": "0639987654"},
        )

    assert resultat.is_error is True
    async with sessions_independantes() as lecture:
        lignes = (await lecture.scalars(select(EntreeJournal))).all()
    assert lignes == []


@respx.mock
@pytest.mark.usefixtures("flotte")
async def test_les_heures_entrent_et_sortent_dans_le_fuseau_de_la_compagnie(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La conversion est celle de la façade REST, importée et non refaite.

    **L'heure est envoyée sans offset, et c'est tout le test.** `_en_utc` ne fait
    quelque chose que d'un instant naïf : un instant qui porte déjà son offset
    est respecté tel quel, donc retirer la conversion ne se verrait pas. Mesuré
    — le premier jet envoyait `16:00:00+02:00`, et la suppression de `_en_utc`
    laissait les douze tests verts.

    Or l'heure naïve est justement le cas réel : « un agent vocal n'a aucune
    raison de porter un offset », dit la docstring de `_en_utc`. Sans conversion,
    16 h serait lu comme 16 h UTC, c'est-à-dire 18 h à Paris — deux heures à
    côté, et un taxi qui vient trop tard.
    """
    simuler_services()

    naive = "2026-06-03T16:00:00"
    # Assertion de montage : si cette chaîne gagnait un offset, le test
    # cesserait d'éprouver la conversion sans cesser de passer.
    assert datetime.fromisoformat(naive).tzinfo is None

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "chercher_disponibilites",
            {
                "depart": "12 rue du Faubourg Saint-Antoine Paris",
                "destination": "rue Armand Carrel Paris",
                "heure_souhaitee": naive,
            },
        )

    propositions = structure(resultat)["propositions"]
    assert propositions
    assert propositions[0]["debut"] == heure_locale(16)
    assert datetime.fromisoformat(propositions[0]["debut"]).astimezone(UTC) == datetime(
        2026, 6, 3, 14, 0, tzinfo=UTC
    )


@respx.mock
@pytest.mark.usefixtures("flotte")
async def test_le_depart_est_resolu_comme_un_point_de_prise_en_charge(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La garde que la façade MCP pouvait le plus facilement omettre.

    `prise_en_charge=True` n'est passé que pour le départ : c'est là que le taxi
    attend quelqu'un, et une voie sans numéro n'y suffit pas. Le paramètre ayant
    un défaut permissif, l'oublier ne se verrait nulle part — d'où ce test, qui
    lit ce que la BAN a été appelée à résoudre et vérifie que le départ ressort
    douteux quand elle ne rend qu'une voie.
    """
    voie_seule = {
        "properties": {
            "label": "Rue du Faubourg Saint-Antoine 75012 Paris",
            "score": 0.9,
            "postcode": "75012",
            "city": "Paris",
            "type": "street",
        },
        "geometry": {"type": "Point", "coordinates": [2.3757, 48.8517]},
    }

    def repondre(requete: httpx.Request) -> httpx.Response:
        demande = requete.url.params["q"].lower()
        if "armand" in demande:
            return httpx.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "properties": {
                                "label": "Rue Armand Carrel 75019 Paris",
                                "score": 0.9,
                                "postcode": "75019",
                                "city": "Paris",
                                "type": "street",
                            },
                            "geometry": {
                                "type": "Point",
                                "coordinates": [2.3806, 48.8829],
                            },
                        }
                    ],
                },
            )
        return httpx.Response(
            200, json={"type": "FeatureCollection", "features": [voie_seule]}
        )

    simuler_services(reponse_ban=repondre)

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "chercher_disponibilites",
            {
                "depart": "rue du Faubourg Saint-Antoine Paris",
                "destination": "rue Armand Carrel Paris",
                "heure_souhaitee": heure_locale(16),
            },
        )

    rendu = structure(resultat)
    # Une voie sans numéro : douteuse au départ, où l'on attend quelqu'un ;
    # acceptable à l'arrivée, où l'on dépose.
    assert rendu["depart"]["douteuse"] is True
    assert rendu["destination"]["douteuse"] is False


async def test_un_jeton_accentue_est_reconnu_sous_la_forme_recue() -> None:
    """Le miroir exact du trou que la façade REST a documenté avoir eu.

    Un client qui envoie `clé-de-service` met sur le fil les octets UTF-8 de
    cette chaîne ; Starlette décode les en-têtes en **latin-1**, donc
    `verify_token` reçoit `clÃ©-de-service`. C'est cette forme-là qui doit être
    reconnue — et le littéral Python, justement, ne doit pas l'être : il ne
    correspond à aucune suite d'octets qu'un client aurait envoyée.

    Côté REST, s'être trompé d'encodage rendait 401 au jeton exact comme à tout
    autre : personne ne pouvait plus ouvrir l'API, et le refus étant muet, rien
    ne mettait sur la voie. Rien ne tenait ce chemin côté MCP.
    """
    verificateur = JetonDeCompagnie(reglages(backend_token="clé-de-service"))

    recu = "clé-de-service".encode().decode("latin-1")
    assert recu != "clé-de-service"

    accepte = await verificateur.verify_token(recu)
    assert accepte is not None
    assert accepte.scopes == [PORTEE]
    assert await verificateur.verify_token("clé-de-service") is None
    assert await verificateur.verify_token("autre-chose") is None


@respx.mock
async def test_une_panne_ne_se_deguise_pas_en_refus(
    sessions_independantes: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le chemin triste : ce qui n'est pas dicible doit rester une erreur.

    Le risque est propre au choix de rendre les refus dans le résultat : élargir
    la capture d'un cran ferait passer une panne pour une phrase à lire au
    client — « Je ne peux pas faire cela » sur un disque plein. Seule
    `DicibleError` est attrapée, et une panne repart en erreur d'outil, que le
    prompt ne lit pas.

    Le journal doit malgré tout porter l'échec : c'est ce qui permet de le
    rejouer après coup.
    """
    simuler_services()

    def tomber(*_: object, **__: object) -> None:
        raise RuntimeError("disque plein")

    monkeypatch.setattr(operations, "annuler", tomber)

    async with ouvrir_mcp(sessions_independantes) as session:
        resultat = await session.call_tool(
            "annuler_course",
            {"course_id": 1, "telephone": "0639987654"},
        )

    assert resultat.is_error is True
    assert resultat.structured_content is None

    async with sessions_independantes() as lecture:
        lignes = (await lecture.scalars(select(EntreeJournal))).all()
    assert [ligne.operation for ligne in lignes] == ["annuler"]
    assert lignes[0].succes is False
    assert "RuntimeError" in (lignes[0].reponse or "")
