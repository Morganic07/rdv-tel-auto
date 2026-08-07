import logging
from datetime import timedelta
from typing import Any
from unittest import mock

import httpx
import pytest
import respx

from taxi.config import Settings
from taxi.trajets import (
    DELAI_REPONSE_S,
    DISTANCE_RATTACHEMENT_MAX_M,
    DUREE_MAX_S,
    CacheDurees,
    DemandeTrajetInvalideError,
    ItineraireIntrouvableError,
    Point,
    ServiceTrajetsIndisponibleError,
    TrajetError,
    duree_trajet,
)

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
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def itineraire(
    duree_s: float = 420.0, rattachements: tuple[float, float] = (36.0, 89.0)
) -> dict[str, Any]:
    """Réponse OSRM nominale. Les rattachements sont ceux mesurés sur le réel."""
    return {
        "code": "Ok",
        "routes": [{"duration": duree_s, "distance": 2310.4, "legs": []}],
        "waypoints": [{"distance": metres} for metres in rattachements],
    }


@respx.mock
async def test_deux_points_rendent_une_duree() -> None:
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(420.0))
    )

    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=420)
    assert duree.total_seconds() == 420.0


@respx.mock
async def test_les_coordonnees_partent_en_longitude_latitude() -> None:
    """OSRM attend « lon,lat » : inverser enverrait le taxi au large de la Somalie."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    chemin = route.calls.last.request.url.path
    assert chemin.endswith("/2.369200,48.853200;2.374300,48.844300")


@respx.mock
async def test_le_meme_couple_ne_declenche_qu_un_seul_appel() -> None:
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    premiere = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    seconde = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert route.call_count == 1
    assert premiere == seconde


@respx.mock
async def test_un_couple_different_declenche_bien_un_appel() -> None:
    """Le cache ne doit pas rendre la durée du couple précédent."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=[
            httpx.Response(200, json=itineraire(420.0)),
            httpx.Response(200, json=itineraire(900.0)),
        ]
    )

    proche = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    loin = await duree_trajet(BASTILLE, NATION, settings=reglages())

    assert route.call_count == 2
    assert proche == timedelta(seconds=420)
    assert loin == timedelta(seconds=900)


@respx.mock
async def test_le_retour_n_est_pas_l_aller() -> None:
    """Les sens uniques rendent le trajet inverse rarement identique."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=[
            httpx.Response(200, json=itineraire(420.0)),
            httpx.Response(200, json=itineraire(560.0)),
        ]
    )

    aller = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    retour = await duree_trajet(GARE_DE_LYON, BASTILLE, settings=reglages())

    assert route.call_count == 2
    assert aller != retour


@respx.mock
async def test_un_echec_n_est_jamais_mis_en_cache() -> None:
    """Un couple condamné par une panne passagère le resterait tout le processus."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=[
            httpx.Response(503, json={"code": "ServiceUnavailable"}),
            httpx.Response(200, json=itineraire(420.0)),
        ]
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert route.call_count == 2
    assert duree == timedelta(seconds=420)


@respx.mock
async def test_le_cache_evince_la_plus_ancienne_entree() -> None:
    """Sans borne, un service qui tourne des semaines grossit sans fin.

    Compter les entrées ne suffit pas : une éviction inversée laisserait le
    compte juste et le comportement faux. C'est le retour en réseau du couple
    évincé — et l'absence de retour des deux autres — qui désigne la victime.
    """
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )
    petit = CacheDurees(taille_max=2)

    for point in (GARE_DE_LYON, NATION, REPUBLIQUE):
        await duree_trajet(BASTILLE, point, settings=reglages(), cache=petit)
    assert len(petit) == 2
    assert route.call_count == 3

    # Les deux derniers sont encore là : rien ne doit repartir en réseau.
    await duree_trajet(BASTILLE, NATION, settings=reglages(), cache=petit)
    await duree_trajet(BASTILLE, REPUBLIQUE, settings=reglages(), cache=petit)
    assert route.call_count == 3

    # Le premier posé a sauté, et lui seul.
    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=petit)
    assert route.call_count == 4


@respx.mock
async def test_une_lecture_protege_une_entree_de_l_eviction() -> None:
    """Un couple souvent demandé ne doit pas sauter parce qu'il est ancien.

    Sans la promotion à la lecture, le cache dégénère en file : l'entrée la plus
    utilisée est évincée dès qu'elle est aussi la plus ancienne.
    """
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )
    petit = CacheDurees(taille_max=2)

    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=petit)
    await duree_trajet(BASTILLE, NATION, settings=reglages(), cache=petit)
    # Relire le plus ancien le remet en tête : c'est NATION qui devient la cible.
    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=petit)
    await duree_trajet(BASTILLE, REPUBLIQUE, settings=reglages(), cache=petit)
    assert route.call_count == 3

    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=petit)
    assert route.call_count == 3

    await duree_trajet(BASTILLE, NATION, settings=reglages(), cache=petit)
    assert route.call_count == 4


@respx.mock
async def test_un_cache_fourni_est_bien_celui_qui_sert() -> None:
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )
    mien = CacheDurees()

    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=mien)
    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages(), cache=mien)

    assert len(mien) == 1
    assert route.call_count == 1


@pytest.mark.parametrize("code", ["NoRoute", "NoSegment"])
@respx.mock
async def test_une_absence_de_route_n_est_pas_une_panne(code: str) -> None:
    """400 avec un motif : OSRM va bien, ce sont les points qui ne se relient pas.

    L'annoncer comme une panne ferait dire à l'agent que le service est en
    carence, quand il doit dire au client qu'il n'y a pas de route.
    """
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(400, json={"code": code, "message": "no route"})
    )

    with pytest.raises(ItineraireIntrouvableError, match="route entre ces deux"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_absence_de_route_annoncee_en_200_est_vue_aussi() -> None:
    """Le statut ne suffit pas : c'est le code du corps qui porte le motif."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json={"code": "NoRoute", "routes": []})
    )

    with pytest.raises(ItineraireIntrouvableError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_demande_refusee_par_osrm_reste_une_panne() -> None:
    """InvalidQuery n'est pas « pas de route » : c'est nous qui appelons mal."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(400, json={"code": "InvalidQuery"})
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_erreur_serveur_ne_rend_pas_de_duree_approximative() -> None:
    """Le corps est un itinéraire parfaitement lisible : seul le statut trahit."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(500, json=itineraire())
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_panne_reseau_est_annoncee_et_non_tue() -> None:
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=httpx.ConnectError("injoignable")
    )

    with pytest.raises(ServiceTrajetsIndisponibleError, match="ne répond pas"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_un_delai_depasse_est_annonce() -> None:
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=httpx.TimeoutException("trop long")
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_reponse_illisible_est_refusee() -> None:
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200,
            content=b"<html>maintenance</html>",
            headers={"content-type": "text/html"},
        )
    )

    with pytest.raises(ServiceTrajetsIndisponibleError, match="incompréhensible"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@pytest.mark.parametrize(
    "charge",
    [
        {"code": "Ok", "routes": []},
        {"code": "Ok"},
        {"code": "Ok", "routes": [{}]},
        {"code": "Ok", "routes": [{"duration": None}]},
        {"code": "Ok", "routes": [{"duration": "sept minutes"}]},
        {"code": "Ok", "routes": "deux"},
        [1, 2, 3],
    ],
)
@respx.mock
async def test_une_duree_inexploitable_est_refusee(charge: Any) -> None:
    """Mieux vaut refuser que poser une course sur une durée devinée."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=charge)
    )

    with pytest.raises(ServiceTrajetsIndisponibleError, match="incompréhensible"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@pytest.mark.parametrize("litteral", ["-60.0", "NaN", "Infinity", "1e18", "86401"])
@respx.mock
async def test_une_duree_hors_de_sens_est_refusee(litteral: str) -> None:
    """Cinq valeurs aberrantes, trois comportements distincts sans la garde.

    Mesuré : `-60.0` et `86401` traversent `timedelta` **sans rien lever** — ce
    sont elles qui iraient poser une course à une heure absurde. `NaN` lève une
    `ValueError`, `Infinity` et `1e18` une `OverflowError` : deux erreurs nues,
    hors de la famille `TrajetError` que l'agent vocal sait rattraper. La garde
    unique les couvre toutes les cinq.

    Le corps est écrit à la main : `json.dumps` refuse NaN et Infinity, mais
    `json.loads` les accepte sans broncher — c'est bien par là qu'ils entrent.
    """
    corps = f'{{"code": "Ok", "routes": [{{"duration": {litteral}}}]}}'
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200,
            content=corps.encode(),
            headers={"content-type": "application/json"},
        )
    )

    with pytest.raises(ServiceTrajetsIndisponibleError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_duree_demesuree_reste_rattrapable_par_l_agent() -> None:
    """`timedelta` déborde en OverflowError, qui n'est pas une ValueError.

    Sans borne haute, elle traverserait `duree_trajet` sans être convertie et
    l'agent vocal, qui ne guette que TrajetError, lirait une trace technique au
    client au lieu d'annoncer que le service ne répond pas.
    """
    corps = '{"code": "Ok", "routes": [{"duration": 1e18}]}'
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200, content=corps.encode(), headers={"content-type": "application/json"}
        )
    )

    with pytest.raises(TrajetError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_la_borne_haute_reste_acceptee() -> None:
    """La garde ne doit pas refuser une durée longue mais plausible."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(float(DUREE_MAX_S)))
    )

    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=DUREE_MAX_S)


@pytest.mark.parametrize(
    ("rattachements", "attendu"),
    [
        ((5_534_803.0, 89.0), "du départ"),
        ((36.0, 5_534_803.0), "de la destination"),
    ],
)
@respx.mock
async def test_un_point_hors_de_toute_route_est_refuse(
    rattachements: tuple[float, float], attendu: str
) -> None:
    """OSRM rattache n'importe quel point et répond « Ok » : mesuré sur le réel.

    Paris → New York rend 18 h 38 de route, sous la borne des 24 h, avec un
    rattachement de 5 535 km. La durée seule ne trahit rien — c'est le
    rattachement qui dit que l'adresse n'existe pas là où on la croit.
    """
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200, json=itineraire(67088.1, rattachements=rattachements)
        )
    )

    with pytest.raises(ItineraireIntrouvableError) as leve:
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert str(leve.value) == f"Aucune route ne dessert l'adresse {attendu}."


@respx.mock
async def test_un_rattachement_a_la_limite_reste_accepte() -> None:
    """Un lieu-dit desservi par une voie mal cartographiée doit passer."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200,
            json=itineraire(
                rattachements=(DISTANCE_RATTACHEMENT_MAX_M, DISTANCE_RATTACHEMENT_MAX_M)
            ),
        )
    )

    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=420)


@respx.mock
async def test_un_point_hors_route_n_est_pas_mis_en_cache() -> None:
    """Le refus tombe avant l'écriture : le couple ne doit pas rester condamné."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        side_effect=[
            httpx.Response(200, json=itineraire(rattachements=(36.0, 900_000.0))),
            httpx.Response(200, json=itineraire(420.0)),
        ]
    )

    with pytest.raises(ItineraireIntrouvableError):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert route.call_count == 2
    assert duree == timedelta(seconds=420)


@respx.mock
async def test_une_reponse_sans_waypoints_ne_bloque_pas_la_course(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La clé absente est le seul cas où le contrôle est sauté.

    `waypoints` est standard, mais une instance peut le retirer : refuser toute
    course sur cette base serait pire que le mal. C'est le seul contrôle du
    module qu'on renonce à faire, et il ne l'est pas en silence.
    """
    charge = itineraire()
    del charge["waypoints"]
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=charge)
    )

    with caplog.at_level(logging.WARNING):
        duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=420)
    assert "sans waypoints" in caplog.text


@pytest.mark.parametrize(
    "waypoints",
    [
        None,
        [],
        [{"distance": 36.0}],  # tronqué : c'est ce cas qui laissait passer New York
        [{"distance": 36.0}, {"distance": 89.0}, {"distance": 12.0}],
        [{"distance": "loin"}, {"distance": 89.0}],
        [42, {"distance": 89.0}],
        [{"distance": True}, {"distance": 89.0}],
        "deux",
    ],
)
@respx.mock
async def test_des_waypoints_presents_mais_inexploitables_sont_refuses(
    waypoints: Any,
) -> None:
    """Présent et malformé est une réponse corrompue, pas une variante d'instance.

    Laisser le repli couvrir ce cas désarmait le garde au moment précis où il
    sert : vérifié, une liste tronquée à un seul élément laissait passer New York
    et ses 5 535 km de rattachement, avec 18 h 38 de route sous la borne des 24 h.
    """
    charge = itineraire(67088.1)
    charge["waypoints"] = waypoints
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=charge)
    )

    with pytest.raises(ServiceTrajetsIndisponibleError, match="incompréhensible"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_une_duree_booleenne_est_refusee() -> None:
    """`float(True)` vaut 1.0 : une course d'une seconde au lieu d'un refus."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200, json={"code": "Ok", "routes": [{"duration": True}]}
        )
    )

    with pytest.raises(ServiceTrajetsIndisponibleError, match="incompréhensible"):
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())


@respx.mock
async def test_le_cache_ne_confond_pas_deux_instances_osrm() -> None:
    """Deux serveurs peuvent rendre des durées différentes pour le même couple.

    Sans l'URL de base dans la clé, la bascule vers l'instance dédiée servirait
    la durée déjà mise en cache par le serveur de démonstration.
    """
    demo = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(420.0))
    )
    dediee = respx.get(
        url__startswith="https://osrm-interne.local/route/v1/driving/"
    ).mock(return_value=httpx.Response(200, json=itineraire(900.0)))

    publique = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())
    interne = await duree_trajet(
        BASTILLE,
        GARE_DE_LYON,
        settings=reglages(osrm_base_url="https://osrm-interne.local"),
    )

    assert demo.call_count == 1
    assert dediee.call_count == 1
    assert publique == timedelta(seconds=420)
    assert interne == timedelta(seconds=900)


@pytest.mark.parametrize(
    ("latitude", "longitude", "phrase"),
    [
        (91.0, 2.0, "La latitude (91.0) n'est pas une coordonnée valable."),
        (48.0, 200.0, "La longitude (200.0) n'est pas une coordonnée valable."),
        (float("nan"), 2.0, "La latitude (nan) n'est pas une coordonnée valable."),
        (48.0, float("inf"), "La longitude (inf) n'est pas une coordonnée valable."),
        # `float(True)` vaut 1.0 : une coordonnée plausible au large du golfe de
        # Guinée, que les bornes seules ne peuvent pas rattraper.
        (True, 2.0, "La latitude (True) n'est pas une coordonnée valable."),
    ],
)
def test_une_coordonnee_aberrante_est_refusee_des_la_construction(
    latitude: float, longitude: float, phrase: str
) -> None:
    """L'invariant est porté par le type, pas par le formatage de l'URL.

    Il l'était auparavant dans `_coordonnees`, c'est-à-dire trop tard : un point
    lu depuis la base ne se révélait aberrant qu'au calcul d'un repositionnement,
    et le message désignait « le départ » — celui de la course d'un autre client.
    NaN passe un encadrement naïf, étant faux des deux côtés à la fois.
    """
    with pytest.raises(DemandeTrajetInvalideError) as leve:
        Point(latitude=latitude, longitude=longitude)

    assert str(leve.value) == phrase


@respx.mock
async def test_un_point_valable_n_est_plus_revalide_a_l_appel() -> None:
    """`_coordonnees` ne fait plus que formater : le type garantit les bornes.

    Ce test tient l'autre moitié de l'invariant — une position construite passe
    sans être réexaminée, et rien n'est refusé à tort.
    """
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    await duree_trajet(
        Point(latitude=-89.999999, longitude=179.999999),
        GARE_DE_LYON,
        settings=reglages(),
    )

    assert route.call_count == 1


@respx.mock
async def test_le_delai_de_reponse_est_impose_a_chaque_appel() -> None:
    """Sans délai explicite, un service qui pend retiendrait la conversation."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    async with httpx.AsyncClient() as client:
        with mock.patch.object(client, "get", wraps=client.get) as espion:
            await duree_trajet(
                BASTILLE, GARE_DE_LYON, settings=reglages(), client=client
            )

    assert espion.call_args.kwargs["timeout"] == DELAI_REPONSE_S


@respx.mock
async def test_un_client_fourni_est_bien_celui_qui_appelle() -> None:
    """Compter les requêtes ne prouverait rien : elles partiraient de même."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    async with httpx.AsyncClient() as client:
        with mock.patch.object(client, "get", wraps=client.get) as espion:
            await duree_trajet(
                BASTILLE, GARE_DE_LYON, settings=reglages(), client=client
            )

    assert espion.call_count == 1


@respx.mock
async def test_la_geometrie_n_est_pas_demandee() -> None:
    """Plusieurs kilo-octets par appel pour une donnée qui ne sert pas ici."""
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire())
    )

    await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    params = route.calls.last.request.url.params
    assert params["overview"] == "false"
    assert params["steps"] == "false"


@respx.mock
async def test_l_url_de_base_vient_de_la_configuration() -> None:
    """Une instance OSRM dédiée doit remplacer le serveur de démonstration."""
    respx.get(url__startswith="https://osrm-interne.local/route/v1/driving/").mock(
        return_value=httpx.Response(200, json=itineraire(300.0))
    )

    duree = await duree_trajet(
        BASTILLE,
        GARE_DE_LYON,
        settings=reglages(osrm_base_url="https://osrm-interne.local/"),
    )

    assert duree == timedelta(seconds=300)


@respx.mock
async def test_deux_points_au_meme_endroit_rendent_une_duree_nulle() -> None:
    """Zéro est une durée juste, et ce module ne sait pas ce qu'on en fera.

    Ses appelants sont des jambes de repositionnement, où zéro est le cas
    nominal de l'aller-retour. Refuser ici a été essayé : le client qui
    rappelait pour son retour s'entendait refuser sa course.
    """
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(0.0))
    )

    assert await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages()) == timedelta(
        0
    )


@respx.mock
async def test_une_duree_d_une_seconde_reste_acceptee() -> None:
    """La borne est stricte : c'est zéro qui est refusé, pas le très court."""
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(1.0))
    )

    assert await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages()) == timedelta(
        seconds=1
    )


@respx.mock
async def test_un_waypoint_sans_champ_distance_ne_bloque_pas_la_course(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Même repli que la clé absente : c'est une instance, pas une corruption.

    Une instance qui rend `waypoints` avec `hint`, `name` et `location` mais sans
    `distance` est parfaitement cohérente. Refuser sur cette base rendrait toute
    course impossible chez elle — « pire que le mal », ce que le repli évite.
    """
    charge = itineraire()
    charge["waypoints"] = [
        {"name": "Rue de Lyon", "location": [2.37, 48.85]},
        {"name": "Bastille", "location": [2.36, 48.85]},
    ]
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=charge)
    )

    with caplog.at_level(logging.WARNING):
        duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=420)
    assert "sans distance" in caplog.text
