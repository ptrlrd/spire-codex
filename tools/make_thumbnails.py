#!/usr/bin/env python3
"""Build small webp thumbnails of card, relic and monster art for the CDN.

The site draws this art in 16 to 64 px chips, so every source image is
scaled to fit a 128 px box (64 px at 2x density), keeping aspect ratio and
transparency. Sources are read from R2 with the existing aws profile, and
results land in a local folder. Nothing is uploaded: the upload command is
printed at the end for a person to run.

Layout mirrors the bucket under thumbs/, always as .webp:

    cards/bash.webp                 -> thumbs/cards/bash.webp
    relics/akabeko.png              -> thumbs/relics/akabeko.webp
    beta/v0.114.0/cards/bash.webp   -> thumbs/beta/v0.114.0/cards/bash.webp

Usage:
  python3 tools/make_thumbnails.py --out /mnt/e/thumbs-build
  python3 tools/make_thumbnails.py --out /mnt/e/thumbs-sample \\
      --limit cards=30 --limit relics=30 --limit monsters=10
  python3 tools/make_thumbnails.py --out /mnt/e/thumbs-build --beta-version v0.114.0
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

BUCKET = "spire-codex"
ENDPOINT = "https://468b7c5ddc132dda4c2ac43391f06dfb.r2.cloudflarestorage.com"
PROFILE = "r2"
CATEGORIES = ("cards", "relics", "monsters")
EXTENSIONS = (".webp", ".png")
REPO_ROOT = Path(__file__).resolve().parent.parent


def aws(*args: str) -> str:
    result = subprocess.run(
        ["aws", "--profile", PROFILE, *args, "--endpoint-url", ENDPOINT],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"aws {args[0]} {args[1]} failed: {result.stderr.strip()}")
    return result.stdout


def list_keys(prefix: str) -> dict[str, int]:
    keys: dict[str, int] = {}
    out = aws("s3", "ls", f"s3://{BUCKET}/{prefix}", "--recursive")
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[3].lower().endswith(EXTENSIONS):
            keys[parts[3]] = int(parts[2])
    return keys


def newest_beta_version() -> str | None:
    versions = re.findall(r"PRE (v[\d.]+)/", aws("s3", "ls", f"s3://{BUCKET}/beta/"))
    versions.sort(key=lambda v: tuple(int(n) for n in v[1:].split(".")))
    return versions[-1] if versions else None


def pick_sources(keys: dict[str, int]) -> dict[str, int]:
    """One source per stem, preferring the webp copy over the png."""
    chosen: dict[str, str] = {}
    for key in sorted(keys):
        stem, ext = key.rsplit(".", 1)
        if stem not in chosen or ext.lower() == "webp":
            chosen[stem] = key
    return {key: keys[key] for key in sorted(chosen.values())}


def download(key: str, dest: Path, size: int) -> None:
    if dest.exists() and dest.stat().st_size == size:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    aws("s3", "cp", f"s3://{BUCKET}/{key}", str(dest), "--only-show-errors")


def make_thumb(src: Path, dest: Path, box: int, quality: int) -> tuple[int, int]:
    with Image.open(src) as img:
        img.seek(0)
        frame = img.convert(
            "RGBA" if "A" in img.getbands() or img.mode == "P" else "RGB"
        )
    frame.thumbnail((box, box), Image.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    frame.save(dest, "WEBP", quality=quality, method=6)
    return frame.size


def parse_limits(values: list[str]) -> dict[str, int]:
    limits: dict[str, int] = {}
    for value in values:
        name, _, count = value.partition("=")
        if name not in CATEGORIES or not count.isdigit():
            raise SystemExit(f"--limit wants <category>=<count>, got {value!r}")
        limits[name] = int(count)
    return limits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="local output folder")
    parser.add_argument("--box", type=int, default=128, help="longest side in px")
    parser.add_argument("--quality", type=int, default=82)
    parser.add_argument("--beta-version", help="beta tree to cover, default newest")
    parser.add_argument("--no-beta", action="store_true", help="main copy only")
    parser.add_argument(
        "--limit",
        action="append",
        default=[],
        metavar="CATEGORY=N",
        help="only the first N sources of a category per copy, for a sample run",
    )
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()

    out = args.out.resolve()
    if out == REPO_ROOT or REPO_ROOT in out.parents:
        raise SystemExit("--out must be outside the repo, images never go in git")
    limits = parse_limits(args.limit)

    prefixes = [f"{cat}/" for cat in CATEGORIES]
    if not args.no_beta:
        beta = args.beta_version or newest_beta_version()
        if beta:
            prefixes += [f"beta/{beta}/{cat}/" for cat in CATEGORIES]
            print(f"beta tree: beta/{beta}/")

    jobs: list[tuple[str, int, str]] = []
    for prefix in prefixes:
        category = prefix.rstrip("/").rsplit("/", 1)[-1]
        sources = pick_sources(list_keys(prefix))
        if category in limits:
            direct = [k for k in sources if "/" not in k[len(prefix) :]]
            sources = {k: sources[k] for k in direct[: limits[category]]}
        jobs += [(key, size, prefix) for key, size in sources.items()]
        print(f"{prefix:<28} {len(sources):>5} sources")

    src_root = out / "src"
    thumb_root = out / "thumbs"

    def run(job: tuple[str, int, str]) -> tuple[str, int, int, tuple[int, int]]:
        key, size, prefix = job
        src = src_root / key
        download(key, src, size)
        dest = thumb_root / (key.rsplit(".", 1)[0] + ".webp")
        dims = make_thumb(src, dest, args.box, args.quality)
        return prefix, size, dest.stat().st_size, dims

    totals: dict[str, list[int]] = {}
    failed = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [(job, pool.submit(run, job)) for job in jobs]
        for job, future in futures:
            try:
                prefix, before, after, _ = future.result()
            except Exception as exc:
                failed += 1
                print(f"FAILED {job[0]}: {exc}", file=sys.stderr)
                continue
            row = totals.setdefault(prefix, [0, 0, 0])
            row[0] += 1
            row[1] += before
            row[2] += after

    print()
    print(
        f"{'prefix':<28} {'files':>6} {'source KB':>10} {'thumb KB':>9} {'avg thumb':>10}"
    )
    for prefix, (count, before, after) in totals.items():
        print(
            f"{prefix:<28} {count:>6} {before / 1024:>10.0f} {after / 1024:>9.0f}"
            f" {after / count / 1024:>8.1f} KB"
        )
    count = sum(r[0] for r in totals.values())
    before = sum(r[1] for r in totals.values())
    after = sum(r[2] for r in totals.values())
    if count:
        print(f"{'total':<28} {count:>6} {before / 1024:>10.0f} {after / 1024:>9.0f}")
    print()
    print(f"thumbnails written to {thumb_root}")
    print("Nothing was uploaded. To publish, review the folder and run:")
    print(
        f"  aws --profile {PROFILE} s3 sync {thumb_root}/ s3://{BUCKET}/thumbs/"
        f" --endpoint-url {ENDPOINT} --content-type image/webp"
        ' --exclude "*" --include "*.webp"'
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
