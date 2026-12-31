import { getT } from "@/lib/i18n-server";
import type { Metadata } from "next";
import { inLanguageOf, langQuery, localeOf, localePath } from "@/lib/locale";
import { entityFallbackDescription, uiText } from "@/lib/locale-server";
import CardDetail from "./CardDetail";
import { fetchEntityStats } from "@/lib/entity-stats";
import {
  fetchDraftRecs,
  fetchPairings,
  fetchRelatedGroups,
  relatedCardGroups,
} from "@/lib/entity-links";
import { Suspense } from "react";
import { buildEntitySummary } from "@/lib/entity-summary";
import {
  stripTags,
  stripTagsFlat,
  clipMetaDescription,
  buildPageMetadata,
  entityQualifier,
} from "@/lib/seo";
import JsonLd from "@/app/components/JsonLd";
import { kindPhrase } from "@/lib/kind-phrase";
import { cardStatsSentence, cardTitleHook } from "@/lib/card-meta";
import { resolveBracket } from "@/lib/entity-cohort";
import { DEFAULT_SOLO_BRACKET } from "@/lib/content-brackets";
import type { BracketStat } from "@/app/components/EntityRunStats";
import { buildDetailPageJsonLd, buildFAQPageJsonLd } from "@/lib/jsonld";
import { gameDataLastModIso } from "@/lib/content-dates";
import { redirectMissingEntity } from "@/lib/redirect-helpers";
import { betaOnlyVersion, fetchEntityRes } from "@/lib/entity-fetch";
import BetaOnlyScope from "@/app/components/BetaOnlyScope";
import { cardOgImages } from "@/lib/image-url";
import { fetchBetaRenderVersion } from "@/lib/beta-render-version.server";
import { enchantmentsForCard } from "@/lib/card-enchantments";
import {
  fetchCardCatalog,
  fetchEnchantmentCatalog,
  fetchGlossaryCatalog,
  fetchKeywordCatalog,
  fetchOrbCatalog,
  fetchPowerCatalog,
  fetchSpawnedCards,
} from "@/lib/entity-catalogs";
import { entityNameLinks, mentionedIn } from "@/lib/rich-links";

// 1h on-demand ISR. force-static + revalidate forces Next.js to
// cache even with async-params pages, without it, Next 15+ sees
// `await params` and marks the page dynamic, emitting
// `Cache-Control: no-store` which makes CF refuse to cache.
// dynamicParams=true (default) means any [id] is generated on demand
// then cached for the revalidate window.
export const dynamic = "force-static";
export const revalidate = 3600;

const API_INTERNAL =
  process.env.API_INTERNAL_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://localhost:8000";
const API_PUBLIC =
  process.env.NEXT_PUBLIC_SITE_URL || process.env.NEXT_PUBLIC_API_URL || "";

type Props = { params: Promise<{ locale: string; id: string }> };

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { locale: rawLocale, id } = await params;
  const locale = localeOf(rawLocale);
  const t = await getT(locale);
  const path = `/cards/${id}`;
  try {
    const res = await fetchEntityRes(
      `${API_INTERNAL}/api/cards/${id}${langQuery(locale)}`,
      {
        next: { revalidate: 3600 },
      },
    );
    if (!res.ok)
      return buildPageMetadata({
        locale,
        path,
        title: t("Card Not Found"),
        noIndex: true,
      });
    const card = await res.json();
    const soloStats = await fetchSoloStats(id);
    const color = (card.color || "").replace(/^\w/, (c: string) =>
      c.toUpperCase(),
    );
    const descFlat = stripTagsFlat(
      card.description || "",
      card.description_raw,
    );
    const keywords = card.keywords?.length
      ? ` Keywords: ${card.keywords.join(", ")}.`
      : "";
    // Full game-rendered card (base + upgraded) as the share image, English.
    const betaOnly = betaOnlyVersion(res) !== null;
    const ogImages = cardOgImages(
      card,
      "eng",
      betaOnly ? "beta" : "stable",
      betaOnly ? await fetchBetaRenderVersion() : undefined,
    );
    return buildPageMetadata({
      locale,
      path,
      noIndex: betaOnlyVersion(res) !== null,
      title: card.name,
      entityType: t("Card"),
      entityQualifier:
        entityQualifier({ character: card.color }) ||
        entityQualifier({ kind: card.type_key }),
      entityHook: cardTitleHook(soloStats, card.upgrade_description),
      description: clipMetaDescription(
        t("card_meta_description", {
          name: card.name,
          kind: kindPhrase(
            "card",
            card.is_x_cost || card.cost == null
              ? "X-cost"
              : card.cost < 0
                ? ""
                : `${card.cost}-cost`,
            color,
            card.rarity,
            card.type,
          ),
          descFlat,
          keywords,
          stats: cardStatsSentence(soloStats),
        }),
      ),
      ogType: "article",
      image: ogImages[0]?.url,
    });
  } catch {
    return buildPageMetadata({
      locale,
      path,
      title: t("Database"),
      noIndex: true,
    });
  }
}

async function fetchSoloStats(id: string): Promise<BracketStat | null> {
  const stats = await fetchEntityStats("cards", id);
  return stats ? resolveBracket(stats, DEFAULT_SOLO_BRACKET).block : null;
}

export default async function Page({ params }: Props) {
  const { locale: rawLocale, id } = await params;
  const locale = localeOf(rawLocale);
  let jsonLd = null;
  let card = null;
  let apiUnreachable = false;
  let betaVersion: string | null = null;
  try {
    const res = await fetchEntityRes(
      `${API_INTERNAL}/api/cards/${id}${langQuery(locale)}`,
      {
        next: { revalidate: 3600 },
      },
    );
    if (res.ok) {
      betaVersion = betaOnlyVersion(res);
      card = await res.json();
      const desc = stripTags(card.description || "", card.description_raw);
      const detailJsonLd = buildDetailPageJsonLd({
        name: card.name,
        description:
          desc || entityFallbackDescription(locale, card.name, "card"),
        path: localePath(locale, `/cards/${id}`),
        imageUrl: cardOgImages(
          card,
          "eng",
          betaVersion ? "beta" : "stable",
          betaVersion ? await fetchBetaRenderVersion() : undefined,
        )[0]?.url,
        category: "Card",
        dateModified: await gameDataLastModIso(),
        inLanguage: inLanguageOf(locale),
        breadcrumbs: [
          { name: uiText(locale, "Home"), href: localePath(locale, "/") },
          { name: uiText(locale, "Cards"), href: localePath(locale, "/cards") },
          { name: card.name, href: localePath(locale, `/cards/${id}`) },
        ],
      });
      const costText = card.is_x_cost
        ? "X energy"
        : card.is_x_star_cost
          ? "X stars"
          : card.star_cost
            ? `${card.star_cost} star(s)`
            : `${card.cost} energy`;
      const faqQuestions = [
        {
          question: `What does ${card.name} do in Slay the Spire 2?`,
          answer: desc || `${card.name} is a card in Slay the Spire 2.`,
        },
        {
          question: `How much does ${card.name} cost?`,
          answer: `${card.name} costs ${costText}.`,
        },
        {
          question: `What type of card is ${card.name}?`,
          answer: `${card.name} is ${kindPhrase("card", card.rarity, card.type)} for ${card.color}.`,
        },
      ];
      if (card.keywords?.length) {
        faqQuestions.push({
          question: `Does ${card.name} have any keywords?`,
          answer: `Yes, ${card.name} has: ${card.keywords.join(", ")}.`,
        });
      }
      jsonLd =
        locale === "eng"
          ? [...detailJsonLd, buildFAQPageJsonLd(faqQuestions)]
          : detailJsonLd;
    }
  } catch {
    // Network / DNS / backend-down. Don't redirect blindly here, if
    // the backend is offline we'd send every detail page request into
    // a 308 storm at the hub. Fall through to render the client
    // component, which has its own retry-on-mount + Not Found UI.
    apiUnreachable = true;
  }
  // 308 unknown IDs to the cards list so search engines transfer
  // link equity and humans land on something useful.
  // Fail the render (500) instead of ISR-caching a contentless shell.
  if (apiUnreachable) throw new Error("entity API unreachable");
  if (!card) redirectMissingEntity("cards", id, locale);
  // Server-render the community stats into the HTML (unique, crawlable data).
  const [initialStats, initialPairings, initialRecs, initialRelated] =
    await Promise.all([
      fetchEntityStats("cards", id),
      fetchPairings("cards", id, locale),
      fetchDraftRecs("cards", id, locale),
      fetchRelatedGroups(
        id,
        relatedCardGroups(id, card.keywords, card.tags, locale),
      ),
    ]);
  const summary = buildEntitySummary(
    initialStats,
    initialPairings,
    initialRecs,
  );
  // Tooltip catalogs and name links for the description: fetched once per
  // render here so keyword and entity links land in the server HTML.
  const cardEnchantments = enchantmentsForCard(id);
  const [keywords, powers, glossary, orbs, cards, spawnedCards, enchantments] =
    await Promise.all([
      fetchKeywordCatalog(locale),
      fetchPowerCatalog(locale),
      fetchGlossaryCatalog(locale),
      fetchOrbCatalog(locale),
      fetchCardCatalog(locale),
      fetchSpawnedCards(card.spawns_cards ?? [], locale),
      cardEnchantments.length ? fetchEnchantmentCatalog(locale) : [],
    ]);
  return (
    <>
      {jsonLd && <JsonLd data={jsonLd} />}
      <BetaOnlyScope version={betaVersion} type="cards" id={id}>
        <Suspense fallback={null}>
          <CardDetail
            initialCard={card}
            initialEnchantments={cardEnchantments}
            initialStats={initialStats}
            initialPairings={initialPairings}
            initialRecs={initialRecs}
            initialRelated={initialRelated}
            summary={summary}
            initialCatalogs={{
              keywords,
              powers: mentionedIn(powers, card).map(
                ({ id, name, description, type, image_url }) => ({
                  id,
                  name,
                  description,
                  type,
                  image_url,
                }),
              ),
              glossary: mentionedIn(glossary, card),
              orbs: mentionedIn(orbs, card),
              spawnedCards,
              enchantments: enchantments
                .filter((e) => cardEnchantments.includes(e.id.toLowerCase()))
                .map(({ id, name }) => ({ id, name })),
            }}
            initialEntityLinks={entityNameLinks(
              mentionedIn(cards, card),
              "cards",
              card.id,
            )}
          />
        </Suspense>
      </BetaOnlyScope>
    </>
  );
}
