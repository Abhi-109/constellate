"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { Filters, type FiltersValue } from "@/components/filters";
import { Header } from "@/components/header";
import { PaperPanel, TopicPanel, TrendingPanel } from "@/components/panels";
import { SearchBox } from "@/components/search-box";
import { StarMap, type StarMapHandle } from "@/components/star-map";
import { fetchPaper, loadMapData } from "@/lib/data";
import { formatNumber } from "@/lib/format";
import {
  distinctCategories,
  filterPoints,
  lastUpdated as newestPublished,
  topicCentroids,
  trending as buildTrending,
} from "@/lib/stars";
import type { MapData, PaperRow, SearchResult } from "@/lib/types";

type View = "trending" | "topic" | "paper";

export default function HomePage() {
  const [data, setData] = useState<MapData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [retryKey, setRetryKey] = useState(0);

  const [filters, setFilters] = useState<FiltersValue>({
    days: null,
    categories: new Set<string>(),
  });
  const [twinkle, setTwinkle] = useState(true);
  const [reducedMotion, setReducedMotion] = useState(false);

  const [view, setView] = useState<View>("trending");
  const [selectedTopicId, setSelectedTopicId] = useState<number | null>(null);
  const [selectedPaper, setSelectedPaper] = useState<PaperRow | null>(null);
  const [paperLoading, setPaperLoading] = useState(false);
  const [paperError, setPaperError] = useState<string | null>(null);

  const mapRef = useRef<StarMapHandle>(null);
  const nowRef = useRef(Date.now());

  // --- load ---------------------------------------------------------------
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    loadMapData()
      .then((loaded) => {
        if (cancelled) return;
        setData(loaded);
        setLoading(false);
      })
      .catch((caught: unknown) => {
        if (cancelled) return;
        setError(caught instanceof Error ? caught.message : String(caught));
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [retryKey]);

  // --- reduced motion -----------------------------------------------------
  useEffect(() => {
    const query = window.matchMedia("(prefers-reduced-motion: reduce)");
    const apply = () => {
      setReducedMotion(query.matches);
      if (query.matches) setTwinkle(false);
    };
    apply();
    query.addEventListener("change", apply);
    return () => query.removeEventListener("change", apply);
  }, []);

  // --- derived data -------------------------------------------------------
  const updated = useMemo(
    () => (data ? newestPublished(data.points) : null),
    [data],
  );
  const categories = useMemo(
    () => (data ? distinctCategories(data.points) : []),
    [data],
  );
  const visiblePoints = useMemo(
    () =>
      data
        ? filterPoints(data.points, {
            days: filters.days,
            categories: filters.categories,
            now: nowRef.current,
          })
        : [],
    [data, filters],
  );
  const centroids = useMemo(
    () => (data ? topicCentroids(data.points) : new Map()),
    [data],
  );
  const topicById = useMemo(
    () => new Map((data?.topics ?? []).map((topic) => [topic.id, topic])),
    [data],
  );
  const trending = useMemo(
    () => buildTrending(data?.topics ?? [], 8),
    [data],
  );
  const tooSmall = useMemo(
    () => (data?.topics ?? []).filter((topic) => topic.trend_label === "too small").length,
    [data],
  );
  const selectedTopic =
    selectedTopicId === null ? null : topicById.get(selectedTopicId) ?? null;
  const selectedPaperTopic =
    selectedPaper && selectedPaper.topic_id !== null
      ? topicById.get(selectedPaper.topic_id) ?? null
      : null;
  const latestForTopic = useMemo(() => {
    if (!data || selectedTopicId === null) return [];
    return data.points
      .filter((point) => point.topic_id === selectedTopicId)
      .sort((a, b) => Date.parse(b.published_at) - Date.parse(a.published_at))
      .slice(0, 8);
  }, [data, selectedTopicId]);

  // --- actions ------------------------------------------------------------
  const selectTopic = useCallback(
    (id: number, fly = false) => {
      setView("topic");
      setSelectedTopicId(id);
      setPaperError(null);
      if (fly) {
        const centroid = centroids.get(id);
        if (centroid) mapRef.current?.flyTo(centroid.x, centroid.y, 6);
      }
    },
    [centroids],
  );

  const openPaper = useCallback(async (id: string) => {
    setView("paper");
    setSelectedTopicId(null);
    setSelectedPaper(null);
    setPaperError(null);
    setPaperLoading(true);
    try {
      setSelectedPaper(await fetchPaper(id));
    } catch (caught) {
      setPaperError(caught instanceof Error ? caught.message : "Could not load paper");
    } finally {
      setPaperLoading(false);
    }
  }, []);

  const handleSearchSelect = useCallback((result: SearchResult) => {
    setView("paper");
    setSelectedTopicId(null);
    setPaperError(null);
    setPaperLoading(false);
    setSelectedPaper(result);
    mapRef.current?.flyTo(result.map_x, result.map_y, 12);
  }, []);

  const showTrending = useCallback(() => {
    setView("trending");
    setSelectedTopicId(null);
  }, []);

  // Escape closes any open panel.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      const target = event.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "SELECT")) return;
      showTrending();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [showTrending]);

  // --- loading / error ----------------------------------------------------
  if (loading) {
    return (
      <main className="screen" aria-busy="true">
        <p className="screen-title">Constellate</p>
        <p className="screen-note">Charting the sky…</p>
        <div className="loading-dots" aria-hidden="true">
          <span />
          <span />
          <span />
        </div>
      </main>
    );
  }

  if (error || !data) {
    return (
      <main className="screen">
        <p className="screen-title">Constellate</p>
        <p className="screen-note error">Could not load the map.</p>
        <p className="screen-detail">{error}</p>
        <p className="screen-detail muted">
          Check NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY, then retry.
        </p>
        <button
          type="button"
          className="button"
          onClick={() => setRetryKey((key) => key + 1)}
        >
          Try again
        </button>
      </main>
    );
  }

  return (
    <div className="app">
      <Header
        lastUpdated={updated}
        paperCount={data.points.length}
        topicCount={data.topics.length}
        twinkle={twinkle}
        reducedMotion={reducedMotion}
        onToggleTwinkle={() => setTwinkle((current) => !current)}
        onResetView={() => mapRef.current?.reset()}
      />

      <div className="toolbar">
        <SearchBox onSelect={handleSearchSelect} />
        <Filters value={filters} categories={categories} onChange={setFilters} />
      </div>

      <main className="stage">
        <StarMap
          ref={mapRef}
          points={visiblePoints}
          topics={data.topics}
          selectedPaperId={selectedPaper?.id ?? null}
          onSelectPaper={openPaper}
          onSelectTopic={selectTopic}
          twinkle={twinkle}
          reducedMotion={reducedMotion}
        />
        <p className="map-count" aria-live="polite">
          {formatNumber(visiblePoints.length)} of {formatNumber(data.points.length)} stars shown
        </p>

        <aside className="panel" aria-label="Details">
          {view === "trending" ? (
            <TrendingPanel
              trending={trending}
              weekly={data.weekly}
              onSelectTopic={(id) => selectTopic(id, true)}
              totalTopics={data.topics.length}
              tooSmall={tooSmall}
            />
          ) : null}

          {view === "topic" && selectedTopic ? (
            <TopicPanel
              topic={selectedTopic}
              weekly={data.weekly}
              latestPapers={latestForTopic}
              onSelectPaper={openPaper}
              onClose={showTrending}
            />
          ) : null}

          {view === "paper" && paperLoading ? (
            <div className="panel-body">
              <p className="eyebrow">paper</p>
              <p className="muted">Loading paper…</p>
            </div>
          ) : null}

          {view === "paper" && paperError ? (
            <div className="panel-body">
              <p className="eyebrow">paper</p>
              <p className="muted error">{paperError}</p>
              <button type="button" className="button ghost" onClick={showTrending}>
                Back to trending
              </button>
            </div>
          ) : null}

          {view === "paper" && selectedPaper ? (
            <PaperPanel
              paper={selectedPaper}
              topic={selectedPaperTopic}
              onSelectTopic={(id) => selectTopic(id, true)}
              onClose={showTrending}
            />
          ) : null}
        </aside>
      </main>

      <footer className="footer">
        <span>
          Clusters from UMAP + HDBSCAN · trends are shares of complete weeks · papers from
          arXiv (cs.LG, cs.CL, cs.CV, cs.AI)
        </span>
      </footer>
    </div>
  );
}
