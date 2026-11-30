import { describe, expect, it } from "vitest";
import {
  EMPTY_ROW,
  packGrid,
  packRows,
  unpackRows,
  usesCharacterRows,
} from "@/app/[locale]/stats/_grid/pack";
import {
  FIRST_ROWS,
  ROWS_PER_STEP,
  ROWS_PER_STEP_PHONE,
  countGroupRows,
  nextRowCount,
  takeGroups,
} from "@/app/[locale]/stats/_grid/progressive";
import type { GridData, GridRow } from "@/app/[locale]/stats/_grid/types";

function row(overrides: Partial<GridRow> = {}): GridRow {
  return { ...EMPTY_ROW, key: "BASH", id: "BASH", name: "Bash", ...overrides };
}

const CARD = row({
  href: "/cards/bash",
  sub: "Attack · Basic",
  group: "ironclad",
  rarity: "basic",
  color: "ironclad",
  imageUrl: "/static/images/cards/bash.webp",
  n: 23427,
  score: 86,
  elo: 1182.6,
  winRate: 37,
  winRateCi: [36.4, 37.6],
  pickRate: 4,
  holdRate: 1.4,
  lift: -3.9,
  liftN: 23427,
  offered: 101915,
  picked: 4093,
  wins: 8670,
  losses: 14757,
  pickAct1: 4.6,
  pickAct2: 4.3,
  pickAct3: 1.7,
});
const UPGRADED = row({
  key: "BASH+",
  name: "Bash+",
  href: "/cards/bash",
  upgraded: true,
  n: 0,
  lift: 0,
  offered: 0,
  wins: 0,
  losses: 0,
});
const WAX = row({
  key: "ANCHOR:WAX",
  id: "ANCHOR",
  name: "Wax Anchor",
  wax: true,
  n: 3,
});

function grid(rows: GridRow[], byCharacter: GridRow[] | null): GridData {
  return {
    kind: "cards",
    rows,
    totals: {
      totalRuns: 10,
      totalSeats: 12,
      totalWins: 4,
      characterRuns: null,
      characterWins: null,
      baselineWinRate: 40,
      dataThrough: null,
    },
    bracket: "all",
    character: "",
    by: byCharacter ? "character" : "",
    byCharacter,
    query: "",
    available: true,
  };
}

describe("stats grid row packing", () => {
  it("round-trips every field unchanged", () => {
    const rows = [CARD, UPGRADED, WAX, row()];
    expect(unpackRows(packRows(rows))).toEqual(rows);
  });

  it("keeps zero, false and empty values apart from the defaults", () => {
    const rows = [
      row({ n: 0, lift: 0, score: 0, offered: 0, upgraded: false }),
    ];
    const back = unpackRows(packRows(rows))[0];
    expect(back.lift).toBe(0);
    expect(back.score).toBe(0);
    expect(back.offered).toBe(0);
    expect(back.pickRate).toBeNull();
  });

  it("leaves out fields no row sets", () => {
    const packed = packRows([CARD, UPGRADED]);
    expect(packed.cols).toContain("winRateCi");
    expect(packed.cols).not.toContain("hint");
    expect(packed.cols).not.toContain("share");
    expect(packed.cols).not.toContain("wax");
    expect(packed.rows).toHaveLength(2);
    expect(packed.rows[0]).toHaveLength(packed.cols.length);
  });

  it("handles an empty table", () => {
    expect(packRows([])).toEqual({ cols: [], rows: [] });
    expect(unpackRows({ cols: [], rows: [] })).toEqual([]);
  });

  it("is smaller than the plain rows", () => {
    const rows = Array.from({ length: 50 }, (_, i) => ({
      ...CARD,
      key: `C${i}`,
    }));
    const plain = JSON.stringify(rows).length;
    const packed = JSON.stringify(packRows(rows)).length;
    expect(packed).toBeLessThan(plain * 0.5);
  });

  it("packs the whole grid and keeps the other fields", () => {
    const data = grid([CARD, UPGRADED], null);
    const payload = packGrid(data);
    expect(unpackRows(payload.rows)).toEqual(data.rows);
    expect(payload.byCharacter).toBeNull();
    expect(payload.totals).toEqual(data.totals);
    expect(payload.bracket).toBe("all");
  });

  it("sends only the per character rows when that view is on", () => {
    const split = [
      row({ key: "BASH:IRONCLAD", playedBy: "IRONCLAD", parent: "BASH" }),
    ];
    const payload = packGrid(grid([CARD, UPGRADED], split));
    expect(payload.rows.rows).toEqual([]);
    expect(unpackRows(payload.byCharacter!)).toEqual(split);
  });
});

describe("stats grid per character view", () => {
  const split = [row({ key: "BASH:IRONCLAD", playedBy: "IRONCLAD" })];

  it("is on only for the cards grid split with no character picked", () => {
    expect(usesCharacterRows(grid([CARD], split))).toBe(true);
    expect(usesCharacterRows(grid([CARD], null))).toBe(false);
    expect(
      usesCharacterRows({ ...grid([CARD], split), character: "IRONCLAD" }),
    ).toBe(false);
    expect(usesCharacterRows({ ...grid([CARD], split), by: "" })).toBe(false);
    expect(usesCharacterRows({ ...grid([CARD], split), kind: "relics" })).toBe(
      false,
    );
  });

  it("keeps the plain rows whenever the grid will read them", () => {
    const data = { ...grid([CARD, UPGRADED], split), character: "IRONCLAD" };
    const payload = packGrid(data);
    expect(unpackRows(payload.rows)).toEqual(data.rows);
    expect(usesCharacterRows(payload)).toBe(false);
  });
});

describe("stats grid progressive mount", () => {
  it("grows by one step and ends at Infinity once every row fits", () => {
    expect(nextRowCount(FIRST_ROWS, 5000)).toBe(FIRST_ROWS + ROWS_PER_STEP);
    expect(nextRowCount(FIRST_ROWS, FIRST_ROWS + 3)).toBe(Infinity);
    expect(nextRowCount(FIRST_ROWS, 10)).toBe(Infinity);
    expect(nextRowCount(Infinity, 900)).toBe(Infinity);
  });

  it("takes smaller steps on the phone layout", () => {
    expect(ROWS_PER_STEP_PHONE).toBeLessThan(ROWS_PER_STEP);
    expect(nextRowCount(FIRST_ROWS, 5000, ROWS_PER_STEP_PHONE)).toBe(
      FIRST_ROWS + ROWS_PER_STEP_PHONE,
    );
    expect(nextRowCount(FIRST_ROWS, FIRST_ROWS + 5, ROWS_PER_STEP_PHONE)).toBe(
      Infinity,
    );
  });

  it("reaches every row in a bounded number of steps", () => {
    let count = FIRST_ROWS;
    let steps = 0;
    while (count !== Infinity && steps < 100) {
      count = nextRowCount(count, 2729);
      steps += 1;
    }
    expect(count).toBe(Infinity);
    expect(steps).toBe(Math.ceil((2729 - FIRST_ROWS) / ROWS_PER_STEP));
  });

  it("takes whole groups until the row budget is met", () => {
    const groups = [
      { key: "a", rows: [1, 2, 3] },
      { key: "b", rows: [4, 5] },
      { key: "c", rows: [6] },
    ];
    expect(takeGroups(groups, 0)).toEqual([]);
    expect(takeGroups(groups, 1).map((g) => g.key)).toEqual(["a"]);
    expect(takeGroups(groups, 3).map((g) => g.key)).toEqual(["a"]);
    expect(takeGroups(groups, 4).map((g) => g.key)).toEqual(["a", "b"]);
    expect(takeGroups(groups, 99)).toEqual(groups);
    expect(takeGroups(groups, 4)[0]).toBe(groups[0]);
  });

  it("counts rows across groups", () => {
    expect(
      countGroupRows([{ rows: [1, 2] }, { rows: [] }, { rows: [3] }]),
    ).toBe(3);
  });
});
