"""Local embedding generation via fastembed.

Models are loaded lazily on first use and cached for the
lifetime of the process.  All embedding calls are offloaded
to a thread to avoid blocking the event loop.
"""

import asyncio
import logging
import threading
import typing

import fastembed

from imbi.common import settings

LOGGER = logging.getLogger(__name__)

#: Texts in one model run. Peak memory grows with this number times the
#: longest text: the fastembed default of 256 used more than 8 GiB for a
#: document with 256 long sections. 8 uses about 0.4 GiB and is as fast.
_BATCH_SIZE = 8

_lock = threading.RLock()
_models: dict[str, fastembed.TextEmbedding] = {}
_registry: dict[str, settings.EmbeddingModelConfig] | None = None
_default_model: str | None = None


def _get_registry() -> dict[str, settings.EmbeddingModelConfig]:
    """Return the model registry, loading from settings."""
    global _registry, _default_model
    with _lock:
        if _registry is None:
            embed_settings = settings.Embeddings()
            _registry = embed_settings.models
            _default_model = embed_settings.default_model
    return _registry


def default_model() -> str:
    """Return the configured default model name.

    Uses a double-checked lock so concurrent first callers
    don't race while subsequent calls skip the lock entirely.
    """
    cached = _default_model
    if cached is not None:
        return cached
    with _lock:
        if _default_model is None:
            _get_registry()
        return _default_model or 'text'


def _resolve(model_name: str | None) -> str:
    """Resolve *model_name*, falling back to the default."""
    if model_name is not None:
        return model_name
    return default_model()


def _get_model(model_name: str) -> fastembed.TextEmbedding:
    """Return a cached TextEmbedding, loading on first call."""
    with _lock:
        if model_name not in _models:
            registry = _get_registry()
            if model_name not in registry:
                raise KeyError(
                    f'Unknown embedding model: {model_name!r}',
                )
            spec = registry[model_name]
            LOGGER.info(
                'Loading embedding model %r (%s)',
                model_name,
                spec.fastembed_id,
            )
            # The ONNX Runtime CPU arena grows to the largest batch it
            # has seen and does not give memory back, so a long-running
            # process grows until it is killed.
            _models[model_name] = fastembed.TextEmbedding(
                model_name=spec.fastembed_id,
                enable_cpu_mem_arena=False,
            )
    return _models[model_name]


def get_dimensions(model_name: str | None = None) -> int:
    """Return the output dimensions for the named model."""
    name = _resolve(model_name)
    registry = _get_registry()
    if name not in registry:
        raise KeyError(
            f'Unknown embedding model: {name!r}',
        )
    return registry[name].dimensions


def embed(
    texts: list[str],
    model_name: str | None = None,
) -> list[list[float]]:
    """Embed a batch of texts synchronously.

    Returns a list of float vectors, one per input text.

    """
    name = _resolve(model_name)
    model = _get_model(name)
    return [
        typing.cast(list[float], v.tolist())
        for v in model.embed(texts, batch_size=_BATCH_SIZE)
    ]


async def aembed(
    texts: list[str],
    model_name: str | None = None,
) -> list[list[float]]:
    """Embed a batch of texts asynchronously via thread."""
    return await asyncio.to_thread(
        embed,
        texts,
        _resolve(model_name),
    )


async def aembed_one(
    text: str,
    model_name: str | None = None,
) -> list[float]:
    """Embed a single text string."""
    results = await aembed([text], model_name)
    return results[0]


def close() -> None:
    """Release all cached models."""
    global _registry, _default_model
    with _lock:
        _models.clear()
        _registry = None
        _default_model = None
