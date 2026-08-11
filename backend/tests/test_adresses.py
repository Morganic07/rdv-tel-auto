import logging
from typing import Any
from unittest import mock

import httpx
import pytest
import respx

from taxi.adresses import (
    DELAI_REPONSE_S,
    AdresseIntrouvableError,
    DemandeAdresseInvalideError,
    ServiceAdressesIndisponibleError,
    rechercher_adresse,
)
from taxi.config import Settings

BASE = "https://ban.test"
RECHERCHE = f"{BASE}/search/"
DEMANDE = "12 rue du faubourg saint antoine paris"


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {"backend_token": "jeton-de-test", "ban_base_url": BASE}
    champs.update(surcharges)
    return Settings.charger(**champs)


def correspondance(
    *,
    label: str = "12 Rue du Faubourg Saint-Antoine 75012 Paris",
    score: float = 0.96,
    longitude: float = 2.3757,
    latitude: float = 48.8517,
    postcode: str = "75012",
    city: str = "Paris",
    granularite: str = "housenumber",
) -> dict[str, Any]:
    return {
        "type": "Feature",
        # La BAN suit GeoJSON : [longitude, latitude].
        "geometry": {"type": "Point", "coordinates": [longitude, latitude]},
        "properties": {
            "label": label,
            "score": score,
            "postcode": postcode,
            "city": city,
            # Granularité de la réponse : « housenumber » est une adresse
            # précise, la valeur nominale du service.
            "type": granularite,
        },
    }


def collection(*features: dict[str, Any]) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": list(features)}


@respx.mock
async def test_une_adresse_nette_rend_libelle_coordonnees_et_score() -> None:
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert adresse.libelle == "12 Rue du Faubourg Saint-Antoine 75012 Paris"
    assert adresse.score == 0.96
    assert adresse.code_postal == "75012"
    assert adresse.ville == "Paris"
    assert adresse.douteuse is False


@respx.mock
async def test_les_coordonnees_ne_sont_pas_interverties() -> None:
    """GeoJSON donne [longitude, latitude] ; inverser enverrait le taxi en mer."""
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=collection(correspondance(longitude=2.3757, latitude=48.8517))
        )
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert adresse.latitude == 48.8517
    assert adresse.longitude == 2.3757
    # Une latitude française est toujours largement supérieure à sa longitude :
    # l'assertion tomberait immédiatement sur une interversion.
    assert adresse.latitude > adresse.longitude


@respx.mock
async def test_un_score_sous_le_seuil_est_signale_douteux() -> None:
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance(score=0.31)))
    )

    adresse = await rechercher_adresse(
        "rue saint antoine", settings=reglages(ban_score_minimum=0.6)
    )

    assert adresse.douteuse is True


@respx.mock
async def test_le_seuil_de_doute_vient_de_la_configuration() -> None:
    """Le même score bascule d'un côté ou de l'autre selon BAN_SCORE_MINIMUM."""
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance(score=0.7)))
    )

    tolerant = await rechercher_adresse(
        DEMANDE, settings=reglages(ban_score_minimum=0.6)
    )
    exigeant = await rechercher_adresse(
        DEMANDE, settings=reglages(ban_score_minimum=0.9)
    )

    assert tolerant.douteuse is False
    assert exigeant.douteuse is True


@respx.mock
async def test_aucune_correspondance_leve_une_erreur_qui_cite_la_demande() -> None:
    respx.get(RECHERCHE).mock(return_value=httpx.Response(200, json=collection()))

    with pytest.raises(AdresseIntrouvableError, match="rue du néant"):
        await rechercher_adresse("rue du néant", settings=reglages())


@respx.mock
async def test_la_demande_est_transmise_telle_quelle_a_la_ban() -> None:
    route = respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    await rechercher_adresse(f"  {DEMANDE}  ", settings=reglages())

    params = route.calls.last.request.url.params
    assert params["q"] == DEMANDE  # espaces de bordure retirés
    assert params["limit"] == "1"
    # Une adresse dictée en entier n'est pas une saisie en cours de frappe.
    assert params["autocomplete"] == "0"


@pytest.mark.parametrize("demande", ["", "   ", "ab"])
@respx.mock
async def test_une_demande_inexploitable_ne_declenche_aucun_appel(demande: str) -> None:
    """La BAN refuse en deçà de trois caractères ; inutile d'aller le lui demander."""
    route = respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    with pytest.raises(DemandeAdresseInvalideError, match="répéter"):
        await rechercher_adresse(demande, settings=reglages())

    assert not route.called


@respx.mock
async def test_une_demande_refusee_par_la_ban_n_est_pas_une_panne() -> None:
    """400 : la BAN a lu la demande et l'a jugée inexploitable, elle va bien.

    L'annoncer comme une panne priverait l'agent de son repli « faire répéter »
    et lui ferait dire au client que le service est en carence, à tort.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            400, json={"code": 400, "message": "Failed parsing query"}
        )
    )

    with pytest.raises(DemandeAdresseInvalideError, match="répéter"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_un_quota_depasse_reste_une_indisponibilite() -> None:
    """429 est un 4xx, mais la demande n'y est pour rien : c'est bien une panne."""
    respx.get(RECHERCHE).mock(return_value=httpx.Response(429, json={"code": 429}))

    with pytest.raises(ServiceAdressesIndisponibleError):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_une_erreur_serveur_ne_rend_pas_d_adresse_approximative() -> None:
    """Le corps est parfaitement lisible : seul le statut trahit la panne.

    Avec un corps vide, ce test passerait même sans contrôle du statut — c'est
    `json()` qui échouerait. Il ne prouverait alors rien.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(500, json=collection(correspondance()))
    )

    with pytest.raises(ServiceAdressesIndisponibleError):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_une_panne_ne_se_deguise_pas_en_adresse_introuvable() -> None:
    """503 avec une collection vide : c'est une panne, pas une adresse inconnue.

    Confondre les deux ferait dire à l'agent « je ne trouve pas cette adresse »
    au client, qui répéterait indéfiniment une adresse pourtant valide.
    """
    respx.get(RECHERCHE).mock(return_value=httpx.Response(503, json=collection()))

    with pytest.raises(ServiceAdressesIndisponibleError):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_une_panne_reseau_est_annoncee_et_non_tue() -> None:
    respx.get(RECHERCHE).mock(side_effect=httpx.ConnectError("injoignable"))

    with pytest.raises(ServiceAdressesIndisponibleError, match="ne répond pas"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_un_delai_depasse_est_annonce() -> None:
    respx.get(RECHERCHE).mock(side_effect=httpx.TimeoutException("trop long"))

    with pytest.raises(ServiceAdressesIndisponibleError):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_une_reponse_illisible_est_refusee() -> None:
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200,
            content=b"<html>maintenance</html>",
            headers={"content-type": "text/html"},
        )
    )

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_une_charge_json_sans_features_est_refusee() -> None:
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json={"erreur": "quota"})
    )

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_un_champ_facultatif_nul_ne_devient_pas_la_chaine_none() -> None:
    """La BAN peut rendre postcode et city présents mais nuls.

    `str(None)` donnerait « None », relu tel quel au client puis stocké en base
    à la story 2.2 — une donnée fausse posée sans le moindre bruit.
    """
    sans_commune = correspondance()
    sans_commune["properties"]["postcode"] = None
    sans_commune["properties"]["city"] = None
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(sans_commune))
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert adresse.code_postal == ""
    assert adresse.ville == ""


@respx.mock
async def test_un_libelle_nul_est_refuse() -> None:
    """Le libellé est ce que l'agent relit pour confirmation : sans lui, rien.

    `str(None)` donnerait « None », que l'agent annoncerait au client comme
    l'adresse retenue — le contraire de ce que le score est censé prévenir.
    """
    sans_libelle = correspondance()
    sans_libelle["properties"]["label"] = None
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(sans_libelle))
    )

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@pytest.mark.parametrize(
    ("score", "douteuse"),
    [(0.59, True), (0.6, False), (0.61, False)],
)
@respx.mock
async def test_le_seuil_est_le_dernier_score_encore_accepte(
    score: float, douteuse: bool
) -> None:
    """« En dessous de ce score » (.env.example) : la comparaison est stricte."""
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance(score=score)))
    )

    adresse = await rechercher_adresse(
        DEMANDE, settings=reglages(ban_score_minimum=0.6)
    )

    assert adresse.douteuse is douteuse


@respx.mock
async def test_le_delai_de_reponse_est_impose_a_chaque_appel() -> None:
    """Sans délai explicite, un service qui pend retiendrait la conversation."""
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    async with httpx.AsyncClient() as client:
        with mock.patch.object(client, "get", wraps=client.get) as espion:
            await rechercher_adresse(DEMANDE, settings=reglages(), client=client)

    assert espion.call_args.kwargs["timeout"] == DELAI_REPONSE_S


@respx.mock
async def test_une_correspondance_amputee_est_refusee() -> None:
    """Mieux vaut refuser que poser une course sur une adresse sans coordonnées."""
    ampute = correspondance()
    del ampute["geometry"]
    respx.get(RECHERCHE).mock(return_value=httpx.Response(200, json=collection(ampute)))

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@pytest.mark.parametrize("proprietes", [[], "boum", 3])
@respx.mock
async def test_des_proprietes_qui_ne_sont_pas_un_objet_sont_refusees(
    proprietes: Any,
) -> None:
    """Une erreur hors de la famille AdresseError n'est pas rattrapable par l'agent.

    L'agent vocal ne guette que AdresseError : tout ce qui s'échappe de cette
    famille lui fait lire une trace technique au client, ou raccrocher.
    """
    tordue = correspondance()
    tordue["properties"] = proprietes
    respx.get(RECHERCHE).mock(return_value=httpx.Response(200, json=collection(tordue)))

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@respx.mock
async def test_un_client_fourni_est_bien_celui_qui_appelle() -> None:
    """C'est ce client-là qui doit servir, pas un client jetable créé en interne.

    Compter les requêtes ne prouverait rien : elles partiraient de la même façon
    si l'argument était ignoré. Seul l'espion sur ce client précis le montre.
    """
    route = respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    async with httpx.AsyncClient() as client:
        with mock.patch.object(client, "get", wraps=client.get) as espion:
            premiere = await rechercher_adresse(
                DEMANDE, settings=reglages(), client=client
            )
            seconde = await rechercher_adresse(
                DEMANDE, settings=reglages(), client=client
            )
        assert espion.call_count == 2

    assert route.call_count == 2
    assert premiere == seconde


@respx.mock
async def test_l_url_de_base_vient_de_la_configuration() -> None:
    """Une instance BAN privée doit pouvoir remplacer le service public."""
    respx.get("https://ban-interne.local/search/").mock(
        return_value=httpx.Response(200, json=collection(correspondance()))
    )

    adresse = await rechercher_adresse(
        DEMANDE, settings=reglages(ban_base_url="https://ban-interne.local/")
    )

    assert adresse.ville == "Paris"


# --- Ce que le score ne dit pas ----------------------------------------------


@pytest.mark.parametrize("granularite", ["municipality", "locality"])
@respx.mock
async def test_une_commune_rendue_pour_une_adresse_est_douteuse(
    granularite: str,
) -> None:
    """La BAN dégrade la granularité sans baisser le score.

    Voie non reconnue, elle répond par le centre de la commune avec un score de
    0,96 — le score mesure la ressemblance à ce qu'elle a trouvé, pas la
    précision de ce qu'elle rend. Vérifié avant correction : l'agent relisait
    « Toulouse » au client, qui confirmait, et le taxi partait au centre-ville.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200,
            json=collection(
                correspondance(label="Toulouse", score=0.96, granularite=granularite)
            ),
        )
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert adresse.douteuse


@pytest.mark.parametrize("granularite", ["housenumber", "street"])
@respx.mock
async def test_une_adresse_precise_ne_devient_pas_douteuse(granularite: str) -> None:
    """Une rue sans numéro reste une adresse : le client peut n'avoir dit que ça."""
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=collection(correspondance(granularite=granularite))
        )
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert not adresse.douteuse


@respx.mock
async def test_un_type_absent_ne_fait_pas_douter_mais_se_journalise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La BAN le rend toujours ; refuser sur son absence casserait pour rien.

    C'est le seul contrôle du module qu'on renonce à faire, et il ne l'est pas
    en silence.
    """
    feature = correspondance()
    del feature["properties"]["type"]
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=collection(feature))
    )

    with caplog.at_level(logging.WARNING):
        adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert not adresse.douteuse
    assert "sans type" in caplog.text


def reponse_brute(corps: str) -> httpx.Response:
    """Réponse dont le corps est écrit à la main, non sérialisé par `json.dumps`.

    `json.dumps` refuse NaN et Infinity, mais `json.loads` les accepte sans
    broncher : c'est précisément par là qu'ils entrent, et un test qui passe par
    `json=` ne peut donc pas les reproduire.
    """
    return httpx.Response(
        200, content=corps.encode(), headers={"content-type": "application/json"}
    )


def collection_brute(proprietes: str, coordonnees: str = "[2.3757, 48.8517]") -> str:
    return (
        '{"type": "FeatureCollection", "features": [{"type": "Feature",'
        f'"geometry": {{"type": "Point", "coordinates": {coordonnees}}},'
        f'"properties": {{{proprietes}}}}}]}}'
    )


@pytest.mark.parametrize("litteral", ["NaN", "42.0", "-5.0", "true"])
@respx.mock
async def test_un_score_qui_n_en_est_pas_un_est_refuse(litteral: str) -> None:
    """Comparer NaN au seuil rend False : l'adresse passait pour sûre.

    `float(true)` vaut 1.0, donc un « score: true » passait pour parfait — le
    même piège que `duration` dans trajets.py, traité là-bas et pas ici.
    """
    respx.get(RECHERCHE).mock(
        return_value=reponse_brute(
            collection_brute(f'"label": "12 Rue X", "score": {litteral}')
        )
    )

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


@pytest.mark.parametrize(
    "coordonnees",
    [
        "[1234.5, -999.0]",
        "[NaN, 48.85]",
        "[2.37, Infinity]",
        # Une seule des deux hors bornes : avec les deux fausses à la fois,
        # relâcher une borne laissait l'autre refuser et la mutation passait.
        "[2.37, 95.0]",  # latitude seule
        "[200.0, 48.85]",  # longitude seule
    ],
)
@respx.mock
async def test_une_coordonnee_aberrante_est_refusee_ici(coordonnees: str) -> None:
    """Le diagnostic doit tomber là où la donnée entre.

    `trajets.py` refuserait ces coordonnées, mais sous la forme d'une erreur de
    *trajet*, sur une jambe de repositionnement qui peut appartenir à la course
    d'un autre client — et sur un planning vide, personne n'appelle OSRM : la
    coordonnée n'aurait jamais été regardée.
    """
    respx.get(RECHERCHE).mock(
        return_value=reponse_brute(
            collection_brute('"label": "12 Rue X", "score": 0.96', coordonnees)
        )
    )

    with pytest.raises(ServiceAdressesIndisponibleError, match="incompréhensible"):
        await rechercher_adresse(DEMANDE, settings=reglages())


# --- La voie : un seuil plus haut, et un doute quand on y attend quelqu'un ----
#
# Les scores de ces quatre tests sont relevés sur la vraie BAN le 11 août 2026,
# et non choisis pour arranger les seuils : « place de la republique paris »
# rend une voie à 0,97, « gare de lyon paris » rend « Rue de Lyon » à 0,67.


def voie(label: str, score: float) -> dict[str, Any]:
    return collection(correspondance(label=label, score=score, granularite="street"))


@respx.mock
async def test_une_voie_qui_ressemble_mal_est_douteuse() -> None:
    """« gare de lyon paris » rend « Rue de Lyon » à 0,67, et il faut en douter.

    Sous l'ancien seuil unique de 0,6, ce score passait : le lieu nommé par son
    usage était rattaché à la voie qui porte son nom, sans le moindre signal.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(200, json=voie("Rue de Lyon 75012 Paris", 0.67))
    )

    adresse = await rechercher_adresse("gare de lyon paris", settings=reglages())

    assert adresse.douteuse is True


@respx.mock
async def test_une_voie_qui_ressemble_bien_ne_l_est_pas() -> None:
    """« place de la République » à 0,97 est une destination parfaitement valable.

    Contrepartie du test précédent : durcir le seuil ne doit pas faire douter de
    tout ce qui n'est pas un numéro, sans quoi l'agent réclamerait un code postal
    à chaque appel et la garde deviendrait du bruit.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=voie("Place de la République 75011 Paris", 0.97)
        )
    )

    adresse = await rechercher_adresse(
        "place de la republique paris", settings=reglages()
    )

    assert adresse.douteuse is False


@respx.mock
async def test_un_numero_garde_le_seuil_bas() -> None:
    """Le seuil durci ne vaut que pour la voie, et ce test le tient.

    Sans lui, remonter `ban_score_minimum` au lieu d'ajouter un seuil propre à la
    voie passerait inaperçu : les deux tests précédents seraient verts, et des
    adresses précises mais moyennement ressemblantes deviendraient douteuses.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=collection(correspondance(score=0.7, granularite="housenumber"))
        )
    )

    adresse = await rechercher_adresse(DEMANDE, settings=reglages())

    assert adresse.douteuse is False


@respx.mock
async def test_une_voie_ou_le_taxi_attend_est_douteuse_meme_a_score_parfait() -> None:
    """Le cas mesuré sur un appel réel, et qu'aucun score ne rattrape.

    « douze rue du Faubourg Saint-Antoine » dicté, la BAN rend la voie entière à
    0,98 quand le numéro s'est perdu en route. Le score est excellent : la voie
    correspond. Elle n'est simplement pas un point où attendre quelqu'un — une
    rue d'un kilomètre —, et seul le fait qu'il s'agisse du départ le dit.

    La même adresse en destination reste acceptable : on dépose au bout d'une
    rue, on n'y cherche personne. Une seule chose varie donc entre les deux
    appels, et c'est `prise_en_charge`.
    """
    respx.get(RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=voie("Rue du Faubourg Saint-Antoine 75011 Paris", 0.98)
        )
    )

    depart = await rechercher_adresse(
        DEMANDE, prise_en_charge=True, settings=reglages()
    )
    destination = await rechercher_adresse(DEMANDE, settings=reglages())

    assert depart.douteuse is True
    assert destination.douteuse is False
