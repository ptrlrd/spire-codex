import { describe, expect, it } from "vitest";
import type { BracketStat } from "@/app/components/EntityRunStats";
import { cardStatsSentence, cardTitleHook } from "./card-meta";

function solo(picks: number, baseline?: number): BracketStat {
  return {
    picks,
    wins: Math.round(picks * 0.38),
    win_rate: 38,
    elo: null,
    score: null,
    total_runs: 100_000,
    pick_rate: 1.3,
    baseline_win_rate: baseline,
  };
}

describe("card title hook", () => {
  it("names win rate and upgrade when the page has both", () => {
    expect(cardTitleHook(solo(41178), "Deal 11 damage.")).toBe(
      "Win Rate & Upgrade",
    );
  });
  it("drops what the page does not have", () => {
    expect(cardTitleHook(null, "Deal 11 damage.")).toBe("Upgrade");
    expect(cardTitleHook(solo(41178), null)).toBe("Win Rate");
    expect(cardTitleHook(solo(0), "")).toBeUndefined();
  });
});

describe("card stats sentence", () => {
  it("gives the solo win rate, run count and average", () => {
    expect(cardStatsSentence(solo(41178, 35.7))).toBe(
      " 38% win rate across 41,178 solo runs with it (35.7% average).",
    );
  });
  it("leaves out the average when it is missing", () => {
    expect(cardStatsSentence(solo(12))).toBe(
      " 38% win rate across 12 solo runs with it.",
    );
  });
  it("is empty without runs", () => {
    expect(cardStatsSentence(null)).toBe("");
    expect(cardStatsSentence(solo(0))).toBe("");
  });
});
