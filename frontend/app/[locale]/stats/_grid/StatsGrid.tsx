"use client";

import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useRouter } from "@/i18n/navigation";
import type { NumberFormatter } from "@/lib/number-format";
import { useT, useGameLocale, useFormatNumber } from "@/lib/i18n";
import { useBetaPrefix } from "@/lib/api/prefix.client";
import { dataThroughLabel } from "@/lib/data-through";
import { colorTextClass } from "@/lib/character-colors";
import { fullCardUrl, imageUrl } from "@/lib/image-url";
import { replaceQuery } from "@/lib/replace-query";
import { useBetaRenderVersion } from "@/app/components/BetaRenderVersionProvider";
import BetaBadge from "@/app/components/BetaBadge";
import StatsRebuildingNotice from "@/app/components/StatsRebuildingNotice";
import BracketPicker from "./BracketPicker";
import StatsLinks from "./StatsLinks";
import { cohortLabel } from "./bracket";
import {
  clearPrefs,
  loadPrefs,
  moveColumn,
  orderColumns,
  parseGridView,
  savePrefs,
  writeGridView,
  type GridViewState,
  type GridPrefs,
} from "./prefs";
import { KINDS, type ColKey } from "./kinds";
import {
  GRID_QUERY_FIELDS,
  gridQueryFlags,
  matchGridQuery,
  parseGridQuery,
} from "@/lib/grid-query";
import { unpackRows, usesCharacterRows, type GridPayload } from "./pack";
import { countGroupRows, takeGroups, useMountedRows } from "./progressive";
import type { GridRow } from "./types";
import { CHARACTER_ORDER } from "@/lib/character-order";
import "@/app/stats-grid.css";

const SMALL_SAMPLE = 20;
const HIDDEN_SAMPLE = 5;

const CARD_COLORS = [...CHARACTER_ORDER, "colorless"];
const ENTITY_GROUPS = ["cards", "relics", "potions"];
const CHARACTER_COLORS = new Set([
  "ironclad",
  "silent",
  "defect",
  "necrobinder",
  "regent",
  "fool",
]);

interface Column {
  key: ColKey;
  label: string;
  title: string;
  align: "left" | "right" | "center";
  descFirst: boolean;
  sortField: keyof GridRow | null;
}

const PHONE_THIRD: ColKey[] = [
  "pickRate",
  "buyRate",
  "share",
  "useRate",
  "holdRate",
  "n",
];

function LiftBar({ value, scale }: { value: number | null; scale: number }) {
  const width =
    value === null ? 0 : Math.min(50, (Math.abs(value) / scale) * 50);
  const sign =
    value === null || value === 0 ? undefined : value > 0 ? "pos" : "neg";
  return (
    <span
      aria-hidden
      data-sign={sign}
      className="sg-bar-track sg-lift relative h-2 w-16 shrink-0 rounded-full bg-[var(--border-subtle)]"
      style={
        sign ? ({ "--sg-fill": `${width}%` } as React.CSSProperties) : undefined
      }
    />
  );
}

const COLUMN_DEFS: Record<ColKey, Omit<Column, "key">> = {
  name: {
    label: "Name",
    title: "Name",
    align: "left",
    descFirst: false,
    sortField: "name",
  },
  score: {
    label: "Score",
    title:
      "Codex Score: the win rate of seats that held it, shrunk toward the cohort baseline and mapped to 0 to 100.",
    align: "right",
    descFirst: true,
    sortField: "score",
  },
  elo: {
    label: "Elo",
    title:
      "Codex Elo: how often players take it over the other options on the same screen, fitted as a Bradley-Terry rating.",
    align: "right",
    descFirst: true,
    sortField: "elo",
  },
  winRate: {
    label: "Win%",
    title: "Share of seats that held it and went on to win the run.",
    align: "right",
    descFirst: true,
    sortField: "winRate",
  },
  pickRate: {
    label: "Pick%",
    title: "How often it was taken when it was offered on a choice screen.",
    align: "right",
    descFirst: true,
    sortField: "pickRate",
  },
  holdRate: {
    label: "Hold%",
    title: "Share of all seats in the cohort that held it at some point.",
    align: "right",
    descFirst: true,
    sortField: "holdRate",
  },
  useRate: {
    label: "Used%",
    title: "Share of seats that obtained it and used it at least once.",
    align: "right",
    descFirst: true,
    sortField: "useRate",
  },
  buyRate: {
    label: "Buy%",
    title: "How often it was bought when it appeared on a shop shelf.",
    align: "right",
    descFirst: true,
    sortField: "buyRate",
  },
  share: {
    label: "Share",
    title: "This option's share of all choices made at this event.",
    align: "right",
    descFirst: true,
    sortField: "share",
  },
  lowHpShare: {
    label: "Low HP",
    title: "Share of these choices made while below half HP.",
    align: "right",
    descFirst: true,
    sortField: "lowHpShare",
  },
  lift: {
    label: "Lift",
    title:
      "Win rate minus what the same players were expected to win from the floor where they got it, in percentage points.",
    align: "right",
    descFirst: true,
    sortField: "lift",
  },
  n: {
    label: "Sample",
    title: "Sample size",
    align: "right",
    descFirst: true,
    sortField: "n",
  },
  offered: {
    label: "Seen",
    title: "Times offered on a choice screen",
    align: "right",
    descFirst: true,
    sortField: "offered",
  },
  picked: {
    label: "Taken",
    title: "Times it was taken from a choice screen.",
    align: "right",
    descFirst: true,
    sortField: "picked",
  },
  act1: {
    label: "A1",
    title: "Pick rate on choice screens in act 1.",
    align: "right",
    descFirst: true,
    sortField: "pickAct1",
  },
  act2: {
    label: "A2",
    title: "Pick rate on choice screens in act 2.",
    align: "right",
    descFirst: true,
    sortField: "pickAct2",
  },
  act3: {
    label: "A3+",
    title: "Pick rate on choice screens in act 3 and later.",
    align: "right",
    descFirst: true,
    sortField: "pickAct3",
  },
  wl: {
    label: "W-L",
    title: "Wins and losses among the seats that held it.",
    align: "right",
    descFirst: true,
    sortField: "wins",
  },
};

function cmp(a: unknown, b: unknown, dir: 1 | -1): number {
  const an = a === null || a === undefined;
  const bn = b === null || b === undefined;
  if (an && bn) return 0;
  if (an) return 1;
  if (bn) return -1;
  if (typeof a === "string" && typeof b === "string")
    return a.localeCompare(b) * dir;
  return ((a as number) - (b as number)) * dir;
}

function pct(v: number | null): string {
  return v === null || v === undefined ? "–" : `${v.toFixed(1)}%`;
}
function pts(v: number | null): string {
  if (v === null || v === undefined) return "–";
  return `${v > 0 ? "+" : ""}${v.toFixed(1)}`;
}
function int(v: number | null, fmtN: NumberFormatter): string {
  return v === null || v === undefined ? "–" : fmtN(Math.round(v));
}
function cap(s: string): string {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}

interface RowCtx {
  t: ReturnType<typeof useT>;
  labels: Map<string, string>;
  fmtN: NumberFormatter;
  bp: string;
  grouped: boolean;
  liftScale: number;
  phoneThird: ColKey | undefined;
  toggleOpen: (key: string) => void;
  showPreview: (e: React.MouseEvent<HTMLElement>, r: GridRow) => void;
  hidePreview: () => void;
}

export default function StatsGrid({ data }: { data: GridPayload }) {
  const { kind, totals, bracket, character } = data;
  const cfg = KINDS[kind];
  const t = useT();
  const fmtN = useFormatNumber();
  const bp = useBetaPrefix();
  const lang = useGameLocale();
  const betaRenderVersion = useBetaRenderVersion();
  const router = useRouter();
  const byCharacter = usesCharacterRows(data);
  const packed = byCharacter && data.byCharacter ? data.byCharacter : data.rows;
  const rows = useMemo(() => unpackRows(packed), [packed]);
  const offColorActive = kind === "cards" && (!!character || byCharacter);
  const [search, setSearch] = useState(data.query);
  const [helpOpen, setHelpOpen] = useState(false);
  const [group, setGroup] = useState("");
  const [rarity, setRarity] = useState("");
  const [showTiny, setShowTiny] = useState(!!data.samples);
  const [showWax, setShowWax] = useState(!!data.wax);
  const [showUpgraded, setShowUpgraded] = useState(data.upg ?? true);
  const [offColor, setOffColorState] = useState(!!data.offColor);
  const first: ColKey =
    kind === "cards" && (character || data.by === "character")
      ? "n"
      : (cfg.defaultSort ??
        (cfg.columns.includes("elo") ? "elo" : cfg.columns[1]));
  const [sortKey, setSortKey] = useState<ColKey>(
    data.sort && cfg.columns.includes(data.sort as ColKey)
      ? (data.sort as ColKey)
      : first,
  );
  const [dir, setDir] = useState<1 | -1>(
    data.dir === "asc" ? 1 : data.dir === "desc" ? -1 : -1,
  );
  const [order, setOrder] = useState<ColKey[]>([]);
  const [dragKey, setDragKey] = useState<ColKey | null>(null);
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const draggedRef = useRef(false);
  const hydratedRef = useRef(false);
  const [preview, setPreview] = useState<{
    id: string;
    upgraded: boolean;
    beta: boolean;
    art: string | null;
    top: number;
    left: number;
  } | null>(null);

  const hasWins = rows.some((r) => r.wins !== null);
  const columns: Column[] = useMemo(
    () =>
      orderColumns(
        cfg.columns.filter((key) => (key === "wl" ? hasWins : true)),
        order,
      ).map((key) => ({
        key,
        ...COLUMN_DEFS[key],
        label:
          key === "name"
            ? cfg.nameLabel
            : key === "n"
              ? cfg.nLabel
              : key === "offered"
                ? cfg.offeredLabel
                : COLUMN_DEFS[key].label,
        title:
          key === "name"
            ? cfg.nameTitle
            : key === "n"
              ? cfg.nTitle
              : key === "offered"
                ? cfg.offeredTitle
                : key === "share" && cfg.shareTitle
                  ? cfg.shareTitle
                  : COLUMN_DEFS[key].title,
      })),
    [cfg, hasWins, order],
  );

  const groups = useMemo(() => {
    if (cfg.groupFilter === "color") return CARD_COLORS;
    if (cfg.groupFilter === "entity") return ENTITY_GROUPS;
    if (cfg.groupFilter === "pool") {
      const seen = new Set<string>();
      for (const r of rows) if (r.group) seen.add(r.group);
      return [...seen].sort();
    }
    return [];
  }, [cfg.groupFilter, rows]);
  const rarities = useMemo(() => {
    if (!cfg.rarityFilter) return [];
    const seen = new Set<string>();
    for (const r of rows) if (r.rarity) seen.add(r.rarity);
    return [...seen].sort();
  }, [cfg.rarityFilter, rows]);
  const parsed = useMemo(() => parseGridQuery(search), [search]);
  const queryFlags = useMemo(() => gridQueryFlags(parsed.ast), [parsed]);
  const hasRarity = useMemo(() => rows.some((r) => r.rarity), [rows]);
  const helpFields = useMemo(() => {
    const hasSub = rows.some((r) => r.sub);
    const parts: string[] = [];
    for (const f of GRID_QUERY_FIELDS) {
      const label =
        f.aliases.length > 0 ? `${f.name} (${f.aliases.join(", ")})` : f.name;
      if (f.kind === "number") {
        if (!f.col || cfg.columns.includes(f.col)) parts.push(label);
      } else if (f.kind === "text") {
        if (
          f.key === "name" ||
          (f.key === "sub" && hasSub) ||
          (f.key === "rarity" && hasRarity) ||
          (f.key === "group" && cfg.groupFilter !== null)
        )
          parts.push(label);
      }
    }
    if (rows.some((r) => r.upgraded)) parts.push("is:upgraded");
    if (rows.some((r) => r.wax)) parts.push("is:wax");
    return parts.join(", ");
  }, [cfg, rows, hasRarity]);
  const helpExamples = useMemo(() => {
    const label = cfg.nLabel.toLowerCase();
    const nWord = GRID_QUERY_FIELDS.some(
      (f) => f.key === "n" && (f.name === label || f.aliases.includes(label)),
    )
      ? label
      : "picks";
    const out = ["lift>2", `win>55 ${nWord}>1000`];
    if (hasRarity) {
      out.push(
        "(rarity:rare OR rarity:uncommon) lift>0",
        `-rarity:common ${nWord}>1000`,
      );
    } else {
      out.push(`-lift<0 ${nWord}>100`);
    }
    const sample = rows.find(
      (r) =>
        r.n >= SMALL_SAMPLE &&
        !r.upgraded &&
        !r.wax &&
        r.name.includes(" ") &&
        !r.name.includes('"'),
    )?.name;
    if (sample) out.push(`name:"${sample.toLowerCase()}"`);
    return out;
  }, [cfg, hasRarity, rows]);

  const visible = useMemo(() => {
    let field = COLUMN_DEFS[sortKey].sortField;
    const q = search.trim().toLowerCase();
    const out = rows.filter((r) => {
      if (group && r.group !== group) return false;
      if (rarity && r.rarity !== rarity) return false;
      if (!showTiny && r.n < HIDDEN_SAMPLE) return false;
      if (!showWax && r.wax && !queryFlags.has("wax")) return false;
      if (!showUpgraded && r.upgraded && !queryFlags.has("upgraded")) {
        return false;
      }
      if (offColor && offColorActive) {
        const playing = (r.playedBy || character).toLowerCase();
        if (!CHARACTER_COLORS.has(r.group) || r.group === playing) return false;
      }
      if (parsed.error) {
        if (
          q &&
          !r.name.toLowerCase().includes(q) &&
          !(r.sub || "").toLowerCase().includes(q)
        )
          return false;
      } else if (parsed.ast && !matchGridQuery(parsed.ast, r)) {
        return false;
      }
      return true;
    });
    if (
      field &&
      out.length > 0 &&
      out.every((r) => r[field as keyof GridRow] === null)
    ) {
      field = "n";
    }
    if (field) {
      out.sort((a, b) => {
        const primary = cmp(a[field], b[field], dir);
        if (primary !== 0) return primary;
        return a.name.localeCompare(b.name);
      });
    }
    return out;
  }, [
    rows,
    search,
    parsed,
    queryFlags,
    group,
    rarity,
    showTiny,
    showWax,
    showUpgraded,
    offColor,
    offColorActive,
    character,
    sortKey,
    dir,
  ]);

  const grouped = useMemo(() => {
    if (!cfg.grouped && !byCharacter) return null;
    const field = COLUMN_DEFS[sortKey].sortField;
    const byGroup = new Map<string, GridRow[]>();
    for (const r of visible) {
      const key = cfg.grouped ? r.group : (r.parent ?? r.key);
      const list = byGroup.get(key);
      if (list) list.push(r);
      else byGroup.set(key, [r]);
    }
    const best = (list: GridRow[]) => {
      if (!field) return list[0].n;
      const v = list[0][field];
      return typeof v === "number" ? v : null;
    };
    return [...byGroup.entries()]
      .map(([key, list]) => ({
        key,
        name: list[0].name,
        href: list[0].href,
        total: list.reduce((acc, r) => acc + r.n, 0),
        best: best(list),
        rows: list,
      }))
      .sort((a, b) => {
        const primary = cmp(a.best, b.best, dir);
        if (primary !== 0) return primary;
        return a.name.localeCompare(b.name);
      });
  }, [cfg.grouped, byCharacter, visible, sortKey, dir]);

  const liftScale = useMemo(() => {
    const vals = rows
      .filter((r) => r.lift !== null && r.n >= SMALL_SAMPLE)
      .map((r) => Math.abs(r.lift as number))
      .sort((a, b) => a - b);
    if (vals.length === 0) return 1;
    return Math.max(1, vals[Math.floor((vals.length - 1) * 0.95)]);
  }, [rows]);
  const phoneThird: ColKey | undefined =
    sortKey !== "name" && sortKey !== "lift" && sortKey !== "winRate"
      ? sortKey
      : PHONE_THIRD.find((k) => cfg.columns.includes(k));
  const toggleOpen = useCallback(
    (key: string) =>
      setOpen((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      }),
    [],
  );
  const hiddenCount = rows.filter((r) => r.n < HIDDEN_SAMPLE).length;
  const waxCount = rows.filter((r) => r.wax).length;
  const upgradedCount = rows.filter((r) => r.upgraded).length;
  const canSplitByCharacter =
    kind === "cards" && cfg.showCharacter && !character;
  const gridQuery = (
    on: boolean,
    q: string,
    b: string = bracket,
    ch: string = character,
    off: boolean = offColor,
    view: GridViewState = sortKey === first ? { dir } : { sort: sortKey, dir },
  ) => {
    const params = new URLSearchParams();
    params.set("bracket", b);
    if (ch) params.set("character", ch);
    if (on) params.set("by", "character");
    if (q.trim()) params.set("q", q.trim());
    if (off && kind === "cards") params.set("offcolor", "1");
    writeGridView(params, view);
    return params.toString();
  };
  const gridUrl = (...args: Parameters<typeof gridQuery>) =>
    `${bp}${cfg.path}?${gridQuery(...args)}`;
  const setOffColor = (on: boolean) => {
    setOffColorState(on);
    replaceQuery(gridQuery(byCharacter, search, bracket, character, on));
  };
  useEffect(() => {
    const timer = setTimeout(() => {
      const sp = new URLSearchParams(window.location.search);
      const view = parseGridView(Object.fromEntries(sp), cfg.columns);
      const fromUrl = data.fromUrl || sp.size > 0;
      if (sp.size > 0) {
        setSearch((sp.get("q") ?? "").slice(0, 80));
        setOffColorState(sp.get("offcolor") === "1");
        setSortKey(view.sort ?? first);
        setDir(view.dir ?? -1);
        setShowTiny(!!view.samples);
        setShowWax(!!view.wax);
        setShowUpgraded(view.upg ?? true);
      }
      const saved = loadPrefs(kind);
      if (saved) {
        if (
          view.sort === undefined &&
          saved.sortKey &&
          saved.sortKey in COLUMN_DEFS
        )
          setSortKey(saved.sortKey);
        if (view.dir === undefined && (saved.dir === 1 || saved.dir === -1))
          setDir(saved.dir);
        if (view.samples === undefined && typeof saved.showTiny === "boolean")
          setShowTiny(saved.showTiny);
        if (view.wax === undefined && typeof saved.showWax === "boolean")
          setShowWax(saved.showWax);
        if (view.upg === undefined && saved.hideUpgraded === true)
          setShowUpgraded(false);
        if (!fromUrl) {
          if (typeof saved.query === "string") setSearch(saved.query);
          const b = saved.bracket || bracket;
          const ch = saved.character || "";
          const on = saved.by === "character";
          const off = !!saved.offColor;
          if (off) setOffColorState(true);
          if (
            b !== bracket ||
            ch !== character ||
            on !== byCharacter ||
            off !== offColor
          )
            router.replace(gridUrl(on, saved.query || "", b, ch, off), {
              scroll: false,
            });
        }
      }
      hydratedRef.current = true;
    }, 0);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind]);
  useEffect(() => {
    if (!hydratedRef.current) return;
    const prefs: GridPrefs = {
      bracket,
      character,
      by: byCharacter ? "character" : "",
      query: search,
      showTiny,
      showWax,
      hideUpgraded: !showUpgraded,
      offColor,
      sortKey,
      dir,
      columns: order,
    };
    savePrefs(kind, prefs);
  }, [
    kind,
    bracket,
    character,
    byCharacter,
    search,
    showTiny,
    showWax,
    showUpgraded,
    offColor,
    sortKey,
    dir,
    order,
  ]);
  const resetFilters = () => {
    clearPrefs(kind);
    setSearch("");
    setGroup("");
    setRarity("");
    setShowTiny(false);
    setShowWax(false);
    setShowUpgraded(false);
    setOffColorState(false);
    setSortKey(first);
    setDir(-1);
    setOrder([]);
    hydratedRef.current = false;
    router.replace(`${bp}${cfg.path}`, { scroll: false });
  };
  const setTiny = (on: boolean) => {
    setShowTiny(on);
    replaceQuery(
      gridQuery(byCharacter, search, bracket, character, offColor, {
        sort: sortKey,
        dir,
        samples: on,
        wax: showWax,
        upg: showUpgraded,
      }),
    );
  };
  const setWax = (on: boolean) => {
    setShowWax(on);
    replaceQuery(
      gridQuery(byCharacter, search, bracket, character, offColor, {
        sort: sortKey,
        dir,
        samples: showTiny,
        wax: on,
        upg: showUpgraded,
      }),
    );
  };
  const setUpgraded = (on: boolean) => {
    setShowUpgraded(on);
    replaceQuery(
      gridQuery(byCharacter, search, bracket, character, offColor, {
        sort: sortKey,
        dir,
        samples: showTiny,
        wax: showWax,
        upg: on,
      }),
    );
  };
  const resetColumns = () => setOrder([]);
  const onDragStart = (key: ColKey) => {
    if (key === "name") return;
    draggedRef.current = true;
    setDragKey(key);
  };
  const onDropOn = (key: ColKey) => {
    if (dragKey && dragKey !== key) {
      const base = columns.map((c) => c.key);
      setOrder(moveColumn(base, dragKey, key));
    }
    setDragKey(null);
  };
  const setByCharacter = (on: boolean) => router.push(gridUrl(on, search));
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const onSearch = (q: string) => {
    setSearch(q);
    if (searchTimer.current) clearTimeout(searchTimer.current);
    searchTimer.current = setTimeout(() => {
      replaceQuery(gridQuery(byCharacter, q));
    }, 400);
  };
  useEffect(
    () => () => {
      if (searchTimer.current) clearTimeout(searchTimer.current);
    },
    [],
  );

  const onSort = (col: Column) => {
    if (draggedRef.current) {
      draggedRef.current = false;
      return;
    }
    if (!col.sortField) return;
    let nextSort = sortKey;
    let nextDir: 1 | -1;
    if (col.key === sortKey) {
      nextDir = dir === 1 ? -1 : 1;
      setDir(nextDir);
    } else {
      nextSort = col.key;
      nextDir = col.descFirst ? -1 : 1;
      setSortKey(col.key);
      setDir(nextDir);
    }
    replaceQuery(
      gridQuery(byCharacter, search, bracket, character, offColor, {
        sort: nextSort,
        dir: nextDir,
        samples: showTiny,
        wax: showWax,
        upg: showUpgraded,
      }),
    );
  };

  const canPreview = cfg.preview;
  const showPreview = useCallback(
    (e: React.MouseEvent<HTMLElement>, r: GridRow) => {
      if (!canPreview) return;
      const box = e.currentTarget.getBoundingClientRect();
      const W = 180;
      const H = 250;
      const left =
        box.right + 12 + W <= window.innerWidth
          ? box.right + 12
          : box.left - W - 12;
      const top = Math.min(
        Math.max(8, box.top + box.height / 2 - H / 2),
        window.innerHeight - H - 8,
      );
      setPreview({
        id: r.id,
        upgraded: r.upgraded,
        beta: r.beta,
        art: r.imageUrl,
        top,
        left,
      });
    },
    [canPreview],
  );
  const hidePreview = useCallback(() => setPreview(null), []);

  const cohort = cohortLabel(bracket, t, character);
  const scoreBaseline = totals.baselineWinRate;
  const dataThrough = dataThroughLabel(totals.dataThrough, t, lang);
  const scoped = !!character && totals.characterRuns !== null;
  const seatBaseline = scoped
    ? totals.characterWins !== null && totals.characterRuns
      ? (totals.characterWins / totals.characterRuns) * 100
      : null
    : totals.totalWins !== null && totals.totalSeats
      ? (totals.totalWins / totals.totalSeats) * 100
      : null;

  const grouping = cfg.grouped;
  const labels = useMemo(() => {
    const out = new Map<string, string>([["Details", t("Details")]]);
    for (const col of columns) out.set(col.label, t(col.label));
    for (const r of rows) {
      if (!r.playedBy) continue;
      const name = cap(r.playedBy.toLowerCase());
      if (!out.has(name)) out.set(name, t(name));
    }
    return out;
  }, [t, columns, rows]);
  const rowCtx: RowCtx = useMemo(
    () => ({
      t,
      labels,
      fmtN,
      bp,
      grouped: grouping,
      liftScale,
      phoneThird,
      toggleOpen,
      showPreview,
      hidePreview,
    }),
    [
      t,
      labels,
      fmtN,
      bp,
      grouping,
      liftScale,
      phoneThird,
      toggleOpen,
      showPreview,
      hidePreview,
    ],
  );
  const [mounted, restRef] = useMountedRows(visible.length);
  const shownGroups = grouped ? takeGroups(grouped, mounted) : null;
  const shownRows = grouped
    ? null
    : mounted >= visible.length
      ? visible
      : visible.slice(0, mounted);
  const rest =
    visible.length -
    (shownGroups ? countGroupRows(shownGroups) : (shownRows?.length ?? 0));
  const smallTitle = t("Small sample: fewer than {min} seats", {
    min: SMALL_SAMPLE,
  });

  const chip = (active: boolean) =>
    `sg-tap rounded-full border px-3 py-1 text-xs transition-colors ${
      active
        ? "border-[var(--accent-gold)] bg-[var(--accent-gold)]/15 text-[var(--accent-gold)]"
        : "border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--text-secondary)] hover:border-[var(--text-muted)]"
    }`;
  const sortCol = columns.find((c) => c.key === sortKey);

  return (
    <div className="mx-auto max-w-[1400px] px-3 sm:px-5 py-6">
      <StatsRebuildingNotice />
      <StatsLinks current={cfg.path} />
      <header className="mb-5">
        <h1 className="text-2xl sm:text-3xl font-bold text-[var(--text-primary)]">
          {t(cfg.title)}
        </h1>
        <p className="mt-2 max-w-3xl text-sm text-[var(--text-secondary)]">
          {t(cfg.intro)}{" "}
          <Link
            href={`${bp}/stats/scoring`}
            className="sg-tap-inline text-[var(--accent-gold)] hover:underline"
          >
            {t("How the numbers are computed")}
          </Link>
        </p>
        <p className="mt-2 text-xs text-[var(--text-muted)]">
          {t("Cohort")}: {cap(cohort)} ·{" "}
          {scoped
            ? t("{n} runs", {
                n: fmtN(totals.characterRuns ?? 0),
              })
            : t("{n} runs", { n: fmtN(totals.totalRuns) })}
          {!scoped &&
          totals.totalSeats !== null &&
          totals.totalSeats !== totals.totalRuns
            ? ` · ${t("{n} seats", { n: fmtN(totals.totalSeats) })}`
            : ""}
          {" · "}
          {t("{count} rows shown", { count: visible.length })}
          {dataThrough && ` · ${dataThrough}`}
          {" · "}
          <button
            type="button"
            onClick={resetFilters}
            className="sg-tap-inline text-[var(--accent-gold)] hover:underline"
          >
            {t("Reset filters")}
          </button>
          {order.length > 0 && (
            <>
              {" · "}
              <button
                type="button"
                onClick={resetColumns}
                className="sg-tap-inline text-[var(--accent-gold)] hover:underline"
              >
                {t("Reset columns")}
              </button>
            </>
          )}
        </p>
        {(scoreBaseline !== null || seatBaseline !== null) && (
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            {scoreBaseline !== null &&
              t("Score baseline: {rate}% ({what}).", {
                rate: scoreBaseline.toFixed(1),
                what: t(cfg.baselineWhat),
              })}
            {scoreBaseline !== null && seatBaseline !== null ? " " : ""}
            {seatBaseline !== null &&
              t("{rate}% of all seats in {cohort} won.", {
                rate: seatBaseline.toFixed(1),
                cohort,
              })}{" "}
            {t(
              "Lift is each row's win rate minus what the same players were expected to win from the floor where they got it, in percentage points.",
            )}
          </p>
        )}
        {!data.available && (
          <p className="mt-2 text-xs text-warning">
            {t(
              "This table has no data yet. Check back after the next stats build.",
            )}
          </p>
        )}
      </header>

      <BracketPicker
        basePath={cfg.path}
        bracket={bracket}
        character={character}
        showCharacter={cfg.showCharacter}
      />

      <div className="mb-4 flex flex-wrap items-center gap-3">
        <div className="flex w-full items-center gap-2 sm:w-auto">
          <input
            type="text"
            value={search}
            onChange={(e) => onSearch(e.target.value)}
            placeholder={t("Search or filter, e.g. lift>2 win>55")}
            aria-label={t("Search")}
            className="sg-tap w-full min-w-0 rounded-lg border sm:w-72 border-[var(--border-subtle)] bg-[var(--bg-card)] px-3 py-1.5 text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:border-[var(--accent-gold)] focus:outline-none"
          />
          <button
            type="button"
            onClick={() => setHelpOpen((v) => !v)}
            aria-label={t("Filter help")}
            className="sg-tap shrink-0 justify-center rounded-lg border border-[var(--border-subtle)] px-2 py-1 text-xs text-[var(--text-muted)] hover:border-[var(--accent-gold)] hover:text-[var(--text-primary)] max-sm:w-11"
          >
            ?
          </button>
        </div>
        {groups.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="mr-1 text-xs text-[var(--text-muted)]">
              {t(
                cfg.groupFilter === "color"
                  ? "Card pool"
                  : cfg.groupFilter === "entity"
                    ? "Type"
                    : "Pool",
              )}
            </span>
            <button
              type="button"
              onClick={() => setGroup("")}
              className={chip(group === "")}
            >
              {t("All")}
            </button>
            {groups.map((g) => (
              <button
                key={g}
                type="button"
                onClick={() => setGroup(g)}
                className={chip(group === g)}
              >
                {t(cap(g))}
              </button>
            ))}
          </div>
        )}
        {rarities.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            <button
              type="button"
              onClick={() => setRarity("")}
              className={chip(rarity === "")}
            >
              {t("Any rarity")}
            </button>
            {rarities.map((g) => (
              <button
                key={g}
                type="button"
                onClick={() => setRarity(g)}
                className={chip(rarity === g)}
              >
                {t(cap(g))}
              </button>
            ))}
          </div>
        )}
        {hiddenCount > 0 && (
          <label className="sg-tap flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
            <input
              type="checkbox"
              checked={showTiny}
              onChange={(e) => setTiny(e.target.checked)}
            />
            {t("Show {count} rows under {min} samples", {
              count: hiddenCount,
              min: HIDDEN_SAMPLE,
            })}
          </label>
        )}
        {waxCount > 0 && (
          <label className="sg-tap flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
            <input
              type="checkbox"
              checked={showWax}
              onChange={(e) => setWax(e.target.checked)}
            />
            {t("Show wax relics")}
          </label>
        )}
        {upgradedCount > 0 && (
          <label className="sg-tap flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
            <input
              type="checkbox"
              checked={showUpgraded}
              onChange={(e) => setUpgraded(e.target.checked)}
            />
            {t("Show upgraded cards")}
          </label>
        )}
        {canSplitByCharacter && (
          <label className="sg-tap flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
            <input
              type="checkbox"
              checked={byCharacter}
              onChange={(e) => setByCharacter(e.target.checked)}
            />
            {t("Per character")}
          </label>
        )}
        {kind === "cards" && (
          <label
            className={`sg-tap flex flex-wrap items-center gap-1.5 text-xs ${
              offColorActive
                ? "text-[var(--text-muted)]"
                : "text-[var(--text-muted)]/50"
            }`}
            title={
              offColorActive
                ? t(
                    "Only cards that belong to a different character than the one playing them.",
                  )
                : t("Needs a Played by character or the Per character view.")
            }
          >
            <input
              type="checkbox"
              checked={offColor && offColorActive}
              disabled={!offColorActive}
              onChange={(e) => setOffColor(e.target.checked)}
            />
            {t("Other characters' cards")}
            {!offColorActive && (
              <span>
                ({t("Needs a Played by character or the Per character view.")})
              </span>
            )}
          </label>
        )}
      </div>
      {parsed.error ? (
        <p className="-mt-2 mb-3 text-xs text-[var(--text-muted)]">
          {t("The query could not be read, so plain text search is used.")}
        </p>
      ) : parsed.unknown.length > 0 ? (
        <p className="-mt-2 mb-3 text-xs text-[var(--text-muted)]">
          {t("Unknown field: {field}", {
            field: parsed.unknown.join(", "),
          })}
        </p>
      ) : null}
      {helpOpen && (
        <div className="mb-4 max-w-xl rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)] p-3 text-xs text-[var(--text-primary)]">
          <p className="mb-1 font-medium">{t("Filter help")}</p>
          <p className="text-[var(--text-muted)]">
            {t(
              "Spaces combine terms with AND, OR offers choices, and a leading - excludes.",
            )}
          </p>
          <p className="text-[var(--text-muted)]">
            {t(
              "Numbers: > >= < <= = != and : compare, a percent sign after the number is ignored.",
            )}
          </p>
          <p className="text-[var(--text-muted)]">
            {t(
              "Text: field:value matches part of the text (rarity and group match whole values), field=value matches exactly.",
            )}
          </p>
          <p className="mt-1 break-words text-[var(--text-muted)]">
            {helpFields}
          </p>
          <p className="mt-1 text-[var(--text-muted)]">{t("Examples")}</p>
          <ul className="break-words font-mono">
            {helpExamples.map((ex) => (
              <li key={ex}>{ex}</li>
            ))}
          </ul>
        </div>
      )}

      <div className="mb-3 flex items-center gap-2 sm:hidden">
        <label
          htmlFor="sg-sort"
          className="shrink-0 text-xs text-[var(--text-muted)]"
        >
          {t("Sort by")}
        </label>
        <select
          id="sg-sort"
          value={sortKey}
          onChange={(e) => {
            const col = columns.find((c) => c.key === e.target.value);
            if (col) onSort(col);
          }}
          className="h-11 min-w-0 flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3 text-sm text-[var(--text-primary)] focus:border-[var(--accent-gold)] focus:outline-none"
        >
          {columns
            .filter((c) => c.sortField)
            .map((c) => (
              <option key={c.key} value={c.key}>
                {t(c.label)}
              </option>
            ))}
        </select>
        <button
          type="button"
          onClick={() => {
            if (sortCol) onSort(sortCol);
          }}
          aria-label={t("Sort")}
          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-card)] text-base text-[var(--accent-gold)]"
        >
          {dir === -1 ? "▾" : "▴"}
        </button>
      </div>

      <div className="overflow-x-auto rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)]/40">
        <table className="sg-table w-full border-collapse text-sm sm:min-w-[720px]">
          <thead className="sticky top-0 z-10 bg-[var(--bg-card)] text-[var(--text-secondary)]">
            <tr className="border-b border-[var(--border-subtle)]">
              <th className="px-2 py-2 text-right font-medium tabular-nums w-10">
                #
              </th>
              {columns.map((col) => (
                <th
                  key={col.key}
                  title={t(col.title)}
                  aria-sort={
                    col.key === sortKey
                      ? dir === -1
                        ? "descending"
                        : "ascending"
                      : undefined
                  }
                  onClick={() => onSort(col)}
                  draggable={col.key !== "name"}
                  onDragStart={(e) => {
                    e.dataTransfer.effectAllowed = "move";
                    onDragStart(col.key);
                  }}
                  onDragOver={(e) => {
                    if (dragKey) e.preventDefault();
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    onDropOn(col.key);
                  }}
                  onDragEnd={() => {
                    setDragKey(null);
                    setTimeout(() => {
                      draggedRef.current = false;
                    }, 0);
                  }}
                  className={`px-3 py-2 font-medium select-none cursor-help ${
                    col.sortField ? "hover:text-[var(--accent-gold)]" : ""
                  } ${dragKey === col.key ? "opacity-50" : ""} ${
                    col.align === "right"
                      ? "text-right"
                      : col.align === "center"
                        ? "text-center"
                        : "text-left"
                  } ${col.key === sortKey ? "text-[var(--accent-gold)]" : ""}`}
                >
                  {col.sortField ? (
                    <button
                      type="button"
                      className="pointer-events-none rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent-gold)]"
                    >
                      {t(col.label)}
                    </button>
                  ) : (
                    t(col.label)
                  )}
                  {col.key === sortKey ? (dir === -1 ? " ▾" : " ▴") : ""}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shownGroups
              ? shownGroups.map((g) => (
                  <GroupBlock
                    key={g.key}
                    name={g.name}
                    href={g.href ? `${bp}${g.href}` : null}
                    open={open}
                    totalLabel={
                      cfg.grouped
                        ? t("{n} chosen", { n: fmtN(g.total) })
                        : t("{n} picks", { n: fmtN(g.total) })
                    }
                    rows={g.rows}
                    columns={columns}
                    ctx={rowCtx}
                    smallTitle={smallTitle}
                  />
                ))
              : shownRows?.map((r, i) => (
                  <Row
                    key={r.key}
                    index={i}
                    row={r}
                    open={open.has(r.key)}
                    columns={columns}
                    ctx={rowCtx}
                    smallTitle={smallTitle}
                  />
                ))}
            {rest > 0 && (
              <tr ref={restRef} aria-hidden className="sg-rest">
                <td
                  colSpan={columns.length + 1}
                  style={{ "--sg-rest": rest } as React.CSSProperties}
                />
              </tr>
            )}
          </tbody>
        </table>
        {visible.length === 0 && (
          <p className="px-4 py-8 text-center text-sm text-[var(--text-muted)]">
            {t(cfg.emptyText)}
          </p>
        )}
      </div>

      <p className="mt-3 text-xs text-[var(--text-muted)]">
        {t("Rows under {hidden} samples are hidden until you switch them on.", {
          hidden: HIDDEN_SAMPLE,
        })}
      </p>

      {preview && (
        <img
          src={fullCardUrl(
            preview.id.toLowerCase(),
            preview.upgraded,
            preview.beta ? "beta" : "stable",
            lang,
            betaRenderVersion,
          )}
          alt=""
          width={180}
          className="pointer-events-none fixed z-50 h-auto w-[180px] drop-shadow-[0_8px_24px_rgba(0,0,0,0.7)]"
          style={{ top: preview.top, left: preview.left }}
          crossOrigin="anonymous"
          loading="lazy"
          onError={(e) => {
            if (preview.art) {
              (e.currentTarget as HTMLImageElement).src = imageUrl(preview.art);
            }
          }}
        />
      )}
    </div>
  );
}

function statProps(col: Column, ctx: RowCtx) {
  return {
    "data-col": col.key,
    "data-label": ctx.labels.get(col.label),
    "data-primary":
      col.key === "lift" || col.key === "winRate" || col.key === ctx.phoneThird
        ? ""
        : undefined,
  };
}

function expander(r: GridRow, open: boolean, ctx: RowCtx) {
  return (
    <button
      type="button"
      onClick={() => ctx.toggleOpen(r.key)}
      aria-label={ctx.labels.get("Details")}
      aria-expanded={open}
      className="ml-auto flex h-11 w-11 shrink-0 items-center justify-center rounded-lg text-base text-[var(--text-secondary)] sm:hidden"
    >
      {open ? "▴" : "▾"}
    </button>
  );
}

function renderCell(
  col: Column,
  r: GridRow,
  index: number,
  open: boolean,
  ctx: RowCtx,
) {
  const { t, fmtN, bp } = ctx;
  switch (col.key) {
    case "name":
      if (r.playedBy)
        return (
          <td
            key={col.key}
            data-col="name"
            className={`px-3 py-1 ${r.parent ? "sm:pl-6" : ""}`}
            onMouseEnter={(e) => ctx.showPreview(e, r)}
            onMouseLeave={ctx.hidePreview}
          >
            <div
              className="sg-name flex min-h-11 items-center gap-2 sm:min-h-0"
              data-rank={index + 1}
            >
              <div className="flex min-w-0 flex-wrap items-center gap-x-2">
                <span className="inline-flex items-center gap-1.5">
                  {r.href ? (
                    <Link
                      prefetch={false}
                      href={`${bp}${r.href}`}
                      className={`font-medium hover:underline ${colorTextClass(r.playedBy)}`}
                    >
                      {r.name}
                    </Link>
                  ) : (
                    <span
                      className={`font-medium ${colorTextClass(r.playedBy)}`}
                    >
                      {r.name}
                    </span>
                  )}
                  {r.beta && <BetaBadge />}
                </span>
                <span className="inline-flex items-center gap-1 text-xs text-[var(--text-muted)]">
                  <img
                    src={imageUrl(
                      `/static/images/characters/character_icon_${r.playedBy.toLowerCase()}.webp`,
                    )}
                    alt=""
                    width={16}
                    height={16}
                    loading="lazy"
                    className="h-4 w-4 rounded-sm"
                  />
                  {ctx.labels.get(cap(r.playedBy.toLowerCase()))}
                </span>
              </div>
              {expander(r, open, ctx)}
            </div>
          </td>
        );
      if (ctx.grouped)
        return (
          <td
            key={col.key}
            data-col="name"
            className="px-3 py-1 text-[var(--text-primary)] sm:pl-6"
            title={r.hint ?? undefined}
          >
            <div
              className="sg-name flex min-h-11 items-center gap-2 sm:min-h-0"
              data-rank={index + 1}
            >
              <span className="min-w-0">
                {r.sub || r.name}
                {r.subNote && (
                  <span className="ml-1 text-xs text-[var(--text-muted)]">
                    · {r.subNote}
                  </span>
                )}
              </span>
              {expander(r, open, ctx)}
            </div>
          </td>
        );
      return (
        <td
          key={col.key}
          data-col="name"
          className="px-3 py-1"
          onMouseEnter={(e) => ctx.showPreview(e, r)}
          onMouseLeave={ctx.hidePreview}
        >
          <div
            className="sg-name flex min-h-11 items-center gap-2 sm:min-h-0"
            data-rank={index + 1}
          >
            <div className="flex min-w-0 flex-wrap items-center gap-x-2">
              {r.href ? (
                <Link
                  prefetch={false}
                  href={`${bp}${r.href}`}
                  className={`font-medium hover:underline ${
                    r.color ? colorTextClass(r.color) : ""
                  }`}
                >
                  {r.name}
                </Link>
              ) : (
                <span className="font-medium">{r.name}</span>
              )}
              {r.beta && <BetaBadge />}
              {r.sub && (
                <span className="text-xs text-[var(--text-muted)]">
                  {r.sub}
                </span>
              )}
            </div>
            {expander(r, open, ctx)}
          </div>
        </td>
      );
    case "score":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums"
        >
          <span className="font-medium">{r.score ?? "–"}</span>
        </td>
      );
    case "elo":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums font-semibold text-[var(--accent-gold)]"
        >
          {r.elo === null ? "–" : Math.round(r.elo)}
        </td>
      );
    case "winRate":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums"
          title={
            r.winRateCi
              ? t("95% interval: {lo} to {hi}", {
                  lo: r.winRateCi[0].toFixed(1),
                  hi: r.winRateCi[1].toFixed(1),
                })
              : undefined
          }
        >
          {pct(r.winRate)}
        </td>
      );
    case "lift":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className={`sg-stat px-3 py-1.5 text-right tabular-nums ${
            r.lift === null
              ? "text-[var(--text-muted)]"
              : r.lift > 0
                ? "text-success"
                : r.lift < 0
                  ? "text-danger"
                  : ""
          }`}
          title={
            r.liftN
              ? t("{n} seats with a known player baseline", { n: r.liftN })
              : undefined
          }
        >
          <span className="sg-bar-wrap inline-flex items-center justify-end gap-2">
            <LiftBar value={r.lift} scale={ctx.liftScale} />
            <span className="sg-bar-num w-11 font-semibold">{pts(r.lift)}</span>
          </span>
        </td>
      );
    case "share":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1 text-right tabular-nums"
        >
          <span className="sg-bar-wrap inline-flex items-center justify-end gap-2">
            <span className="sg-bar-track h-1.5 w-16 overflow-hidden rounded-full bg-[var(--border-subtle)]">
              <span
                className="block h-full rounded-full bg-[var(--accent-gold)]/70"
                style={{
                  width: `${Math.max(0, Math.min(100, r.share ?? 0))}%`,
                }}
              />
            </span>
            <span className="sg-bar-num w-12">{pct(r.share)}</span>
          </span>
        </td>
      );
    case "pickRate":
    case "holdRate":
    case "useRate":
    case "buyRate":
    case "lowHpShare":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums"
        >
          {pct(r[col.key])}
        </td>
      );
    case "n":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums text-[var(--text-secondary)]"
        >
          {int(r.n, fmtN)}
        </td>
      );
    case "offered":
    case "picked":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums text-[var(--text-muted)]"
        >
          {int(r[col.key], fmtN)}
        </td>
      );
    case "act1":
    case "act2":
    case "act3":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-3 py-1.5 text-right tabular-nums"
        >
          {pct(
            col.key === "act1"
              ? r.pickAct1
              : col.key === "act2"
                ? r.pickAct2
                : r.pickAct3,
          )}
        </td>
      );
    case "wl":
      return (
        <td
          key={col.key}
          {...statProps(col, ctx)}
          className="sg-stat px-2 py-1.5 text-right tabular-nums text-xs text-[var(--text-muted)]"
        >
          {r.wins === null || r.losses === null ? "–" : `${r.wins}-${r.losses}`}
        </td>
      );
  }
}

const Row = memo(function Row({
  index,
  row,
  open,
  columns,
  ctx,
  smallTitle,
}: {
  index: number;
  row: GridRow;
  open: boolean;
  columns: Column[];
  ctx: RowCtx;
  smallTitle: string;
}) {
  const small = row.n < SMALL_SAMPLE;
  return (
    <tr
      className="sg-row border-b border-[var(--border-subtle)]/40 hover:bg-[var(--bg-card-hover)]/40"
      data-open={open ? "" : undefined}
      title={small ? smallTitle : undefined}
    >
      <td className="sg-rank px-2 py-1.5 text-right tabular-nums text-[var(--text-muted)]">
        {index + 1}
      </td>
      {columns.map((col) => renderCell(col, row, index, open, ctx))}
    </tr>
  );
});

const GroupBlock = memo(function GroupBlock({
  name,
  href,
  open,
  totalLabel,
  rows,
  columns,
  ctx,
  smallTitle,
}: {
  name: string;
  href: string | null;
  open: Set<string>;
  totalLabel: string;
  rows: GridRow[];
  columns: Column[];
  ctx: RowCtx;
  smallTitle: string;
}) {
  return (
    <>
      <tr className="sg-group border-b border-[var(--border-subtle)] bg-[var(--bg-card)]/70">
        <td />
        <td
          colSpan={columns.length}
          className="px-3 py-1.5 text-sm font-semibold text-[var(--text-secondary)]"
        >
          <span className="inline-flex flex-wrap items-center gap-x-2">
            {href ? (
              <Link
                prefetch={false}
                href={href}
                className="sg-tap hover:text-[var(--accent-gold)] hover:underline"
              >
                {name}
              </Link>
            ) : (
              name
            )}
            <span className="text-xs font-normal text-[var(--text-muted)]">
              {totalLabel}
            </span>
          </span>
        </td>
      </tr>
      {rows.map((r, i) => (
        <Row
          key={r.key}
          index={i}
          row={r}
          open={open.has(r.key)}
          columns={columns}
          ctx={ctx}
          smallTitle={smallTitle}
        />
      ))}
    </>
  );
});
