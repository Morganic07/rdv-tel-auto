"""Un lieu nommé par son usage — story 7.6.

Le critère : *« gare de lyon paris » rend « Rue de Lyon 75012 Paris » […] l'agent
relit le libellé de la BAN — voie, code postal, commune —, jamais l'adresse
dictée, et lève l'ambiguïté par une question. Rejoué sur les trois requêtes.*

**Le constat de la story est daté, et il fallait le rejouer avant d'écrire.**
`AVANCEMENT.md` annonce « gare de lyon paris » à 0,74 et `douteuse=False`, contre
« gare du nord » à 0,45 et « tour eiffel » à 0,41, signalées. Rejoué contre la
vraie BAN le 21 août 2026, en prise en charge :

    « gare de lyon paris » → « Rue de Lyon 75012 Paris »                   0,741
    « gare du nord »       → « Rue du Nord 30130 Pont-Saint-Esprit »       0,607
    « tour eiffel »        → « Rue de la Tour Eiffel 59390 Lys-lez-Lannoy » 0,510

Les trois sont désormais **signalées**, les trois sont des `street`, et les
scores ne sont plus ceux qui sont écrits. Ce qui a changé entre-temps est le
seuil propre aux voies, 0,8, posé au lot 4 : c'est lui qui attrape la première,
et le dernier test de ce fichier montre ce qu'on perd en le ramenant à 0,6.

**Ce qui restait ouvert, et que la story 7.6 ferme.** Les trois arrivaient sous
le même motif, `sans_rapport`, dont la question est « je n'ai pas réussi à situer
ça, on reprend par la ville ». C'est vrai de « tour eiffel », dont la réponse est
à Lys-lez-Lannoy. C'est faux de « gare de lyon paris » : la BAN a situé une rue
réelle, à Paris, dans le bon arrondissement, à un kilomètre de la gare. Jeter
cette réponse coûte une des trois tentatives quand une question fermée suffit à
trancher — d'où `voie_incertaine`, et d'où la consigne de relire **le libellé
rendu** plutôt que le lieu que le client a nommé.

Les libellés ci-dessous sont ceux de la mesure, pas des inventions plausibles :
c'est ce qui distingue ce fichier d'un test qui se donnerait raison.
"""

from typing import Any

import httpx
import pytest
import respx

from taxi import adresses
from taxi.adresses import rechercher_adresse
from taxi.config import Settings

BAN = "https://ban.test"
RECHERCHE = f"{BAN}/search/"

# Chaque requête, la réponse mesurée de la BAN, et le motif que le backend en
# tire. Les deux premières tombent entre les seuils — une rue réelle dont on
# n'est pas sûr —, la troisième sous le seuil ordinaire : la BAN a accroché des
# mots, et sa réponse est à jeter.
LIEUX_NOMMES = [
    (
        "gare de lyon paris",
        "Rue de Lyon 75012 Paris",
        0.741,
        adresses.VOIE_INCERTAINE,
    ),
    (
        "gare du nord",
        "Rue du Nord 30130 Pont-Saint-Esprit",
        0.607,
        adresses.VOIE_INCERTAINE,
    ),
    (
        "tour eiffel",
        "Rue de la Tour Eiffel 59390 Lys-lez-Lannoy",
        0.510,
        adresses.SANS_RAPPORT,
    ),
]


def reglages(**surcharges: object) -> Settings:
    champs: dict[str, object] = {"backend_token": "jeton-de-test", "ban_base_url": BAN}
    champs.update(surcharges)
    return Settings.charger(**champs)


def ban_rendant(
    libelle: str, score: float, granularite: str = "street"
) -> dict[str, Any]:
    """Une correspondance BAN, voie par défaut.

    `street` en défaut n'est pas un choix de montage : c'est ce que la mesure a
    rendu pour les trois requêtes de la story. Un lieu nommé n'existe pas dans le
    répertoire ; la BAN le rattache à la voie qui porte son nom, et c'est
    exactement ce qui rend le cas dangereux — une voie est une adresse valable.

    La granularité se paramètre pour le seul test qui balaie la classification
    entière, qui a besoin des trois.
    """
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [2.37, 48.84]},
                "properties": {
                    "label": libelle,
                    "score": score,
                    "postcode": libelle.split()[-2],
                    "city": libelle.split()[-1],
                    "type": granularite,
                },
            }
        ],
    }


@pytest.mark.parametrize(
    ("requete", "libelle", "score", "motif"),
    LIEUX_NOMMES,
    ids=[requete for requete, *_ in LIEUX_NOMMES],
)
@respx.mock
async def test_les_trois_lieux_nommes_sont_signales_avec_leur_motif(
    requete: str, libelle: str, score: float, motif: str
) -> None:
    """Les trois requêtes de la story, rejouées sur leur réponse mesurée.

    Aucune ne doit passer pour sûre : un taxi envoyé rue de Lyon pour quelqu'un
    qui attend gare de Lyon ne le trouvera pas, et personne ne saura pourquoi.

    Le motif compte autant que le signalement, parce que c'est lui qui décide de
    la question posée. Les deux premières valent une question fermée — la rue
    existe, il suffit de demander si c'est la bonne. La troisième ne vaut rien :
    « Rue de la Tour Eiffel » est à Lys-lez-Lannoy, dans le Nord, et la relire au
    client lui ferait perdre un tour pour une réponse qui n'a aucune chance.
    """
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(200, json=ban_rendant(libelle, score))
    )

    trouvee = await rechercher_adresse(
        requete, prise_en_charge=True, settings=reglages()
    )

    # Le motif seul : `douteuse` en dérive, l'asserter en plus n'ajouterait
    # qu'une ligne qu'aucune mutation ne peut tuer.
    assert trouvee.motif_du_doute == motif


@pytest.mark.parametrize(
    ("requete", "libelle", "score", "motif"),
    LIEUX_NOMMES,
    ids=[requete for requete, *_ in LIEUX_NOMMES],
)
@respx.mock
async def test_le_doute_tient_aussi_a_la_destination(
    requete: str, libelle: str, score: float, motif: str
) -> None:
    """Le bout de la course ne change rien à ces trois-là, et c'est le piège.

    `voie_sans_numero` ne vaut qu'au départ — une rue entière n'est pas un point
    où attendre quelqu'un, alors que c'est une destination parfaitement
    acceptable. Le doute des lieux nommés, lui, ne vient pas du bout mais du
    **score** : la rue rendue n'est peut-être pas la bonne, et déposer un client
    rue de Lyon quand il a demandé la gare est la même erreur qu'aller l'y
    chercher.

    Sans ce test, une garde qui ne s'appliquerait qu'à la prise en charge
    passerait inaperçue : tous les autres tests de lieux nommés interrogent un
    départ.
    """
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(200, json=ban_rendant(libelle, score))
    )

    trouvee = await rechercher_adresse(
        requete, prise_en_charge=False, settings=reglages()
    )

    assert trouvee.motif_du_doute == motif


@respx.mock
async def test_c_est_le_libelle_de_la_ban_qui_revient_jamais_la_demande() -> None:
    """La moitié du critère qui porte sur ce que l'agent aura à relire.

    Le prompt lui ordonne de relire le libellé rendu, jamais les mots du client.
    Encore faut-il que le backend lui rende de quoi le faire : s'il lui renvoyait
    la demande — ou un libellé « corrigé » vers elle —, la consigne serait
    inapplicable et la relecture confirmerait la demande par construction.

    « gare de lyon paris » entre, « Rue de Lyon 75012 Paris » sort. Le mot qui
    portait toute la demande — « gare » — a disparu, et c'est lui qui compte : la
    relecture ne peut vérifier quelque chose que si elle dit autre chose que la
    question. « Paris », lui, revient bien, et c'est normal : la commune était
    juste. Le premier jet de cette docstring l'annonçait comme absent aussi, ce
    qui aurait été faux.
    """
    requete, libelle, score, _ = LIEUX_NOMMES[0]
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(200, json=ban_rendant(libelle, score))
    )

    trouvee = await rechercher_adresse(
        requete, prise_en_charge=True, settings=reglages()
    )

    assert trouvee.libelle == libelle
    assert "gare" not in trouvee.libelle.lower()
    # Le code postal est relu à part par l'agent, et il vient de la BAN : c'est
    # lui qui distingue « Rue de Lyon » dans le douzième d'une homonyme ailleurs.
    assert trouvee.code_postal == "75012"


# Toute la classification, relevée à l'exécution sur les deux seuils par défaut
# — 0,6 et 0,8 — et sur les deux bouts de la course. Trois granularités, six
# scores qui encadrent les deux seuils de part et d'autre.
CLASSIFICATION = [
    ("housenumber", 0.55, None, adresses.SANS_RAPPORT),
    ("housenumber", 0.60, None, None),
    ("housenumber", 0.99, None, None),
    ("street", 0.55, None, adresses.SANS_RAPPORT),
    ("street", 0.60, None, adresses.VOIE_INCERTAINE),
    ("street", 0.79, None, adresses.VOIE_INCERTAINE),
    ("street", 0.80, True, adresses.VOIE_SANS_NUMERO),
    ("street", 0.80, False, None),
    ("street", 0.99, True, adresses.VOIE_SANS_NUMERO),
    ("street", 0.99, False, None),
    ("municipality", 0.55, None, adresses.SANS_RAPPORT),
    ("municipality", 0.60, None, adresses.COMMUNE_SEULE),
    ("municipality", 0.99, None, adresses.COMMUNE_SEULE),
]


@pytest.mark.parametrize(("granularite", "score", "bout", "motif"), CLASSIFICATION)
@respx.mock
async def test_la_classification_entiere_tient_ses_deux_seuils(
    granularite: str, score: float, bout: bool | None, motif: str | None
) -> None:
    """La table complète, ligne à ligne : quel motif pour quelle réponse.

    **C'est le garde qui m'a manqué.** La story 7.6 a calculé le motif à côté de
    `douteuse` au lieu d'en dériver, et une voie pouvait porter un motif sans
    être douteuse — l'invariant d'`Adresse` levait alors un `ValueError` qui
    n'est pas dicible, et la façade rendait 500. Les tests d'alors regardaient
    chacun une ligne de cette table ; aucun ne regardait la table.

    Cette divergence-là ne peut plus se former : `douteuse` se dérive du motif.
    Reste ce que ce test seul éprouve, et qui n'a pas changé — que chaque couple
    (granularité, score, bout) produise le bon motif, et non un autre.

    `bout` à `None` veut dire « les deux » : la ligne est rejouée au départ et à
    la destination, et doit rendre la même chose. Seules les deux dernières
    granularités s'en écartent, et elles le disent en nommant leur bout — une rue
    entière est une destination acceptable, jamais un point de prise en charge.

    Les scores encadrent chaque seuil de part et d'autre, 0,60 compris : le seuil
    est le score le plus bas encore **refusé** pour les voies, et le plus bas
    encore **accepté** pour les numéros. Une comparaison retournée en `<=`
    déplacerait ces deux lignes-là et rien d'autre.
    """
    bouts = (True, False) if bout is None else (bout,)
    for prise_en_charge in bouts:
        respx.get(url__startswith=RECHERCHE).mock(
            return_value=httpx.Response(
                200,
                json=ban_rendant("Rue Machin 75012 Paris", score, granularite),
            )
        )
        trouvee = await rechercher_adresse(
            "une adresse quelconque",
            prise_en_charge=prise_en_charge,
            settings=reglages(),
        )
        assert trouvee.motif_du_doute == motif, (
            f"{granularite} à {score}, prise_en_charge={prise_en_charge}"
        )
        # Plus d'assertion sur `douteuse` ici : elle se dérive du motif, donc
        # `douteuse is (motif is not None)` est vrai par construction et ne peut
        # plus rien tuer. C'est le but — la divergence que cette ligne guettait
        # n'est plus représentable.


@respx.mock
async def test_deux_seuils_dans_le_desordre_epargnent_une_adresse_acceptee() -> None:
    """Une adresse que sa propre règle accepte ne se voit pas coller un motif.

    Rien n'ordonne les deux seuils : `Settings` ne les borne qu'à [0, 1], et
    `test_adresses.py` en pose déjà un ordinaire à 0,9, au-dessus de celui des
    voies. Avec ce réglage, une voie à 0,85 en destination passe le seuil qui la
    juge — 0,85 ≥ 0,8 — tout en tombant sous le seuil ordinaire.

    Un motif calculé sur ce seul seuil ordinaire l'annoncerait « sans rapport ».
    C'est le `and sous_le_seuil` de `sans_rapport` qui l'empêche, et c'est lui
    que ce test tient : le retirer rend un motif, donc un doute, sur une adresse
    acceptée.

    **Ce qu'il ne tient plus, et il faut le dire** : à l'écriture de la story
    7.6, la conséquence était un `ValueError` levé par l'invariant d'`Adresse` —
    ni dicible, ni rattrapé par `_lire_reponse` — et la façade rendait 500 là où
    le client attendait une phrase, reproduit sur ces valeurs exactes. `douteuse`
    dérivant désormais du motif, les deux ne peuvent plus diverger et ce 500 n'a
    plus lieu d'être. Le motif faux, lui, resterait faux : l'agent poserait une
    question sur une adresse qui n'a rien de douteux.

    La prise en charge est mise à faux exprès : au départ, `voie_sans_numero`
    rattraperait le cas pour une autre raison et le test passerait sans rien
    éprouver.
    """
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(
            200, json=ban_rendant("Rue de Lyon 75012 Paris", 0.85)
        )
    )

    trouvee = await rechercher_adresse(
        "gare de lyon paris",
        prise_en_charge=False,
        settings=reglages(ban_score_minimum=0.9, ban_score_minimum_voie=0.8),
    )

    assert trouvee.motif_du_doute is None


@respx.mock
async def test_sans_le_seuil_des_voies_la_gare_de_lyon_passerait_sans_bruit() -> None:
    """Ce que le seuil propre aux voies tient, et que rien d'autre ne tiendrait.

    « gare de lyon paris » sort à 0,741 : bien au-dessus du seuil ordinaire de
    0,6, largement sous celui des voies, 0,8. C'est ce second seuil, et lui seul,
    qui la signale.

    Le test le montre en le retirant plutôt qu'en l'affirmant — les deux réglages
    ramenés à la même valeur — et regarde une **destination**, parce que c'est là
    que la garde disparaît entièrement : au départ, `voie_sans_numero` rattraperait
    le cas pour une autre raison, et le test conclurait que le seuil sert encore
    alors qu'il ne sert plus à rien.

    Sans lui, l'agent recevrait « Rue de Lyon 75012 Paris » avec `douteuse` à
    faux, la relirait comme une adresse sûre, et déposerait le client à un
    kilomètre de son train.
    """
    requete, libelle, score, _ = LIEUX_NOMMES[0]
    respx.get(url__startswith=RECHERCHE).mock(
        return_value=httpx.Response(200, json=ban_rendant(libelle, score))
    )

    avec = await rechercher_adresse(requete, prise_en_charge=False, settings=reglages())
    sans = await rechercher_adresse(
        requete,
        prise_en_charge=False,
        settings=reglages(ban_score_minimum_voie=0.6),
    )

    assert avec.motif_du_doute == adresses.VOIE_INCERTAINE
    assert sans.motif_du_doute is None, (
        "le seuil des voies ne sert plus à rien : la réponse est signalée "
        "même sans lui, et ce test ne montre plus ce qu'il annonce"
    )
