# L'agent vocal, versionné

Cinq choses vivent ici, et elles ne jouent pas le même rôle :

- `prompts/` — les prompts **écrits à la main**, un fichier par nœud. C'est la
  source : on les modifie ici, puis on les pousse dans Dograh.
- `workflow.json` — l'**export** du graphe tel qu'il est en service. On ne le
  modifie pas à la main : on le régénère.
- `tools.json` — les six outils, **en gabarit** : deux valeurs y sont
  déréférencées, `${CREDENTIAL_BACKEND}` et `${BACKEND_BASE_URL}`. La première
  parce que l'identifiant du jeton diffère d'une installation à l'autre, la
  seconde parce que l'URL du backend ne sera pas la même sur le VPS de la story
  8.1 qu'en local.
- `outils.json` — la table qui relie chaque identifiant d'outil du graphe à son
  nom. Le graphe ne porte que des identifiants ; sans cette table, rien ne dit
  lequel est lequel.
- `configuration.json` — la langue d'écoute et la voix, hors secrets. Un compte
  Dograh neuf ne les a pas, et l'agent écouterait puis parlerait en anglais.

**`workflow.json` seul ne suffit pas à recréer l'agent**, et c'est le motif des
trois derniers fichiers : ses nœuds désignent leurs outils par identifiant, et
ces identifiants n'existent que sur la machine où le graphe a été construit.
Restauré tel quel ailleurs, il donne huit nœuds sans aucun outil — un agent qui
tient la conversation et ne sait plus rien faire, **sans que rien le signale**.

## Recréer l'agent sur une installation neuve

```bash
export DOGRAH_API_KEY=$(grep -E '^DOGRAH_API_KEY=' .env | cut -d= -f2-)
export BACKEND_TOKEN=$(grep -E '^BACKEND_TOKEN=' .env | cut -d= -f2-)
export DOGRAH_BACKEND_BASE_URL=http://host.docker.internal:8080

uv run python agent/recreer.py --nom "Standard de rdv - inbound"
```

Le script crée le jeton de service, crée les six outils, pose la configuration,
remplace les identifiants d'outils dans le graphe, puis crée et publie le
workflow.

**`--nom` n'isole que le workflow.** Les outils, le jeton et la configuration
sont à l'échelle du **compte**, et le script les réécrit à chaque passage : un
outil du même nom est mis à jour, jamais dupliqué. Recréer « à côté » ne met donc
à l'abri que le graphe. La conséquence à surveiller est l'URL du backend :
lancer le script avec un `DOGRAH_BACKEND_BASE_URL` faux — `localhost` au lieu de
`host.docker.internal`, par exemple — réécrit les six outils **de production**
avec une URL injoignable depuis le conteneur, et l'agent publié appelle dans le
vide. Le script affiche l'URL qu'il substitue avant d'écrire quoi que ce soit :
c'est la ligne à lire avant de valider.

`--sans-compte` n'écrit que le workflow et laisse outils, jeton et configuration
tels quels. C'est le mode à employer pour vérifier un graphe sans risquer le
reste ; il suppose évidemment que les outils existent déjà.

Ce que le script ne fait pas, et qui reste manuel : **créer le compte Dograh**.
La clé d'API et les clés de service (LLM, TTS, STT) sont provisionnées avec lui,
l'API les rend masquées, et elles n'ont donc rien à faire dans le dépôt.
`DOGRAH_API_KEY` est déclarée dans `.env.example`, comme tous les secrets.

### Ce qui a été éprouvé, et ce qui ne l'a pas été

L'agent a été recréé en entier à côté du sien — outils, configuration, graphe —
et **il a tenu une conversation**, relevée mot pour mot : numéro dicté puis relu
chiffre par chiffre, course unique retrouvée et relue pour confirmation,
annulation appliquée, `annuler` reçu par le backend avec le bon identifiant et un
téléphone résolu par le `preset_parameter`. Le workflow d'épreuve a ensuite été
archivé, et les contrôles ci-dessous ont confirmé que le graphe et les six outils
de production n'avaient pas bougé — vérification nécessaire précisément parce que
`--nom` n'isole pas tout.

Quatre points mesurés plutôt que supposés, chacun parce que le script en dépend
et qu'aucun ne s'exécute sur la machine d'origine :

- **la forme du jeton de service.** `credential_data: {"token": …}` pour un
  `bearer_token` — le schéma de l'API ne le dit pas, `credential_data` y étant
  libre. Un jeton jetable a été créé par cette voie, attaché à une sonde, et le
  backend a répondu 200 : la forme est la bonne. Les deux objets ont été
  supprimés. Sans cette mesure, la **première** étape de la recréation était une
  supposition.
- **la création d'un outil depuis le gabarit.** Ici les six existent déjà, donc
  seule la branche de mise à jour tourne. Or `tools.json` vient d'un `GET`, et
  l'export ajoute des champs que les créations d'origine ne portaient pas —
  `customMessage`, `headers`, `preset_parameters` à `null`. Un outil créé avec les
  dix champs de `config` est accepté, et son appel atteint le backend. Supprimé
  ensuite.
- **ce que fait un champ omis.** La configuration réécrite sans `tts.speed` a
  laissé `tts.speed` à 1.0 ; les clés de premier niveau non renvoyées survivent
  de même. C'est ce qui autorise à retirer du corps les clés de service masquées
  au lieu de les recopier — les recopier écraserait la vraie clé.
- **ce que `/validate` prouve : rien.** Il rend `{"status": []}` de façon stable,
  et une garde « aucun message en erreur » y passe à vide. Ce qui garantit est la
  relecture champ par champ que le script fait après écriture.

Ce qui n'a **pas** été éprouvé, et il en reste deux choses :

- **le remplacement d'identifiants sur des outils neufs.** Sur la machine
  d'origine les six existent déjà, donc leurs identifiants ne changent pas et la
  branche utile ne s'exécute pas. Elle a été éprouvée à part, avec une table
  fabriquée — `remplacer_les_outils` est isolée dans le script pour cette raison,
  et `agent/tests/test_recreer.py` tue l'inversion de la table comme le tri
  accidentel de la liste.
- **la configuration d'un compte qui n'en a pas encore.** Ici `llm`, `tts` et
  `stt` existent, et le script part d'eux. Sur un compte neuf ils pourraient être
  nuls, et le corps envoyé se réduirait à ce que `configuration.json` déclare —
  sans `api_key`. Que l'API l'accepte reste à voir : impossible à mesurer sans un
  second compte.

Ces deux points se lèveront ensemble à la story **8.1**, qui déploiera sur un
serveur neuf. C'est là que la recréation sera vraiment jugée.

## Régénérer l'export

La clé se lit une fois depuis `.env`, dans une variable — et pas en ligne dans la
commande : `X-API-Key: "$(…)"` déclenche la garde à secrets du dépôt, qui y voit
une clé écrite en dur. Elle a tort ici, mais elle a raison de se méfier de cette
forme-là.

```bash
export DOGRAH_API_KEY=$(grep -E '^DOGRAH_API_KEY=' .env | cut -d= -f2-)

curl -s -H "X-API-Key: $DOGRAH_API_KEY" \
  http://127.0.0.1:8000/api/v1/workflow/fetch/1 | python3 -c "
import json, sys
w = json.load(sys.stdin)
garde = ('name','workflow_definition','workflow_configurations',
         'template_context_variables','call_disposition_codes')
print(json.dumps({k: w[k] for k in garde if k in w},
                 ensure_ascii=False, indent=2, sort_keys=True))
" > agent/workflow.json
```

L'identifiant `1` est celui du workflow ; `GET /api/v1/workflow/fetch` les liste.

## Vérifier que le dépôt dit ce que le service fait

**Le contrôle qui fait foi est la régénération suivie d'un `diff`** : refaire
l'export ci-dessus vers un fichier temporaire et le comparer à celui du dépôt.
Lui seul couvre tout le nœud — prompt, indices d'extraction, conditions des liens,
et le reste du graphe.

```bash
# ... commande de régénération ci-dessus, redirigée vers /tmp/wf.json ...
diff /tmp/wf.json agent/workflow.json
```

Mesuré : ce `diff` a rattrapé une divergence que le contrôle ci-dessous n'avait
pas vue — l'indice d'extraction de la variable `telephone` avait changé dans le
dépôt et pas dans le service, parce que le script de mise à jour ne poussait que
le prompt du nœud. Il en a rattrapé une seconde, plus grave : le service portait
encore les **anciens** prompts de deux nœuds, et un script qui reprenait le
graphe existant pour le repousser les a propagés tels quels. Un script qui lit le
service pour le réécrire répand ce que le service a de faux ; ce `diff` est ce
qui l'arrête.

### Le même contrôle pour les outils et la table

`workflow.json` ne dit rien des outils. Ceux-ci se vérifient à part, en
substituant les deux valeurs déréférencées du gabarit avant de comparer :

```bash
export DOGRAH_API_KEY=$(grep -E '^DOGRAH_API_KEY=' .env | cut -d= -f2-)

curl -s -H "X-API-Key: $DOGRAH_API_KEY" http://127.0.0.1:8000/api/v1/tools/ | python3 -c "
import json, sys
service = {o['name']: o for o in json.load(sys.stdin)}
table = json.load(open('agent/outils.json'))
if not service:
    sys.exit('aucun outil côté service : rien à comparer, lancer recreer.py')
cred = {o['definition']['config'].get('credential_uuid')
        for o in service.values()} - {None}
if len(cred) != 1:
    sys.exit(f'{len(cred)} identifiants de connexion en jeu : {sorted(cred)} — '
             'le gabarit en suppose un seul')
gabarit = open('agent/tools.json').read() \
    .replace('\${CREDENTIAL_BACKEND}', cred.pop()) \
    .replace('\${BACKEND_BASE_URL}', 'http://host.docker.internal:8080')
for depot in json.loads(gabarit):
    o = service.get(depot['name'])
    if o is None:
        print(f\"{depot['name']} : ABSENT du service\"); continue
    ecarts = [c for c in ('description','category','icon','icon_color','definition')
              if o[c] != depot[c]]
    print(f\"{depot['name']} : {'concordant' if not ecarts else 'DIVERGENT sur ' + str(ecarts)}\")
    if table.get(o['tool_uuid']) != depot['name']:
        print(f\"  outils.json : {o['tool_uuid']} devrait valoir {depot['name']}\")
"
```

La substitution de l'URL suppose l'installation locale. Sur un autre déploiement,
y mettre la valeur de `DOGRAH_BACKEND_BASE_URL` de cette installation-là — c'est
justement ce que le déréférencement rend possible.

## Vérifier que le prompt du dépôt est celui du nœud

Contrôle plus étroit, et utile après une édition d'un `.md` : le prompt d'un nœud
existe à deux endroits — son `.md` et l'export —, donc il peut dériver. **Il ne
porte que sur le prompt**, rien d'autre :

Il porte sur **tous** les nœuds décrits par un `.md`, et il part des fichiers
présents sur le disque, pas d'une liste tenue à la main : un prompt ajouté puis
oublié dans la table ressort en `SANS PAIRE` au lieu de passer inaperçu.

```bash
python3 -c "
import json, pathlib, re
PAIRES = {
    'identification-appelant': \"Identification de l'appelant\",
    'nouvelle-course': 'Nouvelle course',
    'autres-demandes': 'Autres demandes',
    'changement-horaire': \"Changement d'horaire\",
    'annulation': 'Annulation',
}
n = json.loads(pathlib.Path('agent/workflow.json').read_text())
noeuds = {x['data'].get('name'): x for x in n['workflow_definition']['nodes']}
for chemin in sorted(pathlib.Path('agent/prompts').glob('*.md')):
    nom = PAIRES.get(chemin.stem)
    if nom is None:
        print(f'{chemin.name} : SANS PAIRE — nœud inconnu, table à compléter'); continue
    if nom not in noeuds:
        print(f'{chemin.name} : ABSENT du graphe ({nom})'); continue
    source = re.findall(r'^\`\`\`\n(.*?)^\`\`\`', chemin.read_text(), re.S | re.M)[0].strip()
    verdict = 'concordant' if noeuds[nom]['data']['prompt'] == source else 'DIVERGENT'
    print(f'{chemin.name} : {verdict}')
"
```

Un `DIVERGENT` veut dire que quelqu'un a édité le prompt dans l'interface sans le
réécrire dans `prompts/`, ou l'inverse. C'est le `.md` qui fait foi : on y reporte,
puis on repousse, puis on réexporte.

## Ce que l'export ne contient pas, et où c'est allé

`workflow_configurations` est **vide**, et ce n'est pas un oubli de l'export : la
voix, le modèle de langue et la transcription sont réglés à l'échelle du compte
Dograh, pas dans le graphe. Ils vivent donc dans **`configuration.json`**.

**Les outils non plus.** Un nœud ne porte que des `tool_uuids` opaques : l'URL
appelée, la méthode, le `timeout_ms`, l'identifiant de connexion et le schéma des
arguments vivent ailleurs. Ils sont dans **`tools.json`**, et **`outils.json`**
dit quel identifiant désigne quel outil — sans cette table, un `tool_uuid` de
l'export ne se rattache à rien de nommé.

Ce qui n'est versionné nulle part, et ne doit pas l'être : le **jeton** du
backend, qui vient de `BACKEND_TOKEN`, et les **clés de service** du compte
Dograh, que l'API rend masquées de toute façon.

C'est ce partage que la story 4.7 a mis en place. Avant elle, `workflow.json`
seul prétendait suffire, et ne suffisait pas : voir la procédure de recréation en
tête de ce fichier, et `recreer.py` qui la conduit.

## Version exportée

L'export ci-joint est celui de la version **publiée** au moment du dernier
réexport. Son numéro n'est pas recopié ici, et c'est délibéré : il change à chaque
publication, et une section qui le cite se périme dans le commit même qui la
touche — c'est arrivé deux fois.

La question « quelle version est servie ? » a une réponse qui ne se périme pas :

```bash
curl -s -H "X-API-Key: $DOGRAH_API_KEY" \
  http://127.0.0.1:8000/api/v1/workflow/1/versions | python3 -c "
import json, sys
for v in json.load(sys.stdin):
    print(v['version_number'], v['status'], v['published_at'])
"
```

Et « le dépôt est-il à jour ? » se tranche par le `diff` ci-dessus, pas par un
numéro écrit à la main.

Dograh versionne : une modification par `PUT /api/v1/workflow/{id}` crée un
**brouillon**, elle ne remplace pas ce qui est servi. Le panneau de test exécute
le brouillon, un appel réel exécute la version publiée — les deux peuvent donc
diverger sans que rien ne le signale. `POST /api/v1/workflow/{id}/publish` bascule,
et `GET /api/v1/workflow/{id}/versions` dit laquelle est laquelle.
