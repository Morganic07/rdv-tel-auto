"""La boucle qui enchaîne relecture et arbitrage.

Elle vivait dans `pull.py` à la story 6.3, tant qu'il n'y avait rien à
arbitrer ; la 6.4 lui a donné un module à elle, seul endroit d'où la relecture
et l'arbitrage se voient sans se connaître.

Ce qui se vérifie ici est le **cycle**, pas ses deux moitiés :
`test_google_pull.py` et `test_google_arbitrage.py` s'en chargent.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import agenda, arbitrage, auth, push, synchronisation
from taxi.models import Chauffeur, Client, Course, StatutCourse

DEBUT = datetime(2026, 6, 3, 16, 0, tzinfo=UTC)
DUREE_S = 600
OSRM = "https://osrm.test"
# La veille des courses : l'arbitrage pose les bornes commerciales, et une
# course datée du passé de la machine serait rejetée pour cette raison-là.
MAINTENANT = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arbitrage, "maintenant", lambda: MAINTENANT)


async def jeton_memorise(
    sessions: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> str | None:
    async with sessions() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        return chauffeur.sync_token_google


AGENDA_ID = "c_9f3b@group.calendar.google.com"
AGENDA_ENCODE = AGENDA_ID.replace("@", "%40")
URL_EVENEMENTS = f"{agenda.URL_CALENDRIERS}/{AGENDA_ENCODE}/events"


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "osrm_base_url": OSRM,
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


async def un_chauffeur(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(nom="Karim", calendrier_google=AGENDA_ID)
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def une_course(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    *,
    debut: datetime = DEBUT,
    evenement: str | None = "taxi1",
    telephone: str = "+33600000001",
    a_jour: bool = True,
    empreinte: str | None = None,
    maj_le: datetime | None = None,
) -> int:
    """Une course posée à la main, en règle avec l'agenda par défaut.

    Les trois derniers paramètres n'existent que pour le rejeu de la story 6.5 :
    il lit l'empreinte pour savoir ce que Google n'a pas reçu, et `maj_le` pour
    laisser à la poussée ordinaire le temps de finir. Les laisser tels quels
    garde toutes les courses de ce fichier hors de son champ, ce qui est voulu :
    ce qui se vérifie ici est l'enchaînement du cycle, pas ses moitiés.

    `empreinte` prime sur `a_jour` et décrit une **autre** version que celle en
    base — celle que Google a reçue en dernier. Elle ne peut pas s'écrire après
    coup : toute mise à jour de la course repousse `maj_le`, ce qui la sortirait
    du champ du rejeu au moment même où on la lui destine.
    """
    async with sessions() as session:
        client = Client(telephone=telephone, prenom="Sonia")
        session.add(client)
        await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur_id,
            depart="12 Rue du Faubourg Saint-Antoine 75012 Paris",
            depart_latitude=48.8517,
            depart_longitude=2.3757,
            destination="Place Louis Armand 75012 Paris",
            destination_latitude=48.8443,
            destination_longitude=2.3743,
            debut=debut,
            duree_trajet_s=DUREE_S,
            statut=StatutCourse.PREVUE,
            evenement_google=evenement,
            empreinte_google=(
                empreinte
                if empreinte is not None
                else push.empreinte_de(debut, debut + timedelta(seconds=DUREE_S))
                if a_jour
                else None
            ),
            **({"maj_le": maj_le} if maj_le is not None else {}),
        )
        session.add(course)
        await session.commit()
        return course.id


async def une_voisine(
    sessions: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> int:
    """Une seconde course du même chauffeur, trois heures plus tard.

    Sa seule raison d'être : **donner à la règle de conflit quelque chose à
    mesurer**. Sans voisine, elle conclut sans appeler OSRM — et un test qui
    croit éprouver une panne d'OSRM n'éprouve alors rien du tout. Mesuré : le
    premier jet de `test_un_report_retient_le_jeton` adoptait tranquillement le
    déplacement pendant qu'OSRM rendait 503.
    """
    return await une_course(
        sessions,
        chauffeur_id,
        debut=DEBUT + timedelta(hours=3),
        evenement="taxi2",
        telephone="+33600000002",
    )


def page(*items: dict[str, Any], jeton: str = "sync-2") -> dict[str, Any]:
    return {"items": list(items), "nextSyncToken": jeton}


def evenement_deplace(vers: datetime) -> dict[str, Any]:
    """L'événement tel que Google le rend après que le chauffeur l'a glissé."""
    return {
        "id": "taxi1",
        "status": "confirmed",
        "start": {"dateTime": vers.isoformat()},
        "end": {"dateTime": (vers + timedelta(seconds=DUREE_S)).isoformat()},
    }


def simuler_osrm() -> None:
    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {"duration": float(DUREE_S), "distance": 2310.4, "legs": []}
                ],
                "waypoints": [{"distance": 36.0}, {"distance": 89.0}],
            },
        )
    )


async def debut_en_base(
    sessions: async_sessionmaker[AsyncSession], course_id: int
) -> datetime:
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        return course.debut


# --- Le cycle complet ---------------------------------------------------------


@respx.mock
async def test_une_passe_relit_puis_arbitre(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le cycle de bout en bout : ce que le chauffeur a fait finit en base.

    C'est ce qu'aucun des deux modules ne prouve seul — la relecture rend des
    modifications que personne n'arbitre, l'arbitrage traite des modifications
    que personne n'a lues. Le trou entre les deux est exactement l'endroit où
    une synchronisation cesse de fonctionner sans qu'un test tombe.
    """
    vers = DEBUT + timedelta(minutes=30)
    simuler_osrm()
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(vers)))
    )
    mise_a_jour = respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(200, json={"id": "taxi1"})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert [rendu.issue for rendu in passe.arbitrages] == [arbitrage.Issue.ADOPTEE]
    assert await debut_en_base(sessions_independantes, course_id) == vers
    assert mise_a_jour.call_count == 1


@respx.mock
async def test_une_passe_sur_un_agenda_conforme_ne_fait_rien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le filtrage de l'écho, vu du cycle : rien à arbitrer, rien à écrire.

    C'est le régime nominal — une passe toutes les quarante-cinq secondes sur
    un agenda que personne n'a touché — et il ne doit produire **aucune**
    écriture, ni en base ni chez Google.
    """
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(DEBUT)))
    )
    ecritures = respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(200, json={"id": "taxi1"})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert passe.arbitrages == []
    assert ecritures.call_count == 0
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_une_passe_conclue_fait_avancer_le_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le jeton s'écrit ici, et pas à la fin de la relecture.

    Il veut dire « tout ce qui précède est traité » : seule la passe complète
    peut l'affirmer.
    """
    vers = DEBUT + timedelta(minutes=15)
    simuler_osrm()
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(vers)))
    )
    respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(200, json={"id": "taxi1"})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(sessions_independantes, chauffeur_id)

    await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


@respx.mock
async def test_un_report_retient_le_jeton_de_synchronisation(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """**Le trou le plus grave du lot, et il ne se voyait sur aucune passe.**

    Une lecture incrémentale ne redonne jamais un événement qui n'a pas rebougé
    depuis le jeton. Écrire ce jeton à la fin de la relecture — ce que la story
    6.3 faisait — revenait donc à déclarer vue une modification que l'arbitrage
    n'avait pas conclue : reportée faute de pouvoir décider, elle n'était pas
    repoussée mais **abandonnée**. La course restait à son heure, l'agenda du
    chauffeur à la sienne, et plus rien ne les rapprochait avant l'expiration
    du jeton par Google.

    Ici OSRM ne répond pas, donc la règle de conflit ne peut pas conclure : le
    jeton doit rester où il est, pour que la passe suivante retrouve la même
    modification.
    """
    vers = DEBUT + timedelta(minutes=15)
    respx.get(url__startswith=f"{OSRM}/route/v1/driving/").mock(
        return_value=httpx.Response(503, json={})
    )
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(vers)))
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)
    await une_voisine(sessions_independantes, chauffeur_id)

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert [rendu.issue for rendu in passe.arbitrages] == [arbitrage.Issue.REPORTEE]
    assert await jeton_memorise(sessions_independantes, chauffeur_id) is None
    assert await debut_en_base(sessions_independantes, course_id) == DEBUT


@respx.mock
async def test_une_modification_qui_echoue_retient_aussi_le_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le même trou par l'autre bout : l'échec avalé par la garde.

    Une modification dont l'arbitrage part en erreur — verrou d'écriture tenu,
    Google muet au moment de reposer l'événement — n'a pas d'issue. Elle est
    journalisée et la passe continue, ce qui est voulu ; mais si le jeton
    avançait quand même, elle serait perdue exactement comme un report.
    """
    vers = DEBUT + timedelta(minutes=15)
    simuler_osrm()
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(vers)))
    )
    # La poussée de fin d'arbitrage échoue : l'erreur du pont remonte, la garde
    # l'attrape, et aucune issue n'est rendue pour cette modification.
    respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        return_value=httpx.Response(503, json={})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    await une_course(sessions_independantes, chauffeur_id)

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert passe.arbitrages == []
    assert await jeton_memorise(sessions_independantes, chauffeur_id) is None


@respx.mock
async def test_une_poussee_ratee_est_rattrapee_a_la_passe_suivante(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Deux passes, et c'est la seule façon de voir ce cas-là.

    Passe 1 : le déplacement est adopté en base, puis la poussée échoue. La
    modification n'a donc pas d'issue, le jeton reste en place — et l'empreinte
    aussi, puisque c'est la poussée qui la note.

    Passe 2 : Google redonne l'événement, qui ne correspond toujours pas à
    l'empreinte. Mais la base a déjà adopté : l'agenda et le planning disent la
    même heure, et il ne reste qu'à noter l'empreinte pour que la relecture
    suivante y voie un écho. **Le motif journalisé doit le dire** — le premier
    jet accusait le chauffeur d'avoir changé une durée, alors qu'il n'avait rien
    touché depuis la passe 1 : c'est notre propre poussée qui avait échoué.
    """
    vers = DEBUT + timedelta(minutes=15)
    simuler_osrm()
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page(evenement_deplace(vers)))
    )
    mise_a_jour = respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        side_effect=[
            httpx.Response(503, json={}),
            httpx.Response(200, json={"id": "taxi1"}),
        ]
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(sessions_independantes, chauffeur_id)

    premiere = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert premiere.arbitrages == []
    assert await debut_en_base(sessions_independantes, course_id) == vers
    assert await jeton_memorise(sessions_independantes, chauffeur_id) is None

    seconde = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    rendus = seconde.arbitrages
    assert [rendu.issue for rendu in rendus] == [arbitrage.Issue.REJETEE]
    assert rendus[0].motif == "l'agenda et le planning disent déjà la même heure"
    assert await debut_en_base(sessions_independantes, course_id) == vers
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"
    assert mise_a_jour.call_count == 2


# --- Le rejeu dans le cycle (story 6.5) ---------------------------------------


@respx.mock
async def test_une_passe_rejoue_avant_de_relire(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La séquence du cycle, telle quelle. Ce qu'elle protège est plus bas.

    Ce test ne dit que l'ordre des deux appels ; c'est
    `test_un_deplacement_fait_sur_une_version_perimee_ne_l_emporte_pas` qui dit
    pourquoi il compte. Les deux sont nécessaires : sans le premier, l'ordre
    n'est constaté qu'indirectement, et un jour où le second changerait de forme
    plus rien ne le retiendrait.

    La course est datée du présent réel, et non de `DEBUT` : la fenêtre du rejeu
    se mesure à l'horloge de la machine, que ce fichier ne fige pas.
    """
    ordre: list[str] = []

    def noter(nom: str, reponse: httpx.Response) -> Any:
        def repondre(requete: httpx.Request) -> httpx.Response:
            ordre.append(nom)
            return reponse

        return repondre

    respx.post(url__startswith=URL_EVENEMENTS).mock(
        side_effect=noter("poussee", httpx.Response(200, json={"id": "taxi9"}))
    )
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        side_effect=noter("relecture", httpx.Response(200, json=page()))
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=4),
        evenement=None,
        a_jour=False,
        maj_le=instant - timedelta(minutes=10),
    )

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert ordre == ["poussee", "relecture"]
    assert passe.rejeu.rejouees == [course_id]
    assert passe.arbitrages == []
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


@respx.mock
async def test_un_deplacement_fait_sur_une_version_perimee_ne_l_emporte_pas(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le cas à trois, et la seule raison qui rende l'ordre du cycle nécessaire.

    La base a bougé — 16 h devient 17 h — sans que Google le reçoive, et le
    chauffeur a déplacé l'événement à 18 h **depuis l'affichage à 16 h**. Son
    geste porte sur une version que la base a déjà remplacée. Relire d'abord le
    ferait arbitrer comme une modification recevable, et le client s'entendrait
    proposer 18 h, une heure que personne ne lui a promise.

    Google est simulé avec sa mémoire, contrairement au reste du fichier : un
    double qui rendrait toujours 18 h, y compris après avoir accepté notre
    écriture, décrirait un service qui n'existe pas — et c'est justement l'effet
    de notre écriture sur la lecture suivante qui est en jeu ici.
    """
    simuler_osrm()
    instant = datetime.now(UTC)
    vu_par_le_chauffeur = instant + timedelta(hours=4)
    tenu_par_la_base = vu_par_le_chauffeur + timedelta(hours=1)
    pose_par_le_chauffeur = vu_par_le_chauffeur + timedelta(hours=2)
    chez_google = {"debut": pose_par_le_chauffeur}

    def ecrire(requete: httpx.Request) -> httpx.Response:
        corps = json.loads(requete.content)
        chez_google["debut"] = datetime.fromisoformat(corps["start"]["dateTime"])
        return httpx.Response(200, json={"id": "taxi1"})

    ecritures = respx.patch(url__startswith=f"{URL_EVENEMENTS}/").mock(
        side_effect=ecrire
    )
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        side_effect=lambda requete: httpx.Response(
            200, json=page(evenement_deplace(chez_google["debut"]))
        )
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=tenu_par_la_base,
        maj_le=instant - timedelta(minutes=10),
        # Ce que Google a reçu en dernier : la version d'avant le déplacement du
        # standard. C'est cet écart avec la base qui rend la course en retard.
        empreinte=push.empreinte_de(
            vu_par_le_chauffeur, vu_par_le_chauffeur + timedelta(seconds=DUREE_S)
        ),
    )

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert passe.rejeu.rejouees == [course_id]
    assert passe.arbitrages == []
    assert await debut_en_base(sessions_independantes, course_id) == tenu_par_la_base
    assert chez_google["debut"] == tenu_par_la_base
    assert ecritures.call_count == 1


@respx.mock
async def test_un_rejeu_interrompu_n_empeche_pas_la_relecture(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le rejeu ne lève rien, et surtout pas de quoi sauter la relecture.

    Un agenda injoignable en écriture peut très bien se relire — Google refuse
    une création pour une raison qui ne concerne pas la lecture, ou la panne
    s'est résorbée entre les deux appels. Lier les deux ferait perdre la
    modification qu'un chauffeur vient de faire, sans que rien ne le dise.
    """
    respx.post(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(503, json={})
    )
    respx.get(url__startswith=URL_EVENEMENTS).mock(
        return_value=httpx.Response(200, json=page())
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    instant = datetime.now(UTC)
    course_id = await une_course(
        sessions_independantes,
        chauffeur_id,
        debut=instant + timedelta(hours=4),
        evenement=None,
        a_jour=False,
        maj_le=instant - timedelta(minutes=10),
    )

    passe = await synchronisation.une_passe(sessions_independantes, settings=reglage)

    assert passe.rejeu.interrompu
    assert passe.rejeu.reportees == [course_id]
    assert await jeton_memorise(sessions_independantes, chauffeur_id) == "sync-2"


# --- La boucle ----------------------------------------------------------------


@respx.mock
async def test_la_boucle_ne_demarre_pas_sans_configuration_google(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le backend tourne sans Google, ce que la story 6.5 exige."""
    synchronisation.demarrer_la_boucle(sessions_independantes, settings=None)
    synchronisation.demarrer_la_boucle(
        sessions_independantes, settings=reglages(tmp_path, google_client_id="")
    )

    assert synchronisation._BOUCLE is None


@respx.mock
async def test_la_boucle_synchronise_puis_s_arrete_proprement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La synchronisation périodique, éprouvée sur un tour.

    Un intervalle d'une seconde, le plancher que la configuration accepte :
    c'est ce qui rend ce test lent, et c'est le prix de la seule preuve qu'une
    passe part vraiment toute seule. La boucle attend **avant** de travailler,
    donc aucun appel ne part si l'on n'attend pas.
    """
    reglage = reglages(tmp_path, google_sync_interval_s=1)
    chauffeur_id = await un_chauffeur(sessions_independantes)
    poser_un_jeton(chauffeur_id, reglage)
    relu = asyncio.Event()

    def repondre(_requete: httpx.Request) -> httpx.Response:
        relu.set()
        return httpx.Response(200, json=page())

    respx.get(url__startswith=URL_EVENEMENTS).mock(side_effect=repondre)

    synchronisation.demarrer_la_boucle(sessions_independantes, settings=reglage)
    try:
        assert not relu.is_set()
        await asyncio.wait_for(relu.wait(), timeout=5)
        await asyncio.wait_for(_jusqu_au_jeton(sessions_independantes, chauffeur_id), 5)
    finally:
        await synchronisation.arreter_la_boucle()

    assert synchronisation._BOUCLE is None


@respx.mock
async def test_une_seconde_boucle_ne_se_lance_pas(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Deux boucles consommeraient le même jeton de synchronisation.

    Chacune verrait la moitié des modifications de l'autre : celle qui arrive
    en second lirait un agenda que la première a déjà déclaré à jour, et les
    déplacements se perdraient un sur deux.
    """
    reglage = reglages(tmp_path, google_sync_interval_s=1)
    synchronisation.demarrer_la_boucle(sessions_independantes, settings=reglage)
    premiere = synchronisation._BOUCLE
    try:
        synchronisation.demarrer_la_boucle(sessions_independantes, settings=reglage)
        assert synchronisation._BOUCLE is premiere
    finally:
        await synchronisation.arreter_la_boucle()


async def test_aucune_boucle_ne_survit_a_un_test(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Montage : une boucle oubliée travaillerait pendant les tests suivants.

    Elle partirait sur des routes qu'ils n'ont pas déclarées, et l'échec se
    lirait à un endroit sans rapport avec sa cause.
    """
    assert synchronisation._BOUCLE is None


async def _jusqu_au_jeton(
    sessions: async_sessionmaker[AsyncSession], chauffeur_id: int
) -> None:
    """Attend l'effet observable d'une passe de fond : le jeton mémorisé.

    Une tâche de fond n'a pas de fin observable ; la boucle d'attente est bornée
    par le `wait_for` de l'appelant, sans quoi un pont muet ferait tourner le
    test indéfiniment au lieu d'échouer.
    """
    while True:
        async with sessions() as session:
            chauffeur = await session.get(Chauffeur, chauffeur_id)
            if chauffeur is not None and chauffeur.sync_token_google:
                return
        await asyncio.sleep(0.01)
