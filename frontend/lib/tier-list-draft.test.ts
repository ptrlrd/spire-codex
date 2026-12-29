import { describe, expect, it } from "vitest";
import {
  SIGN_IN_RETURN_TTL_MS,
  contentKey,
  draftKey,
  fingerprint,
  parseDraft,
  placeEntities,
  readDraft,
  rememberSignInReturn,
  removeDraft,
  serializeDraft,
  takeSignInReturn,
  writeDraft,
  type DraftContent,
  type DraftStorage,
} from "./tier-list-draft";

const content: DraftContent = {
  title: "My Relics",
  tiers: [{ id: "s", label: "S", color: "#ff7f7f", items: ["ANCHOR"] }],
  unranked: ["AKABEKO"],
  comments: { ANCHOR: "solid" },
};

function memory(): () => DraftStorage {
  const map = new Map<string, string>();
  const storage: DraftStorage = {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
    removeItem: (k) => void map.delete(k),
  };
  return () => storage;
}

const broken = (): DraftStorage => {
  throw new Error("SecurityError");
};

describe("tier list drafts", () => {
  it("keeps one new draft per type and one per saved list", () => {
    expect(draftKey("cards")).not.toBe(draftKey("relics"));
    expect(draftKey("cards", "abc")).not.toBe(draftKey("cards"));
    expect(draftKey("cards", "abc")).not.toBe(draftKey("cards", "def"));
  });

  it("round-trips the whole list", () => {
    const raw = serializeDraft(content, "relics", null);
    const draft = parseDraft(raw, "relics");
    expect(draft).toMatchObject(content);
    expect(contentKey(draft!)).toBe(contentKey(content));
  });

  it("ignores junk, other versions and other entity types", () => {
    const good = JSON.parse(serializeDraft(content, "relics", null));
    const bad = [
      null,
      "",
      "{",
      "null",
      "[]",
      JSON.stringify({ ...good, v: 0 }),
      JSON.stringify({ ...good, base: 3 }),
      JSON.stringify({ ...good, title: 7 }),
      JSON.stringify({ ...good, unranked: [1] }),
      JSON.stringify({ ...good, comments: { ANCHOR: 1 } }),
      JSON.stringify({ ...good, tiers: {} }),
      JSON.stringify({ ...good, tiers: [{ id: "s" }] }),
      JSON.stringify({ ...good, tiers: [good.tiers[0], good.tiers[0]] }),
      JSON.stringify({
        ...good,
        tiers: [{ ...good.tiers[0], id: "__tray__" }],
      }),
    ];
    for (const raw of bad) expect(parseDraft(raw, "relics")).toBeNull();
    expect(parseDraft(JSON.stringify(good), "cards")).toBeNull();
  });

  it("drops gone entities and repeats, and trays new ones", () => {
    const out = placeEntities(
      [{ id: "s", items: ["GONE", "B", "B"] }],
      ["C", "B", "GONE"],
      ["A", "B", "C", "D"],
      "__tray__",
    );
    expect(out).toEqual({ s: ["B"], __tray__: ["C", "A", "D"] });
  });

  it("only restores a draft made from the server copy now loaded", () => {
    const storage = memory();
    const key = draftKey("relics", "abc");
    const base = fingerprint(content);
    writeDraft(storage, key, serializeDraft(content, "relics", base));
    expect(readDraft(storage, key, "relics", base)).not.toBeNull();
    const newer = fingerprint({ ...content, title: "Edited elsewhere" });
    expect(newer).not.toBe(base);
    expect(readDraft(storage, key, "relics", newer)).toBeNull();
    removeDraft(storage, key);
    expect(readDraft(storage, key, "relics", base)).toBeNull();
  });

  it("fingerprints comments regardless of their order", () => {
    const a = { ...content, comments: { A: "1", B: "2" } };
    const b = { ...content, comments: { B: "2", A: "1" } };
    expect(fingerprint(a)).toBe(fingerprint(b));
  });

  it("survives storage that is unavailable or full", () => {
    expect(writeDraft(broken, "k", "v")).toBe(false);
    expect(readDraft(broken, "k", "relics", null)).toBeNull();
    expect(() => removeDraft(broken, "k")).not.toThrow();
    expect(() => rememberSignInReturn(broken, "/a", 0)).not.toThrow();
    expect(takeSignInReturn(broken, 0)).toBeNull();
  });
});

describe("returning from sign-in", () => {
  it("gives back a recent maker page once", () => {
    const storage = memory();
    const path = "/jpn/tier-list-maker/new?type=cards";
    rememberSignInReturn(storage, path, 1000);
    expect(takeSignInReturn(storage, 2000)).toBe(path);
    expect(takeSignInReturn(storage, 2000)).toBeNull();
  });

  it("forgets an old one", () => {
    const storage = memory();
    rememberSignInReturn(storage, "/tier-list-maker/abc123", 0);
    expect(takeSignInReturn(storage, SIGN_IN_RETURN_TTL_MS + 1)).toBeNull();
  });

  it("never returns anywhere outside the maker", () => {
    const storage = memory();
    for (const path of [
      "https://example.com/tier-list-maker/new",
      "//example.com/tier-list-maker/new",
      "/settings",
      "/tier-list-maker/new/../../settings",
    ]) {
      rememberSignInReturn(storage, path, 0);
      expect(takeSignInReturn(storage, 0)).toBeNull();
    }
  });
});
