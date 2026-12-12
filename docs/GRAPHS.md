# Currant on SERV Graph Sharding

Currant's three model calls can each run as a console graph: reading a page for claims,
judging how two claims relate, and answering a question. **The promise is the same with or
without a graph: nothing is cut, annotated or pulled unless our own code verified a verbatim
quote for it.** A graph proposes; Currant's code checks again afterwards, outside the graph.

## What each graph is

Steps are agents (a model reads), Jev decisions (a routing call) or scripts (sandboxed code, no
model). Graphs are built in the console from the prompts the repo already versions; they are
named here by the one-way label Currant writes into runs and receipts (`graph-sha256:…`). The
real address of a graph is never written to the repo, a result, a log, a cache or a receipt.

| Graph (console name) | Label | Steps | Used for |
|---|---|---|---|
| `currant-extract-v1-faithful` | `graph-sha256:e37f85db0500cace` | 1 agent reads the page with the `extract-v1` prompt word for word; 1 script keeps each claim whose quote is on the page | `currant extract` |
| `currant-relate-v1-checked` | `graph-sha256:05673b9a9002292b` | 2 agents judge the pair; 2 scripts check the reply's shape and ask again once if it fails | `currant relate` |
| `currant-relate-v1-screened` | `graph-sha256:0394de8f9cbc0d5f` | 1 Jev decision reads the claims' subject, attribute and value; 1 script writes a fixed "unrelated"; 1 agent judges the rest | `currant relate` (measured) |
| `currant-answer-v3-checked` | `graph-sha256:56a0645b5612e8c8` | 2 agents answer; 2 scripts check the reply's shape and ask again once if it fails | `currant ask` |
| `currant-extract-v1-spec` | `graph-sha256:a9d4c6d51e1b0503` | built from a step-by-step spec: 1 agent, 1 script | measured only |
| `currant-answer-v3` | `graph-sha256:392dd48fed9fcc65` | 4 agents, 2 Jev decisions, 1 script: a script splits candidate lines, Jev picks the answer's status | measured only |
| `currant-answer-v3-faithful` | `graph-sha256:4f1395d5455c9ae9` | 1 script routes by whether a notice is present; 2 agents answer | measured only |
| `currant-revise-v4-spec` | `graph-sha256:c1c615687c82f76b` | 2 agents, 1 Jev decision, 3 scripts: Jev decides whether an answer may be revised, an agent finds lines, scripts keep only copied quotes | `currant reppo-audit revise` |

Per-step contracts, models and hashes of each version are in [`results/graphs/`](../results/graphs).
A graph can be edited in the console without its address changing, so every run states the
version it calls (`--graph-version`) and the cache keys on it.

## Run the pipeline on graphs

```bash
# the graph address is copied from the console and kept in an environment variable only
python -m uv run currant extract --snapshot snapshots/2026-11-05 --db data/graph.db \
    --model $env:GRAPH_EXTRACT --graph-version faithful-2026-12-02a
python -m uv run currant relate --db data/graph.db --extract-run 1 \
    --model $env:GRAPH_RELATE --graph-version checked-2026-12-03a
python -m uv run currant ask --db data/graph.db --extract-run 1 --relate-run 2 \
    --question "How many free evaluations does a new account get?" \
    --model $env:GRAPH_ANSWER --graph-version checked-2026-12-03a --out results/ask/first
python -m uv run currant replay results/ask/first/receipt.json --db data/graph.db
```

`ask` writes the receipt before it calls the model, then `answer.json`. A blocked or failed call
leaves the question unanswered (exit 1): a call that failed or timed out may still have been
billed, so it is recorded as `unknown` with a note to reconcile it with SERV, never as a
failure or a made-up answer.

## What stays in our code, whichever model runs

- Every claim must carry a quote our code finds verbatim in the page.
- Every relation must carry quotes our code verifies; otherwise it is downgraded.
- Contested values in an answer are kept only if written in the context the model was shown.
- Crawled text goes behind the prompt guard. The guard does not run inside a graph, so each
  graph input is screened by a separate guarded call first; a blocked text never reaches the
  graph.
- Receipts name a graph run's label and version, and `replay` recomputes both.

## Measured against plain calls

Dev items (synthetic pairs built from real pages; sealed labels), `gpt-6-luna`, guard off.

| Step | Plain | Graph | Reading |
|---|---|---|---|
| Extraction, replaced claims caught (of 37), medium effort | 28, 30 (two runs) | 28, 29 (two runs) | no difference shown |
| Extraction, wrong cuts | 1, 0 | 0, 0 | one cut apart; not a result |
| Relation, recall (of 37) | 0.892 | 0.892 (checked) | equal |
| Answering, resolvable stale-only items correct | 88.5% | 88.5% (checked) | equal |
| Review loop, the one revisable answer | one call | one graph | byte-identical output |

Graphs cost more at the same effort (more calls and tokens) and took longer. The first graph
the console generated from a one-line summary of our prompt lost claims and had to be rebuilt
from a step-by-step spec before it matched plain: the generated step is not the prompt it was
built from. A graph is not more accurate or cheaper here. What it gives is a workflow whose
steps, models and checks can be read and run on SERV's platform.

## One live run of the whole pipeline on graphs (2026-12-06)

The crawl of 2026-11-05 (132 pages, the same one the plain pipeline had used), no `--limit`, prompt
guard on, with the three graphs of the table above. Raw outputs are in
[`results/graph-run/`](../results/graph-run), [`results/relate/`](../results/relate) and
[`results/ask/`](../results/ask).

| Stage | Graph run | Plain run on the same pages |
|---|---|---|
| Extract | 132 pages ok, 0 failed, 1,177 claims stored (1 page was guard-blocked and done on resume; stopped once for low memory at page 111 and resumed) | 1,011 claims |
| Relate | 474 pairs asked, 0 failed, 3 blocked by the prompt guard; 12 verified contradictions, 0 replacements | 7 verified contradictions, 0 replacements, 2 guard blocks |
| Ask, one public question (attachment size) | `contested`: 1.25 MB on one page, 2 MB on two others; receipt replays | answered 2 MB although a contested notice was in its context; receipt replays |

Read it with care. The two runs extracted different claims, so their relations are not the same
pairs: on the four known-conflict questions the graph pipeline flagged conflicts on all four, but on
two of them it named fewer of the pages involved than plain did. One question is an example, not a
measurement; the dev results above are what we have for accuracy. What the run shows is that the
three main operations ran on console graphs end to end, with every stored claim and relation
passing the same verbatim checks, and the answer and its receipt written, replayed and checked
for the graph address (none anywhere).

The receipt of that question also replays on the site's
[receipt check](https://currant-firewall.vercel.app/verify.html), from the store in
[`examples/graph/`](../examples/graph/README.md).

## A script rule in front of the relation agent: tried, not adopted

97% of the relation calls in the live run came back "unrelated", so we tested offline (no model)
whether a script could skip pairs first. Two rules, checked against the verified contradictions of
both runs on all 474 and 433 pairs: "the two claims have a different value type" would skip 126 and
98 pairs but lose 0 and 1 verified contradictions; "a different unit" would skip 132 and 241 but
lose 4 and 2. A rule that hides a real conflict breaks the invariant that a conflict is never
quietly dropped, so no pair is skipped by a script today; every pair still reaches the agent.

A narrower rule was tried next: skip a pair only when both units belong to two different known
dimensions (time, size, money, percent) and never for counts, nouns or a missing unit. It lost
no verified contradiction in either run, but it skipped 0 of 474 and 4 of 433 pairs: the
extractor's units are mostly nouns ("credits", "evaluations"), so almost nothing qualifies. Safe
and nearly useless, so it was not added.

## A Jev screen in front of the relation agent (2026-12-10)

The graph `currant-relate-v1-screened` (`graph-sha256:0394de8f9cbc0d5f`, version
`screened-2026-12-08a`) puts a Jev decision first: it reads only the two claims' subject,
attribute and value lines and sends a pair to a fixed "unrelated" answer (a script, no model) when
it is confident the claims are about different things; every other pair goes to the same relation
agent as before, with the `relate-v1` instruction word for word. Run on the same 474 pairs as the
first graph run (relate run 5 in the graph database, guard on):

| | First graph run (agent on every pair) | Screened graph |
|---|---|---|
| Pairs settled by Jev, no agent call | 0 | 325 of 474 (69%) |
| Pairs that reached the agent | 474 | 149 |
| Verified contradictions | 12 | 13 |
| The first run's 12 found again | | 11 of 12 |
| Guard blocks | 3 | 8 |

One of the first run's 12 (pair 405 in best-first order) came back "unrelated" in the screened run.
In the raw output that row was answered by the agent, not by Jev's screen, and the two earlier
graph runs also disagreed with each other on two pairs, so this looks like the agent's own
run-to-run variation, not a conflict the screen hid. That is a reading of one run, not a proof.
Two contradictions appeared that the first run did not have. The 0.90 confidence threshold is
written in Jev's instruction; we did not confirm it is applied as a number. Not measured: cost
(the Jev screen's own tokens are not in the usage the run records) and a repeat of the run. The
change shipped in the console is one setting too: "Strict input" had to be off, as on the other
graphs, or the graph refuses Currant's input.

## Limits

- Graph runs are slower, and a console graph can add steps that were not asked for (the
  revision graph got two).
- A graph can be edited without its address changing: the version is the caller's statement,
  not something Currant can verify; `results/graphs/` records each version's contract hashes.
- The console's graph code and goals live in the console, so a reader cannot rebuild a graph
  from this repository alone.
- A call that times out is retried up to twice, though it may already have run: a duplicate graph
  run is billed again, and a question that still fails is recorded as `unknown`.
