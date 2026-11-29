import type { Locale } from "@/lib/locale";
import { getT } from "@/lib/i18n-server";

const OVERWOLF_STORE_URL = "https://www.overwolf.com/app/ptrlrd-spire_codex";

const FEATURES = [
  "In-game lookup for cards, relics, potions, monsters, events, and powers, all backed by the live Spire Codex API, so the data matches every patch",
  "Live run tracker reads current_run.save and updates a few times per minute as you move between rooms",
  "Quick-peek window (Ctrl+Space), instant search without leaving the game",
  "Off-game desktop window so you can browse the codex between runs without alt-tabbing",
];

const HOTKEYS: { combo: string; action: string }[] = [
  { combo: "Shift + F9", action: "Show / hide the overlay" },
  { combo: "Ctrl + Space", action: "Open the quick-peek lookup" },
  {
    combo: "F8",
    action: "Toggle click-through (move mouse through the overlay)",
  },
  { combo: "Shift + F10", action: "Show / hide the desktop window" },
  { combo: "Shift + F1", action: "Show / hide the hotkey reminder" },
];

const ACTION_BASE =
  "inline-flex min-h-11 items-center justify-center rounded-lg px-5 py-2.5 font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent-gold)]";
const ACTION_PRIMARY =
  "bg-[var(--accent-gold)] text-[var(--bg-primary)] transition-opacity hover:opacity-90";

export default async function OverlayBody({ lang }: { lang: Locale }) {
  const t = await getT(lang);
  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <h1 className="text-3xl font-bold mb-2">
        <span className="text-[var(--accent-gold)]">Spire Codex</span>{" "}
        <span className="text-[var(--text-primary)]">{t("Overlay")}</span>
      </h1>
      <p className="max-w-[70ch] text-[var(--text-secondary)] text-lg leading-relaxed mb-6">
        {t(
          "The official Overwolf companion app for Slay the Spire 2. Card, relic, monster, and event lookups without leaving the game, plus a live run tracker that reads your save file as you play.",
        )}
      </p>
      <a
        href={OVERWOLF_STORE_URL}
        target="_blank"
        rel="noopener noreferrer"
        className={`${ACTION_BASE} ${ACTION_PRIMARY}`}
      >
        {t("Download on Overwolf")}
      </a>
      <p className="mt-3 mb-14 text-sm text-[var(--text-muted)]">
        {t("Free, opt-in, and you can uninstall it from Overwolf at any time.")}
      </p>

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
          {t("Default hotkeys")}
        </h2>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed mb-5">
          {t(
            "All hotkeys are rebindable from Overwolf → Settings → Hotkeys if any of these conflict with your binds.",
          )}
        </p>
        <dl className="border-y border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
          {HOTKEYS.map((h) => (
            <div
              key={h.combo}
              className="flex flex-col gap-1 py-3 sm:flex-row sm:items-baseline sm:gap-6"
            >
              <dt className="shrink-0 font-mono text-sm text-[var(--accent-gold)] sm:w-40">
                {h.combo}
              </dt>
              <dd className="text-[var(--text-secondary)]">{t(h.action)}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section>
        <h2 className="text-2xl font-semibold text-[var(--accent-gold)] mb-4">
          {t("About Overwolf")}
        </h2>
        <p className="max-w-[70ch] text-[var(--text-secondary)] leading-relaxed">
          {t(
            "Overwolf is a sandbox for in-game overlays trusted by millions of players across League of Legends, Minecraft, World of Warcraft and more. The platform handles sign-in, updates, and game-event APIs so companion apps stay safe and unobtrusive, no DLL injection, no risk of bans. Install Overwolf once and you can launch Spire Codex Overlay (and any other companion app you like) the next time you start the game.",
          )}
        </p>
      </section>
    </div>
  );
}
