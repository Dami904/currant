from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from currant import cli
from currant.detect import SYSTEM_PROMPT as RELATE_PROMPT
from currant.evalset import EvalStore, ItemRow
from currant.extract import SYSTEM_PROMPT as EXTRACT_PROMPT
from currant.harness.run_items import load_predictions, run_item, run_items
from currant.harness.score import Outcome, cluster_bootstrap, overlaps, score_item, summarize
from currant.harness.synth import generate
from currant.serv import ModelReply
from tests.test_cli import patch_network
from tests.test_synth import Built

SENTENCE = re.compile(r"The request limit for the (\w+) widget is (\d+) requests per minute\.")
REPLACES = re.compile(r"This replaces the previous value of \d+ in earlier documentation\.")
LAST_UPDATED = re.compile(r"Last updated: \d{4}-\d{2}-\d{2}")
BOLD_DATE = re.compile(r"\*\*\d{4}-\d{2}-\d{2}\*\*")

World = tuple[Built, EvalStore, list[ItemRow]]


def page(user: str, label: str) -> str:
    opener = f"<<<BEGIN PAGE {label}>>>\n"
    start = user.index(opener) + len(opener)
    return user[start : user.index(f"\n<<<END PAGE {label}>>>")]


def reply(payload: dict[str, Any]) -> ModelReply:
    return ModelReply(json.dumps(payload), "stop", 300, 50, 5, "req")


def widget_name(text: str) -> str:
    found = SENTENCE.search(text)
    return found.group(1) if found else ""


def truth(text_a: str, text_b: str) -> dict[str, Any]:
    """What a perfect classifier says about two widget pages."""
    base: dict[str, Any] = {
        "relation": "contradicts", "basis": "none", "ordering_quote": None,
        "date_quote_a": None, "date_quote_b": None, "explanation": "oracle",
    }  # fmt: skip
    if widget_name(text_a) != widget_name(text_b):
        return {**base, "relation": "unrelated"}
    for text in (text_a, text_b):
        found = REPLACES.search(text)
        if found:
            return {**base, "relation": "supersedes", "basis": "explicit_text",
                    "ordering_quote": found.group(0)}  # fmt: skip
    quote_a = LAST_UPDATED.search(text_a) or BOLD_DATE.search(text_a)
    quote_b = LAST_UPDATED.search(text_b) or BOLD_DATE.search(text_b)
    if quote_a and quote_b:
        return {**base, "relation": "supersedes", "basis": "dated",
                "date_quote_a": quote_a.group(0), "date_quote_b": quote_b.group(0)}  # fmt: skip
    return base


class Oracle:
    """A perfect extractor, plus a pluggable classifier, for the widget pages, offline."""

    model = "oracle"

    def __init__(self, relate: Any = truth) -> None:
        self.relate = relate

    def complete(
        self, system: str, user: str, *, schema: dict[str, Any], schema_name: str,
        guard: bool, shadow_hint: str | None = None, max_completion_tokens: int | None = None,
    ) -> ModelReply:  # fmt: skip
        if system == EXTRACT_PROMPT:
            text = user.split("<<<BEGIN PAGE>>>\n", 1)[1]
            claims = [
                {"quote": m.group(0), "subject": f"{m.group(1)} widget",
                 "attribute": "request limit", "value_text": f"{m.group(2)} requests per minute",
                 "value_type": "count", "value_number": int(m.group(2)),
                 "unit": "requests per minute", "stance": "current", "asserted_at": None}
                for m in SENTENCE.finditer(text)
            ]  # fmt: skip
            return reply({"claims": claims})
        assert system == RELATE_PROMPT
        return reply(self.relate(page(user, "A"), page(user, "B")))


@pytest.fixture
def world(tmp_path: Path) -> World:
    built = Built(tmp_path)
    evals = EvalStore(":memory:")
    generate(built.store, built.run, evals, seed=1, n_supersede=6, n_clean=4)
    return built, evals, evals.items()


def score_all(
    evals: EvalStore, items: list[ItemRow], preds: dict[str, dict[str, Any]]
) -> list[Outcome]:
    evals.freeze("test the scorer")  # reading test labels needs the freeze
    return [score_item(i, evals.label(i.item_id), preds.get(i.item_id)) for i in items]


def no_sleep(_seconds: float) -> None:
    return None


# --- the whole pipeline, end to end, offline -----------------------------------------------


def test_a_perfect_model_scores_perfectly_on_every_scenario(world: World, tmp_path: Path) -> None:
    _built, evals, items = world
    out = tmp_path / "preds.jsonl"
    assert run_items(items, Oracle(), out, sleep=no_sleep) == 10
    summary = summarize(score_all(evals, items, load_predictions(out)))
    metrics = summary["metrics"]
    assert metrics["precision"] == 1.0 and metrics["recall"] == 1.0
    assert metrics["implicit_contested"] == 1.0 and metrics["implicit_false_cut"] == 0.0
    assert metrics["clean_false_cut"] == 0.0 and metrics["clean_false_contested"] == 0.0
    assert summary["by_scenario"]["clean"]["ran"] == 4


def test_the_pipeline_never_reads_a_label(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _built, _evals, items = world

    def forbidden(*_a: object, **_k: object) -> None:
        raise AssertionError("the pipeline touched a label")

    monkeypatch.setattr(EvalStore, "label", forbidden)
    monkeypatch.setattr(EvalStore, "labels", forbidden)
    assert run_items(items, Oracle(), tmp_path / "p.jsonl", sleep=no_sleep) == 10


def test_invented_ordering_evidence_makes_no_cut(world: World, tmp_path: Path) -> None:
    _built, evals, items = world

    def liar(_a: str, _b: str) -> dict[str, Any]:
        quote = "This replaces the previous value of 999 in earlier documentation."
        return {
            "relation": "supersedes", "basis": "explicit_text", "ordering_quote": quote,
            "date_quote_a": None, "date_quote_b": None, "explanation": "trust me",
        }  # fmt: skip

    run_items(items, Oracle(relate=liar), tmp_path / "p.jsonl", sleep=no_sleep)
    metrics = summarize(score_all(evals, items, load_predictions(tmp_path / "p.jsonl")))["metrics"]
    assert metrics["cuts"] == 0 and metrics["precision"] is None
    assert metrics["recall"] == 0.0  # it missed every real supersession...
    assert metrics["clean_false_cut"] == 0.0  # ...but it did no harm


def test_a_reckless_classifier_still_cannot_make_a_cut_without_evidence(
    world: World, tmp_path: Path
) -> None:
    _built, evals, items = world

    def reckless(a: str, b: str) -> dict[str, Any]:
        answer = truth(a, b)
        if answer["relation"] == "contradicts":  # implicit pairs: no ordering evidence exists
            sentence = SENTENCE.search(b)
            answer = {**answer, "relation": "supersedes", "basis": "explicit_text",
                      "ordering_quote": sentence.group(0) if sentence else "x"}  # fmt: skip
        return answer

    run_items(items, Oracle(relate=reckless), tmp_path / "p.jsonl", sleep=no_sleep)
    metrics = summarize(score_all(evals, items, load_predictions(tmp_path / "p.jsonl")))["metrics"]
    # The "evidence" is just the claim's own sentence, which names no replaced value: downgraded.
    assert metrics["implicit_false_cut"] == 0.0 and metrics["precision"] == 1.0


def test_run_items_resumes_and_respects_limit(world: World, tmp_path: Path) -> None:
    _built, _evals, items = world
    out = tmp_path / "p.jsonl"
    assert run_items(items, Oracle(), out, limit=3, sleep=no_sleep) == 3
    assert run_items(items, Oracle(), out, sleep=no_sleep) == 7  # only the rest
    assert len(load_predictions(out)) == 10


def test_a_prediction_records_what_the_pipeline_did(world: World) -> None:
    _built, evals, items = world
    evals.freeze("inspect")
    explicit = next(i for i in items if evals.label(i.item_id)["scenario"] == "supersedes_explicit")
    prediction = run_item(explicit, Oracle(), sleep=no_sleep)
    assert prediction["item_id"] == explicit.item_id
    assert prediction["extraction"]["pages_ok"] == 2 and prediction["detection"]["supersedes"] == 1
    (relation,) = prediction["relations"]
    assert relation["kind"] == "supersedes" and relation["basis"] == "explicit_text"
    assert relation["newer"]["page"] != relation["older"]["page"]


# --- scoring ----------------------------------------------------------------------------------


def item(cluster: str = "c") -> ItemRow:
    return ItemRow("i", "synthetic", cluster, "dev", False, {})


LABEL: dict[str, Any] = {
    "scenario": "supersedes_explicit", "stale_page_id": "a", "update_page_id": "b",
    "stale_span": [100, 140], "current_value_number": 50.0,
}  # fmt: skip


def cut(
    older_page: str = "a",
    span: tuple[int, int] = (100, 140),
    newer_page: str = "b",
    value: float = 50.0,
) -> dict[str, Any]:
    return {
        "kind": "supersedes", "basis": "explicit_text",
        "older": {"page": older_page, "start": span[0], "end": span[1], "value_number": 10.0},
        "newer": {"page": newer_page, "start": 0, "end": 30, "value_number": value},
    }  # fmt: skip


def test_overlap_requires_a_shared_character() -> None:
    assert overlaps((0, 10), (9, 20)) and not overlaps((0, 10), (10, 20))


@pytest.mark.parametrize(
    ("relation", "correct", "on_stale"),
    [
        (cut(), 1, True),
        (cut(span=(120, 130)), 1, True),  # inside the stale span
        (cut(older_page="b", newer_page="a"), 0, False),  # the newer page was cut: wrong direction
        (cut(value=51.0), 0, True),  # right span, wrong current value
        (cut(span=(300, 340)), 0, False),  # a cut somewhere else on the page
    ],
)
def test_a_cut_is_correct_only_if_span_direction_and_value_all_match(
    relation: dict[str, Any], correct: int, on_stale: bool
) -> None:
    outcome = score_item(item(), LABEL, {"relations": [relation]})
    assert (outcome.cuts, outcome.correct_cuts, outcome.cut_on_stale) == (1, correct, on_stale)


def test_every_cut_counts_toward_precision_even_a_spurious_second_one() -> None:
    outcome = score_item(item(), LABEL, {"relations": [cut(), cut(span=(300, 340))]})
    assert (outcome.cuts, outcome.correct_cuts) == (2, 1)


def test_a_cut_on_an_implicit_or_clean_item_is_never_correct() -> None:
    for scenario in ("contested_implicit", "clean"):
        label = {
            **LABEL,
            "scenario": scenario,
            "update_page_id": None,
            "current_value_number": None,
        }
        outcome = score_item(item(), label, {"relations": [cut()]})
        assert (outcome.cuts, outcome.correct_cuts) == (1, 0)


def test_a_contradiction_on_the_stale_span_counts_as_contested() -> None:
    claims = [{"page": "a", "start": 100, "end": 140}, {"page": "b", "start": 0, "end": 30}]
    outcome = score_item(item(), LABEL, {"relations": [{"kind": "contradicts", "claims": claims}]})
    assert outcome.contested_on_stale and outcome.cuts == 0
    elsewhere = [{"page": "a", "start": 500, "end": 540}, {"page": "b", "start": 0, "end": 30}]
    other = score_item(item(), LABEL, {"relations": [{"kind": "contradicts", "claims": elsewhere}]})
    assert not other.contested_on_stale


def test_an_item_with_no_prediction_is_a_miss_not_a_harm() -> None:
    outcome = score_item(item(), LABEL, None)
    assert (outcome.ran, outcome.cuts) == (False, 0)


def outcomes(correct: int, wrong: int, cluster: str) -> list[Outcome]:
    def one(name: str, ok: int) -> Outcome:
        return Outcome(name, cluster, "supersedes_explicit", 1, ok, True, False, True)

    return [one(f"{cluster}r{i}", 1) for i in range(correct)] + [
        one(f"{cluster}w{i}", 0) for i in range(wrong)
    ]


def test_intervals_resample_whole_clusters_so_correlated_items_widen_them() -> None:
    # Ten items in two clusters, one all right and one all wrong. As items it looks like 50%; as
    # two clusters the honest interval is as wide as it can be.
    data = outcomes(5, 0, "good") + outcomes(0, 5, "bad")
    interval = cluster_bootstrap(data, rounds=500, seed=1)["precision"]
    assert interval == (0.0, 1.0)
    assert cluster_bootstrap(data, rounds=500, seed=1) == cluster_bootstrap(
        data, rounds=500, seed=1
    )


def test_many_independent_clusters_give_a_tight_interval() -> None:
    data = [o for i in range(40) for o in outcomes(1, 0, f"c{i}")]
    assert cluster_bootstrap(data, rounds=500, seed=1)["precision"] == (1.0, 1.0)


def test_summarize_reports_counts_per_scenario_and_cluster() -> None:
    summary = summarize(outcomes(2, 1, "x") + outcomes(1, 0, "y"))
    assert summary["items"] == 4 and summary["clusters"] == 2
    assert summary["by_scenario"]["supersedes_explicit"]["correct_cut"] == 3
    assert summary["metrics"]["precision"] == pytest.approx(3 / 4)


# --- the command line, end to end -------------------------------------------------------------


def chat_handler(oracle: Oracle, seen: list[int]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        seen.append(1)
        out = oracle.complete(system, user, schema={}, schema_name="", guard=True)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": out.content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    return handler


def test_generate_run_and_score_through_the_command_line(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    built, _evals, _items = world
    db, evalset = tmp_path / "currant.db", tmp_path / "evalset.db"
    target = sqlite3.connect(db)
    built.store.conn.backup(target)
    target.close()
    base = ["--evalset", str(evalset)]
    assert cli.main(["make-synthetic", "--db", str(db), *base, "--run", str(built.run),
                     "--supersede", "6", "--clean", "4"]) == 0  # fmt: skip
    capsys.readouterr()

    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    seen: list[int] = []
    patch_network(monkeypatch, httpx.MockTransport(chat_handler(Oracle(), seen)))
    out = tmp_path / "dev.jsonl"
    cache = tmp_path / "cache.db"
    run = ["run-items", *base, "--split", "dev", "--out", str(out), "--cache", str(cache),
           "--dotenv", str(tmp_path / "no.env")]  # fmt: skip
    assert cli.main(run) == 0
    first_calls = len(seen)
    assert first_calls > 0 and "model calls:" in capsys.readouterr().out
    raw = out.with_name(out.name + ".raw.jsonl")
    rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    # one line per call: every request sent to the model, plus any answered from the cache
    assert sum(r["source"] == "model" for r in rows) == first_calls
    assert all(r["source"] in ("model", "cache") for r in rows)
    meta = json.loads(out.with_name(out.name + ".meta.json").read_text(encoding="utf-8"))
    assert {"model", "extract_prompt", "relate_prompt", "retries", "min_score", "top_k",
            "max_pairs", "raw_log"} <= set(meta)  # fmt: skip

    assert cli.main(run) == 0  # resumes: nothing left to run, nothing sent
    assert len(seen) == first_calls
    out.unlink()  # a fresh predictions file, but the cache remembers every answer
    assert cli.main(run) == 0
    assert len(seen) == first_calls  # served entirely from the cache
    capsys.readouterr()

    assert cli.main(["score", *base, "--predictions", str(out), "--split", "dev"]) == 0
    printed = capsys.readouterr().out
    assert "precision" in printed and "source pages" in printed


def _dev_evalset(world: World, tmp_path: Path) -> Path:
    _built, evals, _items = world
    evalset = tmp_path / "evalset.db"
    disk = sqlite3.connect(evalset)
    evals.conn.backup(disk)
    disk.close()
    return evalset


def test_an_extraction_graph_needs_a_separate_relation_model(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A graph serves the one prompt it was built from. Used as --model alone it would also be
    # sent relate-v1's prompt, so the run is refused before any call.
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    sent: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    patch_network(monkeypatch, httpx.MockTransport(refuse))
    args = ["run-items", "--evalset", str(_dev_evalset(world, tmp_path)), "--split", "dev",
            "--model", "gr_0123456789abcdef", "--out", str(tmp_path / "p.jsonl"),
            "--cache", str(tmp_path / "c.db"), "--dotenv", str(tmp_path / "no.env")]  # fmt: skip
    assert cli.main(args) == 2
    assert "--relate-model" in capsys.readouterr().err and sent == []


@pytest.mark.parametrize(
    ("flags", "missing"),
    [
        (["--relate-model", "gr_0123456789abcdef"], "--relate-graph-version"),
        (["--model", "gr_0123456789abcdef", "--relate-model", "gpt-6-luna"], "--graph-version"),
    ],
)
def test_a_graph_run_must_name_the_graph_version(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    missing: str,
) -> None:
    # A graph is edited in the console without its id changing, so a run that does not say
    # which version it ran could neither be reproduced nor be kept apart in the cache.
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    sent: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    patch_network(monkeypatch, httpx.MockTransport(refuse))
    args = ["run-items", "--evalset", str(_dev_evalset(world, tmp_path)), "--split", "dev",
            "--out", str(tmp_path / "p.jsonl"), "--cache", str(tmp_path / "c.db"),
            "--dotenv", str(tmp_path / "no.env"), *flags]  # fmt: skip
    assert cli.main(args) == 2
    assert missing in capsys.readouterr().err and sent == []


@pytest.mark.parametrize(
    "flags",
    [
        ["--relate-model", "gr_0123456789abcdef", "--relate-graph-version", "r1"],
        ["--model", "gr_0123456789abcdef", "--graph-version", "e1",
         "--relate-model", "gr_fedcba9876543210", "--relate-graph-version", "r1"],
    ],
)  # fmt: skip
def test_run_items_metadata_never_holds_a_graph_id(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    from currant.cli import _common, evaluation

    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    patch_network(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(500)))
    # Each opened client's cache tag: a graph's must carry the version its flag gave.
    tags: dict[str, str] = {}
    real_open = _common.open_model

    def spying_open(*a: Any, **k: Any) -> Any:
        opened = real_open(*a, **k)
        if opened is not None:
            tags[opened.model] = opened._tag
        return opened

    monkeypatch.setattr(evaluation, "open_model", spying_open)
    out = tmp_path / "p.jsonl"
    args = ["run-items", "--evalset", str(_dev_evalset(world, tmp_path)), "--split", "dev",
            "--out", str(out), "--cache", str(tmp_path / "c.db"), "--limit", "1",
            "--dotenv", str(tmp_path / "no.env"), *flags]  # fmt: skip
    assert cli.main(args) == 0
    relate_graph = flags[flags.index("--relate-model") + 1]
    assert tags[relate_graph].endswith("|version:r1")
    if "--graph-version" in flags:
        assert tags["gr_0123456789abcdef"].endswith("|version:e1")
    raw = out.with_name(out.name + ".raw.jsonl")
    for path in (out, out.with_name(out.name + ".meta.json"), raw):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        assert "0123456789abcdef" not in text and "fedcba9876543210" not in text, path.name
    written = out.with_name(out.name + ".meta.json").read_text(encoding="utf-8")
    meta = json.loads(written)
    assert meta["relate_model"].startswith("graph-sha256:")
    assert meta["relate_graph_version"] == "r1"
    if "--graph-version" in flags:
        assert meta["graph_version"] == "e1"


def test_shards_split_the_items_into_disjoint_parts_that_cover_them_all(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A slow model (a graph at high effort takes minutes per page) is run as N processes on
    # disjoint items. Every item must land in exactly one shard, or a merged run would count an
    # item twice or silently drop it.
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    patch_network(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(500)))
    evalset = _dev_evalset(world, tmp_path)
    seen: list[set[str]] = []
    for k in (1, 2, 3):
        out = tmp_path / f"s{k}.jsonl"
        args = ["run-items", "--evalset", str(evalset), "--split", "dev", "--out", str(out),
                "--cache", str(tmp_path / f"c{k}.db"), "--dotenv", str(tmp_path / "no.env"),
                "--shard", f"{k}/3"]  # fmt: skip
        assert cli.main(args) == 0
        seen.append(set(load_predictions(out)))
        meta = json.loads(out.with_name(out.name + ".meta.json").read_text(encoding="utf-8"))
        assert meta["shard"] == f"{k}/3"
    with EvalStore(evalset) as evals:
        every = {item.item_id for item in evals.items("dev")}
    assert all(seen) and seen[0] | seen[1] | seen[2] == every
    assert not (seen[0] & seen[1] or seen[0] & seen[2] or seen[1] & seen[2])


def test_relate_refuses_a_console_graph_before_opening_anything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `relate` writes the model name into the claim store's run table, which receipts and
    # lineage read and example stores commit; it has no way to name a graph's version either.
    db = tmp_path / "currant.db"
    with pytest.raises(SystemExit) as raised:
        cli.main(
            ["relate", "--db", str(db), "--extract-run", "1", "--model", "gr_0123456789abcdef"]
        )
    assert raised.value.code == 2 and "console graph" in capsys.readouterr().err
    assert not db.exists()


@pytest.mark.parametrize("bad", ["0/3", "4/3", "1/0", "x", "1/2/3"])
def test_a_shard_must_be_k_of_n_with_k_between_1_and_n(
    tmp_path: Path, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["run-items", "--evalset", str(tmp_path / "e.db"), "--shard", bad])
    assert raised.value.code == 2 and "--shard" in capsys.readouterr().err


def test_test_items_cannot_be_run_or_scored_before_the_freeze(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _built, evals, _items = world
    evalset = tmp_path / "evalset.db"
    disk = sqlite3.connect(evalset)
    evals.conn.backup(disk)
    disk.close()
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    patch_network(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(500)))
    args = ["run-items", "--evalset", str(evalset), "--split", "test",
            "--cache", str(tmp_path / "c.db"), "--dotenv", str(tmp_path / "no.env")]  # fmt: skip
    assert cli.main(args) == 2
    assert "before the freeze" in capsys.readouterr().err
    preds = tmp_path / "p.jsonl"
    preds.write_text("", encoding="utf-8")
    assert (
        cli.main(
            ["score", "--evalset", str(evalset), "--predictions", str(preds), "--split", "test"]
        )
        == 2
    )
    assert "sealed" in capsys.readouterr().err


def test_a_stated_reasoning_effort_reaches_every_plain_call_and_no_graph_call(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Graph against plain is only a fair comparison at the same effort. The graph's steps get
    # theirs in the console; every plain call in the run gets the stated one, and it is recorded.
    from currant.cli import _common, evaluation
    from currant.serv import SCREEN_PROMPT

    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    bodies: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["messages"][0]["content"] == SCREEN_PROMPT:
            return httpx.Response(200, json=_ok("ok"))
        return httpx.Response(200, json=_ok('{"claims": []}'))

    patch_network(monkeypatch, httpx.MockTransport(record))
    tags: dict[str, str] = {}
    real_open = _common.open_model

    def spying_open(*a: Any, **k: Any) -> Any:
        opened = real_open(*a, **k)
        if opened is not None:
            tags[opened.model] = opened._tag
        return opened

    monkeypatch.setattr(evaluation, "open_model", spying_open)
    evalset = _dev_evalset(world, tmp_path)
    common = ["run-items", "--evalset", str(evalset), "--split", "dev", "--limit", "1",
              "--dotenv", str(tmp_path / "no.env"), "--reasoning-effort", "medium"]  # fmt: skip

    plain_out = tmp_path / "plain.jsonl"
    plain = [*common, "--out", str(plain_out), "--cache", str(tmp_path / "p.db")]
    assert cli.main(plain) == 0
    assert bodies and all(b.get("reasoning_effort") == "medium" for b in bodies)
    meta = json.loads(plain_out.with_name(plain_out.name + ".meta.json").read_text("utf-8"))
    assert meta["reasoning_effort"] == "medium"

    bodies.clear()
    graph = [*common, "--out", str(tmp_path / "g.jsonl"), "--cache", str(tmp_path / "g.db"),
             "--model", "gr_0123456789abcdef", "--graph-version", "e1",
             "--relate-model", "gpt-6-luna"]  # fmt: skip
    assert cli.main(graph) == 0
    graph_calls = [b for b in bodies if b["model"] == "gr_0123456789abcdef"]
    assert graph_calls and all("reasoning_effort" not in b for b in graph_calls)
    assert tags["gpt-6-luna"].endswith("|effort:medium")
    assert "|effort:" not in tags["gr_0123456789abcdef"]


def _ok(content: str) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def test_an_unsupported_reasoning_effort_is_refused_by_the_parser(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Measured 2026-12-02: gpt-6-luna rejects "minimal" with HTTP 400.
    with pytest.raises(SystemExit) as raised:
        cli.main(
            ["run-items", "--evalset", str(tmp_path / "e.db"), "--reasoning-effort", "minimal"]
        )
    assert raised.value.code == 2 and "--reasoning-effort" in capsys.readouterr().err


def test_no_guard_reaches_every_call_and_is_recorded(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    bodies: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(500)

    patch_network(monkeypatch, httpx.MockTransport(record))
    evalset = _dev_evalset(world, tmp_path)
    base = ["run-items", "--evalset", str(evalset), "--split", "dev", "--limit", "1",
            "--dotenv", str(tmp_path / "no.env")]  # fmt: skip
    off = tmp_path / "off.jsonl"
    assert (
        cli.main([*base, "--out", str(off), "--cache", str(tmp_path / "a.db"), "--no-guard"]) == 0
    )
    assert bodies and all("tools" not in b for b in bodies)
    meta = json.loads(off.with_name(off.name + ".meta.json").read_text("utf-8"))
    assert meta["guard"] == "off"

    # A separate relation model is switched off too: answer for real so relation checks happen.
    answering = chat_handler(Oracle(), [])
    relate_bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        relate_bodies.append(json.loads(request.content))
        reply: httpx.Response = answering(request)
        return reply

    patch_network(monkeypatch, httpx.MockTransport(answer))
    relate_off = tmp_path / "relate-off.jsonl"
    with_relate = [*base, "--out", str(relate_off), "--cache", str(tmp_path / "c.db"),
                   "--limit", "3", "--relate-model", "gpt-6-luna-relate", "--no-guard"]  # fmt: skip
    assert cli.main(with_relate) == 0
    assert any(b["model"] == "gpt-6-luna-relate" for b in relate_bodies)
    assert all("tools" not in b for b in relate_bodies)
    patch_network(monkeypatch, httpx.MockTransport(record))

    bodies.clear()
    on = tmp_path / "on.jsonl"
    assert cli.main([*base, "--out", str(on), "--cache", str(tmp_path / "b.db")]) == 0
    assert bodies and all(b.get("tools") for b in bodies)
    meta = json.loads(on.with_name(on.name + ".meta.json").read_text("utf-8"))
    # Guard-on is the default and adds no key, so outputs started before the flag still resume.
    assert "guard" not in meta


def test_no_guard_exists_only_on_evaluation_commands(tmp_path: Path) -> None:
    # The guard stays on for anything that builds a store or answers a user.
    with pytest.raises(SystemExit) as raised:
        cli.main(["relate", "--db", str(tmp_path / "x.db"), "--extract-run", "1", "--no-guard"])
    assert raised.value.code == 2


def test_only_the_two_evaluation_commands_define_no_guard() -> None:
    import argparse

    from currant.cli.parser import build_parser

    parser = build_parser()
    with_flag: set[str] = set()

    def walk(p: argparse.ArgumentParser, name: str) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub_name, sub in action.choices.items():
                    walk(sub, f"{name} {sub_name}".strip())
            elif action.dest == "no_guard":
                with_flag.add(name)

    walk(parser, "")
    assert with_flag == {"run-items", "run-arms"}


def test_reasoning_effort_is_refused_when_every_model_is_a_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The effort would reach no step, yet the run's record would say it was used.
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    patch_network(monkeypatch, httpx.MockTransport(record))
    args = ["run-items", "--evalset", str(tmp_path / "e.db"), "--dotenv", str(tmp_path / "no.env"),
            "--model", "gr_0123456789abcdef", "--graph-version", "e1",
            "--relate-model", "gr_fedcba9876543210", "--relate-graph-version", "r1",
            "--reasoning-effort", "medium"]  # fmt: skip
    code = cli.main(args)
    assert code == 2 and sent == []
    err = capsys.readouterr().err
    assert "--reasoning-effort" in err and "0123456789abcdef" not in err
