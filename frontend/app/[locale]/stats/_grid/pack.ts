import type { GridData, GridRow } from "./types";

export const EMPTY_ROW: GridRow = {
  key: "",
  id: "",
  href: null,
  name: "",
  sub: null,
  group: "",
  rarity: null,
  hint: null,
  subNote: null,
  color: null,
  imageUrl: null,
  upgraded: false,
  wax: false,
  beta: false,
  playedBy: null,
  parent: null,
  n: 0,
  score: null,
  elo: null,
  winRate: null,
  winRateCi: null,
  pickRate: null,
  holdRate: null,
  useRate: null,
  buyRate: null,
  share: null,
  lowHpShare: null,
  lift: null,
  liftN: null,
  offered: null,
  picked: null,
  wins: null,
  losses: null,
  pickAct1: null,
  pickAct2: null,
  pickAct3: null,
};

type RowKey = keyof GridRow;

export interface PackedRows {
  cols: RowKey[];
  rows: unknown[][];
}

export type GridPayload = Omit<GridData, "rows" | "byCharacter"> & {
  rows: PackedRows;
  byCharacter: PackedRows | null;
};

const ROW_KEYS = Object.keys(EMPTY_ROW) as RowKey[];

/** Column-oriented copy of the rows that leaves out every field no row sets. */
export function packRows(rows: GridRow[]): PackedRows {
  const cols = ROW_KEYS.filter((k) => rows.some((r) => r[k] !== EMPTY_ROW[k]));
  return { cols, rows: rows.map((r) => cols.map((k) => r[k])) };
}

export function unpackRows(packed: PackedRows): GridRow[] {
  return packed.rows.map((values) => {
    const row: Record<string, unknown> = { ...EMPTY_ROW };
    packed.cols.forEach((k, i) => {
      row[k] = values[i];
    });
    return row as unknown as GridRow;
  });
}

export function usesCharacterRows(data: {
  kind: GridData["kind"];
  character: string;
  by: string;
  byCharacter: unknown;
}): boolean {
  return (
    data.kind === "cards" &&
    !data.character &&
    data.by === "character" &&
    !!data.byCharacter
  );
}

export function packGrid(data: GridData): GridPayload {
  const split = usesCharacterRows(data);
  return {
    ...data,
    rows: packRows(split ? [] : data.rows),
    byCharacter: data.byCharacter ? packRows(data.byCharacter) : null,
  };
}
