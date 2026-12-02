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


def test_user_facing_examples_do_not_reference_removed_sample_notes():
    root = Path(__file__).resolve().parents[1]

    for rel in ["README.md", "query.py"]:
        text = (root / rel).read_text()
        assert "ERR_CONN_4021" not in text
        assert "entry shape" not in text
