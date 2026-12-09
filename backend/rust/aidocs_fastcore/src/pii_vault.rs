//! Reversible PII Turn Vault & chunk-boundary-safe SSE streaming detokenizer (Package R2).
//!
//! Deterministically replaces sensitive commercial entities (Russian legal entities,
//! checksum-validated INNs, KPPs, 20-digit bank accounts, emails, phones, and custom
//! dictionary terms) with short `[CAT_NNN]` placeholders before sending prompts to
//! frontier cloud LLMs, and restores them on-the-fly across arbitrary SSE chunk splits.

use std::collections::HashMap;
use std::sync::OnceLock;

use aho_corasick::{AhoCorasick, AhoCorasickBuilder, MatchKind};
use regex::Regex;
use serde::{Deserialize, Serialize};

fn existing_token_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\[[A-Z]{2,12}_[0-9]{3,5}\]").expect("valid token re"))
}

fn org_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r#"(?:(?:ООО|ПАО|ЗАО|ОАО|АО|ГУП|МУП)\s*[«"“][^»"”\r\n]{2,80}[»"”]|(?:Общество с ограниченной ответственностью|Акционерное общество|Публичное акционерное общество|Закрытое акционерное общество|Открытое акционерное общество)\s+[«"“][^»"”\r\n]{2,80}[»"”]|ИП\s+[А-ЯЁ][а-яё]{1,30}\s+[А-ЯЁ][а-яё]{1,30}(?:\s+[А-ЯЁ][а-яё]{1,30})?)"#,
        )
        .expect("valid org re")
    })
}

fn labeled_inn_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\bИНН\s*[:№#]?\s*(\d{10}|\d{12})\b").expect("valid inn re"))
}

fn standalone_digits_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b(\d{10}|\d{12})\b").expect("valid digits re"))
}

fn kpp_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\bКПП\s*[:№#]?\s*(\d{9})\b").expect("valid kpp re"))
}

fn bank_account_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b(?:405|406|407|408|301)\d{17}\b").expect("valid acct re"))
}

fn email_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b").expect("valid email re")
    })
}

fn phone_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?:(?:\+7|8)[\s(.\-]*\d{3}[\s).\-\s]*\d{3}[\s.\-]*\d{2}[\s.\-]*\d{2})\b")
            .expect("valid phone re")
    })
}

/// Official Russian FNS mod-11 checksum validation for 10- and 12-digit INNs.
/// Prevents false-positive redaction of arbitrary 10/12-digit drawing or catalog codes.
pub fn is_valid_russian_inn(digits: &str) -> bool {
    let bytes = digits.as_bytes();
    if bytes.len() != 10 && bytes.len() != 12 {
        return false;
    }
    if !bytes.iter().all(|b| b.is_ascii_digit()) {
        return false;
    }
    // Reject trivial all-same-digit sequences like 0000000000.
    if bytes.iter().all(|&b| b == bytes[0]) {
        return false;
    }
    let d: Vec<u32> = bytes.iter().map(|b| (b - b'0') as u32).collect();
    if d.len() == 10 {
        let weights = [2, 4, 10, 3, 5, 9, 4, 6, 8];
        let sum: u32 = weights.iter().zip(d.iter()).map(|(w, x)| w * x).sum();
        ((sum % 11) % 10) == d[9]
    } else {
        let w11 = [7, 2, 4, 10, 3, 5, 9, 4, 6, 8];
        let w12 = [3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8];
        let c11 = (w11.iter().zip(d.iter()).map(|(w, x)| w * x).sum::<u32>() % 11) % 10;
        let c12 = (w12.iter().zip(d.iter()).map(|(w, x)| w * x).sum::<u32>() % 11) % 10;
        c11 == d[10] && c12 == d[11]
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct VaultSnapshot {
    value_to_token: HashMap<String, String>,
    token_to_value: HashMap<String, String>,
    counters: HashMap<String, usize>,
    custom_terms: Vec<(String, String)>,
}

pub struct PiiTurnVaultCore {
    value_to_token: HashMap<String, String>,
    token_to_value: HashMap<String, String>,
    counters: HashMap<String, usize>,
    custom_terms: Vec<(String, String)>,
    custom_ac: Option<AhoCorasick>,
}

impl PiiTurnVaultCore {
    pub fn new(custom_terms: Vec<(String, String)>) -> Self {
        let cleaned: Vec<(String, String)> = custom_terms
            .into_iter()
            .filter(|(cat, val)| !cat.trim().is_empty() && val.trim().chars().count() >= 2)
            .map(|(cat, val)| {
                let c: String = cat
                    .trim()
                    .to_ascii_uppercase()
                    .chars()
                    .filter(|ch| ch.is_ascii_uppercase())
                    .take(12)
                    .collect();
                (if c.is_empty() { "TERM".to_string() } else { c }, val)
            })
            .collect();

        let custom_ac = if cleaned.is_empty() {
            None
        } else {
            let patterns: Vec<&str> = cleaned.iter().map(|(_, v)| v.as_str()).collect();
            AhoCorasickBuilder::new()
                .match_kind(MatchKind::LeftmostLongest)
                .build(patterns)
                .ok()
        };

        Self {
            value_to_token: HashMap::new(),
            token_to_value: HashMap::new(),
            counters: HashMap::new(),
            custom_terms: cleaned,
            custom_ac,
        }
    }

    pub fn mapping_size(&self) -> usize {
        self.token_to_value.len()
    }

    pub fn token_map(&self) -> HashMap<String, String> {
        self.token_to_value.clone()
    }

    fn intern(&mut self, category: &str, raw: &str) -> String {
        if existing_token_re().is_match(raw) {
            return raw.to_string();
        }
        if let Some(tok) = self.value_to_token.get(raw) {
            return tok.clone();
        }
        let next = self.counters.entry(category.to_string()).or_insert(0);
        *next += 1;
        let token = format!("[{}_{:03}]", category, *next);
        self.value_to_token.insert(raw.to_string(), token.clone());
        self.token_to_value.insert(token.clone(), raw.to_string());
        token
    }

    fn apply_regex(&mut self, input: &str, re: &Regex, category: &str) -> String {
        let mut out = String::with_capacity(input.len());
        let mut last = 0;
        for m in re.find_iter(input) {
            out.push_str(&input[last..m.start()]);
            let tok = self.intern(category, m.as_str());
            out.push_str(&tok);
            last = m.end();
        }
        out.push_str(&input[last..]);
        out
    }

    fn apply_group1_regex(&mut self, input: &str, re: &Regex, category: &str) -> String {
        let mut out = String::with_capacity(input.len());
        let mut last = 0;
        for caps in re.captures_iter(input) {
            if let Some(m) = caps.get(1) {
                out.push_str(&input[last..m.start()]);
                let tok = self.intern(category, m.as_str());
                out.push_str(&tok);
                last = m.end();
            }
        }
        out.push_str(&input[last..]);
        out
    }

    fn apply_standalone_inn(&mut self, input: &str) -> String {
        let mut out = String::with_capacity(input.len());
        let mut last = 0;
        for m in standalone_digits_re().find_iter(input) {
            if is_valid_russian_inn(m.as_str()) {
                out.push_str(&input[last..m.start()]);
                let tok = self.intern("INN", m.as_str());
                out.push_str(&tok);
                last = m.end();
            }
        }
        out.push_str(&input[last..]);
        out
    }

    /// Deterministically replace PII entities with `[CAT_NNN]` placeholders.
    pub fn tokenize(&mut self, text: &str) -> String {
        if text.is_empty() {
            return String::new();
        }
        let mut current = text.to_string();

        // 1. Caller-supplied explicit terms (longest match first via Aho-Corasick).
        if let Some(ac) = self.custom_ac.as_ref() {
            let matches: Vec<(usize, usize, usize)> = ac
                .find_iter(&current)
                .map(|m| (m.start(), m.end(), m.pattern().as_usize()))
                .collect();
            if !matches.is_empty() {
                let mut replaced = String::with_capacity(current.len());
                let mut last = 0;
                for (start, end, pat_idx) in matches {
                    if start < last {
                        continue;
                    }
                    replaced.push_str(&current[last..start]);
                    let cat = self.custom_terms[pat_idx].0.clone();
                    let raw = current[start..end].to_string();
                    let tok = self.intern(&cat, &raw);
                    replaced.push_str(&tok);
                    last = end;
                }
                replaced.push_str(&current[last..]);
                current = replaced;
            }
        }

        // 2. Built-in commercial & PII detectors (order: structured -> specific -> general).
        current = self.apply_regex(&current, org_re(), "ORG");
        current = self.apply_regex(&current, email_re(), "EMAIL");
        current = self.apply_regex(&current, bank_account_re(), "ACCT");
        current = self.apply_group1_regex(&current, labeled_inn_re(), "INN");
        current = self.apply_group1_regex(&current, kpp_re(), "KPP");
        current = self.apply_standalone_inn(&current);
        current = self.apply_regex(&current, phone_re(), "PHONE");

        current
    }

    /// One-shot detokenization of a complete string.
    pub fn detokenize(&self, text: &str) -> String {
        if text.is_empty() || self.token_to_value.is_empty() {
            return text.to_string();
        }
        let mut out = String::with_capacity(text.len());
        let mut last = 0;
        for m in existing_token_re().find_iter(text) {
            out.push_str(&text[last..m.start()]);
            if let Some(orig) = self.token_to_value.get(m.as_str()) {
                out.push_str(orig);
            } else {
                out.push_str(m.as_str());
            }
            last = m.end();
        }
        out.push_str(&text[last..]);
        out
    }

    pub fn export_json(&self) -> Result<String, String> {
        let snap = VaultSnapshot {
            value_to_token: self.value_to_token.clone(),
            token_to_value: self.token_to_value.clone(),
            counters: self.counters.clone(),
            custom_terms: self.custom_terms.clone(),
        };
        serde_json::to_string(&snap).map_err(|e| format!("vault export: {e}"))
    }

    pub fn from_json(json: &str) -> Result<Self, String> {
        let snap: VaultSnapshot =
            serde_json::from_str(json).map_err(|e| format!("vault import: {e}"))?;
        let mut vault = Self::new(snap.custom_terms);
        vault.value_to_token = snap.value_to_token;
        vault.token_to_value = snap.token_to_value;
        vault.counters = snap.counters;
        Ok(vault)
    }

    pub fn new_stream_detokenizer(&self) -> PiiStreamDetokenizerCore {
        PiiStreamDetokenizerCore::new(self.token_to_value.clone())
    }
}

/// Chunk-boundary-safe streaming detokenizer for SSE token deltas.
pub struct PiiStreamDetokenizerCore {
    token_to_value: HashMap<String, String>,
    pending: String,
}

impl PiiStreamDetokenizerCore {
    pub fn new(token_to_value: HashMap<String, String>) -> Self {
        Self {
            token_to_value,
            pending: String::new(),
        }
    }

    /// Returns true if `s` (which starts with `[`) could still grow into a `[CAT_NNN]` token.
    fn is_possible_token_prefix(s: &str) -> bool {
        let bytes = s.as_bytes();
        if bytes.is_empty() || bytes[0] != b'[' || bytes.len() > 20 {
            return false;
        }
        // States: `[` -> 0..12 uppercase ASCII -> `_` -> 0..5 ASCII digits
        let mut i = 1;
        let mut alpha = 0;
        while i < bytes.len() && bytes[i].is_ascii_uppercase() {
            alpha += 1;
            i += 1;
        }
        if alpha > 12 {
            return false;
        }
        if i == bytes.len() {
            return true;
        }
        if bytes[i] != b'_' || alpha < 2 {
            return false;
        }
        i += 1;
        let mut digits = 0;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            digits += 1;
            i += 1;
        }
        digits <= 5 && i == bytes.len()
    }

    /// Feed one SSE delta and return the portion safe to emit immediately.
    pub fn feed(&mut self, chunk: &str) -> String {
        if chunk.is_empty() {
            return String::new();
        }
        if self.token_to_value.is_empty() {
            return chunk.to_string();
        }

        let mut buf = String::with_capacity(self.pending.len() + chunk.len());
        buf.push_str(&self.pending);
        buf.push_str(chunk);
        self.pending.clear();

        let mut out = String::with_capacity(buf.len());
        let mut pos = 0;
        let bytes = buf.as_bytes();

        while pos < bytes.len() {
            if let Some(rel_open) = buf[pos..].find('[') {
                let open_idx = pos + rel_open;
                out.push_str(&buf[pos..open_idx]);

                let rest = &buf[open_idx..];
                if let Some(rel_close) = rest.find(']') {
                    let close_end = open_idx + rel_close + 1;
                    let candidate = &buf[open_idx..close_end];
                    if let Some(orig) = self.token_to_value.get(candidate) {
                        out.push_str(orig);
                        pos = close_end;
                    } else {
                        // Not a known token — advance by 1 byte ('[') so nested '[' inside rest are still scanned.
                        out.push('[');
                        pos = open_idx + 1;
                    }
                } else if Self::is_possible_token_prefix(rest) {
                    self.pending.push_str(rest);
                    break;
                } else {
                    out.push('[');
                    pos = open_idx + 1;
                }
            } else {
                out.push_str(&buf[pos..]);
                break;
            }
        }

        out
    }

    /// Flush any held trailing fragment at end-of-stream.
    pub fn flush(&mut self) -> String {
        if self.pending.is_empty() {
            return String::new();
        }
        let tail = std::mem::take(&mut self.pending);
        if let Some(orig) = self.token_to_value.get(&tail) {
            orig.clone()
        } else {
            tail
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_inn_checksum_distinguishes_real_inn_from_part_numbers() {
        assert!(is_valid_russian_inn("7707083893")); // Sberbank 10-digit
        assert!(is_valid_russian_inn("500100732259")); // Valid 12-digit
        assert!(!is_valid_russian_inn("1234567890")); // Random 10-digit drawing code
        assert!(!is_valid_russian_inn("0000000000"));
    }

    #[test]
    fn test_tokenize_and_stream_detokenize_byte_splits() {
        let mut vault = PiiTurnVaultCore::new(vec![(
            "CONTRACT".to_string(),
            "Договор №45-П/26".to_string(),
        )]);
        let src = "Поставщик ООО «ИНАТЕК-М» (ИНН 7707083893, р/с 40702810900000012345, info@inatek.ru, +7 (495) 123-45-67) по Договор №45-П/26; деталь 1234567890.";
        let masked = vault.tokenize(src);
        assert!(!masked.contains("ИНАТЕК-М"));
        assert!(!masked.contains("7707083893"));
        assert!(!masked.contains("40702810900000012345"));
        assert!(!masked.contains("info@inatek.ru"));
        assert!(!masked.contains("Договор №45-П/26"));
        // Random non-INN part number stays intact!
        assert!(masked.contains("1234567890"));

        // Stream-detokenize 2 Unicode chars at a time (worst-case split across [ORG_001]).
        let mut detok = vault.new_stream_detokenizer();
        let chars: Vec<char> = masked.chars().collect();
        let mut restored = String::new();
        for chunk in chars.chunks(2) {
            let s: String = chunk.iter().collect();
            restored.push_str(&detok.feed(&s));
        }
        restored.push_str(&detok.flush());
        assert_eq!(restored, src);
    }
}
