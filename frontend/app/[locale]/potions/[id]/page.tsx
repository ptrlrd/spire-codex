import type { Metadata } from "next";
import { inLanguageOf, langQuery, localeOf, localePath } from "@/lib/locale";
import { entityFallbackDescription, uiText } from "@/lib/locale-server";
import { getT } from "@/lib/i18n-server";
import PotionDetail from "./PotionDetail";
import { Suspense } from "react";
import { fetchEntityStats } from "@/lib/entity-stats";
import {
  fetchPairings,
  fetchRelatedGroups,
  potionRelatedGroups,
} from "@/lib/entity-links";
import { buildEntitySummary } from "@/lib/entity-summary";
import {
  buildPageMetadata,
  clipMetaDescription,
  stripTags,
  stripTagsFlat,
  entityQualifier,
} from "@/lib/seo";
import JsonLd from "@/app/components/JsonLd";
import { kindPhrase } from "@/lib/kind-phrase";
import { buildDetailPageJsonLd, buildFAQPageJsonLd } from "@/lib/jsonld";
import { gameDataLastModIso } from "@/lib/content-dates";
import { redirectMissingEntity } from "@/lib/redirect-helpers";
import { betaOnlyVersion, fetchEntityRes } from "@/lib/entity-fetch";
import BetaOnlyScope from "@/app/components/BetaOnlyScope";
import { imageUrl } from "@/lib/image-url";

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
  const path = `/potions/${id}`;
  try {
    const res = await fetchEntityRes(
      `${API_INTERNAL}/api/potions/${id}${langQuery(locale)}`,
    );
    if (!res.ok)
      return buildPageMetadata({
        locale,
        path,
        title: t("Potion Not Found"),
        noIndex: true,
      });
    const potion = await res.json();
    const desc = stripTagsFlat(
      potion.description || "",
      potion.description_raw,
    );
    return buildPageMetadata({
      locale,
      path,
      noIndex: betaOnlyVersion(res) !== null,
      title: potion.name,
      entityType: t("Potion"),
      entityQualifier: entityQualifier({
        character: potion.pool,
        rarity: potion.rarity_key,
      }),
      description: clipMetaDescription(
        t("potion_meta_description", {
          name: potion.name,
          kind: kindPhrase("potion", potion.rarity),
          desc,
          hasDesc: desc ? "yes" : "no",
        }),
      ),
      ogType: "article",
      image: potion.image_url ? imageUrl(potion.image_url) : undefined,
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

export default async function Page({ params }: Props) {
  const { locale: rawLocale, id } = await params;
  const locale = localeOf(rawLocale);
  let jsonLd = null;
  let potion = null;
  let apiUnreachable = false;
  let betaVersion: string | null = null;
  try {
    const res = await fetchEntityRes(
      `${API_INTERNAL}/api/potions/${id}${langQuery(locale)}`,
    );
    if (res.ok) {
      betaVersion = betaOnlyVersion(res);
      potion = await res.json();
      const desc = stripTags(potion.description || "", potion.description_raw);
      const detailJsonLd = buildDetailPageJsonLd({
        name: potion.name,
        description:
          desc || entityFallbackDescription(locale, potion.name, "potion"),
        path: localePath(locale, `/potions/${id}`),
        imageUrl: potion.image_url ? imageUrl(potion.image_url) : undefined,
        category: "Potion",
        dateModified: await gameDataLastModIso(),
        inLanguage: inLanguageOf(locale),
        breadcrumbs: [
          { name: uiText(locale, "Home"), href: localePath(locale, "/") },
          {
            name: uiText(locale, "Potions"),
            href: localePath(locale, "/potions"),
          },
          { name: potion.name, href: localePath(locale, `/potions/${id}`) },
        ],
      });
      const faqQuestions = [
        {
          question: `What does ${potion.name} do in Slay the Spire 2?`,
          answer: desc || `${potion.name} is a potion in Slay the Spire 2.`,
        },
        {
          question: `How rare is ${potion.name}?`,
          answer: `${potion.name} is ${kindPhrase("potion", potion.rarity)}.`,
        },
      ];
      jsonLd =
        locale === "eng"
          ? [...detailJsonLd, buildFAQPageJsonLd(faqQuestions)]
          : detailJsonLd;
    }
  } catch {
    apiUnreachable = true;
  }
  // Fail the render (500) instead of ISR-caching a contentless shell.
  if (apiUnreachable) throw new Error("entity API unreachable");
  if (!potion) redirectMissingEntity("potions", id, locale);
  // Server-render the community stats into the HTML (unique, crawlable data).
  const [initialStats, initialPairings, initialRelated] = await Promise.all([
    fetchEntityStats("potions", id),
    fetchPairings("potions", id, locale),
    fetchRelatedGroups(id, potionRelatedGroups(potion, locale)),
  ]);
  const summary = buildEntitySummary(initialStats, initialPairings, null);
  return (
    <>
      {jsonLd && <JsonLd data={jsonLd} />}
      <BetaOnlyScope version={betaVersion} type="potions" id={id}>
        <Suspense fallback={null}>
          <PotionDetail
            initialPotion={potion}
            initialStats={initialStats}
            initialPairings={initialPairings}
            initialRelated={initialRelated}
            summary={summary}
          />
        </Suspense>
      </BetaOnlyScope>
    </>
  );
}
