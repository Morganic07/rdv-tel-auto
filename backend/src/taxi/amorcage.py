"""Chargement du jeu de chauffeurs de départ."""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.db import creer_schema, creer_sessionmaker, get_engine
from taxi.models import Chauffeur

CHAUFFEURS_INITIAUX: tuple[tuple[str, str], ...] = (
    ("Karim", "+33600000001"),
    ("Sonia", "+33600000002"),
    ("Malik", "+33600000003"),
)


async def amorcer(session: AsyncSession) -> list[Chauffeur]:
    """Crée les chauffeurs manquants et rend la flotte complète.

    Relancer l'amorçage ne duplique rien : un chauffeur déjà en base est repris
    tel quel, ses éventuelles modifications comprises.
    """
    flotte: list[Chauffeur] = []
    for nom, telephone in CHAUFFEURS_INITIAUX:
        chauffeur = await session.scalar(select(Chauffeur).where(Chauffeur.nom == nom))
        if chauffeur is None:
            chauffeur = Chauffeur(nom=nom, telephone=telephone)
            session.add(chauffeur)
        flotte.append(chauffeur)
    await session.flush()
    return flotte


async def main() -> None:
    engine = get_engine()
    try:
        await creer_schema(engine)
        async with creer_sessionmaker(engine)() as session:
            flotte = await amorcer(session)
            await session.commit()
            noms = ", ".join(chauffeur.nom for chauffeur in flotte)
    finally:
        await engine.dispose()
    print(f"Flotte en base : {noms}")


if __name__ == "__main__":
    asyncio.run(main())
