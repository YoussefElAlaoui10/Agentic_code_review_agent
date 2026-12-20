"""Outils des reviewers fournis par un serveur MCP (sinon : outils intégrés du reviewer).

Une boîte à outils expose :
- ``names`` : les noms d'outils autorisés (ils entrent dans le schéma de sortie du reviewer) ;
- ``prompt_note()`` : texte ajouté au message du reviewer pour décrire les outils ;
- ``call(call)`` : exécute un appel et renvoie le texte du résultat.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from .models import ToolCall

BUILTIN_TOOLS = ("read_file", "search_repo")
ARG_FIELDS = ("path", "query", "symbol", "start_line", "end_line")


class Toolbox(Protocol):
    names: tuple[str, ...]

    def prompt_note(self) -> str: ...

    async def call(self, call: ToolCall) -> str: ...


class McpToolbox:
    """Outils d'un serveur MCP, découverts par ``list_tools`` et appelés par ``call_tool``."""

    def __init__(self, client: Client, tools: Sequence[Any], server_name: str) -> None:
        self.client = client
        self.tools = {t.name: t for t in tools}
        self.names = tuple(self.tools)
        self.server_name = server_name

    @classmethod
    @asynccontextmanager
    async def connect(
        cls, server: StdioServerParameters | Any, server_name: str = "outils-de-code"
    ) -> AsyncIterator[McpToolbox]:
        async with Client(server) as client:
            listed = await client.list_tools()
            yield cls(client, listed.tools, server_name)

    @classmethod
    def code_tools_server(cls, root: Path) -> StdioServerParameters:
        """Paramètres pour lancer notre serveur ``reviewer.mcp_tools`` sur un dépôt."""
        return StdioServerParameters(
            command=sys.executable, args=["-m", "reviewer.mcp_tools", "--root", str(root)]
        )

    def _params(self, name: str) -> list[str]:
        schema = self.tools[name].input_schema or {}
        return list((schema.get("properties") or {}).keys())

    def prompt_note(self) -> str:
        lines = [
            f"Outils disponibles (serveur MCP « {self.server_name} ») ; ils remplacent la "
            "liste d'outils du prompt système. Appelle-les via `tool_calls` :"
        ]
        for name, tool in self.tools.items():
            example = {"name": name, **{p: f"<{p}>" for p in self._params(name)}}
            lines.append(
                f"- `{json.dumps(example, ensure_ascii=False)}` : {tool.description or ''}"
            )
        lines.append(
            "Avant de signaler qu'une vérification a été retirée ou qu'un appel est faux, "
            "vérifie avec ces outils ce que fait le code autour (définitions, usages)."
        )
        return "\n".join(lines)

    async def call(self, call: ToolCall) -> str:
        if call.name not in self.tools:
            return f"outil inconnu : {call.name}"
        allowed = set(self._params(call.name))
        args = {
            k: v for k in ARG_FIELDS if k in allowed and (v := getattr(call, k, None)) is not None
        }
        try:
            result = await self.client.call_tool(call.name, args)
        except Exception as exc:  # erreur de protocole ou de transport : on la rapporte
            return f"erreur de l'outil {call.name} : {exc}"
        text = "\n".join(getattr(c, "text", "") for c in result.content if getattr(c, "text", None))
        return f"erreur : {text}" if result.is_error else (text or "(résultat vide)")


@asynccontextmanager
async def mcp_code_tools(root: Path) -> AsyncIterator[McpToolbox]:
    async with McpToolbox.connect(McpToolbox.code_tools_server(root)) as box:
        yield box
