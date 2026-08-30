"""Façade MCP : les mêmes opérations que la façade REST, pour un client MCP.

Décision D4 du `PLAN.md` : la logique est écrite une fois dans `operations.py` et
exposée deux fois. Ce module ne porte donc aucune règle — il traduit une requête
MCP vers `operations.py`, exactement comme `api.py` traduit une requête HTTP. Ce
qui est commun aux deux façades est **importé** d'`api.py` et jamais réécrit :
les modèles de rendu, les types bornés, la conversion de fuseau et le journal.
Une règle qui apparaîtrait dans les deux modules serait un bug de conception.

`_tracer` en particulier est partagé à dessein, et sa docstring le disait avant
que ce fichier existe : « c'est ce nom que la façade MCP du lot 5 emploiera pour
les mêmes appels ». Les deux façades écrivent donc `reserver`, `deplacer`,
`annuler` dans la même colonne `operation`, et le journal se relit d'une traite,
quelle que soit la porte par laquelle l'appel est entré.

La colonne `arguments`, elle, ne concorde pas tout à fait : les outils prennent
des paramètres à plat — c'est ce qu'un agent compose le plus sûrement — là où la
façade REST reçoit un corps où le créneau est imbriqué. Une ligne de journal dit
donc `chauffeur_id` au premier niveau du côté MCP, et sous `creneau` du côté
REST. C'est visible en relecture, et il vaut mieux le savoir que le découvrir.

Six outils et non cinq. Les cinq opérations de planning, plus `date_du_jour` :
sans lui, la story 5.2 ne peut pas « remplacer les outils REST des nœuds » —
trois nœuds l'appellent en premier, et le lot 4 en a fait la condition de tout le
reste. Les noms sont ceux d'`agent/tools.json`, pour que la bascule soit un
remplacement et non une réécriture des prompts.

**Un refus dicible n'est pas une exception, et c'est mesuré.** Le SDK enveloppe
toute exception levée dans un outil : `ToolError(f"Error executing tool {nom}:
{e}")`, sans échappatoire — `ToolError` n'est pas un `MCPError`, donc le lever
soi-même n'y coupe pas non plus. Un client entendrait alors « Error executing
tool deplacer_course » avant la phrase française, puisque le prompt dit de lire
le motif tel quel. Or un refus dicible n'est pas une panne : la façade REST le
dit déjà en rendant 409 et non 500. Chaque outil rend donc `Rendu | Refuse`, une
union que le SDK publie en `anyOf` et livre avec `is_error=False` — le message
arrive intact. Les pannes, elles, lèvent : le préfixe anglais n'y gêne personne,
puisque rien de ce qui est indicible ne se lit au client.

**Une exception à cette dernière phrase, et une seule** : `AppelantPartiError`.
Elle est indicible — l'appelant est parti, il n'y a personne à qui parler —, mais
la laisser lever ferait arriver le préfixe anglais chez un agent qui, si la sonde
s'était trompée, le lirait à un client toujours en ligne. `_appelant_parti` la
relaie donc par `Refuse`, avec le message que la façade REST emploie déjà pour le
même événement.

**La façade est montée dans l'application REST, sur `/mcp`**, et n'écoute donc
pas sur un port à elle — `uv run uvicorn taxi.api:app` sert les deux. Ce n'était
pas le premier jet : un second processus sur 8081 a été écrit, puis défait, parce
que Dograh ne peut joindre l'hôte que sur 8080. Mesuré depuis le conteneur : un
port fermé et un port ouvert non autorisé donnent le **même** délai d'attente,
c'est-à-dire que tout est jeté sauf 8080. Un second port aurait donc demandé une
règle de pare-feu ici, puis une autre sur le serveur de la story 8.1.

Le montage a d'autres mérites que de contourner cela : une seule surface exposée,
un seul jeton à présenter, un seul client HTTP pour tout le processus — celui de
l'application, que les outils reçoivent au lieu d'en ouvrir un second.

Rien n'est construit à l'import — pas même le serveur. `test_erreurs.py` parcourt
le paquet sans configuration, et `get_settings()` y échouerait faute de
`BACKEND_TOKEN`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from hmac import compare_digest
from typing import Annotated, Any

import httpx
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.applications import Starlette
from starlette.requests import Request

from taxi import operations
from taxi.adresses import resoudre_les_deux_bouts
from taxi.api import (
    DUREE_IGNOREE,
    MESSAGE_PANNE,
    AdresseNormalisee,
    CleIdempotence,
    CourseAnnulee,
    CourseAVenir,
    CourseDeplacee,
    CourseReservee,
    CoursesTrouvees,
    CreneauPropose,
    DisponibilitesRendues,
    Libelle,
    MaintenantRendu,
    NomChauffeur,
    Prenom,
    Telephone,
    _en_utc,
    _tracer,
)
from taxi.config import Settings, get_settings
from taxi.db import creer_sessionmaker, get_engine
from taxi.erreurs import AppelantPartiError, DicibleError
from taxi.trajets import Point

_journal = logging.getLogger(__name__)

NOM_SERVEUR = "Courses taxi"

# Le chemin auquel la façade est montée dans l'application REST. Celui du SDK,
# laissé tel quel : c'est ce que les clients MCP essaient d'abord.
CHEMIN_MCP = "/mcp"

# Ce qu'un client doit appeler, slash compris. Le montage ne répond qu'à cette
# forme — `app_du_transport` dit pourquoi, et ce que coûte l'oubli du slash.
URL_MCP = f"{CHEMIN_MCP}/"

# La portée exigée de tout appelant. Une seule, parce qu'il n'y a qu'un seul
# niveau d'accès : la compagnie. Découper « lire » de « écrire » supposerait deux
# jetons, et le lot 5 n'en distribue qu'un.
PORTEE = "courses"

# Ce que le vérificateur rend pour un jeton reconnu. `client_id` est constant :
# le jeton identifie la compagnie, jamais un appelant — c'est la même limite que
# côté REST, et la dette du lot 4 la porte.
CLIENT_COMPAGNIE = "compagnie"


def raccroche_de(contexte: Context[Any, Any]) -> operations.Raccroche | None:
    """La sonde de raccroché de la story 7.1, vue depuis un outil MCP.

    **Cette façade a besoin de la même garde que la REST, et pour une raison
    plus forte : c'est celle-ci que l'agent vocal appelle** depuis la story
    5.2. Un client qui raccroche pendant `reserver_course` laisse une course
    posée que personne ne lui a confirmée — le défaut mesuré douze fois sur
    douze, et le critère même de la story.

    Le contexte de requête du SDK porte, dans `request`, l'objet du
    transport — la requête Starlette de l'appel en cours pour tout transport
    HTTP, c'est-à-dire exactement celle dont la façade REST tire sa sonde,
    servie par le même uvicorn. C'est aussi d'elle que le SDK tire
    `ctx.headers`. Elle est typée par une variable de type, la couche serveur
    étant indépendante du transport ; d'où le contrôle ici, qui rend `None`
    sur tout ce qui n'est pas HTTP — un transport stdio, où la question ne
    veut rien dire, et où inventer une réponse ferait refuser des écritures
    parfaitement légitimes.

    **Ce désarmement se journalise, et c'est le point.** Rendre `None` en silence
    revient à retirer la garde de la story 7.1 sans que rien ne le dise : le jour
    où le SDK cesserait d'attacher la requête, ou en attacherait une d'un autre
    type, les écritures repartiraient comme avant la story et aucun test ne
    rougirait — le contrôle est ici, pas dans un chemin qu'une suite exerce.
    L'avertissement nomme ce qui a été reçu, seule chose qui permette de
    distinguer les deux cas au dépouillement.

    Il se déclenchera aussi sur un transport stdio, où la garde n'a effectivement
    rien à protéger. C'est assumé : aucun déploiement de ce dépôt n'emploie
    stdio — la façade est montée dans l'application HTTP —, et une ligne par
    écriture y coûte moins qu'un garde-fou qui disparaît sans bruit.
    """
    requete = contexte.request_context.request
    if isinstance(requete, Request):
        return requete.is_disconnected
    _journal.warning(
        "Sonde de raccroché désarmée : le transport a posé un %s là où la "
        "requête HTTP est attendue. Les écritures ne seront plus refusées sur "
        "un appelant parti.",
        type(requete).__name__,
    )
    return None


class Refuse(BaseModel):
    """Le planning refuse, et la phrase est faite pour être lue au client.

    Elle sort d'une `DicibleError` — donc d'`operations.py` — dans tous les cas
    sauf un. Ce modèle n'existe que pour lui donner un chemin qui ne passe pas
    par une exception, seule façon d'éviter le préfixe anglais du SDK.

    **Le cas à part est juste en dessous** : `_appelant_parti` construit un
    `Refuse` ici même, à partir d'une exception qui n'est pas dicible, parce que
    le préfixe anglais serait pire que le message. Qui remonte une phrase de
    refus jusqu'à sa source doit donc regarder les deux endroits.
    """

    refus: str


def _appelant_parti(outil: str, exc: AppelantPartiError) -> Refuse:
    """L'appelant est parti avant l'écriture : personne ne lira cette phrase.

    Le pendant MCP de `_sur_appel_raccroche`, dans `api.py`, et il existe pour
    la même raison. `AppelantPartiError` n'est pas une `DicibleError` : sans ce
    rattrapage, elle échappe au `except` de l'outil et le SDK l'emballe en
    « Error executing tool reserver_course: … ». L'agent reçoit alors la phrase
    française derrière un préfixe anglais, et rien ne la distingue d'une panne —
    c'est exactement ce que `Refuse` existe pour éviter.

    **Le paramètre est la propriété, pas la classe du domaine.** Les trois
    `except` l'attrapent par ce nom : cette façade relaie « l'appelant est
    parti » sans savoir quel module l'a levé, exactement comme elle relaie une
    `DicibleError` sans énumérer les refus.

    **Le message est celui de la façade REST**, et non un troisième texte : le
    jour où l'on jugera que « je ne peux pas traiter votre demande » annonce une
    panne là où il n'y en a pas, les deux façades se corrigeront ensemble.

    **La phrase est partagée, le canal ne l'est pas**, et cela ne compte que dans
    un cas. Côté REST le raccroché sort en réponse d'erreur, sous
    `APPELANT_PARTI` ; ici il emprunte `Refuse`, c'est-à-dire le canal que le
    prompt traite sous « un refus n'est pas la fin de la conversation ».

    Quand la sonde dit vrai — le chemin nominal, celui que le test de bout en
    bout mesure —, cela reste sans conséquence : la prise est fermée, aucun octet
    n'atteint l'agent, et le journal porte exactement une ligne
    `("reserver", False)`, comme côté REST.

    Quand elle se trompe, en revanche, l'agent lit la phrase et le canal décide
    de ce qu'il en fait : il peut rejouer la réservation. Sans danger — la garde
    retient chaque tentative et aucune course fantôme ne passe —, mais le journal
    peut alors porter plusieurs lignes pour un seul appel, là où REST n'en porte
    qu'une. Qui compte les raccrochés dans le journal doit connaître cette
    réserve, et savoir qu'elle ne joue que sur un faux positif.

    Ce qui porte vraiment l'information reste la ligne ci-dessous et la trace que
    `_tracer` a déjà écrite en base : le corps part vers un appelant qui n'est
    plus là.
    """
    _journal.warning("Appel raccroché sur %s : %s", outil, exc)
    return Refuse(refus=MESSAGE_PANNE)


class JetonDeCompagnie(TokenVerifier):
    """Reconnaît le seul jeton que la compagnie distribue.

    La comparaison est à temps constant, et pour le motif qu'`api.py` détaille :
    un `==` s'arrête au premier octet qui diffère, et la durée de la réponse
    trahit alors la longueur du préfixe correct.

    Les réglages sont capturés à la construction, comme partout ailleurs dans le
    dépôt : un jeton tourné n'est donc pris en compte qu'au redémarrage du
    processus, exactement comme côté REST.
    """

    def __init__(self, reglages: Settings) -> None:
        self._reglages = reglages

    async def verify_token(self, token: str) -> AccessToken | None:
        attendu = self._reglages.backend_token.get_secret_value()
        # Le présenté en latin-1, l'attendu en UTF-8, et ce n'est pas une
        # étourderie : c'est la paire qu'`api.py` emploie, et elle est juste.
        # Starlette décode les en-têtes en latin-1, donc chaque caractère de
        # `token` est un octet reçu sur le fil ; le ré-encoder en latin-1 les
        # restitue à l'identique, et ils se comparent alors aux octets UTF-8 que
        # le client a réellement envoyés. Mesuré : un jeton configuré
        # `clé-de-service` est reconnu sous la forme `clÃ©-de-service` que
        # Starlette rend, et le littéral Python est refusé — ce qui est correct,
        # aucun client ne peut mettre ce littéral-là sur le fil.
        #
        # `replace` là où REST se dispense d'un gestionnaire d'erreurs : le
        # chemin par lequel le SDK alimente `token` ne nous appartient pas, et
        # `compare_digest` lève `TypeError` sur un caractère hors latin-1. Sans
        # lui, un tel jeton rendrait 500 — une panne annoncée à qui frappe à la
        # porte sans rien connaître. Le remplacement ne peut pas créer d'égalité
        # fausse : l'attendu est de l'UTF-8, où « ? » ne peut pas apparaître à la
        # place d'un caractère non ASCII.
        if not compare_digest(token.encode("latin-1", "replace"), attendu.encode()):
            _journal.warning("Appel MCP sans jeton valable")
            return None
        return AccessToken(token=token, client_id=CLIENT_COMPAGNIE, scopes=[PORTEE])


def _url(reglages: Settings) -> AnyHttpUrl:
    """L'adresse à laquelle ce serveur se déclare joignable.

    `AuthSettings` l'exige : un serveur de ressources OAuth 2.1 doit nommer la
    ressource qu'il protège, et un jeton présenté pour une autre est refusé.
    Elle est dérivée de la configuration existante — `BACKEND_HOST` vaut
    `0.0.0.0` par défaut, qui n'est pas une adresse joignable, donc on écrit
    `127.0.0.1` : c'est ce que voit un client sur la même machine, et le
    déploiement de la story 8.1 la posera pour de bon.
    """
    hote = reglages.backend_host
    if hote in ("0.0.0.0", "::", ""):
        hote = "127.0.0.1"
    return AnyHttpUrl(f"http://{hote}:{reglages.backend_port}{URL_MCP}")


def creer_serveur(
    *,
    client_http: Callable[[], httpx.AsyncClient],
    fabrique: async_sessionmaker[AsyncSession] | None = None,
    settings: Settings | None = None,
) -> MCPServer[None]:
    """Construit le serveur et ses six outils, sans rien ouvrir.

    `client_http` est un **fournisseur**, appelé à chaque usage et non capturé :
    le client de l'application n'existe pas encore quand cette fonction tourne,
    il est ouvert par le cycle de vie. C'est celui de la façade REST, partagé —
    un client par appel repaierait la poignée de main TLS pendant que le client
    patiente, et deux clients pour un même processus n'auraient aucun sens.

    Les deux autres arguments existent pour les tests. À vide, les réglages sont
    lus ici — et non à l'import : ce module doit pouvoir être importé sans
    configuration.
    """
    reglages = settings or get_settings()
    sessions = fabrique or creer_sessionmaker(get_engine())

    serveur: MCPServer[None] = MCPServer(
        NOM_SERVEUR,
        instructions=(
            "Planning d'une compagnie de taxi. Les heures sont dites et lues "
            "dans le fuseau de la compagnie. Un résultat portant « refus » n'est "
            "pas une panne : c'est le planning qui répond, et la phrase est à "
            "lire au client telle quelle."
        ),
        # Pas de `lifespan` ici : monté dans une application hôte, celui du SDK
        # est désactivé, et c'est le cycle de vie de la façade REST qui ouvre
        # tout — le client HTTP comme le gestionnaire de sessions du transport.
        token_verifier=JetonDeCompagnie(reglages),
        auth=AuthSettings(
            # Le jeton n'est émis par personne : la compagnie le distribue à la
            # main. L'émetteur déclaré est donc le serveur lui-même — un client
            # MCP qui irait y chercher un point de terminaison OAuth n'en
            # trouverait pas, et c'est exact : il n'y en a pas.
            issuer_url=_url(reglages),
            resource_server_url=_url(reglages),
            required_scopes=[PORTEE],
        ),
    )

    @serveur.tool(name="date_du_jour")
    async def date_du_jour() -> MaintenantRendu:
        """Donne la date, l'heure et la date au-delà de laquelle on ne réserve pas.

        À appeler en premier : tout le reste se calcule à partir de là.
        """
        # Sans trace au journal, et pour la raison que la route REST donne : le
        # journal existe pour rejouer une conversation, et savoir que l'agent a
        # lu l'horloge n'aide à rejouer rien du tout. Ce n'est pas un oubli.
        return MaintenantRendu.depuis(reglages)

    @serveur.tool(name="chercher_disponibilites")
    async def chercher_disponibilites(
        depart: Libelle,
        destination: Libelle,
        heure_souhaitee: datetime,
    ) -> DisponibilitesRendues | Refuse:
        """Cherche les créneaux tenables autour d'une heure."""
        arguments = {
            "depart": depart,
            "destination": destination,
            "heure_souhaitee": heure_souhaitee.isoformat(),
        }
        try:
            async with _tracer(sessions, "chercher_disponibilite", arguments) as trace:
                # En parallèle, et la prise en charge du départ posée
                # là-bas : cette règle-là était recopiée ici, dans `api.py` et
                # dans `reserver`, ce que les conventions du dépôt appellent un
                # bug de conception. Voir `resoudre_les_deux_bouts` pour le
                # reste — dont les quatre secondes que la story 7.3 a gagnées
                # sur les seize mesurées.
                adresse_depart, adresse_arrivee = await resoudre_les_deux_bouts(
                    depart, destination, settings=reglages, client=client_http()
                )
                async with sessions() as session:
                    trouvees = await operations.chercher_disponibilite(
                        session,
                        Point(
                            latitude=adresse_depart.latitude,
                            longitude=adresse_depart.longitude,
                        ),
                        Point(
                            latitude=adresse_arrivee.latitude,
                            longitude=adresse_arrivee.longitude,
                        ),
                        _en_utc(heure_souhaitee, reglages),
                        settings=reglages,
                        client=client_http(),
                    )
                rendu = DisponibilitesRendues(
                    depart=AdresseNormalisee.depuis(adresse_depart),
                    destination=AdresseNormalisee.depuis(adresse_arrivee),
                    propositions=[
                        CreneauPropose.depuis(proposition, reglages)
                        for proposition in trouvees.propositions
                    ],
                    motif=trouvees.motif,
                )
                trace.reponse = rendu
                return rendu
        except DicibleError as refus:
            return Refuse(refus=str(refus))

    @serveur.tool(name="reserver_course")
    async def reserver_course(
        telephone: Telephone,
        prenom: Prenom,
        depart: Libelle,
        destination: Libelle,
        debut: datetime,
        chauffeur_id: Annotated[int, Field(ge=1)],
        chauffeur_nom: NomChauffeur,
        contexte: Context[Any, Any],
        cle_idempotence: CleIdempotence | None = None,
    ) -> CourseReservee | Refuse:
        """Pose la course d'un créneau proposé."""
        arguments = {
            "telephone": telephone,
            "prenom": prenom,
            "depart": depart,
            "destination": destination,
            "debut": debut.isoformat(),
            "chauffeur_id": chauffeur_id,
            "chauffeur_nom": chauffeur_nom,
            "cle_idempotence": cle_idempotence,
        }
        try:
            async with _tracer(sessions, "reserver", arguments) as trace:
                # Les libellés partent tels que le client les a confirmés :
                # `reserver` les résout lui-même, **après** avoir lu la clé
                # d'idempotence. La façade ne sait pas où vit ce contrôle.
                reservation = await operations.reserver(
                    sessions,
                    telephone,
                    prenom,
                    depart,
                    destination,
                    operations.Proposition(
                        debut=_en_utc(debut, reglages),
                        duree=DUREE_IGNOREE,
                        chauffeur_id=chauffeur_id,
                        chauffeur_nom=chauffeur_nom,
                    ),
                    settings=reglages,
                    client=client_http(),
                    cle_idempotence=cle_idempotence,
                    # Story 7.1, comme les trois routes REST : la sonde du
                    # transport, consultée par le domaine juste avant d'écrire.
                    raccroche=raccroche_de(contexte),
                )
                rendu = CourseReservee.depuis(reservation, reglages)
                trace.reponse = rendu
                trace.course_id = reservation.course_id
                return rendu
        except AppelantPartiError as parti:
            return _appelant_parti("reserver_course", parti)
        except DicibleError as refus:
            return Refuse(refus=str(refus))

    @serveur.tool(name="retrouver_courses")
    async def retrouver_courses(telephone: Telephone) -> CoursesTrouvees | Refuse:
        """Retrouve les courses à venir d'un numéro."""
        try:
            async with _tracer(
                sessions, "retrouver_courses", {"telephone": telephone}
            ) as trace:
                async with sessions() as session:
                    courses = await operations.retrouver_courses(session, telephone)
                rendu = CoursesTrouvees(
                    courses=[
                        CourseAVenir.depuis(course, reglages) for course in courses
                    ]
                )
                trace.reponse = rendu
                return rendu
        except DicibleError as refus:
            return Refuse(refus=str(refus))

    @serveur.tool(name="deplacer_course")
    async def deplacer_course(
        course_id: Annotated[int, Field(ge=1)],
        telephone: Telephone,
        nouvelle_heure: datetime,
        contexte: Context[Any, Any],
        cle_idempotence: CleIdempotence | None = None,
    ) -> CourseDeplacee | Refuse:
        """Décale une course déjà posée."""
        arguments = {
            "course_id": course_id,
            "telephone": telephone,
            "nouvelle_heure": nouvelle_heure.isoformat(),
            "cle_idempotence": cle_idempotence,
        }
        try:
            async with _tracer(sessions, "deplacer", arguments) as trace:
                deplacement = await operations.deplacer(
                    sessions,
                    course_id,
                    _en_utc(nouvelle_heure, reglages),
                    telephone=telephone,
                    settings=reglages,
                    client=client_http(),
                    cle_idempotence=cle_idempotence,
                    # Story 7.1, comme les trois routes REST : la sonde du
                    # transport, consultée par le domaine juste avant d'écrire.
                    raccroche=raccroche_de(contexte),
                )
                rendu = CourseDeplacee.depuis(deplacement, reglages)
                trace.reponse = rendu
                trace.course_id = deplacement.course_id
                return rendu
        except AppelantPartiError as parti:
            return _appelant_parti("deplacer_course", parti)
        except DicibleError as refus:
            return Refuse(refus=str(refus))

    @serveur.tool(name="annuler_course")
    async def annuler_course(
        course_id: Annotated[int, Field(ge=1)],
        telephone: Telephone,
        contexte: Context[Any, Any],
        cle_idempotence: CleIdempotence | None = None,
    ) -> CourseAnnulee | Refuse:
        """Retire une course du planning."""
        arguments = {
            "course_id": course_id,
            "telephone": telephone,
            "cle_idempotence": cle_idempotence,
        }
        try:
            async with _tracer(sessions, "annuler", arguments) as trace:
                annulation = await operations.annuler(
                    sessions,
                    course_id,
                    telephone=telephone,
                    # Ni l'un ni l'autre ne sert à annuler : ils servent au
                    # miroir Google, qui doit retirer l'événement de l'agenda
                    # du chauffeur. La façade REST les passe pour la même
                    # raison — c'est le domaine qui décide de pousser, pas
                    # elles.
                    settings=reglages,
                    client=client_http(),
                    cle_idempotence=cle_idempotence,
                    # Story 7.1, comme les trois routes REST : la sonde du
                    # transport, consultée par le domaine juste avant d'écrire.
                    raccroche=raccroche_de(contexte),
                )
                rendu = CourseAnnulee.depuis(annulation, reglages)
                trace.reponse = rendu
                trace.course_id = annulation.course_id
                return rendu
        except AppelantPartiError as parti:
            return _appelant_parti("annuler_course", parti)
        except DicibleError as refus:
            return Refuse(refus=str(refus))

    return serveur


def app_du_transport(serveur: MCPServer[None], reglages: Settings) -> Starlette:
    """L'application ASGI du transport Streamable HTTP, prête à être montée.

    `streamable_http_path="/"` parce que le préfixe vient du montage.

    **L'URL à publier porte donc un slash final : `…/mcp/`.** Monté sur `/mcp`,
    le routeur interne ne connaît que `/` : `/mcp` sans slash déclenche un 307
    vers `/mcp/`, que le client du SDK ne suit pas — il rend « Unexpected
    content type » sur une réponse vide, une erreur qui ne désigne pas la cause.
    Mesuré : `/mcp/` répond 200 là où `/mcp` échoue. Le SDK refusant un chemin
    qui ne commence pas par `/`, aucun réglage ne fait répondre les deux formes,
    et un montage racine — qui le permettrait — happe tout ce que les routes
    REST n'ont pas pris. C'est donc l'URL publiée qui porte le slash, et
    `_url()` comme la configuration de Dograh l'écrivent ainsi.

    `transport_security` est explicite parce que le défaut du SDK ne répond
    qu'aux requêtes adressées à `localhost` : sans allowlist, Dograh — qui
    appelle depuis son conteneur, par `host.docker.internal` — se verrait refuser
    avant même le jeton, avec une erreur qui ne désigne pas la cause. On y
    déclare l'hôte que la configuration destine déjà à Dograh, sur le port de
    l'application, puisque la façade y est montée.
    """
    hote_dograh = httpx.URL(reglages.dograh_backend_base_url).host
    port = reglages.backend_port
    return serveur.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            allowed_hosts=[
                f"{hote_dograh}:{port}",
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            ],
        ),
    )
