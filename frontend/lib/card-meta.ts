import type { BracketStat } from "@/app/components/EntityRunStats";

export function cardTitleHook(
  stats: BracketStat | null,
  upgradeText: string | null | undefined,
): string | undefined {
  const reasons = [hasRuns(stats) && "Win Rate", upgradeText && "Upgrade"];
  const kept = reasons.filter((reason): reason is string => Boolean(reason));
  return kept.length > 0 ? kept.join(" & ") : undefined;
}

export function cardStatsSentence(stats: BracketStat | null): string {
  if (!stats || !hasRuns(stats)) return "";
  const runs = stats.picks.toLocaleString("en-US");
  const average =
    stats.baseline_win_rate == null
      ? ""
      : ` (${stats.baseline_win_rate}% average)`;
  return ` ${stats.win_rate}% win rate across ${runs} solo runs with it${average}.`;
}

function hasRuns(stats: BracketStat | null): boolean {
  return (stats?.picks ?? 0) > 0;
}
