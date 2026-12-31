import type { Metadata } from "next";
import { getT } from "@/lib/i18n-server";
import {
  inLanguageOf,
  localeOf,
  localePath,
  nativeNameSuffix,
} from "@/lib/locale";
import { SITE_NAME, buildPageMetadata, pageHeading } from "@/lib/seo";
import { characterTitle } from "@/lib/character-title";
import type { Character } from "@/lib/api/types";
import JsonLd from "@/app/components/JsonLd";
import { buildCollectionPageJsonLd, buildBreadcrumbJsonLd } from "@/lib/jsonld";
import CharactersClient from "./CharactersClient";
import { fetchBetaAdditions } from "@/lib/beta-additions.server";
import { inCharacterOrder } from "@/lib/character-order";

const API =
  process.env.API_INTERNAL_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://localhost:8000";

type Props = { params: Promise<{ locale: string }> };

async function fetchCharacters(locale: string): Promise<Character[]> {
  try {
    const res = await fetch(`${API}/api/characters?lang=${locale}`, {
      next: { revalidate: 300 },
    });
    return res.ok ? await res.json() : [];
  } catch {
    return [];
  }
}

function characterNameList(characters: Character[]): string[] {
  return inCharacterOrder(characters, (c) => c.id).map((c) =>
    c.name.replace(/^The /, ""),
  );
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const locale = localeOf((await params).locale);
  const t = await getT(locale);
  const characters = await fetchCharacters(locale);
  const names = characterNameList(characters);
  const meta = buildPageMetadata({
    locale,
    path: "/characters",
    title: t("Characters"),
    description: t("characters_meta_description", {
      count: characters.length,
      names: names.join(", "),
    }),
  });
  // Title names every live character (see lib/character-title.ts); OG and
  // Twitter reuse it so the three never disagree.
  const title = characterTitle(
    pageHeading(locale, t("Characters")),
    names,
    SITE_NAME,
    nativeNameSuffix(locale),
  );
  return {
    ...meta,
    title: { absolute: title },
    openGraph: { ...meta.openGraph, title },
    twitter: { ...meta.twitter, title },
  };
}

export default async function CharactersPage({ params }: Props) {
  const locale = localeOf((await params).locale);
  const t = await getT(locale);
  const heading = pageHeading(locale, t("Characters"));
  const tagline = t("characters_tagline");
  const characters = await fetchCharacters(locale);
  const betaCharacters = await fetchBetaAdditions<Character>(
    "characters",
    locale,
  );
  const mainIds = new Set(characters.map((c) => c.id));
  const listed = inCharacterOrder(
    [...characters, ...betaCharacters.filter((c) => !mainIds.has(c.id))],
    (c) => c.id,
  );

  const jsonLd = [
    buildBreadcrumbJsonLd([
      { name: t("Home"), href: localePath(locale, "/") },
      { name: t("Characters"), href: localePath(locale, "/characters") },
    ]),
    buildCollectionPageJsonLd({
      name: "Slay the Spire 2 Characters",
      description: "All playable characters in Slay the Spire 2.",
      path: localePath(locale, "/characters"),
      inLanguage: inLanguageOf(locale),
      items: listed.map((c) => ({
        name: c.name,
        path: `/characters/${c.id.toLowerCase()}`,
      })),
    }),
  ];

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
      <JsonLd data={jsonLd} />
      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">{heading}</span>
      </h1>
      <p className="text-sm text-[var(--text-muted)] mb-6">{tagline}</p>

      <CharactersClient
        initialCharacters={characters}
        initialBeta={{ lang: locale, items: betaCharacters }}
      />
    </div>
  );
}
