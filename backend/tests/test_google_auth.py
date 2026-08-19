"""L'autorisation d'un chauffeur, et ce qu'elle laisse derrière elle.

Trois choses se vérifient ici, et ce sont les trois membres du critère de la
story 6.1 : le chauffeur autorise **une fois**, son jeton est écrit **hors
dépôt** et lisible de lui seul, et un agenda **dédié** lui est associé sans
qu'une seconde autorisation en crée un deuxième.

Aucun appel réseau réel : Google est simulé avec `respx`, comme la BAN et OSRM.
C'est ce que permet le choix d'`httpx` contre `google-api-python-client`, dont
les requêtes seraient parties par `requests` et n'auraient été éprouvées nulle
part — voir la docstring de `taxi.google`.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import agenda, auth
from taxi.google.erreurs import (
    AutorisationIncompleteError,
    AutorisationRefuseeError,
    ChauffeurInconnuError,
    EtatInvalideError,
    GoogleNonConfigureError,
    JetonAbsentError,
    ServiceGoogleIndisponibleError,
)
from taxi.models import Chauffeur

# L'horloge est figée : les durées de vie d'un lien et d'un jeton d'accès se
# comparent à elle, et un test daté de l'horloge de la machine ne dit rien.
MAINTENANT = datetime(2026, 8, 17, 10, 0, tzinfo=UTC)

CLIENT_ID = "client-de-test.apps.googleusercontent.com"
# Nommé, et jamais recopié ailleurs : c'est la valeur dont un test doit pouvoir
# montrer qu'elle n'apparaît ni dans un fichier de jeton, ni dans un journal.
SECRET = "secret-de-l-application"  # pragma: allowlist secret
RETOUR = "http://backend.test/google/callback"

AGENDA_ID = "c_9f3b@group.calendar.google.com"
URL_AGENDA = f"{agenda.URL_CALENDRIERS}/{AGENDA_ID.replace('@', '%40')}"


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fige l'horloge que lisent les états, les jetons et leur expiration."""
    monkeypatch.setattr(auth, "maintenant", lambda: MAINTENANT)


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": "jeton-de-test",
        "google_client_id": CLIENT_ID,
        "google_client_secret": SECRET,
        "google_redirect_uri": RETOUR,
        "google_token_dir": tmp_path / "google",
        "compagnie_timezone": "Europe/Paris",
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


async def un_chauffeur(
    sessions: async_sessionmaker[AsyncSession],
    nom: str = "Karim",
    *,
    calendrier: str | None = None,
) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(nom=nom, calendrier_google=calendrier)
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


def reponse_de_jeton(**surcharges: Any) -> dict[str, Any]:
    """La réponse nominale du point d'entrée des jetons de Google."""
    charge: dict[str, Any] = {
        "access_token": "acces-1",
        "refresh_token": "durable-1",
        "expires_in": 3599,
        "scope": auth.PORTEE,
        "token_type": "Bearer",
    }
    charge.update(surcharges)
    return charge


def simuler_google(
    *,
    jeton: dict[str, Any] | None = None,
    agenda_connu: bool = False,
) -> dict[str, respx.Route]:
    """Les trois appels du flux, et rien d'autre.

    `assert_all_mocked` reste actif : une URL sortante non prévue ici fait
    échouer le test plutôt que de partir sur le réseau.

    Les routes sont rendues pour les tests qui comptent les appels — les
    redemander par un second `respx.post` en poserait de nouvelles, vides, qui
    prendraient le pas sur celles-ci.
    """
    jetons = respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(200, json=jeton or reponse_de_jeton())
    )
    creation = respx.post(agenda.URL_CALENDRIERS).mock(
        return_value=httpx.Response(200, json={"id": AGENDA_ID})
    )
    lecture = respx.get(url__startswith=f"{agenda.URL_CALENDRIERS}/").mock(
        return_value=httpx.Response(
            200 if agenda_connu else 404, json={"id": AGENDA_ID}
        )
    )
    return {"jetons": jetons, "creation": creation, "lecture": lecture}


async def autoriser(
    sessions: async_sessionmaker[AsyncSession],
    chauffeur_id: int,
    reglage: Settings,
    *,
    code: str = "code-de-google",
) -> auth.AutorisationFaite:
    """Le flux complet, du lien émis au retour de Google."""
    async with sessions() as session:
        lien = await auth.preparer_l_autorisation(
            session, chauffeur_id, settings=reglage
        )
    return await auth.terminer_l_autorisation(
        sessions, etat=etat_de(lien.url), code=code, settings=reglage
    )


def etat_de(url: str) -> str:
    """L'état tiré au sort, relu dans l'URL d'autorisation."""
    return dict(httpx.URL(url).params)["state"]


# --- Le lien d'autorisation ---------------------------------------------------


async def test_le_lien_porte_ce_que_google_exige_pour_un_jeton_durable(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """`access_type` et `prompt` ne sont pas décoratifs.

    Sans eux, Google rend un jeton d'accès d'une heure et **aucun** jeton de
    rafraîchissement : le pont marcherait le jour de l'autorisation et
    s'arrêterait le lendemain, sans que rien ne relie la panne à cette étape.
    """
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with sessions_independantes() as session:
        lien = await auth.preparer_l_autorisation(
            session, chauffeur_id, settings=reglage
        )

    url = httpx.URL(lien.url)
    assert str(url).startswith(auth.URL_AUTORISATION)
    parametres = dict(url.params)
    assert parametres["client_id"] == CLIENT_ID
    assert parametres["redirect_uri"] == RETOUR
    assert parametres["response_type"] == "code"
    assert parametres["scope"] == auth.PORTEE
    assert parametres["access_type"] == "offline"
    assert parametres["prompt"] == "consent"
    assert parametres["state"]
    assert lien.expire_le == MAINTENANT + auth.DUREE_DEMANDE


async def test_la_portee_demandee_n_ouvre_pas_l_agenda_personnel(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La portée large donnerait accès aux rendez-vous privés du chauffeur.

    `calendar.app.created` ne donne accès qu'aux agendas créés par cette
    application. Le test fige la constante : la remplacer par
    `.../auth/calendar` est un élargissement silencieux — tout continuerait de
    fonctionner, en donnant au backend la lecture de la vie privée de trois
    personnes.
    """
    assert auth.PORTEE == "https://www.googleapis.com/auth/calendar.app.created"


async def test_un_chauffeur_inconnu_n_obtient_pas_de_lien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le refus tombe avant l'émission, et non après le consentement.

    Un lien émis pour un identifiant qui ne désigne personne échouerait au
    retour de Google — c'est-à-dire une fois que le chauffeur a accepté, au seul
    moment où il ne peut plus rien y faire.
    """
    reglage = reglages(tmp_path)
    async with sessions_independantes() as session:
        with pytest.raises(ChauffeurInconnuError):
            await auth.preparer_l_autorisation(session, 4242, settings=reglage)


async def test_sans_identifiants_google_le_lien_n_est_pas_emis(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Et le refus nomme la variable absente, pas « une erreur de configuration »."""
    reglage = reglages(tmp_path, google_client_id="", google_client_secret="")
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with sessions_independantes() as session:
        with pytest.raises(GoogleNonConfigureError) as refus:
            await auth.preparer_l_autorisation(session, chauffeur_id, settings=reglage)

    assert "GOOGLE_CLIENT_ID" in str(refus.value)
    assert "GOOGLE_CLIENT_SECRET" in str(refus.value)


async def test_un_redirect_uri_qui_ne_mene_nulle_part_est_signale(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mal accordé, le chauffeur consent puis tombe sur une page d'erreur.

    Et le backend n'en sait rien : le retour ne l'atteint jamais, donc son
    journal ne porte aucune trace du défaut. L'avertissement est le seul endroit
    où les deux réglages — celui du dépôt et celui de la console Google — se
    confrontent.
    """
    reglage = reglages(tmp_path, google_redirect_uri="http://backend.test/retour")
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with caplog.at_level(logging.WARNING, logger="taxi.google.auth"):
        async with sessions_independantes() as session:
            await auth.preparer_l_autorisation(session, chauffeur_id, settings=reglage)

    assert "GOOGLE_REDIRECT_URI" in caplog.text


# --- L'état, à usage unique ---------------------------------------------------


@respx.mock
async def test_un_etat_ne_sert_qu_une_fois(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """C'est ce qui empêche de rejouer un retour observé.

    Sans cela, un tiers qui a vu passer une URL de retour la rejouerait — avec
    son propre code — et rattacherait son compte Google au chauffeur.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with sessions_independantes() as session:
        lien = await auth.preparer_l_autorisation(
            session, chauffeur_id, settings=reglage
        )
    etat = etat_de(lien.url)

    await auth.terminer_l_autorisation(
        sessions_independantes, etat=etat, code="code-1", settings=reglage
    )
    with pytest.raises(EtatInvalideError):
        await auth.terminer_l_autorisation(
            sessions_independantes, etat=etat, code="code-2", settings=reglage
        )


@respx.mock
async def test_un_etat_perime_est_refuse(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un lien qui traîne dans un historique ne vaut plus rien un quart d'heure
    plus tard."""
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with sessions_independantes() as session:
        lien = await auth.preparer_l_autorisation(
            session, chauffeur_id, settings=reglage
        )

    plus_tard = MAINTENANT + auth.DUREE_DEMANDE + timedelta(seconds=1)
    monkeypatch.setattr(auth, "maintenant", lambda: plus_tard)
    with pytest.raises(EtatInvalideError):
        await auth.terminer_l_autorisation(
            sessions_independantes,
            etat=etat_de(lien.url),
            code="code-1",
            settings=reglage,
        )


@respx.mock
async def test_un_etat_inconnu_est_refuse_sans_appeler_google(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le refus tombe avant tout appel sortant : rien n'est simulé ici.

    Un `respx.mock` sans route déclarée fait échouer le test à la première
    requête, ce qui est précisément la garantie recherchée — un état inventé ne
    doit pas faire consommer un code chez Google.
    """
    reglage = reglages(tmp_path)
    with pytest.raises(EtatInvalideError):
        await auth.terminer_l_autorisation(
            sessions_independantes, etat="jamais-emis", code="code", settings=reglage
        )


# --- Le jeton, hors dépôt -----------------------------------------------------


@respx.mock
async def test_le_jeton_est_ecrit_hors_depot_et_lisible_du_seul_proprietaire(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Deuxième membre du critère de la story.

    Les droits sont posés explicitement parce que `mkdir` comme `open` subissent
    l'umask du processus : sous un umask permissif, le jeton de rafraîchissement
    d'un chauffeur serait lisible par tout compte de la machine.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    await autoriser(sessions_independantes, chauffeur_id, reglage)

    chemin = auth.chemin_du_jeton(chauffeur_id, reglage)
    assert chemin.exists()
    assert chemin.stat().st_mode & 0o777 == 0o600
    assert chemin.parent.stat().st_mode & 0o777 == 0o700
    ecrit = json.loads(chemin.read_text(encoding="utf-8"))
    assert ecrit["refresh_token"] == "durable-1"
    assert ecrit["chauffeur_id"] == chauffeur_id


@respx.mock
async def test_le_secret_de_l_application_n_entre_pas_dans_le_fichier_de_jeton(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Il vaut pour l'application entière et vit dans la configuration.

    Le recopier dans chaque fichier de jeton ferait d'une rotation de secret un
    ménage silencieux à faire dans autant de fichiers que de chauffeurs — et
    l'oubli ne se verrait qu'à la première écriture ratée, des semaines plus
    tard.
    """
    simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    await autoriser(sessions_independantes, chauffeur_id, reglage)

    contenu = auth.chemin_du_jeton(chauffeur_id, reglage).read_text(encoding="utf-8")
    assert SECRET not in contenu
    assert CLIENT_ID not in contenu


@respx.mock
async def test_l_echange_envoie_le_code_et_l_adresse_de_retour(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Google refuse l'échange si `redirect_uri` diffère de celle du lien."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    await autoriser(sessions_independantes, chauffeur_id, reglage, code="code-99")

    envoye = dict(
        httpx.QueryParams(routes["jetons"].calls.last.request.content.decode())
    )
    assert envoye["code"] == "code-99"
    assert envoye["grant_type"] == "authorization_code"
    assert envoye["redirect_uri"] == RETOUR
    assert envoye["client_id"] == CLIENT_ID
    assert envoye["client_secret"] == SECRET


@respx.mock
async def test_sans_jeton_de_rafraichissement_rien_n_est_ecrit(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un jeton d'accès seul vaut une heure, et le pont mourrait le lendemain.

    Le refus est immédiat, et surtout **rien n'est écrit** : un fichier de jeton
    sans `refresh_token` se relirait comme un jeton valide, et l'échec
    surviendrait à la première poussée, loin de sa cause.
    """
    charge = reponse_de_jeton()
    del charge["refresh_token"]
    simuler_google(jeton=charge)
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(AutorisationIncompleteError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert not auth.chemin_du_jeton(chauffeur_id, reglage).exists()


@respx.mock
@pytest.mark.parametrize(
    ("statut", "erreur", "attendue"),
    [
        (400, "invalid_grant", AutorisationRefuseeError),
        (400, "access_denied", AutorisationRefuseeError),
        (401, "invalid_client", GoogleNonConfigureError),
        (400, "redirect_uri_mismatch", GoogleNonConfigureError),
        (400, "invalid_request", ServiceGoogleIndisponibleError),
        (503, "", ServiceGoogleIndisponibleError),
    ],
)
async def test_un_refus_de_google_se_traduit_par_la_conduite_a_tenir(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    statut: int,
    erreur: str,
    attendue: type[Exception],
) -> None:
    """Trois issues, parce que trois conduites.

    Redemander l'autorisation au chauffeur, corriger le déploiement, ou
    réessayer plus tard : confondues, l'exploitant relancerait un chauffeur pour
    un `client_secret` mal recopié.
    """
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(statut, json={"error": erreur} if erreur else {})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(attendue):
        await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert not auth.chemin_du_jeton(chauffeur_id, reglage).exists()


@respx.mock
async def test_google_injoignable_ne_se_confond_pas_avec_un_refus(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Une coupure réseau n'est pas un consentement retiré."""
    respx.post(auth.URL_JETON).mock(side_effect=httpx.ConnectError("coupé"))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(ServiceGoogleIndisponibleError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)


@respx.mock
async def test_le_secret_ne_part_dans_aucun_journal(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Le corps de la requête porte le `client_secret` et le code de l'appelant.

    C'est le journal d'un échec qui est le plus tentant à remplir, et le plus
    dangereux : il se recopie dans un rapport de bug.
    """
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with caplog.at_level(logging.DEBUG), pytest.raises(AutorisationRefuseeError):
        await autoriser(
            sessions_independantes, chauffeur_id, reglage, code="code-secret"
        )

    assert SECRET not in caplog.text
    assert "code-secret" not in caplog.text


# --- L'agenda dédié -----------------------------------------------------------


@respx.mock
async def test_un_agenda_dedie_est_cree_et_associe_au_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Troisième membre du critère de la story.

    Le fuseau posé est celui de la compagnie : sans lui, Google prend celui du
    compte du chauffeur, et l'affichage — celui qui lui dit quand partir — se
    décale.
    """
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, "Sonia")

    faite = await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert faite.calendrier_id == AGENDA_ID
    assert faite.agenda_cree is True
    assert faite.chauffeur_nom == "Sonia"
    envoye = json.loads(routes["creation"].calls.last.request.content)
    assert envoye["summary"] == "Taxi — Sonia"
    assert envoye["timeZone"] == "Europe/Paris"
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        assert chauffeur.calendrier_google == AGENDA_ID


@respx.mock
async def test_l_agenda_est_cree_avec_le_jeton_qui_vient_d_etre_obtenu(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans quoi la création partirait sans porteur, et Google rendrait 401."""
    routes = simuler_google()
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    await autoriser(sessions_independantes, chauffeur_id, reglage)

    entete = routes["creation"].calls.last.request.headers["authorization"]
    assert entete == "Bearer acces-1"


@respx.mock
async def test_une_seconde_autorisation_ne_cree_pas_un_second_agenda(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """« Autorise une fois » ne veut pas dire « ne peut autoriser qu'une fois ».

    Un chauffeur qui change de téléphone, un jeton révoqué : l'autorisation se
    refait, et elle ne doit pas laisser un second agenda derrière elle — le
    chauffeur verrait deux calendriers dont un seul se remplit.
    """
    routes = simuler_google(agenda_connu=True)
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, calendrier=AGENDA_ID)

    faite = await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert faite.calendrier_id == AGENDA_ID
    assert faite.agenda_cree is False
    assert routes["creation"].call_count == 0
    assert routes["lecture"].calls.last.request.url == httpx.URL(URL_AGENDA)


@respx.mock
async def test_un_agenda_supprime_chez_google_est_recree(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """L'identifiant en base est confronté à Google, jamais cru sur parole.

    Le chauffeur a le droit de supprimer l'agenda depuis son compte. Sans cette
    confrontation, le pont écrirait dans le vide et chaque poussée échouerait
    sur un 404 sans que rien ne dise pourquoi.
    """
    routes = simuler_google(agenda_connu=False)
    routes["creation"].mock(
        return_value=httpx.Response(
            200, json={"id": "c_neuf@group.calendar.google.com"}
        )
    )
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(
        sessions_independantes, calendrier="c_disparu@group.calendar.google.com"
    )

    faite = await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert faite.calendrier_id == "c_neuf@group.calendar.google.com"
    assert faite.agenda_cree is True
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        assert chauffeur.calendrier_google == "c_neuf@group.calendar.google.com"


@respx.mock
async def test_deux_autorisations_de_front_laissent_un_seul_agenda_en_base(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La relecture sous le verrou, et ce qu'elle empêche.

    L'agenda connu est lu hors transaction — il le faut, l'appel à Google est
    dedans et le verrou d'écriture de SQLite ne supporte rien de lent. Reste
    donc une fenêtre : entre cette lecture et l'écriture, une seconde
    autorisation peut aboutir. Sans relecture, la seconde écraserait la
    référence de la première, sur laquelle des courses peuvent déjà être
    posées, et le pont pousserait vers un agenda que le chauffeur ne regarde
    pas.

    La concurrence est reproduite là où elle se produit vraiment : **pendant**
    l'appel réseau, par un concurrent qui écrit en base au moment où Google
    répond. Un test qui se contenterait de préparer la base avant l'appel
    n'éprouverait pas la fenêtre, mais son bord.
    """
    concurrent = "c_concurrent@group.calendar.google.com"
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async def repondre_apres_le_concurrent(requete: httpx.Request) -> httpx.Response:
        async with sessions_independantes() as session:
            chauffeur = await session.get(Chauffeur, chauffeur_id)
            assert chauffeur is not None
            chauffeur.calendrier_google = concurrent
            await session.commit()
        return httpx.Response(200, json={"id": AGENDA_ID})

    routes = simuler_google()
    routes["creation"].mock(side_effect=repondre_apres_le_concurrent)
    reglage = reglages(tmp_path)

    faite = await autoriser(sessions_independantes, chauffeur_id, reglage)

    # Le premier arrivé l'emporte, et c'est lui qui est rendu à la page de fin.
    assert faite.calendrier_id == concurrent
    assert faite.agenda_cree is False
    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        assert chauffeur.calendrier_google == concurrent


@respx.mock
async def test_une_panne_de_google_ne_fait_pas_recreer_un_agenda(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """« Absent » et « injoignable » se ressemblent et n'ont pas la même suite.

    Traiter une coupure comme une absence ferait créer un agenda de plus à
    chaque incident réseau, et le chauffeur finirait avec une pile de
    calendriers vides.
    """
    routes = simuler_google()
    routes["lecture"].mock(return_value=httpx.Response(500, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes, calendrier=AGENDA_ID)

    with pytest.raises(ServiceGoogleIndisponibleError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)

    assert routes["creation"].call_count == 0


@respx.mock
async def test_une_portee_insuffisante_demande_de_redemander_l_autorisation(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """403 : le jeton est bon, ce qu'il permet ne l'est pas.

    La conduite n'est pas « réessayer » mais « refaire autoriser », avec la
    portée attendue — c'est le seul refus que le temps ne répare pas.
    """
    routes = simuler_google()
    routes["creation"].mock(return_value=httpx.Response(403, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(AutorisationRefuseeError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)


@respx.mock
async def test_un_agenda_cree_sans_identifiant_n_est_pas_associe(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Une chaîne vide en base ferait pousser les courses vers nulle part."""
    routes = simuler_google()
    routes["creation"].mock(return_value=httpx.Response(200, json={"summary": "Taxi"}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(ServiceGoogleIndisponibleError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)

    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        assert chauffeur.calendrier_google is None


# --- Le rafraîchissement ------------------------------------------------------


@respx.mock
async def test_un_jeton_encore_valable_ne_declenche_aucun_appel(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le pont ne repaie pas un aller-retour à chaque poussée.

    Aucune route n'est déclarée : un appel sortant ferait échouer le test.
    """
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT + timedelta(hours=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    assert await auth.jeton_acces(1, settings=reglage) == "acces-1"


@respx.mock
async def test_un_jeton_expire_est_rafraichi_et_reecrit(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le jeton durable reste le même : Google n'en renvoie pas à chaque fois.

    Écraser le `refresh_token` par la chaîne vide de la réponse ferait perdre le
    seul objet durable du dispositif, et le pont s'arrêterait à l'expiration
    suivante.
    """
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(
            200, json={"access_token": "acces-2", "expires_in": 3599}
        )
    )
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT - timedelta(seconds=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    assert await auth.jeton_acces(1, settings=reglage) == "acces-2"

    ecrit = json.loads(auth.chemin_du_jeton(1, reglage).read_text(encoding="utf-8"))
    assert ecrit["access_token"] == "acces-2"
    assert ecrit["refresh_token"] == "durable-1"


@respx.mock
async def test_un_jeton_durable_renouvele_par_google_remplace_l_ancien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Google fait tourner ces jetons ; garder l'ancien nous laisserait révoqués."""
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "acces-2",
                "refresh_token": "durable-2",
                "expires_in": 3599,
            },
        )
    )
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT - timedelta(seconds=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    await auth.jeton_acces(1, settings=reglage)

    ecrit = json.loads(auth.chemin_du_jeton(1, reglage).read_text(encoding="utf-8"))
    assert ecrit["refresh_token"] == "durable-2"


@respx.mock
async def test_un_jeton_a_l_echeance_immediate_est_rafraichi_d_avance(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """La marge n'est pas décorative : le jeton doit valoir encore à l'arrivée.

    Un jeton qui expire dans trente secondes est déjà mort pour une requête qui
    met une seconde à partir et une autre à revenir, et le refus tomberait sur
    une poussée plutôt qu'ici.

    **Trente secondes écrites en clair, et non `MARGE_EXPIRATION - 1`.** Avec la
    constante, la valeur glisserait avec la mutation : annuler la marge rendait
    ce jeton expiré pour de bon, le rafraîchissement avait lieu quand même et le
    test restait vert — mesuré, il survivait à `MARGE_EXPIRATION = 0`. C'est le
    piège que les conventions du dépôt nomment, retrouvé ici.
    """
    appels = respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(
            200, json={"access_token": "acces-2", "expires_in": 3599}
        )
    )
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT + timedelta(seconds=30),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    await auth.jeton_acces(1, settings=reglage)

    assert appels.call_count == 1


@respx.mock
async def test_un_jeton_durable_revoque_demande_une_nouvelle_autorisation(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """`invalid_grant` au rafraîchissement : le chauffeur a retiré son accès."""
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT - timedelta(seconds=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    with pytest.raises(AutorisationRefuseeError):
        await auth.jeton_acces(1, settings=reglage)


async def test_sans_autorisation_prealable_le_jeton_manque(tmp_path: Path) -> None:
    """Et le message dit quoi faire, pas « fichier introuvable »."""
    reglage = reglages(tmp_path)
    with pytest.raises(JetonAbsentError):
        await auth.jeton_acces(7, settings=reglage)


async def test_un_fichier_de_jeton_illisible_demande_une_nouvelle_autorisation(
    tmp_path: Path,
) -> None:
    """Deux causes, une seule conduite : repasser par le lien d'autorisation.

    Laisser sortir la `JSONDecodeError` ferait remonter une trace technique là
    où l'exploitant attend une consigne.
    """
    reglage = reglages(tmp_path)
    chemin = auth.chemin_du_jeton(3, reglage)
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_text("ceci n'est pas du JSON", encoding="utf-8")

    with pytest.raises(JetonAbsentError):
        await auth.jeton_acces(3, settings=reglage)


async def test_un_jeton_relu_sans_fuseau_ne_fait_pas_tomber_le_pont(
    tmp_path: Path,
) -> None:
    """Un fichier corrigé à la main peut porter un instant naïf.

    Le comparer à `maintenant()` lèverait `TypeError` au milieu d'un
    rafraîchissement — une panne du pont pour un décalage de virgule.
    """
    reglage = reglages(tmp_path)
    chemin = auth.chemin_du_jeton(4, reglage)
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_text(
        json.dumps(
            {
                "refresh_token": "durable-1",
                "access_token": "acces-1",
                "expire_le": "2026-08-17T11:00:00",
            }
        ),
        encoding="utf-8",
    )

    assert await auth.jeton_acces(4, settings=reglage) == "acces-1"


@respx.mock
async def test_une_reponse_sans_duree_annoncee_ne_fait_pas_confiance_a_l_heure(
    tmp_path: Path,
) -> None:
    """`expires_in` absent : on prend le plancher prudent plutôt que l'éternité.

    Supposer une longue durée ferait garder un jeton mort et échouer toutes les
    poussées suivantes ; le plancher coûte un appel de plus par cinq minutes.
    """
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(200, json={"access_token": "acces-2"})
    )
    reglage = reglages(tmp_path)
    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT - timedelta(seconds=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    await auth.jeton_acces(1, settings=reglage)

    ecrit = json.loads(auth.chemin_du_jeton(1, reglage).read_text(encoding="utf-8"))
    assert ecrit["expire_le"] == (MAINTENANT + auth.DUREE_ACCES_PAR_DEFAUT).isoformat()


async def test_un_temporaire_laisse_par_un_arret_ne_rouvre_pas_les_droits(
    tmp_path: Path,
) -> None:
    """`O_CREAT` ne change pas les droits d'un fichier qui existe déjà.

    Un arrêt au mauvais moment laisse un `.tmp` derrière lui ; s'il traîne avec
    des droits larges, l'écriture suivante le rouvre tel quel et le jeton
    devient lisible par tout compte de la machine — sans que le nom du fichier
    final, lui, ait changé. Le `fchmod` est la seule ligne qui ferme ce cas, et
    c'est le seul test qui le montre.
    """
    reglage = reglages(tmp_path)
    reglage.google_token_dir.mkdir(parents=True, exist_ok=True)
    temporaire = reglage.google_token_dir / "chauffeur-1.json.tmp"
    temporaire.write_text("{}", encoding="utf-8")
    temporaire.chmod(0o666)

    auth._ecrire_le_jeton(
        auth.JetonChauffeur(
            chauffeur_id=1,
            refresh_token="durable-1",
            access_token="acces-1",
            expire_le=MAINTENANT + timedelta(hours=1),
            portee=auth.PORTEE,
        ),
        reglage,
    )

    assert auth.chemin_du_jeton(1, reglage).stat().st_mode & 0o777 == 0o600


@respx.mock
async def test_un_agenda_introuvable_a_la_creation_reste_une_panne(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Un 404 ne veut pas dire la même chose selon ce qu'on demandait.

    Sur une lecture, il dit que l'agenda n'est plus là — une réponse. Sur une
    création, il dit que la requête est partie quelque part où l'on ne comprend
    pas ce qu'elle demande. Confondre les deux ferait sortir du module une
    exception interne que personne n'attrape, et le retour d'autorisation
    rendrait 500 au lieu de 502.
    """
    routes = simuler_google()
    routes["creation"].mock(return_value=httpx.Response(404, json={}))
    reglage = reglages(tmp_path)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    with pytest.raises(ServiceGoogleIndisponibleError):
        await autoriser(sessions_independantes, chauffeur_id, reglage)


async def test_le_jeton_remplace_ne_laisse_pas_de_fichier_temporaire(
    tmp_path: Path,
) -> None:
    """L'écriture est atomique : un fichier temporaire, puis `os.replace`.

    Écrire en place laisserait, le temps d'un arrêt, un jeton tronqué là où il y
    en avait un bon.
    """
    reglage = reglages(tmp_path)
    for acces in ("acces-1", "acces-2"):
        auth._ecrire_le_jeton(
            auth.JetonChauffeur(
                chauffeur_id=1,
                refresh_token="durable-1",
                access_token=acces,
                expire_le=MAINTENANT + timedelta(hours=1),
                portee=auth.PORTEE,
            ),
            reglage,
        )

    fichiers = sorted(chemin.name for chemin in reglage.google_token_dir.iterdir())
    assert fichiers == ["chauffeur-1.json"]
