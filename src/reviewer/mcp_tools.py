"""Serveur MCP d'outils de navigation dans le code, pour les reviewers.

Outils (lecture seule, confinés à une racine) : ``read_file``, ``search_repo``,
``find_definition``, ``find_references``, ``list_dir``. Le reviewer les appelle via un
client MCP (``reviewer.tools.McpToolbox``) ; tout autre client MCP peut aussi s'en servir.

Lancement : ``uv run review-tools-mcp --root <dépôt>`` (transport stdio).
"""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "__pycache__", ".venv"}
MAX_FILE_BYTES = 1_000_000
MAX_HITS = 40
MAX_READ_LINES = 400
DEF_CONTEXT_LINES = 20
SYMBOL_RE = re.compile(r"[A-Za-z_$][\w$]*")


def _definition_patterns(symbol: str) -> dict[str, re.Pattern[str]]:
    s = re.escape(symbol)
    c_like = re.compile(
        rf"^(?:#define\s+{s}\b|(?:typedef\s+)?(?:struct|enum|union)\s+{s}\b"
        rf"|[A-Za-z_][\w\s\*\(\)]*\b{s}\s*\([^;]*$)"
    )
    js = re.compile(
        rf"\bfunction\s*\*?\s*{s}\b|\bclass\s+{s}\b|\b(?:const|let|var)\s+{s}\s*="
        rf"|^\s*(?:static\s+|async\s+|get\s+|set\s+)*{s}\s*\([^)]*\)\s*\{{?\s*$"
    )
    rust = re.compile(
        rf"\b(?:fn|struct|enum|trait|type|const|static|mod|macro_rules!)\s+{s}\b"
        rf"|\bimpl\b[^{{]*\b{s}\b"
    )
    py = re.compile(rf"^\s*(?:async\s+)?(?:def|class)\s+{s}\b|^{s}\s*(?::[^=]*)?=")
    return {
        ".c": c_like,
        ".h": c_like,
        ".cc": c_like,
        ".cpp": c_like,
        ".hpp": c_like,
        ".js": js,
        ".mjs": js,
        ".ts": js,
        ".tsx": js,
        ".jsx": js,
        ".rs": rust,
        ".py": py,
    }


class CodeTools:
    """Implémentation des outils, indépendante du transport (testable directement)."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _resolve(self, path: str) -> Path:
        target = (self.root / path).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError(f"chemin hors du dépôt : {path}")
        return target

    def _rel(self, p: Path) -> str:
        return p.relative_to(self.root).as_posix()

    def _files(self) -> Iterator[Path]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                p = Path(dirpath) / name
                try:
                    if p.stat().st_size > MAX_FILE_BYTES:
                        continue
                    with p.open("rb") as fh:
                        if b"\0" in fh.read(1024):
                            continue
                except OSError:
                    continue
                yield p

    @staticmethod
    def _lines(p: Path) -> list[str]:
        return p.read_text(encoding="utf-8", errors="replace").splitlines()

    @staticmethod
    def _check_symbol(symbol: str) -> None:
        if not SYMBOL_RE.fullmatch(symbol or ""):
            raise ValueError(f"symbole invalide : {symbol!r} (un identifiant attendu)")

    def read_file(self, path: str, start_line: int = 1, end_line: int = 0) -> str:
        p = self._resolve(path)
        if not p.is_file():
            return f"(fichier introuvable : {path})"
        lines = self._lines(p)
        start = max(1, start_line)
        end = len(lines) if end_line <= 0 else min(len(lines), end_line)
        end = min(end, start + MAX_READ_LINES - 1)
        body = "\n".join(f"{n:>5} | {lines[n - 1]}" for n in range(start, end + 1))
        more = (
            f"\n[... lignes {end + 1} à {len(lines)} non affichées ; utiliser start_line ...]"
            if end < len(lines)
            else ""
        )
        return f"{self._rel(p)} (lignes {start}-{end} sur {len(lines)}) :\n{body}{more}"

    def _grep(self, match: re.Pattern[str] | str) -> list[str]:
        hits: list[str] = []
        for p in self._files():
            for n, line in enumerate(self._lines(p), 1):
                ok = match in line if isinstance(match, str) else match.search(line)
                if ok:
                    hits.append(f"{self._rel(p)}:{n}: {line.strip()[:200]}")
                    if len(hits) >= MAX_HITS:
                        hits.append(f"(limite de {MAX_HITS} résultats atteinte)")
                        return hits
        return hits

    def search_repo(self, query: str) -> str:
        if not query:
            raise ValueError("query vide")
        return "\n".join(self._grep(query)) or "(aucun résultat)"

    def find_references(self, symbol: str) -> str:
        self._check_symbol(symbol)
        pattern = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])")
        return "\n".join(self._grep(pattern)) or "(aucune référence)"

    def find_definition(self, symbol: str) -> str:
        self._check_symbol(symbol)
        patterns = _definition_patterns(symbol)
        out: list[str] = []
        for p in self._files():
            pattern = patterns.get(p.suffix.lower())
            if pattern is None:
                continue
            lines = self._lines(p)
            for n, line in enumerate(lines, 1):
                if pattern.search(line):
                    end = min(len(lines), n + DEF_CONTEXT_LINES - 1)
                    body = "\n".join(f"{k:>5} | {lines[k - 1]}" for k in range(n, end + 1))
                    out.append(f"{self._rel(p)}:{n} :\n{body}")
                    if len(out) >= 5:
                        return "\n\n".join([*out, "(limite de 5 définitions atteinte)"])
        return "\n\n".join(out) or f"(aucune définition trouvée pour {symbol})"

    def list_dir(self, path: str = ".") -> str:
        p = self._resolve(path)
        if not p.is_dir():
            return f"(dossier introuvable : {path})"
        entries = sorted(
            (e.name + "/" if e.is_dir() else e.name) for e in p.iterdir() if e.name not in SKIP_DIRS
        )
        return "\n".join(entries) or "(dossier vide)"


def _guard(fn: Callable[[], str]) -> str:
    """Erreur d'usage (chemin, symbole) → ToolError, dont le message est renvoyé au client."""
    try:
        return fn()
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def build_server(root: Path) -> MCPServer:
    tools = CodeTools(root)
    server = MCPServer(
        name="outils-de-code",
        instructions="Navigation en lecture seule dans un dépôt : lecture, recherche, définitions.",
    )

    @server.tool(
        description="Lit un fichier du dépôt avec numéros de ligne (option : start_line, end_line)."
    )
    def read_file(path: str, start_line: int = 1, end_line: int = 0) -> str:
        return _guard(lambda: tools.read_file(path, start_line, end_line))

    @server.tool(description="Cherche un texte littéral dans le dépôt (fichier:ligne: extrait).")
    def search_repo(query: str) -> str:
        return _guard(lambda: tools.search_repo(query))

    @server.tool(
        description=(
            "Trouve la définition d'une fonction, classe, struct ou constante (C, JS/TS, Rust, "
            "Python) et en montre les premières lignes."
        )
    )
    def find_definition(symbol: str) -> str:
        return _guard(lambda: tools.find_definition(symbol))

    @server.tool(description="Liste les usages d'un identifiant (mot entier) dans le dépôt.")
    def find_references(symbol: str) -> str:
        return _guard(lambda: tools.find_references(symbol))

    @server.tool(description="Liste le contenu d'un dossier du dépôt.")
    def list_dir(path: str = ".") -> str:
        return _guard(lambda: tools.list_dir(path))

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Serveur MCP d'outils de code (stdio)")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="racine du dépôt")
    args = parser.parse_args()
    build_server(args.root).run()


if __name__ == "__main__":  # pragma: no cover
    main()
