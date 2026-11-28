import type { Locale } from "@/lib/locale";
import { getT } from "@/lib/i18n-server";

const WORKSHOP_URL =
  "https://steamcommunity.com/sharedfiles/filedetails/?id=3747536911";

const NEXUS_URL = "https://www.nexusmods.com/slaythespire2/mods/1272";

const SOURCES = [
  {
    name: "NexusMods",
    status: "mod_source_nexus_status",
    href: NEXUS_URL,
    action: "Download on NexusMods",
    primary: true,
  },
  {
    name: "Steam Workshop",
    status: "mod_source_workshop_status",
    href: WORKSHOP_URL,
    action: "Subscribe on the Steam Workshop",
    primary: false,
  },
];

const ACTION_BASE =
  "inline-flex min-h-11 items-center justify-center rounded-lg px-5 py-2.5 font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent-gold)]";
const ACTION_PRIMARY =
  "bg-[var(--accent-gold)] text-[var(--bg-primary)] transition-opacity hover:opacity-90";
const ACTION_SECONDARY =
  "border border-[var(--border-subtle)] text-[var(--text-primary)] transition-colors hover:border-[var(--accent-gold)]";

const FEATURES = [
  "Automatic run uploads: finish a run and it lands on your profile and the leaderboards on its own, no files to drag",
  "A post-run card in game: the community archetype your deck matched, its win rate, and how your seed stacks up against everyone else who played it",
  "Community pick tips: ancient offers show how often players take each relic when it's offered",
  "Your battles feed the community stats: damage dealt and encounter outcomes flow into the site's aggregates",
  "A route planner for reading the map before you commit to a path",
];

const STEPS = [
  "Subscribe on the Steam Workshop and Steam downloads the mod on its own",
  "Enable the mod from the game's mods menu and restart",
  "Play. Runs upload automatically, and signing in with Steam on the site links them to your profile",
];

export default async function ModBody({ lang }: { lang: Locale }) {
  const t = await getT(lang);
  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">Spire Codex</span>{" "}
        <span className="text-[var(--text-primary)]">{t("Steam Mod")}</span>
      </h1>
      <p className="max-w-[70ch] text-[var(--text-secondary)] text-lg leading-relaxed mb-12">
        {t(
          "The official Slay the Spire 2 mod, installed straight from the Steam Workshop. It uploads your runs as you play, shows you what the community picks, and brings the post-run insights into the game itself.",
        )}
      </p>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("Get the mod")}
        </h2>
        <h3 className="font-semibold text-[var(--text-primary)] mb-1">
          {t("Steam Workshop updates are delayed")}
        </h3>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed mb-5">
          {t("mod_workshop_review_notice")}
        </p>
        <ul className="border-y border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
          {SOURCES.map((source) => (
            <li
              key={source.name}
              className="flex flex-col gap-3 py-4 sm:flex-row sm:items-center sm:justify-between sm:gap-6"
            >
              <div>
                <p className="font-semibold text-[var(--text-primary)]">
                  {source.name}
                </p>
                <p className="text-sm text-[var(--text-secondary)]">
                  {t(source.status)}
                </p>
              </div>
              <a
                href={source.href}
                target="_blank"
                rel="noopener noreferrer"
                className={`${ACTION_BASE} shrink-0 ${source.primary ? ACTION_PRIMARY : ACTION_SECONDARY}`}
              >
                {t(source.action)}
              </a>
            </li>
          ))}
        </ul>
        <p className="mt-3 text-sm text-[var(--text-muted)]">
          {t(
            "Free, open, and you can unsubscribe from the Workshop at any time.",
          )}
        </p>
      </section>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("What you get")}
        </h2>
        <ul className="max-w-[70ch] list-disc space-y-2.5 pl-5 text-[var(--text-secondary)] leading-relaxed marker:text-[var(--accent-gold)]">
          {FEATURES.map((item) => (
            <li key={item}>{t(item)}</li>
          ))}
        </ul>
      </section>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("How to install")}
        </h2>
        <ol className="max-w-[70ch] space-y-3 text-[var(--text-secondary)] leading-relaxed">
          {STEPS.map((step, i) => (
            <li key={step} className="flex gap-4">
              <span className="w-5 shrink-0 font-bold tabular-nums text-[var(--accent-gold)]">
                {i + 1}.
              </span>
              <span>{t(step)}</span>
            </li>
          ))}
        </ol>
      </section>

      <section>
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("Mod or overlay?")}
        </h2>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed">
          {t(
            "The mod runs inside the game itself, no external apps, and is the easiest way to contribute runs and see community insights while playing. The Overwolf overlay is a separate companion for card and relic lookups on top of the game. They work fine together, and both are free.",
          )}
        </p>
      </section>
    </div>
  );
}
