// `node render.mjs --set=recap`: the year-in-review cards.
import { API, CDN, esc, getJson, num, pageHtml, screenshot, writeStats } from "./render.mjs";

const GOLD = "#e8b830";

// Each recap names the ?bracket= it reads. "a10" alone would also take in
// Blitz at its top Ascension (5), so the Ascension 10 card pins Standard.
const RECAPS = [
  {
    key: "all",
    bracket: "",
    title: "Every run",
    color: GOLD,
    scope: "All uploads: every mode and Ascension, solo and co-op.",
    record: "Biggest deck, Standard runs",
  },
  {
    key: "a10",
    bracket: "standard:a10",
    title: "Ascension 10",
    color: GOLD,
    scope: "Uploads: Standard mode, Ascension 10, solo and co-op.",
    record: "Biggest deck",
  },
  {
    key: "dread",
    bracket: "dread",
    title: "Dread",
    color: "#45cfd8",
    scope: "Uploads: all Dread mode runs, solo and co-op.",
    record: "Biggest deck",
  },
  {
    key: "blitz",
    bracket: "blitz",
    title: "Blitz",
    color: "#34d399",
    scope: "Uploads: all Blitz mode runs, every Ascension, solo and co-op.",
  },
];

const pct1 = (part, whole) => `${((part / whole) * 100).toFixed(1)}%`;

/** "2027-01-02 00:20:21.689000" (UTC) to "Jan 2, 2027 00:20 UTC". */
export function through(dataThrough) {
  const d = new Date(`${String(dataThrough).replace(" ", "T").slice(0, 19)}Z`);
  if (Number.isNaN(d.getTime())) throw new Error(`bad data_through: ${dataThrough}`);
  const date = d.toLocaleDateString("en-US", {
    timeZone: "UTC",
    month: "short",
    day: "numeric",
    year: "numeric",
  });
  return `${date} ${d.toISOString().slice(11, 16)} UTC`;
}

/** The monster whose art stands for an encounter: its namesake, else its first monster. */
export function encounterMonster(encounterId, monsters) {
  const base = encounterId.replace(/_(ELITE|BOSS|NORMAL|WEAK)$/, "");
  const ids = new Set(monsters.map((m) => m.id));
  return [base, `${base}_SEGMENT`].find((id) => ids.has(id)) || "";
}

/** Card rows by times taken from a card reward. Upgraded rows carry no offers. */
export function mostPicked(rows, limit) {
  return rows
    .filter((r) => !r.upgraded && r.picked > 0)
    .sort((a, b) => b.picked - a.picked)
    .slice(0, limit);
}

async function artUrl(imageUrl) {
  if (!imageUrl) throw new Error("missing image_url");
  const url = `${CDN}${imageUrl.replace("/static/images/", "/")}`;
  const res = await fetch(url, {
    method: "HEAD",
    headers: { "User-Agent": "spire-codex-stat-cards" },
  });
  if (!res.ok) throw new Error(`${url} returned ${res.status}`);
  return url;
}

// The Fool's cards are only in the beta catalog so far, so fall back to it.
const getCard = (id) =>
  getJson(`${API}/api/cards/${id}`).catch(() => getJson(`${API}/api/cards/${id}?channel=beta`));

const cardArt = async (id) => artUrl((await getCard(id)).image_url);

// The Kaiser Crab fight is two claws in the catalog; the CDN also has the whole crab.
const ENCOUNTER_ART = { KAISER_CRAB_BOSS: "/static/images/monsters/kaiser_crab.webp" };

let monsterList;
async function encounterArt(id) {
  if (ENCOUNTER_ART[id]) return artUrl(ENCOUNTER_ART[id]);
  monsterList ??= await getJson(`${API}/api/monsters`);
  let monsterId = encounterMonster(id, monsterList);
  if (!monsterId) {
    monsterId = (await getJson(`${API}/api/encounters/${id}`)).monsters?.[0]?.id;
  }
  return artUrl(monsterList.find((m) => m.id === monsterId)?.image_url);
}

const bg = (url) => `background-image:url('${esc(url)}')`;

const HEAD_CSS = (color) => `
h1{margin-top:26px;font-size:60px;line-height:1.04;font-weight:700;color:${color};letter-spacing:-.01em}
.sub{margin-top:10px;font-size:25px;line-height:1.3;color:#bfc4ca}
.box{background:#132028;border:1px solid #1e3040;border-radius:14px}
.foot{padding-top:12px}
.foot span{white-space:pre-line}`;

const tag = "Slay the Spire 2 · 2026";
const head = (title, sub) => `<h1>${esc(title)}</h1>\n<p class="sub">${esc(sub)}</p>`;

/** The card making up most of a deck, as "2,179 of them Big Bang". */
async function recordNote(runHash) {
  const run = await getJson(`${API}/api/runs/shared/${runHash}`);
  const counts = {};
  for (const card of run.players.flatMap((p) => p.deck || [])) {
    counts[card.id] = (counts[card.id] || 0) + 1;
  }
  const [id, count] = Object.entries(counts).sort((a, b) => b[1] - a[1])[0];
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  if (count * 2 <= total) return "";
  return `${num(count)} of them ${(await getCard(id.replace("CARD.", ""))).name}`;
}

async function recapCard(recap) {
  const query = recap.bracket ? `?bracket=${encodeURIComponent(recap.bracket)}` : "";
  const data = await getJson(`${API}/api/runs/community-stats${query}`);
  const characters = data.by_character
    .filter((c) => c.runs)
    .map((c) => ({ ...c, name: c.name.replace(/^The /, ""), rate: c.wins / c.runs }))
    .sort((a, b) => b.rate - a.rate);
  const best = characters[0].rate;
  const killer = data.deaths.encounters[0];
  const killerArt = await encounterArt(killer.id);

  // Blitz decks stay small, so its second tile is the Hopper's favourite there.
  let second;
  if (recap.record) {
    const { size, run_hash } = data.records.biggest_deck;
    second = { label: recap.record, value: `${num(size)} cards`, note: await recordNote(run_hash) };
  } else {
    const stolen = data.hopper_stolen[0];
    second = {
      label: "Thieving Hopper's top steal",
      value: stolen.name,
      note: `${num(stolen.count)} times`,
      art: await cardArt(stolen.id),
    };
  }

  const stats = [
    ["Runs", num(data.total_runs)],
    ["Wins", num(data.total_wins)],
    ["Win rate", pct1(data.total_wins, data.total_runs)],
  ];
  const rows = await Promise.all(
    characters.map(async (c) => {
      const art = await artUrl(`/static/images/backgrounds/char_select_${c.id}.webp`);
      return `<div class="row box"><div class="art" style="${bg(art)}"></div>
<span class="name">${esc(c.name)}</span>
<span class="bar"><i style="width:${((c.rate / best) * 100).toFixed(1)}%;background:${recap.color}"></i></span>
<span class="count">${num(c.wins)} / ${num(c.runs)}</span>
<span class="pct" style="color:${recap.color}">${pct1(c.wins, c.runs)}</span></div>`;
    }),
  );
  const tile = (t, art, contain) => `<div class="tile box">
${art ? `<div class="pic${contain ? " contain" : ""}" style="${bg(art)}"></div>` : ""}
<div><small>${esc(t.label)}</small><b>${esc(t.value)}</b>${t.note ? `<em>${esc(t.note)}</em>` : ""}</div></div>`;

  const css = `${HEAD_CSS(recap.color)}
.stats{margin-top:20px;display:grid;grid-template-columns:1.15fr 1.15fr .9fr;gap:12px}
.stat{padding:14px 20px 12px}
.stat small,.tile small{display:block;font-size:20px;color:#b1b7be}
.stat b{display:block;margin-top:4px;font-size:52px;line-height:1.05;font-variant-numeric:tabular-nums}
.colhead{margin:18px 4px 8px;display:flex;justify-content:space-between;font-size:19px;color:#b1b7be}
.rows{display:flex;flex-direction:column;gap:7px}
.row{position:relative;height:62px;overflow:hidden;display:flex;align-items:center;padding-right:22px;gap:20px}
.art{width:150px;height:100%;flex:none;background-size:cover;background-position:center 20%;-webkit-mask-image:linear-gradient(90deg,#000 55%,transparent)}
.name{width:200px;flex:none;font-size:30px;font-weight:700}
.bar{flex:1;height:10px;border-radius:5px;background:#0a1118;overflow:hidden}
.bar i{display:block;height:100%;border-radius:5px}
.count{width:190px;flex:none;text-align:right;font-size:19px;color:#b1b7be;font-variant-numeric:tabular-nums}
.pct{width:108px;flex:none;text-align:right;font-size:33px;font-weight:700;font-variant-numeric:tabular-nums}
.tiles{margin-top:16px;display:grid;grid-template-columns:1.2fr 1fr;gap:12px}
.tile{height:120px;display:flex;align-items:center;gap:16px;padding:0 20px;overflow:hidden}
.tile b{display:block;font-size:31px;line-height:1.15;color:${recap.color}}
.tile em{display:block;font-style:normal;font-size:19px;color:#b1b7be}
.pic{width:104px;height:104px;flex:none;border-radius:10px;background-size:cover;background-position:center}
.pic.contain{background-size:contain;background-repeat:no-repeat}`;

  const sub = `${characters[0].name} had the best win rate. ${num(data.total_abandoned)} runs were abandoned.`;
  const body = `${head(`2026 recap: ${recap.title}`, sub)}
<div class="stats">${stats.map(([k, v]) => `<div class="stat box"><small>${k}</small><b>${v}</b></div>`).join("")}</div>
<div class="colhead"><span>Win rate by character</span><span>wins / runs</span></div>
<div class="rows">${rows.join("\n")}</div>
<div class="tiles">
${tile(
  {
    label: "Ended the most runs",
    value: killer.name,
    note: `${num(killer.count)} runs`,
  },
  killerArt,
  true,
)}
${tile(second, second.art, false)}
</div>`;

  const bracketName = recap.bracket || "none (all runs)";
  const foot = `${recap.scope}\nAbandons count as not won. Data through ${through(data.data_through)}.`;
  const file = `recap-${recap.key}.png`;
  const row = (metric, name, value, extra = {}) => ({
    card: file,
    bracket: bracketName,
    metric,
    name,
    value,
    runs: "",
    wins: "",
    data_through: data.data_through,
    ...extra,
  });
  return {
    file,
    html: pageHtml({ tag, foot, css, body }),
    stats: [
      row("runs", recap.title, data.total_runs),
      row("wins", recap.title, data.total_wins),
      row("abandoned", recap.title, data.total_abandoned),
      row("win_rate_pct", recap.title, pct1(data.total_wins, data.total_runs)),
      ...characters.map((c) =>
        row("character_win_rate_pct", c.name, pct1(c.wins, c.runs), {
          runs: c.runs,
          wins: c.wins,
        }),
      ),
      row("runs_ended_by_encounter", killer.name, killer.count),
      recap.record
        ? row(
            "biggest_deck_cards",
            data.records.biggest_deck.run_hash,
            data.records.biggest_deck.size,
          )
        : row("hopper_stolen", second.value, data.hopper_stolen[0].count),
    ],
  };
}

async function killerCard() {
  const data = await getJson(`${API}/api/runs/community-stats`);
  const [top, ...rest] = data.deaths.encounters.slice(0, 6);
  const art = await encounterArt(top.id);
  const rows = await Promise.all(
    rest.map(async (e, i) => {
      const pic = await encounterArt(e.id);
      return `<div class="row box"><span class="rank">${i + 2}</span><div class="pic" style="${bg(pic)}${e.id === "KAISER_CRAB_BOSS" ? ";background-size:auto 150%" : ""}"></div>
<span class="name">${esc(e.name)}</span><span class="count">${num(e.count)}</span><span class="share">${e.pct.toFixed(1)}%</span></div>`;
    }),
  );
  const css = `${HEAD_CSS(GOLD)}
.hero{margin-top:18px;height:330px;display:flex;align-items:center;overflow:hidden}
.hero .art{width:580px;height:100%;flex:none;background-size:100%;background-repeat:no-repeat;background-position:center}
.hero .fig{flex:1;text-align:right;padding-right:36px}
.hero b{display:block;font-size:92px;line-height:1;color:${GOLD};font-variant-numeric:tabular-nums}
.hero small{display:block;margin-top:8px;font-size:25px;line-height:1.35;color:#bfc4ca}
.rows{margin-top:14px;display:flex;flex-direction:column;gap:8px}
.row{height:68px;display:flex;align-items:center;gap:18px;padding:0 24px}
.rank{width:26px;font-size:26px;color:#b1b7be}
.pic{width:96px;height:62px;flex:none;border-radius:10px;background-color:rgba(224,221,216,.16);background-size:contain;background-repeat:no-repeat;background-position:center}
.name{flex:1;font-size:31px;font-weight:700}
.count{font-size:31px;font-weight:700;font-variant-numeric:tabular-nums}
.share{width:76px;text-align:right;font-size:23px;color:#b1b7be}
h1{font-size:52px}`;
  const body = `${head(
    `${top.name} ended the most runs`,
    `The deadliest fight of 2026, only ${num(top.count - rest[0].count)} runs ahead of ${rest[0].name}.`,
  )}
<div class="hero box"><div class="art" style="${bg(art)}"></div>
<div class="fig"><b>${num(top.count)}</b><small>runs ended here<br>${top.pct.toFixed(1)}% of all combat deaths</small></div></div>
<div class="rows">${rows.join("\n")}</div>`;
  const file = "recap-deadliest.png";
  return {
    file,
    html: pageHtml({
      tag,
      foot: `All runs uploaded to Spire Codex, every mode. Percentages are shares of runs lost in a fight. Data through ${through(data.data_through)}.`,
      css,
      body,
    }),
    stats: [top, ...rest].map((e) => ({
      card: file,
      bracket: "none (all runs)",
      metric: "runs_ended_by_encounter",
      name: e.name,
      value: e.count,
      runs: data.total_runs,
      wins: "",
      data_through: data.data_through,
    })),
  };
}

// The shared layout of the two card cards: big art and figure, then the runners-up.
async function cardCard({ file, title, sub, figure, caption, rows, foot, inset }) {
  const art = await cardArt(rows[0].id);
  const max = rows[0].count;
  const list = await Promise.all(
    rows.slice(1).map(async (r, i) => {
      const pic = await cardArt(r.id);
      return `<div class="row box"><span class="rank">${i + 2}</span><div class="pic" style="${bg(pic)}"></div>
<span class="name">${esc(r.name)}</span><span class="bar"><i style="width:${((r.count / max) * 100).toFixed(1)}%"></i></span>
<span class="count">${num(r.count)}</span></div>`;
    }),
  );
  const css = `${HEAD_CSS(GOLD)}
.hero{margin-top:18px;height:350px;display:flex;align-items:center;overflow:hidden}
.hero .art{width:460px;height:100%;flex:none;background-size:cover;background-position:center}
.hero .fig{flex:1;text-align:center;padding:0 20px}
.hero b{display:block;font-size:90px;line-height:1;color:${GOLD};font-variant-numeric:tabular-nums}
.hero small{display:block;margin-top:10px;font-size:25px;line-height:1.35;color:#bfc4ca}
.hopper{height:130px;margin-bottom:8px;background-size:contain;background-repeat:no-repeat;background-position:center}
.rows{margin-top:14px;display:flex;flex-direction:column;gap:8px}
.row{height:64px;display:flex;align-items:center;gap:18px;padding:0 24px 0 20px}
.rank{width:24px;font-size:26px;color:#b1b7be}
.pic{width:72px;height:50px;flex:none;border-radius:8px;background-size:cover;background-position:center}
.name{width:260px;flex:none;font-size:29px;font-weight:700;white-space:nowrap}
.bar{flex:1;height:10px;border-radius:5px;background:#0a1118;overflow:hidden}
.bar i{display:block;height:100%;border-radius:5px;background:${GOLD}}
.count{width:130px;text-align:right;font-size:29px;font-weight:700;font-variant-numeric:tabular-nums}`;
  const body = `${head(title, sub)}
<div class="hero box"><div class="art" style="${bg(art)}"></div>
<div class="fig">${inset ? `<div class="hopper" style="${bg(inset)}"></div>` : ""}<b>${figure}</b><small>${caption}</small></div></div>
<div class="rows">${list.join("\n")}</div>`;
  return { file, html: pageHtml({ tag, foot, css, body }) };
}

async function pickedCard() {
  const data = await getJson(`${API}/api/runs/metrics/cards`);
  const picked = mostPicked(data.rows, 6);
  const rows = await Promise.all(
    picked.map(async (r) => ({
      id: r.id,
      count: r.picked,
      name: (await getCard(r.id)).name,
      offered: r.offered,
      pickRate: r.pick_rate,
    })),
  );
  const [top, second] = rows;
  const file = "recap-most-picked.png";
  const card = await cardCard({
    file,
    title: `${top.name} was the most picked card`,
    sub: `Taken from card rewards more than any other card, ahead of ${second.name}.`,
    figure: num(top.count),
    caption: `times picked<br>taken ${top.pickRate}% of the time it was offered`,
    rows,
    foot: `Card reward picks, not plays (run files don't record plays). All runs on Spire Codex, short early abandons left out. Data through ${through(data.data_through)}.`,
  });
  return {
    ...card,
    stats: rows.map((r) => ({
      card: file,
      bracket: "none (all runs)",
      metric: "times_picked_from_card_rewards",
      name: r.name,
      value: r.count,
      offered: r.offered,
      pick_rate: r.pickRate,
      runs: data.total_runs,
      wins: "",
      data_through: data.data_through,
    })),
  };
}

async function stolenCard() {
  const data = await getJson(`${API}/api/runs/community-stats`);
  const rows = data.hopper_stolen.slice(0, 6);
  const [top, second] = rows;
  const file = "recap-most-stolen.png";
  const card = await cardCard({
    file,
    title: `${top.name} was stolen the most`,
    sub: `The Thieving Hopper's favorite card of 2026, ${num(top.count - second.count)} ahead of ${second.name}.`,
    figure: num(top.count),
    caption: "times taken by<br>the Thieving Hopper",
    rows,
    inset: await encounterArt("THIEVING_HOPPER"),
    foot: `All runs uploaded to Spire Codex, every mode. Data through ${through(data.data_through)}.`,
  });
  return {
    ...card,
    stats: rows.map((r) => ({
      card: file,
      bracket: "none (all runs)",
      metric: "hopper_stolen",
      name: r.name,
      value: r.count,
      runs: data.total_runs,
      wins: "",
      data_through: data.data_through,
    })),
  };
}

export async function renderRecap() {
  const cards = [];
  for (const recap of RECAPS) cards.push(await recapCard(recap));
  cards.push(await killerCard(), await pickedCard(), await stolenCard());
  await screenshot(cards);

  const flat = cards.flatMap((c) => c.stats);
  const columns = [
    "card",
    "bracket",
    "metric",
    "name",
    "value",
    "runs",
    "wins",
    "offered",
    "pick_rate",
    "data_through",
  ];
  const table = [
    "| Card | Bracket | Metric | Name | Value | Wins | Runs |",
    "|---|---|---|---|---|---|---|",
    ...flat.map(
      (r) =>
        `| ${r.card} | ${r.bracket} | ${r.metric} | ${r.name} | ${r.value} | ${r.wins} | ${r.runs} |`,
    ),
  ].join("\n");
  await writeStats(
    flat.map((r) => ({ offered: "", pick_rate: "", ...r })),
    columns,
    table,
  );
}
