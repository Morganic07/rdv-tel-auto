"""La relecture des agendas, et le filtrage de l'écho.

Le premier test de ce fichier est celui que la story 6.3 exige nommément : une
poussée suivie d'une relecture ne déclenche aucune action. Sans lui la story
n'est pas finie, et ce n'est pas une formalité — l'écho de synchronisation est
le risque n° 3 du PLAN, et il ne se manifeste pas par une erreur mais par une
boucle qui ne s'arrête jamais.

Les événements simulés ici reproduisent ce que **Google rend**, et non ce que le
pont envoie : horaires ramenés dans le fuseau de l'agenda, `status` explicite.
C'est la seule forme qui éprouve la normalisation des instants — sans elle, le
filtrage comparerait deux écritures de la même heure et les croirait
différentes.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import agenda, auth, pull, push
from taxi.models import Chauffeur, Client, Course, StatutCourse

DEBUT = datetime(2026, 6, 3, 16, 0, tzinfo=UTC)
DUREE_S = 600
FIN = DEBUT + timedelta(seconds=DUREE_S)
PARIS = ZoneInfo("Europe/Paris")

AGENDA_ID = "c_9f3b@group.calendar.google.com"
AGENDA_ENCODE = AGENDA_ID.replace("@", "%40")
URL_EVENEMENTS = f"{agenda.URL_CALENDRIERS}/{AGENDA_ENCODE}/events"

DEPART = "12 Rue du Faubourg Saint-Antoine 75012 Paris"
DESTINATION = "Place Louis Armand 75012 Paris"


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "google_client_id": "client-de-test.apps.googleusercontent.com",
        "google_client_secret": "secret-de-l-application",  # pragma: allowlist secret
        "google_token_dir": tmp_path / "google",
        "compagnie_timezone": "Europe/Paris",
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


def poser_un_jeton(chauffeur_id: int, reglage: Settings) -> None:
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=chauffeur_id,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=datetime.now(UTC) + timedelta(hours=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )


async def un_chauffeur(
    sessions: async_sessionmaker[AsyncSession],
    nom: str = "Karim",
    *,
    calendrier: str | None = AGENDA_ID,
    jeton_sync: str | None = None,
) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(
            nom=nom, calendrier_google=calendrier, sync_token_google=jeton_sync
        )
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def une_course(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    statut: StatutCourse = StatutCourse.PREVUE,
    evenement: str | None = None,
    empreinte: str | None = None,
) -> int:
    async with sessions() as session:
        client = Client(telephone="+33600000001", prenom="Sonia")
        session.add(client)
        await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart=DEPART,
            depart_latitude=48.8517,
            depart_longitude=2.3757,
            destination=DESTINATION,
            destination_latitude=48.8443,
            destination_longitude=2.3743,
            debut=DEBUT,
            duree_trajet_s=DUREE_S,
            statut=statut,
            evenement_google=evenement,
            empreinte_google=empreinte,
        )
        session.add(course)
        await session.commit()
        return course.id


def evenement_google(
    evenement_id: str,
    *,
    debut: datetime = DEBUT,
    fin: datetime = FIN,
    statut: str = "confirmed",
    journee_entiere: bool = False,
) -> dict[str, Any]:
    """Un événement tel que Google le rend : horaires dans le fuseau de l'agenda.

    C'est le point du test. Le pont a envoyé « 16 h UTC » ; Google répond
    « 18 h+02:00 ». Comparer les chaînes ferait voir une modification à chaque
    passage, sur un événement que personne n'a touché.
    """
    if statut == "cancelled":
        return {"id": evenement_id, "status": "cancelled"}
    if journee_entiere:
        return {
            "id": evenement_id,
            "status": statut,
            "start": {"date": debut.date().isoformat()},
            "end": {"date": fin.date().isoformat()},
        }
    return {
        "id": evenement_id,
        "status": statut,
        "start": {"dateTime": debut.astimezone(PARIS).isoformat()},
        "end": {"dateTime": fin.astimezone(PARIS).isoformat()},
    }


def simuler_la_liste(*pages: dict[str, Any], url: str = URL_EVENEMENTS) -> respx.Route:
    """La route `events.list`, page après page.

    Chaque appel consomme la page suivante : c'est ce qui permet d'éprouver la
    pagination et la reprise après un jeton périmé, où la même URL est appelée
    deux fois avec des paramètres différents.
    """
    return respx.get(url__startswith=url).mock(
        side_effect=[httpx.Response(200, json=page) for page in pages]
    )


def page(
    *items: dict[str, Any],
    jeton: str | None = "sync-2",
    page_suivante: str | None = None,
) -> dict[str, Any]:
    charge: dict[str, Any] = {"items": list(items)}
    if jeton:
        charge["nextSyncToken"] = jeton
    if page_suivante:
        charge["nextPageToken"] = page_suivante
    return charge


async def _jusqu_au_jeton(
    sessions: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> None:
    """Attend que la passe de fond ait mémorisé son jeton de synchronisation.

    Une tâche de fond n'a pas de fin observable : la seule chose qu'on puisse
    guetter est ce qu'elle laisse en base. La boucle d'attente est bornée par
    le `wait_for` de l'appelant, sans quoi un pont muet ferait tourner le test
    indéfiniment au lieu d'échouer.
    """
    while await jeton_memorise(sessions, chauffeur_id) is None:
        await asyncio.sleep(0.01)


async def jeton_memorise(
    sessions: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> str | None:
    async with sessions() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        return chauffeur.sync_token_google


# --- Le test que la story exige ----------------------------------------------


@respx.mock
async def test_une_poussee_suivie_d_une_relecture_ne_declenche_aucune_action(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """**Le critère de la story 6.3**, et il est joué en entier.

    La course est réellement poussée — l'empreinte est celle que `push` a
    écrite, pas une valeur posée à la main —, puis relue telle que Google la
    rend. Le pont doit y reconnaître sa propre écriture : aucune modification,
    et un écho compté.

    Sans ce filtrage, la relecture rendrait une modification, la story 6.4 la
    traiterait, réécrirait l'événement, la relecture suivante verrait cette
    réécriture… La boucle ne s'arrête jamais et rien ne la signale : ni erreur,
    ni test rouge. Seul le quota d'API finit par parler.
    """
    respx.post(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json={"id": "taxi1"})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    poussee = await push.pousser_une_course(
        sessions_independantes, course_id, settings=reglage
    )
    assert poussee is not None

    simuler_la_liste(page(evenement_google(poussee.evenement_id)))
    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []
    # Le compteur d'échos est ce qui distingue « rien vu » de « vu, et
    # reconnu ». À zéro partout, un pont aveugle passerait pour un pont
    # silencieux.
    assert relecture.echos == 1


# --- Ce que le chauffeur a fait ----------------------------------------------


@respx.mock
async def test_un_deplacement_du_chauffeur_est_detecte(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'événement ne dit plus la même heure que le planning : c'est lui."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        evenement="taxi1",
        empreinte=push.empreinte_de(DEBUT, FIN),
    )
    decale = DEBUT + timedelta(minutes=30)
    simuler_la_liste(
        page(
            evenement_google(
                "taxi1", debut=decale, fin=decale + timedelta(seconds=DUREE_S)
            )
        )
    )

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.echos == 0
    assert len(relecture.modifications) == 1
    modification = relecture.modifications[0]
    assert modification.course_id == course_id
    # Le chauffeur est rapporté avec la course : la story 6.4 en aura besoin
    # pour rejouer la règle de conflit sans relire la ligne, et sans lui le
    # champ n'était renseigné que pour les tests.
    assert modification.chauffeur_id == chauffeur_id
    assert modification.genre is pull.Genre.DEPLACEE
    assert modification.ancien_debut == DEBUT
    assert modification.debut == decale


@respx.mock
async def test_une_suppression_par_le_chauffeur_est_detectee(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """`showDeleted` sert à cela : sans lui, l'événement disparaîtrait de la
    réponse et le backend croirait le planning intact."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        evenement="taxi1",
        empreinte=push.empreinte_de(DEBUT, FIN),
    )
    simuler_la_liste(page(evenement_google("taxi1", statut="cancelled")))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert len(relecture.modifications) == 1
    assert relecture.modifications[0].genre is pull.Genre.SUPPRIMEE
    assert relecture.modifications[0].course_id == course_id


@respx.mock
async def test_notre_propre_suppression_n_est_pas_une_modification(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'autre moitié du filtrage, et elle passe par un autre chemin.

    En annulant, le pont retire l'identifiant d'événement **de la course** :
    la retrouver par cette colonne ne marche donc plus au moment précis où il
    faut reconnaître notre suppression. C'est l'identifiant calculé qui sauve
    le rapprochement — sans lui, chaque annulation reviendrait comme une
    modification du chauffeur, sur une course déjà annulée.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes, chauffeur_id, statut=StatutCourse.ANNULEE
    )
    simuler_la_liste(page(evenement_google(f"taxi{course_id}", statut="cancelled")))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []
    assert relecture.echos == 1


@respx.mock
async def test_un_evenement_passe_en_journee_entiere_est_signale(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Il n'a plus d'heure : le pont ne sait pas le lire, et le dit.

    L'ignorer laisserait le chauffeur croire qu'il a changé quelque chose,
    pendant que le planning garde l'ancienne heure — et il se présenterait au
    mauvais moment en toute bonne foi.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        evenement="taxi1",
        empreinte=push.empreinte_de(DEBUT, FIN),
    )
    simuler_la_liste(page(evenement_google("taxi1", journee_entiere=True)))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert len(relecture.modifications) == 1
    assert relecture.modifications[0].genre is pull.Genre.ILLISIBLE
    assert relecture.modifications[0].debut is None


@respx.mock
async def test_un_evenement_etranger_est_compte_sans_etre_traite(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur a créé un rendez-vous à lui dans l'agenda dédié.

    Ce n'est pas une course : le backend est la source de vérité, et il n'a rien
    à adopter d'un événement qu'il n'a pas posé. Le compter le rend visible sans
    lui donner de suite.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    simuler_la_liste(page(evenement_google("dentiste-du-mardi")))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []
    assert relecture.echos == 0
    assert relecture.etrangers == 1


# --- L'incrémental ------------------------------------------------------------


@respx.mock
async def test_le_premier_balayage_est_borne_et_rend_un_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans jeton, on borne : relire un agenda entier chercherait des courses là
    où il n'y en a pas, et paierait le quota pour rien."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    routes = simuler_la_liste(page(jeton="sync-1"))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.balayage_complet is True
    envoyes = dict(routes.calls.last.request.url.params)
    assert "syncToken" not in envoyes
    assert envoyes["showDeleted"] == "true"
    assert "timeMin" in envoyes and "timeMax" in envoyes
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-1"


@respx.mock
async def test_la_relecture_suivante_repart_du_jeton_et_de_lui_seul(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Google refuse `syncToken` accompagné de bornes de temps.

    Les redonner rend une erreur qui ressemble à un jeton invalide : la
    relecture retomberait sur un balayage complet à chaque passage, et
    « incrémentale » ne voudrait plus rien dire — sans que rien ne le signale,
    puisque les modifications, elles, continueraient de remonter.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, jeton_sync="sync-1")
    poser_un_jeton(chauffeur_id, reglage)
    routes = simuler_la_liste(page(jeton="sync-2"))

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.balayage_complet is False
    envoyes = dict(routes.calls.last.request.url.params)
    assert envoyes["syncToken"] == "sync-1"
    assert "timeMin" not in envoyes
    assert "timeMax" not in envoyes
    # `showDeleted` doit survivre au passage à l'incrémental : c'est lui qui
    # fait remonter les événements que le chauffeur efface, et il est déclaré
    # dans deux dictionnaires de paramètres, donc oubliable dans un seul.
    assert envoyes["showDeleted"] == "true"
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


@respx.mock
async def test_un_jeton_perime_fait_reprendre_par_un_balayage_complet(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Google répond 410 quand le jeton est trop vieux : ce n'est pas une panne.

    Sans cette reprise, la synchronisation de ce chauffeur s'arrêterait pour de
    bon sur une erreur que personne ne lit, et ses déplacements ne
    remonteraient plus jamais.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, jeton_sync="sync-perime")
    poser_un_jeton(chauffeur_id, reglage)
    routes = respx.get(url__startswith=URL_EVENEMENTS).mock(
        side_effect=[
            httpx.Response(410, json={}),
            httpx.Response(200, json=page(jeton="sync-neuf")),
        ]
    )

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.balayage_complet is True
    assert routes.call_count == 2
    assert "timeMin" in dict(routes.calls.last.request.url.params)
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-neuf"


@respx.mock
async def test_la_pagination_est_suivie_jusqu_au_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Google rend `nextSyncToken` sur la dernière page, et lui seul.

    S'arrêter à la première laisserait les modifications des pages suivantes
    invisibles, et mémoriserait un jeton qui les déclarerait déjà vues.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(
        sessions_independantes,
        chauffeur_id,
        evenement="taxi1",
        empreinte=push.empreinte_de(DEBUT, FIN),
    )
    decale = DEBUT + timedelta(minutes=30)
    routes = simuler_la_liste(
        page(jeton=None, page_suivante="page-2"),
        page(
            evenement_google(
                "taxi1", debut=decale, fin=decale + timedelta(seconds=DUREE_S)
            ),
            jeton="sync-2",
        ),
    )

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert routes.call_count == 2
    assert dict(routes.calls.last.request.url.params)["pageToken"] == "page-2"
    assert len(relecture.modifications) == 1
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


@respx.mock
async def test_un_balayage_sans_jeton_rendu_ne_memorise_rien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Mémoriser un jeton absent effacerait celui qu'on avait.

    La relecture suivante repartirait alors d'un balayage complet — coûteux
    mais correct — au lieu de reprendre où celle-ci s'est arrêtée. Garder
    l'ancien est le seul choix qui ne perd rien.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, jeton_sync="sync-1")
    poser_un_jeton(chauffeur_id, reglage)
    simuler_la_liste(page(jeton=None))

    await pull.relire_un_agenda(sessions_independantes, chauffeur_id, settings=reglage)

    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-1"


# --- Quand il n'y a rien à relire ---------------------------------------------


@respx.mock
async def test_un_chauffeur_sans_agenda_n_est_pas_relu(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Aucune route n'est déclarée : un appel sortant ferait échouer le test."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, calendrier=None)
    poser_un_jeton(chauffeur_id, reglage)

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []
    assert relecture.echos == 0


@respx.mock
async def test_un_chauffeur_sans_autorisation_n_est_pas_relu(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'agenda est connu, le jeton non : rien à relire, et rien d'alarmant."""
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []


@respx.mock
async def test_l_echec_d_un_agenda_n_arrete_pas_les_autres(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un chauffeur dont le jeton est révoqué ne doit pas priver les autres.

    Sans cette garde, la relecture s'arrêterait au premier agenda en défaut, et
    la synchronisation entière tomberait sur le compte d'un seul chauffeur.
    """
    autre = "c_autre@group.calendar.google.com"
    reglage = reglages(tmp_path)
    karim = await un_chauffeur(sessions_independantes, "Karim", calendrier=AGENDA_ID)
    sonia = await un_chauffeur(sessions_independantes, "Sonia", calendrier=autre)
    poser_un_jeton(karim, reglage)
    poser_un_jeton(sonia, reglage)
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(403, json={})
    )
    simuler_la_liste(
        page(jeton="sync-2"),
        url=f"{agenda.URL_CALENDRIERS}/{autre.replace('@', '%40')}/events",
    )

    relectures = await pull.relire_les_agendas(sessions_independantes, settings=reglage)

    assert [relecture.chauffeur_id for relecture in relectures] == [sonia]
    assert await jeton_memorise(sessions_independantes, sonia) == "sync-2"


@respx.mock
async def test_un_agenda_supprime_n_arrete_pas_la_relecture_des_autres(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le chauffeur a supprimé l'agenda dédié depuis son compte Google.

    Google rend alors 404 sur `events.list`, et l'absence est tolérée à
    l'appel — donc traduite en exception interne du pont, qui n'appartient pas
    à la famille `GoogleError`. Elle traversait `relire_un_agenda` sans être
    vue, échappait au filet de `relire_les_agendas`, et arrêtait la boucle sur
    le premier chauffeur : **les autres n'étaient plus jamais relus**, à cette
    passe comme à toutes les suivantes. Seule une ligne « passe de relecture en
    échec » en témoignait.

    L'agenda absent est une réponse, pas une panne : on le journalise, on rend
    une relecture vide, et on passe au suivant.
    """
    autre = "c_autre@group.calendar.google.com"
    reglage = reglages(tmp_path)
    karim = await un_chauffeur(sessions_independantes, "Karim", calendrier=AGENDA_ID)
    sonia = await un_chauffeur(sessions_independantes, "Sonia", calendrier=autre)
    poser_un_jeton(karim, reglage)
    poser_un_jeton(sonia, reglage)
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(404, json={})
    )
    simuler_la_liste(
        page(jeton="sync-2"),
        url=f"{agenda.URL_CALENDRIERS}/{autre.replace('@', '%40')}/events",
    )

    relectures = await pull.relire_les_agendas(sessions_independantes, settings=reglage)

    assert [relecture.chauffeur_id for relecture in relectures] == [karim, sonia]
    assert relectures[0].modifications == []
    assert await jeton_memorise(sessions_independantes, sonia) == "sync-2"


@respx.mock
async def test_un_agenda_supprime_ne_perd_pas_son_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Rien n'a été lu : rien ne doit être noté comme vu.

    Écraser le jeton ferait repartir la relecture d'un balayage complet le jour
    où le chauffeur réautorise, et surtout ferait passer pour « déjà traitées »
    des modifications que personne n'a lues.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, jeton_sync="sync-1")
    poser_un_jeton(chauffeur_id, reglage)
    routes = respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(404, json={})
    )

    relecture = await pull.relire_un_agenda(
        sessions_independantes, chauffeur_id, settings=reglage
    )

    assert relecture.modifications == []
    assert relecture.echos == 0
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-1"
    # **Une seule requête.** 404 et 410 arrivaient sous la même exception, si
    # bien qu'un agenda supprimé faisait tenter un balayage complet — une
    # seconde requête vouée au même refus, toutes les quarante-cinq secondes,
    # et un avertissement qui accusait le jeton de synchronisation alors que
    # le jeton n'y était pour rien.
    assert routes.call_count == 1


# --- La relecture périodique ---------------------------------------------------


@respx.mock
async def test_la_boucle_ne_demarre_pas_sans_configuration_google(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le backend tourne sans Google, ce que la story 6.5 exige."""
    pull.demarrer_la_boucle(sessions_independantes, settings=None)
    pull.demarrer_la_boucle(
        sessions_independantes, settings=reglages(tmp_path, google_client_id="")
    )

    assert pull._BOUCLE is None


@respx.mock
async def test_la_boucle_relit_puis_s_arrete_proprement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La relecture périodique, éprouvée sur un tour.

    Un intervalle d'une seconde, le plancher que la configuration accepte :
    c'est ce qui rend ce test lent, et c'est le prix de la seule preuve qu'une
    passe part vraiment toute seule. La boucle attend **avant** de relire, donc
    aucun appel ne part si l'on n'attend pas.
    """
    reglage = reglages(tmp_path, google_sync_interval_s=1)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    relu = asyncio.Event()

    def repondre(_requete: httpx.Request) -> httpx.Response:
        relu.set()
        return httpx.Response(200, json=page(jeton="sync-2"))

    respx.get(url__startswith=URL_EVENEMENTS).mock(side_effect=repondre)

    pull.demarrer_la_boucle(sessions_independantes, settings=reglage)
    try:
        assert not relu.is_set()
        await asyncio.wait_for(relu.wait(), timeout=5)
        # L'événement dit que la **requête** est partie, pas que la passe est
        # finie : le jeton s'écrit après le classement. Arrêter la boucle ici
        # annulait la tâche entre les deux, et le test échouait sur un jeton
        # absent — ce qui n'était pas un défaut du pont mais du test. On attend
        # donc l'effet observable, borné : la mémorisation.
        await asyncio.wait_for(_jusqu_au_jeton(sessions_independantes, chauffeur_id), 5)
    finally:
        await pull.arreter_la_boucle()

    assert pull._BOUCLE is None
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


async def test_aucune_boucle_ne_survit_a_un_test(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage : une boucle oubliée relirait pendant les tests suivants.

    Elle partirait sur des routes qu'ils n'ont pas déclarées, et l'échec se
    lirait à un endroit sans rapport avec sa cause.
    """
    assert pull._BOUCLE is None


def test_l_identifiant_calcule_se_relit_dans_les_deux_sens() -> None:
    """C'est ce rapprochement qui reconnaît nos propres suppressions.

    Un identifiant qui ne suit pas la forme vient du chauffeur et ne désigne
    aucune course : le confondre ferait adopter dans le planning un rendez-vous
    personnel.
    """
    assert pull._course_nommee(push.identifiant_evenement(42)) == 42
    assert pull._course_nommee("dentiste-du-mardi") is None
    assert pull._course_nommee("taxi") is None
    assert pull._course_nommee("taxi12ab") is None
    # **Quatre caractères, puis des chiffres**, et c'est le seul cas qui éprouve
    # le contrôle du préfixe. Mesuré en le retirant : les trois lignes
    # ci-dessus restaient vertes, parce que le reste ne ressemble à un nombre
    # dans aucune d'elles. Celle-ci tombe — « resa2026 » deviendrait la course
    # 2026, et le pont adopterait dans le planning un événement posé par un
    # autre outil.
    assert pull._course_nommee("resa2026") is None
    # `"²".isdigit()` vaut True et `int("²")` lève : sans le contrôle d'ASCII,
    # cette ligne remonterait une `ValueError` qui tuerait la passe entière.
    assert pull._course_nommee("taxi²") is None
