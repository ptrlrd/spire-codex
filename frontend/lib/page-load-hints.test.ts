import { readFileSync } from "node:fs";
import { join } from "node:path";
import { PassThrough } from "node:stream";
import { Suspense, createElement, use } from "react";
import { renderToPipeableStream } from "react-dom/server";
import { describe, expect, it } from "vitest";

const ROOT = join(__dirname, "..");
describe("entity backgrounds", () => {
  it("reuse the image the page already shows instead of a second URL", () => {
    const pages = [
      "ancients/AncientsClient.tsx",
      "cards/[id]/CardDetail.tsx",
      "characters/[id]/CharacterDetail.tsx",
      "enchantments/[id]/EnchantmentDetail.tsx",
      "events/[id]/EventDetail.tsx",
      "merchant/page.tsx",
      "monsters/[id]/MonsterDetail.tsx",
      "potions/[id]/PotionDetail.tsx",
      "powers/[id]/PowerDetail.tsx",
      "relics/[id]/RelicDetail.tsx",
    ];
    for (const page of pages) {
      const src = readFileSync(join(ROOT, "app/[locale]", page), "utf8");
      expect(src, page).toContain('"--entity-bg"');
      expect(src, page).not.toMatch(/--entity-bg[^\n]*\?/);
    }
  });
});

describe("footer reserve", () => {
  it("keeps the footer below the fold while page content is still streaming", () => {
    const css = readFileSync(join(ROOT, "app/globals.css"), "utf8");
    expect(css).toMatch(
      /\.site-main:has\(template\[id\^="B:"\], \[data-page-pending\]\)\s*\{\s*min-height:\s*100vh;/,
    );
    const layout = readFileSync(join(ROOT, "app/[locale]/layout.tsx"), "utf8");
    expect(layout).toMatch(/<main[^>]*className="site-main /);
  });

  it("is asked for by the leaderboard loading rows", () => {
    const src = readFileSync(
      join(ROOT, "app/[locale]/leaderboards/LeaderboardBrowseClient.tsx"),
      "utf8",
    );
    expect(src.match(/data-page-pending/g)).toHaveLength(2);
  });

  it("matches the placeholder React leaves for a pending boundary", async () => {
    const never = new Promise<string>(() => {});
    function Pending() {
      return createElement("p", null, use(never));
    }
    const shell = await new Promise<string>((resolve, reject) => {
      const out = new PassThrough();
      let html = "";
      out.on("data", (chunk) => (html += chunk));
      const stream = renderToPipeableStream(
        createElement(
          "main",
          null,
          createElement(Suspense, { fallback: null }, createElement(Pending)),
        ),
        {
          onShellReady() {
            stream.pipe(out);
            setTimeout(() => {
              stream.abort();
              resolve(html);
            }, 20);
          },
          onShellError: reject,
          onError() {},
        },
      );
    });
    expect(shell).toMatch(/<template id="B:[^"]*"><\/template>/);
  });
});
