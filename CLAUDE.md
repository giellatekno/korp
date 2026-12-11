# Giellatekno's Korp

Korp instances for GiellaLT's corpora, one per language, on Cloudflare
(Workers + containers + R2). `README.md` still mostly describes the old
on-prem setup (tasks.py, gtweb-02). For the Cloudflare setup, accounts,
versions and working style, read `TODO.md`, section *Context*.

## What's where

- `manage/`: Rust CLI (`manage`); run it from `manage/`. It deploys the
  Worker `korp-<lang>` (frontend + korp-backend container) and uploads
  corpora and corpus configs to the R2 bucket `korp-corpora` as releases
  (`langs/<lang>/current`). `--staging` targets `korp-<lang>-staging`.
- `update_korp.py`: rebuilds a language's corpora from new analyses and
  publishes them to its staging instance. `--help` is for users. The comment
  "How it works" after the docstring has the details of each step.
- `compile-cwb-mono/`: korp_mono → CWB corpora, one per category.
- `gen-altorth-korps/`: the historical-orthography corpora (see `hist/` below).
- `gtweb2_config/`: `corpus_configs/<lang>/` (backend config),
  `front/config-<lang>.yaml` (frontend), `attributes/` (shared attribute
  presets, copied into the staging configs).
- `korp-vue-instance/`: our frontend customisation.
- `untrack_analysed.py`: one-off script that removes `analysed/` from git in
  the corpus repos.
- Outside this repo:
  - korp-mono-rs (github.com/giellatekno/korp-mono-rs): analysed JSONL →
    korp_mono. update_korp.py takes its location from `--korp-mono-rs` or
    `$KORP_MONO_RS`.
  - `cloudanalysis-download.py` in giella-core's `scripts/`.
  - The corpus repos `corpus-<lang>[-x-closed]` in the gut root's
    `giellalt/`.

## The pipeline

cloudanalysis (analyses in the cloud) → `analysed/*.jsonl` → korp-mono-rs →
`korp_mono/*.xml` → compile-cwb-mono → CWB `registry/` + `data/` →
`manage data upload` → R2 → `manage restart` → Korp. update_korp.py runs all
of it, into staging. Promoting staging to production is not written yet.

## Corpus repos

- `corpus-<lang>` is open, `-x-closed` is closed, and `-x-sensitive` is
  sensitive. Sensitive corpora don't go into Korp until the corpus
  maintainer says so.
- `corpus-<lang>-orig` holds the original documents (git lfs). Never clone,
  download or touch these.
- `converted/` is tracked in git. `analysed/` (from cloudanalysis) is not
  tracked, and must not be. `korp_mono/` is generated.
- The top-level directories are the **categories** (genres), and each
  becomes one Korp corpus `<lang>_<category>_<YYYYMMDD>`: admin, bible,
  blogs, facta, ficti, laws, literature, news, science, wikipedia, …
  - **`hist/` is special**: texts in a historical orthography (sme, smj),
    with category directories of its own inside (`hist/news/`, …). There is
    no analyser for that orthography. korp-mono-rs and compile-cwb-mono skip
    it, without comment: it goes into a Korp of its own, through
    `gen-altorth-korps/`.
  - **`inc/` means "incoming"**: documents not categorised yet. They aren't
    put into Korp; compile-cwb-mono warns about them. Every document should
    fit one of the existing categories. A new category needs very good
    arguments.
- **`stable/`** (in corpus-nob and corpus-sme: `stable/converted/`,
  `stable/tmx/`) is an old snapshot, said to be known good, in an older
  format (no `conversion_status`, so not valid against corpus.dtd). Ignore
  it completely: nothing here reads it. Why it exists is to be asked of
  the corpus maintainers (`TODO-adjust-xml-schema.md`).

## Korp and CWB terms

- **Positional attributes** are the columns of each token: word, lemma, pos,
  msd, ref, deprel, dephead. **Structural attributes** are regions, and the
  document's metadata is on `<text>`: text_title, text_first_name,
  text_last_name, text_nationality, text_gt_domain (the genre), text_date,
  …
- `word` is Korp's own attribute. Don't list it as a preset in a corpus
  yaml: that only gives the warning "Attribute preset 'word' … does not
  exist". The old yamls still do it.
- An attribute that a corpus yaml lists but that has no preset file
  (`attributes/<positional|structural>/<name>.yaml`) is silently dropped.
  It only shows up in the `warnings` of `/api/corpora/config`.
- Each corpus yaml names its mode (`mode: - name: default`). The mode files
  don't list corpora.
- `text_date` `0000-00-00` (year missing) is deliberate: date search needs
  the attribute on every text.
- The sentences of every document are shuffled when compiling, because
  closed corpora must not be readable in order. So context and within in
  Korp must be at most 1 sentence.
- Corpus ids: the registry file names are lowercase (`fkv_news_20210319`),
  and CWB/CQP use them uppercase.

## Metadata and labels

- The document metadata comes from the `<header>` of each analysed document
  (author is `<author><person firstname=… lastname=…/>`; `<author><unknown/>`
  marks an author as unknown on purpose). korp-mono-rs reports what's
  missing in `METADATA_WARNINGS.txt`, for the corpus maintainers. Missing
  metadata never stops a document from being converted.
- Labels are given in eng, nob, fin, rus and sme. **Don't write North Sámi
  (sme) labels**: put the English one in their place, and a translator
  fills them in. Finnish and Russian labels get checked by a native speaker.
  `TODO-attribute-labels.md` lists what's still to be checked.
- Lemmas the generator can't generate (`NOT_GENERATED.txt`) are expected:
  they're for the language's maintainers, not a bug here.

## Practicalities

- Docker, never podman: `unset DOCKER_HOST` if it points at podman.
- `/tmp` is in RAM: use `/var/tmp` for big temporary files. Disk space is
  limited: check `df` before writing a lot.
- Cloudflare refuses Python's default User-Agent (`Python-urllib`, error
  1010): send your own. A workers.dev URL with no Worker behind it answers
  404 with error code 1042.
- New data needs `manage data upload` + `manage restart`. `manage deploy` is
  only needed for code, frontend or image changes, or a new Worker.
