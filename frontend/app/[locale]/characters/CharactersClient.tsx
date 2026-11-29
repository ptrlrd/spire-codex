"use client";

import { useGameLocale, useT } from "@/lib/i18n";
import { useState, useEffect, useRef } from "react";
import { Link } from "@/i18n/navigation";
import type { Character, Relic, Card } from "@/lib/api/types";
import { cachedFetch } from "@/lib/fetch-cache";
import RichDescription from "@/app/components/RichDescription";
import { useChannel, useBetaPrefix } from "@/lib/api/prefix.client";
import { useBetaAdditions } from "@/lib/use-beta-additions";
import BetaBadge from "@/app/components/BetaBadge";
import { inCharacterOrder } from "@/lib/character-order";

const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
import { imageUrl } from "@/lib/image-url";
import CardImage from "@/app/components/CardImage";
import { cardRenderChannel } from "@/lib/card-fallback";
import Thumb from "@/app/components/Thumb";

function toUpperSnake(s: string): string {
  return s.replace(/([a-z0-9])([A-Z])/g, "$1_$2").toUpperCase();
}

function stackDeck(deck: string[]): { name: string; count: number }[] {
  const stacks: { name: string; count: number }[] = [];
  for (const name of deck) {
    const hit = stacks.find((s) => s.name === name);
    if (hit) hit.count += 1;
    else stacks.push({ name, count: 1 });
  }
  return stacks;
}

function cleanDescription(desc: string): string {
  return desc.replace(/\{[^}]+\}/g, "X");
}

const colorStyles: Record<string, string> = {
  red: "border-danger/60 from-danger/10",
  green: "border-success/60 from-success/10",
  blue: "border-info/60 from-info/10",
  purple: "border-special/60 from-special/10",
  orange: "border-warning/60 from-warning/10",
  yellow: "border-[var(--color-fool)]/60 from-[var(--color-fool)]/10",
};

export default function CharactersClient({
  initialCharacters,
  initialBeta,
}: {
  initialCharacters: Character[];
  initialBeta?: { lang: string; items: Character[] };
}) {
  const lang = useGameLocale();
  const t = useT();
  const bp = useBetaPrefix();
  const channel = useChannel();
  const [characters, setCharacters] = useState<Character[]>(initialCharacters);
  const [relicMap, setRelicMap] = useState<Record<string, Relic>>({});
  const [cardMap, setCardMap] = useState<Record<string, Card>>({});
  const [loading, setLoading] = useState(false);
  const initialRender = useRef(true);
  const betaAdditions = useBetaAdditions<Character>(
    "characters",
    lang,
    initialBeta,
  );
  const betaIds = new Set(betaAdditions.map((c) => c.id));
  const allCharacters = inCharacterOrder(
    [...characters.filter((c) => !betaIds.has(c.id)), ...betaAdditions],
    (c) => c.id,
  );

  useEffect(() => {
    const merged = bp ? "" : "&channel=all";
    // Skip the first fetch if we have server data and lang is English.
    // Never skip on the beta channel: the server data is the stable
    // catalog, and cachedFetch appends channel=beta on /beta paths.
    if (initialRender.current) {
      initialRender.current = false;
      if (
        channel !== "beta" &&
        lang === "eng" &&
        initialCharacters.length > 0
      ) {
        // Still need relics and cards for tooltips on initial render
        Promise.all([
          cachedFetch<Relic[]>(`${API}/api/relics?lang=${lang}${merged}`),
          cachedFetch<Card[]>(`${API}/api/cards?lang=${lang}${merged}`),
        ]).then(([relics, cards]: [Relic[], Card[]]) => {
          const rm: Record<string, Relic> = {};
          for (const r of relics) rm[r.id] = r;
          setRelicMap(rm);
          const cm: Record<string, Card> = {};
          for (const c of cards) cm[c.id] = c;
          setCardMap(cm);
        });
        return;
      }
    }

    Promise.all([
      cachedFetch<Character[]>(`${API}/api/characters?lang=${lang}`),
      cachedFetch<Relic[]>(`${API}/api/relics?lang=${lang}${merged}`),
      cachedFetch<Card[]>(`${API}/api/cards?lang=${lang}${merged}`),
    ])
      .then(([chars, relics, cards]: [Character[], Relic[], Card[]]) => {
        setCharacters(chars);
        const rm: Record<string, Relic> = {};
        for (const r of relics) rm[r.id] = r;
        setRelicMap(rm);
        const cm: Record<string, Card> = {};
        for (const c of cards) cm[c.id] = c;
        setCardMap(cm);
      })
      .finally(() => setLoading(false));
  }, [lang, channel]);

  if (loading) {
    return (
      <div className="text-center py-12 text-[var(--text-muted)]">
        {t("Loading...")}
      </div>
    );
  }

  return (
    <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6 max-sm:overflow-x-clip">
      {allCharacters.map((char) => {
        const style =
          colorStyles[char.color || ""] ||
          "border-[var(--border-subtle)] from-line-strong/20";
        return (
          <Link
            href={`${bp}/characters/${char.id.toLowerCase()}`}
            key={char.id}
            className={`rounded-xl border-2 ${style} bg-gradient-to-br to-transparent bg-[var(--bg-card)] p-6 transition-all hover:shadow-lg hover:shadow-scrim/20 cursor-pointer`}
          >
            <div className="flex items-center gap-3 mb-2">
              <h2 className="text-2xl font-bold text-[var(--text-primary)]">
                {char.name}
              </h2>
              {betaIds.has(char.id) && <BetaBadge />}
              <img
                src={imageUrl(
                  `${(char.image_url ?? "/static/images/characters/x").replace(/[^/]*$/, "")}character_icon_${char.id.toLowerCase()}.webp`,
                )}
                alt={t("{name} - Slay the Spire 2 Character", {
                  name: char.name,
                })}
                className="w-10 h-10 rounded-full object-cover border-2 border-[var(--border-subtle)] ml-auto flex-shrink-0"
                loading="lazy"
                crossOrigin="anonymous"
              />
            </div>
            <p className="text-sm text-[var(--text-secondary)] mb-5">
              <RichDescription text={char.description} />
            </p>

            <div className="grid grid-cols-3 gap-3 mb-5">
              <div className="bg-[var(--bg-primary)] rounded-lg p-3 text-center">
                <div className="text-sm text-[var(--text-secondary)] mb-1">
                  {t("HP")}
                </div>
                <div className="text-xl font-bold text-danger">
                  {char.starting_hp}
                </div>
              </div>
              <div className="bg-[var(--bg-primary)] rounded-lg p-3 text-center">
                <div className="text-sm text-[var(--text-secondary)] mb-1">
                  {t("Gold")}
                </div>
                <div className="text-xl font-bold text-[var(--accent-gold)]">
                  {char.starting_gold}
                </div>
              </div>
              <div className="bg-[var(--bg-primary)] rounded-lg p-3 text-center">
                <div className="text-sm text-[var(--text-secondary)] mb-1">
                  {t("Energy")}
                </div>
                <div className="text-xl font-bold text-warning">
                  {char.max_energy ?? 3}
                </div>
              </div>
            </div>

            <div className="mb-4">
              <h3 className="text-sm font-semibold text-[var(--text-secondary)] mb-2">
                {t("Starting Deck ({n} cards)", {
                  n: char.starting_deck.length,
                })}
              </h3>
              <div className="flex flex-wrap gap-1.5">
                {stackDeck(char.starting_deck).map(
                  ({ name: cardName, count }) => {
                    const cardData = cardMap[toUpperSnake(cardName)];
                    return (
                      <span
                        key={cardName}
                        className="relative text-sm px-2 py-0.5 rounded bg-[var(--bg-primary)] text-[var(--text-secondary)] border border-[var(--border-subtle)] cursor-help group/card"
                      >
                        {cardData?.name ??
                          cardName.replace(/([A-Z])/g, " $1").trim()}
                        {count > 1 && (
                          <span className="ml-1.5 font-semibold text-[var(--text-primary)] tabular-nums">
                            &times;{count}
                          </span>
                        )}
                        {cardData && (
                          <span className="pointer-events-none absolute bottom-full left-1/2 -translate-x-1/2 mb-1.5 w-44 opacity-0 group-hover/card:opacity-100 transition-opacity z-20">
                            <CardImage
                              id={cardData.id}
                              channel={cardRenderChannel(cardData)}
                              art={cardData.image_url}
                              alt={cardData.name}
                              className="w-44 h-auto drop-shadow-[0_6px_18px_rgba(0,0,0,0.65)]"
                            />
                          </span>
                        )}
                      </span>
                    );
                  },
                )}
              </div>
            </div>

            <div>
              <h3 className="text-sm font-semibold text-[var(--text-secondary)] mb-2">
                {t("Starting Relic")}
              </h3>
              <div className="flex flex-wrap gap-1.5">
                {char.starting_relics.map((relicName) => {
                  const relicData = relicMap[toUpperSnake(relicName)];
                  return (
                    <span
                      key={relicName}
                      className="relative inline-flex items-center gap-1.5 text-sm px-2 py-0.5 rounded bg-[var(--accent-gold)]/10 text-[var(--accent-gold)] border border-[var(--accent-gold)]/20 cursor-help group/relic"
                    >
                      {relicData?.image_url && (
                        <Thumb
                          src={imageUrl(relicData.image_url)}
                          alt=""
                          className="w-6 h-6 object-contain flex-shrink-0"
                          loading="lazy"
                          crossOrigin="anonymous"
                        />
                      )}
                      {relicData?.name ??
                        relicName.replace(/([A-Z])/g, " $1").trim()}
                      {relicData && (
                        <span className="pointer-events-none absolute bottom-full left-1/2 -translate-x-1/2 mb-1.5 w-60 px-2.5 py-2 rounded bg-[var(--bg-primary)] border border-[var(--border-subtle)] text-xs text-[var(--text-secondary)] leading-snug shadow-lg opacity-0 group-hover/relic:opacity-100 transition-opacity z-10 flex gap-2 items-start text-left">
                          {relicData.image_url && (
                            <Thumb
                              src={imageUrl(relicData.image_url)}
                              alt=""
                              className="w-9 h-9 object-contain flex-shrink-0 mt-0.5"
                              crossOrigin="anonymous"
                            />
                          )}
                          <span className="block">
                            <span className="block font-semibold text-[var(--accent-gold)] mb-1">
                              {relicData.name}
                            </span>
                            <span className="block">
                              <RichDescription
                                text={cleanDescription(relicData.description)}
                              />
                            </span>
                          </span>
                        </span>
                      )}
                    </span>
                  );
                })}
              </div>
            </div>
          </Link>
        );
      })}
    </div>
  );
}
