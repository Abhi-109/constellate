"use client";

import { formatDate, formatNumber } from "@/lib/format";

const GITHUB_URL =
  process.env.NEXT_PUBLIC_GITHUB_URL ?? "https://github.com/Abhi-109/constellate";

export function Header({
  lastUpdated,
  paperCount,
  topicCount,
  twinkle,
  reducedMotion,
  onToggleTwinkle,
  onResetView,
}: {
  lastUpdated: string | null;
  paperCount: number;
  topicCount: number;
  twinkle: boolean;
  reducedMotion: boolean;
  onToggleTwinkle: () => void;
  onResetView: () => void;
}) {
  return (
    <header className="header">
      <div className="brand">
        <h1 className="brand-name">
          <span className="brand-star" aria-hidden="true">
            ✦
          </span>
          Constellate
        </h1>
        <p className="tagline">
          Map the night sky of research. Watch topics rise, merge and fade.
        </p>
        <p className="data-line">
          Data through {formatDate(lastUpdated)} · {formatNumber(paperCount)} papers ·{" "}
          {formatNumber(topicCount)} constellations
        </p>
      </div>

      <div className="header-actions">
        <button
          type="button"
          className="button ghost"
          onClick={onResetView}
          aria-label="Reset the map view"
        >
          Reset view
        </button>
        <button
          type="button"
          className={`button ghost${twinkle ? " is-active" : ""}`}
          aria-pressed={twinkle}
          onClick={onToggleTwinkle}
          title={reducedMotion ? "Reduced motion is on, so twinkle stays off" : undefined}
        >
          Twinkle {twinkle ? "on" : "off"}
        </button>
        <a
          className="button ghost"
          href={GITHUB_URL}
          target="_blank"
          rel="noreferrer noopener"
          aria-label="Constellate on GitHub"
        >
          GitHub
        </a>
      </div>
    </header>
  );
}
