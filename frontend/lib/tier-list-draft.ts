/** Browser-side drafts for the tier list maker: the storage keys, the stored
 * shape, and the reads and writes. Every access is wrapped because storage can
 * be unavailable, full, or hold something an older build wrote. */

export const DRAFT_VERSION = 1;
export const SIGN_IN_RETURN_KEY = "tier-list-sign-in-return";
export const SIGN_IN_RETURN_TTL_MS = 10 * 60 * 1000;

export interface DraftContent {
  title: string;
  tiers: { id: string; label: string; color: string; items: string[] }[];
  unranked: string[];
  comments: Record<string, string>;
}

export interface TierListDraft extends DraftContent {
  v: number;
  entityType: string;
  /** Fingerprint of the server copy these edits started from, or null for a
   * list that has never been saved. */
  base: string | null;
}

export type DraftStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/** New lists get one draft per entity type; saved lists one per list id. */
export function draftKey(entityType: string, listId?: string): string {
  return listId
    ? `tier-list-draft:saved:${listId}`
    : `tier-list-draft:new:${entityType}`;
}

export function contentKey(content: DraftContent): string {
  return JSON.stringify([
    content.title,
    content.tiers.map((t) => [t.id, t.label, t.color, t.items]),
    content.unranked,
    Object.entries(content.comments).sort(([a], [b]) => (a < b ? -1 : 1)),
  ]);
}

/** A short hash of the content. Compared instead of the server's updated_at,
 * which also moves when the share preview uploads after a save. */
export function fingerprint(content: DraftContent): string {
  const text = contentKey(content);
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) {
    hash = Math.imul(hash ^ text.charCodeAt(i), 16777619);
  }
  return `${text.length}-${(hash >>> 0).toString(36)}`;
}

/** Put entity ids into rows and the tray. Ids that left the game data are
 * dropped, repeats are ignored, and anything not placed lands in the tray. */
export function placeEntities(
  tiers: { id: string; items: string[] }[],
  unranked: string[],
  allIds: string[],
  trayId: string,
): Record<string, string[]> {
  const known = new Set(allIds);
  const placed = new Set<string>();
  const take = (ids: string[]) =>
    ids.filter((id) => {
      if (!known.has(id) || placed.has(id)) return false;
      placed.add(id);
      return true;
    });
  const out: Record<string, string[]> = {};
  for (const tier of tiers) out[tier.id] = take(tier.items);
  const tray = take(unranked);
  out[trayId] = [...tray, ...take(allIds)];
  return out;
}

export function serializeDraft(
  content: DraftContent,
  entityType: string,
  base: string | null,
): string {
  const draft: TierListDraft = {
    v: DRAFT_VERSION,
    entityType,
    base,
    title: content.title,
    tiers: content.tiers,
    unranked: content.unranked,
    comments: content.comments,
  };
  return JSON.stringify(draft);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStrings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((v) => typeof v === "string");
}

/** The draft in `raw`, or null when it is junk, from another schema version,
 * or for another entity type. */
export function parseDraft(
  raw: string | null,
  entityType: string,
): TierListDraft | null {
  if (!raw) return null;
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isObject(data)) return null;
  const { v, base, title, tiers, unranked, comments } = data;
  if (v !== DRAFT_VERSION || data.entityType !== entityType) return null;
  if (base !== null && typeof base !== "string") return null;
  if (typeof title !== "string" || !isStrings(unranked)) return null;
  if (!isObject(comments) || !isStrings(Object.values(comments))) return null;
  if (!Array.isArray(tiers)) return null;
  const rowIds = new Set<string>();
  for (const tier of tiers) {
    if (
      !isObject(tier) ||
      typeof tier.id !== "string" ||
      !tier.id ||
      tier.id.startsWith("__") ||
      rowIds.has(tier.id) ||
      typeof tier.label !== "string" ||
      typeof tier.color !== "string" ||
      !isStrings(tier.items)
    ) {
      return null;
    }
    rowIds.add(tier.id);
  }
  return data as unknown as TierListDraft;
}

/** The stored draft, if it applies: same entity type, and started from the
 * same server copy that is loaded now. */
export function readDraft(
  storage: () => DraftStorage,
  key: string,
  entityType: string,
  base: string | null,
): TierListDraft | null {
  try {
    const draft = parseDraft(storage().getItem(key), entityType);
    return draft && draft.base === base ? draft : null;
  } catch {
    return null;
  }
}

/** False when the browser refused the write. */
export function writeDraft(
  storage: () => DraftStorage,
  key: string,
  value: string,
): boolean {
  try {
    storage().setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

export function removeDraft(storage: () => DraftStorage, key: string): void {
  try {
    storage().removeItem(key);
  } catch {
    // Nothing to remove if storage is unavailable.
  }
}

/** Only paths back into the tier list maker on this origin. */
function isMakerPath(path: string): boolean {
  return /^(\/[a-z]{2,3}(-[A-Za-z]+)?)?\/tier-list-maker\/[A-Za-z0-9]+(\?[A-Za-z0-9=&_-]*)?$/.test(
    path,
  );
}

/** Note which maker page to come back to after signing in. */
export function rememberSignInReturn(
  storage: () => DraftStorage,
  path: string,
  now: number,
): void {
  if (!isMakerPath(path)) return;
  writeDraft(storage, SIGN_IN_RETURN_KEY, JSON.stringify({ path, at: now }));
}

/** The remembered page, once, if it is recent. */
export function takeSignInReturn(
  storage: () => DraftStorage,
  now: number,
): string | null {
  try {
    const raw = storage().getItem(SIGN_IN_RETURN_KEY);
    if (!raw) return null;
    storage().removeItem(SIGN_IN_RETURN_KEY);
    const { path, at } = JSON.parse(raw);
    if (typeof path !== "string" || typeof at !== "number") return null;
    return now - at <= SIGN_IN_RETURN_TTL_MS && isMakerPath(path) ? path : null;
  } catch {
    return null;
  }
}
