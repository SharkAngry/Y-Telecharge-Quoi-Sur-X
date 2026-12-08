# Recherche et téléchargement musical multi-sources

La CLI lit une liste de chansons, cherche des correspondances dans plusieurs
catalogues, conserve tous les résultats dans `results.json` et ne télécharge que
les correspondances suffisamment fiables avec une permission explicite.

## Entrée

Le fichier est en UTF-8. Chaque ligne non vide contient l'artiste, une
tabulation réelle, puis le titre. Les lignes commençant par `#` sont ignorées.

```text
Daft Punk	One More Time
Nina Simone	Mississippi Goddam
```

Une ligne mal formée est signalée; les autres chansons continuent d'être traitées.

## Installation

Python 3.10 ou plus récent est requis. Depuis ce dossier, crée un environnement
virtuel :

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### Identifiants facultatifs

- `YOUTUBE_API_KEY` active la recherche via YouTube Data API. La clé et le quota
  sont facultatifs : leur absence ou l'épuisement du quota ne stoppe pas les
  autres catalogues.
- `JAMENDO_CLIENT_ID` active la recherche Jamendo. Crée un identifiant
  d'application dans le portail développeur Jamendo; ne l'ajoute pas au code.
- Internet Archive et Openverse ne demandent pas d'identifiant pour cette CLI.

Exemple dans un shell :

```bash
export YOUTUBE_API_KEY="ta-cle"
export JAMENDO_CLIENT_ID="ton-client-id"
```

## Utilisation

```bash
python main.py morceaux.txt --output ./musique
```

Le rapport complet est écrit dans `./musique/results.json`. Pour le placer
ailleurs :

```bash
python main.py morceaux.txt --output ./musique --report ./rapport.json
```

## Comment la permission est décidée

- **Jamendo** : téléchargement accepté seulement si l'API signale
  `audiodownload_allowed=true` et fournit une licence Creative Commons ou domaine
  public reconnue.
- **Internet Archive** : téléchargement accepté seulement avec une licence
  reconnue dans les métadonnées et un fichier audio public pris en charge. La
  licence est une déclaration des métadonnées de l'item; le rapport conserve sa
  page source et ne prétend pas vérifier indépendamment les droits du déposant.
- **Openverse** : conserve la licence annoncée, son URL et la page source; les
  métadonnées de licence ne constituent pas une vérification juridique
  indépendante.
- **YouTube** : l'API officielle sert à trouver et identifier des vidéos. Un
  résultat YouTube reste `unknown` pour le téléchargement et est conservé dans
  le rapport, mais n'est pas téléchargé avec yt-dlp. Une licence Creative Commons
  affichée par la vidéo n'autorise pas à elle seule l'extraction via yt-dlp.
  `yt-dlp` n'est pas utilisé pour scraper la recherche YouTube ni pour contourner
  le quota de l'API.
- **Free Music Archive** n'est pas interrogé : son API publique est fermée et le
  scraping de résultats n'est pas autorisé sans approbation.

Les licences inconnues ou absentes ne sont jamais traitées comme une permission.
Si le téléchargement autorisé le mieux classé échoue, l'outil essaie le
candidat autorisé suivant. Il conserve le format audio source; aucune conversion
ni contournement de DRM/protection n'est effectué.

## Résultats et codes de sortie

Chaque titre garde son statut, les candidats, le score de correspondance, les
informations de licence/permission, les erreurs par source et un indicateur si
une panne a rendu la recherche incomplète. Les recherches et téléchargements
continuent pour les autres titres après une erreur. Si une autre source est
téléchargée au lieu du meilleur résultat global, la CLI affiche aussi ce
meilleur résultat et sa permission.

- `0` : tous les titres ont été téléchargés.
- `2` : fichier d'entrée illisible ou lignes mal formées.
- `3` : au moins un titre dont les recherches sont terminées n'a pas de
  correspondance fiable avec une source explicitement autorisée.
- `4` : erreur de source, de réseau ou de téléchargement; la recherche peut être
  incomplète. Ce code est prioritaire sur `3` si une panne empêche de conclure
  sur l'autorisation.

Une clé facultative manquante n'est pas, à elle seule, une erreur de lot.

## Tests

Depuis ce dossier :

```bash
python -m unittest discover -s tests -v
```

Les tests utilisent des connecteurs simulés et ne contactent pas les catalogues.
