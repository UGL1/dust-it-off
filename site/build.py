"""Build the published website: one page per language, for search engines.

The source pages (index.html, legal.html) hold both languages, in elements marked
lang="en" or lang="fr"; opened directly, lang.js shows one language at a time. Search
engines index a page better when it has a single language and its own address, so this
script writes:

    /            /legal.html         English
    /fr/         /fr/legal.html      French

plus, for each page, the search engine tags (canonical, hreflang, Open Graph, structured
data), and sitemap.xml and robots.txt. Standard library only.

    python site/build.py [output folder, default: _site next to site/]

The GitHub Pages workflow runs it at every push and publishes the output folder.
"""

import hashlib
import html
import json
import re
import shutil
import sys
from html.parser import HTMLParser
from pathlib import Path

SITE = "https://dustitoff.app"
HERE = Path(__file__).resolve().parent
OUT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else HERE.parent / "_site"
LANGS = ("en", "fr")
PAGES = ("index.html", "make-traktor-stems.html", "remove-vocals-for-djing.html",
         "ni-stems-format.html", "legal.html")
SHARED = ("assets", "style.css", "lang.js")  # copied once, at the root
# Short content hash added to these URLs (style.css?v=...): a deploy never pairs new pages
# with a stylesheet or script cached by the browser from the previous one.
CACHE_BUSTED = {name: hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()[:10]
                for name in ("style.css", "lang.js")}
DOWNLOAD = "https://github.com/UGL1/dust-it-off/releases/latest/download/DustItOff-windows-setup.zip"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "source", "track", "wbr"}
LOCALE = {"en": "en_US", "fr": "fr_FR"}


def page_path(page: str, lang: str) -> str:
    """Address of a page, from the site root: "/", "/fr/legal.html"..."""
    name = "" if page == "index.html" else page
    return ("/" if lang == "en" else "/fr/") + name


def relative(target: str, lang: str) -> str:
    """Link from a page of `lang` to the root-relative address `target`."""
    if lang != "en" and target.startswith(f"/{lang}/"):
        rel = target[len(lang) + 2:]           # same folder
    else:
        rel = ("../" if lang != "en" else "") + target.lstrip("/")
    return rel or "./"


class OneLanguage(HTMLParser):
    """Copies a bilingual page, keeping only the elements of one language."""

    def __init__(self, page: str, lang: str):
        super().__init__(convert_charrefs=False)
        self.page, self.lang = page, lang
        self.other = next(l for l in LANGS if l != lang)
        self.out: list[str] = []
        self.skip = 0          # > 0 while inside an element being left out
        self.title = ""
        self.titles: dict[str, str] = {}
        self.description = ""

    # -- helpers -----------------------------------------------------------------
    def emit(self, s: str):
        if not self.skip:
            self.out.append(s)

    def link(self, value: str) -> str:
        """Rewrites a relative href/src for the page's folder."""
        if re.match(r"^([a-z]+:|#|/)", value):
            return value
        if value == "index.html" or value.startswith("index.html#"):
            value = value[len("index.html"):]
            return ("./" + value) if value else "./"
        if value in CACHE_BUSTED:  # new version = new URL, so browsers don't keep an old copy
            value = f"{value}?v={CACHE_BUSTED[value]}"
        if self.lang != "en" and value.split("/")[0].split("?")[0] in SHARED:
            return "../" + value
        return value

    @staticmethod
    def tag_text(tag: str, attrs: list, close: bool = False) -> str:
        parts = [f" {k}" if v is None else f' {k}="{html.escape(v, quote=True)}"' for k, v in attrs]
        return f"<{tag}{''.join(parts)}{' /' if close else ''}>"

    def lang_switch(self) -> str:
        links = []
        for l in LANGS:
            current = ' aria-current="page"' if l == self.lang else ""
            href = relative(page_path(self.page, l), self.lang)
            links.append(f'<a href="{href}" hreflang="{l}" lang="{l}"{current}>{l.upper()}</a>')
        return '<div class="lang-switch" role="group" aria-label="Language">' + "".join(links) + "</div>"

    # -- parser callbacks ----------------------------------------------------------
    def handle_starttag(self, tag, attrs, close=False):
        if self.skip:
            if tag not in VOID and not close:
                self.skip += 1
            return
        a = dict(attrs)
        if tag != "html" and a.get("lang") == self.other:
            if tag not in VOID and not close:
                self.skip = 1
            return
        if tag == "meta" and a.get("name", "").startswith("title-"):
            self.titles[a["name"][6:]] = a.get("content", "")
            return
        if tag == "meta" and a.get("name") == "description":
            self.description = a.get("content", "")
        if tag == "title":
            self.out.append("<title>@@TITLE@@</title>")
            self.skip = 1
            return
        if tag == "div" and "lang-switch" in a.get("class", "").split():
            self.out.append(self.lang_switch())
            self.skip = 1
            return

        new = []
        for k, v in attrs:
            if tag == "html" and k in ("lang", "data-lang"):
                continue
            if k == "lang" and v == self.lang:
                continue           # the whole page is in this language now
            if k in ("href", "src") and v is not None:
                v = self.link(v)
            new.append((k, v))
        if tag == "html":
            new = [("lang", self.lang), ("data-static-lang", None)] + new
        if new == list(attrs):
            self.out.append(self.get_starttag_text())   # untouched: keep it as written
        else:
            self.out.append(self.tag_text(tag, new, close))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs, close=True)

    def handle_endtag(self, tag):
        if self.skip:
            if tag not in VOID:
                self.skip -= 1
            return
        if tag == "head":
            self.out.append("@@HEAD@@")
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        self.emit(data)

    def handle_entityref(self, name):
        self.emit(f"&{name};")

    def handle_charref(self, name):
        self.emit(f"&#{name};")

    def handle_comment(self, data):
        self.emit(f"<!--{data}-->")

    def handle_decl(self, decl):
        self.emit(f"<!{decl}>")


def head_tags(page: str, lang: str, title: str, description: str, version: str) -> str:
    url = SITE + page_path(page, lang)
    image = f"{SITE}/assets/og-{lang}.png"
    esc = lambda s: html.escape(s, quote=True)
    lines = [f'<link rel="canonical" href="{url}">']
    for l in LANGS:
        lines.append(f'<link rel="alternate" hreflang="{l}" href="{SITE}{page_path(page, l)}">')
    lines += [
        f'<link rel="alternate" hreflang="x-default" href="{SITE}{page_path(page, "en")}">',
        '<meta property="og:type" content="website">',
        '<meta property="og:site_name" content="Dust It Off!">',
        f'<meta property="og:title" content="{esc(title)}">',
        f'<meta property="og:description" content="{esc(description)}">',
        f'<meta property="og:url" content="{url}">',
        f'<meta property="og:image" content="{image}">',
        '<meta property="og:image:width" content="1200">',
        '<meta property="og:image:height" content="630">',
        '<meta property="og:image:alt" content="Dust It Off!">',
        f'<meta property="og:locale" content="{LOCALE[lang]}">',
    ]
    lines += [f'<meta property="og:locale:alternate" content="{LOCALE[l]}">' for l in LANGS if l != lang]
    lines.append('<meta name="twitter:card" content="summary_large_image">')
    if page == "index.html":
        data = {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": "Dust It Off!",
            "description": description,
            "url": url,
            "image": image,
            "inLanguage": lang,
            "applicationCategory": "MultimediaApplication",
            "applicationSubCategory": "Stem separation",
            "operatingSystem": "Windows 10, Windows 11, macOS (Apple Silicon)",
            "softwareVersion": version,
            "downloadUrl": DOWNLOAD,
            "license": "https://www.gnu.org/licenses/gpl-3.0.html",
            "isAccessibleForFree": True,
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "EUR"},
            "author": {"@type": "Person", "name": "ugli"},
        }
        lines.append('<script type="application/ld+json">'
                     + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    return "".join(f"  {l}\n" for l in lines)


def build_page(page: str, lang: str, version: str) -> str:
    p = OneLanguage(page, lang)
    p.feed((HERE / page).read_text(encoding="utf-8"))
    p.close()
    assert p.skip == 0, f"{page} ({lang}): unbalanced tags"
    title = p.titles.get(lang) or p.titles["en"]
    text = "".join(p.out)
    text = text.replace("@@TITLE@@", html.escape(title, quote=False))
    text = text.replace("@@HEAD@@", head_tags(page, lang, title, p.description, version))
    text = re.sub(r"\n[ \t]+(?=\n)", "\n", text)      # lines emptied by removed elements
    return re.sub(r"\n{3,}", "\n\n", text)


def sitemap() -> str:
    urls = []
    for page in PAGES:
        alternates = "".join(
            f'\n    <xhtml:link rel="alternate" hreflang="{l}" href="{SITE}{page_path(page, l)}"/>'
            for l in LANGS)
        for lang in LANGS:
            urls.append(f"  <url>\n    <loc>{SITE}{page_path(page, lang)}</loc>{alternates}\n  </url>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
            ' xmlns:xhtml="http://www.w3.org/1999/xhtml">\n' + "\n".join(urls) + "\n</urlset>\n")


def main():
    version = re.search(r"Dust It Off! v(\d+\.\d+\.\d+)", (HERE / "index.html").read_text(encoding="utf-8"))
    version = version.group(1) if version else ""
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    for name in SHARED:
        src = HERE / name
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, OUT / name)
    for lang in LANGS:
        for page in PAGES:
            dest = OUT / page_path(page, lang).lstrip("/")
            if dest.name == "" or page_path(page, lang).endswith("/"):
                dest = dest / "index.html"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(build_page(page, lang, version), encoding="utf-8")
    (OUT / "sitemap.xml").write_text(sitemap(), encoding="utf-8")
    (OUT / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {SITE}/sitemap.xml\n", encoding="utf-8")
    print(f"site built in {OUT}")


if __name__ == "__main__":
    main()
