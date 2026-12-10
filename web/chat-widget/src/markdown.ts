import { html, nothing, type TemplateResult } from "lit";

type InlineNode = string | TemplateResult;

type BlockNode =
  | { kind: "paragraph"; lines: string[] }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; items: string[] };

const BULLET_ITEM_RE = /^[ \t]*[-*][ \t]+(.+)$/;
const ORDERED_ITEM_RE = /^[ \t]*\d+\.[ \t]+(.+)$/;

/**
 * Parse inline code spans only (used inside `**bold**` so code works inside bold
 * without supporting nested bold or italics).
 */
function renderInlineCodeOnly(text: string): InlineNode[] {
  const nodes: InlineNode[] = [];
  let i = 0;
  let plainStart = 0;

  while (i < text.length) {
    if (text[i] === "`") {
      const close = text.indexOf("`", i + 1);
      if (close > i + 1) {
        if (i > plainStart) {
          nodes.push(text.slice(plainStart, i));
        }
        const codeContent = text.slice(i + 1, close);
        nodes.push(html`<code>${codeContent}</code>`);
        i = close + 1;
        plainStart = i;
        continue;
      }
    }
    i += 1;
  }

  if (plainStart < text.length) {
    nodes.push(text.slice(plainStart));
  }
  return nodes;
}

/**
 * Parse supported inline Markdown (`**bold**` and `` `inline code` ``) into safe Lit nodes.
 * Unclosed markers, single-asterisk italics, links, images, and raw HTML render as literal text.
 */
function renderInline(text: string): InlineNode[] {
  const nodes: InlineNode[] = [];
  let i = 0;
  let plainStart = 0;

  while (i < text.length) {
    const ch = text[i];

    if (ch === "`") {
      const close = text.indexOf("`", i + 1);
      if (close > i + 1) {
        if (i > plainStart) {
          nodes.push(text.slice(plainStart, i));
        }
        const codeContent = text.slice(i + 1, close);
        nodes.push(html`<code>${codeContent}</code>`);
        i = close + 1;
        plainStart = i;
        continue;
      }
      i += 1;
      continue;
    }

    if (ch === "*" && text[i + 1] === "*") {
      const close = text.indexOf("**", i + 2);
      if (close > i + 2) {
        if (i > plainStart) {
          nodes.push(text.slice(plainStart, i));
        }
        const boldContent = text.slice(i + 2, close);
        nodes.push(html`<strong>${renderInlineCodeOnly(boldContent)}</strong>`);
        i = close + 2;
        plainStart = i;
        continue;
      }
      // Unclosed `**` (e.g., mid-stream): emit literally and advance past both asterisks
      i += 2;
      continue;
    }

    i += 1;
  }

  if (plainStart < text.length) {
    nodes.push(text.slice(plainStart));
  }
  return nodes;
}

function parseBlocks(raw: string): BlockNode[] { // eslint-disable-line complexity
  const normalized = raw.replace(/\r\n?/g, "\n");
  const lines = normalized.split("\n");
  const blocks: BlockNode[] = [];

  for (const line of lines) {
    if (line.trim() === "") {
      // Blank line seals any active list or paragraph by pushing an empty paragraph sentinel
      blocks.push({ kind: "paragraph", lines: [] });
      continue;
    }

    const bulletMatch = BULLET_ITEM_RE.exec(line);
    if (bulletMatch?.[1] !== undefined) {
      const prev = blocks[blocks.length - 1];
      if (prev?.kind === "ul") {
        prev.items.push(bulletMatch[1]);
      } else {
        blocks.push({ kind: "ul", items: [bulletMatch[1]] });
      }
      continue;
    }

    const orderedMatch = ORDERED_ITEM_RE.exec(line);
    if (orderedMatch?.[1] !== undefined) {
      const prev = blocks[blocks.length - 1];
      if (prev?.kind === "ol") {
        prev.items.push(orderedMatch[1]);
      } else {
        blocks.push({ kind: "ol", items: [orderedMatch[1]] });
      }
      continue;
    }

    const prev = blocks[blocks.length - 1];
    if (prev?.kind === "paragraph") {
      prev.lines.push(line);
    } else {
      blocks.push({ kind: "paragraph", lines: [line] });
    }
  }

  return blocks.filter((b) => (b.kind === "paragraph" ? b.lines.length > 0 : b.items.length > 0));
}

function renderParagraphLines(lines: string[]): TemplateResult {
  return html`<p>${lines.map((line, idx) =>
    idx === 0 ? renderInline(line) : html`<br />${renderInline(line)}`
  )}</p>`;
}

/**
 * Render a strictly safe subset of Markdown into Lit TemplateResults (zero raw HTML).
 *
 * Supported: paragraphs (blank lines), single line breaks, `**bold**`, `` `inline code` ``,
 * `- ` / `* ` bullet lists, and `1. ` numbered lists. Everything else renders literally.
 */
export function renderSafeMarkdown(text: string): TemplateResult {
  const blocks = parseBlocks(text);
  if (blocks.length === 0) {
    return html`${nothing}`;
  }

  return html`${blocks.map((block) => {
    switch (block.kind) {
      case "paragraph":
        return renderParagraphLines(block.lines);
      case "ul":
        return html`<ul>${block.items.map((item) => html`<li>${renderInline(item)}</li>`)}</ul>`;
      case "ol":
        return html`<ol>${block.items.map((item) => html`<li>${renderInline(item)}</li>`)}</ol>`;
    }
  })}`;
}
