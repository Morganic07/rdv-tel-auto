"""La boucle qui tient les agendas et le planning d'accord.

Un cycle, toutes les `GOOGLE_SYNC_INTERVAL_S` secondes : rejouer ce que Google
n'a pas reçu (`rattrapage`), relire les agendas (`pull`), puis arbitrer ce qu'on
y a trouvé (`arbitrage`). Rien d'autre.

**Le rejeu vient en premier**, et l'ordre n'est pas indifférent — mais pas pour
la raison qui vient à l'esprit. Les deux ordres convergent en une passe : sur un
agenda que le chauffeur n'a pas touché, la version périmée porte l'empreinte de
la dernière poussée réussie, donc elle passe pour notre écho quel que soit le
moment où on la lit.

Ce qui les sépare est le cas à trois : la base a bougé sans que Google le
reçoive, **et** le chauffeur a déplacé l'événement de son côté. Il l'a alors
déplacé depuis une version que la base a déjà remplacée — il a vu 10 h, il a
posé 12 h, et la course est passée à 11 h entre-temps. Relire d'abord ferait
arbitrer ce 12 h comme une modification recevable, et le client s'entendrait
proposer une heure que personne ne lui a promise. Rejouer d'abord remet l'agenda
à 11 h, et la lecture qui suit n'y voit plus que notre écho : c'est la base qui
décide, ce que la décision D2 du PLAN dit depuis le début.

**Le prix en est dit ici** : ce déplacement-là est écarté sans un mot. La story
6.4 journalise les rejets qu'elle prononce ; celui-ci n'est pas prononcé, il est
recouvert — le rejeu n'a pas lu l'agenda et ne sait donc pas qu'il écrase
quelque chose. Le savoir coûterait une lecture par course en retard. C'est un
manque, pas un accident, et il ne se voit que dans la fenêtre étroite où une
poussée a échoué et où le chauffeur a touché la même course avant la passe
suivante.

**Ce module existe pour que les autres ne se connaissent pas.** La relecture ne
décide rien — c'est écrit en tête de `pull.py` —, et l'arbitrage a besoin de ce
qu'elle rend. Faire appeler l'un par l'autre aurait donné soit une relecture qui
décide, soit un cycle d'imports ; la boucle est le seul endroit d'où ils se
voient sans se mélanger.

Elle vivait dans `pull.py` à la story 6.3, tant qu'il n'y avait rien à arbitrer.
"""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import arbitrage, pull, rattrapage

_journal = logging.getLogger(__name__)

# La tâche de synchronisation, quand elle tourne. Une seule par processus :
# deux boucles sur le même agenda consommeraient le même jeton de
# synchronisation et se voleraient leurs modifications.
_BOUCLE: asyncio.Task[None] | None = None


@dataclass(frozen=True, slots=True)
class Passe:
    """Ce qu'un cycle a fait, des deux côtés du pont.

    Les deux moitiés voyagent ensemble plutôt que séparément parce qu'une passe
    ne se juge pas sur une seule : un rejeu interrompu et zéro arbitrage se lit
    « Google est en panne », alors que zéro rejeu et zéro arbitrage se lit
    « tout est d'accord ». Rendre les arbitrages seuls, comme avant la story
    6.5, laissait ces deux situations impossibles à distinguer.
    """

    rejeu: rattrapage.Rattrapage
    arbitrages: list[arbitrage.Arbitrage]


def demarrer_la_boucle(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings | None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Lance la synchronisation périodique, si le pont est configuré.

    Même garde que la poussée : sans identifiants Google, il n'y a pas de pont,
    et le backend tourne très bien sans — ce que la story 6.5 exige.
    """
    global _BOUCLE
    if settings is None or not settings.google_client_id.strip():
        return
    if _BOUCLE is not None and not _BOUCLE.done():
        _journal.warning("Google : la synchronisation périodique tourne déjà")
        return
    _BOUCLE = asyncio.create_task(_boucler(fabrique, settings=settings, client=client))


async def arreter_la_boucle() -> None:
    """Arrête la synchronisation et attend qu'elle ait rendu la main.

    **L'annulation peut tomber au milieu d'une passe** — entre les événements
    lus et le jeton mémorisé, ou entre deux arbitrages —, et c'est sans
    conséquence : chaque écriture tient dans sa transaction, donc aucune n'est
    faite à moitié, et la passe suivante repartira de l'ancien jeton. Elle
    relira alors des modifications déjà arbitrées, que l'arbitrage comparera à
    l'état de la base, où elles n'auront plus rien à changer. Perdre du travail
    est ici préférable à en inventer.
    """
    global _BOUCLE
    if _BOUCLE is None:
        return
    tache, _BOUCLE = _BOUCLE, None
    tache.cancel()
    # L'annulation attendue : c'est nous qui venons de la demander. La laisser
    # remonter la ferait apparaître dans l'arrêt du processus, qui n'a rien à en
    # faire — et `suppress` dit cela mieux qu'un `except … pass`, que les
    # conventions du dépôt interdisent par ailleurs.
    with suppress(asyncio.CancelledError):
        await tache


async def une_passe(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> Passe:
    """Un cycle complet : rejouer, relire, puis arbitrer ce qui a été trouvé.

    Publique, et pas seulement appelée par la boucle : c'est par elle qu'un
    exploitant — ou un test — déclenche une synchronisation sans attendre le
    prochain intervalle.

    **Le rejeu ne peut pas empêcher la relecture.** Ses trois issues — repoussé,
    en échec, reporté — sont déjà des conclusions : aucun échec du pont n'en
    sort, pas même quand Google est injoignable, et la relecture qui suit
    échouera alors d'elle-même sur la même panne. Lier les deux ferait qu'un
    agenda supprimé chez un chauffeur empêcherait de lire ceux des autres. Ce
    qui peut en sortir — une base indisponible — arrêterait de toute façon la
    relecture deux lignes plus bas ; l'attraper ici n'avancerait à rien et
    masquerait un vrai défaut.

    **C'est ici que le jeton de synchronisation s'écrit**, et seulement quand
    tout ce que la relecture a trouvé a été arbitré. Le poser plus tôt — à la
    fin de la relecture, comme la story 6.3 le faisait — revenait à déclarer
    vues des modifications que l'arbitrage n'avait pas conclues : une lecture
    incrémentale ne redonne jamais un événement qui n'a pas rebougé depuis le
    jeton, si bien qu'un report était perdu **définitivement**. La course
    restait à son heure, l'agenda du chauffeur à la sienne, et plus rien ne les
    rapprochait avant l'expiration du jeton par Google.

    Ne pas avancer coûte une relecture complète de plus au tour suivant, où les
    modifications déjà traitées reviendront en échos — leur empreinte ayant été
    notée par la poussée. Le seul travail refait est celui qu'on avait laissé
    inachevé.
    """
    rejeu = await rattrapage.rattraper(fabrique, settings=settings, client=client)
    arbitrages: list[arbitrage.Arbitrage] = []
    for relecture in await pull.relire_les_agendas(
        fabrique, settings=settings, client=client
    ):
        rendus = await arbitrage.arbitrer_les_modifications(
            fabrique, relecture.modifications, settings=settings, client=client
        )
        arbitrages.extend(rendus)
        if relecture.prochain_jeton and _tout_est_conclu(relecture, rendus):
            await pull.noter_le_jeton(
                fabrique, relecture.chauffeur_id, relecture.prochain_jeton
            )
    return Passe(rejeu=rejeu, arbitrages=arbitrages)


def _tout_est_conclu(
    relecture: pull.Relecture, arbitrages: list[arbitrage.Arbitrage]
) -> bool:
    """Toutes les modifications lues ont-elles reçu une issue définitive ?

    Deux façons de ne pas l'être, et les deux comptent : un arbitrage **reporté**
    — on n'a pas su décider —, et un arbitrage **absent**, parce que la
    modification a échoué et que la garde l'a journalisée sans rien conclure.
    Dans les deux cas il reste du travail sur cet agenda, et le jeton doit
    rester où il est pour que Google nous redonne l'occasion de le faire.
    """
    if len(arbitrages) != len(relecture.modifications):
        _journal.warning(
            "Google : %d modification(s) du chauffeur %s non arbitrée(s), le "
            "jeton de synchronisation n'avance pas",
            len(relecture.modifications) - len(arbitrages),
            relecture.chauffeur_id,
        )
        return False
    reportes = [
        rendu for rendu in arbitrages if rendu.issue is arbitrage.Issue.REPORTEE
    ]
    if reportes:
        _journal.warning(
            "Google : %d modification(s) du chauffeur %s reportée(s), le jeton "
            "de synchronisation n'avance pas",
            len(reportes),
            relecture.chauffeur_id,
        )
        return False
    return True


async def _boucler(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> None:
    """Enchaîne les passes, à intervalle régulier, jusqu'à l'arrêt.

    **L'attente vient d'abord.** Au démarrage, le pont n'a encore rien poussé et
    l'application finit de se monter ; relire tout de suite ne trouverait rien
    et ferait partir une requête pendant que le cycle de vie s'installe. C'est
    aussi ce qui laisse un test dérouler ce cycle sans qu'aucun appel sortant ne
    parte.

    Aucune erreur ne sort d'ici : une exception laissée s'échapper tuerait la
    tâche, et la synchronisation s'arrêterait pour de bon — en silence, jusqu'au
    prochain redémarrage.
    """
    intervalle = settings.google_sync_interval_s
    while True:
        await asyncio.sleep(intervalle)
        try:
            await une_passe(fabrique, settings=settings, client=client)
        except asyncio.CancelledError:
            raise
        except Exception:
            _journal.exception("Google : passe de synchronisation en échec")
