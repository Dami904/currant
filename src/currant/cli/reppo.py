"""Commands for the Reppo audit and its submission ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any

import httpx

from currant.cli._common import (
    USER_AGENT,
    open_existing,
    open_model,
    warn_if_log_failed,
)
from currant.config import (
    DotenvError,
    MissingSecret,
    reppo_api_key,
    serv_api_key,
)
from currant.reppo import InvalidSubmission, ReppoClient, ReppoError, ReppoLedger, read_jsonl
from currant.reppo_audit import AuditError, load_questions, prepare
from currant.reppo_audit import report as audit_report
from currant.reppo_revise import REVISE_VERSION, ReviseError, revise, revision_reply
from currant.reppo_run import read_submissions, run_submissions, write_submissions
from currant.serv import is_graph, public_model_id
from currant.store import StoreError


def cmd_audit_prepare(args: argparse.Namespace) -> int:
    try:
        key = serv_api_key(args.dotenv)
        questions = load_questions(args.questions)
        store = open_existing(args.db)
    except (MissingSecret, DotenvError, AuditError, StoreError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    raw_log = args.out.with_name(args.out.name + ".raw.jsonl")
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(300.0, connect=10.0),
        follow_redirects=False,
    ) as http:
        caching = open_model(http, key, args, raw_log)
        if caching is None:
            return 2
        with caching as model:
            try:
                prepared = prepare(
                    store, args.extract_run, args.relate_run, model, questions,
                    arm=args.arm, top_k=args.top_k,
                )  # fmt: skip
                digest = write_submissions(args.out, prepared.submissions)
            except (AuditError, StoreError, ValueError, OSError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
    chars = sum(len(s.text) for s in prepared.submissions)
    count = len(prepared.submissions)
    print(f"wrote {count} submissions for {len(questions)} questions to {args.out}")
    print(f"about {chars} characters will be PUBLIC; each settled evaluation costs 440 credits")
    for qid in prepared.identical:
        print(f"  note: both arms answered {qid!r} the same way, so they share one evaluation")
    print("Read the file. Then, only if you accept it being posted publicly:")
    print(f"  currant reppo-audit submit --submissions {args.out} --confirm-public {digest} \\")
    print("      --results <results.jsonl>")
    return 0


def _public(text: str, model: str) -> str:
    """`text` with a console graph's id, which an error may echo, replaced by its public name."""
    return text.replace(model, public_model_id(model))


def cmd_audit_revise(args: argparse.Namespace) -> int:
    if args.reasoning_effort and is_graph(args.model):
        print(
            "error: --reasoning-effort reaches plain models only (set each step's effort in the "
            "console)",
            file=sys.stderr,
        )
        return 2
    if is_graph(args.model) and not args.graph_version:
        print(
            f"error: {public_model_id(args.model)} is a console graph, which can be edited without "
            "its id changing; give --graph-version to say which version this run calls",
            file=sys.stderr,
        )
        return 2
    inputs = {"submissions": args.submissions, "results": args.results,
              "questions": args.questions}  # fmt: skip
    meta_path = args.out.with_name(args.out.name + ".meta.json")
    taken = args.out.exists() or meta_path.exists()
    if taken or args.out.resolve() in {p.resolve() for p in inputs.values()}:
        print(f"error: {args.out} or its record exists; name a new output file", file=sys.stderr)
        return 2
    try:
        key = serv_api_key(args.dotenv)
        hashes = {n: hashlib.sha256(p.read_bytes()).hexdigest() for n, p in inputs.items()}
        questions = load_questions(args.questions)
        originals = read_submissions(args.submissions)
        verdicts = read_jsonl(args.results)
        judged = {
            k: state.eval_id
            for k, state in ReppoLedger(args.ledger).states().items()
            if state.eval_id
        }
        if not any(r.get("arm") == args.arm and r.get("route") == "review" for r in verdicts):
            raise ReviseError(f"{args.results} has no {args.arm!r} answer routed to review")
        store = open_existing(args.db)
        run = store.run_meta(args.extract_run)
    except (
        MissingSecret, DotenvError, AuditError, ReviseError, ReppoError, StoreError, OSError,
        ValueError,
    ) as exc:  # fmt: skip
        print(f"error: {exc}", file=sys.stderr)
        return 2
    raw_log = args.out.with_name(args.out.name + ".raw.jsonl")
    items: list[dict[str, Any]] = []
    meta: dict[str, Any] = {
        "model": public_model_id(args.model),
        "graph_version": args.graph_version,
        "reasoning_effort": args.reasoning_effort,  # plain calls only; a graph refuses it
        "prompt_version": REVISE_VERSION,
        "corpus_hash": run.corpus_hash,
        "extract_run": args.extract_run,
        "relate_run": args.relate_run,
        "arm": args.arm,
        "top_k": args.top_k,
        "input_sha256": hashes,
        "recorded_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "items": items,
    }
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(300.0, connect=10.0),
        follow_redirects=False,
    ) as http:
        caching = open_model(http, key, args, raw_log, accept=revision_reply)
        if caching is None:
            return 2
        meta.update(status="failed", error="stopped by an unexpected error")
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            try:
                with caching as model:
                    revised = revise(
                        store, args.extract_run, args.relate_run, model, questions, originals,
                        verdicts, judged, arm=args.arm, top_k=args.top_k, record=items,
                    )  # fmt: skip
                digest = write_submissions(args.out, revised.submissions)
                del meta["error"]
                meta.update(status="ok", submissions_sha256=digest, kept=revised.kept)
            except (
                ReviseError, StoreError, ReppoError, ValueError, OSError, sqlite3.Error,
            ) as exc:  # fmt: skip
                meta.update(status="failed", error=str(exc))
                print(f"error: {_public(str(exc), args.model)}", file=sys.stderr)
            finally:  # a record of every run, whatever ended it
                warn_if_log_failed(caching, raw_log)
                record = json.dumps(meta, indent=2, sort_keys=True) + "\n"
                meta_path.write_text(_public(record, args.model), "utf-8")
        except OSError as exc:
            print(f"error: cannot write the run record: {exc}", file=sys.stderr)
            return 2
    if meta["status"] != "ok":
        return 2
    for qid, why in revised.kept.items():
        print(f"  {qid}: the old answer stands: {why}")
    count = len(revised.submissions)
    print(f"wrote {count} revised submission(s) to {args.out}; nothing was sent to Reppo")
    if count:
        print("Read the file. Then, only if you accept it being posted publicly:")
        print(f"  currant reppo-audit submit --submissions {args.out} --confirm-public {digest} \\")
        print("      --results <results.jsonl>")
    return 0


def cmd_audit_submit(args: argparse.Namespace) -> int:
    try:
        key = reppo_api_key(args.dotenv)
    except (MissingSecret, DotenvError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=False,
    ) as http:
        client = ReppoClient(http, key)
        try:
            report = run_submissions(
                client, ReppoLedger(args.ledger), args.submissions, args.confirm_public,
                args.results, interval=args.interval, timeout=args.timeout,
            )  # fmt: skip
        except (InvalidSubmission, ReppoError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    print(f"settled {report.settled}, already done {report.skipped}")
    if report.stopped:
        print(f"STOPPED at {report.stopped}")
        return 1
    return 0


def cmd_audit_report(args: argparse.Namespace) -> int:
    try:
        print(audit_report(args.results))
    except (ReppoError, OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_reppo_status(args: argparse.Namespace) -> int:
    try:
        states = ReppoLedger(args.ledger).states()
    except ReppoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for key, state in states.items():
        print(f"{key}  {state.status:<13} {state.eval_id or ''} {state.reason or ''}".rstrip())
    unresolved = [k for k, st in states.items() if st.status == "intent"]
    print(f"{len(states)} submission(s), {len(unresolved)} unresolved")
    return 1 if unresolved else 0


def cmd_reppo_resolve(args: argparse.Namespace) -> int:
    try:
        ReppoLedger(args.ledger).resolve(args.key, None if args.none else args.eval_id)
    except (ReppoError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"resolved {args.key[:12]}")
    return 0
