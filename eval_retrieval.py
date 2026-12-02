#!/usr/bin/env python3
"""Measure search quality against a fixed question set (eval/questions.json).

    .venv/bin/python eval_retrieval.py                 # compare configs on the current index
    .venv/bin/python eval_retrieval.py --rerankers Xenova/ms-marco-MiniLM-L-6-v2,jinaai/jina-reranker-v1-tiny-en

A question counts as a hit when a returned chunk comes from the expected note AND its
heading trail ends with the expected heading (or matches an "also_acceptable" section).
  hit@1  right section ranked first        hit@3  right section in the top 3 (default k)
  MRR    1/rank of the first right section, averaged (1.0 = always first)
Re-run it after big note changes, or before switching models.
"""
import argparse
import json
import os
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
import source_rag as R  # noqa: E402


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", default=str(R.HERE / "eval" / "questions.json"))
    ap.add_argument("--rerankers", default=R.DEFAULT_RERANKER)
    ap.add_argument("--verbose", "-v", action="store_true", help="print every miss")
    return ap


REQUIRED_FIELDS = ("query", "kind", "expected_path", "expected_heading")


def _question_error(i: int, q) -> str | None:
    """Why question number `i` is invalid, or None when it is fine (or switched off)."""
    if not isinstance(q, dict):
        return f"question {i} must be a JSON object"
    if "ok" in q and not isinstance(q["ok"], bool):
        return f"question {i} field 'ok' must be a boolean"
    if not q.get("ok", True):
        return None
    for field in REQUIRED_FIELDS:
        if not isinstance(q.get(field), str) or not q[field].strip():
            return f"question {i} field {field!r} must be a non-empty string"
    alts = q.get("also_acceptable", [])
    if not isinstance(alts, list) or not all(isinstance(alt, str) for alt in alts):
        return f"question {i} field 'also_acceptable' must be a list of strings"
    return None


def load_questions(path: Path) -> tuple[list[dict], str | None, int]:
    if not path.exists() or path.stat().st_size == 0:
        return [], f"no evaluation questions: {path}", 0

    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        return [], f"could not parse questions JSON: {exc}", 1

    if not isinstance(raw, list):
        return [], "questions file must contain a JSON list", 1

    questions = []
    for i, q in enumerate(raw, 1):
        error = _question_error(i, q)
        if error:
            return [], error, 1
        if q.get("ok", True):
            questions.append(q)
    if not questions:
        return [], f"no evaluation questions: {path}", 0
    return questions, None, 0


def norm(s: str) -> str:
    return " ".join(s.lower().replace("*", "").replace("`", "").split())


def is_hit(q, h) -> bool:
    last = norm(h["heading"].split(" > ")[-1]) if h["heading"] else ""
    targets = [(q["expected_path"], q["expected_heading"])]
    for alt in q.get("also_acceptable", []):
        if "::" in alt:
            p, hd = alt.split("::", 1)
            targets.append((p.strip(), hd.strip().lstrip("#").strip()))
    return any(h["path"] == p and (last == norm(hd) or norm(hd) in norm(h["heading"])) for p, hd in targets)


def _print_misses(misses) -> None:
    for q, res in misses:
        print(f"    MISS [{q['kind']}] {q['query']!r}\n         want {q['expected_path']} › {q['expected_heading']}")
        for h in res:
            print(f"         got  {h['path']} › {h['heading'].split(' > ')[-1] if h['heading'] else '(top)'}")


def run(idx: R.Index, qs: list[dict], *, verbose: bool, name: str, **kw):
    hits1 = hits3 = 0
    mrr = 0.0
    chars = 0
    t0 = time.time()
    by_kind: dict[str, list[int]] = {}
    misses = []
    for q in qs:
        res = idx.search(q["query"], k=10, **kw)
        rank = next((i + 1 for i, h in enumerate(res) if is_hit(q, h)), None)
        in_top3 = bool(rank and rank <= 3)
        hits1 += rank == 1
        hits3 += in_top3
        mrr += 1 / rank if rank else 0
        chars += sum(len(h["text"]) for h in res[:3])
        by_kind.setdefault(q["kind"], []).append(in_top3)
        if not in_top3:
            misses.append((q, res[:3]))
    n = len(qs)
    kinds = "  ".join(f"{k}:{sum(v)}/{len(v)}" for k, v in sorted(by_kind.items()))
    print(f"{name:42s} hit@1 {hits1 / n:5.0%}  hit@3 {hits3 / n:5.0%}  MRR {mrr / n:.2f}  "
          f"{(time.time() - t0) / n * 1000:5.0f} ms/q  ~{chars / n / 4:4.0f} tok@3   [{kinds}]")
    if verbose:
        _print_misses(misses)


def main(argv=None):
    a = make_parser().parse_args(argv)
    questions_path = Path(a.questions)
    qs, message, code = load_questions(questions_path)
    if message:
        print(message)
    if code != 0 or not qs:
        return code

    idx = R.Index()
    print(f"{len(qs)} questions · index: {idx.meta['chunks']} chunks · embed model {idx.meta['model']}\n")
    run(idx, qs, verbose=a.verbose, name="keyword only (BM25)", mode="keyword", rerank=False)
    run(idx, qs, verbose=a.verbose, name="vector only", mode="vector", rerank=False)
    run(idx, qs, verbose=a.verbose, name="hybrid (RRF), no rerank", mode="hybrid", rerank=False)
    for rr in a.rerankers.split(","):
        idx.reranker = R.Reranker(rr, offline=True)
        run(idx, qs, verbose=a.verbose, name=f"hybrid + rerank {rr.split('/')[-1]}", mode="hybrid", rerank=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
