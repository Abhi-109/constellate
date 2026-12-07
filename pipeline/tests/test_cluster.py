"""Tests for Constellate Stage 3 cluster — pure logic only.

No network, no database, no UMAP/HDBSCAN: the heavy libraries are never
loaded here. Focus is on the two pieces of real logic — stable topic matching
and c-TF-IDF keyword labelling — plus their small helpers.
"""

from __future__ import annotations

import math

import pytest

from pipeline.cluster import (
    ClusterInfo,
    DEFAULT_MIN_SAMPLES,
    DEFAULT_SPLIT_THRESHOLD,
    EMBEDDING_DIM,
    UMAP_N_NEIGHBORS,
    cluster_papers,
    compute_cluster_keywords,
    cosine_similarity,
    compute_cluster_keywords,
    format_preview,
    generate_topic_name,
    group_by_label,
    match_topics,
    main,
    mean_vector,
    parse_args,
    parse_vector,
    slugify,
    split_cluster,
    split_oversized_clusters,
    unique_slug,
)


# ---------------------------------------------------------------------------
# Vector helpers
# ---------------------------------------------------------------------------


def test_parse_vector_from_postgrest_string() -> None:
    # PostgREST returns pgvector as a string like "[0.1,0.2]".
    assert parse_vector("[0.1,0.2,-0.3]") == [0.1, 0.2, -0.3]


def test_parse_vector_from_list_and_none() -> None:
    assert parse_vector([1, 2.5]) == [1.0, 2.5]
    assert parse_vector(None) == []


def test_cosine_similarity_identical_is_one() -> None:
    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_cosine_similarity_orthogonal_is_zero() -> None:
    assert cosine_similarity([1.0, 0.0], [0.0, 5.0]) == pytest.approx(0.0)


def test_cosine_similarity_is_scale_invariant() -> None:
    # Embeddings are compared by direction, not magnitude.
    assert cosine_similarity([1.0, 1.0], [10.0, 10.0]) == pytest.approx(1.0)


def test_cosine_similarity_handles_mismatch_and_zero_vector() -> None:
    assert cosine_similarity([1.0, 2.0], [1.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0


def test_mean_vector_averages_element_wise() -> None:
    assert mean_vector([[1.0, 2.0], [3.0, 4.0]]) == [2.0, 3.0]


def test_mean_vector_rejects_empty_and_ragged_input() -> None:
    with pytest.raises(ValueError):
        mean_vector([])
    with pytest.raises(ValueError):
        mean_vector([[1.0], [1.0, 2.0]])


def test_mean_vector_rounds_to_vector_precision() -> None:
    result = mean_vector([[0.123456789, 1.0], [0.0, 1.0]])
    assert result[0] == 0.0617284  # rounded to 7 decimals
    assert result[1] == 1.0


# ---------------------------------------------------------------------------
# Slugs
# ---------------------------------------------------------------------------


def test_slugify_makes_url_safe_text() -> None:
    assert slugify("Diffusion Models, Image Synthesis!") == "diffusion-models-image-synthesis"


def test_slugify_falls_back_when_nothing_alnum() -> None:
    assert slugify("!!!") == "topic"
    assert slugify("") == "topic"


def test_unique_slug_appends_suffix_on_collision() -> None:
    taken: set[str] = set()
    assert unique_slug("diffusion", taken) == "diffusion"
    assert unique_slug("diffusion", taken) == "diffusion-2"
    assert unique_slug("diffusion", taken) == "diffusion-3"
    assert unique_slug("other", taken) == "other"


# ---------------------------------------------------------------------------
# Grouping + names
# ---------------------------------------------------------------------------


def test_group_by_label_excludes_noise() -> None:
    groups = group_by_label([-1, 0, 1, 0, -1])
    assert groups == {0: [1, 3], 1: [2]}


def test_group_by_label_empty_when_all_noise() -> None:
    assert group_by_label([-1, -1, -1]) == {}


def test_generate_topic_name_joins_terms() -> None:
    assert generate_topic_name(["diffusion", "models"]) == "diffusion, models"


def test_generate_topic_name_handles_no_terms() -> None:
    assert generate_topic_name([]) == "unlabelled topic"


# ---------------------------------------------------------------------------
# Keyword labelling (c-TF-IDF)
# ---------------------------------------------------------------------------


def test_keywords_are_cluster_specific() -> None:
    clusters = [
        ["diffusion model generates image synthesis"] * 3
        + ["score matching denoising"] * 2,
        ["transformer attention token"] * 3
        + ["recurrent sequence model"] * 2,
    ]
    keywords = compute_cluster_keywords(clusters, top_n=4)

    assert len(keywords) == 2
    # Each cluster's label comes from its own vocabulary...
    assert "diffusion" in keywords[0]
    assert "transformer" in keywords[1]
    # ...and never leaks in from the other cluster.
    assert "transformer" not in keywords[0]
    assert "diffusion" not in keywords[1]


def test_distinctive_term_outranks_shared_term() -> None:
    # "model" appears in BOTH clusters; "denoising" only in cluster 0. At equal
    # term frequency the rarer-across-clusters term must win on IDF.
    clusters = [
        ["model denoising"] * 3,
        ["model attention"] * 3,
    ]
    keywords = compute_cluster_keywords(clusters, top_n=3)

    assert keywords[0][0] == "denoising"
    assert "model" in keywords[0]          # still present, just ranked lower
    assert keywords[1][0] == "attention"


def test_top_n_limits_keyword_count() -> None:
    clusters = [
        ["alpha beta gamma delta epsilon"] * 3,
        ["zeta eta theta"] * 3,
    ]
    keywords = compute_cluster_keywords(clusters, top_n=2)
    assert all(len(cluster_keywords) <= 2 for cluster_keywords in keywords)


def test_empty_cluster_yields_no_keywords() -> None:
    keywords = compute_cluster_keywords([["diffusion model"], []], top_n=3)
    assert keywords[0]                     # has usable terms
    assert keywords[1] == []               # empty cluster contributes nothing


def test_returns_one_list_per_cluster() -> None:
    clusters = [["one two three"], ["four five"], ["six"]]
    keywords = compute_cluster_keywords(clusters, top_n=5)
    assert len(keywords) == len(clusters)
    assert all(isinstance(item, list) for item in keywords)


def test_stopwords_and_numbers_are_not_keywords() -> None:
    keywords = compute_cluster_keywords(
        [["the and of diffusion 12345 model"] * 3], top_n=5
    )[0]
    assert "the" not in keywords
    assert "and" not in keywords
    assert "12345" not in keywords          # must start with a letter
    assert "diffusion" in keywords


# ---------------------------------------------------------------------------
# Stable topic matching
# ---------------------------------------------------------------------------


def test_match_adopts_similar_existing_topic() -> None:
    existing = [{"id": 7, "centroid": [1.0, 0.0, 0.0]}]
    matches = match_topics([[0.99, 0.1, 0.0]], existing, threshold=0.6)
    assert matches == {0: 7}


def test_no_match_below_threshold() -> None:
    existing = [{"id": 7, "centroid": [1.0, 0.0, 0.0]}]
    matches = match_topics([[0.0, 1.0, 0.0]], existing, threshold=0.6)
    assert matches == {}


def test_greedy_assigns_each_existing_topic_once() -> None:
    existing = [
        {"id": 1, "centroid": [1.0, 0.0]},
        {"id": 2, "centroid": [0.0, 1.0]},
    ]
    # Both new clusters are closest to topic 1; only the better match gets it.
    matches = match_topics([[1.0, 0.0], [0.99, 0.14]], existing, threshold=0.6)
    assert matches == {0: 1}
    # No topic id is ever handed out twice.
    assert len(set(matches.values())) == len(matches)


def test_no_existing_topics_means_no_matches() -> None:
    assert match_topics([[1.0, 0.0]], [], threshold=0.1) == {}


def test_topic_without_centroid_is_skipped() -> None:
    existing = [{"id": 3, "centroid": None}]
    assert match_topics([[1.0, 0.0]], existing, threshold=0.0) == {}


def test_match_is_deterministic_across_runs() -> None:
    existing = [
        {"id": 1, "centroid": [1.0, 0.0]},
        {"id": 2, "centroid": [0.9, 0.1]},
    ]
    new = [[1.0, 0.0], [0.95, 0.05]]
    first = match_topics(new, existing, threshold=0.5)
    second = match_topics(new, existing, threshold=0.5)
    assert first == second


def test_malformed_centroid_causes_no_crash() -> None:
    # A stored centroid of the wrong length must simply fail to match.
    existing = [{"id": 9, "centroid": [1.0, 0.0]}]
    assert match_topics([[1.0, 0.0, 0.0]], existing, threshold=0.0) == {}


# ---------------------------------------------------------------------------
# Preview report
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# CLI flags: --min-samples / --umap-neighbors
# ---------------------------------------------------------------------------


def test_cli_defaults_match_previous_behaviour() -> None:
    args = parse_args([])

    assert args.min_samples is DEFAULT_MIN_SAMPLES is None   # HDBSCAN default
    assert args.umap_neighbors == UMAP_N_NEIGHBORS            # 15, unchanged


def test_cli_accepts_min_samples_and_umap_neighbors() -> None:
    args = parse_args(["--min-samples", "3", "--umap-neighbors", "25"])

    assert args.min_samples == 3
    assert args.umap_neighbors == 25


def test_main_rejects_nonpositive_min_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_db() -> None:
        raise AssertionError("validation must happen before the DB client is built")

    monkeypatch.setattr("pipeline.cluster.create_supabase_client", _no_db)

    assert main(["--min-samples", "0"]) == 1


def test_cli_split_threshold_default_and_override() -> None:
    assert parse_args([]).split_threshold == DEFAULT_SPLIT_THRESHOLD == 250
    assert parse_args(["--split-threshold", "0"]).split_threshold == 0


def test_main_rejects_negative_split_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_db() -> None:
        raise AssertionError("validation must happen before the DB client is built")

    monkeypatch.setattr("pipeline.cluster.create_supabase_client", _no_db)

    assert main(["--split-threshold", "-1"]) == 1


def test_main_rejects_too_few_umap_neighbors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_db() -> None:
        raise AssertionError("validation must happen before the DB client is built")

    monkeypatch.setattr("pipeline.cluster.create_supabase_client", _no_db)

    assert main(["--umap-neighbors", "1"]) == 1


def _fake_papers(n: int) -> list[dict]:
    return [
        {
            "id": f"p{i}",
            "title": f"paper {i} about widgets and gadgets",
            "abstract": f"we study gadget {i} with a widget approach",
            "published_at": "2026-12-01T00:00:00+00:00",
            "url": f"https://example.org/{i}",
            "embedding": [float(i + 1)] + [0.1] * (EMBEDDING_DIM - 1),
        }
        for i in range(n)
    ]


def test_cluster_papers_passes_min_samples_and_neighbors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The new flags must reach HDBSCAN and both UMAP reductions."""
    import sys
    import types

    import numpy as np

    captured: dict[str, object] = {"umap_neighbors": [], "hdbscan": None}

    class FakeUMAP:
        def __init__(self, **kwargs: object) -> None:
            captured["umap_neighbors"].append(kwargs.get("n_neighbors"))

        def fit_transform(self, matrix):
            return np.zeros((len(matrix), 2), dtype=np.float32)

    class FakeHDBSCAN:
        def __init__(self, **kwargs: object) -> None:
            captured["hdbscan"] = kwargs

        def fit_predict(self, matrix):
            n = len(matrix)
            labels = np.full(n, -1, dtype=int)
            labels[: n // 2] = 0
            labels[n // 2 :] = 1
            return labels

    monkeypatch.setitem(sys.modules, "umap", types.SimpleNamespace(UMAP=FakeUMAP))
    monkeypatch.setitem(sys.modules, "hdbscan", types.SimpleNamespace(HDBSCAN=FakeHDBSCAN))

    papers = _fake_papers(20)
    monkeypatch.setattr("pipeline.cluster.fetch_papers", lambda _client: papers)
    monkeypatch.setattr("pipeline.cluster.fetch_topics", lambda _client: [])
    monkeypatch.setattr("pipeline.cluster.save_scatter_plot", lambda *a, **k: None)

    summary = cluster_papers(
        object(),
        min_cluster_size=10,
        min_samples=3,
        umap_neighbors=7,
        top_keywords=4,
        match_threshold=0.6,
        random_state=42,
        plot_path="unused.png",
        dry_run=True,
    )

    assert summary["clusters"] == 2
    assert captured["umap_neighbors"] == [7, 7]              # clustering + map reduction
    hdbscan_kwargs = captured["hdbscan"]
    assert hdbscan_kwargs["min_samples"] == 3
    assert hdbscan_kwargs["min_cluster_size"] == 10


def test_cluster_papers_default_leaves_hdbscan_min_samples_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    import numpy as np

    captured: dict[str, object] = {}

    class FakeUMAP:
        def __init__(self, **kwargs: object) -> None:
            pass

        def fit_transform(self, matrix):
            return np.zeros((len(matrix), 2), dtype=np.float32)

    class FakeHDBSCAN:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def fit_predict(self, matrix):
            labels = np.full(len(matrix), -1, dtype=int)
            labels[0] = 0
            return labels

    monkeypatch.setitem(sys.modules, "umap", types.SimpleNamespace(UMAP=FakeUMAP))
    monkeypatch.setitem(sys.modules, "hdbscan", types.SimpleNamespace(HDBSCAN=FakeHDBSCAN))
    monkeypatch.setattr("pipeline.cluster.fetch_papers", lambda _client: _fake_papers(20))
    monkeypatch.setattr("pipeline.cluster.fetch_topics", lambda _client: [])
    monkeypatch.setattr("pipeline.cluster.save_scatter_plot", lambda *a, **k: None)

    cluster_papers(
        object(),
        min_cluster_size=15,
        top_keywords=4,
        match_threshold=0.6,
        random_state=42,
        plot_path="unused.png",
        dry_run=True,
    )

    assert captured["min_samples"] is None  # HDBSCAN's own default


# ---------------------------------------------------------------------------
# Second-level split
# ---------------------------------------------------------------------------


def _three_sub_blobs(n_per: int = 100, dim: int = 16) -> "np.ndarray":
    import numpy as np

    rng = np.random.default_rng(0)
    centers = np.eye(3, dim) * 10.0
    return np.vstack(
        [centers[i] + rng.normal(0, 1.0, (n_per, dim)) for i in range(3)]
    )


def test_split_finds_three_subclusters() -> None:
    matrix = _three_sub_blobs()
    children, noise = split_cluster(matrix, list(range(len(matrix))), random_state=42)

    assert len(children) == 3
    assert all(len(child) >= 10 for child in children)
    assert sum(len(child) for child in children) + len(noise) == len(matrix)
    # The three sub-blobs are disjoint 100-point groups, so each lands whole.
    assert sorted(len(child) for child in children) == [100, 100, 100]


def test_single_blob_does_not_split(monkeypatch: pytest.MonkeyPatch) -> None:
    """One dense blob (one HDBSCAN label) is kept whole."""
    import sys
    import types

    import numpy as np

    class OneClusterHDBSCAN:
        def __init__(self, **kwargs: object) -> None:
            pass

        def fit_predict(self, matrix):
            return np.zeros(len(matrix), dtype=int)

    monkeypatch.setitem(
        sys.modules, "hdbscan", types.SimpleNamespace(HDBSCAN=OneClusterHDBSCAN)
    )

    matrix = np.random.default_rng(1).normal(0, 1, (300, 16))
    children, noise = split_cluster(matrix, list(range(len(matrix))), random_state=42)

    assert children == []       # caller keeps the parent untouched
    assert noise == []


def test_split_needs_enough_members() -> None:
    # Fewer than 2 * min_cluster_size papers cannot form two sub-clusters.
    matrix = _three_sub_blobs(n_per=2)
    assert split_cluster(matrix, list(range(len(matrix)))) == ([], [])


def test_split_oversized_replaces_parent_with_children(monkeypatch: pytest.MonkeyPatch) -> None:
    big = ClusterInfo(label=0, members=list(range(30)), centroid=[1.0])
    small = ClusterInfo(label=1, members=list(range(30, 35)), centroid=[2.0])
    papers = [
        {"title": f"widget gadget {i}", "abstract": "widgets and gadgets"}
        for i in range(35)
    ]

    monkeypatch.setattr(
        "pipeline.cluster.split_cluster",
        lambda vectors, members, **kw: ([list(range(20)), list(range(20, 27))], list(range(27, 30))),
    )

    clusters, records = split_oversized_clusters(
        [big, small],
        [[0.0]] * 35,
        papers,
        split_threshold=10,
        top_keywords=4,
        umap_neighbors=15,
        random_state=42,
        taken_slugs=set(),
    )

    assert len(records) == 1
    assert records[0] == {"label": 0, "size": 30, "children": [20, 7], "noise": 3}
    # residual parent (3 noise papers) + two children + the untouched small one
    assert len(clusters) == 4
    parent = clusters[0]
    assert sorted(parent.members) == [27, 28, 29]
    assert parent.name and parent.slug          # parent keeps a label
    child = clusters[1]
    assert child.parent is parent
    assert sorted(child.members) == list(range(20))
    assert clusters[-1] is small


def test_split_oversized_keeps_parent_when_no_split(monkeypatch: pytest.MonkeyPatch) -> None:
    big = ClusterInfo(label=0, members=list(range(30)), centroid=[1.0])
    monkeypatch.setattr(
        "pipeline.cluster.split_cluster", lambda vectors, members, **kw: ([], [])
    )

    clusters, records = split_oversized_clusters(
        [big],
        [[0.0]] * 30,
        [{"title": "t", "abstract": "a"}] * 30,
        split_threshold=10,
        top_keywords=4,
        umap_neighbors=15,
        random_state=42,
        taken_slugs=set(),
    )

    assert records == []
    assert clusters == [big]


def test_split_oversized_drops_emptied_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    big = ClusterInfo(label=0, members=list(range(20)), centroid=[1.0])
    monkeypatch.setattr(
        "pipeline.cluster.split_cluster",
        lambda vectors, members, **kw: ([list(range(10)), list(range(10, 20))], []),
    )

    clusters, records = split_oversized_clusters(
        [big],
        [[0.0]] * 20,
        [{"title": "t", "abstract": "a"}] * 20,
        split_threshold=10,
        top_keywords=4,
        umap_neighbors=15,
        random_state=42,
        taken_slugs=set(),
    )

    assert records[0]["noise"] == 0
    assert len(clusters) == 2 and all(c.parent is big for c in clusters)


# ---------------------------------------------------------------------------
# Keyword document-frequency filter
# ---------------------------------------------------------------------------


def test_keywords_drop_terms_seen_in_too_few_papers() -> None:
    # "platonic" appears in one paper only; "widget" in five of six.
    docs = ["platonic widget"] + ["widget gadget"] * 5
    keywords = compute_cluster_keywords([docs], top_n=4, min_paper_df=5)[0]

    assert "platonic" not in keywords
    assert "widget" in keywords


def test_keywords_keep_terms_when_cluster_is_too_small_for_filter() -> None:
    keywords = compute_cluster_keywords([["platonic widget", "vira clue"]], min_paper_df=5)[0]

    assert keywords   # fallback rather than an unnameable tiny cluster


def test_format_preview_counts_noise_and_clusters() -> None:
    clusters = [
        ClusterInfo(label=0, members=[0, 1, 2], centroid=[0.0], keywords=["a", "b"]),
        ClusterInfo(label=1, members=[3, 4], centroid=[0.0], keywords=["c"]),
    ]
    report = format_preview(7, clusters, n_noise=2, n_matched=1, plot_path="p.png", dry_run=True)

    assert "papers: 7" in report
    assert "clusters: 2" in report
    assert "unclustered (noise): 2" in report
    assert "28.6%" in report               # 2/7
    assert "matched" in report and "new" in report
    assert "a, b" in report                # keywords shown
    assert "no database writes" in report  # dry-run wording


def test_format_preview_reports_splits() -> None:
    parent = ClusterInfo(label=0, members=[0, 1], centroid=[0.0], keywords=["p"])
    child_a = ClusterInfo(label=0, members=[2], centroid=[0.0], keywords=["a"], parent=parent)
    child_b = ClusterInfo(label=0, members=[3], centroid=[0.0], keywords=["b"], parent=parent)
    report = format_preview(
        6, [parent, child_a, child_b], n_noise=2, n_matched=0,
        plot_path="p.png", dry_run=True,
        split_threshold=250,
        splits=[{"label": 0, "size": 400, "children": [120, 80], "noise": 17}],
    )

    assert "second-level split (clusters over 250 papers):" in report
    assert "#00 ( 400 papers) -> 2 children [120, 80]; 17 noise kept on parent" in report
