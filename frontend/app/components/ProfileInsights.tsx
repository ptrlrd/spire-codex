"use client";

import { useT, useGameLocale, useFormatNumber } from "@/lib/i18n";
import { useState, useEffect } from "react";
import { Link } from "@/i18n/navigation";
import {
  Chart as ChartJS,
  BarElement,
  LineElement,
  PointElement,
  LinearScale,
  CategoryScale,
  Tooltip,
  Filler,
  type ChartOptions,
} from "chart.js";
import { Chart } from "react-chartjs-2";
import { cachedFetch } from "@/lib/fetch-cache";
import { CDN_BASE, imageUrl } from "@/lib/image-url";
import CardImage from "./CardImage";
import { cardRenderChannel } from "@/lib/card-fallback";
import { useBetaPrefix } from "@/lib/api/prefix.client";
import IconSelect from "@/app/components/IconSelect";
import AscensionHeatmap, {
  type AscensionMatrix,
} from "@/app/components/AscensionHeatmap";
import EloTrajectory, { type EloPoint } from "@/app/components/EloTrajectory";
import CharacterTag from "@/app/components/CharacterTag";
import { CHARACTER_HEX, textColor } from "@/lib/character-colors";
import Thumb from "@/app/components/Thumb";

ChartJS.register(
  BarElement,
  LineElement,
  PointElement,
  LinearScale,
  CategoryScale,
  Tooltip,
  Filler,
);

const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
const GRID = "rgba(140,140,150,0.14)";
const TICK = "#8b8b93";

const MODE_COLORS: Record<string, string> = {
  solo: "#e8b830",
  coop: "#3873a9",
  daily: "#23935b",
  custom: "#6b5b8a",
  blitz: "#f07c1e",
  dread: "#d53b27",
};

const REST_COLORS: Record<string, string> = {
  SMITH: "#e8b830",
  HEAL: "#23935b",
  MEND: "#3aa8a0",
  DIG: "#c5894a",
  CLONE: "#6b5b8a",
  COOK: "#f07c1e",
  LIFT: "#d53b27",
  HATCH: "#3873a9",
  KINDLE: "#bf5a85",
};

interface ComparableRow {
  id: string;
  name?: string;
  label?: string;
  count: number;
  pct: number;
  community_pct?: number | null;
  pct_low_hp?: number;
  community_pct_low_hp?: number | null;
}

interface BoonRow {
  id: string;
  name: string;
  count: number;
  take_rate?: number;
  offered?: number;
  community_take_rate?: number | null;
}

interface CardDelta {
  id: string;
  your_pick_rate: number;
  community_pick_rate: number;
  gap: number;
  offered: number;
  picked: number;
}

interface RelicDelta {
  id: string;
  your_rate: number;
  community_rate: number;
  gap: number;
  runs_with: number;
  runs: number;
}

interface EventDivergence {
  event_id: string;
  event_name: string | null;
  option_id: string;
  option_label: string | null;
  your_pct: number;
  community_pct: number;
  gap: number;
  visits: number;
}

interface DangerCell {
  visits: number;
  avg_dmg_pct: number;
  death_rate: number;
  community_death_rate?: number | null;
}

interface ActivityWeek {
  week: string;
  runs: number;
  wins: number;
  win_rate: number;
  solo: number;
  coop: number;
  daily: number;
  custom: number;
  blitz?: number;
  dread?: number;
}

interface CharacterRow {
  id: string;
  name?: string;
  runs: number;
  wins: number;
  win_rate: number;
  share: number;
  community_win_rate?: number | null;
  community_share?: number | null;
}

export interface PersonalBest {
  run_hash: string;
  character: string;
  run_time: number;
  ascension: number;
  floors_reached: number;
}

export interface PersonalBests {
  fastest_solo?: PersonalBest;
  fastest_multi?: PersonalBest;
  highest_ascension?: PersonalBest;
  todays_daily?: PersonalBest;
  fastest_daily?: PersonalBest;
  fastest_blitz?: PersonalBest;
  fastest_dread?: PersonalBest;
}

export interface Insights {
  ascension_matrix?: AscensionMatrix;
  total_runs: number;
  total_wins?: number;
  total_losses?: number;
  total_abandoned?: number;
  win_rate?: number;
  by_character?: CharacterRow[];
  runs_walked: number;
  runs_capped?: boolean;
  deaths?: { encounters?: ComparableRow[]; events?: ComparableRow[] };
  rest_sites?: ComparableRow[];
  ancient_picks?: BoonRow[];
  event_divergence?: EventDivergence[];
  card_picks?: { over_picked: CardDelta[]; under_picked: CardDelta[] };
  relic_picks?: { over_carried: RelicDelta[]; under_carried: RelicDelta[] };
  map_danger?: { act: number; types: Record<string, DangerCell> }[];
  streaks?: { current_win_streak: number; best_win_streak: number };
  elo?: {
    current: number;
    peak: number;
    lifetime: number;
    runs: number;
    by_character?: Record<string, { elo: number; runs: number; wins: number }>;
    history: EloPoint[];
  } | null;
  activity?: ActivityWeek[];
  percentiles?: {
    win_rate: number;
    win_rate_percentile: number;
    runs: number;
    runs_percentile: number;
    players: number;
  } | null;
  records?: {
    fastest_win?: { run_time: number; run_hash: string } | null;
    longest_run?: { run_time: number; run_hash: string } | null;
    biggest_deck?: { size: number; run_hash: string } | null;
  };
}

export interface EntityInfo {
  id: string;
  name: string;
  image_url: string | null;
  color?: string | null;
  pool?: string | null;
}

const CHARACTERS = [
  "ironclad",
  "silent",
  "defect",
  "necrobinder",
  "regent",
  "fool",
] as const;
// Same canonical order the stats page uses, so both lists line up.
const CHAR_ORDER = CHARACTERS.map((c) => c.toUpperCase());

// Insight scope filters: character (icon dropdown), ascension, players, and
// game version, all defaulting to All. Each change re-fetches the whole
// insights payload filtered to that slice; the version list mirrors the
// stats pages (the snapshot's stat_versions, newest first).
export interface InsightFilters {
  character: string | null;
  ascension: string;
  players: string;
  version: string;
}

export const EMPTY_INSIGHT_FILTERS: InsightFilters = {
  character: null,
  ascension: "",
  players: "",
  version: "",
};

export function insightFilterQuery(f: InsightFilters): string {
  const params = new URLSearchParams();
  if (f.character) params.set("character", f.character);
  if (f.ascension) params.set("ascension", f.ascension);
  if (f.players) params.set("players", f.players);
  if (f.version) params.set("version", f.version);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

export function InsightsFilterBar({
  value,
  onChange,
  lang,
}: {
  value: InsightFilters;
  onChange: (f: InsightFilters) => void;
  lang: string;
}) {
  const t = useT();
  const [versions, setVersions] = useState<string[]>([]);
  useEffect(() => {
    fetch(`${API}/api/runs/versions`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => setVersions(d?.stat_versions || []))
      .catch(() => {});
  }, []);
  const set = (patch: Partial<InsightFilters>) =>
    onChange({ ...value, ...patch });

  return (
    <div className="flex flex-wrap items-center gap-2">
      <IconSelect
        label={t("Any Character")}
        value={value.character ?? ""}
        options={CHARACTERS.map((c) => ({
          label: t(c.charAt(0).toUpperCase() + c.slice(1)),
          value: c.toUpperCase(),
          icon: `${CDN_BASE}/ui/characters/character_icon_${c}.webp`,
        }))}
        onChange={(v) => set({ character: v || null })}
      />
      <IconSelect
        label={t("Any Ascension")}
        value={value.ascension}
        options={Array.from({ length: 11 }, (_, i) => ({
          label: `A${i}`,
          value: String(i),
        }))}
        onChange={(v) => set({ ascension: v })}
      />
      <IconSelect
        label={t("All")}
        value={value.players}
        options={[
          { label: t("Solo"), value: "1" },
          { label: t("2P"), value: "2" },
          { label: t("3P"), value: "3" },
          { label: t("4P"), value: "4" },
        ]}
        onChange={(v) => set({ players: v })}
      />
      {versions.length > 0 && (
        <IconSelect
          label={t("Any Version")}
          value={value.version}
          options={versions.map((v) => ({ label: v, value: v }))}
          onChange={(v) => set({ version: v })}
        />
      )}
    </div>
  );
}

// Card-pool pill: the character whose pool the card belongs to, so players
// grinding several characters can tell which one a pick-delta is about.
function CharacterPill({ color }: { color: string | null | undefined }) {
  const t = useT();
  const key = (color || "").toLowerCase();
  const hex = CHARACTER_HEX[key];
  if (!hex) return null;
  const label = t(key.charAt(0).toUpperCase() + key.slice(1));
  return (
    <span
      className="inline-flex items-center justify-center w-5 h-5 rounded-full border shrink-0"
      style={{ borderColor: hex, backgroundColor: `${hex}26` }}
      title={label}
    >
      <img
        src={`${CDN_BASE}/ui/characters/character_icon_${key}.webp`}
        alt={label}
        crossOrigin="anonymous"
        loading="lazy"
        className="w-3.5 h-3.5 object-contain"
      />
    </span>
  );
}

const DANGER_TYPES = ["monster", "elite", "boss", "unknown"] as const;
const DANGER_LABELS: Record<string, string> = {
  monster: "Monsters",
  elite: "Elites",
  boss: "Bosses",
  unknown: "Unknown rooms",
};

function formatTime(seconds: number): string {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  if (h > 0) return `${h}h ${m}m ${s}s`;
  return `${m}m ${s}s`;
}

function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div className="bg-[var(--bg-card)] rounded-lg border border-[var(--border-subtle)] p-4">
      <h3 className="text-xs font-semibold text-[var(--text-muted)] uppercase tracking-wider mb-3">
        {title}
      </h3>
      {children}
    </div>
  );
}

// The "you vs everyone" primitive: two thin bars on one scale.
function CompareBars({
  you,
  community,
  lang,
}: {
  you: number;
  community: number | null | undefined;
  lang: string;
}) {
  const t = useT();
  return (
    <div className="space-y-0.5">
      <div className="flex items-center gap-2">
        <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
          {t("You")}
        </span>
        <div className="flex-1 h-1.5 rounded-full bg-[var(--bg-primary)] overflow-hidden">
          <div
            className="h-full rounded-full bg-[var(--accent-gold)]"
            style={{ width: `${Math.min(you, 100)}%` }}
          />
        </div>
        <span className="w-12 text-right text-[10px] tabular-nums text-[var(--text-primary)]">
          {you}%
        </span>
      </div>
      <div className="flex items-center gap-2">
        <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
          {t("Community")}
        </span>
        <div className="flex-1 h-1.5 rounded-full bg-[var(--bg-primary)] overflow-hidden">
          <div
            className="h-full rounded-full bg-[var(--accent-gold)] opacity-40"
            style={{ width: `${Math.min(community ?? 0, 100)}%` }}
          />
        </div>
        <span className="w-12 text-right text-[10px] tabular-nums text-[var(--text-tertiary)]">
          {community != null ? `${community}%` : "—"}
        </span>
      </div>
    </div>
  );
}

// Savant-style percentile slider: a track with a positioned, color-coded dot.
function PercentileSlider({
  label,
  valueText,
  percentile,
  lang,
}: {
  label: string;
  valueText: string;
  percentile: number;
  lang: string;
}) {
  const t = useT();
  const hue = Math.round((percentile / 100) * 120); // red 0 → green 120
  const color = `hsl(${hue}, 65%, 52%)`;
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-sm">
        <span className="text-[var(--text-secondary)]">{label}</span>
        <span className="text-[var(--text-primary)] font-medium tabular-nums">
          {valueText}
        </span>
      </div>
      <div className="relative h-2 rounded-full bg-[var(--bg-primary)]">
        <div
          className="absolute inset-y-0 left-0 rounded-full opacity-25"
          style={{ width: `${percentile}%`, backgroundColor: color }}
        />
        <div
          className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-5 h-5 rounded-full border-2 border-[var(--bg-card)] flex items-center justify-center text-[8px] font-bold text-on-fill"
          style={{
            left: `${Math.min(Math.max(percentile, 3), 97)}%`,
            backgroundColor: color,
          }}
        >
          {percentile}
        </div>
      </div>
      <p className="text-[10px] text-[var(--text-muted)]">
        {t("Better than")} {percentile}% {t("of ranked players")}
      </p>
    </div>
  );
}

function GapBadge({ gap }: { gap: number }) {
  const cls =
    gap > 0
      ? "text-success"
      : gap < 0
        ? "text-danger"
        : "text-[var(--text-muted)]";
  return (
    <span className={`text-xs font-medium tabular-nums ${cls}`}>
      {gap > 0 ? "+" : ""}
      {gap.toFixed(1)}%
    </span>
  );
}

function CardDeltaList({
  rows,
  cards,
  lang,
}: {
  rows: CardDelta[];
  cards: Record<string, EntityInfo>;
  lang: string;
}) {
  const t = useT();
  const bp = useBetaPrefix();
  if (rows.length === 0) {
    return (
      <p className="text-xs text-[var(--text-muted)]">
        {t("Not enough data yet.")}
      </p>
    );
  }
  return (
    <div className="space-y-1">
      {rows.map((d) => {
        const info = cards[d.id];
        return (
          <Link
            prefetch={false}
            key={d.id}
            href={`${bp}/cards/${d.id.toLowerCase()}`}
            className="flex items-center gap-3 py-1.5 hover:bg-[var(--bg-card-hover)] rounded px-2 -mx-2 transition-colors"
          >
            <span className="flex-shrink-0 w-10 h-[52px] flex items-center justify-center">
              <CardImage
                id={d.id}
                channel={cardRenderChannel(info)}
                art={info?.image_url}
                alt={info?.name || d.id}
                className="max-w-full max-h-full object-contain drop-shadow"
              />
            </span>
            <span className="flex-1 min-w-0">
              <span className="flex items-center gap-1.5 min-w-0">
                <span className="truncate text-sm text-[var(--text-primary)]">
                  {info?.name || d.id.replace(/_/g, " ")}
                </span>
                <CharacterPill color={info?.color} />
              </span>
              <span className="block text-[10px] text-[var(--text-muted)] tabular-nums">
                {t("You")} {d.your_pick_rate}% · {t("Community")}{" "}
                {d.community_pick_rate}% · {d.picked}/{d.offered} {t("offers")}
              </span>
            </span>
            <GapBadge gap={d.gap} />
          </Link>
        );
      })}
    </div>
  );
}

function RelicDeltaList({
  rows,
  relics,
  lang,
}: {
  rows: RelicDelta[];
  relics: Record<string, EntityInfo>;
  lang: string;
}) {
  const t = useT();
  const bp = useBetaPrefix();
  if (rows.length === 0) {
    return (
      <p className="text-xs text-[var(--text-muted)]">
        {t("Not enough data yet.")}
      </p>
    );
  }
  return (
    <div className="space-y-1">
      {rows.map((d) => {
        const info = relics[d.id];
        return (
          <Link
            prefetch={false}
            key={d.id}
            href={`${bp}/relics/${d.id.toLowerCase()}`}
            className="flex items-center gap-3 py-1.5 hover:bg-[var(--bg-card-hover)] rounded px-2 -mx-2 transition-colors"
          >
            <span className="flex-shrink-0 w-9 h-9 rounded bg-[var(--bg-primary)] border border-[var(--border-subtle)] overflow-hidden flex items-center justify-center">
              {info?.image_url ? (
                <Thumb
                  src={imageUrl(info.image_url)}
                  alt={info?.name || d.id}
                  className="w-full h-full object-contain p-0.5"
                  crossOrigin="anonymous"
                  loading="lazy"
                />
              ) : (
                <span className="text-[9px] text-[var(--text-muted)]">—</span>
              )}
            </span>
            <span className="flex-1 min-w-0">
              <span className="flex items-center gap-1.5 min-w-0">
                <span className="truncate text-sm text-[var(--text-primary)]">
                  {info?.name || d.id.replace(/_/g, " ")}
                </span>
                <CharacterPill color={info?.pool} />
              </span>
              <span className="block text-[10px] text-[var(--text-muted)] tabular-nums">
                {t("You")} {d.your_rate}% · {t("Community")} {d.community_rate}%
                · {d.runs_with}/{d.runs} {t("runs")}
              </span>
            </span>
            <GapBadge gap={d.gap} />
          </Link>
        );
      })}
    </div>
  );
}

// Weekly stacked run counts by mode, with the week's win rate as a line on
// the right axis. Weeks are the real cadence of play; months hid too much.
function ActivityChart({ rows, lang }: { rows: ActivityWeek[]; lang: string }) {
  const t = useT();
  const labels = rows.map((r) => r.week.slice(5));
  const modeKeys = [
    "solo",
    "coop",
    "daily",
    "custom",
    "blitz",
    "dread",
  ] as const;
  const modeLabels: Record<string, string> = {
    solo: t("Solo"),
    coop: t("Co-op"),
    daily: t("Daily"),
    custom: t("Custom"),
    blitz: t("Blitz"),
    dread: t("Dread"),
  };
  const data = {
    labels,
    datasets: [
      ...modeKeys
        .filter((k) => rows.some((r) => (r[k] ?? 0) > 0))
        .map((k) => ({
          type: "bar" as const,
          label: modeLabels[k],
          data: rows.map((r) => r[k] ?? 0),
          backgroundColor: MODE_COLORS[k],
          stack: "runs",
          yAxisID: "y",
          borderRadius: 2,
        })),
      {
        type: "line" as const,
        label: t("Win rate"),
        data: rows.map((r) => r.win_rate),
        borderColor: "#e0ddd8",
        backgroundColor: "#e0ddd8",
        yAxisID: "y1",
        tension: 0.3,
        pointRadius: 2.5,
        borderWidth: 1.5,
      },
    ],
  };
  const opts: ChartOptions = {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        callbacks: {
          label: (ctx) =>
            ctx.dataset.yAxisID === "y1"
              ? `${ctx.dataset.label}: ${ctx.parsed.y}%`
              : `${ctx.dataset.label}: ${ctx.parsed.y}`,
        },
      },
    },
    scales: {
      x: {
        stacked: true,
        grid: { display: false },
        border: { display: false },
        ticks: {
          color: TICK,
          font: { size: 9 },
          maxRotation: 0,
          autoSkip: true,
        },
      },
      y: {
        stacked: true,
        position: "left",
        grid: { color: GRID },
        border: { display: false },
        ticks: { color: TICK, font: { size: 10 }, precision: 0 },
      },
      y1: {
        position: "right",
        min: 0,
        max: 100,
        grid: { display: false },
        border: { display: false },
        ticks: { color: TICK, font: { size: 10 }, callback: (v) => `${v}%` },
      },
    },
  };
  return (
    <div>
      <div className="h-48">
        <Chart type="bar" data={data} options={opts} />
      </div>
      <div className="flex flex-wrap gap-3 mt-2">
        {modeKeys
          .filter((k) => rows.some((r) => (r[k] ?? 0) > 0))
          .map((k) => (
            <span
              key={k}
              className="flex items-center gap-1.5 text-[10px] text-[var(--text-muted)]"
            >
              <span
                className="w-2.5 h-2.5 rounded-[3px]"
                style={{ background: MODE_COLORS[k] }}
              />
              {modeLabels[k]}
            </span>
          ))}
        <span className="flex items-center gap-1.5 text-[10px] text-[var(--text-muted)]">
          <span className="w-2.5 h-0.5" style={{ background: "#e0ddd8" }} />
          {t("Win rate")}
        </span>
      </div>
    </div>
  );
}

// Compact act x node-type table: your death rate per cell, community's under
// it. Red when you die there more than the community, green when less.
function DangerTable({
  rows,
  lang,
}: {
  rows: NonNullable<Insights["map_danger"]>;
  lang: string;
}) {
  const t = useT();
  const acts = rows.filter((a) =>
    Object.values(a.types || {}).some((c) => (c.visits || 0) >= 10),
  );
  if (acts.length === 0) {
    return (
      <p className="text-xs text-[var(--text-muted)]">
        {t("Not enough data yet.")}
      </p>
    );
  }
  const cols = DANGER_TYPES.filter((ty) =>
    acts.some((a) => (a.types?.[ty]?.visits || 0) >= 10),
  );
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr>
            <th className="text-left font-normal text-[10px] uppercase tracking-wider text-[var(--text-tertiary)] pb-2" />
            {cols.map((ty) => (
              <th
                key={ty}
                className="text-right font-normal text-[10px] uppercase tracking-wider text-[var(--text-tertiary)] pb-2 pl-4"
              >
                {t(DANGER_LABELS[ty])}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {acts.map((a) => (
            <tr key={a.act} className="border-t border-[var(--border-subtle)]">
              <td className="py-1.5 text-[var(--text-secondary)]">
                {t("Act")} {a.act + 1}
              </td>
              {cols.map((ty) => {
                const cell = a.types?.[ty];
                if (!cell || (cell.visits || 0) < 10) {
                  return (
                    <td
                      key={ty}
                      className="py-1.5 pl-4 text-right text-[var(--text-muted)]"
                    >
                      —
                    </td>
                  );
                }
                const comm = cell.community_death_rate;
                const worse = comm != null && cell.death_rate > comm;
                const better = comm != null && cell.death_rate < comm;
                return (
                  <td key={ty} className="py-1.5 pl-4 text-right tabular-nums">
                    <span
                      className={
                        worse
                          ? "text-danger"
                          : better
                            ? "text-success"
                            : "text-[var(--text-primary)]"
                      }
                    >
                      {cell.death_rate}%
                    </span>
                    {comm != null && (
                      <span className="block text-[10px] text-[var(--text-muted)]">
                        {comm}%
                      </span>
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// One 100%-stacked campfire distribution bar with per-segment colors.
function RestStack({
  rows,
  pctKey,
  dim,
}: {
  rows: ComparableRow[];
  pctKey: "pct" | "pct_low_hp";
  dim?: boolean;
}) {
  return (
    <div
      className={`flex h-3 rounded-full overflow-hidden bg-[var(--bg-primary)] ${dim ? "opacity-50" : ""}`}
    >
      {rows.map((r) => {
        const w = pctKey === "pct" ? r.pct : r.pct_low_hp;
        if (!w || w <= 0) return null;
        return (
          <div
            key={r.id}
            style={{
              width: `${w}%`,
              background: REST_COLORS[r.id] || "#596068",
            }}
            title={`${r.label || r.id}: ${w}%`}
          />
        );
      })}
    </div>
  );
}

function RestSection({ mine, lang }: { mine: ComparableRow[]; lang: string }) {
  const t = useT();
  // Community distribution rebuilt from the community_pct fields riding on
  // the personal rows (same ids, same order).
  const commAll: ComparableRow[] = mine.map((r) => ({
    ...r,
    pct: r.community_pct ?? 0,
  }));
  const hasLowHp = mine.some((r) => (r.pct_low_hp ?? 0) > 0);
  return (
    <div className="space-y-4">
      <div className="space-y-1.5">
        <p className="text-[10px] uppercase tracking-wider text-[var(--text-tertiary)]">
          {t("All campfire visits")}
        </p>
        <div className="flex items-center gap-2">
          <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
            {t("You")}
          </span>
          <div className="flex-1">
            <RestStack rows={mine} pctKey="pct" />
          </div>
        </div>
        <div className="flex items-center gap-2">
          <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
            {t("Community")}
          </span>
          <div className="flex-1">
            <RestStack rows={commAll} pctKey="pct" dim />
          </div>
        </div>
      </div>
      {hasLowHp && (
        <div className="space-y-1.5">
          <p className="text-[10px] uppercase tracking-wider text-[var(--text-tertiary)]">
            {t("Arriving below half HP")}
          </p>
          <div className="flex items-center gap-2">
            <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
              {t("You")}
            </span>
            <div className="flex-1">
              <RestStack rows={mine} pctKey="pct_low_hp" />
            </div>
          </div>
          <div className="flex items-center gap-2">
            <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
              {t("Community")}
            </span>
            <div className="flex-1">
              <RestStack
                rows={mine.map((r) => ({
                  ...r,
                  pct_low_hp: r.community_pct_low_hp ?? 0,
                }))}
                pctKey="pct_low_hp"
                dim
              />
            </div>
          </div>
        </div>
      )}
      <div className="flex flex-wrap gap-3">
        {mine.map((r) => (
          <span
            key={r.id}
            className="flex items-center gap-1.5 text-[10px] text-[var(--text-muted)]"
          >
            <span
              className="w-2.5 h-2.5 rounded-[3px]"
              style={{ background: REST_COLORS[r.id] || "#596068" }}
            />
            {r.label || r.id} {r.pct}%
            <span className="text-[var(--text-tertiary)]">
              ({r.community_pct ?? "—"}%)
            </span>
          </span>
        ))}
      </div>
    </div>
  );
}

function DeathColumn({
  title,
  rows,
  lang,
}: {
  title: string;
  rows: ComparableRow[];
  lang: string;
}) {
  if (rows.length === 0) return null;
  return (
    <div>
      <p className="text-[10px] uppercase tracking-wider text-[var(--text-tertiary)] mb-1.5">
        {title}
      </p>
      <div className="space-y-1.5">
        {rows.map((d) => (
          <div key={d.id} className="flex items-center justify-between text-sm">
            <span className="text-[var(--text-primary)] truncate">
              {d.name || d.id.replace(/_/g, " ")}
            </span>
            <span className="text-xs text-[var(--text-tertiary)] tabular-nums shrink-0 ml-2">
              {d.count} · {d.pct.toFixed(1)}%
              {d.community_pct != null && (
                <span className="text-[var(--text-muted)]">
                  {" "}
                  ({d.community_pct.toFixed(1)}%)
                </span>
              )}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

function displayCharacter(id: string): string {
  const bare = id
    .replace(/^CHARACTER\./, "")
    .replace(/_/g, " ")
    .toLowerCase();
  return bare.charAt(0).toUpperCase() + bare.slice(1);
}

function BestTile({
  href,
  value,
  label,
  sub,
  rank,
}: {
  href: string;
  value: string;
  label: string;
  sub?: string;
  rank?: { rank: number; total: number } | null;
}) {
  const fmtN = useFormatNumber();
  return (
    <Link
      prefetch={false}
      href={href}
      className="bg-[var(--bg-primary)] rounded-lg p-3 text-center hover:bg-[var(--bg-card-hover)] transition-colors"
    >
      <p className="text-lg font-bold text-[var(--text-primary)] tabular-nums">
        {value}
      </p>
      <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-0.5">
        {label}
      </p>
      {(sub || rank) && (
        <p className="text-[10px] text-[var(--text-tertiary)] mt-0.5">
          {sub}
          {rank?.rank ? (
            <span className="text-[var(--accent-gold)]">
              {" "}
              #{fmtN(rank.rank)}
              <span className="text-[var(--text-muted)]">
                {" "}
                / {fmtN(rank.total)}
              </span>
            </span>
          ) : null}
        </p>
      )}
    </Link>
  );
}

// The full merged overview+insights layout, shared between the signed-in
// profile tab and the public /players page. `bests` and `personalRanks` are
// self-only extras; the public page simply omits them. Other players' daily
// runs deliberately stay off profiles (the leaderboards page has that board)
// — a stranger's run on your own profile just reads as a bug.
export function InsightsPanels({
  data,
  cards,
  relics,
  lang,
  bests,
  personalRanks,
}: {
  data: Insights;
  cards: Record<string, EntityInfo>;
  relics: Record<string, EntityInfo>;
  lang: string;
  bests?: PersonalBests | null;
  personalRanks?: Record<string, { rank: number; total: number } | null>;
}) {
  const t = useT();
  const fmtN = useFormatNumber();
  const bp = useBetaPrefix();
  const deathsEnc = data.deaths?.encounters || [];
  const bosses = deathsEnc.filter((d) => d.id.endsWith("_BOSS")).slice(0, 5);
  const elites = deathsEnc.filter((d) => d.id.endsWith("_ELITE")).slice(0, 5);
  const fights = deathsEnc
    .filter((d) => !d.id.endsWith("_BOSS") && !d.id.endsWith("_ELITE"))
    .slice(0, 5);
  const restSites = data.rest_sites || [];
  const boons = (data.ancient_picks || [])
    .filter((b) => (b.offered ?? 0) >= 5 && b.take_rate != null)
    .sort(
      (a, b) =>
        Math.abs(b.take_rate! - (b.community_take_rate ?? b.take_rate!)) -
        Math.abs(a.take_rate! - (a.community_take_rate ?? a.take_rate!)),
    )
    .slice(0, 8);
  const divergence = data.event_divergence || [];
  const records = data.records || {};
  const activity = (data.activity || []).filter((r) => r.runs > 0);
  const pct = data.percentiles;
  const streaks = data.streaks;
  const elo = data.elo;
  const hasRecords =
    records.fastest_win || records.longest_run || records.biggest_deck;
  const hasBests = bests && Object.values(bests).some(Boolean);
  const characters = (data.by_character || [])
    .filter((c) => c.runs > 0)
    .sort(
      (a, b) =>
        CHAR_ORDER.indexOf(a.id.toUpperCase()) -
        CHAR_ORDER.indexOf(b.id.toUpperCase()),
    );
  const losses =
    data.total_losses ??
    (data.total_wins != null ? data.total_runs - data.total_wins : null);

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
        {[
          [t("Runs"), data.total_runs],
          [t("Wins"), data.total_wins ?? 0],
          [t("Losses"), losses ?? 0],
          [t("Abandoned"), data.total_abandoned ?? 0],
          [t("Win rate"), `${data.win_rate ?? 0}%`],
        ].map(([label, value], i) => (
          <div
            key={String(label)}
            className={`bg-[var(--bg-card)] rounded-lg border border-[var(--border-subtle)] p-4 text-center ${i === 0 ? "col-span-2 sm:col-span-1" : ""}`}
          >
            <p className="text-2xl font-bold text-[var(--accent-gold)] tabular-nums">
              {value}
            </p>
            <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-1">
              {label}
            </p>
          </div>
        ))}
      </div>

      {(pct || streaks || elo) && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {pct && (
            <Section title={t("How you rank")}>
              <div className="space-y-4">
                <PercentileSlider
                  label={t("Win rate")}
                  valueText={`${pct.win_rate}%`}
                  percentile={pct.win_rate_percentile}
                  lang={lang}
                />
                <PercentileSlider
                  label={t("Runs submitted")}
                  valueText={`${pct.runs}`}
                  percentile={pct.runs_percentile}
                  lang={lang}
                />
              </div>
            </Section>
          )}
          {streaks && (
            <Section title={t("Streaks")}>
              <div className="grid grid-cols-2 gap-3">
                <div className="bg-[var(--bg-primary)] rounded-lg p-4 text-center">
                  <p className="text-2xl font-bold text-[var(--accent-gold)] tabular-nums">
                    {streaks.current_win_streak}
                  </p>
                  <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-1">
                    {t("Current win streak")}
                  </p>
                </div>
                <div className="bg-[var(--bg-primary)] rounded-lg p-4 text-center">
                  <p className="text-2xl font-bold text-[var(--accent-gold)] tabular-nums">
                    {streaks.best_win_streak}
                  </p>
                  <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-1">
                    {t("Best win streak")}
                  </p>
                </div>
              </div>
            </Section>
          )}
          {elo && (
            <Section title={t("Elo")}>
              <div className="grid grid-cols-2 gap-3">
                <div className="bg-[var(--bg-primary)] rounded-lg p-4 text-center">
                  <p className="text-2xl font-bold text-[var(--accent-gold)] tabular-nums">
                    {Math.round(elo.current)}
                  </p>
                  <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-1">
                    {t("Current Elo")}
                  </p>
                </div>
                <div className="bg-[var(--bg-primary)] rounded-lg p-4 text-center">
                  <p className="text-2xl font-bold text-[var(--accent-gold)] tabular-nums">
                    {Math.round(elo.peak)}
                  </p>
                  <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mt-1">
                    {t("Highest Elo Score Achieved")}
                  </p>
                </div>
              </div>
              {/* Each character is its own ladder; the tiles above blend them
                  weighted by how much each one was played. */}
              {elo.by_character && Object.keys(elo.by_character).length > 0 && (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 mt-3">
                  {Object.entries(elo.by_character)
                    .sort(
                      ([a], [b]) =>
                        CHAR_ORDER.indexOf(a.toUpperCase()) -
                        CHAR_ORDER.indexOf(b.toUpperCase()),
                    )
                    .map(([id, bc]) => (
                      <div
                        key={id}
                        className="bg-[var(--bg-primary)] rounded-lg px-3 py-2 flex items-center justify-between gap-2 text-xs"
                      >
                        <CharacterTag id={id} size={16} />
                        <span className="text-right shrink-0">
                          <span className="text-sm font-semibold tabular-nums text-[var(--text-primary)]">
                            {Math.round(bc.elo)}
                          </span>
                          <span className="text-[10px] text-[var(--text-muted)] ml-1.5">
                            {fmtN(bc.runs)} {t("Runs")}
                          </span>
                        </span>
                      </div>
                    ))}
                </div>
              )}
            </Section>
          )}
        </div>
      )}

      {(hasRecords || hasBests) && (
        <Section title={t("Personal Bests")}>
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
            {bests?.fastest_solo && (
              <BestTile
                href={`${bp}/runs/${bests.fastest_solo.run_hash}`}
                value={formatTime(bests.fastest_solo.run_time)}
                label={t("Fastest Solo")}
                sub={`${displayCharacter(bests.fastest_solo.character)} A${bests.fastest_solo.ascension}`}
                rank={personalRanks?.fastest_solo}
              />
            )}
            {bests?.fastest_multi && (
              <BestTile
                href={`${bp}/runs/${bests.fastest_multi.run_hash}`}
                value={formatTime(bests.fastest_multi.run_time)}
                label={t("Fastest Co-op")}
                sub={`${displayCharacter(bests.fastest_multi.character)} A${bests.fastest_multi.ascension}`}
                rank={personalRanks?.fastest_multi}
              />
            )}
            {bests?.highest_ascension && (
              <BestTile
                href={`${bp}/runs/${bests.highest_ascension.run_hash}`}
                value={`A${bests.highest_ascension.ascension}`}
                label={t("Highest Ascension")}
                sub={displayCharacter(bests.highest_ascension.character)}
                rank={personalRanks?.highest_ascension}
              />
            )}
            {bests?.fastest_daily && (
              <BestTile
                href={`${bp}/runs/${bests.fastest_daily.run_hash}`}
                value={formatTime(bests.fastest_daily.run_time)}
                label={t("Fastest Daily (All Time)")}
                sub={displayCharacter(bests.fastest_daily.character)}
                rank={personalRanks?.fastest_daily}
              />
            )}
            {bests?.fastest_blitz && (
              <BestTile
                href={`${bp}/runs/${bests.fastest_blitz.run_hash}`}
                value={formatTime(bests.fastest_blitz.run_time)}
                label={t("Fastest Blitz")}
                sub={displayCharacter(bests.fastest_blitz.character)}
                rank={personalRanks?.fastest_blitz}
              />
            )}
            {bests?.fastest_dread && (
              <BestTile
                href={`${bp}/runs/${bests.fastest_dread.run_hash}`}
                value={formatTime(bests.fastest_dread.run_time)}
                label={t("Fastest Dread")}
                sub={displayCharacter(bests.fastest_dread.character)}
                rank={personalRanks?.fastest_dread}
              />
            )}
            {!bests?.fastest_solo && records.fastest_win && (
              <BestTile
                href={`${bp}/runs/${records.fastest_win.run_hash}`}
                value={formatTime(records.fastest_win.run_time)}
                label={t("Fastest win")}
              />
            )}
            {records.longest_run && (
              <BestTile
                href={`${bp}/runs/${records.longest_run.run_hash}`}
                value={formatTime(records.longest_run.run_time)}
                label={t("Longest run")}
              />
            )}
            {records.biggest_deck && (
              <BestTile
                href={`${bp}/runs/${records.biggest_deck.run_hash}`}
                value={`${records.biggest_deck.size} ${t("cards")}`}
                label={t("Biggest deck")}
              />
            )}
          </div>
        </Section>
      )}

      {characters.length > 0 && (
        <Section title={t("Characters")}>
          <div className="space-y-3">
            {characters.map((c) => {
              const hex =
                CHARACTER_HEX[c.id.toLowerCase()] || "var(--text-muted)";
              return (
                <div key={c.id} className="space-y-1">
                  <div className="flex items-center justify-between text-sm">
                    <span
                      className="font-medium"
                      style={{ color: textColor(hex) }}
                    >
                      {(c.name || displayCharacter(c.id)).replace(
                        /^The\s+/i,
                        "",
                      )}
                    </span>
                    <span className="text-xs text-[var(--text-tertiary)] tabular-nums">
                      {c.runs} {t("runs")} · {c.share}%
                    </span>
                  </div>
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2">
                      <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
                        {t("You")}
                      </span>
                      <div className="flex-1 h-1.5 rounded-full bg-[var(--bg-primary)] overflow-hidden">
                        <div
                          className="h-full rounded-full"
                          style={{
                            width: `${Math.min(c.win_rate, 100)}%`,
                            backgroundColor: hex,
                          }}
                        />
                      </div>
                      <span className="w-12 text-right text-[10px] tabular-nums text-[var(--text-primary)]">
                        {c.win_rate}%
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <span className="w-16 text-[10px] text-[var(--text-tertiary)]">
                        {t("Community")}
                      </span>
                      <div className="flex-1 h-1.5 rounded-full bg-[var(--bg-primary)] overflow-hidden">
                        <div
                          className="h-full rounded-full opacity-40"
                          style={{
                            width: `${Math.min(c.community_win_rate ?? 0, 100)}%`,
                            backgroundColor: hex,
                          }}
                        />
                      </div>
                      <span className="w-12 text-right text-[10px] tabular-nums text-[var(--text-tertiary)]">
                        {c.community_win_rate != null
                          ? `${c.community_win_rate}%`
                          : "—"}
                      </span>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </Section>
      )}

      {activity.length >= 2 && (
        <Section title={t("Weekly activity")}>
          <ActivityChart rows={activity} lang={lang} />
        </Section>
      )}

      {(elo?.history?.length ?? 0) >= 2 && (
        <Section title={t("Elo over time")}>
          <EloTrajectory
            points={elo!.history}
            runLabel={t("Run")}
            winLabel={t("win")}
            lossLabel={t("loss")}
            axisLabel={t("rated solo A10 run")}
          />
        </Section>
      )}

      {Object.keys(data.ascension_matrix || {}).length > 0 && (
        <Section title={t("Win rate by character and ascension")}>
          <AscensionHeatmap matrix={data.ascension_matrix!} lang={lang} />
        </Section>
      )}

      {(bosses.length > 0 || elites.length > 0 || fights.length > 0) && (
        <Section title={t("What kills you")}>
          <p className="text-[11px] text-[var(--text-muted)] mb-3">
            {t("Share of your deaths. Gray = community share.")}
          </p>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <DeathColumn title={t("Bosses")} rows={bosses} lang={lang} />
            <DeathColumn title={t("Elites")} rows={elites} lang={lang} />
            <DeathColumn title={t("Monsters")} rows={fights} lang={lang} />
          </div>
        </Section>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {(data.map_danger || []).length > 0 && (
          <Section title={t("Where you die")}>
            <p className="text-[11px] text-[var(--text-muted)] mb-3">
              {t("How often a visit kills you. Gray = community.")}
            </p>
            <DangerTable rows={data.map_danger!} lang={lang} />
          </Section>
        )}
        {restSites.length > 0 && (
          <Section title={t("Your campfire choices")}>
            <RestSection mine={restSites} lang={lang} />
          </Section>
        )}
      </div>

      {data.card_picks && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <Section title={t("Cards you take more than most")}>
            <CardDeltaList
              rows={data.card_picks.over_picked || []}
              cards={cards}
              lang={lang}
            />
          </Section>
          <Section title={t("Cards you take less than most")}>
            <CardDeltaList
              rows={data.card_picks.under_picked || []}
              cards={cards}
              lang={lang}
            />
          </Section>
        </div>
      )}

      {data.relic_picks &&
        (data.relic_picks.over_carried.length > 0 ||
          data.relic_picks.under_carried.length > 0) && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Section title={t("Relics you take more than most")}>
              <RelicDeltaList
                rows={data.relic_picks.over_carried || []}
                relics={relics}
                lang={lang}
              />
            </Section>
            <Section title={t("Relics you take less than most")}>
              <RelicDeltaList
                rows={data.relic_picks.under_carried || []}
                relics={relics}
                lang={lang}
              />
            </Section>
          </div>
        )}

      {divergence.length > 0 && (
        <Section title={t("Event choices where you differ")}>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-3">
            {divergence.map((d) => (
              <div key={`${d.event_id}-${d.option_id}`} className="space-y-1">
                <div className="flex items-center justify-between text-sm gap-2">
                  <span className="min-w-0 truncate">
                    <Link
                      prefetch={false}
                      href={`${bp}/events/${d.event_id.toLowerCase()}`}
                      className="text-[var(--text-primary)] hover:text-[var(--accent-gold)] transition-colors"
                    >
                      {d.event_name || d.event_id.replace(/_/g, " ")}
                    </Link>
                    <span className="text-[var(--text-muted)]">
                      {" "}
                      · {d.option_label || d.option_id.replace(/_/g, " ")}
                    </span>
                  </span>
                  <GapBadge gap={d.gap} />
                </div>
                <CompareBars
                  you={d.your_pct}
                  community={d.community_pct}
                  lang={lang}
                />
              </div>
            ))}
          </div>
        </Section>
      )}

      {boons.length > 0 && (
        <Section title={t("Your boon take rates")}>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-3">
            {boons.map((b) => (
              <div key={b.id} className="space-y-1">
                <div className="flex items-center justify-between text-sm">
                  <span className="text-[var(--text-primary)]">
                    {b.name || b.id.replace(/_/g, " ")}
                  </span>
                  <span className="text-xs text-[var(--text-tertiary)] tabular-nums">
                    {b.count}/{b.offered} {t("offers")}
                  </span>
                </div>
                <CompareBars
                  you={b.take_rate!}
                  community={b.community_take_rate}
                  lang={lang}
                />
              </div>
            ))}
          </div>
        </Section>
      )}
    </div>
  );
}

// The map is keyed by the request it came from, so a language switch shows
// nothing (rather than the previous language's names) until the new catalog
// has arrived, and a failed request leaves the map empty instead of stale.
function useEntityMap(path: string): Record<string, EntityInfo> {
  const lang = useGameLocale();
  const url = `${API}${path}${path.includes("?") ? "&" : "?"}lang=${encodeURIComponent(lang)}&channel=all`;
  const [state, setState] = useState<{
    url: string;
    map: Record<string, EntityInfo>;
  }>({ url: "", map: {} });
  useEffect(() => {
    let alive = true;
    cachedFetch<EntityInfo[]>(url)
      .then((rows) => {
        if (!alive) return;
        const m: Record<string, EntityInfo> = {};
        for (const c of Array.isArray(rows) ? rows : [])
          m[c.id.toUpperCase()] = c;
        setState({ url, map: m });
      })
      .catch(() => {
        if (alive) setState({ url, map: {} });
      });
    return () => {
      alive = false;
    };
  }, [url]);
  return state.url === url ? state.map : EMPTY_ENTITY_MAP;
}

const EMPTY_ENTITY_MAP: Record<string, EntityInfo> = {};

export function useCardMap(): Record<string, EntityInfo> {
  return useEntityMap("/api/cards");
}

export function useRelicMap(): Record<string, EntityInfo> {
  return useEntityMap("/api/relics");
}

export default function ProfileInsights({
  bests,
  personalRanks,
}: {
  bests?: PersonalBests | null;
  personalRanks?: Record<string, { rank: number; total: number } | null>;
} = {}) {
  const lang = useGameLocale();
  const t = useT();
  const fmtN = useFormatNumber();
  const [data, setData] = useState<Insights | null>(null);
  const [loading, setLoading] = useState(true);
  const [building, setBuilding] = useState(false);
  const [claimedRuns, setClaimedRuns] = useState<number | null>(null);
  const [filters, setFilters] = useState<InsightFilters>(EMPTY_INSIGHT_FILTERS);
  const filtered =
    !!filters.character ||
    !!filters.ascension ||
    !!filters.players ||
    !!filters.version;
  const cards = useCardMap();
  const relics = useRelicMap();

  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setLoading(true);
    const q = insightFilterQuery(filters);
    // The first-ever view kicks a background walk server-side; poll until it
    // lands instead of holding a request open past the gateway timeout.
    const load = () => {
      fetch(`${API}/api/auth/insights${q}`, { credentials: "include" })
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (!alive) return;
          if (d && d.building) {
            setBuilding(true);
            if (typeof d.claimed_runs === "number")
              setClaimedRuns(d.claimed_runs);
            timer = setTimeout(load, 5000);
            return;
          }
          setBuilding(false);
          setData(d);
          setLoading(false);
        })
        .catch(() => {
          if (!alive) return;
          setBuilding(false);
          setLoading(false);
        });
    };
    load();
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
    };
  }, [filters]);

  if (!data && (building || loading)) {
    return (
      <div className="space-y-3">
        {building && (
          <p className="text-sm text-[var(--text-secondary)]">
            {t("Crunching your runs. The first load can take a minute or two.")}
            {claimedRuns ? ` · ${fmtN(claimedRuns)} ${t("runs")}` : ""}
          </p>
        )}
        {[...Array(4)].map((_, i) => (
          <div
            key={i}
            className="h-24 bg-[var(--bg-card)] rounded-lg animate-pulse"
          />
        ))}
      </div>
    );
  }

  if (!filtered && (!data || !data.runs_walked)) {
    return (
      <p className="text-sm text-[var(--text-secondary)] py-4">
        {t("No insights yet. Upload and claim runs to see how you play.")}
      </p>
    );
  }

  return (
    <div className={`space-y-4 ${loading ? "opacity-60" : ""}`}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-[var(--text-muted)]">
          {t(
            "Your runs through the community lens. Every section compares you with all submitted runs.",
          )}
          {data?.runs_capped
            ? ` ${t("Based on your most recent runs only.")}`
            : ""}
        </p>
        <InsightsFilterBar value={filters} onChange={setFilters} lang={lang} />
      </div>
      {data && data.runs_walked ? (
        <InsightsPanels
          data={data}
          cards={cards}
          relics={relics}
          lang={lang}
          bests={filtered ? undefined : bests}
          personalRanks={filtered ? undefined : personalRanks}
        />
      ) : (
        <p className="text-sm text-[var(--text-secondary)] py-4">
          {t("Not enough data yet.")}
        </p>
      )}
    </div>
  );
}
