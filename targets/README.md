# Codes d'entraînement

Ce dossier contient trois petits projets open source de langages et de domaines différents. Ils servent de **base de test** pour l'agent de revue de code : on y injectera des bugs connus pour vérifier que l'agent les détecte.

Ce sont ici les versions **saines**, telles que publiées par leurs auteurs, sans aucune modification.

| Dossier | Langage | Domaine | Licence | Dépôt d'origine | Commit figé |
|---|---|---|---|---|---|
| `littlejs/` | JavaScript | moteur de jeu 2D/3D HTML5 | MIT | https://github.com/KilledByAPixel/LittleJS | `42619bd28010fb50e400686dcd475eccbd053256` |
| `cjson/` | C | analyseur JSON | MIT | https://github.com/DaveGamble/cJSON | `6d9f2443ab071f86e5d9b43025a40929ec41c46c` |
| `tiny2d/` | Rust | moteur de jeu 2D minimal | MIT | https://github.com/trizko/tiny2d | `eef8e46f74e9ea1ea200deb4df3d4a3bcb04ff55` |

## Ce qui est inclus

- **`cjson/`** et **`tiny2d/`** : le dépôt complet au commit indiqué.
- **`littlejs/`** : un extrait seulement (`src/`, `plugins/`, `package.json`, `LICENSE`, `COPYRIGHT.txt`). Le dépôt d'origine pèse plus de 36 Mo ; on a retiré ses exemples, sa documentation générée, ses versions compilées (`dist/`), ses benchmarks et ses tests. On a aussi retiré ses fichiers d'instructions pour agents (`CLAUDE.md`, `AGENTS.md`), qui pourraient influencer un agent travaillant dans ce dépôt.

## Licences

Les trois projets sont sous licence **MIT**, qui autorise la copie et la modification à condition de conserver l'avis de copyright. Chaque dossier garde son fichier `LICENSE` d'origine. Le code appartient à ses auteurs ; seule la sélection de fichiers est de nous.

## À quoi ça sert

Pour chaque projet, on prévoit de créer une variante dégradée (documentation supprimée, bugs injectés) et d'en faire des pull requests étiquetées, afin de mesurer ce que l'agent détecte. Cette étape n'est pas encore faite.
