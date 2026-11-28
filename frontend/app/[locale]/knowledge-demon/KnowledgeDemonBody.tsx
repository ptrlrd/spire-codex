import type { Locale } from "@/lib/locale";
import { getT } from "@/lib/i18n-server";

const SLASH_COMMANDS = [
  {
    cmd: "/card <name>",
    desc: "Cost, type, rarity, damage, keywords, upgrade text",
  },
  { cmd: "/relic <name>", desc: "Rarity, pool, description, shop price" },
  {
    cmd: "/monster <name>",
    desc: "HP ranges, moves, innate powers, attack patterns",
  },
  { cmd: "/potion <name>", desc: "Rarity, pool, resolved description" },
  { cmd: "/character <name>", desc: "Starting deck, relics, HP, energy" },
  { cmd: "/event <name>", desc: "Multi-page choices and branching outcomes" },
  {
    cmd: "/power <name>",
    desc: "Buff / debuff descriptions and stack behavior",
  },
  {
    cmd: "/enchantment <name>",
    desc: "Card-type restrictions and stackability",
  },
  {
    cmd: "/lookup <query>",
    desc: "Cross-category fuzzy search across everything",
  },
  { cmd: "/meta", desc: "Live counts and patch info pulled from Spire Codex" },
];

const MODERATION = [
  "Warnings with escalation thresholds (mute, kick, ban)",
  "Automod for profile scanning and image spam detection",
  "Audit logging (message edits / deletes, joins / leaves, role changes)",
  "Forum moderation rules",
  "Welcome / leave messages",
  "Polls, suggestions, reminders, announcements",
];

const ACTION_BASE =
  "inline-flex min-h-11 items-center justify-center rounded-lg px-5 py-2.5 font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent-gold)]";
const ACTION_PRIMARY =
  "bg-[var(--accent-gold)] text-[var(--bg-primary)] transition-opacity hover:opacity-90";
const ACTION_SECONDARY =
  "border border-[var(--border-subtle)] text-[var(--text-primary)] transition-colors hover:border-[var(--accent-gold)]";

export default async function KnowledgeDemonBody({ lang }: { lang: Locale }) {
  const t = await getT(lang);
  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">Knowledge</span>{" "}
        <span className="text-[var(--text-primary)]">Demon</span>
      </h1>
      <p className="max-w-[70ch] text-[var(--text-secondary)] text-lg leading-relaxed mb-6">
        {t(
          "A Discord bot for Slay the Spire 2 communities, with slash-command lookups for every card, relic, monster, potion, and event in the game, plus a full moderation toolkit. Powered by the Spire Codex API, so the data stays current with every patch.",
        )}
      </p>

      <div className="flex flex-col gap-3 mb-14 sm:flex-row">
        <a
          href="https://discord.com/oauth2/authorize?client_id=1492232191546228886&permissions=1494984439878&scope=bot+applications.commands"
          target="_blank"
          rel="noopener noreferrer"
          className={`${ACTION_BASE} ${ACTION_PRIMARY}`}
        >
          {t("Invite to Server")}
        </a>
        <a
          href="https://bot.spire-codex.com/auth/login"
          target="_blank"
          rel="noopener noreferrer"
          className={`${ACTION_BASE} ${ACTION_SECONDARY}`}
        >
          {t("Knowledge Demon Dashboard")}
        </a>
      </div>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("Slay the Spire 2 lookups")}
        </h2>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed mb-5">
          {t(
            "Every command resolves through the public Spire Codex API, so a card looked up in Discord matches what you'd see on this site.",
          )}
        </p>
        <dl className="border-y border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
          {SLASH_COMMANDS.map((c) => (
            <div
              key={c.cmd}
              className="flex flex-col gap-1 py-3 sm:flex-row sm:items-baseline sm:gap-6"
            >
              <dt className="shrink-0 font-mono text-sm text-[var(--accent-gold)] sm:w-52">
                {c.cmd}
              </dt>
              <dd className="text-[var(--text-secondary)]">{t(c.desc)}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("Moderation")}
        </h2>
        <ul className="max-w-[70ch] list-disc space-y-2.5 pl-5 text-[var(--text-secondary)] leading-relaxed marker:text-[var(--accent-gold)]">
          {MODERATION.map((item) => (
            <li key={item}>{t(item)}</li>
          ))}
        </ul>
      </section>

      <section>
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("News feed")}
        </h2>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed">
          {t(
            "Polls RSS feeds you configure per guild and posts new entries to the channel of your choice. Add the Slay the Spire 2 Steam announcements feed (",
          )}
          <a
            href="https://store.steampowered.com/feeds/news/app/2868840/"
            target="_blank"
            rel="noopener noreferrer"
            className="text-[var(--accent-gold)] hover:underline break-all"
          >
            store.steampowered.com/feeds/news/app/2868840/
          </a>
          {t(") to get patch notes the moment Mega Crit ships them.")}
        </p>
      </section>
    </div>
  );
}
