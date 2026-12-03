"""Local OpenAI-shaped /v1/embeddings sidecar over fastembed (ONNX), for ZeroClaw hybrid recall."""

import os
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException

EmbedFn = Callable[[list[str]], list[list[float]]]


def create_app(model: str, embed: EmbedFn) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/embeddings")
    def embeddings(body: dict[str, Any]) -> dict[str, Any]:
        if body.get("model") != model:
            raise HTTPException(status_code=400, detail="unknown model")
        raw = body.get("input")
        if isinstance(raw, str):
            texts = [raw]
        elif isinstance(raw, list) and all(isinstance(t, str) for t in raw):
            texts = raw
        else:
            raise HTTPException(
                status_code=400, detail="input must be a string or a list of strings"
            )
        if not texts:
            return {"object": "list", "data": [], "model": model}
        return {
            "object": "list",
            "data": [
                {"object": "embedding", "index": i, "embedding": vec}
                for i, vec in enumerate(embed(texts))
            ],
            "model": model,
        }

    return app


def fastembed_embed(model: str) -> EmbedFn:
    loaded: Any = None

    def embed(texts: list[str]) -> list[list[float]]:
        nonlocal loaded
        if loaded is None:
            # Imported here so the tests run without fastembed and onnxruntime installed.
            import fastembed  # pyright: ignore[reportMissingImports]

            # Cache path comes from FASTEMBED_CACHE_PATH in the unit (not /tmp).
            loaded = fastembed.TextEmbedding(model)
        return [v.tolist() for v in loaded.embed(texts)]

    return embed


# EMBED_MODEL is set by the systemd unit from MEMORY_EMBEDDING_MODEL.
_model = os.environ.get("EMBED_MODEL", "")
app = create_app(_model, fastembed_embed(_model))
