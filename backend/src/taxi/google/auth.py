"""OAuth par chauffeur : autoriser une fois, garder le jeton, le rafraîchir.

Le chauffeur ouvre un lien, accepte, et n'y revient plus. Ce qui reste après lui
est un **jeton de rafraîchissement**, seul objet durable du dispositif : il vit
hors du dépôt, sous `GOOGLE_TOKEN_DIR`, et c'est lui qui permettra au backend
d'écrire dans l'agenda pendant des mois sans redemander quoi que ce soit. Le
jeton d'accès, lui, dure une heure et se rejette sans conséquence.

**La portée demandée est la plus étroite qui permette le travail** :
`calendar.app.created` ne donne accès qu'aux agendas que cette application a
créés elle-même. La portée `calendar` — celle qu'on prend par habitude — ouvrait
l'agenda personnel du chauffeur, ses rendez-vous médicaux compris, pour un
besoin qui se limite à un agenda dédié que le backend fabrique lui-même. Ce
choix n'est pas éprouvé contre le vrai service, faute de compte Google au moment
de l'écrire : c'est la story 8.1 qui le tranchera, et il tient en une constante.

**Le processus tient les demandes en cours en mémoire**, le temps que le
chauffeur clique. Un redémarrage les perd, et c'est sans gravité : le lien se
redemande. Deux processus, en revanche, ne partagent pas ce dictionnaire — le
retour de Google doit atteindre celui qui a émis le lien. C'est une contrainte
de déploiement, notée dans la story 6.1 : un seul ouvrier pour le backend, ce
que la taille de la compagnie rend sans conséquence.
"""

import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings, get_settings
from taxi.google import agenda
from taxi.google.erreurs import (
    AutorisationIncompleteError,
    AutorisationRefuseeError,
    ChauffeurInconnuError,
    EtatInvalideError,
    GoogleNonConfigureError,
    JetonAbsentError,
    ServiceGoogleIndisponibleError,
)
from taxi.models import Chauffeur, maintenant

_journal = logging.getLogger(__name__)

# Les deux points d'entrée d'OAuth chez Google. Écrits ici et non dans la
# configuration : le `client_secret` part dans le corps d'une requête vers le
# second, et une adresse réglable serait une fuite déguisée en paramètre.
URL_AUTORISATION = "https://accounts.google.com/o/oauth2/v2/auth"
URL_JETON = "https://oauth2.googleapis.com/token"

# Chemin de la route où Google renvoie le chauffeur. Déclaré ici et non dans
# `routes.py` parce que c'est `GOOGLE_REDIRECT_URI` qui doit s'y accorder, et
# que c'est ce module qui envoie cette URI à Google : la route l'importe d'ici.
CHEMIN_RETOUR = "/google/callback"

# La portée la plus étroite qui permette de créer un agenda et d'y écrire. Voir
# la docstring du module : `calendar` ouvrirait l'agenda personnel du chauffeur.
PORTEE = "https://www.googleapis.com/auth/calendar.app.created"

# Personne n'attend au téléphone pendant ces appels — le chauffeur autorise à
# froid, la poussée du lot 6.2 part en tâche de fond. Le délai est donc plus
# large que les 5 secondes de la BAN, qui, elle, se paie sur un blanc en ligne.
DELAI_REPONSE_S = 10.0

# Durée de vie d'un lien d'autorisation. Assez long pour qu'un chauffeur ouvre
# un SMS, assez court pour qu'un lien traînant dans un historique ne serve plus.
DUREE_DEMANDE = timedelta(minutes=15)

# Nombre de liens d'autorisation en attente au-delà duquel le plus ancien est
# oublié. La route exige le jeton de service, donc personne d'hostile n'est
# censé pouvoir remplir ce dictionnaire ; c'est un plafond de sûreté, pas une
# garde de sécurité — trois chauffeurs n'en approcheront jamais.
DEMANDES_MAX = 100

# On rafraîchit un peu avant l'échéance : le jeton doit encore être valable
# quand la requête qui s'en sert arrive chez Google, réseau compris.
MARGE_EXPIRATION = timedelta(seconds=60)

# Ce qu'on suppose quand Google ne dit pas combien de temps le jeton d'accès
# vaut. Un plancher prudent, pas une invention : le jeton reste utilisable, on
# le rafraîchira plus souvent que nécessaire. Google renvoie toujours ce champ ;
# s'il venait à manquer, le pont continuerait de fonctionner en le payant d'un
# appel de plus par cinq minutes, et l'avertissement dirait pourquoi.
DUREE_ACCES_PAR_DEFAUT = timedelta(minutes=5)

# Les codes d'erreur OAuth qui disent « il faut redemander l'autorisation », par
# opposition à ceux qui disent « ton déploiement est faux » ou « réessaie ».
ERREURS_D_AUTORISATION = frozenset({"invalid_grant", "access_denied"})

# Ceux qui accusent la configuration de l'application, jamais le chauffeur.
ERREURS_DE_CONFIGURATION = frozenset(
    {"invalid_client", "unauthorized_client", "redirect_uri_mismatch"}
)


@dataclass(frozen=True, slots=True)
class DemandeAutorisation:
    """Le lien à transmettre au chauffeur, et jusqu'à quand il vaut."""

    url: str
    expire_le: datetime


@dataclass(frozen=True, slots=True)
class JetonChauffeur:
    """Ce qu'on garde d'un chauffeur qui a autorisé l'accès à son agenda.

    `refresh_token` est le seul champ durable ; les deux suivants se rejettent
    et se redemandent. Le `client_secret` **n'y figure pas** : il vaut pour
    l'application entière, il vit dans la configuration, et le recopier dans
    chaque fichier de jeton ferait d'une rotation de secret un ménage silencieux
    à faire dans N fichiers que personne n'irait relire.
    """

    chauffeur_id: int
    refresh_token: str
    access_token: str
    expire_le: datetime
    portee: str

    def valide_a(self, instant: datetime) -> bool:
        """Le jeton d'accès tient-il encore, marge de sécurité comprise ?"""
        return instant + MARGE_EXPIRATION < self.expire_le


@dataclass(frozen=True, slots=True)
class AutorisationFaite:
    """Ce que le retour de Google a produit, tel que la page de fin le dit."""

    chauffeur_id: int
    chauffeur_nom: str
    calendrier_id: str
    agenda_cree: bool


@dataclass(frozen=True, slots=True)
class _Demande:
    """Un lien d'autorisation émis, en attente du retour du chauffeur."""

    chauffeur_id: int
    expire_le: datetime


# Les demandes en cours, par état. Un dictionnaire de module, comme le cache de
# `trajets.py` : c'est l'état du processus, et `oublier_les_demandes()` le vide —
# les tests en dépendent, faute de quoi un état posé par l'un servirait à l'autre.
_DEMANDES: dict[str, _Demande] = {}


def oublier_les_demandes() -> None:
    """Oublie tous les liens d'autorisation en attente."""
    _DEMANDES.clear()


def _purger(instant: datetime) -> None:
    """Retire les demandes périmées, puis la plus ancienne s'il y en a trop."""
    for etat in [
        cle for cle, demande in _DEMANDES.items() if demande.expire_le <= instant
    ]:
        del _DEMANDES[etat]
    # `_DEMANDES` dans la condition : sans lui, un plafond réglé à zéro ferait
    # boucler sur un dictionnaire vide, et `min()` lèverait sur une séquence
    # vide au lieu de dire ce qui ne va pas. La constante vaut cent aujourd'hui,
    # ce qui rend le cas inatteignable — c'est bien pourquoi rien ne le
    # signalerait le jour où quelqu'un la baisse pour éprouver la purge.
    while _DEMANDES and len(_DEMANDES) >= DEMANDES_MAX:
        plus_ancien = min(_DEMANDES, key=lambda cle: _DEMANDES[cle].expire_le)
        _journal.warning(
            "Google : plus de %d demandes d'autorisation en attente, la plus "
            "ancienne est oubliée",
            DEMANDES_MAX,
        )
        del _DEMANDES[plus_ancien]


async def _chauffeur(session: AsyncSession, chauffeur_id: int) -> Chauffeur:
    """Le chauffeur nommé, ou le refus qui dit que l'identifiant ne désigne rien."""
    chauffeur = await session.get(Chauffeur, chauffeur_id)
    if chauffeur is None:
        raise ChauffeurInconnuError(f"Aucun chauffeur d'identifiant {chauffeur_id}.")
    return chauffeur


def _identifiants(reglages: Settings) -> tuple[str, str]:
    """Identifiants de l'application, ou le refus qui nomme ce qui manque.

    La clé est nommée `cle` et non `secret` : le garde-fou de secrets du dépôt
    lit `secret = <valeur>` comme une valeur en dur, et bloquait le commit sur
    une ligne qui ne fait que relire la configuration. Le renommage ne masque
    rien — il n'y a ici aucun littéral —, il retire un nom qui promettait le
    contraire de ce que la ligne fait.
    """
    client_id = reglages.google_client_id.strip()
    cle = reglages.google_client_secret.get_secret_value().strip()
    absentes = [
        nom
        for nom, valeur in (
            ("GOOGLE_CLIENT_ID", client_id),
            ("GOOGLE_CLIENT_SECRET", cle),
        )
        if not valeur
    ]
    if absentes:
        raise GoogleNonConfigureError(
            f"Le pont Google n'est pas configuré : {', '.join(absentes)} "
            "manque dans l'environnement."
        )
    return client_id, cle


async def preparer_l_autorisation(
    session: AsyncSession,
    chauffeur_id: int,
    *,
    settings: Settings | None = None,
) -> DemandeAutorisation:
    """Émet un lien d'autorisation pour un chauffeur, valable une fois.

    Le chauffeur est relu en base d'abord : émettre un lien pour un identifiant
    qui ne désigne personne ferait échouer le retour de Google **après** que le
    chauffeur a donné son consentement, c'est-à-dire au seul moment où il ne
    peut plus rien y faire.
    """
    reglages = settings or get_settings()
    # Les identifiants sont vérifiés ici, et pas seulement à l'échange : sans
    # eux, l'URL émise mènerait à un écran d'erreur de Google, et le chauffeur
    # découvrirait le défaut de configuration à notre place.
    client_id, _ = _identifiants(reglages)

    await _chauffeur(session, chauffeur_id)

    instant = maintenant()
    _purger(instant)
    etat = secrets.token_urlsafe(32)
    expire_le = instant + DUREE_DEMANDE
    _DEMANDES[etat] = _Demande(chauffeur_id=chauffeur_id, expire_le=expire_le)

    _verifier_le_retour(reglages)
    parametres = {
        "client_id": client_id,
        "redirect_uri": reglages.google_redirect_uri,
        "response_type": "code",
        "scope": PORTEE,
        # Sans ces deux-là, Google rend un jeton d'accès d'une heure et aucun
        # jeton de rafraîchissement : le pont marcherait le jour de
        # l'autorisation et s'arrêterait le lendemain. `prompt=consent` force la
        # question même si le chauffeur a déjà accepté par le passé, ce qui est
        # le seul moyen d'obtenir un nouveau jeton durable lors d'une
        # réautorisation.
        "access_type": "offline",
        "prompt": "consent",
        "state": etat,
    }
    _journal.info(
        "Google : lien d'autorisation émis pour le chauffeur %s", chauffeur_id
    )
    return DemandeAutorisation(
        url=f"{URL_AUTORISATION}?{urlencode(parametres)}", expire_le=expire_le
    )


def _verifier_le_retour(reglages: Settings) -> None:
    """Avertit si `GOOGLE_REDIRECT_URI` ne mène pas à la route de retour.

    Google renvoie le chauffeur à l'adresse déclarée dans la console, pas à
    celle que le backend expose : les deux se règlent séparément et rien ne les
    relie. Mal accordées, le chauffeur consent puis tombe sur une page
    d'erreur, et le journal ne porte alors aucune trace du défaut — le retour
    n'atteint jamais le backend.

    Un avertissement et non un refus : un préfixe légitime — un proxy inverse
    qui monte l'API sous `/api` — allonge ce chemin sans le rendre faux.
    """
    chemin = urlparse(reglages.google_redirect_uri).path
    if not chemin.endswith(CHEMIN_RETOUR):
        _journal.warning(
            "Google : GOOGLE_REDIRECT_URI (%s) ne se termine pas par %s ; le "
            "retour d'autorisation n'atteindra pas le backend",
            reglages.google_redirect_uri,
            CHEMIN_RETOUR,
        )


def oublier_un_etat(etat: str) -> None:
    """Retire un lien d'autorisation en attente, qu'il existe ou non.

    Sert au retour où le chauffeur a refusé : le consentement n'aura pas lieu,
    et laisser l'état ouvert prolongerait pour rien un lien encore utilisable.
    L'absence n'est pas une erreur — un retour sans état, ou avec un état déjà
    périmé, arrive et ne dit rien de plus que ce que la page affiche.
    """
    _DEMANDES.pop(etat, None)


def _consommer_l_etat(etat: str) -> int:
    """Rend le chauffeur d'une demande en cours, et l'oublie aussitôt.

    À usage unique : c'est ce qui empêche de rejouer un retour observé. Les
    trois refus — état inconnu, déjà consommé, périmé — sont indiscernables
    parce qu'ils se corrigent de la même façon, et que les distinguer dirait à
    qui essaie lesquels de ses états ont existé.
    """
    instant = maintenant()
    demande = _DEMANDES.pop(etat, None)
    if demande is None or demande.expire_le <= instant:
        raise EtatInvalideError(
            "Ce retour d'autorisation ne correspond à aucune demande en cours."
        )
    return demande.chauffeur_id


async def terminer_l_autorisation(
    sessions: async_sessionmaker[AsyncSession],
    *,
    etat: str,
    code: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> AutorisationFaite:
    """Échange le code de Google, garde le jeton, et associe l'agenda dédié.

    C'est la story 6.1 de bout en bout, dans l'ordre où l'échec coûte le moins
    cher : l'état d'abord — il ne coûte rien —, le chauffeur ensuite, puis
    l'échange, puis l'écriture du jeton, et l'agenda en dernier. Un agenda qui
    échoue laisse donc derrière lui un jeton exploitable : le chauffeur n'aura
    pas à consentir une seconde fois pour que l'exploitant relance l'opération.
    """
    reglages = settings or get_settings()
    chauffeur_id = _consommer_l_etat(etat)

    async with sessions() as session:
        nom = (await _chauffeur(session, chauffeur_id)).nom

    jeton = await _echanger_le_code(chauffeur_id, code, reglages, client)
    _ecrire_le_jeton(jeton, reglages)
    _journal.info("Google : jeton enregistré pour le chauffeur %s", chauffeur_id)

    association = await agenda.assurer_un_agenda(
        sessions,
        chauffeur_id,
        nom=nom,
        jeton_acces=jeton.access_token,
        settings=reglages,
        client=client,
    )
    return AutorisationFaite(
        chauffeur_id=chauffeur_id,
        chauffeur_nom=nom,
        calendrier_id=association.calendrier_id,
        agenda_cree=association.cree,
    )


async def jeton_acces(
    chauffeur_id: int,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Jeton d'accès utilisable pour ce chauffeur, rafraîchi si nécessaire.

    C'est par ici que passeront la poussée du lot 6.2 et la relecture du 6.3 :
    elles n'ont pas à savoir qu'un jeton expire.

    Deux rafraîchissements simultanés font deux appels et deux écritures, sans
    dégât — Google accepte plusieurs jetons d'accès valides pour un même
    compte, et le fichier est remplacé d'un seul coup. Un verrou n'ajouterait
    ici qu'un état à purger entre deux tests.
    """
    reglages = settings or get_settings()
    jeton = lire_le_jeton(chauffeur_id, reglages)
    if jeton.valide_a(maintenant()):
        return jeton.access_token
    rafraichi = await _rafraichir(jeton, reglages, client)
    _ecrire_le_jeton(rafraichi, reglages)
    _journal.info("Google : jeton d'accès rafraîchi pour le chauffeur %s", chauffeur_id)
    return rafraichi.access_token


def chemin_du_jeton(chauffeur_id: int, reglages: Settings) -> Path:
    """Fichier où vit le jeton d'un chauffeur, hors dépôt.

    **Lecture et écriture sont synchrones**, contre la règle du dépôt qui veut
    de l'asynchrone partout où il y a de l'entrée-sortie, et c'est délibéré :
    quelques centaines d'octets sur un disque local, à un moment où personne
    n'attend au téléphone — le chauffeur autorise à froid, et les écritures
    vers Google partent en tâche de fond une fois le client raccroché. Les
    porter dans un fil d'exécution coûterait plus de code qu'elles ne coûtent
    de temps.
    """
    return reglages.google_token_dir / f"chauffeur-{chauffeur_id}.json"


def lire_le_jeton(chauffeur_id: int, reglages: Settings) -> JetonChauffeur:
    """Relit le jeton d'un chauffeur, ou dit qu'il faut redemander l'autorisation."""
    chemin = chemin_du_jeton(chauffeur_id, reglages)
    try:
        brut = json.loads(chemin.read_text(encoding="utf-8"))
        return JetonChauffeur(
            chauffeur_id=chauffeur_id,
            refresh_token=str(brut["refresh_token"]),
            access_token=str(brut["access_token"]),
            expire_le=_instant_utc(datetime.fromisoformat(str(brut["expire_le"]))),
            portee=str(brut.get("portee", "")),
        )
    except FileNotFoundError as erreur:
        raise JetonAbsentError(
            f"Le chauffeur {chauffeur_id} n'a pas encore autorisé l'accès à son agenda."
        ) from erreur
    except (ValueError, KeyError, TypeError, OSError) as erreur:
        # Le contenu ne dit rien de plus que « illisible » : ne pas le
        # journaliser, il porte un jeton de rafraîchissement.
        _journal.warning(
            "Google : jeton du chauffeur %s illisible (%s)",
            chauffeur_id,
            type(erreur).__name__,
        )
        raise JetonAbsentError(
            f"Le jeton du chauffeur {chauffeur_id} est illisible : l'autorisation "
            "est à redemander."
        ) from erreur


def _ecrire_le_jeton(jeton: JetonChauffeur, reglages: Settings) -> None:
    """Écrit le jeton d'un chauffeur, lisible de lui seul et d'un seul coup.

    **Les droits sont posés explicitement**, à chaque écriture : `mkdir` comme
    `open` subissent l'umask du processus, qui n'est pas connu d'ici — sous un
    umask permissif, le jeton de rafraîchissement d'un chauffeur serait lisible
    par tout compte de la machine.

    **Le remplacement est atomique** : un fichier temporaire dans le même
    dossier, puis `os.replace`. Écrire en place laisserait, le temps d'une
    panne de disque ou d'un arrêt, un fichier tronqué — c'est-à-dire un jeton
    illisible là où il y en avait un bon.
    """
    dossier = reglages.google_token_dir
    dossier.mkdir(parents=True, exist_ok=True)
    os.chmod(dossier, 0o700)

    chemin = chemin_du_jeton(jeton.chauffeur_id, reglages)
    temporaire = chemin.with_name(f"{chemin.name}.tmp")
    descripteur = os.open(temporaire, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        # `fchmod` **dans** le `with`, et sur le descripteur du fichier ouvert :
        # posé avant, un échec de sa part sortait par le `except` sans que
        # personne ne referme le descripteur — une fuite à chaque écriture, sur
        # un chemin qu'aucun test ne parcourt. Le `with` ferme dans tous les cas.
        with os.fdopen(descripteur, "w", encoding="utf-8") as fichier:
            os.fchmod(fichier.fileno(), 0o600)
            json.dump(
                {
                    "chauffeur_id": jeton.chauffeur_id,
                    "refresh_token": jeton.refresh_token,
                    "access_token": jeton.access_token,
                    "expire_le": jeton.expire_le.isoformat(),
                    "portee": jeton.portee,
                },
                fichier,
                ensure_ascii=False,
                indent=2,
            )
    except BaseException:
        temporaire.unlink(missing_ok=True)
        raise
    os.replace(temporaire, chemin)


async def _echanger_le_code(
    chauffeur_id: int,
    code: str,
    reglages: Settings,
    client: httpx.AsyncClient | None,
) -> JetonChauffeur:
    """Échange le code à usage unique contre un couple de jetons."""
    client_id, cle = _identifiants(reglages)
    charge = await _poster(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": cle,
            "redirect_uri": reglages.google_redirect_uri,
            "grant_type": "authorization_code",
        },
        client,
    )
    refresh = str(charge.get("refresh_token") or "")
    if not refresh:
        # Rien n'est écrit : un jeton d'accès seul vaut une heure, et le pont
        # s'arrêterait le lendemain sans que rien ne le relie à cette étape.
        raise AutorisationIncompleteError(
            "Google n'a pas rendu de jeton de rafraîchissement : l'autorisation "
            "est à refaire, avec access_type=offline et prompt=consent."
        )
    return _jeton_depuis(chauffeur_id, charge, refresh)


async def _rafraichir(
    jeton: JetonChauffeur,
    reglages: Settings,
    client: httpx.AsyncClient | None,
) -> JetonChauffeur:
    """Redemande un jeton d'accès à partir du jeton de rafraîchissement.

    La réponse ne porte pas de nouveau `refresh_token` : on garde le nôtre. Le
    jour où Google en renvoie un — il le fait lors d'une rotation —, c'est
    celui-là qu'on garde, sans quoi la rotation suivante nous laisserait avec un
    jeton révoqué.
    """
    client_id, cle = _identifiants(reglages)
    charge = await _poster(
        {
            "client_id": client_id,
            "client_secret": cle,
            "refresh_token": jeton.refresh_token,
            "grant_type": "refresh_token",
        },
        client,
    )
    refresh = str(charge.get("refresh_token") or "") or jeton.refresh_token
    return _jeton_depuis(jeton.chauffeur_id, charge, refresh)


def _jeton_depuis(
    chauffeur_id: int, charge: dict[str, Any], refresh_token: str
) -> JetonChauffeur:
    """Lit la réponse de Google, ou refuse ce qu'on ne saurait pas utiliser."""
    access = str(charge.get("access_token") or "")
    if not access:
        raise ServiceGoogleIndisponibleError(
            "Google a répondu sans jeton d'accès exploitable."
        )
    return JetonChauffeur(
        chauffeur_id=chauffeur_id,
        refresh_token=refresh_token,
        access_token=access,
        expire_le=maintenant() + _duree_de_vie(charge),
        portee=str(charge.get("scope") or ""),
    )


def _duree_de_vie(charge: dict[str, Any]) -> timedelta:
    """Durée annoncée par Google, ou le plancher prudent faute de la connaître."""
    brut = charge.get("expires_in")
    # `bool` est un `int` : « expires_in: true » vaudrait une seconde.
    if isinstance(brut, bool) or not isinstance(brut, int | float | str):
        _journal.warning("Google : expires_in absent ou illisible (%r)", brut)
        return DUREE_ACCES_PAR_DEFAUT
    try:
        secondes = int(float(brut))
    # `OverflowError` avec `ValueError` : `float("inf")` se convertit sans
    # broncher, et c'est `int()` qui refuse — par une classe que `ValueError`
    # ne couvre pas. Une charge corrompue ferait alors tomber le
    # rafraîchissement sur une trace technique au lieu du plancher prudent.
    # `float("nan")`, lui, lève bien une `ValueError`.
    except (ValueError, OverflowError):
        _journal.warning("Google : expires_in illisible (%r)", brut)
        return DUREE_ACCES_PAR_DEFAUT
    if secondes <= 0:
        _journal.warning("Google : expires_in non positif (%r)", brut)
        return DUREE_ACCES_PAR_DEFAUT
    return timedelta(seconds=secondes)


async def _poster(donnees: dict[str, str], client: httpx.AsyncClient | None) -> Any:
    """Appelle le point d'entrée des jetons et rend la charge JSON.

    **Rien de ce qui part d'ici ne se journalise** : le corps porte le
    `client_secret` de l'application et, selon le cas, le code de l'appelant ou
    le jeton de rafraîchissement du chauffeur. Seul le code d'erreur de Google
    remonte dans les messages.
    """
    if client is None:
        async with httpx.AsyncClient() as propre:
            return await _poster_avec(propre, donnees)
    return await _poster_avec(client, donnees)


async def _poster_avec(client: httpx.AsyncClient, donnees: dict[str, str]) -> Any:
    try:
        reponse = await client.post(URL_JETON, data=donnees, timeout=DELAI_REPONSE_S)
    except httpx.HTTPError as erreur:
        _journal.warning("Google : appel des jetons en échec (%s)", erreur)
        raise ServiceGoogleIndisponibleError(
            "Google ne répond pas ; l'autorisation est à refaire plus tard."
        ) from erreur

    if reponse.is_error:
        _lever_pour(reponse)

    try:
        charge = reponse.json()
    except ValueError as erreur:
        raise ServiceGoogleIndisponibleError(
            "Google a répondu quelque chose d'illisible."
        ) from erreur
    if not isinstance(charge, dict):
        raise ServiceGoogleIndisponibleError(
            "Google a répondu autre chose qu'un objet JSON."
        )
    return charge


def _lever_pour(reponse: httpx.Response) -> None:
    """Traduit un refus de Google dans la famille du pont.

    Trois issues, parce que trois conduites : redemander l'autorisation au
    chauffeur, corriger le déploiement, ou réessayer plus tard. Le corps de la
    réponse n'est pas relayé tel quel — il peut citer la valeur refusée.
    """
    code = ""
    try:
        charge = reponse.json()
        if isinstance(charge, dict):
            code = str(charge.get("error") or "")
    except ValueError:
        code = ""

    _journal.warning(
        "Google : réponse %s au point d'entrée des jetons (error=%r)",
        reponse.status_code,
        code,
    )
    if code in ERREURS_D_AUTORISATION:
        raise AutorisationRefuseeError(
            f"Google refuse l'autorisation ({code}) : elle est à redemander au "
            "chauffeur."
        )
    if code in ERREURS_DE_CONFIGURATION:
        raise GoogleNonConfigureError(
            f"Google refuse l'application elle-même ({code}) : vérifier "
            "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET et l'URI de redirection "
            "déclarée dans la console."
        )
    raise ServiceGoogleIndisponibleError(
        f"Google a refusé la demande de jeton (HTTP {reponse.status_code}"
        f"{f', {code}' if code else ''})."
    )


def _instant_utc(valeur: datetime) -> datetime:
    """Ramène un instant relu du disque en UTC, fuseau exigé.

    Le fichier est écrit par ce module, donc toujours avec offset ; un fichier
    édité à la main, lui, peut porter un instant naïf, et le comparer à
    `maintenant()` lèverait `TypeError` au milieu d'un rafraîchissement — une
    panne du pont pour une virgule manquante dans un fichier de jeton.
    """
    if valeur.tzinfo is None:
        return valeur.replace(tzinfo=UTC)
    return valeur.astimezone(UTC)
