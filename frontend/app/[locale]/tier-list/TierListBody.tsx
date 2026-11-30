import {
  gameNameFor,
  hreflangOf,
  inLanguageOf,
  langQuery,
  localePath,
  type Locale,
} from "@/lib/locale";
import { getT } from "@/lib/i18n-server";
import type { TFn } from "@/lib/i18n";
import { Link } from "@/i18n/navigation";
import JsonLd from "@/app/components/JsonLd";
import {
  buildBreadcrumbJsonLd,
  buildCollectionPageJsonLd,
  buildFAQPageJsonLd,
} from "@/lib/jsonld";
import ScoreBadge from "@/app/components/ScoreBadge";
import { imageUrl } from "@/lib/image-url";
import LocalizedCardImage from "@/app/components/LocalizedCardImage";
import { LANG_HREFLANG, type LangCode } from "@/lib/languages";
import { fmtDatePacific } from "@/lib/pacific";
import Thumb from "@/app/components/Thumb";

const API_INTERNAL =
  process.env.API_INTERNAL_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://localhost:8000";

// Section tiles + their labels. The labels route through t(lang) so the
// localized /[lang]/tier-list variant resolves them; the base route passes
// "eng" and gets the English source strings back.
function sections(t: TFn) {
  return [
    {
      href: "/tier-list/cards",
      label: t("Card Tier List"),
      description:
        "All 576 cards ranked S → F. Filter by character (Ironclad, Silent, Defect, Necrobinder, Regent, Fool).",
      accent: "from-warning/20 to-warning/10 border-warning/40",
    },
    {
      href: "/tier-list/relics",
      label: t("Relic Tier List"),
      description:
        "289 relics ranked across every pool. Filter by Shared, Boss, Shop, Event, or character.",
      accent: "from-success/20 to-success/10 border-success/40",
    },
    {
      href: "/tier-list/potions",
      label: t("Potion Tier List"),
      description:
        "All 63 potions ranked. Smaller pool, easier to memorize the top picks.",
      accent: "from-info/20 to-info/10 border-info/40",
    },
  ];
}

interface TopEntity {
  id: string;
  name: string;
  image_url: string | null;
  score: number;
  picks?: number;
  winRate?: number;
}

interface ScoresResponse {
  [id: string]: {
    score: number | null;
    picks: number;
    wins: number;
    win_rate: number;
  };
}

interface ApiEntity {
  id: string;
  name: string;
  image_url: string | null;
}

// Pull the top-N scoring entities for one type by joining the bulk
// scores endpoint against the entity list. Falls back to [] on any
// fetch error so the page still renders gracefully.
async function fetchTopEntities(
  type: "cards" | "relics" | "potions",
  count: number,
  order: "top" | "bottom" = "top",
  lang: Locale = "eng",
): Promise<TopEntity[]> {
  try {
    const [entitiesRes, scoresRes] = await Promise.all([
      fetch(`${API_INTERNAL}/api/${type}?channel=all${langQuery(lang, "&")}`, {
        next: { revalidate: 1800 },
      }),
      fetch(`${API_INTERNAL}/api/runs/scores/${type}`, {
        next: { revalidate: 300 },
      }),
    ]);
    if (!entitiesRes.ok || !scoresRes.ok) return [];
    const entities = (await entitiesRes.json()) as ApiEntity[];
    const scores = (await scoresRes.json()) as ScoresResponse;
    const enriched: TopEntity[] = [];
    for (const e of entities) {
      const sc = scores[e.id.toUpperCase()];
      const s = sc?.score;
      if (s == null) continue;
      // For the underperforming list, ignore tiny-sample noise.
      if (order === "bottom" && (sc?.picks ?? 0) < 3) continue;
      enriched.push({
        id: e.id,
        name: e.name,
        image_url: e.image_url,
        score: s,
        picks: sc?.picks,
        winRate: sc?.win_rate,
      });
    }
    enriched.sort((a, b) =>
      order === "bottom" ? a.score - b.score : b.score - a.score,
    );
    return enriched.slice(0, count);
  } catch {
    return [];
  }
}

// Real Q&A targeting People-Also-Ask boxes for STS2 tier-list searches.
// Answers are factual and short (Google strips long answers from rich
// results). Updated values are computed at request time from the live
// score data so they don't go stale.
function buildFaqEntries(
  top: { cards: TopEntity[]; relics: TopEntity[]; potions: TopEntity[] },
  t: TFn,
) {
  const faqs: { question: string; answer: string }[] = [];

  if (top.cards.length) {
    faqs.push({
      question: t("What is the best card in Slay the Spire 2?"),
      answer: t(
        "Based on community win-rate data, {name} (Codex Score {score}) is currently the highest-rated card across all characters. Tier rankings update every 30 minutes as new runs are submitted.",
        { name: top.cards[0].name, score: top.cards[0].score },
      ),
    });
  }
  if (top.relics.length) {
    faqs.push({
      question: t("What is the best relic in Slay the Spire 2?"),
      answer: t(
        "{name} sits at the top of the relic tier list with a Codex Score of {score}, derived from community-submitted run win rates with Bayesian shrinkage so low-pick outliers don't dominate the rankings.",
        { name: top.relics[0].name, score: top.relics[0].score },
      ),
    });
  }
  if (top.potions.length) {
    faqs.push({
      question: t("What is the best potion in Slay the Spire 2?"),
      answer: t(
        "{name} (Codex Score {score}) is the top-rated potion based on the win rate of runs that included it.",
        { name: top.potions[0].name, score: top.potions[0].score },
      ),
    });
  }
  faqs.push(
    {
      question: t("How is the Slay the Spire 2 tier list calculated?"),
      answer: t(
        "Every card, relic, and potion gets a 0–100 Codex Score based on the win rate of submitted runs that included it, shrunk toward the global baseline using Bayesian methods so a 5-pick perfect record doesn't outrank a 500-pick reliable one. Scores then map to letter grades S through F.",
      ),
    },
    {
      question: t("How often is the tier list updated?"),
      answer: t(
        "Scores rebuild every 30 minutes as new community runs are submitted. The tier list reflects the current meta after the most recent game patch.",
      ),
    },
    {
      question: t("Is there a tier list per character?"),
      answer: t(
        "Yes, the cards tier list filters to Ironclad, Silent, Defect, Necrobinder, Regent, Fool, or Colorless. The relics tier list filters by pool. Each filtered view is its own page targeting that character or pool specifically.",
      ),
    },
  );
  return faqs;
}

// Shared page body. Both the base /tier-list route (lang="eng") and the
// localized /[lang]/tier-list route render this, so the JSX lives in one
// place and only the language threaded through t() differs.
export async function TierListBody({ lang }: { lang: Locale }) {
  const t = await getT(lang);
  const secs = sections(t);
  const inLanguage = inLanguageOf(lang);
  // Server-render the top-5 of each type so the page has rich content
  // above the fold (helps SEO crawlers understand the page is a
  // ranked tier list, not just a navigation hub).
  const [topCards, topRelics, topPotions, bottomCards] = await Promise.all([
    fetchTopEntities("cards", 5, "top", lang),
    fetchTopEntities("relics", 5, "top", lang),
    fetchTopEntities("potions", 5, "top", lang),
    fetchTopEntities("cards", 5, "bottom", lang),
  ]);

  // ISO 8601 date for the visible "updated" line. force-dynamic means
  // this is fresh on every request, Google rewards visible-recent
  // dates on tier-list-style pages.
  const updatedDate = fmtDatePacific(
    new Date(),
    {
      year: "numeric",
      month: "long",
      day: "numeric",
    },
    hreflangOf(lang),
  );

  const faqs = buildFaqEntries(
    { cards: topCards, relics: topRelics, potions: topPotions },
    t,
  );

  const jsonLd = [
    buildBreadcrumbJsonLd([
      { name: t("Home"), href: localePath(lang, "/") },
      { name: t("Tier List"), href: localePath(lang, "/tier-list") },
    ]),
    buildCollectionPageJsonLd({
      name: `${gameNameFor(lang, "Slay the Spire 2")} ${t("Tier List")}`,
      description: t(
        "Every card, relic, and potion in Slay the Spire 2 ranked S through F using community win-rate data.",
      ),
      path: localePath(lang, "/tier-list"),
      items: secs.map((s) => ({ name: s.label, path: s.href })),
      inLanguage,
    }),
    buildFAQPageJsonLd(faqs),
  ];

  const previewBlocks: {
    title: string;
    href: string;
    entities: TopEntity[];
    route: string;
  }[] = [
    {
      title: t("Top-tier Cards right now"),
      href: "/tier-list/cards",
      route: "cards",
      entities: topCards,
    },
    {
      title: t("Top-tier Relics right now"),
      href: "/tier-list/relics",
      route: "relics",
      entities: topRelics,
    },
    {
      title: t("Top-tier Potions right now"),
      href: "/tier-list/potions",
      route: "potions",
      entities: topPotions,
    },
  ];

  return (
    <div className="mx-auto max-w-[1400px] px-3 sm:px-5 py-6">
      <JsonLd data={jsonLd} />

      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">
          {gameNameFor(lang)} {t("Tier List")}
        </span>
      </h1>
      <p className="text-sm text-[var(--text-muted)] mb-2">
        {t("Updated")}{" "}
        <time dateTime={new Date().toISOString()}>{updatedDate}</time> ·{" "}
        {t("Scores rebuild every 30 minutes.")}
      </p>
      <p className="text-base text-[var(--text-secondary)] mb-8 max-w-3xl leading-relaxed">
        {t(
          "Every card, relic, and potion in Slay the Spire 2 ranked S through F using community win-rate data.",
        )}{" "}
        {t(
          "Tiers are derived from the Codex Score, a Bayesian-shrunk metric that compares each entity's win rate to the global baseline, so a 5-pick perfect-record card doesn't outrank a 500-pick reliable one.",
        )}{" "}
        {t(
          "Click any tier list below to see the full ranking with character or pool filters.",
        )}{" "}
        <Link
          prefetch={false}
          href="/stats/scoring"
          className="text-[var(--accent-gold)] hover:underline"
        >
          {t("How is the score calculated?")}
        </Link>
      </p>

      {/* Section navigation tiles */}
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-12">
        {secs.map((s) => (
          <Link
            prefetch={false}
            key={s.href}
            href={s.href}
            className={`block p-5 rounded-lg border bg-gradient-to-br ${s.accent} hover:scale-[1.02] transition-transform`}
          >
            <h2 className="text-lg font-bold text-[var(--text-primary)] mb-2">
              {s.label}
            </h2>
            <p className="text-xs text-[var(--text-secondary)] leading-relaxed">
              {t(s.description)}
            </p>
          </Link>
        ))}
      </div>

      {/* Top-tier preview rows, concrete content above the fold so SEO
          crawlers immediately see this page is a ranked list, not a
          nav hub. Each row links straight to the full tier list. */}
      {previewBlocks.some((b) => b.entities.length > 0) && (
        <section className="mb-12">
          <h2 className="text-xl font-semibold text-[var(--accent-gold)] mb-4">
            {t("What's top tier right now")}
          </h2>
          <div className="space-y-4">
            {previewBlocks.map((block) =>
              block.entities.length === 0 ? null : (
                <div
                  key={block.href}
                  className="p-4 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)]"
                >
                  <div className="flex items-baseline justify-between mb-3">
                    <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                      {block.title}
                    </h3>
                    <Link
                      prefetch={false}
                      href={block.href}
                      className="text-xs text-[var(--accent-gold)] hover:underline"
                    >
                      {t("View full list")} →
                    </Link>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {block.entities.map((ent) =>
                      block.route === "cards" ? (
                        <Link
                          prefetch={false}
                          key={ent.id}
                          href={`/cards/${ent.id.toLowerCase()}`}
                          className="flex flex-col items-center gap-1 w-[124px] sm:w-[144px] hover:scale-[1.04] transition-transform"
                          title={ent.name}
                        >
                          <LocalizedCardImage
                            id={ent.id}
                            lang={lang}
                            alt={ent.name}
                            className="w-full h-auto aspect-[400/520] drop-shadow-[0_3px_10px_rgba(0,0,0,0.5)]"
                          />
                          <ScoreBadge score={ent.score} size="sm" showNumber />
                        </Link>
                      ) : (
                        <Link
                          prefetch={false}
                          key={ent.id}
                          href={`/${block.route}/${ent.id.toLowerCase()}`}
                          className="flex flex-col items-center gap-1 w-20 p-2 rounded border border-[var(--border-subtle)] bg-[var(--bg-primary)] hover:border-[var(--accent-gold)]/50 transition-colors"
                        >
                          {ent.image_url && (
                            <Thumb
                              src={imageUrl(ent.image_url)}
                              alt={ent.name}
                              className="w-12 h-12 object-contain"
                              loading="lazy"
                              crossOrigin="anonymous"
                            />
                          )}
                          <span className="text-[10px] text-[var(--text-secondary)] text-center leading-tight line-clamp-2 min-h-[1.5rem]">
                            {ent.name}
                          </span>
                          <ScoreBadge score={ent.score} size="sm" showNumber />
                        </Link>
                      ),
                    )}
                  </div>
                </div>
              ),
            )}
          </div>
        </section>
      )}

      {/* Methodology block (kept from original) */}
      {/* Underperforming cards — the bottom of the meta right now. */}
      {bottomCards.length > 0 && (
        <section className="mb-12">
          <h2 className="text-xl font-semibold text-[var(--accent-gold)] mb-4">
            {t("What's underperforming right now")}
          </h2>
          <div className="p-4 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)]">
            <div className="flex items-baseline justify-between mb-3">
              <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                {t("Lowest-scoring Cards right now")}
              </h3>
              <Link
                prefetch={false}
                href="/tier-list/cards"
                className="text-xs text-[var(--accent-gold)] hover:underline"
              >
                {t("View full list")} →
              </Link>
            </div>
            <div className="flex flex-wrap gap-2">
              {bottomCards.map((ent) => (
                <Link
                  prefetch={false}
                  key={ent.id}
                  href={`/cards/${ent.id.toLowerCase()}`}
                  className="flex flex-col items-center gap-1 w-[124px] sm:w-[144px] hover:scale-[1.04] transition-transform"
                  title={ent.name}
                >
                  <LocalizedCardImage
                    id={ent.id}
                    lang={lang}
                    alt={ent.name}
                    className="w-full h-auto aspect-[400/520] drop-shadow-[0_3px_10px_rgba(0,0,0,0.5)]"
                  />
                  <ScoreBadge score={ent.score} size="sm" showNumber />
                </Link>
              ))}
            </div>
          </div>
        </section>
      )}

      <section className="p-5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)] mb-10">
        <h2 className="text-base font-semibold text-[var(--text-primary)] mb-2">
          {t("How the rankings work")}
        </h2>
        <p className="text-sm text-[var(--text-secondary)] leading-relaxed mb-3">
          {t(
            "Each entity is given a 0–100 Codex Score based on the win rate of runs that included it, shrunk toward the global baseline so a 5-pick perfect-record card doesn't outrank a 500-pick reliable one. Scores map to letter grades:",
          )}
        </p>
        <div className="text-xs text-[var(--text-muted)] space-y-1">
          <div>
            <strong className="text-warning">S (90+)</strong> ·{" "}
            {t("top of the win-rate signal")}
          </div>
          <div>
            <strong className="text-success">A (78–89)</strong> ·{" "}
            {t("wins above baseline reliably")}
          </div>
          <div>
            <strong className="text-info">B (65–77)</strong> ·{" "}
            {t("above-average")}
          </div>
          <div>
            <strong className="text-fg-secondary">C (50–64)</strong> ·{" "}
            {t("average")}
          </div>
          <div>
            <strong className="text-warning">D (35–49)</strong> ·{" "}
            {t("below average, often niche")}
          </div>
          <div>
            <strong className="text-danger">F (0–34)</strong> ·{" "}
            {t("bottom of the signal, often a high-exposure staple")}
          </div>
        </div>
        <p className="text-xs text-[var(--text-muted)] leading-relaxed mt-3">
          {t(
            'This is a naive win-rate signal, not a ruling. It carries known biases, heavily-used staples sink even when they\'re fine, and late-game rares float because they only show up in runs already going well. Read a low grade as "high exposure" as often as "weak."',
          )}
        </p>
        <Link
          prefetch={false}
          href="/stats/scoring#limitations"
          className="inline-block mt-4 text-sm font-medium text-[var(--accent-gold)] hover:underline"
        >
          → {t("How the score works and where it's biased")}
        </Link>
      </section>

      {/* FAQ, also wired up as FAQPage JSON-LD above so each Q can
          land in Google's People-Also-Ask box. */}
      <section className="mb-4">
        <h2 className="text-xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("Frequently asked")}
        </h2>
        <div className="space-y-2">
          {faqs.map((faq, i) => (
            <details
              key={i}
              className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)] group"
            >
              <summary className="cursor-pointer p-4 text-sm font-medium text-[var(--text-primary)] hover:text-[var(--accent-gold)] transition-colors flex items-start justify-between gap-3 list-none">
                <span>{faq.question}</span>
                <svg
                  aria-hidden
                  viewBox="0 0 20 20"
                  fill="currentColor"
                  className="w-4 h-4 mt-0.5 flex-shrink-0 transition-transform -rotate-90 group-open:rotate-0 text-[var(--text-muted)]"
                >
                  <path
                    fillRule="evenodd"
                    d="M5.23 7.21a.75.75 0 0 1 1.06.02L10 11.168l3.71-3.938a.75.75 0 1 1 1.08 1.04l-4.25 4.5a.75.75 0 0 1-1.08 0l-4.25-4.5a.75.75 0 0 1 .02-1.06z"
                    clipRule="evenodd"
                  />
                </svg>
              </summary>
              <div className="px-4 pb-4 text-sm text-[var(--text-secondary)] leading-relaxed">
                {faq.answer}
              </div>
            </details>
          ))}
        </div>
      </section>
    </div>
  );
}
