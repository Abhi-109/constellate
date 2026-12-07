"""Constellate — Stage 3: cluster papers into topics and place them on the map.

Loads every embedded paper, runs UMAP twice (10 dims for clustering, 2 dims for
map coordinates) with a fixed random_state so results are reproducible, clusters
the 10-dim output with HDBSCAN, and writes:

  * `topics` rows  — slug, keyword name, centroid, paper_count, timestamps
  * `papers.topic_id` — which constellation each paper belongs to
  * `papers.map_x` / `map_y` — 2-dim star-map coordinates

Noise points (HDBSCAN label -1) are treated as "unclustered": they keep map
coordinates but get `topic_id = NULL`.

Topic identity is stable across runs: new clusters are matched to existing
topics by centroid cosine similarity, so a topic keeps its `id` week to week.

Usage:
    python -m pipeline.cluster --dry-run   # report + preview PNG, no DB writes
    python -m pipeline.cluster             # cluster and write to Supabase

Secrets (never hardcode): SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
from dotenv import load_dotenv

from pipeline.embed import EMBEDDING_DIM, chunked
from pipeline.ingest import create_supabase_client
from pipeline.naming import keywords_hash

logger = logging.getLogger("constellate.cluster")

# --- UMAP / HDBSCAN configuration -----------------------------------------
CLUSTER_DIM = 10                   # UMAP dims fed into HDBSCAN
MAP_DIM = 2                         # UMAP dims stored as map_x / map_y
RANDOM_STATE = 42                   # fixed so runs are reproducible
UMAP_N_NEIGHBORS = 15
UMAP_MIN_DIST = 0.1
UMAP_METRIC = "cosine"              # embeddings are compared by cosine elsewhere
DEFAULT_MIN_CLUSTER_SIZE = 15
# None leaves HDBSCAN's own default in place (min_samples = min_cluster_size).
DEFAULT_MIN_SAMPLES: int | None = None

# --- Second-level split ----------------------------------------------------
# A topic with more papers than this is re-clustered on its own embeddings so
# broad "everything about X" blobs break into their real sub-topics.
DEFAULT_SPLIT_THRESHOLD = 250
SPLIT_MIN_CLUSTER_SIZE = 10         # HDBSCAN settings for a sub-run
SPLIT_MIN_SAMPLES = 3

# --- Keyword quality -------------------------------------------------------
# A term must appear in at least this many papers of a cluster to be used: it
# keeps one-paper acronyms out of topic names.
DEFAULT_MIN_TERM_PAPERS = 5

# --- Labelling / matching --------------------------------------------------
DEFAULT_TOP_KEYWORDS = 4            # terms in the auto-generated topic name
DEFAULT_MATCH_THRESHOLD = 0.6       # cosine sim to adopt an existing topic id
MIN_PAPERS = 10                     # below this, clustering is meaningless

# --- Writes ----------------------------------------------------------------
VECTOR_DECIMALS = 7                 # centroid precision (matches embed.py)
MAP_DECIMALS = 6                    # map coordinate precision
PAPER_WRITE_BATCH = 500
FETCH_PAGE_SIZE = 1000              # PostgREST default row cap
DEFAULT_PLOT_PATH = "docs/assets/cluster_preview.png"

_TOKEN_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit tested)
# ---------------------------------------------------------------------------


def parse_vector(value: Any) -> list[float]:
    """Decode a pgvector value from PostgREST into floats.

    PostgREST returns `vector` columns as a string like `'[0.1,0.2,...]'`;
    some paths hand back an already-decoded list. Both are accepted.
    """
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value)
    return [float(v) for v in value]


def slugify(text: str) -> str:
    """URL-safe slug; falls back to 'topic' when nothing alnum survives."""
    slug = _TOKEN_RE.sub("-", text.lower()).strip("-")
    return slug or "topic"


def unique_slug(base: str, taken: set[str]) -> str:
    """Return `base` (or `base-2`, `base-3`, ...) not already in `taken`.

    Adds the result to `taken` so successive calls never collide.
    """
    slug = base
    suffix = 2
    while slug in taken:
        slug = f"{base}-{suffix}"
        suffix += 1
    taken.add(slug)
    return slug


def mean_vector(vectors: Sequence[Sequence[float]]) -> list[float]:
    """Element-wise mean of equal-length vectors (the topic centroid)."""
    if not vectors:
        raise ValueError("mean_vector requires at least one vector")
    dim = len(vectors[0])
    totals = [0.0] * dim
    for vector in vectors:
        if len(vector) != dim:
            raise ValueError("all vectors must share the same dimension")
        for i, value in enumerate(vector):
            totals[i] += float(value)
    count = len(vectors)
    return [round(total / count, VECTOR_DECIMALS) for total in totals]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity in [0, 1] for non-negative-ish embedding space.

    Returns 0.0 for a dimension mismatch or a zero vector (never raises), so
    a malformed stored centroid simply fails to match.
    """
    if len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += float(x) * float(y)
        norm_a += float(x) * float(x)
        norm_b += float(y) * float(y)
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / math.sqrt(norm_a * norm_b)


def compute_cluster_keywords(
    clusters: Sequence[Sequence[str]],
    top_n: int = DEFAULT_TOP_KEYWORDS,
    min_paper_df: int = DEFAULT_MIN_TERM_PAPERS,
) -> list[list[str]]:
    """Class-based TF-IDF (c-TF-IDF) keywords for each cluster.

    Every cluster's documents are concatenated into one "class document" and
    TF-IDF is computed *across* clusters, so a term that is frequent inside one
    cluster but rare elsewhere ranks highest (the approach BERTopic uses).
    `sublinear_tf` damps runaway term counts, so a word like "model" that
    appears in every cluster cannot crowd out a distinctive term.

    `min_paper_df` drops terms that appear in fewer than that many papers of
    the cluster, so a single-paper acronym cannot name a 300-paper topic. A
    cluster too small to satisfy the filter falls back to its unfiltered
    ranking rather than losing its name.

    Returns one list of up to `top_n` terms per cluster, in input order; a
    cluster whose text yields no usable terms gets an empty list.
    """
    from sklearn.feature_extraction.text import TfidfVectorizer

    if not clusters:
        return []
    documents = [" ".join(docs).strip() for docs in clusters]
    if all(not document for document in documents):
        return [[] for _ in clusters]

    vectorizer = TfidfVectorizer(
        sublinear_tf=True,
        stop_words="english",
        lowercase=True,
        token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9]+\b",  # starts with a letter
    )
    try:
        matrix = vectorizer.fit_transform(documents)
    except ValueError:
        # Empty vocabulary: every token was a stopword, number or too short.
        return [[] for _ in clusters]

    terms = vectorizer.get_feature_names_out()
    # Same tokenisation as the vectoriser, so document frequency counts the
    # terms exactly as TF-IDF sees them (stopwords already removed).
    analyzer = vectorizer.build_analyzer()
    results: list[list[str]] = []
    for row in range(matrix.shape[0]):
        scores = matrix[row].toarray().ravel()
        ranked = sorted(
            ((terms[i], float(scores[i])) for i in range(len(terms)) if scores[i] > 0),
            key=lambda kv: (-kv[1], kv[0]),
        )
        if min_paper_df > 1:
            document_freq: Counter[str] = Counter()
            for document in clusters[row]:
                document_freq.update(set(analyzer(document)))
            kept = [
                term for term, _ in ranked
                if document_freq.get(term, 0) >= min_paper_df
            ]
            if not kept:
                # Cluster too small to meet the filter: keep its best terms.
                kept = [term for term, _ in ranked]
            results.append(kept[:top_n])
        else:
            results.append([term for term, _ in ranked[:top_n]])
    return results


def generate_topic_name(terms: Sequence[str]) -> str:
    """Turn keyword terms into a human-readable topic name.

    LLM NAMING HOOK (Stage 4 / Stage 6): replace the body of this function
    with a Gemini/Groq call that turns `terms` (plus a few representative
    titles) into a short natural-language name, e.g. "Diffusion Models for
    Image Synthesis". Keep the `(terms) -> str` signature so `cluster.py` and
    its callers stay unchanged when the LLM lands.
    """
    return ", ".join(terms) if terms else "unlabelled topic"


def split_cluster(
    vectors: Sequence[Sequence[float]],
    members: Sequence[int],
    *,
    min_cluster_size: int = SPLIT_MIN_CLUSTER_SIZE,
    min_samples: int | None = SPLIT_MIN_SAMPLES,
    umap_neighbors: int = UMAP_N_NEIGHBORS,
    random_state: int = RANDOM_STATE,
) -> tuple[list[list[int]], list[int]]:
    """Re-cluster one oversized topic on its own embeddings.

    Runs a fresh UMAP (CLUSTER_DIM) + HDBSCAN over just `members` (indices into
    `vectors`). Returns `(children, noise)`, both lists of original indices:

    - `children` holds at least two sub-clusters when the split succeeded, and
      is empty when the topic is really one blob (the caller keeps the parent).
    - `noise` are the papers the sub-run could not place; the caller re-attaches
      them to the parent topic. It is only meaningful when `children` is set.

    `min_cluster_size`/`min_samples`/`random_state` are fixed by default so a
    weekly run gives the same split for the same papers.
    """
    import hdbscan
    import umap

    member_list = [int(i) for i in members]
    # Two clusters need at least 2 * min_cluster_size papers.
    if len(member_list) < max(2, 2 * min_cluster_size):
        return [], []

    sub = np.asarray([vectors[i] for i in member_list], dtype=np.float32)
    n_neighbors = max(2, min(umap_neighbors, len(member_list) - 1))
    reduced = umap.UMAP(
        n_components=CLUSTER_DIM,
        n_neighbors=n_neighbors,
        min_dist=UMAP_MIN_DIST,
        metric=UMAP_METRIC,
        random_state=random_state,
    ).fit_transform(sub)

    labels = hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        metric="euclidean",
        cluster_selection_method="eom",
    ).fit_predict(reduced)
    labels = np.asarray(labels, dtype=int)

    groups = group_by_label(labels.tolist())
    if len(groups) < 2:
        return [], []

    children = [
        [member_list[i] for i in sorted(groups[label])] for label in sorted(groups)
    ]
    noise = [member_list[i] for i, label in enumerate(labels) if int(label) == -1]
    return children, noise


def group_by_label(labels: Sequence[int]) -> dict[int, list[int]]:
    """Map each non-noise HDBSCAN label to the indices of its member papers.

    Noise (label -1) is excluded: those papers are "unclustered" but still get
    map coordinates.
    """
    groups: dict[int, list[int]] = {}
    for index, label in enumerate(labels):
        if int(label) == -1:
            continue
        groups.setdefault(int(label), []).append(index)
    return groups


def match_topics(
    new_centroids: Sequence[Sequence[float]],
    existing_topics: Sequence[Mapping[str, Any]],
    threshold: float = DEFAULT_MATCH_THRESHOLD,
) -> dict[int, int]:
    """Match new cluster centroids to existing topics by cosine similarity.

    This is what keeps topic IDs stable week to week: a re-run that finds a
    similar cluster adopts the existing `topics.id` instead of minting a new
    one. Greedy over pairs sorted by similarity (desc), so each existing topic
    and each new cluster is used at most once and the best matches win.

    Returns `{new_cluster_index: existing_topic_id}` for matches at or above
    `threshold`; unmatched clusters are simply absent (they become new topics).
    """
    pairs: list[tuple[float, int, int]] = []
    for index, centroid in enumerate(new_centroids):
        for topic in existing_topics:
            existing_centroid = topic.get("centroid")
            if not existing_centroid:
                continue
            # A stored centroid of the wrong length is malformed data: never
            # match it, whatever the threshold says.
            if len(existing_centroid) != len(centroid):
                continue
            similarity = cosine_similarity(centroid, existing_centroid)
            if similarity >= threshold:
                pairs.append((similarity, index, int(topic["id"])))

    # Best similarity first; tie-break on cluster index then topic id for a
    # deterministic result on every run.
    pairs.sort(key=lambda item: (-item[0], item[1], item[2]))

    used_clusters: set[int] = set()
    used_topics: set[int] = set()
    matches: dict[int, int] = {}
    for _, index, topic_id in pairs:
        if index in used_clusters or topic_id in used_topics:
            continue
        used_clusters.add(index)
        used_topics.add(topic_id)
        matches[index] = topic_id
    return matches


def format_preview(
    n_papers: int,
    clusters: Sequence["ClusterInfo"],
    n_noise: int,
    n_matched: int,
    plot_path: str,
    dry_run: bool,
    split_threshold: int | None = None,
    splits: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Human-readable summary printed by --dry-run (and after a real run)."""
    mode = "dry run — no database writes" if dry_run else "writing to Supabase"
    lines = [f"Constellate cluster preview ({mode})"]
    noise_pct = (100.0 * n_noise / n_papers) if n_papers else 0.0
    lines.append(
        f"papers: {n_papers} | clusters: {len(clusters)} | "
        f"unclustered (noise): {n_noise} ({noise_pct:.1f}%)"
    )
    if clusters:
        sizes = sorted(len(c.members) for c in clusters)
        lines.append(
            f"cluster sizes: min {sizes[0]} | median {sizes[len(sizes) // 2]} | "
            f"max {sizes[-1]}"
        )
        matched = sum(1 for c in clusters if c.matched)
        lines.append(
            f"topic matching: {matched} matched existing | "
            f"{len(clusters) - matched} new topics"
        )
        if splits:
            lines.append("")
            lines.append(
                f"second-level split (clusters over {split_threshold} papers):"
            )
            for record in splits:
                child_sizes = ", ".join(str(n) for n in record["children"])
                kept = record["noise"]
                tail = (
                    f"{kept} noise kept on parent" if kept else "parent emptied"
                )
                lines.append(
                    f"  #{record['label']:02d} ({record['size']:>4} papers) -> "
                    f"{len(record['children'])} children [{child_sizes}]; {tail}"
                )
        lines.append("")
        for position, cluster in enumerate(clusters):
            state = "matched" if cluster.matched else "new"
            lines.append(
                f"  #{position:02d} ({len(cluster.members):>4} papers, {state:>7}): "
                f"{', '.join(cluster.keywords) or '(no keywords)'}"
            )
    else:
        lines.append("no clusters found — every paper is unclustered")
    lines.append("")
    lines.append(f"preview plot: {plot_path}")
    return "\n".join(lines)


@dataclass
class ClusterInfo:
    """One cluster's results, from computation through to the DB write."""

    label: int                       # HDBSCAN label
    members: list[int]               # indices into the loaded papers
    centroid: list[float]            # mean of member embeddings (384-dim)
    keywords: list[str] = field(default_factory=list)
    name: str = ""
    slug: str = ""
    topic_id: int | None = None      # existing id, or filled in after insert
    matched: bool = False            # True when adopted from an existing topic
    parent: "ClusterInfo | None" = None  # set for children of a second-level split


# ---------------------------------------------------------------------------
# I/O: Supabase
# ---------------------------------------------------------------------------


def fetch_papers(client: Any) -> list[dict[str, Any]]:
    """Load every paper that has an embedding, paginated past the row cap.

    Fetches `title`/`published_at`/`url` because the write-back upsert must
    re-send those NOT NULL columns (see pipeline/embed.py), and `abstract`
    because it feeds the keyword labelling.
    """
    papers: list[dict[str, Any]] = []
    offset = 0
    while True:
        response = (
            client.table("papers")
            .select("id, title, abstract, published_at, url, embedding")
            .not_.is_("embedding", "null")
            .order("id", desc=False)
            .range(offset, offset + FETCH_PAGE_SIZE - 1)
            .execute()
        )
        page = response.data or []
        papers.extend(page)
        if len(page) < FETCH_PAGE_SIZE:
            break
        offset += FETCH_PAGE_SIZE
    return papers


def fetch_topics(client: Any) -> list[dict[str, Any]]:
    """Load all existing topics (for centroid matching and slug reuse)."""
    topics: list[dict[str, Any]] = []
    offset = 0
    while True:
        response = (
            client.table("topics")
            .select(
                "id, slug, name, description, centroid, paper_count, "
                "trend_score, first_seen_at, last_computed_at, created_at, "
                "keywords, keywords_hash, name_source, parent_topic_id"
            )
            .order("id", desc=False)
            .range(offset, offset + FETCH_PAGE_SIZE - 1)
            .execute()
        )
        page = response.data or []
        topics.extend(page)
        if len(page) < FETCH_PAGE_SIZE:
            break
        offset += FETCH_PAGE_SIZE
    return topics


def insert_topics(client: Any, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Insert new topic rows; returns them (with generated `id`) as stored."""
    if not rows:
        return []
    response = client.table("topics").insert(list(rows)).execute()
    return response.data or []


def update_topic(client: Any, topic_id: int, fields: Mapping[str, Any]) -> None:
    """PATCH a topic — only the given columns change, the rest are preserved."""
    client.table("topics").update(dict(fields)).eq("id", topic_id).execute()


def write_paper_assignments(
    client: Any, rows: Sequence[Mapping[str, Any]], batch_size: int = PAPER_WRITE_BATCH
) -> int:
    """Upsert papers with topic_id + map coordinates.

    The payload re-sends the NOT NULL columns (title, published_at, url) but
    deliberately omits `embedding`/`abstract`/etc. — an upsert only updates the
    columns present, so Stage 2's vectors and the paper text are preserved.
    """
    written = 0
    for chunk in chunked(list(rows), batch_size):
        client.table("papers").upsert(chunk, on_conflict="id").execute()
        written += len(chunk)
    return written


# ---------------------------------------------------------------------------
# Preview plot
# ---------------------------------------------------------------------------


def save_scatter_plot(
    coords: np.ndarray, labels: np.ndarray, path: str, n_topics: int
) -> None:
    """Render the 2-dim star-map preview to `path` (PNG).

    Noise points are grey; each topic gets its own colour so you can eyeball
    whether a cluster is tight or scattered. Headless-safe (Agg backend).
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    coords = np.asarray(coords, dtype=float)
    labels = np.asarray(labels, dtype=int)
    noise = labels == -1
    topic_labels = sorted(set(labels[~noise].tolist()))

    fig, ax = plt.subplots(figsize=(10, 8))
    if noise.any():
        ax.scatter(
            coords[noise, 0], coords[noise, 1],
            s=6, c="#c4c4c4", linewidths=0, alpha=0.7, label="unclustered",
        )
    cmap = plt.get_cmap("tab20")
    for i, label in enumerate(topic_labels):
        mask = labels == label
        ax.scatter(
            coords[mask, 0], coords[mask, 1],
            s=9, color=cmap(i % 20), linewidths=0, alpha=0.85,
        )
    ax.set_xlabel("map_x (UMAP 1)")
    ax.set_ylabel("map_y (UMAP 2)")
    ax.set_title(f"Constellate — star map ({n_topics} topics, grey = unclustered)")
    ax.legend(markerscale=2, fontsize=8, loc="best")

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(destination, dpi=150, bbox_inches="tight")
    plt.close(fig)
    logger.info("preview plot saved to %s", destination)


def split_oversized_clusters(
    clusters: Sequence[ClusterInfo],
    vectors: Sequence[Sequence[float]],
    papers: Sequence[Mapping[str, Any]],
    *,
    split_threshold: int,
    top_keywords: int,
    umap_neighbors: int,
    random_state: int,
    taken_slugs: set[str],
) -> tuple[list[ClusterInfo], list[dict[str, Any]]]:
    """Replace every topic larger than `split_threshold` with its sub-topics.

    A parent whose sub-run finds two or more sub-clusters is replaced by those
    children; papers the sub-run rejects as noise stay on the parent, which
    keeps the name it had for its full membership. A parent that stays whole
    (or loses every paper to children) is left alone / dropped respectively.

    Returns the new cluster list (children carry `parent` for the DB link) and
    one record per successful split for the preview report.
    """
    result: list[ClusterInfo] = []
    records: list[dict[str, Any]] = []

    for cluster in clusters:
        if len(cluster.members) <= split_threshold:
            result.append(cluster)
            continue

        children, noise = split_cluster(
            vectors,
            cluster.members,
            umap_neighbors=umap_neighbors,
            random_state=random_state,
        )
        if len(children) < 2:
            result.append(cluster)
            continue

        # Name the parent from all its papers *before* it sheds the children,
        # so a residual parent keeps its original label.
        documents = [
            f"{papers[i].get('title') or ''} {papers[i].get('abstract') or ''}".strip()
            for i in cluster.members
        ]
        cluster.keywords = compute_cluster_keywords([documents], top_n=top_keywords)[0]
        cluster.name = generate_topic_name(cluster.keywords)
        cluster.slug = unique_slug(slugify(cluster.name), taken_slugs)

        parent_size = len(cluster.members)
        if noise:
            cluster.members = sorted(noise)
            cluster.centroid = mean_vector([vectors[i] for i in cluster.members])
            result.append(cluster)

        for members in children:
            result.append(
                ClusterInfo(
                    label=cluster.label,
                    members=sorted(members),
                    centroid=mean_vector([vectors[i] for i in sorted(members)]),
                    parent=cluster,
                )
            )

        records.append(
            {
                "label": cluster.label,
                "size": parent_size,
                "children": [len(members) for members in children],
                "noise": len(noise),
            }
        )

    return result, records


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def cluster_papers(
    client: Any,
    *,
    min_cluster_size: int,
    min_samples: int | None = None,
    umap_neighbors: int = UMAP_N_NEIGHBORS,
    split_threshold: int = DEFAULT_SPLIT_THRESHOLD,
    top_keywords: int,
    match_threshold: float,
    random_state: int,
    plot_path: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Run the full Stage 3 pipeline. Returns a summary dict."""
    import hdbscan
    import umap

    started = time.monotonic()
    papers = fetch_papers(client)
    n_papers = len(papers)
    if n_papers < MIN_PAPERS:
        logger.warning(
            "only %d embedded papers (need >= %d) — nothing to cluster",
            n_papers,
            MIN_PAPERS,
        )
        return {"papers": n_papers, "clusters": 0, "noise": n_papers, "plotted": False}

    # Keep only well-formed 384-dim vectors.
    valid: list[dict[str, Any]] = []
    vectors: list[list[float]] = []
    for paper in papers:
        vector = parse_vector(paper.get("embedding"))
        if len(vector) != EMBEDDING_DIM:
            logger.warning(
                "paper %s has a %d-dim embedding (expected %d) — skipped",
                paper["id"], len(vector), EMBEDDING_DIM,
            )
            continue
        valid.append(paper)
        vectors.append(vector)
    papers = valid
    n_papers = len(papers)
    if n_papers < MIN_PAPERS:
        logger.warning("only %d usable embeddings — nothing to cluster", n_papers)
        return {"papers": n_papers, "clusters": 0, "noise": n_papers, "plotted": False}

    matrix = np.asarray(vectors, dtype=np.float32)
    logger.info("loaded %d embedded papers", n_papers)

    existing_topics = fetch_topics(client)
    existing_for_match = [
        {"id": topic["id"], "centroid": parse_vector(topic.get("centroid"))}
        for topic in existing_topics
    ]
    existing_slugs = {topic["slug"] for topic in existing_topics}

    n_neighbors = max(2, min(umap_neighbors, n_papers - 1))

    # (a) reduce to CLUSTER_DIM for HDBSCAN
    logger.info("UMAP -> %d dims for clustering (random_state=%d)", CLUSTER_DIM, random_state)
    embedding_10d = umap.UMAP(
        n_components=CLUSTER_DIM,
        n_neighbors=n_neighbors,
        min_dist=UMAP_MIN_DIST,
        metric=UMAP_METRIC,
        random_state=random_state,
    ).fit_transform(matrix)

    # (b) HDBSCAN on the 10-dim output; -1 = noise (unclustered, stays on map)
    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        metric="euclidean",
        cluster_selection_method="eom",
    )
    labels = clusterer.fit_predict(embedding_10d)
    labels = np.asarray(labels, dtype=int)

    # (c) reduce to MAP_DIM for the star-map coordinates
    logger.info("UMAP -> %d dims for map coordinates", MAP_DIM)
    coords_2d = umap.UMAP(
        n_components=MAP_DIM,
        n_neighbors=n_neighbors,
        min_dist=UMAP_MIN_DIST,
        metric=UMAP_METRIC,
        random_state=random_state,
    ).fit_transform(matrix)

    # --- group, centroid, split, label, match ------------------------------
    groups = group_by_label(labels.tolist())
    clusters: list[ClusterInfo] = []
    for label in sorted(groups):
        members = groups[label]
        clusters.append(
            ClusterInfo(
                label=label,
                members=members,
                centroid=mean_vector([vectors[i] for i in members]),
            )
        )

    taken_slugs = set(existing_slugs)
    split_records: list[dict[str, Any]] = []
    if split_threshold > 0:
        clusters, split_records = split_oversized_clusters(
            clusters,
            vectors,
            papers,
            split_threshold=split_threshold,
            top_keywords=top_keywords,
            umap_neighbors=umap_neighbors,
            random_state=random_state,
            taken_slugs=taken_slugs,
        )
        for record in split_records:
            logger.info(
                "split cluster #%d (%d papers) into %d children %s "
                "(%d noise kept on the parent)",
                record["label"], record["size"], len(record["children"]),
                record["children"], record["noise"],
            )

    # Keywords across all final clusters at once (c-TF-IDF needs the global
    # IDF); a parent frozen by a split keeps the name it already has.
    cluster_documents = [
        [f"{papers[i].get('title') or ''} {papers[i].get('abstract') or ''}".strip()
         for i in cluster.members]
        for cluster in clusters
    ]
    all_keywords = compute_cluster_keywords(cluster_documents, top_n=top_keywords)
    for position, cluster in enumerate(clusters):
        if cluster.keywords:
            continue
        cluster.keywords = all_keywords[position]
        cluster.name = generate_topic_name(cluster.keywords)
        cluster.slug = unique_slug(slugify(cluster.name), taken_slugs)

    matches = match_topics(
        [cluster.centroid for cluster in clusters],
        existing_for_match,
        threshold=match_threshold,
    )
    for position, cluster in enumerate(clusters):
        if position in matches:
            cluster.topic_id = matches[position]
            cluster.matched = True

    n_noise = int((labels == -1).sum())
    matched_ids = {c.topic_id for c in clusters if c.matched}

    # --- preview plot (written in both modes so you can eyeball a dry run) --
    # Colour by final topic so split children are visible as separate colours.
    display_labels = np.full(n_papers, -1, dtype=int)
    for position, cluster in enumerate(clusters):
        for index in cluster.members:
            display_labels[index] = position
    save_scatter_plot(coords_2d, display_labels, plot_path, len(clusters))

    report = format_preview(
        n_papers,
        clusters,
        n_noise,
        len(matches),
        plot_path,
        dry_run,
        split_threshold=split_threshold,
        splits=split_records,
    )

    if dry_run:
        logger.info("dry run complete\n%s", report)
        return {
            "papers": n_papers,
            "clusters": len(clusters),
            "noise": n_noise,
            "matched": len(matches),
            "splits": len(split_records),
            "plotted": True,
            "dry_run": True,
        }

    # --- write topics -------------------------------------------------------
    now = datetime.now(timezone.utc).isoformat()

    new_clusters = [c for c in clusters if not c.matched]
    # Parents before children: a child's parent_topic_id must already exist.
    new_parents = [c for c in new_clusters if c.parent is None]
    new_children = [c for c in new_clusters if c.parent is not None]

    def _insert_new(batch: Sequence[ClusterInfo]) -> None:
        if not batch:
            return
        insert_rows = [
            {
                "slug": cluster.slug,
                "name": cluster.name,
                "description": None,
                # The keyword label survives naming: Stage 4 overwrites `name`
                # with an LLM name and keeps this as `keywords`.
                "keywords": cluster.keywords,
                "keywords_hash": keywords_hash(cluster.keywords),
                "name_source": "keywords",
                "centroid": cluster.centroid,
                "paper_count": len(cluster.members),
                "trend_score": 0.0,
                "trend_label": None,
                "first_seen_at": now,
                "last_computed_at": now,
                "created_at": now,
                "parent_topic_id": (
                    cluster.parent.topic_id if cluster.parent is not None else None
                ),
            }
            for cluster in batch
        ]
        inserted = insert_topics(client, insert_rows)
        id_by_slug = {row["slug"]: row["id"] for row in inserted}
        for cluster in batch:
            cluster.topic_id = id_by_slug[cluster.slug]

    _insert_new(new_parents)
    _insert_new(new_children)
    if new_clusters:
        logger.info(
            "inserted %d new topics (%d parents, %d split children)",
            len(new_clusters), len(new_parents), len(new_children),
        )

    existing_by_id = {int(topic["id"]): topic for topic in existing_topics}
    for cluster in clusters:
        if cluster.matched:
            # Only these columns change; slug/trend_score/first_seen_at/
            # created_at/description are preserved by the PATCH.
            fields: dict[str, Any] = {
                "centroid": cluster.centroid,
                "paper_count": len(cluster.members),
                "keywords": cluster.keywords,
                "keywords_hash": keywords_hash(cluster.keywords),
                "last_computed_at": now,
            }
            # Never clobber an LLM name with the keyword label; Stage 4 owns it.
            existing = existing_by_id.get(cluster.topic_id, {})
            if existing.get("name_source") != "llm":
                fields["name"] = cluster.name
            update_topic(client, cluster.topic_id, fields)
    matched_count = sum(1 for c in clusters if c.matched)
    if matched_count:
        logger.info("updated %d matched topics", matched_count)

    # Existing topics that matched no cluster this run hold no papers now.
    orphans = [t for t in existing_topics if t["id"] not in matched_ids]
    for topic in orphans:
        update_topic(client, topic["id"], {"paper_count": 0, "last_computed_at": now})
    if orphans:
        logger.info("zeroed %d orphaned topics", len(orphans))

    # --- write paper assignments + map coordinates --------------------------
    position_of_paper = [-1] * n_papers
    for position, cluster in enumerate(clusters):
        for index in cluster.members:
            position_of_paper[index] = position
    paper_rows: list[dict[str, Any]] = []
    for index, paper in enumerate(papers):
        position = position_of_paper[index]
        topic_id: int | None = None
        if position >= 0:
            topic_id = clusters[position].topic_id
        paper_rows.append(
            {
                "id": paper["id"],
                "title": paper["title"],
                "published_at": paper["published_at"],
                "url": paper["url"],
                "topic_id": topic_id,
                "map_x": round(float(coords_2d[index][0]), MAP_DECIMALS),
                "map_y": round(float(coords_2d[index][1]), MAP_DECIMALS),
            }
        )
    written = write_paper_assignments(client, paper_rows)
    logger.info("assigned topics + coordinates to %d papers", written)

    elapsed = time.monotonic() - started
    logger.info("cluster complete in %.1fs\n%s", elapsed, report)
    return {
        "papers": n_papers,
        "clusters": len(clusters),
        "noise": n_noise,
        "matched": matched_count,
        "splits": len(split_records),
        "new_topics": len(new_clusters),
        "written": written,
        "plotted": True,
        "dry_run": False,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-cluster",
        description="Cluster embedded papers into topics and place them on the map.",
    )
    parser.add_argument(
        "--min-cluster-size",
        type=int,
        default=DEFAULT_MIN_CLUSTER_SIZE,
        metavar="N",
        help=f"smallest HDBSCAN cluster to keep (default: {DEFAULT_MIN_CLUSTER_SIZE})",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=DEFAULT_MIN_SAMPLES,
        metavar="N",
        help=(
            "HDBSCAN min_samples: points needed for a dense core (default: "
            "HDBSCAN's own default, i.e. equal to --min-cluster-size)"
        ),
    )
    parser.add_argument(
        "--umap-neighbors",
        type=int,
        default=UMAP_N_NEIGHBORS,
        metavar="N",
        help=f"UMAP n_neighbors for both reductions (default: {UMAP_N_NEIGHBORS})",
    )
    parser.add_argument(
        "--top-keywords",
        type=int,
        default=DEFAULT_TOP_KEYWORDS,
        metavar="N",
        help=f"terms per auto-generated topic name (default: {DEFAULT_TOP_KEYWORDS})",
    )
    parser.add_argument(
        "--match-threshold",
        type=float,
        default=DEFAULT_MATCH_THRESHOLD,
        metavar="F",
        help=(
            "min cosine similarity to adopt an existing topic id "
            f"(default: {DEFAULT_MATCH_THRESHOLD})"
        ),
    )
    parser.add_argument(
        "--split-threshold",
        type=int,
        default=DEFAULT_SPLIT_THRESHOLD,
        metavar="N",
        help=(
            "re-cluster any topic with more than N papers into sub-topics "
            f"(default: {DEFAULT_SPLIT_THRESHOLD}; 0 disables the split)"
        ),
    )
    parser.add_argument(
        "--random-state",
        type=int,
        default=RANDOM_STATE,
        metavar="N",
        help=f"UMAP seed for reproducible results (default: {RANDOM_STATE})",
    )
    parser.add_argument(
        "--plot",
        default=DEFAULT_PLOT_PATH,
        metavar="PATH",
        help=f"where to save the preview PNG (default: {DEFAULT_PLOT_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="compute and report + save the preview, but write nothing to the database",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="logging verbosity (default: INFO)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.min_cluster_size < 2:
        logger.error("--min-cluster-size must be >= 2")
        return 1
    if args.min_samples is not None and args.min_samples < 1:
        logger.error("--min-samples must be >= 1 (or omitted for the HDBSCAN default)")
        return 1
    if args.umap_neighbors < 2:
        logger.error("--umap-neighbors must be >= 2")
        return 1
    if args.split_threshold < 0:
        logger.error("--split-threshold must be >= 0 (0 disables the split)")
        return 1
    if args.top_keywords < 1:
        logger.error("--top-keywords must be >= 1")
        return 1
    if not 0.0 <= args.match_threshold <= 1.0:
        logger.error("--match-threshold must be between 0 and 1")
        return 1

    try:
        client = create_supabase_client()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    logger.info(
        "Constellate cluster | min_cluster_size=%d min_samples=%s "
        "umap_neighbors=%d split_threshold=%d top_keywords=%d "
        "match_threshold=%s random_state=%d dry_run=%s",
        args.min_cluster_size, args.min_samples, args.umap_neighbors,
        args.split_threshold, args.top_keywords, args.match_threshold,
        args.random_state, args.dry_run,
    )

    try:
        cluster_papers(
            client,
            min_cluster_size=args.min_cluster_size,
            min_samples=args.min_samples,
            umap_neighbors=args.umap_neighbors,
            split_threshold=args.split_threshold,
            top_keywords=args.top_keywords,
            match_threshold=args.match_threshold,
            random_state=args.random_state,
            plot_path=args.plot,
            dry_run=args.dry_run,
        )
    except Exception:
        logger.exception("clustering run failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
