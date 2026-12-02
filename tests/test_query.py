from pathlib import Path

import query
import source_rag as R


def test_query_cli_empty_index_lists_and_searches(tmp_path, capsys):
    vault = tmp_path / "vault"
    vault.mkdir()
    db = tmp_path / "idx.sqlite"
    R.build(vault, db, "fake", {".md"}, tmp_path / "models", log=lambda *args: None)

    query.main(["--db", str(db), "--list"])
    assert capsys.readouterr().out == ""

    query.main(["--db", str(db), "anything"])
    assert capsys.readouterr().out == "no matches\n"
