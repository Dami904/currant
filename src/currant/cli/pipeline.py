"""Commands that run the pipeline: extract, relate, ground, replay and the proxy."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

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
    proxy_token,
    serv_api_key,
)
from currant.crawldiff import changed_pages
from currant.detect import (
    run_detection,
)
from currant.extract import run_extraction
from currant.ground import Retrieved, ground
from currant.harness.answer import PROMPT_VERSION as ANSWER_PROMPT_VERSION
from currant.harness.answer import ask
from currant.obs import utc_now
from currant.proxy import GroundingProxy
from currant.proxy_http import TOKEN_HEADER, RateLimiter, make_server
from currant.receipt import build_receipt, replay
from currant.retrieve import PageIndex
from currant.serv import ServClient, is_graph, public_model_id, run_identity
from currant.store import ClaimStore, StoreError


def _changed_since(store: ClaimStore, snapshot_id: int, since: str) -> frozenset[str]:
    """Documents of this snapshot whose URL had different content in the snapshot dated `since`
    (which must already be in the store)."""
    row = store.conn.execute(
        "SELECT snapshot_id FROM snapshots WHERE snapshot_date = ? ORDER BY snapshot_id DESC",
        (since,),
    ).fetchone()
    if row is None:
        raise StoreError(f"no snapshot dated {since} in the store; ingest it first")
    pages = changed_pages(store, int(row["snapshot_id"]), snapshot_id)
    return frozenset(page.new_doc for page in pages)


def _graph_settings_refused(args: argparse.Namespace) -> bool:
    """A graph must say which version it is; a version beside a plain model would record
    something that never ran. Prints why, never the graph id."""
    if is_graph(args.model) and not args.graph_version:
        problem = (
            f"{public_model_id(args.model)} is a console graph, which can be edited without its "
            "id changing; give --graph-version to say which version this run calls"
        )
    elif args.graph_version and not is_graph(args.model):
        problem = f"--graph-version was given but {args.model} is not a console graph"
    else:
        return False
    print(f"error: {problem}", file=sys.stderr)
    return True


def _grounding_docs(store: ClaimStore, snapshot_id: int, args: argparse.Namespace,
                    default_k: int) -> list[Retrieved]:  # fmt: skip
    """The pages named with --url, or else the ones retrieved for the question."""
    if args.url and args.top_k is not None:
        raise StoreError("choose pages with --url or retrieve with --top-k, not both")
    if args.url:
        by_url = {page.url: page.doc_id for page in store.pages(snapshot_id)}
        unknown = [url for url in args.url if url not in by_url]
        if unknown:
            raise StoreError(f"not in the snapshot of the extract run: {', '.join(unknown)}")
        return [Retrieved(by_url[url], url) for url in args.url]
    with PageIndex(store, snapshot_id) as index:
        docs = index.search(args.question, k=args.top_k or default_k)
    if not docs:
        raise StoreError("no page matched the question; choose pages with --url")
    return list(docs)


def cmd_extract(args: argparse.Namespace) -> int:
    if _graph_settings_refused(args):
        return 2
    if is_graph(args.model) and (args.shadow or args.allow_unguarded_retry):
        flag = (
            "--shadow does not reach a graph's steps"
            if args.shadow
            else ("--allow-unguarded-retry would send a graph unguarded text")
        )
        print(f"error: {flag}; leave it out with a console graph", file=sys.stderr)
        return 2
    try:
        key = serv_api_key(args.dotenv)
    except (MissingSecret, DotenvError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        store = ClaimStore(args.db)
        ingest = store.ingest_snapshot(args.snapshot, allow_unreconciled=args.allow_unreconciled)
        only_docs = None
        if args.only_changed_since is not None:
            only_docs = _changed_since(store, ingest.snapshot_id, args.only_changed_since)
            print(f"only the {len(only_docs)} pages changed since {args.only_changed_since}")
    except (StoreError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    headers = {"User-Agent": USER_AGENT}
    # Generous read timeout: the shadow agent makes extra model calls per request.
    timeout = httpx.Timeout(300.0, connect=10.0)
    with httpx.Client(headers=headers, timeout=timeout, follow_redirects=False) as http:
        model = ServClient(http, key, model=args.model, graph_version=args.graph_version)
        try:
            summary = run_extraction(
                store,
                ingest.snapshot_id,
                model,
                limit=args.limit,
                only_docs=only_docs,
                allow_unguarded_retry=args.allow_unguarded_retry,
                shadow=args.shadow,
                resume_run_id=args.resume,
                results_dir=args.results_dir,
                delay=0.2,
            )
        except StoreError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    print(f"run:          {summary.run_id}  ({summary.pages_total} pages)")
    print(
        f"pages:        {summary.pages_ok} ok, {summary.pages_failed} failed, "
        f"{summary.pages_guard_blocked} blocked by the guard"
    )
    print(f"claims:       {summary.accepted} stored of {summary.proposals} proposed")
    if summary.rejected_by_code:
        print(f"rejected:     {summary.rejected_by_code}")
    if summary.flags:
        print(f"flags:        {summary.flags}")
    print(
        f"est. cost:    ${summary.estimated_cost_usd} (tokens only; guard and shadow overhead "
        "is not in usage)"
    )
    if summary.results_path:
        print(f"raw outputs:  {summary.results_path}")
    for url in summary.guard_blocked_urls:
        print(f"guard blocked: {url}")
    for url in summary.failed_urls:
        print(f"failed:        {url}")
    if summary.pages_failed:
        print(
            f"run {summary.run_id} is INCOMPLETE: the failed pages have no claims. Retry them with "
            f"`currant extract --snapshot {args.snapshot} --resume {summary.run_id}`."
        )
    return 0 if summary.pages_failed == 0 and summary.pages_guard_blocked == 0 else 1


def cmd_relate(args: argparse.Namespace) -> int:
    if _graph_settings_refused(args):
        return 2
    try:
        key = serv_api_key(args.dotenv)
        store = open_existing(args.db)
        meta = store.run_meta(args.extract_run)
        if meta.stage != "extract":
            raise StoreError(f"run {args.extract_run} is not an extract run ({meta.stage})")
        if meta.params.get("limited"):
            raise StoreError(
                f"extract run {args.extract_run} covered only part of the snapshot (--limit); "
                "run it again without a limit"
            )
        if meta.status != "complete":
            raise StoreError(
                f"extract run {args.extract_run} did not complete (status {meta.status}): "
                "some pages have no claims. "
                f"Resume it: `currant extract --resume {args.extract_run}`."
            )
    except (MissingSecret, DotenvError, StoreError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    headers = {"User-Agent": USER_AGENT}
    timeout = httpx.Timeout(300.0, connect=10.0)
    with httpx.Client(headers=headers, timeout=timeout, follow_redirects=False) as http:
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        raw_log = Path("results/relate") / f"{stamp}-extract{args.extract_run}.raw.jsonl"
        caching = open_model(http, key, args, raw_log)
        if caching is None:
            return 2
        with caching as model:
            try:
                summary, _recorded = run_detection(
                    store,
                    args.extract_run,
                    meta.snapshot_id,
                    model,
                    min_score=args.min_score,
                    top_k=args.top_k,
                    max_pairs=args.max_pairs,
                )
            except Exception as exc:  # the run is already marked failed and the cause logged
                print(f"error: relate stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
                return 2
            hits, misses = model.hits, model.misses
            warn_if_log_failed(model, raw_log)
    print(f"relate run:   {summary.run_id}  (from extract run {args.extract_run})")
    print(f"pairs:        {summary.pairs} asked about")
    if summary.left_out:
        print(
            f"warning: {summary.left_out} weaker candidate pairs were never asked about "
            "(raise --max-pairs to include them)",
            file=sys.stderr,
        )
    print(
        f"result:       {summary.supersedes} supersedes, {summary.contradicts} contradicts, "
        f"{summary.unrelated} unrelated, {summary.rejected} rejected by the database"
    )
    print(f"downgraded:   {summary.downgraded} (claimed more than the evidence verified)")
    print(f"failed:       {summary.failed}, blocked by the guard: {summary.guard_blocked}")
    print(f"model calls:  {misses} new, {hits} from the cache")
    print(f"raw outputs:  {raw_log}")
    return 0 if summary.failed == 0 and summary.guard_blocked == 0 else 1


def cmd_ground(args: argparse.Namespace) -> int:
    try:
        store = open_existing(args.db)
        meta = store.run_meta(args.extract_run)
        docs = _grounding_docs(store, meta.snapshot_id, args, 10)
        grounded = ground(
            store,
            docs,
            mode=args.mode,
            extract_run_id=args.extract_run,
            relate_run_id=args.relate_run,
        )
        receipt = build_receipt(
            store,
            grounded,
            question=args.question,
            extract_run_id=args.extract_run,
            relate_run_id=args.relate_run,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        if args.context_out is not None:
            args.context_out.parent.mkdir(parents=True, exist_ok=True)
            args.context_out.write_text(grounded.context, encoding="utf-8", newline="\n")
    except (StoreError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    kinds: dict[str, int] = {}
    for action in grounded.actions:
        kinds[action.kind] = kinds.get(action.kind, 0) + 1
    how = "chosen" if args.url else "retrieved"
    print(f"mode:         {args.mode}  ({len(docs)} pages {how})")
    print(f"actions:      {kinds or 'none'}")
    print(f"context:      {len(grounded.context)} chars, sha256 {grounded.context_sha256}")
    print(f"receipt_id:   {receipt['receipt_id']}")
    print(f"receipt:      {args.out}")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    """Ground one question and answer it. A call that fails or is blocked leaves the question
    unanswered, recorded as such: exit 1, never a made-up answer."""
    if _graph_settings_refused(args):
        return 2
    answer_path, receipt_path = args.out / "answer.json", args.out / "receipt.json"
    if any(p.exists() for p in (answer_path, receipt_path, args.out / "raw.jsonl")):
        print(f"error: {args.out} already holds an answer; name a new --out", file=sys.stderr)
        return 2
    try:
        key = serv_api_key(args.dotenv)
        store = open_existing(args.db)
        meta = store.run_meta(args.extract_run)
        docs = _grounding_docs(store, meta.snapshot_id, args, 4)
        grounded = ground(
            store,
            docs,
            mode=args.mode,
            extract_run_id=args.extract_run,
            relate_run_id=args.relate_run,
        )
        receipt = build_receipt(
            store,
            grounded,
            question=args.question,
            extract_run_id=args.extract_run,
            relate_run_id=args.relate_run,
        )
        args.out.mkdir(parents=True, exist_ok=True)
        _write_json(receipt_path, receipt)  # before the call: what was shown is on record
    except (MissingSecret, DotenvError, StoreError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    raw_log = args.out / "raw.jsonl"
    timeout = httpx.Timeout(300.0, connect=10.0)
    with httpx.Client(
        headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=False
    ) as http:
        caching = open_model(http, key, args, raw_log)
        if caching is None:
            return 2
        with caching as model:
            name, graph = run_identity(model)
            try:
                result = ask(model, args.question, grounded.context)
            except Exception as exc:  # leave a record beside the receipt, not only a traceback
                print(f"error: ask stopped: {type(exc).__name__}", file=sys.stderr)
                crashed = {"question": args.question, "model": name, **graph,
                           "receipt_id": receipt["receipt_id"], "status": "error",
                           "answer": None, "error": type(exc).__name__}  # fmt: skip
                _write_json(answer_path, crashed)
                return 2
            warn_if_log_failed(model, raw_log)
    # A call that failed or timed out may still have run and been billed: it is UNKNOWN, never
    # a failure, and it is for the user to reconcile with SERV.
    status = "unknown" if result.status == "failed" else result.status
    record = {
        "question": args.question,
        "model": name,
        **graph,
        "prompt_version": ANSWER_PROMPT_VERSION,
        "corpus_hash": meta.corpus_hash,
        "receipt_id": receipt["receipt_id"],
        "status": status,
        "reason": result.reason,
        **(
            {"note": "the call may have run and been billed; reconcile with SERV's usage"}
            if status == "unknown"
            else {}
        ),
        "answer": asdict(result.answer) if result.answer else None,
        "tokens": {"prompt": result.tokens_in, "completion": result.tokens_out},
        "request_id": result.request_id,
    }
    try:
        _write_json(answer_path, record)
    except OSError as exc:
        print(f"error: cannot write the answer: {exc}", file=sys.stderr)
        return 2
    print(f"model:        {name}" + (f"  (version {graph['graph_version']})" if graph else ""))
    print(f"actions:      {[a.kind for a in grounded.actions] or 'none'}")
    print(f"receipt_id:   {receipt['receipt_id']}")
    if result.answer is None:
        print(f"UNANSWERED ({status}): {result.reason}")
    else:
        print(f"answer:       {json.dumps(asdict(result.answer), ensure_ascii=False)}")
    print(f"written to:   {args.out}")
    return 0 if result.status == "ok" else 1


def _write_json(path: Path, value: object) -> None:
    """Whole or not at all: a crash leaves the old file, never half a record."""
    text = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    scratch = path.with_name(path.name + ".part")
    try:
        scratch.write_text(text, encoding="utf-8", newline="\n")
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def cmd_replay(args: argparse.Namespace) -> int:
    try:
        store = open_existing(args.db)
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
    except (StoreError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = replay(store, receipt)
    if result.ok:
        print(f"REPLAY OK: the context hash recomputes to {result.context_sha256}")
        return 0
    print("REPLAY FAILED")
    for problem in result.problems:
        print(f"  - {problem}")
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        token = proxy_token(dotenv_path=args.dotenv)
    except DotenvError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    remote = args.host not in ("127.0.0.1", "localhost", "::1")
    if remote and (not args.allow_remote or token is None):
        print(
            "error: on a non-loopback host anyone who can reach the proxy could read "
            "receipts, which contain questions. Set CURRANT_PROXY_TOKEN (callers then send it "
            f"in {TOKEN_HEADER}) and pass --allow-remote.",
            file=sys.stderr,
        )
        return 2
    try:
        store = open_existing(args.db)
        with httpx.Client(
            timeout=httpx.Timeout(300.0, connect=10.0), follow_redirects=False
        ) as http:
            proxy = GroundingProxy(
                store,
                extract_run_id=args.extract_run,
                relate_run_id=args.relate_run,
                http=http,
                receipts_dir=args.receipts,
                mode=args.mode,
                top_k=args.top_k,
                upstream=args.upstream,
            )
            server = make_server(
                proxy,
                args.host,
                args.port,
                token=token.reveal() if token is not None else None,
                limiter=RateLimiter(args.rate_limit),
            )
            print(f"grounding proxy on http://{args.host}:{args.port}/v1  (mode {args.mode})")
            gate = f"token required ({TOKEN_HEADER})" if token is not None else "no token, loopback"
            print(f"access:       {gate}; at most {args.rate_limit} chat calls a minute per client")
            print(
                f"receipt viewer on http://{args.host}:{args.port}/   receipts in {args.receipts}"
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("stopped")
            finally:
                server.server_close()
                proxy.close()
    except (StoreError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0
