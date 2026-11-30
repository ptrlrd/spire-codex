import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";

async function load(env: Record<string, string | undefined> = {}) {
  vi.resetModules();
  vi.unstubAllEnvs();
  vi.stubEnv("NEXT_PUBLIC_CDN_URL", "https://cdn.spire-codex.com");
  vi.stubEnv("NEXT_PUBLIC_API_URL", "https://spire-codex.com");
  for (const [k, v] of Object.entries(env)) vi.stubEnv(k, v);
  return import("./image-url");
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

describe("thumbUrl", () => {
  it("maps main card, relic and monster art under thumbs/", async () => {
    const { thumbUrl } = await load();
    expect(thumbUrl("/static/images/cards/bash.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/cards/bash.webp",
    );
    expect(thumbUrl("/static/images/relics/akabeko.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/relics/akabeko.webp",
    );
    expect(thumbUrl("/static/images/monsters/aeonglass.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/monsters/aeonglass.webp",
    );
  });

  it("keeps the beta tree and nested folders in the key", async () => {
    const { thumbUrl } = await load();
    expect(thumbUrl("/static/images/beta/v0.114.0/cards/bash.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/beta/v0.114.0/cards/bash.webp",
    );
    expect(thumbUrl("/static/images/cards/beta/abrasive.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/cards/beta/abrasive.webp",
    );
  });

  it("always asks for webp, whatever the source extension", async () => {
    const { thumbUrl } = await load();
    expect(thumbUrl("/static/images/relics/akabeko.png")).toBe(
      "https://cdn.spire-codex.com/thumbs/relics/akabeko.webp",
    );
  });

  it("accepts an already resolved CDN url", async () => {
    const { thumbUrl } = await load();
    expect(thumbUrl("https://cdn.spire-codex.com/monsters/door.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/monsters/door.webp",
    );
  });

  it("resolves art that would come from the API host", async () => {
    const { thumbUrl } = await load({ NEXT_PUBLIC_CDN_URL: "" });
    expect(thumbUrl("/static/images/cards/bash.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/cards/bash.webp",
    );
  });

  it("leaves every other image on its normal url", async () => {
    const { thumbUrl, imageUrl } = await load();
    for (const path of [
      "/static/images/potions/fire_potion.webp",
      "/static/images/characters/character_icon_ironclad.webp",
      "/static/images/beta/v0.114.0/ui/run_history/monster.webp",
      "https://cdn.spire-codex.com/cards-full/stable/bash.webp",
      "https://cdn.spire-codex.com/thumbs/cards/bash.webp",
      "https://example.com/cards/bash.webp",
      "/static/images/cards/bash.gif",
    ]) {
      expect(thumbUrl(path)).toBe(imageUrl(path));
    }
    expect(thumbUrl(null)).toBe("");
    expect(thumbUrl("")).toBe("");
  });

  it("honours the dev override outside production only", async () => {
    const dev = await load({
      NODE_ENV: "development",
      NEXT_PUBLIC_DEV_THUMB_URL: "http://localhost:9/thumbs/",
    });
    expect(dev.thumbUrl("/static/images/cards/bash.webp")).toBe(
      "http://localhost:9/thumbs/cards/bash.webp",
    );
    const prod = await load({
      NODE_ENV: "production",
      NEXT_PUBLIC_DEV_THUMB_URL: "http://localhost:9/thumbs/",
    });
    expect(prod.thumbUrl("/static/images/cards/bash.webp")).toBe(
      "https://cdn.spire-codex.com/thumbs/cards/bash.webp",
    );
  });
});

describe("Thumb", () => {
  it("renders the thumbnail first and passes other art through", async () => {
    await load();
    const { default: Thumb } = await import("@/app/components/Thumb");
    expect(
      renderToStaticMarkup(
        createElement(Thumb, {
          src: "/static/images/relics/akabeko.png",
          className: "h-7 w-7",
          loading: "lazy",
        }),
      ),
    ).toBe(
      '<img class="h-7 w-7" loading="lazy" alt="" src="https://cdn.spire-codex.com/thumbs/relics/akabeko.webp"/>',
    );
    expect(
      renderToStaticMarkup(
        createElement(Thumb, { src: "/static/images/potions/x.webp" }),
      ),
    ).toContain('src="https://cdn.spire-codex.com/potions/x.webp"');
  });
});
