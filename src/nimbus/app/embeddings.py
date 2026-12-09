"""Локальные эмбеддинги (fastembed, ONNX на CPU). Ключи и внешние сервисы не нужны."""
import asyncio
import hashlib
import math
import re
import threading

# Модели e5 обучены с префиксами "query:" / "passage:"
E5_PREFIX = {"query": "query: ", "passage": "passage: "}


class Embedder:
    def __init__(self, model_name: str, cache_dir: str | None = None):
        self.model_name = model_name
        self.cache_dir = cache_dir or None
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(self.model_name, cache_dir=self.cache_dir)
        return self._model

    @property
    def dim(self) -> int:
        return len(self._embed_sync(["probe"], "query")[0])

    def _prefix(self, kind: str) -> str:
        return E5_PREFIX[kind] if "e5" in self.model_name.lower() else ""

    def _embed_sync(self, texts: list[str], kind: str) -> list[list[float]]:
        model = self._load()
        prefix = self._prefix(kind)
        return [list(map(float, v)) for v in model.embed([prefix + t for t in texts])]

    async def embed(self, texts: list[str], kind: str) -> list[list[float]]:
        # CPU-работа не блокирует цикл событий
        return await asyncio.to_thread(self._embed_sync, texts, kind)


class HashEmbedder:
    """Детерминированный суррогат для тестов без загрузки модели (мешок символьных триграмм)."""

    def __init__(self, dim: int = 256):
        self.model_name = f"hash-trigram-{dim}"
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self._dim
        t = re.sub(r"\s+", " ", text.lower())
        for i in range(len(t) - 2):
            h = int(hashlib.md5(t[i:i + 3].encode()).hexdigest()[:8], 16)
            v[h % self._dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def embed(self, texts: list[str], kind: str) -> list[list[float]]:
        return [self._vec(t) for t in texts]
