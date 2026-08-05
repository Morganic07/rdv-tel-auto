"""Adresses normalisées par la Base Adresse Nationale.

La BAN rend une adresse propre, ses coordonnées et un score de confiance. C'est
le score qui compte ici : il donne à l'agent vocal un critère objectif pour
décider s'il confirme l'adresse ou s'il fait préciser le code postal, là où une
transcription téléphonique approximative passerait sans bruit.

Les trois issues d'échec sont distinctes parce que l'agent n'en fait pas la même
chose : une demande inexploitable se fait répéter, une adresse inconnue se fait
corriger, une panne se dit au client et s'arrête là.
"""

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from taxi.config import Settings, get_settings

_journal = logging.getLogger(__name__)

# Le client patiente au téléphone pendant cet appel : mieux vaut annoncer un
# échec que laisser un silence s'installer.
DELAI_REPONSE_S = 5.0

# La BAN refuse par un 400 les requêtes hors de 3 à 200 caractères. Le minimum
# est verifié ici pour ne pas partir en réseau sur une transcription vide ou
# tronquée ; la borne haute, elle, reste au service, qui porte la règle exacte.
LONGUEUR_MINIMALE_REQUETE = 3

# Ces deux phrases sont lues à voix haute au client. Elles sont posées ici parce
# qu'elles servent chacune à deux endroits : laissées en double, elles finiraient
# par diverger et le client entendrait deux formulations pour un même incident.
MESSAGE_REPETER = "Je n'ai pas bien compris l'adresse, pouvez-vous la répéter ?"
MESSAGE_REPONSE_ILLISIBLE = (
    "Le service d'adresses a répondu quelque chose d'incompréhensible."
)


class AdresseError(RuntimeError):
    """Échec d'une recherche d'adresse."""


class DemandeAdresseInvalideError(AdresseError):
    """La demande elle-même est inexploitable : rien n'a pu être cherché."""


class AdresseIntrouvableError(AdresseError):
    """La BAN ne connaît aucune adresse correspondant à la demande."""


class ServiceAdressesIndisponibleError(AdresseError):
    """La BAN n'a pas répondu, ou a répondu quelque chose d'inexploitable."""


@dataclass(frozen=True, slots=True)
class Adresse:
    """Adresse normalisée par la BAN, prête à être relue au client."""

    libelle: str
    latitude: float
    longitude: float
    score: float
    code_postal: str
    ville: str
    douteuse: bool


async def rechercher_adresse(
    requete: str,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> Adresse:
    """Cherche une adresse française et rend la meilleure correspondance.

    Lève `DemandeAdresseInvalideError` si la demande n'est pas exploitable,
    `AdresseIntrouvableError` si la BAN ne propose rien, et
    `ServiceAdressesIndisponibleError` si elle ne répond pas ou répond de
    travers. Aucune de ces situations ne rend d'adresse approximative : une
    course posée sur une mauvaise adresse est pire qu'une course non posée.
    """
    reglages = settings or get_settings()
    texte = requete.strip()
    if len(texte) < LONGUEUR_MINIMALE_REQUETE:
        raise DemandeAdresseInvalideError(MESSAGE_REPETER)

    url = f"{reglages.ban_base_url.rstrip('/')}/search/"
    # autocomplete=0 : on soumet une adresse dictée en entier, pas une saisie en
    # cours de frappe ; l'autocomplétion favoriserait les préfixes.
    parametres = {"q": texte, "limit": 1, "autocomplete": 0}

    if client is None:
        async with httpx.AsyncClient() as propre:
            charge = await _interroger(propre, url, parametres)
    else:
        charge = await _interroger(client, url, parametres)

    return _lire_reponse(charge, texte, reglages.ban_score_minimum)


async def _interroger(
    client: httpx.AsyncClient, url: str, parametres: dict[str, Any]
) -> Any:
    """Appelle la BAN et rend la charge JSON, ou lève une erreur explicite."""
    try:
        reponse = await client.get(url, params=parametres, timeout=DELAI_REPONSE_S)
        reponse.raise_for_status()
        return reponse.json()
    except httpx.HTTPStatusError as erreur:
        code = erreur.response.status_code
        _journal.warning("BAN : réponse %s pour %s", code, url)
        # 400 est le refus d'une demande que la BAN a lue et jugée inexploitable
        # — requête trop courte, caractère de tête invalide. Le service va bien :
        # l'annoncer comme une panne priverait l'agent de son repli « faire
        # répéter ». Les autres statuts, 429 de quota compris, sont bien de
        # l'indisponibilité.
        if code == httpx.codes.BAD_REQUEST:
            raise DemandeAdresseInvalideError(MESSAGE_REPETER) from erreur
        raise ServiceAdressesIndisponibleError(
            "Le service d'adresses ne répond pas correctement."
        ) from erreur
    except httpx.HTTPError as erreur:
        _journal.warning("BAN : appel en échec (%s)", erreur)
        raise ServiceAdressesIndisponibleError(
            "Le service d'adresses ne répond pas."
        ) from erreur
    except ValueError as erreur:
        # json() lève JSONDecodeError, qui dérive de ValueError.
        _journal.warning("BAN : réponse illisible (%s)", erreur)
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE) from erreur


def _texte(proprietes: dict[str, Any], cle: str) -> str:
    """Champ texte d'une correspondance, absent ou nul rendu en chaîne vide.

    La BAN peut rendre la clé présente et nulle ; `str(None)` donnerait la
    chaîne « None », lue telle quelle au client puis stockée en base. Aux
    appelants de décider si le vide est acceptable pour le champ qu'ils lisent.
    """
    return str(proprietes.get(cle) or "")


def _lire_reponse(charge: Any, requete: str, seuil: float) -> Adresse:
    """Extrait la première correspondance d'une FeatureCollection GeoJSON."""
    features = charge.get("features") if isinstance(charge, dict) else None
    if not isinstance(features, list):
        _journal.warning("BAN : charge sans liste 'features'")
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)
    if not features:
        raise AdresseIntrouvableError(
            f"Je ne trouve pas d'adresse correspondant à « {requete} »."
        )

    try:
        proprietes = features[0]["properties"]
        coordonnees = features[0]["geometry"]["coordinates"]
        # GeoJSON ordonne [longitude, latitude], l'inverse de l'usage courant.
        longitude = float(coordonnees[0])
        latitude = float(coordonnees[1])
        libelle = _texte(proprietes, "label")
        score = float(proprietes["score"])
        code_postal = _texte(proprietes, "postcode")
        ville = _texte(proprietes, "city")
    # AttributeError couvre le cas où « properties » n'est pas un objet : _texte
    # y appelle .get, que ni une liste ni une chaîne ne portent. Sans elle,
    # l'erreur s'échappe hors de la famille AdresseError et l'agent vocal, qui
    # ne guette que celle-là, laisse remonter une trace technique au client.
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as erreur:
        _journal.warning("BAN : correspondance inexploitable (%s)", erreur)
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE) from erreur

    # Le libellé est ce que l'agent relira au client pour confirmation : sans lui
    # il n'y a rien à confirmer, et « None » dit à voix haute serait pire encore.
    if not libelle:
        _journal.warning("BAN : correspondance sans libellé exploitable")
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    # Strictement inférieur : le seuil est le score le plus bas encore accepté,
    # « en dessous de ce score » dit .env.example.
    douteuse = score < seuil
    if douteuse:
        _journal.info(
            "BAN : score %.2f sous le seuil %.2f pour %r", score, seuil, requete
        )
    return Adresse(
        libelle=libelle,
        latitude=latitude,
        longitude=longitude,
        score=score,
        code_postal=code_postal,
        ville=ville,
        douteuse=douteuse,
    )
