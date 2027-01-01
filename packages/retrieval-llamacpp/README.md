# Oparel retrieval-llamacpp

Local CPU embeddings (`Qwen3-Embedding-0.6B`) and local reranking (`Qwen3-Reranker-0.6B`) for Oparel via `llama-cpp-python` and the `oparel.embeddings` / `oparel.rerankers` entry points (requires `oparel>=0.0.6`).

## Install

```sh
uv pip install "git+https://github.com/oparel/oparel-hub.git#subdirectory=packages/retrieval-llamacpp"
oparel model download
```

This package contains **no model weights** and **no bundled binaries**. It declares `llama-cpp-python` as an external dependency and references pinned, SHA-256-verified HuggingFace URLs (Apache-2.0); models are downloaded only when you explicitly run `oparel model download`.

## Choose an embedding model

Q4_K_M remains the default. To try the official Qwen Q8_0 GGUF alongside it, first record
your current settings. Downloading a model leaves the active selection and indexes unchanged.

```sh
oparel retrieval settings
oparel model download --name qwen3-embedding-0.6b-q8-0
oparel model status --name qwen3-embedding-0.6b-q8-0
oparel retrieval configure --embedding-model qwen3-embedding-0.6b-q8-0
oparel index status my_graph
oparel index build my_graph --resume
```

The named Q8 selection uses a separate index directory. A missing index on first selection
is expected. Both models have 1,024 dimensions, but their fingerprints differ. Test one
graph before expanding coverage. To return to the default Q4 selection, run
`oparel retrieval configure --embedding-model qwen3-embedding-0.6b-q4-k-m`.

If you already use an explicit GGUF path, keep that selection to reuse its existing indexes.
A named selection can resolve to the same file while using a different index directory.
