//! Safe streaming XML parser for Russian FNS UPD / Invoice XML (Order 820 / 970).
//!
//! Handles both UTF-8 and Windows-1251 (standard 1C / Diadoc / SBIS encoding),
//! blocks XXE/DTD entity expansion, enforces strict depth and size limits, and
//! produces both structured JSON and a clean Russian summary for LLM ingestion.

use quick_xml::events::Event;
use quick_xml::Reader;
use serde::Serialize;

const MAX_XML_BYTES: usize = 32 * 1024 * 1024;
const MAX_XML_DEPTH: usize = 64;

#[derive(Debug, Default, Serialize)]
struct PartyInfo {
    name: String,
    inn: String,
    kpp: String,
}

#[derive(Debug, Default, Serialize)]
struct UpdLineItem {
    line_no: String,
    name: String,
    sku: String,
    unit_code: String,
    quantity: String,
    unit_price: String,
    amount_without_vat: String,
    vat_rate: String,
    amount_with_vat: String,
}

#[derive(Debug, Default, Serialize)]
struct UpdTotals {
    amount_without_vat: String,
    vat_amount: String,
    amount_with_vat: String,
}

#[derive(Debug, Default, Serialize)]
struct ParsedUpd {
    doc_type: String,
    knd: String,
    function: String,
    number: String,
    date: String,
    currency_code: String,
    seller: PartyInfo,
    buyer: PartyInfo,
    items: Vec<UpdLineItem>,
    totals: UpdTotals,
    formatted_text: String,
}

fn decode_xml_bytes(data: &[u8]) -> String {
    let raw = data.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(data);
    let head_len = raw.len().min(512);
    let head_ascii = String::from_utf8_lossy(&raw[..head_len]).to_ascii_lowercase();
    if head_ascii.contains("windows-1251") || head_ascii.contains("cp1251") {
        let (decoded, _, _) = encoding_rs::WINDOWS_1251.decode(raw);
        return decoded.into_owned();
    }
    if let Ok(s) = std::str::from_utf8(raw) {
        return s.to_string();
    }
    let (decoded, _, _) = encoding_rs::WINDOWS_1251.decode(raw);
    decoded.into_owned()
}

fn contains_dtd_entity(xml: &str) -> bool {
    let upper = xml.to_ascii_uppercase();
    upper.contains("<!ENTITY") || upper.contains("<!DOCTYPE")
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PartyContext {
    None,
    Seller,
    Buyer,
}

/// Parse Russian FNS UPD / electronic invoice XML.
/// Returns `Ok(None)` for valid non-FNS XML documents, or `Ok(Some(json_string))` for UPD/SF.
pub fn parse_fns_upd_xml(data: &[u8]) -> Result<Option<String>, String> {
    if data.is_empty() {
        return Ok(None);
    }
    if data.len() > MAX_XML_BYTES {
        return Err("xml_too_large".to_string());
    }

    let xml = decode_xml_bytes(data);
    if contains_dtd_entity(&xml) {
        return Err("xml_dtd_entity_forbidden".to_string());
    }

    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(true);

    let mut parsed = ParsedUpd::default();
    let mut is_fns_invoice = false;
    let mut depth: usize = 0;
    let mut party_ctx = PartyContext::None;
    let mut in_totals = false;
    let mut in_total_vat = false;
    let mut current_item: Option<UpdLineItem> = None;

    let mut buf = Vec::new();
    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(true);

    loop {
        let ev = reader
            .read_event_into(&mut buf)
            .map_err(|e| format!("xml parse error: {e}"))?;
        match ev {
            Event::Eof => break,
            Event::Decl(_) | Event::Comment(_) | Event::PI(_) | Event::CData(_) => {}
            Event::DocType(_) => return Err("xml_dtd_entity_forbidden".to_string()),
            Event::Start(e) => {
                depth += 1;
                if depth > MAX_XML_DEPTH {
                    return Err("xml_max_depth_exceeded".to_string());
                }
                let tag = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                handle_open_tag(
                    &tag,
                    &e,
                    &mut parsed,
                    &mut is_fns_invoice,
                    &mut party_ctx,
                    &mut in_totals,
                    &mut in_total_vat,
                    &mut current_item,
                    false,
                )?;
            }
            Event::Empty(e) => {
                let tag = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                handle_open_tag(
                    &tag,
                    &e,
                    &mut parsed,
                    &mut is_fns_invoice,
                    &mut party_ctx,
                    &mut in_totals,
                    &mut in_total_vat,
                    &mut current_item,
                    true,
                )?;
            }
            Event::Text(e) => {
                if in_totals && in_total_vat {
                    let txt = e
                        .unescape()
                        .map_err(|err| format!("xml unescape: {err}"))?
                        .trim()
                        .to_string();
                    if !txt.is_empty() && parsed.totals.vat_amount.is_empty() {
                        parsed.totals.vat_amount = txt;
                    }
                }
            }
            Event::End(e) => {
                depth = depth.saturating_sub(1);
                let tag = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                match tag.as_str() {
                    "СвПрод" | "СвПокуп" => party_ctx = PartyContext::None,
                    "ВсегоОпл" => {
                        in_totals = false;
                        in_total_vat = false;
                    }
                    "СумНал" | "СумНалВсего" => in_total_vat = false,
                    "СведТов" => {
                        if let Some(item) = current_item.take() {
                            parsed.items.push(item);
                        }
                    }
                    _ => {}
                }
            }
        }
        buf.clear();
    }

    if !is_fns_invoice {
        return Ok(None);
    }

    if parsed.doc_type.is_empty() {
        parsed.doc_type = match parsed.function.as_str() {
            "СЧФ" => "Счёт-фактура (XML ФНС)".to_string(),
            "ДОП" => "Первичный документ / Накладная (XML ФНС)".to_string(),
            _ => "УПД (XML ФНС)".to_string(),
        };
    }

    parsed.formatted_text = format_upd_summary(&parsed);
    let json = serde_json::to_string(&parsed).map_err(|e| format!("json serialize: {e}"))?;
    Ok(Some(json))
}

#[allow(clippy::too_many_arguments)]
fn handle_open_tag(
    tag: &str,
    e: &quick_xml::events::BytesStart<'_>,
    parsed: &mut ParsedUpd,
    is_fns_invoice: &mut bool,
    party_ctx: &mut PartyContext,
    in_totals: &mut bool,
    in_total_vat: &mut bool,
    current_item: &mut Option<UpdLineItem>,
    is_self_closing: bool,
) -> Result<(), String> {
    let mut attrs: Vec<(String, String)> = Vec::new();
    for attr_res in e.attributes() {
        let attr = attr_res.map_err(|err| format!("xml attr: {err}"))?;
        let key = String::from_utf8_lossy(attr.key.local_name().as_ref()).into_owned();
        let val = attr
            .unescape_value()
            .map_err(|err| format!("xml attr unescape: {err}"))?
            .into_owned();
        attrs.push((key, val));
    }
    let get = |name: &str| -> String {
        attrs
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.clone())
            .unwrap_or_default()
    };

    match tag {
        "Документ" => {
            let knd = get("КНД");
            let func = get("Функция");
            if matches!(knd.as_str(), "1115131" | "1115125" | "1115132" | "1175010")
                || !func.is_empty()
            {
                *is_fns_invoice = true;
            }
            if !knd.is_empty() {
                parsed.knd = knd;
            }
            if !func.is_empty() {
                parsed.function = func;
            }
        }
        "СвСчФакт" => {
            *is_fns_invoice = true;
            let num = get("НомерСчФ");
            parsed.number = if !num.is_empty() { num } else { get("НомерДок") };
            let dt = get("ДатаСчФ");
            parsed.date = if !dt.is_empty() { dt } else { get("ДатаДок") };
            parsed.currency_code = get("КодОКВ");
        }
        "СвПрод" => {
            if !is_self_closing {
                *party_ctx = PartyContext::Seller;
            }
        }
        "СвПокуп" => {
            if !is_self_closing {
                *party_ctx = PartyContext::Buyer;
            }
        }
        "СвЮЛУч" | "СвИП" => {
            let target = match *party_ctx {
                PartyContext::Seller => Some(&mut parsed.seller),
                PartyContext::Buyer => Some(&mut parsed.buyer),
                PartyContext::None => None,
            };
            if let Some(p) = target {
                let name = get("НаимОрг");
                if !name.is_empty() {
                    p.name = name;
                }
                let inn = {
                    let ul = get("ИННЮЛ");
                    if !ul.is_empty() {
                        ul
                    } else {
                        get("ИННФЛ")
                    }
                };
                if !inn.is_empty() {
                    p.inn = inn;
                }
                let kpp = get("КПП");
                if !kpp.is_empty() {
                    p.kpp = kpp;
                }
            }
        }
        "ФИО" => {
            let target = match *party_ctx {
                PartyContext::Seller => Some(&mut parsed.seller),
                PartyContext::Buyer => Some(&mut parsed.buyer),
                PartyContext::None => None,
            };
            if let Some(p) = target {
                if p.name.is_empty() {
                    let full = [get("Фамилия"), get("Имя"), get("Отчество")]
                        .into_iter()
                        .filter(|s| !s.is_empty())
                        .collect::<Vec<_>>()
                        .join(" ");
                    if !full.is_empty() {
                        p.name = format!("ИП {full}");
                    }
                }
            }
        }
        "СведТов" => {
            let item = UpdLineItem {
                line_no: get("НомСтр"),
                name: get("НаимТов"),
                sku: get("КодТов"),
                unit_code: get("ОКЕИ_Тов"),
                quantity: get("КолТов"),
                unit_price: get("ЦенаТов"),
                amount_without_vat: get("СтТовБезНДС"),
                vat_rate: get("НалСт"),
                amount_with_vat: get("СтТовУчНал"),
            };
            if is_self_closing {
                parsed.items.push(item);
            } else {
                *current_item = Some(item);
            }
        }
        "ДопСведТов" => {
            if let Some(item) = current_item.as_mut() {
                let sku = get("КодТов");
                if item.sku.is_empty() && !sku.is_empty() {
                    item.sku = sku;
                }
            }
        }
        "ВсегоОпл" => {
            let no_vat = get("СтТовБезНДСВсего");
            let with_vat = get("СтТовУчНалВсего");
            if !no_vat.is_empty() {
                parsed.totals.amount_without_vat = no_vat;
            }
            if !with_vat.is_empty() {
                parsed.totals.amount_with_vat = with_vat;
            }
            if !is_self_closing {
                *in_totals = true;
            }
        }
        "СумНал" | "СумНалВсего" => {
            if *in_totals && !is_self_closing {
                *in_total_vat = true;
            }
        }
        _ => {}
    }

    Ok(())
}

fn format_upd_summary(u: &ParsedUpd) -> String {
    let mut lines = Vec::new();
    lines.push(format!(
        "{} №{} от {} (функция: {}, КНД: {}, валюта: {})",
        u.doc_type,
        if u.number.is_empty() { "б/н" } else { &u.number },
        if u.date.is_empty() { "—" } else { &u.date },
        if u.function.is_empty() { "—" } else { &u.function },
        if u.knd.is_empty() { "—" } else { &u.knd },
        if u.currency_code.is_empty() {
            "643"
        } else {
            &u.currency_code
        },
    ));
    if !u.seller.name.is_empty() || !u.seller.inn.is_empty() {
        lines.push(format!(
            "Продавец: {} (ИНН {}, КПП {})",
            u.seller.name,
            u.seller.inn,
            if u.seller.kpp.is_empty() {
                "—"
            } else {
                &u.seller.kpp
            }
        ));
    }
    if !u.buyer.name.is_empty() || !u.buyer.inn.is_empty() {
        lines.push(format!(
            "Покупатель: {} (ИНН {}, КПП {})",
            u.buyer.name,
            u.buyer.inn,
            if u.buyer.kpp.is_empty() {
                "—"
            } else {
                &u.buyer.kpp
            }
        ));
    }
    if !u.items.is_empty() {
        lines.push(format!("\nПозиции ({}):", u.items.len()));
        for it in &u.items {
            let sku_part = if it.sku.is_empty() {
                String::new()
            } else {
                format!(" [{}]", it.sku)
            };
            lines.push(format!(
                "{}. {}{} | кол-во: {} | цена: {} | без НДС: {} | НДС: {} | с НДС: {}",
                it.line_no,
                it.name,
                sku_part,
                it.quantity,
                it.unit_price,
                it.amount_without_vat,
                it.vat_rate,
                it.amount_with_vat
            ));
        }
    }
    if !u.totals.amount_with_vat.is_empty() || !u.totals.amount_without_vat.is_empty() {
        lines.push(format!(
            "\nИтого без НДС: {} | НДС: {} | Всего к оплате с НДС: {}",
            u.totals.amount_without_vat, u.totals.vat_amount, u.totals.amount_with_vat
        ));
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_UPD: &str = r#"<?xml version="1.0" encoding="windows-1251"?>
<Файл ИдФайл="ON_NSCHFDOPPR_2BM" ВерсФорм="5.01">
  <Документ КНД="1115131" Функция="СЧФДОП">
    <СвСчФакт НомерСчФ="УПД-42" ДатаСчФ="08.12.2026" КодОКВ="643">
      <СвПрод>
        <ИдСв><СвЮЛУч НаимОрг="ООО «ИНСТРУМЕНТ-ПРО»" ИННЮЛ="7707083893" КПП="770701001"/></ИдСв>
      </СвПрод>
      <СвПокуп>
        <ИдСв><СвЮЛУч НаимОрг="АО «ЗАВОД»" ИННЮЛ="5024123456" КПП="502401001"/></ИдСв>
      </СвПокуп>
    </СвСчФакт>
    <ТаблСчФакт>
      <СведТов НомСтр="1" НаимТов="Фреза концевая Ø12" ОКЕИ_Тов="796" КолТов="5" ЦенаТов="1200.00" СтТовБезНДС="6000.00" НалСт="20%" СтТовУчНал="7200.00">
        <ДопСведТов КодТов="FR-12-4F"/>
      </СведТов>
      <ВсегоОпл СтТовБезНДСВсего="6000.00" СтТовУчНалВсего="7200.00">
        <СумНалВсего><СумНал>1200.00</СумНал></СумНалВсего>
      </ВсегоОпл>
    </ТаблСчФакт>
  </Документ>
</Файл>"#;

    #[test]
    fn test_parse_upd_windows1251() {
        let (encoded, _, _) = encoding_rs::WINDOWS_1251.encode(SAMPLE_UPD);
        let res = parse_fns_upd_xml(&encoded).expect("parse ok").expect("is upd");
        let v: serde_json::Value = serde_json::from_str(&res).unwrap();
        assert_eq!(v["number"], "УПД-42");
        assert_eq!(v["seller"]["inn"], "7707083893");
        assert_eq!(v["items"][0]["sku"], "FR-12-4F");
        assert_eq!(v["totals"]["vat_amount"], "1200.00");
        assert_eq!(v["totals"]["amount_with_vat"], "7200.00");
    }

    #[test]
    fn test_blocks_xxe_entity() {
        let evil = b"<?xml version=\"1.0\"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM \"file:///etc/passwd\">]><foo>&xxe;</foo>";
        assert!(parse_fns_upd_xml(evil).is_err());
    }

    #[test]
    fn test_non_upd_xml_returns_none() {
        let generic = b"<?xml version=\"1.0\"?><catalog><item id=\"1\"/></catalog>";
        assert!(parse_fns_upd_xml(generic).unwrap().is_none());
    }
}
