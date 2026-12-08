"use client";

import { useMemo } from "react";

import { formatAuthors, formatCategory, formatDate, formatNumber } from "@/lib/format";
import { sparklinePoints, trendText, type Trending } from "@/lib/stars";
import type { PaperPoint, PaperRow, TopicRow, WeekCount } from "@/lib/types";

function seriesFor(
  weekly: WeekCount[],
  topicId: number,
): { weeks: string[]; counts: number[] } {
  const rows = weekly
    .filter((row) => row.topic_id === topicId)
    .sort((a, b) => a.week_start.localeCompare(b.week_start));
  return {
    weeks: rows.map((row) => row.week_start),
    counts: rows.map((row) => row.paper_count),
  };
}

export function Sparkline({
  values,
  width = 72,
  height = 22,
  label,
  className = "",
}: {
  values: number[];
  width?: number;
  height?: number;
  label: string;
  className?: string;
}) {
  const points = sparklinePoints(values, width, height);
  return (
    <svg
      className={`sparkline ${className}`.trim()}
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={label}
    >
      <line x1={0} y1={height - 0.5} x2={width} y2={height - 0.5} className="sparkline-base" />
      {points ? <polyline points={points} className="sparkline-line" fill="none" /> : null}
    </svg>
  );
}

export function TrendBadge({ topic }: { topic: TopicRow }) {
  const label = topic.trend_label ?? null;
  const text = trendText(label);
  return (
    <span className={`trend trend-${(label ?? "none").replace(" ", "-")}`}>
      {text}
      {topic.trend_score !== null ? (
        <span className="trend-score"> {topic.trend_score >= 0 ? "+" : ""}{topic.trend_score.toFixed(2)}</span>
      ) : null}
    </span>
  );
}

export function PaperPanel({
  paper,
  topic,
  onSelectTopic,
  onClose,
}: {
  paper: PaperRow;
  topic: TopicRow | null;
  onSelectTopic: (id: number) => void;
  onClose: () => void;
}) {
  return (
    <div className="panel-body">
      <button type="button" className="panel-close" onClick={onClose} aria-label="Close paper panel">
        ✕
      </button>
      <p className="eyebrow">{formatCategory(paper.primary_category)}</p>
      <h2 className="panel-title">{paper.title}</h2>
      <p className="panel-meta">
        {formatDate(paper.published_at)} · {formatAuthors(paper.authors)}
      </p>
      {paper.abstract ? <p className="panel-abstract">{paper.abstract}</p> : null}
      <div className="panel-actions">
        <a className="button" href={paper.url} target="_blank" rel="noreferrer noopener">
          Open on arXiv
        </a>
        {topic ? (
          <button type="button" className="button ghost" onClick={() => onSelectTopic(topic.id)}>
            {topic.name}
          </button>
        ) : (
          <span className="muted">Unclustered paper</span>
        )}
      </div>
    </div>
  );
}

export function TopicPanel({
  topic,
  weekly,
  latestPapers,
  onSelectPaper,
  onClose,
}: {
  topic: TopicRow;
  weekly: WeekCount[];
  latestPapers: PaperPoint[];
  onSelectPaper: (id: string) => void;
  onClose: () => void;
}) {
  const series = useMemo(() => seriesFor(weekly, topic.id), [weekly, topic.id]);
  const hasTrend = topic.trend_label !== null && topic.trend_label !== "too small";

  return (
    <div className="panel-body">
      <button type="button" className="panel-close" onClick={onClose} aria-label="Close topic panel">
        ✕
      </button>
      <p className="eyebrow">
        constellation · {formatNumber(topic.paper_count)} papers
      </p>
      <h2 className="panel-title">{topic.name}</h2>
      {topic.description ? <p className="panel-lead">{topic.description}</p> : null}

      <div className="trend-block">
        <TrendBadge topic={topic} />
        {hasTrend && series.counts.length > 1 ? (
          <Sparkline
            values={series.counts}
            width={104}
            height={30}
            label={`Weekly paper counts: ${series.counts.join(", ")}`}
          />
        ) : null}
      </div>
      {!hasTrend ? (
        <p className="muted">
          Too small to trend — fewer than 20 papers in the scoring window.
        </p>
      ) : series.weeks.length > 1 ? (
        <p className="muted small">
          Weekly totals from {formatDate(series.weeks[0])} (share of all papers, complete weeks only)
        </p>
      ) : null}

      {topic.keywords && topic.keywords.length > 0 ? (
        <ul className="keywords" aria-label="Topic keywords">
          {topic.keywords.map((keyword) => (
            <li key={keyword}>{keyword}</li>
          ))}
        </ul>
      ) : null}

      <h3 className="panel-subtitle">Latest papers</h3>
      {latestPapers.length === 0 ? (
        <p className="muted">No papers in this topic yet.</p>
      ) : (
        <ul className="paper-list">
          {latestPapers.map((paper) => (
            <li key={paper.id}>
              <button type="button" className="paper-item" onClick={() => onSelectPaper(paper.id)}>
                <span className="paper-item-title">{paper.title}</span>
                <span className="paper-item-meta">
                  {formatDate(paper.published_at)} · {formatCategory(paper.primary_category)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function TrendingPanel({
  trending,
  weekly,
  onSelectTopic,
  totalTopics,
  tooSmall,
}: {
  trending: Trending;
  weekly: WeekCount[];
  onSelectTopic: (id: number) => void;
  totalTopics: number;
  tooSmall: number;
}) {
  const renderList = (topics: TopicRow[], direction: "up" | "down") => (
    <ul className="trend-list">
      {topics.map((topic) => {
        const series = seriesFor(weekly, topic.id);
        return (
          <li key={topic.id}>
            <button type="button" className="trend-item" onClick={() => onSelectTopic(topic.id)}>
              <span className="trend-item-head">
                <span className="trend-item-name">{topic.name}</span>
                <span className={`trend-item-score ${direction}`}>
                  {topic.trend_score !== null
                    ? `${topic.trend_score >= 0 ? "+" : ""}${topic.trend_score.toFixed(2)}`
                    : ""}
                </span>
              </span>
              <Sparkline
                values={series.counts}
                width={88}
                height={20}
                label={`${topic.name}: weekly counts ${series.counts.join(", ")}`}
                className={direction === "down" ? "fading" : ""}
              />
            </button>
          </li>
        );
      })}
    </ul>
  );

  return (
    <div className="panel-body">
      <p className="eyebrow">{formatNumber(totalTopics)} constellations</p>
      <h2 className="panel-title">Trending</h2>
      <p className="panel-lead">
        Growth relative to arXiv overall, comparing the latest complete week with
        the weeks before it.
      </p>

      <h3 className="panel-subtitle">Rising</h3>
      {trending.rising.length ? renderList(trending.rising, "up") : <p className="muted">Nothing rising.</p>}

      <h3 className="panel-subtitle">Fading</h3>
      {trending.fading.length ? renderList(trending.fading, "down") : <p className="muted">Nothing fading.</p>}

      <p className="muted small">
        {formatNumber(tooSmall)} topics are too small to score a trend. Click a topic to fly
        to it.
      </p>
    </div>
  );
}
