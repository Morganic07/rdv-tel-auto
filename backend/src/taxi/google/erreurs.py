"""Les échecs du pont Google. Aucun ne se lit au client.

C'est ce qui sépare cette famille de toutes les autres du dépôt : personne n'est
au téléphone quand elles surviennent. Un chauffeur qui autorise son agenda le
fait depuis son navigateur, à froid, et une écriture vers Google part en tâche
de fond une fois le client raccroché. Aucune de ces classes n'hérite donc de
`DicibleError`, et `test_erreurs.py` en tient l'inventaire avec le motif.

Le corollaire compte autant : **le pont ne doit jamais faire échouer une
opération de planning**. La story 6.5 en fait un critère — Google en panne
n'empêche ni la réservation, ni le déplacement, ni l'annulation. Ces erreurs
s'attrapent donc chez l'appelant du pont, se journalisent, et ne remontent pas
jusqu'à la façade qui parle à l'agent vocal.
"""

from taxi.erreurs import FauteAppelantError


class GoogleError(RuntimeError):
    """Famille du pont Google : elle dit d'où vient l'échec, pas ce qu'on en fait.

    Jamais levée telle quelle. Elle existe pour qu'un appelant — la poussée du
    lot 6.2, la relecture du 6.3 — puisse écrire `except GoogleError` sans
    énumérer ses membres, et sans attraper au passage les fautes d'appelant
    ci-dessous, qui ne se rattrapent pas de la même façon.
    """


class GoogleNonConfigureError(GoogleError):
    """`GOOGLE_CLIENT_ID` ou `GOOGLE_CLIENT_SECRET` manque.

    Erreur de déploiement, pas d'exécution : elle ne dépend d'aucune donnée et
    se corrige dans le `.env`. Le backend démarre quand même sans ces deux
    valeurs — c'est voulu, le planning n'a pas besoin de Google pour fonctionner
    et la story 6.5 exige qu'il tourne sans lui — donc le refus tombe au premier
    usage, avec le nom de la variable absente.
    """


class ServiceGoogleIndisponibleError(GoogleError):
    """Google n'a pas répondu, ou a répondu quelque chose d'inexploitable.

    Elle recouvre aussi les refus qui ne sont ni un consentement manquant ni un
    défaut de configuration — un `invalid_request`, une charge sans le champ
    attendu. Ce sont des bugs du dépôt plutôt que des pannes de Google, mais la
    conduite est la même : réessayer plus tard n'y coûte rien, et le code
    d'erreur que porte le message dit à l'exploitant qu'il ne s'agit pas d'une
    coupure. Les séparer créerait une classe qu'aucun appelant ne traiterait
    différemment.
    """


class AgendaIntrouvableError(GoogleError):
    """L'agenda dédié du chauffeur n'existe plus du côté de Google.

    Le chauffeur a le droit de le supprimer depuis son compte, et le pont écrit
    alors dans le vide. Une classe à elle parce que **le rejeu de la story 6.5
    doit savoir ne pas réessayer** : jusqu'ici cette situation ressortait en
    `ServiceGoogleIndisponibleError` — la création d'un événement ne tolérant
    pas le 404 —, et le journal annonçait une panne de Google là où il n'y avait
    qu'un agenda rangé. Le rejeu l'aurait prise pour une coupure et aurait
    suspendu la passe entière, pour tous les chauffeurs, à cause d'un seul.

    Rien ne la répare tout seul, et c'est voulu : recréer un agenda depuis une
    tâche de fond donnerait au chauffeur un second calendrier qu'il n'a pas
    demandé et qu'il ne verra pas apparaître. C'est le lien d'autorisation qui
    remet les choses en place — `assurer_un_agenda` le recrée et le rattache —,
    et le journal nomme le chauffeur à qui le renvoyer.
    """


class AutorisationRefuseeError(GoogleError):
    """L'accès à l'agenda n'est pas accordé : il faut le redemander au chauffeur.

    Deux moments produisent cette erreur — le chauffeur qui refuse sur l'écran
    de consentement, et le jeton de rafraîchissement que Google n'accepte plus
    (`invalid_grant` : autorisation retirée depuis le compte, mot de passe
    changé, jeton expiré faute d'usage). Une seule classe pour les deux, à la
    différence de ce que le dépôt fait ailleurs, parce que la conduite est la
    même : renvoyer un lien d'autorisation au chauffeur. Le message dit lequel
    des deux moments, et il est lu par l'exploitant dans un journal, jamais
    prononcé.
    """


class AutorisationIncompleteError(GoogleError):
    """Autorisation accordée, mais sans jeton de rafraîchissement.

    Google ne rend un `refresh_token` que si la demande porte
    `access_type=offline` **et** que le consentement est réellement redemandé.
    Sans lui, l'accès meurt au bout d'une heure : la poussée du lot 6.2
    marcherait le jour de l'autorisation et s'arrêterait le lendemain, sans que
    rien ne relie la panne à cette étape-ci. Le refus est donc immédiat, et rien
    n'est écrit sur le disque.
    """


class JetonAbsentError(GoogleError):
    """Aucun jeton exploitable pour ce chauffeur : il n'a pas encore autorisé.

    Deux causes, une seule conduite — le fichier n'existe pas, ou son contenu
    est illisible : dans les deux cas, le chauffeur doit repasser par le lien
    d'autorisation. Le message dit laquelle des deux.
    """


class ChauffeurInconnuError(FauteAppelantError):
    """L'identifiant présenté ne désigne aucun chauffeur.

    Faute de l'exploitant qui déclenche l'autorisation, pas panne du backend :
    la demande est recevable, c'est sa valeur qui ne l'est pas.
    """


class EtatInvalideError(FauteAppelantError):
    """Le retour de Google ne correspond à aucune demande d'autorisation en cours.

    C'est la garde contre la falsification de requête : sans elle, un tiers qui
    ferait ouvrir au chauffeur une URL de retour fabriquée rattacherait **son**
    compte Google au chauffeur, et le planning partirait dans l'agenda de
    quelqu'un d'autre. L'état est tiré au sort, à usage unique et périssable ;
    inconnu, déjà consommé ou périmé, il ne se distingue pas — les trois se
    corrigent en redemandant un lien.
    """
