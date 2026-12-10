"""HTML → 글 (피드 조각, 연간 결과 페이지, 기사 원문)."""

from __future__ import annotations

import json
import re

from selectolax.lexbor import LexborHTMLParser

from ..normalize import collapse, truncate

# 블록 요소 뒤에 줄바꿈을 넣어 글자가 붙지 않게 한다
_BLOCK_END = re.compile(r"(?i)<br\s*/?>|</(?:p|div|li|h[1-6]|tr|td|blockquote|section|article|header|ul|ol)>")


def _parser(html: str) -> LexborHTMLParser:
    return LexborHTMLParser(_BLOCK_END.sub(lambda m: m.group(0) + "\n", html))


def _remove(doc: LexborHTMLParser, selectors: str) -> None:
    # 겹친 노드를 한꺼번에 지우면 이미 지운 노드를 건드릴 수 있어 하나씩 다시 찾는다
    for sel in selectors.split(","):
        while (n := doc.css_first(sel.strip())) is not None:
            n.decompose()


def _text(node) -> str:
    return node.text(deep=True, separator="") if node is not None else ""


def strip_html(s: str) -> str:
    """HTML 조각을 한 줄 글로."""
    if not s:
        return ""
    if "<" not in s and "&" not in s:
        return collapse(s)
    doc = _parser("<div>" + s + "</div>")
    _remove(doc, "script,style,noscript")
    return collapse(_text(doc.body))


def _collect_ld(v, out: list[str]) -> None:
    if isinstance(v, dict):
        for k in ("headline", "description", "articleBody"):
            if isinstance(v.get(k), str) and v[k]:
                out.append(v[k])
        for k in ("@graph", "mainEntity", "itemListElement"):
            if k in v:
                _collect_ld(v[k], out)
    elif isinstance(v, list):
        for x in v:
            _collect_ld(x, out)


def page_text(html: str) -> str:
    """연간 결과 페이지의 글. 본문이 짧으면 JSON-LD·og:description으로 보충한다."""
    doc = _parser(html)
    extra: list[str] = []
    for s in doc.css('script[type="application/ld+json"]'):
        try:
            _collect_ld(json.loads(_text(s)), extra)
        except ValueError:
            pass
    meta = doc.css_first('meta[property="og:description"]') or doc.css_first('meta[name="description"]')
    if meta is not None and meta.attributes.get("content"):
        extra.append(meta.attributes["content"])
    # 사이트 머리글·바닥글 메뉴만 지운다 (<header>는 블로그 본문 머리말일 수 있어 남긴다)
    _remove(doc, "script,style,noscript,nav,footer,svg")
    text = collapse(_text(doc.body))
    if len(text) < 1500:
        text = collapse(" ".join(extra) + " " + text)
    return text


_ARTICLE_NOISE = ("script,style,noscript,nav,header,footer,aside,form,iframe,svg,figure figcaption,"
                  ".related,.share,.newsletter,.comments")


def article_text(html: str, max_chars: int) -> str:
    """기사 원문 HTML에서 본문: <article>·<main>·articleBody·.entry-content·.post-content 중 가장 긴 것,
    모자라면 페이지 전체의 긴 문단. 메뉴·광고 영역은 뺀다."""
    doc = _parser(html)
    _remove(doc, _ARTICLE_NOISE)

    def paras(node) -> str:
        if node is None:
            return ""
        out = [t for p in node.css("p,h2,h3,li") if len(t := collapse(_text(p))) >= 40]
        return "\n".join(out)

    text = ""
    for q in ("article", "main", "[itemprop=articleBody]", ".entry-content", ".post-content"):
        t = paras(doc.css_first(q))
        if len(t) > len(text):
            text = t
    if len(text) < 200:
        t = paras(doc.root)
        if len(t) > len(text):
            text = t
    return truncate(text, max_chars)
