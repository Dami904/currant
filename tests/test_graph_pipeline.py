"""Console graphs on the main path: `extract`, `relate` and `ask`.

A graph id is a callable address on the account, so nothing that is written down may hold it: runs,
receipts, results, raw logs and messages name a graph by its one-way label and the version the run
states. The replies still go through the same checks as a plain model's."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from currant import cli
from currant.serv import SCREEN_PROMPT, public_model_id
from currant.store import ClaimStore
from tests.test_cli import no_client as no_client
from tests.test_cli import patch_network
from tests.test_cli_ground import to_disk
from tests.test_extract import extract_argv, good
from tests.test_ground import S50, U1, U2, simple
from tests.test_serv import ok_body
from tests.test_store import OLD_QUOTE, World

GRAPH = "gr_0123456789abcdef"
SECRET_PART = "0123456789abcdef"
LABEL = public_model_id(GRAPH)
KEY = "placeholder-key-for-tests"


class Console:
    """SERV as the graph path sees it: a guarded screening call, then the graph itself."""

    def __init__(self, answer: Callable[[], httpx.Response], screen: str = "stop") -> None:
        self.answer, self.screen = answer, screen
        self.screened = 0
        self.graph_inputs: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["model"] == GRAPH:
            self.graph_inputs.append(body["messages"][0]["content"])
            return self.answer()
        assert body["messages"][0]["content"] == SCREEN_PROMPT, "only screens besides the graph"
        assert [t["function"]["name"] for t in body["tools"]] == ["serv_prompt_guard"]
        self.screened += 1
        return httpx.Response(200, json=ok_body("ok", self.screen))


def replying(payload: dict[str, Any]) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, json=ok_body(json.dumps(payload)))


def echoing_error(status: int) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(status, text=f"no such graph: {GRAPH}")


def wire(monkeypatch: pytest.MonkeyPatch, console: Console) -> Console:
    monkeypatch.setenv("SERV_API_KEY", KEY)
    patch_network(monkeypatch, httpx.MockTransport(console))
    return console


def written(root: Path) -> str:
    """Every byte of every file a run could have written, except the model cache."""
    return "".join(p.read_bytes().decode("latin-1") for p in root.rglob("*") if p.is_file())


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path, new_page=False)


def runs_of(db: Path) -> list[tuple[str, str, dict[str, Any]]]:
    with ClaimStore(db) as store:
        rows = store.conn.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
        metas = [store.run_meta(r["run_id"]) for r in rows]
    return [(m.model, m.status, m.params) for m in metas]


# --- extract ----------------------------------------------------------------------------------


def test_extract_runs_through_a_graph_and_writes_down_only_its_label(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    console = wire(monkeypatch, Console(replying({"claims": [good()]})))
    argv = extract_argv(world, tmp_path, "--model", GRAPH, "--graph-version", "v7")
    assert cli.main(argv) == 0
    assert console.screened == 1 and len(console.graph_inputs) == 1
    db = tmp_path / "data" / "currant.db"
    ((model, status, params),) = runs_of(db)
    assert (model, status, params["graph_version"]) == (LABEL, "complete", "v7")
    with ClaimStore(db) as store:
        assert [c.quote for c in store.claims(1)] == [OLD_QUOTE]
    shown = capsys.readouterr()
    assert SECRET_PART not in shown.out + shown.err
    assert SECRET_PART not in written(tmp_path / "res") + written(tmp_path / "data")


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        (["--model", GRAPH], "--graph-version"),
        (["--graph-version", "v1"], "not a console graph"),
        (["--model", GRAPH, "--graph-version", "v1", "--shadow"], "--shadow"),
        (["--model", GRAPH, "--graph-version", "v1", "--allow-unguarded-retry"], "unguarded"),
    ],
)
def test_extract_refuses_graph_settings_that_could_not_be_honoured(
    world: World,
    tmp_path: Path,
    no_client: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    needle: str,
) -> None:
    monkeypatch.setenv("SERV_API_KEY", KEY)
    assert cli.main(extract_argv(world, tmp_path, *extra)) == 2
    err = capsys.readouterr().err
    assert needle in err and SECRET_PART not in err
    assert not (tmp_path / "data").exists()


def test_a_graph_error_that_echoes_the_id_is_scrubbed_everywhere(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wire(monkeypatch, Console(echoing_error(404)))
    argv = extract_argv(world, tmp_path, "--model", GRAPH, "--graph-version", "v7")
    assert cli.main(argv) == 1
    shown = capsys.readouterr()
    everything = shown.out + shown.err + written(tmp_path / "res") + written(tmp_path / "data")
    assert LABEL in everything and SECRET_PART not in everything


def test_a_graph_run_is_resumed_only_by_the_same_version(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wire(monkeypatch, Console(echoing_error(400)))
    base = ["--model", GRAPH, "--graph-version"]
    assert cli.main(extract_argv(world, tmp_path, *base, "v7")) == 1
    console = wire(monkeypatch, Console(replying({"claims": [good()]})))
    capsys.readouterr()
    assert cli.main(extract_argv(world, tmp_path, *base, "v8", "--resume", "1")) == 2
    assert "graph_version" in capsys.readouterr().err and console.graph_inputs == []
    assert cli.main(extract_argv(world, tmp_path, *base, "v7", "--resume", "1")) == 0
    assert runs_of(tmp_path / "data" / "currant.db")[0][1] == "complete"


# --- relate -----------------------------------------------------------------------------------


UNRELATED = {
    "relation": "unrelated", "basis": "none", "ordering_quote": None,
    "date_quote_a": None, "date_quote_b": None, "explanation": "different things",
}  # fmt: skip


def relate_argv(db: Path, tmp_path: Path, *extra: str) -> list[str]:
    return [
        "relate", "--db", str(db), "--extract-run", "1", "--cache", str(tmp_path / "cache.db"),
        "--dotenv", str(tmp_path / "no.env"), *extra,
    ]  # fmt: skip


def test_relate_runs_through_a_graph_and_writes_down_only_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    monkeypatch.chdir(tmp_path)  # the raw log goes under results/ of the working directory
    console = wire(monkeypatch, Console(replying(UNRELATED)))
    assert cli.main(relate_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "r2")) == 0
    assert console.graph_inputs and console.screened == len(console.graph_inputs)
    model, status, params = runs_of(db)[-1]
    assert (model, status, params["graph_version"]) == (LABEL, "complete", "r2")
    shown = capsys.readouterr()
    assert SECRET_PART not in shown.out + shown.err + written(tmp_path)


@pytest.mark.parametrize(
    ("extra", "needle"),
    [(["--model", GRAPH], "--graph-version"), (["--graph-version", "r1"], "not a console graph")],
)
def test_relate_refuses_a_graph_without_a_version_and_a_version_without_a_graph(
    tmp_path: Path,
    no_client: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    needle: str,
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    before = db.read_bytes()
    monkeypatch.setenv("SERV_API_KEY", KEY)
    assert cli.main(relate_argv(db, tmp_path, *extra)) == 2
    err = capsys.readouterr().err
    assert needle in err and SECRET_PART not in err and db.read_bytes() == before


# --- ask --------------------------------------------------------------------------------------


FIFTY = {
    "verdict": "answer", "value": 50, "unit": "evaluations", "evidence": S50,
    "contested_values": [],
}  # fmt: skip


def ask_argv(db: Path, tmp_path: Path, *extra: str) -> list[str]:
    return [
        "ask", "--db", str(db), "--extract-run", "1", "--relate-run", "2",
        "--question", "how many free evaluations?", "--url", U1, "--url", U2,
        "--out", str(tmp_path / "asked"), "--cache", str(tmp_path / "cache.db"),
        "--dotenv", str(tmp_path / "no.env"), *extra,
    ]  # fmt: skip


def asked(tmp_path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (tmp_path / "asked" / "answer.json").read_text(encoding="utf-8")
    )
    return loaded


def test_ask_answers_through_a_graph_with_a_receipt_that_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = simple()
    db = to_disk(world, tmp_path / "c.db")
    assert (world.extract, world.relate) == (1, 2)
    console = wire(monkeypatch, Console(replying(FIFTY)))
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 0
    record = asked(tmp_path)
    assert (record["status"], record["answer"]["value"]) == ("ok", 50.0)
    assert (record["model"], record["graph_version"]) == (LABEL, "a3")
    assert record["prompt_version"] == "answer-v3" and len(record["corpus_hash"]) == 64
    receipt = tmp_path / "asked" / "receipt.json"
    assert json.loads(receipt.read_text("utf-8"))["receipt_id"] == record["receipt_id"]
    # the graph saw the grounded context, with the stale sentence taken out
    assert S50 in console.graph_inputs[0] and "REMOVED" in console.graph_inputs[0]
    assert cli.main(["replay", str(receipt), "--db", str(db)]) == 0
    shown = capsys.readouterr()
    assert "REPLAY OK" in shown.out and SECRET_PART not in shown.out + shown.err
    assert SECRET_PART not in written(tmp_path / "asked")


def test_a_blocked_question_never_reaches_the_graph_and_is_not_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    console = wire(monkeypatch, Console(replying(FIFTY), screen="content_filter"))
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 1
    assert console.graph_inputs == []
    assert (asked(tmp_path)["status"], asked(tmp_path)["answer"]) == ("guard_blocked", None)


def test_a_failed_graph_call_is_recorded_as_unknown_without_the_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    wire(monkeypatch, Console(echoing_error(400)))
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 1
    assert (asked(tmp_path)["status"], asked(tmp_path)["answer"]) == ("unknown", None)
    assert "reconcile" in asked(tmp_path)["note"]
    shown = capsys.readouterr()
    assert SECRET_PART not in shown.out + shown.err + written(tmp_path / "asked")


def test_ask_never_overwrites_an_earlier_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    console = wire(monkeypatch, Console(replying(FIFTY)))
    argv = ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")
    assert cli.main(argv) == 0
    first = (tmp_path / "asked" / "answer.json").read_bytes()
    assert cli.main(argv) == 2 and "new --out" in capsys.readouterr().err
    assert (tmp_path / "asked" / "answer.json").read_bytes() == first
    assert len(console.graph_inputs) == 1


@pytest.mark.parametrize(
    ("extra", "needle"),
    [(["--model", GRAPH], "--graph-version"), (["--graph-version", "a1"], "not a console graph")],
)
def test_ask_refuses_a_graph_without_a_version_and_a_version_without_a_graph(
    tmp_path: Path,
    no_client: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    needle: str,
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    monkeypatch.setenv("SERV_API_KEY", KEY)
    assert cli.main(ask_argv(db, tmp_path, *extra)) == 2
    assert needle in capsys.readouterr().err and not (tmp_path / "asked").exists()


def test_a_timeout_is_unknown_and_says_the_call_may_have_been_billed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")

    def hang(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setenv("SERV_API_KEY", KEY)
    monkeypatch.setattr("currant.harness.answer.time.sleep", lambda _s: None)
    patch_network(monkeypatch, httpx.MockTransport(hang))
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 1
    record = asked(tmp_path)
    assert (record["status"], record["answer"]) == ("unknown", None)
    assert "billed" in record["note"] and record["receipt_id"]


def test_an_unexpected_error_leaves_a_record_beside_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    wire(monkeypatch, Console(replying(FIFTY)))

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("currant.cli.pipeline.ask", boom)
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 2
    record = asked(tmp_path)
    assert (record["status"], record["answer"]) == ("error", None)
    assert record["error"] == "RuntimeError" and (tmp_path / "asked" / "receipt.json").exists()


def test_ask_refuses_a_folder_that_already_holds_a_raw_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = to_disk(simple(), tmp_path / "c.db")
    console = wire(monkeypatch, Console(replying(FIFTY)))
    (tmp_path / "asked").mkdir()
    (tmp_path / "asked" / "raw.jsonl").write_text("{}\n", encoding="utf-8")
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 2
    assert "new --out" in capsys.readouterr().err and console.graph_inputs == []


def test_an_answer_is_written_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from currant.cli import pipeline

    target = tmp_path / "answer.json"
    target.write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        "currant.cli.pipeline.json.dumps", lambda *_a, **_k: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError, match="x"):
        pipeline._write_json(target, {"a": 1})
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["answer.json"]


def test_the_error_that_echoed_the_id_is_not_kept_as_its_cause() -> None:
    import traceback

    from currant.config import Secret
    from currant.serv import ModelError, ServClient

    def echo(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == GRAPH:
            return httpx.Response(400, text=f"no such graph: {GRAPH}")
        return httpx.Response(200, json=ok_body("ok"))

    client = ServClient(
        httpx.Client(transport=httpx.MockTransport(echo)),
        Secret("SERV_API_KEY", KEY),
        model=GRAPH,
        graph_version="v1",
    )
    with pytest.raises(ModelError) as raised:
        client.complete("s", "u", schema={}, schema_name="n", guard=True)
    exc = raised.value
    assert exc.__cause__ is None and exc.__suppress_context__
    assert SECRET_PART not in "".join(traceback.format_exception(exc))


def test_an_id_that_straddles_the_error_excerpt_cut_is_still_scrubbed() -> None:
    from currant.config import Secret
    from currant.serv import ModelError, ServClient

    def echo(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == GRAPH:
            return httpx.Response(400, text="x" * 290 + GRAPH)  # the old cut fell inside the id
        return httpx.Response(200, json=ok_body("ok"))

    client = ServClient(
        httpx.Client(transport=httpx.MockTransport(echo)),
        Secret("SERV_API_KEY", KEY),
        model=GRAPH,
        graph_version="v1",
    )
    with pytest.raises(ModelError) as raised:
        client.complete("s", "u", schema={}, schema_name="n", guard=True)
    assert "gr_0123" not in str(raised.value) and SECRET_PART[:4] not in str(raised.value)


def test_the_model_cache_names_a_graph_by_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    db = to_disk(simple(), tmp_path / "c.db")
    wire(monkeypatch, Console(replying(FIFTY)))
    assert cli.main(ask_argv(db, tmp_path, "--model", GRAPH, "--graph-version", "a3")) == 0
    with sqlite3.connect(tmp_path / "cache.db") as cache:
        stored = {row[0] for row in cache.execute("SELECT model FROM replies")}
    assert stored == {LABEL}
    assert SECRET_PART not in (tmp_path / "cache.db").read_bytes().decode("latin-1")


def test_a_graph_run_that_forgot_its_version_is_not_recorded_as_none() -> None:
    from currant.serv import run_identity

    class Bare:
        model = GRAPH

    with pytest.raises(ValueError, match="version"):
        run_identity(Bare())
    assert run_identity(type("Plain", (), {"model": "gpt-6-luna"})()) == ("gpt-6-luna", {})
