//! The languages (Korp instances) we know about.

macro_rules! langs {
    ($($variant:ident => $code:literal,)*) => {
        #[derive(Copy, Clone, Debug, PartialEq, Eq)]
        pub enum Lang {
            $($variant,)*
        }

        impl Lang {
            pub const ALL: &[Lang] = &[$(Lang::$variant,)*];

            pub fn as_str(&self) -> &'static str {
                match self {
                    $(Self::$variant => $code,)*
                }
            }
        }
    };
}

langs! {
    Fao => "fao",
    Fit => "fit",
    Fkv => "fkv",
    Koi => "koi",
    Kpv => "kpv",
    Mdf => "mdf",
    Mhr => "mhr",
    Mrj => "mrj",
    Myv => "myv",
    Olo => "olo",
    Sma => "sma",
    Sme => "sme",
    // Preview of sme with the 2026 analyses (cloudanalysis runner), next to
    // korp-sme until it is approved and replaces sme's corpora. Not a language.
    Sme2026 => "sme2026",
    Smj => "smj",
    Smn => "smn",
    Sms => "sms",
    Udm => "udm",
    Vep => "vep",
    Vro => "vro",
}

impl std::fmt::Display for Lang {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

impl std::str::FromStr for Lang {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::ALL
            .iter()
            .copied()
            .find(|lang| lang.as_str() == s)
            .ok_or_else(|| {
                let all: Vec<&str> = Self::ALL.iter().map(Lang::as_str).collect();
                format!("unknown language '{s}' (known: {})", all.join(", "))
            })
    }
}

/// A Korp instance: a language's, or its staging instance (`--staging`),
/// where new corpora are checked before they go into the language's. The
/// staging instance has its own Worker (korp-<lang>-staging), release in R2
/// (langs/<lang>-staging/) and corpus config
/// (gtweb2_config/corpus_configs/<lang>-staging/), and the language's
/// frontend config.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct Instance {
    pub lang: Lang,
    pub staging: bool,
}

/// The name of a language's staging instance.
pub fn staging_name(lang: &str) -> String {
    format!("{lang}-staging")
}

impl Instance {
    /// "fkv", or "fkv-staging": in the Worker name, R2 and the config dir
    pub fn name(&self) -> String {
        if self.staging { staging_name(self.lang.as_str()) } else { self.lang.as_str().to_string() }
    }
}

impl std::fmt::Display for Instance {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.name())
    }
}
