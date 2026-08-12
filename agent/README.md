# L'agent vocal, versionné

Deux choses vivent ici, et elles ne jouent pas le même rôle :

- `prompts/` — les prompts **écrits à la main**, un fichier par nœud. C'est la
  source : on les modifie ici, puis on les pousse dans Dograh.
- `workflow.json` — l'**export** du graphe tel qu'il est en service. On ne le
  modifie pas à la main : on le régénère.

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
le prompt du nœud.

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

## Ce que l'export ne contient pas

`workflow_configurations` est **vide**, et ce n'est pas un oubli de l'export : la
voix, le modèle de langue et la transcription sont configurés à l'échelle de
l'organisation dans Dograh, pas dans le graphe. Repartir de ce seul fichier sur
une installation vierge rendrait donc le bon enchaînement de nœuds avec les
réglages par défaut — pas le même agent.

**Les outils non plus.** Un nœud ne porte que des `tool_uuids` opaques : l'URL
appelée, la méthode, le `timeout_ms`, l'identifiant de connexion et le schéma des
arguments vivent ailleurs, et rien de tout cela n'est versionné. Sur une
installation vierge, les UUID de l'export ne désignent rien. `GET /api/v1/tools/`
les rend, et `GET /api/v1/credentials/` liste les identifiants — sans leurs
secrets, ce qui est heureux.

La story 4.7 demande de « recréer l'agent depuis zéro sur une installation
vierge » : elle n'est pas tenue par ce fichier seul, et il faudra y joindre les
réglages d'organisation. `GET /api/v1/user/configurations/user` les rend.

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
