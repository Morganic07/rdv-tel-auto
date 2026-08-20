"""Le backend lent ou indisponible — story 7.3.

Le critère : *l'agent tient la conversation, prévient le client et ne raccroche
pas brutalement ; il n'invente jamais une confirmation qu'il n'a pas obtenue*.

Trois clauses conversationnelles, portées par le nœud global de l'agent, et une
seule que le backend peut tenir lui-même : **ne pas faire attendre pour rien**.

Mesuré sur un service d'adresses ralenti à quatre secondes — juste sous le délai
de garde de cinq, donc sans qu'aucun refus ne se déclenche — contre un vrai
uvicorn, cache froid des deux côtés :

    résolution à la file    : /disponibilites en 16,06 s
    résolution en parallèle : /disponibilites en 12,06 s

Quatre secondes de silence en moins sur un appel qui aboutit. Les deux adresses
sont indépendantes : rien n'obligeait à attendre la première pour demander la
seconde, et personne ne l'avait remarqué parce que la BAN nominale répond en
quelques dizaines de millisecondes.

Ce fichier tient ce qui est tenable par un test : que les deux appels partent
**réellement** ensemble, et que la précédence du départ survive au parallélisme.
Le reste — la phrase d'attente, le refus de confirmer sans réponse — vit dans
`agent/prompts/global.md`, dont `agent/tests/test_prompts.py` garantit qu'il
atteint le graphe.
"""

import asyncio
from typing import Any

import httpx
import pytest
import respx

from taxi import adresses
from taxi.adresses import (
    AdresseIntrouvableError,
    DemandeAdresseInvalideError,
    ServiceAdressesIndisponibleError,
    resoudre_les_deux_bouts,
)
from taxi.config import Settings

BAN = "https://ban.test"
RECHERCHE = f"{BAN}/search/"

FAUBOURG = "12 rue du faubourg saint antoine paris"
REPUBLIQUE = "place de la republique paris"


def reglages() -> Settings:
    return Settings.charger(backend_token="jeton-de-test", ban_base_url=BAN)


def correspondance(libelle: str, *, granularite: str = "housenumber") -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [2.37, 48.85]},
                "properties": {
                    "label": libelle,
                    "score": 0.97,
                    "postcode": "75012",
                    "city": "Paris",
                    "type": granularite,
                },
            }
        ],
    }


def ban_qui_traine(delai: float) -> dict[str, Any]:
    """Une BAN qui met `delai` à répondre, et qui dit quand elle a été appelée.

    Les instants d'entrée et de sortie sont relevés parce que c'est la seule
    façon de distinguer « les deux appels sont partis ensemble » de « le second
    est parti dès que le premier a rendu la main ». Compter les requêtes ne le
    dirait pas : elles sont deux dans les deux cas.
    """
    journal: dict[str, Any] = {"entrees": [], "sorties": []}

    async def repondre(requete: httpx.Request) -> httpx.Response:
        journal["entrees"].append(asyncio.get_running_loop().time())
        await asyncio.sleep(delai)
        journal["sorties"].append(asyncio.get_running_loop().time())
        demande = requete.url.params["q"].lower()
        libelle = (
            "12 Rue du Faubourg Saint-Antoine 75012 Paris"
            if "faubourg" in demande
            else "Place de la République 75011 Paris"
        )
        return httpx.Response(200, json=correspondance(libelle))

    respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)
    return journal


@respx.mock
async def test_les_deux_adresses_partent_ensemble() -> None:
    """Le cœur de la story, et il ne se voit qu'au chronomètre.

    **Deux assertions sur le journal, et aucune sur une durée totale.** Elles se
    lisent ensemble : les deux appels *partent* ensemble, et ils se *recouvrent*.

    Le chevauchement seul ne suffit pas, et c'est le piège de ce test. Un `await`
    glissé entre les deux départs — une mesure, une ligne de journal, une lecture
    de cache — retarderait le second de quatre-vingt-dix millisecondes : il
    entrerait encore avant que le premier ne sorte, donc le chevauchement
    tiendrait, et le client attendrait pourtant presque le double. C'est l'écart
    entre les deux **entrées** qui l'attrape, et lui seul.

    Aucune borne sur la durée totale, après deux essais qui se sont annulés :
    serrée, elle rougit un jour sur une machine chargée alors que le parallélisme
    est en place ; desserrée, elle laisse passer le cas ci-dessus. Les instants,
    eux, sont relevés dans la même boucle d'événements et ne mesurent pas la
    précision d'un `sleep` : l'écart entre deux départs consécutifs est de
    l'ordre de la microseconde, et le quart du délai lui laisse quatre ordres de
    grandeur de marge.
    """
    delai = 0.1
    journal = ban_qui_traine(delai)

    depart, destination = await resoudre_les_deux_bouts(
        FAUBOURG, REPUBLIQUE, settings=reglages()
    )

    assert depart.libelle.startswith("12 Rue du Faubourg")
    assert destination.libelle.startswith("Place de la République")
    assert len(journal["entrees"]) == 2
    ecart = journal["entrees"][1] - journal["entrees"][0]
    assert ecart < delai / 4, (
        f"{ecart * 1000:.0f} ms entre les deux départs, sur un délai de "
        f"{delai * 1000:.0f} ms : le second appel attend quelque chose"
    )
    assert journal["entrees"][1] < journal["sorties"][0], (
        "le second appel n'est parti qu'une fois le premier revenu"
    )


@respx.mock
async def test_le_depart_est_pris_en_charge_et_pas_la_destination() -> None:
    """La règle que trois appelants recopiaient chacun de leur côté.

    Une voie sans numéro n'est douteuse qu'au bout où le taxi attend. La perdre
    en centralisant l'appel ferait poser une course au milieu d'une rue, sans
    qu'aucun test des trois façades ne s'en aperçoive — c'est précisément parce
    que la règle était en trois exemplaires qu'elle méritait d'être ramenée ici.
    """
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=correspondance("Rue de la Paix 75002 Paris", granularite="street")
        )
    )

    depart, destination = await resoudre_les_deux_bouts(
        FAUBOURG, REPUBLIQUE, settings=reglages()
    )

    assert depart.motif_du_doute == adresses.VOIE_SANS_NUMERO
    assert destination.douteuse is False


@respx.mock
async def test_le_depart_prime_quand_les_deux_echouent() -> None:
    """Sinon l'adresse nommée dépendrait de laquelle des deux revient d'abord.

    `AdresseIntrouvableError` cite la requête qu'elle n'a pas trouvée, et c'est
    le départ que le client doit corriger en premier — un taxi part de quelque
    part avant d'aller quelque part. La version séquentielle donnait cet ordre
    par construction ; le parallélisme le rendrait au hasard du réseau.

    La destination répond **plus vite**, exprès : sans la précédence, c'est elle
    que le message nommerait.
    """

    async def repondre(requete: httpx.Request) -> httpx.Response:
        if "faubourg" in requete.url.params["q"].lower():
            await asyncio.sleep(0.05)
        return httpx.Response(200, json={"type": "FeatureCollection", "features": []})

    respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)

    with pytest.raises(AdresseIntrouvableError) as echec:
        await resoudre_les_deux_bouts(FAUBOURG, REPUBLIQUE, settings=reglages())

    assert FAUBOURG in str(echec.value)
    assert REPUBLIQUE not in str(echec.value)


@respx.mock
async def test_un_depart_refuse_n_attend_pas_la_destination() -> None:
    """Le chemin d'erreur ne doit pas coûter ce que le chemin normal a gagné.

    Une adresse tronquée par la transcription — deux caractères — est refusée
    sans toucher au réseau. La destination, elle, part quand même : elle a été
    lancée en même temps. Si on l'attendait, le client encaisserait un délai de
    garde entier sur une demande dont on savait déjà qu'elle était perdue.

    Mesuré sur la première version, qui employait `asyncio.gather` : le refus
    arrivait après la seconde résolution, soit trois cents millisecondes ici et
    jusqu'à cinq secondes sur une BAN muette. La tâche restante est maintenant
    annulée, et le refus part aussitôt.
    """
    lente = 0.3
    journal = ban_qui_traine(lente)

    debut = asyncio.get_running_loop().time()
    with pytest.raises(DemandeAdresseInvalideError):
        await resoudre_les_deux_bouts("ab", REPUBLIQUE, settings=reglages())
    ecoule = asyncio.get_running_loop().time() - debut

    assert ecoule < lente / 2, (
        f"{ecoule:.3f} s pour un refus qui ne demande aucun réseau : la "
        "destination a été attendue pour rien"
    )
    # Elle est bien partie — c'est le prix du parallélisme, et il est assumé —
    # mais elle n'a pas été attendue : personne n'a lu sa réponse.
    assert len(journal["entrees"]) == 1
    assert journal["sorties"] == []


@respx.mock
async def test_un_seul_echec_remonte_tel_quel() -> None:
    """Le départ va bien, la destination tombe : c'est elle qu'on nomme.

    La précédence du départ ne doit pas devenir un silence sur la destination —
    ce serait rendre « service indisponible » sur une adresse parfaitement
    résolue, et le client corrigerait la mauvaise moitié de sa demande.
    """

    async def repondre(requete: httpx.Request) -> httpx.Response:
        if "faubourg" in requete.url.params["q"].lower():
            return httpx.Response(
                200,
                json=correspondance("12 Rue du Faubourg Saint-Antoine 75012 Paris"),
            )
        raise httpx.ConnectError("service d'adresses injoignable")

    respx.get(url__startswith=RECHERCHE).mock(side_effect=repondre)

    with pytest.raises(ServiceAdressesIndisponibleError):
        await resoudre_les_deux_bouts(FAUBOURG, REPUBLIQUE, settings=reglages())
