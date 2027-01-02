import { describe, expect, it } from "vitest";
import { characterTitle, characterTitleList } from "./character-title";

const FIVE = ["Ironclad", "Silent", "Regent", "Necrobinder", "Defect"];
const SIX = [...FIVE, "Fool"];
const EIGHT = [...SIX, "Colorless One", "Colorless Two"];

describe("characterTitleList", () => {
  it("names all five characters", () => {
    expect(characterTitleList(FIVE)).toBe(
      "Ironclad, Silent, Regent, Necrobinder, Defect",
    );
  });

  it("names all six characters at the limit", () => {
    expect(characterTitleList(SIX)).toBe(
      "Ironclad, Silent, Regent, Necrobinder, Defect, Fool",
    );
  });

  it("adds no count when every name fits the budget", () => {
    const seven = ["A", "B", "C", "D", "E", "F", "G"];
    expect(characterTitleList(seven)).toBe("A, B, C, D, E, F, G");
  });

  it("keeps whole names that fit and counts the rest beyond six", () => {
    expect(characterTitleList(EIGHT)).toBe(
      "Ironclad, Silent, Regent, Necrobinder, Defect, Fool … +2",
    );
    const long = [...SIX, "Colorless One Extra Long", "B", "C", "D"];
    expect(characterTitleList(long)).toBe(
      "Ironclad, Silent, Regent, Necrobinder, Defect, Fool … +4",
    );
  });
});

describe("characterTitle", () => {
  it("builds the English title with the brand and no native suffix", () => {
    expect(
      characterTitle("Slay the Spire 2 Characters", FIVE, "Spire Codex", ""),
    ).toBe(
      "Slay the Spire 2 Characters: Ironclad, Silent, Regent, Necrobinder, Defect | Spire Codex",
    );
  });

  it("adds the native language name for other locales", () => {
    expect(
      characterTitle(
        "Slay the Spire 2 (STS2) Charaktere",
        FIVE,
        "Spire Codex",
        " (Deutsch)",
      ),
    ).toBe(
      "Slay the Spire 2 (STS2) Charaktere: Ironclad, Silent, Regent, Necrobinder, Defect | Spire Codex (Deutsch)",
    );
  });

  it("falls back to the heading alone with no characters", () => {
    expect(
      characterTitle("Slay the Spire 2 Characters", [], "Spire Codex", ""),
    ).toBe("Slay the Spire 2 Characters | Spire Codex");
  });
});
