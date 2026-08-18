"""Les deux routes du flux d'autorisation. Aucune règle métier ici.

Elles font ce que fait `api.py` pour les cinq opérations : traduire une requête
en appel du domaine, et un refus en réponse. Tout ce qui décide vit dans
`auth.py`.

**Elles ne parlent pas au même interlocuteur, et rien d'autre n'explique leurs
différences.** La première s'adresse à l'exploitant, qui porte le jeton de
service et lit du JSON ; la seconde au chauffeur, qui arrive par un lien depuis
le navigateur de son téléphone, ne porte aucun jeton et lit du texte.

C'est pourquoi la route de retour est la seule du dépôt exemptée du jeton — voir
le middleware d'`api.py`, où l'exemption est écrite et éprouvée. Sa garde est
ailleurs : l'état à usage unique, tiré au sort et périssable, sans lequel un
tiers rattacherait son propre compte Google à un chauffeur de la compagnie.

**Et c'est pourquoi elle rend du texte plutôt que le JSON `Refus` des autres
routes.** Les phrases de ce dépôt sont écrites pour être prononcées à un client
au téléphone : « Je n'ai pas réussi à enregistrer cette demande, pouvez-vous me
la répéter ? » n'a aucun sens affiché à un chauffeur qui vient de cliquer sur
« Autoriser ». La route attrape donc ses propres échecs plutôt que de les
laisser aux gestionnaires de la façade.
"""

import logging

from fastapi import APIRouter, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from taxi.dependances import ClientHttp, Reglages, Sessions
from taxi.google import auth
from taxi.google.auth import CHEMIN_RETOUR
from taxi.google.erreurs import (
    AutorisationIncompleteError,
    AutorisationRefuseeError,
    ChauffeurInconnuError,
    EtatInvalideError,
    GoogleNonConfigureError,
    ServiceGoogleIndisponibleError,
)

_journal = logging.getLogger(__name__)

CHEMIN_AUTORISATION = "/google/autorisation"

# Ce que le chauffeur lit quand quelque chose s'est mal passé. Aucune ne nomme
# un mécanisme : il n'a pas à savoir ce qu'est un état ni un jeton, et la seule
# conduite qui lui reste est toujours la même — redemander un lien.
MESSAGE_LIEN_PERIME = (
    "Ce lien d'autorisation n'est plus valable. Demandez-en un nouveau à la compagnie."
)
MESSAGE_REFUSEE = (
    "L'autorisation n'a pas été accordée. Vos courses n'apparaîtront pas dans "
    "votre agenda tant que vous n'aurez pas accepté."
)
MESSAGE_GOOGLE_MUET = (
    "Google n'a pas répondu. Réessayez dans quelques minutes avec un nouveau lien."
)
MESSAGE_PANNE = "Quelque chose n'a pas fonctionné. Prévenez la compagnie."

routeur = APIRouter(tags=["Agendas Google"])


class DemandeLien(BaseModel):
    """Le chauffeur à qui l'on veut demander l'accès à son agenda."""

    chauffeur_id: int = Field(ge=1)


class LienAutorisation(BaseModel):
    """Le lien à transmettre au chauffeur, et jusqu'à quand il vaut.

    `expire_le` est rendu pour que l'exploitant sache s'il doit en redemander
    un plutôt que d'attendre un chauffeur qui ne cliquera plus.
    """

    url: str
    expire_le: str


@routeur.post(
    CHEMIN_AUTORISATION,
    response_model=LienAutorisation,
    summary="Émettre le lien par lequel un chauffeur autorise son agenda",
)
async def demander_l_autorisation(
    demande: DemandeLien, reglages: Reglages, sessions: Sessions
) -> LienAutorisation:
    """Rend un lien à usage unique, à transmettre au chauffeur.

    Pas de trace dans la table `journal` : celle-ci existe pour rejouer une
    conversation téléphonique, et cette route n'en fait pas partie — c'est le
    même raisonnement que pour `/maintenant`. Le journal applicatif garde
    l'émission.
    """
    async with sessions() as session:
        lien = await auth.preparer_l_autorisation(
            session, demande.chauffeur_id, settings=reglages
        )
    return LienAutorisation(url=lien.url, expire_le=lien.expire_le.isoformat())


@routeur.get(
    CHEMIN_RETOUR,
    response_class=PlainTextResponse,
    summary="Recueillir le retour de Google après le consentement du chauffeur",
    # Le document dit la vérité sur cette route-ci : elle n'attend aucun jeton.
    # Sans cette ligne, la déclaration globale d'`api.py` la couvrirait comme
    # les autres, et le schéma décrirait une porte fermée là où elle est
    # ouverte — l'exact symétrique du défaut que `_declarer_le_jeton` corrige.
    openapi_extra={"security": []},
)
async def retour_de_google(
    reglages: Reglages,
    sessions: Sessions,
    client_http: ClientHttp,
    state: str = "",
    code: str = "",
    error: str = "",
) -> PlainTextResponse:
    """Termine l'autorisation, et dit au chauffeur ce qui s'est passé.

    Les trois paramètres sont optionnels dans la signature bien que Google en
    envoie toujours au moins deux : une valeur manquante doit produire la page
    de refus, pas le 422 générique de la façade, qui parlerait de « demande »
    à quelqu'un qui vient simplement de cliquer.
    """
    if error:
        # L'état est consommé quand même : le chauffeur qui refuse ne doit pas
        # laisser derrière lui un lien encore ouvert.
        auth.oublier_un_etat(state)
        _journal.info("Google : autorisation refusée par le chauffeur (%s)", error)
        return _page(MESSAGE_REFUSEE, status.HTTP_400_BAD_REQUEST)
    if not state or not code:
        _journal.warning("Google : retour d'autorisation incomplet")
        return _page(MESSAGE_LIEN_PERIME, status.HTTP_400_BAD_REQUEST)

    try:
        faite = await auth.terminer_l_autorisation(
            sessions, etat=state, code=code, settings=reglages, client=client_http
        )
    except (EtatInvalideError, ChauffeurInconnuError) as refus:
        _journal.warning("Google : retour d'autorisation écarté (%s)", refus)
        return _page(MESSAGE_LIEN_PERIME, status.HTTP_400_BAD_REQUEST)
    except (AutorisationRefuseeError, AutorisationIncompleteError) as refus:
        _journal.warning("Google : autorisation incomplète (%s)", refus)
        return _page(MESSAGE_REFUSEE, status.HTTP_400_BAD_REQUEST)
    except ServiceGoogleIndisponibleError as panne:
        _journal.warning("Google : indisponible pendant l'autorisation (%s)", panne)
        return _page(MESSAGE_GOOGLE_MUET, status.HTTP_502_BAD_GATEWAY)
    except GoogleNonConfigureError:
        # Le chauffeur n'y peut rien, et le message ne lui apprend rien : le
        # nom de la variable absente part au journal, pas à l'écran.
        _journal.exception("Google : pont non configuré")
        return _page(MESSAGE_PANNE, status.HTTP_500_INTERNAL_SERVER_ERROR)
    except Exception:
        # **Un filet, et il n'a rien de silencieux** : la trace entière part au
        # journal. Sans lui, une panne imprévue — le disque plein au moment
        # d'écrire le jeton — remonterait au gestionnaire général de la façade,
        # qui rend un JSON dont le message est rédigé pour être **lu à voix
        # haute à un client au téléphone**. Le chauffeur, lui, a un navigateur
        # ouvert et attend une phrase. C'est la seule route du dépôt à ne pas
        # s'adresser à l'agent vocal, donc la seule où le repli général ment
        # sur son destinataire.
        _journal.exception("Google : échec imprévu du retour d'autorisation")
        return _page(MESSAGE_PANNE, status.HTTP_500_INTERNAL_SERVER_ERROR)

    _journal.info(
        "Google : chauffeur %s rattaché à l'agenda %r (créé : %s)",
        faite.chauffeur_id,
        faite.calendrier_id,
        faite.agenda_cree,
    )
    return _page(
        f"C'est bon, {faite.chauffeur_nom}. Vos courses apparaîtront dans "
        f"l'agenda « Taxi — {faite.chauffeur_nom} » de votre compte Google. "
        "Vous pouvez fermer cette page.",
        status.HTTP_200_OK,
    )


def _page(message: str, code: int) -> PlainTextResponse:
    return PlainTextResponse(content=message, status_code=code)
