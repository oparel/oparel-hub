# Host & Extension Inventory

Reference host: `oparel>=0.0.6,<0.1` (`oparel/oparel`).

## Extension Boundaries

| Capability | Entry-Point Group | Host vs. Hub |
| --- | --- | --- |
| Source connectors | `oparel.connectors` | Built-in: `sqlite`, `sqlserver`. Hub: `duckdb`, `postgres`, `mysql`, `clickhouse`, `oracle`, `mongodb`, `sqlfiles` (exported SQL Server files). |
| LLM providers | `oparel.providers` | Built-in OpenAI-compatible / OpenRouter adapters in host; custom providers via entry point. |
| Static SQL lineage | `oparel.lineage_analyzers` | Hub only: `packages/lineage-sqlglot` (`sqlglot>=30.19,<30.20`, MIT) and `tsql` in `packages/connector-sqlfiles` (no dependency; also states columns). |
| Local embeddings | `oparel.embeddings` | Hub only: `packages/retrieval-llamacpp` (`llama-cpp-python>=0.3.16,<0.4`, MIT; Qwen3 links Apache-2.0). |
| Local reranking | `oparel.rerankers` | Hub only: `packages/retrieval-llamacpp`. |
| BM25 / sqlite-vec / YAML semantics | Built into host | Remain in `oparel`. |

## License Notes

- All adapter code in this repository is **MIT** (Copyright MPS).
- Third-party drivers and runtimes are installed directly from PyPI by the user and are never bundled in hub wheels or sdists.
- Note on host built-in `oparel[sqlserver]`: `pymssql` (LGPL-2.1) bundles native libraries inside its upstream wheel; avoid redistributing that wheel without a separate license review.
