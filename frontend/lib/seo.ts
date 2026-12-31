import type { Metadata } from "next";
import {
  SUPPORTED_LANGS,
  LANG_HREFLANG,
  LANG_GAME_NAME,
  LANG_NAMES,
  LANG_OG_LOCALE,
} from "./languages";
import { agreeRussianPlurals } from "./russian-plurals";
import { cleanTemplateVars } from "./template-vars";
import type { Locale } from "@/i18n/routing";

export const SITE_URL =
  process.env.NEXT_PUBLIC_SITE_URL || "https://spire-codex.com";
export const SITE_NAME = "Spire Codex";
// Default social card for all non-home pages. The black-background
// silent logo composition reads as a self-contained brand asset on any
// surface (Twitter, Discord, FB) and replaces the older
// `og-image.png` which is left in `public/` for backwards-compat with
// any external links already pointing at it.
export const DEFAULT_OG_IMAGE = `${SITE_URL}/spire-codex-white-silent-black-background.png`;

// Bare-logo asset used on the home page only (transparent background,
// no decoration). Pages that want the bare logo instead of the branded
// composition import this directly.
export const HOME_OG_IMAGE = `${SITE_URL}/spire-codex-black-final.png`;

/**
 * Title suffixes. English keeps the long-standing "%s - Slay the Spire 2 (sts2) |
 * Spire Codex" shape; every other locale reads "<game name in that language>
 * %s | Spire Codex (<native language name>)". Entity detail pages compose
 * differently, see `entityTitle`.
 */
export const TITLE_TEMPLATE = `%s - Slay the Spire 2 (sts2) | ${SITE_NAME}`;
export const TITLE_DEFAULT = `Database - Slay the Spire 2 (sts2) | ${SITE_NAME}`;

/** The game's name, untranslated in every locale, inside entity detail titles. */
export const GAME_NAME = "Slay the Spire 2";

/**
 * Full `<title>` for an entity detail page: the game name sits between the
 * entity and its translated type word ("Bash - Slay the Spire 2 Card | Spire
 * Codex") and "(sts2)" lives in the page's meta description instead.
 */
export function entityTitle(
  locale: Locale,
  name: string,
  type: string,
  qualifier?: string,
  hook?: string,
): string {
  if (locale === "eng" && hook)
    return `${name} - STS2 ${[qualifier, type].filter(Boolean).join(" ")}: ${hook} | ${SITE_NAME}`;
  if (locale === "eng" && qualifier)
    return `${name} - ${qualifier} ${type} - ${GAME_NAME} | ${SITE_NAME}`;
  const base = `${name} - ${GAME_NAME} ${type}`;
  return locale === "eng"
    ? `${base} | ${SITE_NAME}`
    : `${base} | ${SITE_NAME} (${LANG_NAMES[locale]})`;
}

const TITLE_CHARACTERS = new Set([
  "ironclad",
  "silent",
  "defect",
  "regent",
  "fool",
  "necrobinder",
  "colorless",
]);
const TITLE_RARITIES = new Set([
  "Basic",
  "Common",
  "Uncommon",
  "Rare",
  "Ancient",
  "Starter",
  "Shop",
  "Event",
]);

/** English words that sit before the type word in an entity title: "Ironclad Rare Skill". */
export function entityQualifier(parts: {
  character?: string | null;
  rarity?: string | null;
  kind?: string | null;
}): string {
  const character = (parts.character ?? "").toLowerCase();
  return [
    TITLE_CHARACTERS.has(character)
      ? character.replace(/^\w/, (c) => c.toUpperCase())
      : "",
    parts.rarity && TITLE_RARITIES.has(parts.rarity) ? parts.rarity : "",
    parts.kind ?? "",
  ]
    .filter(Boolean)
    .join(" ");
}

/** The game's name as the locale writes it. */
export function gameName(locale: Locale): string {
  return locale === "eng" ? "Slay the Spire 2 (sts2)" : LANG_GAME_NAME[locale];
}

/** `<title>` for a page from its own segment only ("Relics", "Bash - Card"). */
export function pageTitle(locale: Locale, segment: string): string {
  if (locale === "eng") return TITLE_TEMPLATE.replace("%s", () => segment);
  return `${LANG_GAME_NAME[locale]} ${segment} | ${SITE_NAME} (${LANG_NAMES[locale]})`;
}

/** The h1 for a hub page: the game name in the reader's language plus the page's own name. */
export function pageHeading(locale: Locale, segment: string): string {
  const game = locale === "eng" ? "Slay the Spire 2" : gameName(locale);
  return `${game} ${segment}`;
}

export function hreflangOf(locale: Locale): string {
  return locale === "eng" ? "en" : LANG_HREFLANG[locale];
}

export function ogLocaleOf(locale: Locale): string {
  return locale === "eng" ? "en_US" : LANG_OG_LOCALE[locale];
}

/**
 * Build the `alternates.languages` map for a bare path, pointing to every
 * locale variant plus `x-default`. Bidirectional hreflang is what lets each
 * localized copy index on its own instead of competing with the English one.
 * The home page localizes to `/<code>`, never `/<code>/`: the trailing-slash
 * form 308s and hreflang must not point at a redirect.
 */
export function buildLanguageAlternates(path: string): Record<string, string> {
  const trimmed = path.startsWith("/") ? path : `/${path}`;
  const map: Record<string, string> = {
    en: `${SITE_URL}${trimmed}`,
    "x-default": `${SITE_URL}${trimmed}`,
  };
  const suffix = trimmed === "/" ? "" : trimmed;
  for (const code of SUPPORTED_LANGS) {
    map[LANG_HREFLANG[code]] = `${SITE_URL}/${code}${suffix}`;
  }
  return map;
}

/** The URL path for `path` in this locale: bare for English, prefixed otherwise. The one implementation, shared by metadata and JSON-LD. */
export function localizedPath(locale: Locale, path: string): string {
  const bare = path.startsWith("/") ? path : `/${path}`;
  if (locale === "eng") return bare;
  return bare === "/" ? `/${locale}` : `/${locale}${bare}`;
}

export interface PageMetadataInput {
  locale: Locale;
  /** Bare path, never locale-prefixed: "/relics", "/cards/strike", "/". */
  path: string;
  /**
   * This page's own segment, already translated ("Relics", "Bash - Card").
   * On entity pages pass the entity's name here and its translated type
   * word as `entityType`.
   */
  title: string;
  /**
   * Entity detail pages: the entity's translated type word ("Card"). The
   * title becomes "<Name> - Slay the Spire 2 <Type>" via `entityTitle`
   * instead of the "%s - Slay the Spire 2 (sts2)" composition.
   */
  entityType?: string;
  /** English-only words before the type word ("Ironclad Rare Skill"), see `entityQualifier`. */
  entityQualifier?: string;
  /** English-only reason to click, after the type word ("Win Rate & Upgrade"). Replaces the game name with "STS2" to keep the title short. */
  entityHook?: string;
  description?: string;
  ogType?: "website" | "article" | "profile";
  image?: string;
  /** Keep the page out of the index in every locale. */
  noIndex?: boolean;
  /** Canonical that lives elsewhere (a Steam article, the clean URL of a filtered view). Relative paths are fine. */
  canonical?: string;
  /** Set false on a page whose canonical points elsewhere: a page that is not its own canonical must not advertise hreflang. */
  hreflang?: boolean;
  /**
   * The page body is English-only content (guides, run shares): every locale
   * canonicalizes to the English URL, no hreflang is advertised, and the
   * non-English copies are noindex so readers keep their chrome language
   * without creating duplicates.
   */
  supressLanguageAlternates?: boolean;
}

/** Next `Metadata` for any page in any locale: title, description, Open Graph, Twitter, canonical, hreflang and robots from one call. */
export function buildPageMetadata({
  locale,
  description,
  path,
  title,
  entityType,
  entityQualifier: qualifier,
  entityHook,
  ogType,
  image,
  noIndex,
  canonical: canonicalOverride,
  hreflang,
  supressLanguageAlternates,
}: PageMetadataInput): Metadata {
  const canonical =
    canonicalOverride ??
    localizedPath(supressLanguageAlternates ? "eng" : locale, path);
  const fullTitle =
    entityType === undefined
      ? pageTitle(locale, title)
      : entityTitle(locale, title, entityType, qualifier, entityHook);
  const hidden =
    noIndex === true ||
    (supressLanguageAlternates === true && locale !== "eng");
  const alternates =
    hreflang !== false &&
    !hidden &&
    !supressLanguageAlternates &&
    !canonicalOverride;
  return {
    title: { absolute: fullTitle },
    description,
    openGraph: {
      title: fullTitle,
      description,
      url: canonical.startsWith("http") ? canonical : `${SITE_URL}${canonical}`,
      type: ogType ?? "website",
      siteName: SITE_NAME,
      locale: ogLocaleOf(locale),
      images: [{ url: image ?? DEFAULT_OG_IMAGE }],
    },
    alternates: {
      canonical,
      languages: alternates ? buildLanguageAlternates(path) : undefined,
    },
    twitter: {
      card: "summary_large_image",
      title: fullTitle,
      description,
      ...(image ? { images: [image] } : {}),
    },
    ...(hidden ? { robots: { index: false, follow: true } } : {}),
  };
}

/**
 * Stand-ins for text the game only knows at runtime, applied before the page
 * renderer's own substitutions. The page leaves these blank or raw, which in
 * a meta description reads as a broken sentence.
 */
function fillRuntimeText(text: string): string {
  return (
    text
      .replace(
        /\[(?:ApplierName|Applier\.StringValue|TargetPlayer|Card)\]/g,
        "X",
      )
      // Values the parser emptied out: "[]", "{}" and an empty number span
      // ("Increases attack damage by [blue][/blue].").
      .replace(/\[\]|\{\}|\[blue\]\[\/blue\]/g, "X")
      // {Var:plural(ru):one|few|many} takes its last form,
      // {Var:choose(gender):a|b} its first.
      .replace(
        /\{\w+:(plural|choose)\(\w+\):([^{}]*)\}/g,
        (_m, kind: string, forms: string) => {
          const options = forms.split("|");
          return kind === "plural" ? options[options.length - 1] : options[0];
        },
      )
      .replace(/plural\(\w+\):/g, "")
  );
}

// Far above any real description (under 700 characters); it bounds the cost
// of the quadratic cases in the regexes below.
const MAX_DESCRIPTION_INPUT = 5000;

/** Drop balanced {...} groups, nested ones included, in one pass. */
function dropBraceGroups(text: string): string {
  const open: number[] = [];
  const groups: [number, number][] = [];
  for (let i = 0; i < text.length; i++) {
    if (text[i] === "{") open.push(i);
    else if (text[i] === "}" && open.length) {
      const start = open.pop()!;
      while (groups.length && groups[groups.length - 1][0] > start)
        groups.pop();
      groups.push([start, i]);
    }
  }
  let kept = "";
  let from = 0;
  for (const [start, end] of groups) {
    kept += text.slice(from, start);
    from = end + 1;
  }
  return kept + text.slice(from);
}

/**
 * Plain-text form of a game description for meta tags and JSON-LD: formatting
 * tags are dropped and runtime values read as "X", as they do on the page.
 * The result never holds a bracket or brace. `raw` is the entity's
 * `description_raw`, which Russian needs for plural agreement.
 */
export function stripTags(text: string, raw?: string | null): string {
  let input = text.slice(0, MAX_DESCRIPTION_INPUT);
  if (raw && input.includes("plural(ru):"))
    input = agreeRussianPlurals(input, raw.slice(0, MAX_DESCRIPTION_INPUT));
  const tagless = cleanTemplateVars(fillRuntimeText(input))
    .replace(/\[(energy|star):(\d+|X)\]/g, (_m, icon: string, count: string) =>
      icon === "energy" ? `${count} Energy` : `${count} Star`,
    )
    .replace(/\[\/?\w+(?:[ =:][^[\]]*)?\]/g, "");
  const plain = dropBraceGroups(tagless)
    // Whatever is left belongs to markup this helper does not know.
    .replace(/[[\]{}]/g, "")
    .replace(/\s{2,}/g, " ")
    .trim();
  // A dropped placeholder can strand the space before a full stop or comma.
  return /\{|\[(?!\/?[a-z]+\]|energy:|star:)/.test(input)
    ? plain.replace(/ +(?=[.,](?:\s|$))/g, "")
    : plain;
}

/** Strip tags and collapse all newlines into a single line for meta descriptions. */
export function stripTagsFlat(text: string, raw?: string | null): string {
  return stripTags(text, raw)
    .replace(/\n/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
}

/**
 * Clip a meta-description-style string to Google's effective SERP
 * window (~160 chars). Truncates on a word boundary and appends an
 * ellipsis when the input overflows; passes short inputs through
 * unchanged. Use on detail-page `metadata.description` values so a
 * card with a long resolved description doesn't get cut mid-word in
 * Google search.
 */
export function clipMetaDescription(text: string, max = 160): string {
  if (!text) return text;
  const flat = text
    .replace(/\n/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
  if (flat.length <= max) return flat;
  // Reserve 1 char for the ellipsis we append. Slice to (max-1), then
  // back up to the previous word boundary so we don't truncate
  // mid-word.
  const sliced = flat.slice(0, max - 1);
  const lastSpace = sliced.lastIndexOf(" ");
  const cut = lastSpace > 80 ? sliced.slice(0, lastSpace) : sliced;
  return cut.replace(/[\s\p{P}]+$/u, "") + "…";
}
