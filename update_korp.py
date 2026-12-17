#!/usr/bin/env python3

"""update_korp.py - update Korp's staging instances with the newest analyses

Rebuilds the corpora of one or more Korp languages from the latest analyses
in cloudanalysis, and publishes them to each language's staging instance
(korp-LANG-staging on Cloudflare). For each language, it:

  1. finds the language's corpus repos on GitHub (corpus-LANG,
     corpus-LANG-x-closed)
  2. downloads their analyses from cloudanalysis
  3. turns the analyses into Korp's input format, and compiles them to CWB
  4. writes the Korp corpus config of the new corpora
     (gtweb2_config/corpus_configs/LANG-staging; not committed)
  5. uploads corpora and config as a new release, and restarts the instance
  6. checks that the instance serves the new corpora

Before doing anything, it shows what it is about to do, and asks for
confirmation (skip with --yes). A bad release can be rolled back with
`manage data rollback LANG --staging` and `manage restart LANG --staging`.

By default all languages are updated; use --langs to choose.
"""

# How it works
# ============
#
# The steps, and the function that does each (its docstring has the
# details):
#
#   0. preflight             preflight()
#   1. discover              discover(), or discover_local()
#   2. plan and confirm      plan_downloads() (or plan_local()), plan_korp_mono(),
#                            plan_config(), print_plan()
#   3. download              download()
#   4. analysed -> korp_mono korp_mono()       (korp-mono-rs)
#   5. korp_mono -> CWB      compile_cwb()     (compile-cwb-mono)
#   6. corpus config         plan_corpus_config(), write_corpus_config()
#   7. publish               publish()         (manage)
#   8. verify                verify()
#
# - Each step is done for all languages before the next one starts, so that
#   problems (missing repos or tools, too little disk space) show up before
#   hours have been spent compiling. Steps 0-2 change nothing.
# - --download-strategy=local uses only what is on disk (no network): steps
#   1-3 are replaced by discover_local() and plan_local().
# - A step that fails stops the run. What is done stays done, and a new run
#   reuses the downloads (see below).
# - Nothing is committed, and production (korp-LANG) is never touched.
#
# Reusing a download
#   After a download, analysed/.update_korp-receipt.json (RECEIPT) records
#   the analysis (bundle_id()) and the sha256 of every file. An existing
#   analysed/ is:
#     - reused, if it matches its receipt and is of the newest analysis;
#     - deleted and downloaded again, with replace-analysis;
#     - else a blocker: the run stops before anything is done, saying why.
#   A clone that tracks analysed/ in git is never touched (see
#   untrack_analysed.py).
#
# Left to do
#   - Choosing which steps to run (see `steps` in main()).
#   - Sensitive corpora (corpus-LANG-x-sensitive): left out until their
#     maintainer says they may go into Korp.
#   - Promoting staging to production (a separate script): point
#     langs/LANG/current at the staging release (nothing is copied), restart
#     korp-LANG, and move the staging config into place.
#   - korp-mono-rs: a way to choose sections (or repos), rather than every
#     corpus-LANG* in the root (then the sensitive check can go).
#   - Whether a converted/ without an analysis yet should be reported, or
#     skipped (as now).
#   - Better disk estimates: see the factors under "Disk space estimates".

import argparse
import concurrent.futures
import difflib
import enum
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# --- Constants ----------------------------------------------------------------

KORP_LANGS = [
    "fao", "fit", "fkv", "koi", "kpv", "mdf", "mhr", "mrj",
    "myv", "olo", "sma", "sme", "smj", "smn", "sms", "udm",
    "vep", "vro",
]

# The repos of a language that go into Korp: section -> repo name suffix
# (not -x-sensitive: see "Left to do")
SECTIONS = {"open": "", "closed": "-x-closed"}

# This repository (the script is in its root), and what's in it
REPO_DIR = Path(__file__).resolve().parent
COMPILE_CWB_MONO_DIR = REPO_DIR / "compile-cwb-mono"
# manage is run in its directory: it finds the Cloudflare account id and
# API token there
MANAGE_DIR = REPO_DIR / "manage"
# The Korp corpus configs: one directory per language, and per staging
# instance (LANG-staging)
CONFIG_DIR = REPO_DIR / "gtweb2_config" / "corpus_configs"
# Attribute presets shared by all languages: copied into the staging
# configs, over their own (see TODO-attribute-labels.md)
SHARED_ATTRIBUTES = REPO_DIR / "gtweb2_config" / "attributes"

# The structural attributes (the metadata of each document) a corpus's
# config shows, in this order, when its data has them and there is a preset
# for them: what compile-cwb-mono writes, but text_id (a running number)
STRUCT_ATTRIBUTES = [
    "text_title", "text_lang", "text_orig_lang", "text_gt_domain",
    "text_first_name", "text_last_name", "text_nationality", "text_date",
    "text_datefrom", "text_dateto", "text_timefrom", "text_timeto",
    "text_sentence_count", "text_token_count",
]

# The id of a corpus compiled by compile-cwb-mono: LANG_CATEGORY_YYYYMMDD
DATED_ID = re.compile(r"(?P<lang>[a-z]+)_(?P<category>[a-z]+)_(?P<date>\d{8})")

# The Corpus WorkBench tools compile-cwb-mono runs, and the public image to
# run them from when they aren't installed (built from
# ~/gut/giellatekno/giellatekno.azurecr.io/corpusworkbench: the binaries are
# in /usr/bin, and the entrypoint only does something special for cqp)
CWB_TOOLS = ["cwb-encode", "cwb-makeall", "cwb-huffcode", "cwb-compress-rdx"]
CWB_IMAGE = "giellatekno.azurecr.io/corpusworkbench:3.5.1"

# The generator korp-mono-rs makes the lemmas of compounds and derivations
# with, and where it looks for it (gtcorpusutil::lang_resource_dirs)
GENERATOR = "generator-gt-norm.hfstol"


def generator_dirs(lang: str) -> list[Path]:
    return [Path.home() / ".local/share/giella" / lang,
            Path("/usr/local/share/giella") / lang,
            Path("/usr/share/giella") / lang]


# Written into each analysed/ this script downloads (see "Reusing a download")
RECEIPT = ".update_korp-receipt.json"

# Disk space estimates. The sizes cloudanalysis publishes (index.json's
# `bytes`) are of the compressed .tar.zst, so everything is estimated from
# those with factors, measured on corpus-fkv-x-closed (analyses, korp_mono)
# and sme (compiling), with some margin:
#   unpacked analyses per compressed byte (measured: 12.6)
ANALYSED_PER_COMPRESSED = 15
#   korp_mono/ per byte of analysed/ (measured: 0.4)
KORP_MONO_PER_ANALYSED = 0.5
#   a clone (the pack plus the checkout) per byte of GitHub's repo size
CLONE_PER_GITHUB_SIZE = 2
#   compile-cwb-mono, per byte of korp_mono/: the most it takes while it runs
#   (measured: 2.7), and the CWB corpora it leaves (0.38; its .vrt files, 1.0,
#   are deleted after)
COMPILE_PEAK_PER_KORP_MONO = 3
CWB_PER_KORP_MONO = 0.4
# Never let the disk get fuller than this
MIN_FREE = 50 * 1024**2

# How long a container may take to start (fetch and unpack the release): a
# cold start of fkv took 26 s
START_TIMEOUT = 300

# The steps whose tools preflight() checks
STEP_DISCOVER = "discover"
STEP_DOWNLOAD = "download"
STEP_KORP_MONO = "korp-mono"
STEP_COMPILE = "compile"
STEP_CONFIG = "config"
STEP_PUBLISH = "publish"
STEP_VERIFY = "verify"
ALL_STEPS = [
    STEP_DISCOVER, STEP_DOWNLOAD, STEP_KORP_MONO, STEP_COMPILE,
    STEP_CONFIG, STEP_PUBLISH, STEP_VERIFY,
]

VERBOSE = False


# --- Helpers ------------------------------------------------------------------


def verbose(msg: str):
    """Print `msg` only with -v/--verbose."""
    if VERBOSE:
        print(msg)


def fatal(msg: str):
    sys.exit(f"fatal: {msg}")


# anders: no need to take partial bytes (float)
def human(n: int) -> str:
    """A number of bytes, for people: 1.5 MiB."""
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n < 1024:
        return f"{sign}{n} B"
    for unit in ("KiB", "MiB", "GiB"):
        n /= 1024
        if n < 1024 or unit == "GiB":
            return f"{sign}{n:.1f} {unit}"
    raise AssertionError


def existing_parent(path: Path) -> Path:
    """`path`, or the nearest directory above it that exists."""
    while not path.exists():
        path = path.parent
    return path


def free_bytes(path: Path) -> int:
    """Free space on the file system `path` is (or will be) on."""
    return shutil.disk_usage(existing_parent(path)).free


def same_filesystem(a: Path, b: Path) -> bool:
    """Are `a` and `b` (or will they be) on the same file system?"""
    return existing_parent(a).stat().st_dev == existing_parent(b).stat().st_dev


def dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
        failed: str | None = None):
    """Run `cmd`, showing its output. If it fails, exit, with the message
    `failed` (or else the command and its exit code)."""
    verbose(f"  $ {shlex.join(cmd)}" + (f"  (in {cwd})" if cwd else ""))
    result = subprocess.run(cmd, cwd=cwd, env=env)
    if result.returncode != 0:
        fatal(failed or f"`{shlex.join(cmd)}` failed (exit code {result.returncode})")


def git_tracks(repo_dir: Path, path: str) -> bool:
    """Does the git clone `repo_dir` track anything in `path`?"""
    return bool(subprocess.run(
        ["git", "-C", str(repo_dir), "ls-files", "--", path],
        capture_output=True, text=True, check=True,
    ).stdout)


def can_ask(yes: bool) -> bool:
    """Can the user be asked something? Not with --yes, or without a terminal."""
    return not yes and sys.stdin.isatty()


def confirm(question: str, yes: bool) -> bool:
    """Ask a yes/no question; --yes answers yes. Without a terminal: no."""
    if yes:
        return True
    if not sys.stdin.isatty():
        print("not a terminal, so can't ask: use --yes", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def http_get(url: str, timeout: float = 60) -> tuple[int, str]:
    """GET `url`: the status and the body (status 0: no response)."""
    # Cloudflare refuses urllib's own User-Agent (Python-urllib/…: error 1010)
    request = urllib.request.Request(url, headers={"User-Agent": "update_korp.py"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        return 0, str(e)


def find_gut_root() -> Path:
    """<root in gut's config>/giellalt: where gut clones the corpus repos."""
    hint = "use --download-strategy=merge,root=DIR to give the directory of the corpora"
    try:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    except RuntimeError:
        fatal(f"can't determine home directory when finding gut root\n{hint}")
    path = config_home / "gut" / "app.toml"
    try:
        text = path.read_text()
    except FileNotFoundError:
        fatal(f"gut config file not found (No such file or directory: {path})\n{hint}")
    except PermissionError:
        fatal(f"can't read gut config file ({path}: Permission denied)")
    for line in text.splitlines():
        prop, eq, value = line.strip().partition("=")
        if eq and not prop.startswith("#") and prop.strip() == "root":
            return Path(value.strip().strip("\"'")) / "giellalt"
    fatal(f"no property 'root' found in gut config file ({path})")


def staging(lang: str) -> str:
    """The name of a language's staging instance: its config directory, and
    its release in R2 (the Worker is korp-<this>)."""
    return f"{lang}-staging"


# --- --download-strategy ------------------------------------------------------


@dataclass
class DownloadStrategy:
    """Where the analyses are downloaded to (--download-strategy)."""
    # "merge": into the corpus-* clones under `root`
    # "tempdir": into <dir>/corpus-*/analysed, outside any clone
    # "local": download nothing; use the analysed/ in <root>/corpus-*
    kind: str
    # merge, local: the directory with the corpus-* dirs; None: the gut root
    root: Path | None = None
    # merge: replace existing analysed/ directories instead of aborting
    replace_analysis: bool = False
    # merge: clone the corpus-* repos that are missing under root
    clone: bool = True
    # tempdir: the directory to use; None: a new one in /var/tmp (/tmp may
    # be in RAM)
    dir: Path | None = None


DOWNLOAD_STRATEGY_HELP = """\
where to download the analyses to; one of:
  merge[,root=gut|DIR][,replace-analysis][,no-clone]
      into analysed/ of the corpus-* clones in DIR (default: the gut root),
      cloning the ones that are missing (unless no-clone); aborts if any
      analysed/ already exists (unless replace-analysis: delete it, then download)
  tempdir[,dir=DIR]
      into DIR/corpus-*/analysed, DIR being a new directory in /var/tmp if not
      given; aborts if any of those corpus-* already exist in DIR
  local[,root=gut|DIR]
      download nothing (no network): use the analysed/**/*.jsonl that are in
      the corpus-* directories in DIR (default: the gut root) already
An analysed/ that this script downloaded, unchanged, and of the newest
analysis, is reused instead.
(default: merge,root=gut)"""

# the options each kind takes, and which of them take a value
STRATEGY_OPTIONS = {
    "merge": {"root", "replace-analysis", "no-clone"},
    "tempdir": {"dir"},
    "local": {"root"},
}
OPTIONS_WITH_VALUE = {"root", "dir"}


def parse_download_strategy(value: str) -> DownloadStrategy:
    """Parse the value of --download-strategy, see DOWNLOAD_STRATEGY_HELP."""
    kind, *options = [part.strip() for part in value.split(",")]
    if kind not in STRATEGY_OPTIONS:
        raise argparse.ArgumentTypeError(
            f"unknown strategy '{kind}' (expected 'merge', 'tempdir' or 'local')"
        )
    allowed = STRATEGY_OPTIONS[kind]
    strategy = DownloadStrategy(kind=kind)
    seen = set()
    for option in options:
        name, eq, arg = option.partition("=")
        if name not in allowed:
            raise argparse.ArgumentTypeError(
                f"unknown option '{name}' for strategy '{kind}' "
                f"(expected one of: {', '.join(sorted(allowed))})"
            )
        if name in seen:
            raise argparse.ArgumentTypeError(f"option '{name}' given twice")
        seen.add(name)
        if name in OPTIONS_WITH_VALUE and not arg:
            raise argparse.ArgumentTypeError(f"option '{name}' needs a value: {name}=...")
        if name not in OPTIONS_WITH_VALUE and eq:
            raise argparse.ArgumentTypeError(f"option '{name}' takes no value")

        if name == "root":
            # "gut" is the gut root; to mean a directory called gut, say ./gut
            strategy.root = None if arg == "gut" else Path(arg).expanduser().absolute()
        elif name == "dir":
            strategy.dir = Path(arg).expanduser().absolute()
        elif name == "replace-analysis":
            strategy.replace_analysis = True
        elif name == "no-clone":
            strategy.clone = False
    return strategy


# --- Step 0: preflight --------------------------------------------------------


@dataclass
class Tools:
    """How to run each tool (a command, to add arguments to), as found by
    preflight(). None: not needed in this run."""
    cloudanalysis_download: Path | None = None
    korp_mono_rs: list[str] | None = None
    compile_cwb_mono: list[str] | None = None
    # run with cwd=MANAGE_DIR (see manage())
    manage: list[str] | None = None
    # when the CWB tools aren't installed: the start of the command that runs
    # one in a container, e.g. ["docker", "run", "--rm", ...] (see
    # make_cwb_wrappers())
    cwb_container: list[str] | None = None


class Preflight:
    """The checks of preflight(). Collects the problems found, to report
    them all at the end; with -v, shows what was looked for where."""

    def __init__(self, steps: list[str]):
        self.steps = set(steps)
        self.problems: list[str] = []

    def needed(self, step: str) -> bool:
        """Is `step` going to run?"""
        return step in self.steps

    def problem(self, msg: str):
        self.problems.append(msg)

    def found(self, name: str, searched: list[str], result: str | None):
        """Report (with -v) what was looked for, where, and what was found."""
        verbose(f"  {name}: looked in {', '.join(searched)}\n"
                f"    -> {result if result is not None else 'NOT FOUND'}")

    def find_executable(self, name: str, hint: str = "") -> str | None:
        """`name` on PATH, or None (a problem)."""
        path = shutil.which(name)
        self.found(name, ["PATH"], path)
        if path is None:
            self.problem(f"{name}: not found on PATH" + (f"\n  {hint}" if hint else ""))
        return path

    def check_command(self, cmd: list[str], what: str, hint: str = ""):
        """Run `cmd` (e.g. a login check); a problem if it fails."""
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            self.problem(f"{what}: {cmd[0]} not found")
            return
        verbose(f"  {what}: `{' '.join(cmd)}` -> {'ok' if result.returncode == 0 else 'FAILED'}")
        if result.returncode != 0:
            msg = f"{what}: `{' '.join(cmd)}` failed"
            if output := (result.stderr or result.stdout).strip():
                msg += ":\n  " + output.replace("\n", "\n  ")
            if hint:
                msg += f"\n  {hint}"
            self.problem(msg)

    def check_file(self, path: Path, what: str, hint: str = ""):
        exists = path.is_file()
        self.found(what, [str(path)], str(path) if exists else None)
        if not exists:
            self.problem(f"{what}: {path} not found" + (f"\n  {hint}" if hint else ""))

    def cargo_crate(self, crate_dir: Path) -> list[str] | None:
        """Build the crate in `crate_dir` (release), and return the command
        that runs its binary; None (a problem) if that fails. Built here, so
        that build errors show up before anything is done.

        Where the binary ends up depends on the user's cargo config (e.g.
        CARGO_TARGET_DIR, or a shared target-dir), so cargo is asked: with
        --message-format=json it reports the path of each executable it
        built (or found up to date)."""
        manifest = crate_dir / "Cargo.toml"
        if not manifest.is_file():
            self.problem(f"{manifest}: not found")
            return None
        if shutil.which("cargo") is None:
            self.problem(f"cargo: not found on PATH (needed to build {crate_dir.name})")
            return None
        print(f"preflight: building {crate_dir.name}")
        cmd = [
            "cargo", "build", "--release", "--manifest-path", str(manifest),
            # json on stdout; compiler errors still rendered as text, on stderr
            "--message-format=json-render-diagnostics",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            self.problem(f"building {crate_dir.name} failed:\n{result.stderr.rstrip()}")
            return None
        executables = []
        for line in result.stdout.splitlines():
            msg = json.loads(line)
            if msg.get("reason") == "compiler-artifact" and msg.get("executable") \
                    and "bin" in msg["target"]["kind"] \
                    and Path(msg["manifest_path"]) == manifest.resolve():
                executables.append(msg["executable"])
        if len(executables) != 1:
            self.problem(f"building {crate_dir.name}: expected one binary, cargo reported "
                         f"{len(executables)}: {executables}")
            return None
        self.found(crate_dir.name, [f"{crate_dir} (crate, built)"], executables[0])
        return executables

    def cloudanalysis_download(self) -> Path | None:
        """giella-core's cloudanalysis-download.py: $CLOUDANALYSIS_DOWNLOAD,
        or on PATH, or in giella-core/scripts in the gut root."""
        name = "cloudanalysis-download.py"
        if path := os.environ.get("CLOUDANALYSIS_DOWNLOAD"):
            searched = [f"$CLOUDANALYSIS_DOWNLOAD ({path})"]
            candidate = Path(path)
        elif path := shutil.which(name):
            searched = ["$CLOUDANALYSIS_DOWNLOAD (not set)", "PATH"]
            candidate = Path(path)
        else:
            # giella-core is next to the corpus repos in the gut root (even
            # with root=DIR, which only says where the corpora go)
            core = find_gut_root() / "giella-core" / "scripts"
            searched = ["$CLOUDANALYSIS_DOWNLOAD (not set)", "PATH", str(core)]
            candidate = core / name
        if candidate.is_file():
            self.found(name, searched, str(candidate))
            return candidate
        self.found(name, searched, None)
        self.problem(f"{name}: not found (looked in {', '.join(searched)}); "
                     "clone giellalt/giella-core, or set CLOUDANALYSIS_DOWNLOAD to its path")
        return None

    def korp_mono_rs(self, given: Path | None) -> list[str] | None:
        """korp-mono-rs from --korp-mono-rs / $KORP_MONO_RS: its crate
        directory (built here), or a built binary."""
        if given is None:
            self.found("korp-mono-rs", ["--korp-mono-rs", "$KORP_MONO_RS"], None)
            self.problem("korp-mono-rs: give its path with --korp-mono-rs=PATH, or set "
                         "KORP_MONO_RS=PATH (its crate directory, or the binary)")
            return None
        if given.is_dir():
            return self.cargo_crate(given)
        if given.is_file() and os.access(given, os.X_OK):
            self.found("korp-mono-rs", [str(given)], str(given))
            return [str(given)]
        self.found("korp-mono-rs", [str(given)], None)
        self.problem(f"korp-mono-rs: {given}: neither a crate directory nor an executable file")
        return None

    def generators(self, langs: list[str], no_fill_gen: list[str]):
        """The GENERATOR of each language that needs it (without it, with
        --no-fill-gen, the lemmas of compounds and derivations are the
        generator input)."""
        missing = []
        for lang in langs:
            if lang in no_fill_gen:
                verbose(f"  {lang} {GENERATOR}: not needed (--no-fill-gen)")
                continue
            dirs = generator_dirs(lang)
            found = next((d / GENERATOR for d in dirs if (d / GENERATOR).is_file()), None)
            self.found(f"{lang} {GENERATOR}", [str(d) for d in dirs], found and str(found))
            if found is None:
                missing.append(lang)
        if missing:
            self.problem(
                f"no {GENERATOR} for: {', '.join(missing)}\n"
                f"  install giella-LANG (Apertium nightly), or put it in ~/.local/share/giella/LANG/;\n"
                f"  or go without (the lemmas of compounds and derivations will be the generator\n"
                f"  input, [[[GEN:...]]]): --no-fill-gen {','.join(missing)}"
            )

    def cwb_container(self) -> list[str] | None:
        """The start of a `docker run` / `podman run` command for CWB_IMAGE,
        or None if neither works. Pulls the image if it isn't there."""
        for engine in ("docker", "podman"):
            path = shutil.which(engine)
            if path is None:
                verbose(f"  {engine}: not on PATH")
                continue
            if subprocess.run([engine, "info"], capture_output=True).returncode != 0:
                verbose(f"  {engine}: {path}, but `{engine} info` fails (no daemon?)")
                continue
            have = subprocess.run([engine, "image", "inspect", CWB_IMAGE], capture_output=True)
            if have.returncode != 0:
                print(f"preflight: pulling {CWB_IMAGE} with {engine}")
                pull = subprocess.run([engine, "pull", "--quiet", CWB_IMAGE],
                                      capture_output=True, text=True)
                if pull.returncode != 0:
                    self.problem(f"{engine} pull {CWB_IMAGE} failed:\n  {pull.stderr.strip()}")
                    return None
            verbose(f"  {engine}: {path}, with the image {CWB_IMAGE}")
            # The files it writes must belong to the user. Rootless podman
            # maps the container's root to the user already (with --user it
            # would be some subuid), so keep-id there. (Podman through
            # DOCKER_HOST is called docker, but behaves like podman: TODO if
            # that's ever a problem.)
            if engine == "podman":
                user = ["--userns=keep-id"]
            else:
                user = ["--user", f"{os.getuid()}:{os.getgid()}"]
            return [engine, "run", "--rm", *user]
        return None

    def cwb_tools(self) -> list[str] | None:
        """The CWB tools: None if they're all on PATH; else the container
        command to run them from CWB_IMAGE (see Tools.cwb_container)."""
        missing = []
        for tool in CWB_TOOLS:
            path = shutil.which(tool)
            self.found(tool, ["PATH"], path or "not there; from the image instead")
            if path is None:
                missing.append(tool)
        if not missing:
            return None
        container = self.cwb_container()
        if container is None:
            self.problem(
                f"Corpus WorkBench: {', '.join(missing)} not on PATH, and no docker or "
                f"podman to run them from {CWB_IMAGE}\n"
                "  install one of them (CWB: cwb_3.5.0-1_amd64.deb in this repository)"
            )
        return container


def preflight(args, steps: list[str]) -> Tools:
    """Step 0: find and check every tool, login and directory the `steps`
    need, and report all the problems at once (then exit). The Rust tools
    are built here."""
    check = Preflight(steps)
    tools = Tools()
    verbose("preflight: tools")

    if check.needed(STEP_DISCOVER):
        # gh: does a repo exist, and its size; cloning
        check.find_executable("gh", hint="the GitHub CLI: https://cli.github.com")
        check.check_command(["gh", "auth", "status"], "GitHub login",
                            hint="log in with `gh auth login`")

    if check.needed(STEP_DOWNLOAD):
        if args.download_strategy.kind == "merge" and args.download_strategy.clone:
            check.find_executable("git")
        tools.cloudanalysis_download = check.cloudanalysis_download()
        check.find_executable("zstd", hint="it unpacks the downloads: apt install zstd")
        # Open corpora need no login. Closed ones need cloudanalysis's own
        # GitHub login (`cloudanalysis-download.py --login`, which renews
        # itself; or $CLOUDANALYSIS_GITHUB_TOKEN): whoever can read a closed
        # repo can download its analysis.
        if "CLOUDANALYSIS_GITHUB_TOKEN" in os.environ:
            verbose("  cloudanalysis login: $CLOUDANALYSIS_GITHUB_TOKEN")
        else:
            config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            check.check_file(config_home / "giella" / "cloudanalysis-download.json",
                             "cloudanalysis login (for closed corpora)",
                             hint="log in with `cloudanalysis-download.py --login`")

    if check.needed(STEP_KORP_MONO):
        tools.korp_mono_rs = check.korp_mono_rs(args.korp_mono_rs)
        check.generators(args.langs, args.no_fill_gen)

    if check.needed(STEP_COMPILE):
        tools.compile_cwb_mono = check.cargo_crate(COMPILE_CWB_MONO_DIR)
        tools.cwb_container = check.cwb_tools()

    if check.needed(STEP_CONFIG):
        exists = CONFIG_DIR.is_dir()
        check.found("corpus configs", [str(CONFIG_DIR)], str(CONFIG_DIR) if exists else None)
        if not exists:
            check.problem(f"{CONFIG_DIR}: not found")

    if check.needed(STEP_PUBLISH):
        tools.manage = check.cargo_crate(MANAGE_DIR)
        # the files manage reads (see manage/src/cli.rs)
        if "CLOUDFLARE_ACCOUNT_ID" in os.environ:
            verbose("  Cloudflare account id: $CLOUDFLARE_ACCOUNT_ID")
        else:
            check.check_file(MANAGE_DIR / "CLOUDFLARE_ACCOUNT_ID", "Cloudflare account id",
                             hint="or set CLOUDFLARE_ACCOUNT_ID")
        check.check_file(
            Path(os.environ.get("CLOUDFLARE_API_TOKEN_FILE", MANAGE_DIR / ".CLOUDFLARE_API_TOKEN")),
            "Cloudflare API token",
        )

    # STEP_VERIFY needs only HTTP (urllib)

    if check.problems:
        print("preflight: found these problems:", file=sys.stderr)
        for problem in check.problems:
            print(f"- {problem}", file=sys.stderr)
        sys.exit(1)
    return tools


# --- Step 1: discover ---------------------------------------------------------


class Action(enum.Enum):
    """What is done with a repo's analysis (its value is shown in the plan)."""
    CLONE_DOWNLOAD = "clone+download"
    DOWNLOAD = "download"
    # delete analysed/, and download it again
    REPLACE = "replace"
    # reuse the analysed/ this script downloaded before
    REUSE = "reuse"
    # local: use analysed/ as it is
    USE = "use"
    # no analysis: nothing to do
    SKIP = "skip"

    @property
    def has_analysis(self) -> bool:
        """After this, does the repo have an analysed/ to make Korp corpora
        from?"""
        return self is not Action.SKIP

    @property
    def downloads(self) -> bool:
        return self in (Action.CLONE_DOWNLOAD, Action.DOWNLOAD, Action.REPLACE)


@dataclass
class Repo:
    """One corpus repo of a language, and what to do with its analysis."""
    lang: str
    section: str
    name: str
    # GitHub's size of the repo, in KiB (0: unknown)
    github_size_kib: int
    # where its analysed/ is or goes: the clone (merge, local), or DIR/<name>
    # (tempdir; None until the new temporary directory is made)
    dir: Path | None
    # merge: is `dir` a clone already?
    cloned: bool = False
    # the analysis to use: an index.json entry from cloudanalysis (made from
    # latest/<repo>.json if there's no index: then without "bytes"), or from
    # the manifest (local). None: there is none (or, local: unknown).
    bundle: dict | None = None
    # with an index, the download can be pinned to `bundle` (--bundle)
    has_index: bool = False
    action: Action = Action.SKIP
    # why this repo stops the run, if it does
    blocker: str | None = None
    # bytes this repo is expected to add on disk (clone, analyses and
    # korp_mono, less what's deleted)
    disk: int = 0
    # the expected size of its korp_mono/ (for the estimate of step 5)
    korp_mono_size: int = 0
    notes: list[str] = field(default_factory=list)


def with_analysis(repos: list[Repo]) -> list[Repo]:
    return [repo for repo in repos if repo.action.has_analysis]


def by_lang(repos: list[Repo]) -> dict[str, list[Repo]]:
    """The repos that will have an analysis, per language, in order."""
    langs: dict[str, list[Repo]] = {}
    for repo in sorted(with_analysis(repos), key=lambda r: r.lang):
        langs.setdefault(repo.lang, []).append(repo)
    return langs


def gh_repo(name: str) -> dict | None:
    """GitHub's info on giellalt/<name>, or None if it doesn't exist (or we
    can't see it)."""
    result = subprocess.run(["gh", "api", f"repos/giellalt/{name}"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        fatal(f"gh api repos/giellalt/{name}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def discover(langs: list[str], strategy: DownloadStrategy, base: Path | None) -> list[Repo]:
    """Step 1: the corpus repos of `langs` on GitHub (and their size, for the
    disk estimate), and where their analysed/ goes: into `base`/<repo> (base
    None: a new temporary directory, made in step 3)."""
    names = [(lang, section, f"corpus-{lang}{suffix}")
             for lang in langs for section, suffix in SECTIONS.items()]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(lambda n: gh_repo(n[2]), names))

    repos = []
    for (lang, section, name), info in zip(names, infos):
        if info is None:
            verbose(f"discover: giellalt/{name}: not on GitHub (or not readable for you)")
            continue
        repo_dir = base / name if base is not None else None
        repos.append(Repo(
            lang=lang, section=section, name=name, github_size_kib=info["size"], dir=repo_dir,
            cloned=strategy.kind == "merge" and (repo_dir / ".git").exists(),
        ))
        verbose(f"discover: giellalt/{name}: {info['size'] / 1024:.0f} MiB on GitHub, "
                f"{'private' if info['private'] else 'public'}")
    return repos


def discover_local(langs: list[str], base: Path) -> list[Repo]:
    """Step 1, local: the corpus-LANG[-x-closed] directories in `base`
    (without asking GitHub)."""
    repos = []
    for lang in langs:
        for section, suffix in SECTIONS.items():
            name = f"corpus-{lang}{suffix}"
            repo_dir = base / name
            if not repo_dir.is_dir():
                verbose(f"discover: {repo_dir}: not there")
                continue
            verbose(f"discover: {repo_dir}")
            repos.append(Repo(lang=lang, section=section, name=name, github_size_kib=0,
                              dir=repo_dir, cloned=(repo_dir / ".git").exists()))
    return repos


# --- Step 2: plan and confirm -------------------------------------------------


def plan_local(repos: list[Repo]):
    """Step 2, local: use each analysed/ that has .jsonl files, as it is.
    What analysis it is comes from its manifest.json, if it has one."""
    for repo in repos:
        analysed = repo.dir / "analysed"
        jsonl = sum(1 for _ in analysed.rglob("*.jsonl")) if analysed.is_dir() else 0
        if jsonl == 0:
            repo.notes.append("no analysed/" if not analysed.is_dir() else
                              "no .jsonl files in analysed/ (an analysis in the old .xml format?)")
            continue
        repo.action = Action.USE
        try:
            manifest = json.loads((analysed / "manifest.json").read_text())
            repo.bundle = {
                "commit": manifest["commit"], "key": manifest["analyser"]["key"],
                "created": manifest["created"],
                "files_ok": manifest["files"]["ok"], "files_total": manifest["files"]["total"],
            }
        except (FileNotFoundError, ValueError, KeyError):
            repo.notes.append("no (readable) manifest.json: unknown what analysis this is")
        if repo.bundle is not None and jsonl != repo.bundle["files_ok"]:
            repo.notes.append(f"{jsonl} .jsonl files, but the manifest says "
                              f"{repo.bundle['files_ok']} were analysed")
        if (analysed / RECEIPT).exists():
            repo.notes.append("downloaded by update_korp.py (not checked for changes)")
        else:
            repo.notes.append(f"{jsonl} .jsonl files, not checked")


def load_cloudanalysis_download(path: Path):
    """cloudanalysis-download.py as a module, to ask cloudanalysis about the
    analyses the way it does (with its login for closed corpora)."""
    spec = importlib.util.spec_from_file_location("cloudanalysis_download", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("OpenCorpus", "ClosedCorpus", "get_json", "entry_from_manifest", "Error"):
        if not hasattr(module, name):
            fatal(f"{path}: has no {name} any more: update_korp.py needs updating")
    return module


def newest_analysis(ca, name: str) -> tuple[dict | None, bool]:
    """The newest analysis of repo `name` (an index entry), and whether there
    is an index (needed for --bundle). (None, False) if it has none."""
    src = ca.OpenCorpus() if name.count("-") == 1 else ca.ClosedCorpus(name)
    index = ca.get_json(src.url(f"bundles/{name}/index.json"))
    if index is not None and index["bundles"]:
        return index["bundles"][0], True
    manifest = ca.get_json(src.url(f"latest/{name}.json"))
    if manifest is None:
        return None, False
    return ca.entry_from_manifest(manifest), False


def bundle_id(bundle: dict) -> str:
    """What identifies an analysis: the commit analysed, and the analyser."""
    return f"{bundle['commit']}-{bundle['key']}"


def hash_files(analysed: Path) -> dict[str, str]:
    """sha256 of every file in `analysed` (but the receipt), by relative path."""
    hashes = {}
    for path in sorted(analysed.rglob("*")):
        if path.is_file() and path.name != RECEIPT:
            with open(path, "rb") as f:
                hashes[str(path.relative_to(analysed))] = hashlib.file_digest(f, "sha256").hexdigest()
    return hashes


def receipt_problem(analysed: Path, bundle: dict) -> str | None:
    """None if `analysed` is this script's download of `bundle`, with every
    file unchanged; else what's wrong."""
    try:
        receipt = json.loads((analysed / RECEIPT).read_text())
    except FileNotFoundError:
        return "not downloaded by update_korp.py (no receipt)"
    except ValueError:
        return f"its {RECEIPT} is broken"
    if receipt.get("bundle") != bundle_id(bundle):
        return f"an older analysis ({receipt.get('created', '?')[:10]}) than the newest"
    expected = receipt.get("files", {})
    actual = hash_files(analysed)
    changed = [p for p in expected if actual.get(p) != expected[p]]
    added = [p for p in actual if p not in expected]
    if changed or added:
        return (f"changed since the download ({len(changed)} changed or missing, "
                f"{len(added)} added, of {len(expected)} files)")
    return None


def plan_downloads(repos: list[Repo], strategy: DownloadStrategy, ca):
    """Step 2: ask cloudanalysis for the newest analysis of each repo (`ca`:
    load_cloudanalysis_download()), and plan what to do with it."""
    def ask(repo: Repo):
        try:
            return newest_analysis(ca, repo.name)
        except ca.Error as e:
            return e

    print(f"asking cloudanalysis about the analyses of {len(repos)} repos...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(ask, repos))

    for repo, answer in zip(repos, answers):
        if isinstance(answer, Exception):
            repo.blocker = f"cloudanalysis: {answer}"
            continue
        repo.bundle, repo.has_index = answer
        if repo.bundle is None:
            repo.notes.append("no analysis in cloudanalysis")
            continue
        plan_download(repo, strategy)


def plan_download(repo: Repo, strategy: DownloadStrategy):
    """Step 2, for one repo with an analysis: sets its action (or blocker),
    disk and notes (see "Reusing a download")."""
    download_size = repo.bundle.get("bytes")
    if download_size is None:
        repo.notes.append("size of the analysis unknown (no index): not in the estimate")
    # the .tar.zst is kept while it is unpacked
    download_disk = download_size * (ANALYSED_PER_COMPRESSED + 1) if download_size else 0

    if strategy.kind == "merge" and not repo.cloned:
        if not strategy.clone:
            repo.blocker = f"not cloned in {repo.dir.parent} (and no-clone was given)"
            return
        repo.action = Action.CLONE_DOWNLOAD
        repo.disk = repo.github_size_kib * 1024 * CLONE_PER_GITHUB_SIZE + download_disk
        return
    if repo.dir is None or not repo.dir.exists():
        repo.action = Action.DOWNLOAD
        repo.disk = download_disk
        return
    analysed = repo.dir / "analysed"
    if strategy.kind == "tempdir" and not analysed.exists():
        repo.blocker = f"{repo.dir} already exists (without an analysed/ to reuse)"
        return
    if strategy.kind == "merge" and git_tracks(repo.dir, "analysed"):
        repo.blocker = "analysed/ is tracked in git here: untrack it first (untrack_analysed.py)"
        return
    if not analysed.exists():
        repo.action = Action.DOWNLOAD
        repo.disk = download_disk
        return
    problem = receipt_problem(analysed, repo.bundle)
    if problem is None:
        repo.action = Action.REUSE
    elif strategy.replace_analysis:
        repo.action = Action.REPLACE
        repo.notes.append(f"analysed/ is {problem}")
        repo.disk = download_disk - dir_size(analysed)
    else:
        repo.blocker = (f"analysed/ already exists, and is {problem} "
                        "(delete it, or use replace-analysis)")


def plan_korp_mono(repos: list[Repo], base: Path | None, langs: list[str]):
    """Step 2, for step 4: what happens to each korp_mono/ (and the disk it
    takes). korp-mono-rs (like compile-cwb-mono) takes every corpus-LANG*
    directory in the root, so refuse what it would wrongly put into Korp: a
    korp_mono/ with no analysis to remake it from, and a
    corpus-LANG-x-sensitive with analyses."""
    for repo in repos:
        if repo.blocker:
            continue
        if repo.dir is None:
            # tempdir, a new directory: nothing there yet
            if repo.action.has_analysis and repo.bundle and "bytes" in repo.bundle:
                repo.korp_mono_size = int(repo.bundle["bytes"] * ANALYSED_PER_COMPRESSED
                                          * KORP_MONO_PER_ANALYSED)
                repo.disk += repo.korp_mono_size
            continue
        korp_mono = repo.dir / "korp_mono"
        if korp_mono.exists() and (repo.dir / ".git").exists() \
                and git_tracks(repo.dir, "korp_mono"):
            repo.blocker = "korp_mono/ is tracked in git here: it would be deleted and remade"
            continue
        if repo.action.has_analysis:
            if korp_mono.exists():
                repo.notes.append("korp_mono/ will be deleted and made again")
                repo.disk -= dir_size(korp_mono)
            if repo.action in (Action.REUSE, Action.USE):
                analysed_size = dir_size(repo.dir / "analysed")
            elif repo.bundle and "bytes" in repo.bundle:
                analysed_size = repo.bundle["bytes"] * ANALYSED_PER_COMPRESSED
            else:
                analysed_size = 0
            repo.korp_mono_size = int(analysed_size * KORP_MONO_PER_ANALYSED)
            repo.disk += repo.korp_mono_size
        elif korp_mono.exists():
            repo.blocker = ("has a korp_mono/, but no analysis to make it again from: "
                            "it would go into Korp as it is (delete it)")

    if base is not None:
        for lang in langs:
            sensitive = base / f"corpus-{lang}-x-sensitive"
            if (sensitive / "analysed").exists() or (sensitive / "korp_mono").exists():
                repos.append(Repo(
                    lang=lang, section="sensitive", name=sensitive.name, github_size_kib=0,
                    dir=sensitive,
                    blocker=("sensitive corpora don't go into Korp (yet), but korp-mono-rs "
                             "would take this one: move its analysed/ and korp_mono/ away"),
                ))


def plan_config(repos: list[Repo], yes: bool):
    """Step 2, for step 6: the categories with no corpus config to copy, as
    far as can be seen before compiling (from the analysed/ that are there
    already: not with tempdir). The user will be asked to write it in step
    6; with --yes they can't be, so it's a blocker."""
    for repo in repos:
        analysed = repo.dir / "analysed" if repo.dir else None
        if repo.blocker or not repo.action.has_analysis or not analysed or not analysed.is_dir():
            continue
        source = config_source(repo.lang)
        for category in sorted(p.name for p in analysed.iterdir() if p.is_dir()):
            if (category != "hist" and not dated_yamls(source, repo.lang, category)
                    and other_language_yaml(repo.lang, category) is None):
                what = (f"{category}: no corpus config in {source.relative_to(REPO_DIR)} "
                        f"to copy ({repo.lang}_{category}_*.yaml)")
                if yes:
                    repo.blocker = f"{what}: write one (it can't be asked for with --yes)"
                    break
                repo.notes.append(f"{what}; you'll be asked to write one (step 6)")


def compile_disk(repos: list[Repo], work_dir: Path) -> int:
    """Step 2, for step 5: the most the CWB corpora take in the work dir, in
    bytes. The languages are compiled one by one, and each one's .vrt files
    are deleted after, so: the corpora of all of them, plus the most one of
    them takes while it's compiled, less the earlier runs' output (replaced)."""
    per_lang: dict[str, int] = {}
    for repo in with_analysis(repos):
        if not repo.blocker:
            per_lang[repo.lang] = per_lang.get(repo.lang, 0) + repo.korp_mono_size
    if not per_lang:
        return 0
    lasting = sum(int(size * CWB_PER_KORP_MONO) for size in per_lang.values())
    peak = max(int(size * (COMPILE_PEAK_PER_KORP_MONO - CWB_PER_KORP_MONO))
               for size in per_lang.values())
    earlier = sum(dir_size(work_dir / lang / "compiled") for lang in per_lang
                  if (work_dir / lang / "compiled").is_dir())
    return lasting + peak - earlier


def describe_bundle(bundle: dict | None) -> str:
    if bundle is None:
        return "-"
    size = f", {human(bundle['bytes'])} packed" if "bytes" in bundle else ""
    return f"{bundle['created'][:10]}, {bundle['files_ok']}/{bundle['files_total']} files{size}"


def print_plan(repos: list[Repo], base: Path | None, strategy: DownloadStrategy,
               work_dir: Path, steps: list[str]) -> bool:
    """Step 2: show the plan, and the disk space estimate. False if the run
    can't go on (a blocker, or too little disk space)."""
    where = base if base is not None else "a new directory in /var/tmp"
    into = "in" if strategy.kind == "local" else "into"
    print(f"\nanalyses ({strategy.kind}: {into} {where}):")
    width = max(len(r.name) for r in repos)
    for repo in repos:
        action = "BLOCKED" if repo.blocker else repo.action.value
        print(f"  {repo.name:{width}}  {action:15}  {describe_bundle(repo.bundle)}")
        for note in repo.notes:
            print(f"  {'':{width}}    {note}")
        if repo.blocker:
            print(f"  {'':{width}}    {repo.blocker}")
    ok = not any(repo.blocker for repo in repos)

    # where the analyses and korp_mono go, and the work dir (the CWB
    # corpora): one estimate if they're on the same file system
    where = base if base is not None else Path("/var/tmp")
    needs = [(where, sum(repo.disk for repo in repos if not repo.blocker))]
    if STEP_COMPILE in steps:
        cwb = compile_disk(repos, work_dir)
        if same_filesystem(where, work_dir):
            needs[0] = (where, needs[0][1] + cwb)
        else:
            needs.append((work_dir, cwb))
    print()
    for path, need in needs:
        free = free_bytes(path)
        on = f" (in {path})" if len(needs) > 1 else ""
        print(f"disk{on}: about {human(need)} needed (estimated), {human(free)} free")
        if free - need < MIN_FREE:
            print(f"not enough disk space: at least {human(MIN_FREE)} must stay free",
                  file=sys.stderr)
            ok = False
    if not ok:
        print("\nnothing done: fix the problems above first", file=sys.stderr)
    return ok


# --- Step 3: download ---------------------------------------------------------


def download(repos: list[Repo], strategy: DownloadStrategy, tools: Tools,
             base: Path | None) -> Path:
    """Step 3: for each repo to download: clone it (if planned), delete its
    analysed/ (replace), and run cloudanalysis-download.py --no-convert in
    it, pinned to the analysis of the plan (--bundle); then write the
    receipt. Returns `base` (made now, for a new tempdir)."""
    if strategy.kind == "tempdir" and base is None:
        base = Path(tempfile.mkdtemp(dir="/var/tmp", prefix="update_korp-"))
        print(f"downloading into {base}\n  (to continue from there in a later run: "
              f"--download-strategy=tempdir,dir={base})")
        for repo in repos:
            repo.dir = base / repo.name

    todo = [repo for repo in repos if repo.action.downloads]
    for i, repo in enumerate(todo, 1):
        print(f"\n[{i}/{len(todo)}] {repo.name}: {repo.action.value}")
        if free_bytes(repo.dir) - repo.disk < MIN_FREE:
            fatal(f"not enough disk space left for {repo.name} "
                  f"(about {human(repo.disk)} needed, {human(free_bytes(repo.dir))} free)")
        if repo.action is Action.CLONE_DOWNLOAD:
            run(["gh", "repo", "clone", f"giellalt/{repo.name}", str(repo.dir), "--", "--quiet"])
        elif repo.action is Action.REPLACE:
            verbose(f"  deleting {repo.dir / 'analysed'}")
            shutil.rmtree(repo.dir / "analysed")
        repo.dir.mkdir(parents=True, exist_ok=True)

        cmd = [sys.executable, str(tools.cloudanalysis_download), "--no-convert"]
        if repo.has_index:
            # exactly the analysis in the plan, even if a newer one came since
            cmd += ["--bundle", bundle_id(repo.bundle)]
        run(cmd, cwd=repo.dir)

        analysed = repo.dir / "analysed"
        manifest = json.loads((analysed / "manifest.json").read_text())
        got = f"{manifest['commit']}-{manifest['analyser']['key']}"
        if got != bundle_id(repo.bundle):
            fatal(f"{repo.name}: downloaded the analysis {got}, "
                  f"but the plan was {bundle_id(repo.bundle)}")
        verbose(f"  writing {analysed / RECEIPT}")
        (analysed / RECEIPT).write_text(json.dumps({
            "bundle": got,
            "created": repo.bundle["created"],
            "files": hash_files(analysed),
        }, indent=1) + "\n")
    return base


# --- Step 4: analysed -> korp_mono --------------------------------------------


def korp_mono(repos: list[Repo], base: Path, tools: Tools, work_dir: Path,
              no_fill_gen: list[str]):
    """Step 4, per language: delete the korp_mono/ of its repos (a document
    that was removed must not stay behind), and run korp-mono-rs, with its
    log in <work dir>/LANG/korp-mono/korp-mono-LANG.log. Its gen-fail lines
    are for the language's generator authors, and its meta lines for the
    corpus maintainers (the readme of korp-mono-rs describes the log).

    korp-mono-rs skips analysed/hist/ (see gen-altorth-korps/). It converts
    what it can and exits 1 if any file failed (e.g. a header that doesn't
    follow corpus.dtd): then the run stops, since Korp would get incomplete
    corpora. As a second check, every .jsonl must have its .xml."""
    langs = by_lang(repos)
    for i, (lang, lang_repos) in enumerate(langs.items(), 1):
        print(f"\n[{i}/{len(langs)}] korp-mono-rs {lang} "
              f"({', '.join(r.name for r in lang_repos)})")
        for repo in lang_repos:
            if (repo.dir / "korp_mono").exists():
                verbose(f"  deleting {repo.dir / 'korp_mono'}")
                shutil.rmtree(repo.dir / "korp_mono")
        log_file = work_dir / lang / "korp-mono" / f"korp-mono-{lang}.log"
        cmd = [*tools.korp_mono_rs, "--root", str(base), "--log-file", str(log_file), lang]
        if lang in no_fill_gen:
            cmd.append("--no-fill-gen")
        run(cmd, failed=(f"korp-mono-rs {lang}: files failed to convert (see above); stopping, "
                         "so that Korp doesn't get incomplete corpora. What was converted is "
                         f"in the korp_mono/ of the repos, the log is {log_file}"))

        for repo in lang_repos:
            analysed, made_dir = repo.dir / "analysed", repo.dir / "korp_mono"
            made = {p.relative_to(made_dir).with_suffix("") for p in made_dir.rglob("*.xml")}
            missing = [p for p in analysed.rglob("*.jsonl")
                       if p.relative_to(analysed).parts[0] != "hist"
                       and p.relative_to(analysed).with_suffix("") not in made]
            if missing:
                shown = ", ".join(str(p.relative_to(analysed)) for p in missing[:3])
                more = f", ... ({len(missing)} in all)" if len(missing) > 3 else ""
                fatal(f"{repo.name}: no korp_mono file made for {shown}{more}, "
                      "though korp-mono-rs succeeded")
        print(f"  log: {log_file}")


# --- Step 5: korp_mono -> CWB -------------------------------------------------


@dataclass
class Compiled:
    """The CWB corpora of one language, made by compile-cwb-mono."""
    lang: str
    # with registry/ and data/: what `manage data upload --cwb-dir` takes
    cwb_dir: Path
    # the corpus ids, e.g. sme_admin_20261211 (lowercase: the names of the
    # registry files)
    corpora: list[str]


def make_cwb_wrappers(bin_dir: Path, container: list[str], out_dir: Path):
    """Write a script for each of CWB_TOOLS into `bin_dir`, which runs the
    tool in CWB_IMAGE, with `out_dir` mounted at the same path. For
    compile-cwb-mono, with `bin_dir` first on its PATH: all the paths it
    gives the CWB tools are in its --out-dir (give it as an absolute path)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.absolute()
    for tool in CWB_TOOLS:
        cmd = [*container, "--volume", f"{out_dir}:{out_dir}", CWB_IMAGE, tool]
        script = bin_dir / tool
        script.write_text(
            "#!/bin/sh\n"
            f"# {tool} from {CWB_IMAGE} (written by update_korp.py)\n"
            f'exec {shlex.join(cmd)} "$@"\n'
        )
        script.chmod(0o755)


def compile_cwb(repos: list[Repo], base: Path, tools: Tools, work_dir: Path) -> list[Compiled]:
    """Step 5, per language: compile-cwb-mono, into <work dir>/LANG/compiled:
    one CWB corpus per category, LANG_CATEGORY_YYYYMMDD (today, so the new
    corpora never collide with the live ones), in compiled/cwb/{registry,data}.
    It shuffles the sentences of every document (closed corpora must not be
    readable), so Korp's context/within must be at most 1 sentence. Its .vrt
    files (compiled/vrts/, only cwb-encode's input) are deleted after. The
    CWB tools are run from PATH, or else from CWB_IMAGE (make_cwb_wrappers())."""
    compiled = []
    langs = by_lang(repos)
    for i, lang in enumerate(langs, 1):
        print(f"\n[{i}/{len(langs)}] compile-cwb-mono {lang}")
        out_dir = work_dir / lang / "compiled"
        env = None
        if tools.cwb_container is not None:
            bin_dir = work_dir / lang / "cwb-bin"
            make_cwb_wrappers(bin_dir, tools.cwb_container, out_dir)
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            verbose(f"  the CWB tools: from {CWB_IMAGE}, through {bin_dir}")
        run([*tools.compile_cwb_mono, "--root", str(base), "--out-dir", str(out_dir), lang],
            env=env)
        shutil.rmtree(out_dir / "vrts", ignore_errors=True)

        # every corpus must have its registry file and data
        cwb_dir = out_dir / "cwb"
        corpora = sorted(p.name for p in (cwb_dir / "registry").iterdir())
        if not corpora:
            fatal(f"compile-cwb-mono made no corpora for {lang} (in {cwb_dir})")
        for corpus in corpora:
            data = cwb_dir / "data" / corpus
            if not data.is_dir() or not any(data.iterdir()):
                fatal(f"compile-cwb-mono: {corpus} has a registry file, but no data in {data}")
        print(f"  {len(corpora)} corpora ({human(dir_size(cwb_dir))}): {', '.join(corpora)}")
        compiled.append(Compiled(lang=lang, cwb_dir=cwb_dir, corpora=corpora))
    return compiled


# --- Step 6: corpus config ----------------------------------------------------


def config_source(lang: str) -> Path:
    """The config the staging config is made from: the staging config, if
    there is one (it has the newest corpora), or else the language's."""
    target = CONFIG_DIR / staging(lang)
    return target if target.is_dir() else CONFIG_DIR / lang


def dated_yamls(config: Path, lang: str, category: str) -> list[Path]:
    """The yamls in `config` of the dated corpora of `lang` and `category`
    (e.g. sme_news_20211118.yaml), oldest first."""
    found = []
    for path in (config / "corpora").glob(f"{lang}_{category}_*.yaml"):
        m = DATED_ID.fullmatch(path.stem)
        if m and m["lang"] == lang and m["category"] == category:
            found.append(path)
    return sorted(found, key=lambda p: p.stem)


def other_language_yaml(lang: str, category: str) -> Path | None:
    """For a category new to `lang`: the yaml of the category to copy from
    another language. They are mostly the same in all languages ("Science
    texts"), so: the most common variant (title, description and mode), the
    newest of those."""
    variants: dict[str, list[Path]] = {}
    for path in CONFIG_DIR.glob(f"*/corpora/*_{category}_*.yaml"):
        m = DATED_ID.fullmatch(path.stem)
        if not m or m["category"] != category or m["lang"] == lang:
            continue
        text = path.read_text()
        start = text.find("\ntitle:")
        end = text.find("\npos_attributes:")
        variants.setdefault(text[start:end] if 0 <= start < end else text, []).append(path)
    if not variants:
        return None
    paths = max(variants.values(), key=len)
    return max(paths, key=lambda p: DATED_ID.fullmatch(p.stem)["date"])


def registry_attributes(registry: Path) -> set[str]:
    """The attributes of a CWB corpus, from its registry file: positional
    (word, lemma, ...) and structural (text_title, ...)."""
    names = set()
    for line in registry.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ATTRIBUTE", "STRUCTURE"):
            names.add(parts[1])
    return names


def struct_lines(attributes: list[str]) -> list[str]:
    """`attributes` as the items of a yaml's struct_attributes."""
    return [f"  - {a}: {a}\n" for a in attributes]


def adapt_yaml(text: str, corpus: str, present: set[str],
               presets: set[str]) -> tuple[str, list[str], list[str]]:
    """The corpus yaml `text`, made the yaml of `corpus`, whose data has the
    attributes `present`: the id changed; the positional attributes the
    data doesn't have (and `word`) left out; and the struct_attributes made
    those of STRUCT_ATTRIBUTES that the data has and there is a preset for
    (`presets`). Returns the new text, and the attributes left out and
    added.

    It's edited as text, to keep it as it was written: the corpus yamls list
    their attributes as `  - name: preset`, one per line."""
    struct = [a for a in STRUCT_ATTRIBUTES if a in present and a in presets]
    out, dropped, listed_struct = [], [], []
    section = None
    ids = 0
    for line in text.splitlines(keepends=True):
        top = re.match(r"([A-Za-z_]+):", line)
        if top:
            section = top[1]
            if section == "id":
                line = f"id: {corpus}\n"
                ids += 1
            elif section == "struct_attributes":
                out.append(line)
                out.extend(struct_lines(struct))
                continue
        elif section in ("pos_attributes", "struct_attributes"):
            item = re.match(r"\s*-\s*([\w-]+)\s*:", line)
            if section == "struct_attributes":
                # replaced by the list above (blank lines too)
                if item and item[1] not in listed_struct:
                    listed_struct.append(item[1])
                continue
            # word is Korp's own attribute, not a preset: listing it only
            # gives the warning "Attribute preset 'word' ... does not exist"
            if item and (item[1] not in present or item[1] == "word"):
                if item[1] not in dropped:
                    dropped.append(item[1])
                continue
        out.append(line)
    if ids != 1:
        raise ValueError(f"expected one `id:` line, found {ids}")
    if not re.search(r"^struct_attributes:", text, re.M):
        out.append("struct_attributes:\n")
        out.extend(struct_lines(struct))
    dropped += [a for a in listed_struct if a not in struct]
    added = [a for a in struct if a not in listed_struct]
    return "".join(out), dropped, added


@dataclass
class CorpusYaml:
    """The yaml of one new corpus, in the staging config."""
    corpus: str
    # the yaml it's made from (None: there is none to copy)
    template: Path | None = None
    # the corpora (ids) whose yaml it replaces: they're deleted
    replaces: list[str] = field(default_factory=list)
    # the template is another language's (a category new to this language)
    other_language: bool = False
    text: str = ""
    # attributes in the template that the new yaml doesn't have (not in the
    # data, or not in STRUCT_ATTRIBUTES), and those it has that the
    # template doesn't
    dropped: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    # structural attributes in the data that it doesn't show (no preset)
    unshown: list[str] = field(default_factory=list)


@dataclass
class ConfigPlan:
    """The staging config of one language."""
    lang: str
    source: Path
    target: Path
    yamls: list[CorpusYaml]
    # presets from SHARED_ATTRIBUTES to copy into the target (over its own)
    presets: list[Path] = field(default_factory=list)


def plan_corpus_config(compiled: list[Compiled]) -> list[ConfigPlan]:
    """Step 6, the plan: what goes into corpus_configs/LANG-staging/, which
    starts as a copy of corpus_configs/LANG/ (the first time; after that,
    it's built on).

    A corpus's yaml says which mode it is in, so a new corpus only needs its
    own yaml: a copy of the yaml of the corpus it replaces (the newest
    LANG_CATEGORY_<date>), adapted to the data (adapt_yaml(); the attributes
    in the data come from the registry file), and the one it replaces is
    deleted (`manage data upload` takes the corpora the config has yamls
    for). A category new to the language is copied from another language
    (other_language_yaml()); only a category no language has needs the user
    to write its yaml. The other corpora (parallel ones, categories not
    compiled now, ...) stay as they are."""
    plans = []
    for c in compiled:
        source = config_source(c.lang)
        if not source.is_dir():
            fatal(f"no corpus config to start from: {source} doesn't exist")
        own = {p.stem for p in (source / "attributes" / "structural").glob("*.yaml")}
        shared = {p.stem: p for p in (SHARED_ATTRIBUTES / "structural").glob("*.yaml")}
        presets = own | set(shared)
        yamls = [corpus_yaml(c, corpus, source, presets) for corpus in c.corpora]
        used = {a for y in yamls for a in STRUCT_ATTRIBUTES if struct_lines([a])[0] in y.text}
        plans.append(ConfigPlan(
            lang=c.lang, source=source, target=CONFIG_DIR / staging(c.lang), yamls=yamls,
            presets=[shared[a] for a in sorted(used) if a in shared],
        ))
    return plans


def corpus_yaml(c: Compiled, corpus: str, source: Path, presets: set[str]) -> CorpusYaml:
    """The yaml of the new corpus `corpus` (see plan_corpus_config())."""
    m = DATED_ID.fullmatch(corpus)
    if not m:
        fatal(f"compile-cwb-mono made {corpus}, which isn't LANG_CATEGORY_YYYYMMDD")
    y = CorpusYaml(corpus=corpus)
    earlier = dated_yamls(source, c.lang, m["category"])
    if earlier:
        y.template = earlier[-1]
        y.replaces = [p.stem for p in earlier if p.stem != corpus]
    else:
        y.template = other_language_yaml(c.lang, m["category"])
        y.other_language = y.template is not None
    if y.template is None:
        return y
    present = registry_attributes(c.cwb_dir / "registry" / corpus)
    try:
        y.text, y.dropped, y.added = adapt_yaml(y.template.read_text(), corpus, present, presets)
    except ValueError as e:
        fatal(f"{y.template}: {e}")
    y.unshown = sorted(a for a in present if a in STRUCT_ATTRIBUTES and a not in presets)
    return y


def print_config_plan(plans: list[ConfigPlan]):
    """Step 6: show the plan (with -v, a diff of each yaml)."""
    for plan in plans:
        target = plan.target.relative_to(REPO_DIR)
        if plan.source == plan.target:
            print(f"\n{target}:")
        else:
            print(f"\n{target} (new: a copy of {plan.source.relative_to(REPO_DIR)}):")
        width = max(len(y.corpus) for y in plan.yamls)
        for y in plan.yamls:
            if y.template is None:
                print(f"  {y.corpus:{width}}  NO CONFIG TO COPY: you'll be asked to write one")
                continue
            what = f"from {y.template.name}"
            if y.other_language:
                what = (f"NEW CATEGORY: from {y.template.relative_to(CONFIG_DIR)} "
                        f"(no {plan.lang} one; check its title and description)")
            if y.replaces:
                what += f", replacing {', '.join(y.replaces)}"
            print(f"  {y.corpus:{width}}  {what}")
            if y.dropped:
                print(f"  {'':{width}}    without {', '.join(y.dropped)}")
            if y.added:
                print(f"  {'':{width}}    showing also {', '.join(y.added)}")
            if VERBOSE:
                diff = difflib.unified_diff(
                    y.template.read_text().splitlines(keepends=True),
                    y.text.splitlines(keepends=True),
                    fromfile=str(y.template.relative_to(REPO_DIR)),
                    tofile=str((plan.target / "corpora" / f"{y.corpus}.yaml").relative_to(REPO_DIR)),
                )
                for line in diff:
                    print(f"      {line}", end="" if line.endswith("\n") else "\n")
        if plan.presets:
            print(f"  presets from {SHARED_ATTRIBUTES.relative_to(REPO_DIR)}: "
                  + ", ".join(p.stem for p in plan.presets))
        unshown = sorted({a for y in plan.yamls for a in y.unshown})
        if unshown:
            print("  in the data, but not shown: no preset for " + ", ".join(unshown)
                  + f" (add one to {SHARED_ATTRIBUTES.relative_to(REPO_DIR)}/structural)")


def write_corpus_config(plans: list[ConfigPlan], yes: bool):
    """Step 6: write each staging config: a copy of the language's config
    (the first time), the shared presets, the new corpora's yamls (and the
    ones they replace deleted). A new corpus with no yaml to copy: ask the
    user to write it (without being able to ask: stop before writing)."""
    missing = [y.corpus for plan in plans for y in plan.yamls if y.template is None]
    if missing and not can_ask(yes):
        fatal(f"no corpus config to copy for {', '.join(missing)}, and it can't be "
              "asked for (--yes, or no terminal): nothing written")
    for plan in plans:
        if not plan.target.exists():
            shutil.copytree(plan.source, plan.target)
            verbose(f"  copied {plan.source} to {plan.target}")
        for preset in plan.presets:
            dest = plan.target / "attributes" / "structural" / preset.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(preset, dest)
        corpora = plan.target / "corpora"
        for y in plan.yamls:
            if y.template is not None:
                (corpora / f"{y.corpus}.yaml").write_text(y.text)
                for old in y.replaces:
                    (corpora / f"{old}.yaml").unlink(missing_ok=True)
        for y in plan.yamls:
            if y.template is None:
                ask_for_yaml(corpora, y.corpus)
        print(f"  wrote {plan.target.relative_to(REPO_DIR)} "
              f"({len(plan.yamls)} corpora; not committed)")


def ask_for_yaml(corpora: Path, corpus: str):
    """Ask the user to write the yaml of `corpus` in `corpora`, until it's
    there, with its id."""
    path = corpora / f"{corpus}.yaml"
    while not path.exists() or not re.search(rf"^id:\s*{corpus}\s*$", path.read_text(), re.M):
        example = next((p for p in sorted(corpora.glob("*.yaml")) if DATED_ID.fullmatch(p.stem)),
                       None)
        print(f"\n{corpus} is a new corpus, with no config to copy. Write\n"
              f"  {path}\n"
              f"with `id: {corpus}`"
              + (f" (e.g. from a copy of {example.name}, with its title and description\n"
                 f"  changed)" if example else ""))
        if input("press Enter when it's written (q: stop) ").strip().lower() == "q":
            fatal("stopped: the corpus config isn't complete")


# --- Step 7: publish ----------------------------------------------------------


def manage(tools: Tools, *args: str):
    """Run manage, showing its output; exit if it fails."""
    run([*tools.manage, *args], cwd=MANAGE_DIR)


def manage_output(tools: Tools, *args: str) -> str:
    """Run manage, and return its output; exit if it fails."""
    verbose(f"  $ manage {shlex.join(args)}")
    result = subprocess.run([*tools.manage, *args], cwd=MANAGE_DIR,
                            capture_output=True, text=True)
    if result.returncode != 0:
        fatal(f"`manage {shlex.join(args)}` failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def worker_exists(url: str) -> bool:
    """Is a Worker deployed at the workers.dev `url`? Without one, Cloudflare
    answers 404 with error code 1042. (The frontend is static assets: this
    doesn't start the container.)"""
    status, body = http_get(url + "/")
    return not (status == 404 and "1042" in body)


def publish(compiled: list[Compiled], tools: Tools, yes: bool) -> dict[str, str]:
    """Step 7, per language: upload the new corpora and the staging config
    as a new release of LANG-staging in R2 (langs/LANG-staging/). The corpora
    the config lists that weren't compiled now are taken from R2: from
    LANG-staging's current release, or else LANG's (nothing is copied: the
    archives are stored by content). Then restart korp-LANG-staging, so that
    a new container fetches the release; or, the first time, deploy it
    (after asking: it builds the frontend and the backend image, and needs
    docker and npx). Returns the Workers' URLs, per language."""
    urls = {}
    for i, c in enumerate(compiled, 1):
        name = staging(c.lang)
        print(f"\n[{i}/{len(compiled)}] publish {name}")
        manage(tools, "data", "upload", c.lang, "--staging",
               "--cwb-dir", str(c.cwb_dir), "--config-dir", str(CONFIG_DIR))
        url = manage_output(tools, "url", c.lang, "--staging")
        if worker_exists(url):
            manage(tools, "restart", c.lang, "--staging")
        else:
            print(f"  korp-{name} isn't deployed yet: deploying it (builds the frontend and "
                  "the backend image, and pushes the image)")
            for tool in ("docker", "npx"):
                if shutil.which(tool) is None:
                    fatal(f"deploying korp-{name} needs {tool}, which isn't on PATH")
            if not confirm(f"deploy korp-{name}?", yes):
                fatal(f"korp-{name} not deployed: the release is uploaded, deploy it with "
                      f"`manage deploy {c.lang} --staging` (in {MANAGE_DIR})")
            manage(tools, "deploy", c.lang, "--staging")
        urls[c.lang] = url
    return urls


# --- Step 8: verify -----------------------------------------------------------


def api_json(url: str, what: str) -> dict:
    """GET an API `url` and parse its JSON. While the container starts
    (no answer, or a 5xx), retried for START_TIMEOUT."""
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        status, body = http_get(url, timeout=START_TIMEOUT)
        if status == 200:
            return json.loads(body)
        if (status == 0 or status >= 500) and time.monotonic() < deadline:
            verbose(f"  {what}: {status or 'no answer'}, retrying")
            time.sleep(5)
            continue
        raise RuntimeError(f"{what}: HTTP {status}: {body[:300]}")


def mode_config(api: str, mode: str) -> dict:
    return api_json(f"{api}/corpora/config?mode={urllib.parse.quote(mode)}",
                    f"corpus config ({mode})")


def verify(compiled: list[Compiled], urls: dict[str, str], tools: Tools) -> list[str]:
    """Step 8: check each staging instance (verify_config(),
    verify_corpora()). Returns the problems."""
    problems = []
    for c in compiled:
        url, name = urls[c.lang], staging(c.lang)
        print(f"\nverify {name} ({url})")
        production_api = manage_output(tools, "url", c.lang) + "/api"
        try:
            problems += verify_config(url + "/api", production_api, c)
            problems += verify_corpora(url + "/api", c)
        except (RuntimeError, ValueError, KeyError) as e:
            problems.append(f"{name}: {e}")
    return problems


def verify_config(api: str, production_api: str, c: Compiled) -> list[str]:
    """The corpus config of every mode loads, the new corpora are in it, and
    it has no warnings (e.g. a preset that doesn't exist) that production
    (korp-LANG) doesn't have too: the corpora that weren't remade keep their
    yamls, warts and all."""
    name = staging(c.lang)
    problems = []
    config = api_json(f"{api}/corpora/config", "corpus config")
    in_config = set()
    for mode in config.get("modes", []):
        m = mode["mode"]
        cfg = config if m == config.get("mode", "default") else mode_config(api, m)
        in_config |= set(cfg.get("corpora", {}))
        warnings = cfg.get("warnings") or []
        if not warnings:
            continue
        try:
            known = set(mode_config(production_api, m).get("warnings") or [])
        except (RuntimeError, ValueError):
            known = set()
        old = [w for w in warnings if w in known]
        if old:
            print(f"  corpus config ({m}): {len(old)} warnings that {c.lang} has too, e.g.: {old[0]}")
        problems += [f"{name}: corpus config ({m}): {w}" for w in warnings if w not in known]
    problems += [f"{name}: {corpus} is in no mode of the corpus config"
                 for corpus in c.corpora if corpus not in in_config]
    return problems


def verify_corpora(api: str, c: Compiled) -> list[str]:
    """/corpora/info gives each new corpus a size, and [pos="N"] on each
    gives hits."""
    name = staging(c.lang)
    problems = []
    info = api_json(f"{api}/corpora/info?corpora={','.join(c.corpora)}", "corpus info")
    for corpus in c.corpora:
        size = info.get("corpora", {}).get(corpus, {}).get("info", {}).get("size")
        if not size:
            problems.append(f"{name}: /corpora/info: {corpus} has no tokens ({size!r})")
            continue
        cqp = urllib.parse.quote('[pos="N"]')
        hits = api_json(f"{api}/concordance?corpora={corpus}&cqp={cqp}&limit=1",
                        f"query on {corpus}").get("total_hits", 0)
        print(f"  {corpus}: {size} tokens, {hits} nouns")
        if not hits:
            problems.append(f'{name}: {corpus}: no hits for [pos="N"]')
    return problems


# --- main ---------------------------------------------------------------------


def absolute_path(arg: str) -> Path:
    return Path(arg).expanduser().absolute()


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("--langs", help="comma-separated languages to update (default: all)")
    parser.add_argument("--yes", help="don't ask for confirmation before starting", action="store_true")
    parser.add_argument(
        "--no-fill-gen", default="", metavar="LANGS",
        help="comma-separated languages to make korp_mono without the generator\n"
             "(the lemmas of compounds and derivations are then the generator input)",
    )
    parser.add_argument(
        "--work-dir", type=absolute_path,
        default=Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "update_korp",
        metavar="DIR",
        help="where logs and the compiled corpora go (default: ~/.cache/update_korp)",
    )
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="show more of what is done (e.g. where each tool was found)")
    parser.add_argument(
        "--korp-mono-rs", type=absolute_path, default=os.environ.get("KORP_MONO_RS"),
        metavar="PATH",
        help="korp-mono-rs: its crate directory (built with cargo), or the binary\n"
             "(default: $KORP_MONO_RS; required)",
    )
    parser.add_argument(
        "--download-strategy", type=parse_download_strategy,
        default=DownloadStrategy(kind="merge"), metavar="STRATEGY",
        help=DOWNLOAD_STRATEGY_HELP,
    )
    args = parser.parse_args()

    if args.langs is None:
        args.langs = KORP_LANGS
    else:
        args.langs = [lang.strip() for lang in args.langs.split(",")]
        if unknown := [lang for lang in args.langs if lang not in KORP_LANGS]:
            parser.error(f"--langs: not a Korp language: {', '.join(unknown)} "
                         f"(the Korp languages: {', '.join(KORP_LANGS)})")
    args.no_fill_gen = [lang.strip() for lang in args.no_fill_gen.split(",") if lang.strip()]
    return args


def main() -> int:
    global VERBOSE
    # the tools this runs write to the same terminal: keep the order
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    VERBOSE = args.verbose
    strategy = args.download_strategy

    # step 0: preflight
    steps = ALL_STEPS  # TODO: the steps to run, from the arguments
    if strategy.kind == "local":
        # no GitHub, no cloudanalysis: nothing that needs the network
        steps = [step for step in steps if step not in (STEP_DISCOVER, STEP_DOWNLOAD)]
    tools = preflight(args, steps)

    # where the analyses are or go: the root with the corpus-* dirs (merge,
    # local), or the directory (tempdir; None: a new one, made in step 3)
    if strategy.kind in ("merge", "local"):
        base = strategy.root if strategy.root is not None else find_gut_root()
    else:
        base = strategy.dir

    # steps 1 and 2: discover, plan and confirm
    if strategy.kind == "local":
        repos = discover_local(args.langs, base)
        if not repos:
            fatal(f"no corpus-* directories in {base} for {', '.join(args.langs)}")
        plan_local(repos)
    else:
        repos = discover(args.langs, strategy, base)
        if not repos:
            fatal(f"no corpus repos on GitHub for {', '.join(args.langs)}")
        plan_downloads(repos, strategy, load_cloudanalysis_download(tools.cloudanalysis_download))
    plan_korp_mono(repos, base, args.langs)
    if STEP_CONFIG in steps:
        plan_config(repos, args.yes)
    if not print_plan(repos, base, strategy, args.work_dir, steps):
        return 1
    if not with_analysis(repos):
        fatal("no analyses to make Korp corpora from")
    if not confirm("\ngo on?", args.yes):
        return 1

    # step 3: download
    if strategy.kind != "local":
        base = download(repos, strategy, tools, base)

    # step 4: analysed -> korp_mono
    korp_mono(repos, base, tools, args.work_dir, args.no_fill_gen)

    # step 5: korp_mono -> CWB
    compiled = compile_cwb(repos, base, tools, args.work_dir)

    # step 6: corpus config
    plans = plan_corpus_config(compiled)
    print_config_plan(plans)
    if not confirm("\nwrite the corpus config?", args.yes):
        return 1
    write_corpus_config(plans, args.yes)

    # step 7: publish
    urls = publish(compiled, tools, args.yes)

    # step 8: verify
    problems = verify(compiled, urls, tools)
    if problems:
        print("\nthe staging instances have problems:", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        print("\nto go back to the previous release of one: "
              "`manage data rollback LANG --staging` and `manage restart LANG --staging` "
              f"(in {MANAGE_DIR})", file=sys.stderr)
        return 1
    print("\ndone: the staging instances have the new corpora:")
    for c in compiled:
        print(f"  {urls[c.lang]}")
    configs = ", ".join(str((CONFIG_DIR / staging(c.lang)).relative_to(REPO_DIR)) for c in compiled)
    print(f"their config ({configs}) isn't committed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
