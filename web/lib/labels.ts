/**
 * Zoom-dependent topic labels with collision avoidance.
 *
 * The map is dense, so labels are placed greedily by paper count: the biggest
 * constellations get the space, smaller ones appear as the user zooms in, and
 * a label that would overlap one already placed is dropped rather than drawn
 * on top of it. Pure functions — unit-tested without a canvas.
 */

export interface LabelCandidate {
  id: number;
  name: string;
  count: number;
  /** Screen-space anchor (the topic centroid). */
  x: number;
  y: number;
}

export interface PlacedLabel extends LabelCandidate {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface LayoutOptions {
  width: number;
  height: number;
  fontSize: number;
  /** Maximum labels to place at this zoom level. */
  budget: number;
  /** Space kept between neighbouring labels, in pixels. */
  gap?: number;
  /**
   * Real text width in pixels. Canvas callers should pass `measureText`, since
   * the glyph estimate can under-count bold text and let labels collide.
   */
  measure?: (text: string) => number;
}

/** Average glyph width as a fraction of the font size, for a quick estimate. */
export const GLYPH_RATIO = 0.58;

/**
 * How many labels to show at a zoom scale. Zoomed out only the ~18 largest
 * topics are named; zooming in reveals the rest of the sky.
 */
export function labelBudget(scale: number): number {
  if (scale < 1.4) return 18;
  if (scale < 2.5) return 34;
  if (scale < 5) return 60;
  if (scale < 10) return 110;
  return Number.POSITIVE_INFINITY;
}

function rectsOverlap(
  a: { left: number; top: number; width: number; height: number },
  b: { left: number; top: number; width: number; height: number },
  gap: number,
): boolean {
  return (
    a.left < b.left + b.width + gap &&
    b.left < a.left + a.width + gap &&
    a.top < b.top + b.height + gap &&
    b.top < a.top + a.height + gap
  );
}

/**
 * Place as many of the largest labels as fit without overlap.
 *
 * Candidates outside the viewport are skipped; labels are centred on their
 * topic's centroid.
 */
export function layoutLabels(
  candidates: readonly LabelCandidate[],
  options: LayoutOptions,
): PlacedLabel[] {
  const { width, height, fontSize, budget, measure } = options;
  const gap = options.gap ?? 4;
  const limit = Math.min(budget, Number.isFinite(budget) ? budget : Infinity);
  if (limit <= 0) return [];

  const ordered = [...candidates].sort(
    (a, b) => b.count - a.count || a.id - b.id,
  );
  const placed: PlacedLabel[] = [];

  for (const candidate of ordered) {
    if (placed.length >= limit) break;
    const textWidth =
      measure?.(candidate.name) ?? candidate.name.length * fontSize * GLYPH_RATIO;
    const labelHeight = fontSize * 1.35;
    const left = candidate.x - textWidth / 2;
    const top = candidate.y - labelHeight / 2;

    if (left < 0 || top < 0 || left + textWidth > width || top + labelHeight > height) {
      continue;
    }

    const label: PlacedLabel = {
      ...candidate,
      left,
      top,
      width: textWidth,
      height: labelHeight,
    };
    if (placed.some((other) => rectsOverlap(label, other, gap))) continue;
    placed.push(label);
  }

  return placed;
}

/** The label under a screen point, if any (for click hit-testing). */
export function labelAt(
  labels: readonly PlacedLabel[],
  x: number,
  y: number,
): PlacedLabel | null {
  for (const label of labels) {
    if (
      x >= label.left &&
      x <= label.left + label.width &&
      y >= label.top &&
      y <= label.top + label.height
    ) {
      return label;
    }
  }
  return null;
}
