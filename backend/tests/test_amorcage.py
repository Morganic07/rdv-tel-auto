import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.amorcage import CHAUFFEURS_INITIAUX, amorcer, main
from taxi.models import Chauffeur


async def test_amorcage_charge_la_flotte(session: AsyncSession) -> None:
    flotte = await amorcer(session)
    await session.commit()

    assert len(flotte) == 3
    noms = set(await session.scalars(select(Chauffeur.nom)))
    assert noms == {nom for nom, _ in CHAUFFEURS_INITIAUX}
    assert all(chauffeur.actif for chauffeur in flotte)


async def test_amorcage_relance_ne_duplique_rien(session: AsyncSession) -> None:
    await amorcer(session)
    await session.commit()
    await amorcer(session)
    await session.commit()

    assert await session.scalar(select(func.count()).select_from(Chauffeur)) == 3


async def test_la_commande_charge_la_flotte_dans_le_fichier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Le chemin complet de `python -m taxi.amorcage`, base fichier comprise."""
    base = tmp_path / "data" / "taxi.db"
    monkeypatch.setenv("BACKEND_TOKEN", "jeton-de-test")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{base}")

    await main()

    assert base.exists()
    connexion = sqlite3.connect(base)
    try:
        noms = [ligne[0] for ligne in connexion.execute("SELECT nom FROM chauffeur")]
        mode = connexion.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connexion.close()

    assert sorted(noms) == sorted(nom for nom, _ in CHAUFFEURS_INITIAUX)
    assert mode == "wal"
    assert "Karim" in capsys.readouterr().out
