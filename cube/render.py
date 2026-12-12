import asyncio
import base64
import html
import os
import re
from io import BytesIO
from pathlib import Path

from playwright.async_api import async_playwright

from .solver import SUBJECTS
from .telegram_format import MATH_SPANS


CSS = """
*{box-sizing:border-box}html{background:white;color:#14282d;font:25px/1.48 'DejaVu Sans',sans-serif}
body{margin:0;border-top:11px solid #09676c;padding:45px 66px 54px;width:1100px;overflow-wrap:anywhere}
header{border-bottom:1px solid #aebfc2;padding-bottom:24px;margin-bottom:26px}
.meta{color:#057176;font-size:17px;font-weight:bold;letter-spacing:1.6px}
h1{font-size:49px;line-height:1.13;margin:13px 0}p{margin:10px 0;white-space:pre-wrap}
h2{font-size:24px;background:#dff4f5;padding:8px 12px;margin:17px 0 11px}
b.number{display:inline-block;background:#09676c;color:white;padding:2px 9px;margin-right:10px}
table{width:100%;border-collapse:collapse;table-layout:fixed;font-size:20px;margin-top:12px}
figure{margin:18px 0;padding:8px;background:#f4fafb}figure svg{width:100%;display:block;font:15px sans-serif}
figcaption{text-align:center;font-size:19px}
.katex-display{margin:.65em 0;white-space:normal}.katex-display .katex{font-size:1.04em}
footer{margin-top:32px;padding-top:12px;border-top:1px solid #d5e4e6;color:#4d666b;font-size:16px;text-align:right}
td,th{border:1px solid #91b3b6;padding:8px 10px;text-align:left}th{background:#dff4f5}
"""


def slices(text, size):
    while len(text) > size:
        cut = max(text.rfind("\n", 0, size), text.rfind(" ", 0, size))
        if cut < size // 2:
            cut = size
        else:
            cut += 1
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


def solution_fragments(text):
    spans = list(MATH_SPANS.finditer(text))
    position = 0
    for part in slices(text, 1250):
        end = position + len(part)
        if position < end and not any(span.start() < end < span.end() for span in spans):
            yield text[position:end]
            position = end
        else:
            break
    if position < len(text):
        # Break remaining text only between complete math spans.
        while position < len(text):
            end = min(position + 1250, len(text))
            for span in spans:
                if span.start() < end < span.end():
                    end = span.start() if span.start() > position else span.end()
                    break
            yield text[position:end]
            position = end


def pages(answer):
    esc = html.escape
    meta = " / ".join(filter(None, [
        SUBJECTS.get(answer.subject, "").upper(),
        f"{answer.grade} КЛАСС" if answer.grade else "",
    ]))
    header = (f'<header><div class="meta">{esc(meta)}</div><h1>{esc(answer.title)}</h1>'
              f'<p>{esc(answer.topic)}</p><p>{esc(answer.variant)}</p></header>')
    blocks = []
    for section_index, section in enumerate(answer.sections):
        number = f'<b class="number">{esc(section.number)}</b>' if section.number else ""
        heading = f"<h2>{number}{esc(section.heading)}</h2>" if number or section.heading else ""
        for fragment in solution_fragments(section.text):
            body = re.sub(r"(Ответ:|Дано:|Решение:|Найти:)", r"<strong>\1</strong>", esc(fragment))
            blocks.append((len(fragment), section_index, heading, f"<p>{body}</p>"))
        if section.table:
            rows = section.table
            for index in range(1, max(2, len(rows)), 5):
                group = rows[:1] + rows[index:index + 5]
                table = "<table>"
                for row_index, row in enumerate(group):
                    tag = "th" if row_index == 0 else "td"
                    table += "<tr>" + "".join(f"<{tag}>{esc(cell)}</{tag}>" for cell in row) + "</tr>"
                blocks.append((600 + sum(len(cell) for row in group for cell in row),
                               section_index, heading, table + "</table>"))
        if section.diagram:
            blocks.append((1450, section_index, heading, section.diagram.svg()))
        if section.orthographic:
            blocks.append((1450, section_index, heading, section.orthographic.svg()))
    result = []
    current = []
    weight = 0
    previous_section = None
    for length, section_index, heading, block in blocks:
        if current and weight + length > 1700:
            result.append(header + "".join(current))
            current, weight, previous_section = [], 0, None
        if section_index != previous_section:
            current.append(heading)
        current.append(block)
        previous_section = section_index
        weight += length
    if current:
        result.append(header + "".join(current))
    if len(result) > 1:
        return [page + f"<footer>Страница {number} из {len(result)}</footer>"
                for number, page in enumerate(result, 1)]
    return result

FORMULAS = r"""() => {
  const pattern = /(?<!\\)\$\$([\s\S]+?)\$\$|(?<![\\$])\$(?![\s$])([^$\n]+?)(?<!\s)\$(?![\d$])|\\\(([\s\S]+?)\\\)|\\\[([\s\S]+?)\\\]/g;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    if (walker.currentNode.parentElement?.namespaceURI === 'http://www.w3.org/1999/xhtml') {
      nodes.push(walker.currentNode);
    }
  }
  for (const cell of nodes) {
    const matches = [...cell.data.matchAll(pattern)];
    if (!matches.length) continue;
    const fragment = document.createDocumentFragment();
    let offset = 0;
    for (const match of matches) {
      fragment.append(cell.data.slice(offset, match.index));
      const span = document.createElement('span');
      const formula = match[1] ?? match[2] ?? match[3] ?? match[4];
      katex.render(formula.replace(/\\\*/g, '\\cdot '), span, {
        displayMode: match[1] !== undefined || match[4] !== undefined, trust: false, throwOnError: false, maxExpand: 100, maxSize: 10
      });
      fragment.append(span);
      offset = match.index + match[0].length;
    }
    fragment.append(cell.data.slice(offset));
    cell.replaceWith(fragment);
  }
  return document.fonts.ready.then(() => true);
}"""


def math_assets():
    directory = Path(os.getenv("KATEX_DIR", Path(__file__).parent.parent / "node_modules/katex/dist"))
    if not directory.is_dir():
        raise ValueError("Установите локальный KaTeX через npm ci")
    stylesheet = (directory / "katex.min.css").read_text()
    stylesheet = re.sub(r',url\(fonts/[^)]+\) format\("(?:woff|truetype)"\)', "", stylesheet)

    def font(match):
        encoded = base64.b64encode((directory / "fonts" / match[1]).read_bytes()).decode()
        return "url(data:font/woff2;base64," + encoded + ")"

    stylesheet = re.sub(r"url\(fonts/([A-Za-z0-9_-]+\.woff2)\)", font, stylesheet)
    katex = (directory / "katex.min.js").read_text()
    chemistry = (directory / "contrib/mhchem.min.js").read_text()
    return stylesheet, katex, chemistry


class Renderer:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def render(self, answer):
        async with self.lock, asyncio.timeout(45), async_playwright() as playwright:
            stylesheet, katex, chemistry = math_assets()
            executable = os.getenv("CHROMIUM_PATH")
            browser = await playwright.chromium.launch(
                executable_path=executable, chromium_sandbox=True, env={"PATH": os.defpath},
            )
            try:
                context = await browser.new_context(
                    viewport={"width": 1100, "height": 720}, java_script_enabled=True,
                    service_workers="block", offline=True,
                )
                page = await context.new_page()
                await page.route("**/*", lambda route: route.abort())
                images = []
                for body in pages(answer):
                    await page.set_content(
                        '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
                        f'content="default-src \'none\'; style-src \'unsafe-inline\'; font-src data:"><style>{stylesheet}{CSS}</style>{body}'
                    )
                    await page.evaluate(katex)
                    await page.evaluate(chemistry)
                    await page.evaluate(FORMULAS)
                    height = (await page.locator("body").bounding_box())["height"]
                    if height > 7000:
                        raise ValueError("Слишком высокая страница")
                    png = await page.locator("body").screenshot()
                    if len(png) > 10_000_000 or not BytesIO(png).read(8) == b"\x89PNG\r\n\x1a\n":
                        raise ValueError("Некорректный PNG")
                    images.append(png)
                return images
            finally:
                await browser.close()
