/** Shared types for the Constellate star-map. */

export type TrendLabel = "rising" | "stable" | "fading" | "too small" | null;

/** One constellation, as stored in `topics`. */
export interface TopicRow {
  id: number;
  name: string;
  description: string | null;
  parent_topic_id: number | null;
  paper_count: number;
  trend_score: number | null;
  trend_label: TrendLabel;
  keywords: string[] | null;
  last_computed_at: string | null;
}

/** The lightweight per-paper row used to draw the map. */
export interface PaperPoint {
  id: string;
  title: string;
  topic_id: number | null;
  map_x: number;
  map_y: number;
  published_at: string;
  primary_category: string | null;
}

/** A full paper row from `papers_public` (side panel / search result). */
export interface PaperRow extends PaperPoint {
  abstract: string | null;
  authors: string[] | null;
  url: string;
}

/** One row of `topic_weekly`. */
export interface WeekCount {
  topic_id: number;
  week_start: string;
  paper_count: number;
}

export interface MapData {
  topics: TopicRow[];
  points: PaperPoint[];
  weekly: WeekCount[];
  /** Newest paper date in the corpus — the "last updated" the UI shows. */
  lastUpdated: string | null;
}

export interface SearchResult extends PaperRow {
  rank: number;
}
