/**
 * Pure data shaping for the star-map: bounds, topic colours, star grouping,
 * filtering, sparklines. No React and no I/O, so it is unit-testable.
 */
import type { PaperPoint, TopicRow, TrendLabel } from "./types";

export interface Bounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

/** World-coordinate bounds of every point (empty bounds when there are none). */
export function computeBounds(points: readonly PaperPoint[]): Bounds {
  if (points.length === 0) {
    return { minX: -1, maxX: 1, minY: -1, maxY: 1 };
  }
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const point of points) {
    if (point.map_x < minX) minX = point.map_x;
    if (point.map_x > maxX) maxX = point.map_x;
    if (point.map_y < minY) minY = point.map_y;
    if (point.map_y > maxY) maxY = point.map_y;
  }
  return { minX, maxX, minY, maxY };
}

export interface FitTransform {
  k: number;
  x: number;
  y: number;
}

/**
 * A d3-style transform (`screen = world * k + x/y`) that fits `bounds` into a
 * `width` x `height` viewport with a proportional `padding`.
 */
export function fitTransform(
  bounds: Bounds,
  width: number,
  height: number,
  padding = 0.08,
): FitTransform {
  const spanX = Math.max(bounds.maxX - bounds.minX, 1e-6);
  const spanY = Math.max(bounds.maxY - bounds.minY, 1e-6);
  const usable = Math.max(0, 1 - padding * 2);
  const k = Math.min((width * usable) / spanX, (height * usable) / spanY);
  const centreX = (bounds.minX + bounds.maxX) / 2;
  const centreY = (bounds.minY + bounds.maxY) / 2;
  return {
    k,
    x: width / 2 - centreX * k,
    y: height / 2 - centreY * k,
  };
}

/** Stable 32-bit hash (FNV-1a) so colours and phases never jitter. */
export function hash32(value: string | number): number {
  const text = String(value);
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** A hue in [0, 360) derived from an id — stable across reloads. */
export function hueFor(seed: number): number {
  return hash32(seed) % 360;
}

export interface TopicVisual {
  id: number;
  name: string;
  count: number;
  /** Hue family: children of a split share their parent's hue. */
  hue: number;
  saturation: number;
  lightness: number;
}

/**
 * Colour for every topic. A child topic inherits its parent's hue (a shared
 * hue family) and only varies in lightness/saturation, so a split reads as one
 * constellation with distinct stars.
 */
export function buildTopicVisuals(topics: readonly TopicRow[]): Map<number, TopicVisual> {
  const visuals = new Map<number, TopicVisual>();
  for (const topic of topics) {
    const hue = hueFor(topic.parent_topic_id ?? topic.id);
    const isChild = topic.parent_topic_id !== null;
    const spread = hash32(topic.id) % 3;
    visuals.set(topic.id, {
      id: topic.id,
      name: topic.name,
      count: topic.paper_count,
      hue,
      saturation: isChild ? 72 + spread * 6 : 62 + spread * 8,
      lightness: isChild ? 62 + spread * 5 : 68 + spread * 4,
    });
  }
  return visuals;
}

/** One drawable batch: a topic (or the noise) with a twinkle phase. */
export interface StarGroup {
  key: string;
  topicId: number | null;
  hue: number | null;
  saturation: number;
  lightness: number;
  phase: number;
  xs: Float32Array;
  ys: Float32Array;
}

/**
 * Bucket points by topic and twinkle phase. Drawing one `fillStyle` per batch
 * keeps 12,500 stars cheap; the four phases make the twinkle shimmer instead
 * of pulsing a whole topic in unison.
 */
export function starGroups(
  points: readonly PaperPoint[],
  visuals: Map<number, TopicVisual>,
): StarGroup[] {
  const buckets = new Map<string, { xs: number[]; ys: number[] }>();
  for (const point of points) {
    const phase = hash32(point.id) % 4;
    const key = `${point.topic_id ?? "noise"}:${phase}`;
    let bucket = buckets.get(key);
    if (!bucket) {
      bucket = { xs: [], ys: [] };
      buckets.set(key, bucket);
    }
    bucket.xs.push(point.map_x);
    bucket.ys.push(point.map_y);
  }

  const groups: StarGroup[] = [];
  for (const [key, bucket] of buckets) {
    const [topicPart, phasePart] = key.split(":");
    const topicId = topicPart === "noise" ? null : Number(topicPart);
    const visual = topicId === null ? undefined : visuals.get(topicId);
    groups.push({
      key,
      topicId,
      hue: visual ? visual.hue : null,
      saturation: visual ? visual.saturation : 18,
      lightness: visual ? visual.lightness : 46,
      phase: Number(phasePart),
      xs: Float32Array.from(bucket.xs),
      ys: Float32Array.from(bucket.ys),
    });
  }
  return groups;
}

export interface PointFilter {
  /** Only papers published within this many days (null = all time). */
  days: number | null;
  /** Selected arXiv primary categories (empty = all). */
  categories: ReadonlySet<string>;
  now: number;
}

const DAY_MS = 86_400_000;

/** Apply the date-range and primary-category filters. */
export function filterPoints(
  points: readonly PaperPoint[],
  filter: PointFilter,
): PaperPoint[] {
  const cutoff =
    filter.days === null ? null : filter.now - filter.days * DAY_MS;
  return points.filter((point) => {
    if (filter.categories.size > 0) {
      const category = point.primary_category ?? "other";
      if (!filter.categories.has(category)) return false;
    }
    if (cutoff !== null) {
      const published = Date.parse(point.published_at);
      if (Number.isNaN(published) || published < cutoff) return false;
    }
    return true;
  });
}

export interface CategoryCount {
  category: string;
  count: number;
}

/** Primary categories by descending paper count. */
export function distinctCategories(
  points: readonly PaperPoint[],
): CategoryCount[] {
  const counts = new Map<string, number>();
  for (const point of points) {
    const category = point.primary_category ?? "other";
    counts.set(category, (counts.get(category) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([category, count]) => ({ category, count }))
    .sort((a, b) => b.count - a.count || a.category.localeCompare(b.category));
}

/** Newest `published_at` in the corpus, or null when empty. */
export function lastUpdated(points: readonly PaperPoint[]): string | null {
  let newest: string | null = null;
  let newestTime = -Infinity;
  for (const point of points) {
    const time = Date.parse(point.published_at);
    if (Number.isNaN(time)) continue;
    if (time > newestTime) {
      newestTime = time;
      newest = point.published_at;
    }
  }
  return newest;
}

export interface Centroid {
  x: number;
  y: number;
  count: number;
}

/** Mean world position of each topic's stars (labels are drawn there). */
export function topicCentroids(
  points: readonly PaperPoint[],
): Map<number, Centroid> {
  const sums = new Map<number, Centroid>();
  for (const point of points) {
    if (point.topic_id === null) continue;
    const current = sums.get(point.topic_id) ?? { x: 0, y: 0, count: 0 };
    current.x += point.map_x;
    current.y += point.map_y;
    current.count += 1;
    sums.set(point.topic_id, current);
  }
  for (const centroid of sums.values()) {
    centroid.x /= centroid.count;
    centroid.y /= centroid.count;
  }
  return sums;
}

/**
 * SVG polyline points for a sparkline. Values are scaled into
 * `0..width` x `0..height`; a flat series is drawn as a mid line.
 */
export function sparklinePoints(
  values: readonly number[],
  width: number,
  height: number,
): string {
  if (values.length === 0) return "";
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min;
  const step = values.length > 1 ? width / (values.length - 1) : 0;
  return values
    .map((value, index) => {
      const x = index * step;
      const ratio = span === 0 ? 0.5 : (value - min) / span;
      const y = height - ratio * height;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}

export interface Trending {
  rising: TopicRow[];
  fading: TopicRow[];
}

/** Topics that are moving, strongest first, ignoring "too small". */
export function trending(topics: readonly TopicRow[], limit = 10): Trending {
  const scored = topics.filter(
    (topic): topic is TopicRow & { trend_score: number } =>
      topic.trend_score !== null &&
      (topic.trend_label === "rising" || topic.trend_label === "fading"),
  );
  const byScore = [...scored].sort((a, b) => b.trend_score - a.trend_score);
  return {
    rising: byScore.filter((topic) => topic.trend_label === "rising").slice(0, limit),
    fading: byScore
      .filter((topic) => topic.trend_label === "fading")
      .sort((a, b) => a.trend_score - b.trend_score)
      .slice(0, limit),
  };
}

/** Human label for a trend, including the "too small" case. */
export function trendText(label: TrendLabel): string {
  if (label === "too small") return "too small to trend";
  if (label === "rising" || label === "fading" || label === "stable") {
    return label;
  }
  return "no trend yet";
}
