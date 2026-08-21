"""Deux appels sur le même créneau, en conditions réelles — story 7.4.

Le critère : *deux conversations menées en parallèle sur le même créneau : une
réservation aboutit, l'autre s'entend proposer autre chose*.

La sérialisation elle-même est acquise depuis le lot 2 et
`test_operations.py::test_deux_reservations_simultanees_...` l'éprouve au niveau
du domaine, barrière de synchronisation à l'appui. Ce fichier-ci regarde la même
course d'un cran plus haut, **par les deux façades**, parce que la story ne parle
pas de deux appels de fonction mais de deux conversations : ce qui compte est le
code et la phrase que chaque appelant reçoit, et le fait que le perdant ait de
quoi continuer.

**Ce que la mesure sur un vrai serveur a montré, et qui commande le prompt.** Le
perdant ne reçoit pas un message, il en reçoit **plusieurs selon la course** :

    « Karim conduit déjà un client de 21 h 17 à 21 h 23. »
    « Karim doit prendre en charge un autre client à 21 heures,
      il lui manque 2 minutes. »
    « Karim termine une course à 16 h 10 et ne peut pas être sur place
      avant 16 h 25 : il lui manque 15 minutes. »

Chevauchement, marge avant, marge après — et une quatrième, « Ce créneau vient
d'être pris à l'instant », pour la collision que l'index unique rattrape. La
troisième manquait à la première version de ce fichier comme à celle du prompt :
elle n'est apparue qu'en lisant ce que le test rendait vraiment. Aucune de ces
phrases ne propose quoi que ce soit, et l'agent ne peut pas décider sur le
libellé : c'est la **situation** qui commande. Une réservation refusée se
rattrape en cherchant à nouveau, ce que `agent/prompts/nouvelle-course.md`
prescrit désormais.
"""

import asyncio
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_api import (
    BASTILLE,
    DEBUT_ROUTE,
    GARE_DE_LYON,
    MAINTENANT,
    ouvrir_api,
    simuler_services,
)
from test_mcp_server import ouvrir_mcp, structure

from taxi import operations
from taxi.models import Chauffeur, Course

# L'heure visée par les deux appelants. Une seule, et c'est tout le sujet.
CRENEAU = "2026-06-03T16:00:00"
# Naïve dans la demande — la façade la lit dans le fuseau de la compagnie —,
# elle doit être resituée pour être comparée à ce que la façade rend.
FUSEAU = "Europe/Paris"


@pytest.fixture
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)


@pytest.fixture
async def karim(sessions_independantes: async_sessionmaker[AsyncSession]) -> int:
    """**Un seul chauffeur**, sans quoi il n'y a pas de course du tout.

    À trois chauffeurs, les deux appelants sont servis par deux chauffeurs
    différents et repartent tous les deux avec leur course : le test passerait au
    vert sans avoir jamais éprouvé le conflit qu'il annonce.
    """
    async with sessions_independantes() as session:
        chauffeur = Chauffeur(nom="Karim")
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def compter(fabrique: async_sessionmaker[AsyncSession]) -> int:
    async with fabrique() as session:
        return await session.scalar(select(func.count()).select_from(Course)) or 0


# Assez pour que le second appel entre pendant que le premier dort, assez peu
# pour ne rien coûter à la suite. Une constante et non un paramètre : les deux
# appelants prennent la même valeur, et un réglage que personne ne règle se lit
# comme une variation éprouvée qui ne l'est pas.
DELAI_OSRM = 0.05


def forcer_l_entrelacement() -> dict[str, list[float]]:
    """Ralentit OSRM et relève qui y entre quand — la preuve de la concurrence.

    **Sans cela, ce fichier prouverait tout autre chose.** Les doubles répondent
    en microsecondes : rien ne garantit que le second appel commence avant que le
    premier n'ait fini, et deux requêtes qui se suivent donnent exactement les
    mêmes assertions — un 201, un 409, une course en base. Le test serait vert
    sur une application qui sérialise tout, c'est-à-dire sans avoir jamais
    éprouvé ce que la story nomme.

    Le délai place les deux appels dans OSRM en même temps ; les instants
    relevés le disent. C'est la technique de `test_backend_lent.py`, retournée :
    là-bas elle prouvait que deux appels d'une même requête partent ensemble,
    ici que deux requêtes distinctes se chevauchent.
    """
    journal: dict[str, list[float]] = {"entrees": [], "sorties": []}
    itineraire = httpx.Response(
        200,
        json={
            "code": "Ok",
            "routes": [{"duration": 600.0, "distance": 2310.4, "legs": []}],
            "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
        },
    )

    async def repondre(_requete: httpx.Request) -> httpx.Response:
        journal["entrees"].append(asyncio.get_running_loop().time())
        await asyncio.sleep(DELAI_OSRM)
        journal["sorties"].append(asyncio.get_running_loop().time())
        return itineraire

    respx.get(url__startswith=DEBUT_ROUTE).mock(side_effect=repondre)
    return journal


def exiger_un_chevauchement(journal: dict[str, list[float]]) -> None:
    """Un appel est entré dans OSRM avant qu'un autre n'en soit sorti.

    **Le compte exact compte.** Mesuré : deux entrées, une par requête — la
    vérification rejouée sous le verrou retrouve la durée en cache et ne
    ressort pas. C'est ce qui autorise à lire la seconde entrée comme celle de
    *l'autre* requête. Un `>= 2` laisserait passer le jour où une requête
    lancerait deux appels à OSRM en parallèle — ce que la story 7.3 vient de
    faire pour les adresses : les deux instants comparés appartiendraient alors
    au même appelant, et le chevauchement serait celui d'une requête avec
    elle-même. L'égalité rougit bruyamment à ce moment-là, ce qui est
    exactement ce qu'on veut : la lecture ci-dessous serait à refaire.
    """
    assert len(journal["entrees"]) == 2, (
        f"{len(journal['entrees'])} passages par OSRM ({journal['entrees']}) au "
        "lieu de deux : un par requête était l'hypothèse de la comparaison qui suit"
    )
    assert journal["entrees"][1] < journal["sorties"][0], (
        "la seconde requête n'est entrée qu'une fois la première ressortie : "
        "elles se sont suivies, ce test ne prouve pas la concurrence"
    )


def demande(chauffeur_id: int, n: int) -> dict[str, Any]:
    return {
        "telephone": f"+3360000000{n}",
        "prenom": f"Client{n}",
        "depart": BASTILLE,
        "destination": GARE_DE_LYON,
        "creneau": {
            "debut": CRENEAU,
            "chauffeur_id": chauffeur_id,
            "chauffeur_nom": "Karim",
        },
    }


@respx.mock
async def test_par_rest_un_seul_gagne_et_l_autre_a_de_quoi_continuer(
    sessions_independantes: async_sessionmaker[AsyncSession],
    karim: int,
    horloge_figee: None,
) -> None:
    """Les deux moitiés du critère, dans l'ordre où le client les vit.

    D'abord une seule course en base — sinon deux taxis partent pour le même
    chauffeur à la même heure. Ensuite, et c'est ce que la story ajoute : le
    perdant obtient **autre chose**. Une recherche immédiate sur la même heure
    rend des créneaux voisins, et c'est ce que l'agent lui lira.

    Les deux appels partent par `asyncio.gather` sur la même application : ils
    sont réellement concurrents dans la boucle, et la base est un fichier — la
    fixture `sessions_independantes` s'en charge, celle en mémoire partageant une
    connexion, donc une transaction, et sérialisant tout sans qu'on le voie.
    """
    simuler_services()
    journal = forcer_l_entrelacement()

    async with ouvrir_api(sessions_independantes) as appelant:
        premiere, seconde = await asyncio.gather(
            appelant.post("/courses", json=demande(karim, 1)),
            appelant.post("/courses", json=demande(karim, 2)),
        )
        exiger_un_chevauchement(journal)
        codes = sorted([premiere.status_code, seconde.status_code])
        assert codes == [201, 409], (
            f"attendu une réussite et un refus, obtenu {codes} : "
            f"{premiere.text} / {seconde.text}"
        )
        assert await compter(sessions_independantes) == 1

        perdant = premiere if premiere.status_code == 409 else seconde
        refus = perdant.json()["message"]
        # Une phrase française, pas une trace : c'est elle que l'agent lit.
        assert "Karim" in refus, refus

        # **La seconde moitié du critère.** Le perdant n'est pas renvoyé les
        # mains vides : le planning a autre chose, et c'est un simple appel.
        rendu = await appelant.post(
            "/disponibilites",
            json={
                "depart": BASTILLE,
                "destination": GARE_DE_LYON,
                "heure_souhaitee": CRENEAU,
            },
        )

    assert rendu.status_code == 200, rendu.text
    propositions = rendu.json()["propositions"]
    assert propositions, "le perdant n'a rien à s'entendre proposer"
    # **Comparaison sur des instants, jamais sur des chaînes.** Le premier jet
    # comparait `p["debut"] != CRENEAU` : la façade rend l'heure locale avec son
    # décalage — « 2026-06-03T16:00:00+02:00 » — et la constante est naïve, si
    # bien que l'assertion était vraie de toute proposition, y compris du créneau
    # pris lui-même. Elle ne pouvait pas échouer, donc elle ne prouvait rien, et
    # la seconde moitié du critère reposait sur le seul `assert propositions`.
    #
    # L'assertion dit exactement sa revendication — le créneau pris n'est pas
    # reproposé — et rien de plus. Un `all(debut > pris)` en disait davantage :
    # il interdisait aussi toute proposition *antérieure* à l'heure souhaitée,
    # qui serait pourtant légitime, et l'aurait refusée sous un message
    # accusant à tort une reproposition du créneau pris.
    #
    # Elle discrimine, et c'est mesuré : sur un planning vide, la même requête
    # à la même heure rend `['2026-06-03T16:00:00+02:00']` — précisément le
    # créneau pris, et lui seul. Ici elle rend 16 h 30, 16 h 45 et 17 h.
    pris = datetime.fromisoformat(CRENEAU).replace(tzinfo=ZoneInfo(FUSEAU))
    rendues = [datetime.fromisoformat(p["debut"]) for p in propositions]
    assert pris not in rendues, (
        f"le créneau pris ({pris}) est reproposé parmi {rendues} : le perdant "
        "le redemanderait et se ferait refuser une seconde fois"
    )


@respx.mock
async def test_par_mcp_le_perdant_recoit_une_phrase_et_non_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession],
    karim: int,
    horloge_figee: None,
) -> None:
    """La façade que l'agent emprunte, et le piège qui lui est propre.

    Le SDK enveloppe toute exception levée dans un outil : le perdant
    entendrait « Error executing tool reserver_course » avant la phrase
    française, puisque le prompt dit de lire le motif tel quel. C'est pour cela
    que les outils rendent `Rendu | Refuse` — et c'est ici, sur le refus le plus
    fréquent en exploitation, que la garantie mérite d'être éprouvée.
    """
    simuler_services()
    journal = forcer_l_entrelacement()

    async with ouvrir_mcp(sessions_independantes) as session:
        arguments = {
            "telephone": "0639987654",
            "prenom": "Alice",
            "depart": BASTILLE,
            "destination": GARE_DE_LYON,
            "debut": CRENEAU,
            "chauffeur_id": karim,
            "chauffeur_nom": "Karim",
        }
        premiere, seconde = await asyncio.gather(
            session.call_tool("reserver_course", arguments),
            session.call_tool(
                "reserver_course", {**arguments, "telephone": "0639987655"}
            ),
        )

    exiger_un_chevauchement(journal)
    # `structure` plutôt qu'un déballage recopié : `test_mcp_server` le définit
    # déjà, et sa docstring dit pourquoi l'enveloppe `{"result": …}` n'apparaît
    # que sur les retours en union. Ma copie retombait sur `{}` là où l'originale
    # retombe sur le contenu à plat — le jour où le SDK cesserait d'envelopper,
    # ce test aurait échoué sur un compte de rendus au lieu de lire le refus.
    rendus = [structure(r) for r in (premiere, seconde)]
    poses = [r for r in rendus if "course_id" in r]
    refuses = [r for r in rendus if "refus" in r]
    assert len(poses) == 1, rendus
    assert len(refuses) == 1, rendus
    # Ni exception, ni préfixe anglais : le refus arrive comme une réponse.
    assert premiere.is_error is False and seconde.is_error is False
    assert "Error executing tool" not in refuses[0]["refus"]
    assert "Karim" in refuses[0]["refus"], refuses[0]
    assert await compter(sessions_independantes) == 1


@respx.mock
async def test_le_refus_ne_prend_pas_toujours_la_meme_forme(
    sessions_independantes: async_sessionmaker[AsyncSession],
    karim: int,
    horloge_figee: None,
) -> None:
    """Pourquoi le prompt ne doit pas reconnaître le motif au libellé.

    Deux situations distinctes rendent deux phrases distinctes, et le client ne
    voit aucune différence entre elles : dans les deux cas, le créneau qu'il
    voulait n'est plus. Un prompt qui déciderait de rechercher sur la
    reconnaissance d'une phrase raterait l'autre — d'où la règle écrite sur la
    situation et non sur le texte.

    Le premier refus est un chevauchement direct — même heure exactement. Le
    second ne l'est pas : la course posée occupe seize heures à seize heures dix
    — le double d'OSRM rend six cents secondes —, et une demande à seize heures
    dix ne la chevauche donc pas d'une seconde. C'est la **marge de
    repositionnement** qui refuse : Karim termine à 16 h 10, le trajet de
    repositionnement prend dix minutes et la marge cinq, il ne peut pas être sur
    place avant 16 h 25.

    Le premier jet de cette docstring annonçait « six minutes » et « le créneau
    d'après », c'est-à-dire une autre branche et une autre phrase que celles que
    ce test obtient. Les assertions passaient quand même — elles ne cherchent
    qu'une sous-chaîne —, et le fichier documentait un scénario qu'il ne joue
    pas. C'est aussi ainsi qu'une quatrième formulation a manqué à
    l'énumération du prompt pendant toute la story.
    """
    simuler_services()

    async with ouvrir_api(sessions_independantes) as appelant:
        posee = await appelant.post("/courses", json=demande(karim, 1))
        assert posee.status_code == 201, posee.text

        chevauchement = await appelant.post("/courses", json=demande(karim, 2))
        serre = dict(demande(karim, 3))
        serre["creneau"] = {**serre["creneau"], "debut": "2026-06-03T16:10:00"}
        marge = await appelant.post("/courses", json=serre)

    assert chevauchement.status_code == 409
    assert marge.status_code == 409
    phrases = {chevauchement.json()["message"], marge.json()["message"]}
    assert len(phrases) == 2, (
        f"les deux refus disent la même chose : {phrases} — le test ne montre "
        "plus ce qu'il annonce"
    )
    assert any("conduit déjà" in p for p in phrases), phrases
    # « ne peut pas être sur place » et non « il lui manque » : les deux branches
    # de marge — celle qui repositionne depuis la course précédente et celle qui
    # doit être à l'heure pour la suivante — finissent l'une comme l'autre par
    # « il lui manque N minutes ». Le fragment commun laisserait ce test vert sur
    # la branche que la docstring dit précisément ne pas jouer, le jour où la
    # marge ou la durée rendue par le double d'OSRM changerait. Celui-ci
    # n'appartient qu'à la marge de repositionnement, la seule décrite ci-dessus.
    assert any("ne peut pas être sur place" in p for p in phrases), phrases
