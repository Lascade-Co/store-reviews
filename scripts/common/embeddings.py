"""Multilingual sentence embeddings via fastembed (ONNX, CPU).

The embedding MODEL — not the vector store — is what makes retrieval work across
languages: it maps a review in any language to a vector, and similar meanings
land near each other. multilingual-e5-large is multilingual, 1024-dim, and runs on CPU through
ONNX (no torch), which suits a short-lived GitHub Actions job.

The model is loaded lazily and cached at module level, so a batch of reviews
embeds with one instance. Weights are cached on disk (FASTEMBED_CACHE_PATH) so
the workflow restores them with actions/cache instead of re-downloading (the
model is large relative to the job timeout). MODEL_NAME is stored with every
corpus row so a model change is detectable — old and new vectors are
incompatible and the corpus would need re-embedding.
"""

import logging
import os


LOG = logging.getLogger(__name__)

# intfloat/multilingual-e5-large: multilingual, 1024-dim, and supported by
# fastembed's ONNX TextEmbedding. NOTE: BAAI/bge-m3 is NOT a fastembed
# TextEmbedding model (fastembed exposes BGE-M3 only via its sparse/late-interaction
# APIs, not dense TextEmbedding), so using it raised ValueError on every embed and
# silently broke feed + consolidation + retrieval. Override with EMBED_MODEL to a
# different fastembed-supported model if needed; 1024-dim keeps the corpus schema.
MODEL_NAME = (
    os.environ.get("EMBED_MODEL", "intfloat/multilingual-e5-large").strip()
    or "intfloat/multilingual-e5-large"
)

# E5 models are trained with an instruction prefix, and fastembed does NOT add one
# (its embed / query_embed / passage_embed all pass text through unchanged). Our
# retrieval is symmetric — a review is matched against past reviews, both the same
# kind of text — and for symmetric similarity the e5 authors recommend the
# "query: " prefix on BOTH sides. Gate it to e5 so other models (BGE,
# paraphrase-*, …) keep raw text. embed_texts() embeds both the stored rows and
# the queries, so applying it there keeps the two sides consistent by construction.
_INPUT_PREFIX = "query: " if "e5" in MODEL_NAME.lower() else ""

_model = None


def get_model():
    """Return the shared fastembed model, loading it on first use."""
    global _model
    if _model is None:
        # Imported lazily so importing this module (e.g. in the reply workflow,
        # which only writes pending files) never needs fastembed installed.
        from fastembed import TextEmbedding

        kwargs = {}
        cache_dir = os.environ.get("FASTEMBED_CACHE_PATH", "").strip()
        if cache_dir:
            kwargs["cache_dir"] = cache_dir
        LOG.info("Loading embedding model %s", MODEL_NAME)
        _model = TextEmbedding(model_name=MODEL_NAME, **kwargs)
    return _model


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a list of texts → one float vector per text (same order).

    Applies the model's input prefix (see ``_INPUT_PREFIX``) to every text so the
    stored corpus rows and the query are embedded identically.
    """
    if not texts:
        return []
    model = get_model()
    inputs = [f"{_INPUT_PREFIX}{t}" for t in texts] if _INPUT_PREFIX else list(texts)
    # fastembed .embed() yields numpy arrays; make them plain JSON-safe lists.
    return [[float(x) for x in vector] for vector in model.embed(inputs)]
