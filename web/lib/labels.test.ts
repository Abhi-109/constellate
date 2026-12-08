import { describe, expect, it } from "vitest";

import { labelAt, labelBudget, layoutLabels, type LabelCandidate } from "./labels";

const options = { width: 600, height: 400, fontSize: 12, budget: 10 };

function candidate(overrides: Partial<LabelCandidate> = {}): LabelCandidate {
  return { id: 1, name: "Topic", count: 10, x: 300, y: 200, ...overrides };
}

describe("labelBudget", () => {
  it("shows about 18 names when zoomed out and more as you zoom in", () => {
    expect(labelBudget(0.8)).toBe(18);
    expect(labelBudget(1.4)).toBeGreaterThan(18);
    expect(labelBudget(6)).toBeGreaterThan(labelBudget(3));
    expect(labelBudget(50)).toBe(Number.POSITIVE_INFINITY);
  });
});

describe("layoutLabels", () => {
  it("places the largest topics first", () => {
    const placed = layoutLabels(
      [
        candidate({ id: 1, name: "Small", count: 5 }),
        candidate({ id: 2, name: "Huge", count: 500 }),
      ],
      { ...options, budget: 1 },
    );
    expect(placed).toHaveLength(1);
    expect(placed[0].name).toBe("Huge");
  });

  it("never overlaps two labels", () => {
    const placed = layoutLabels(
      [
        candidate({ id: 1, name: "First Topic", count: 100, x: 300, y: 200 }),
        candidate({ id: 2, name: "Second Topic", count: 90, x: 302, y: 202 }),
        candidate({ id: 3, name: "Third Topic", count: 80, x: 305, y: 198 }),
      ],
      options,
    );
    for (let i = 0; i < placed.length; i += 1) {
      for (let j = i + 1; j < placed.length; j += 1) {
        const a = placed[i];
        const b = placed[j];
        const overlaps =
          a.left < b.left + b.width &&
          b.left < a.left + a.width &&
          a.top < b.top + b.height &&
          b.top < a.top + a.height;
        expect(overlaps).toBe(false);
      }
    }
  });

  it("keeps labels inside the viewport", () => {
    const placed = layoutLabels(
      [
        candidate({ id: 1, name: "Edge", x: 2, y: 2 }),
        candidate({ id: 2, name: "Safe", x: 300, y: 200 }),
      ],
      options,
    );
    expect(placed.map((label) => label.name)).toEqual(["Safe"]);
  });

  it("places nothing with a zero budget", () => {
    expect(layoutLabels([candidate()], { ...options, budget: 0 })).toEqual([]);
  });

  it("reserves the measured text width, not the glyph estimate", () => {
    const pair = [
      candidate({ id: 1, name: "Topic", count: 20, x: 300 }),
      candidate({ id: 2, name: "Topic", count: 10, x: 340 }),
    ];
    expect(layoutLabels(pair, options)).toHaveLength(2);
    expect(layoutLabels(pair, { ...options, measure: () => 60 })).toHaveLength(1);
  });
});

describe("labelAt", () => {
  it("finds the label under a point and ignores misses", () => {
    const [placed] = layoutLabels([candidate({ name: "Found" })], options);
    expect(labelAt([placed], placed.left + 2, placed.top + 2)?.name).toBe("Found");
    expect(labelAt([placed], 0, 0)).toBeNull();
  });
});
