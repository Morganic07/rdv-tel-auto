"""Reprise des numéros de client écrits avant leur normalisation.

Depuis la story 4.4, `operations._numero_valide` ramène tout numéro français à
`+33` suivi de neuf chiffres, et c'est sous cette forme que les quatre opérations
cherchent leur client. Les lignes écrites **avant** portent ce que l'appelant
avait dicté — `0639987654`, `06 39 98 76 54` — et deviennent donc introuvables :
`retrouver_courses` ne les rend plus, `deplacer` et `annuler` répondent « je ne
retrouve pas cette course dans le planning », et `reserver` crée un second client
pour le même numéro. Le client s'entend dire qu'il n'a rien réservé.

Rien n'accompagnait ce changement de clé : `db.creer_schema` ne fait qu'un
`create_all`, et le dépôt n'a ni alembic ni répertoire de migrations. Ce module
est la reprise, à lancer une fois par base existante :

    uv run python -m taxi.migration_numeros            # ce qui serait fait
    uv run python -m taxi.migration_numeros --ecrire   # le faire

**Idempotent** : relancé sur une base déjà reprise, il ne trouve rien à faire.
Une base neuve n'en a pas besoin — depuis la 4.4, aucune écriture ne peut plus
créer de ligne non canonique.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.db import creer_sessionmaker, get_engine, transaction_ecriture
from taxi.erreurs import FauteAppelantError
from taxi.models import Client, Course

# Importée plutôt que réécrite, et le souligné est assumé : deux versions de la
# normalisation, c'est exactement le défaut que le point 4 du carnet E1 a corrigé
# ailleurs. Une reprise qui normaliserait autrement que les opérations
# produirait des clés que personne ne cherche.
from taxi.operations import _numero_valide


@dataclass
class Reprise:
    """Ce qu'une passe a trouvé, qu'elle écrive ou non.

    Les quatre familles sont disjointes et couvrent toutes les lignes : leur
    somme vaut le nombre de clients en base, ce qu'un test vérifie. Sans cette
    propriété, un rapport rassurant pourrait cacher des lignes qu'on n'a ni
    reprises ni signalées.
    """

    inchanges: int = 0
    normalises: list[tuple[str, str]] = field(default_factory=list)
    fusionnes: list[tuple[str, str, int]] = field(default_factory=list)
    refuses: list[tuple[str, str]] = field(default_factory=list)

    @property
    def a_faire(self) -> bool:
        return bool(self.normalises or self.fusionnes)


def _grouper(
    clients: list[Client],
) -> tuple[dict[str, list[Client]], list[tuple[str, str]]]:
    """Range chaque client sous son numéro canonique, et met à part les refusés.

    Un numéro que `_numero_valide` rejette — annoncé français sans en avoir la
    forme — n'a pas de canonique à lui donner. On ne devine pas : il est
    signalé et laissé tel quel, ce qui est le seul choix honnête. Deviner
    donnerait à un appelant les courses d'un autre.
    """
    par_canonique: dict[str, list[Client]] = defaultdict(list)
    refuses: list[tuple[str, str]] = []
    for client in clients:
        try:
            par_canonique[_numero_valide(client.telephone)].append(client)
        except FauteAppelantError as refus:
            refuses.append((client.telephone, str(refus)))
    return par_canonique, refuses


async def reprendre(session: AsyncSession, *, ecrire: bool) -> Reprise:
    """Recense — et applique si `ecrire` — la reprise des numéros de client.

    **La fusion est le cas qui demande du soin.** `Client.telephone` est unique :
    si `0639987654` et `+33639987654` coexistent, ce sont deux lignes pour un
    seul client, et leurs courses sont réparties entre les deux. Un simple
    `UPDATE` violerait la contrainte ; les traiter séparément laisserait la
    moitié des courses introuvables. On rattache donc les courses à la ligne la
    plus ancienne — celle de plus petit `id`, qui est aussi la première créée —
    puis on supprime les lignes vidées.

    Le sens du choix : la ligne conservée est celle que le client a le plus de
    chances de reconnaître, et son `prenom` est celui de sa première réservation.
    """
    clients = list((await session.scalars(select(Client))).all())
    par_canonique, refuses = _grouper(clients)
    rapport = Reprise(refuses=refuses)

    for canonique, groupe in par_canonique.items():
        groupe.sort(key=lambda client: client.id)
        garde, doublons = groupe[0], groupe[1:]

        for doublon in doublons:
            courses = await session.scalar(
                select(Course.id).where(Course.client_id == doublon.id).limit(1)
            )
            rapport.fusionnes.append(
                (doublon.telephone, canonique, 0 if courses is None else 1)
            )
            if ecrire:
                await session.execute(
                    update(Course)
                    .where(Course.client_id == doublon.id)
                    .values(client_id=garde.id)
                )
                await session.execute(delete(Client).where(Client.id == doublon.id))

        if garde.telephone == canonique:
            rapport.inchanges += 1
        else:
            rapport.normalises.append((garde.telephone, canonique))
            if ecrire:
                await session.execute(
                    update(Client)
                    .where(Client.id == garde.id)
                    .values(telephone=canonique)
                )

    return rapport


def _dire(rapport: Reprise, *, ecrire: bool) -> None:
    verbe = "repris" if ecrire else "à reprendre"
    print(f"clients déjà canoniques : {rapport.inchanges}")
    for avant, apres in rapport.normalises:
        print(f"  {verbe} : {avant} -> {apres}")
    for avant, apres, avait_des_courses in rapport.fusionnes:
        courses = "avec ses courses" if avait_des_courses else "sans course"
        print(f"  fusion {verbe} : {avant} -> {apres} ({courses})")
    for numero, motif in rapport.refuses:
        print(f"  LAISSÉ TEL QUEL : {numero} — {motif}")
    if not rapport.a_faire and not rapport.refuses:
        print("rien à reprendre : la base est à jour.")
    elif not ecrire and rapport.a_faire:
        print("\nrelancer avec --ecrire pour appliquer.")


async def main() -> None:
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument(
        "--ecrire",
        action="store_true",
        help="appliquer la reprise ; sans ce drapeau, rien n'est écrit.",
    )
    choix = arguments.parse_args()

    engine = get_engine()
    try:
        fabrique = creer_sessionmaker(engine)
        if choix.ecrire:
            # Sous le verrou d'écriture, comme toute écriture du dépôt : une
            # reprise qui s'entrelacerait avec une réservation en cours pourrait
            # déplacer les courses d'un client pendant qu'on lui en ajoute une.
            async with fabrique() as session, transaction_ecriture(session):
                rapport = await reprendre(session, ecrire=True)
        else:
            async with fabrique() as session:
                rapport = await reprendre(session, ecrire=False)
    finally:
        await engine.dispose()
    _dire(rapport, ecrire=choix.ecrire)


if __name__ == "__main__":
    asyncio.run(main())
