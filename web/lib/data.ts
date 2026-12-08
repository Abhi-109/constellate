/**
 * Data loading for the star-map.
 *
 * ~12,500 papers is more than PostgREST returns in one request, so the point
 * rows are fetched in 1,000-row pages and cached for the session: navigating
 * panels, filtering and searching never refetches the corpus.
 */
import type { SupabaseClient } from "@supabase/supabase-js";

import { lastUpdated } from "./stars";
import { supabaseClient } from "./supabase";
import type {
  MapData,
  PaperPoint,
  PaperRow,
  SearchResult,
  TopicRow,
  WeekCount,
} from "./types";

const PAGE_SIZE = 1000;

const POINT_COLUMNS =
  "id,title,topic_id,map_x,map_y,published_at,primary_category";
const PAPER_COLUMNS = `${POINT_COLUMNS},abstract,authors,url`;
const TOPIC_COLUMNS =
  "id,name,description,parent_topic_id,paper_count,trend_score,trend_label,keywords,last_computed_at";

/** Fetch every row of a paginated query, page by page. */
async function fetchAllPages<T>(
  fetchPage: (from: number, to: number) => Promise<T[]>,
): Promise<T[]> {
  const rows: T[] = [];
  for (let from = 0; ; from += PAGE_SIZE) {
    const page = await fetchPage(from, from + PAGE_SIZE - 1);
    rows.push(...page);
    if (page.length < PAGE_SIZE) break;
  }
  return rows;
}

async function fetchPoints(supabase: SupabaseClient): Promise<PaperPoint[]> {
  return fetchAllPages(async (from, to) => {
    const { data, error } = await supabase
      .from("papers_public")
      .select(POINT_COLUMNS)
      .not("map_x", "is", null)
      .not("map_y", "is", null)
      .order("id", { ascending: true })
      .range(from, to);
    if (error) throw new Error(`papers_public: ${error.message}`);
    return (data ?? []) as PaperPoint[];
  });
}

async function fetchTopics(supabase: SupabaseClient): Promise<TopicRow[]> {
  const { data, error } = await supabase
    .from("topics")
    .select(TOPIC_COLUMNS)
    .order("paper_count", { ascending: false });
  if (error) throw new Error(`topics: ${error.message}`);
  return (data ?? []) as TopicRow[];
}

async function fetchWeekly(supabase: SupabaseClient): Promise<WeekCount[]> {
  const { data, error } = await supabase
    .from("topic_weekly")
    .select("topic_id,week_start,paper_count")
    .order("week_start", { ascending: true });
  if (error) throw new Error(`topic_weekly: ${error.message}`);
  return (data ?? []) as WeekCount[];
}

let mapData: Promise<MapData> | null = null;

/** Load topics, every mapped paper and the weekly series (cached). */
export function loadMapData(): Promise<MapData> {
  if (!mapData) {
    mapData = (async () => {
      // Inside the promise on purpose: a missing env var must reject the load
      // (shown by the page's error state) rather than throw out of useEffect.
      const supabase = supabaseClient();
      const [points, topics, weekly] = await Promise.all([
        fetchPoints(supabase),
        fetchTopics(supabase),
        fetchWeekly(supabase),
      ]);
      return {
        points,
        topics,
        weekly,
        lastUpdated: lastUpdated(points),
      };
    })();
    // A failed load must not poison the cache: the retry button re-runs it.
    mapData.catch(() => {
      mapData = null;
    });
  }
  return mapData;
}

/** One full paper row, for the side panel. */
export async function fetchPaper(id: string): Promise<PaperRow> {
  const { data, error } = await supabaseClient()
    .from("papers_public")
    .select(PAPER_COLUMNS)
    .eq("id", id)
    .single();
  if (error) throw new Error(`paper ${id}: ${error.message}`);
  return data as PaperRow;
}

/** Ranked full-text search through the `search_papers` RPC. */
export async function searchPapers(
  query: string,
  maxResults = 20,
): Promise<SearchResult[]> {
  const trimmed = query.trim();
  if (!trimmed) return [];
  const { data, error } = await supabaseClient().rpc("search_papers", {
    query: trimmed,
    max_results: maxResults,
  });
  if (error) throw new Error(`search: ${error.message}`);
  return (data ?? []) as SearchResult[];
}
