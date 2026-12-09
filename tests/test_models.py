import pytest
from pydantic import ValidationError

from reviewer.models import Finding


def make(**overrides: object) -> Finding:
    data: dict[str, object] = {
        "file": "a.py",
        "line_start": 10,
        "line_end": 12,
        "severity": "high",
        "category": "bug",
        "title": "Division par zéro",
        "justification": "`x / n` sans vérifier n",
        "suggestion": None,
        "confidence": 0.8,
    }
    data.update(overrides)
    return Finding.model_validate(data)


def test_finding_valide() -> None:
    f = make()
    assert f.severity == "high" and f.line_end == 12


@pytest.mark.parametrize("confidence", [-0.1, 1.5])
def test_confiance_hors_bornes(confidence: float) -> None:
    with pytest.raises(ValidationError):
        make(confidence=confidence)


def test_categorie_inconnue_refusee() -> None:
    with pytest.raises(ValidationError):
        make(category="security")


def test_lignes_inversees_et_fin_manquante() -> None:
    assert (
        make(line_start=20, line_end=5).line_start,
        make(line_start=20, line_end=5).line_end,
    ) == (5, 20)
    assert make(line_start=7, line_end=None).line_end == 7
    assert make(line_start=None, line_end=None).line_start is None


def test_titre_sur_une_ligne() -> None:
    assert make(title="  deux\nlignes ").title == "deux lignes"
