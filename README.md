# Recherche et téléchargement musical audio/vidéo

La CLI lit une liste de chansons, cherche des correspondances selon le pipeline
choisi et écrit dans `results.json` les candidats des sources effectivement
consultées. Elle ne télécharge que les correspondances suffisamment fiables et
respecte la politique de permission propre à chaque source.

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

- `JAMENDO_CLIENT_ID` active la recherche Jamendo. Crée un identifiant
  d'application dans le portail développeur Jamendo; ne l'ajoute pas au code.
- YouTube est recherché via yt-dlp et ne demande pas de clé API.
- Internet Archive et Openverse ne demandent pas d'identifiant pour cette CLI.

Exemple dans un shell :

```bash
export JAMENDO_CLIENT_ID="ton-client-id"
```

## Utilisation

```bash
python main.py morceaux.txt --output ./musique
```

Le mode par défaut est `audio` :

```bash
python main.py morceaux.txt --mode audio --format mp3 --quality low
python main.py morceaux.txt --mode audio --format mp3 --quality medium
python main.py morceaux.txt --mode audio --format mp3 --quality high
python main.py morceaux.txt --mode video --format mp4
python main.py morceaux.txt --mode video --format webm
```

Les résultats YouTube ont le statut `unknown`, car l'outil ne détermine pas
les droits associés à une vidéo. Ce statut n'empêche pas le téléchargement :
les candidats YouTube suffisamment fiables sont essayés sans attestation
préalable. Le statut `unknown` reste inchangé dans les rapports. Une permission
explicitement `denied` bloque toujours le téléchargement. Les restrictions
d'accès et protections techniques de YouTube ne sont pas contournées.

L'option facultative `--authorize-youtube VIDEO_ID` reste disponible pour
consigner une attestation utilisateur, mais elle n'est plus nécessaire pour
lancer le téléchargement et ne peut pas contourner un refus explicite.

Le mode audio produit uniquement du MP3; le mode vidéo sélectionne MP4 par défaut.
Les combinaisons audio/vidéo incompatibles sont refusées. Les sources audio dans
un autre format sont converties avec FFmpeg. Si la source est déjà un MP3
compatible, la conversion est évitée.

`--quality` influence la sélection du format audio YouTube lorsque les métadonnées
le permettent, ainsi que la qualité d'encodage MP3. Sans `--quality`, la sélection
YouTube par défaut est conservée.

En mode AUDIO, YouTube est recherché en premier et son candidat suffisamment
fiable est tenté avant toute autre source, même si sa permission reste `unknown`. Si la recherche se
termine normalement sans candidat exploitable, ou si une erreur récupérable
survient, la recherche continue dans l'ordre Jamendo, Internet Archive puis
Openverse. Une restriction ou une erreur terminale arrête le fallback. Un
téléchargement réussi arrête la recherche des sources suivantes. Le score ne
permet donc pas à un candidat d'une autre source de passer avant YouTube.

En mode VIDEO, seul YouTube est recherché et yt-dlp est le seul téléchargeur
utilisé. Les connecteurs audio ne sont pas interrogés et il n'y a pas de
fallback vers eux. yt-dlp privilégie un fichier déjà multiplexé dans le
conteneur demandé; si les flux audio et vidéo doivent être fusionnés, FFmpeg
est requis. Sans FFmpeg, une tentative limitée aux fichiers vidéo autonomes est
faite, sans contournement.

FFmpeg est une dépendance système facultative. Pour les conversions et fusions
qui en ont besoin, installe-le puis vérifie que la commande `ffmpeg` est
disponible dans le `PATH` :

```bash
# Ubuntu / Debian
sudo apt install ffmpeg

# macOS avec Homebrew
brew install ffmpeg
```

Sous Windows, installe FFmpeg depuis la [page de téléchargement officielle](https://ffmpeg.org/download.html)
et ajoute son dossier `bin` au `PATH`.

En cas d'absence lorsqu'il est nécessaire, le rapport signale explicitement
`missing_dependency` ou `ffmpeg_required` et indique les instructions d'installation.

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
- **YouTube** : les vidéos sont recherchées et identifiées avec yt-dlp. Les
  résultats restent `unknown`, car les droits ne sont pas déterminés par l'outil.
  Ce statut n'empêche pas de tenter le téléchargement d'un candidat suffisamment
  fiable. Une permission explicitement `denied` reste bloquante. L'attestation
  facultative `--authorize-youtube VIDEO_ID` est conservée séparément des
  métadonnées, mais n'est plus requise. Les restrictions d'accès ne sont jamais
  contournées.
- **Free Music Archive** n'est pas interrogé : son API publique est fermée et le
  scraping de résultats n'est pas autorisé sans approbation.

Les licences inconnues ou absentes ne sont jamais traitées comme une permission.
Après un échec technique récupérable propre à une source ou si le contenu est
indisponible (notamment HTTP 404), l'outil peut passer au candidat autorisé de
la source suivante. Les HTTP 401/403 (et 451), les refus d'autorisation, les
erreurs de configuration ou d'environnement (dont HTTP 407 et les dépendances
manquantes) arrêtent le fallback. Les erreurs réseau d'une source peuvent être
récupérables; les erreurs d'écriture locales ne le sont pas. Une erreur
non classifiée est terminale, et les exceptions de programmation ne sont pas
converties en erreurs récupérables. Une conversion ou fusion n'est effectuée
qu'avec FFmpeg, sans contournement de DRM, protection ou restriction d'accès.

## Résultats et codes de sortie

Chaque titre garde son statut, les candidats des sources consultées, le score
de correspondance, les informations de licence/permission, les erreurs par
source et un indicateur si une panne a rendu la recherche incomplète. Les
recherches et téléchargements continuent pour les autres titres après une
erreur. Si une autre source est téléchargée au lieu du meilleur résultat parmi
les candidats consultés, la CLI affiche aussi ce meilleur résultat et sa
permission.

- `0` : tous les titres ont été téléchargés.
- `2` : arguments CLI invalides, fichier d'entrée illisible/vide ou lignes mal
  formées, ou impossibilité de créer le dossier de sortie; sauf si une erreur
  opérationnelle de code `4` est aussi présente.
- `3` : au moins un titre dont les recherches sont terminées n'a pas de
  correspondance fiable admissible selon la politique de sa source.
- `4` : erreur de source, de réseau, de téléchargement ou d'écriture du rapport;
  la recherche peut être incomplète.
- `5` : aucun résultat YouTube compatible n'est disponible pour le mode vidéo.

Si plusieurs catégories coexistent, la priorité des codes est `4`, puis `2`,
`3`, `5` et enfin `0`. Le rapport JSON conserve le détail des erreurs d'entrée
et des résultats de chaque chanson, même lorsqu'un autre code est prioritaire.

Un identifiant Jamendo facultatif manquant n'est pas, à lui seul, une erreur de lot.

## Tests

Depuis ce dossier :

```bash
python -m unittest discover -s tests -v
```

Les tests utilisent des connecteurs simulés et ne contactent pas les catalogues.
