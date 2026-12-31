// Valid rich text tags that should NOT be cleaned
const VALID_TAGS = new Set([
  "gold",
  "red",
  "blue",
  "green",
  "purple",
  "orange",
  "pink",
  "aqua",
  "yellow",
  "sine",
  "jitter",
  "b",
  "i",
  "/gold",
  "/red",
  "/blue",
  "/green",
  "/purple",
  "/orange",
  "/pink",
  "/aqua",
  "/yellow",
  "/sine",
  "/jitter",
  "/b",
  "/i",
]);

/**
 * Clean SmartFormat template variables and dynamic bracket vars
 * that can't be resolved statically.
 */
export function cleanTemplateVars(text: string): string {
  // The literal {} appears inside SmartFormat plural branches as the var's
  // value placeholder (e.g. {Repeat:plural:| [blue]{}[/blue] times}). Resolve
  // it to the same blue "X" we use for runtime-dynamic numeric vars before the
  // plural regex runs, otherwise its [^}]* plural capture stops at the inner
  // closing brace and leaks the trailing literal as "{ times}" on the page.
  text = text.replace(/\{\}/g, "[blue]X[/blue]");
  // Handle {Var:plural:singular|plural} → plural
  text = text.replace(
    /\{(\w+):plural:([^|}]*)\|([^}]*)\}/g,
    (_m, _v, _s, p) => p,
  );
  // Handle {IsMultiplayer:A|B} → B (second option)
  text = text.replace(/\{IsMultiplayer:([^|}]*)\|([^}]*)\}/g, (_m, _a, b) => b);
  // Handle {Repeat:plural:|...} → ""
  text = text.replace(/\{Repeat:plural:\|[^}]*\}/g, "");
  // Handle remaining {VarName} → styled "X" (runtime-dynamic value)
  text = text.replace(/\{\w+\}/g, "[blue]X[/blue]");
  // Handle dynamic [Var] square bracket vars, but preserve valid rich text tags and icons
  text = text.replace(/\[([^\]]+)\]/g, (match, inner) => {
    // Preserve valid tags, icon tags, and parameterized tags like font_size=22
    if (VALID_TAGS.has(inner) || /^(energy|star):(\d+|X)$/.test(inner))
      return match;
    if (/^\/?(font_size|thinky_dots|rainbow)(=\d+)?$/.test(inner)) return match;
    // Numeric vars → styled "X" (runtime-dynamic value)
    if (
      /^(Amount|Passive|Evoke|Damage Decrease|Damage Increase|EntrantNumber|CardCount)$/i.test(
        inner,
      )
    )
      return "[blue]X[/blue]";
    // Context-dependent names → strip
    if (
      /^(Owner Name|OwnerName|On Player|Applier|Covering|Is Multiplayer)$/i.test(
        inner,
      )
    )
      return "";
    // Dotted property access like [Applier Name.String Value] → strip
    if (inner.includes(".")) return "";
    // Any other capitalized bracket content → strip
    if (/^[A-Z]/.test(inner)) return "";
    return match;
  });
  // Clean up extra spaces
  text = text.replace(/  +/g, " ").trim();
  return text;
}
