"""Les deux routes du pont, et l'exemption qu'elles imposent au jeton.

Ce qui se vérifie ici n'est pas le flux — `test_google_auth.py` s'en charge —
mais la frontière : qui a le droit d'appeler, ce que lit un chauffeur quand
quelque chose tourne mal, et le fait que la seule route ouverte du dépôt soit
bien celle-là et rien d'autre.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.api import MESSAGE_NON_AUTHENTIFIE, creer_app
from taxi.config import Settings
from taxi.google import agenda, auth, routes
from taxi.models import Chauffeur

MAINTENANT = datetime(2026, 8, 17, 10, 0, tzinfo=UTC)

JETON = "jeton-de-test"
PORTEUR = {"Authorization": f"Bearer {JETON}"}
HOTE_API = "backend.test"
RETOUR = f"http://{HOTE_API}{auth.CHEMIN_RETOUR}"
AGENDA_ID = "c_9f3b@group.calendar.google.com"


@pytest.fixture(autouse=True)
def horloge_figee(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "maintenant", lambda: MAINTENANT)


def reglages(tmp_path: Path, **surcharges: object) -> Settings:
    champs: dict[str, object] = {
        "backend_token": JETON,
        "google_client_id": "client-de-test.apps.googleusercontent.com",
        "google_client_secret": "secret-de-l-application",
        "google_redirect_uri": RETOUR,
        "google_token_dir": tmp_path / "google",
    }
    champs.update(surcharges)
    return Settings.charger(**champs)


@asynccontextmanager
async def ouvrir_api(
    fabrique: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    *,
    porteur: dict[str, str] | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Une application prête à recevoir, cycle de vie déroulé.

    `porteur={}` ouvre un client sans en-tête d'authentification : `httpx`
    **fusionne** les en-têtes de la requête avec ceux du client, donc un
    `headers={}` à l'appel ne retirerait rien.
    """
    app = creer_app(fabrique=fabrique, settings=reglages(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=f"http://{HOTE_API}",
            headers=PORTEUR if porteur is None else porteur,
        ) as appelant:
            yield appelant


def simuler_google(*, agenda_connu: bool = False) -> None:
    """Les trois appels du flux, et l'application laissée joignable."""
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "acces-1",
                "refresh_token": "durable-1",
                "expires_in": 3599,
            },
        )
    )
    respx.post(agenda.URL_CALENDRIERS).mock(
        return_value=httpx.Response(200, json={"id": AGENDA_ID})
    )
    respx.get(url__startswith=f"{agenda.URL_CALENDRIERS}/").mock(
        return_value=httpx.Response(
            200 if agenda_connu else 404, json={"id": AGENDA_ID}
        )
    )
    respx.route(host=HOTE_API).pass_through()


async def un_chauffeur(
    sessions: async_sessionmaker[AsyncSession], nom: str = "Karim"
) -> int:
    async with sessions() as session:
        chauffeur = Chauffeur(nom=nom)
        session.add(chauffeur)
        await session.commit()
        return chauffeur.id


async def demander_un_lien(
    appelant: httpx.AsyncClient, chauffeur_id: int
) -> httpx.Response:
    return await appelant.post(
        routes.CHEMIN_AUTORISATION, json={"chauffeur_id": chauffeur_id}
    )


def etat_de(url: str) -> str:
    return dict(httpx.URL(url).params)["state"]


# --- Qui a le droit d'appeler -------------------------------------------------


async def test_la_route_d_autorisation_exige_le_jeton_de_service(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Elle s'adresse à l'exploitant, donc elle est fermée comme les cinq autres.

    Ouverte, n'importe qui ferait émettre des liens d'autorisation au nom de la
    compagnie et découvrirait au passage combien de chauffeurs elle a.
    """
    async with ouvrir_api(sessions_independantes, tmp_path, porteur={}) as appelant:
        reponse = await demander_un_lien(appelant, 1)

    assert reponse.status_code == 401, reponse.text
    assert reponse.json() == {"message": MESSAGE_NON_AUTHENTIFIE}


async def test_le_retour_de_google_est_la_seule_route_ouverte(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le navigateur du chauffeur ne portera jamais le jeton de service.

    L'y mettre supposerait de le confier au chauffeur, c'est-à-dire de le
    publier. La garde est ailleurs : l'état à usage unique, sans lequel ce
    retour-ci est écarté — ce que montre le 400 plutôt que le 401.
    """
    async with ouvrir_api(sessions_independantes, tmp_path, porteur={}) as appelant:
        reponse = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": "jamais-emis", "code": "peu-importe"}
        )

    assert reponse.status_code == 400, reponse.text
    assert reponse.text == routes.MESSAGE_LIEN_PERIME


async def test_l_exemption_survit_a_un_prefixe_de_proxy(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le middleware précède le routage : il ne voit que le chemin brut.

    Derrière le proxy inverse prévu pour la story 8.1, ce chemin porte le
    préfixe de montage alors que les routes sont déclarées sans lui. Comparé
    tel quel, `/google/callback` serait exempté en local et plus du tout en
    production : le chauffeur consentirait, et le retour de Google se ferait
    refuser par un 401 que rien n'expliquerait — ni le journal de Google, ni
    celui du backend, qui ne verrait qu'un appel sans jeton de plus.
    """
    app = creer_app(fabrique=sessions_independantes, settings=reglages(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, root_path="/api")
        async with httpx.AsyncClient(
            transport=transport, base_url=f"http://{HOTE_API}"
        ) as appelant:
            ouverte = await appelant.get(f"/api{auth.CHEMIN_RETOUR}")
            fermee = await appelant.get("/api/maintenant")

    assert ouverte.status_code == 400, ouverte.text
    # Et le préfixe n'ouvre rien d'autre au passage.
    assert fermee.status_code == 401, fermee.text


async def test_le_document_ne_ferme_pas_une_porte_ouverte(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le schéma dit la vérité sur les deux routes, chacune la sienne.

    La déclaration globale du jeton couvre toute l'API ; sans la surcharge posée
    sur la route de retour, le document annoncerait une porte fermée là où elle
    est ouverte — l'exact symétrique du défaut que `_declarer_le_jeton` corrige.
    """
    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        schema = (await appelant.get("/openapi.json")).json()

    assert schema["paths"][auth.CHEMIN_RETOUR]["get"]["security"] == []
    assert "security" not in schema["paths"][routes.CHEMIN_AUTORISATION]["post"]


# --- Le lien --------------------------------------------------------------


async def test_l_exploitant_obtient_un_lien_et_sa_date_de_peremption(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Sans la péremption, l'exploitant attendrait un chauffeur qui ne peut plus."""
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await demander_un_lien(appelant, chauffeur_id)

    assert reponse.status_code == 200, reponse.text
    rendu = reponse.json()
    assert rendu["url"].startswith(auth.URL_AUTORISATION)
    assert rendu["expire_le"] == (MAINTENANT + auth.DUREE_DEMANDE).isoformat()


async def test_un_chauffeur_inconnu_est_une_faute_de_l_appelant(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """422 et non 500 : la demande est recevable, c'est sa valeur qui ne l'est pas.

    Le détail part au journal ; la réponse ne dit pas combien de chauffeurs
    existent.
    """
    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await demander_un_lien(appelant, 4242)

    assert reponse.status_code == 422, reponse.text


# --- Le retour ------------------------------------------------------------


@respx.mock
async def test_le_retour_conclut_et_nomme_le_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le critère de la story, vu du navigateur du chauffeur.

    La réponse est du texte et non le JSON `Refus` des autres routes : les
    phrases de ce dépôt sont écrites pour être prononcées à un client au
    téléphone, et n'ont aucun sens affichées à un chauffeur qui vient de
    cliquer sur « Autoriser ».
    """
    simuler_google()
    chauffeur_id = await un_chauffeur(sessions_independantes, "Sonia")

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        lien = (await demander_un_lien(appelant, chauffeur_id)).json()["url"]
        reponse = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat_de(lien), "code": "code-1"}
        )

    assert reponse.status_code == 200, reponse.text
    assert reponse.headers["content-type"].startswith("text/plain")
    assert "Sonia" in reponse.text

    async with sessions_independantes() as session:
        chauffeur = await session.get(Chauffeur, chauffeur_id)
        assert chauffeur is not None
        assert chauffeur.calendrier_google == AGENDA_ID
    jeton = json.loads(
        auth.chemin_du_jeton(chauffeur_id, reglages(tmp_path)).read_text(
            encoding="utf-8"
        )
    )
    assert jeton["refresh_token"] == "durable-1"


@respx.mock
async def test_un_chauffeur_qui_refuse_ne_laisse_pas_son_lien_ouvert(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le refus consomme l'état : le lien ne doit pas rester utilisable après.

    Sans cela, un lien dont le chauffeur a refusé l'usage resterait valable un
    quart d'heure pour qui l'a vu passer.
    """
    simuler_google()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        lien = (await demander_un_lien(appelant, chauffeur_id)).json()["url"]
        etat = etat_de(lien)
        refus = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat, "error": "access_denied"}
        )
        apres = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat, "code": "code-1"}
        )

    assert refus.status_code == 400, refus.text
    assert refus.text == routes.MESSAGE_REFUSEE
    assert apres.status_code == 400, apres.text
    assert apres.text == routes.MESSAGE_LIEN_PERIME
    assert not auth.chemin_du_jeton(chauffeur_id, reglages(tmp_path)).exists()


async def test_un_retour_sans_code_ne_promet_rien(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Et surtout pas le 422 générique de la façade.

    Il parlerait de « demande à répéter » à quelqu'un qui vient simplement de
    cliquer, et le message est écrit pour un client au téléphone.
    """
    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        reponse = await appelant.get(auth.CHEMIN_RETOUR)

    assert reponse.status_code == 400, reponse.text
    assert reponse.text == routes.MESSAGE_LIEN_PERIME


@respx.mock
async def test_google_muet_pendant_le_retour_le_dit_sans_accuser_le_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """502 : la panne est en amont, et le chauffeur n'a rien fait de mal.

    Le distinguer du refus compte : la conduite est « réessayer » et non
    « recommencer autrement ».
    """
    respx.post(auth.URL_JETON).mock(return_value=httpx.Response(503, json={}))
    respx.route(host=HOTE_API).pass_through()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        lien = (await demander_un_lien(appelant, chauffeur_id)).json()["url"]
        reponse = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat_de(lien), "code": "code-1"}
        )

    assert reponse.status_code == 502, reponse.text
    assert reponse.text == routes.MESSAGE_GOOGLE_MUET


async def test_une_panne_imprevue_reste_une_page_et_non_du_json(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le disque plein au moment d'écrire le jeton : personne n'a prévu ce cas.

    Sans filet, il remonterait au gestionnaire général de la façade, qui rend
    un JSON dont le message — « Je ne peux pas traiter votre demande pour le
    moment. » — est rédigé pour être lu à voix haute à un client au téléphone.
    Le chauffeur, lui, a un navigateur ouvert. C'est la seule route du dépôt à
    ne pas s'adresser à l'agent vocal, donc la seule où le repli général se
    trompe de destinataire.
    """

    async def disque_plein(*_args: object, **_kwargs: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(auth, "terminer_l_autorisation", disque_plein)
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        lien = (await demander_un_lien(appelant, chauffeur_id)).json()["url"]
        reponse = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat_de(lien), "code": "code-1"}
        )

    assert reponse.status_code == 500, reponse.text
    assert reponse.headers["content-type"].startswith("text/plain")
    assert reponse.text == routes.MESSAGE_PANNE


@respx.mock
async def test_un_pont_non_configure_ne_le_raconte_pas_au_chauffeur(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le nom de la variable absente part au journal, pas à l'écran.

    Le chauffeur n'y peut rien, et une page qui nomme `GOOGLE_CLIENT_SECRET`
    apprend à qui la voit comment le backend est monté.
    """
    respx.post(auth.URL_JETON).mock(
        return_value=httpx.Response(401, json={"error": "invalid_client"})
    )
    respx.route(host=HOTE_API).pass_through()
    chauffeur_id = await un_chauffeur(sessions_independantes)

    async with ouvrir_api(sessions_independantes, tmp_path) as appelant:
        lien = (await demander_un_lien(appelant, chauffeur_id)).json()["url"]
        reponse = await appelant.get(
            auth.CHEMIN_RETOUR, params={"state": etat_de(lien), "code": "code-1"}
        )

    assert reponse.status_code == 500, reponse.text
    assert reponse.text == routes.MESSAGE_PANNE
    assert "GOOGLE_CLIENT" not in reponse.text
