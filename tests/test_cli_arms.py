from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from currant import cli
from currant.evalset import EvalStore, ItemRow
from currant.harness.synth import generate
from currant.serv import SCREEN_PROMPT
from tests.test_arms import ArmsModel
from tests.test_cli import patch_network
from tests.test_harness import chat_handler
from tests.test_serv import ok_body
from tests.test_synth import Built


@pytest.fixture
def evalset(tmp_path: Path) -> Path:
    evals = EvalStore(":memory:")
    built = Built(tmp_path / "built")
    generate(built.store, built.run, evals, seed=1, n_supersede=6, n_clean=4)
    disk = sqlite3.connect(tmp_path / "evalset.db")
    evals.conn.backup(disk)
    disk.close()
    return tmp_path / "evalset.db"


def dev_items(db: Path) -> list[ItemRow]:
    with EvalStore(db) as evals:
        return evals.items("dev")


def arms_args(db: Path, tmp_path: Path, out: Path, *extra: str) -> list[str]:
    return [
        "run-arms", "--evalset", str(db), "--split", "dev", "--out", str(out),
        "--cache", str(tmp_path / "cache.db"), "--dotenv", str(tmp_path / "no.env"), *extra,
    ]  # fmt: skip


def test_run_then_score_arms_through_the_command_line(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    seen: list[int] = []
    patch_network(monkeypatch, httpx.MockTransport(chat_handler(ArmsModel(), seen)))
    out = tmp_path / "arms.jsonl"
    args = arms_args(evalset, tmp_path, out, "--ks", "2", "--arms", "baseline,redact")
    assert cli.main(args) == 0
    shown = capsys.readouterr().out
    assert "model calls:" in shown and "raw outputs:" in shown
    meta = json.loads(out.with_name(out.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["arms"] == ["baseline", "redact"] and meta["ks"] == [2]
    assert {"model", "answer_prompt", "extract_prompt", "relate_prompt", "retrieval"} <= set(meta)
    assert out.with_name(out.name + ".raw.jsonl").exists()
    first_calls = len(seen)
    assert cli.main(args) == 0  # everything finished: nothing left to run, nothing sent
    assert len(seen) == first_calls

    assert cli.main(["score-arms", "--evalset", str(evalset), "--predictions", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "baseline" in printed and "redact" in printed and "unpredicted" in printed


def test_a_separate_answer_model_answers_and_only_answers(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    inner = chat_handler(ArmsModel(), [])
    models: dict[str, set[str]] = {"answer": set(), "pipeline": set()}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        role = (
            "answer" if "You answer one question" in body["messages"][0]["content"] else "pipeline"
        )
        models[role].add(body["model"])
        response: httpx.Response = inner(request)
        return response

    patch_network(monkeypatch, httpx.MockTransport(handler))
    out = tmp_path / "arms.jsonl"
    feature = "gpt-6-luna-serv-multipath"
    args = arms_args(
        evalset, tmp_path, out, "--ks", "2", "--arms", "baseline", "--answer-model", feature
    )
    assert cli.main(args) == 0
    assert models == {"answer": {feature}, "pipeline": {"gpt-6-luna"}}
    meta = json.loads(out.with_name(out.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["answer_model"] == feature and meta["model"] == "gpt-6-luna"


@pytest.mark.parametrize("flag", ["--model"])
def test_a_console_graph_is_refused_for_anything_but_relation_detection(
    evalset: Path, tmp_path: Path, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # A graph holds the one prompt it was built from (relate-v1); answers and extraction use
    # other prompts, and the graph would answer them in relate's shape without an error.
    args = arms_args(evalset, tmp_path, tmp_path / "a.jsonl", flag, "gr_0123456789abcdef")
    with pytest.raises(SystemExit) as raised:
        cli.main(args)
    err = capsys.readouterr().err
    assert raised.value.code == 2 and "console graph" in err
    assert "0123456789abcdef" not in err


def test_run_arms_refuses_unfrozen_test_items(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    patch_network(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(500)))
    args = arms_args(evalset, tmp_path, tmp_path / "a.jsonl")
    args[args.index("dev")] = "test"
    assert cli.main(args) == 2 and "before the freeze" in capsys.readouterr().err


def test_score_arms_refuses_unfrozen_test_labels(
    evalset: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    preds = tmp_path / "p.jsonl"
    preds.write_text("", encoding="utf-8")
    code = cli.main(
        ["score-arms", "--evalset", str(evalset), "--predictions", str(preds), "--split", "test"]
    )
    assert code == 2 and "sealed" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [["--arms", "baseline,shred"], ["--ks", "0"], ["--repeats", "0"]])
def test_bad_options_are_usage_errors(evalset: Path, tmp_path: Path, bad: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(arms_args(evalset, tmp_path, tmp_path / "a.jsonl", *bad))
    assert raised.value.code == 2


def test_run_arms_reports_an_unwritable_output_location(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file", encoding="utf-8")
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    patch_network(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(500)))
    args = arms_args(evalset, tmp_path, blocker / "a.jsonl")
    assert cli.main(args) == 2 and "error" in capsys.readouterr().err


def test_an_answer_graph_must_name_its_version_before_anything_is_sent(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The routing graph answers (built from the answer prompt). Like any graph it is edited in
    # the console without its id changing, so a run must say which version it calls.
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    sent: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    patch_network(monkeypatch, httpx.MockTransport(refuse))
    args = arms_args(
        evalset, tmp_path, tmp_path / "a.jsonl", "--answer-model", "gr_0123456789abcdef"
    )
    assert cli.main(args) == 2
    err = capsys.readouterr().err
    assert "--answer-graph-version" in err and "0123456789abcdef" not in err and sent == []


def test_an_answer_graph_run_records_a_label_and_its_version_never_the_id(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from currant.cli import _common, evaluation

    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    pipeline = chat_handler(ArmsModel(), [])
    graph_inputs: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["model"] == "gr_0123456789abcdef":
            graph_inputs.append(body["messages"][0]["content"])
            unknown: dict[str, Any] = {"verdict": "unknown", "value": None, "unit": None}
            unknown |= {"evidence": None, "contested_values": []}
            return httpx.Response(200, json=ok_body(json.dumps(unknown)))
        if body["messages"][0]["content"] == SCREEN_PROMPT:
            return httpx.Response(200, json=ok_body("ok"))
        answered: httpx.Response = pipeline(request)
        return answered

    patch_network(monkeypatch, httpx.MockTransport(handler))
    tags: dict[str, str] = {}
    real_open = _common.open_model

    def spying_open(*a: Any, **k: Any) -> Any:
        opened = real_open(*a, **k)
        if opened is not None:
            tags[opened.model] = opened._tag
        return opened

    monkeypatch.setattr(evaluation, "open_model", spying_open)
    out = tmp_path / "a.jsonl"
    graph = ["--answer-model", "gr_0123456789abcdef", "--answer-graph-version", "a1"]
    args = arms_args(
        evalset, tmp_path, out, "--ks", "2", "--arms", "baseline", "--limit", "1", *graph
    )
    assert cli.main(args) == 0
    assert tags["gr_0123456789abcdef"].endswith("|version:a1")
    for path in (
        out,
        out.with_name(out.name + ".meta.json"),
        out.with_name(out.name + ".raw.jsonl"),
    ):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        assert "0123456789abcdef" not in text, path.name
    meta = json.loads(out.with_name(out.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["answer_model"].startswith("graph-sha256:")
    assert meta["answer_graph_version"] == "a1"
    assert graph_inputs and all(text.startswith("Question:") for text in graph_inputs)


def test_run_arms_no_guard_reaches_the_pipeline_and_the_answerer_and_is_recorded(
    evalset: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERV_API_KEY", "placeholder-key-for-tests")
    pipeline = chat_handler(ArmsModel(), [])
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["model"] == "gr_0123456789abcdef":
            unknown: dict[str, Any] = {"verdict": "unknown", "value": None, "unit": None}
            unknown |= {"evidence": None, "contested_values": []}
            return httpx.Response(200, json=ok_body(json.dumps(unknown)))
        if body["messages"][0]["content"] == SCREEN_PROMPT:
            return httpx.Response(200, json=ok_body("ok"))
        answered: httpx.Response = pipeline(request)
        return answered

    patch_network(monkeypatch, httpx.MockTransport(handler))
    common = ("--ks", "2", "--arms", "baseline", "--limit", "1")

    def meta_of(out: Path) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(
            out.with_name(out.name + ".meta.json").read_text(encoding="utf-8")
        )
        return loaded

    plain = tmp_path / "plain.jsonl"
    answer = ("--answer-model", "gpt-6-luna-answer")
    args = arms_args(evalset, tmp_path, plain, *common, *answer, "--no-guard")
    assert cli.main(args) == 0
    assert any(b["model"] == "gpt-6-luna-answer" for b in bodies)
    assert bodies and all("tools" not in b for b in bodies)
    assert meta_of(plain)["guard"] == "off"

    bodies.clear()
    graph_out = tmp_path / "graph.jsonl"
    graph = ("--answer-model", "gr_0123456789abcdef", "--answer-graph-version", "a1")
    assert cli.main(arms_args(evalset, tmp_path, graph_out, *common, *graph, "--no-guard")) == 0
    assert any(b["model"] == "gr_0123456789abcdef" for b in bodies)
    assert all("tools" not in b for b in bodies)
    assert all(b["messages"][0]["content"] != SCREEN_PROMPT for b in bodies)  # nothing screened

    bodies.clear()
    on = tmp_path / "on.jsonl"
    assert cli.main(arms_args(evalset, tmp_path, on, *common, *answer)) == 0
    assert bodies and all(b.get("tools") for b in bodies)
    assert "guard" not in meta_of(on)  # the default adds no key, so older outputs still resume
