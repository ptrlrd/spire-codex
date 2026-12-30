import { describe, expect, it } from "vitest";
import { parseReplayLines } from "./replay";
import { isTeammateRow, teammateFilter } from "./replay-coop";
import { buildScene } from "./replay-scene";

const journal = (rows: object[]) =>
  rows.map((r) => JSON.stringify(r)).join("\n");

const header = {
  t: "header",
  s: 0,
  ms: 0,
  floor: 0,
  act: 1,
  replay_version: 10,
  player_count: 2,
};

const solo = { ...header, player_count: 1 };

const at = { floor: 1, act: 1 };

const start = {
  t: "combat_start",
  s: 1,
  ms: 1,
  ...at,
  encounter: "X",
  enemies: [],
};

const sceneOf = (rows: object[]) => JSON.stringify(buildScene(journal(rows)));

describe("a v10 co-op journal shows the uploader's own run", () => {
  it("drops teammate rows v10 adds or tags, keeps the uploader's", () => {
    const teammate = [
      { t: "decision", mine: false, player_slot: 1 },
      { t: "draw_order", mine: false },
      { t: "peer_msg", msg: "RewardSelectedMessage" },
      { t: "peer_deck", player_slot: 1, mine: false },
      { t: "peer_shop", player_slot: 1, mine: false },
      { t: "play", mine: false, player_slot: 1 },
      { t: "draw", mine: false, player_slot: 1 },
      { t: "turn", mine: false, player_slot: 1 },
      { t: "acquire", mine: false, player_slot: 1 },
      { t: "relic", mine: false, player_slot: 1 },
      { t: "resolve", mine: false, player_slot: 1 },
      { t: "potion_used", mine: false, player_slot: 1 },
    ];
    // rows that carried mine:false before v10 are left to their readers
    const kept = [
      { t: "decision", mine: true, player_slot: 0 },
      { t: "decision" },
      { t: "play", mine: true, player_slot: 0 },
      { t: "energy", mine: false },
      { t: "death", tgt: "player", tgt_mine: false },
    ];
    for (const raw of teammate) expect(isTeammateRow(raw)).toBe(true);
    for (const raw of kept) expect(isTeammateRow(raw)).toBe(false);
  });

  it("filters only once the header says the run is co-op", () => {
    const row = { t: "outcome", mine: false, player_slot: 1 };
    const coop = teammateFilter();
    expect(coop(header)).toBe(false);
    expect(coop(row)).toBe(true);
    const single = teammateFilter();
    expect(single(solo)).toBe(false);
    expect(single(row)).toBe(false);
  });

  it("keeps a solo row that wrote mine:false", () => {
    const text = journal([
      solo,
      {
        t: "decision",
        s: 1,
        ms: 1,
        ...at,
        decision_id: 1,
        decision_type: "event",
        mine: false,
        options: [{ option_index: 0, option_id: "A" }],
      },
    ]);
    const { lines, malformed } = parseReplayLines(text);
    expect(malformed).toBe(0);
    expect(lines.map((l) => l.s)).toEqual([0, 1]);
  });

  it("keeps a teammate's event page out of the timeline", () => {
    const text = journal([
      header,
      {
        t: "decision",
        s: 1,
        ms: 1,
        ...at,
        decision_id: 1,
        decision_type: "event",
        mine: true,
        player_slot: 0,
        options: [{ option_index: 0, option_id: "A" }],
      },
      {
        t: "decision",
        s: 2,
        ms: 2,
        ...at,
        decision_id: 2,
        decision_type: "event",
        mine: false,
        player_slot: 1,
        options: [{ option_index: 0, option_id: "B" }],
      },
      {
        t: "peer_msg",
        s: 3,
        ms: 3,
        ...at,
        msg: "OptionIndexChosenMessage",
        sender_slot: 1,
        mine: false,
        option_type: "event",
        option_index: 0,
      },
    ]);
    const { lines, malformed } = parseReplayLines(text);
    expect(malformed).toBe(0);
    expect(lines.map((l) => l.s)).toEqual([0, 1]);
  });

  it("keeps the uploader's draw pile and plays in the scene", () => {
    const mine = {
      t: "draw_order",
      s: 2,
      ms: 2,
      ...at,
      order_c: [1, 2],
      mine: true,
      player_slot: 0,
    };
    const theirs = {
      t: "draw_order",
      s: 3,
      ms: 3,
      ...at,
      order_c: [9, 8],
      mine: false,
      player_slot: 1,
    };
    const draw = {
      t: "draw",
      s: 4,
      ms: 4,
      ...at,
      c: 1,
      id: "STRIKE",
      mine: true,
      player_slot: 0,
    };
    const theirPlay = {
      t: "play",
      s: 5,
      ms: 5,
      ...at,
      c: 9,
      id: "ZAP",
      result_pile: "discard",
      mine: false,
      player_slot: 1,
    };
    const both = sceneOf([header, start, mine, theirs, draw, theirPlay]);
    const only = sceneOf([header, start, mine, draw]);
    expect(both).toEqual(only);
  });

  it("does not mark the uploader dead when a teammate dies", () => {
    const death = (mine: boolean) => ({
      t: "death",
      s: 2,
      ms: 2,
      ...at,
      tgt: "player",
      removal_prevented: false,
      tgt_mine: mine,
      tgt_player_slot: mine ? 0 : 1,
    });
    const without = sceneOf([header, start]);
    expect(sceneOf([header, start, death(false)])).toEqual(without);
    expect(sceneOf([header, start, death(true)])).not.toEqual(without);
  });

  it("does not mark the uploader dead for the kills after a win", () => {
    const won = {
      t: "death",
      s: 2,
      ms: 2,
      ...at,
      tgt: "player",
      removal_prevented: false,
      cause: "run_won",
      tgt_mine: true,
      tgt_player_slot: 0,
    };
    expect(sceneOf([header, start, won])).toEqual(sceneOf([header, start]));
  });
});
