//! Counterparty name normalization and canonical catalog item matching.
//!
//! Bit-exact Rust implementation of `app.domain.party_names` and
//! `app.domain.canonical_matching` with batch matching for large price lists.

use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;

fn legal_form_regexes() -> &'static [Regex] {
    static RE: OnceLock<Vec<Regex>> = OnceLock::new();
    RE.get_or_init(|| {
        // Longest first: matches backend/app/domain/party_names.py verbatim.
        let patterns = [
            r"общество с ограниченной ответственностью",
            r"закрытое акционерное общество",
            r"публичное акционерное общество",
            r"открытое акционерное общество",
            r"акционерное общество",
            r"индивидуальный предприниматель",
            r"\bооо\b",
            r"\bзао\b",
            r"\bоао\b",
            r"\bпао\b",
            r"\bао\b",
            r"\bип\b",
            r"\bгуп\b",
            r"\bмуп\b",
        ];
        patterns
            .iter()
            .map(|p| Regex::new(p).expect("valid legal form regex"))
            .collect()
    })
}

fn quotes_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"["'«»“”„()]"#).expect("valid quotes regex"))
}

fn whitespace_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").expect("valid whitespace regex"))
}

fn canonical_non_alnum_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[^a-zа-я0-9]+").expect("valid canonical regex"))
}

/// Lowercase counterparty name without legal form, quotes, or extra spaces.
/// Intentionally preserves 'ё' to stay bit-exact with `party_names.company_core_name`.
pub fn company_core_name(name: &str) -> String {
    let mut s = name.to_lowercase().trim().to_string();
    for re in legal_form_regexes() {
        s = re.replace_all(&s, "").into_owned();
    }
    s = quotes_regex().replace_all(&s, "").into_owned();
    whitespace_regex()
        .replace_all(&s, " ")
        .trim()
        .to_string()
}

/// Normalize catalog text for lexical token matching (`canonical_matching.normalize`).
pub fn canonical_normalize(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let lowered = text.to_lowercase().replace('ё', "е");
    canonical_non_alnum_regex()
        .replace_all(&lowered, " ")
        .trim()
        .to_string()
}

/// Extract unique tokens with character length > 1 (Unicode chars, NOT UTF-8 bytes!).
pub fn canonical_token_set(text: &str) -> HashSet<String> {
    canonical_normalize(text)
        .split_whitespace()
        .filter(|tok| tok.chars().count() > 1)
        .map(str::to_string)
        .collect()
}

fn score_token_sets(entry_tokens: &HashSet<String>, cand_tokens: &HashSet<String>) -> f64 {
    if entry_tokens.is_empty() || cand_tokens.is_empty() {
        return 0.0;
    }
    let overlap = entry_tokens.intersection(cand_tokens).count();
    if overlap == 0 {
        return 0.0;
    }
    let coverage = overlap as f64 / cand_tokens.len() as f64;
    let union_len = entry_tokens.len() + cand_tokens.len() - overlap;
    let jaccard = overlap as f64 / union_len as f64;
    0.7 * coverage + 0.3 * jaccard
}

fn round3(val: f64) -> f64 {
    (val.min(1.0) * 1000.0).round() / 1000.0
}

/// Score a catalog entry string against one canonical item and its aliases.
pub fn canonical_score_pair(entry_text: &str, canonical_name: &str, aliases: &[String]) -> f64 {
    let entry_tokens = canonical_token_set(entry_text);
    if entry_tokens.is_empty() {
        return 0.0;
    }
    let mut best = score_token_sets(&entry_tokens, &canonical_token_set(canonical_name));
    for alias in aliases {
        let s = score_token_sets(&entry_tokens, &canonical_token_set(alias));
        if s > best {
            best = s;
        }
    }
    round3(best)
}

pub type MatchResult = (Option<String>, Option<String>, f64, String);

struct PreTokenizedCandidate {
    id: String,
    name: String,
    token_sets: Vec<HashSet<String>>,
}

fn pretokenize_candidates(
    candidates: &[(String, String, Vec<String>)],
) -> Vec<PreTokenizedCandidate> {
    candidates
        .iter()
        .map(|(id, name, aliases)| {
            let mut sets = Vec::with_capacity(1 + aliases.len());
            let name_set = canonical_token_set(name);
            if !name_set.is_empty() {
                sets.push(name_set);
            }
            for alias in aliases {
                let s = canonical_token_set(alias);
                if !s.is_empty() {
                    sets.push(s);
                }
            }
            PreTokenizedCandidate {
                id: id.clone(),
                name: name.clone(),
                token_sets: sets,
            }
        })
        .collect()
}

fn match_one_pretokenized(
    entry_text: &str,
    prepared: &[PreTokenizedCandidate],
    auto_threshold: f64,
    review_threshold: f64,
) -> MatchResult {
    let entry_tokens = canonical_token_set(entry_text);
    if entry_tokens.is_empty() {
        return (None, None, 0.0, "none".to_string());
    }
    let mut best_idx: Option<usize> = None;
    let mut best_score = 0.0_f64;

    for (idx, cand) in prepared.iter().enumerate() {
        let mut cand_best = 0.0_f64;
        for tset in &cand.token_sets {
            let s = score_token_sets(&entry_tokens, tset);
            if s > cand_best {
                cand_best = s;
            }
        }
        let rounded = round3(cand_best);
        if rounded > best_score {
            best_score = rounded;
            best_idx = Some(idx);
        }
    }

    if best_score >= auto_threshold {
        if let Some(idx) = best_idx {
            let c = &prepared[idx];
            return (
                Some(c.id.clone()),
                Some(c.name.clone()),
                best_score,
                "auto".to_string(),
            );
        }
    } else if best_score >= review_threshold {
        if let Some(idx) = best_idx {
            let c = &prepared[idx];
            return (
                Some(c.id.clone()),
                Some(c.name.clone()),
                best_score,
                "review".to_string(),
            );
        }
    }
    (None, None, best_score, "none".to_string())
}

pub fn canonical_best_match(
    entry_text: &str,
    candidates: &[(String, String, Vec<String>)],
    auto_threshold: f64,
    review_threshold: f64,
) -> MatchResult {
    let prepared = pretokenize_candidates(candidates);
    match_one_pretokenized(entry_text, &prepared, auto_threshold, review_threshold)
}

pub fn canonical_batch_match(
    entries: &[String],
    candidates: &[(String, String, Vec<String>)],
    auto_threshold: f64,
    review_threshold: f64,
) -> Vec<MatchResult> {
    let prepared = pretokenize_candidates(candidates);
    entries
        .iter()
        .map(|entry| match_one_pretokenized(entry, &prepared, auto_threshold, review_threshold))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_company_core_name_legal_forms_and_quotes() {
        assert_eq!(company_core_name(r#"ООО "ИНАТЕК-М""#), "инатек-м");
        assert_eq!(company_core_name("ООО «ИНАТЕК-М»"), "инатек-м");
        assert_eq!(
            company_core_name("Общество с ограниченной ответственностью ИНАТЕК-М"),
            "инатек-м"
        );
        assert_eq!(
            company_core_name("Закрытое акционерное общество «Звезда»"),
            "звезда"
        );
        // Preserves 'ё'
        assert_eq!(company_core_name("ООО «Берёзка»"), "берёзка");
    }

    #[test]
    fn test_canonical_cyrillic_single_char_filtered() {
        // Single Cyrillic letters ('в', 'м') are 2 UTF-8 bytes but 1 char -> MUST be filtered out.
        let toks = canonical_token_set("Фреза в сборе Ø12 м");
        assert!(!toks.contains("в"));
        assert!(!toks.contains("м"));
        assert!(toks.contains("фреза"));
        assert!(toks.contains("сборе"));
        assert!(toks.contains("12"));
    }

    #[test]
    fn test_canonical_batch_match_decisions() {
        let candidates = vec![(
            "id-1".to_string(),
            "Фреза концевая".to_string(),
            vec!["Концевая фреза".to_string()],
        )];
        let results = canonical_batch_match(
            &["Фреза концевая Ø12 твердосплавная".to_string()],
            &candidates,
            0.75,
            0.5,
        );
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].0.as_deref(), Some("id-1"));
        assert_eq!(results[0].3, "auto");
        assert!(results[0].2 >= 0.75);
    }
}
