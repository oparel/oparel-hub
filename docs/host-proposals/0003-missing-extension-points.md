# Vorschlag 0003: Erweiterungsgrenzen für Lineage-Analyzer und lokales Retrieval

**Status: umgesetzt (2026-11-25).**

Der Host stellt jetzt drei schlanke Entry-Point-Gruppen ohne Framework bereit:

| Fähigkeit | Entry-Point-Gruppe | Hub-Paket |
| --- | --- | --- |
| SQL-Lineage | `oparel.lineage_analyzers` (`sqlglot`) | `packages/lineage-sqlglot` (`oparel-lineage-sqlglot`) |
| Lokale Embeddings | `oparel.embeddings` (`llamacpp`) | `packages/retrieval-llamacpp` (`oparel-retrieval-llamacpp`) |
| Lokales Reranking | `oparel.rerankers` (`llamacpp`) | `packages/retrieval-llamacpp` (`oparel-retrieval-llamacpp`) |

Die früheren Host-Extras `oparel[sql-lineage]` und `oparel[local-rag]` sowie `sqlglot_adapter.py`, `LlamaCppEmbedding`, `LocalQwenReranker` und die fest eingebauten HuggingFace-Modell-URLs wurden aus dem Host entfernt. Modelle werden ausschließlich als gepinnte, SHA-256-verifizierte HTTPS-Links im Hub-Plugin deklariert und explizit vom Nutzer heruntergeladen.
