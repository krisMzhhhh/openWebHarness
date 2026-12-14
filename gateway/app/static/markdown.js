// Pure-DOM Markdown renderer and SKILL.md YAML frontmatter inspector.
// Never constructs HTML strings: every element uses el() and textContent.
import { el } from "./shared.js";

const DSH_SKILL_NAME_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const LEGACY_SKILL_SWITCHES = {
  disableModelInvocation: "disable-model-invocation",
  modelInvocable: "disable-model-invocation",
  userInvocable: "user-invocable",
};
const SKILL_SWITCHES = ["disable-model-invocation", "user-invocable"];

function isBooleanLike(value) {
  return /^(?:true|false|1|0|yes|no|on|off)$/i.test(String(value).trim());
}

function unquoteScalar(value) {
  const trimmed = value.trim();
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith("'") && trimmed.endsWith("'")))
  ) {
    return trimmed.slice(1, -1);
  }
  return trimmed;
}

export function parseSkillFrontmatter(raw) {
  const normalized = String(raw || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const lines = normalized.split("\n");
  if (lines[0] !== "---") {
    return {
      frontmatter: null,
      body: normalized,
      warning: "缺少单独占一行的 YAML 文件头分隔线 ---：DSH 会忽略整份技能（PIT-036）。",
    };
  }
  const endIdx = lines.slice(1).findIndex((line) => line === "---");
  if (endIdx < 0) {
    return {
      frontmatter: null,
      body: normalized,
      warning: "YAML 文件头缺少单独占一行的结束分隔线 ---（PIT-036）。",
    };
  }
  const headerLines = lines.slice(1, endIdx + 1);
  const entries = [];
  const lookup = Object.create(null);
  for (const line of headerLines) {
    if (!line.trim() || line.trim().startsWith("#")) continue;
    const colon = line.indexOf(":");
    if (colon <= 0) continue;
    const key = line.slice(0, colon).trim();
    const val = unquoteScalar(line.slice(colon + 1));
    entries.push([key, val]);
    lookup[key] = val;
  }
  let warning = null;
  const legacyKey = Object.keys(LEGACY_SKILL_SWITCHES).find((key) => key in lookup);
  const badSwitch = SKILL_SWITCHES.find((key) => key in lookup && !isBooleanLike(lookup[key]));
  if (!lookup.name) {
    warning = "YAML 文件头缺少 name 字段（PIT-036）。";
  } else if (!DSH_SKILL_NAME_RE.test(lookup.name)) {
    warning = "YAML 文件头的 name 只能包含小写字母、数字和单个连字符，否则 DSH 会忽略（PIT-036）。";
  } else if (!lookup.description) {
    warning = "YAML 文件头缺少 description 字段（PIT-036）。";
  } else if (legacyKey) {
    warning = `YAML 文件头使用了已废弃开关 ${legacyKey}，请改用 ${LEGACY_SKILL_SWITCHES[legacyKey]}（PIT-036）。`;
  } else if (badSwitch) {
    warning = `YAML 文件头开关 ${badSwitch} 必须为布尔值（true/false）（PIT-036）。`;
  }
  return {
    frontmatter: entries,
    body: lines.slice(endIdx + 2).join("\n"),
    warning,
  };
}

function isSafeHref(href) {
  const trimmed = href.trim();
  if (/^\/[/\\]/.test(trimmed)) return { safe: false, href: trimmed };
  if (/^https?:\/\//i.test(trimmed)) return { safe: true, href: trimmed };
  if (/^(?:\/|\.\.?\/)/.test(trimmed)) return { safe: true, href: trimmed };
  return { safe: false, href: trimmed };
}

function renderInline(text) {
  const nodes = [];
  const pattern = /(`[^`\n]+`)|(\*\*[^*\n]+?\*\*)|(\*[^*\n]+?\*)|(~~[^~\n]+?~~)|(\[[^\]\n]+\]\([^)\s]+\))/g;
  let lastIndex = 0;
  let match;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(document.createTextNode(text.slice(lastIndex, match.index)));
    }
    const token = match[0];
    if (match[1]) {
      nodes.push(el("code", { text: token.slice(1, -1) }));
    } else if (match[2]) {
      nodes.push(el("strong", null, ...renderInline(token.slice(2, -2))));
    } else if (match[3]) {
      nodes.push(el("em", null, ...renderInline(token.slice(1, -1))));
    } else if (match[4]) {
      nodes.push(el("del", null, ...renderInline(token.slice(2, -2))));
    } else if (match[5]) {
      const split = token.indexOf("](");
      const label = token.slice(1, split);
      const rawHref = token.slice(split + 2, -1);
      const checked = isSafeHref(rawHref);
      if (checked.safe) {
        nodes.push(
          el(
            "a",
            {
              href: checked.href,
              target: "_blank",
              rel: "noopener noreferrer",
            },
            ...renderInline(label)
          )
        );
      } else {
        nodes.push(document.createTextNode(token));
      }
    }
    lastIndex = pattern.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(document.createTextNode(text.slice(lastIndex)));
  }
  return nodes;
}

function splitTableRow(line) {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("|") && !trimmed.includes("-")) return false;
  const cells = splitTableRow(trimmed);
  return cells.length > 0 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function isBlockStarter(lines, idx) {
  const line = lines[idx];
  const trimmed = line.trim();
  if (!trimmed) return true;
  if (/^```/.test(trimmed)) return true;
  if (/^#{1,6}\s+/.test(trimmed)) return true;
  if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) return true;
  if (/^>\s?/.test(trimmed)) return true;
  if (/^\s*[-*+]\s+/.test(line) || /^\s*\d+\.\s+/.test(line)) return true;
  if (idx + 1 < lines.length && line.includes("|") && isTableSeparator(lines[idx + 1])) return true;
  return false;
}

export function renderMarkdown(markdownText) {
  const frag = document.createDocumentFragment();
  const lines = String(markdownText || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx];
    const trimmed = line.trim();
    if (!trimmed) {
      idx += 1;
      continue;
    }

    const fence = trimmed.match(/^```(\S*)/);
    if (fence) {
      const lang = fence[1] || "";
      const codeLines = [];
      idx += 1;
      while (idx < lines.length && !lines[idx].trim().startsWith("```")) {
        codeLines.push(lines[idx]);
        idx += 1;
      }
      if (idx < lines.length) idx += 1;
      frag.append(
        el(
          "pre",
          { class: "md-pre" },
          el("code", { "data-lang": lang || null, text: codeLines.join("\n") })
        )
      );
      continue;
    }

    const heading = trimmed.match(/^(#{1,6})\s+(.+?)\s*#*$/);
    if (heading) {
      const tag = `h${heading[1].length}`;
      frag.append(el(tag, null, ...renderInline(heading[2])));
      idx += 1;
      continue;
    }

    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      frag.append(el("hr"));
      idx += 1;
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      const quoteLines = [];
      while (idx < lines.length && /^>\s?/.test(lines[idx].trim())) {
        quoteLines.push(lines[idx].trim().replace(/^>\s?/, ""));
        idx += 1;
      }
      frag.append(el("blockquote", null, renderMarkdown(quoteLines.join("\n"))));
      continue;
    }

    if (idx + 1 < lines.length && line.includes("|") && isTableSeparator(lines[idx + 1])) {
      const headers = splitTableRow(line);
      idx += 2;
      const rows = [];
      while (idx < lines.length && lines[idx].trim() && lines[idx].includes("|")) {
        rows.push(splitTableRow(lines[idx]));
        idx += 1;
      }
      frag.append(
        el(
          "div",
          { class: "table-wrap md-table-wrap" },
          el(
            "table",
            { class: "md-table" },
            el("thead", null, el("tr", null, headers.map((h) => el("th", null, ...renderInline(h))))),
            el(
              "tbody",
              null,
              rows.map((cells) =>
                el(
                  "tr",
                  null,
                  headers.map((_, col) => el("td", null, ...renderInline(cells[col] || "")))
                )
              )
            )
          )
        )
      );
      continue;
    }

    const ulMatch = line.match(/^\s*[-*+]\s+(.*)$/);
    const olMatch = line.match(/^\s*\d+\.\s+(.*)$/);
    if (ulMatch || olMatch) {
      const ordered = Boolean(olMatch);
      const listPattern = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
      const items = [];
      while (idx < lines.length) {
        const m = lines[idx].match(listPattern);
        if (!m) break;
        items.push(el("li", null, ...renderInline(m[1])));
        idx += 1;
      }
      frag.append(el(ordered ? "ol" : "ul", null, items));
      continue;
    }

    const paraLines = [];
    while (idx < lines.length && !isBlockStarter(lines, idx)) {
      paraLines.push(lines[idx].trim());
      idx += 1;
    }
    if (paraLines.length) {
      frag.append(el("p", null, ...renderInline(paraLines.join(" "))));
    } else {
      frag.append(el("p", null, ...renderInline(trimmed)));
      idx += 1;
    }
  }
  return frag;
}
