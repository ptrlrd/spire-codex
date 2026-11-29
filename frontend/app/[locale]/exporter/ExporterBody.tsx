import type { Locale } from "@/lib/locale";
import { getT } from "@/lib/i18n-server";

const WORKSHOP_URL =
  "https://steamcommunity.com/sharedfiles/filedetails/?id=3776092288";

const EXPORTS = [
  "Cards: every card at every upgrade level, plus beta art variants, per-language card text, the enchant and affliction attachment matrix, and the card frame template pieces",
  "Ancient cards: animated, 10 flame frames per card, same as the site",
  "Characters and monsters: high-res Spine renders, including skin variants",
  "Character form VFX: stills plus real-time animated frame sequences (needs a game build with forms, v0.110+)",
  "Animation frames: per-frame PNGs for creature animations",
  "Relics and potions",
  "Backgrounds: fully composited scenes like the character select",
  "Full texture dump: everything in the game files plus the atlases",
];

const STEPS = [
  "Subscribe on the Steam Workshop and Steam downloads the mod on its own",
  "Click Spire Codex Exporter on the game's main menu, tick what you want, and pick an output folder",
  "Hit Extract. Animated exports write a manifest.json with the measured frame rate, so you can turn the frames into webp or gif with your own tooling",
];

const NOTES = [
  "The big exports (attachment matrix, animation frames, texture dump) take a while and use a lot of disk. The defaults are the sane set.",
  "All exported art belongs to MegaCrit. Exports are for personal use, wikis, and community content.",
  "It runs entirely on your machine and touches nothing online. No dependencies, no gameplay changes.",
];

const ACTION_BASE =
  "inline-flex min-h-11 items-center justify-center rounded-lg px-5 py-2.5 font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent-gold)]";
const ACTION_PRIMARY =
  "bg-[var(--accent-gold)] text-[var(--bg-primary)] transition-opacity hover:opacity-90";

export default async function ExporterBody({ lang }: { lang: Locale }) {
  const t = await getT(lang);
  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">Spire Codex</span>{" "}
        <span className="text-[var(--text-primary)]">Exporter</span>
      </h1>
      <p className="max-w-[70ch] text-[var(--text-secondary)] text-lg leading-relaxed mb-3">
        {t(
          "The tool that generates every image on Spire Codex, released so anyone can use it. It renders the game's art straight out of the running engine and saves full-quality PNGs drawn by the game itself, not unpacked or datamined files.",
        )}
      </p>
      <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed mb-6">
        {t(
          "Useful for wikis, content creators, thumbnail makers, and anyone who wants clean renders of the game's art.",
        )}
      </p>
      <a
        href={WORKSHOP_URL}
        target="_blank"
        rel="noopener noreferrer"
        className={`${ACTION_BASE} ${ACTION_PRIMARY}`}
      >
        {t("Subscribe on the Steam Workshop")}
      </a>
      <p className="mt-3 mb-14 text-sm text-[var(--text-muted)]">
        {t(
          "Free, open, and you can unsubscribe from the Workshop at any time.",
        )}
      </p>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("What it exports")}
        </h2>
        <ul className="max-w-[70ch] list-disc space-y-2.5 pl-5 text-[var(--text-secondary)] leading-relaxed marker:text-[var(--accent-gold)]">
          {EXPORTS.map((item) => (
            <li key={item}>{t(item)}</li>
          ))}
        </ul>
      </section>

      <section className="mb-14">
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("How to use it")}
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
          {t("Good to know")}
        </h2>
        <ul className="max-w-[70ch] list-disc space-y-2.5 pl-5 text-[var(--text-secondary)] leading-relaxed marker:text-[var(--accent-gold)]">
          {NOTES.map((item) => (
            <li key={item}>{t(item)}</li>
          ))}
        </ul>
      </section>
    </div>
  );
}
