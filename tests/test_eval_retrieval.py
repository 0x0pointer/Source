import importlib
import json
import sys


def import_eval_retrieval(monkeypatch):
    sys.modules.pop("eval_retrieval", None)
    monkeypatch.setattr(sys, "argv", ["eval_retrieval.py"])
    return importlib.import_module("eval_retrieval")


def test_eval_missing_empty_and_disabled_questions_exit_zero_before_index(tmp_path, monkeypatch, capsys):
    module = import_eval_retrieval(monkeypatch)

    def forbidden_index(*args, **kwargs):
        raise AssertionError("Index should not load when there are no evaluation questions")

    monkeypatch.setattr(module.R, "Index", forbidden_index)

    zero_byte = tmp_path / "zero.json"
    zero_byte.write_text("")
    empty = tmp_path / "empty.json"
    empty.write_text("[]")
    disabled = tmp_path / "disabled.json"
    disabled.write_text(json.dumps([
        {
            "query": "ignored",
            "kind": "scenario",
            "expected_path": "guide.md",
            "expected_heading": "Guide",
            "ok": False,
        }
    ]))

    for path in (tmp_path / "missing.json", zero_byte, empty, disabled):
        assert module.main(["--questions", str(path)]) == 0
        captured = capsys.readouterr()
        assert "no evaluation questions" in (captured.out + captured.err).lower()


def test_eval_malformed_questions_exit_nonzero_before_index(tmp_path, monkeypatch, capsys):
    module = import_eval_retrieval(monkeypatch)

    def forbidden_index(*args, **kwargs):
        raise AssertionError("Index should not load for malformed evaluation questions")

    monkeypatch.setattr(module.R, "Index", forbidden_index)

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not-json")
    not_list = tmp_path / "object.json"
    not_list.write_text(json.dumps({"questions": []}))

    assert module.main(["--questions", str(malformed)]) == 1
    captured = capsys.readouterr()
    assert "could not parse" in (captured.out + captured.err).lower()

    assert module.main(["--questions", str(not_list)]) == 1
    captured = capsys.readouterr()
    assert "json list" in (captured.out + captured.err).lower()


def test_eval_invalid_question_entries_exit_nonzero_before_index(tmp_path, monkeypatch, capsys):
    module = import_eval_retrieval(monkeypatch)

    def forbidden_index(*args, **kwargs):
        raise AssertionError("Index should not load for invalid evaluation questions")

    monkeypatch.setattr(module.R, "Index", forbidden_index)

    non_object = tmp_path / "non-object.json"
    non_object.write_text(json.dumps([1]))
    missing_field = tmp_path / "missing-field.json"
    missing_field.write_text(json.dumps([{
        "query": "question",
        "kind": "scenario",
        "expected_path": "guide.md",
    }]))

    assert module.main(["--questions", str(non_object)]) == 1
    captured = capsys.readouterr()
    assert "question 1" in (captured.out + captured.err).lower()
    assert "json object" in (captured.out + captured.err).lower()

    assert module.main(["--questions", str(missing_field)]) == 1
    captured = capsys.readouterr()
    assert "question 1" in (captured.out + captured.err).lower()
    assert "expected_heading" in (captured.out + captured.err)
