/** 安全 Markdown 渲染器：禁用原始 HTML，拦截 javascript:/data:/vbscript: 不可信链接。 */
function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatInline(escaped: string): string {
  let out = escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_m, text, url) => {
    const trimmed = String(url).trim().toLowerCase();
    if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>`;
    }
    return `<span>${text}（已拦截不安全链接）</span>`;
  });
  return out;
}

export function renderSafeMarkdown(md: string): string {
  if (!md) return "<p class=\"muted\">暂无报告内容</p>";
  const lines = md.split(/\r?\n/);
  const html: string[] = [];
  let inList = false;

  const closeList = () => {
    if (inList) {
      html.push("</ul>");
      inList = false;
    }
  };

  for (const line of lines) {
    const escaped = escapeHtml(line);
    if (line.startsWith("### ")) {
      closeList();
      html.push(`<h3>${formatInline(escaped.slice(4))}</h3>`);
    } else if (line.startsWith("## ")) {
      closeList();
      html.push(`<h2>${formatInline(escaped.slice(3))}</h2>`);
    } else if (line.startsWith("# ")) {
      closeList();
      html.push(`<h1>${formatInline(escaped.slice(2))}</h1>`);
    } else if (line.trimStart().startsWith("- ")) {
      if (!inList) {
        html.push("<ul>");
        inList = true;
      }
      const idx = escaped.indexOf("- ");
      html.push(`<li>${formatInline(escaped.slice(idx + 2))}</li>`);
    } else if (line.trim() === "") {
      closeList();
    } else {
      closeList();
      html.push(`<p>${formatInline(escaped)}</p>`);
    }
  }
  closeList();
  return html.join("\n");
}
