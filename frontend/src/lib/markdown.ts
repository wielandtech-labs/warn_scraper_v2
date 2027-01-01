// The blocks of the small Markdown subset that our reports and answers use.

export type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "para"; text: string; meta: boolean }
  | { kind: "table"; header: string[]; align: ("left" | "right")[]; rows: string[][] }
  | { kind: "list"; items: string[] }
  | { kind: "quote"; text: string }
  | { kind: "hr" };

/** Split a table row on unescaped pipes; `\|` inside a cell is a literal pipe. */
function splitRow(line: string): string[] {
  const cells: string[] = [];
  let cur = "";
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "\\" && line[i + 1] === "|") {
      cur += "|";
      i++;
    } else if (ch === "|") {
      cells.push(cur);
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur);
  // The generator writes leading/trailing pipes, which split into empty
  // edge cells — drop those.
  if (cells.length && cells[0].trim() === "") cells.shift();
  if (cells.length && cells[cells.length - 1].trim() === "") cells.pop();
  return cells.map((c) => c.trim());
}

function parseTable(lines: string[]): Block {
  const rows = lines.map(splitRow);
  const isAlignRow = rows.length >= 2 && rows[1].every((c) => /^:?-{3,}:?$/.test(c));
  const header = rows[0];
  const align = isAlignRow
    ? rows[1].map((c): "left" | "right" => (c.endsWith(":") ? "right" : "left"))
    : header.map((): "left" => "left");
  return { kind: "table", header, align, rows: rows.slice(isAlignRow ? 2 : 1) };
}

export function parseBlocks(md: string): Block[] {
  const lines = md.split(/\r?\n/);
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) {
      blocks.push({ kind: "heading", level: h[1].length, text: h[2] });
      i++;
      continue;
    }
    if (/^-{3,}\s*$/.test(line)) {
      blocks.push({ kind: "hr" });
      i++;
      continue;
    }
    if (line.trimStart().startsWith("|")) {
      const tbl: string[] = [];
      while (i < lines.length && lines[i].trimStart().startsWith("|")) {
        tbl.push(lines[i].trim());
        i++;
      }
      blocks.push(parseTable(tbl));
      continue;
    }
    if (/^[-*]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^[-*]\s+/, ""));
        i++;
      }
      blocks.push({ kind: "list", items });
      continue;
    }
    // Blockquote — the industry scorecards' coverage caveat.
    if (line.trimStart().startsWith(">")) {
      const quote: string[] = [];
      while (i < lines.length && lines[i].trimStart().startsWith(">")) {
        quote.push(lines[i].trimStart().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ kind: "quote", text: quote.join(" ").trim() });
      continue;
    }
    // Paragraph: join consecutive non-blank lines that aren't another block.
    const para: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trimStart().startsWith("|") &&
      !lines[i].trimStart().startsWith(">") &&
      !/^#{1,6}\s/.test(lines[i]) &&
      !/^-{3,}\s*$/.test(lines[i]) &&
      !/^[-*]\s+/.test(lines[i])
    ) {
      para.push(lines[i].trim());
      i++;
    }
    const text = para.join(" ").trim();
    // Whole-paragraph _italics_ are the report's meta/footnote lines.
    const meta = text.length > 2 && text.startsWith("_") && text.endsWith("_");
    blocks.push({ kind: "para", text: meta ? text.slice(1, -1) : text, meta });
  }
  return blocks;
}
