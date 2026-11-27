/**
 * Polish-edition evidence carried by a chomikuj release.
 *
 * A translated edition is not identity-matched by its title (dewarr never
 * pretends "Bratobójca" is "Kinslayer"), so the resolver records what it linked
 * the folder to. The backend stores it in `details["edition_resolution"]`, a
 * free-form dict in the API schema, so the shape is validated here rather than
 * trusted.
 */
export type EditionResolution = {
  provider?: string;
  title?: string;
  original_title?: string | null;
  authors?: string[];
  series?: string | null;
  series_index?: string | null;
  isbn?: string | null;
  asin?: string | null;
  language?: string | null;
  matched_by?: string | null;
  confidence?: string | null;
  /** How the release itself names the edition: title, ISBN/ASIN, or series+volume. */
  release_match?: string | null;
  work_title?: string | null;
};

const MATCH_BASIS: Record<string, string> = {
  "original-title": "original title",
  isbn: "ISBN",
  asin: "ASIN",
  title: "untranslated title",
  "series-volume": "series and volume",
};

export function editionResolution(details: unknown): EditionResolution | null {
  if (!details || typeof details !== "object" || Array.isArray(details)) {
    return null;
  }
  const value = (details as Record<string, unknown>).edition_resolution;
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  return value as EditionResolution;
}

export function matchBasisLabel(value: string | null | undefined): string {
  if (!value) return "";
  return MATCH_BASIS[value] ?? value.replaceAll("-", " ");
}

/** Why a source result appeared: the catalog title or a Polish edition term. */
export function queryKeyLabel(value: string): string {
  if (value === "book") return "catalog title";
  if (value.startsWith("edition:title")) return "Polish edition title";
  if (value.startsWith("edition:series")) return "Polish edition series";
  if (value.startsWith("edition:author")) return "author";
  if (value.startsWith("series")) return "catalog series";
  return value.replaceAll(":", " ");
}

/** Human label for a resolved edition, e.g. `“Bratobójca” of “Kinslayer”`. */
export function editionLabel(edition: EditionResolution): string {
  const title = edition.title || "Polish edition";
  return edition.original_title
    ? `“${title}” of “${edition.original_title}”`
    : `“${title}”`;
}
