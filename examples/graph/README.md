# A receipt from the graph run

The 2026-11-05 crawl run through console graphs (`docs/GRAPHS.md`): the same public pages as
`examples/real/`, in another database.

```bash
uv run currant replay examples/graph/receipt.json --db examples/graph/store.db
```

- `store.db`: a consistent copy of the graph run's claim store: 132 pages, the 1,177 claims of the
  extract graph, and every relate run, including two screened runs that were stopped for low
  memory and are still marked `running`. It holds public documentation and run records; graphs are
  named by one-way labels only.
- `receipt.json`: the receipt of the live question about attachment size, the same file as in
  `results/ask/attachment-size-graph/`, whose `answer.json` holds the answer (`contested`).

The hosted replay serves a byte copy of `store.db` (`site/api/_stores/graph.db`).
