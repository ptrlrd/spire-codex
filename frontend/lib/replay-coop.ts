// replay_version 10 co-op journals also describe the teammate (see the mod's
// docs/replay-journal-v10.md). The timeline and the scene show the uploader's
// own run, so in a co-op journal the teammate's rows are left out here: the
// kinds v10 adds for them, and every row v10 newly tags with the player when
// that player is not the uploader. Rows that already carried `mine:false`
// before v10 (energy, gold, hp, pick, buy...) are handled where they are read,
// as before. `peer_deck`, `peer_shop` and `peer_msg` are teammate-only by kind.
//
// Solo journals are never filtered: v10 also writes `mine:false` when the
// player could not be read, and a solo row like that is still the uploader's.

const TEAMMATE_ROWS = new Set([
  // new for the teammate in v10
  "decision",
  "outcome",
  "draw_order",
  "arrow",
  "sphere_dig",
  "sphere_reveal",
  "sphere_end",
  // tagged with their player from v10 on
  "play",
  "draw",
  "discard",
  "exhaust",
  "generate",
  "turn",
  "acquire",
  "upgrade",
  "downgrade",
  "enchant",
  "remove",
  "transform",
  "relic",
  "resolve",
  "rest",
  "potion_start",
  "potion_used",
  "potion_got",
  "potion_dropped",
]);

const TEAMMATE_KINDS = new Set(["peer_deck", "peer_shop", "peer_msg"]);

/** Whether a row of a co-op journal is the teammate's, by kind and `mine`. */
export function isTeammateRow(raw: Record<string, unknown>): boolean {
  const t = raw.t;
  if (typeof t !== "string") return false;
  if (TEAMMATE_KINDS.has(t)) return true;
  return raw.mine === false && TEAMMATE_ROWS.has(t);
}

/** A filter for one journal read in order: it reads `player_count` from the
 * header and drops teammate rows only when the run is co-op. */
export function teammateFilter(): (raw: Record<string, unknown>) => boolean {
  let coop = false;
  return (raw) => {
    if (raw.t === "header") {
      const n = raw.player_count;
      coop = typeof n === "number" && n > 1;
      return false;
    }
    return coop && isTeammateRow(raw);
  };
}
