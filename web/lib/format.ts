/** Display helpers shared by the panels. */

const dateFormatter = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
  timeZone: "UTC",
});

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "unknown date";
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "unknown date";
  return dateFormatter.format(new Date(time));
}

export function formatNumber(value: number): string {
  return new Intl.NumberFormat("en-GB").format(value);
}

/** "A. Smith, B. Jones and 4 others" */
export function formatAuthors(authors: string[] | null | undefined): string {
  if (!authors || authors.length === 0) return "Unknown authors";
  if (authors.length <= 4) return authors.join(", ");
  return `${authors.slice(0, 4).join(", ")} and ${authors.length - 4} others`;
}

/** Short category label, e.g. "cs.LG". */
export function formatCategory(category: string | null): string {
  return category ?? "uncategorised";
}
