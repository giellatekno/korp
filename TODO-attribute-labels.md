# TODO: check the labels of the structural attributes

The structural attributes are the metadata of each document in Korp: title,
author, genre, date and so on. Their labels are in
`gtweb2_config/attributes/structural/text_*.yaml`. update_korp.py copies these
into the staging configs (`corpus_configs/LANG-staging/attributes/structural/`).
The production configs (`corpus_configs/LANG/`) still have their old labels.

Fix a label in `gtweb2_config/attributes/structural/`, then tick it off here.

## North Sámi (sme): all to be translated

Every sme label is the English one for now. A Sámi speaker found the earlier
suggestions inaccurate, including the old labels the configs had (Namma,
Giella, Álgovuolggálaš giella, Ovdanamma, Goargu, Dáhton; Šáŋŋer from
translations/corpora-sme.json).

- [ ] text_title: Title
- [ ] text_lang: Language
- [ ] text_orig_lang: Original language
- [ ] text_gt_domain: Genre
- [ ] text_first_name: Author's first name
- [ ] text_last_name: Author's last name
- [ ] text_nationality: Author's nationality
- [ ] text_date: Date
- [ ] text_datefrom: Date from
- [ ] text_dateto: Date to
- [ ] text_timefrom: Time from
- [ ] text_timeto: Time to
- [ ] text_sentence_count: Sentence count
- [ ] text_token_count: Token count

## Finnish (fin) and Russian (rus): to be checked

\* new: suggested by Claude; the others are from the existing configs.

| Attribute | English | Finnish | ✓ | Russian | ✓ |
|---|---|---|---|---|---|
| text_title | Title | Nimi | [ ] | Название* | [ ] |
| text_lang | Language | Kieli | [ ] | Язык | [ ] |
| text_orig_lang | Original language | Alkuperäinen kieli | [ ] | Язык оригинала* | [ ] |
| text_gt_domain | Genre | Tekstilaji | [ ] | Жанр* | [ ] |
| text_first_name | Author's first name | Kirjoittajan etunimi* | [ ] | Имя автора* | [ ] |
| text_last_name | Author's last name | Kirjoittajan sukunimi* | [ ] | Фамилия автора* | [ ] |
| text_nationality | Author's nationality | Kirjoittajan kansallisuus* | [ ] | Страна автора* | [ ] |
| text_date | Date | Päivämäärä | [ ] | Дата* | [ ] |
| text_datefrom | Date from | Alkupäivämäärä* | [ ] | Начальная дата* | [ ] |
| text_dateto | Date to | Loppupäivämäärä* | [ ] | Конечная дата* | [ ] |
| text_timefrom | Time from | Alkuaika* | [ ] | Начальное время* | [ ] |
| text_timeto | Time to | Loppuaika* | [ ] | Конечное время* | [ ] |
| text_sentence_count | Sentence count | Lauseiden määrä* | [ ] | Число предложений* | [ ] |
| text_token_count | Token count | Saneiden määrä* | [ ] | Число токенов* | [ ] |

Notes for the checker:

- **text_title (Russian):** the configs had "Заголовок", which means a heading.
  "Название" is the title of a work.
- **text_nationality:** the values are country codes (NO, FI, …). That's why
  the Russian is "Страна автора" ("author's country"): "Национальность" would
  mean ethnicity.
- **Finnish "lause":** matches the "1 lause" already used for context and
  within in the corpus yamls. "Sane" is the usual Finnish term for a token.
- **Norwegian "Antall token":** "Antall ord" ("number of words") would be
  friendlier, but punctuation counts as tokens too.

## English and Norwegian: changed from before

- [ ] text_first_name, text_last_name: "First name" / "Last name" are now
  "Author's first name" / "Author's last name" ("Forfatters fornavn" /
  "Forfatters etternavn"), because the bare names don't say whose name it is.
- [ ] text_nationality, text_gt_domain: new presets (there were none, so Korp
  didn't show these attributes at all).
- [ ] text_token_count: "Antall token" is new; it only had English.

## Also

- [ ] Can korp-vue hide text_datefrom, text_dateto, text_timefrom and
  text_timeto from the document metadata, while date search still uses them?
- [ ] Genre (text_gt_domain) shows the raw code (admin, facta, …). Korp can
  translate attribute values, if wanted.
- [ ] corpus_configs/olo/attributes/structural/text_first_name.yaml has
  `olo: Имя`, which should be `rus:`. text_title.yaml there has `rus: Имя`
  ("name").
- [ ] When the labels are checked, the production configs
  (corpus_configs/LANG/attributes/structural/) can get them too, or they can
  arrive with the staging config when it is promoted.
