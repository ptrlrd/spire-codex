import { createTranslator } from "next-intl";
import { describe, expect, it } from "vitest";
import { messagesFor } from "@/i18n/messages";
import { safeKey } from "@/lib/i18n-keys";
import {
  buildPageMetadata,
  entityQualifier,
  entityTitle,
  pageHeading,
  pageTitle,
  stripTags,
  stripTagsFlat,
} from "./seo";

describe("page titles", () => {
  it("keeps replacement metacharacters in English segments", () => {
    const segment = "Player $& $$ $' $`";
    expect(pageTitle("eng", segment)).toBe(
      `${segment} - Slay the Spire 2 (sts2) | Spire Codex`,
    );
  });
  it("uses the locale's game name and native language name elsewhere", () => {
    expect(pageTitle("jpn", "レリック")).toMatch(
      /^スレイ・ザ・スパイア2 \(STS2\) レリック \| Spire Codex \(日本語\)$/,
    );
    expect(pageHeading("eng", "Relics")).toBe("Slay the Spire 2 Relics");
  });
});
describe("entity titles", () => {
  it("puts the game name between the entity and its type word", () => {
    expect(entityTitle("eng", "Bash", "Card")).toBe(
      "Bash - Slay the Spire 2 Card | Spire Codex",
    );
  });
  it("keeps the untranslated game name and the native suffix elsewhere", () => {
    expect(entityTitle("deu", "Fackel", "Relikt")).toBe(
      "Fackel - Slay the Spire 2 Relikt | Spire Codex (Deutsch)",
    );
  });
  it("leads English titles with character, rarity and type", () => {
    const qualifier = entityQualifier({
      character: "ironclad",
      rarity: "Rare",
      kind: "Skill",
    });
    expect(entityTitle("eng", "Stoke", "Card", qualifier)).toBe(
      "Stoke - Ironclad Rare Skill Card - Slay the Spire 2 | Spire Codex",
    );
    expect(
      entityTitle(
        "eng",
        "Fire Potion",
        "Potion",
        entityQualifier({ character: "shared", rarity: "Common" }),
      ),
    ).toBe("Fire Potion - Common Potion - Slay the Spire 2 | Spire Codex");
    expect(entityTitle("fra", "Attiser", "Carte", qualifier)).toBe(
      "Attiser - Slay the Spire 2 Carte | Spire Codex (Français)",
    );
  });
  it("swaps the game name for STS2 and ends English titles on the hook", () => {
    expect(
      entityTitle(
        "eng",
        "Death March",
        "Card",
        "Necrobinder",
        "Win Rate & Upgrade",
      ),
    ).toBe(
      "Death March - STS2 Necrobinder Card: Win Rate & Upgrade | Spire Codex",
    );
    expect(entityTitle("eng", "Apotheosis", "Card", "", "Upgrade")).toBe(
      "Apotheosis - STS2 Card: Upgrade | Spire Codex",
    );
    expect(entityTitle("deu", "Todesmarsch", "Karte", "", "Upgrade")).toBe(
      "Todesmarsch - Slay the Spire 2 Karte | Spire Codex (Deutsch)",
    );
  });
  it("skips colors and rarities that are not words a player searches", () => {
    expect(
      entityQualifier({ character: "curse", rarity: null, kind: "Curse" }),
    ).toBe("Curse");
    expect(entityQualifier({ character: "shared", rarity: "None" })).toBe("");
  });
  it("composes entity titles through buildPageMetadata without (sts2)", () => {
    const meta = buildPageMetadata({
      locale: "eng",
      path: "/cards/bash",
      title: "Bash",
      entityType: "Card",
      description: "A starter card in Slay the Spire 2 (sts2).",
    });
    expect(meta.title).toEqual({
      absolute: "Bash - Slay the Spire 2 Card | Spire Codex",
    });
  });
});

describe("buildPageMetadata", () => {
  it("gives a localized page its own canonical and the full hreflang set", () => {
    const meta = buildPageMetadata({
      locale: "jpn",
      path: "/cards",
      title: "T",
      description: "D",
    });
    expect(meta.alternates?.canonical).toBe("/jpn/cards");
    const languages = meta.alternates?.languages as Record<string, string>;
    expect(languages.ja).toMatch(/\/jpn\/cards$/);
    expect(languages["x-default"]).toMatch(/\/cards$/);
    expect(meta.openGraph).toMatchObject({ locale: "ja_JP" });
    expect(meta.robots).toBeUndefined();
  });
  it("cannot opt localized English-only content back into the index", () => {
    const meta = buildPageMetadata({
      locale: "jpn",
      path: "/guides/x",
      title: "T",
      supressLanguageAlternates: true,
      noIndex: false,
    });
    expect(meta.alternates?.canonical).toBe("/guides/x");
    expect(meta.alternates?.languages).toBeUndefined();
    expect(meta.robots).toMatchObject({ index: false });
  });
  it("keeps the English copy of English-only content indexable", () => {
    const meta = buildPageMetadata({
      locale: "eng",
      path: "/guides/x",
      title: "T",
      supressLanguageAlternates: true,
    });
    expect(meta.robots).toBeUndefined();
    expect(meta.alternates?.languages).toBeUndefined();
  });
  it("does not advertise hreflang for hidden pages or pages whose canonical lives elsewhere", () => {
    expect(
      buildPageMetadata({
        locale: "eng",
        path: "/x",
        title: "T",
        noIndex: true,
      }).alternates?.languages,
    ).toBeUndefined();
    const steam = buildPageMetadata({
      locale: "eng",
      path: "/news/1",
      title: "T",
      canonical: "https://store.steampowered.com/news/app/2868840/view/1",
    });
    expect(steam.alternates?.canonical).toBe(
      "https://store.steampowered.com/news/app/2868840/view/1",
    );
    expect(steam.alternates?.languages).toBeUndefined();
    expect(steam.openGraph).toMatchObject({
      url: "https://store.steampowered.com/news/app/2868840/view/1",
    });
    expect(
      buildPageMetadata({
        locale: "eng",
        path: "/x",
        title: "T",
        hreflang: false,
      }).alternates?.languages,
    ).toBeUndefined();
  });
});

describe("entity meta descriptions", () => {
  const t = createTranslator({
    locale: "en",
    messages: messagesFor("eng"),
    onError: (e) => {
      throw e;
    },
  });
  it("keeps a description whose text is exactly none", () => {
    expect(
      t(safeKey("relic_meta_description"), {
        name: "Anchor",
        kind: "a Common relic",
        desc: "none",
        hasDesc: "yes",
      }),
    ).toMatch(/: none$/);
  });
  it("ends with a period when there is no description", () => {
    expect(
      t(safeKey("relic_meta_description"), {
        name: "Anchor",
        kind: "a Common relic",
        desc: "",
        hasDesc: "no",
      }),
    ).toMatch(/\(sts2\)\.$/);
  });
});

describe("description text for meta tags and JSON-LD", () => {
  it.each([
    [
      "Doom",
      "At the end of the enemy turn, if [gold]this creature[/gold] has [blue][Amount][/blue] or less HP, it dies.",
      "At the end of the enemy turn, if this creature has X or less HP, it dies.",
    ],
    [
      "Doom in German",
      "Stirbt am Ende des gegnerischen Zugs, wenn [gold]diese Kreatur[/gold] [blue][Amount][/blue] LP oder weniger hat.",
      "Stirbt am Ende des gegnerischen Zugs, wenn diese Kreatur X LP oder weniger hat.",
    ],
    [
      "Strength, whose amount the parser emptied",
      "Increases attack damage by [blue][/blue].",
      "Increases attack damage by X.",
    ],
    [
      "Burst in Chinese",
      "在这个回合，你打出的下[]张技能牌会被额外打出一次。",
      "在这个回合，你打出的下X张技能牌会被额外打出一次。",
    ],
    [
      "Guarded",
      "Removed if [gold][Applier.StringValue][/gold] dies.",
      "Removed if X dies.",
    ],
    [
      "Soulbound in Japanese",
      "[ApplierName]が[gold]ソウル[/gold]を1枚生成するたび",
      "Xがソウルを1枚生成するたび",
    ],
    [
      "Nightmare in Spanish",
      "Añade [blue]2[/blue] copias de [gold][Card][/gold] a tu [gold]Mano[/gold].",
      "Añade 2 copias de X a tu Mano.",
    ],
    [
      "Sown",
      "The first time you play this card each combat, gain [energy:X].",
      "The first time you play this card each combat, gain X Energy.",
    ],
    [
      "the attack intent",
      "This enemy intends to [gold]Attack[/gold] {IsMultiplayer:everyone |}for [blue]{Damage}[/blue] damage{Repeat:plural:| [blue]{}[/blue] times}.",
      "This enemy intends to Attack for X damage X times.",
    ],
    [
      "the status intent in Russian",
      "Выдать вам [blue]{CardCount}[/blue] {CardCount:plural(ru):Статус|Статуса|Статусов}.",
      "Выдать вам X Статусов.",
    ],
    [
      "a Russian plural marker left in card text",
      "Вы добираете 3 plural(ru):карту.",
      "Вы добираете 3 карту.",
    ],
    [
      "a gendered line in French",
      "{characterGender:choose(neutral):Tu viens|Vous venez} voir ma collection ?",
      "Tu viens voir ma collection ?",
    ],
    [
      "a dropped value before a full stop",
      "golpea 2 [HitCount.PreviewValue].",
      "golpea 2.",
    ],
  ])("reads as a sentence: %s", (_name, raw, plain) => {
    expect(stripTags(raw)).toBe(plain);
  });

  it.each([
    [
      "Prevent the next {BufferPower, plural, one {time} other {{} times}} you would lose HP.",
      "Prevent the next you would lose HP.",
    ],
    [
      "Upgrade {IfUpgraded, select, true {ALL cards} other {a card}} in your Hand.",
      "Upgrade in your Hand.",
    ],
    [
      "An unclosed { brace and a stray ] bracket",
      "An unclosed brace and a stray bracket",
    ],
    [
      "Your aura is [rainbow freq=0.3 sat=0.8]gleaming!",
      "Your aura is gleaming!",
    ],
  ])("never leaves markup behind: %s", (raw, plain) => {
    expect(stripTags(raw)).toBe(plain);
  });

  it.each([
    [
      "3 карты",
      "Вы добираете 3 plural(ru):карту.",
      "Вы добираете {Cards:diff()} {Cards:plural(ru):карту|карты|карт}.",
      "Вы добираете 3 карты.",
    ],
    [
      "1 карту",
      "Вы добираете [blue]1[/blue] plural(ru):карту.",
      "Вы добираете [blue]{Cards}[/blue] {Cards:plural(ru):карту|карты|карт}.",
      "Вы добираете 1 карту.",
    ],
    [
      "11 карт",
      "Вы добираете 11 plural(ru):карту.",
      "{Cards:plural(ru):карту|карты|карт}",
      "Вы добираете 11 карт.",
    ],
    [
      "22 карты",
      "Вы добираете 22 plural(ru):карту.",
      "{Cards:plural(ru):карту|карты|карт}",
      "Вы добираете 22 карты.",
    ],
    [
      "X карт",
      "Вы берете [blue]X[/blue] plural(ru):карту.",
      "{Amount:plural(ru):карту|карты|карт}",
      "Вы берете X карт.",
    ],
    [
      "a word between the number and the noun",
      "Добавляет [blue]3[/blue] [gold]улучшенных[/gold] plural(ru):заточку.",
      "{Cards:plural(ru):заточку|заточки|заточек}",
      "Добавляет 3 улучшенных заточки.",
    ],
    [
      "the number after the word",
      "В начале plural(ru):следующего [blue]3[/blue] plural(ru):хода.",
      "{P:plural(ru):следующего|следующих|следующих} [blue]{P}[/blue] {P:plural(ru):хода|ходов|ходов}",
      "В начале следующих 3 ходов.",
    ],
    [
      "a form that carries an upgrade switch",
      "Добавляет 3 plural(ru):случайную карту.",
      "{Cards:plural(ru):случайную{IfUpgraded:show: улучшенную} карту|случайные{IfUpgraded:show: улучшенные} карты|случайных{IfUpgraded:show: улучшенных} карт}.",
      "Добавляет 3 случайные карты.",
    ],
    [
      "a form that repeats the number",
      "Даст [blue]3[/blue] plural(ru):случайную реликвию.",
      "{Repeat:plural(ru):случайную реликвию|[blue]{}[/blue] случайные реликвии|[blue]{}[/blue] случайных реликвий}.",
      "Даст 3 случайные реликвии.",
    ],
    [
      "another noun's number is not borrowed",
      "Вы добираете еще [blue]2[/blue] plural(ru):карту plural(ru):в начале боя.",
      "{Cards:plural(ru):карту|карты|карт} {Turns:plural(ru):в начале боя|в начале первых [blue]{}[/blue] ходов|в начале первых [blue]{}[/blue] ходов}.",
      "Вы добираете еще 2 карты в начале боя.",
    ],
  ])("agrees Russian plurals: %s", (_name, text, raw, plain) => {
    expect(stripTags(text, raw)).toBe(plain);
  });

  it("bounds the work on runaway input", () => {
    const started = performance.now();
    expect(stripTags("[".repeat(200_000))).toBe("");
    expect(stripTags("{a:plural:|".repeat(20_000))).not.toMatch(/[{}[\]]/);
    expect(performance.now() - started).toBeLessThan(2000);
  });

  it("leaves text without placeholders as it was", () => {
    expect(
      stripTags("Gain [blue]5[/blue] [gold]Block[/gold].\nDraw 1 card ."),
    ).toBe("Gain 5 Block.\nDraw 1 card .");
    expect(stripTags("Gain [energy:2] and [star:1].")).toBe(
      "Gain 2 Energy and 1 Star.",
    );
    expect(stripTagsFlat("Line one.\nLine two !")).toBe("Line one. Line two !");
  });
});
