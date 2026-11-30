import { startTransition, useCallback, useEffect, useState } from "react";

export const FIRST_ROWS = 60;
export const ROWS_PER_STEP = 150;
export const ROWS_PER_STEP_PHONE = 25;

export function nextRowCount(
  count: number,
  total: number,
  step = ROWS_PER_STEP,
): number {
  const next = Math.max(count, 0) + step;
  return next >= total ? Infinity : next;
}

/** Whole groups from the top until they hold at least `limit` rows. */
export function takeGroups<T extends { rows: unknown[] }>(
  groups: T[],
  limit: number,
): T[] {
  const out: T[] = [];
  let rows = 0;
  for (const g of groups) {
    if (rows >= limit) break;
    out.push(g);
    rows += g.rows.length;
  }
  return out;
}

export function countGroupRows(groups: { rows: unknown[] }[]): number {
  return groups.reduce((acc, g) => acc + g.rows.length, 0);
}

function whenIdle(run: () => void): () => void {
  if (typeof window.requestIdleCallback === "function") {
    const id = window.requestIdleCallback(run, { timeout: 300 });
    return () => window.cancelIdleCallback(id);
  }
  const id = window.setTimeout(run, 32);
  return () => window.clearTimeout(id);
}

function stepSize(): number {
  return window.matchMedia("(max-width: 639px)").matches
    ? ROWS_PER_STEP_PHONE
    : ROWS_PER_STEP;
}

let mountedBefore = false;

/**
 * How many rows to mount right now, plus a ref for the placeholder that
 * stands in for the rows still to come. The first grid in a tab starts at
 * the rows the server sent and grows in idle time, in smaller steps on the
 * phone layout, until it returns Infinity, and it stays there. Scrolling the placeholder near the screen mounts
 * everything at once. Later mounts in the same tab start at Infinity so a
 * restored scroll position always has its rows.
 */
export function useMountedRows(
  total: number,
): [number, (el: Element | null) => (() => void) | undefined] {
  const [count, setCount] = useState(() =>
    mountedBefore ? Infinity : FIRST_ROWS,
  );
  useEffect(() => {
    mountedBefore = true;
  }, []);
  useEffect(() => {
    if (count === Infinity) return;
    return whenIdle(() => {
      const step = stepSize();
      startTransition(() => {
        setCount((c) => nextRowCount(c, total, step));
      });
    });
  }, [count, total]);
  const restRef = useCallback((el: Element | null) => {
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          startTransition(() => setCount(Infinity));
        }
      },
      { rootMargin: "600px 0px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, []);
  return [count, restRef];
}
