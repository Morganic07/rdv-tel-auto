"""Adresses normalisées par la Base Adresse Nationale.

La BAN rend une adresse propre, ses coordonnées, un score de confiance et la
granularité de sa réponse. Ces deux derniers champs décident du doute, et il
faut les deux : le score dit la ressemblance à ce qui a été trouvé, la
granularité dit ce qui a été trouvé. Voie non reconnue, la BAN répond par le
centre de la commune avec un score excellent — un doute que le score seul ne
voit pas. C'est ce doute qui donne à l'agent vocal son critère pour décider s'il
confirme l'adresse ou s'il fait préciser, là où une transcription téléphonique
approximative passerait sans bruit.

Les trois issues d'échec sont distinctes parce que l'agent n'en fait pas la même
chose : une demande inexploitable se fait répéter, une adresse inconnue se fait
corriger, une panne se dit au client et s'arrête là.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from taxi.config import Settings, get_settings
from taxi.erreurs import DicibleError
from taxi.trajets import DemandeTrajetInvalideError, Point

_journal = logging.getLogger(__name__)

# Le client patiente au téléphone pendant cet appel : mieux vaut annoncer un
# échec que laisser un silence s'installer.
DELAI_REPONSE_S = 5.0

# La BAN refuse par un 400 les requêtes hors de 3 à 200 caractères. Le minimum
# est verifié ici pour ne pas partir en réseau sur une transcription vide ou
# tronquée ; la borne haute, elle, reste au service, qui porte la règle exacte.
LONGUEUR_MINIMALE_REQUETE = 3

# La BAN dit à quelle granularité elle a répondu, et c'est le seul champ qui le
# dise : le score, lui, mesure la ressemblance à ce qu'elle a trouvé, pas la
# précision de ce qu'elle rend. Voie non reconnue, elle répond par le centre de
# la commune — « Toulouse », type « municipality » — avec un score de 0,95. Sans
# ce contrôle, l'adresse passait pour sûre, l'agent la relisait au client, qui
# confirmait, et le taxi partait au centre géographique de la ville.
GRANULARITES_IMPRECISES = frozenset({"municipality", "locality"})

# La voie, elle, est une adresse — mais pas un point où attendre quelqu'un. La
# BAN la rend sous ce type quand la demande ne portait aucun numéro, et aussi
# quand elle rattache un lieu nommé à la voie qui porte son nom : « gare de
# lyon » devient « Rue de Lyon ». Deux traitements en découlent, et ils sont
# distincts :
#   - un seuil de score plus exigeant, parce que c'est le score qui sépare la
#     bonne voie de la voie rattachée par son nom ;
#   - le doute systématique lorsqu'il s'agit d'un point de prise en charge,
#     parce qu'aucun score ne dira jamais où attendre dans une rue d'un
#     kilomètre.
GRANULARITE_VOIE = "street"

# **Pourquoi l'adresse est douteuse, et non plus seulement qu'elle l'est.**
# Les causes sont calculées et journalisées séparément depuis la story 4.3 —
# trois à l'époque, quatre depuis la 7.6 —, puis réduites à un booléen que
# l'agent reçoit seul. Or elles n'appellent
# pas la même question, et poser la mauvaise est ce qui fait tourner en rond la
# conversation que la story 7.2 doit borner.
#
# Mesuré sur la vraie BAN, en prise en charge :
#   « chez ma soeur »          → « Chemin de Chez la Soeur 74250 Bogève », 0,41
#   « le tabac de la place »   → « Place Bad Abbach 69260 Charbonnières », 0,32
#   « rue de la paix paris »   → « Rue de la Paix 75002 Paris », 0,96
# Les trois sont douteuses. Demander « à quel numéro ? » a un sens pour la
# troisième et aucun pour les deux premières, où la BAN a simplement accroché
# des mots. L'agent ne peut pas faire la différence : il voit le score, mais le
# seuil qui le juge vit dans la configuration, et il diffère selon la
# granularité. C'est donc ici que la distinction se dit.
#
# **Le quatrième motif, et pourquoi la story 7.6 l'a rendu nécessaire.** Un lieu
# nommé par son usage — une gare, un monument — n'existe pas dans la BAN, qui le
# rattache à la voie qui porte son nom. Mesuré le 21 août 2026, en prise en
# charge :
#   « gare de lyon paris »  → « Rue de Lyon 75012 Paris », 0,74
#   « gare du nord »        → « Rue du Nord 30130 Pont-Saint-Esprit », 0,61
#   « tour eiffel »         → « Rue de la Tour Eiffel 59390 Lys-lez-Lannoy », 0,51
# Les trois tombaient sous le seuil des voies, donc toutes en `sans_rapport`,
# dont la question est « je n'ai pas réussi à situer ça, on reprend par la
# ville ». C'est vrai de la troisième, à 0,51 : sous le seuil ordinaire, et à
# Lys-lez-Lannoy. C'est faux des deux premières, qui le passent — la BAN a très
# bien situé quelque chose, une rue réelle, et pour « gare de lyon » dans le bon
# arrondissement, simplement pas ce que le client avait en tête. Jeter cette
# réponse-là coûte une tentative sur trois pour rien, quand une question suffit :
# « j'ai trouvé Rue de Lyon, c'est bien là ? »
#
# **Un `Literal` et non un `str`**, parce que quatre chaînes exactes portent tout
# l'aiguillage du prompt : `sans_rapport` fait reprendre par la ville,
# `commune_seule` fait demander la rue, `voie_incertaine` fait relire le libellé
# et poser une question fermée, `voie_sans_numero` fait demander le numéro. Un
# `str` laisserait passer `« sans-rapport »` avec un tiret — ni `mypy`, ni
# `pydantic`, ni aucun test ne bronchant —, et l'agent ne reconnaîtrait plus
# aucun des cas. Le type publie aussi le domaine dans le schéma OpenAPI et dans
# celui de l'outil MCP : l'agent lit les valeurs possibles au lieu de les
# deviner.
MotifDuDoute = Literal[
    "sans_rapport", "commune_seule", "voie_incertaine", "voie_sans_numero"
]

SANS_RAPPORT: MotifDuDoute = "sans_rapport"
COMMUNE_SEULE: MotifDuDoute = "commune_seule"
VOIE_INCERTAINE: MotifDuDoute = "voie_incertaine"
VOIE_SANS_NUMERO: MotifDuDoute = "voie_sans_numero"

# Ces deux phrases sont lues à voix haute au client. Elles sont posées ici parce
# qu'elles servent chacune à deux endroits : laissées en double, elles finiraient
# par diverger et le client entendrait deux formulations pour un même incident.
MESSAGE_REPETER = "Je n'ai pas bien compris l'adresse, pouvez-vous la répéter ?"
MESSAGE_REPONSE_ILLISIBLE = (
    "Le service d'adresses a répondu quelque chose d'incompréhensible."
)


class AdresseError(DicibleError):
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
    # `None` quand l'adresse n'est pas douteuse. Nommé plutôt que déduit du
    # couple (score, granularité) par l'appelant : cette déduction demande les
    # deux seuils de la configuration, et un agent vocal qui la referait de son
    # côté en aurait une seconde définition, qui divergerait au premier réglage.
    #
    # **Ce champ est le seul à porter le doute**, et c'est ce qui rend l'état
    # incohérent irreprésentable — voir `douteuse` juste en dessous.
    motif_du_doute: MotifDuDoute | None = None

    @property
    def douteuse(self) -> bool:
        """Le doute et son motif sont un seul fait ; ce fait est le motif.

        C'était un champ, et le couple incohérent était refusé à la construction
        par un `__post_init__`. L'invariant tenait, mais il fallait le contrôler,
        le tester, et vivre avec son mode de panne : le contrôle levait une
        `ValueError`, qui n'est pas une `AdresseError` — elle traversait donc
        `_lire_reponse` et faisait rendre 500 à la façade là où le client
        attendait une phrase. Reproduit sur deux seuils posés dans le désordre,
        story 7.6.

        Dériver supprime les quatre d'un coup — l'invariant, son contrôle, son
        test et sa panne —, et personne n'a plus à se demander lequel des deux
        champs fait foi. Ce que la story 7.2 exige de l'agent tient toujours : un
        doute lui arrive avec le motif qui lui dit quelle question poser, faute
        de quoi il retombe sur la seule qu'il connaisse — le numéro —, celle qui
        ne peut pas aboutir.
        """
        return self.motif_du_doute is not None


async def rechercher_adresse(
    requete: str,
    *,
    prise_en_charge: bool = False,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> Adresse:
    """Cherche une adresse française et rend la meilleure correspondance.

    Lève `DemandeAdresseInvalideError` si la demande n'est pas exploitable,
    `AdresseIntrouvableError` si la BAN ne propose rien, et
    `ServiceAdressesIndisponibleError` si elle ne répond pas ou répond de
    travers. Aucune de ces situations ne rend d'adresse approximative : une
    course posée sur une mauvaise adresse est pire qu'une course non posée.

    **`prise_en_charge` dit que cette adresse-ci est celle où le taxi attend.**
    C'est la seule différence entre les deux bouts d'une course, et elle est
    réelle : déposer quelqu'un « place de la République » se conçoit, l'y prendre
    non — la place fait deux cents mètres. Une voie rendue sans numéro devient
    donc douteuse ici, et seulement ici. L'appelant est le seul à savoir lequel
    des deux bouts il demande ; ce drapeau est ce qui le lui fait dire.

    Mesuré sur un appel réel : « douze rue du Faubourg Saint-Antoine » a été
    posé en base sous « Rue du Faubourg Saint-Antoine 75011 Paris », sans le
    numéro et dans le mauvais arrondissement, avec un score de 0,98. Rien dans
    la réponse ne le signalait, et le client a confirmé la relecture.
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

    return _lire_reponse(charge, texte, reglages, prise_en_charge=prise_en_charge)


async def resoudre_les_deux_bouts(
    depart: str,
    destination: str,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[Adresse, Adresse]:
    """Résout les deux adresses d'une course **en parallèle**, départ d'abord.

    **Le client patiente pendant ce temps, et c'est le critère de la story 7.3.**
    Mesuré contre un vrai uvicorn, sur une BAN et un OSRM ralentis à quatre
    secondes — juste sous le délai de garde, donc sans qu'aucun refus ne se
    déclenche —, cache froid des deux côtés :

        résolution à la file    : `/disponibilites` en 16,06 s
        résolution en parallèle : `/disponibilites` en 12,06 s

    Ce que la mise en parallèle gagne est **un délai de garde, soit quatre
    secondes** : les deux adresses ne s'attendent plus. Le reste ne vient pas
    d'ici — c'est le calcul d'itinéraire, qui suit et dont les appels dépendent
    l'un de l'autre. Dire que la route « répond en quatre secondes » serait
    faux, et c'est ce que la première version de cette docstring affirmait :
    elle comparait une mesure à cache chaud à une mesure à cache froid.

    **Les deux chiffres absolus dépendent du planning**, la même route tombant à
    8,03 s sur une base vide — moins de voisines à mesurer, donc moins d'appels
    d'itinéraire. Les quatre secondes gagnées, elles, n'en dépendent pas : elles
    sont mesurées des deux côtés sur le même planning et le même cache.

    Les deux appels sont indépendants — ils ne partagent que le client HTTP, qui
    supporte la concurrence. La BAN en reçoit toujours **deux**, comme avant :
    ce qui change est qu'elle les reçoit en même temps plutôt qu'à la suite. Le
    volume est identique, seule la pointe instantanée double, et elle vaut un
    client au téléphone.

    **Le départ prime sur la destination quand les deux échouent**, et cet ordre
    est celui que la version séquentielle donnait par construction. Il n'est pas
    indifférent : `AdresseIntrouvableError` nomme la requête qu'elle n'a pas
    trouvée, et c'est le départ que le client doit corriger d'abord — un taxi
    part de quelque part avant d'aller quelque part. Sans cette précédence,
    l'adresse nommée dépendrait de laquelle des deux réponses arrive la première,
    c'est-à-dire du hasard du réseau.

    **`prise_en_charge` est posé ici, une fois.** Les trois appelants — les deux
    façades et `reserver` — le répétaient chacun de leur côté, sur le départ et
    jamais sur la destination. Une règle recopiée trois fois est une règle qui
    finit par manquer une fois, et celle-ci décide qu'une voie sans numéro est
    douteuse : l'oublier ferait poser une course au milieu d'une rue.
    """
    reglages = settings or get_settings()
    depart_tache = asyncio.create_task(
        rechercher_adresse(
            depart, prise_en_charge=True, settings=reglages, client=client
        )
    )
    destination_tache = asyncio.create_task(
        rechercher_adresse(destination, settings=reglages, client=client)
    )
    try:
        # **Le départ attendu en premier, et c'est ce qui porte la précédence.**
        # Les deux appels courent déjà — ils sont partis à la création des
        # tâches —, mais le premier `await` décide de l'erreur qui remonte. Rien
        # de plus n'est nécessaire.
        #
        # `asyncio.gather(return_exceptions=True)`, essayé d'abord, attendait la
        # seconde résolution même quand la première avait échoué. Une adresse
        # tronquée par la transcription — deux caractères — est refusée sans
        # toucher au réseau ; le client attendait quand même le délai de garde
        # de l'autre requête, sur une demande dont on savait déjà qu'elle était
        # perdue. C'est le contraire de ce que cette fonction existe pour faire.
        depart_resolu = await depart_tache
        destination_resolue = await destination_tache
    finally:
        # L'échec du départ laisse la destination en vol, et l'annulation du
        # bloc entier les laisse toutes les deux. Sans cette reprise, une tâche
        # abandonnée se signale au ramassage par un « Task exception was never
        # retrieved » sans contexte, longtemps après l'appel qui l'a créée.
        depart_tache.cancel()
        destination_tache.cancel()
        await asyncio.gather(depart_tache, destination_tache, return_exceptions=True)
    return depart_resolu, destination_resolue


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


def _lire_reponse(
    charge: Any, requete: str, reglages: Settings, *, prise_en_charge: bool
) -> Adresse:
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
        libelle = _texte(proprietes, "label")
        # `float(True)` vaut 1.0 : sans ce test, « score: true » passerait pour
        # parfait, et « coordinates: [true, false] » pour une position au large
        # du golfe de Guinée — 1.0 et 0.0 sont deux coordonnées plausibles, que
        # les bornes de `Point` ne peuvent pas rattraper une fois converties.
        for brut in (coordonnees[0], coordonnees[1], proprietes["score"]):
            if isinstance(brut, bool):
                raise TypeError("booléen là où un nombre est attendu")
        # GeoJSON ordonne [longitude, latitude], l'inverse de l'usage courant.
        longitude = float(coordonnees[0])
        latitude = float(coordonnees[1])
        score = float(proprietes["score"])
        code_postal = _texte(proprietes, "postcode")
        ville = _texte(proprietes, "city")
        granularite = _texte(proprietes, "type")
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

    # Un score hors de [0, 1] n'est pas un score, et le comparer au seuil rendrait
    # un verdict au lieu d'un refus. L'encadrement écarte aussi NaN, dont toute
    # comparaison est fausse : « douteuse = NaN < seuil » vaut False, donc une
    # adresse invérifiable passait pour sûre.
    if not 0.0 <= score <= 1.0:
        _journal.warning("BAN : score hors de tout sens (%r) pour %r", score, requete)
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE)

    # Construire le point vaut validation : `Point` porte les bornes, et les
    # réécrire ici en donnerait une seconde définition, qui divergerait au premier
    # resserrement. Le refus est traduit dans la famille des adresses, parce que
    # c'est ici que la donnée entre — laissée à `trajets.py`, l'erreur sortirait
    # sous forme d'erreur de trajet, sur une jambe de repositionnement qui peut
    # appartenir à la course d'un autre client. Et sur un planning vide, personne
    # n'appelle OSRM : la coordonnée n'aurait jamais été regardée.
    try:
        Point(latitude=latitude, longitude=longitude)
    except DemandeTrajetInvalideError as erreur:
        _journal.warning("BAN : coordonnée inexploitable pour %r (%s)", requete, erreur)
        raise ServiceAdressesIndisponibleError(MESSAGE_REPONSE_ILLISIBLE) from erreur

    # Le seuil dépend de la granularité : une voie doit ressembler bien mieux à
    # ce qui a été dicté qu'un numéro, parce que c'est le seul écart qui sépare
    # « place de la République » du « Rue de Lyon » rendu pour « gare de Lyon ».
    voie = granularite == GRANULARITE_VOIE
    seuil = reglages.ban_score_minimum_voie if voie else reglages.ban_score_minimum
    # Strictement inférieur : le seuil est le score le plus bas encore accepté,
    # « en dessous de ce score » dit .env.example.
    sous_le_seuil = score < seuil
    # Le même écart, coupé en deux, parce qu'il recouvrait deux situations qui
    # n'appellent pas la même question. Sous le seuil ordinaire, la BAN a
    # accroché des mots au hasard et sa réponse ne vaut rien. Entre les deux
    # seuils et sur une voie, elle a rendu une rue réelle qui ne correspond
    # peut-être pas : c'est le lieu nommé par son usage, et il se tranche par une
    # question fermée plutôt qu'en repartant de zéro.
    #
    # **Les deux dérivent de `sous_le_seuil`, et ce n'est pas une élégance.**
    # Rien n'ordonne les deux seuils — ils ne sont bornés qu'à [0, 1], et
    # `test_adresses.py` en pose déjà un ordinaire à 0,9, au-dessus de celui des
    # voies. Avec ce réglage, une voie à 0,85 en destination a passé le seuil qui
    # la juge — 0,85 ≥ 0,8 — et serait pourtant « sans rapport » sur le seul
    # seuil ordinaire : un motif, donc un doute, sur une adresse que sa propre
    # règle vient d'accepter. Le `and sous_le_seuil` est ce qui l'empêche.
    #
    # Ce que la conjonction ne fait plus, c'est éviter un 500 : `douteuse` se
    # dérivant du motif, la divergence entre les deux ne peut plus se former, et
    # la `ValueError` qu'elle levait n'existe plus. Le motif faux resterait un
    # motif faux — c'est bien à lui que cette ligne s'adresse.
    sans_rapport = sous_le_seuil and score < reglages.ban_score_minimum
    voie_incertaine = voie and sous_le_seuil and not sans_rapport
    # Une commune ou un lieu-dit ne sont pas des adresses : c'est un centre
    # géographique. La BAN les rend avec un score élevé, donc seul le type les
    # trahit. Le type absent ne fait pas douter — la BAN le rend toujours, et
    # refuser sur son absence casserait sur une réponse par ailleurs valable —
    # mais il est journalisé, comme tout contrôle qu'on renonce à faire.
    imprecise = granularite in GRANULARITES_IMPRECISES
    if not granularite:
        _journal.warning("BAN : correspondance sans type pour %r", requete)

    # Une voie où le taxi doit attendre n'est pas un point de rendez-vous, quel
    # que soit son score : aucun chiffre ne dira où se poster dans une rue.
    voie_sans_numero = voie and prise_en_charge

    # **L'ordre est celui de la question à poser, du plus grossier au plus fin.**
    # Un score sous le seuil ordinaire dit que la BAN a répondu autre chose que
    # ce qu'on lui a dicté : demander le numéro d'une voie qu'elle a inventée
    # n'avance à rien, il faut repartir de la commune. Une commune rendue seule
    # dit qu'il manque la voie. Une voie entre les deux seuils dit qu'on tient
    # peut-être la bonne rue et qu'une question fermée suffit à le savoir — elle
    # passe avant le numéro, parce que demander le numéro d'une rue dont on
    # n'est pas sûr fait confirmer deux fois la même erreur. Une voie sans
    # numéro dit qu'il manque le numéro. Les quatre causes peuvent tomber
    # ensemble ; c'est la plus grossière qui commande, parce que corriger le
    # détail d'une réponse qui n'a rien à voir ne mène nulle part — mesuré sur
    # « chez ma soeur », à la fois hors seuil et voie sans numéro.
    motif_du_doute: MotifDuDoute | None = None
    if sans_rapport:
        motif_du_doute = SANS_RAPPORT
    elif imprecise:
        motif_du_doute = COMMUNE_SEULE
    elif voie_incertaine:
        motif_du_doute = VOIE_INCERTAINE
    elif voie_sans_numero:
        motif_du_doute = VOIE_SANS_NUMERO

    # Pas de `douteuse` calculée ici : elle se lit sur l'adresse, dérivée du
    # motif. La disjonction qui vivait à cette ligne — `sous_le_seuil or
    # imprecise or voie_sans_numero` — reprenait une à une les conditions des
    # quatre branches ci-dessus, et c'est cette reprise qui pouvait diverger.
    if sous_le_seuil:
        _journal.info(
            "BAN : score %.2f sous le seuil %.2f pour %r", score, seuil, requete
        )
    if voie_sans_numero:
        _journal.info(
            "BAN : voie sans numéro pour une prise en charge (%r) pour %r",
            libelle,
            requete,
        )
    if imprecise:
        _journal.info(
            "BAN : %r rendu au niveau %r, pas une adresse précise", requete, granularite
        )
    return Adresse(
        libelle=libelle,
        latitude=latitude,
        longitude=longitude,
        score=score,
        code_postal=code_postal,
        ville=ville,
        motif_du_doute=motif_du_doute,
    )
