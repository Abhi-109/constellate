"use client";

import { formatNumber } from "@/lib/format";
import type { CategoryCount } from "@/lib/stars";

export interface FiltersValue {
  /** null = all time, otherwise "papers from the last N days". */
  days: number | null;
  categories: ReadonlySet<string>;
}

const RANGES: { label: string; value: number | null }[] = [
  { label: "All time", value: null },
  { label: "Last 30 days", value: 30 },
  { label: "Last 90 days", value: 90 },
  { label: "Last 180 days", value: 180 },
  { label: "Last year", value: 365 },
];

export function Filters({
  value,
  categories,
  onChange,
}: {
  value: FiltersValue;
  categories: CategoryCount[];
  onChange: (next: FiltersValue) => void;
}) {
  const toggleCategory = (category: string) => {
    const next = new Set(value.categories);
    if (next.has(category)) next.delete(category);
    else next.add(category);
    onChange({ ...value, categories: next });
  };

  return (
    <fieldset className="filters">
      <legend className="visually-hidden">Filters</legend>

      <label className="filter">
        <span className="filter-label">Date</span>
        <select
          className="filter-select"
          value={value.days === null ? "all" : String(value.days)}
          onChange={(event) => {
            const raw = event.target.value;
            onChange({ ...value, days: raw === "all" ? null : Number(raw) });
          }}
        >
          {RANGES.map((range) => (
            <option key={range.label} value={range.value === null ? "all" : range.value}>
              {range.label}
            </option>
          ))}
        </select>
      </label>

      <div className="filter" role="group" aria-label="Primary category">
        <span className="filter-label">Category</span>
        <div className="chips">
          {categories.slice(0, 8).map((entry) => {
            const active = value.categories.has(entry.category);
            return (
              <button
                key={entry.category}
                type="button"
                className={`chip${active ? " is-active" : ""}`}
                aria-pressed={active}
                title={`${entry.category}: ${formatNumber(entry.count)} papers`}
                onClick={() => toggleCategory(entry.category)}
              >
                {entry.category}
              </button>
            );
          })}
          {value.categories.size > 0 ? (
            <button
              type="button"
              className="chip chip-clear"
              onClick={() => onChange({ ...value, categories: new Set() })}
            >
              clear
            </button>
          ) : null}
        </div>
      </div>
    </fieldset>
  );
}
