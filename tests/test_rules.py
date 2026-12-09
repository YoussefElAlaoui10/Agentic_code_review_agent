"""Tests du relecteur à règles (sans LLM) et du faux LLM simulé."""

import json

import httpx
import pytest
import respx

from reviewer.fetch import API_ROOT, GitHubClient
from reviewer.models import Chunk, RelatedFile, ReviewReport
from reviewer.orchestrator import make_backend, run_review
from reviewer.report import engine_notice, render_markdown
from reviewer.reviewer import Reviewer, build_user_prompt
from reviewer.rules import RULES_MODEL, RuleReviewer, added_lines, apply_line_rules
from reviewer.simulated import SIMULATED_MODEL, SIMULATED_PREFIX, SimulatedLLM


def patch_of(lines: list[str], start: int = 1) -> str:
    body = "\n".join(f"+{line}" for line in lines)
    return f"@@ -0,0 +{start},{len(lines)} @@\n{body}"


def titles(path: str, lines: list[str]) -> list[str]:
    return [f.title for f in apply_line_rules(path, list(enumerate(lines, start=1)))]


# --------------------------------------------------------------- règles


def test_lignes_ajoutees_numerotees() -> None:
    patch = "@@ -1,3 +1,4 @@\n a = 1\n-b = 2\n+b = 3\n+c = 4\n d = 5"
    assert added_lines(patch) == [(2, "b = 3"), (3, "c = 4")]


def test_regles_python() -> None:
    found = titles(
        "pkg/mod.py",
        [
            "breakpoint()",
            "try:",
            "    x = 1",
            "except:",
            "    pass",
            "y = eval(user_input)",
            "df.eval('a + b')",  # méthode .eval : pas signalée
            "subprocess.run(cmd, shell=True)",
            "API_KEY = 'sk-1234567890abcdef'",
            "if x == None:",
            "print(x)",
            "# eval(x) dans un commentaire",
            "# TODO: gérer le cas vide",
        ],
    )
    assert "Point d'arrêt de débogage oublié" in found
    assert "`except:` nu attrape toutes les exceptions" in found
    assert "Exception avalée silencieusement" in found
    assert found.count("Exécution dynamique de code (`eval`/`exec`)") == 1
    assert "`shell=True` : risque d'injection de commande" in found
    assert "Secret écrit en clair dans le code" in found
    assert "Comparaison à `None` avec `==`/`!=`" in found
    assert "`print` probablement laissé pour le débogage" in found
    assert "Marqueur TODO/FIXME ajouté" in found


def test_regles_selon_le_langage_et_les_tests() -> None:
    assert titles("tests/test_mod.py", ["print(x)"]) == []  # print toléré dans les tests
    assert "Instruction `debugger` oubliée" in titles("src/app.js", ["  debugger;"])
    assert "`console.log` probablement laissé pour le débogage" in titles(
        "src/a.ts", ["console.log(x)"]
    )
    assert "Fonction C sans contrôle de taille" in titles("cJSON.c", ["strcpy(buf, src);"])
    assert titles("README.md", ["breakpoint()"]) == []


async def test_ruff_sur_les_lignes_ajoutees_seulement() -> None:
    full = "import os\nimport sys\n\n\ndef f(x=[]):\n    return undefined_name + x\n"
    # Seules les lignes 2, 5 et 6 sont ajoutées par la PR ; `import os` (ligne 1) préexiste.
    patch = (
        "@@ -1,1 +1,6 @@\n import os\n+import sys\n+\n+\n+def f(x=[]):\n"
        "+    return undefined_name + x"
    )
    chunk = Chunk(file="pkg/mod.py", index=0, total=1, patch=patch)
    related = [
        RelatedFile(path="pkg/mod.py", content=full, role="fichier complet à la tête de la PR")
    ]
    result = await RuleReviewer().review(chunk, related=related)
    by_code = {f.title.split(" ")[1]: f for f in result.findings if f.title.startswith("ruff")}
    assert set(by_code) == {"F401", "B006", "F821"}
    assert by_code["F401"].line_start == 2  # `import sys`, pas `import os`
    assert by_code["F821"].severity == "high" and by_code["F821"].category == "bug"
    assert by_code["F401"].category == "style"
    assert result.error is None and result.model == RULES_MODEL


async def test_fichier_ajoute_reconstruit_pour_ruff() -> None:
    chunk = Chunk(
        file="pkg/new.py", index=0, total=1, patch=patch_of(["def g():", "    return nope"])
    )
    result = await RuleReviewer().review(chunk, file_status="added")
    assert any("F821" in f.title and f.line_start == 2 for f in result.findings)


async def test_sans_fichier_complet_ruff_ignore() -> None:
    chunk = Chunk(file="pkg/big.py", index=0, total=1, patch=patch_of(["x = 1"], start=50))
    result = await RuleReviewer().review(chunk)
    assert any("ruff non lancé" in w for w in result.warnings)


async def test_tests_manquants() -> None:
    chunk = Chunk(
        file="pkg/mod.c", index=0, total=1, patch=patch_of(["if (n == 0) {", "  return 0;"])
    )
    reviewer = RuleReviewer()
    absent = await reviewer.review(chunk, notes=["La PR ne modifie aucun fichier de test."])
    present = await reviewer.review(
        chunk, notes=["La PR modifie des tests liés à ce fichier : t.c."]
    )
    assert [f.category for f in absent.findings] == ["test"]
    assert absent.findings[0].line_start is None
    assert present.findings == []


# --------------------------------------------------------------- faux LLM simulé


CHUNK = Chunk(
    file="pkg/core.py",
    index=0,
    total=1,
    patch="@@ -1,1 +1,3 @@\n def f(a, b):\n+    c = a / b\n+    return c",
)


async def test_simule_deterministe_et_marque() -> None:
    llm = SimulatedLLM(latency=0, finding_rate=1.0)
    user = build_user_prompt(CHUNK)
    first = await llm.complete("sys", user)
    second = await llm.complete("sys", user)
    assert first.text == second.text and first.model == SIMULATED_MODEL
    finding = json.loads(first.text)["findings"][0]
    assert finding["title"].startswith(SIMULATED_PREFIX)
    assert finding["file"] == "pkg/core.py" and finding["line_start"] in (2, 3)


async def test_simule_passe_par_le_vrai_reviewer() -> None:
    result = await Reviewer(SimulatedLLM(latency=0, finding_rate=1.0)).review(CHUNK)
    assert result.error is None and len(result.findings) == 1


async def test_juge_simule_rend_un_verdict_par_id() -> None:
    user = 'Constats proposés (3) :\n[{"id": 0}, {"id": 1}, {"id": 2}]'
    out = await SimulatedLLM(latency=0).complete("Tu es le juge final", user)
    assert [v["id"] for v in json.loads(out.text)["verdicts"]] == [0, 1, 2]


def test_avertissements_sur_la_carte() -> None:
    simulated = ReviewReport(pr_url="u", model=SIMULATED_MODEL)
    assert "SIMULÉS" in (engine_notice(simulated) or "")
    assert "RÉSULTATS SIMULÉS" in render_markdown(simulated)
    assert "sans LLM" in (engine_notice(ReviewReport(pr_url="u", model=RULES_MODEL)) or "")
    assert engine_notice(ReviewReport(pr_url="u", model="gemini-2.5-flash")) is None


# --------------------------------------------------------------- choix du moteur


def test_moteur_par_defaut_sans_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    llm, reviewer = make_backend()
    assert llm is None and isinstance(reviewer, RuleReviewer)
    llm, reviewer = make_backend("fake", fake_latency=0)
    assert isinstance(llm, SimulatedLLM) and isinstance(reviewer, Reviewer)


@respx.mock
async def test_chaine_complete_sans_llm() -> None:
    respx.get(f"{API_ROOT}/repos/o/r/pulls/3").mock(
        return_value=httpx.Response(
            200, json={"title": "T", "body": "", "head": {"sha": "h"}, "base": {"sha": "b"}}
        )
    )
    respx.get(f"{API_ROOT}/repos/o/r/pulls/3/files").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "pkg/new.py",
                    "status": "added",
                    "additions": 3,
                    "deletions": 0,
                    "patch": patch_of(["def f(x):", "    breakpoint()", "    return x"]),
                }
            ],
        )
    )
    respx.get(url__startswith=f"{API_ROOT}/repos/o/r/contents/").mock(
        return_value=httpx.Response(404)
    )
    async with httpx.AsyncClient(base_url=API_ROOT) as http:
        report, _ = await run_review(
            "https://github.com/o/r/pull/3",
            None,
            reviewer=RuleReviewer(),
            github=GitHubClient(token="t", http=http),
        )
    assert report.model == RULES_MODEL
    assert next(f.title for f in report.findings) == "Point d'arrêt de débogage oublié"
    assert any(f.category == "test" for f in report.findings)  # aucun test dans la PR
    assert report.stats.input_tokens == 0  # aucun appel LLM


def test_refactorisation_ne_declenche_pas_tests_manquants() -> None:
    from reviewer.rules import logic_grows

    # Seul un commentaire change (cas réel dask/backends.py).
    assert not logic_grows(
        "a.py", [(1, "except Exception as e:  # noqa: BLE001")], ["except Exception as e:"]
    )
    # Trois `if` imbriqués fusionnés en un seul (cas réel dask/array/fft.py).
    assert not logic_grows(
        "a.py",
        [(1, "if ("), (2, "    scipy is not None"), (3, "):")],
        [
            "if scipy is not None:",
            "    if fft_func.__module__.startswith('x'):",
            "        if not ok:",
        ],
    )
    # Nouvelle fonction : oui.
    assert logic_grows("a.py", [(1, "def nouvelle(x):"), (2, "    return x")], [])
    # Nouvelle branche ajoutée : oui.
    assert logic_grows("a.py", [(1, "if x is None:"), (2, "    return 0")], [])


def test_exec_toleree_dans_les_tests() -> None:
    assert titles("dask/tests/test_utils.py", ["exec(compile(src, 'f', 'exec'))"]) == []
