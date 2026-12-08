"use client";

import { useEffect, useRef, useState } from "react";

import { formatDate } from "@/lib/format";
import { searchPapers } from "@/lib/data";
import type { SearchResult } from "@/lib/types";

const DEBOUNCE_MS = 260;

export function SearchBox({
  onSelect,
}: {
  onSelect: (result: SearchResult) => void;
}) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState(-1);
  const requestId = useRef(0);

  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed.length < 2) {
      setResults([]);
      setOpen(false);
      setLoading(false);
      setError(null);
      return;
    }

    const timer = setTimeout(async () => {
      const id = requestId.current + 1;
      requestId.current = id;
      setLoading(true);
      setError(null);
      try {
        const found = await searchPapers(trimmed, 12);
        if (requestId.current !== id) return;
        setResults(found);
        setActive(-1);
        setOpen(true);
      } catch (caught) {
        if (requestId.current !== id) return;
        setResults([]);
        setOpen(true);
        setError(caught instanceof Error ? caught.message : "Search failed");
      } finally {
        if (requestId.current === id) setLoading(false);
      }
    }, DEBOUNCE_MS);

    return () => clearTimeout(timer);
  }, [query]);

  const choose = (result: SearchResult) => {
    onSelect(result);
    setOpen(false);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape") {
      setOpen(false);
      return;
    }
    if (!open || results.length === 0) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((current) => (current + 1) % results.length);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((current) => (current - 1 + results.length) % results.length);
    } else if (event.key === "Enter" && active >= 0) {
      event.preventDefault();
      choose(results[active]);
    }
  };

  return (
    <div className="search">
      <label className="visually-hidden" htmlFor="paper-search">
        Search papers
      </label>
      <input
        id="paper-search"
        type="search"
        className="search-input"
        placeholder="Search papers…"
        role="combobox"
        aria-expanded={open}
        aria-controls="search-results"
        aria-autocomplete="list"
        aria-activedescendant={active >= 0 ? `search-result-${active}` : undefined}
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        onKeyDown={handleKeyDown}
        onFocus={() => {
          if (results.length > 0 || error) setOpen(true);
        }}
        onBlur={() => window.setTimeout(() => setOpen(false), 120)}
        autoComplete="off"
      />
      {open ? (
        <div className="search-results" id="search-results" role="listbox" aria-label="Search results">
          {loading ? <p className="search-note">Searching…</p> : null}
          {error ? <p className="search-note error">{error}</p> : null}
          {!loading && !error && results.length === 0 ? (
            <p className="search-note">No papers match that search.</p>
          ) : null}
          {results.map((result, index) => (
            <button
              key={result.id}
              id={`search-result-${index}`}
              type="button"
              role="option"
              aria-selected={index === active}
              className={`search-result${index === active ? " is-active" : ""}`}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => choose(result)}
            >
              <span className="search-result-title">{result.title}</span>
              <span className="search-result-meta">
                {formatDate(result.published_at)} · {result.primary_category ?? "uncategorised"}
              </span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}
