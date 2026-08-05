"""Moteur SQLite, sessions et réglages de connexion."""

import logging
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import event, make_url
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry, StaticPool

from taxi.config import get_settings
from taxi.models import Base

_journal = logging.getLogger(__name__)


def _fabriquer_pragmas(
    *, base_fichier: bool
) -> Callable[[DBAPIConnection, ConnectionPoolEntry], None]:
    """Réglages posés à chaque ouverture de connexion.

    `foreign_keys` et `busy_timeout` ne valent que pour la connexion courante :
    les poser une fois au démarrage ne protégerait que la première.
    """

    def appliquer(connexion: DBAPIConnection, _entree: ConnectionPoolEntry) -> None:
        curseur = connexion.cursor()
        try:
            # En premier : il couvre les instructions qui suivent, dont le
            # passage en WAL, qui réclame un accès exclusif bref. Deux
            # réservations simultanées attendent leur tour au lieu d'échouer
            # aussitôt sur « database is locked ».
            curseur.execute("PRAGMA busy_timeout=5000")
            curseur.execute("PRAGMA foreign_keys=ON")
            # execute() et fetchone() sont dissociés : l'adaptateur aiosqlite de
            # SQLAlchemy rend None là où sqlite3 rend le curseur lui-même.
            curseur.execute("PRAGMA journal_mode=WAL")
            ligne = curseur.fetchone()
            mode = ligne[0] if ligne else None
            # SQLite ne lève pas quand la conversion échoue : il rend le mode
            # courant, inchangé. Une base restée en « delete » perdrait la
            # lecture concurrente sans que rien ne le signale.
            if base_fichier and str(mode).lower() != "wal":
                _journal.warning(
                    "SQLite n'est pas passé en WAL (mode courant : %s) ; "
                    "les lectures concurrentes seront sérialisées",
                    mode,
                )
        finally:
            curseur.close()

    return appliquer


def _chemin_fichier(url: str) -> Path | None:
    """Chemin du fichier de base, ou None si la base vit en mémoire.

    `…://`, sans chemin du tout, est une base en mémoire au même titre que
    `…:///:memory:` ; la reconnaître à la seule présence de « :memory: » dans la
    chaîne la classerait en base fichier, et le contrôle du mode WAL
    journaliserait un avertissement mensonger.
    """
    chemin = make_url(url).database
    if not chemin or chemin == ":memory:":
        return None
    return Path(chemin)


def _preparer_dossier(url: str) -> None:
    """Crée le dossier de la base si l'URL désigne un fichier."""
    chemin = _chemin_fichier(url)
    if chemin is None:
        return
    dossier = chemin.parent
    if str(dossier) not in ("", "."):
        dossier.mkdir(parents=True, exist_ok=True)


def creer_engine(url: str, *, echo: bool = False) -> AsyncEngine:
    """Moteur asynchrone pour l'URL donnée, pragmas SQLite compris."""
    _preparer_dossier(url)
    en_memoire = _chemin_fichier(url) is None
    options: dict[str, Any] = {"echo": echo}
    if en_memoire:
        # Sans cela chaque connexion ouvrirait sa propre base en mémoire, vide.
        options["poolclass"] = StaticPool
        options["connect_args"] = {"check_same_thread": False}
    engine = create_async_engine(url, **options)
    event.listen(
        engine.sync_engine, "connect", _fabriquer_pragmas(base_fichier=not en_memoire)
    )
    return engine


def creer_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Fabrique de sessions.

    `expire_on_commit=False` parce qu'en asynchrone, un attribut expiré se
    recharge par une requête implicite, qui lève `MissingGreenlet` : après un
    commit, l'objet doit rester lisible tel quel.
    """
    return async_sessionmaker(engine, expire_on_commit=False)


async def creer_schema(engine: AsyncEngine) -> None:
    """Crée les tables manquantes."""
    async with engine.begin() as connexion:
        await connexion.run_sync(Base.metadata.create_all)


@lru_cache(maxsize=1)
def get_engine() -> AsyncEngine:
    """Moteur du processus, construit d'après la configuration."""
    return creer_engine(get_settings().database_url)
