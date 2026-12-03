"""sweep - reclaim disk space on macOS.

  sweep                      show what's reclaimable (caches, docker, stale project deps)
  sweep clean                pick interactively
  sweep clean --safe         clear every "safe" cache, no questions asked except one y/N
  sweep clean uv npm docker  clear by id (prefix match: `docker` = all docker-*)
  sweep clean 1 3 5-7        clear by row number from the table
  sweep clean --projects     also remove node_modules/.venv/target/... from idle projects
  sweep clean --safe -n      dry run: print what would happen

Tiers:
  safe    regenerates on demand (package caches, build caches, logs)
  review  fine to clear, but costs a big re-download or loses something small
  danger  can destroy data (docker volumes); only ever cleared when named explicitly
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

HOME = Path.home()
SAFE, REVIEW, DANGER = "safe", "review", "danger"
TTY = sys.stdout.isatty()
COLOR = {SAFE: "32", REVIEW: "33", DANGER: "31", "dim": "2", "bold": "1"}


def c(text: str, key: str) -> str:
    return f"\033[{COLOR[key]}m{text}\033[0m" if TTY else text


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"


def tilde(p: Path | str) -> str:
    s = str(p)
    return "~" + s[len(str(HOME)):] if s.startswith(str(HOME)) else s


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


@dataclass
class Item:
    id: str
    name: str
    tier: str
    note: str = ""
    paths: list[Path] = field(default_factory=list)
    cmd: list[str] | None = None        # native cleanup, preferred when installed
    cmd_only: bool = False              # never fall back to rm -rf on paths
    remove_self: bool = False           # delete the path itself, not just its contents
    size_fn: Callable[[], int] | None = None
    kind: str = "cache"                 # cache | project
    size: int = 0
    idle_days: int | None = None


def P(*s: str) -> list[Path]:
    return [Path(os.path.expanduser(x)) for x in s]


# --------------------------------------------------------------------------- sizing

def du(paths: list[Path]) -> int:
    existing = [str(p) for p in paths if p.exists() or p.is_symlink()]
    if not existing:
        return 0
    r = subprocess.run(["du", "-sk", *existing], capture_output=True, text=True)
    total = 0
    for line in r.stdout.splitlines():
        try:
            total += int(line.split("\t", 1)[0]) * 1024
        except ValueError:
            pass
    return total


def parse_size(s: str) -> int:
    m = re.match(r"\s*([\d.]+)\s*([kKMGT]?)B", s)
    if not m:
        return 0
    return int(float(m[1]) * {"": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m[2]])


@lru_cache
def docker_df() -> dict[str, int]:
    if not shutil.which("docker"):
        return {}
    try:
        r = subprocess.run(["docker", "system", "df", "--format", "{{json .}}"],
                           capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if r.returncode:
        return {}
    out = {}
    for line in r.stdout.splitlines():
        d = json.loads(line)
        out[d["Type"]] = parse_size(d["Reclaimable"])
    return out


def measure(it: Item) -> int:
    return it.size_fn() if it.size_fn else du(it.paths)


# --------------------------------------------------------------------------- targets

def static_items() -> list[Item]:
    return [
        Item("uv", "uv cache", SAFE, "wheels/sdists re-download on next install",
             P(os.environ.get("UV_CACHE_DIR", "~/.cache/uv")), ["uv", "cache", "clean"]),
        Item("npm", "npm cache", SAFE, "", P("~/.npm/_cacache", "~/.npm/_logs"),
             ["npm", "cache", "clean", "--force"]),
        Item("pnpm-store", "pnpm store", SAFE,
             "prunes only packages no project references (size shown is an upper bound)",
             P("~/Library/pnpm/store"), ["pnpm", "store", "prune"], cmd_only=True),
        Item("pnpm-cache", "pnpm metadata cache", SAFE, "", P("~/Library/Caches/pnpm")),
        Item("yarn", "yarn cache", SAFE, "", P("~/Library/Caches/Yarn", "~/.yarn/berry/cache")),
        Item("bun", "bun cache", SAFE, "", P("~/.bun/install/cache"), ["bun", "pm", "cache", "rm"]),
        Item("pip", "pip cache", SAFE, "", P("~/Library/Caches/pip")),
        Item("pre-commit", "pre-commit envs", SAFE, "hook envs rebuild on next commit",
             P("~/.cache/pre-commit"), ["pre-commit", "clean"]),
        Item("brew", "Homebrew downloads", SAFE, "", P("~/Library/Caches/Homebrew"),
             ["brew", "cleanup", "--prune=all", "-s"]),
        Item("cargo", "cargo registry + git checkouts", SAFE, "re-downloads crates on next build",
             P("~/.cargo/registry/cache", "~/.cargo/registry/src", "~/.cargo/git/checkouts")),
        Item("go-build", "go build cache", SAFE, "", P("~/Library/Caches/go-build"),
             ["go", "clean", "-cache"]),
        Item("go-mod", "go module cache", REVIEW, "", P("~/go/pkg/mod"),
             ["go", "clean", "-modcache"], cmd_only=True),
        Item("gradle", "gradle caches", REVIEW, "", P("~/.gradle/caches")),
        Item("maven", "maven repository", REVIEW, "", P("~/.m2/repository")),
        Item("node-cache", "corepack/node cache", SAFE, "", P("~/.cache/node")),
        Item("huggingface", "Hugging Face models", REVIEW, "models re-download when next used",
             P("~/.cache/huggingface")),
        Item("playwright", "Playwright browsers", REVIEW, "re-download via `playwright install`",
             P("~/Library/Caches/ms-playwright")),
        Item("xcode-derived", "Xcode DerivedData", SAFE, "", P("~/Library/Developer/Xcode/DerivedData")),
        Item("xcode-devicesupport", "Xcode iOS DeviceSupport", REVIEW,
             "recreated when a device is next connected",
             P("~/Library/Developer/Xcode/iOS DeviceSupport")),
        Item("simulators", "unavailable iOS simulators", REVIEW, "size shown is all simulators (upper bound)",
             P("~/Library/Developer/CoreSimulator/Devices"),
             ["xcrun", "simctl", "delete", "unavailable"], cmd_only=True),
        Item("vscode", "VS Code caches", SAFE, "",
             P(*[f"~/Library/Application Support/Code/{d}" for d in
                 ("CachedData", "Cache", "Code Cache", "CachedExtensionVSIXs", "logs")])),
        Item("logs", "~/Library/Logs", SAFE, "", P("~/Library/Logs")),
        Item("trash", "Trash", REVIEW, "permanently deleted, not recoverable", P("~/.Trash")),
        Item("docker-build", "docker build cache", SAFE, "", [],
             ["docker", "builder", "prune", "-af"], cmd_only=True,
             size_fn=lambda: docker_df().get("Build Cache", 0)),
        Item("docker-images", "docker images not used by a container", REVIEW,
             "re-pulled/rebuilt on demand", [], ["docker", "image", "prune", "-af"], cmd_only=True,
             size_fn=lambda: docker_df().get("Images", 0)),
        Item("docker-volumes", "docker volumes not used by a container", DANGER,
             "DELETES DATA (databases etc.) in unattached volumes", [],
             ["docker", "volume", "prune", "-af"], cmd_only=True,
             size_fn=lambda: docker_df().get("Local Volumes", 0)),
    ]


def dynamic_items(claimed: set[Path], floor: int) -> list[Item]:
    """Large app caches under ~/Library/Caches and ~/.cache nobody claimed above."""
    out = []
    for base, prefix in ((HOME / "Library/Caches", "lib"), (HOME / ".cache", "dot")):
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child in claimed or not child.is_dir():
                continue
            out.append(Item(f"{prefix}:{child.name}", tilde(child), REVIEW,
                            "app cache: quit the app first", [child]))
    return out


# --------------------------------------------------------------------------- project artifacts

def _pkg(d: Path) -> bool:
    return (d.parent / "package.json").exists()


ARTIFACTS: dict[str, Callable[[Path], bool]] = {
    "node_modules": _pkg,
    ".next": _pkg, ".nuxt": _pkg, ".turbo": _pkg, ".svelte-kit": _pkg,
    ".venv": lambda d: (d / "pyvenv.cfg").exists(),
    "venv": lambda d: (d / "pyvenv.cfg").exists(),
    "target": lambda d: (d.parent / "Cargo.toml").exists(),
    ".terraform": lambda d: any(d.parent.glob("*.tf")),
}
NEVER_DESCEND = {".git", "node_modules", "Library", ".Trash", ".cache"}


def find_artifacts(roots: list[Path], max_depth: int = 8) -> list[Path]:
    found: list[Path] = []

    def walk(d: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            p = Path(e.path)
            if e.name in ARTIFACTS and ARTIFACTS[e.name](p):
                found.append(p)
            elif e.name not in NEVER_DESCEND:
                walk(p, depth + 1)

    for r in roots:
        walk(r, 0)
    return found


def project_root(art: Path, roots: list[Path]) -> Path:
    d = art.parent
    while True:
        if (d / ".git").exists():
            return d
        if d in roots or d == d.parent:
            return art.parent
        d = d.parent


def last_activity(art: Path, roots: list[Path]) -> float:
    """Newest mtime among git bookkeeping and the artifact's sibling files."""
    times: list[float] = []

    def m(p: Path) -> None:
        try:
            times.append(p.stat().st_mtime)
        except OSError:
            pass

    gitdir: Path | None = project_root(art, roots) / ".git"
    if gitdir and gitdir.is_file():  # worktree: ".git" is a pointer file
        try:
            gitdir = Path(gitdir.read_text().split("gitdir:", 1)[1].strip())
        except (OSError, IndexError):
            gitdir = None
    if gitdir:
        for f in ("index", "HEAD", "logs/HEAD"):
            m(gitdir / f)
    try:
        for e in os.scandir(art.parent):
            if e.name not in ARTIFACTS:
                m(Path(e.path))
    except OSError:
        pass
    return max(times, default=0.0)


def project_items(roots: list[Path], days: int) -> tuple[list[Item], int]:
    log(f"scanning {', '.join(tilde(r) for r in roots)} for project dependencies...")
    now = time.time()
    stale, active = [], 0
    for art in find_artifacts(roots):
        idle = int((now - last_activity(art, roots)) / 86400)
        if idle >= days:
            stale.append(Item(f"proj:{tilde(art)}", tilde(art), REVIEW,
                              f"idle {idle}d, reinstall to restore", [art],
                              remove_self=True, kind="project", idle_days=idle))
        else:
            active += 1
    return stale, active


# --------------------------------------------------------------------------- scan / select

def gather(args, with_projects: bool) -> tuple[list[Item], int]:
    items = static_items()
    claimed = {p for it in items for p in it.paths}
    items += dynamic_items(claimed, args.min_mb * 10**6)
    skipped_active = 0
    if with_projects:
        proj, skipped_active = project_items([Path(os.path.expanduser(r)) for r in args.root], args.days)
        items += proj
    docker_df()  # prime once, before threads
    log(f"measuring {len(items)} locations...")
    with ThreadPoolExecutor(8) as pool:
        for it, size in zip(items, pool.map(measure, items)):
            it.size = size
    items = [it for it in items if it.size >= args.min_mb * 10**6]
    items.sort(key=lambda i: i.size, reverse=True)
    return items, skipped_active


def print_table(items: list[Item]) -> None:
    w = max((len(i.id) for i in items), default=4)
    w = min(w, 44)
    print(c(f"{'#':>3}  {'ID':<{w}}  {'SIZE':>9}  {'TIER':<6}  WHAT", "dim"))
    for n, it in enumerate(items, 1):
        what = it.name + (c(f"  - {it.note}", "dim") if it.note else "")
        print(f"{n:>3}  {it.id:<{w}}  {human(it.size):>9}  {c(f'{it.tier:<6}', it.tier)}  {what}")
    total = sum(i.size for i in items)
    safe = sum(i.size for i in items if i.tier == SAFE and i.kind == "cache")
    print(c(f"\n{human(total)} listed, {human(safe)} of it safe caches.", "bold"))


def resolve(tokens: list[str], items: list[Item]) -> list[Item]:
    chosen: dict[str, Item] = {}
    for tok in tokens:
        tok = tok.strip().lower() if tok.lower() in {"safe", "all", "projects"} else tok.strip()
        hit: list[Item]
        if tok == "safe":
            hit = [i for i in items if i.tier == SAFE and i.kind == "cache"]
        elif tok == "projects":
            hit = [i for i in items if i.kind == "project"]
        elif tok == "all":
            hit = [i for i in items if i.tier != DANGER]
        elif re.fullmatch(r"\d+(-\d+)?", tok):
            a, _, b = tok.partition("-")
            lo, hi = int(a), int(b or a)
            hit = [items[n - 1] for n in range(lo, hi + 1) if 1 <= n <= len(items)]
        else:
            hit = [i for i in items if i.id == tok or i.id.startswith(tok)]
        if not hit:
            sys.exit(f"sweep: nothing matches {tok!r}")
        for i in hit:
            chosen[i.id] = i
    return list(chosen.values())


# --------------------------------------------------------------------------- cleaning

def empty_dir(p: Path, remove_self: bool, errors: list[Path]) -> None:
    def onexc(_f, path, _e):
        errors.append(Path(path))

    if p.is_symlink() or p.is_file():
        try:
            p.unlink()
        except OSError:
            errors.append(p)
        return
    if remove_self:
        shutil.rmtree(p, onexc=onexc)
        return
    try:
        children = list(p.iterdir())
    except OSError:
        errors.append(p)
        return
    for ch in children:
        try:
            if ch.is_dir() and not ch.is_symlink():
                shutil.rmtree(ch, onexc=onexc)
            else:
                ch.unlink()
        except OSError:
            errors.append(ch)


def clean_item(it: Item, dry: bool) -> bool:
    if it.cmd and shutil.which(it.cmd[0]):
        print(f"  $ {' '.join(it.cmd)}")
        if dry:
            return True
        r = subprocess.run(it.cmd, capture_output=True, text=True)
        if r.returncode:
            tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["failed"]
            print(c(f"  ! exit {r.returncode}: {tail[0]}", DANGER))
            return False
        return True
    if it.cmd_only:
        print(c(f"  ! skipped: `{it.cmd[0]}` not found / not running", REVIEW))
        return False
    errors: list[Path] = []
    for p in it.paths:
        if not (p.exists() or p.is_symlink()):
            continue
        print(f"  rm -rf {tilde(p)}{'' if it.remove_self else '/*'}")
        if not dry:
            empty_dir(p, it.remove_self, errors)
    if errors:
        print(c(f"  ! {len(errors)} paths could not be removed "
                f"(e.g. {tilde(errors[0])}); terminal may need Full Disk Access", REVIEW))
    return not errors


def cmd_clean(args) -> None:
    want_projects = args.projects or args.all or any(
        t in ("projects", "all") or t.startswith("proj") or re.fullmatch(r"\d+(-\d+)?", t)
        for t in args.targets) or not args.targets and not (args.safe)
    items, _ = gather(args, with_projects=want_projects)

    tokens = list(args.targets)
    if args.safe:
        tokens.append("safe")
    if args.projects:
        tokens.append("projects")
    if args.all:
        tokens.append("all")

    if not tokens:
        if not sys.stdin.isatty():
            sys.exit("sweep: nothing selected (pass ids, --safe, or run in a terminal)")
        print_table(items)
        ans = input("\nclear which? (numbers/ranges, ids, 'safe', 'projects', 'all', q): ").strip()
        if not ans or ans.lower() in ("q", "quit"):
            return
        tokens = ans.replace(",", " ").split()

    chosen = resolve(tokens, items)
    total = sum(i.size for i in chosen)
    print(c("\nwill clear:", "bold"))
    for it in sorted(chosen, key=lambda i: i.size, reverse=True):
        print(f"  {human(it.size):>9}  {c(f'{it.tier:<6}', it.tier)}  {it.id}")
    print(c(f"  {human(total):>9}  total (upper bound; hardlinked/cloned files may free less)", "dim"))
    if any(i.tier == DANGER for i in chosen):
        print(c("\n  includes DANGER items: data in them is gone for good.", DANGER))

    if not args.dry_run and not args.yes:
        if not sys.stdin.isatty() or input("\nproceed? [y/N] ").strip().lower() != "y":
            print("aborted.")
            return

    before = shutil.disk_usage(HOME).free
    ok = 0
    for it in chosen:
        print(c(f"\n{it.id}", "bold"))
        ok += clean_item(it, args.dry_run)
    if args.dry_run:
        print(c("\ndry run: nothing was changed.", "dim"))
        return
    docker_df.cache_clear()
    freed = shutil.disk_usage(HOME).free - before
    print(c(f"\n{ok}/{len(chosen)} cleared. disk free: {human(before)} -> "
            f"{human(before + freed)} ({'+' if freed >= 0 else ''}{human(freed)})", "bold"))


def cmd_scan(args) -> None:
    items, active = gather(args, with_projects=not args.no_projects)
    print_table(items)
    if active:
        print(c(f"({active} dependency dirs in projects active within {args.days}d were left out; "
                f"use --days 0 to include)", "dim"))
    du_ = shutil.disk_usage(HOME)
    print(c(f"disk: {human(du_.free)} free of {human(du_.total)}", "dim"))
    print(c("next: sweep clean --safe   |   sweep clean   |   sweep clean --safe --projects", "dim"))


def main() -> None:
    ap = argparse.ArgumentParser(prog="sweep", description="Reclaim disk space on macOS.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", action="append", default=None, metavar="DIR",
                        help="where to look for project deps (repeatable; default ~/Code)")
    common.add_argument("--days", type=int, default=30,
                        help="projects idle at least this many days count as stale (default 30)")
    common.add_argument("--min-mb", type=int, default=100,
                        help="hide anything smaller than this (default 100)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("scan", parents=[common], help="list what's reclaimable (default)") \
        .add_argument("--no-projects", action="store_true", help="skip the project dependency scan")
    cl = sub.add_parser("clean", parents=[common], help="clear things")
    cl.add_argument("targets", nargs="*", help="ids, id prefixes, row numbers, or safe/projects/all")
    cl.add_argument("--safe", action="store_true", help="all safe caches")
    cl.add_argument("--projects", action="store_true", help="deps in idle projects")
    cl.add_argument("--all", action="store_true", help="everything except danger-tier")
    cl.add_argument("-y", "--yes", action="store_true", help="skip the confirmation")
    cl.add_argument("-n", "--dry-run", action="store_true", help="show what would run, change nothing")
    args = ap.parse_args()
    if args.cmd is None:
        args.root, args.days, args.min_mb, args.no_projects = None, 30, 100, False
    args.root = args.root or ["~/Code"]
    if args.cmd == "clean":
        cmd_clean(args)
    else:
        cmd_scan(args)


def run() -> None:
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    run()
