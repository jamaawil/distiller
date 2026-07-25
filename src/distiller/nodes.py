"""Everything linkable is a node — a claim, a fiction passage, or a chunk
of your own vault writing. One embedding space, one table. See CLAUDE.md
§4c. Links reference nodes, never claims directly, so a claim from
tonight's book can point at a paragraph written years ago.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone

import numpy as np
import structlog

from distiller.config import Config
from distiller.config import load as load_config

log = structlog.get_logger()

_model = None  # loaded once per process, not per node — first load is the ~10s cost


def _get_model(config: Config):
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer

        log.info("nodes.loading_embedding_model", model=config.embeddings.model)
        _model = SentenceTransformer(config.embeddings.model, device=config.embeddings.device)
    return _model


def embed(texts: list[str], config: Config | None = None) -> np.ndarray:
    config = config or load_config()
    model = _get_model(config)
    vecs = model.encode(
        texts,
        batch_size=config.embeddings.batch_size,
        convert_to_numpy=True,
        normalize_embeddings=True,  # so cosine similarity is a plain dot product
    )
    return vecs.astype(np.float32)


def embed_one(text: str, config: Config | None = None) -> np.ndarray:
    return embed([text], config=config)[0]


def content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


# Entity extraction — heuristic only, same spirit as chunk.py's section_kind
# and verify.py's finite-verb detector: a capitalized-run extractor, not a
# real NER model. Lives here (not link.py) because it runs at registration
# time, and link.py already depends on this module.
_ENTITY_RE = re.compile(r"\b[A-Z][a-zA-Z.]*(?:\s+[A-Z][a-zA-Z.]*)*\b")


def extract_entities(text: str) -> set[str]:
    words = text.split()
    if words:
        words[0] = words[0].lower()  # sentence-initial capitalization isn't an entity signal
    adjusted = " ".join(words)
    return {m.strip() for m in _ENTITY_RE.findall(adjusted) if len(m.strip()) > 2}


def index_entities(conn, node_id: str, text: str) -> None:
    entities = extract_entities(text)
    if not entities:
        return
    conn.execute("BEGIN")
    try:
        for entity in entities:
            conn.execute(
                "INSERT OR IGNORE INTO entities (entity, node_id) VALUES (?, ?)", (entity, node_id)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def load_embedding(row) -> np.ndarray:
    return np.frombuffer(row["embedding"], dtype=np.float32)


def cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))  # both vectors are normalized at embed time


def register_node(
    conn,
    text: str,
    kind: str,
    origin: str,
    source_ref: str | None,
    *,
    doc_type: str | None = None,
    evidence_tier: str | None = None,
    config: Config | None = None,
) -> str:
    """Insert a new node, skipping (and returning the existing id) if a
    node with this content_hash already exists for this origin."""
    config = config or load_config()
    h = content_hash(text)

    existing = conn.execute(
        "SELECT node_id FROM nodes WHERE content_hash = ? AND origin = ?", (h, origin)
    ).fetchone()
    if existing:
        return existing["node_id"]

    node_id = str(uuid.uuid4())
    vec = embed_one(text, config=config)

    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO nodes
                (node_id, kind, text, embedding, origin, source_ref, doc_type,
                 evidence_tier, indexed_at, content_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                kind,
                text,
                vec.tobytes(),
                origin,
                source_ref,
                doc_type,
                evidence_tier,
                datetime.now(timezone.utc).isoformat(),
                h,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    index_entities(conn, node_id, text)
    return node_id


def nodes_stats(conn) -> dict:
    rows = conn.execute(
        "SELECT kind, origin, COUNT(*) AS n FROM nodes GROUP BY kind, origin"
    ).fetchall()
    return {f"{r['kind']}/{r['origin']}": r["n"] for r in rows}
