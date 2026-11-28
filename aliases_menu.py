#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=0.40.0", "json5>=0.9", "pyyaml>=6"]
# ///
"""
Alias & Functions Browser — menu TUI style DietPi
Lancement : uv run ~/scripts/aliases_menu.py   ou   am
"""

import ast
import configparser
import fnmatch
import hashlib
import json
import os
import re
import readline
import shlex
import shutil
import subprocess
import textwrap
import time
import tomllib
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

import json5
import yaml
from rich.markup import escape

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button, Checkbox, DataTable, Footer, Header, Input, Label, OptionList, Static,
    TabbedContent, TabPane,
)

ALIASES_FILE   = Path.home() / ".bash_aliases"
FUNCTIONS_FILE = Path.home() / ".bash_functions"
UV_TOOLS_DIR   = Path.home() / ".local" / "share" / "uv" / "tools"
OPENCODE_BIN   = shutil.which("opencode") or str(Path.home() / ".opencode" / "bin" / "opencode")
OPENCODE_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "opencode"
ALIASES_MENU_CONFIG = (
    Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    / "aliases_menu" / "config.toml"
)
CONTEXTS_CONFIG = ALIASES_MENU_CONFIG.parent / "contexts.toml"
CONTEXTS_DIR = ALIASES_MENU_CONFIG.parent / "contexts"
CLAUDE_CONFIG_DIR   = Path.home() / ".claude"
CLAUDE_GLOBAL_JSON  = Path.home() / ".claude.json"
# Arborescences scannées pour trouver des projets gérés par uv (pyproject.toml + uv.lock).
# Ajoute d'autres répertoires ici si besoin.
UV_PROJECT_DIRS = [Path.home() / "Documents" / "Python", 
                    Path.home() / "Documents" / "Python" / "aaa_modules"]
_PROJECT_SCAN_PRUNE = {
    ".venv", "venv", "__pycache__", ".git", "node_modules",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
    "build", "dist", ".tox", ".idea", ".ipynb_checkpoints", ".cache",
    ".buildozer",
}
# Noms de dossiers indiquant un dépôt tiers téléchargé / un exemple / un
# exercice de formation plutôt qu'un projet personnel — utilisé uniquement
# pour filtrer les projets pip *non confirmés* (cf. find_pip_editable_projects) ;
# un projet dont l'install --editable est réellement retrouvée reste listé
# même si son chemin matche un de ces motifs.
_THIRDPARTY_ANCESTOR_NAMES = {"old", "libraries", "exemple_python_repo", "tests_exemples", "doc_python", "examples"}


def _short_path(path: str | Path) -> str:
    """Chemin relatif à la racine UV_PROJECT_DIRS la plus spécifique, ou ~/… sinon."""
    p = Path(path)
    best_depth, best_rel = -1, ""
    for root in UV_PROJECT_DIRS:
        try:
            rel = str(p.relative_to(root))
            depth = len(root.parts)
            if depth > best_depth:
                best_depth, best_rel = depth, rel if rel != "." else ""
        except ValueError:
            pass
    if best_depth >= 0:
        return best_rel or p.name
    try:
        relative = p.relative_to(Path.home())
        return "~" if str(relative) == "." else "~/" + str(relative)
    except ValueError:
        return str(p)


def _project_label(path: str | Path, segments: int = 2) -> str:
    """Libellé court d'un projet, en gardant les derniers segments du chemin."""
    short = _short_path(path)
    if segments <= 2 and len(short) <= 38 and short.count("/") <= 1:
        return short
    parts = Path(path).parts
    if len(parts) > segments:
        return "…/" + "/".join(parts[-segments:])
    return "…/" + "/".join(parts) if parts else short


def _compact_project_labels(paths: list[str]) -> dict[str, str]:
    """Libellés courts, désambiguïsés en ajoutant des segments si nécessaire."""
    labels = {path: _project_label(path, 2) for path in paths}
    for _ in range(6):
        groups: dict[str, list[str]] = {}
        for path, label in labels.items():
            groups.setdefault(label, []).append(path)
        duplicates = [group for group in groups.values() if len(group) > 1]
        if not duplicates:
            break
        for group in duplicates:
            for path in group:
                current = labels[path]
                used = current[2:].count("/") + 1 if current.startswith("…/") else 1
                labels[path] = _project_label(path, max(3, used + 1))
    return labels


def load_app_config() -> dict:
    """Configuration globale d'aliases_menu (éditeur, vue par défaut)."""
    data: dict = {}
    if ALIASES_MENU_CONFIG.is_file():
        try:
            data = tomllib.loads(ALIASES_MENU_CONFIG.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
    editor = data.get("editor")
    if not isinstance(editor, str) or not editor.strip():
        editor = "codium"
    view = data.get("sessions_view")
    if view not in ("date", "tree"):
        view = "date"
    return {"editor": editor, "sessions_view": view}


@dataclass(frozen=True)
class ContextBlock:
    id: str
    title: str
    body: str
    path: Path


@dataclass(frozen=True)
class ContextProfile:
    id: str
    title: str
    description: str
    blocks: tuple[ContextBlock, ...]

    @property
    def lines(self) -> int:
        return sum(len(block.body.splitlines()) for block in self.blocks)

    @property
    def content(self) -> str:
        return "\n\n".join(block.body.strip() for block in self.blocks)

    @property
    def summary(self) -> str:
        detail = self.description or ", ".join(block.id for block in self.blocks)
        return f"{self.title} — {detail} ({self.lines} lignes)"


def load_context_profiles() -> tuple[list[ContextProfile], list[str]]:
    """Charge contexts.toml et les blocs Markdown associés."""
    profiles: list[ContextProfile] = []
    errors: list[str] = []
    if not CONTEXTS_CONFIG.is_file():
        return [], [f"fichier absent : {_tilde(CONTEXTS_CONFIG)}"]
    try:
        data = tomllib.loads(CONTEXTS_CONFIG.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [], [f"{_tilde(CONTEXTS_CONFIG)} invalide : {exc}"]

    entries = data.get("profiles")
    if not isinstance(entries, dict):
        return [], ["aucune section [profiles] dans contexts.toml"]
    base_dir = CONTEXTS_DIR.resolve()
    for profile_id, raw in entries.items():
        if not isinstance(raw, dict):
            errors.append(f"profil {profile_id} invalide")
            continue
        block_ids = raw.get("blocks") or []
        if not isinstance(block_ids, list):
            errors.append(f"profil {profile_id} : blocks doit être une liste")
            continue
        blocks: list[ContextBlock] = []
        for block_id in block_ids:
            block_id = str(block_id)
            path = CONTEXTS_DIR / f"{block_id}.md"
            try:
                path.resolve().relative_to(base_dir)
            except (OSError, ValueError):
                errors.append(f"{profile_id} : bloc hors dossier {block_id!r}")
                continue
            if not path.is_file():
                errors.append(f"{profile_id} : bloc absent {block_id!r}")
                continue
            body = _read_text(path).strip()
            if not body:
                errors.append(f"{profile_id} : bloc vide {block_id!r}")
                continue
            title = next(
                (line[2:].strip() for line in body.splitlines()
                 if line.startswith("# ")),
                block_id,
            )
            blocks.append(ContextBlock(block_id, title, body, path))
        if blocks:
            profiles.append(ContextProfile(
                id=str(profile_id),
                title=str(raw.get("title") or profile_id),
                description=str(raw.get("description") or ""),
                blocks=tuple(blocks),
            ))
        else:
            errors.append(f"profil {profile_id} : aucun bloc valide")
    return profiles, errors


def compose_profile(profile: ContextProfile) -> str:
    return profile.content.strip() + "\n"


def _unique_backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
        counter += 1
    return candidate


def apply_profile_to_agents(directory: Path, profile: ContextProfile) -> tuple[bool, str]:
    """Écrit ou fusionne un profil dans AGENTS.md, avec sauvegarde."""
    target = directory / "AGENTS.md"
    if target.is_symlink():
        return False, f"{_tilde(target)} est un lien symbolique ; écriture refusée"
    if target.exists() and not target.is_file():
        return False, f"{_tilde(target)} existe mais n'est pas un fichier"
    content = compose_profile(profile).strip()
    start = f"<!-- aliases_menu:profile {profile.id}:start -->"
    end = f"<!-- aliases_menu:profile {profile.id}:end -->"
    section = (
        f"{start}\n"
        f"## Profil aliases_menu — {profile.title}\n\n"
        f"{content}\n\n"
        f"{end}\n"
    )
    try:
        if target.exists():
            existing = target.read_text(errors="replace")
            pattern = re.compile(
                re.escape(start) + r".*?" + re.escape(end),
                re.S,
            )
            if pattern.search(existing):
                updated = pattern.sub(lambda _match: section.rstrip(), existing)
            else:
                updated = existing.rstrip() + "\n\n" + section
            if updated == existing:
                return True, "AGENTS.md déjà à jour (aucune modification)"
            backup = _unique_backup(target)
            backup.write_text(existing)
            target.write_text(updated)
            return True, f"AGENTS.md fusionné (sauvegarde : {_tilde(backup)})"
        target.write_text(section)
        return True, "AGENTS.md créé"
    except OSError as exc:
        return False, f"écriture de AGENTS.md impossible : {exc}"




def _looks_like_thirdparty(d: Path, roots: list[Path]) -> bool:
    name_lower = d.name.lower()
    if name_lower.endswith("master") or name_lower.endswith("-main") or name_lower == "main":
        return True
    for root in roots:
        try:
            parts = d.relative_to(root).parts
        except ValueError:
            continue
        if any(p.lower() in _THIRDPARTY_ANCESTOR_NAMES for p in parts):
            return True
    return False

# Séparateurs lourds (===) → titres de section ; légers (---) → ignorés
_HEAVY_SEP_RE = re.compile(r"^=+$")
_LIGHT_SEP_RE = re.compile(r"^[-*]+$")
_ALIAS_RE     = re.compile(r"^alias\s+(\S+?)=(['\"])(.*)\2\s*(?:#.*)?$")
_ALIAS_NQ_RE  = re.compile(r"^alias\s+(\S+?)=(.*)")
_FUNC_DEF_RE  = re.compile(r"^(?:function\s+)?([a-zA-Z_]\w*)\s*\(\s*\)\s*\{?\s*$")
_HAS_ARGS_RE  = re.compile(r'\$[1-9@*]|\$\{[1-9]\}')
_TOOL_HEADER_RE = re.compile(r"^(\S+)\s+v(\S+)\s+\[(.*?)\]\s+\((.*?)\)$")
_TOOL_ENTRY_RE  = re.compile(r"^-\s+(\S+)\s+\((.*?)\)$")
_SITE_PKG_NOISE = {"__pycache__", "_virtualenv.py", "_virtualenv.pth"}

TAB_IDS = ["tab-alias", "tab-func", "tab-tools", "tab-dups", "tab-opencode", "tab-migration"]


# ─── Parsers ──────────────────────────────────────────────────────────────────

def _classify_comment(text: str) -> str:
    """Classifie le contenu d'une ligne de commentaire (après # et strip)."""
    if _HEAVY_SEP_RE.match(text):
        return "heavy"
    if not text or _LIGHT_SEP_RE.match(text):
        return "light"
    return "text"


def parse_aliases(path: Path) -> list[dict]:
    """Extrait alias + sections depuis ~/.bash_aliases."""
    entries: list[dict] = []
    pending: list[str] = []
    sec_buf: list[str] = []   # titres accumulés entre deux ===
    after_heavy = False

    if not path.exists():
        return entries

    for line in path.read_text().splitlines():
        s = line.strip()

        if not s:
            after_heavy = False
            sec_buf = []
            pending = []
            continue

        if s.startswith("#"):
            text = s[1:].strip()
            kind = _classify_comment(text)

            if kind == "heavy":
                if after_heavy and sec_buf:
                    # === titre === → section confirmée
                    title = " · ".join(t for t in sec_buf if t).strip()
                    if title:
                        entries.append({"type": "section", "title": title})
                    sec_buf = []
                    after_heavy = False
                    pending = []
                else:
                    after_heavy = True
                    sec_buf = []
            elif kind == "light":
                after_heavy = False
                sec_buf = []
            else:
                if after_heavy:
                    sec_buf.append(text)
                else:
                    pending.append(text)
            continue

        # Ligne non-commentaire
        if after_heavy and sec_buf:
            pending = sec_buf[:]      # titre orphelin → commentaire d'alias
        after_heavy = False
        sec_buf = []

        m = _ALIAS_RE.match(s)
        if m:
            name, cmd = m.group(1), m.group(3)
        else:
            m2 = _ALIAS_NQ_RE.match(s)
            if m2:
                name = m2.group(1)
                raw  = re.sub(r"\s+#.*$", "", m2.group(2).strip())
                cmd  = raw.strip("\"' ")
            else:
                pending = []
                continue

        entries.append({"type": "alias", "name": name, "cmd": cmd,
                        "comment": " · ".join(pending)})
        pending = []

    return entries


def parse_functions(path: Path) -> list[dict]:
    """Extrait fonctions + sections depuis ~/.bash_functions."""
    entries: list[dict] = []
    pending: list[str] = []
    sec_buf: list[str] = []
    after_heavy = False

    if not path.exists():
        return entries

    lines = path.read_text().splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()

        if not s:
            after_heavy = False
            sec_buf = []
            pending = []
            i += 1
            continue

        if s.startswith("#"):
            text = s[1:].strip()
            kind = _classify_comment(text)

            if kind == "heavy":
                if after_heavy and sec_buf:
                    title = " · ".join(t for t in sec_buf if t).strip()
                    if title:
                        entries.append({"type": "section", "title": title})
                    sec_buf = []
                    after_heavy = False
                    pending = []
                else:
                    after_heavy = True
                    sec_buf = []
            elif kind == "light":
                after_heavy = False
                sec_buf = []
            else:
                if after_heavy:
                    sec_buf.append(text)
                else:
                    pending.append(text)
            i += 1
            continue

        if after_heavy and sec_buf:
            pending = sec_buf[:]
        after_heavy = False
        sec_buf = []

        m = _FUNC_DEF_RE.match(s)
        if m:
            name = m.group(1)
            i += 1
            if "{" not in s:
                while i < len(lines) and "{" not in lines[i]:
                    i += 1
                i += 1
            body: list[str] = []
            depth = 1
            while i < len(lines) and depth > 0:
                raw_line = lines[i]
                stripped = raw_line.strip()
                depth += stripped.count("{") - stripped.count("}")
                if depth > 0:
                    body.append(raw_line.rstrip())
                i += 1
            body_text = "\n".join(body)
            entries.append({
                "type":     "func",
                "name":     name,
                "has_args": bool(_HAS_ARGS_RE.search(body_text)),
                "comment":  " · ".join(pending),
                "body":     body_text,
            })
            pending = []
        else:
            pending = []
            i += 1

    return entries


def _parse_uv_tool_installs() -> list[dict]:
    """Liste les points d'entrée des outils installés globalement via `uv tool install`."""
    entries: list[dict] = []
    try:
        result = subprocess.run(
            ["uv", "tool", "list", "--show-paths", "--show-python"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return entries
    if result.returncode != 0:
        return entries

    current: dict | None = None
    for raw in result.stdout.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        m_header = _TOOL_HEADER_RE.match(line)
        if m_header:
            current = {
                "tool":     m_header.group(1),
                "version":  m_header.group(2),
                "python":   m_header.group(3),
                "tool_dir": m_header.group(4),
            }
            continue
        m_entry = _TOOL_ENTRY_RE.match(line)
        if m_entry and current:
            entries.append({
                "type":     "tool",
                "source":   "uv-tool",
                "tool":     current["tool"],
                "version":  current["version"],
                "python":   current["python"],
                "tool_dir": current["tool_dir"],
                "venv_dir": current["tool_dir"],
                "name":     m_entry.group(1),
                "path":     m_entry.group(2),
                "is_root":  False,
            })

    return entries


def _is_uv_project(dir_: Path, pyproject_text: str) -> bool:
    """Un projet est considéré 'uv' s'il a un uv.lock, une section [tool.uv], ou un venv créé par uv."""
    if (dir_ / "uv.lock").exists():
        return True
    if "[tool.uv]" in pyproject_text:
        return True
    cfg = dir_ / ".venv" / "pyvenv.cfg"
    if cfg.exists():
        try:
            return "uv" in cfg.read_text().lower()
        except OSError:
            return False
    return False


def _venv_python_version(venv_dir: Path) -> str:
    cfg = venv_dir / "pyvenv.cfg"
    if not cfg.exists():
        return ""
    for line in cfg.read_text().splitlines():
        if line.strip().startswith("version"):
            return line.split("=", 1)[1].strip()
    return ""


def find_uv_projects(roots: list[Path], max_depth: int = 6) -> list[dict]:
    """Scanne des arborescences (par défaut ~/Documents/Python) à la recherche de
    projets gérés par uv (pyproject.toml + uv.lock / [tool.uv] / venv créé par uv),
    et en extrait les points d'entrée déclarés dans [project.scripts]."""
    entries: list[dict] = []
    roots_set = {str(r) for r in roots}
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            d = Path(dirpath)
            depth = len(d.relative_to(root).parts)
            # Ignore les noms connus + tout répertoire qui est lui-même un venv
            # (pyvenv.cfg), peu importe son nom, pour ne pas remonter de "projets"
            # qui sont en fait des paquets installés dans un environnement virtuel.
            dirnames[:] = [
                n for n in dirnames
                if n not in _PROJECT_SCAN_PRUNE and not (d / n / "pyvenv.cfg").exists()
            ]
            if depth >= max_depth:
                dirnames[:] = []
            if "pyproject.toml" not in filenames or str(d) in roots_set or str(d) in seen:
                continue

            try:
                text = (d / "pyproject.toml").read_text()
            except OSError:
                continue
            if not _is_uv_project(d, text):
                continue

            try:
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                data = {}
            project = data.get("project", {})
            name = project.get("name", d.name)
            version = project.get("version", "")
            venv_dir = d / ".venv"
            python = _venv_python_version(venv_dir) if venv_dir.exists() else ""

            scripts: dict = {}
            scripts.update(project.get("scripts", {}) or {})
            scripts.update(project.get("gui-scripts", {}) or {})

            if scripts:
                for script_name in scripts:
                    exe = venv_dir / "bin" / script_name
                    entries.append({
                        "type":     "tool",
                        "source":   "project",
                        "tool":     name,
                        "version":  version,
                        "python":   python,
                        "tool_dir": str(d),
                        "venv_dir": str(venv_dir),
                        "name":     script_name,
                        "path":     str(exe) if exe.exists() else "(non installé — uv sync requis)",
                        "is_root":  False,
                    })
            else:
                entries.append({
                    "type":     "tool",
                    "source":   "project",
                    "tool":     name,
                    "version":  version,
                    "python":   python,
                    "tool_dir": str(d),
                    "venv_dir": str(venv_dir),
                    "name":     name,
                    "path":     str(d),
                    "is_root":  True,
                })

            # ne pas redescendre dans un projet déjà identifié
            seen.add(str(d))
            dirnames[:] = []

    return entries


def _is_real_setup_py(path: Path) -> bool:
    """Un setup.py de packaging appelle réellement setup() via setuptools/distutils
    — ça écarte les modules qui s'appellent juste 'setup.py' par coïncidence
    (ex: un sous-module 'configuration initiale' sans aucun rapport au packaging)."""
    try:
        text = path.read_text()
    except OSError:
        return False
    return "setup(" in text and ("setuptools" in text or "distutils" in text)


def _pip_project_health(d: Path) -> bool:
    """Critère minimal de 'bonne santé' : un descripteur de build exploitable
    (pyproject.toml avec [project]/[build-system], setup.cfg avec [metadata],
    ou un setup.py qui appelle vraiment setup())."""
    pyproject = d / "pyproject.toml"
    if pyproject.exists():
        try:
            text = pyproject.read_text()
        except OSError:
            text = ""
        if "[build-system]" in text or "[project]" in text:
            return True

    setup_cfg = d / "setup.cfg"
    if setup_cfg.exists():
        cp = configparser.ConfigParser()
        try:
            cp.read(setup_cfg)
            if cp.has_section("metadata"):
                return True
        except (OSError, configparser.Error):
            pass

    setup_py = d / "setup.py"
    return setup_py.exists() and _is_real_setup_py(setup_py)


def _find_all_venvs(roots: list[Path], max_depth: int = 8) -> list[Path]:
    """Liste tous les venvs (n'importe quel nom, détecté via pyvenv.cfg) sous
    les arborescences données — un package éditable peut être installé dans
    le venv d'un *autre* projet (dépendance locale partagée), pas seulement
    dans son propre venv."""
    venvs: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            d = Path(dirpath)
            if "pyvenv.cfg" in filenames:
                venvs.append(d)
                dirnames[:] = []
                continue
            depth = len(d.relative_to(root).parts)
            # Repère les sous-dossiers qui sont eux-mêmes des venvs (pyvenv.cfg)
            # *avant* de filtrer via _PROJECT_SCAN_PRUNE (qui exclut ".venv"/"venv"
            # du parcours) — sinon on ne les visiterait jamais.
            kept = []
            for n in dirnames:
                if (d / n / "pyvenv.cfg").exists():
                    venvs.append(d / n)
                elif n not in _PROJECT_SCAN_PRUNE:
                    kept.append(n)
            dirnames[:] = kept
            if depth >= max_depth:
                dirnames[:] = []
    return venvs


def _site_packages_dir(venv_dir: Path) -> Path | None:
    lib = venv_dir / "lib"
    if not lib.is_dir():
        return None
    for py_dir in sorted(lib.glob("python3.*")):
        cand = py_dir / "site-packages"
        if cand.is_dir():
            return cand
    return None


def _editable_markers_in(site_packages: Path) -> list[dict]:
    """Recense, dans site_packages, tous les marqueurs d'install --editable
    (direct_url.json moderne ou .egg-link historique) et le répertoire cible
    réel de chacun — c'est le signe qu'un package est *vraiment* installé,
    pas juste un dossier qui ressemble à un projet."""
    found: list[dict] = []

    for dist_info in site_packages.glob("*.dist-info"):
        direct_url = dist_info / "direct_url.json"
        if not direct_url.exists():
            continue
        try:
            data = json.loads(direct_url.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not data.get("dir_info", {}).get("editable"):
            continue
        url = data.get("url", "")
        if not url.startswith("file://"):
            continue
        try:
            target = Path(url[len("file://"):]).resolve()
        except OSError:
            continue
        stem = dist_info.name[: -len(".dist-info")]
        name, _, version = stem.rpartition("-") if "-" in stem else (stem, "", "")
        found.append({"target": target, "name": name or stem, "version": version, "dist_info": dist_info})

    for egg_link in site_packages.glob("*.egg-link"):
        try:
            first_line = egg_link.read_text().splitlines()[0].strip()
        except (OSError, IndexError):
            continue
        if not first_line:
            continue
        try:
            target = Path(first_line).resolve()
        except OSError:
            continue
        found.append({"target": target, "name": egg_link.stem, "version": "", "dist_info": None})

    return found


def _entry_points_from_dist_info(dist_info: Path | None) -> dict:
    if dist_info is None:
        return {}
    ep_file = dist_info / "entry_points.txt"
    if not ep_file.exists():
        return {}
    cp = configparser.ConfigParser()
    try:
        cp.read_string(ep_file.read_text())
    except (OSError, configparser.Error):
        return {}
    if not cp.has_section("console_scripts"):
        return {}
    return dict(cp.items("console_scripts"))


def _setup_cfg_metadata(cfg_path: Path) -> tuple[str, str]:
    cp = configparser.ConfigParser()
    try:
        cp.read(cfg_path)
    except (OSError, configparser.Error):
        return "", ""
    if not cp.has_section("metadata"):
        return "", ""
    return cp.get("metadata", "name", fallback=""), cp.get("metadata", "version", fallback="")


def _setup_cfg_console_scripts(cfg_path: Path) -> dict:
    cp = configparser.ConfigParser()
    try:
        cp.read(cfg_path)
    except (OSError, configparser.Error):
        return {}
    if not cp.has_section("options.entry_points"):
        return {}
    scripts: dict = {}
    for line in cp.get("options.entry_points", "console_scripts", fallback="").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, val = line.partition("=")
        scripts[key.strip()] = val.strip()
    return scripts


def _local_egg_info(d: Path) -> Path | None:
    matches = sorted(d.glob("*.egg-info"))
    return matches[0] if matches else None


def _read_pkg_info_name_version(pkg_info: Path) -> tuple[str, str]:
    name = version = ""
    try:
        for line in pkg_info.read_text(errors="replace").splitlines():
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
            if name and version:
                break
    except OSError:
        pass
    return name, version


def _pip_project_identity(d: Path) -> tuple[str, str, dict]:
    """Détermine (nom, version, points d'entrée déclarés) d'un projet pip
    'classique' à partir des descripteurs disponibles, par ordre de
    préférence : pyproject.toml [project], setup.cfg [metadata] /
    [options.entry_points], puis egg-info/PKG-INFO si le projet a déjà été
    construit/installé localement (`setup.py develop` / `pip install -e .`)."""
    name = version = ""
    scripts: dict = {}

    pyproject = d / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomllib.loads(pyproject.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project", {})
        name = project.get("name", "")
        version = project.get("version", "")
        scripts.update(project.get("scripts", {}) or {})
        scripts.update(project.get("gui-scripts", {}) or {})

    setup_cfg = d / "setup.cfg"
    if setup_cfg.exists():
        cfg_name, cfg_version = _setup_cfg_metadata(setup_cfg)
        name = name or cfg_name
        version = version or cfg_version
        if not scripts:
            scripts.update(_setup_cfg_console_scripts(setup_cfg))

    egg_info = _local_egg_info(d)
    if egg_info is not None:
        pkg_info = egg_info / "PKG-INFO"
        if pkg_info.exists():
            egg_name, egg_version = _read_pkg_info_name_version(pkg_info)
            name = name or egg_name
            version = version or egg_version
        if not scripts:
            scripts.update(_entry_points_from_dist_info(egg_info))

    return name or d.name, version, scripts


def find_pip_editable_projects(roots: list[Path], skip_dirs: set[str], max_depth: int = 6) -> list[dict]:
    """Cherche, sous les mêmes arborescences que les projets uv, les projets
    pip 'classiques' (setup.py/setup.cfg/pyproject.toml, sans gestion uv).
    Quand un venv — le leur ou celui d'un *autre* projet (dépendance locale
    partagée, p.ex. une bibliothèque maison réutilisée par plusieurs scripts)
    — contient réellement leur marqueur --editable, on récupère les infos
    précises (nom/version/points d'entrée) depuis cette install confirmée.
    Sinon, le projet est quand même listé tant qu'il présente un critère de
    bonne santé minimal : un descripteur de build exploitable et un nom
    résoluble (pyproject.toml [project], setup.cfg [metadata], ou egg-info
    s'il a déjà été construit) — c'est le signe qu'il est réellement
    installable, même si l'install actuelle a été faite ailleurs ou plus."""
    installed: dict[str, dict] = {}
    for venv_dir in _find_all_venvs(roots):
        site_packages = _site_packages_dir(venv_dir)
        if site_packages is None:
            continue
        for marker in _editable_markers_in(site_packages):
            target = marker["target"]
            if not target.is_dir():
                continue
            key = str(target)
            prev = installed.get(key)
            # Préfère le venv local du projet (si on en retrouve un), sinon le
            # premier venv (tiers) où l'éditable a été repéré.
            is_local = venv_dir.parent == target
            if prev is None or (is_local and not prev["_local"]):
                installed[key] = {
                    "venv_dir": venv_dir, "name": marker["name"],
                    "version": marker["version"], "dist_info": marker["dist_info"],
                    "_local": is_local,
                }

    entries: list[dict] = []
    roots_set = {str(r) for r in roots}
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, _filenames in os.walk(root):
            d = Path(dirpath)
            depth = len(d.relative_to(root).parts)
            dirnames[:] = [
                n for n in dirnames
                if n not in _PROJECT_SCAN_PRUNE and not (d / n / "pyvenv.cfg").exists()
            ]
            if depth >= max_depth:
                dirnames[:] = []
            if str(d) in roots_set or str(d) in skip_dirs or str(d) in seen or not _pip_project_health(d):
                continue

            confirmed = installed.get(str(d))
            if confirmed is None and _looks_like_thirdparty(d, roots):
                continue
            decl_name, decl_version, decl_scripts = _pip_project_identity(d)

            if confirmed:
                venv_dir = confirmed["venv_dir"]
                name = confirmed["name"] or decl_name
                version = confirmed["version"] or decl_version
                scripts = decl_scripts or _entry_points_from_dist_info(confirmed["dist_info"])
            else:
                local_venv = d / ".venv"
                venv_dir = local_venv if local_venv.exists() else None
                name, version, scripts = decl_name, decl_version, decl_scripts

            python = _venv_python_version(venv_dir) if venv_dir else ""

            if scripts:
                for script_name in scripts:
                    exe = (venv_dir / "bin" / script_name) if venv_dir else None
                    entries.append({
                        "type":     "tool",
                        "source":   "pip-editable",
                        "tool":     name,
                        "version":  version,
                        "python":   python,
                        "tool_dir": str(d),
                        "venv_dir": str(venv_dir) if venv_dir else str(d),
                        "name":     script_name,
                        "path":     str(exe) if exe and exe.exists() else "(non installé — pip install -e . requis)",
                        "is_root":  False,
                    })
            else:
                entries.append({
                    "type":     "tool",
                    "source":   "pip-editable",
                    "tool":     name,
                    "version":  version,
                    "python":   python,
                    "tool_dir": str(d),
                    "venv_dir": str(venv_dir) if venv_dir else str(d),
                    "name":     name,
                    "path":     str(d),
                    "is_root":  True,
                })

            seen.add(str(d))
            dirnames[:] = []

    # Dédupliquer les packages non-confirmés (venv_dir == tool_dir) de même
    # (nom, version) : une copie de travail dans un sous-dossier temporaire
    # (ex: Qt6/test_conversion/…) peut avoir un descripteur identique.
    # On garde l'occurrence la moins profonde par rapport à la racine de scan
    # la plus proche — c'est le plus souvent la version canonique dans aaa_modules.
    def _depth_from_roots(tool_dir: str) -> int:
        p = Path(tool_dir)
        best = 9999
        for r in roots:
            try:
                best = min(best, len(p.relative_to(r).parts))
            except ValueError:
                pass
        return best

    confirmed_dirs = {e["tool_dir"] for e in entries if e["venv_dir"] != e["tool_dir"]}
    seen_uc: dict[tuple[str, str], int] = {}   # (nom_lower, version) → index retenu
    to_keep: list[bool] = []
    for i, e in enumerate(entries):
        if e["tool_dir"] in confirmed_dirs:
            to_keep.append(True)
            continue
        key = (e["name"].lower(), e["version"])
        prev = seen_uc.get(key)
        if prev is None:
            seen_uc[key] = i
            to_keep.append(True)
        elif _depth_from_roots(e["tool_dir"]) < _depth_from_roots(entries[prev]["tool_dir"]):
            entries[prev]["_dup_reason"] = "copie"
            entries[prev]["_dup_canonical"] = e["tool_dir"]
            to_keep[prev] = False
            seen_uc[key] = i
            to_keep.append(True)
        else:
            e["_dup_reason"] = "copie"
            e["_dup_canonical"] = entries[seen_uc[key]]["tool_dir"]
            to_keep.append(False)
    kept = [e for e, k in zip(entries, to_keep) if k]
    dups = [e for e, k in zip(entries, to_keep) if not k]
    return kept, dups


def parse_uv_tools() -> tuple[list[dict], list[dict]]:
    """Combine les outils installés globalement (`uv tool install`), les
    projets uv trouvés sous UV_PROJECT_DIRS, et les projets pip --editable
    (même arborescence, hors dossiers déjà classés comme uv).
    Retourne (entrées_retenues, doublons_filtrés)."""
    uv_tool_entries = _parse_uv_tool_installs()
    project_entries = find_uv_projects(UV_PROJECT_DIRS)
    uv_project_dirs = {e["tool_dir"] for e in project_entries}
    pip_entries, pip_dups = find_pip_editable_projects(UV_PROJECT_DIRS, uv_project_dirs)

    # Déduplication cross-sources : un pip-editable non confirmé (pas de venv réel)
    # dont le nom de package coïncide avec un projet uv est redondant — la version
    # uv est la référence canonique.
    uv_names = {e["tool"].lower() for e in uv_tool_entries + project_entries}
    filtered_pip: list[dict] = []
    cross_dups: list[dict] = []
    for e in pip_entries:
        if e["venv_dir"] != e["tool_dir"] or e["tool"].lower() not in uv_names:
            filtered_pip.append(e)
        else:
            canon = next((x for x in uv_tool_entries + project_entries
                          if x["tool"].lower() == e["tool"].lower()), None)
            e["_dup_reason"] = "pip/uv"
            e["_dup_canonical"] = canon["tool_dir"] if canon else ""
            cross_dups.append(e)

    return uv_tool_entries + project_entries + filtered_pip, pip_dups + cross_dups


def tool_install_state(e: dict) -> str:
    """'uv' si le point d'entrée est bien dans le venv du projet/outil, sinon 'pip'."""
    if e.get("is_root"):
        return "pip" if e.get("source") == "pip-editable" else "uv"
    try:
        resolved = Path(e["path"]).resolve()
        base = Path(e["venv_dir"]).resolve()
        resolved.relative_to(base)
        return "uv"
    except (OSError, ValueError):
        return "pip"


def tool_structure_summary(venv_dir: str, limit: int = 60) -> str:
    """Résumé du contenu de site-packages du venv (outil uv ou projet)."""
    lib = Path(venv_dir) / "lib"
    site_packages = None
    if lib.is_dir():
        for py_dir in sorted(lib.glob("python3.*")):
            candidate = py_dir / "site-packages"
            if candidate.is_dir():
                site_packages = candidate
                break
    if site_packages is None:
        return "(pas de venv — install à faire)"

    names = sorted(p.name for p in site_packages.iterdir() if p.name not in _SITE_PKG_NOISE)
    pretty = [n + "/" if (site_packages / n).is_dir() else n for n in names]
    text = ", ".join(pretty) if pretty else "(vide)"
    if len(text) > limit:
        text = text[: limit - 1].rstrip(", ") + "…"
    return text


_TREE_NO_DESCEND = {"site-packages", "__pycache__", ".git", "node_modules",
                    ".mypy_cache", ".pytest_cache", ".ruff_cache"}


def render_dir_tree(root: Path, max_depth: int = 3, max_per_dir: int = 40) -> str:
    """Arbre ASCII du répertoire d'installation, bridé pour rester lisible
    (ne descend pas dans site-packages/__pycache__ etc., ni au-delà de max_depth)."""
    lines: list[str] = [str(root)]

    def walk(dir_: Path, prefix: str, depth: int) -> None:
        try:
            children = sorted(dir_.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        children = [c for c in children if c.name not in _SITE_PKG_NOISE]
        shown = children[:max_per_dir]
        hidden = len(children) - len(shown)
        for i, child in enumerate(shown):
            last = (i == len(shown) - 1) and hidden == 0
            branch = "└─ " if last else "├─ "
            label = child.name + ("/" if child.is_dir() else "")
            lines.append(f"{prefix}{branch}{label}")
            if child.is_dir() and depth < max_depth and child.name not in _TREE_NO_DESCEND:
                walk(child, prefix + ("   " if last else "│  "), depth + 1)
        if hidden > 0:
            lines.append(f"{prefix}└─ … ({hidden} de plus)")

    if root.is_dir():
        walk(root, "", 1)
    else:
        lines.append("(répertoire introuvable)")
    return "\n".join(lines)


# ─── Sessions opencode ────────────────────────────────────────────────────────

def _opencode_api(method: str, path: str, cwd: Path | None = None,
                  data: dict | None = None) -> dict | None:
    """Appelle l'API locale d'opencode via le CLI (service et auth gérés par lui).
    Retourne le JSON décodé, {} pour une réponse vide, None en cas d'échec."""
    command = [OPENCODE_BIN, "api", method, path]
    if data is not None:
        command += ["--data", json.dumps(data, ensure_ascii=False)]
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Le CLI peut précéder le JSON de quelques lignes de log.
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(raw[start:end + 1])
            except json.JSONDecodeError:
                pass
    return None


def list_opencode_sessions(archived: bool | None = False) -> list[dict] | None:
    """Toutes les sessions racines (hors sous-agents), de la plus récente à la
    plus ancienne. `archived=False` exclut les archivées, `True` ne retourne
    que les archivées, `None` retourne les deux. None si l'API est injoignable."""
    sessions: list[dict] = []
    seen: set[str] = set()
    cursor: str | None = None
    got_response = False
    for _ in range(20):
        path = "/api/session?limit=100&parentID=null"
        if archived is not None:
            path += "&archived=" + ("true" if archived else "false")
        if cursor:
            path += "&cursor=" + quote(cursor, safe="")
        data = _opencode_api("GET", path)
        if data is None:
            return sessions if got_response else None
        got_response = True
        page = data.get("data") or []
        for s in page:
            sid = s.get("id")
            if sid and sid not in seen:
                seen.add(sid)
                s.setdefault("type", "session")
                if archived is not None:
                    s.setdefault("_archived", archived)
                sessions.append(s)
        cursor = (data.get("cursor") or {}).get("next")
        # Le serveur renvoie parfois un curseur "next" alors que la page suivante est vide.
        if not page or not cursor:
            break
    return sessions


def list_active_sessions() -> set[str]:
    """IDs des sessions actuellement en cours d'exécution."""
    data = _opencode_api("GET", "/api/session/active")
    if not data:
        return set()
    return {
        sid for sid, state in (data.get("data") or {}).items()
        if isinstance(state, dict) and state.get("type") == "running"
    }


_OPENCODE_NON_TUI_COMMANDS = {
    "api", "serve", "session", "mcp", "debug", "run", "models", "stats",
    "service", "acp", "plugin", "auth", "upgrade", "uninstall", "pair",
    "reload", "account", "console",
}


def _read_proc_argv(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _read_proc_link(pid: int, name: str) -> str:
    try:
        return os.readlink(f"/proc/{pid}/{name}")
    except OSError:
        return ""


def _proc_parent_pid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    end = stat.rfind(")")
    if end < 0:
        return 0
    fields = stat[end + 2:].split()
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return 0


def _pid_ancestors(pid: int) -> list[int]:
    ancestors: list[int] = []
    seen: set[int] = set()
    while pid and pid not in seen:
        ancestors.append(pid)
        seen.add(pid)
        pid = _proc_parent_pid(pid)
    return ancestors


def list_local_opencode_instances() -> dict:
    """Repère les TUI opencode locales.

    Retourne {"by_session": {sid: [info…]}, "unidentified": n}. Les processus
    `opencode` sans `--session` (ou sans identifiant lisible) sont comptés
    globalement : impossible de les rattacher à une session précise.
    """
    by_session: dict[str, list[dict]] = {}
    unidentified = 0
    try:
        proc_entries = list(Path("/proc").iterdir())
    except OSError:
        return {"by_session": {}, "unidentified": 0}
    for entry in proc_entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        argv = _read_proc_argv(pid)
        if not argv:
            continue
        if Path(argv[0]).name != "opencode":
            continue
        if any("opencode-pty" in arg for arg in argv):
            continue

        session_id: str | None = None
        index = 1
        while index < len(argv):
            arg = argv[index]
            if arg in ("--session", "-s") and index + 1 < len(argv):
                candidate = argv[index + 1]
                if candidate.startswith("ses_"):
                    session_id = candidate
                break
            if arg.startswith("--session="):
                candidate = arg.split("=", 1)[1]
                if candidate.startswith("ses_"):
                    session_id = candidate
                break
            if arg.startswith("-s="):
                candidate = arg.split("=", 1)[1]
                if candidate.startswith("ses_"):
                    session_id = candidate
                break
            index += 1

        first_positional = next(
            (arg for arg in argv[1:] if not arg.startswith("-")), None
        )
        if first_positional in _OPENCODE_NON_TUI_COMMANDS:
            continue

        info = {
            "pid": pid,
            "session_id": session_id,
            "cwd": _read_proc_link(pid, "cwd"),
            "tty": _read_proc_link(pid, "fd/0"),
        }
        if session_id:
            by_session.setdefault(session_id, []).append(info)
        else:
            unidentified += 1
    return {"by_session": by_session, "unidentified": unidentified}


def _run_ok(command: list[str], timeout: float = 5) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return result.returncode == 0, result.stdout


def _copy_to_clipboard(text: str) -> bool:
    for command in (
        ["xclip", "-selection", "clipboard"],
        ["wl-copy"],
    ):
        if not shutil.which(command[0]):
            continue
        try:
            result = subprocess.run(command, input=text.encode(), timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return True
    return False


def _focus_terminal_window(pid: int) -> bool:
    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return False
    ancestors = {str(value) for value in _pid_ancestors(pid)}
    ok, windows = _run_ok([wmctrl, "-l", "-p"])
    if not ok:
        return False
    for line in windows.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 3 and parts[2] in ancestors:
            focused, _ = _run_ok([wmctrl, "-i", "-a", parts[0]])
            if focused:
                return True
    return False


def _focus_konsole_instance(pid: int) -> bool:
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    wmctrl = shutil.which("wmctrl")
    if not qdbus or not wmctrl:
        return False
    ok, services = _run_ok([qdbus])
    if not ok:
        return False
    ancestors = set(_pid_ancestors(pid))
    for service in services.splitlines():
        service = service.strip()
        if not service.startswith("org.kde.konsole-"):
            continue
        try:
            konsole_pid = int(service.rsplit("-", 1)[1])
        except (IndexError, ValueError):
            continue
        ok, tree = _run_ok([qdbus, service])
        if not ok:
            continue
        for session_id in re.findall(r"/Sessions/(\d+)", tree):
            ok_pid, process_pid = _run_ok([
                qdbus, service, f"/Sessions/{session_id}",
                "org.kde.konsole.Session.processId",
            ])
            ok_fg, foreground_pid = _run_ok([
                qdbus, service, f"/Sessions/{session_id}",
                "org.kde.konsole.Session.foregroundProcessId",
            ])
            try:
                session_match = ok_pid and int(process_pid) in ancestors
                foreground_match = ok_fg and int(foreground_pid) in ancestors
            except ValueError:
                continue
            if not (session_match or foreground_match):
                continue

            _run_ok([
                qdbus, service, "/Windows/1",
                "org.kde.konsole.Window.setCurrentSession", session_id,
            ])
            ok, windows = _run_ok([wmctrl, "-l", "-p"])
            if not ok:
                return False
            for line in windows.splitlines():
                parts = line.split(None, 4)
                if len(parts) >= 3 and parts[2] == str(konsole_pid):
                    focused, _ = _run_ok([wmctrl, "-i", "-a", parts[0]])
                    return focused
    return False


def _focus_opencode_instance(info: dict) -> tuple[bool, str]:
    pid = int(info.get("pid") or 0)
    if pid and _focus_konsole_instance(pid):
        return True, "onglet Konsole activé"
    if pid and _focus_terminal_window(pid):
        return True, "fenêtre terminal activée"

    directory = info.get("cwd") or "."
    session_id = info.get("session_id")
    command = f"cd '{directory}' && opencode"
    if session_id:
        command += f" --session {session_id}"
    if _copy_to_clipboard(command):
        return True, f"commande copiée : {command}"
    return False, f"commande : {command}"


def _konsole_single_instance() -> bool:
    """Vrai si Konsole est en mode « instance unique » (service org.kde.konsole).

    Sans ce mode, `konsole --new-tab` ne peut pas ajouter d'onglet à une fenêtre
    existante : il démarre un nouveau processus, qui peut rester invisible.
    """
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus:
        return False
    ok, _ = _run_ok([qdbus, "org.kde.konsole"])
    return ok


def _terminal_tab_command(directory: Path, session_id: str,
                          new_tab: bool = True) -> tuple[str, list[str]] | None:
    """Commande pour ouvrir opencode dans un nouvel onglet / fenêtre de terminal.

    Konsole est privilégié (onglet dans la fenêtre existante), puis les autres
    émulateurs connus. Le `cwd` est aussi passé à Popen pour les terminaux qui
    n'ont pas d'option de répertoire de travail.
    """
    opencode_args = [OPENCODE_BIN, "--session", session_id]
    candidates: list[tuple[str, list[str]]] = []
    konsole = shutil.which("konsole")
    if konsole:
        command = [konsole]
        if new_tab:
            command.append("--new-tab")
        command += ["--workdir", str(directory), "-e", *opencode_args]
        candidates.append(("Konsole", command))
    gnome = shutil.which("gnome-terminal")
    if gnome:
        candidates.append(("GNOME Terminal", [
            gnome, "--tab", "--working-directory", str(directory), "--",
            *opencode_args,
        ]))
    xfce = shutil.which("xfce4-terminal")
    if xfce:
        candidates.append(("Xfce Terminal", [
            xfce, "--tab", "--working-directory", str(directory), "-x",
            *opencode_args,
        ]))
    kitty = shutil.which("kitty")
    if kitty:
        candidates.append(("Kitty", [
            kitty, "--directory", str(directory), *opencode_args,
        ]))
    alacritty = shutil.which("alacritty")
    if alacritty:
        candidates.append(("Alacritty", [
            alacritty, "--working-directory", str(directory), "-e",
            *opencode_args,
        ]))
    xterm = shutil.which("xterm")
    if xterm:
        candidates.append(("xterm", [xterm, "-e", *opencode_args]))
    return candidates[0] if candidates else None


def launch_opencode_tab(session_id: str, directory: Path) -> tuple[bool, str]:
    """Ouvre `opencode --session <id>` dans un terminal, sans suspendre la TUI."""
    new_tab = _konsole_single_instance()
    candidate = _terminal_tab_command(directory, session_id, new_tab=new_tab)
    if candidate:
        label, command = candidate
        try:
            subprocess.Popen(
                command,
                cwd=str(directory),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return False, f"échec de l'ouverture de {label} : {exc}"
        if label == "Konsole" and not new_tab:
            return True, "nouvelle fenêtre Konsole"
        if label in ("Konsole", "GNOME Terminal", "Xfce Terminal"):
            return True, f"nouvel onglet {label}"
        return True, f"nouveau terminal {label}"

    command = f"cd '{directory}' && opencode --session {session_id}"
    if _copy_to_clipboard(command):
        return False, f"aucun terminal détecté — commande copiée : {command}"
    return False, f"aucun terminal détecté — commande : {command}"


def _git_run(directory: Path, args: list[str], timeout: float = 5):
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        return subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


_GIT_CACHE: dict[str, tuple[float, dict]] = {}
_GIT_CACHE_TTL = 20.0


def git_snapshot(directory: Path, force: bool = False) -> dict:
    """Résumé git rapide du dossier, en remontant vers les parents."""
    key = str(directory)
    now = time.time()
    if not force:
        cached = _GIT_CACHE.get(key)
        if cached and now - cached[0] < _GIT_CACHE_TTL:
            return cached[1]

    result: dict = {"repo": None, "directory": str(directory)}
    if not directory.is_dir():
        result["error"] = "répertoire introuvable"
        _GIT_CACHE[key] = (now, result)
        return result

    rev = _git_run(directory, ["rev-parse", "--show-toplevel"])
    if rev is None:
        result["error"] = "git introuvable"
        _GIT_CACHE[key] = (now, result)
        return result
    if rev.returncode != 0:
        _GIT_CACHE[key] = (now, result)
        return result

    root_text = rev.stdout.strip()
    if not root_text:
        _GIT_CACHE[key] = (now, result)
        return result
    root = Path(root_text)
    result["repo"] = str(root)

    branch_run = _git_run(directory, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_run.stdout.strip() if branch_run and branch_run.returncode == 0 else "HEAD"
    result["branch"] = branch or "HEAD"

    status_run = _git_run(
        directory, ["status", "--porcelain=v1", "--branch"]
    )
    status_lines: list[str] = []
    header = ""
    if status_run and status_run.returncode == 0:
        all_lines = status_run.stdout.splitlines()
        if all_lines and all_lines[0].startswith("##"):
            header = all_lines[0]
            status_lines = all_lines[1:]
        else:
            status_lines = all_lines
    result["untracked"] = sum(1 for line in status_lines if line.startswith("??"))
    result["changed"] = len(status_lines) - result["untracked"]
    result["ahead"] = 0
    result["behind"] = 0
    result["upstream"] = ""
    if "..." in header:
        result["upstream"] = header.split("...", 1)[1].split(" ", 1)[0].strip()
    bracket = re.search(r"\[(.*?)\]", header)
    if bracket:
        for part in bracket.group(1).split(","):
            part = part.strip()
            if part.startswith("ahead "):
                try:
                    result["ahead"] = int(part[6:])
                except ValueError:
                    pass
            elif part.startswith("behind "):
                try:
                    result["behind"] = int(part[7:])
                except ValueError:
                    pass

    remote_run = _git_run(directory, ["remote", "-v"])
    remotes = remote_run.stdout.splitlines() if remote_run and remote_run.returncode == 0 else []
    result["remotes"] = remotes
    result["remote"] = ""
    for line in remotes:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "origin" and "(push)" in line:
            result["remote"] = parts[1]
            break
    if not result["remote"]:
        for line in remotes:
            parts = line.split()
            if len(parts) >= 2 and "(push)" in line:
                result["remote"] = parts[1]
                break

    try:
        depth = len(directory.resolve().relative_to(root.resolve()).parts)
    except (OSError, ValueError):
        depth = 0
    result["depth"] = depth
    result["status_lines"] = status_lines[:80]
    _GIT_CACHE[key] = (now, result)
    return result


def git_cell(snapshot: dict) -> str:
    if not snapshot.get("repo"):
        return "[dim]—[/dim]"
    branch = str(snapshot.get("branch") or "HEAD")
    if branch == "HEAD":
        branch = "detached"
    branch = _truncate(branch, 18)
    bits = [branch]
    total_changes = snapshot.get("changed", 0) + snapshot.get("untracked", 0)
    if total_changes:
        bits.append(f"●{total_changes}")
    if snapshot.get("ahead"):
        bits.append(f"↑{snapshot['ahead']}")
    if snapshot.get("behind"):
        bits.append(f"↓{snapshot['behind']}")
    prefix = "↰" if snapshot.get("depth", 0) > 0 else ""
    text = escape(prefix + "".join(bits))
    color = "yellow" if any(
        snapshot.get(key) for key in ("changed", "untracked", "ahead", "behind")
    ) else "green"
    return f"[{color}]{text}[/{color}]"


def git_info_text(directory: Path, snapshot: dict | None = None) -> str:
    snapshot = snapshot or git_snapshot(directory, force=True)
    lines = [f"Dossier : {_tilde(directory)}", ""]
    if snapshot.get("error"):
        lines.append(f"Erreur : {snapshot['error']}")
        return "\n".join(lines)
    root = snapshot.get("repo")
    if not root:
        lines += [
            "Aucun dépôt git trouvé dans ce dossier ni dans ses parents.",
            "",
            "Le dossier n'est donc pas suivi par git.",
        ]
        return "\n".join(lines)

    depth = snapshot.get("depth", 0)
    root_path = Path(root)
    if depth == 0:
        location = "racine du dépôt"
    else:
        location = f"parent à {depth} niveau(x) au-dessus du dossier"
    lines += [
        f"Dépôt    : {_tilde(root_path)}  ({location})",
        f"Branche  : {'HEAD (detached)' if snapshot.get('branch') == 'HEAD' else (snapshot.get('branch') or '—')}",
        f"Upstream : {snapshot.get('upstream') or 'aucun (branche non suivie)'}",
        f"Remote   : {snapshot.get('remote') or 'aucun remote de push configuré'}",
        "",
        "État",
        f"  modifiés/suivis : {snapshot.get('changed', 0)}",
        f"  non suivis      : {snapshot.get('untracked', 0)}",
        f"  en avance       : {snapshot.get('ahead', 0)}",
        f"  en retard       : {snapshot.get('behind', 0)}",
    ]
    if not snapshot.get("changed") and not snapshot.get("untracked"):
        lines.append("  arbre de travail propre")
    else:
        lines += ["", f"Fichiers ({len(snapshot.get('status_lines') or [])} affiché(s))"]
        for item in snapshot.get("status_lines") or []:
            lines.append(f"  {item}")
        total = snapshot.get("changed", 0) + snapshot.get("untracked", 0)
        shown = len(snapshot.get("status_lines") or [])
        if total > shown:
            lines.append(f"  … {total - shown} de plus")

    log_run = _git_run(root_path, ["log", "-1", "--format=%h %s"])
    if log_run and log_run.returncode == 0 and log_run.stdout.strip():
        lines += ["", f"Dernier commit : {log_run.stdout.strip()}"]

    remotes = snapshot.get("remotes") or []
    if remotes:
        lines += ["", "Remotes"]
        for line in remotes:
            lines.append(f"  {line}")
    return "\n".join(lines)


def session_messages(session_id: str, **params) -> list[dict]:
    """Messages d'une session, filtrés via les paramètres de l'API."""
    query = urlencode(params)
    path = f"/api/session/{session_id}/message" + (f"?{query}" if query else "")
    data = _opencode_api("GET", path)
    return (data or {}).get("data") or []


def _fmt_timestamp(ms: int | float | None, fmt: str = "%d/%m/%Y %H:%M") -> str:
    if not ms:
        return "—"
    try:
        return datetime.fromtimestamp(ms / 1000).strftime(fmt)
    except (OSError, OverflowError, ValueError):
        return "—"


def _humanize_since(ms: int | float | None) -> str:
    if not ms:
        return "—"
    delta = datetime.now().timestamp() - ms / 1000
    if delta < 60:
        return "à l'instant"
    if delta < 3600:
        return f"il y a {int(delta // 60)} min"
    if delta < 86400:
        return f"il y a {int(delta // 3600)} h"
    if delta < 2 * 86400:
        return "hier"
    if delta < 30 * 86400:
        return f"il y a {int(delta // 86400)} j"
    if delta < 365 * 86400:
        return f"il y a {int(delta // (30 * 86400))} mois"
    return f"il y a {int(delta // (365 * 86400))} an(s)"


def _human_duration(ms: int | float | None) -> str:
    if not ms or ms < 0:
        return "—"
    seconds = int(ms / 1000)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} j {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{max(minutes, 1)} min"


def _truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _truncate_left(text: str, limit: int) -> str:
    """Tronque en gardant la fin (utile pour les chemins)."""
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


def _session_model_label(session: dict) -> str:
    model = session.get("model") or {}
    name = model.get("id") or "?"
    variant = model.get("variant")
    return f"{name} ({variant})" if variant and variant != "default" else name


def _fmt_cost(cost: float | None) -> str:
    return "—" if cost is None else f"${cost:.3f}"


def _nmbr(value: int | float | None) -> str:
    if value is None:
        return "—"
    return f"{int(value):,}".replace(",", " ")


def _message_text(message: dict) -> str:
    """Texte visible d'un message (user ou assistant), sans raisonnement ni outils."""
    if message.get("type") == "user":
        return (message.get("text") or "").strip()
    parts = [
        (content.get("text") or "").strip()
        for content in (message.get("content") or [])
        if content.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p).strip()


def format_session_details(session: dict) -> str:
    """Texte de l'overlay de statistiques d'une session."""
    model = session.get("model") or {}
    times = session.get("time") or {}
    tokens = session.get("tokens") or {}
    cache = tokens.get("cache") or {}
    created, updated = times.get("created"), times.get("updated")
    directory = (session.get("location") or {}).get("directory") or "—"

    lines = [
        f"Identifiant : {session.get('id', '—')}",
        f"Projet      : {directory}",
        f"Agent       : {session.get('agent') or '—'}",
        f"Modèle      : {model.get('providerID', '?')}/{model.get('id', '?')}"
        + (f" ({model['variant']})" if model.get("variant") else ""),
        f"Créée       : {_fmt_timestamp(created)}",
        f"Modifiée    : {_fmt_timestamp(updated)}  ({_humanize_since(updated)})",
        f"Durée       : {_human_duration(updated - created) if created and updated else '—'}",
        f"Issue       : {session.get('outcome') or '—'}",
        f"Coût        : {_fmt_cost(session.get('cost'))}",
        "",
        "Tokens",
        f"  entrée       : {_nmbr(tokens.get('input'))}",
        f"  sortie       : {_nmbr(tokens.get('output'))}",
        f"  raisonnement : {_nmbr(tokens.get('reasoning'))}",
        f"  cache lu     : {_nmbr(cache.get('read'))}",
        f"  cache écrit  : {_nmbr(cache.get('write'))}",
    ]

    users = session_messages(session["id"], type="user", limit=5, order="desc")
    assistants = session_messages(session["id"], type="assistant", limit=5, order="desc")

    if users:
        lines += ["", "Derniers prompts"]
        for msg in users:
            text = _message_text(msg)
            if text:
                lines.append(
                    f"  • {_fmt_timestamp((msg.get('time') or {}).get('created'), '%d/%m %H:%M')}"
                    f" — {_truncate(text, 180)}"
                )

    last_answer = ""
    for msg in assistants:
        last_answer = _message_text(msg)
        if last_answer:
            break
    if last_answer:
        lines += ["", "Dernière réponse", textwrap.indent(last_answer[:1200], "  ")]

    return "\n".join(lines)


def _tilde(path: Path) -> str:
    try:
        relative = path.relative_to(Path.home())
        return "~" if str(relative) == "." else "~/" + str(relative)
    except ValueError:
        return str(path)


def _ancestor_dirs(start: Path, stop_at_home: bool = True) -> list[Path]:
    """Dossier de départ puis ses ancêtres, jusqu'à ~ (ou la racine)."""
    try:
        current = start.resolve()
    except OSError:
        current = start
    home = Path.home().resolve()
    directories: list[Path] = []
    while True:
        directories.append(current)
        if current == current.parent or (stop_at_home and current == home):
            break
        current = current.parent
    return directories


def _dedup_paths(items: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    seen: set[Path] = set()
    out: list[tuple[str, Path]] = []
    for label, path in items:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append((label, path))
    return out


def find_agents_files(directory: Path) -> list[tuple[str, Path]]:
    """AGENTS.md global puis ceux du dossier de travail vers ~."""
    items: list[tuple[str, Path]] = []
    global_file = OPENCODE_CONFIG_DIR / "AGENTS.md"
    if global_file.is_file():
        items.append(("Global", global_file))
    for d in _ancestor_dirs(directory):
        candidate = d / "AGENTS.md"
        if candidate.is_file():
            items.append(("Projet", candidate))
    return _dedup_paths(items)


def find_claude_files(directory: Path) -> list[tuple[str, Path]]:
    """CLAUDE.md de Claude Code, uniquement s'ils existent (non chargés par OpenCode V2)."""
    items: list[tuple[str, Path]] = []
    global_file = Path.home() / ".claude" / "CLAUDE.md"
    if global_file.is_file():
        items.append(("Claude Code global", global_file))
    for d in _ancestor_dirs(directory):
        for candidate in (d / "CLAUDE.md", d / ".claude" / "CLAUDE.md"):
            if candidate.is_file():
                items.append(("Claude Code", candidate))
    return _dedup_paths(items)


def find_opencode_configs(directory: Path) -> list[tuple[str, Path]]:
    """Fichiers opencode.json(c) chargés, du moins prioritaire au plus prioritaire."""
    items: list[tuple[str, Path]] = []
    try:
        current_dir = directory.resolve()
    except OSError:
        current_dir = directory
    for name in ("opencode.json", "opencode.jsonc"):
        candidate = OPENCODE_CONFIG_DIR / name
        if candidate.is_file():
            items.append(("Global", candidate))

    ancestors = list(reversed(_ancestor_dirs(directory, stop_at_home=False)))  # racine → dossier courant
    for d in ancestors:
        for name in ("opencode.json", "opencode.jsonc"):
            candidate = d / name
            if candidate.is_file():
                label = "Projet" if d == current_dir else "Projet (parent)"
                items.append((label, candidate))
    for d in ancestors:
        for name in ("opencode.json", "opencode.jsonc"):
            candidate = d / ".opencode" / name
            if candidate.is_file():
                label = "Projet .opencode" if d == current_dir else "Projet .opencode (parent)"
                items.append((label, candidate))
    return _dedup_paths(items)


def _format_files(items: list[tuple[str, Path]], empty_message: str) -> str:
    if not items:
        return empty_message
    blocks: list[str] = []
    for label, path in items:
        try:
            content = path.read_text(errors="replace").rstrip()
        except OSError as exc:
            content = f"(illisible : {exc})"
        blocks.append(f"═══ {label} — {_tilde(path)} ═══\n\n{content}")
    return "\n\n\n".join(blocks)


def format_opencode_docs(directory: Path, *, instructions: bool = True,
                         config: bool = True) -> str:
    items: list[tuple[str, Path]] = []
    if instructions:
        items += find_agents_files(directory)
        items += find_claude_files(directory)
    if config:
        items += find_opencode_configs(directory)
    if instructions and config:
        empty = f"(aucun AGENTS.md / CLAUDE.md / opencode.json trouvé pour {_tilde(directory)})"
    elif instructions:
        empty = f"(aucun AGENTS.md / CLAUDE.md trouvé pour {_tilde(directory)})"
    else:
        empty = f"(aucun opencode.json / opencode.jsonc trouvé pour {_tilde(directory)})"
    return _format_files(items, empty)


# ─── Migration Claude Code → OpenCode & audit ──────────────────────────────────

_CONVERSION_SKIP_PARTS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".claude-backup",
}
_CLAUDE_TOOL_ACTIONS = {
    "Read": "read",
    "Glob": "glob",
    "Grep": "grep",
    "Edit": "edit",
    "Write": "edit",
    "NotebookEdit": "edit",
    "Bash": "shell",
    "PowerShell": "shell",
    "WebFetch": "webfetch",
    "WebSearch": "websearch",
    "Agent": "subagent",
    "Task": "subagent",
    "Skill": "skill",
}


class ConversionPlan:
    """Plan de conversion Claude Code → OpenCode, calculé avant toute écriture."""

    def __init__(self, scope: Path, is_global: bool = False) -> None:
        self.scope = scope
        self.is_global = is_global
        self.sources: list[Path] = []
        self.writes: list[dict] = []       # {"path", "content", "label"}
        self.copies: list[dict] = []       # {"src", "dst", "label"}
        self.warnings: list[str] = []
        self.notes: list[str] = []
        self.config_target: Path | None = None
        self.config_patch: dict = {}
        self.instructions: list[tuple[Path, str]] = []
        self.extra_backups: list[tuple[str, str]] = []
        self.mcp_disabled: set[str] = set()
        self.mcp_enabled: set[str] | None = None
        self.backup_root = (OPENCODE_CONFIG_DIR if is_global else scope) / ".claude-backup"

    def add_source(self, path: Path) -> None:
        if path.is_file() or path.is_dir():
            self.sources.append(path)

    def add_write(self, path: Path, content: str, label: str) -> None:
        self.writes.append({"path": path, "content": content, "label": label})

    def add_copy(self, src: Path, dst: Path, label: str) -> None:
        self.copies.append({"src": src, "dst": dst, "label": label})

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def note(self, message: str) -> None:
        if message not in self.notes:
            self.notes.append(message)

    def has_changes(self) -> bool:
        return bool(self.writes or self.copies or self.config_patch or self.instructions)


def _now_label() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _read_jsonc(path: Path) -> dict | None:
    try:
        data = json5.loads(path.read_text(errors="replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_file(path: Path, data: dict, generated: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if path.suffix == ".jsonc" and generated:
        body = (
            f"// Fusionné par aliases_menu (import Claude Code) le {_now_label()}\n"
            "// L'original complet est conservé dans .claude-backup/.\n"
            + body
        )
    path.write_text(body)


def _generated_text(text: str) -> bool:
    return "aliases_menu:generated" in text


def _can_write_target(plan: ConversionPlan, target: Path) -> bool:
    if target.is_symlink():
        plan.warn(f"Cible symbolique, ignorée : {_tilde(target)}")
        return False
    if not target.exists():
        return True
    if _generated_text(_read_text(target)):
        return True
    plan.warn(f"Cible existante non générée, ignorée : {_tilde(target)}")
    return False


def _add_write_if_changed(plan: ConversionPlan, target: Path,
                          content: str, label: str) -> None:
    if target.exists() and _read_text(target) == content:
        return
    plan.add_write(target, content, label)


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """Retourne (frontmatter YAML, corps Markdown)."""
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, clean
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            end = index
            break
    if end is None:
        return {}, clean
    raw = "\n".join(lines[1:end])
    try:
        frontmatter = yaml.safe_load(raw) or {}
    except yaml.YAMLError:
        return {}, clean
    if not isinstance(frontmatter, dict):
        frontmatter = {}
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return frontmatter, body


def _render_markdown(frontmatter: dict, body: str, generated_from: str | None = None) -> str:
    lines = ["---"]
    if generated_from:
        lines.append(f"# aliases_menu:generated from {generated_from}")
    if frontmatter:
        dumped = yaml.safe_dump(
            frontmatter, allow_unicode=True, sort_keys=False, width=120,
        ).rstrip()
        lines.extend(dumped.splitlines())
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + body.rstrip() + "\n"


def _extract_import_paths(text: str, base: Path) -> list[Path]:
    """Chemins référencés par la syntaxe Claude `@chemin` (hors code inline/blocs)."""
    without_fences = re.sub(r"```.*?```", "", text, flags=re.S)
    imports: list[Path] = []
    seen: set[Path] = set()
    for line in without_fences.splitlines():
        line = re.sub(r"`[^`]*`", "", line)
        for match in re.findall(r"(?<![`\w])@([^\s`]+)", line):
            raw = match.rstrip(".,;:!?)]}\"'")
            if not raw or raw.startswith("@"):
                continue
            candidate = Path(os.path.expanduser(raw))
            if not candidate.is_absolute():
                candidate = base / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            if resolved.is_file() and resolved not in seen:
                seen.add(resolved)
                imports.append(resolved)
    return imports


def _config_string(plan: ConversionPlan, path: Path) -> str:
    if plan.is_global:
        return _tilde(path)
    try:
        return str(path.relative_to(plan.scope)).replace(os.sep, "/")
    except ValueError:
        return _tilde(path)


def _opencode_config_target(plan: ConversionPlan) -> Path:
    if plan.is_global:
        candidates = [
            OPENCODE_CONFIG_DIR / "opencode.json",
            OPENCODE_CONFIG_DIR / "opencode.jsonc",
        ]
    else:
        candidates = [
            plan.scope / "opencode.json",
            plan.scope / "opencode.jsonc",
            plan.scope / ".opencode" / "opencode.json",
            plan.scope / ".opencode" / "opencode.jsonc",
        ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _plan_instructions(plan: ConversionPlan) -> None:
    target = (OPENCODE_CONFIG_DIR if plan.is_global else plan.scope) / "AGENTS.md"
    target_is_symlink = target.is_symlink()
    if target_is_symlink:
        plan.warn(
            f"AGENTS.md est un lien symbolique ({_tilde(target)}) ; "
            "l'écriture est annulée pour ne pas modifier le fichier cible."
        )
    sources: list[tuple[Path, str]] = []
    if plan.is_global:
        candidate = CLAUDE_CONFIG_DIR / "CLAUDE.md"
        if candidate.is_file():
            sources.append((candidate, "~/.claude/CLAUDE.md"))
    else:
        for name in ("CLAUDE.md", ".claude/CLAUDE.md"):
            candidate = plan.scope / name
            if candidate.is_file():
                sources.append((candidate, name))

    sections: list[str] = []
    existing_text = _read_text(target)
    for source, label in sources:
        plan.add_source(source)
        text = _read_text(source)
        for imported in _extract_import_paths(text, source.parent):
            plan.add_source(imported)
            plan.instructions.append((imported, _config_string(plan, imported)))
        converted = re.sub(r"\bCLAUDE\.md\b", "AGENTS.md", text)
        converted = re.sub(r"\bClaude Code\b", "OpenCode", converted)
        stripped = converted.strip()
        if not stripped or stripped in existing_text:
            continue
        section = converted.rstrip()
        if len(sources) > 1 or target.exists():
            section = f"## Importé de {label} ({_now_label()})\n\n{section}"
        sections.append(section)
        existing_text += "\n\n" + section
    if sources:
        plan.note("Références CLAUDE.md → AGENTS.md et Claude Code → OpenCode.")

    if sections and not target_is_symlink:
        existing = _read_text(target).rstrip()
        merged = (existing + "\n\n" if existing else "") + "\n\n".join(sections) + "\n"
        plan.add_write(target, merged, "AGENTS.md (instructions)")

    local = plan.scope / "CLAUDE.local.md"
    if not plan.is_global and local.is_file():
        plan.add_source(local)
        local_target = plan.scope / ".opencode" / "instructions" / "claude-local.md"
        if _can_write_target(plan, local_target):
            content = (
                "<!-- aliases_menu:generated from CLAUDE.local.md -->\n\n"
                + _read_text(local).rstrip() + "\n"
            )
            _add_write_if_changed(plan, local_target, content, "instructions locales Claude")
            plan.instructions.append((local_target, _config_string(plan, local_target)))
        plan.warn(
            "CLAUDE.local.md copié dans .opencode/instructions/ et chargé via instructions : "
            "fichier personnel, vérifie qu'il n'est pas commité."
        )


def _claude_permission_rule(rule: str, effect: str, plan: ConversionPlan,
                            label: str) -> dict | None:
    raw = rule.strip()
    match = re.match(r"^([A-Za-z_][\w-]*)(?:\((.*)\))?$", raw)
    if not match:
        plan.warn(f"Règle de permission non reconnue ({label}) : {raw}")
        return None
    tool, specifier = match.group(1), (match.group(2) or "").strip()

    action = _CLAUDE_TOOL_ACTIONS.get(tool)
    resource = "*"
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        server = re.sub(r"[^A-Za-z0-9_-]+", "_", parts[1] if len(parts) > 1 else "")
        rest = "__".join(parts[2:]) if len(parts) > 2 else "*"
        rest_norm = re.sub(r"[^A-Za-z0-9_-]+", "_", rest)
        action = f"{server}_{rest_norm}"
    if action is None:
        plan.warn(f"Outil Claude non converti ({label}) : {raw}")
        return None

    if specifier and not tool.startswith("mcp__"):
        if action == "shell":
            specifier = re.sub(r"^command:", "", specifier)
            if specifier.endswith(":*"):
                specifier = specifier[:-2] + " *"
        elif action in ("read", "edit"):
            if specifier.startswith("//"):
                specifier = specifier[1:]
            elif specifier.startswith("./"):
                specifier = specifier[2:]
        elif action == "webfetch" and specifier.startswith("domain:"):
            specifier = f"*{specifier[7:]}*"
        resource = specifier or "*"

    return {"action": action, "resource": resource, "effect": effect}


def _plan_settings(plan: ConversionPlan) -> None:
    if plan.is_global:
        settings_files = [(CLAUDE_CONFIG_DIR / "settings.json", "~/.claude/settings.json")]
    else:
        settings_files = [
            (plan.scope / ".claude" / "settings.json", ".claude/settings.json"),
            (plan.scope / ".claude" / "settings.local.json", ".claude/settings.local.json"),
        ]

    permissions: list[dict] = []
    hooks: dict = {}
    env_keys: list[str] = []
    default_mode: str | None = None
    unmapped: dict[str, object] = {}

    for path, label in settings_files:
        if not path.is_file():
            continue
        plan.add_source(path)
        data = _read_jsonc(path)
        if data is None:
            plan.warn(f"JSON invalide, fichier ignoré : {_tilde(path)}")
            continue

        block = data.get("permissions")
        if isinstance(block, dict):
            for effect in ("allow", "ask", "deny"):
                for rule in block.get(effect) or []:
                    converted = _claude_permission_rule(str(rule), effect, plan, label)
                    if converted:
                        permissions.append(converted)
            for directory in block.get("additionalDirectories") or []:
                directory_path = Path(os.path.expanduser(str(directory)))
                if not directory_path.is_absolute():
                    directory_path = plan.scope / directory_path
                try:
                    directory_path = directory_path.resolve()
                except OSError:
                    pass
                permissions.append({
                    "action": "external_directory",
                    "resource": str(directory_path).rstrip("/") + "/*",
                    "effect": "allow",
                })
            default_mode = block.get("defaultMode") or default_mode
            if block.get("blockReadsOutsideWorkingDirectories"):
                plan.warn(
                    "permissions.blockReadsOutsideWorkingDirectories non converti : "
                    "utiliser external_directory: deny (bloque aussi les écritures)."
                )
            if block.get("blockWritesOutsideWorkingDirectories"):
                plan.warn("permissions.blockWritesOutsideWorkingDirectories non converti.")

        if isinstance(data.get("hooks"), dict):
            for event, entries in data["hooks"].items():
                hooks.setdefault(event, []).extend(entries or [])

        if isinstance(data.get("env"), dict):
            env_keys.extend(data["env"].keys())
        if isinstance(data.get("disabledMcpjsonServers"), list):
            plan.mcp_disabled.update(str(name) for name in data["disabledMcpjsonServers"])
        if isinstance(data.get("enabledMcpjsonServers"), list):
            plan.mcp_enabled = {str(name) for name in data["enabledMcpjsonServers"]}

        for key in (
            "model", "fallbackModel", "statusLine", "outputStyle", "theme",
            "spinnerTipsEnabled", "alwaysThinkingEnabled", "autoUpdates",
            "includeCoAuthoredBy", "cleanupPeriodDays", "apiKeyHelper",
            "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper",
            "forceLoginMethod", "forceLoginOrgUUID", "enabledPlugins",
            "extraKnownMarketplaces", "enableAllProjectMcpServers",
            "autoMemoryEnabled", "autoMemoryDirectory", "claudeMdExcludes",
        ):
            if key in data:
                unmapped[key] = data[key]

    if permissions:
        plan.config_patch.setdefault("permissions", []).extend(permissions)
    if default_mode:
        if default_mode in ("acceptEdits",):
            plan.note("defaultMode=acceptEdits : OpenCode autorise déjà les edits par défaut.")
        elif default_mode in ("bypassPermissions", "dontAsk"):
            plan.note(
                f"defaultMode={default_mode} : OpenCode autorise déjà les actions par défaut "
                "(aucune règle ajoutée)."
            )
        elif default_mode == "plan":
            plan.warn(
                "defaultMode=plan non convertible en configuration : "
                "utiliser l'agent `plan` d'OpenCode pour une session en lecture seule."
            )
        else:
            plan.note(f"defaultMode={default_mode} : comportement par défaut d'OpenCode.")
    if hooks:
        plan.warn(
            "Hooks Claude non convertis automatiquement (aucun équivalent direct) : "
            + ", ".join(sorted(hooks)) + ". L'original est conservé dans la sauvegarde."
        )
    if env_keys:
        plan.warn(
            "Variables env non converties (valeurs conservées dans la sauvegarde) : "
            + ", ".join(sorted(set(env_keys))) + "."
        )
    if unmapped:
        plan.warn(
            "Réglages Claude sans équivalent OpenCode, conservés dans la sauvegarde : "
            + ", ".join(sorted(unmapped)) + "."
        )


def _iter_claude_markdown(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(
            part in _CONVERSION_SKIP_PARTS or part.startswith(".")
            for part in parts
        ):
            continue
        files.append(path)
    return files


def _plan_commands(plan: ConversionPlan) -> None:
    source_root = CLAUDE_CONFIG_DIR / "commands" if plan.is_global else plan.scope / ".claude" / "commands"
    target_root = (
        OPENCODE_CONFIG_DIR / "commands" if plan.is_global
        else plan.scope / ".opencode" / "commands"
    )
    for source in _iter_claude_markdown(source_root):
        plan.add_source(source)
        frontmatter, body = _split_frontmatter(_read_text(source))
        target = target_root / source.relative_to(source_root)
        if not _can_write_target(plan, target):
            continue

        converted: dict = {}
        if frontmatter.get("description"):
            converted["description"] = frontmatter["description"]
        if frontmatter.get("agent"):
            converted["agent"] = frontmatter["agent"]
        model = frontmatter.get("model")
        if isinstance(model, str) and "/" in model:
            converted["model"] = model
        elif model:
            plan.warn(
                f"Modèle Claude non converti dans {source.name} : {model} "
                "(OpenCode attend provider/modèle)."
            )
        if frontmatter.get("context") == "fork":
            converted["subagent"] = True
            if frontmatter.get("background") is False:
                plan.warn(
                    f"{source.name} : `context: fork` + `background: false` non représentable ; "
                    "converti en subagent OpenCode."
                )
        unsupported = [
            key for key in (
                "argument-hint", "allowed-tools", "disallowed-tools",
                "disable-model-invocation", "user-invocable", "when_to_use",
                "arguments", "effort", "hooks", "paths", "shell",
            ) if frontmatter.get(key) is not None
        ]
        if unsupported:
            plan.warn(
                f"Champs de commande non convertis dans {source.name} : "
                + ", ".join(unsupported) + "."
            )
        rel = source.relative_to(source_root)
        _add_write_if_changed(
            plan, target,
            _render_markdown(converted, body, f"{source}"),
            f"commande /{rel.with_suffix('').as_posix()}",
        )


def _tool_entries(value) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if not isinstance(value, str):
        return []
    value = value.strip()
    if not value:
        return []
    if "," in value:
        return [part.strip() for part in value.split(",") if part.strip()]
    if "(" in value:
        return [value]
    return [part for part in value.split() if part]


def _agent_permissions(agent: dict, plan: ConversionPlan, label: str) -> list[dict]:
    rules: list[dict] = []
    tools = _tool_entries(agent.get("tools"))
    disallowed = _tool_entries(agent.get("disallowedTools"))

    if tools:
        rules.append({"action": "*", "resource": "*", "effect": "deny"})
        for entry in tools:
            converted = _claude_permission_rule(entry, "allow", plan, label)
            if converted:
                rules.append(converted)
    for entry in disallowed:
        converted = _claude_permission_rule(entry, "deny", plan, label)
        if converted:
            rules.append(converted)

    mode = agent.get("permissionMode")
    if mode == "plan":
        rules.append({"action": "edit", "resource": "*", "effect": "deny"})
    elif mode in ("bypassPermissions", "dontAsk", "acceptEdits"):
        plan.note(f"{label} : permissionMode={mode} (OpenCode autorise par défaut).")
    elif mode and mode not in ("default", "auto", "manual"):
        plan.warn(f"{label} : permissionMode={mode} non converti.")
    return rules


def _plan_agents(plan: ConversionPlan) -> None:
    source_root = CLAUDE_CONFIG_DIR / "agents" if plan.is_global else plan.scope / ".claude" / "agents"
    target_root = (
        OPENCODE_CONFIG_DIR / "agents" if plan.is_global
        else plan.scope / ".opencode" / "agents"
    )
    for source in _iter_claude_markdown(source_root):
        plan.add_source(source)
        frontmatter, body = _split_frontmatter(_read_text(source))
        if not frontmatter.get("name") and not frontmatter.get("description"):
            plan.warn(
                f"Fichier d'agent ignoré (ni name ni description) : {_tilde(source)}"
            )
            continue
        name = str(frontmatter.get("name") or source.stem)
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or source.stem
        target = target_root / f"{name}.md"
        if not _can_write_target(plan, target):
            continue

        converted: dict = {
            "description": frontmatter.get("description") or f"Agent importé de Claude Code ({name})",
            "mode": "subagent",
        }
        model = frontmatter.get("model")
        if isinstance(model, str) and "/" in model:
            converted["model"] = model
        elif model and model not in ("inherit",):
            plan.warn(
                f"Modèle Claude non converti dans l'agent {name} : {model} "
                "(OpenCode attend provider/modèle)."
            )
        permissions = _agent_permissions(frontmatter, plan, f"agent {name}")
        if permissions:
            converted["permissions"] = permissions
        if isinstance(frontmatter.get("maxTurns"), int) and frontmatter["maxTurns"] > 0:
            converted["steps"] = frontmatter["maxTurns"]

        unsupported = [
            key for key in (
                "skills", "mcpServers", "hooks", "memory", "background",
                "omitClaudeMd", "effort", "isolation", "color", "initialPrompt",
                "experimental", "autoCompactWindow", "permissionMode",
            ) if frontmatter.get(key) is not None
        ]
        if unsupported:
            plan.warn(
                f"Champs d'agent non convertis dans {source.name} : "
                + ", ".join(unsupported) + "."
            )
        _add_write_if_changed(
            plan, target,
            _render_markdown(converted, body, f"{source}"),
            f"agent {name}",
        )


def _plan_skills(plan: ConversionPlan) -> None:
    source_root = CLAUDE_CONFIG_DIR / "skills" if plan.is_global else plan.scope / ".claude" / "skills"
    target_root = (
        OPENCODE_CONFIG_DIR / "skills" if plan.is_global
        else plan.scope / ".opencode" / "skills"
    )
    if not source_root.is_dir():
        return

    skill_files: list[Path] = []
    skipped = 0
    for path in sorted(source_root.rglob("SKILL.md")):
        if not path.is_file():
            continue
        parts = path.relative_to(source_root).parts
        if any(part in _CONVERSION_SKIP_PARTS or part.startswith(".") for part in parts):
            skipped += 1
            continue
        if any(part in (".trash", "synced") for part in parts):
            skipped += 1
            continue
        skill_files.append(path)
    for path in sorted(source_root.glob("*.md")):
        if path.is_file() and path.name != "SKILL.md":
            skill_files.append(path)
    if skipped:
        plan.warn(
            f"{skipped} skill(s) ignoré(s) : dossiers cachés, corbeille ou skills synchronisés "
            "gérés par Claude Code."
        )

    seen: set[Path] = set()
    for source in skill_files:
        if source in seen:
            continue
        seen.add(source)
        plan.add_source(source)
        if source.name == "SKILL.md":
            source_dir = source.parent
            skill_id = source_dir.name
        else:
            source_dir = None
            skill_id = source.stem
        skill_id = re.sub(r"[^A-Za-z0-9._-]+", "-", skill_id).strip("-") or "skill"
        target_dir = target_root / skill_id
        target = target_dir / "SKILL.md"
        if not _can_write_target(plan, target):
            continue

        frontmatter, body = _split_frontmatter(_read_text(source))
        converted: dict = {
            "name": frontmatter.get("name") or skill_id,
            "description": frontmatter.get("description") or "",
        }
        if not converted["description"]:
            first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
            converted["description"] = first_line[:200] or f"Skill importé de Claude Code ({skill_id})"
        metadata = dict(frontmatter.get("metadata") or {})
        if frontmatter.get("disable-model-invocation") is True:
            metadata["opencode/autoinvoke"] = False
        if metadata:
            converted["metadata"] = metadata
        if frontmatter.get("license"):
            converted["license"] = frontmatter["license"]
        if frontmatter.get("compatibility"):
            converted["compatibility"] = frontmatter["compatibility"]

        unsupported = [
            key for key in (
                "when_to_use", "argument-hint", "arguments", "allowed-tools",
                "disallowed-tools", "model", "effort", "context", "agent",
                "background", "hooks", "paths", "shell", "user-invocable",
            ) if frontmatter.get(key) is not None
        ]
        if unsupported:
            plan.warn(
                f"Champs de skill non convertis dans {source} : "
                + ", ".join(unsupported) + "."
            )
        _add_write_if_changed(
            plan, target,
            _render_markdown(converted, body, f"{source}"),
            f"skill {skill_id}",
        )
        if source_dir is not None:
            for child in sorted(source_dir.iterdir()):
                if child.name in ("SKILL.md",) or child.name.startswith("."):
                    continue
                dst = target_dir / child.name
                if dst.exists():
                    continue
                plan.add_copy(child, dst, f"skill {skill_id}/{child.name}")


def _plan_rules(plan: ConversionPlan) -> None:
    source_root = CLAUDE_CONFIG_DIR / "rules" if plan.is_global else plan.scope / ".claude" / "rules"
    target_root = (
        OPENCODE_CONFIG_DIR / "instructions" / "claude-rules" if plan.is_global
        else plan.scope / ".opencode" / "instructions" / "claude-rules"
    )
    for source in _iter_claude_markdown(source_root):
        plan.add_source(source)
        target = target_root / source.relative_to(source_root)
        if not _can_write_target(plan, target):
            continue
        content = (
            "<!-- aliases_menu:generated from "
            f"{source} — frontmatter `paths` conservé mais non appliqué par OpenCode -->\n\n"
            + _read_text(source).rstrip() + "\n"
        )
        _add_write_if_changed(plan, target, content, f"règle {source.name}")
        plan.instructions.append((target, _config_string(plan, target)))
        if "paths:" in _read_text(source):
            plan.warn(
                f"Règle {source.name} : la portée `paths` de Claude n'est pas appliquée par "
                "OpenCode ; la règle sera chargée pour tout le projet."
            )


def _convert_mcp_server(name: str, config: dict, plan: ConversionPlan) -> dict | None:
    server_type = str(config.get("type") or "stdio").lower()
    if server_type in ("stdio", "local"):
        command = config.get("command")
        if not command:
            plan.warn(f"Serveur MCP {name} ignoré : commande absente.")
            return None
        args = [str(arg) for arg in (config.get("args") or [])]
        converted: dict = {
            "type": "local",
            "command": [str(command), *args],
        }
        environment = config.get("env") or config.get("environment")
        if isinstance(environment, dict) and environment:
            converted["environment"] = {str(k): str(v) for k, v in environment.items()}
        if config.get("cwd"):
            converted["cwd"] = config["cwd"]
        if config.get("disabled"):
            converted["disabled"] = True
    elif server_type in ("http", "sse", "remote", "ws"):
        url = config.get("url")
        if not url:
            plan.warn(f"Serveur MCP {name} ignoré : URL absente.")
            return None
        converted = {"type": "remote", "url": url}
        headers = config.get("headers")
        if isinstance(headers, dict) and headers:
            converted["headers"] = {str(k): str(v) for k, v in headers.items()}
        if config.get("disabled"):
            converted["disabled"] = True
        if server_type in ("sse", "ws"):
            plan.warn(
                f"Serveur MCP {name} de type {server_type} converti en remote HTTP ; "
                "vérifier la compatibilité du transport."
            )
    else:
        plan.warn(f"Serveur MCP {name} ignoré : type inconnu ({server_type}).")
        return None

    ignored = set(config) - {
        "type", "command", "args", "env", "environment", "cwd", "url",
        "headers", "disabled", "alwaysAllow",
    }
    if ignored:
        plan.warn(
            f"Serveur MCP {name} : champs non convertis : " + ", ".join(sorted(ignored)) + "."
        )
    return converted


def _apply_mcp_state(plan: ConversionPlan, name: str, converted: dict) -> None:
    if name in plan.mcp_disabled:
        converted["disabled"] = True
        plan.note(f"MCP {name} désactivé (disabledMcpjsonServers).")
    elif plan.mcp_enabled is not None and name not in plan.mcp_enabled:
        converted["disabled"] = True
        plan.note(f"MCP {name} désactivé (enabledMcpjsonServers ne le liste pas).")


def _plan_mcp(plan: ConversionPlan) -> None:
    sources: list[Path] = []
    if plan.is_global:
        if CLAUDE_GLOBAL_JSON.is_file():
            data = _read_jsonc(CLAUDE_GLOBAL_JSON)
            if data is None:
                plan.warn(f"{_tilde(CLAUDE_GLOBAL_JSON)} illisible ; MCP global non converti.")
            else:
                servers = data.get("mcpServers") or {}
                if isinstance(servers, dict):
                    plan.extra_backups.append((
                        "claude.json.mcpServers.json",
                        json.dumps({"mcpServers": servers}, indent=2, ensure_ascii=False),
                    ))
                    target = _opencode_config_target(plan)
                    existing = _read_jsonc(target) if target.is_file() else {}
                    mcp_cfg = existing.get("mcp") if isinstance(existing, dict) else {}
                    existing_servers = mcp_cfg.get("servers") if isinstance(mcp_cfg, dict) else {}
                    if not isinstance(existing_servers, dict):
                        existing_servers = {}
                    for name, config in servers.items():
                        if not isinstance(config, dict):
                            continue
                        if name in existing_servers:
                            plan.warn(
                                f"Serveur MCP global {name} déjà configuré dans OpenCode ; ignoré."
                            )
                            continue
                        converted = _convert_mcp_server(name, config, plan)
                        if converted:
                            _apply_mcp_state(plan, name, converted)
                            plan.config_patch.setdefault("mcp", {}).setdefault(
                                "servers", {}
                            )[name] = converted
                        plan.note(f"MCP global importé : {name}.")
    else:
        mcp_file = plan.scope / ".mcp.json"
        if mcp_file.is_file():
            sources.append(mcp_file)
    for source in sources:
        plan.add_source(source)
        data = _read_jsonc(source)
        if data is None:
            plan.warn(f"{_tilde(source)} illisible ; MCP non converti.")
            continue
        servers = data.get("mcpServers") or {}
        if not isinstance(servers, dict):
            continue
        target = _opencode_config_target(plan)
        existing = _read_jsonc(target) if target.is_file() else {}
        mcp_cfg = existing.get("mcp") if isinstance(existing, dict) else {}
        existing_servers = mcp_cfg.get("servers") if isinstance(mcp_cfg, dict) else {}
        if not isinstance(existing_servers, dict):
            existing_servers = {}
        for name, config in servers.items():
            if not isinstance(config, dict):
                continue
            if name in existing_servers:
                plan.warn(f"Serveur MCP {name} déjà configuré dans OpenCode ; ignoré.")
                continue
            converted = _convert_mcp_server(name, config, plan)
            if converted:
                _apply_mcp_state(plan, name, converted)
                plan.config_patch.setdefault("mcp", {}).setdefault("servers", {})[name] = converted


def build_claude_conversion_plan(scope: Path, is_global: bool = False) -> ConversionPlan:
    plan = ConversionPlan(scope, is_global)
    _plan_instructions(plan)
    _plan_settings(plan)
    _plan_commands(plan)
    _plan_agents(plan)
    _plan_skills(plan)
    _plan_rules(plan)
    _plan_mcp(plan)

    if plan.config_patch or plan.instructions:
        target = _opencode_config_target(plan)
        if target.is_symlink():
            plan.warn(
                f"Configuration OpenCode est un lien symbolique ({_tilde(target)}) ; "
                "fusion annulée pour préserver le fichier cible."
            )
        elif target.is_file() and _read_jsonc(target) is None:
            plan.warn(
                f"Configuration OpenCode illisible/invalide : {_tilde(target)}. "
                "Elle ne sera pas fusionnée."
            )
        else:
            existing = _read_jsonc(target) if target.is_file() else {}
            existing = existing or {}

            existing_rules = existing.get("permissions")
            if not isinstance(existing_rules, list):
                existing_rules = []
            rules = [
                rule for rule in (plan.config_patch.get("permissions") or [])
                if rule not in existing_rules
            ]
            if rules:
                plan.config_patch["permissions"] = rules
            else:
                plan.config_patch.pop("permissions", None)

            mcp_patch = plan.config_patch.get("mcp") or {}
            servers = mcp_patch.get("servers") or {}
            existing_mcp = existing.get("mcp") if isinstance(existing.get("mcp"), dict) else {}
            existing_servers = (
                existing_mcp.get("servers")
                if isinstance(existing_mcp.get("servers"), dict) else {}
            )
            for name in list(servers):
                if name in existing_servers:
                    plan.warn(f"Serveur MCP {name} déjà présent dans OpenCode ; ignoré.")
                    del servers[name]
            if not servers:
                plan.config_patch.pop("mcp", None)

            existing_instructions = existing.get("instructions")
            if not isinstance(existing_instructions, list):
                existing_instructions = []
            plan.instructions = [
                entry for entry in plan.instructions
                if entry[1] not in existing_instructions
            ]
            if plan.config_patch or plan.instructions:
                plan.config_target = target
            else:
                plan.config_target = None
    return plan


def _plan_summary(plan: ConversionPlan, actionable: bool = True) -> str:
    scope_label = "Global (~/.claude)" if plan.is_global else str(plan.scope)
    lines = [
        f"Portée      : {scope_label}",
        f"Sauvegarde  : {_tilde(plan.backup_root)}/<horodatage>/",
        "",
        f"Sources Claude détectées ({len(plan.sources)})",
    ]
    for source in plan.sources[:40]:
        lines.append(f"  • {_tilde(source)}")
    if len(plan.sources) > 40:
        lines.append(f"  … {len(plan.sources) - 40} de plus")
    if not plan.sources:
        lines.append("  (aucune)")

    lines += ["", f"Actions prévues ({len(plan.writes) + len(plan.copies)})"]
    for item in plan.writes:
        lines.append(f"  + écrire {_tilde(item['path'])}  ({item['label']})")
    for item in plan.copies:
        lines.append(f"  + copier {_tilde(item['src'])} → {_tilde(item['dst'])}")
    if plan.config_target:
        counts = []
        if plan.config_patch.get("permissions"):
            counts.append(f"{len(plan.config_patch['permissions'])} permission(s)")
        if plan.config_patch.get("mcp", {}).get("servers"):
            counts.append(f"{len(plan.config_patch['mcp']['servers'])} serveur(s) MCP")
        if plan.instructions:
            counts.append(f"{len(plan.instructions)} instruction(s)")
        lines.append(
            f"  ~ fusionner {_tilde(plan.config_target)}  ({', '.join(counts) or 'compléments'})"
        )
    if not plan.has_changes():
        lines.append("  (aucune)")

    if plan.warnings:
        lines += ["", f"Avertissements ({len(plan.warnings)})"]
        for warning in plan.warnings:
            lines.append(f"  ! {warning}")
    if plan.notes:
        lines += ["", "Notes"]
        for note in plan.notes:
            lines.append(f"  · {note}")
    if actionable:
        lines += ["", "y / Entrée = convertir   ·   n / Échap = annuler"]
    else:
        lines += ["", "Aucun fichier ne sera écrit. Les avertissements ci-dessus expliquent pourquoi."]
    return "\n".join(lines)


def _backup_base(path: Path, plan: ConversionPlan, backup: Path) -> Path:
    try:
        relative = (
            path.relative_to(Path.home()) if plan.is_global
            else path.relative_to(plan.scope)
        )
    except ValueError:
        relative = Path("external") / path.name
    return backup / "sources" / relative


def _copy_to_backup(source: Path, plan: ConversionPlan, backup: Path) -> None:
    destination = _backup_base(source, plan, backup)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True)
    else:
        shutil.copy2(source, destination)


def _backup_existing(target: Path, plan: ConversionPlan, backup: Path) -> None:
    try:
        relative = (
            target.relative_to(Path.home()) if plan.is_global
            else target.relative_to(plan.scope)
        )
    except ValueError:
        relative = Path("external") / target.name
    destination = backup / "existing" / relative
    if target.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            shutil.copytree(target, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(target, destination)


def _merge_opencode_config(plan: ConversionPlan, existing: dict) -> dict:
    merged = dict(existing)
    merged.setdefault("$schema", "https://opencode.ai/config.json")

    rules = plan.config_patch.get("permissions") or []
    if rules:
        current = merged.get("permissions")
        if not isinstance(current, list):
            current = []
        combined: list[dict] = []
        for rule in [*rules, *current]:
            if rule not in combined:
                combined.append(rule)
        merged["permissions"] = combined

    patch_mcp = plan.config_patch.get("mcp") or {}
    patch_servers = patch_mcp.get("servers") or {}
    if patch_servers:
        mcp = merged.get("mcp")
        if not isinstance(mcp, dict):
            mcp = {}
            merged["mcp"] = mcp
        servers = mcp.get("servers")
        if not isinstance(servers, dict):
            servers = {}
            mcp["servers"] = servers
        for name, config in patch_servers.items():
            servers.setdefault(name, config)

    instructions = [entry for _, entry in plan.instructions]
    if instructions:
        current = merged.get("instructions")
        if not isinstance(current, list):
            current = []
        for entry in instructions:
            if entry not in current:
                current.append(entry)
        merged["instructions"] = current
    return merged


def apply_conversion_plan(plan: ConversionPlan) -> dict:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = plan.backup_root / stamp
    backup.mkdir(parents=True, exist_ok=True)
    try:
        backup.chmod(0o700)
    except OSError:
        pass

    for source in plan.sources:
        _copy_to_backup(source, plan, backup)
    for name, content in plan.extra_backups:
        target = backup / "sources" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        try:
            target.chmod(0o600)
        except OSError:
            pass

    for item in plan.writes:
        _backup_existing(item["path"], plan, backup)
    for item in plan.copies:
        _backup_existing(item["dst"], plan, backup)
    if plan.config_target:
        _backup_existing(plan.config_target, plan, backup)

    written: list[Path] = []
    for item in plan.writes:
        item["path"].parent.mkdir(parents=True, exist_ok=True)
        item["path"].write_text(item["content"])
        written.append(item["path"])

    copied: list[Path] = []
    for item in plan.copies:
        item["dst"].parent.mkdir(parents=True, exist_ok=True)
        if item["src"].is_dir():
            shutil.copytree(item["src"], item["dst"], dirs_exist_ok=True)
        else:
            shutil.copy2(item["src"], item["dst"])
        copied.append(item["dst"])

    if plan.config_target:
        existing = _read_jsonc(plan.config_target) if plan.config_target.is_file() else {}
        if existing is None:
            plan.warn(f"Fusion annulée : {_tilde(plan.config_target)} invalide.")
        else:
            merged = _merge_opencode_config(plan, existing)
            _write_json_file(plan.config_target, merged, generated=True)
            written.append(plan.config_target)

    report_lines = [
        "# Conversion Claude Code → OpenCode",
        "",
        f"Date : {_now_label()}",
        f"Portée : {'globale' if plan.is_global else _tilde(plan.scope)}",
        f"Sauvegarde : {_tilde(backup)}",
        "",
        "## Sources",
        *[f"- {_tilde(source)}" for source in plan.sources],
        "",
        "## Fichiers écrits",
        *([f"- {_tilde(path)}" for path in written] or ["- (aucun)"]),
        "",
        "## Fichiers copiés",
        *([f"- {_tilde(path)}" for path in copied] or ["- (aucun)"]),
        "",
        "## Instructions ajoutées à opencode.json",
        *([f"- {entry}" for _, entry in plan.instructions] or ["- (aucune)"]),
        "",
        "## Avertissements",
        *([f"- {warning}" for warning in plan.warnings] or ["- (aucun)"]),
        "",
        "## Notes",
        *([f"- {note}" for note in plan.notes] or ["- (aucune)"]),
        "",
        "Les fichiers Claude d'origine n'ont pas été modifiés.",
    ]
    report_path = backup / "CONVERSION_REPORT.md"
    report_path.write_text("\n".join(report_lines) + "\n")
    try:
        report_path.chmod(0o600)
    except OSError:
        pass
    return {
        "backup": backup,
        "report": report_path,
        "written": written,
        "copied": copied,
        "warnings": plan.warnings,
    }


def _conversion_result_text(result: dict) -> str:
    lines = [
        "Conversion terminée.",
        "",
        f"Sauvegarde : {_tilde(result['backup'])}",
        f"Rapport    : {_tilde(result['report'])}",
        "",
        f"Fichiers écrits ({len(result['written'])})",
        *([f"  • {_tilde(path)}" for path in result["written"]] or ["  (aucun)"]),
        "",
        f"Fichiers copiés ({len(result['copied'])})",
        *([f"  • {_tilde(path)}" for path in result["copied"]] or ["  (aucun)"]),
    ]
    if result["warnings"]:
        lines += ["", f"Avertissements ({len(result['warnings'])})"]
        lines += [f"  ! {warning}" for warning in result["warnings"]]
    lines += ["", "Les originaux Claude sont conservés."]
    return "\n".join(lines)


# ─── Audit bonnes pratiques ────────────────────────────────────────────────────

def _audit_add(checks: list[dict], ok: bool, severity: str, title: str,
               advice: str = "", weight: int = 0,
               ok_title: str | None = None) -> None:
    checks.append({
        "ok": ok,
        "severity": "ok" if ok else severity,
        "title": ok_title if ok and ok_title else title,
        "advice": advice,
        "weight": weight,
    })


def _audit_score(checks: list[dict]) -> int:
    weighted = [check for check in checks if check["weight"] > 0]
    if not weighted:
        return 100
    total = sum(check["weight"] for check in weighted)
    earned = 0.0
    for check in weighted:
        if check["ok"]:
            earned += check["weight"]
        elif check["severity"] == "warn":
            earned += check["weight"] * 0.5
    return round(100 * earned / total)


def _local_opencode_configs(project: Path) -> list[Path]:
    return [
        candidate for candidate in (
            project / "opencode.json",
            project / "opencode.jsonc",
            project / ".opencode" / "opencode.json",
            project / ".opencode" / "opencode.jsonc",
        ) if candidate.is_file()
    ]


def _looks_python(project: Path) -> bool:
    if (project / "pyproject.toml").is_file() or (project / "setup.py").is_file():
        return True
    if not project.is_dir():
        return False
    return any(child.is_file() and child.suffix == ".py" for child in project.iterdir())


def _gitignore_lines(project: Path) -> list[str]:
    path = project / ".gitignore"
    if not path.is_file():
        return []
    return [
        line.strip() for line in _read_text(path).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _is_gitignored(lines: list[str], name: str) -> bool:
    for line in lines:
        cleaned = line.lstrip("/")
        if cleaned in (name, f"*{name}", f"**/{name}", f"{name}*", f"{name}/*"):
            return True
        if fnmatch.fnmatch(name, cleaned):
            return True
        if cleaned.endswith("/") and name.startswith(cleaned.rstrip("/")):
            return True
    return False


_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def audit_project(project: Path) -> dict:
    checks: list[dict] = []
    project = project.resolve()

    agents_file = project / "AGENTS.md"
    claude_file = project / "CLAUDE.md"
    if agents_file.is_file():
        _audit_add(checks, True, "info", "AGENTS.md présent")
        line_count = len(_read_text(agents_file).splitlines())
        _audit_add(
            checks, line_count <= 250, "warn",
            f"AGENTS.md long ({line_count} lignes)",
            "Viser moins de 200 lignes ; déplacer les procédures dans des skills.",
            weight=3, ok_title="AGENTS.md concis",
        )
    elif claude_file.is_file():
        _audit_add(
            checks, False, "critical", "AGENTS.md absent (CLAUDE.md présent)",
            "OpenCode V2 ne charge pas CLAUDE.md : lancer [C] Convertir Claude → OpenCode "
            "ou créer AGENTS.md.",
            weight=5,
        )
    else:
        _audit_add(
            checks, False, "critical", "Aucune instruction AGENTS.md",
            "Créer AGENTS.md avec les commandes de build/test et les conventions du projet.",
            weight=5,
        )

    if agents_file.is_file() and claude_file.is_file():
        same = _read_text(agents_file).strip() == _read_text(claude_file).strip()
        _audit_add(
            checks, same, "warn", "AGENTS.md et CLAUDE.md divergent",
            "Éviter deux sources de vérité : conserver AGENTS.md et importer/supprimer CLAUDE.md.",
            weight=3, ok_title="AGENTS.md et CLAUDE.md identiques",
        )

    configs = _local_opencode_configs(project)
    if not configs:
        _audit_add(
            checks, False, "info", "Aucune configuration opencode.json",
            "Optionnel ; en créer une pour les permissions, MCP et instructions.",
        )
    for config in configs:
        data = _read_jsonc(config)
        _audit_add(
            checks, data is not None, "critical",
            f"Configuration OpenCode valide ({_tilde(config)})",
            "Corriger le JSON/JSONC.", weight=5,
        )
        if data is not None and "$schema" not in data:
            _audit_add(
                checks, False, "info", f"$schema absent de {_tilde(config)}",
                'Ajouter "$schema": "https://opencode.ai/config.json".',
            )

    readme = find_readme(project)
    if readme is None:
        _audit_add(
            checks, False, "critical", "README absent",
            "Ajouter un README avec installation, usage et exemples.", weight=5,
        )
    else:
        length = len(_read_text(readme))
        _audit_add(
            checks, length >= 300, "warn", f"README court ({length} caractères)",
            "Décrire le but, l'installation, les commandes et un exemple.", weight=3,
            ok_title="README substantiel",
        )

    _audit_add(
        checks, (project / "LICENSE").is_file(), "warn", "LICENSE absente",
        "Ajouter une licence explicite (MIT, Apache-2.0, etc.).", weight=3,
        ok_title="LICENSE présente",
    )

    python_project = _looks_python(project)
    gitignore = _gitignore_lines(project)
    if not gitignore:
        advice = (
            "Ignorer .venv/, __pycache__/, .env et les caches."
            if python_project else "Ignorer .env et les fichiers générés."
        )
        _audit_add(
            checks, False, "warn", ".gitignore absent",
            advice, weight=3,
        )
    else:
        if (project / ".env").is_file():
            _audit_add(
                checks, _is_gitignored(gitignore, ".env"), "critical",
                ".env non ignoré par git",
                "Ajouter .env (et .env.*) au .gitignore ; ne jamais committer de secrets.",
                weight=5, ok_title=".env ignoré par git",
            )
        if python_project:
            missing = [
                name for name in (".venv", "__pycache__")
                if not _is_gitignored(gitignore, name)
            ]
            _audit_add(
                checks, not missing, "warn",
                "Entrées .gitignore manquantes : " + ", ".join(missing),
                "Ajouter .venv/ et __pycache__/ au .gitignore.", weight=3,
                ok_title="Entrées .gitignore essentielles présentes",
            )

    pyproject = project / "pyproject.toml"
    if python_project and not pyproject.is_file():
        _audit_add(
            checks, False, "critical", "pyproject.toml absent",
            "Créer un pyproject.toml (PEP 621) avec les métadonnées et les dépendances.",
            weight=5,
        )
    elif pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            data = None
        _audit_add(
            checks, data is not None, "critical", "pyproject.toml valide",
            "Corriger la syntaxe TOML.", weight=5,
        )
        if data is not None:
            project_data = data.get("project") or {}
            missing = [
                key for key in ("name", "version", "description", "requires-python")
                if not project_data.get(key)
            ]
            _audit_add(
                checks, not missing, "warn",
                "Métadonnées [project] incomplètes : " + ", ".join(missing),
                "Renseigner name, version, description et requires-python.", weight=3,
                ok_title="Métadonnées [project] complètes",
            )
            _audit_add(
                checks, bool(project_data.get("dependencies")), "info",
                "Dépendances déclarées dans [project]",
                "Déclarer les dépendances dans [project.dependencies].",
            )
            _audit_add(
                checks, bool(project_data.get("scripts")), "info",
                "Points d'entrée [project.scripts]",
                "Ajouter [project.scripts] si le projet expose une commande.",
            )

        lockfiles = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock")
        _audit_add(
            checks, any((project / name).is_file() for name in lockfiles), "warn",
            "Aucun lockfile",
            "Committer un lockfile (uv.lock, poetry.lock, etc.) pour des builds reproductibles.",
            weight=3, ok_title="Lockfile présent",
        )
        if (project / "requirements.txt").is_file() and pyproject.is_file():
            _audit_add(
                checks, False, "warn", "requirements.txt et pyproject.toml coexistent",
                "Choisir une source de vérité unique pour les dépendances.", weight=3,
            )

        has_tests = (
            (project / "tests").is_dir()
            or any(project.glob("test_*.py"))
            or any(project.glob("*_test.py"))
        )
        _audit_add(
            checks, has_tests, "critical", "Aucun test détecté",
            "Créer tests/ et au moins un test ; ajouter pytest aux dépendances de dev.",
            weight=5, ok_title="Tests présents",
        )
        _audit_add(
            checks, (project / "tests").is_dir(), "info", "Dossier tests/ présent",
            "Organiser les tests dans tests/.", weight=0,
        )

        lint_config = (
            (project / "ruff.toml").is_file()
            or (project / ".ruff.toml").is_file()
            or "[tool.ruff" in _read_text(pyproject)
        )
        _audit_add(
            checks, lint_config, "warn", "Aucun linter/formateur configuré",
            "Ajouter ruff (lint + format) dans [tool.ruff] et les dépendances de dev.",
            weight=3, ok_title="Linter/formateur configuré",
        )
        type_config = (
            (project / "mypy.ini").is_file()
            or (project / "pyrightconfig.json").is_file()
            or "[tool.mypy" in _read_text(pyproject)
            or "[tool.pyright" in _read_text(pyproject)
        )
        _audit_add(
            checks, type_config, "info", "Aucun vérificateur de types configuré",
            "Ajouter mypy ou pyright pour les projets Python sérieux.",
            ok_title="Vérificateur de types configuré",
        )

    ci = (
        (project / ".gitlab-ci.yml").is_file()
        or (project / ".github" / "workflows").is_dir()
        or (project / ".circleci" / "config.yml").is_file()
    )
    _audit_add(
        checks, ci, "warn", "Aucune intégration continue",
        "Ajouter un workflow CI (tests + lint) dans .github/workflows/.", weight=3,
        ok_title="Intégration continue configurée",
    )

    if python_project:
        _audit_add(
            checks, (project / "src").is_dir(), "info", "Layout src/ absent",
            "Envisager src/ pour éviter les imports accidentels.",
            ok_title="Layout src/ présent",
        )
        _audit_add(
            checks, (project / "py.typed").is_file() or
            ((project / "src").is_dir() and any((project / "src").rglob("py.typed"))),
            "info", "py.typed absent",
            "Ajouter py.typed si le package expose des types.",
            ok_title="py.typed présent",
        )
    for name, label in (
        ("CHANGELOG.md", "CHANGELOG"), ("CONTRIBUTING.md", "CONTRIBUTING"),
        ("docs", "docs/"), ("Makefile", "Makefile"), ("justfile", "justfile"),
        ("pre-commit-config.yaml", ".pre-commit-config.yaml"),
    ):
        present = (project / name).exists()
        _audit_add(
            checks, present, "info", f"{label} absent",
            f"Ajouter {label} pour la maintenance du projet.",
            ok_title=f"{label} présent",
        )

    secret_files = configs + [project / ".mcp.json"]
    for path in secret_files:
        if not path.is_file():
            continue
        if _SECRET_RE.search(_read_text(path)):
            _audit_add(
                checks, False, "critical", f"Secret potentiel dans {_tilde(path)}",
                "Déplacer les secrets dans des variables d'environnement ({env:...}).",
                weight=5,
            )

    score = _audit_score(checks)
    return {
        "scope": project,
        "label": _short_path(project) or str(project),
        "checks": checks,
        "score": score,
        "python": python_project,
    }


def audit_global() -> dict:
    checks: list[dict] = []
    agents_file = OPENCODE_CONFIG_DIR / "AGENTS.md"
    claude_file = CLAUDE_CONFIG_DIR / "CLAUDE.md"
    if agents_file.is_file():
        _audit_add(checks, True, "info", "AGENTS.md global présent")
    elif claude_file.is_file():
        _audit_add(
            checks, False, "warn", "AGENTS.md global absent (CLAUDE.md présent)",
            "Lancer [C] sur la ligne Global pour convertir les instructions globales.",
            weight=3,
        )
    else:
        _audit_add(
            checks, False, "info", "Aucun AGENTS.md global",
            "Optionnel : ajouter ~/.config/opencode/AGENTS.md pour tes préférences.",
        )

    configs = [
        candidate for candidate in (
            OPENCODE_CONFIG_DIR / "opencode.json",
            OPENCODE_CONFIG_DIR / "opencode.jsonc",
        ) if candidate.is_file()
    ]
    if not configs:
        _audit_add(
            checks, False, "info", "Aucune configuration OpenCode globale",
            "Créer ~/.config/opencode/opencode.jsonc.",
        )
    for config in configs:
        data = _read_jsonc(config)
        _audit_add(
            checks, data is not None, "critical",
            f"Configuration globale valide ({_tilde(config)})",
            "Corriger le JSON/JSONC.", weight=5,
        )
        if data is not None and "$schema" not in data:
            _audit_add(
                checks, False, "info", f"$schema absent de {_tilde(config)}",
                'Ajouter "$schema": "https://opencode.ai/config.json".',
            )

    for path, label in (
        (OPENCODE_CONFIG_DIR / "commands", "commands/ global"),
        (OPENCODE_CONFIG_DIR / "agents", "agents/ global"),
        (OPENCODE_CONFIG_DIR / "skills", "skills/ global"),
    ):
        _audit_add(
            checks, path.is_dir(), "info", f"Aucun {label}",
            f"Créer {_tilde(path)} si tu veux des commandes/agents/skills partagés.",
        )

    if CLAUDE_CONFIG_DIR.is_dir():
        leftover = [
            name for name in ("CLAUDE.md", "settings.json", "commands", "agents", "rules")
            if (CLAUDE_CONFIG_DIR / name).exists()
        ]
        _audit_add(
            checks, not leftover, "info",
            "Configuration Claude globale encore présente : " + ", ".join(leftover),
            "Normal si tu utilises encore Claude Code ; sinon, conserver la sauvegarde "
            "et retirer les fichiers migrés.",
        )

    score = _audit_score(checks)
    return {
        "scope": OPENCODE_CONFIG_DIR,
        "label": "Global (~/.claude → ~/.config/opencode)",
        "checks": checks,
        "score": score,
        "python": False,
    }


def format_audit_report(audit: dict) -> str:
    score = audit["score"]
    if score >= 80:
        label = "Bon"
    elif score >= 55:
        label = "À améliorer"
    else:
        label = "Critique"
    lines = [
        f"Score : {score}/100 — {label}",
        f"Portée : {_tilde(audit['scope'])}",
        "",
    ]
    groups = [
        ("critical", "CRITIQUE"),
        ("warn", "IMPORTANT"),
        ("info", "INFO"),
    ]
    failures = [check for check in audit["checks"] if not check["ok"]]
    for severity, title in groups:
        group = [check for check in failures if check["severity"] == severity]
        if not group:
            continue
        lines.append(title)
        for check in group:
            marker = "✗" if severity == "critical" else ("!" if severity == "warn" else "·")
            lines.append(f"  {marker} {check['title']}")
            if check["advice"]:
                lines.append(f"      → {check['advice']}")
        lines.append("")

    strengths = [check for check in audit["checks"] if check["ok"]]
    if strengths:
        lines.append(f"POINTS FORTS ({len(strengths)})")
        for check in strengths[:15]:
            lines.append(f"  ✓ {check['title']}")
        if len(strengths) > 15:
            lines.append(f"  … {len(strengths) - 15} de plus")
        lines.append("")

    if not failures:
        lines.append("Aucun problème détecté par cet audit heuristique.")
    else:
        lines.append(
            f"{len(failures)} point(s) à corriger. Audit heuristique : adapter au contexte du projet."
        )
    return "\n".join(lines)


# ─── README & schéma Mermaid ───────────────────────────────────────────────────

_README_NAMES = ("README.md", "README.rst", "README.txt", "README")
_DIAGRAM_PRUNE = _PROJECT_SCAN_PRUNE | {"tests", "test", "docs"}
_DIAGRAM_MAX_NODES = 35


def find_readme(d: Path) -> Path | None:
    """Cherche un fichier README (insensible à la casse) à la racine du projet."""
    if not d.is_dir():
        return None
    for name in _README_NAMES:
        p = d / name
        if p.exists():
            return p
    for child in d.iterdir():
        if child.is_file() and child.name.lower() in {n.lower() for n in _README_NAMES}:
            return child
    return None


def _find_package_root(tool_dir: Path, pkg_name: str) -> Path | None:
    """Localise le dossier représentant le package Python (layout src/ ou plat)."""
    safe = pkg_name.replace("-", "_")
    for cand in (tool_dir / "src" / safe, tool_dir / safe):
        if cand.is_dir() and any(cand.glob("*.py")):
            return cand
    if any(tool_dir.glob("*.py")):
        return tool_dir
    for child in sorted(tool_dir.iterdir()) if tool_dir.is_dir() else []:
        if child.is_dir() and (child / "__init__.py").exists():
            return child
    return None


def _iter_py_files(src_root: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(src_root):
        d = Path(dirpath)
        dirnames[:] = [n for n in dirnames if n not in _DIAGRAM_PRUNE and not (d / n / "pyvenv.cfg").exists()]
        files.extend(d / f for f in filenames if f.endswith(".py"))
    return files


def _module_parts(path: Path, src_root: Path) -> tuple[str, ...]:
    """Chemin du module relatif à src_root, sous forme de tuple ('sous', 'module')."""
    parts = path.relative_to(src_root).with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return parts


def _collapse_node(parts: tuple[str, ...], pkg_root_name: str, depth: int = 2) -> str:
    """Résume un module à 'package' ou 'package.sous_module' (profondeur bridée)
    pour garder un schéma lisible plutôt qu'un graphe fichier par fichier."""
    full = (pkg_root_name,) + parts
    return ".".join(full[:depth])


def _local_imports_detail(path: Path, src_root: Path, pkg_root_name: str) -> dict[tuple[str, ...], set[str]]:
    """Modules internes au package importés par ce fichier (imports absolus
    préfixés par pkg_root_name, et imports relatifs résolus), avec pour
    chacun l'ensemble des symboles précis importés (vide si import du module
    entier, ex: 'import pkg.sous_module')."""
    try:
        tree = ast.parse(path.read_text(errors="replace"))
    except (OSError, SyntaxError):
        return {}

    current_pkg = _module_parts(path, src_root)[:-1]
    results: dict[tuple[str, ...], set[str]] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                dotted = alias.name.split(".")
                if dotted[0] == pkg_root_name:
                    results.setdefault(tuple(dotted[1:]), set())
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                up = node.level - 1
                base = current_pkg[:-up] if up and up <= len(current_pkg) else current_pkg
                mod_parts = list(base)
                if node.module:
                    mod_parts += node.module.split(".")
                bucket = results.setdefault(tuple(mod_parts), set())
                bucket.update(alias.name for alias in node.names)
            elif node.module:
                dotted = node.module.split(".")
                if dotted[0] == pkg_root_name:
                    bucket = results.setdefault(tuple(dotted[1:]), set())
                    bucket.update(alias.name for alias in node.names)

    return results


def _diagram_graph(
    py_files: list[Path], src_root: Path, pkg_root_name: str
) -> tuple[set[str], set[tuple[str, str]], int, dict[tuple[str, str], set[str]]]:
    """Calcule le graphe (nœuds, arêtes, nb omis, symboles par arête) des
    dépendances internes du package : modules collapsés à 2 niveaux, et bridé
    à un nombre de nœuds raisonnable (les plus connectés, en priorité) pour
    rester lisible."""
    nodes: set[str] = set()
    edges: set[tuple[str, str]] = set()
    edge_symbols: dict[tuple[str, str], set[str]] = {}

    for f in py_files:
        cur = _collapse_node(_module_parts(f, src_root), pkg_root_name)
        nodes.add(cur)
        for imp_parts, symbols in _local_imports_detail(f, src_root, pkg_root_name).items():
            imp = _collapse_node(imp_parts, pkg_root_name)
            nodes.add(imp)
            if imp != cur:
                edges.add((cur, imp))
                if symbols:
                    edge_symbols.setdefault((cur, imp), set()).update(symbols)

    omitted = 0
    if len(nodes) > _DIAGRAM_MAX_NODES:
        degree: dict[str, int] = {}
        for a, b in edges:
            degree[a] = degree.get(a, 0) + 1
            degree[b] = degree.get(b, 0) + 1
        keep = {n for n, _ in sorted(degree.items(), key=lambda kv: -kv[1])[:_DIAGRAM_MAX_NODES]}
        keep.add(pkg_root_name)
        omitted = len(nodes) - len(keep)
        nodes = keep
        edges = {(a, b) for a, b in edges if a in keep and b in keep}
        edge_symbols = {(a, b): s for (a, b), s in edge_symbols.items() if a in keep and b in keep}

    return nodes, edges, omitted, edge_symbols


def _mermaid_safe_id(n: str) -> str:
    return "n_" + re.sub(r"[^0-9A-Za-z_]", "_", n)


def _build_mermaid(py_files: list[Path], src_root: Path, pkg_root_name: str) -> str:
    """Construit un flowchart Mermaid résumé des dépendances internes du package."""
    nodes, edges, omitted, _edge_symbols = _diagram_graph(py_files, src_root, pkg_root_name)

    lines = ["flowchart TD"]
    for n in sorted(nodes):
        lines.append(f'    {_mermaid_safe_id(n)}["{n}"]')
    for a, b in sorted(edges):
        lines.append(f"    {_mermaid_safe_id(a)} --> {_mermaid_safe_id(b)}")
    if omitted > 0:
        lines.append(f'    note_more["… {omitted} module(s) supplémentaire(s) non affiché(s)"]')

    return "\n".join(lines)


def architecture_diagram(tool_dir: Path, pkg_name: str) -> str:
    """Construit (ou réutilise depuis le cache ARCHITECTURE.md à côté du
    README) un schéma Mermaid résumé de la structure interne du package —
    régénéré seulement si le code source est plus récent que le cache."""
    cache_file = tool_dir / "ARCHITECTURE.md"
    src_root = _find_package_root(tool_dir, pkg_name)
    if src_root is None:
        return "(aucun code source Python trouvé pour générer un schéma)"

    py_files = _iter_py_files(src_root)
    if not py_files:
        return "(aucun fichier .py trouvé pour générer un schéma)"

    newest = max((p.stat().st_mtime for p in py_files), default=0)
    if cache_file.exists() and cache_file.stat().st_mtime >= newest:
        try:
            return cache_file.read_text()
        except OSError:
            pass

    mermaid = _build_mermaid(py_files, src_root, src_root.name)
    content = (
        f"# Architecture — {pkg_name}\n\n"
        f"_Généré automatiquement depuis le code source ({datetime.now():%Y-%m-%d}) — "
        f"repasse par la touche **m** pour régénérer après modification._\n\n"
        f"```mermaid\n{mermaid}\n```\n"
    )
    try:
        cache_file.write_text(content)
    except OSError:
        pass
    return content


# ─── Rendu graphique (terminal & HTML) ─────────────────────────────────────────

def _format_module_structure(nodes: set[str], edges: set[tuple[str, str]], omitted: int,
                              edge_symbols: dict[tuple[str, str], set[str]] | None = None) -> str:
    """Représentation textuelle (liste d'adjacence indentée, façon `pipdeptree`)
    de la structure interne d'un package — bien plus lisible dans un terminal
    qu'un dessin ASCII/braille où les étiquettes finissent par se chevaucher."""
    if not nodes:
        return "(aucun module trouvé)"
    edge_symbols = edge_symbols or {}
    by_node: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        by_node.setdefault(a, []).append(b)

    lines: list[str] = []
    for n in sorted(nodes):
        lines.append(n)
        for target in sorted(set(by_node.get(n, []))):
            symbols = sorted(edge_symbols.get((n, target), ()))
            detail = ""
            if symbols:
                shown = ", ".join(symbols[:_MAX_EDGE_SYMBOLS_SHOWN])
                extra = len(symbols) - _MAX_EDGE_SYMBOLS_SHOWN
                if extra > 0:
                    shown += f", … (+{extra})"
                detail = f"  ({shown})"
            lines.append(f"  └─ {target}{detail}")
    if omitted:
        lines.append(f"\n… {omitted} module(s) supplémentaire(s) non affiché(s) (les plus connectés sont prioritaires)")
    return "\n".join(lines)


_MAX_EDGE_SYMBOLS_SHOWN = 3


def _format_dependency_text(nodes: set[str], edges: set[tuple[str, str, str]],
                             labels: dict[str, str], omitted: int,
                             edge_symbols: dict[tuple[str, str], set[str]] | None = None) -> str:
    """Représentation textuelle (liste d'adjacence indentée) des dépendances
    entre packages — chaque package, suivi de ce dont il dépend, avec le
    signal détecté (import réel vs dépendance déclarée) et, pour les imports,
    les symboles/sous-modules précis importés."""
    if not nodes:
        return "(aucune dépendance détectée entre les packages)"
    edge_symbols = edge_symbols or {}
    by_node: dict[str, list[tuple[str, str]]] = {n: [] for n in nodes}
    for a, b, kind in edges:
        by_node.setdefault(a, []).append((b, kind))

    lines: list[str] = []
    for n in sorted(nodes, key=lambda x: labels.get(x, x).lower()):
        lines.append(labels.get(n, n))
        targets = sorted(set(by_node.get(n, [])), key=lambda tk: labels.get(tk[0], tk[0]).lower())
        for target, kind in targets:
            tag = "déclarée" if kind == "declared" else "import"
            detail = ""
            if kind == "import":
                symbols = sorted(edge_symbols.get((n, target), ()))
                if symbols:
                    shown = ", ".join(symbols[:_MAX_EDGE_SYMBOLS_SHOWN])
                    extra = len(symbols) - _MAX_EDGE_SYMBOLS_SHOWN
                    if extra > 0:
                        shown += f", … (+{extra})"
                    detail = f" : {shown}"
            lines.append(f"  → {labels.get(target, target)}  ({tag}{detail})")
    if omitted:
        lines.append(f"\n… {omitted} package(s) non affiché(s) (isolés ou moins connectés)")
    return "\n".join(lines)


_PATH_OPENER_PORT: int | None = None


def _ensure_path_opener_server() -> int:
    """Démarre (une seule fois) un serveur HTTP local qui reçoit les clics du
    navigateur sur un nœud du graphe et ouvre le répertoire correspondant dans
    dolphin.  Retourne le port alloué dynamiquement."""
    global _PATH_OPENER_PORT
    if _PATH_OPENER_PORT is not None:
        return _PATH_OPENER_PORT
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/open":
                path = parse_qs(parsed.query).get("path", [""])[0]
                if path:
                    subprocess.Popen(
                        ["dolphin", "--new-tab", path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    _PATH_OPENER_PORT = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return _PATH_OPENER_PORT


def _render_graph_html(nodes: set[str] | list[str], edges: set[tuple[str, str, str]] | list[tuple[str, str, str]],
                        title: str, out_path: Path, labels: dict[str, str] | None = None,
                        edge_symbols: dict[tuple[str, str], set[str]] | None = None,
                        node_titles: dict[str, str] | None = None,
                        opener_port: int | None = None) -> Path:
    """Génère une page HTML autonome (vis-network via CDN) avec une mise en
    page physique réellement élastique/interactive (zoom, glisser-déposer) —
    le rendu 'comme en analyse web' demandé, ouvert dans le navigateur."""
    labels = labels or {}
    edge_symbols = edge_symbols or {}
    titles = node_titles or {}
    vis_nodes = [{"id": n, "label": labels.get(n, n), "title": titles.get(n, "")} for n in nodes]
    vis_edges = []
    for a, b, kind in edges:
        tooltip = "déclarée" if kind == "declared" else "import"
        if kind == "import":
            symbols = sorted(edge_symbols.get((a, b), ()))
            if symbols:
                tooltip = "import : " + ", ".join(symbols)
        tooltip = textwrap.fill(tooltip, width=50)
        vis_edges.append({
            "from": a, "to": b,
            "color": {"color": "#e67e22" if kind == "declared" else "#3498db"},
            "arrows": "to", "title": tooltip,
        })
    click_js = ""
    if opener_port:
        click_js = (
            f"  network.on('click', function(params) {{\n"
            f"    if (params.nodes.length > 0) {{\n"
            f"      fetch('http://127.0.0.1:{opener_port}/open?path=' + encodeURIComponent(params.nodes[0]))\n"
            f"        .catch(function() {{}});\n"
            f"    }}\n"
            f"  }});\n"
        )
    html = f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>{title}</title>
<script src="https://unpkg.com/vis-network/standalone/umd/vis-network.min.js"></script>
<style>
  html, body {{ margin: 0; height: 100%; background: #1e1e1e; font-family: sans-serif; }}
  #title {{ color: #eee; padding: 8px 14px; font-size: 16px; }}
  #graph {{ width: 100%; height: calc(100% - 40px); }}
  div.vis-tooltip {{ white-space: pre-line !important; max-width: 480px; }}
</style>
</head>
<body>
<div id="title">{title} — bleu : import détecté, orange : dépendance déclarée</div>
<div id="graph"></div>
<script>
  const nodes = new vis.DataSet({json.dumps(vis_nodes)});
  const edges = new vis.DataSet({json.dumps(vis_edges)});
  const container = document.getElementById('graph');
  const data = {{ nodes, edges }};
  const options = {{
    nodes: {{ shape: 'dot', size: 12, font: {{ color: '#eee' }}, color: {{ background: '#2ecc71', border: '#27ae60' }} }},
    edges: {{ smooth: {{ type: 'dynamic' }} }},
    physics: {{ solver: 'forceAtlas2Based', forceAtlas2Based: {{ gravitationalConstant: -60, springLength: 120 }}, stabilization: {{ iterations: 200 }} }},
    interaction: {{ hover: true, tooltipDelay: 100 }}
  }};
  const network = new vis.Network(container, data, options);
{click_js}</script>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html)
    return out_path


# ─── Graphe global des dépendances entre packages ──────────────────────────────

def _norm_pkg_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _declared_dependency_names(tool_dir: Path) -> set[str]:
    """Noms de dépendances déclarées (pyproject.toml [project.dependencies] /
    [tool.uv.sources], ou setup.cfg [options] install_requires), normalisés."""
    names: set[str] = set()

    pyproject = tool_dir / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomllib.loads(pyproject.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        deps = (data.get("project", {}) or {}).get("dependencies", []) or []
        for dep in deps:
            m = re.match(r"[A-Za-z0-9_.\-]+", dep)
            if m:
                names.add(_norm_pkg_name(m.group(0)))
        uv_sources = ((data.get("tool", {}) or {}).get("uv", {}) or {}).get("sources", {}) or {}
        names.update(_norm_pkg_name(k) for k in uv_sources)

    setup_cfg = tool_dir / "setup.cfg"
    if setup_cfg.exists():
        cp = configparser.ConfigParser()
        try:
            cp.read(setup_cfg)
            raw = cp.get("options", "install_requires", fallback="")
            for line in raw.splitlines():
                m = re.match(r"\s*([A-Za-z0-9_.\-]+)", line)
                if m:
                    names.add(_norm_pkg_name(m.group(1)))
        except (OSError, configparser.Error):
            pass

    return names


def _external_imports_detail(tool_dir: Path) -> dict[str, set[str]]:
    """Premiers segments de tous les imports (hors stdlib filtré implicitement
    par l'absence de correspondance) trouvés dans les .py du projet, normalisés,
    avec pour chacun l'ensemble des symboles/sous-modules précis importés
    (ex: 'gen_exclude_libraries_to_compile' pour 'from Outils import ...')."""
    detail: dict[str, set[str]] = {}
    for f in _iter_py_files(tool_dir):
        try:
            tree = ast.parse(f.read_text(errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    key = _norm_pkg_name(parts[0])
                    bucket = detail.setdefault(key, set())
                    if len(parts) > 1:
                        bucket.add(".".join(parts[1:]))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mod_parts = node.module.split(".")
                key = _norm_pkg_name(mod_parts[0])
                rest = ".".join(mod_parts[1:])
                bucket = detail.setdefault(key, set())
                for alias in node.names:
                    bucket.add(f"{rest}.{alias.name}" if rest else alias.name)
    return detail


_DEP_GRAPH_MAX_NODES = 60


def build_dependency_graph(
    entries: list[dict],
) -> tuple[set[str], set[tuple[str, str, str]], dict[str, str], int, dict[tuple[str, str], set[str]]]:
    """Construit le graphe des dépendances entre TOUS les packages trouvés
    (uv-tool / projets uv / pip --editable), à partir de deux signaux :
    - imports détectés dans le code source référençant le nom (module ou
      distribution) d'un autre package du catalogue ;
    - dépendances déclarées (pyproject.toml / setup.cfg) qui correspondent au
      nom d'un autre package du catalogue.
    Retourne (nœuds, arêtes(src,dst,kind), labels{id: nom affiché}, nb omis,
    symboles{(src,dst): symboles/sous-modules importés précisément})."""
    packages: dict[str, dict] = {}
    for e in entries:
        tool_dir = e["tool_dir"]
        if tool_dir in packages:
            continue
        packages[tool_dir] = {"label": e["tool"], "source": e["source"]}

    # un même nom (python import vs nom de distribution) peut désigner le même package
    norm_to_id: dict[str, str] = {}
    for tool_dir, info in packages.items():
        d = Path(tool_dir)
        pkg_root = _find_package_root(d, info["label"])
        candidates = {_norm_pkg_name(info["label"])}
        if pkg_root is not None:
            candidates.add(_norm_pkg_name(pkg_root.name))
        for c in candidates:
            norm_to_id.setdefault(c, tool_dir)

    edges: set[tuple[str, str, str]] = set()
    edge_symbols: dict[tuple[str, str], set[str]] = {}

    for tool_dir, info in packages.items():
        d = Path(tool_dir)
        for imp, symbols in _external_imports_detail(d).items():
            target = norm_to_id.get(imp)
            if target and target != tool_dir:
                edges.add((tool_dir, target, "import"))
                edge_symbols.setdefault((tool_dir, target), set()).update(symbols)
        for dep in _declared_dependency_names(d):
            target = norm_to_id.get(dep)
            if target and target != tool_dir:
                edges.add((tool_dir, target, "declared"))

    # Un graphe de *dépendances* n'a d'intérêt que pour les packages reliés à
    # au moins un autre — les packages isolés (aucune dépendance détectée)
    # sont donc exclus par défaut plutôt que dispersés sans connexion.
    degree: dict[str, int] = {}
    for a, b, _ in edges:
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
    nodes: set[str] = set(degree)
    total_isolated = len(packages) - len(nodes)

    omitted = total_isolated
    if len(nodes) > _DEP_GRAPH_MAX_NODES:
        connected = sorted(degree.items(), key=lambda kv: -kv[1])
        keep = {n for n, _ in connected[:_DEP_GRAPH_MAX_NODES]}
        omitted += len(nodes) - len(keep)
        nodes = keep
        edges = {(a, b, k) for a, b, k in edges if a in keep and b in keep}
        edge_symbols = {(a, b): s for (a, b), s in edge_symbols.items() if a in keep and b in keep}

    labels = {tool_dir: packages[tool_dir]["label"] for tool_dir in nodes}
    return nodes, edges, labels, omitted, edge_symbols


# ─── Helpers ──────────────────────────────────────────────────────────────────

def man_target(cmd: str) -> str:
    """Commande pour man : saute 'sudo' si premier mot."""
    words = cmd.strip().split()
    if not words:
        return ""
    return words[1] if words[0] == "sudo" and len(words) > 1 else words[0]


def show_man_or_help(target: str) -> None:
    print(f"\n\033[1;36m?  man {target}\033[0m\n{'─'*60}")
    if subprocess.run(["man", target]).returncode != 0:
        print(f"\033[33mPas de page man pour '{target}' — essai --help...\033[0m\n")
        r2 = subprocess.run(["bash", "-c", f"{target} --help 2>&1 | less -R"])
        if r2.returncode != 0:
            print(f"\033[31mAucune aide disponible pour '{target}'.\033[0m")
            input("\n\033[2m[ Appuyez sur Entrée pour revenir au menu ]\033[0m")


def _sec_row(title: str) -> tuple:
    """Cellules d'une ligne-séparateur de section."""
    if len(title) > 70:
        title = title[:69].rstrip() + "…"
    bar = "[dim cyan]" + "─" * 38 + "[/dim cyan]"
    return (
        "",
        "",
        f"[bold bright_cyan]  ◆  {title}[/bold bright_cyan]",
        bar,
        "",
    )


# ─── Overlay : arbre du répertoire d'installation ──────────────────────────────

class DirTreeOverlay(ModalScreen):
    """Affiche l'arbre du répertoire d'un outil/projet par-dessus la liste."""

    BINDINGS = [
        Binding("t",      "dismiss_overlay", "Fermer", show=True),
        Binding("escape", "dismiss_overlay", "Fermer", show=True),
        Binding("q",      "dismiss_overlay", "Fermer", show=False),
    ]

    CSS = """
    DirTreeOverlay { align: center middle; }
    #tree-panel {
        width: 92%;
        height: 85%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #tree-panel-pair {
        width: 96%;
        height: 85%;
    }
    .tree-pane {
        width: 1fr;
        height: 100%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
        margin: 0 1;
    }
    #tree-title { text-style: bold; color: $accent; padding-bottom: 1; }
    """

    def __init__(self, title: str, tree_text: str,
                 title2: str | None = None, tree_text2: str | None = None) -> None:
        super().__init__()
        self._title = title
        self._tree_text = tree_text
        self._title2 = title2
        self._tree_text2 = tree_text2

    def compose(self) -> ComposeResult:
        if self._title2 is not None:
            with Horizontal(id="tree-panel-pair"):
                with VerticalScroll(classes="tree-pane"):
                    yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]  "
                                 f"[dim]( t / Échap pour fermer )[/dim]", id="tree-title")
                    yield Static(self._tree_text)
                with VerticalScroll(classes="tree-pane"):
                    yield Static(f"[bold bright_cyan]{self._title2}[/bold bright_cyan]")
                    yield Static(self._tree_text2)
            return
        with VerticalScroll(id="tree-panel"):
            yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]  "
                         f"[dim]( t / Échap pour fermer )[/dim]", id="tree-title")
            yield Static(self._tree_text)

    def action_dismiss_overlay(self) -> None:
        self.dismiss()


class ReadmeOverlay(ModalScreen):
    """Affiche un texte (README, stats de session, documents) par-dessus la liste."""

    BINDINGS = [
        Binding("d",      "dismiss_overlay", "Fermer", show=True),
        Binding("s",      "dismiss_overlay", "Fermer", show=False),
        Binding("a",      "dismiss_overlay", "Fermer", show=False),
        Binding("c",      "dismiss_overlay", "Fermer", show=False),
        Binding("i",      "dismiss_overlay", "Fermer", show=False),
        Binding("A",      "dismiss_overlay", "Fermer", show=False),
        Binding("C",      "dismiss_overlay", "Fermer", show=False),
        Binding("escape", "dismiss_overlay", "Fermer", show=True),
        Binding("q",      "dismiss_overlay", "Fermer", show=False),
    ]

    CSS = """
    ReadmeOverlay { align: center middle; }
    #readme-panel {
        width: 92%;
        height: 85%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #readme-title { text-style: bold; color: $accent; padding-bottom: 1; }
    """

    def __init__(self, title: str, readme_text: str,
                 markup: bool = True, hint: str = "d") -> None:
        super().__init__()
        self._title = title
        self._readme_text = readme_text
        self._markup = markup
        self._hint = hint

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="readme-panel"):
            yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]  "
                         f"[dim]( {self._hint} / Échap pour fermer )[/dim]", id="readme-title")
            yield Static(self._readme_text, markup=self._markup)

    def action_dismiss_overlay(self) -> None:
        self.dismiss()


class ConfirmOverlay(ModalScreen):
    """Confirmation clavier pour les actions destructrices."""

    BINDINGS = [
        Binding("y",      "confirm", "Oui",     show=True),
        Binding("enter",  "confirm", "Oui",     show=True),
        Binding("n",      "cancel",  "Non",     show=True),
        Binding("escape", "cancel",  "Non",     show=True),
        Binding("q",      "cancel",  "Non",     show=False),
    ]

    CSS = """
    ConfirmOverlay { align: center middle; }
    #confirm-panel {
        width: 70%;
        height: auto;
        border: thick $error;
        background: $panel;
        padding: 1 2;
    }
    #confirm-title { text-style: bold; color: $error; padding-bottom: 1; }
    """

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-panel"):
            yield Static(f"[bold bright_red]{self._title}[/bold bright_red]", id="confirm-title")
            yield Static(self._body, markup=False)
            yield Static("[dim]y / Entrée = confirmer  ·  n / Échap = annuler[/dim]")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class ConversionOverlay(ModalScreen):
    """Prévisualisation d'une conversion Claude Code → OpenCode."""

    BINDINGS = [
        Binding("y",      "confirm", "Convertir", show=True),
        Binding("enter",  "confirm", "Convertir", show=True),
        Binding("n",      "cancel",  "Annuler",   show=True),
        Binding("escape", "cancel",  "Annuler",   show=True),
        Binding("q",      "cancel",  "Annuler",   show=False),
    ]

    CSS = """
    ConversionOverlay { align: center middle; }
    #conversion-panel {
        width: 92%;
        height: 85%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #conversion-title { text-style: bold; color: $accent; padding-bottom: 1; }
    """

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="conversion-panel"):
            yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]", id="conversion-title")
            yield Static(self._body, markup=False)
            yield Static("[dim]y / Entrée = convertir   ·   n / Échap = annuler[/dim]")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class NewSessionOverlay(ModalScreen):
    """Création d'une session OpenCode dans un dossier, avec profil de contexte."""

    BINDINGS = [
        Binding("ctrl+s", "create", "Créer", show=True),
        Binding("escape", "cancel", "Annuler", show=True),
        Binding("q",      "cancel", "Annuler", show=False),
    ]

    CSS = """
    NewSessionOverlay { align: center middle; }
    #new-session-panel {
        width: 92%;
        height: 90%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #new-session-title { text-style: bold; color: $accent; padding-bottom: 1; }
    .new-session-label { text-style: bold; color: $accent; padding-top: 1; }
    #dir-list, #profile-list { height: 7; border: tall $accent; }
    #profile-preview { height: 16; border: tall $accent; padding: 0 1; }
    #profile-preview-text { height: auto; }
    #write-agents { padding-top: 1; }
    #new-session-error { color: $error; height: auto; }
    #new-session-buttons { height: 3; align: right middle; }
    #new-session-buttons Button { margin-left: 2; }
    #new-session-hint { color: $text-muted; }
    """

    def __init__(self, base: Path, profiles: list[ContextProfile],
                 errors: list[str] | None = None) -> None:
        super().__init__()
        self._base = base
        self._profiles = profiles
        self._errors = errors or []
        directories = [base]
        try:
            directories += sorted(
                (child for child in base.iterdir()
                 if child.is_dir() and not child.name.startswith(".")),
                key=lambda child: child.name.lower(),
            )
        except OSError:
            pass
        self._dirs = directories
        self._profile_index = 1 if profiles else 0
        self._common_ids: set[str] = (
            set.intersection(*(set(block.id for block in profile.blocks)
                               for profile in profiles))
            if profiles else set()
        )

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="new-session-panel"):
            yield Static("[bold bright_cyan]◆ Nouvelle session OpenCode[/bold bright_cyan]",
                         id="new-session-title")
            yield Static("Titre", classes="new-session-label")
            yield Input(
                value=f"{self._base.name} — nouvelle session",
                id="title-input",
            )
            yield Static("Dossier de la session", classes="new-session-label")
            yield Input(value=str(self._base), id="dir-input")
            yield Static("Répertoires suggérés", classes="new-session-label")
            yield OptionList(
                *[escape(self._dir_label(path, index))
                  for index, path in enumerate(self._dirs)],
                id="dir-list",
            )
            yield Static("Profil de contexte", classes="new-session-label")
            yield OptionList(*self._profile_labels(), id="profile-list")
            with VerticalScroll(id="profile-preview"):
                yield Static("", id="profile-preview-text", markup=False)
            yield Checkbox(
                "Écrire / fusionner tout le profil dans AGENTS.md",
                value=bool(self._profiles),
                id="write-agents",
            )
            yield Static("\n".join(self._errors), id="new-session-error", markup=False)
            with Horizontal(id="new-session-buttons"):
                yield Button("Créer", variant="primary", id="create-session")
                yield Button("Annuler", id="cancel-session")
            yield Static("[dim]Ctrl+S créer  ·  Échap annuler  ·  molette / PageDown dans l’aperçu[/dim]",
                         id="new-session-hint")

    def _dir_label(self, path: Path, index: int) -> str:
        if index == 0:
            return f"● {_tilde(path)}  (dossier courant)"
        return f"  {path.name}/  —  {_tilde(path)}"

    def _profile_labels(self) -> list[str]:
        labels = ["Aucun — hériter des AGENTS.md existants"]
        labels += [escape(profile.summary) for profile in self._profiles]
        return labels

    def on_mount(self) -> None:
        if self._profiles:
            self.query_one("#profile-list", OptionList).highlighted = 1
        self._update_preview()
        self.query_one("#dir-input", Input).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id != "profile-list":
            return
        self._profile_index = event.option_index
        self._update_preview()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "dir-list":
            if 0 <= event.option_index < len(self._dirs):
                self.query_one("#dir-input", Input).value = str(
                    self._dirs[event.option_index]
                )
        elif event.option_list.id == "profile-list":
            self._profile_index = event.option_index
            self._update_preview()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "dir-input":
            self.query_one("#dir-list", OptionList).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "create-session":
            self.action_create()
        elif event.button.id == "cancel-session":
            self.action_cancel()

    def _update_preview(self) -> None:
        preview = self.query_one("#profile-preview", VerticalScroll)
        text = self.query_one("#profile-preview-text", Static)
        write_agents = self.query_one("#write-agents", Checkbox)
        write_agents.disabled = not self._profiles or self._profile_index <= 0
        if not self._profiles or self._profile_index <= 0:
            text.update(
                "Aucun contexte supplémentaire.\n"
                "Les AGENTS.md du dossier et de ses parents seront utilisés."
            )
            preview.scroll_home(animate=False, immediate=True)
            return
        profile = self._profiles[self._profile_index - 1]
        common_blocks = [
            block for block in profile.blocks if block.id in self._common_ids
        ]
        specific_blocks = [
            block for block in profile.blocks if block.id not in self._common_ids
        ]
        lines = [
            f"Profil : {profile.title}",
            profile.description,
            f"{profile.lines} ligne(s) · {len(profile.blocks)} bloc(s) · "
            f"{len(common_blocks)} commun(s) · {len(specific_blocks)} spécifique(s)",
            "Blocs : " + "  ·  ".join(block.id for block in profile.blocks),
        ]
        if common_blocks:
            lines += ["", f"══ Blocs communs à tous les profils ({len(common_blocks)}) ══"]
            for block in common_blocks:
                lines.append(f"──── {block.id} ────")
                lines.append(block.body.strip())
                lines.append("")
        if specific_blocks:
            lines += ["", f"══ Blocs spécifiques à ce profil ({len(specific_blocks)}) ══"]
            for block in specific_blocks:
                lines.append(f"──── {block.id} ────")
                lines.append(block.body.strip())
                lines.append("")
        else:
            lines += [
                "",
                "Aucun bloc spécifique : ce profil est entièrement composé de blocs communs.",
            ]
        text.update("\n".join(lines).rstrip())
        preview.scroll_home(animate=False, immediate=True)

    def action_create(self) -> None:
        raw = self.query_one("#dir-input", Input).value.strip()
        if not raw:
            self.query_one("#new-session-error", Static).update("Dossier vide")
            return
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = self._base / path
        try:
            path = path.resolve()
        except OSError:
            pass
        if not path.is_dir():
            self.query_one("#new-session-error", Static).update(
                f"Répertoire introuvable : {path}"
            )
            return
        title = self.query_one("#title-input", Input).value.strip()
        if not title:
            title = f"{path.name} — nouvelle session"
        profile = (
            self._profiles[self._profile_index - 1]
            if 0 < self._profile_index <= len(self._profiles) else None
        )
        write_agents = (
            bool(self.query_one("#write-agents", Checkbox).value)
            and profile is not None
        )
        self.dismiss((path, profile, title, write_agents))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ProfileOverlay(ModalScreen):
    """Liste et inspection des profils de contexte."""

    BINDINGS = [
        Binding("e",      "edit_contexts", "Éditer TOML", show=True),
        Binding("d",      "open_contexts_dir", "Dossier", show=True),
        Binding("r",      "reload", "Recharger", show=True),
        Binding("c",      "copy_id", "Copier ID", show=False),
        Binding("escape", "close", "Fermer", show=True),
        Binding("q",      "close", "Fermer", show=False),
    ]

    CSS = """
    ProfileOverlay { align: center middle; }
    #profiles-panel {
        width: 92%;
        height: 88%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #profiles-title { text-style: bold; color: $accent; padding-bottom: 1; }
    #profiles-panel .new-session-label { text-style: bold; color: $accent; padding-top: 1; }
    #profiles-list { height: 9; border: tall $accent; }
    #profiles-preview { height: 20; border: tall $accent; padding: 0 1; }
    #profiles-preview-text { height: auto; }
    #profiles-status { color: $text-muted; padding-top: 1; }
    """

    def __init__(self, profiles: list[ContextProfile],
                 errors: list[str] | None = None) -> None:
        super().__init__()
        self._profiles = profiles
        self._errors = errors or []
        self._index = 0
        self._common_ids: set[str] = (
            set.intersection(*(set(block.id for block in profile.blocks)
                               for profile in profiles))
            if profiles else set()
        )

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="profiles-panel"):
            yield Static("[bold bright_cyan]◆ Profils de contexte[/bold bright_cyan]",
                         id="profiles-title")
            yield Static("Profils", classes="new-session-label")
            yield OptionList(*self._labels(), id="profiles-list")
            with VerticalScroll(id="profiles-preview"):
                yield Static("", id="profiles-preview-text", markup=False)
            yield Static("", id="profiles-status")
            yield Static(
                "[dim]e éditer contexts.toml  ·  d dossier  ·  r recharger  ·  "
                "c copier l’ID  ·  Échap fermer[/dim]"
            )

    def _labels(self) -> list[str]:
        return [escape(profile.summary) for profile in self._profiles]

    def on_mount(self) -> None:
        if self._profiles:
            self.query_one("#profiles-list", OptionList).highlighted = 0
        self._update_preview()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id != "profiles-list":
            return
        self._index = event.option_index
        self._update_preview()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "profiles-list":
            self._index = event.option_index
            self._update_preview()

    def _update_preview(self) -> None:
        preview = self.query_one("#profiles-preview", VerticalScroll)
        text = self.query_one("#profiles-preview-text", Static)
        if not self._profiles:
            text.update(
                "\n".join(self._errors)
                or f"Aucun profil dans {_tilde(CONTEXTS_CONFIG)}."
            )
            preview.scroll_home(animate=False, immediate=True)
            return
        index = max(0, min(self._index, len(self._profiles) - 1))
        profile = self._profiles[index]
        common = [block for block in profile.blocks if block.id in self._common_ids]
        specific = [block for block in profile.blocks if block.id not in self._common_ids]
        lines = [
            f"Profil : {profile.title}",
            profile.description,
            f"{profile.lines} ligne(s) · {len(profile.blocks)} bloc(s)",
            "",
            f"Blocs communs ({len(common)}) : "
            + (", ".join(block.id for block in common) or "—"),
            f"Blocs spécifiques ({len(specific)}) : "
            + (", ".join(block.id for block in specific) or "—"),
            "",
            "Détail des blocs",
        ]
        for block in profile.blocks:
            kind = "commun" if block.id in self._common_ids else "spécifique"
            lines.append(
                f"  {block.id}  —  {len(block.body.splitlines())} ligne(s), {kind}"
            )
        warnings = list(self._errors)
        if profile.lines > 120:
            warnings.append(
                f"profil long ({profile.lines} lignes) : privilégier moins de 120 lignes"
            )
        if warnings:
            lines += ["", "Avertissements"] + [f"  ! {warning}" for warning in warnings]
        text.update("\n".join(lines).rstrip())
        preview.scroll_home(animate=False, immediate=True)

    def _set_status(self, message: str) -> None:
        self.query_one("#profiles-status", Static).update(message)

    def action_edit_contexts(self) -> None:
        ok, message = self.app._spawn_editor(CONTEXTS_CONFIG)
        self._set_status(message)

    def action_open_contexts_dir(self) -> None:
        ok, message = self.app._spawn_editor(CONTEXTS_DIR)
        self._set_status(message)

    def action_copy_id(self) -> None:
        if not self._profiles:
            return
        index = max(0, min(self._index, len(self._profiles) - 1))
        profile = self._profiles[index]
        if _copy_to_clipboard(profile.id):
            self._set_status(f"ID copié : {profile.id}")
        else:
            self._set_status(f"ID : {profile.id}")

    def action_reload(self) -> None:
        selected_id = None
        if self._profiles:
            selected_id = self._profiles[
                max(0, min(self._index, len(self._profiles) - 1))
            ].id
        profiles, errors = load_context_profiles()
        self._profiles = profiles
        self._errors = errors
        self._common_ids = (
            set.intersection(*(set(block.id for block in profile.blocks)
                               for profile in profiles))
            if profiles else set()
        )
        list_ = self.query_one("#profiles-list", OptionList)
        list_.clear_options()
        list_.add_options(self._labels())
        self._index = 0
        if selected_id:
            for pos, profile in enumerate(profiles):
                if profile.id == selected_id:
                    self._index = pos
                    break
        if profiles:
            list_.highlighted = self._index
        self._update_preview()
        self._set_status(
            f"{len(profiles)} profil(s) chargé(s)"
            + (f" · {len(errors)} erreur(s)" if errors else "")
        )

    def action_close(self) -> None:
        self.dismiss()


class SchemaOverlay(ModalScreen):
    """Affiche la structure interne d'un package par-dessus la liste."""

    BINDINGS = [
        Binding("m",      "dismiss_overlay", "Fermer", show=True),
        Binding("escape", "dismiss_overlay", "Fermer", show=True),
        Binding("q",      "dismiss_overlay", "Fermer", show=False),
    ]

    CSS = """
    SchemaOverlay { align: center middle; }
    #schema-panel {
        width: 92%;
        height: 85%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #schema-title { text-style: bold; color: $accent; padding-bottom: 1; }
    """

    def __init__(self, title: str, body_text: str) -> None:
        super().__init__()
        self._title = title
        self._body_text = body_text

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="schema-panel"):
            yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]  "
                         f"[dim]( m / Échap pour fermer )[/dim]", id="schema-title")
            yield Static(self._body_text)

    def action_dismiss_overlay(self) -> None:
        self.dismiss()


class DepGraphOverlay(ModalScreen):
    """Affiche le graphe des dépendances entre packages par-dessus la liste."""

    BINDINGS = [
        Binding("g",      "dismiss_overlay", "Fermer", show=True),
        Binding("escape", "dismiss_overlay", "Fermer", show=True),
        Binding("q",      "dismiss_overlay", "Fermer", show=False),
    ]

    CSS = """
    DepGraphOverlay { align: center middle; }
    #depgraph-panel {
        width: 92%;
        height: 85%;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #depgraph-title { text-style: bold; color: $accent; padding-bottom: 1; }
    """

    def __init__(self, title: str, body_text: str) -> None:
        super().__init__()
        self._title = title
        self._body_text = body_text

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="depgraph-panel"):
            yield Static(f"[bold bright_cyan]{self._title}[/bold bright_cyan]  "
                         f"[dim]( g / Échap pour fermer )[/dim]", id="depgraph-title")
            yield Static(self._body_text)

    def action_dismiss_overlay(self) -> None:
        self.dismiss()


# ─── CSS ──────────────────────────────────────────────────────────────────────

CSS = """
Screen { background: $surface; }

TabbedContent { height: 1fr; }
TabPane { padding: 0; }

DataTable {
    height: 1fr;
    border: tall $accent;
    margin: 0 1;
}
DataTable > .datatable--header {
    background: $primary;
    color: $text;
    text-style: bold;
}
DataTable > .datatable--cursor    { background: $accent;          color: $text; }
DataTable > .datatable--row-hover { background: $accent-darken-1;              }

#status {
    height: 2;
    padding: 0 2;
    background: $panel;
    border-top: solid $accent;
}
#status-info, #status-keys {
    height: 1;
    color: $text-muted;
}
"""


# ─── App ──────────────────────────────────────────────────────────────────────

class AliasMenu(App):
    TITLE    = "  Alias & Functions Browser"
    CSS      = CSS
    BINDINGS = [
        Binding("q",          "quit",       "Quitter",      show=True),
        Binding("space",      "run_entry",  "▶ Lancer",     show=True),
        Binding("o",          "focus_instance", "Instance", show=False),
        Binding("v",          "toggle_sessions_view", "Vue date/arbre", show=False),
        Binding("i",          "git_info", "Git", show=False),
        Binding("e",          "open_editor", "Codium", show=False),
        Binding("y",          "copy_path", "Copier le chemin", show=False),
        Binding("z",          "archive_session", "Archiver / désarchiver", show=False),
        Binding("Z",          "toggle_archive_view", "Vue archives", show=False),
        Binding("n",          "new_session", "Nouvelle session", show=False),
        Binding("E",          "edit_contexts", "Profils de contexte", show=False),
        Binding("P",          "show_profiles", "Profils", show=False),
        Binding("h",          "show_help",  "? Man/Help",   show=True),
        Binding("r",          "reload",     "Recharger",    show=True),
        Binding("t",          "toggle_view",   "Arbre",   show=True),
        Binding("s",          "toggle_detail", "Détails", show=True),
        Binding("d",          "show_doc",      "Docs", show=True),
        Binding("a",          "show_agents",   "AGENTS.md", show=False),
        Binding("c",          "show_opencode_config", "opencode.json", show=False),
        Binding("x",          "delete_session", "Supprimer la session", show=False),
        Binding("C",          "convert_claude", "Convertir Claude → OpenCode", show=False),
        Binding("A",          "audit_project",  "Audit bonnes pratiques", show=False),
        Binding("m",          "show_mermaid",      "Pkg (M:HTML)", show=True),
        Binding("M",          "show_mermaid_html", "Structure interne (HTML)", show=False),
        Binding("g",          "show_dep_graph_terminal", "Deps (G:HTML)", show=True),
        Binding("G",          "show_dep_graph_html",     "Deps entre packages (HTML)", show=False),
        # Changement d'onglet — priority=True pour passer avant le DataTable
        Binding("ctrl+right", "next_tab",   "Onglet →",     show=True,  priority=True),
        Binding("ctrl+left",  "prev_tab",   "← Onglet",     show=True,  priority=True),
        Binding("tab",        "next_tab",   "Onglet →",     show=False, priority=True),
    ]

    # ── compose & mount ─────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(id="tabs"):
            with TabPane("  Alias  ", id="tab-alias"):
                yield DataTable(id="alias-table", zebra_stripes=True, cursor_type="row")
            with TabPane("  Fonctions  ", id="tab-func"):
                yield DataTable(id="func-table", zebra_stripes=True, cursor_type="row")
            with TabPane("  packages pip/uv  ", id="tab-tools"):
                yield DataTable(id="tools-table", zebra_stripes=True, cursor_type="row")
            with TabPane("  Duplicates  ", id="tab-dups"):
                yield DataTable(id="dups-table", zebra_stripes=True, cursor_type="row")
            with TabPane("  opencode  ", id="tab-opencode"):
                yield DataTable(id="sessions-table", zebra_stripes=True, cursor_type="row")
            with TabPane("  Migration  ", id="tab-migration"):
                yield DataTable(id="migration-table", zebra_stripes=True, cursor_type="row")
        with Vertical(id="status"):
            yield Static("", id="status-info", markup=False)
            yield Static("", id="status-keys", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self._status_info = ""
        self._status_keys = ""
        self._load_aliases()
        self._load_functions()
        self.tools_entries: list[dict] = []
        self.dups_entries:  list[dict] = []
        self.sessions_entries: list[dict] = []
        self._tool_rows: list[dict | None] = []
        self._dup_rows:  list[dict | None] = []
        self._session_rows: list[dict | None] = []
        self._tools_loaded = False
        self._tools_detail = False
        self._sessions_loaded = False
        self._sessions_active: set[str] = set()
        self._sessions_tui: set[str] = set()
        self._local_instances: dict = {"by_session": {}, "unidentified": 0}
        self._sessions_error: str | None = None
        self._show_archived = False
        self.app_config = load_app_config()
        self._sessions_view = self.app_config["sessions_view"]
        self.migration_entries: list[dict] = []
        self._migration_rows: list[dict | None] = []
        self._migration_loaded = False
        self._migration_error: str | None = None
        self._init_tools_placeholder()
        self._init_dups_placeholder()
        self._init_sessions_placeholder()
        self._init_migration_placeholder()
        self._set_status_keys(self._status_keys_for("tab-alias"))
        self.query_one("#alias-table", DataTable).focus()

    def _init_tools_placeholder(self) -> None:
        t = self.query_one("#tools-table", DataTable)
        t.clear(columns=True)
        t.add_columns("  ▶ Run  ", "  ? Man  ", "Outil", "Point d'entrée", "Python", "Chemin")
        t.add_row("", "", "[dim]Active cet onglet pour lancer la recherche (uv tool list)…[/dim]", "", "", "")

    def _init_dups_placeholder(self) -> None:
        t = self.query_one("#dups-table", DataTable)
        t.clear(columns=True)
        t.add_columns("Raison", "Outil", "Version", "Canonique", "Arborescence")
        t.add_row("[dim]Active l'onglet packages pip/uv pour charger…[/dim]", "", "", "", "")

    def _init_sessions_placeholder(self) -> None:
        t = self.query_one("#sessions-table", DataTable)
        t.clear(columns=True)
        t.add_columns(
            "  ▶  ", "Titre", "Instance", "Git", "Projet",
            "Agent · Modèle", "Modifié", "Coût",
        )
        t.add_row("", "[dim]Active cet onglet pour charger les sessions opencode…[/dim]", "", "", "", "", "", "")

    def _init_migration_placeholder(self) -> None:
        t = self.query_one("#migration-table", DataTable)
        t.clear(columns=True)
        t.add_columns("  C  ", "Projet", "Claude", "OpenCode", "État", "Dernière session")
        t.add_row("", "[dim]Active cet onglet pour analyser les projets…[/dim]", "", "", "", "")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Désactive les raccourcis de l'app tant qu'un overlay modal est ouvert.

        Les bindings propres au ModalScreen (fermeture, confirmation…) restent actifs.
        """
        if len(self.screen_stack) > 1:
            return False
        return True

    # ── tab switching ────────────────────────────────────────────────────────

    def _active_tab(self) -> str:
        return self.query_one(TabbedContent).active or TAB_IDS[0]

    def _switch_tab(self, delta: int) -> None:
        tc = self.query_one(TabbedContent)
        try:
            idx = TAB_IDS.index(tc.active)
        except ValueError:
            idx = 0
        tc.active = TAB_IDS[(idx + delta) % len(TAB_IDS)]

    def action_next_tab(self) -> None:
        self._switch_tab(+1)

    def action_prev_tab(self) -> None:
        self._switch_tab(-1)

    # TabbedContent.active est un reactive → cet event se déclenche sur changement
    def on_tabbed_content_tab_activated(self, _: TabbedContent.TabActivated) -> None:
        # Utilise tc.active (fiable) plutôt que event.tab.id (préfixé en interne)
        active = self._active_tab()
        self._set_status_keys(self._status_keys_for(active))
        if active == "tab-alias":
            self.query_one("#alias-table", DataTable).focus()
            n = sum(1 for e in getattr(self, "alias_entries", []) if e["type"] != "section")
            self._status(f"{n} alias  ·  {ALIASES_FILE}")
        elif active == "tab-func":
            self.query_one("#func-table", DataTable).focus()
            n = sum(1 for e in getattr(self, "func_entries", []) if e["type"] != "section")
            self._status(f"{n} fonctions  ·  {FUNCTIONS_FILE}")
        elif active == "tab-tools":
            self.query_one("#tools-table", DataTable).focus()
            if not self._tools_loaded:
                self._status("Recherche des outils installés via uv…")
                self._load_tools()
                self._tools_loaded = True
            n = len(self.tools_entries)
            self._status(f"{n} point(s) d'entrée")
        elif active == "tab-dups":
            self.query_one("#dups-table", DataTable).focus()
            if not self._tools_loaded:
                self._status("Recherche des outils installés via uv…")
                self._load_tools()
                self._tools_loaded = True
            n = len(self.dups_entries)
            self._status(f"{n} doublon(s) filtré(s)")
        elif active == "tab-opencode":
            self.query_one("#sessions-table", DataTable).focus()
            if not self._sessions_loaded:
                self._load_sessions()
            self._session_status()
        elif active == "tab-migration":
            self.query_one("#migration-table", DataTable).focus()
            if not self._migration_loaded:
                self._load_migration()
            self._migration_status()

    def on_data_table_row_highlighted(self, _) -> None:
        """Expose le chemin complet du projet courant en tooltip."""
        if self._active_tab() != "tab-opencode":
            return
        table = self.query_one("#sessions-table", DataTable)
        row = table.cursor_row
        entry = (
            self._session_rows[row]
            if 0 <= row < len(self._session_rows) else None
        )
        if entry:
            directory = (entry.get("location") or {}).get("directory")
            table.tooltip = directory or None
        else:
            table.tooltip = None

    # ── loaders ─────────────────────────────────────────────────────────────

    def _load_aliases(self) -> None:
        t = self.query_one("#alias-table", DataTable)
        t.clear(columns=True)
        t.add_columns("  ▶ Run  ", "  ? Man  ", "Alias", "Description / Commentaire", "Commande")
        self.alias_entries = parse_aliases(ALIASES_FILE)
        for i, e in enumerate(self.alias_entries):
            if e["type"] == "section":
                t.add_row(*_sec_row(e["title"]), key=f"as{i}")
            else:
                desc_cell = e["comment"] or f"[dim italic]{e['cmd']}[/dim italic]"
                t.add_row(
                    "[bold green] [SPC] [/bold green]",
                    "[bold cyan]  [H]  [/bold cyan]",
                    f"[bold yellow]{e['name']}[/bold yellow]",
                    desc_cell,
                    f"[dim]{e['cmd']}[/dim]",
                    key=f"a{i}",
                )
        n = sum(1 for e in self.alias_entries if e["type"] != "section")
        self._status(f"{n} alias  ·  {ALIASES_FILE}")

    def _load_functions(self) -> None:
        t = self.query_one("#func-table", DataTable)
        t.clear(columns=True)
        t.add_columns("  ▶ Run  ", "  ? Man  ", "Fonction", "Description / Commentaire", "Args")
        self.func_entries = parse_functions(FUNCTIONS_FILE)
        for i, e in enumerate(self.func_entries):
            if e["type"] == "section":
                t.add_row(*_sec_row(e["title"]), key=f"fs{i}")
            else:
                args_cell = "[bold magenta] $1… [/bold magenta]" if e["has_args"] else "[dim]  —  [/dim]"
                t.add_row(
                    "[bold green] [SPC] [/bold green]",
                    "[bold cyan]  [H]  [/bold cyan]",
                    f"[bold yellow]{e['name']}[/bold yellow]",
                    e["comment"] or "[dim]—[/dim]",
                    args_cell,
                    key=f"f{i}",
                )

    def _load_tools(self) -> None:
        self.tools_entries, self.dups_entries = parse_uv_tools()
        self._render_tools_table()
        self._load_duplicates()

    _SOURCE_LABELS = {
        "uv-tool":      "uv tool install",
        "project":      "projets uv",
        "pip-editable": "pip --editable",
    }
    _SOURCE_TAGS = {"uv-tool": "uv tool", "project": "projet uv", "pip-editable": "pip -e"}

    def _render_tools_table(self) -> None:
        t = self.query_one("#tools-table", DataTable)
        t.clear(columns=True)
        detail = self._tools_detail
        self._tool_rows = []

        info1_h, info2_h = ("État", "Structure (site-packages)") if detail else ("Python", "Chemin")
        t.add_columns("  ▶ Run  ", "  ? Man  ", "Source", "Outil", "Point d'entrée", info1_h, info2_h)

        current_source = None
        for e in self.tools_entries:
            if e["source"] != current_source:
                current_source = e["source"]
                label = self._SOURCE_LABELS.get(current_source) or current_source or ""
                t.add_row(
                    "", "",
                    "[dim cyan]" + "─" * 8 + "[/dim cyan]",
                    f"[bold bright_cyan]  ◆  {label}[/bold bright_cyan]",
                    "", "", "",
                    key=f"tsh{len(self._tool_rows)}",
                )
                self._tool_rows.append(None)

            if detail:
                info1, info2 = tool_install_state(e), tool_structure_summary(e["venv_dir"])
            else:
                info1, info2 = e["python"], _short_path(e["path"])
            source_cell = f"[dim]{self._SOURCE_TAGS.get(e['source'], e['source'])}[/dim]"
            entry_label = f"{e['name']} [dim](dossier projet)[/dim]" if e.get("is_root") else e["name"]
            t.add_row(
                "[bold green] [SPC] [/bold green]",
                "[bold cyan]  [H]  [/bold cyan]",
                source_cell,
                f"[bold yellow]{e['tool']}[/bold yellow]",
                entry_label,
                f"[dim]{info1}[/dim]",
                f"[dim]{info2}[/dim]",
                key=f"t{len(self._tool_rows)}",
            )
            self._tool_rows.append(e)

    # ── duplicates loader ────────────────────────────────────────────────────

    _DUP_REASON_LABELS = {
        "pip/uv": "pip non confirmé — version uv existe",
        "copie":  "Copie (chemin plus profond)",
    }

    def _load_duplicates(self) -> None:
        t = self.query_one("#dups-table", DataTable)
        t.clear(columns=True)
        t.add_columns("Raison", "Outil", "Version", "Canonique", "Arborescence")
        self._dup_rows = []

        by_reason: dict[str, list[dict]] = {}
        for e in self.dups_entries:
            by_reason.setdefault(e.get("_dup_reason", "?"), []).append(e)

        for reason_key in ("pip/uv", "copie"):
            group = by_reason.get(reason_key, [])
            if not group:
                continue
            sec_label = self._DUP_REASON_LABELS.get(reason_key, reason_key)
            t.add_row(
                f"[bold bright_cyan]  ◆  {sec_label}[/bold bright_cyan]",
                "[dim cyan]" + "─" * 38 + "[/dim cyan]",
                "", "", "",
                key=f"dsh{len(self._dup_rows)}",
            )
            self._dup_rows.append(None)
            for e in group:
                canon_name = _short_path(e.get("_dup_canonical", "")) or "—"
                root = Path(e["tool_dir"])
                tree_lines = render_dir_tree(root, max_depth=1, max_per_dir=10).splitlines()
                tree_lines[0] = _short_path(root) + "/"
                tree = "\n".join(tree_lines)
                t.add_row(
                    f"[dim]{sec_label}[/dim]",
                    f"[bold yellow]{e['tool']}[/bold yellow]",
                    f"[dim]{e.get('version') or '—'}[/dim]",
                    f"[dim cyan]{canon_name}[/dim cyan]",
                    f"[dim]{tree}[/dim]",
                    key=f"d{len(self._dup_rows)}",
                )
                self._dup_rows.append(e)

    # ── opencode sessions loader ─────────────────────────────────────────────

    def _load_sessions(self) -> None:
        selected_id = None
        if self._sessions_loaded and self._active_tab() == "tab-opencode":
            current = self._current()
            if current:
                selected_id = current.get("id")
        self._sessions_loaded = True
        self._sessions_error = None
        self._status("Chargement des sessions opencode…")
        if Path(OPENCODE_BIN).exists():
            sessions = list_opencode_sessions(archived=self._show_archived)
        else:
            sessions = None
            self._sessions_error = (
                f"opencode introuvable ({OPENCODE_BIN}) — vérifie l'installation, puis [r]."
            )
        if sessions is None:
            if not self._sessions_error:
                self._sessions_error = (
                    "Service opencode injoignable — vérifie `opencode api GET /api/info`, puis [r]."
                )
            self.sessions_entries = []
            self._sessions_active = set()
            self._sessions_tui = set()
            self._local_instances = {"by_session": {}, "unidentified": 0}
        else:
            self.sessions_entries = sessions
            self._sessions_active = list_active_sessions()
            self._local_instances = list_local_opencode_instances()
            self._sessions_tui = set(self._local_instances.get("by_session") or {})
        self._render_sessions_table()
        if selected_id:
            table = self.query_one("#sessions-table", DataTable)
            for index, row in enumerate(self._session_rows):
                if row and row.get("id") == selected_id:
                    table.move_cursor(row=index)
                    break
        if self._active_tab() == "tab-opencode":
            self._session_status()

    def _session_instance_cell(self, session_id: str) -> str:
        agent_active = session_id in self._sessions_active
        tui_open = session_id in self._sessions_tui
        if agent_active and tui_open:
            return "[bold green]⏺[/bold green][bold cyan]▣[/bold cyan]"
        if agent_active:
            return "[bold green]⏺[/bold green]"
        if tui_open:
            return "[bold cyan]▣[/bold cyan]"
        return "[dim]—[/dim]"

    def _session_section_row(self, title: str, ncols: int) -> tuple:
        cells = [""] * ncols
        cells[1] = f"[bold bright_cyan]  ◆  {title}[/bold bright_cyan]"
        if ncols > 2:
            cells[2] = "[dim cyan]" + "─" * 20 + "[/dim cyan]"
        return tuple(cells)

    def _session_row_cells(self, session: dict, git_cache: dict,
                           include_project: bool,
                           project_labels: dict[str, str]) -> list[str]:
        directory = (session.get("location") or {}).get("directory") or "?"
        session_id = session.get("id") or ""
        title = escape(_truncate(session.get("title") or "(sans titre)", 64))
        if session.get("_archived"):
            title = "[magenta]🗄[/magenta] " + title
        cells = [
            "[bold green] [SPC] [/bold green]",
            title,
            self._session_instance_cell(session_id),
            git_cell(git_cache.get(directory) or {}),
        ]
        if include_project:
            project = project_labels.get(directory) or _short_path(directory) or directory
            cells.append(f"[dim]{escape(_truncate_left(project, 34))}[/dim]")
        cells.extend([
            f"[dim]{escape(_session_model_label(session))}[/dim]",
            f"[dim]{_humanize_since((session.get('time') or {}).get('updated'))}[/dim]",
            f"[dim]{_fmt_cost(session.get('cost'))}[/dim]",
        ])
        return cells

    def _build_session_tree(self, groups: dict[str, list[dict]]) -> dict:
        def new_node(name: str) -> dict:
            return {"name": name, "children": {}, "sessions": [], "latest": 0, "count": 0}

        roots: dict[str, dict] = {}
        home = Path.home()
        for directory, group in groups.items():
            latest = max(
                ((s.get("time") or {}).get("updated") or 0) for s in group
            )
            path = Path(directory)
            try:
                relative = path.relative_to(home)
                root_name = "~"
                parts = relative.parts
            except ValueError:
                root_name = "/"
                parts = path.parts[1:] if path.is_absolute() else path.parts

            root = roots.setdefault(root_name, new_node(root_name))
            root["latest"] = max(root["latest"], latest)
            node = root
            for part in parts:
                child = node["children"].setdefault(part, new_node(part))
                child["latest"] = max(child["latest"], latest)
                node = child
            node["sessions"].extend(group)
            node["latest"] = max(node["latest"], latest)

        def count(node: dict) -> int:
            node["count"] = len(node["sessions"]) + sum(
                count(child) for child in node["children"].values()
            )
            return node["count"]

        for root in roots.values():
            count(root)
        return roots

    def _render_sessions_table(self) -> None:
        t = self.query_one("#sessions-table", DataTable)
        tree_view = self._sessions_view == "tree"
        t.clear(columns=True)
        if tree_view:
            t.add_columns(
                "  ▶  ", "Titre", "Instance", "Git", "Agent · Modèle",
                "Modifié", "Coût",
            )
            ncols = 7
        else:
            t.add_columns(
                "  ▶  ", "Titre", "Instance", "Git", "Projet",
                "Agent · Modèle", "Modifié", "Coût",
            )
            ncols = 8
        self._session_rows = []

        if self._sessions_error:
            row = [""] * ncols
            row[1] = f"[dim]{escape(self._sessions_error)}[/dim]"
            t.add_row(*row)
            self._session_rows.append(None)
            return

        if not self.sessions_entries:
            row = [""] * ncols
            row[1] = (
                "[dim]Aucune session archivée.[/dim]"
                if self._show_archived
                else "[dim]Aucune session opencode trouvée.[/dim]"
            )
            t.add_row(*row)
            self._session_rows.append(None)
            return

        groups: dict[str, list[dict]] = {}
        for session in self.sessions_entries:
            directory = (session.get("location") or {}).get("directory") or "?"
            groups.setdefault(directory, []).append(session)

        git_cache = {
            directory: git_snapshot(Path(directory)) for directory in groups
        }
        project_labels = _compact_project_labels(list(groups))

        def add_row(session: dict, include_project: bool) -> None:
            t.add_row(
                *self._session_row_cells(
                    session, git_cache, include_project, project_labels
                ),
                key=f"s{len(self._session_rows)}",
            )
            self._session_rows.append(session)

        def add_section(title: str) -> None:
            t.add_row(
                *self._session_section_row(title, ncols),
                key=f"ssh{len(self._session_rows)}",
            )
            self._session_rows.append(None)

        if tree_view:
            roots = self._build_session_tree(groups)
            for root in sorted(
                roots.values(),
                key=lambda node: (node["latest"], node["name"]),
                reverse=True,
            ):
                self._render_tree_node(root, 0, True, add_section, add_row)
            return

        sessions = sorted(
            self.sessions_entries,
            key=lambda s: (s.get("time") or {}).get("updated") or 0,
            reverse=True,
        )
        buckets: dict[str, list[dict]] = {}
        order = ["Aujourd'hui", "Hier", "7 derniers jours", "30 derniers jours", "Plus ancien"]
        for session in sessions:
            updated = (session.get("time") or {}).get("updated") or 0
            if updated:
                try:
                    days = (
                        datetime.now().date()
                        - datetime.fromtimestamp(updated / 1000).date()
                    ).days
                except (OSError, OverflowError, ValueError):
                    days = 999
            else:
                days = 999
            if days <= 0:
                bucket = order[0]
            elif days == 1:
                bucket = order[1]
            elif days <= 7:
                bucket = order[2]
            elif days <= 30:
                bucket = order[3]
            else:
                bucket = order[4]
            buckets.setdefault(bucket, []).append(session)
        for bucket in order:
            group = buckets.get(bucket)
            if not group:
                continue
            add_section(escape(f"{bucket}  ({len(group)})"))
            for session in group:
                add_row(session, include_project=True)

    def _render_tree_node(self, node: dict, depth: int, root: bool,
                          add_section, add_row) -> None:
        current = node
        parts = [node["name"]]
        while not current["sessions"] and len(current["children"]) == 1:
            current = next(iter(current["children"].values()))
            parts.append(current["name"])

        if root:
            if node["name"] == "~":
                label = "~/" if len(parts) == 1 else "~/" + "/".join(parts[1:]) + "/"
            else:
                label = "/" if len(parts) == 1 else "/" + "/".join(parts[1:]) + "/"
        else:
            label = "/".join(parts) + "/"

        title = "  " * depth + label + f"  ({current.get('count', 0)})"
        add_section(escape(title))
        for session in sorted(
            current["sessions"],
            key=lambda s: (s.get("time") or {}).get("updated") or 0,
            reverse=True,
        ):
            add_row(session, include_project=False)
        for child in sorted(
            current["children"].values(),
            key=lambda child: (child["latest"], child["name"]),
            reverse=True,
        ):
            self._render_tree_node(child, depth + 1, False, add_section, add_row)

    def _session_status(self) -> None:
        if self._sessions_error:
            self._status(self._sessions_error)
            return
        sessions = self.sessions_entries
        n = len(sessions)
        n_active = sum(1 for s in sessions if s.get("id") in self._sessions_active)
        n_tui = sum(1 for s in sessions if s.get("id") in self._sessions_tui)
        n_unidentified = (self._local_instances or {}).get("unidentified", 0)
        view_label = "archives" if self._show_archived else self._sessions_view
        self._status(
            f"{n} sessions · {n_active} agent · {n_tui} TUI · "
            f"{n_unidentified} non id. · vue {view_label}"
        )

    # ── migration / audit loader ─────────────────────────────────────────────

    def _load_migration(self) -> None:
        self._migration_loaded = True
        self._migration_error = None
        if not self.sessions_entries:
            discovered = list_opencode_sessions()
            if discovered:
                self.sessions_entries = discovered
        projects: dict[str, dict] = {}
        for session in self.sessions_entries:
            directory = (session.get("location") or {}).get("directory")
            if not directory:
                continue
            entry = projects.setdefault(directory, {
                "type": "migration",
                "directory": directory,
                "is_global": False,
                "sessions": 0,
                "last_used": 0,
            })
            entry["sessions"] += 1
            entry["last_used"] = max(
                entry["last_used"], (session.get("time") or {}).get("updated") or 0,
            )
        cwd = str(Path.cwd().resolve())
        projects.setdefault(cwd, {
            "type": "migration",
            "directory": cwd,
            "is_global": False,
            "sessions": 0,
            "last_used": 0,
        })

        entries: list[dict] = [{
            "type": "migration",
            "directory": str(Path.home()),
            "is_global": True,
            "sessions": 0,
            "last_used": 0,
        }]
        entries.extend(
            sorted(projects.values(), key=lambda item: item["last_used"], reverse=True)
        )
        for entry in entries:
            claude = self._claude_artifacts(entry)
            opencode = self._opencode_artifacts(entry)
            entry["claude_count"] = len(claude)
            entry["opencode_count"] = len(opencode)
            if claude and not opencode:
                entry["state"] = "à convertir"
            elif claude and opencode:
                entry["state"] = "mixte"
            elif opencode:
                entry["state"] = "OpenCode seul"
            else:
                entry["state"] = "vide"
        self.migration_entries = entries
        self._render_migration_table()
        if self._active_tab() == "tab-migration":
            self._migration_status()

    def _claude_artifacts(self, entry: dict) -> list[str]:
        if entry["is_global"]:
            candidates = [
                ("CLAUDE.md", CLAUDE_CONFIG_DIR / "CLAUDE.md"),
                ("settings.json", CLAUDE_CONFIG_DIR / "settings.json"),
                ("commands/", CLAUDE_CONFIG_DIR / "commands"),
                ("agents/", CLAUDE_CONFIG_DIR / "agents"),
                ("skills/", CLAUDE_CONFIG_DIR / "skills"),
                ("rules/", CLAUDE_CONFIG_DIR / "rules"),
            ]
            if CLAUDE_GLOBAL_JSON.is_file():
                candidates.append(("mcpServers", CLAUDE_GLOBAL_JSON))
        else:
            project = Path(entry["directory"])
            candidates = [
                ("CLAUDE.md", project / "CLAUDE.md"),
                (".claude/CLAUDE.md", project / ".claude" / "CLAUDE.md"),
                ("CLAUDE.local.md", project / "CLAUDE.local.md"),
                (".claude/settings.json", project / ".claude" / "settings.json"),
                (".claude/settings.local.json", project / ".claude" / "settings.local.json"),
                (".claude/commands/", project / ".claude" / "commands"),
                (".claude/agents/", project / ".claude" / "agents"),
                (".claude/skills/", project / ".claude" / "skills"),
                (".claude/rules/", project / ".claude" / "rules"),
                (".mcp.json", project / ".mcp.json"),
            ]
        return [label for label, path in candidates if path.exists()]

    def _opencode_artifacts(self, entry: dict) -> list[str]:
        if entry["is_global"]:
            candidates = [
                ("AGENTS.md", OPENCODE_CONFIG_DIR / "AGENTS.md"),
                ("opencode.json", OPENCODE_CONFIG_DIR / "opencode.json"),
                ("opencode.jsonc", OPENCODE_CONFIG_DIR / "opencode.jsonc"),
                ("commands/", OPENCODE_CONFIG_DIR / "commands"),
                ("agents/", OPENCODE_CONFIG_DIR / "agents"),
                ("skills/", OPENCODE_CONFIG_DIR / "skills"),
                ("instructions/", OPENCODE_CONFIG_DIR / "instructions"),
            ]
        else:
            project = Path(entry["directory"])
            candidates = [
                ("AGENTS.md", project / "AGENTS.md"),
                ("opencode.json", project / "opencode.json"),
                ("opencode.jsonc", project / "opencode.jsonc"),
                (".opencode/opencode.json", project / ".opencode" / "opencode.json"),
                (".opencode/opencode.jsonc", project / ".opencode" / "opencode.jsonc"),
                (".opencode/commands/", project / ".opencode" / "commands"),
                (".opencode/agents/", project / ".opencode" / "agents"),
                (".opencode/skills/", project / ".opencode" / "skills"),
                (".opencode/instructions/", project / ".opencode" / "instructions"),
            ]
        return [label for label, path in candidates if path.exists()]

    def _render_migration_table(self) -> None:
        t = self.query_one("#migration-table", DataTable)
        t.clear(columns=True)
        t.add_columns("  C  ", "Projet", "Claude", "OpenCode", "État", "Dernière session")
        self._migration_rows = []
        if self._migration_error:
            t.add_row("", f"[dim]{escape(self._migration_error)}[/dim]", "", "", "", "")
            self._migration_rows.append(None)
            return
        for entry in self.migration_entries:
            if entry["is_global"]:
                label = "Global (~/.claude)"
            else:
                label = _short_path(entry["directory"]) or entry["directory"]
            state = entry["state"]
            if state == "à convertir":
                state_cell = "[bold magenta]à convertir[/bold magenta]"
            elif state == "mixte":
                state_cell = "[yellow]mixte[/yellow]"
            elif state == "OpenCode seul":
                state_cell = "[green]OpenCode seul[/green]"
            else:
                state_cell = "[dim]vide[/dim]"
            last = _humanize_since(entry["last_used"]) if entry["last_used"] else "—"
            t.add_row(
                "[bold magenta]  [C]  [/bold magenta]",
                f"[bold yellow]{escape(label)}[/bold yellow]",
                f"{entry['claude_count']} fichier(s)",
                f"{entry['opencode_count']} fichier(s)",
                state_cell,
                f"[dim]{last}[/dim]",
                key=f"m{len(self._migration_rows)}",
            )
            self._migration_rows.append(entry)

    def _migration_status(self) -> None:
        if self._migration_error:
            self._status(self._migration_error)
            return
        total = len(self.migration_entries)
        todo = sum(1 for entry in self.migration_entries if entry["state"] == "à convertir")
        self._status(f"{total} portée(s) · {todo} à convertir")

    # ── helpers ─────────────────────────────────────────────────────────────

    def _status(self, msg: str) -> None:
        self._status_info = msg
        self._refresh_status()

    def _set_status_keys(self, keys: str) -> None:
        self._status_keys = keys
        self._refresh_status()

    def _refresh_status(self) -> None:
        info = self._status_info or ""
        keys = self._status_keys or ""
        first = second = ""
        if keys:
            first, sep, second = keys.partition("\n")
            if not sep:
                second = ""
        info_line = f"{info}  ·  {first}" if info and first else (info or first)
        self.query_one("#status-info", Static).update(info_line)
        self.query_one("#status-keys", Static).update(second)

    def _status_keys_for(self, active: str) -> str:
        if active == "tab-alias":
            return (
                "[Espace] lancer  ·  [h] man/aide  ·  [a] AGENTS  ·  [c] config  ·  "
                "[e] codium  ·  [i] git  ·  [r] recharger\n"
                "[y] chemin  ·  [n] session  ·  [P] profils  ·  [E] contexts  ·  [Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        if active == "tab-func":
            return (
                "[Espace] lancer  ·  [h] corps/aide  ·  [a] AGENTS  ·  [c] config  ·  "
                "[e] codium  ·  [i] git  ·  [r] recharger\n"
                "[y] chemin  ·  [n] session  ·  [P] profils  ·  [E] contexts  ·  [Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        if active == "tab-tools":
            return (
                "[Espace] dossier  ·  [h] man/aide  ·  [t] arbre  ·  [s] colonnes  ·  "
                "[d] README  ·  [m]/[M] modules  ·  [g]/[G] deps\n"
                "[a] AGENTS  ·  [c] config  ·  [e] codium  ·  [i] git  ·  "
                "[y] chemin  ·  [n] session  ·  [P] profils  ·  [E] contexts  ·  [r] recharger  ·  [Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        if active == "tab-dups":
            return (
                "[Espace] dolphin  ·  [t] arbres comparés  ·  [a] AGENTS  ·  "
                "[c] config  ·  [e] codium  ·  [i] git  ·  [r] recharger\n"
                "[y] chemin  ·  [n] session  ·  [P] profils  ·  [E] contexts  ·  [Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        if active == "tab-opencode":
            return (
                "[Espace] onglet  ·  [o] instance  ·  [v] vue date/arbre  ·  "
                "[e] codium  ·  [i] git  ·  [s] stats  ·  [d] docs\n"
                "[a] AGENTS  ·  [c] config  ·  [t] arbre  ·  [x] supprimer  ·  "
                "[z] archiver  ·  [Z] archives  ·  [h] aide  ·  [y] chemin  ·  [n] session  ·  "
                "[P] profils  ·  [E] contexts  ·  [r] recharger  ·  [Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        if active == "tab-migration":
            return (
                "[C] convertir Claude→OpenCode  ·  [A] audit  ·  [s] dernier rapport  ·  "
                "[d] docs  ·  [t] arbre  ·  [e] codium  ·  [i] git  ·  [Espace]/[h] aide\n"
                "[a] AGENTS  ·  [c] config  ·  [y] chemin  ·  [n] session  ·  [P] profils  ·  [E] contexts  ·  [r] rescan  ·  "
                "[Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"
            )
        return "[Tab]/[Ctrl+←/→] onglets  ·  [q] quitter"

    def _current(self) -> dict | None:
        """Retourne l'entrée sous le curseur, ou None si c'est une section/en-tête."""
        active = self._active_tab()
        if active == "tab-alias":
            t, entries = self.query_one("#alias-table", DataTable), self.alias_entries
            row = t.cursor_row
            if 0 <= row < len(entries):
                e = entries[row]
                return None if e["type"] == "section" else e
            return None
        if active == "tab-func":
            t, entries = self.query_one("#func-table", DataTable), self.func_entries
            row = t.cursor_row
            if 0 <= row < len(entries):
                e = entries[row]
                return None if e["type"] == "section" else e
            return None

        if active == "tab-dups":
            t = self.query_one("#dups-table", DataTable)
            row = t.cursor_row
            if 0 <= row < len(self._dup_rows):
                return self._dup_rows[row]
            return None

        if active == "tab-opencode":
            t = self.query_one("#sessions-table", DataTable)
            row = t.cursor_row
            if 0 <= row < len(self._session_rows):
                return self._session_rows[row]
            return None

        if active == "tab-migration":
            t = self.query_one("#migration-table", DataTable)
            row = t.cursor_row
            if 0 <= row < len(self._migration_rows):
                return self._migration_rows[row]
            return None

        t = self.query_one("#tools-table", DataTable)
        row = t.cursor_row
        if 0 <= row < len(self._tool_rows):
            return self._tool_rows[row]
        return None

    # ── action : run ────────────────────────────────────────────────────────

    def action_run_entry(self) -> None:
        active = self._active_tab()
        if active == "tab-migration":
            self._status("[C] convertir Claude → OpenCode  ·  [A] audit  ·  [d] docs  ·  [t] arbre")
            return
        if active == "tab-opencode":
            entry = self._current()
            if entry:
                self._resume_session(entry)
            return
        if active == "tab-dups":
            entry = self._current()
            if entry:
                canonical = entry.get("_dup_canonical")
                if canonical and canonical != entry["tool_dir"]:
                    self._open_file_manager_split(entry["tool_dir"], canonical)
                else:
                    self._open_file_manager(entry["tool_dir"])
            return
        if active == "tab-tools":
            entry = self._current()
            if entry:
                self._open_file_manager(entry["tool_dir"])
            return
        entry = self._current()
        if not entry:
            return
        if entry["type"] == "alias":
            self._run_alias(entry)
        elif entry["type"] == "func":
            self._run_function(entry)
        else:
            self._run_tool(entry)

    def _open_file_manager(self, path: str) -> None:
        # dolphin appelé directement (pas via xdg-open) : il détecte sa propre
        # instance via D-Bus et ouvre dans la fenêtre existante plutôt qu'en créer
        # une nouvelle. stdout/stderr → DEVNULL pour éviter les messages sur le TUI.
        subprocess.Popen(
            ["dolphin", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._status(f"Explorateur ouvert : {_short_path(path)}")

    def _open_file_manager_split(self, path_left: str, path_right: str) -> None:
        # --split + --new-window : nouvelle fenêtre à deux volets (un par
        # package), pour comparer visuellement le doublon et son canonique.
        subprocess.Popen(
            ["dolphin", "--split", "--new-window", path_left, path_right],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._status(f"Vue scindée : {_short_path(path_left)}  ↔  {_short_path(path_right)}")

    def _run_alias(self, e: dict) -> None:
        self._status(f"Lancement : {e['name']}  →  {e['cmd']}")
        with self.suspend():
            print(f"\n\033[1;32m▶  {e['name']}\033[0m  :  {e['cmd']}\n{'─'*60}")
            subprocess.run(["bash", "-i", "-c", e["cmd"]])
            input("\n\033[2m[ Appuyez sur Entrée pour revenir au menu ]\033[0m")

    def _run_function(self, e: dict) -> None:
        name = e["name"]
        if not e["has_args"]:
            self._status(f"Lancement : {name}()")
            with self.suspend():
                print(f"\n\033[1;32m▶  {name}\033[0m\n{'─'*60}")
                subprocess.run(["bash", "-i", "-c", name])
                input("\n\033[2m[ Appuyez sur Entrée pour revenir au menu ]\033[0m")
        else:
            self._status(f"{name}() — tapez les arguments puis Entrée")
            with self.suspend():
                print(f"\n\033[1;33m▶  {name}\033[0m  \033[33m[arguments requis]\033[0m")
                if e["comment"]:
                    print(f"\033[2m   {e['comment']}\033[0m")
                print(f"{'─'*60}")
                readline.set_startup_hook(lambda: readline.insert_text(f"{name} "))
                try:
                    cmd = input("\033[1;33m$ \033[0m")
                except (EOFError, KeyboardInterrupt):
                    cmd = ""
                finally:
                    readline.set_startup_hook(None)
                if cmd.strip():
                    print()
                    subprocess.run(["bash", "-i", "-c", cmd])
                    input("\n\033[2m[ Appuyez sur Entrée pour revenir au menu ]\033[0m")

    def _run_tool(self, e: dict) -> None:
        name = e["tool"] if e.get("is_root") else e["name"]
        prefill = f"cd '{e['tool_dir']}' && " if e.get("is_root") else f"{e['name']} "
        self._status(f"{name} — tapez des arguments si besoin, puis Entrée")
        with self.suspend():
            print(f"\n\033[1;32m▶  {name}\033[0m  \033[2m({e['tool']} v{e['version']})\033[0m\n{'─'*60}")
            readline.set_startup_hook(lambda: readline.insert_text(prefill))
            try:
                cmd = input("\033[1;33m$ \033[0m")
            except (EOFError, KeyboardInterrupt):
                cmd = ""
            finally:
                readline.set_startup_hook(None)
            if cmd.strip():
                print()
                subprocess.run(["bash", "-i", "-c", cmd])
                input("\n\033[2m[ Appuyez sur Entrée pour revenir au menu ]\033[0m")

    # ── action : sessions opencode ──────────────────────────────────────────

    def action_focus_instance(self) -> None:
        if self._active_tab() != "tab-opencode":
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne une session opencode")
            return
        instances = list_local_opencode_instances()
        self._local_instances = instances
        self._sessions_tui = set(instances.get("by_session") or {})
        selected_id = entry.get("id")
        self._render_sessions_table()
        table = self.query_one("#sessions-table", DataTable)
        for index, row in enumerate(self._session_rows):
            if row and row.get("id") == selected_id:
                table.move_cursor(row=index)
                break
        items = (instances.get("by_session") or {}).get(entry.get("id"), [])
        if not items:
            self._status("Aucune instance TUI ouverte — ouverture dans un terminal")
            self._resume_session(entry)
            return
        last_message = ""
        for info in items:
            focused, message = _focus_opencode_instance(info)
            last_message = message
            if focused:
                self._status(f"Instance PID {info.get('pid')} — {message}")
                return
        self._status(last_message or "Impossible d'ouvrir l'instance")

    def action_toggle_sessions_view(self) -> None:
        if self._active_tab() != "tab-opencode":
            return
        entry = self._current()
        selected_id = entry.get("id") if entry else None
        self._sessions_view = "tree" if self._sessions_view == "date" else "date"
        self._render_sessions_table()
        table = self.query_one("#sessions-table", DataTable)
        if selected_id:
            for index, row in enumerate(self._session_rows):
                if row and row.get("id") == selected_id:
                    table.move_cursor(row=index)
                    break
        self._session_status()

    def action_git_info(self) -> None:
        directory = self._docs_context_dir()
        if directory is None:
            self._status("Sélectionne une session ou un projet")
            return
        if not directory.is_dir():
            self._status(f"Répertoire introuvable : {directory}")
            return
        snapshot = git_snapshot(directory, force=True)
        title = escape(f"◆ Git — {_short_path(directory)}")
        self.push_screen(
            ReadmeOverlay(title, git_info_text(directory, snapshot),
                          markup=False, hint="i")
        )

    def _spawn_editor(self, path: Path) -> tuple[bool, str]:
        config = load_app_config()
        try:
            command = shlex.split(config.get("editor") or "codium")
        except ValueError:
            command = []
        if not command:
            return False, f"Éditeur invalide dans {_tilde(ALIASES_MENU_CONFIG)}"
        if any("{path}" in part for part in command):
            command = [part.replace("{path}", str(path)) for part in command]
        else:
            command.append(str(path))
        try:
            subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except (FileNotFoundError, OSError) as exc:
            return False, (
                f"Éditeur introuvable ({command[0]}) — configure editor dans "
                f"{_tilde(ALIASES_MENU_CONFIG)} ({exc})"
            )
        return True, f"Ouverture dans {Path(command[0]).name} : {_tilde(path)}"

    def action_open_editor(self) -> None:
        directory = self._docs_context_dir()
        if directory is None:
            self._status("Sélectionne une session ou un projet")
            return
        if not directory.is_dir():
            self._status(f"Répertoire introuvable : {directory}")
            return
        ok, message = self._spawn_editor(directory)
        self._status(message)

    def action_edit_contexts(self) -> None:
        if not CONTEXTS_CONFIG.is_file():
            self._status(f"Fichier absent : {_tilde(CONTEXTS_CONFIG)}")
            return
        ok, message = self._spawn_editor(CONTEXTS_CONFIG)
        self._status(message)

    def action_show_profiles(self) -> None:
        profiles, errors = load_context_profiles()
        self.push_screen(ProfileOverlay(profiles, errors))

    def action_new_session(self) -> None:
        base = self._docs_context_dir() or Path.cwd()
        if not base.is_dir():
            self._status(f"Répertoire introuvable : {base}")
            return
        profiles, errors = load_context_profiles()
        self.push_screen(
            NewSessionOverlay(base, profiles, errors),
            self._create_session_from_overlay,
        )

    def _create_session_from_overlay(self, result) -> None:
        if not result:
            return
        directory, profile, title, write_agents = result

        agents_message = ""
        if profile and write_agents:
            ok, agents_message = apply_profile_to_agents(directory, profile)
            if not ok:
                self._status(f"Session non créée — {agents_message}")
                return
        elif profile:
            agents_message = "profil non appliqué (AGENTS.md non modifié)"

        created = _opencode_api(
            "POST", "/api/session",
            data={"title": title, "location": {"directory": str(directory)}},
        )
        if created is None:
            self._status("Échec de création de la session OpenCode")
            return
        session = created.get("data") or {}
        session_id = session.get("id")
        if not session_id:
            self._status("Session créée mais identifiant absent de la réponse")
            return

        self._sessions_loaded = False
        self._load_sessions()
        table = self.query_one("#sessions-table", DataTable)
        for index, row in enumerate(self._session_rows):
            if row and row.get("id") == session_id:
                table.move_cursor(row=index)
                break

        opened, launch = launch_opencode_tab(session_id, directory)
        message = (
            f"Session créée — {launch} : {title}"
            if opened
            else f"Session créée, mais non ouverte — {launch}"
        )
        if agents_message:
            message += f"  ·  {agents_message}"
        self._status(message)

    def action_copy_path(self) -> None:
        directory = self._docs_context_dir()
        if directory is None:
            self._status("Sélectionne une session ou un projet")
            return
        if _copy_to_clipboard(str(directory)):
            self._status(f"Chemin copié : {_tilde(directory)}")
        else:
            self._status(f"Impossible de copier le chemin : {_tilde(directory)}")

    def _resume_session(self, session: dict) -> None:
        session_id = session.get("id")
        directory = (session.get("location") or {}).get("directory")
        if not session_id:
            return
        if not directory or not Path(directory).is_dir():
            self._status(f"Répertoire introuvable : {directory or '?'}")
            return
        title = session.get("title") or session_id
        ok, detail = launch_opencode_tab(session_id, Path(directory))
        if ok:
            self._status(f"Session ouverte — {detail} : {title}")
        else:
            self._status(f"Session non ouverte — {detail} : {title}")

    def _docs_context_dir(self) -> Path | None:
        """Dossier de référence pour AGENTS/CLAUDE/config : sélection courante ou cwd."""
        active = self._active_tab()
        entry = self._current()
        if active == "tab-opencode":
            if not entry:
                return None
            directory = (entry.get("location") or {}).get("directory")
            return Path(directory) if directory else None
        if active == "tab-migration":
            if not entry:
                return None
            return Path(entry["directory"])
        if active in ("tab-tools", "tab-dups"):
            return Path(entry["tool_dir"]) if entry else None
        return Path.cwd()

    def action_show_agents(self) -> None:
        directory = self._docs_context_dir()
        if directory is None:
            self._status("Sélectionne une session pour afficher ses AGENTS.md")
            return
        text = format_opencode_docs(directory, instructions=True, config=False)
        title = escape(f"◆ AGENTS.md / CLAUDE.md — {_short_path(directory)}")
        self.push_screen(ReadmeOverlay(title, text, markup=False, hint="a"))

    def action_show_opencode_config(self) -> None:
        directory = self._docs_context_dir()
        if directory is None:
            self._status("Sélectionne une session pour afficher sa configuration")
            return
        text = format_opencode_docs(directory, instructions=False, config=True)
        title = escape(f"◆ opencode.json — {_short_path(directory)}")
        self.push_screen(ReadmeOverlay(title, text, markup=False, hint="c"))

    def action_archive_session(self) -> None:
        if self._active_tab() != "tab-opencode":
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne une session à archiver")
            return
        session_id = entry.get("id")
        if not session_id:
            return
        if session_id in list_active_sessions():
            self._status("Session active — arrête-la avant de l'archiver")
            return
        archive = not self._show_archived
        result = _opencode_api(
            "PATCH", f"/api/session/{session_id}",
            data={"archived": archive},
        )
        if result is None:
            self._status("Échec de l'archivage — session inchangée")
            return
        title = entry.get("title") or session_id
        self._load_sessions()
        self._status(
            f"Session {'archivée' if archive else 'désarchivée'} : {title}"
        )

    def action_toggle_archive_view(self) -> None:
        if self._active_tab() != "tab-opencode":
            return
        self._show_archived = not self._show_archived
        self._load_sessions()

    def action_delete_session(self) -> None:
        if self._active_tab() != "tab-opencode":
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne une session à supprimer")
            return
        if entry.get("id") in list_active_sessions():
            self._status("Session active — arrête-la avant de la supprimer")
            return
        title = entry.get("title") or entry.get("id", "?")
        directory = (entry.get("location") or {}).get("directory") or "?"
        body = (
            f"{title}\n"
            f"{entry.get('id', '?')}\n"
            f"{directory}\n\n"
            f"Cette action supprime aussi les éventuels sous-agents."
        )
        self.push_screen(
            ConfirmOverlay("Supprimer définitivement cette session ?", body),
            lambda confirmed: self._delete_session(entry) if confirmed else None,
        )

    def _delete_session(self, session: dict) -> None:
        session_id = session.get("id")
        if not session_id:
            return
        if session_id in list_active_sessions():
            self._status("Session active — suppression annulée")
            return
        if _opencode_api("DELETE", f"/api/session/{session_id}") is None:
            self._status("Échec de la suppression — session conservée")
            return
        title = session.get("title") or session_id
        self._load_sessions()
        self._status(f"Session supprimée : {title}")

    # ── actions : migration Claude → OpenCode ───────────────────────────────

    def action_convert_claude(self) -> None:
        if self._active_tab() != "tab-migration":
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un projet à convertir")
            return
        scope = Path(entry["directory"])
        self._status(f"Analyse de {entry['directory']}…")
        try:
            plan = build_claude_conversion_plan(scope, is_global=entry["is_global"])
        except Exception as exc:  # noqa: BLE001 - ne jamais faire tomber la TUI
            self._status(f"Erreur pendant l'analyse : {exc}")
            return
        if not plan.has_changes():
            self.push_screen(
                ReadmeOverlay(
                    "◆ Claude → OpenCode — rien à convertir",
                    _plan_summary(plan, actionable=False),
                    markup=False, hint="C",
                )
            )
            return
        title = f"◆ Conversion Claude → OpenCode — {_short_path(scope) if not entry['is_global'] else 'Global'}"
        self.push_screen(
            ConversionOverlay(title, _plan_summary(plan)),
            lambda confirmed: self._apply_conversion(plan) if confirmed else None,
        )

    def _apply_conversion(self, plan: ConversionPlan) -> None:
        try:
            result = apply_conversion_plan(plan)
        except Exception as exc:  # noqa: BLE001 - ne jamais faire tomber la TUI
            self._status(f"Échec de la conversion : {exc}")
            return
        self._migration_loaded = False
        self._load_migration()
        self.push_screen(
            ReadmeOverlay(
                "◆ Conversion terminée",
                _conversion_result_text(result),
                markup=False, hint="d",
            )
        )

    def action_audit_project(self) -> None:
        if self._active_tab() != "tab-migration":
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un projet à auditer")
            return
        self._status(f"Audit de {entry['directory']}…")
        try:
            audit = audit_global() if entry["is_global"] else audit_project(Path(entry["directory"]))
        except Exception as exc:  # noqa: BLE001 - ne jamais faire tomber la TUI
            self._status(f"Erreur pendant l'audit : {exc}")
            return
        title = f"◆ Audit bonnes pratiques — {audit['label']}"
        self.push_screen(ReadmeOverlay(title, format_audit_report(audit), markup=False, hint="A"))

    def _latest_conversion_report(self, entry: dict) -> Path | None:
        root = (
            OPENCODE_CONFIG_DIR / ".claude-backup" if entry["is_global"]
            else Path(entry["directory"]) / ".claude-backup"
        )
        reports = sorted(root.glob("*/CONVERSION_REPORT.md"))
        return reports[-1] if reports else None

    # ── action : man / help ─────────────────────────────────────────────────

    def action_show_help(self) -> None:
        entry = self._current()
        if not entry:
            return

        if entry.get("type") == "session":
            directory = (entry.get("location") or {}).get("directory") or "?"
            self._status(
                f"cd '{directory}' && opencode --session {entry.get('id', '?')}"
            )
            return

        if entry.get("type") == "migration":
            self._status("[C] convertir Claude → OpenCode  ·  [A] audit bonnes pratiques")
            return

        if entry["type"] == "alias":
            target = man_target(entry["cmd"])
            if not target:
                return
            self._status(f"Manuel : {target}")
            with self.suspend():
                show_man_or_help(target)
        elif entry["type"] == "func":
            name = entry["name"]
            self._status(f"Corps de la fonction : {name}")
            with self.suspend():
                header = (
                    f"\033[1;36m# {name}\033[0m"
                    + (f"\n\033[2m# {entry['comment']}\033[0m" if entry["comment"] else "")
                    + f"\n{'─'*60}\n"
                )
                body = entry["body"] or "(corps vide)"
                subprocess.run(["less", "-R"], input=(header + body + "\n").encode())
        elif entry.get("is_root"):
            self._status(f"Résumé du projet : {entry['tool']}")
            with self.suspend():
                structure = tool_structure_summary(entry["venv_dir"], limit=1000)
                state = tool_install_state(entry)
                summary = (
                    f"\033[1;36m# {entry['tool']}\033[0m  v{entry['version'] or '?'}\n"
                    f"\033[2mRépertoire : {entry['tool_dir']}\033[0m\n"
                    f"\033[2mPython venv : {entry['python'] or '(non créé)'}\033[0m\n"
                    f"\033[2mÉtat : {state}\033[0m\n"
                    f"{'─'*60}\n"
                    f"Contenu de site-packages :\n{structure}\n"
                )
                subprocess.run(["less", "-R"], input=summary.encode())
        else:
            name = entry["name"]
            self._status(f"Manuel : {name}")
            with self.suspend():
                show_man_or_help(name)

    # ── action : vues de l'onglet Outils uv ─────────────────────────────────

    def action_toggle_view(self) -> None:
        active = self._active_tab()
        if active == "tab-opencode":
            entry = self._current()
            if not entry:
                self._status("Sélectionne une session pour voir son arbre de répertoire")
                return
            directory = (entry.get("location") or {}).get("directory")
            if not directory or not Path(directory).is_dir():
                self._status(f"Répertoire introuvable : {directory or '?'}")
                return
            target_dir = Path(directory)
            title = escape(f"◆ {entry.get('title') or 'session'}  —  {_short_path(target_dir)}")
            self.push_screen(DirTreeOverlay(title, render_dir_tree(target_dir)))
            return
        if active == "tab-migration":
            entry = self._current()
            if not entry:
                self._status("Sélectionne un projet pour voir son arbre")
                return
            target_dir = Path(entry["directory"])
            if not target_dir.is_dir():
                self._status(f"Répertoire introuvable : {target_dir}")
                return
            label = "Global" if entry["is_global"] else _short_path(target_dir)
            title = escape(f"◆ {label}  —  {_short_path(target_dir)}")
            self.push_screen(DirTreeOverlay(title, render_dir_tree(target_dir)))
            return
        if active not in ("tab-tools", "tab-dups") or not self._tools_loaded:
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un outil/projet pour voir son arbre d'installation")
            return
        target_dir = Path(entry["tool_dir"])
        title = f"◆ {entry['tool']}  —  {_short_path(target_dir)}"

        if active == "tab-dups":
            canonical = entry.get("_dup_canonical")
            if canonical and canonical != entry["tool_dir"]:
                canon_dir = Path(canonical)
                title2 = f"◆ {entry['tool']} (canonique)  —  {_short_path(canon_dir)}"
                self.push_screen(DirTreeOverlay(
                    title, render_dir_tree(target_dir),
                    title2, render_dir_tree(canon_dir),
                ))
                return

        self.push_screen(DirTreeOverlay(title, render_dir_tree(target_dir)))

    def action_toggle_detail(self) -> None:
        if self._active_tab() == "tab-migration":
            entry = self._current()
            if not entry:
                self._status("Sélectionne une portée pour voir son dernier rapport")
                return
            report = self._latest_conversion_report(entry)
            if report is None:
                self._status("Aucun rapport de conversion — lance [C] pour convertir")
                return
            self.push_screen(
                ReadmeOverlay(
                    f"◆ Dernier rapport — {_tilde(report.parent)}",
                    _read_text(report), markup=False, hint="s",
                )
            )
            return
        if self._active_tab() == "tab-opencode":
            entry = self._current()
            if not entry:
                self._status("Sélectionne une session pour afficher ses statistiques")
                return
            self._status("Lecture des derniers échanges…")
            body = format_session_details(entry)
            title = escape(f"◆ Session — {entry.get('title') or entry.get('id')}")
            self.push_screen(ReadmeOverlay(title, body, markup=False, hint="s"))
            return
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        self._tools_detail = not self._tools_detail
        self._render_tools_table()
        self._status("Détails : " + ("état + structure" if self._tools_detail else "python + chemin"))

    def action_show_doc(self) -> None:
        if self._active_tab() == "tab-opencode":
            entry = self._current()
            if not entry:
                self._status("Sélectionne une session pour afficher ses documents")
                return
            directory = (entry.get("location") or {}).get("directory")
            if not directory:
                self._status("Session sans répertoire de travail")
                return
            text = format_opencode_docs(Path(directory), instructions=True, config=True)
            title = escape(f"◆ {entry.get('title') or 'session'}  —  documents opencode")
            self.push_screen(ReadmeOverlay(title, text, markup=False, hint="d"))
            return
        if self._active_tab() == "tab-migration":
            entry = self._current()
            if not entry:
                self._status("Sélectionne un projet pour afficher ses documents")
                return
            directory = Path(entry["directory"])
            text = format_opencode_docs(directory, instructions=True, config=True)
            label = "Global" if entry["is_global"] else _short_path(directory)
            title = escape(f"◆ {label}  —  documents Claude/OpenCode")
            self.push_screen(ReadmeOverlay(title, text, markup=False, hint="d"))
            return
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un outil/projet pour afficher son README")
            return
        target_dir = Path(entry["tool_dir"])
        readme = find_readme(target_dir)
        title = f"◆ {entry['tool']}  —  README"
        if readme is None:
            text = f"(aucun README trouvé dans {target_dir})"
        else:
            try:
                text = readme.read_text(errors="replace")
            except OSError:
                text = "(impossible de lire le fichier)"
        self.push_screen(ReadmeOverlay(title, text, markup=False))

    def action_show_mermaid(self) -> None:
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un outil/projet pour voir sa structure interne")
            return
        target_dir = Path(entry["tool_dir"])
        # Tient à jour le cache ARCHITECTURE.md (texte Mermaid, pour GitHub/lecture
        # ultérieure) tout en affichant un résumé texte par-dessus la liste.
        architecture_diagram(target_dir, entry["tool"])
        src_root = _find_package_root(target_dir, entry["tool"])
        if src_root is None:
            self._status("Aucun code source Python trouvé pour générer un schéma")
            return
        py_files = _iter_py_files(src_root)
        nodes, edges, omitted, edge_symbols = _diagram_graph(py_files, src_root, src_root.name)
        body = _format_module_structure(nodes, edges, omitted, edge_symbols)
        title = f"◆ {entry['tool']}  —  structure interne ({len(nodes)} modules)"
        self.push_screen(SchemaOverlay(title, body))

    def action_show_mermaid_html(self) -> None:
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        entry = self._current()
        if not entry:
            self._status("Sélectionne un outil/projet pour voir sa structure interne")
            return
        target_dir = Path(entry["tool_dir"])
        architecture_diagram(target_dir, entry["tool"])
        src_root = _find_package_root(target_dir, entry["tool"])
        if src_root is None:
            self._status("Aucun code source Python trouvé pour générer un schéma")
            return
        py_files = _iter_py_files(src_root)
        nodes, edges, omitted, edge_symbols = _diagram_graph(py_files, src_root, src_root.name)
        if not nodes:
            self._status("Aucun module trouvé pour générer un schéma")
            return
        slug = re.sub(r"[^0-9A-Za-z_-]+", "_", entry["tool"])[:40]
        digest = hashlib.sha1(str(target_dir).encode()).hexdigest()[:8]
        out_path = Path.home() / ".cache" / "aliases_menu" / f"architecture_{slug}_{digest}.html"
        title = f"Structure interne — {entry['tool']}" + (f"  ({omitted} non affiché(s))" if omitted else "")
        _render_graph_html(nodes, {(a, b, "import") for a, b in edges}, title, out_path,
                            edge_symbols={(a, b): s for (a, b), s in edge_symbols.items()})
        webbrowser.open(f"file://{out_path}")
        self._status(f"Structure HTML ouverte dans le navigateur · {out_path}")

    def action_show_dep_graph_terminal(self) -> None:
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        self._status("Analyse des dépendances entre packages…")
        nodes, edges, labels, omitted, edge_symbols = build_dependency_graph(self.tools_entries)
        body = _format_dependency_text(nodes, edges, labels, omitted, edge_symbols)
        title = f"◆ Dépendances entre packages ({len(nodes)} packages, {len(edges)} liens)"
        self.push_screen(DepGraphOverlay(title, body))
        self._status(f"{len(nodes)} package(s), {len(edges)} dépendance(s) détectée(s)")

    def action_show_dep_graph_html(self) -> None:
        if self._active_tab() != "tab-tools" or not self._tools_loaded:
            return
        self._status("Analyse des dépendances entre packages…")
        nodes, edges, labels, omitted, edge_symbols = build_dependency_graph(self.tools_entries)
        if not nodes:
            self._status("Aucune dépendance détectée entre les packages")
            return
        out_path = Path.home() / ".cache" / "aliases_menu" / "dep_graph.html"
        title = f"Dépendances entre packages ({len(nodes)} packages, {omitted} non affiché(s))"
        node_titles = {td: _short_path(td) for td in nodes}
        port = _ensure_path_opener_server()
        _render_graph_html(nodes, edges, title, out_path, labels, edge_symbols,
                           node_titles=node_titles, opener_port=port)
        webbrowser.open(f"file://{out_path}")
        self._status(f"Graphe HTML ouvert dans le navigateur · {out_path}  [clic sur nœud → dolphin]")

    # ── action : reload ─────────────────────────────────────────────────────

    def action_reload(self) -> None:
        if self._active_tab() == "tab-opencode":
            _GIT_CACHE.clear()
            self._load_sessions()
            return
        if self._active_tab() == "tab-migration":
            self._migration_loaded = False
            self._load_migration()
            return
        self._load_aliases()
        self._load_functions()
        if self._tools_loaded:
            self._load_tools()
        if self._sessions_loaded:
            _GIT_CACHE.clear()
            self._load_sessions()
        if self._migration_loaded:
            self._migration_loaded = False
            self._load_migration()


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    AliasMenu().run()
