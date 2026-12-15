#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
extract_zzzy.py  (适配 2026 年 zzzypro 新版导航)
=================================================
数据来源：
  1. https://www.zzzypro.com/archives/favorites/filmtelevisionresources
  2. https://www.zzzypro.com/archives/favorites/xwebsiteresources

新版页面结构不再是首页的 sites/<id>.html 卡片，抓取流程改为：

  导航页卡片
      -> 二级详情页  /sites/<id>.html
      -> 详情页「链接直达」/go/?url=<base64>
      -> 跳转页的 meta refresh（或 base64 解码）得到目标站
      -> 在目标站首页 / 采集帮助页 / 配置 JS 中查找
         https://<域名><前缀>/provide/vod
      -> 统一补成 https://<域名><前缀>/provide/vod/at/xml/

有些站（例如星夜资源站）的直达页只是落地页，真正的接口在：
  落地页 -> config.js 里的 copy.site（官网地址，如 xyezy.com）
         -> 官网首页 / 采集教程页 -> /api.php/provide/vod

脚本会读取 config.js / data-copy 里的官网地址继续跟进。

输出 maqu1.txt，每行：站点名称,完整接口地址

只依赖 Python 标准库，可直接在 GitHub Actions 的 ubuntu-latest 运行。
用法：
    python extract_zzzy.py            # 输出 maqu1.txt
    python extract_zzzy.py out.txt    # 自定义输出文件名

本地调试（可选，GitHub Actions 不要设置）：
    ZZZY_PROXY=https://cfkua.wokaotianshi.eu.org python extract_zzzy.py
设置后所有请求会走该加速前缀，输出里仍会剥成源站真实地址。
"""

import base64
import concurrent.futures as cf
import html
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from collections import deque

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
LIST_URLS = [
    "https://www.zzzypro.com/archives/favorites/filmtelevisionresources",
    "https://www.zzzypro.com/archives/favorites/xwebsiteresources",
]
SITE_BASE = "https://www.zzzypro.com"
DEFAULT_OUT = "maqu1.txt"

API_PATH = "/provide/vod"
API_SUFFIX = "/provide/vod/at/xml/"

WORKERS = 8
TIMEOUT = 25
RETRIES = 3

# 每个站点最多读取的页面数（首页 + 采集帮助页/配置 JS + 官网）
MAX_PAGES = 9
MAX_DEPTH = 3

# 需要统一成 /api 前缀时改成 "/api"；None 表示沿用页面里真实前缀
FORCE_PREFIX = None

# 仅本地调试用：设置 ZZZY_PROXY=https://cfkua.wokaotianshi.eu.org 后，
# 所有请求会走加速前缀；GitHub Actions 里不设置该变量即直连。
PROXY_PREFIX = os.environ.get("ZZZY_PROXY", "").rstrip("/")

# 找不到接口时，兜底尝试的常见采集帮助页
HELP_PATHS = (
    "/index.php/label/help.html",
    "/index.php/help/index.html",
    "/index.php/help.html",
    "/index.php/help",
    "/help",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 目标站大量使用自签/泛域名证书，关闭校验避免偶发 SSL 错误
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------
CARD_SPLIT_RE = re.compile(r'<div\s+class="url-card\b', re.I)
A_TAG_RE = re.compile(r"<a\b[^>]*>", re.I)
HREF_RE = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.I)
STRONG_RE = re.compile(r"<strong[^>]*>(.*?)</strong>", re.S | re.I)

SITE_NAME_RE = re.compile(
    r'<h1[^>]*class="[^"]*\bsite-name\b[^"]*"[^>]*>(.*?)</h1>', re.S | re.I
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)

# 详情页「链接直达」
GO_BLOCK_RE = re.compile(r'<div[^>]*class="[^"]*\bsite-go\b[^"]*"[^>]*>(.*?)</div>', re.S | re.I)
GO_LINK_RE = re.compile(
    r'href\s*=\s*["\']([^"\']*/go/\?[^"\']+)["\']', re.I
)
# 详情页里还有 onerror=check("https://目标站/")，作为兜底
CHECK_TARGET_RE = re.compile(
    r'onerror\s*=\s*check\(\s*["\']([^"\']+)["\']\s*\)', re.I
)

# 跳转页 meta refresh
META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
META_REFRESH_RE = re.compile(r'http-equiv\s*=\s*["\']?\s*refresh', re.I)
META_CONTENT_RE = re.compile(r'content\s*=\s*["\']([^"\']*)["\']', re.I)
META_URL_RE = re.compile(r"url\s*=\s*(\S+)", re.I)
JS_LOCATION_RE = re.compile(
    r'(?:window\.|document\.)?location(?:\.href)?\s*=\s*["\']([^"\']+)["\']', re.I
)

# 目标页里的接口地址
# 兼容 /api.php/provide/vod、/api/provide/vod、/xinlangapi.php/provide/vod
PROVIDE_RE = re.compile(
    r'(https?)://([^/\s"\'<>]+)((?:/[^?\s"\'<>]*)?)/provide/vod', re.I
)
# SPA 站点常见的 JSON 配置： "api_url":"https://api.xxx.com"
BASE_HINT_RE = re.compile(
    r'["\']?(api_url|apiUrl|api_base|apiBase|apiDomain|api_domain)'
    r'["\']?\s*[:=]\s*["\']([^"\']+)["\']',
    re.I,
)

ANCHOR_RE = re.compile(
    r'<a\b[^>]*href\s*=\s*["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', re.I
)
SCRIPT_RE = re.compile(r'<script\b[^>]*src\s*=\s*["\']([^"\']+)["\']', re.I)
HELP_URL_RE = re.compile(
    r'https?://[^\s"\'<>]*(?:help|caiji)[^\s"\'<>]*', re.I
)

BAD_HOST_WORDS = (
    "yourdomain",
    "your-domain",
    "example.com",
    "example.org",
    "localhost",
    "127.0.0.1",
)
BAD_URL_EXTS = (
    ".css", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".mp4", ".m3u8", ".zip", ".rar",
)


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------
def _decode(raw, charset=None):
    for enc in (charset, "utf-8", "gb18030", "gbk"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def _proxy_url(url):
    if not PROXY_PREFIX or not url.startswith(("http://", "https://")):
        return url
    if url.startswith(PROXY_PREFIX + "/"):
        return url
    return PROXY_PREFIX + "/" + url


def _unproxy(text, final_url):
    """去掉调试代理前缀，让解析逻辑看到的仍然是原始地址。"""
    if not PROXY_PREFIX:
        return text, final_url
    text = re.sub(re.escape(PROXY_PREFIX) + r"/", "", text)
    if final_url.startswith(PROXY_PREFIX + "/"):
        final_url = final_url[len(PROXY_PREFIX) + 1:]
    return text, final_url


def fetch(url, referer=None, retries=RETRIES, timeout=TIMEOUT):
    """带重试的 GET，返回 (最终URL, 文本)；失败返回 (url, None)。"""
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer

    request_url = _proxy_url(url)
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(request_url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset()
                text, final_url = _unproxy(_decode(raw, charset), resp.geturl())
                return final_url, text
        except Exception:  # noqa: BLE001
            if attempt + 1 < max(1, retries):
                time.sleep(1.2 * (attempt + 1))
    return url, None


def probe_endpoint(endpoint):
    """轻量探测接口是否返回 MacCMS 列表，不重试，避免拖慢整体。"""
    test_url = endpoint.split("/at/xml")[0] + "?ac=list"
    _, text = fetch(test_url, retries=1, timeout=10)
    if not text:
        return False
    head = text[:6000]
    return (
        '"list"' in head
        or "<list" in head
        or "<rss" in head
        or '"vod_' in head
    )


# ---------------------------------------------------------------------------
# 导航页 / 详情页
# ---------------------------------------------------------------------------
def parse_listing(page_html):
    """解析导航页卡片，返回 [{name, detail, go}, ...]（保序）。"""
    cards = []
    for block in CARD_SPLIT_RE.split(page_html)[1:]:
        detail = go = None
        for tag in A_TAG_RE.findall(block):
            hm = HREF_RE.search(tag)
            if not hm:
                continue
            href = html.unescape(hm.group(1)).strip()
            if "archive-site-card__main" in tag:
                detail = href
            elif "archive-site-card__go" in tag:
                go = href

        name = ""
        nm = STRONG_RE.search(block)
        if nm:
            name = re.sub(r"<[^>]+>", "", nm.group(1)).strip()
        name = html.unescape(name)

        if detail or go:
            cards.append(
                {
                    "name": name,
                    "detail": urllib.parse.urljoin(SITE_BASE, detail) if detail else None,
                    "go": urllib.parse.urljoin(SITE_BASE, go) if go else None,
                }
            )
    return cards


def parse_detail(page_html):
    """解析二级详情页，返回 (名称, 链接直达, 兜底目标站)。"""
    name = None
    nm = SITE_NAME_RE.search(page_html)
    if nm:
        name = re.sub(r"<[^>]+>", "", nm.group(1)).strip()
    if not name:
        tm = TITLE_RE.search(page_html)
        if tm:
            name = html.unescape(tm.group(1)).split("|")[0].split("-")[0].strip()

    go_url = None
    go_scope = page_html
    gb = GO_BLOCK_RE.search(page_html)
    if gb:
        go_scope = gb.group(1)
    gm = GO_LINK_RE.search(go_scope) or GO_LINK_RE.search(page_html)
    if gm:
        go_url = urllib.parse.urljoin(SITE_BASE, html.unescape(gm.group(1)))

    target = None
    cm = CHECK_TARGET_RE.search(page_html)
    if cm:
        target = html.unescape(cm.group(1)).strip()

    return name, go_url, target


def decode_go_base64(go_url):
    """从 /go/?url=<base64> 解出目标地址。"""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(go_url).query)
    except ValueError:
        return None
    for value in query.get("url", []):
        value = value.strip()
        if not value:
            continue
        padded = value + "=" * (-len(value) % 4)
        decoded = None
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = decoder(padded).decode("utf-8", "ignore").strip()
                break
            except Exception:  # noqa: BLE001
                decoded = None
        if not decoded:
            continue
        if decoded.startswith(("http://", "https://")):
            return decoded
    return None


def resolve_go(go_url):
    """打开「链接直达」跳转页，解析 meta refresh / JS 跳转，失败再用 base64。"""
    if not go_url:
        return None

    target = None
    final_url, page_html = fetch(go_url, referer=SITE_BASE)
    if page_html:
        for tag in META_TAG_RE.findall(page_html):
            if not META_REFRESH_RE.search(tag):
                continue
            cm = META_CONTENT_RE.search(tag)
            if not cm:
                continue
            um = META_URL_RE.search(cm.group(1))
            if um:
                target = html.unescape(um.group(1)).strip().strip("'\"")
                break

        if not target:
            jm = JS_LOCATION_RE.search(page_html)
            if jm:
                target = html.unescape(jm.group(1)).strip()

    if not target:
        target = decode_go_base64(go_url)

    if target and not target.startswith(("http://", "https://")):
        target = urllib.parse.urljoin(final_url or go_url, target)
    return target


# ---------------------------------------------------------------------------
# 目标站接口发现
# ---------------------------------------------------------------------------
def _unescape(text):
    text = html.unescape(text)
    return text.replace("\\/", "/")


def _valid_host(host):
    host = (host or "").strip()
    if not host or "." not in host:
        return False
    if any(ch in host for ch in '${}<>"\' '):
        return False
    low = host.lower()
    return not any(word in low for word in BAD_HOST_WORDS)


def _valid_prefix(prefix):
    prefix = prefix or ""
    return not any(ch in prefix for ch in '${}<>"\' ')


# 不需要继续跟进的第三方域名（统计、社交、CDN 等）
IGNORED_DOMAIN_SUFFIXES = (
    "t.me", "telegram.org", "google.com", "googleapis.com", "gstatic.com",
    "baidu.com", "bdstatic.com", "bdimg.com", "cnzz.com", "51.la",
    "cloudflare.com", "cloudflareinsights.com", "jsdelivr.net", "unpkg.com",
    "bootcdn.net", "staticfile.org", "w3.org", "gnu.org", "github.com",
    "githubusercontent.com", "miit.gov.cn", "qq.com", "weibo.com",
    "bilibili.com", "youtube.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "jquery.com", "fontawesome.com", "bootstrapcdn.com",
    "layui.com", "alicdn.com", "googletagmanager.com", "google-analytics.com",
)


def _is_ignored_host(host):
    host = (host or "").lower().split(":")[0]
    if not host:
        return True
    for suffix in IGNORED_DOMAIN_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


JS_VAR_RE = re.compile(
    r'(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*["\']([^"\']{1,200})["\']'
)
JS_ARRAY_RE = re.compile(
    r'(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\[([^\]]{0,800})\]'
)


def _expand_js_vars(text):
    """展开 https://${url}/api.php/... 这类简单 JS 变量模板。"""
    values = {}
    for match in JS_ARRAY_RE.finditer(text):
        first = re.search(r'["\']([^"\']+)["\']', match.group(2))
        if first:
            values.setdefault(match.group(1), first.group(1))
    for match in JS_VAR_RE.finditer(text):
        values.setdefault(match.group(1), match.group(2))
    if not values:
        return text

    def replace(match):
        return values.get(match.group(1), match.group(0))

    return re.sub(r"\$\{([A-Za-z_$][\w$]*)\}", replace, text)


def _score_candidate(scheme, host, prefix, matched):
    score = 0
    if "/at/xml" in matched.lower():
        score += 3
    if prefix.endswith("/api.php"):
        score += 3
    elif prefix.endswith("/api"):
        score += 1
    if "/from/" in matched:
        score -= 2
    if "download" in matched.lower():
        score -= 5
    if re.search(r"\.php$", prefix):
        score += 1
    if any(word in host.lower() for word in ("caiji", "cj.", "api")):
        score += 1
    return score


def extract_api_candidates(text):
    """从页面/JS 中提取接口候选与 api_url 基址。"""
    text = _expand_js_vars(_unescape(text))

    explicit = []
    for match in PROVIDE_RE.finditer(text):
        scheme, host, prefix = match.group(1), match.group(2), match.group(3) or ""
        if not _valid_host(host) or not _valid_prefix(prefix):
            continue
        prefix = prefix.rstrip("/")
        endpoint = "{}://{}{}{}".format(scheme, host, prefix, API_SUFFIX)
        explicit.append(
            {
                "scheme": scheme,
                "host": host,
                "prefix": prefix,
                "url": endpoint,
                "score": _score_candidate(scheme, host, prefix, match.group(0)),
            }
        )

    bases = []
    for match in BASE_HINT_RE.finditer(text):
        base = match.group(2).strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            continue
        try:
            host = urllib.parse.urlsplit(base).netloc
        except ValueError:
            continue
        if _valid_host(host):
            bases.append(base)

    return explicit, bases


def endpoints_from_base(base):
    base = base.rstrip("/")
    if re.search(r"/(?:api\.php|api)$", base, re.I):
        return [base + API_SUFFIX]
    return [
        base + "/api.php" + API_SUFFIX,
        base + "/api" + API_SUFFIX,
        base + API_SUFFIX,
    ]


def _is_bad_link(url):
    low = url.lower()
    if not low.startswith(("http://", "https://")):
        return True
    if any(low.split("?")[0].endswith(ext) for ext in BAD_URL_EXTS):
        return True
    return False


def discover_links(page_html, base_url, depth):
    """从首页/帮助页/配置 JS 中寻找采集帮助、接口说明、配置脚本链接。"""
    text = _unescape(page_html)
    found = []

    for match in ANCHOR_RE.finditer(text):
        href = match.group(1).strip()
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        label = re.sub(r"<[^>]+>", " ", match.group(2))
        label = re.sub(r"\s+", " ", label).strip()
        blob = (label + " " + href).lower()

        if any(key in blob for key in ("采集", "接口", "caiji", "provide")):
            score = 0
        elif any(key in blob for key in ("help", "帮助", "教程")):
            score = 1
        elif "api" in blob:
            score = 2
        else:
            continue

        url = urllib.parse.urljoin(base_url, html.unescape(href))
        if not _is_bad_link(url):
            found.append((score, url))

    if depth == 0:
        for match in SCRIPT_RE.finditer(text):
            src = match.group(1).strip()
            url = urllib.parse.urljoin(base_url, html.unescape(src))
            if _is_bad_link(url):
                continue
            try:
                if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(base_url).netloc:
                    continue
            except ValueError:
                continue
            path = urllib.parse.urlsplit(url).path.lower()
            if not path.endswith(".js"):
                continue
            if any(key in path for key in ("config", "api", "home", "main", "index", "app", "common")):
                found.append((0, url))

    # 配置 JS 里常见的 helpdanaizi.com / help.apiyhzy.com 等
    for match in HELP_URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:)]}'\"")
        if not _is_bad_link(url):
            found.append((0, url))

    found.sort(key=lambda item: item[0])

    result, seen = [], set()
    for _, url in found:
        if url in seen:
            continue
        seen.add(url)
        result.append(url)
    return result[:12]


def discover_official_sites(text, base_url):
    """从落地页 / 配置 JS 中找「官网地址、主站、帮助中心」等候选站。

    对应场景：zzzypro 直达页 -> 资源站落地页（如 kysai.cc）
    -> config.js 里的 copy.site（官网 xyezy.com）
    -> 官网/帮助页上才有 /provide/vod 接口。
    """
    text = _expand_js_vars(_unescape(text))
    try:
        base_host = urllib.parse.urlsplit(base_url).netloc.lower().split(":")[0]
    except ValueError:
        base_host = ""

    found = {}

    def add(raw, score):
        url = html.unescape(raw).strip().strip("'\"").rstrip(".,;:)]}'\"")
        if not url.startswith(("http://", "https://")):
            return
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return
        host = parts.netloc.lower()
        if not _valid_host(host) or _is_ignored_host(host):
            return
        if host == base_host:
            return
        if any(parts.path.lower().endswith(ext) for ext in BAD_URL_EXTS):
            return
        if url not in found or found[url] < score:
            found[url] = score

    # 1) config.js 里的复制入口：copy: { site: { url: 'https://官网' } }
    for match in re.finditer(r"copy\s*:\s*\{", text, re.I):
        segment = text[match.end():match.end() + 2000]
        cut = segment.find("\n  }")
        if cut > 0:
            segment = segment[:cut]
        for item in re.finditer(r"url\s*:\s*['\"]([^'\"]+)['\"]", segment):
            add(item.group(1), 8)

    # 2) window.line_1 = "..." / site: "..." 这类线路配置
    for match in re.finditer(
        r"(?:line[_-]?\w*|site(?:_?url)?|official\w*|home\w*)"
        r"\s*[:=]\s*['\"]([^'\"]+)['\"]",
        text,
        re.I,
    ):
        context = text[max(0, match.start() - 80):match.end() + 80]
        score = 6 if re.search(r"官网|主站|资源站|采集|帮助|线路|地址|进入", context) else 2
        add(match.group(1), score)

    # 3) 锚文本明确写着官网/主站/帮助中心的外部链接
    for match in ANCHOR_RE.finditer(text):
        label = re.sub(r"<[^>]+>", " ", match.group(2))
        label = re.sub(r"\s+", " ", label).strip()
        href = html.unescape(match.group(1)).strip()
        if not href or not re.search(
            r"官网|主站|帮助中心|采集教程|采集接口|进入官网|点击进入", label
        ):
            continue
        add(urllib.parse.urljoin(base_url, href), 5)

    ordered = sorted(found.items(), key=lambda item: -item[1])
    return [url for url, _score in ordered[:6]]


def discover_api(target_url, referer):
    """在目标站首页、采集帮助页、配置 JS、官网中查找接口。"""
    queue = deque([(target_url, 0)])
    seen = set()
    explicit, bases = [], []
    official = []
    fetched = 0
    ok_pages = 0

    while (queue or official) and fetched < MAX_PAGES:
        if not queue and official:
            site = official.pop(0)
            if site not in seen:
                queue.append((site, 0))
        if not queue:
            continue
        url, depth = queue.popleft()
        if url in seen:
            continue
        seen.add(url)

        final_url, page_html = fetch(url, referer=referer)
        fetched += 1
        if not page_html:
            continue
        ok_pages += 1

        page_explicit, page_bases = extract_api_candidates(page_html)
        explicit.extend(page_explicit)
        bases.extend(page_bases)

        # 页面已经给出接口时立即收工，避免继续跟进友链而抓到别的资源站
        if page_explicit:
            break

        if depth >= MAX_DEPTH:
            continue

        for link in discover_links(page_html, final_url or url, depth):
            if link not in seen and len(queue) < 8:
                queue.append((link, depth + 1))

        if not page_explicit:
            for site in discover_official_sites(page_html, final_url or url):
                if site not in seen and site not in official and len(official) < 5:
                    official.append(site)

    # 兜底：常见采集帮助页路径（首页都打不开就不试了）
    if ok_pages and not explicit and not bases and fetched < MAX_PAGES:
        base = target_url.split("#")[0].split("?")[0].rstrip("/")
        for path in HELP_PATHS:
            if fetched >= MAX_PAGES:
                break
            url = base + path
            if url in seen:
                continue
            seen.add(url)
            final_url, page_html = fetch(url, referer=referer, retries=1, timeout=12)
            fetched += 1
            if not page_html:
                continue
            page_explicit, page_bases = extract_api_candidates(page_html)
            explicit.extend(page_explicit)
            bases.extend(page_bases)
            if page_explicit or page_bases:
                break

    return explicit, bases


def choose_endpoint(explicit, bases):
    """优先使用页面里明确的 /provide/vod，其次使用 api_url 配置推导。"""
    unique = {}
    for item in explicit:
        key = (item["host"].lower(), item["prefix"])
        if key not in unique or item["score"] > unique[key]["score"]:
            unique[key] = item
    candidates = sorted(unique.values(), key=lambda item: -item["score"])

    if len(candidates) > 1:
        # 有多个接口时探测一下，优先主接口，避免选到失效备用线
        for item in candidates:
            if probe_endpoint(item["url"]):
                return item["url"]
    if candidates:
        return candidates[0]["url"]

    base_list, seen = [], set()
    for base in bases:
        if base in seen:
            continue
        seen.add(base)
        base_list.append(base)

    for base in base_list:
        endpoints = endpoints_from_base(base)
        for endpoint in endpoints:
            if probe_endpoint(endpoint):
                return endpoint
    if base_list:
        return endpoints_from_base(base_list[0])[0]

    return None


# ---------------------------------------------------------------------------
# 单站点处理
# ---------------------------------------------------------------------------
def process(card):
    """处理单个站点，返回 (名称, 接口地址, 状态, 目标站)。"""
    name = card.get("name") or ""
    detail_url = card.get("detail")
    go_url = card.get("go")
    target = None

    # 1. 二级详情页
    if detail_url:
        final_detail, detail_html = fetch(detail_url, referer=SITE_BASE)
        if detail_html:
            detail_name, detail_go, detail_target = parse_detail(detail_html)
            if detail_name:
                name = detail_name
            if detail_go:
                go_url = detail_go
            if detail_target:
                target = detail_target
        else:
            print(f"      ! 详情页失败: {detail_url}")

    # 2. 链接直达 -> 跳转页 -> 目标站
    if go_url:
        resolved = resolve_go(go_url)
        if resolved:
            target = resolved

    if not target:
        return (name, None, "no_target", None)

    # 3. 目标站首页 / 采集帮助 / 配置 JS
    explicit, bases = discover_api(target, go_url or detail_url or SITE_BASE)
    endpoint = choose_endpoint(explicit, bases)

    if not endpoint:
        return (name, None, "no_api", target)

    if FORCE_PREFIX is not None:
        endpoint = re.sub(
            r"^(https?://[^/]+).*?(/provide/vod/at/xml/)$",
            lambda m: m.group(1).rstrip("/") + FORCE_PREFIX + m.group(2),
            endpoint,
        )

    return (name, endpoint, "ok", target)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_OUT

    cards = []
    print("[*] 抓取导航页:", flush=True)
    for list_url in LIST_URLS:
        final_url, page_html = fetch(list_url, referer=SITE_BASE)
        if not page_html:
            print(f"    [!] 抓取失败: {list_url}")
            continue
        site_cards = parse_listing(page_html)
        print(f"    - {final_url}: {len(site_cards)} 个站点")
        cards.extend(site_cards)

    # 同一站点可能同时出现在两个栏目，按详情页去重
    seen_cards, unique_cards = set(), []
    for card in cards:
        key = card.get("detail") or card.get("go") or card.get("name")
        if key in seen_cards:
            continue
        seen_cards.add(key)
        unique_cards.append(card)

    print(f"[*] 共需处理 {len(unique_cards)} 个站点", flush=True)

    results = [None] * len(unique_cards)
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        future_map = {
            pool.submit(process, card): index
            for index, card in enumerate(unique_cards)
        }
        done = 0
        for future in cf.as_completed(future_map):
            index = future_map[future]
            done += 1
            name, endpoint, status, target = future.result()
            results[index] = (name, endpoint, status, target)
            if status == "ok":
                print(
                    f"    [{done}/{len(unique_cards)}] OK       {name} -> {endpoint}",
                    flush=True,
                )
            else:
                print(
                    f"    [{done}/{len(unique_cards)}] {status:9s} "
                    f"{name} ({target or '无目标站'})",
                    flush=True,
                )

    # 按接口地址去重，保持导航页顺序
    seen_endpoints, lines = set(), []
    for item in results:
        if not item:
            continue
        name, endpoint, status, _target = item
        if status != "ok" or not endpoint:
            continue
        if endpoint in seen_endpoints:
            continue
        seen_endpoints.add(endpoint)
        safe_name = re.sub(r"[\r\n,]+", " ", name or endpoint).strip()
        lines.append(f"{safe_name},{endpoint}")

    with open(out_path, "w", encoding="utf-8") as file:
        if lines:
            file.write("\n".join(lines) + "\n")

    print(f"[*] 完成，写入 {len(lines)} 行到 {out_path}")


if __name__ == "__main__":
    main()
