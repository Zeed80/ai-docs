"use client";

import React from "react";

interface CanvasMarkdownProps {
  content: string;
}

const INLINE_TOKEN_RE =
  /(`[^`]+`|\*\*.+?\*\*|\*[^*\n]+?\*|\[[^\]]+\]\((?:[^()]|\([^)]*\))+\))/g;

export function isSafeHref(rawUrl: string): boolean {
  const trimmed = rawUrl.trim();
  if (!trimmed || /[\u0000-\u001f\u007f]/.test(trimmed)) return false;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return true;

  const lower = trimmed.toLowerCase();
  if (lower.startsWith("https://") || lower.startsWith("http://")) {
    try {
      const parsed = new URL(trimmed);
      return parsed.protocol === "https:" || parsed.protocol === "http:";
    } catch {
      return false;
    }
  }
  if (lower.startsWith("mailto:")) {
    return trimmed.length > "mailto:".length;
  }
  return false;
}

function isExternalHref(rawUrl: string): boolean {
  const lower = rawUrl.trim().toLowerCase();
  return (
    lower.startsWith("https://") ||
    lower.startsWith("http://") ||
    lower.startsWith("mailto:")
  );
}

export function renderInlineNodes(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const tokenRe = new RegExp(INLINE_TOKEN_RE.source, "g");
  let lastIndex = 0;
  let keyIndex = 0;

  let match: RegExpExecArray | null;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }

    const token = match[0];
    const key = `inl-${keyIndex++}`;

    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={key}
          className="bg-slate-700 px-1 rounded text-sm font-mono"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={key}>{renderInlineNodes(token.slice(2, -2))}</strong>,
      );
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(<em key={key}>{renderInlineNodes(token.slice(1, -1))}</em>);
    } else if (token.startsWith("[")) {
      const linkMatch = /^\[([^\]]+)\]\(((?:[^()]|\([^)]*\))+)\)$/.exec(token);
      if (linkMatch) {
        const label = linkMatch[1];
        const rawUrl = linkMatch[2].trim();
        if (isSafeHref(rawUrl)) {
          const external = isExternalHref(rawUrl);
          nodes.push(
            <a
              key={key}
              href={rawUrl}
              className="text-blue-400 underline"
              {...(external
                ? { target: "_blank", rel: "noopener noreferrer" }
                : {})}
            >
              {label}
            </a>,
          );
        } else {
          nodes.push(label);
        }
      } else {
        nodes.push(token);
      }
    } else {
      nodes.push(token);
    }

    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }

  return nodes;
}

export function CanvasMarkdown({ content }: CanvasMarkdownProps) {
  const lines = content.split("\n");
  const elements: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Heading
    const h = line.match(/^(#{1,6})\s+(.+)/);
    if (h) {
      const level = h[1].length;
      const cls =
        level === 1
          ? "text-xl font-bold mt-4 mb-2"
          : level === 2
            ? "text-lg font-semibold mt-3 mb-1"
            : "text-base font-semibold mt-2 mb-1";
      const Tag = `h${level}` as "h1" | "h2" | "h3" | "h4" | "h5" | "h6";
      elements.push(
        <Tag key={i} className={cls}>
          {renderInlineNodes(h[2])}
        </Tag>,
      );
      i++;
      continue;
    }

    // HR
    if (/^---+$/.test(line.trim())) {
      elements.push(<hr key={i} className="border-slate-600 my-3" />);
      i++;
      continue;
    }

    // Unordered list
    if (/^[-*+]\s/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s/.test(lines[i])) {
        items.push(lines[i].replace(/^[-*+]\s/, ""));
        i++;
      }
      elements.push(
        <ul key={`ul-${i}`} className="list-disc list-inside space-y-0.5 my-1">
          {items.map((item, j) => (
            <li key={j}>{renderInlineNodes(item)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s/.test(lines[i])) {
        items.push(lines[i].replace(/^\d+\.\s/, ""));
        i++;
      }
      elements.push(
        <ol
          key={`ol-${i}`}
          className="list-decimal list-inside space-y-0.5 my-1"
        >
          {items.map((item, j) => (
            <li key={j}>{renderInlineNodes(item)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // Code block
    if (line.startsWith("```")) {
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      i++;
      elements.push(
        <pre
          key={`code-${i}`}
          className="bg-slate-900 border border-slate-700 rounded p-3 overflow-x-auto text-sm font-mono my-2"
        >
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    // Blank line
    if (line.trim() === "") {
      i++;
      continue;
    }

    // Paragraph
    elements.push(
      <p key={i} className="my-1 leading-relaxed">
        {renderInlineNodes(line)}
      </p>,
    );
    i++;
  }

  return (
    <div className="text-slate-200 text-sm leading-relaxed">{elements}</div>
  );
}
