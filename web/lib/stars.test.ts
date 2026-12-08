import { describe, expect, it } from "vitest";

import {
  buildTopicVisuals,
  computeBounds,
  distinctCategories,
  filterPoints,
  fitTransform,
  hueFor,
  lastUpdated,
  sparklinePoints,
  starGroups,
  topicCentroids,
  trending,
} from "./stars";
import type { PaperPoint, TopicRow } from "./types";

function point(overrides: Partial<PaperPoint> = {}): PaperPoint {
  return {
    id: "2401.00001",
    title: "A paper",
    topic_id: 1,
    map_x: 0,
    map_y: 0,
    published_at: "2026-11-20T00:00:00Z",
    primary_category: "cs.LG",
    ...overrides,
  };
}

function topic(overrides: Partial<TopicRow> = {}): TopicRow {
  return {
    id: 1,
    name: "Topic",
    description: null,
    parent_topic_id: null,
    paper_count: 10,
    trend_score: null,
    trend_label: null,
    keywords: null,
    last_computed_at: null,
    ...overrides,
  };
}

describe("computeBounds", () => {
  it("covers every point", () => {
    const bounds = computeBounds([
      point({ map_x: -2, map_y: 5 }),
      point({ map_x: 3, map_y: -1 }),
    ]);
    expect(bounds).toEqual({ minX: -2, maxX: 3, minY: -1, maxY: 5 });
  });

  it("returns a usable box when empty", () => {
    expect(computeBounds([])).toEqual({ minX: -1, maxX: 1, minY: -1, maxY: 1 });
  });
});

describe("fitTransform", () => {
  it("centres the bounds and leaves padding", () => {
    const fit = fitTransform({ minX: 0, maxX: 10, minY: 0, maxY: 10 }, 500, 400, 0.1);
    // 400 * 0.8 / 10 = 32 is the limiting scale
    expect(fit.k).toBeCloseTo(32);
    expect(fit.x + 5 * fit.k).toBeCloseTo(250);
    expect(fit.y + 5 * fit.k).toBeCloseTo(200);
  });

  it("fits wide bounds by width", () => {
    const fit = fitTransform({ minX: 0, maxX: 100, minY: 0, maxY: 10 }, 500, 400, 0);
    expect(fit.k).toBeCloseTo(5);
  });
});

describe("topic colours", () => {
  it("gives a stable hue in range", () => {
    expect(hueFor(42)).toBe(hueFor(42));
    expect(hueFor(42)).toBeGreaterThanOrEqual(0);
    expect(hueFor(42)).toBeLessThan(360);
  });

  it("keeps split children in the parent's hue family", () => {
    const visuals = buildTopicVisuals([
      topic({ id: 1 }),
      topic({ id: 2, parent_topic_id: 1 }),
      topic({ id: 3, parent_topic_id: 1 }),
    ]);
    expect(visuals.get(2)?.hue).toBe(visuals.get(1)?.hue);
    expect(visuals.get(3)?.hue).toBe(visuals.get(1)?.hue);
  });
});

describe("starGroups", () => {
  it("batches by topic and hides unclustered stars in one group", () => {
    const visuals = buildTopicVisuals([topic({ id: 1 })]);
    const groups = starGroups(
      [
        point({ id: "a" }),
        point({ id: "b" }),
        point({ id: "c", topic_id: null }),
      ],
      visuals,
    );
    const total = groups.reduce((sum, group) => sum + group.xs.length, 0);
    expect(total).toBe(3);
    const noise = groups.filter((group) => group.topicId === null);
    expect(noise).toHaveLength(1);
    expect(noise[0].hue).toBeNull();
  });
});

describe("filterPoints", () => {
  const now = Date.parse("2026-12-08T00:00:00Z");

  it("filters by primary category", () => {
    const points = [
      point({ id: "a", primary_category: "cs.LG" }),
      point({ id: "b", primary_category: "cs.CV" }),
    ];
    const filtered = filterPoints(points, {
      days: null,
      categories: new Set(["cs.CV"]),
      now,
    });
    expect(filtered.map((entry) => entry.id)).toEqual(["b"]);
  });

  it("filters by date window", () => {
    const points = [
      point({ id: "old", published_at: "2026-06-01T00:00:00Z" }),
      point({ id: "new", published_at: "2026-12-01T00:00:00Z" }),
    ];
    const filtered = filterPoints(points, {
      days: 30,
      categories: new Set(),
      now,
    });
    expect(filtered.map((entry) => entry.id)).toEqual(["new"]);
  });
});

describe("distinctCategories", () => {
  it("sorts by count then name", () => {
    expect(
      distinctCategories([
        point({ primary_category: "cs.CV" }),
        point({ primary_category: "cs.LG" }),
        point({ primary_category: "cs.LG" }),
      ]),
    ).toEqual([
      { category: "cs.LG", count: 2 },
      { category: "cs.CV", count: 1 },
    ]);
  });
});

describe("lastUpdated", () => {
  it("returns the newest publication date", () => {
    expect(
      lastUpdated([
        point({ published_at: "2026-11-01T00:00:00Z" }),
        point({ published_at: "2026-11-30T00:00:00Z" }),
      ]),
    ).toBe("2026-11-30T00:00:00Z");
  });

  it("is null for an empty corpus", () => {
    expect(lastUpdated([])).toBeNull();
  });
});

describe("topicCentroids", () => {
  it("averages the stars of each topic and skips unclustered papers", () => {
    const centroids = topicCentroids([
      point({ map_x: 0, map_y: 0 }),
      point({ map_x: 4, map_y: 2 }),
      point({ map_x: 100, map_y: 100, topic_id: null }),
    ]);
    expect(centroids.get(1)).toEqual({ x: 2, y: 1, count: 2 });
    expect(centroids.has(2)).toBe(false);
  });
});

describe("sparklinePoints", () => {
  it("spreads values across the width and inverts the y axis", () => {
    expect(sparklinePoints([0, 10], 10, 10)).toBe("0.00,10.00 10.00,0.00");
  });

  it("draws a flat series in the middle", () => {
    expect(sparklinePoints([5, 5], 10, 10)).toBe("0.00,5.00 10.00,5.00");
  });

  it("returns nothing without values", () => {
    expect(sparklinePoints([], 10, 10)).toBe("");
  });
});

describe("trending", () => {
  it("splits rising and fading by score and drops too-small topics", () => {
    const { rising, fading } = trending([
      topic({ id: 1, trend_score: 0.5, trend_label: "rising" }),
      topic({ id: 2, trend_score: 0.9, trend_label: "rising" }),
      topic({ id: 3, trend_score: -0.4, trend_label: "fading" }),
      topic({ id: 4, trend_score: null, trend_label: "too small" }),
      topic({ id: 5, trend_score: 0.1, trend_label: "stable" }),
    ]);
    expect(rising.map((entry) => entry.id)).toEqual([2, 1]);
    expect(fading.map((entry) => entry.id)).toEqual([3]);
  });

  it("honours the limit", () => {
    const topics = Array.from({ length: 12 }, (_, index) =>
      topic({ id: index + 1, trend_score: 1, trend_label: "rising" }),
    );
    expect(trending(topics, 3).rising).toHaveLength(3);
  });
});
