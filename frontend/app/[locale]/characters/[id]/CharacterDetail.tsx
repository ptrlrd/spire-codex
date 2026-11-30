"use client";

import { useT, useGameLocale, useFormatNumber } from "@/lib/i18n";
import {
  useState,
  useEffect,
  useMemo,
  type MouseEvent as ReactMouseEvent,
  type CSSProperties,
} from "react";
import { useParams } from "next/navigation";
import { Link, useRouter } from "@/i18n/navigation";
import type { Character, Card, Relic, Potion } from "@/lib/api/types";
import RichDescription from "@/app/components/RichDescription";
import ScoreBadge from "@/app/components/ScoreBadge";
import { cachedFetch } from "@/lib/fetch-cache";
import { imageUrl } from "@/lib/image-url";
import CardImage from "@/app/components/CardImage";
import { cardRenderChannel } from "@/lib/card-fallback";
import FullCardGrid from "@/app/components/FullCardGrid";
import EntityProse from "@/app/components/EntityProse";
import { comparePairs, isCompareCharacter } from "@/lib/link-targets";
import { needsMergedCatalog } from "@/lib/character-order";
import { groupPronounGuesses } from "@/lib/pronoun-guesses";
import "@/app/card-revamp.css";
import "@/app/character-extra.css";
import Thumb from "@/app/components/Thumb";

const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

// Per-character accent for the wiki page spine (--spine). char.color is a plain
// color word ("red"/"green"/…); map it onto the class token so the spine matches
// the class identity everywhere else on the site uses.
const SPINE_COLOR: Record<string, string> = {
  red: "var(--color-ironclad)",
  green: "var(--color-silent)",
  blue: "var(--color-defect)",
  purple: "var(--color-necrobinder)",
  orange: "var(--color-regent)",
  yellow: "var(--color-fool)",
};

function toUpperSnake(s: string): string {
  return s.replace(/([a-z0-9])([A-Z])/g, "$1_$2").toUpperCase();
}

const QUOTE_LABELS: Record<string, { label: string; icon: string }> = {
  aroma_principle: { label: "Inner Principle", icon: "soul" },
  event_death_prevention: { label: "Death Prevention", icon: "shield" },
  gold_monologue: { label: "On Finding Gold", icon: "gold" },
  banter_alive: { label: "Combat Banter", icon: "sword" },
  banter_dead: { label: "Last Words", icon: "skull" },
};

interface TopEntry {
  entity_id: string;
  picks: number;
  wins: number;
  win_rate: number;
  score: number | null;
}

interface AncientArt {
  id: string;
  image_url?: string | null;
}

const RARITY_PREVIEW = 6;

interface TopEntity {
  id: string;
  name: string;
  image_url: string | null;
}

// One "Top 5 picked" block, rendered inside the Community section. Mirrors the
// cards page top-by-score grid so the character page reads as the same family
// of stats.
function TopPicks({
  title,
  subtitle,
  items,
  lookup,
  hrefBase,
}: {
  title: string;
  subtitle: string;
  items: TopEntry[];
  lookup: (id: string) => TopEntity | undefined;
  hrefBase: string;
}) {
  const t = useT();
  const fmtN = useFormatNumber();
  const resolved = items
    .map((it) => ({ it, ent: lookup(it.entity_id) }))
    .filter((x): x is { it: TopEntry; ent: TopEntity } => !!x.ent);
  if (resolved.length === 0) return null;
  return (
    <div className="pick-block">
      <h3 className="subh">{title}</h3>
      <p className="h-note">{subtitle}</p>
      <ol className="pick-rows">
        {resolved.map(({ it, ent }) => (
          <li key={it.entity_id}>
            <Link
              prefetch={false}
              href={`${hrefBase}/${ent.id.toLowerCase()}`}
              className="pick-row"
            >
              {ent.image_url && (
                <Thumb
                  src={imageUrl(ent.image_url)}
                  alt={t("{name} - Slay the Spire 2", { name: ent.name })}
                  className="pick-img"
                  loading="lazy"
                  crossOrigin="anonymous"
                />
              )}
              <span className="pick-body">
                <span className="pick-nm">{ent.name}</span>
                <span className="pick-sub">
                  {t("{pct}% win · {n} picks", {
                    pct: it.win_rate.toFixed(1),
                    n: fmtN(it.picks),
                  })}
                </span>
              </span>
              {it.score != null && <ScoreBadge score={it.score} size="sm" />}
            </Link>
          </li>
        ))}
      </ol>
    </div>
  );
}

export default function CharacterDetail({
  initialCharacter,
}: { initialCharacter?: Character | null } = {}) {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const lang = useGameLocale();
  const t = useT();
  const [char, setChar] = useState<Character | null>(initialCharacter ?? null);
  const [cards, setCards] = useState<Record<string, Card>>({});
  const [relics, setRelics] = useState<Record<string, Relic>>({});
  const [allCards, setAllCards] = useState<Card[]>([]);
  const [poolRelics, setPoolRelics] = useState<Relic[]>([]);
  const [potions, setPotions] = useState<Record<string, Potion>>({});
  const [topCards, setTopCards] = useState<TopEntry[]>([]);
  const [topRelics, setTopRelics] = useState<TopEntry[]>([]);
  const [topPotions, setTopPotions] = useState<TopEntry[]>([]);
  const [loading, setLoading] = useState(!initialCharacter);
  const [notFound, setNotFound] = useState(false);
  const [expandedAncient, setExpandedAncient] = useState<string | null>(null);
  const [cardsExpanded, setCardsExpanded] = useState(true);
  const [relicsExpanded, setRelicsExpanded] = useState(true);
  const [openRarities, setOpenRarities] = useState<Record<string, boolean>>({});
  const [ancientArt, setAncientArt] = useState<Record<string, string>>({});
  // Scroll-spy: which section the ToC highlights.
  const [activeSection, setActiveSection] = useState<string>("overview");

  useEffect(() => {
    if (!id) return;
    const merged = needsMergedCatalog(id) ? "&channel=all" : "";
    Promise.all([
      cachedFetch<Character>(`${API}/api/characters/${id}?lang=${lang}`).catch(
        () => {
          if (!initialCharacter) setNotFound(true);
          return null;
        },
      ),
      cachedFetch<Card[]>(`${API}/api/cards?lang=${lang}${merged}`),
      cachedFetch<Relic[]>(`${API}/api/relics?lang=${lang}${merged}`),
      cachedFetch<Card[]>(
        `${API}/api/cards?color=${id}&lang=${lang}${merged}`,
      ).catch(() => [] as Card[]),
      cachedFetch<Relic[]>(
        `${API}/api/relics?pool=${id}&lang=${lang}${merged}`,
      ).catch(() => [] as Relic[]),
    ])
      .then(
        ([charData, cardsData, relicsData, charCards, charRelics]: [
          Character | null,
          Card[],
          Relic[],
          Card[],
          Relic[],
        ]) => {
          if (charData) setChar(charData);
          const cm: Record<string, Card> = {};
          for (const c of cardsData ?? []) cm[c.id] = c;
          setCards(cm);
          const rm: Record<string, Relic> = {};
          for (const r of relicsData ?? []) rm[r.id] = r;
          setRelics(rm);
          setAllCards(charCards ?? []);
          setPoolRelics(charRelics ?? []);
        },
      )
      .finally(() => setLoading(false));
  }, [id, lang]);

  // Run-metric driven "Top 5 picked" data + the potion catalog to
  // resolve names/images. Kept separate from the catalog fetch above so
  // a cold stats snapshot never blocks the rest of the page.
  useEffect(() => {
    if (!id) return;
    // Over-fetch: the starter deck, starting relic, and Ascender's Bane
    // are in every run so they top the raw list, but they're filtered out
    // below. Grab enough that 5 real picks remain after that.
    const top = (type: string) =>
      cachedFetch<TopEntry[]>(
        `${API}/api/runs/top/${type}/${id}?limit=15`,
      ).catch(() => [] as TopEntry[]);
    Promise.all([
      cachedFetch<Potion[]>(
        `${API}/api/potions?lang=${lang}${needsMergedCatalog(id) ? "&channel=all" : ""}`,
      ).catch(() => [] as Potion[]),
      top("cards"),
      top("relics"),
      top("potions"),
      cachedFetch<AncientArt[]>(`${API}/api/events?lang=${lang}`).catch(
        () => [] as AncientArt[],
      ),
    ]).then(
      ([potionsData, tc, tr, tp, events]: [
        Potion[],
        TopEntry[],
        TopEntry[],
        TopEntry[],
        AncientArt[],
      ]) => {
        const art: Record<string, string> = {};
        for (const e of events ?? []) if (e.image_url) art[e.id] = e.image_url;
        setAncientArt(art);
        const pm: Record<string, Potion> = {};
        for (const p of potionsData ?? []) pm[p.id] = p;
        setPotions(pm);
        setTopCards(tc ?? []);
        setTopRelics(tr ?? []);
        setTopPotions(tp ?? []);
      },
    );
  }, [id, lang]);

  // Catalogs are keyed by their original id casing; run-metric entity
  // ids come back upper-cased, so index everything by lowercase id.
  const cardByLower = useMemo(() => {
    const m: Record<string, Card> = {};
    for (const k in cards) m[k.toLowerCase()] = cards[k];
    return m;
  }, [cards]);
  const relicByLower = useMemo(() => {
    const m: Record<string, Relic> = {};
    for (const k in relics) m[k.toLowerCase()] = relics[k];
    return m;
  }, [relics]);
  const potionByLower = useMemo(() => {
    const m: Record<string, Potion> = {};
    for (const k in potions) m[k.toLowerCase()] = potions[k];
    return m;
  }, [potions]);

  // ToC scroll-spy: highlight the section currently in view.
  useEffect(() => {
    if (!char) return;
    const secs = Array.from(
      document.querySelectorAll<HTMLElement>(".card-rvmp section[id]"),
    );
    if (secs.length === 0) return;
    const obs = new IntersectionObserver(
      (entries) => {
        entries.forEach((e) => {
          if (e.isIntersecting) setActiveSection((e.target as HTMLElement).id);
        });
      },
      { rootMargin: "-130px 0px -70% 0px" },
    );
    secs.forEach((s) => obs.observe(s));
    return () => obs.disconnect();
  }, [
    char,
    allCards.length,
    poolRelics.length,
    topCards.length,
    topRelics.length,
    topPotions.length,
  ]);

  const handleTocClick = (e: ReactMouseEvent, secId: string) => {
    e.preventDefault();
    const el = document.getElementById(secId);
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "start" });
      setActiveSection(secId);
    }
  };

  if (loading) {
    return (
      <div className="max-w-4xl mx-auto px-4 py-12 text-center text-[var(--text-muted)]">
        {t("Loading...")}
      </div>
    );
  }

  if (notFound || !char) {
    return (
      <div className="max-w-4xl mx-auto px-4 py-12 text-center">
        <p className="text-[var(--text-muted)] mb-4">
          {t("Character not found.")}
        </p>
        <Link
          prefetch={false}
          href="/characters"
          className="text-[var(--accent-gold)] hover:underline"
        >
          &larr; {t("Back to")} {t("Characters")}
        </Link>
      </div>
    );
  }

  const spineColor = SPINE_COLOR[char.color || ""] ?? "var(--accent-gold)";

  // Strip out items that are in every run for this character anyway — the
  // starter deck, the starting relic, and Ascender's Bane (added at high
  // Ascension). They'd otherwise dominate the "most picked" lists while
  // telling you nothing. Ids are compared in UPPER_SNAKE (the run-stat id
  // shape); starter lists come through as PascalCase, hence toUpperSnake.
  const excludedCards = new Set<string>([
    ...char.starting_deck.map(toUpperSnake),
    "ASCENDERS_BANE",
  ]);
  const excludedRelics = new Set<string>(
    char.starting_relics.map(toUpperSnake),
  );
  const filterTop = (items: TopEntry[], excluded: Set<string>) =>
    items.filter((it) => !excluded.has(it.entity_id.toUpperCase())).slice(0, 5);
  const topCardsFiltered = filterTop(topCards, excludedCards);
  const topRelicsFiltered = filterTop(topRelics, excludedRelics);
  const topPotionsFiltered = topPotions.slice(0, 5);

  // Group dialogues by ancient
  const dialoguesByAncient: Record<string, typeof char.dialogues> = {};
  if (char.dialogues) {
    for (const d of char.dialogues) {
      if (!dialoguesByAncient[d.ancient]) dialoguesByAncient[d.ancient] = [];
      dialoguesByAncient[d.ancient]!.push(d);
    }
  }

  // Group all character cards by rarity
  const rarityOrder = ["Common", "Uncommon", "Rare", "Basic"];
  const cardsByRarity: Record<string, Card[]> = {};
  for (const card of allCards) {
    const r = card.rarity || "Other";
    if (!cardsByRarity[r]) cardsByRarity[r] = [];
    cardsByRarity[r].push(card);
  }
  // Sort each group by name
  for (const r of Object.keys(cardsByRarity)) {
    cardsByRarity[r].sort((a, b) => a.name.localeCompare(b.name));
  }
  const sortedRarities = Object.keys(cardsByRarity).sort((a, b) => {
    const ai = rarityOrder.indexOf(a);
    const bi = rarityOrder.indexOf(b);
    return (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi);
  });

  // Sort pool relics by rarity then name
  const relicRarityOrder = [
    "Common",
    "Uncommon",
    "Rare",
    "Shop",
    "Event",
    "Starter",
  ];
  const sortedPoolRelics = [...poolRelics].sort((a, b) => {
    const ai = relicRarityOrder.indexOf(a.rarity);
    const bi = relicRarityOrder.indexOf(b.rarity);
    const rarityDiff = (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi);
    if (rarityDiff !== 0) return rarityDiff;
    return a.name.localeCompare(b.name);
  });

  const rarityBadgeColors: Record<string, string> = {
    Common: "bg-line-strong/30 text-on-fill",
    Uncommon: "bg-info/30 text-info",
    Rare: "bg-warning/30 text-warning",
    Basic: "bg-surface-hover/30 text-on-fill",
    Shop: "bg-success/30 text-success",
    Event: "bg-special/30 text-special",
    Starter: "bg-warning/30 text-warning",
    Ancient: "bg-danger/30 text-danger",
  };

  const hasDeck = char.starting_deck.length > 0;
  const hasStartRelics = char.starting_relics.length > 0;
  const hasCommunity =
    topCardsFiltered.length > 0 ||
    topRelicsFiltered.length > 0 ||
    topPotionsFiltered.length > 0;
  const hasAllCards = allCards.length > 0;
  const hasPoolRelics = sortedPoolRelics.length > 0;
  const tarotSources = allCards.filter((c) =>
    c.spawns_cards?.some((sid) => cards[sid]?.tags?.includes("Tarot")),
  );
  const tarotIds = new Set(tarotSources.flatMap((c) => c.spawns_cards ?? []));
  const tarotCards = Object.values(cards)
    .filter((c) => tarotIds.has(c.id) && c.tags?.includes("Tarot"))
    .sort((a, b) => a.name.localeCompare(b.name));
  const hasTarot = tarotCards.length > 0;
  const hasQuotes =
    !!char.quotes && Object.keys(char.quotes).some((k) => k in QUOTE_LABELS);
  const hasDialogues = !!char.dialogues && char.dialogues.length > 0;
  const pronounGroups = groupPronounGuesses(char.pronoun_guesses);
  const hasPronouns = pronounGroups.length > 0;

  const tocItems: { id: string; label: string }[] = [
    { id: "overview", label: t("Overview") },
    ...(hasCommunity ? [{ id: "community", label: t("Community") }] : []),
    ...(hasAllCards ? [{ id: "cards", label: t("Cards") }] : []),
    ...(hasTarot ? [{ id: "tarot", label: t("Tarot") }] : []),
    ...(hasPoolRelics ? [{ id: "relics", label: t("Relics") }] : []),
    ...(hasPronouns ? [{ id: "pronouns", label: t("Nobody knows") }] : []),
    ...(hasQuotes ? [{ id: "quotes", label: t("Quotes") }] : []),
    ...(hasDialogues ? [{ id: "dialogue", label: t("Dialogue") }] : []),
  ];

  const deckStacks: { name: string; count: number }[] = [];
  for (const name of char.starting_deck) {
    const hit = deckStacks.find((d) => d.name === name);
    if (hit) hit.count += 1;
    else deckStacks.push({ name, count: 1 });
  }

  const iconSrc = `${(char.image_url ?? "/static/images/characters/x").replace(/[^/]*$/, "")}character_icon_${char.id.toLowerCase()}.webp`;

  const combatSrc =
    char.animation_url ??
    `/static/images/characters/combat_${char.id.toLowerCase()}.webp`;

  return (
    <div
      className="card-rvmp char-page"
      style={
        {
          "--spine": spineColor,
          ...(combatSrc
            ? { "--entity-bg": `url("${imageUrl(combatSrc)}?bg")` }
            : {}),
        } as CSSProperties
      }
    >
      <div className="cd-top">
        <button onClick={() => router.back()} className="cd-back">
          &larr; {t("Back to")} {t("Characters")}
        </button>
      </div>

      <div className="wrap">
        <main className="main">
          <section id="overview" className="ch-hero">
            <div className="ch-art">
              <img
                src={imageUrl(combatSrc)}
                alt={t("{name} - Slay the Spire 2 Character", {
                  name: char.name,
                })}
                crossOrigin="anonymous"
              />
            </div>

            <div className="ch-id">
              <p className="ch-kicker">
                <img src={imageUrl(iconSrc)} alt="" width={20} height={20} />
                <span>{t("Character")}</span>
                {char.gender && (
                  <>
                    <span className="sep">&middot;</span>
                    <span>{t(char.gender)}</span>
                  </>
                )}
                {char.unlocks_after && (
                  <>
                    <span className="sep">&middot;</span>
                    <span>
                      {t("Unlocks after {name}", { name: char.unlocks_after })}
                    </span>
                  </>
                )}
              </p>
              <h1>{char.name}</h1>
              <div className="ch-flavor">
                <RichDescription text={char.description} />
              </div>
              <dl className="ch-stats">
                <div>
                  <dd style={{ color: "var(--danger)" }}>{char.starting_hp}</dd>
                  <dt>{t("HP")}</dt>
                </div>
                <div>
                  <dd style={{ color: "var(--accent-gold)" }}>
                    {char.starting_gold}
                  </dd>
                  <dt>{t("Gold")}</dt>
                </div>
                <div>
                  <dd style={{ color: "var(--warning)" }}>
                    {char.max_energy ?? 3}
                  </dd>
                  <dt>{t("Energy")}</dt>
                </div>
                {char.orb_slots != null && (
                  <div>
                    <dd style={{ color: "var(--info)" }}>{char.orb_slots}</dd>
                    <dt>{t("Orb Slots")}</dt>
                  </div>
                )}
              </dl>
            </div>

            <div className="ch-kit">
              {hasStartRelics && (
                <div id="relic" className="ch-kit-part">
                  <h2>{t("Starting Relic")}</h2>
                  <div className="kit-list">
                    {char.starting_relics.map((relicName) => {
                      const relicData = relics[toUpperSnake(relicName)];
                      return (
                        <Link
                          prefetch={false}
                          key={relicName}
                          href={
                            relicData
                              ? `/relics/${relicData.id.toLowerCase()}`
                              : "#"
                          }
                          className="kit-row"
                        >
                          {relicData?.image_url && (
                            <Thumb
                              className="kit-img"
                              src={imageUrl(relicData.image_url)}
                              alt={t("{name} - Slay the Spire 2 Relic", {
                                name: relicData.name,
                              })}
                              crossOrigin="anonymous"
                            />
                          )}
                          <div className="kit-body">
                            <div className="kit-name">
                              {relicData?.name ??
                                relicName.replace(/([A-Z])/g, " $1").trim()}
                            </div>
                            {relicData && (
                              <div className="kit-desc">
                                <RichDescription text={relicData.description} />
                              </div>
                            )}
                          </div>
                        </Link>
                      );
                    })}
                  </div>
                </div>
              )}

              {hasDeck && (
                <div id="deck" className="ch-kit-part">
                  <h2>
                    {t("Starting Deck")}
                    <span className="sec-count">
                      ({t("{n} cards", { n: char.starting_deck.length })})
                    </span>
                  </h2>
                  <div className="deck-grid">
                    {deckStacks.map(({ name, count }) => {
                      const cardData = cards[toUpperSnake(name)];
                      if (!cardData) return null;
                      return (
                        <Link
                          prefetch={false}
                          key={name}
                          href={`/cards/${cardData.id.toLowerCase()}`}
                          title={cardData.name}
                          className="deck-stack"
                        >
                          <CardImage
                            id={cardData.id}
                            channel={cardRenderChannel(cardData)}
                            art={cardData.image_url}
                            alt={t("{name} - Slay the Spire 2", {
                              name: cardData.name,
                            })}
                          />
                          <span className="deck-count">&times;{count}</span>
                        </Link>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </section>

          <EntityProse kind="character" character={char} lead />

          <nav className="deeper" aria-label={t("Go deeper")}>
            <span className="toc-label">{t("Go deeper")}</span>
            <div className="chips">
              {isCompareCharacter(char.id) && (
                <Link
                  prefetch={false}
                  className="chip"
                  href={`/tier-list/cards?color=${char.id.toLowerCase()}`}
                >
                  {t("Card Tier List")}
                </Link>
              )}
              <Link
                prefetch={false}
                className="chip"
                href={`/stats/cards?character=${char.id.toUpperCase()}`}
              >
                {t("Card Stats")}
              </Link>
              {isCompareCharacter(char.id) && (
                <Link
                  prefetch={false}
                  className="chip"
                  href={`/guides?search=${char.id.toLowerCase()}`}
                >
                  {t("Guides")}
                </Link>
              )}
              {comparePairs(char.id).map((pair) => (
                <Link
                  prefetch={false}
                  key={pair.slug}
                  className="chip"
                  href={`/compare/${pair.slug}`}
                >
                  <span>{t("vs")}</span>
                  <img
                    src={imageUrl(
                      `/static/images/characters/character_icon_${pair.other}.webp`,
                    )}
                    alt=""
                    width={16}
                    height={16}
                  />
                  <span>
                    {t(
                      pair.other.charAt(0).toUpperCase() + pair.other.slice(1),
                    )}
                  </span>
                </Link>
              ))}
            </div>
          </nav>

          <nav className="toc" aria-label={t("On this page")}>
            <span className="toc-label">{t("On this page")}</span>
            {tocItems.map((it) => (
              <a
                key={it.id}
                href={`#${it.id}`}
                className={activeSection === it.id ? "on" : undefined}
                onClick={(e) => handleTocClick(e, it.id)}
              >
                {it.label}
              </a>
            ))}
          </nav>

          {/* Top picked from community runs, ranked by how often this
              character's runs include them. */}
          {hasCommunity && (
            <section id="community">
              <h2>{t("Community picks")}</h2>
              <p className="h-note">
                {t(
                  "What this character's community-tracked runs include most, beyond the starter kit.",
                )}
              </p>
              <div className="pick-cols">
                <TopPicks
                  title={t("Top cards picked by {name}", { name: char.name })}
                  subtitle={t(
                    "Most-included cards across community-tracked runs, excluding the starter deck.",
                  )}
                  items={topCardsFiltered}
                  lookup={(eid) => cardByLower[eid.toLowerCase()]}
                  hrefBase="/cards"
                />
                <TopPicks
                  title={t("Top relics picked by {name}", { name: char.name })}
                  subtitle={t(
                    "Relics that show up most often in this character's runs, excluding the starting relic.",
                  )}
                  items={topRelicsFiltered}
                  lookup={(eid) => relicByLower[eid.toLowerCase()]}
                  hrefBase="/relics"
                />
                <TopPicks
                  title={t("Top potions picked by {name}", { name: char.name })}
                  subtitle={t(
                    "Potions most commonly held in this character's runs.",
                  )}
                  items={topPotionsFiltered}
                  lookup={(eid) => potionByLower[eid.toLowerCase()]}
                  hrefBase="/potions"
                />
              </div>
            </section>
          )}

          {/* All Character Cards */}
          {hasAllCards && (
            <section id="cards">
              <button
                className="sec-toggle"
                onClick={() => setCardsExpanded(!cardsExpanded)}
              >
                <h2>
                  {t("All {name} Cards", { name: char.name })}
                  <span className="sec-count">
                    ({t("{n} cards", { n: allCards.length })})
                  </span>
                </h2>
                <span className="chev">{cardsExpanded ? "▲" : "▼"}</span>
              </button>
              {cardsExpanded && (
                <div>
                  {sortedRarities.map((rarity) => {
                    const group = cardsByRarity[rarity];
                    const open = !!openRarities[rarity];
                    const extra = group.length - RARITY_PREVIEW;
                    return (
                      <div key={rarity} className="rar-group">
                        <h3 className="rgh">
                          <span
                            className={`inline-block px-2.5 py-0.5 rounded text-sm ${rarityBadgeColors[rarity] ?? "bg-line-strong/30 text-fg-secondary"}`}
                          >
                            {rarity}
                          </span>
                          <span className="rgn">
                            {t("{n} cards", { n: group.length })}
                          </span>
                        </h3>
                        <FullCardGrid
                          cards={open ? group : group.slice(0, RARITY_PREVIEW)}
                          className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-3"
                        />
                        {extra > 0 && (
                          <button
                            className="more-btn"
                            aria-expanded={open}
                            onClick={() =>
                              setOpenRarities((prev) => ({
                                ...prev,
                                [rarity]: !open,
                              }))
                            }
                          >
                            {open
                              ? t("Show less")
                              : t("Show more ({n})", { n: extra })}
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          )}

          {hasTarot && (
            <section id="tarot">
              <h2>
                {t("Tarot")}
                <span className="sec-count">
                  {" "}
                  ({t("{n} cards", { n: tarotCards.length })})
                </span>
              </h2>
              <p className="h-note">
                {t(
                  "Tarot cards are created during combat and are never offered as rewards.",
                )}{" "}
                {t("Created by")}:{" "}
                {tarotSources.map((c, i) => (
                  <span key={c.id}>
                    {i > 0 ? ", " : ""}
                    <Link
                      prefetch={false}
                      href={`/cards/${c.id.toLowerCase()}`}
                    >
                      {c.name}
                    </Link>
                  </span>
                ))}
                .
              </p>
              <FullCardGrid
                cards={tarotCards}
                className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-3"
              />
            </section>
          )}

          {/* Character Relics */}
          {hasPoolRelics && (
            <section id="relics">
              <button
                className="sec-toggle"
                onClick={() => setRelicsExpanded(!relicsExpanded)}
              >
                <h2>
                  {t("{name} Relics", { name: char.name })}
                  <span className="sec-count">
                    ({t("{n} relics", { n: sortedPoolRelics.length })})
                  </span>
                </h2>
                <span className="chev">{relicsExpanded ? "▲" : "▼"}</span>
              </button>
              {relicsExpanded && (
                <div className="kit-list two">
                  {sortedPoolRelics.map((relic) => (
                    <Link
                      prefetch={false}
                      key={relic.id}
                      href={`/relics/${relic.id.toLowerCase()}`}
                      className="kit-row"
                    >
                      {relic.image_url && (
                        <Thumb
                          className="kit-img"
                          src={imageUrl(relic.image_url)}
                          alt={t("{name} - Slay the Spire 2 Relic", {
                            name: relic.name,
                          })}
                          crossOrigin="anonymous"
                        />
                      )}
                      <div className="kit-body">
                        <div className="kit-name">
                          {relic.name}
                          <span
                            className={`inline-block px-1.5 py-0.5 rounded text-xs font-normal ${relic?.rarity_key ? rarityBadgeColors[relic.rarity_key] : "bg-line-strong/30 text-fg-secondary"}`}
                          >
                            {relic.rarity}
                          </span>
                        </div>
                        <div className="kit-desc clamp">
                          <RichDescription text={relic.description} />
                        </div>
                      </div>
                    </Link>
                  ))}
                </div>
              )}
            </section>
          )}

          {hasPronouns && (
            <section id="pronouns">
              <h2>{t("Nobody knows")}</h2>
              <p className="quote-text mb-4">
                {t(
                  "{name} is a tree person wearing a lot of clothes, so everyone just guesses. Each Ancient settles on a different pronoun.",
                  { name: char.name },
                )}
              </p>
              <div className="quotes">
                {pronounGroups.map((group) => (
                  <div key={group.guess} className="quote">
                    <div className="quote-label">{group.subject}</div>
                    <div className="pronoun-speakers">
                      {group.speakers.map((speaker, i) => (
                        <span key={speaker.speaker_id}>
                          {i > 0 && ", "}
                          <Link
                            href={`/events/${speaker.speaker_id.toLowerCase()}`}
                          >
                            {speaker.speaker_name}
                          </Link>
                        </span>
                      ))}
                      {group.guess === char.pronoun_default?.guess &&
                        ` · ${t("Everyone else")}`}
                    </div>
                  </div>
                ))}
                {char.pronoun_default?.subject &&
                  !pronounGroups.some(
                    (g) => g.guess === char.pronoun_default?.guess,
                  ) && (
                    <div className="quote">
                      <div className="quote-label">
                        {char.pronoun_default.subject}
                      </div>
                      <div className="pronoun-speakers">
                        {t("Everyone else")}
                      </div>
                    </div>
                  )}
              </div>
            </section>
          )}

          {/* Quotes */}
          {hasQuotes && (
            <section id="quotes">
              <h2>{t("Quotes")}</h2>
              <div className="quotes two">
                {Object.entries(QUOTE_LABELS).map(([key, { label }]) => {
                  const text = char.quotes?.[key];
                  if (!text || text === "...") return null;
                  return (
                    <div key={key} className="quote">
                      <div className="quote-label">{t(label)}</div>
                      <div className="quote-text">
                        <RichDescription text={text} />
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          {/* NPC Dialogues */}
          {hasDialogues && (
            <section id="dialogue">
              <h2>
                {t("NPC Dialogue")}
                <span className="sec-count">
                  ({t("{n} conversations", { n: char.dialogues!.length })})
                </span>
              </h2>
              <div className="dlg-list">
                {Object.entries(dialoguesByAncient).map(
                  ([ancientId, convos]) => {
                    const ancientName = convos![0].ancient_name;
                    const isExpanded = expandedAncient === ancientId;
                    return (
                      <div
                        key={ancientId}
                        className={`dlg-group${isExpanded ? " open" : ""}`}
                      >
                        <button
                          onClick={() =>
                            setExpandedAncient(isExpanded ? null : ancientId)
                          }
                          className="dlg-toggle"
                        >
                          <span className="dlg-title">
                            {ancientArt[ancientId] && (
                              <img
                                src={imageUrl(ancientArt[ancientId])}
                                alt=""
                                loading="lazy"
                                crossOrigin="anonymous"
                              />
                            )}
                            {ancientName}
                          </span>
                          <span className="dlg-meta">
                            {t("{n} conversations", { n: convos!.length })}
                            <span>{isExpanded ? "▲" : "▼"}</span>
                          </span>
                        </button>
                        {isExpanded && (
                          <div className="dlg-body">
                            {convos!.map((convo, ci) => (
                              <div key={ci} className="dlg-convo">
                                {convo.lines.map((line, li) => (
                                  <div
                                    key={li}
                                    className={`dlg-line${line.speaker === "char" ? " self" : ""}`}
                                  >
                                    <div
                                      className={`bubble${line.speaker === "char" ? " self" : ""}`}
                                    >
                                      <div className="bubble-who">
                                        {line.speaker === "char"
                                          ? char.name
                                          : ancientName}
                                      </div>
                                      <div className="bubble-text">
                                        <RichDescription text={line.text} />
                                      </div>
                                    </div>
                                  </div>
                                ))}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    );
                  },
                )}
              </div>
            </section>
          )}
        </main>
      </div>
    </div>
  );
}
