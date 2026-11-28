# Alias Menu

Menu TUI façon DietPi pour parcourir et lancer les alias bash (`~/.bash_aliases`)
et les fonctions (`~/.bash_functions`), avec accès rapide au `man` / `--help`
de chaque commande.

![Textual](https://img.shields.io/badge/built%20with-Textual-blueviolet)

## Fonctionnalités

- Onglets **Alias**, **Fonctions**, **packages pip/uv**, **Duplicates**, **opencode** et **Migration**
- La barre de statut affiche, pour l’onglet courant, toutes les touches disponibles
  (ligne 1 : informations + commandes principales ; ligne 2 : commandes secondaires)
- Sections visuelles regroupant les commandes (détectées automatiquement à partir
  des blocs `#===...===` dans les fichiers source)
- `Space` : lance l'alias / la fonction sélectionnée
  - pour une fonction qui attend des arguments, le prompt est pré-rempli
    avec son nom : tu n'as qu'à taper les arguments et valider
- `h` : affiche le `man` de la commande (saute automatiquement `sudo` en tête de
  commande) ou, pour une fonction, son corps source
- `r` : recharge les fichiers sans relancer l'appli

### Onglet opencode

- Liste toutes les sessions OpenCode du PC, regroupées par projet, avec agent,
  modèle, date de modification et coût ; la colonne **Instance** indique leur
  état d'exécution.
- Colonne **Instance** : `⏺` agent en cours, `▣` TUI opencode ouverte, `⏺▣` les
  deux, `—` aucune. Les instances sans identifiant de session sont comptées
  dans la ligne de statut.
- `Space` : ouvre la session sélectionnée dans son répertoire de travail.
  - Si Konsole est en mode **instance unique** (`org.kde.konsole`), un nouvel
    onglet est ajouté à la fenêtre Konsole.
  - Sinon, une **nouvelle fenêtre Konsole** est ouverte. Pour privilégier les
    onglets, active « Lancer toutes les fenêtres de Konsole dans un seul
    processus » dans les préférences de Konsole, puis redémarre Konsole.
  - La TUI aliases_menu reste ouverte. Si aucun terminal n’est trouvé, la
    commande `cd … && opencode --session …` est copiée dans le presse-papiers.
- `o` : ouvre/focus l’instance TUI existante (onglet Konsole exact si possible,
  sinon fenêtre terminal, sinon commande copiée dans le presse-papiers). Si
  aucune instance n’est ouverte, ouvre la session dans un nouvel onglet ou une
  nouvelle fenêtre selon le mode de Konsole.
- `v` : bascule la vue **date** (liste plate par période) / **arbre des
  dossiers** (hiérarchie récursive).
- Colonne **Git** : branche, nombre de fichiers modifiés/non suivis, avance/retard,
  et `↰` si le dépôt est dans un dossier parent. `i` ouvre le rapport Git complet
  (racine du dépôt, branche, upstream, remote de push, dernier commit, fichiers).
- `e` : ouvre le dossier sélectionné dans l’éditeur configuré (`codium` par
  défaut) — voir `~/.config/aliases_menu/config.toml`.
- Colonne **Projet** : libellé compact (`…/parent/projet`), désambiguïsé si deux
  projets partagent le même suffixe. Le survol de la table affiche le chemin
  complet ; `y` copie le chemin dans le presse-papiers.
- `s` : statistiques de la session (coût, tokens, derniers prompts, dernière réponse).
- `d` : affiche les documents de la session (`AGENTS.md`, `CLAUDE.md` existants,
  `opencode.json` / `opencode.jsonc` global et projet).
- `a` : uniquement `AGENTS.md` / `CLAUDE.md` ; `c` : uniquement la configuration.
- `t` : arbre du répertoire de la session.
- `x` : supprime la session après confirmation. Une session **active** est
  refusée avant la confirmation.
- `z` : archive la session (ou la désarchive si tu es dans la vue archives).
  Une session active est refusée.
- `Z` : bascule la vue **archives uniquement** (`archived=true`). Les sessions
  archivées sont marquées `🗄` et peuvent être désarchivées avec `z`.
- `Ctrl+→` / `Ctrl+←` : change d'onglet (clic souris aussi possible)

### Onglet Migration

- Liste la portée globale (`~/.claude` → `~/.config/opencode`) et chaque projet
  connu d'OpenCode, avec le nombre d'éléments Claude/OpenCode et un état
  (`à convertir`, `mixte`, `OpenCode seul`, `vide`).
- `C` : convertit la portée sélectionnée de Claude Code vers OpenCode.
  - aperçu détaillé avant écriture, validation par `y` / `Entrée` ;
  - sauvegarde complète dans `.claude-backup/<date>/` (sources + cibles
    existantes) et rapport `CONVERSION_REPORT.md` ;
  - les originaux Claude ne sont jamais modifiés.
- `A` : audit de bonnes pratiques avec score et actions prioritaires
  (AGENTS.md, tests, README, pyproject, lockfile, lint, CI, secrets, etc.).
- `s` : affiche le dernier rapport de conversion.
- `d` / `t` : documents Claude/OpenCode et arbre du projet.
- `r` : rescanne la liste.

La conversion couvre `CLAUDE.md`, `CLAUDE.local.md`, les permissions de
`.claude/settings*.json`, les commandes, agents, skills, règles, MCP, et
conserve les éléments non convertis (hooks, env, modèles Claude…) dans les
avertissements et la sauvegarde.

### Configuration d’aliases_menu

Fichier `~/.config/aliases_menu/config.toml` :

```toml
editor = "codium"          # commande de la touche e
sessions_view = "date"     # "date" ou "tree"
```

`editor` accepte des arguments (`"codium --new-window"`) et le placeholder
`{path}` ; sinon le chemin sélectionné est ajouté à la fin.

### Profils de contexte OpenCode

- Catalogue : `~/.config/aliases_menu/contexts.toml` et blocs Markdown dans
  `~/.config/aliases_menu/contexts/`.
- Profils fournis : `python-uv`, `pyqt6`, `textual`.
- `n` : nouvelle session OpenCode dans un dossier choisi (saisie + sous-dossiers
  suggérés), avec choix d’un profil, aperçu et taille. L’aperçu distingue les
  blocs communs à tous les profils et les blocs spécifiques au profil ; il est
  scrollable (molette ou PageDown). Le profil peut être écrit/fusionné dans le
  `AGENTS.md` du dossier (case cochée par défaut, sauvegarde de l’original),
  puis `opencode --session <id>` s’ouvre dans un nouvel onglet Konsole.
- `P` : gestionnaire de profils (tailles, blocs communs/spécifiques, détail et
  avertissements ; `e` édite `contexts.toml`, `d` ouvre le dossier des blocs,
  `r` recharge).
- `E` : ouvre `contexts.toml` dans Codium pour éditer les profils.
- Phase suivante : possibilité d’écrire un `AGENTS.md` dans le dossier cible,
  avec sauvegarde/fusion.

## Installation / usage

Aucune installation nécessaire : c'est un script autonome
([PEP 723](https://peps.python.org/pep-0723/)) avec ses dépendances déclarées en
en-tête. [`uv`](https://docs.astral.sh/uv/) les installe à la volée.

```bash
uv run aliases_menu.py
```

Ou directement depuis GitHub, sans cloner :

```bash
uv run https://raw.githubusercontent.com/<user>/alias-menu/main/aliases_menu.py
```

### Lancer depuis n'importe où

Ajoute un alias dans `~/.bash_aliases` :

```bash
alias am='uv run /chemin/vers/aliases_menu.py'
```

## Prérequis

- Python ≥ 3.11
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/)

## Licence

MIT — voir [LICENSE](LICENSE).
