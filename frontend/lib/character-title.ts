/** Up to this many names are all listed in a character page title. */
export const CHARACTER_TITLE_ALL = 6;
/** Longest run of names kept in the title when there are more than CHARACTER_TITLE_ALL. */
export const CHARACTER_TITLE_LIST_MAX = 60;

/**
 * The name list inside a characters `<title>`: every name while there are at
 * most six, otherwise as many whole names as fit, then "… +N" for the rest.
 * "+N" is used instead of a words-based count so no new UI string is needed.
 */
export function characterTitleList(names: string[]): string {
  if (names.length <= CHARACTER_TITLE_ALL) return names.join(", ");
  const shown: string[] = [];
  let length = 0;
  for (const name of names) {
    const next = shown.length === 0 ? name.length : length + 2 + name.length;
    if (next > CHARACTER_TITLE_LIST_MAX && shown.length > 0) break;
    shown.push(name);
    length = next;
  }
  const rest = names.length - shown.length;
  return rest > 0 ? `${shown.join(", ")} … +${rest}` : shown.join(", ");
}

/** `<title>` for the characters page: "<heading>: <names> | <site><suffix>". */
export function characterTitle(
  heading: string,
  names: string[],
  site: string,
  nativeSuffix: string,
): string {
  const list = characterTitleList(names);
  const head = list ? `${heading}: ${list}` : heading;
  return `${head} | ${site}${nativeSuffix}`;
}
