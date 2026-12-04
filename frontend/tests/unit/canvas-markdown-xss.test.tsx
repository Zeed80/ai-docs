import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { CanvasMarkdown } from "@/components/canvas/canvas-markdown";
import { sanitizeHtmlFragment, sanitizeSvgFragment } from "@/lib/sanitize-html";

afterEach(cleanup);

describe("CanvasMarkdown XSS protection", () => {
  it("renders raw HTML tags and scripts as inert text without DOM injection", () => {
    const { container } = render(
      <CanvasMarkdown
        content={"<img src=x onerror=alert(1)>\n\n<script>evil()</script>"}
      />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(screen.getByText("<script>evil()</script>")).toBeInTheDocument();
  });

  it("blocks dangerous link schemes and renders label as plain text", () => {
    const { container } = render(
      <CanvasMarkdown
        content={
          "[Клик](javascript:alert(1)) и [Data](data:text/html,<script>1</script>)"
        }
      />,
    );

    expect(container.querySelectorAll("a")).toHaveLength(0);
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText(/Клик и Data/)).toBeInTheDocument();
  });

  it("renders valid inline and block markdown safely", () => {
    render(
      <CanvasMarkdown
        content={
          "# Заголовок\n\n**жирный** *курсив* `код` [Документ](/documents/1) [Сайт](https://ptsai.ru)"
        }
      />,
    );

    expect(screen.getByRole("heading", { name: "Заголовок" })).toBeInTheDocument();
    expect(screen.getByText("жирный").tagName).toBe("STRONG");
    expect(screen.getByText("курсив").tagName).toBe("EM");
    expect(screen.getByText("код").tagName).toBe("CODE");

    const docLink = screen.getByRole("link", { name: "Документ" });
    expect(docLink).toHaveAttribute("href", "/documents/1");
    expect(docLink).not.toHaveAttribute("target");

    const siteLink = screen.getByRole("link", { name: "Сайт" });
    expect(siteLink).toHaveAttribute("href", "https://ptsai.ru");
    expect(siteLink).toHaveAttribute("target", "_blank");
    expect(siteLink).toHaveAttribute("rel", "noopener noreferrer");
  });
});

describe("sanitizeHtmlFragment & sanitizeSvgFragment", () => {
  it("strips dangerous tags, event handlers, and javascript/data URLs from HTML", () => {
    const dirty =
      '<p onclick="alert(1)">Привет</p><script>evil()</script><iframe src="https://evil.example"></iframe><a href="javascript:alert(1)">bad</a><a href="https://ptsai.ru">ok</a>';
    const clean = sanitizeHtmlFragment(dirty);

    expect(clean).not.toContain("<script");
    expect(clean).not.toContain("<iframe");
    expect(clean).not.toContain("onclick");
    expect(clean).not.toContain("javascript:");
    expect(clean).toContain("<p>Привет</p>");
    expect(clean).toContain('href="https://ptsai.ru"');
  });

  it("keeps safe SVG styles while removing scripts, foreignObject, and external use refs", () => {
    const dirty =
      '<svg xmlns="http://www.w3.org/2000/svg"><style>.line{stroke:#000}</style><script>alert(1)</script><foreignObject><div>x</div></foreignObject><use href="https://evil.example/sprite.svg#x"/><use href="#local-symbol"/><rect onclick="alert(1)" width="10" height="10"/></svg>';
    const clean = sanitizeSvgFragment(dirty);

    expect(clean).not.toContain("<script");
    expect(clean).not.toContain("foreignObject");
    expect(clean).not.toContain("evil.example");
    expect(clean).not.toContain("onclick");
    expect(clean).toContain("<style>.line{stroke:#000}</style>");
    expect(clean).toContain("#local-symbol");
  });
});
