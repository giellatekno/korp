use std::path::PathBuf;

use clap::Parser;
use compile_cwb_mono::*;

/// Compile the korp_mono/ files of a language's corpora into
/// Corpus WorkBench data for Korp, one corpus per category,
/// named LANG_CATEGORY_YYYYMMDD.
#[derive(Debug, Parser)]
#[command(version)]
struct Args {
    /// The language, e.g. "sme"; all corpus-LANG[-x-closed] repos in the
    /// root are compiled.
    lang: String,

    /// The directory that contains the corpus-LANG repos, e.g.
    /// ~/gut/giellalt. Default: <root in the gut config>/giellalt.
    #[arg(long, value_name = "DIR")]
    root: Option<PathBuf>,

    /// Where to write the output (vrts/ and cwb/{data,registry}). It is
    /// deleted and recreated first, so it must not exist, be empty, or be
    /// the output of a previous run.
    #[arg(long, value_name = "DIR", default_value = "compiled_mono")]
    out_dir: PathBuf,
}

fn main() -> std::process::ExitCode {
    match run() {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("error: {e}");
            std::process::ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args = Args::parse();
    let root = match args.root {
        Some(dir) => {
            if !dir.is_dir() {
                return Err(format!("--root {}: not a directory", dir.display()).into());
            }
            gtcorpusutil::Root::new(dir)
        }
        None => gtcorpusutil::Root::from_gut_config()?,
    };

    let t0 = std::time::Instant::now();
    println!(
        "compile-cwb-mono lang={} root={} out-dir={}...",
        args.lang,
        root.as_path().display(),
        args.out_dir.display(),
    );

    compile_cwb_mono(root, &args.lang, &args.out_dir)?;

    let dur = t0.elapsed();
    println!("all done (in {dur:?})");
    Ok(())
}
