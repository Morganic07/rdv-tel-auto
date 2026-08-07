"""Durées de trajet par OSRM, avec cache.

Sans durée réelle, la marge entre deux courses est un chiffre arbitraire : c'est
cette durée qui donne son sens à la règle de conflit. Elle est donc rendue en
`timedelta` et non en secondes nues — `planning.py` l'ajoutera à des instants, et
une durée typée ne peut pas se confondre avec des minutes. La conversion vers
l'entier de secondes de `Course.duree_trajet_s` se fait à la frontière de la
persistance, comme la conversion de fuseau se fait à la frontière de l'affichage.

Le cache tient parce que les durées d'OSRM ne dépendent pas de l'heure : le
serveur calcule sur un graphe routier statique, sans trafic temps réel. Deux
appels sur le même couple de points rendent la même durée, autant ne la demander
qu'une fois — le client patiente au téléphone pendant ce temps-là.
"""

import logging
import math
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx

from taxi.config import Settings, get_settings

_journal = logging.getLogger(__name__)

# Le client patiente au téléphone pendant cet appel : mieux vaut annoncer un
# échec que laisser un silence s'installer.
DELAI_REPONSE_S = 5.0

# Trois chauffeurs sur un horizon d'une semaine : quelques centaines de couples
# de points suffisent à couvrir une journée. La borne existe pour qu'un service
# qui tourne des semaines ne grossisse pas indéfiniment.
CACHE_MAX_ENTREES = 512

# Six décimales valent une dizaine de centimètres — la précision de la BAN. Ce
# format sert à la fois l'URL et la clé de cache : deux demandes qui produisent
# la même requête partagent forcément la même entrée.
DECIMALES_COORDONNEE = 6

# Aucune course de la compagnie ne dure un jour — Paris-Nice tient en dix heures.
# Au-delà, la réponse est aberrante. La borne protège aussi `timedelta`, qui
# déborde en OverflowError : une ArithmeticError, donc ni une ValueError ni une
# TrajetError, qui s'échapperait de la famille que l'agent vocal rattrape.
DUREE_MAX_S = 24 * 3600

# OSRM ne refuse jamais un point : il le rattache au nœud routier le plus proche
# et répond « Ok », si loin soit-il. Mesuré sur le service public : deux adresses
# parisiennes valables se rattachent à 36 et 89 mètres, un point en plein
# Atlantique à 1 674 km, New York à 5 535 km — et ce dernier rend 18 h 38 de
# route, sous la borne des 24 h, donc accepté sans un mot. C'est le rattachement
# qui trahit l'adresse aberrante, pas la durée. Deux kilomètres laissent passer
# un lieu-dit desservi par une voie mal cartographiée et refusent tout le reste.
DISTANCE_RATTACHEMENT_MAX_M = 2000.0

# Ces phrases sont lues à voix haute au client.
MESSAGE_SANS_ITINERAIRE = "Je ne trouve pas de route entre ces deux adresses."
MESSAGE_INDISPONIBLE = "Le service de calcul d'itinéraire ne répond pas."
MESSAGE_REPONSE_ILLISIBLE = (
    "Le service de calcul d'itinéraire a répondu quelque chose d'incompréhensible."
)

# OSRM répond par un code, pas par un statut HTTP seul. Ceux-ci disent qu'aucune
# route n'existe entre les points — le service, lui, va bien.
CODES_SANS_ITINERAIRE = frozenset({"NoRoute", "NoSegment", "NoTrips"})

# Les deux points, dans l'ordre où OSRM les rend, avec leur article : ces libellés
# entrent tels quels dans des phrases lues à voix haute.
ROLES = ("du départ", "de la destination")


class TrajetError(RuntimeError):
    """Échec d'un calcul de durée de trajet."""


class DemandeTrajetInvalideError(TrajetError):
    """Les points fournis ne sont pas des coordonnées exploitables."""


class ItineraireIntrouvableError(TrajetError):
    """OSRM ne relie pas ces deux points par la route."""


class ServiceTrajetsIndisponibleError(TrajetError):
    """OSRM n'a pas répondu, ou a répondu quelque chose d'inexploitable."""


@dataclass(frozen=True, slots=True)
class Point:
    """Position géographique, dans l'ordre courant : latitude puis longitude."""

    latitude: float
    longitude: float


class CacheDurees:
    """Cache borné des durées déjà calculées, la plus ancienne évincée d'abord.

    La déduplication vaut pour les appels séquentiels : deux coroutines lancées
    ensemble sur le même couple manquent le cache toutes les deux et partent
    chacune interroger OSRM. Sans effet sur le résultat, elles rendent la même
    durée. Le jour où une opération calculera plusieurs segments en parallèle,
    il faudra retenir les appels en vol — un dictionnaire de futures, pas un
    verrou global qui sérialiserait des couples sans rapport entre eux.
    """

    def __init__(self, taille_max: int = CACHE_MAX_ENTREES) -> None:
        self._entrees: OrderedDict[str, timedelta] = OrderedDict()
        self._taille_max = taille_max

    def lire(self, cle: str) -> timedelta | None:
        duree = self._entrees.get(cle)
        if duree is None:
            return None
        self._entrees.move_to_end(cle)
        return duree

    def ecrire(self, cle: str, duree: timedelta) -> None:
        self._entrees[cle] = duree
        self._entrees.move_to_end(cle)
        while len(self._entrees) > self._taille_max:
            self._entrees.popitem(last=False)

    def vider(self) -> None:
        self._entrees.clear()

    def __len__(self) -> int:
        return len(self._entrees)


_cache_module = CacheDurees()


def vider_cache() -> None:
    """Vide le cache partagé du module.

    Un cache de processus survit d'un test à l'autre : sans purge, un test
    hériterait d'une durée posée par un autre et passerait sans appeler OSRM.
    """
    _cache_module.vider()


async def duree_trajet(
    depart: Point,
    destination: Point,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    cache: CacheDurees | None = None,
) -> timedelta:
    """Rend le temps de route entre deux points, mesuré par OSRM.

    Lève `DemandeTrajetInvalideError` si un point n'est pas une coordonnée
    terrestre, `ItineraireIntrouvableError` si aucune route ne relie les deux,
    et `ServiceTrajetsIndisponibleError` si OSRM ne répond pas ou répond de
    travers. Aucune de ces situations ne rend de durée approximative : une durée
    inventée décalerait tout le planning sans que personne le voie.
    """
    reglages = settings or get_settings()
    memoire = _cache_module if cache is None else cache

    base = reglages.osrm_base_url.rstrip("/")
    segment = f"{_coordonnees(depart, ROLES[0])};{_coordonnees(destination, ROLES[1])}"
    # L'URL de base fait partie de la clé : deux instances OSRM peuvent rendre
    # des durées différentes pour le même couple de points, et un cache qui les
    # confondrait servirait la réponse du serveur de démonstration à la place de
    # celle de l'instance dédiée.
    cle = f"{base} {segment}"
    connue = memoire.lire(cle)
    if connue is not None:
        return connue

    url = f"{base}/route/v1/driving/{segment}"
    # La géométrie de l'itinéraire ne sert à rien ici : seule la durée compte, et
    # la demander alourdirait la réponse de plusieurs kilo-octets par appel.
    parametres = {"overview": "false", "alternatives": "false", "steps": "false"}

    if client is None:
        async with httpx.AsyncClient() as propre:
            charge = await _interroger(propre, url, parametres)
    else:
        charge = await _interroger(client, url, parametres)

    duree = _lire_duree(charge, ROLES)
    # Écrit après succès seulement : mettre un échec en cache condamnerait le
    # couple de points pour toute la durée de vie du processus.
    memoire.ecrire(cle, duree)
    return duree


def _coordonnees(point: Point, role: str) -> str:
    """Rend « longitude,latitude » — l'ordre attendu par OSRM, l'inverse du nôtre.

    `role` porte son article — « du départ », « de la destination » : le message
    est lu à voix haute, et « du destination » s'entend.
    """
    for nom, valeur, borne in (
        ("latitude", point.latitude, 90.0),
        ("longitude", point.longitude, 180.0),
    ):
        # isfinite avant la comparaison : NaN est faux des deux côtés d'un
        # encadrement et passerait un simple test de bornes sans être vu.
        if not math.isfinite(valeur) or abs(valeur) > borne:
            raise DemandeTrajetInvalideError(
                f"La {nom} {role} ({valeur}) n'est pas une coordonnée valable."
            )
    return (
        f"{point.longitude:.{DECIMALES_COORDONNEE}f}"
        f",{point.latitude:.{DECIMALES_COORDONNEE}f}"
    )


async def _interroger(
    client: httpx.AsyncClient, url: str, parametres: dict[str, str]
) -> Any:
    """Appelle OSRM et rend la charge JSON, ou lève une erreur explicite."""
    try:
        reponse = await client.get(url, params=parametres, timeout=DELAI_REPONSE_S)
        reponse.raise_for_status()
        return reponse.json()
    except httpx.HTTPStatusError as erreur:
        # OSRM annonce l'absence de route par un 400 dont le corps porte le
        # motif. Le lire distingue « ces points ne sont pas reliés » — que
        # l'agent sait dire au client — d'une panne, qu'il traite autrement.
        code = _code_osrm(erreur.response)
        _journal.warning(
            "OSRM : réponse %s (code %s) pour %s",
            erreur.response.status_code,
            code or "illisible",
            url,
        )
        if code in CODES_SANS_ITINERAIRE:
            raise ItineraireIntrouvableError(MESSAGE_SANS_ITINERAIRE) from erreur
        raise ServiceTrajetsIndisponibleError(MESSAGE_INDISPONIBLE) from erreur
    except httpx.HTTPError as erreur:
        _journal.warning("OSRM : appel en échec (%s)", erreur)
        raise ServiceTrajetsIndisponibleError(MESSAGE_INDISPONIBLE) from erreur
    except ValueError as erreur:
        # json() lève JSONDecodeError, qui dérive de ValueError.
        _journal.warning("OSRM : réponse illisible (%s)", erreur)
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE) from erreur


def _code_osrm(reponse: httpx.Response) -> str | None:
    """Code d'erreur porté par le corps, ou None s'il est illisible.

    L'absence de code n'est pas avalée : l'appelant la journalise avant de
    décider, et un corps illisible sur une erreur de statut reste une panne.
    """
    try:
        charge = reponse.json()
    except ValueError:
        return None
    if not isinstance(charge, dict):
        return None
    code = charge.get("code")
    return code if isinstance(code, str) else None


def _verifier_rattachement(waypoints: Any, roles: tuple[str, str]) -> None:
    """Refuse un point rattaché trop loin de toute route.

    Le champ manquant n'est pas une panne : `waypoints` est standard, mais une
    instance peut le retirer, et refuser toute course sur cette base serait pire
    que le mal. On journalise et on laisse passer — c'est le seul endroit du
    module où un contrôle est sauté, il ne l'est pas en silence.
    """
    if not isinstance(waypoints, list) or len(waypoints) != len(roles):
        _journal.warning("OSRM : rattachement invérifiable (waypoints %r)", waypoints)
        return

    for point, role in zip(waypoints, roles, strict=True):
        distance = point.get("distance") if isinstance(point, dict) else None
        if isinstance(distance, bool) or not isinstance(distance, (int, float)):
            _journal.warning("OSRM : distance de rattachement %r pour %s", point, role)
            continue
        if not math.isfinite(distance) or distance > DISTANCE_RATTACHEMENT_MAX_M:
            _journal.warning(
                "OSRM : %s rattaché à %.0f m de la route la plus proche", role, distance
            )
            raise ItineraireIntrouvableError(
                f"Aucune route ne dessert l'adresse {role}."
            )


def _lire_duree(charge: Any, roles: tuple[str, str]) -> timedelta:
    """Extrait la durée du premier itinéraire d'une réponse OSRM."""
    if not isinstance(charge, dict):
        _journal.warning("OSRM : charge qui n'est pas un objet")
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    code = charge.get("code")
    if code != "Ok":
        _journal.warning("OSRM : code %r sur une réponse acceptée", code)
        if isinstance(code, str) and code in CODES_SANS_ITINERAIRE:
            raise ItineraireIntrouvableError(MESSAGE_SANS_ITINERAIRE)
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    _verifier_rattachement(charge.get("waypoints"), roles)

    routes = charge.get("routes")
    if not isinstance(routes, list) or not routes:
        _journal.warning("OSRM : réponse « Ok » sans itinéraire")
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    try:
        brut = routes[0]["duration"]
        # float(True) vaut 1.0 : sans ce test, « duration: true » passerait pour
        # une course d'une seconde au lieu d'être refusée.
        if isinstance(brut, bool):
            raise TypeError("durée booléenne")
        secondes = float(brut)
    except (KeyError, IndexError, TypeError, ValueError) as erreur:
        _journal.warning("OSRM : durée inexploitable (%s)", erreur)
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE) from erreur

    # Une durée négative, infinie ou démesurée traverserait tous les calculs de
    # planning sans lever quoi que ce soit, et poserait des courses à des heures
    # absurdes. La borne haute est autant une garde métier qu'une protection de
    # `timedelta`, qui lève une OverflowError bien avant la limite du flottant.
    #
    # L'encadrement écarte aussi NaN et les infinis, toute comparaison avec NaN
    # étant fausse. Le réécrire en deux tests séparés — « < 0 or > MAX » — le
    # laisserait passer : c'est l'encadrement qui fait le travail, pas la borne.
    if not 0 <= secondes <= DUREE_MAX_S:
        _journal.warning("OSRM : durée hors de tout sens (%r)", secondes)
        raise ServiceTrajetsIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    return timedelta(seconds=secondes)
