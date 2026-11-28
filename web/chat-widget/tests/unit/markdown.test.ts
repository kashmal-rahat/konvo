import { render } from "lit";
import { describe, expect, it } from "vitest";
import { renderSafeMarkdown } from "../../src/markdown.js";

function renderToContainer(markdown: string): HTMLDivElement {
  const container = document.createElement("div");
  render(renderSafeMarkdown(markdown), container);
  return container;
}

describe("renderSafeMarkdown", () => {
  it("renders paragraphs, single line breaks, bold, inline code, bullet lists, and numbered lists", () => {
    const md = [
      "I found your appointment:",
      "",
      "- **Type:** Follow-up Visit",
      "- **Code:** `P5BZN0H5`",
      "* **Location:** Suite 210",
      "",
      "Next steps:",
      "1. Review the time",
      "2. Click **Confirm**",
      "",
      "First line",
      "Second line",
    ].join("\n");

    const root = renderToContainer(md);

    const paragraphs = root.querySelectorAll("p");
    expect(paragraphs.length).toBe(3);
    expect(paragraphs[0]?.textContent).toBe("I found your appointment:");
    expect(paragraphs[1]?.textContent).toBe("Next steps:");
    expect(paragraphs[2]?.querySelectorAll("br").length).toBe(1);
    expect(paragraphs[2]?.textContent).toBe("First lineSecond line");

    const ulItems = root.querySelectorAll("ul > li");
    expect(ulItems.length).toBe(3);
    expect(ulItems[0]?.querySelector("strong")?.textContent).toBe("Type:");
    expect(ulItems[1]?.querySelector("code")?.textContent).toBe("P5BZN0H5");
    expect(ulItems[2]?.querySelector("strong")?.textContent).toBe("Location:");

    const olItems = root.querySelectorAll("ol > li");
    expect(olItems.length).toBe(2);
    expect(olItems[0]?.textContent).toBe("Review the time");
    expect(olItems[1]?.querySelector("strong")?.textContent).toBe("Confirm");

    // Raw Markdown syntax characters must not leak into rendered text
    expect(root.textContent).not.toContain("**");
    expect(root.textContent).not.toContain("`");
  });

  it("renders unsupported syntax (italics, headings, links, images, tables) as literal text", () => {
    const md = [
      "# Heading One",
      "",
      "This is *not italic* and _also literal_.",
      "Visit [Riverbend](https://riverbend.example) or ![logo](https://riverbend.example/a.png).",
      "| Col A | Col B |",
      "| --- | --- |",
    ].join("\n");

    const root = renderToContainer(md);

    expect(root.querySelector("h1, h2, h3, em, i, a, img, table")).toBeNull();
    expect(root.textContent).toContain("# Heading One");
    expect(root.textContent).toContain("*not italic*");
    expect(root.textContent).toContain("[Riverbend](https://riverbend.example)");
    expect(root.textContent).toContain("![logo](https://riverbend.example/a.png)");
    expect(root.textContent).toContain("| Col A | Col B |");
  });

  it("renders XSS-style HTML inputs strictly as escaped literal text", () => {
    const md = [
      '<img src="x" onerror="alert(1)">',
      "",
      "**<script>alert(1)</script>**",
      "",
      "- `<svg onload=alert(1)>`",
    ].join("\n");

    const root = renderToContainer(md);

    expect(root.querySelector("img, script, svg")).toBeNull();
    expect(root.textContent).toContain('<img src="x" onerror="alert(1)">');
    expect(root.querySelector("strong")?.textContent).toBe("<script>alert(1)</script>");
    expect(root.querySelector("code")?.textContent).toBe("<svg onload=alert(1)>");
  });

  it("keeps bold markers inside inline code literal", () => {
    const root = renderToContainer("Use `**literal**` and **bold `code` inside**.");
    const codes = root.querySelectorAll("code");
    expect(codes.length).toBe(2);
    expect(codes[0]?.textContent).toBe("**literal**");
    expect(codes[1]?.textContent).toBe("code");
    expect(root.querySelector("strong")?.textContent).toBe("bold code inside");
  });

  it("tolerates partial streaming input with unclosed markers without throwing", () => {
    const container = document.createElement("div");
    const steps = [
      "Your **",
      "Your **full",
      "Your **full name",
      "Your **full name**",
      "Your **full name** and `",
      "Your **full name** and `P5BZ",
      "Your **full name** and `P5BZN0H5`",
    ];

    for (const partial of steps) {
      expect(() => {
        render(renderSafeMarkdown(partial), container);
      }).not.toThrow();
    }

    // Re-check intermediate unclosed state renders markers literally
    render(renderSafeMarkdown("Your **full name and `P5BZ"), container);
    expect(container.querySelector("strong")).toBeNull();
    expect(container.querySelector("code")).toBeNull();
    expect(container.textContent).toBe("Your **full name and `P5BZ");

    // Final closed state renders elements cleanly
    render(renderSafeMarkdown("Your **full name** and `P5BZN0H5`"), container);
    expect(container.querySelector("strong")?.textContent).toBe("full name");
    expect(container.querySelector("code")?.textContent).toBe("P5BZN0H5");
  });
});
