#!/usr/bin/env python3

"""update_korp.py - update Korp instances with the newest analysed corpora

Rebuilds the corpora of one or more Korp languages from the latest analyses,
and publishes them to the live Korp instances (korp-<lang> on Cloudflare).

For each language, it:

  1. finds out which corpus repositories the language has on GitHub
     (corpus-LANG, corpus-LANG-x-closed)
  2. downloads the analyses of those from cloudanalysis
  3. turns the analyses into Korp's input format, and compiles them to CWB
  4. writes the Korp corpus config for the new corpora
  5. uploads corpora and config as a new release, and restarts the instance

Before downloading anything, it shows what it is about to do, and asks for
confirmation (skip with --yes). A release that turns out bad can be rolled
back with `manage data rollback LANG`.

By default all languages are updated; use --langs to choose.
"""

# How it works
# ============
#
# Each step is done for all selected languages before the next starts, so
# that problems (missing repos, missing tools, not enough disk space) show up
# before hours have been spent compiling.
#
# Step 0: preflight (preflight())
#   Finds and checks every tool the run needs, and reports all problems at
#   once. The Rust tools are built here, once (cargo tells where the binary
#   is). The CWB tools come from PATH, or else from the public image
#   giellatekno.azurecr.io/corpusworkbench, run with docker or podman.
#   With -v, it shows what it looked for, where, and what it found.
#   With --download-strategy=local, steps 1-3 use only what is on disk (no
#   network): the corpus-* directories in the root, and the .jsonl files in
#   their analysed/, as they are (see discover_local(), plan_local()).
#
# Step 1: discover (discover())
#   For each lang and section (corpus-LANG, corpus-LANG-x-closed): does the
#   repo exist on GitHub (and how big is it, for the disk space estimate),
#   and where does its analysed/ go: in the clone under the root (merge, the
#   default), or in DIR/corpus-xxx/ (tempdir).
#
# Step 2: plan and confirm (plan_downloads(), print_plan(), confirm())
#   Asks cloudanalysis for the newest analysis of each repo, decides what to
#   do with it (see "Reusing a download" below), estimates the disk space
#   needed, shows it all, and asks for confirmation (unless --yes).
#
# Step 3: download (download())
#   For each repo: clone it if needed (merge), delete analysed/ if
#   replace-analysis, and run giella-core's cloudanalysis-download.py
#   --no-convert in its directory, pinned to the analysis from the plan
#   (--bundle). Afterwards, write a receipt (see below).
#
# Step 4: analysed -> korp_mono (korp_mono())
#   Per language: delete the korp_mono/ of its repos (it is made from
#   analysed/ only, and a document that was removed must not stay behind),
#   then korp-mono-rs --root <root> --log-dir <work dir>/LANG/korp-mono LANG.
#   Its logs: GENERATION_LOG.txt and NOT_GENERATED.txt (lemmas that
#   couldn't be generated: for the language's generator authors), and
#   METADATA_WARNINGS.txt (metadata Korp uses that documents lack: for the
#   corpus maintainers). A file that fails to convert (e.g. its header
#   doesn't follow CorpusTools' corpus.dtd) fails korp-mono-rs (exit 1,
#   after converting the rest), and so the run: Korp must not get
#   incomplete corpora. As a second check, every .jsonl must have its
#   korp_mono .xml afterwards. analysed/hist/ is skipped: texts in a
#   historical orthography (sme, smj), which go into a Korp of their own
#   (gen-altorth-korps/).
#   korp-mono-rs (like compile-cwb-mono) takes every corpus-LANG* directory
#   in the root, so the plan refuses a root with a corpus-LANG-x-sensitive
#   that has analyses, and a repo with a korp_mono/ but nothing to remake it
#   from (it would go into Korp as it is).
#
# Step 5: korp_mono -> CWB (compile_cwb())
#   Per language: compile-cwb-mono --root <root> --out-dir <work dir>/LANG/compiled
#   LANG -> <work dir>/LANG/compiled/cwb/{data,registry} (what `manage data
#   upload --cwb-dir` takes). Its .vrt files (compiled/vrts/) are deleted
#   after: they are only the input to cwb-encode. The CWB tools are run from
#   PATH, or else from CWB_IMAGE through wrappers in <work dir>/LANG/cwb-bin
#   (see make_cwb_wrappers()). Afterwards, every corpus must have its
#   registry file and data.
#   One CWB corpus per category, named LANG_CATEGORY_YYYYMMDD (today's date),
#   so the new corpora never collide with the ones that are live. The
#   sentences of every document are shuffled (closed corpora must not be
#   readable in order), so in the Korp config, context/within must be at
#   most 1 sentence. compile-cwb-mono fails if cwb-encode (or any CWB tool)
#   fails, or a korp_mono directory can't be read; it skips korp_mono/hist/.
#
# Step 6: corpus config (plan_corpus_config(), write_corpus_config())
#   Into gtweb2_config/corpus_configs/LANG-staging/ (the staging instance's
#   config), which starts as a copy of corpus_configs/LANG/ (the first time;
#   after that, it is built on). A corpus's yaml says which mode it is in,
#   so a new corpus needs only its own yaml: a copy of the yaml of the
#   corpus it replaces (LANG_CATEGORY_<an earlier date>; the newest), with
#   only what follows from the data changed: the id; the positional
#   attributes the data doesn't have left out; and the structural ones
#   (the metadata of each document: title, author, year, ...) made the
#   ones of STRUCT_ATTRIBUTES that the data has and there is a preset for
#   (many yamls list only text_title). The attributes in the data come from
#   the registry file. The structural presets (labels) are copied from
#   gtweb2_config/attributes/, over the config's own. The
#   yaml it replaces is deleted (`manage data upload` takes the corpora the
#   config has yamls for). Other corpora (parallel ones, LANG_CATEGORY ones
#   that weren't compiled this time, friis_news, ...) stay as they are.
#   The plan is shown (with -v, a diff of each yaml) before anything is
#   written. A category new to the language is copied from another
#   language's yaml of it (the corpus yamls of a category are mostly the
#   same: the most common one), and the plan says so; only a category no
#   language has needs the user to write its yaml (the plan in step 2 says
#   so already, where it can tell: not with tempdir, where nothing is
#   downloaded yet). Structural
#   attributes in the data with no preset are reported. Nothing is
#   committed.
#
# Step 7: publish (publish())
#   Per language: manage data upload LANG --staging --cwb-dir <work dir>/LANG/
#   compiled/cwb --config-dir gtweb2_config/corpus_configs: a new release of
#   LANG-staging in R2 (langs/LANG-staging/), with the staging config. The
#   corpora it lists that weren't compiled now (other categories, parallel
#   corpora) are taken from R2: from LANG-staging's current release, or else
#   LANG's (nothing is copied: the archives are stored by content). Then
#   manage restart LANG --staging (a new container fetches the release); or,
#   if the Worker korp-LANG-staging doesn't exist yet (its workers.dev URL,
#   from `manage url`, answers Cloudflare's 404 error 1042), manage deploy
#   LANG --staging, after asking: it builds the frontend (the language's,
#   gtweb2_config/front/config-LANG.yaml) and the backend image, and needs
#   docker and npx.
#
# Step 8: verify (verify())
#   Per staging instance: /api/corpora/config (every mode) loads, has the
#   new corpora, and has no warnings (e.g. a preset that doesn't exist)
#   that korp-LANG doesn't have too (the corpora that weren't remade keep
#   their yamls, warts and all);
#   /api/corpora/info gives each of them a size; and [pos="N"] on each gives
#   hits. A cold container takes a while to start: retried for
#   START_TIMEOUT. On a problem: say so, and how to roll back.
#
# Reusing a download
#   After a download, the script writes analysed/.update_korp-receipt.json:
#   the bundle (commit + analyser key) and the sha256 of every file. When
#   analysed/ already exists:
#     - its receipt matches every file, and the bundle is the newest one:
#       reused, without downloading;
#     - with replace-analysis: deleted, and downloaded again;
#     - otherwise (no receipt, files changed, or a newer analysis exists):
#       the run stops before anything is done, and says why.
#   A clone that tracks analysed/ in git is never touched (see
#   untrack_analysed.py).
#
# Left to do
#   - Choosing which steps to run.
#   - Sensitive corpora (corpus-LANG-x-sensitive): left out until the
#     maintainer of the corpora says whether they may go into Korp.
#   - Promoting staging to production (a separate script): point
#     langs/LANG/current at the staging release (nothing is copied) and
#     restart korp-LANG; and move the staging config into place.
#   - The disk space estimate covers the clones and downloads only. The sizes
#     cloudanalysis publishes (index.json's `bytes`, the manifest's
#     `part_bytes`) are of the compressed .tar.zst, and the unpacked size
#     isn't known before unpacking: estimated as ANALYSED_PER_COMPRESSED
#     times the compressed size (measured: 12.6 on corpus-fkv-x-closed).
#     korp_mono/ is estimated as KORP_MONO_PER_ANALYSED times the analyses
#     (measured: 0.4 on corpus-fkv-x-closed), and the CWB corpora from that
#     (COMPILE_PEAK_PER_KORP_MONO, CWB_PER_KORP_MONO: measured on sme).
#   - korp-mono-rs: a way to say which sections (or repos) to take, rather
#     than every corpus-LANG* in the root (then the sensitive check can go).
#   - Whether a converted/ without analysis (a repo cloudanalysis hasn't
#     analysed yet) should be reported, or just skipped (as now).

import argparse
import difflib
import concurrent.futures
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

KORP_LANGS = [
    "fao", "fit", "fkv", "koi", "kpv", "mdf", "mhr", "mrj",
    "myv", "olo", "sma", "sme", "smj", "smn", "sms", "udm",
    "vep", "vro",
]

# The repos of a language that go into Korp: section -> repo name suffix.
# (-x-sensitive: see "Left to do".)
SECTIONS = {"open": "", "closed": "-x-closed"}

# This repository (the script lives in its root)
REPO_DIR = Path(__file__).resolve().parent

# The Corpus WorkBench tools compile-cwb-mono runs, and the public image to
# run them from when they aren't installed (built from
# ~/gut/giellatekno/giellatekno.azurecr.io/corpusworkbench; its binaries are in
# /usr/bin, and its entrypoint only does something special for cqp).
CWB_TOOLS = ["cwb-encode", "cwb-makeall", "cwb-huffcode", "cwb-compress-rdx"]
CWB_IMAGE = "giellatekno.azurecr.io/corpusworkbench:3.5.1"
# the Korp corpus configs, one directory per language (and per staging
# instance: LANG-staging)
CONFIG_DIR = REPO_DIR / "gtweb2_config" / "corpus_configs"
# attribute presets for every language's config: they are copied into the
# staging configs, over the config's own (the labels are the same for all
# languages; see TODO-attribute-labels.md)
SHARED_ATTRIBUTES = REPO_DIR / "gtweb2_config" / "attributes"
# The structural attributes (the metadata of each document) a corpus's
# config shows, in this order, when its data has them and there is a
# preset for them. (What compile-cwb-mono writes, but text_id: a running
# number.)
STRUCT_ATTRIBUTES = [
    "text_title", "text_lang", "text_orig_lang", "text_gt_domain",
    "text_first_name", "text_last_name", "text_nationality", "text_date",
    "text_datefrom", "text_dateto", "text_timefrom", "text_timeto",
    "text_sentence_count", "text_token_count",
]

# Unpacked analyses per compressed byte (see "Left to do"), and per byte of
# GitHub's repo size, what a clone takes (the pack, plus the checkout)
ANALYSED_PER_COMPRESSED = 15
# korp_mono/ per byte of analysed/ (see "Left to do")
KORP_MONO_PER_ANALYSED = 0.5
CLONE_PER_GITHUB_SIZE = 2
# compile-cwb-mono, per byte of korp_mono/: the most it takes on disk while
# it runs (measured: 2.7 on sme), and the CWB corpora it leaves (0.38; its
# .vrt files, 1.0, are deleted after)
COMPILE_PEAK_PER_KORP_MONO = 3
CWB_PER_KORP_MONO = 0.4
# Never let the disk get fuller than this
MIN_FREE = 50 * 1024**2

RECEIPT = ".update_korp-receipt.json"

# The generator korp-mono-rs makes the lemmas of compounds and derivations
# with, and where it looks for it (gtcorpusutil::lang_resource_dirs)
GENERATOR = "generator-gt-norm.hfstol"


def generator_dirs(lang: str) -> list[Path]:
    return [Path.home() / ".local/share/giella" / lang,
            Path("/usr/local/share/giella") / lang,
            Path("/usr/share/giella") / lang]

# The steps, as named in the "How it works" comment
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


def verbose(msg: str):
    """Print `msg` only with -v/--verbose."""
    if VERBOSE:
        print(msg)


def fatal(msg):
    sys.exit(f"fatal: {msg}")


# anders: no need to take partial bytes (float)
def human(n: int) -> str:
    if n < 0:
        neg = "-"
        n = -n
    else:
        neg = ""

    if n < 1024:
        return f"{neg}{n} B"
    n /= 1024

    for unit in ("KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{neg}{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


def free_bytes(path: Path) -> int:
    """Free space on the filesystem `path` is (or will be) on."""
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def find_gut_root() -> Path:
    """<root in gut's config>/giellalt"""
    try:
        config_home = Path(os.environ["XDG_CONFIG_HOME"])
    except KeyError:
        try:
            config_home = Path.home()
        except RuntimeError:
            fatal(
                "can't determine home directory when finding gut root\n"
                "use --download-strategy=merge,root=DIR to give the directory of the corpora"
            )
        config_home /= ".config"
    gut_app_toml_path = config_home / "gut" / "app.toml"
    try:
        text = gut_app_toml_path.read_text()
    except FileNotFoundError:
        fatal(f"gut config file not found (No such file or directory: {gut_app_toml_path})\n"
              "use --download-strategy=merge,root=DIR to give the directory of the corpora")
    except PermissionError:
        fatal(f"can't read gut config file ({gut_app_toml_path}: Permission denied)")

    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        prop, eq, value = line.partition("=")
        if eq and prop.strip() == "root":
            return Path(value.strip().strip("\"'")) / "giellalt"
    fatal(f"no property 'root' found in gut config file ({gut_app_toml_path})")


# --- --download-strategy ----------------------------------------------------


@dataclass
class DownloadStrategy:
    """Where the analyses are downloaded to (--download-strategy)."""
    # "merge": into the corpus-* clones under `root`
    # "tempdir": into <dir>/corpus-*/analysed, outside any clone
    # "local": download nothing; use the analysed/ in <root>/corpus-*
    kind: str
    # merge, local: the directory with the corpus-* dirs, None means the gut root
    root: Path | None = None
    # merge: replace existing analysed/ directories instead of aborting
    replace_analysis: bool = False
    # merge: clone the corpus-* repos that are missing under root
    clone: bool = True
    # tempdir: the directory to use, None means a new temporary directory
    # (in /var/tmp: /tmp may be in RAM, as tmpfs)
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


def parse_download_strategy(value: str) -> DownloadStrategy:
    """Parse the value of --download-strategy, see DOWNLOAD_STRATEGY_HELP."""
    kind, *options = [part.strip() for part in value.split(",")]
    if kind not in ("merge", "tempdir", "local"):
        raise argparse.ArgumentTypeError(
            f"unknown strategy '{kind}' (expected 'merge', 'tempdir' or 'local')"
        )
    strategy = DownloadStrategy(kind=kind)
    # each option once, and only those that belong to the kind
    allowed = {
        "merge": {"root", "replace-analysis", "no-clone"},
        "tempdir": {"dir"},
        "local": {"root"},
    }[kind]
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

        takes_arg = name in ("root", "dir")
        if takes_arg and not arg:
            raise argparse.ArgumentTypeError(f"option '{name}' needs a value: {name}=...")
        if not takes_arg and eq:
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


# --- Step 0: preflight ------------------------------------------------------


@dataclass
class Tools:
    """How to run each tool, as found by preflight()."""
    cloudanalysis_download: Path | None = None
    korp_mono_rs: list[str] | None = None
    compile_cwb_mono: list[str] | None = None
    # run with cwd=REPO_DIR / "manage"
    manage: list[str] | None = None
    # when the CWB tools aren't installed: the start of the command that runs
    # one in a container, e.g. ["docker", "run", "--rm", ...]: see
    # make_cwb_wrappers()
    cwb_container: list[str] | None = None


class Preflight:
    """Collects the problems found, to report them all at the end, and what
    was looked for where (shown with -v)."""

    def __init__(self, steps: list[str]):
        self.steps = set(steps)
        self.problems: list[str] = []

    def needed(self, *steps: str) -> bool:
        """Is any of `steps` going to run?"""
        return bool(self.steps.intersection(steps))

    def problem(self, msg: str):
        self.problems.append(msg)

    def found(self, name: str, searched: list[str], result: str | None):
        """Report (with -v) what was looked for, where, and what was found."""
        verbose(f"  {name}: looked in {', '.join(searched)}\n"
                f"    -> {result if result is not None else 'NOT FOUND'}")

    def find_executable(self, name: str, hint: str = "") -> str | None:
        """Find `name` on PATH. Returns its path, or None (and records a
        problem)."""
        path = shutil.which(name)
        self.found(name, ["PATH"], path)
        if path is None:
            self.problem(f"{name}: not found on PATH" + (f"\n  {hint}" if hint else ""))
        return path

    def cargo_crate(self, crate_dir: Path) -> list[str] | None:
        """Build the crate in `crate_dir` (release), and return the command
        that runs its binary. Built once, here, so that build errors show up
        before anything else is done.

        Where the binary ends up depends on the user's cargo config (e.g. a
        shared [build] target-dir in ~/.cargo/config.toml, or
        CARGO_TARGET_DIR), so ask cargo: with --message-format=json it
        reports each artifact it built (or found up to date), with the path
        of the executable."""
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
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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
            self.problem(
                f"building {crate_dir.name}: expected one binary, cargo reported "
                f"{len(executables)}: {executables}"
            )
            return None
        return executables

    def find_cloudanalysis_download(self, args) -> Path | None:
        """giella-core's cloudanalysis-download.py: $CLOUDANALYSIS_DOWNLOAD,
        or on PATH, or in giella-core/scripts in the gut root."""
        name = "cloudanalysis-download.py"
        searched = []
        candidate = None
        if path := os.environ.get("CLOUDANALYSIS_DOWNLOAD"):
            searched.append(f"$CLOUDANALYSIS_DOWNLOAD ({path})")
            candidate = Path(path)
        else:
            searched.append("$CLOUDANALYSIS_DOWNLOAD (not set)")
            searched.append("PATH")
            if path := shutil.which(name):
                candidate = Path(path)
            else:
                # giella-core is next to the corpus repos in the gut root
                # (even with root=DIR, which only says where the corpora go)
                core = find_gut_root() / "giella-core" / "scripts"
                searched.append(str(core))
                candidate = core / name
        if candidate is not None and candidate.is_file():
            self.found(name, searched, str(candidate))
            return candidate
        self.found(name, searched, None)
        self.problem(
            f"{name}: not found (looked in {', '.join(searched)}); "
            "clone giellalt/giella-core, or set CLOUDANALYSIS_DOWNLOAD to its path"
        )
        return None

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
            # maps the container's root to the user already; with --user it
            # would be some subuid, so keep-id there. (Docker: the user's
            # uid; podman via DOCKER_HOST behaves like podman, but is
            # called docker: TODO if that's ever a problem.)
            if engine == "podman":
                user = ["--userns=keep-id"]
            else:
                user = ["--user", f"{os.getuid()}:{os.getgid()}"]
            return [engine, "run", "--rm", *user]
        return None

    def check_command(self, cmd: list[str], what: str, hint: str = ""):
        """Run `cmd`, and record a problem if it fails (e.g. a login check)."""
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


def make_cwb_wrappers(bin_dir: Path, container: list[str], out_dir: Path):
    """Write a script for each of CWB_TOOLS into `bin_dir`, which runs the
    tool in the CWB image, with `out_dir` mounted at the same path.

    For compile-cwb-mono: put `bin_dir` first on its PATH. All the paths it
    gives the CWB tools (the .vrt files, data and registry) are in its
    --out-dir, so mounting that one directory is enough; give it as an
    absolute path."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.absolute()
    for tool in CWB_TOOLS:
        cmd = [*container, "--volume", f"{out_dir}:{out_dir}", CWB_IMAGE, tool]
        script = bin_dir / tool
        script.write_text(
            "#!/bin/sh\n"
            f"# {tool} from {CWB_IMAGE} (written by update_korp.py)\n"
            f'exec {" ".join(shlex.quote(part) for part in cmd)} "$@"\n'
        )
        script.chmod(0o755)


def preflight(args, steps: list[str]) -> Tools:
    """Step 0: check that the tools, logins and directories the run needs are
    there. Exits with the list of problems if anything is missing."""
    check = Preflight(steps)
    tools = Tools()
    verbose("preflight: tools")

    # GitHub: does a repo exist, its size; cloning
    if check.needed(STEP_DISCOVER):
        check.find_executable("gh", hint="the GitHub CLI: https://cli.github.com")
        check.check_command(
            ["gh", "auth", "status"], "GitHub login",
            hint="log in with `gh auth login`",
        )
    if check.needed(STEP_DOWNLOAD) and args.download_strategy.kind == "merge" \
            and args.download_strategy.clone:
        check.find_executable("git")

    # downloading the analyses: cloudanalysis-download.py from giella-core.
    # Open corpora need no login; closed ones a GitHub login of its own
    # (`cloudanalysis-download.py --login`, saved in
    # ~/.config/giella/cloudanalysis-download.json and renewed by itself, or
    # $CLOUDANALYSIS_GITHUB_TOKEN), which can only tell which repos you may
    # read: whoever can read a closed repo can download its analysis.
    if check.needed(STEP_DOWNLOAD):
        tools.cloudanalysis_download = check.find_cloudanalysis_download(args)
        check.find_executable("zstd", hint="it unpacks the downloads: apt install zstd")
        token_file = Path(
            os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        ) / "giella" / "cloudanalysis-download.json"
        if "CLOUDANALYSIS_GITHUB_TOKEN" in os.environ:
            verbose("  cloudanalysis login: $CLOUDANALYSIS_GITHUB_TOKEN")
        else:
            check.check_file(
                token_file, "cloudanalysis login (for closed corpora)",
                hint="log in with `cloudanalysis-download.py --login`",
            )

    # korp-mono-rs: analysed -> korp_mono. --korp-mono-rs / KORP_MONO_RS:
    # its crate directory (built here), or a built binary.
    if check.needed(STEP_KORP_MONO):
        given = args.korp_mono_rs
        if given is None:
            check.found("korp-mono-rs", ["--korp-mono-rs", "$KORP_MONO_RS"], None)
            check.problem(
                "korp-mono-rs: give its path with --korp-mono-rs=PATH, or set "
                "KORP_MONO_RS=PATH (its crate directory, or the binary)"
            )
        elif given.is_dir():
            tools.korp_mono_rs = check.cargo_crate(given)
            check.found("korp-mono-rs", [f"{given} (crate, built)"],
                        tools.korp_mono_rs and tools.korp_mono_rs[0])
        elif given.is_file() and os.access(given, os.X_OK):
            tools.korp_mono_rs = [str(given)]
            check.found("korp-mono-rs", [str(given)], str(given))
        else:
            check.found("korp-mono-rs", [str(given)], None)
            check.problem(f"korp-mono-rs: {given}: neither a crate directory nor an executable file")

        # the generator of each language (unless --no-fill-gen for it: then
        # the lemmas of compounds and derivations are the generator input)
        missing = []
        for lang in args.langs:
            dirs = generator_dirs(lang)
            found = next((d / GENERATOR for d in dirs if (d / GENERATOR).is_file()), None)
            if lang in args.no_fill_gen:
                verbose(f"  {lang} {GENERATOR}: not needed (--no-fill-gen)")
                continue
            check.found(f"{lang} {GENERATOR}", [str(d) for d in dirs], found and str(found))
            if found is None:
                missing.append(lang)
        if missing:
            check.problem(
                f"no {GENERATOR} for: {', '.join(missing)}\n"
                f"  install giella-LANG (Apertium nightly), or put it in ~/.local/share/giella/LANG/;\n"
                f"  or go without (the lemmas of compounds and derivations will be the generator\n"
                f"  input, [[[GEN:...]]]): --no-fill-gen {','.join(missing)}"
            )

    # compile-cwb-mono (in this repository) and the CWB tools it runs: on
    # PATH, or else from the public image (with docker, or podman), through
    # wrappers made by make_cwb_wrappers()
    if check.needed(STEP_COMPILE):
        crate = REPO_DIR / "compile-cwb-mono"
        tools.compile_cwb_mono = check.cargo_crate(crate)
        check.found("compile-cwb-mono", [f"{crate} (crate, built)"],
                    tools.compile_cwb_mono and tools.compile_cwb_mono[0])
        missing = []
        for tool in CWB_TOOLS:
            path = shutil.which(tool)
            check.found(tool, ["PATH"], path or "not there; from the image instead")
            if path is None:
                missing.append(tool)
        if missing:
            tools.cwb_container = check.cwb_container()
            if tools.cwb_container is None:
                check.problem(
                    f"Corpus WorkBench: {', '.join(missing)} not on PATH, and no docker or "
                    f"podman to run them from {CWB_IMAGE}\n"
                    "  install one of them (CWB: cwb_3.5.0-1_amd64.deb in this repository)"
                )

    # step 6 is done by this script itself: it only needs the config dir
    if check.needed(STEP_CONFIG):
        config_dir = CONFIG_DIR
        exists = config_dir.is_dir()
        check.found("corpus configs", [str(config_dir)], str(config_dir) if exists else None)
        if not exists:
            check.problem(f"{config_dir}: not found")

    # manage (in this repository): data upload, restart
    if check.needed(STEP_PUBLISH):
        manage_dir = REPO_DIR / "manage"
        tools.manage = check.cargo_crate(manage_dir)
        check.found("manage", [f"{manage_dir} (crate, built)"], tools.manage and tools.manage[0])
        # the files manage reads (see manage/src/cli.rs)
        if "CLOUDFLARE_ACCOUNT_ID" in os.environ:
            verbose("  Cloudflare account id: $CLOUDFLARE_ACCOUNT_ID")
        else:
            check.check_file(
                manage_dir / "CLOUDFLARE_ACCOUNT_ID", "Cloudflare account id",
                hint="or set CLOUDFLARE_ACCOUNT_ID",
            )
        check.check_file(
            Path(os.environ.get("CLOUDFLARE_API_TOKEN_FILE", manage_dir / ".CLOUDFLARE_API_TOKEN")),
            "Cloudflare API token",
        )

    # step 8 only needs HTTP (urllib), nothing to check up front

    if check.problems:
        print("preflight: found these problems:", file=sys.stderr)
        for problem in check.problems:
            print(f"- {problem}", file=sys.stderr)
        sys.exit(1)
    return tools


# --- Step 1: discover -------------------------------------------------------


@dataclass
class Repo:
    """One corpus repo of a language, and what to do with its analysis."""
    lang: str
    section: str
    name: str
    # on GitHub: GitHub's size of the repo (KiB)
    github_size_kib: int
    # where its analysed/ goes: the clone (merge), or DIR/<name> (tempdir;
    # None until a new temporary directory is made)
    dir: Path | None
    # merge: is `dir` a clone already?
    cloned: bool = False
    # from cloudanalysis: the analysis to download (an index.json entry, or
    # made from latest/<repo>.json: then without "bytes"), None if there's none
    bundle: dict | None = None
    # with an index, the analysis can be pinned with --bundle
    has_index: bool = False
    # "clone+download", "download", "replace", "reuse", "skip" (no analysis),
    # "use" (local: as it is)
    action: str = ""
    # why this repo stops the run, if it does
    blocker: str | None = None
    # bytes this repo is expected to add on disk (clone + analyses - freed)
    disk: int = 0
    # the expected size of its korp_mono/ (for the compile step's estimate)
    korp_mono_size: int = 0
    notes: list[str] = field(default_factory=list)


def gh_repo(name: str) -> dict | None:
    """GitHub's info on giellalt/<name>, or None if it doesn't exist (or we
    can't see it)."""
    result = subprocess.run(
        ["gh", "api", f"repos/giellalt/{name}"], capture_output=True, text=True,
    )
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        fatal(f"gh api repos/giellalt/{name}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def discover(langs: list[str], strategy: DownloadStrategy, base: Path | None) -> list[Repo]:
    """Step 1: the corpus repos of `langs` on GitHub, and where their
    analysed/ goes (in `base`: the root for merge, the directory for tempdir,
    None for a new temporary directory)."""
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
            lang=lang, section=section, name=name, github_size_kib=info["size"],
            dir=repo_dir,
            cloned=strategy.kind == "merge" and (repo_dir / ".git").exists(),
        ))
        verbose(f"discover: giellalt/{name}: {info['size'] / 1024:.0f} MiB on GitHub, "
                f"{'private' if info['private'] else 'public'}")
    return repos


def discover_local(langs: list[str], base: Path) -> list[Repo]:
    """Step 1 for the local strategy: the corpus-LANG[-x-closed] directories
    in `base`, without asking GitHub."""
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


def plan_local(repos: list[Repo]):
    """Step 2 for the local strategy: use each analysed/ that has .jsonl
    files, as it is. What it is an analysis of comes from its manifest.json,
    if it has one."""
    for repo in repos:
        analysed = repo.dir / "analysed"
        jsonl = sum(1 for _ in analysed.rglob("*.jsonl")) if analysed.is_dir() else 0
        if jsonl == 0:
            repo.action = "skip"
            repo.notes.append("no analysed/" if not analysed.is_dir() else
                              "no .jsonl files in analysed/ (an analysis in the old .xml format?)")
            continue
        repo.action = "use"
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


# --- Step 2: plan and confirm -----------------------------------------------


def load_cloudanalysis_download(path: Path):
    """cloudanalysis-download.py as a module, to ask cloudanalysis about the
    analyses the same way it does (including the login for closed corpora)."""
    spec = importlib.util.spec_from_file_location("cloudanalysis_download", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("OpenCorpus", "ClosedCorpus", "get_json", "entry_from_manifest", "bundle_id", "Error"):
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


def receipt_problem(analysed: Path, bundle: dict) -> str | None:
    """None if `analysed` is a download of `bundle` by this script, with
    every file unchanged; else what's wrong."""
    try:
        receipt = json.loads((analysed / RECEIPT).read_text())
    except FileNotFoundError:
        return "not downloaded by update_korp.py (no receipt)"
    except ValueError:
        return f"its {RECEIPT} is broken"
    if receipt.get("bundle") != f"{bundle['commit']}-{bundle['key']}":
        return f"an older analysis ({receipt.get('created', '?')[:10]}) than the newest"
    expected = receipt.get("files", {})
    actual = hash_files(analysed)
    changed = [p for p in expected if actual.get(p) != expected[p]]
    added = [p for p in actual if p not in expected]
    if changed or added:
        return (f"changed since the download ({len(changed)} changed or missing, "
                f"{len(added)} added, of {len(expected)} files)")
    return None


def hash_files(analysed: Path) -> dict[str, str]:
    """sha256 of every file in `analysed` (but the receipt), by relative path."""
    hashes = {}
    for path in sorted(analysed.rglob("*")):
        if path.is_file() and path.name != RECEIPT:
            with open(path, "rb") as f:
                hashes[str(path.relative_to(analysed))] = hashlib.file_digest(f, "sha256").hexdigest()
    return hashes


def dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def plan_downloads(repos: list[Repo], strategy: DownloadStrategy, ca):
    """Step 2: what to do with each repo's analysis (sets action, blocker,
    disk and notes of each)."""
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
            repo.action = "skip"
            repo.blocker = f"cloudanalysis: {answer}"
            continue
        repo.bundle, repo.has_index = answer
        if repo.bundle is None:
            repo.action = "skip"
            repo.notes.append("no analysis in cloudanalysis")
            continue
        download_size = repo.bundle.get("bytes")
        # the .tar.zst is in a staging directory while it is unpacked
        download_disk = download_size * (ANALYSED_PER_COMPRESSED + 1) if download_size else 0
        if download_size is None:
            repo.notes.append("size of the analysis unknown (no index): not in the estimate")

        if strategy.kind == "merge" and not repo.cloned:
            if not strategy.clone:
                repo.blocker = f"not cloned in {repo.dir.parent} (and no-clone was given)"
                continue
            repo.action = "clone+download"
            repo.disk = repo.github_size_kib * 1024 * CLONE_PER_GITHUB_SIZE + download_disk
            continue
        if repo.dir is None or not repo.dir.exists():
            repo.action = "download"
            repo.disk = download_disk
            continue
        if strategy.kind == "tempdir" and not (repo.dir / "analysed").exists():
            repo.blocker = f"{repo.dir} already exists (without an analysed/ to reuse)"
            continue

        analysed = repo.dir / "analysed"
        if strategy.kind == "merge":
            tracked = subprocess.run(
                ["git", "-C", str(repo.dir), "ls-files", "--", "analysed"],
                capture_output=True, text=True, check=True,
            ).stdout
            if tracked:
                repo.blocker = "analysed/ is tracked in git here: untrack it first (untrack_analysed.py)"
                continue
        if not analysed.exists():
            repo.action = "download"
            repo.disk = download_disk
            continue
        problem = receipt_problem(analysed, repo.bundle)
        if problem is None:
            repo.action = "reuse"
        elif strategy.replace_analysis:
            repo.action = "replace"
            repo.notes.append(f"analysed/ is {problem}")
            repo.disk = download_disk - dir_size(analysed)
        else:
            repo.blocker = (f"analysed/ already exists, and is {problem} "
                            "(delete it, or use replace-analysis)")


def describe_bundle(bundle: dict | None) -> str:
    if bundle is None:
        return "-"
    size = f", {human(bundle['bytes'])} packed" if "bytes" in bundle else ""
    return f"{bundle['created'][:10]}, {bundle['files_ok']}/{bundle['files_total']} files{size}"


def compile_disk(repos: list[Repo], work_dir: Path) -> int:
    """Step 2, for step 5: the most the CWB corpora take in the work dir,
    in bytes. The languages are compiled one by one, and each one's .vrt
    files are deleted when it's done, so: the corpora of all of them, plus
    the most one of them takes while it's compiled. The output of earlier
    runs is replaced."""
    per_lang: dict[str, int] = {}
    for repo in repos:
        if repo.action in HAS_ANALYSIS and not repo.blocker:
            per_lang[repo.lang] = per_lang.get(repo.lang, 0) + repo.korp_mono_size
    if not per_lang:
        return 0
    lasting = sum(int(size * CWB_PER_KORP_MONO) for size in per_lang.values())
    peak = max(int(size * (COMPILE_PEAK_PER_KORP_MONO - CWB_PER_KORP_MONO))
               for size in per_lang.values())
    earlier = sum(dir_size(work_dir / lang / "compiled") for lang in per_lang
                  if (work_dir / lang / "compiled").is_dir())
    return lasting + peak - earlier


def same_filesystem(a: Path, b: Path) -> bool:
    """Are `a` and `b` (or the nearest directory above them that exists) on
    the same file system?"""
    def dev(path: Path) -> int:
        while not path.exists():
            path = path.parent
        return path.stat().st_dev
    return dev(a) == dev(b)


def print_plan(repos: list[Repo], base: Path | None, strategy: DownloadStrategy,
               work_dir: Path, steps: list[str]) -> bool:
    """Show the plan, and the disk space estimate. False if the run can't go
    on (a blocker, or not enough disk space)."""
    where = base if base is not None else "a new directory in /var/tmp"
    into = "in" if strategy.kind == "local" else "into"
    print(f"\nanalyses ({strategy.kind}: {into} {where}):")
    width = max(len(r.name) for r in repos)
    for repo in repos:
        action = "BLOCKED" if repo.blocker else repo.action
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


def confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        print("not a terminal, so can't ask: use --yes", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


# --- Step 3: download -------------------------------------------------------


def download(repos: list[Repo], strategy: DownloadStrategy, tools: Tools, base: Path | None):
    """Step 3: clone, delete, download, as planned. Stops at the first error
    (what's done stays done: a new run reuses it)."""
    if strategy.kind == "tempdir" and base is None:
        base = Path(tempfile.mkdtemp(dir="/var/tmp", prefix="update_korp-"))
        print(f"downloading into {base}\n  (to continue from there in a later run: "
              f"--download-strategy=tempdir,dir={base})")
        for repo in repos:
            repo.dir = base / repo.name

    todo = [repo for repo in repos if repo.action in ("clone+download", "download", "replace")]
    for i, repo in enumerate(todo, 1):
        print(f"\n[{i}/{len(todo)}] {repo.name}: {repo.action}")
        if free_bytes(repo.dir) - repo.disk < MIN_FREE:
            fatal(f"not enough disk space left for {repo.name} "
                  f"(about {human(repo.disk)} needed, {human(free_bytes(repo.dir))} free)")
        if repo.action == "clone+download":
            run(["gh", "repo", "clone", f"giellalt/{repo.name}", str(repo.dir), "--", "--quiet"])
        elif repo.action == "replace":
            verbose(f"  deleting {repo.dir / 'analysed'}")
            shutil.rmtree(repo.dir / "analysed")
        repo.dir.mkdir(parents=True, exist_ok=True)

        cmd = [sys.executable, str(tools.cloudanalysis_download), "--no-convert"]
        if repo.has_index:
            # exactly the analysis in the plan, even if a newer one came since
            cmd += ["--bundle", f"{repo.bundle['commit']}-{repo.bundle['key']}"]
        run(cmd, cwd=repo.dir)

        analysed = repo.dir / "analysed"
        manifest = json.loads((analysed / "manifest.json").read_text())
        got = f"{manifest['commit']}-{manifest['analyser']['key']}"
        want = f"{repo.bundle['commit']}-{repo.bundle['key']}"
        if got != want:
            fatal(f"{repo.name}: downloaded the analysis {got}, but the plan was {want}")
        verbose(f"  writing {analysed / RECEIPT}")
        (analysed / RECEIPT).write_text(json.dumps({
            "bundle": want,
            "created": repo.bundle["created"],
            "files": hash_files(analysed),
        }, indent=1) + "\n")
    return base


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None):
    """Run `cmd`, showing its output; exit if it fails."""
    verbose(f"  $ {shlex.join(cmd)}" + (f"  (in {cwd})" if cwd else ""))
    result = subprocess.run(cmd, cwd=cwd, env=env)
    if result.returncode != 0:
        fatal(f"`{shlex.join(cmd)}` failed (exit code {result.returncode})")


# --- Step 4: korp_mono -----------------------------------------------------


# the actions after which a repo has an analysed/ to use
HAS_ANALYSIS = ("clone+download", "download", "replace", "reuse", "use")


def plan_korp_mono(repos: list[Repo], base: Path | None, langs: list[str]):
    """Step 2, for step 4: what happens to korp_mono/ (notes, blockers and
    disk of each repo)."""
    for repo in repos:
        if repo.blocker:
            continue
        if repo.dir is None:
            # tempdir, a new directory: nothing there yet
            if repo.action in HAS_ANALYSIS and repo.bundle and "bytes" in repo.bundle:
                repo.korp_mono_size = int(repo.bundle["bytes"] * ANALYSED_PER_COMPRESSED
                                          * KORP_MONO_PER_ANALYSED)
                repo.disk += repo.korp_mono_size
            continue
        korp_mono = repo.dir / "korp_mono"
        if (repo.dir / ".git").exists() and korp_mono.exists():
            tracked = subprocess.run(
                ["git", "-C", str(repo.dir), "ls-files", "--", "korp_mono"],
                capture_output=True, text=True, check=True,
            ).stdout
            if tracked:
                repo.blocker = "korp_mono/ is tracked in git here: it would be deleted and remade"
                continue
        if repo.action in HAS_ANALYSIS:
            if korp_mono.exists():
                repo.notes.append("korp_mono/ will be deleted and made again")
                repo.disk -= dir_size(korp_mono)
            analysed = repo.dir / "analysed"
            if repo.action in ("reuse", "use"):
                analysed_size = dir_size(analysed)
            elif repo.bundle and "bytes" in repo.bundle:
                analysed_size = repo.bundle["bytes"] * ANALYSED_PER_COMPRESSED
            else:
                analysed_size = 0
            repo.korp_mono_size = int(analysed_size * KORP_MONO_PER_ANALYSED)
            repo.disk += repo.korp_mono_size
        elif korp_mono.exists():
            repo.blocker = ("has a korp_mono/, but no analysis to make it again from: "
                            "it would go into Korp as it is (delete it)")

    # korp-mono-rs takes every corpus-LANG* in the root: sensitive ones too
    if base is not None:
        for lang in langs:
            sensitive = base / f"corpus-{lang}-x-sensitive"
            if (sensitive / "analysed").exists() or (sensitive / "korp_mono").exists():
                repos.append(Repo(
                    lang=lang, section="sensitive", name=sensitive.name, github_size_kib=0,
                    dir=sensitive, action="skip",
                    blocker=("sensitive corpora don't go into Korp (yet), but korp-mono-rs "
                             "would take this one: move its analysed/ and korp_mono/ away"),
                ))


def korp_mono(repos: list[Repo], base: Path, tools: Tools, work_dir: Path,
              no_fill_gen: list[str]):
    """Step 4: analysed -> korp_mono, per language. korp-mono-rs converts
    what it can and exits 1 if any file failed (e.g. a header that doesn't
    follow corpus.dtd): then we stop, since Korp would get incomplete
    corpora. (The partial korp_mono output is left, to look at.)"""
    langs = sorted({repo.lang for repo in repos if repo.action in HAS_ANALYSIS})
    for i, lang in enumerate(langs, 1):
        lang_repos = [r for r in repos if r.lang == lang and r.action in HAS_ANALYSIS]
        print(f"\n[{i}/{len(langs)}] korp-mono-rs {lang} "
              f"({', '.join(r.name for r in lang_repos)})")
        for repo in lang_repos:
            if (repo.dir / "korp_mono").exists():
                verbose(f"  deleting {repo.dir / 'korp_mono'}")
                shutil.rmtree(repo.dir / "korp_mono")
        log_dir = work_dir / lang / "korp-mono"
        cmd = [*tools.korp_mono_rs, "--root", str(base), "--log-dir", str(log_dir), lang]
        if lang in no_fill_gen:
            cmd.append("--no-fill-gen")
        verbose(f"  $ {shlex.join(cmd)}")
        if subprocess.run(cmd).returncode != 0:
            fatal(f"korp-mono-rs {lang}: files failed to convert (see above); stopping, "
                  "so that Korp doesn't get incomplete corpora. What was converted is "
                  f"in the korp_mono/ of the repos, the logs in {log_dir}")

        # every analysed file must have become a korp_mono file
        for repo in lang_repos:
            analysed = repo.dir / "analysed"
            made = {p.relative_to(repo.dir / "korp_mono").with_suffix("")
                    for p in (repo.dir / "korp_mono").rglob("*.xml")}
            # (korp-mono-rs skips analysed/hist/: see gen-altorth-korps/)
            missing = [p for p in analysed.rglob("*.jsonl")
                       if p.relative_to(analysed).parts[0] != "hist"
                       and p.relative_to(analysed).with_suffix("") not in made]
            if missing:
                shown = ", ".join(str(p.relative_to(analysed)) for p in missing[:3])
                more = f", ... ({len(missing)} in all)" if len(missing) > 3 else ""
                fatal(f"{repo.name}: no korp_mono file made for {shown}{more}, "
                      "though korp-mono-rs succeeded")
        print(f"  logs: {log_dir}")


# --- Step 5: compile -------------------------------------------------------


@dataclass
class Compiled:
    """The CWB corpora of one language, made by compile-cwb-mono."""
    lang: str
    # with registry/ and data/: what `manage data upload --cwb-dir` takes
    cwb_dir: Path
    # the corpus ids, e.g. sme_admin_20261211 (lowercase: the names of the
    # registry files)
    corpora: list[str]


def compile_cwb(repos: list[Repo], base: Path, tools: Tools, work_dir: Path) -> list[Compiled]:
    """Step 5: korp_mono -> CWB corpora, per language, into
    <work dir>/LANG/compiled/cwb."""
    compiled = []
    langs = sorted({repo.lang for repo in repos if repo.action in HAS_ANALYSIS})
    for i, lang in enumerate(langs, 1):
        print(f"\n[{i}/{len(langs)}] compile-cwb-mono {lang}")
        out_dir = work_dir / lang / "compiled"
        env = None
        if tools.cwb_container is not None:
            # the CWB tools from the image: wrappers first on PATH
            bin_dir = work_dir / lang / "cwb-bin"
            make_cwb_wrappers(bin_dir, tools.cwb_container, out_dir)
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            verbose(f"  the CWB tools: from {CWB_IMAGE}, through {bin_dir}")
        run([*tools.compile_cwb_mono, "--root", str(base), "--out-dir", str(out_dir), lang],
            env=env)

        # the .vrt files are only the input to cwb-encode, and as big as
        # korp_mono/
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


# --- Step 6: corpus config -------------------------------------------------


def staging(lang: str) -> str:
    """The name of a language's staging instance: its config directory, and
    its release in R2."""
    return f"{lang}-staging"


# the id of a corpus compiled by compile-cwb-mono: LANG_CATEGORY_YYYYMMDD
DATED_ID = re.compile(r"(?P<lang>[a-z]+)_(?P<category>[a-z]+)_(?P<date>\d{8})")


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
    """For a category new to `lang`: the yaml of the same category in
    another language's config, to copy. The corpus yamls of a category are
    mostly the same in all languages (titles and descriptions like "Science
    texts"): the most common variant of them (title, description and mode),
    the newest of those."""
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


def plan_config(repos: list[Repo], yes: bool):
    """Step 2, for step 6: the categories that have no corpus config to copy
    (as far as can be seen before compiling: from the analysed/ directories
    that are there already). The user will be asked to write it; with
    --yes, they can't be, so then it's a blocker."""
    for repo in repos:
        analysed = repo.dir / "analysed" if repo.dir else None
        if repo.blocker or repo.action not in HAS_ANALYSIS or not analysed or not analysed.is_dir():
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


def registry_attributes(registry: Path) -> set[str]:
    """The attributes of a CWB corpus, from its registry file: positional
    (word, lemma, ...) and structural (text_title, ...)."""
    names = set()
    for line in registry.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ATTRIBUTE", "STRUCTURE"):
            names.add(parts[1])
    return names


def adapt_yaml(text: str, corpus: str, present: set[str],
               presets: set[str]) -> tuple[str, list[str], list[str]]:
    """The corpus yaml `text` for the corpus `corpus`, whose data has the
    attributes `present`: its id changed; the positional attributes it lists
    that the data doesn't have left out; and its structural attributes
    (struct_attributes) made the ones of STRUCT_ATTRIBUTES that the data
    has and there is a preset for (`presets`). Returns the new text, and the
    attributes left out and added.

    The yaml is edited as text, to keep it as it was written: the corpus
    yamls list their attributes as `  - name: preset`, one per line."""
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
                out.extend(f"  - {a}: {a}\n" for a in struct)
                continue
        elif section in ("pos_attributes", "struct_attributes"):
            item = re.match(r"\s*-\s*([\w-]+)\s*:", line)
            if section == "struct_attributes":
                # replaced by the list above (blank lines too)
                if item and item[1] not in listed_struct:
                    listed_struct.append(item[1])
                continue
            # word: Korp's own attribute, not a preset (listing it only gives
            # a warning: "Attribute preset 'word' ... does not exist")
            if item and (item[1] not in present or item[1] == "word"):
                if item[1] not in dropped:
                    dropped.append(item[1])
                continue
        out.append(line)
    if ids != 1:
        raise ValueError(f"expected one `id:` line, found {ids}")
    if "struct_attributes" not in {m[1] for m in re.finditer(r"^([A-Za-z_]+):", text, re.M)}:
        out.append("struct_attributes:\n")
        out.extend(f"  - {a}: {a}\n" for a in struct)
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
    # attributes in the template that aren't in the new yaml (not in the
    # data, or not in STRUCT_ATTRIBUTES), and the ones added
    dropped: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    # text attributes in the data that the yaml doesn't show (no preset)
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
    """Step 6, before writing: per language, what goes into
    corpus_configs/LANG-staging/."""
    plans = []
    for c in compiled:
        source = config_source(c.lang)
        if not source.is_dir():
            fatal(f"no corpus config to start from: {source} doesn't exist")
        # the structural presets: the config's own, and the shared ones
        own = {p.stem for p in (source / "attributes" / "structural").glob("*.yaml")}
        shared = {p.stem: p for p in (SHARED_ATTRIBUTES / "structural").glob("*.yaml")}
        presets = own | set(shared)
        yamls = []
        for corpus in c.corpora:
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
            if y.template is not None:
                present = registry_attributes(c.cwb_dir / "registry" / corpus)
                try:
                    y.text, y.dropped, y.added = adapt_yaml(
                        y.template.read_text(), corpus, present, presets)
                except ValueError as e:
                    fatal(f"{y.template}: {e}")
                y.unshown = sorted(a for a in present
                                   if a in STRUCT_ATTRIBUTES and a not in presets)
            yamls.append(y)
        used = {a for y in yamls for a in STRUCT_ATTRIBUTES if f"  - {a}: {a}\n" in y.text}
        plans.append(ConfigPlan(
            lang=c.lang, source=source, target=CONFIG_DIR / staging(c.lang), yamls=yamls,
            presets=[shared[a] for a in sorted(used) if a in shared],
        ))
    return plans


def c_lang(corpus: str) -> str:
    return corpus.split("_")[0]


def print_config_plan(plans: list[ConfigPlan]):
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
                        f"(no {c_lang(y.corpus)} one; check its title and description)")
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
            print("  in the data, but not shown: no preset for "
                  + ", ".join(unshown)
                  + f" (add one to {SHARED_ATTRIBUTES.relative_to(REPO_DIR)}/structural)")


def write_corpus_config(plans: list[ConfigPlan], yes: bool):
    """Step 6: write corpus_configs/LANG-staging/: a copy of the language's
    config the first time, then the new corpora's yamls, and the yamls they
    replace deleted. A new corpus with nothing to copy: ask the user to
    write its yaml."""
    if yes or not sys.stdin.isatty():
        missing = [y.corpus for plan in plans for y in plan.yamls if y.template is None]
        if missing:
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
            if y.template is None:
                continue
            (corpora / f"{y.corpus}.yaml").write_text(y.text)
            for old in y.replaces:
                (corpora / f"{old}.yaml").unlink(missing_ok=True)
        missing = [y for y in plan.yamls if y.template is None]
        for y in missing:
            path = corpora / f"{y.corpus}.yaml"
            while not path.exists() or not re.search(rf"^id:\s*{y.corpus}\s*$", path.read_text(), re.M):
                example = next((p for p in sorted(corpora.glob("*.yaml"))
                                if DATED_ID.fullmatch(p.stem)), None)
                print(f"\n{y.corpus} is a new corpus, with no config to copy. Write\n"
                      f"  {path}\n"
                      f"with `id: {y.corpus}`"
                      + (f" (e.g. from a copy of {example.name}, with its title and description\n"
                         f"  changed)" if example else ""))
                if yes or not sys.stdin.isatty():
                    fatal(f"{path}: missing (it can't be asked for with --yes, or without a terminal)")
                if input("press Enter when it's written (q: stop) ").strip().lower() == "q":
                    fatal("stopped: the corpus config isn't complete")
        print(f"  wrote {plan.target.relative_to(REPO_DIR)} "
              f"({len(plan.yamls)} corpora; not committed)")


# --- Step 7: publish -------------------------------------------------------


MANAGE_DIR = REPO_DIR / "manage"


def manage(tools: Tools, *args: str):
    """Run manage (in manage/, where it finds the Cloudflare account id and
    API token); exit if it fails."""
    run([*tools.manage, *args], cwd=MANAGE_DIR)


def manage_output(tools: Tools, *args: str) -> str:
    verbose(f"  $ manage {shlex.join(args)}")
    result = subprocess.run([*tools.manage, *args], cwd=MANAGE_DIR,
                            capture_output=True, text=True)
    if result.returncode != 0:
        fatal(f"`manage {shlex.join(args)}` failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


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


def worker_exists(url: str) -> bool:
    """Is a Worker deployed at the workers.dev `url`? Without one, Cloudflare
    answers 404 with error code 1042. The frontend is static assets, so this
    doesn't start the container."""
    status, body = http_get(url + "/")
    return not (status == 404 and "1042" in body)


def publish(compiled: list[Compiled], tools: Tools, yes: bool) -> dict[str, str]:
    """Step 7: upload each language's new corpora and its staging config as
    the release of LANG-staging in R2, and restart korp-LANG-staging (or
    deploy it, the first time). Returns the Workers' URLs, per language."""
    urls = {}
    for i, c in enumerate(compiled, 1):
        name = staging(c.lang)
        print(f"\n[{i}/{len(compiled)}] publish {name}")
        # the corpora the staging config lists that weren't compiled now are
        # taken from R2 (the staging release, or else the language's)
        manage(tools, "data", "upload", c.lang, "--staging",
               "--cwb-dir", str(c.cwb_dir), "--config-dir", str(CONFIG_DIR))
        url = manage_output(tools, "url", c.lang, "--staging")
        if worker_exists(url):
            # a new container fetches the new release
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


# --- Step 8: verify --------------------------------------------------------


# How long a container may take to start (fetching and unpacking the
# release): a cold start of fkv took 26 s
START_TIMEOUT = 300


def api_json(url: str, what: str) -> dict:
    """GET an API `url` and parse its JSON, waiting for the container to
    start: retried while there's no answer or a 5xx, for START_TIMEOUT."""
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


def config_warnings(api: str, mode: str) -> list[str]:
    """The warnings of the corpus config of a mode (e.g. a preset that
    doesn't exist); [] if it can't be had."""
    try:
        cfg = api_json(f"{api}/corpora/config?mode={urllib.parse.quote(mode)}",
                       f"corpus config ({mode})")
    except (RuntimeError, ValueError):
        return []
    return cfg.get("warnings") or []


def verify(compiled: list[Compiled], urls: dict[str, str], tools: Tools) -> list[str]:
    """Step 8: check each staging instance: its corpus config (all modes)
    loads, has the new corpora, and has no warnings that the language's
    production instance doesn't have too; /corpora/info knows the new
    corpora, with tokens; and a query on each gives hits. Returns the
    problems."""
    problems = []
    for c in compiled:
        url, name = urls[c.lang], staging(c.lang)
        print(f"\nverify {name} ({url})")
        api = url + "/api"
        production_api = manage_output(tools, "url", c.lang) + "/api"
        try:
            config = api_json(f"{api}/corpora/config", "corpus config")
            in_config = set()
            for mode in config.get("modes", []):
                m = mode["mode"]
                cfg = config if m == config.get("mode", "default") else api_json(
                    f"{api}/corpora/config?mode={urllib.parse.quote(m)}", f"corpus config ({m})")
                in_config |= set(cfg.get("corpora", {}))
                warnings = cfg.get("warnings") or []
                if warnings:
                    known = set(config_warnings(production_api, m))
                    old = [w for w in warnings if w in known]
                    if old:
                        print(f"  corpus config ({m}): {len(old)} warnings that {c.lang} has too, e.g.: {old[0]}")
                    for warning in warnings:
                        if warning not in known:
                            problems.append(f"{name}: corpus config ({m}): {warning}")
            for corpus in c.corpora:
                if corpus not in in_config:
                    problems.append(f"{name}: {corpus} is in no mode of the corpus config")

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
        except (RuntimeError, ValueError, KeyError) as e:
            problems.append(f"{name}: {e}")
    return problems


# --- main -------------------------------------------------------------------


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
        "--work-dir", type=lambda p: Path(p).expanduser().absolute(),
        default=Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "update_korp",
        metavar="DIR",
        help="where logs and the compiled corpora go (default: ~/.cache/update_korp)",
    )
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="show more of what is done (e.g. where each tool was found)")
    parser.add_argument(
        "--korp-mono-rs",
        type=lambda p: Path(p).expanduser().absolute(),
        default=os.environ.get("KORP_MONO_RS") and Path(os.environ["KORP_MONO_RS"]).expanduser().absolute(),
        metavar="PATH",
        help="korp-mono-rs: its crate directory (built with cargo), or the binary\n"
             "(default: $KORP_MONO_RS; required)",
    )
    parser.add_argument(
        "--download-strategy",
        type=parse_download_strategy,
        default=DownloadStrategy(kind="merge"),
        metavar="STRATEGY",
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


def main():
    global VERBOSE
    # the tools this runs write to the same terminal: keep the order
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    VERBOSE = args.verbose
    strategy = args.download_strategy

    # step 0: preflight
    # TODO: the steps to run, from the arguments
    steps = ALL_STEPS
    if strategy.kind == "local":
        # no GitHub, no cloudanalysis: nothing that needs the network
        steps = [step for step in steps if step not in (STEP_DISCOVER, STEP_DOWNLOAD)]
    tools = preflight(args, steps)

    # where the analyses are or go: the root with the corpus dirs (merge,
    # local), or the directory (tempdir; None: a new one, made when
    # downloading)
    if strategy.kind in ("merge", "local"):
        base = strategy.root if strategy.root is not None else find_gut_root()
    else:
        base = strategy.dir

    # steps 1 and 2: discover, plan and confirm
    if strategy.kind == "local":
        # without the network: what's on disk
        repos = discover_local(args.langs, base)
        if not repos:
            fatal(f"no corpus-* directories in {base} for {', '.join(args.langs)}")
        plan_local(repos)
    else:
        repos = discover(args.langs, strategy, base)
        if not repos:
            fatal(f"no corpus repos on GitHub for {', '.join(args.langs)}")
        ca = load_cloudanalysis_download(tools.cloudanalysis_download)
        plan_downloads(repos, strategy, ca)
    plan_korp_mono(repos, base, args.langs)
    if STEP_CONFIG in steps:
        plan_config(repos, args.yes)
    if not print_plan(repos, base, strategy, args.work_dir, steps):
        return 1
    if not any(repo.action in HAS_ANALYSIS for repo in repos):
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
    print(f"their config ({', '.join(str((CONFIG_DIR / staging(c.lang)).relative_to(REPO_DIR)) for c in compiled)}) "
          "isn't committed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
