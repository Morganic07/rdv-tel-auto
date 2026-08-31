"""L'adresse que la BAN ne comprend pas — story 7.2.

Le critère : *après trois tentatives infructueuses, l'agent bascule vers un
repli — point de repère, ou promesse de rappel — sans boucler indéfiniment*.

Deux faits mesurés sur la vraie BAN commandent tout ce fichier, et ils ne sont
pas ceux qu'on attend.

**La BAN ne dit presque jamais « je ne comprends pas ».** Elle ne refuse que ce
qui ne contient aucun mot exploitable — « azertyuiop », « euh je sais plus ».
Tout le reste revient sous forme d'adresse, avec des coordonnées et un libellé
lisible :

    « chez ma soeur »        → « Chemin de Chez la Soeur 74250 Bogève », 0,41
    « le tabac de la place » → « Place Bad Abbach 69260 Charbonnières », 0,32
    « la boulangerie au coin » → « Rue du Boulanger 36130 Coings », 0,52

L'adresse incompréhensible n'arrive donc pas comme un refus : elle arrive comme
une réponse confiante et fausse, marquée `douteuse`. C'est le client, à la
relecture, qui est le seul à pouvoir la rejeter.

**Un point de repère ne se cherche pas.** Mesuré, toujours en prise en charge :

    « metro bastille paris »            → « Rue de la Bastille 75004 Paris », 0,51
    « carrefour rue de rennes paris »   → « Rue de Paris 35000 Rennes », 0,66
    « la poste montparnasse paris »     → « Rue du Montparnasse 75014 Paris », 0,62

Le troisième a échangé la rue et la ville. Envoyer un point de repère à la BAN
dégrade la réponse au lieu de l'affiner — le repli du critère ne peut donc pas
être une requête de plus, seulement une question posée au client pour qu'il
nomme une rue.

Ce qui sort du doute, et rien d'autre : **un numéro, une voie, une commune**.
« rue de la paix paris » reste douteuse à 0,96 ; « 12 rue de la paix paris »
ne l'est plus.
"""

import json
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Repris de `test_api` plutôt que recopiés, comme `test_mcp_server` le fait
# déjà : le double de la BAN et le harnais décrivent le même environnement, et
# deux copies divergeraient au premier libellé ajouté d'un seul côté.
from test_api import (
    BASTILLE,
    GARE_DE_LYON,
    MAINTENANT,
    _ban_rendant,
    correspondance,
    ouvrir_api,
    simuler_services,
)
from test_mcp_server import ouvrir_mcp

from taxi import adresses, operations
from taxi.adresses import (
    Adresse,
    AdresseIntrouvableError,
    rechercher_adresse,
)
from taxi.config import Settings
from taxi.mcp_server import creer_serveur

BAN = "https://ban.test"
RECHERCHE = f"{BAN}/search/"


@pytest.fixture
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Le « maintenant » des opérations, figé la veille du créneau demandé.

    Non `autouse` : les tests d'`adresses.py` ci-dessus n'ont pas d'horloge du
    tout — ils ne posent aucune course. Seuls les deux qui traversent une façade
    demandent un créneau, et sans cette fixture ils se font refuser pour heure
    passée. Le refus se lirait alors comme un motif absent.
    """
    monkeypatch.setattr(operations, "maintenant", lambda: MAINTENANT)


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {"backend_token": "jeton-de-test", "ban_base_url": BAN}
    champs.update(surcharges)
    return Settings.charger(**champs)


def repondre(
    libelle: str, score: float, granularite: str, *, ville: str = "Paris"
) -> respx.Route:
    """La BAN telle qu'elle a réellement répondu, granularité comprise.

    Le `type` n'est pas décoratif : c'est lui qui sépare une commune rendue pour
    une voie inconnue d'une voie rendue sans numéro, et donc la question que
    l'agent posera.
    """
    return respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [2.37, 48.85]},
                        "properties": {
                            "label": libelle,
                            "score": score,
                            "postcode": "75012",
                            "city": ville,
                            "type": granularite,
                        },
                    }
                ],
            },
        )
    )


def sans_correspondance() -> respx.Route:
    return respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200, json={"type": "FeatureCollection", "features": []}
        )
    )


# --- Le motif du doute, sur les réponses réellement mesurées ------------------


@respx.mock
@pytest.mark.parametrize(
    ("dicte", "libelle", "score", "granularite", "motif"),
    [
        # La BAN a accroché des mots : le libellé n'a rien à voir avec ce qui a
        # été dicté. Demander un numéro dans cette voie-là n'a aucun sens.
        (
            "chez ma soeur",
            "Chemin de Chez la Soeur 74250 Bogève",
            0.41,
            "street",
            adresses.SANS_RAPPORT,
        ),
        (
            "le tabac de la place",
            "Place Bad Abbach 69260 Charbonnières-les-Bains",
            0.32,
            "street",
            adresses.SANS_RAPPORT,
        ),
        # Voie inconnue : la BAN rend le centre de la commune, avec un score
        # excellent. Il manque la rue, pas le numéro.
        #
        # La dictée est le nom de commune **seul**, et c'est mesuré : le premier
        # jet écrivait « chez moi a toulouse », qui rend en réalité « Chez Moi
        # 03170 Doyet » à 0,39 — donc `sans_rapport`, dans l'Allier. Le couple
        # décrivait une réponse que la BAN ne produit pas, exactement le montage
        # muet que ce fichier reproche au reste du dépôt.
        ("toulouse", "Toulouse", 0.96, "municipality", adresses.COMMUNE_SEULE),
        # La bonne voie, sans numéro : la seule des trois où « à quel numéro ? »
        # est la question juste.
        (
            "rue de la paix paris",
            "Rue de la Paix 75002 Paris",
            0.96,
            "street",
            adresses.VOIE_SANS_NUMERO,
        ),
    ],
)
async def test_le_motif_dit_quelle_question_poser(
    dicte: str, libelle: str, score: float, granularite: str, motif: str
) -> None:
    """Trois doutes, trois questions — et un seul booléen jusqu'ici.

    C'est ce que la story 7.2 ajoute : l'agent voyait `douteuse=True` dans les
    quatre cas et n'avait aucun moyen de choisir. Il retombait sur la seule
    question que le prompt nommait, le numéro, y compris sur une voie que la BAN
    venait d'inventer — trois tentatives dépensées sur une question qui ne
    pouvait pas aboutir.
    """
    repondre(libelle, score, granularite)

    adresse = await rechercher_adresse(dicte, prise_en_charge=True, settings=reglages())

    # Le motif seul : `douteuse` se dérive de `motif_du_doute`, l'asserter en
    # plus n'ajouterait qu'une ligne vraie par construction.
    assert adresse.motif_du_doute == motif


@respx.mock
async def test_une_adresse_sure_n_a_pas_de_motif() -> None:
    """Numéro, voie, commune : le seul montage qui sort du doute, mesuré."""
    repondre("12 Rue de la Paix 75002 Paris", 0.96, "housenumber")

    adresse = await rechercher_adresse(
        "12 rue de la paix paris", prise_en_charge=True, settings=reglages()
    )

    assert adresse.motif_du_doute is None


@respx.mock
async def test_le_hors_seuil_prime_sur_le_reste() -> None:
    """Deux causes à la fois, et c'est la plus grossière qui commande.

    « chez ma soeur » est **à la fois** sous le seuil et une voie sans numéro
    pour une prise en charge. Rendre `voie_sans_numero` ferait demander le numéro
    d'un chemin de Haute-Savoie que le client n'a jamais nommé : la conversation
    repartirait sur une piste que rien ne peut ramener à Paris.
    """
    repondre("Chemin de Chez la Soeur 74250 Bogève", 0.41, "street", ville="Bogève")

    adresse = await rechercher_adresse(
        "chez ma soeur", prise_en_charge=True, settings=reglages()
    )

    assert adresse.motif_du_doute == adresses.SANS_RAPPORT


@respx.mock
async def test_une_demande_sans_le_moindre_mot_est_refusee() -> None:
    """Le seul cas où la BAN dit non, et il est rare.

    Il compte quand même comme une tentative : sans cela, un client qui bafouille
    trois fois n'atteindrait jamais le repli, et c'est précisément la boucle que
    la story borne.
    """
    sans_correspondance()

    with pytest.raises(AdresseIntrouvableError):
        await rechercher_adresse("azertyuiop", settings=reglages())


# --- Le motif arrive-t-il jusqu'à l'agent ? -----------------------------------
#
# **Le domaine peut le calculer parfaitement et la façade le perdre en route.**
# Mesuré : remplacer `motif_du_doute=adresse.motif_du_doute` par `None` dans
# `api.py` laissait les huit cent huit tests au vert. L'agent aurait alors reçu
# `null` sur les trois doutes, serait retombé sur l'unique question qu'il
# connaisse, et l'échelle du prompt n'aurait plus rien borné — sans qu'une seule
# ligne le dise. C'est le même défaut silencieux que la story 7.1 a trouvé sur
# ses six câblages, et il se referme de la même façon.


@respx.mock
@pytest.mark.parametrize("facade", ["rest", "mcp"])
async def test_les_deux_facades_rendent_le_motif(
    sessions_independantes: async_sessionmaker[AsyncSession],
    facade: str,
    horloge_figee: None,
) -> None:
    """L'agent appelle MCP ; la recette et les essais passent par REST.

    **Les deux passent par la même fabrique**, `AdresseNormalisee.depuis` : un
    champ qu'on cesserait d'y recopier disparaîtrait des deux côtés, et la
    branche REST seule suffirait à le voir. Ce n'est donc pas une duplication de
    construction que ce paramétrage couvre — il n'y en a pas.

    Ce qu'il couvre est la **sortie** : REST sérialise par pydantic, MCP par le
    schéma que le SDK publie et par lequel il filtre le contenu structuré. Un
    champ présent dans le modèle mais absent de ce schéma n'atteindrait jamais
    l'agent, et c'est lui, l'agent, qui lit ce résultat en production.
    """
    # Une voie sans numéro pour une prise en charge : le motif le plus discret
    # des trois, puisque le score reste excellent. C'est aussi celui qu'un champ
    # figé à `null` masquerait le mieux.
    simuler_services(
        reponse_ban=_ban_rendant(
            correspondance(
                label="Rue de la Paix 75002 Paris",
                longitude=2.3312,
                latitude=48.8687,
                granularite="street",
            )
        )
    )
    demande = {
        "depart": BASTILLE,
        "destination": GARE_DE_LYON,
        "heure_souhaitee": "2026-06-03T16:00:00",
    }

    if facade == "rest":
        async with ouvrir_api(sessions_independantes) as appelant:
            reponse = await appelant.post("/disponibilites", json=demande)
        assert reponse.status_code == 200, reponse.text
        depart = reponse.json()["depart"]
    else:
        async with ouvrir_mcp(sessions_independantes) as session:
            resultat = await session.call_tool("chercher_disponibilites", demande)
        rendu = resultat.structured_content or {}
        depart = rendu.get("result", rendu)["depart"]

    assert depart["douteuse"] is True
    assert depart["motif_du_doute"] == adresses.VOIE_SANS_NUMERO, (
        f"{facade} : le motif n'atteint pas l'agent, qui ne saura pas "
        "quelle question poser"
    )


async def test_le_catalogue_mcp_publie_les_quatre_motifs(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """L'agent lit les valeurs possibles, il ne les devine pas.

    Le prompt branche quatre questions sur quatre chaînes exactes — la
    quatrième, `voie_incertaine`, est arrivée avec la story 7.6. Déclaré `str`,
    le champ rendait un schéma sans domaine : l'agent devait connaître les
    valeurs d'avance, et une faute de frappe dans une constante — un tiret au
    lieu d'un tiret bas — passait `mypy`, `pydantic` et toute la suite sans que
    rien ne bronche. Le `Literal` les publie ; ce test dit qu'elles arrivent.
    """
    # Une vraie fabrique : sans elle, `creer_serveur` retombe sur le moteur du
    # processus, donc sur la configuration de l'environnement, que la fixture
    # d'isolation vide. L'échec parlerait alors de `BACKEND_TOKEN`.
    serveur = creer_serveur(
        settings=reglages(),
        fabrique=sessions_independantes,
        client_http=lambda: httpx.AsyncClient(),
    )
    outil = next(
        o for o in await serveur.list_tools() if o.name == "chercher_disponibilites"
    )

    publie = json.dumps(outil.output_schema, ensure_ascii=False)

    for motif in (
        adresses.SANS_RAPPORT,
        adresses.COMMUNE_SEULE,
        adresses.VOIE_INCERTAINE,
        adresses.VOIE_SANS_NUMERO,
    ):
        assert f'"{motif}"' in publie, (
            f"« {motif} » n'est pas dans le schéma que l'agent découvre"
        )


def test_un_doute_sans_motif_ne_peut_pas_etre_construit() -> None:
    """Ce que l'invariant refusait, la forme du type ne le laisse plus écrire.

    Une quatrième cause ajoutée un jour à `douteuse` sans motif rendrait à
    l'agent un doute qu'il ne sait pas traiter. Il retomberait sur la question du
    numéro — celle qui ne peut pas aboutir — et la boucle se rouvrirait, au
    téléphone, sans qu'un test ait bronché.

    Le couple était refusé par un `__post_init__` levant une `ValueError`. Ce
    contrôle n'existe plus : `douteuse` se dérive du motif, il n'y a plus deux
    champs à faire concorder. Le gain n'est pas cosmétique — la `ValueError`
    n'était pas une `AdresseError`, elle traversait `_lire_reponse` et faisait
    rendre 500 à la façade, ce qui s'est produit sur deux seuils posés dans le
    désordre.

    **Ce test tient la porte plutôt que de disparaître avec l'invariant** :
    réintroduire `douteuse` en champ le fait tomber sur la première ligne, et
    les deux dernières disent ce que le type garantit désormais à sa place.
    """
    commun: dict[str, Any] = {
        "libelle": "Rue de la Paix 75002 Paris",
        "latitude": 48.85,
        "longitude": 2.37,
        "score": 0.96,
        "code_postal": "75002",
        "ville": "Paris",
    }

    with pytest.raises(TypeError, match="douteuse"):
        Adresse(**commun, douteuse=True)

    assert Adresse(**commun).douteuse is False
    assert Adresse(**commun, motif_du_doute=adresses.SANS_RAPPORT).douteuse is True
