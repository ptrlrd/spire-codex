/**
 * The parsed Russian descriptions keep only the first plural form, behind a
 * literal "plural(ru):" marker ("3 plural(ru):карту"). The raw template still
 * has all three, so the form that agrees with the number can be put back.
 */

const rules = new Intl.PluralRules("ru");

// A number (or X) just before the marker, with at most one word between
// ("3 [gold]улучшенных[/gold] "), or directly after the first form.
const NUMBER_BEFORE =
  /(?<![\p{L}\d])(\d+|X)%?(?:\[\/?\w+\]|\s)*(?:\p{L}+(?:\[\/?\w+\]|\s)+)?$/u;
const NUMBER_DIRECTLY_BEFORE = /(?<![\p{L}\d])(\d+|X)%?(?:\[\/?\w+\]|\s)*$/u;
const NUMBER_AFTER = /^(?:\[\/?\w+\]|\s)*(\d+|X)(?![\p{L}\d])/u;

function formFor(count: string, forms: string[]): string {
  if (count === "X") return forms[2];
  const rule = rules.select(Number(count));
  return forms[rule === "one" ? 0 : rule === "few" ? 1 : 2];
}

// Some forms repeat the number ("[blue]{}[/blue] карты").
const OWN_NUMBER = /^(?:\[\w+\])?\{\}(?:\[\/\w+\])?\s*/;

export function agreeRussianPlurals(text: string, raw: string): string {
  // A plural form may itself hold an upgrade switch; descriptions are unupgraded.
  const template = raw.replace(
    /\{IfUpgraded:show:[^{}|]*(?:\|([^{}]*))?\}/g,
    (_m, unupgraded?: string) => unupgraded ?? "",
  );
  let result = text;
  for (const [, list] of template.matchAll(
    /\{\w+:plural\(ru\):((?:[^{}]|\{\})*)\}/g,
  )) {
    const forms = list.split("|");
    if (forms.length !== 3) continue;
    const marked = `plural(ru):${forms[0]}`;
    const at = result.indexOf(marked);
    if (at < 0) continue;
    const before = result.slice(0, at);
    const after = result.slice(at + marked.length);
    // Forms that spell out their own number ("{} ходов") count something of
    // their own, so a number further back belongs to another noun.
    const selfNumbered = list.includes("{}");
    const preceding = before.match(
      selfNumbered ? NUMBER_DIRECTLY_BEFORE : NUMBER_BEFORE,
    )?.[1];
    const count =
      preceding ?? (selfNumbered ? undefined : after.match(NUMBER_AFTER)?.[1]);
    let form = count ? formFor(count, forms) : forms[0];
    if (preceding) form = form.replace(OWN_NUMBER, "");
    result = before + form.replaceAll("{}", count ?? "X") + after;
  }
  return result;
}
