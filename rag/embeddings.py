"""Turn text into vectors (embeddings) through the LiteLLM gateway.

An embedding is a list of numbers (1,536 for text-embedding-3-small) that places a
text in "meaning space": texts that mean similar things get nearby vectors, even
with no words in common ("can I send it back?" ~ "Return window").

Anthropic doesn't offer embeddings, so we use an OpenAI embedding model that the
company gateway exposes on its OpenAI-style /v1/embeddings endpoint.

Vectors are cached on disk (.cache/embeddings/), keyed by model + text, so evals and
re-ingesting unchanged text cost nothing. A cache is safe here: the same text and
model always give the same vector.
"""

import hashlib
import json
import math
import os
from pathlib import Path

import httpx

DEFAULT_MODEL = "text-embedding-3-small"
CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache" / "embeddings"
BATCH = 64


def model_name() -> str:
    return os.getenv("EMBED_MODEL", DEFAULT_MODEL)


def _key(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()


def _cache_get(key: str) -> list[float] | None:
    path = CACHE_DIR / key[:2] / f"{key}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _cache_put(key: str, vector: list[float]) -> None:
    path = CACHE_DIR / key[:2] / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(vector))


def _call_gateway(model: str, texts: list[str]) -> list[list[float]]:
    base = (os.getenv("EMBED_BASE_URL") or os.environ["ANTHROPIC_BASE_URL"]).rstrip("/")
    key = os.getenv("EMBED_API_KEY") or os.environ["ANTHROPIC_API_KEY"]
    response = httpx.post(
        f"{base}/v1/embeddings",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "input": texts},
        timeout=60,
    )
    response.raise_for_status()
    data = sorted(response.json()["data"], key=lambda d: d["index"])
    return [d["embedding"] for d in data]


def embed(texts: list[str]) -> list[list[float]]:
    """One vector per text, in order. Uses the disk cache; calls the API for the rest."""
    model = model_name()
    keys = [_key(model, t) for t in texts]
    vectors: list[list[float] | None] = [_cache_get(k) for k in keys]
    missing = [i for i, v in enumerate(vectors) if v is None]
    for start in range(0, len(missing), BATCH):
        batch = missing[start : start + BATCH]
        for i, vector in zip(batch, _call_gateway(model, [texts[i] for i in batch]), strict=True):
            vectors[i] = vector
            _cache_put(keys[i], vector)
    return vectors  # type: ignore[return-value]


def cosine(a: list[float], b: list[float]) -> float:
    """1.0 = same direction (same meaning), 0 = unrelated."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0
