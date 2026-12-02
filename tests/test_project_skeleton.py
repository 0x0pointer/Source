from pathlib import Path


def test_default_vault_and_eval_ship_empty():
    root = Path(__file__).resolve().parents[1]

    assert (root / "source" / ".gitkeep").exists()
    assert (root / "eval" / "questions.json").read_text() == "[]\n"

    assert list((root / "source").rglob("*.md")) == []
    assert list((root / "source").rglob("*.txt")) == []

    for rel in [
        "source/README.md",
        "source/METHODOLOGY.md",
        "source/QUICKSTART.md",
        "source/journal/example-entry.md",
        "source/refs/example-reference.md",
        "source/refs/templates.md",
        "examples/make_sample_pdf.py",
    ]:
        assert not (root / rel).exists()
