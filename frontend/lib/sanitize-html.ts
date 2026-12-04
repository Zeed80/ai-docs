const BLOCKED_HTML_TAGS = new Set([
  "script",
  "iframe",
  "object",
  "embed",
  "applet",
  "form",
  "meta",
  "base",
  "link",
  "style",
]);

const BLOCKED_SVG_TAGS = new Set([
  "script",
  "foreignobject",
  "iframe",
  "object",
  "embed",
  "applet",
  "form",
  "meta",
  "base",
  "link",
]);

const URL_ATTRS = new Set([
  "href",
  "src",
  "xlink:href",
  "action",
  "formaction",
]);

function normalizeForSchemeCheck(value: string): string {
  return value
    .replace(/[\u0000-\u0020\u007f]+/g, "")
    .toLowerCase();
}

function isDangerousUrl(value: string): boolean {
  const norm = normalizeForSchemeCheck(value);
  return (
    norm.startsWith("javascript:") ||
    norm.startsWith("vbscript:") ||
    norm.startsWith("data:text/html") ||
    norm.startsWith("data:image/svg+xml")
  );
}

function isSafeCssText(cssText: string): boolean {
  const norm = cssText
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/[\u0000-\u0020\u007f]+/g, "")
    .toLowerCase();
  return (
    !norm.includes("expression(") &&
    !norm.includes("javascript:") &&
    !norm.includes("vbscript:") &&
    !norm.includes("@import")
  );
}

function isExternalSvgUseTarget(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  return !trimmed.startsWith("#");
}

function sanitizeAttributes(
  el: Element,
  options: { allowSafeStyleAttr: boolean },
): void {
  for (const attr of Array.from(el.attributes)) {
    const name = attr.name.toLowerCase();
    if (name.startsWith("on") || name === "srcdoc") {
      el.removeAttribute(attr.name);
      continue;
    }
    if (URL_ATTRS.has(name) && isDangerousUrl(attr.value)) {
      el.removeAttribute(attr.name);
      continue;
    }
    if (name === "style") {
      if (!options.allowSafeStyleAttr || !isSafeCssText(attr.value)) {
        el.removeAttribute(attr.name);
      }
    }
  }
}

function stripWithRegexFallback(
  markup: string,
  blockedTags: Set<string>,
  options: { isSvg: boolean },
): string {
  let out = markup;
  if (options.isSvg) {
    out = out
      .replace(/<\?xml[^>]*\?>/gi, "")
      .replace(/<!DOCTYPE[^>]*>/gi, "");
  }
  for (const tag of blockedTags) {
    const paired = new RegExp(
      `<${tag}\\b[^>]*>[\\s\\S]*?<\\/${tag}>`,
      "gi",
    );
    const single = new RegExp(`<${tag}\\b[^>]*\\/?>`, "gi");
    out = out.replace(paired, "").replace(single, "");
  }
  if (options.isSvg) {
    // Drop <use> elements whose href/xlink:href does not point to a local #id.
    out = out.replace(
      /<use\b[^>]*\b(?:xlink:)?href\s*=\s*(?:"(?!#)[^"]*"|'(?!#)[^']*'|[^#\s>][^\s>]*)[^>]*?(?:\/>|>\s*<\/use>)/gi,
      "",
    );
    // Drop <style> blocks containing unsafe CSS constructs.
    out = out.replace(
      /<style\b[^>]*>([\s\S]*?)<\/style>/gi,
      (full, css: string) => (isSafeCssText(css) ? full : ""),
    );
  }
  // Remove inline event handlers (on*="...", on*='...', on*=...) and srcdoc.
  out = out.replace(
    /\s+(?:on[a-z0-9_-]+|srcdoc)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi,
    "",
  );
  // Remove dangerous URL attributes.
  out = out.replace(
    /\s+(href|src|xlink:href|action|formaction)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/gi,
    (full, _attr: string, dq?: string, sq?: string, bare?: string) => {
      const val = dq ?? sq ?? bare ?? "";
      return isDangerousUrl(val) ? "" : full;
    },
  );
  return out.trim();
}

export function sanitizeHtmlFragment(html: string): string {
  if (!html) return "";
  if (typeof window === "undefined" || typeof DOMParser === "undefined") {
    return stripWithRegexFallback(html, BLOCKED_HTML_TAGS, { isSvg: false });
  }

  const doc = new DOMParser().parseFromString(html, "text/html");
  for (const el of Array.from(doc.body.querySelectorAll("*"))) {
    const tag = el.tagName.toLowerCase();
    if (BLOCKED_HTML_TAGS.has(tag)) {
      el.remove();
      continue;
    }
    sanitizeAttributes(el, { allowSafeStyleAttr: true });
  }
  return doc.body.innerHTML;
}

export function sanitizeSvgFragment(svg: string): string {
  if (!svg) return "";
  const cleaned = svg
    .replace(/<\?xml[^>]*\?>/gi, "")
    .replace(/<!DOCTYPE[^>]*>/gi, "")
    .trim();
  if (!cleaned) return "";

  if (typeof window === "undefined" || typeof DOMParser === "undefined") {
    return stripWithRegexFallback(cleaned, BLOCKED_SVG_TAGS, { isSvg: true });
  }

  const doc = new DOMParser().parseFromString(cleaned, "image/svg+xml");
  const hasParserError = Boolean(doc.querySelector("parsererror"));
  const root = doc.documentElement;
  if (hasParserError || !root || root.tagName.toLowerCase() !== "svg") {
    return stripWithRegexFallback(cleaned, BLOCKED_SVG_TAGS, { isSvg: true });
  }

  const all = [root, ...Array.from(root.querySelectorAll("*"))];
  for (const el of all) {
    const tag = el.tagName.toLowerCase();
    if (BLOCKED_SVG_TAGS.has(tag)) {
      el.remove();
      continue;
    }
    if (tag === "style") {
      if (!isSafeCssText(el.textContent ?? "")) {
        el.remove();
      }
      continue;
    }
    if (tag === "use") {
      const href = el.getAttribute("href") ?? "";
      const xlinkHref = el.getAttribute("xlink:href") ?? "";
      if (isExternalSvgUseTarget(href) || isExternalSvgUseTarget(xlinkHref)) {
        el.remove();
        continue;
      }
    }
    sanitizeAttributes(el, { allowSafeStyleAttr: true });
  }

  if (typeof XMLSerializer !== "undefined") {
    return new XMLSerializer().serializeToString(root);
  }
  return root.outerHTML;
}
