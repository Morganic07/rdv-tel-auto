"""Tables du planning : chauffeurs, clients, courses et journal des opérations.

Toutes les relations sont en `lazy="raise_on_sql"`. En asynchrone, une relation
chargée à la volée lève `MissingGreenlet`, une erreur qui ne dit rien de ce
qu'il faut corriger ; ce réglage la remplace par un refus explicite et impose
d'annoncer le chargement — `selectinload(Course.chauffeur)` — là où il est voulu.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    validates,
)
from sqlalchemy.types import TypeDecorator


class InstantUTC(TypeDecorator[datetime]):
    """Colonne d'instant : refuse un datetime naïf, restitue toujours en UTC.

    SQLite ne stocke aucun fuseau. Sans ce garde-fou, un instant écrit avec
    fuseau ressortirait naïf de la base et se comparerait faussement à un
    instant aware — la comparaison lèverait, ou pire, mentirait d'une heure au
    changement d'horaire.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError(
                f"instant naïf refusé : {value!r} ; fournir un datetime avec fuseau"
            )
        # Ramené en UTC puis dépouillé de son fuseau : c'est la seule forme que
        # SQLite sait relire sans ambiguïté.
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


def maintenant() -> datetime:
    """Instant courant, toujours en UTC."""
    return datetime.now(UTC)


# Les cinq longueurs qu'une façade doit connaître, et elles seules. SQLite ne
# fait rien respecter d'un `String(20)` : ce sont les validateurs des façades qui
# protègent la colonne, et ils recopiaient ces nombres à la main — deux
# exemplaires aujourd'hui, un troisième programmé avec la façade MCP du lot 5. Le
# jour où une colonne s'élargit, la copie oubliée continue de refuser en 422 sans
# qu'aucune erreur ne le signale, et personne n'a de raison d'aller regarder la
# façade.
#
# Les autres colonnes de texte gardent leur longueur écrite sur place —
# `calendrier_google`, `operation`, `empreinte`… Rien hors de ce module n'a à les
# connaître, et les remonter ici en ferait une liste où l'on ne verrait plus ce
# qui est un contrat de frontière.
#
# `LONGUEUR_TELEPHONE` sert aussi à `Chauffeur.telephone`, qu'aucune façade ne
# valide : elle nomme le format d'un numéro, pas le contrat d'une route. Laisser
# un `20` nu à côté d'elle inviterait à « corriger » l'un des deux.
#
# Les tests, eux, écrivent ces valeurs en dur et doivent continuer : les importer
# d'ici ferait comparer une valeur à elle-même.
LONGUEUR_TELEPHONE = 20
LONGUEUR_PRENOM = 80
LONGUEUR_NOM_CHAUFFEUR = 80
LONGUEUR_LIBELLE = 300
LONGUEUR_CLE_IDEMPOTENCE = 80


class StatutCourse(StrEnum):
    PREVUE = "prevue"
    ANNULEE = "annulee"
    TERMINEE = "terminee"


class Base(DeclarativeBase):
    pass


class Chauffeur(Base):
    __tablename__ = "chauffeur"

    id: Mapped[int] = mapped_column(primary_key=True)
    nom: Mapped[str] = mapped_column(String(LONGUEUR_NOM_CHAUFFEUR), unique=True)
    telephone: Mapped[str | None] = mapped_column(
        String(LONGUEUR_TELEPHONE), default=None
    )
    actif: Mapped[bool] = mapped_column(default=True)
    # Renseigné au lot 6, quand le chauffeur autorise l'accès à son agenda.
    calendrier_google: Mapped[str | None] = mapped_column(String(200), default=None)
    # Où en est la relecture incrémentale de cet agenda (story 6.3). Google rend
    # ce jeton à la fin d'un balayage et ne redonne ensuite que ce qui a changé
    # depuis. Absent, la relecture repart d'un balayage complet borné à
    # l'horizon — c'est le cas au premier passage, et après une expiration du
    # jeton, que Google signale par un 410.
    #
    # 512 caractères : Google n'en documente aucune longueur maximale, et le
    # jeton est opaque. Les valeurs observées font quelques dizaines
    # d'octets ; la marge est là parce qu'un jeton tronqué ne se verrait qu'à la
    # relecture suivante, sous la forme d'un balayage complet silencieux.
    sync_token_google: Mapped[str | None] = mapped_column(String(512), default=None)

    # passive_deletes : sans lui, supprimer un chauffeur ferait tenter un
    # UPDATE course SET chauffeur_id = NULL — une dissociation destructrice,
    # qui n'échoue ici que par accident sur la contrainte NOT NULL. On laisse
    # la clé étrangère refuser : un chauffeur qui porte des courses ne se
    # supprime pas, il se désactive.
    courses: Mapped[list["Course"]] = relationship(
        back_populates="chauffeur", lazy="raise_on_sql", passive_deletes="all"
    )

    @validates("nom")
    def _nom_sans_bords(self, _cle: str, valeur: str) -> str:
        """Le nom est une clé de comparaison, pas seulement un libellé.

        `_chauffeur_propose` confronte ce nom à celui que l'appelant recopie, et
        `unique=True` ne rapproche pas `" Karim "` de `"Karim"` : les deux lignes
        coexisteraient. Normaliser à l'écriture ferme la porte par où la donnée
        sale entrerait — un import d'exploitant, l'onboarding du lot 6 —, là où la
        comparaison ne fait que réparer les dégâts après coup.

        Ne répare pas les lignes déjà posées : le dépôt n'a pas de migration.
        """
        return valeur.strip()

    def __repr__(self) -> str:
        return f"Chauffeur(id={self.id!r}, nom={self.nom!r})"


class Client(Base):
    __tablename__ = "client"

    id: Mapped[int] = mapped_column(primary_key=True)
    telephone: Mapped[str] = mapped_column(
        String(LONGUEUR_TELEPHONE), unique=True, index=True
    )
    prenom: Mapped[str] = mapped_column(String(LONGUEUR_PRENOM))
    cree_le: Mapped[datetime] = mapped_column(InstantUTC, default=maintenant)

    courses: Mapped[list["Course"]] = relationship(
        back_populates="client", lazy="raise_on_sql", passive_deletes="all"
    )

    def __repr__(self) -> str:
        return f"Client(id={self.id!r}, telephone={self.telephone!r})"


# Aucune course de la compagnie ne dure une journée — Paris-Nice tient en dix
# heures. La borne est ici, et pas seulement dans `trajets.py` qui l'applique aux
# réponses d'OSRM, parce que la règle de conflit s'en sert : elle ne relit le
# planning que sur une portée bornée — `PORTEE_LECTURE`, dont la formule vit dans
# `planning.py` et n'a pas à être répétée ici —, ce qui n'est sûr que si aucune
# course ne peut déborder au-delà. Sans cette contrainte, une course anormalement
# longue passerait sous le radar et le conflit serait manqué en silence —
# vérifié : une course de 30 h laissait accepter un créneau qu'elle recouvrait.
# Cette borne doit rester au moins aussi haute que celle de `trajets.py` : une
# durée qu'OSRM peut rendre doit pouvoir être stockée, sinon la réservation
# échouerait sur une contrainte d'intégrité au lieu de répondre une phrase au
# client. Un test tient l'inégalité, dans ce sens-là seulement.
DUREE_COURSE_MAX_S = 24 * 3600


class Course(Base):
    __tablename__ = "course"
    __table_args__ = (
        # Strictement positive : une course de durée nulle a une fin égale à son
        # début, donc plus rien ne la chevauche et la règle de conflit la laisse
        # recouvrir n'importe quoi. `Creneau` refuse déjà ce cas ; la table est la
        # dernière défense pour les écritures qui ne passent pas par lui — le pont
        # Google du lot 6, un import, une correction à la main.
        #
        # Réserve valable pour toutes les contraintes de ce bloc : le projet n'a
        # pas de migrations, et `creer_schema` appelle `create_all`, qui ne touche
        # pas une table existante. Elles ne s'appliquent donc qu'aux bases créées
        # après leur ajout. Sans effet aujourd'hui — aucune base n'existe — mais
        # chaque contrainte ajoutée d'ici là creusera le même écart.
        CheckConstraint("duree_trajet_s > 0", name="duree_trajet_positive"),
        CheckConstraint(
            f"duree_trajet_s <= {DUREE_COURSE_MAX_S}", name="duree_trajet_bornee"
        ),
        # Les coordonnées sont bornées par `Point` à la construction, mais rien
        # n'oblige une écriture à passer par lui. Sans ces contraintes, la table
        # acceptait une latitude de 999 — vérifié — et la règle de conflit
        # reconstruisait ensuite un `Point` depuis ces colonnes, qui levait au
        # moment le moins opportun : sur la jambe de repositionnement d'un autre
        # client.
        CheckConstraint(
            "depart_latitude BETWEEN -90 AND 90", name="depart_latitude_bornee"
        ),
        CheckConstraint(
            "depart_longitude BETWEEN -180 AND 180", name="depart_longitude_bornee"
        ),
        CheckConstraint(
            "destination_latitude BETWEEN -90 AND 90",
            name="destination_latitude_bornee",
        ),
        CheckConstraint(
            "destination_longitude BETWEEN -180 AND 180",
            name="destination_longitude_bornee",
        ),
        # Le planning se lit toujours « les courses de ce chauffeur, dans l'ordre ».
        Index("ix_course_chauffeur_debut", "chauffeur_id", "debut"),
        # Filet de dernier recours contre la double réservation. `verifier_creneau`
        # vérifie, l'appelant écrit : entre les deux, un second appel peut vérifier
        # le même créneau et le trouver libre. La parade est de tenir les deux dans
        # une même transaction en écriture immédiate ; cet index rattrape ce qui
        # passerait quand même.
        #
        # Il ne couvre que l'identité stricte du couple (chauffeur, début) — deux
        # courses qui se chevauchent sans commencer à la même seconde lui
        # échappent. C'est pourtant le cas qui arrive : deux appels acceptent le
        # même créneau proposé, à la même heure ronde. SQLite n'ayant pas de
        # contrainte d'exclusion sur intervalles, il n'y a pas mieux à ce niveau.
        #
        # Partiel sur `prevue` : une course annulée rend son créneau, et deux
        # annulées au même instant ne sont pas une anomalie.
        Index(
            "ux_course_chauffeur_debut_prevue",
            "chauffeur_id",
            "debut",
            unique=True,
            sqlite_where=text("statut = 'prevue'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"))
    chauffeur_id: Mapped[int] = mapped_column(ForeignKey("chauffeur.id"))

    depart: Mapped[str] = mapped_column(String(LONGUEUR_LIBELLE))
    depart_latitude: Mapped[float]
    depart_longitude: Mapped[float]
    destination: Mapped[str] = mapped_column(String(LONGUEUR_LIBELLE))
    destination_latitude: Mapped[float]
    destination_longitude: Mapped[float]

    debut: Mapped[datetime] = mapped_column(InstantUTC, index=True)
    duree_trajet_s: Mapped[int]

    statut: Mapped[StatutCourse] = mapped_column(
        # Sans values_callable, SQLAlchemy stocke le NOM du membre (« PREVUE »)
        # et non sa valeur : toute requête SQL écrite en minuscules rendrait zéro
        # ligne, et une ligne posée par un outil externe lèverait à la relecture.
        Enum(
            StatutCourse,
            native_enum=False,
            length=20,
            # Faux par défaut depuis SQLAlchemy 1.4 : sans lui la colonne est un
            # VARCHAR libre. La base accepterait n'importe quelle chaîne, et
            # l'erreur ne surgirait qu'à la relecture, sur une donnée déjà écrite.
            create_constraint=True,
            values_callable=lambda enumeration: [
                membre.value for membre in enumeration
            ],
        ),
        default=StatutCourse.PREVUE,
    )

    # Pont Google (lot 6) : identifiant de l'événement et empreinte de la
    # dernière version poussée, qui permet d'ignorer l'écho de nos propres écritures.
    evenement_google: Mapped[str | None] = mapped_column(String(200), default=None)
    empreinte_google: Mapped[str | None] = mapped_column(String(64), default=None)

    cree_le: Mapped[datetime] = mapped_column(InstantUTC, default=maintenant)
    maj_le: Mapped[datetime] = mapped_column(
        InstantUTC, default=maintenant, onupdate=maintenant
    )

    client: Mapped[Client] = relationship(back_populates="courses", lazy="raise_on_sql")
    chauffeur: Mapped[Chauffeur] = relationship(
        back_populates="courses", lazy="raise_on_sql"
    )

    @property
    def fin(self) -> datetime:
        """Instant d'arrivée à destination, hors repositionnement."""
        return self.debut + timedelta(seconds=self.duree_trajet_s)

    def __repr__(self) -> str:
        return f"Course(id={self.id!r}, debut={self.debut!r}, statut={self.statut!r})"


class OperationIdempotente(Base):
    """Ce qu'une clé a déjà rendu, pour qu'un rejeu ne réécrive rien (D9).

    Un agent vocal réessaie : il perd le fil, la ligne coupe, la transcription
    bafouille. Sans registre, le second appel de `reserver` ne crée pas seulement
    une deuxième course — il s'entend refuser « ce créneau vient d'être pris »,
    à propos du créneau que le premier appel venait de lui donner. C'est la
    réponse la plus trompeuse que l'agent puisse lire au client.

    **Une table plutôt qu'une colonne sur `course`.** C'est ce qui a été essayé
    d'abord, et ça ne tient pas : une même course est réservée, puis déplacée,
    puis annulée, chacun de ces appels portant sa propre clé. Une colonne n'en
    retient qu'une, et la deuxième écriture écraserait la trace de la première —
    un rejeu de la réservation créerait alors le doublon que la colonne existait
    pour empêcher.

    La clé est la clé primaire : c'est SQLite qui garantit l'unicité, sous le
    même verrou que l'écriture qu'elle protège. Deux rejeux simultanés ne peuvent
    pas mémoriser deux résultats.

    `operation` n'est pas décoratif. Une clé réutilisée d'une opération à l'autre
    est une faute de l'appelant, et rendre le résultat d'une réservation à un
    appel d'annulation ferait confirmer une course que le client vient de
    décommander.

    `empreinte` étend cette protection à la même opération. L'appelant du lot 3
    dérivera naturellement la clé de l'identifiant d'appel téléphonique — et un
    client qui se ravise en cours d'appel déclenche alors deux `reserver` de même
    clé et de destinations différentes. Sans empreinte, le second rendrait
    silencieusement la première réservation : aucune course vers la nouvelle
    destination, et une confirmation qui ne porte ni départ ni arrivée pour
    trahir l'écart. La clé vaut par demande, jamais par appel.

    `resultat` porte le JSON du `dataclass` rendu à l'appel d'origine. Le
    reconstruire depuis la course serait plus économe et faux : `ancien_debut`
    d'un déplacement et `deja_annulee` d'une annulation ne se relisent nulle part
    une fois l'écriture faite.
    """

    __tablename__ = "idempotence"

    cle: Mapped[str] = mapped_column(String(LONGUEUR_CLE_IDEMPOTENCE), primary_key=True)
    operation: Mapped[str] = mapped_column(String(60))
    empreinte: Mapped[str] = mapped_column(String(64))
    resultat: Mapped[str] = mapped_column(Text)
    cree_le: Mapped[datetime] = mapped_column(InstantUTC, default=maintenant)

    def __repr__(self) -> str:
        return f"OperationIdempotente(cle={self.cle!r}, operation={self.operation!r})"


class EntreeJournal(Base):
    """Trace d'une opération : ce qui a été demandé, ce qui a été répondu.

    Sert à rejouer une conversation après coup et à garder l'historique des
    arbitrages de synchronisation.
    """

    __tablename__ = "journal"

    id: Mapped[int] = mapped_column(primary_key=True)
    horodatage: Mapped[datetime] = mapped_column(
        InstantUTC, default=maintenant, index=True
    )
    operation: Mapped[str] = mapped_column(String(60), index=True)
    arguments: Mapped[str] = mapped_column(Text)
    reponse: Mapped[str | None] = mapped_column(Text, default=None)
    duree_ms: Mapped[int | None] = mapped_column(default=None)
    succes: Mapped[bool] = mapped_column(default=True)
    course_id: Mapped[int | None] = mapped_column(ForeignKey("course.id"), default=None)

    def __repr__(self) -> str:
        return f"EntreeJournal(id={self.id!r}, operation={self.operation!r})"
