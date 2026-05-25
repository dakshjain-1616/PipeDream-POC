"""Local custom tools merged alongside Pipedream's toolset.

Extends the agent beyond linked accounts: web search, URL fetch, Wikipedia
lookup, generic HTTP. Includes a small TTL cache so repeated lookups in a
single conversation are cheap.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

import httpx
from openai import OpenAI


# ───────────────────────── URL safety / SSRF guard ─────────────────────────


def _ip_is_private(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True if an IP address should be blocked for SSRF purposes.

    Handles IPv4-mapped IPv6 (`::ffff:127.0.0.1`), which Python's
    is_loopback/is_private do NOT classify as loopback/private on the v6 wrapper.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_url_safe(url: str) -> tuple[bool, str]:
    """Return (ok, reason). Blocks private/loopback/link-local IPs to prevent SSRF.

    Best-effort: a hostile DNS server could still bind a public name to a private IP
    after this check (TOCTOU/DNS rebinding). For a POC this raises the bar enough.
    Note: callers must ALSO pin follow_redirects=False or use `_safe_http_request`
    to avoid redirect-based bypass.
    """
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False, "invalid url"
    if parsed.scheme not in {"http", "https"}:
        return False, "scheme must be http or https"
    host = parsed.hostname
    if not host:
        return False, "missing host"
    if host.lower() in {"localhost", "ip6-localhost", "ip6-loopback", "metadata.google.internal"}:
        return False, "blocked host"
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False, "dns lookup failed"
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _ip_is_private(ip):
            return False, f"blocked ip range: {ip}"
    return True, ""


def _safe_http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: Any = None,
    json_body: Any = None,
    timeout: float = 15.0,
    max_redirects: int = 3,
) -> httpx.Response:
    """httpx wrapper that revalidates _is_url_safe on every redirect.

    Disables httpx's automatic redirect-following so a public host can't redirect
    us to 169.254.169.254 or 127.0.0.1. Raises httpx.HTTPError on rejected redirect.
    """
    _SENSITIVE_HEADERS = {"authorization", "cookie", "proxy-authorization"}
    current = url
    current_host = (urlparse(current).hostname or "").lower()
    effective_headers = dict(headers) if headers else None
    for _ in range(max_redirects + 1):
        ok, reason = _is_url_safe(current)
        if not ok:
            raise ValueError(f"url rejected on redirect: {reason}")
        r = httpx.request(
            method,
            current,
            headers=effective_headers,
            params=params,
            json=json_body,
            timeout=timeout,
            follow_redirects=False,
        )
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location")
            if not loc:
                # 3xx with no Location is malformed — surface as a real error
                # rather than silently returning the redirect response as if
                # it were a final page.
                raise ValueError(f"redirect {r.status_code} with no Location header from {current}")
            next_url = str(httpx.URL(current).join(loc))
            next_host = (urlparse(next_url).hostname or "").lower()
            # 303 forces GET and drops the body. 301/302 historically downgrade
            # POST→GET (browser/httpx default). 307/308 MUST preserve method and
            # body (RFC 7538). Only clear body when method actually changes.
            if r.status_code == 303 or r.status_code in (301, 302):
                if method.upper() != "GET":
                    method = "GET"
                    params = None
                    json_body = None
            # On cross-host redirect, strip credentials to avoid leaking them
            # to the redirect target (browser / httpx default behavior).
            if effective_headers and next_host != current_host:
                effective_headers = {
                    k: v
                    for k, v in effective_headers.items()
                    if k.lower() not in _SENSITIVE_HEADERS
                }
            current = next_url
            current_host = next_host
            continue
        return r
    raise ValueError(f"too many redirects (>{max_redirects})")

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


# ───────────────────────── tiny TTL cache ─────────────────────────


_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_TTL_DEFAULT = 600  # seconds


def _cache_key(name: str, payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str)
    return f"{name}:{hashlib.sha1(blob.encode()).hexdigest()}"


def _cache_get(key: str) -> Any | None:
    hit = _CACHE.get(key)
    if not hit:
        return None
    expires, value = hit
    if time.time() >= expires:
        _CACHE.pop(key, None)
        return None
    return value


def _cache_set(key: str, value: Any, ttl: int = _CACHE_TTL_DEFAULT) -> None:
    _CACHE[key] = (time.time() + ttl, value)


def cache_stats() -> dict[str, Any]:
    return {"entries": len(_CACHE)}


def cache_clear() -> None:
    _CACHE.clear()


# ───────────────────────── HTML → text ─────────────────────────


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self._chunks.append(text)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "\n".join(self._chunks))


def _strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _to_text(raw: str, content_type: str) -> str:
    if "html" in content_type:
        ext = _TextExtractor()
        try:
            ext.feed(raw)
            return ext.text()
        except Exception:  # noqa: BLE001
            return raw
    return raw


# ───────────────────────── web_search ─────────────────────────


def _tavily_search(query: str, max_results: int) -> list[dict[str, str]]:
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        return []
    r = httpx.post(
        "https://api.tavily.com/search",
        json={
            "api_key": key,
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
        },
        timeout=20.0,
    )
    r.raise_for_status()
    data = r.json()
    return [
        {
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": (item.get("content") or "")[:400],
        }
        for item in (data.get("results") or [])[:max_results]
    ]


_DDG_RESULT_RE = re.compile(
    r'<a\b(?=[^>]*\bclass="result__a")(?=[^>]*\bhref="([^"]+)")[^>]*>(.*?)</a>'
    r'.*?<a\b(?=[^>]*\bclass="result__snippet")[^>]*>(.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)


def _ddg_search(query: str, max_results: int) -> list[dict[str, str]]:
    r = httpx.get(
        "https://html.duckduckgo.com/html/",
        params={"q": query},
        headers={"User-Agent": _UA},
        timeout=15.0,
        follow_redirects=True,
    )
    r.raise_for_status()
    results: list[dict[str, str]] = []
    for m in _DDG_RESULT_RE.finditer(r.text):
        url, title, snippet = m.group(1), m.group(2), m.group(3)
        uddg = re.search(r"uddg=([^&]+)", url)
        if uddg:
            url = unquote(uddg.group(1))
        results.append(
            {
                "title": _strip_tags(title),
                "url": url,
                "snippet": _strip_tags(snippet)[:400],
            }
        )
        if len(results) >= max_results:
            break
    return results


def web_search(args: dict[str, Any]) -> dict[str, Any]:
    query = (args.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}
    max_results = max(1, min(int(args.get("max_results") or 5), 10))

    key = _cache_key("web_search", {"q": query, "n": max_results})
    cached = _cache_get(key)
    if cached:
        return {**cached, "cached": True}

    backend = "tavily" if os.environ.get("TAVILY_API_KEY") else "duckduckgo"
    try:
        results = _tavily_search(query, max_results) if backend == "tavily" else _ddg_search(query, max_results)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{backend} search failed: {e}", "backend": backend}

    out = {"backend": backend, "query": query, "results": results}
    _cache_set(key, out, ttl=900)
    return out


# ───────────────────────── fetch_url ─────────────────────────


def fetch_url(args: dict[str, Any]) -> dict[str, Any]:
    url = (args.get("url") or "").strip()
    if not url:
        return {"error": "url is required"}
    ok, reason = _is_url_safe(url)
    if not ok:
        return {"error": f"url rejected: {reason}"}
    max_chars = max(500, min(int(args.get("max_chars") or 6000), 20000))

    key = _cache_key("fetch_url", {"url": url, "n": max_chars})
    cached = _cache_get(key)
    if cached:
        return {**cached, "cached": True}

    try:
        r = _safe_http_request(
            "GET",
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=15.0,
        )
    except Exception as e:  # noqa: BLE001
        return {"error": f"fetch failed: {e}", "url": url}

    ctype = r.headers.get("content-type", "").lower()
    body = _to_text(r.text or "", ctype)

    # Surface bot-protection / paywall / empty body explicitly so the model can pivot.
    if r.status_code >= 400 or (r.status_code == 200 and not body.strip()):
        return {
            "error": (
                f"got HTTP {r.status_code} with {len(body)} chars of usable text — this "
                "site is likely blocking bots, JS-rendered, or behind auth. Pivot: search "
                "for the same info on a different domain (e.g. wikipedia, github, vendor "
                "docs), or call wikipedia()/web_search() with a more specific query."
            ),
            "url": str(r.url),
            "status": r.status_code,
            "content_type": ctype,
        }

    truncated = len(body) > max_chars
    out = {
        "url": str(r.url),
        "status": r.status_code,
        "content_type": ctype,
        "text": body[:max_chars],
        "truncated": truncated,
    }
    _cache_set(key, out, ttl=600)
    return out


# ───────────────────────── wikipedia ─────────────────────────


def wikipedia(args: dict[str, Any]) -> dict[str, Any]:
    query = (args.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}
    sentences = max(1, min(int(args.get("sentences") or 5), 15))

    key = _cache_key("wikipedia", {"q": query, "s": sentences})
    cached = _cache_get(key)
    if cached:
        return {**cached, "cached": True}

    try:
        sr = httpx.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": 1,
                "format": "json",
            },
            headers={"User-Agent": _UA},
            timeout=15.0,
        )
        sr.raise_for_status()
        hits = sr.json().get("query", {}).get("search", [])
        if not hits:
            return {"query": query, "found": False}
        title = hits[0]["title"]

        er = httpx.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "prop": "extracts",
                "exintro": 1,
                "explaintext": 1,
                "exsentences": sentences,
                "titles": title,
                "format": "json",
                "redirects": 1,
            },
            headers={"User-Agent": _UA},
            timeout=15.0,
        )
        er.raise_for_status()
        pages = er.json().get("query", {}).get("pages", {})
        extract = ""
        page_title = title
        for page in pages.values():
            extract = page.get("extract", "")
            page_title = page.get("title", title)
            break
    except Exception as e:  # noqa: BLE001
        return {"error": f"wikipedia lookup failed: {e}", "query": query}

    out = {
        "query": query,
        "found": True,
        "title": page_title,
        "url": f"https://en.wikipedia.org/wiki/{page_title.replace(' ', '_')}",
        "extract": extract[:3000],
    }
    _cache_set(key, out, ttl=3600)
    return out


# ───────────────────────── http_request ─────────────────────────


def http_request(args: dict[str, Any]) -> dict[str, Any]:
    url = (args.get("url") or "").strip()
    ok, reason = _is_url_safe(url)
    if not ok:
        return {"error": f"url rejected: {reason}"}
    method = (args.get("method") or "GET").upper()
    if method not in {"GET", "POST", "HEAD"}:
        return {"error": f"unsupported method {method!r} (GET/POST/HEAD only)"}
    headers = args.get("headers") or {}
    if not isinstance(headers, dict):
        return {"error": "headers must be an object"}
    json_body = args.get("json")
    params = args.get("params") or None
    max_chars = max(500, min(int(args.get("max_chars") or 6000), 20000))

    merged_headers = {"User-Agent": _UA, **{str(k): str(v) for k, v in headers.items()}}

    try:
        r = _safe_http_request(
            method,
            url,
            params=params,
            headers=merged_headers,
            json_body=json_body,
            timeout=20.0,
        )
    except Exception as e:  # noqa: BLE001
        return {"error": f"request failed: {e}", "url": url}

    ctype = r.headers.get("content-type", "").lower()
    # Try JSON first for json content types
    if "json" in ctype:
        try:
            payload: Any = r.json()
            body_text = json.dumps(payload)
        except Exception:  # noqa: BLE001
            body_text = r.text or ""
    else:
        body_text = _to_text(r.text or "", ctype)

    return {
        "url": str(r.url),
        "method": method,
        "status": r.status_code,
        "content_type": ctype,
        "body": body_text[:max_chars],
        "truncated": len(body_text) > max_chars,
    }


# ───────────────────────── now ─────────────────────────


def now(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "iso_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "unix": int(time.time()),
        "weekday": time.strftime("%A", time.gmtime()),
    }


# ───────────────────────── LLM helper (for summarize/extract) ─────────────────────────


_LLM_HELPER_MODEL = os.environ.get("HELPER_MODEL", "openai/gpt-4o-mini")
_llm_client: OpenAI | None = None


def _llm() -> OpenAI:
    global _llm_client
    if _llm_client is None:
        _llm_client = OpenAI(
            api_key=os.environ["OPENROUTER_API_KEY"],
            base_url="https://openrouter.ai/api/v1",
        )
    return _llm_client


def _llm_complete(system: str, user: str, max_tokens: int = 600) -> str:
    r = _llm().chat.completions.create(
        model=_LLM_HELPER_MODEL,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=0,
    )
    return (r.choices[0].message.content or "").strip()


# ───────────────────────── summarize ─────────────────────────


def summarize(args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text") or ""
    if not text.strip():
        return {"error": "text is required"}
    focus = (args.get("focus") or "the key points").strip()
    max_words = max(20, min(int(args.get("max_words") or 120), 400))

    key = _cache_key("summarize", {"t": text[:500] + str(len(text)), "f": focus, "w": max_words})
    cached = _cache_get(key)
    if cached:
        return {**cached, "cached": True}

    out_text = _llm_complete(
        system=(
            "You compress text. Output plain prose, no preamble, no bullet headers. "
            f"Target length: ~{max_words} words. Focus on: {focus}."
        ),
        user=text[:16000],
        max_tokens=int(max_words * 2.2),
    )
    out = {"summary": out_text, "input_chars": len(text), "focus": focus}
    _cache_set(key, out, ttl=1800)
    return out


# ───────────────────────── extract ─────────────────────────


def extract(args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text") or ""
    instruction = args.get("instruction") or ""
    if not text.strip() or not instruction.strip():
        return {"error": "text and instruction are required"}
    fields = args.get("fields") or []  # optional list of field names

    schema_hint = ""
    if fields:
        schema_hint = (
            "\nReturn a JSON object with EXACTLY these keys: "
            + ", ".join(f'"{f}"' for f in fields)
        )

    raw = _llm_complete(
        system=(
            "You extract structured data from unstructured text. Output ONLY valid JSON "
            "(no code fences, no commentary). If a value is unknown, use null."
            + schema_hint
        ),
        user=f"Instruction: {instruction}\n\nText:\n{text[:14000]}",
        max_tokens=800,
    )
    # try strict JSON; otherwise return raw with a warning
    try:
        return {"data": json.loads(raw)}
    except json.JSONDecodeError:
        cleaned = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        try:
            return {"data": json.loads(cleaned)}
        except json.JSONDecodeError:
            return {"warning": "model returned non-JSON; raw text included", "raw": raw[:1500]}


# ───────────────────────── diff_text ─────────────────────────


def diff_text(args: dict[str, Any]) -> dict[str, Any]:
    old = args.get("old") or ""
    new = args.get("new") or ""
    old_label = args.get("old_label") or "old"
    new_label = args.get("new_label") or "new"
    if not old and not new:
        return {"error": "old and new (at least one non-empty) are required"}
    diff = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        fromfile=str(old_label),
        tofile=str(new_label),
        lineterm="",
        n=3,
    )
    diff_str = "\n".join(diff)
    added = sum(1 for line in diff_str.splitlines() if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff_str.splitlines() if line.startswith("-") and not line.startswith("---"))
    return {"diff": diff_str[:8000], "added_lines": added, "removed_lines": removed}


# ───────────────────────── regex_extract ─────────────────────────


def regex_extract(args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text") or ""
    pattern = args.get("pattern") or ""
    if not text or not pattern:
        return {"error": "text and pattern are required"}
    flags = 0
    if args.get("ignore_case"):
        flags |= re.IGNORECASE
    if args.get("multiline"):
        flags |= re.MULTILINE
    try:
        compiled = re.compile(pattern, flags)
    except re.error as e:
        return {"error": f"invalid regex: {e}"}

    matches: list[Any] = []
    for m in compiled.finditer(text):
        if m.groupdict():
            matches.append(m.groupdict())
        elif m.groups():
            matches.append(list(m.groups()))
        else:
            matches.append(m.group(0))
        if len(matches) >= 100:
            break
    return {"count": len(matches), "matches": matches}


# ───────────────────────── calculator ─────────────────────────


_SAFE_CALC_RE = re.compile(r"^[\s\d\.\+\-\*\/\(\)%]+$")
_CALC_MAX_LEN = 200


def calculator(args: dict[str, Any]) -> dict[str, Any]:
    expr = (args.get("expression") or "").strip()
    if not expr:
        return {"error": "expression is required"}
    if len(expr) > _CALC_MAX_LEN:
        return {"error": f"expression too long (>{_CALC_MAX_LEN} chars)"}
    if not _SAFE_CALC_RE.match(expr):
        return {"error": "only digits and + - * / ( ) % . whitespace are allowed"}
    # `**` is two adjacent `*` chars that the regex permits, but Python evaluates
    # it as exponentiation — `9**9**9` would burn CPU/RAM. Forbid explicitly.
    if "**" in expr:
        return {"error": "exponentiation (**) is not allowed"}
    try:
        value = eval(expr, {"__builtins__": {}}, {})  # noqa: S307 — sandboxed
    except Exception as e:  # noqa: BLE001
        return {"error": f"eval failed: {e}"}
    return {"expression": expr, "value": value}


# ───────────────────────── markdown_table ─────────────────────────


def markdown_table(args: dict[str, Any]) -> dict[str, Any]:
    rows = args.get("rows")
    if not isinstance(rows, list) or not rows:
        return {"error": "rows must be a non-empty list"}
    columns = args.get("columns")
    if columns is None:
        # union of keys, preserving first-seen order
        seen: dict[str, None] = {}
        for r in rows:
            if isinstance(r, dict):
                for k in r.keys():
                    seen.setdefault(k, None)
        columns = list(seen.keys())
    if not columns:
        return {"error": "could not determine columns"}

    def _cell(v: Any) -> str:
        if v is None:
            return ""
        s = str(v).replace("|", "\\|").replace("\n", " ")
        return s[:120]

    header = "| " + " | ".join(columns) + " |"
    sep = "| " + " | ".join("---" for _ in columns) + " |"
    body = [
        "| " + " | ".join(_cell((r or {}).get(c) if isinstance(r, dict) else r) for c in columns) + " |"
        for r in rows
    ]
    return {"markdown": "\n".join([header, sep, *body])}


# ───────────────────────── share_drive_file ─────────────────────────


def share_drive_file(args: dict[str, Any]) -> dict[str, Any]:
    """Share a Google Drive file with a recipient.

    Uses the Google Drive API v3 permissions endpoint directly. Requires a
    `GOOGLE_DRIVE_TOKEN` env var (a valid OAuth access token with the
    drive.file scope). When Drive is linked through Pipedream, prefer the
    Pipedream drive_* tools — this is the fallback for direct calls.
    """
    file_id = (args.get("file_id") or "").strip()
    email = (args.get("email") or "").strip()
    role = (args.get("role") or "reader").strip()
    notify = bool(args.get("notify", False))
    if not file_id or not email:
        return {"error": "file_id and email are required"}
    if role not in {"reader", "commenter", "writer"}:
        return {"error": "role must be reader, commenter, or writer"}

    token = os.environ.get("GOOGLE_DRIVE_TOKEN")
    if not token:
        return {
            "error": (
                "GOOGLE_DRIVE_TOKEN not set. Either set a valid Google OAuth token in env, "
                "or — preferred — connect Google Drive via Pipedream and call the matching "
                "Pipedream drive_* share tool from the toolset."
            )
        }

    try:
        r = httpx.post(
            f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            params={"sendNotificationEmail": "true" if notify else "false"},
            json={"type": "user", "role": role, "emailAddress": email},
            timeout=20.0,
        )
    except Exception as e:  # noqa: BLE001
        return {"error": f"drive api request failed: {e}"}

    if r.status_code >= 400:
        return {"error": f"drive api {r.status_code}: {r.text[:400]}"}
    return {"ok": True, "file_id": file_id, "email": email, "role": role, "permission": r.json()}




# ───────────────────────── ops/docs tools ─────────────────────────

_WORKSPACE_ROOT = Path(os.environ.get("PIPEDREAM_WORKSPACE_ROOT") or os.environ.get("STACKONE_WORKSPACE_ROOT") or str(Path(__file__).resolve().parent)).resolve()
# Allow only side-effect-free informational commands. File reading is routed
# through filesystem_read so the workspace boundary and dotfile rules apply
# uniformly. `find`/`rg` are excluded: `find -exec` is RCE and `rg --pre` runs
# a preprocessor binary on every match.
_ALLOWED_SHELL_PREFIXES = {"ls", "pwd", "wc", "echo", "date", "uname"}


_SENSITIVE_PATH_PARTS = {
    ".env", ".env.local", ".env.production", ".env.development",
    ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc", ".docker",
}


def _resolve_workspace_path(path: str) -> tuple[Path | None, str | None]:
    """Resolve a path inside _WORKSPACE_ROOT. Rejects:
    - empty paths
    - paths escaping the workspace root
    - secret-bearing components (.env, .ssh, .aws, etc.)
    - paths whose chain inside the workspace crosses a symlink
    """
    if not path:
        return None, "path is required"
    raw = Path(path) if Path(path).is_absolute() else (_WORKSPACE_ROOT / path)
    candidate = raw.resolve()
    try:
        rel = candidate.relative_to(_WORKSPACE_ROOT)
    except ValueError:
        return None, "path escapes workspace root"
    # Walk symlinks within the workspace only (stop at _WORKSPACE_ROOT).
    # Walking past the workspace would falsely reject everything on systems
    # where /home or /Users is itself a symlink (NFS, containers).
    p = raw
    while True:
        if p.is_symlink():
            return None, "symlinks are not allowed"
        if p == _WORKSPACE_ROOT or p == p.parent:
            break
        p = p.parent
    for part in rel.parts:
        if part.lower() in _SENSITIVE_PATH_PARTS or part.startswith(".env"):
            return None, f"path contains sensitive component: {part}"
    return candidate, None


def filesystem_read(args: dict[str, Any]) -> dict[str, Any]:
    path = (args.get("path") or "").strip()
    max_chars = max(200, min(int(args.get("max_chars") or 8000), 50000))
    pth, err = _resolve_workspace_path(path)
    if err:
        return {"error": err}
    if pth is None or not pth.exists() or not pth.is_file():
        return {"error": "file not found", "path": path}
    try:
        text = pth.read_text(errors="replace")
    except Exception as e:  # noqa: BLE001
        return {"error": f"read failed: {e}", "path": path}
    return {
        "path": str(pth),
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
        "size": len(text),
    }


def filesystem_write(args: dict[str, Any]) -> dict[str, Any]:
    path = (args.get("path") or "").strip()
    content = args.get("content")
    mode = (args.get("mode") or "overwrite").strip().lower()
    if content is None:
        return {"error": "content is required"}
    if mode not in {"overwrite", "append", "create"}:
        return {"error": "mode must be overwrite, append, or create"}
    pth, err = _resolve_workspace_path(path)
    if err:
        return {"error": err}
    if pth is None:
        return {"error": "invalid path"}
    # Writes are stricter than reads: block ANY dotfile component (.github/,
    # .git/, .vscode/, .gitignore, etc.). Original behavior; reads stay permissive
    # so the model can inspect .github/workflows/ without being able to mutate them.
    rel = pth.relative_to(_WORKSPACE_ROOT)
    if any(part.startswith(".") for part in rel.parts):
        return {"error": "writing hidden / dotfile paths is not allowed"}
    pth.parent.mkdir(parents=True, exist_ok=True)
    try:
        if mode == "create" and pth.exists():
            return {"error": "file already exists", "path": str(pth)}
        if mode == "append":
            with pth.open("a", encoding="utf-8") as f:
                f.write(str(content))
        else:
            pth.write_text(str(content), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {"error": f"write failed: {e}", "path": str(pth)}
    return {"ok": True, "path": str(pth), "mode": mode, "chars_written": len(str(content))}


def shell_exec_safe(args: dict[str, Any]) -> dict[str, Any]:
    command = (args.get("command") or "").strip()
    timeout_s = max(1, min(int(args.get("timeout_s") or 15), 60))
    if not command:
        return {"error": "command is required"}
    # Forbid any character that could imply shell meta / command chaining.
    if any(ch in command for ch in ["|", "&", ">", "<", "$(", "`", ";", "\n", "\r", "*", "?", "~"]):
        return {"error": "shell metacharacters are not allowed"}
    parts = command.split()
    if not parts:
        return {"error": "empty command"}
    if parts[0] not in _ALLOWED_SHELL_PREFIXES:
        return {"error": f"command prefix '{parts[0]}' is not allowed"}
    # Commands that touch the filesystem must have every non-flag positional arg
    # resolve inside the workspace. echo/date/uname/pwd take no paths so we skip.
    _PATH_TAKING = {"ls", "wc"}
    if parts[0] in _PATH_TAKING:
        for arg in parts[1:]:
            if arg.startswith("-"):
                continue
            pth, err = _resolve_workspace_path(arg)
            if err is not None or pth is None:
                return {"error": f"argument '{arg}' rejected: {err or 'invalid path'}"}
    # Bound subprocess output in memory — capture_output=True buffers the full
    # pipe, so an allowed command like `ls -R` against a deep tree could OOM
    # the worker. Use non-blocking byte reads with a hard byte cap per stream.
    import fcntl
    import select

    _MAX_BYTES = 256 * 1024
    try:
        proc = subprocess.Popen(
            parts,
            cwd=str(_WORKSPACE_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )  # binary mode, decode at end
    except Exception as e:  # noqa: BLE001
        return {"error": f"exec failed: {e}"}

    # `with proc:` ensures stdout/stderr fds are closed on exit (no fd leak
    # across many invocations on a long-running uvicorn worker).
    with proc:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                fl = fcntl.fcntl(pipe.fileno(), fcntl.F_GETFL)
                fcntl.fcntl(pipe.fileno(), fcntl.F_SETFL, fl | os.O_NONBLOCK)

        out_buf = bytearray()
        err_buf = bytearray()
        out_total = 0
        err_total = 0
        timed_out = False
        deadline = time.monotonic() + timeout_s

        def _drain(fd_obj, buf: bytearray, total: int) -> int:
            try:
                chunk = os.read(fd_obj.fileno(), 8192)
            except (BlockingIOError, OSError):
                return total
            if not chunk:
                return total
            total += len(chunk)
            room = _MAX_BYTES - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
            return total

        while proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                ready, _, _ = select.select(
                    [p for p in (proc.stdout, proc.stderr) if p is not None],
                    [], [], min(remaining, 0.5),
                )
            except (OSError, ValueError):
                break
            for r in ready:
                if r is proc.stdout:
                    out_total = _drain(r, out_buf, out_total)
                elif r is proc.stderr:
                    err_total = _drain(r, err_buf, err_total)

        if timed_out:
            # Escalate: SIGTERM first (lets the child clean up), then SIGKILL.
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (subprocess.TimeoutExpired, ProcessLookupError):
                    pass
            except ProcessLookupError:
                pass
        else:
            # Normal-exit cleanup — wait briefly to reap the zombie.
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, ProcessLookupError):
                    pass

        # Final non-blocking drain after process exit.
        for r, is_out in ((proc.stdout, True), (proc.stderr, False)):
            if r is None:
                continue
            while True:
                try:
                    chunk = os.read(r.fileno(), 8192)
                except (BlockingIOError, OSError):
                    break
                if not chunk:
                    break
                if is_out:
                    out_total += len(chunk)
                    room = _MAX_BYTES - len(out_buf)
                    if room > 0:
                        out_buf.extend(chunk[:room])
                else:
                    err_total += len(chunk)
                    room = _MAX_BYTES - len(err_buf)
                    if room > 0:
                        err_buf.extend(chunk[:room])

    out = out_buf.decode("utf-8", errors="replace")[:12000]
    err = err_buf.decode("utf-8", errors="replace")[:6000]
    return {
        "command": command,
        "exit_code": proc.returncode if proc.returncode is not None else -1,
        "stdout": out,
        "stderr": err,
        "truncated": out_total > 12000 or err_total > 6000,
        "timed_out": timed_out,
    }


def _simple_type_ok(value: Any, typ: str) -> bool:
    return {
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "null": value is None,
    }.get(typ, True)


def json_schema_validate(args: dict[str, Any]) -> dict[str, Any]:
    instance = args.get("instance")
    schema = args.get("schema")
    if not isinstance(schema, dict):
        return {"error": "schema must be an object"}
    errors: list[str] = []

    typ = schema.get("type")
    if isinstance(typ, str) and not _simple_type_ok(instance, typ):
        errors.append(f"type mismatch: expected {typ}")

    if isinstance(instance, dict):
        required = schema.get("required") or []
        if isinstance(required, list):
            for k in required:
                if k not in instance:
                    errors.append(f"missing required key: {k}")
        props = schema.get("properties") or {}
        if isinstance(props, dict):
            for k, prop in props.items():
                if k in instance and isinstance(prop, dict) and isinstance(prop.get("type"), str):
                    if not _simple_type_ok(instance[k], prop["type"]):
                        errors.append(f"property {k}: expected {prop['type']}")

    if isinstance(instance, list):
        items = schema.get("items")
        if isinstance(items, dict) and isinstance(items.get("type"), str):
            for i, v in enumerate(instance):
                if not _simple_type_ok(v, items["type"]):
                    errors.append(f"items[{i}]: expected {items['type']}")
                    if len(errors) >= 50:
                        break

    return {"valid": not errors, "errors": errors[:50]}


def html_to_markdown(args: dict[str, Any]) -> dict[str, Any]:
    raw_html = args.get("html") or ""
    if not str(raw_html).strip():
        return {"error": "html is required"}
    max_chars = max(300, min(int(args.get("max_chars") or 12000), 50000))
    text = _to_text(str(raw_html), "text/html")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    md = "\n\n".join(lines)
    return {"markdown": md[:max_chars], "truncated": len(md) > max_chars}
def url_metadata(args: dict[str, Any]) -> dict[str, Any]:
    url = (args.get("url") or "").strip()
    ok, reason = _is_url_safe(url)
    if not ok:
        return {"error": f"url rejected: {reason}"}
    parsed = urlparse(url)
    try:
        r = _safe_http_request("HEAD", url, headers={"User-Agent": _UA}, timeout=15.0)
        if r.status_code >= 400 or not r.headers:
            r = _safe_http_request("GET", url, headers={"User-Agent": _UA}, timeout=15.0)
    except Exception as e:  # noqa: BLE001
        return {"error": f"metadata fetch failed: {e}", "url": url}

    return {
        "url": str(r.url),
        "host": parsed.netloc,
        "status": r.status_code,
        "content_type": r.headers.get("content-type", ""),
        "content_length": r.headers.get("content-length"),
        "last_modified": r.headers.get("last-modified"),
        "etag": r.headers.get("etag"),
    }




def json_pretty_print(args: dict[str, Any]) -> dict[str, Any]:
    value = args.get("value")
    indent = max(2, min(int(args.get("indent") or 2), 8))
    sort_keys = bool(args.get("sort_keys", True))
    try:
        pretty = json.dumps(value, indent=indent, sort_keys=sort_keys, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return {"error": f"json serialization failed: {e}"}
    return {"json": pretty, "chars": len(pretty)}


def csv_to_json(args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"error": "text is required"}
    delimiter = (args.get("delimiter") or ",")
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        return {"error": "delimiter must be one character"}
    try:
        rows = list(csv.DictReader(text.splitlines(), delimiter=delimiter))
    except Exception as e:  # noqa: BLE001
        return {"error": f"csv parse failed: {e}"}
    max_rows = max(1, min(int(args.get("max_rows") or 500), 5000))
    return {"rows": rows[:max_rows], "row_count": len(rows), "truncated": len(rows) > max_rows}


def json_path_extract(args: dict[str, Any]) -> dict[str, Any]:
    value = args.get("value")
    path = (args.get("path") or "").strip()
    if not path:
        return {"error": "path is required"}
    cur = value
    parts = [p for p in path.strip(".").split(".") if p]
    try:
        for part in parts:
            if isinstance(cur, list):
                idx = int(part)
                cur = cur[idx]
            elif isinstance(cur, dict):
                cur = cur[part]
            else:
                return {"error": f"path stopped at non-container segment: {part}"}
    except (KeyError, IndexError, ValueError, TypeError) as e:
        return {"error": f"path resolution failed at '{part}': {e}"}
    return {"value": cur, "path": path}


def regex_find_all(args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text") or ""
    pattern = args.get("pattern") or ""
    if not text or not pattern:
        return {"error": "text and pattern are required"}
    flags = 0
    if args.get("ignore_case"):
        flags |= re.IGNORECASE
    if args.get("multiline"):
        flags |= re.MULTILINE
    try:
        compiled = re.compile(pattern, flags)
    except re.error as e:
        return {"error": f"invalid regex: {e}"}
    max_matches = max(1, min(int(args.get("max_matches") or 200), 2000))
    matches = [m.group(0) for m in compiled.finditer(text)]
    return {"matches": matches[:max_matches], "count": len(matches), "truncated": len(matches) > max_matches}


def text_diff_unified(args: dict[str, Any]) -> dict[str, Any]:
    return diff_text(args)


def repo_tree_snapshot(args: dict[str, Any]) -> dict[str, Any]:
    root = (args.get("path") or ".").strip()
    max_entries = max(1, min(int(args.get("max_entries") or 500), 5000))
    pth, err = _resolve_workspace_path(root)
    if err:
        return {"error": err}
    if pth is None or not pth.exists() or not pth.is_dir():
        return {"error": "directory not found", "path": root}
    entries = []
    for sub in sorted(pth.rglob("*")):
        try:
            rel = sub.relative_to(_WORKSPACE_ROOT)
        except ValueError:
            continue
        kind = "dir" if sub.is_dir() else "file"
        entries.append({"path": str(rel), "type": kind})
        if len(entries) >= max_entries:
            break
    return {"root": str(pth.relative_to(_WORKSPACE_ROOT)), "entries": entries, "truncated": len(entries) >= max_entries}


def file_stats_summary(args: dict[str, Any]) -> dict[str, Any]:
    path = (args.get("path") or "").strip()
    pth, err = _resolve_workspace_path(path)
    if err:
        return {"error": err}
    if pth is None or not pth.exists() or not pth.is_file():
        return {"error": "file not found", "path": path}
    st = pth.stat()
    try:
        text = pth.read_text(errors="replace")
        lines = text.count("\n") + (1 if text else 0)
    except Exception:
        text = ""
        lines = 0
    return {
        "path": str(pth),
        "size_bytes": st.st_size,
        "modified_unix": int(st.st_mtime),
        "line_count": lines,
        "sha1": hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest() if text else None,
    }


def _is_write_path_blocked(pth: Path) -> bool:
    rel = pth.relative_to(_WORKSPACE_ROOT)
    return any(part.startswith(".") for part in rel.parts)


def filesystem_copy(args: dict[str, Any]) -> dict[str, Any]:
    src = (args.get("src") or "").strip()
    dst = (args.get("dst") or "").strip()
    if not src or not dst:
        return {"error": "src and dst are required"}
    src_p, src_err = _resolve_workspace_path(src)
    if src_err:
        return {"error": f"src: {src_err}"}
    dst_p, dst_err = _resolve_workspace_path(dst)
    if dst_err:
        return {"error": f"dst: {dst_err}"}
    if src_p is None or not src_p.exists() or not src_p.is_file():
        return {"error": "src file not found"}
    if dst_p is None:
        return {"error": "invalid dst path"}
    if _is_write_path_blocked(dst_p):
        return {"error": "writing hidden / dotfile paths is not allowed"}
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_p, dst_p)
    return {"ok": True, "src": str(src_p), "dst": str(dst_p)}


def filesystem_move(args: dict[str, Any]) -> dict[str, Any]:
    src = (args.get("src") or "").strip()
    dst = (args.get("dst") or "").strip()
    if not src or not dst:
        return {"error": "src and dst are required"}
    src_p, src_err = _resolve_workspace_path(src)
    if src_err:
        return {"error": f"src: {src_err}"}
    dst_p, dst_err = _resolve_workspace_path(dst)
    if dst_err:
        return {"error": f"dst: {dst_err}"}
    if src_p is None or not src_p.exists() or not src_p.is_file():
        return {"error": "src file not found"}
    if dst_p is None:
        return {"error": "invalid dst path"}
    if _is_write_path_blocked(src_p) or _is_write_path_blocked(dst_p):
        return {"error": "moving hidden / dotfile paths is not allowed"}
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    src_p.rename(dst_p)
    return {"ok": True, "src": str(src_p), "dst": str(dst_p)}


def filesystem_delete_safe(args: dict[str, Any]) -> dict[str, Any]:
    path = (args.get("path") or "").strip()
    pth, err = _resolve_workspace_path(path)
    if err:
        return {"error": err}
    if pth is None or not pth.exists() or not pth.is_file():
        return {"error": "file not found", "path": path}
    if _is_write_path_blocked(pth):
        return {"error": "deleting hidden / dotfile paths is not allowed"}
    size = pth.stat().st_size
    pth.unlink()
    return {"ok": True, "path": str(pth), "deleted_bytes": size}


def batch_file_replace(args: dict[str, Any]) -> dict[str, Any]:
    path = (args.get("path") or "").strip()
    pattern = args.get("pattern")
    replacement = args.get("replacement")
    if not path:
        return {"error": "path is required"}
    if pattern is None or replacement is None:
        return {"error": "pattern and replacement are required"}
    pth, err = _resolve_workspace_path(path)
    if err:
        return {"error": err}
    if pth is None or not pth.exists() or not pth.is_file():
        return {"error": "file not found", "path": path}
    if _is_write_path_blocked(pth):
        return {"error": "writing hidden / dotfile paths is not allowed"}
    text = pth.read_text(errors="replace")
    new = text.replace(str(pattern), str(replacement))
    count = text.count(str(pattern))
    pth.write_text(new, encoding="utf-8")
    return {"ok": True, "path": str(pth), "replacements": count}


# ───────────────────────── OpenAI tool schemas ─────────────────────────


WEB_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the public web. Use for facts NOT in the user's connected accounts: "
            "library versions, error lookups, API references, current events. Returns "
            "[{title, url, snippet}]. Always follow up with fetch_url or wikipedia "
            "before quoting numbers/commands. Results are cached for 15 minutes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "max_results": {"type": "integer", "default": 5, "description": "1-10"},
            },
            "required": ["query"],
        },
    },
}

FETCH_URL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": (
            "GET an HTTP(S) URL and return readable text (HTML stripped). Use after "
            "web_search to read the actual page. If you get an error about bot blocking "
            "or 403/empty body, pivot — try wikipedia() or search a different domain. "
            "Cached for 10 minutes per URL."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full URL (http(s)://)."},
                "max_chars": {"type": "integer", "default": 6000, "description": "500-20000"},
            },
            "required": ["url"],
        },
    },
}

WIKIPEDIA_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "wikipedia",
        "description": (
            "Look up a concept on Wikipedia. Returns the article intro. Preferred over "
            "web_search+fetch_url for stable definitional/historical knowledge (people, "
            "places, languages, frameworks, companies). Cached for 1 hour."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Subject to look up."},
                "sentences": {"type": "integer", "default": 5, "description": "1-15"},
            },
            "required": ["query"],
        },
    },
}

HTTP_REQUEST_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "http_request",
        "description": (
            "Make a generic HTTP request (GET/POST/HEAD). Use for REST APIs, JSON "
            "endpoints, or when you need to pass headers/params/body. Prefer fetch_url "
            "for plain page reads."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "POST", "HEAD"], "default": "GET"},
                "headers": {"type": "object", "description": "Header name → value."},
                "params": {"type": "object", "description": "Query string params."},
                "json": {"description": "JSON body (any shape) for POST."},
                "max_chars": {"type": "integer", "default": 6000},
            },
            "required": ["url"],
        },
    },
}

NOW_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "now",
        "description": "Current UTC time. Use for date-relative queries (e.g. 'PRs from last week').",
        "parameters": {"type": "object", "properties": {}},
    },
}

SUMMARIZE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "summarize",
        "description": (
            "Compress long text (docs page, file content, search results) into a focused "
            "summary using a small LLM. Use when a previous tool returned content that's too "
            "big to reason about directly. Cached for 30 minutes per (text, focus)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "focus": {"type": "string", "description": "What to emphasize (e.g. 'version numbers', 'breaking changes')."},
                "max_words": {"type": "integer", "default": 120},
            },
            "required": ["text"],
        },
    },
}

EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "extract",
        "description": (
            "Extract STRUCTURED JSON from unstructured text via LLM. Provide an instruction "
            "and optionally a list of `fields` you want as keys. Use after fetch_url/wikipedia "
            "when you need specific facts (versions, dates, names, URLs) rather than prose."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "instruction": {"type": "string", "description": "What to extract."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Optional list of JSON keys."},
            },
            "required": ["text", "instruction"],
        },
    },
}

DIFF_TEXT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "diff_text",
        "description": (
            "Compute a unified diff between two text blobs. Use to compare two versions of "
            "a README, config, or doc before raising a PR. Returns the diff plus +/- line counts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "old": {"type": "string"},
                "new": {"type": "string"},
                "old_label": {"type": "string", "default": "old"},
                "new_label": {"type": "string", "default": "new"},
            },
            "required": ["old", "new"],
        },
    },
}

REGEX_EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "regex_extract",
        "description": (
            "Run a Python regex against text and return matches. Faster and cheaper than "
            "calling extract() when the pattern is well-defined (version strings, URLs, "
            "issue numbers, emails). Use named groups for structured output."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "pattern": {"type": "string"},
                "ignore_case": {"type": "boolean", "default": False},
                "multiline": {"type": "boolean", "default": False},
            },
            "required": ["text", "pattern"],
        },
    },
}

CALCULATOR_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "calculator",
        "description": (
            "Evaluate a basic arithmetic expression (+, -, *, /, %, parentheses, decimals). "
            "Use for any numerical computation — never do math in your head."
        ),
        "parameters": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
        },
    },
}

MARKDOWN_TABLE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "markdown_table",
        "description": (
            "Format a list of objects (rows) as a markdown table. Use in final answers when "
            "presenting structured data (repo lists, PR queues, etc.) — easier to read than "
            "prose."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rows": {"type": "array", "items": {"type": "object"}},
                "columns": {"type": "array", "items": {"type": "string"}, "description": "Optional column order."},
            },
            "required": ["rows"],
        },
    },
}

SHARE_DRIVE_FILE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "share_drive_file",
        "description": (
            "Share a Google Drive file with a user by email. Requires GOOGLE_DRIVE_TOKEN "
            "env var OR — preferred when Drive is linked through Pipedream — use the "
            "matching `drive_*` Pipedream tool from the toolset instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string"},
                "email": {"type": "string"},
                "role": {"type": "string", "enum": ["reader", "commenter", "writer"], "default": "reader"},
                "notify": {"type": "boolean", "default": False},
            },
            "required": ["file_id", "email"],
        },
    },
}




FILESYSTEM_READ_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "filesystem_read",
        "description": "Read a text file from the workspace. Use for repo docs/config/code inspection.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_chars": {"type": "integer", "default": 8000},
            },
            "required": ["path"],
        },
    },
}

FILESYSTEM_WRITE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "filesystem_write",
        "description": "Write text content to a workspace file with guarded modes.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["overwrite", "append", "create"], "default": "overwrite"},
            },
            "required": ["path", "content"],
        },
    },
}

SHELL_EXEC_SAFE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "shell_exec_safe",
        "description": "Run a safe allowlisted shell command in workspace for diagnostics.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "integer", "default": 15},
            },
            "required": ["command"],
        },
    },
}

JSON_SCHEMA_VALIDATE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "json_schema_validate",
        "description": "Validate JSON-like data against a lightweight JSON schema subset.",
        "parameters": {
            "type": "object",
            "properties": {
                "instance": {},
                "schema": {"type": "object"},
            },
            "required": ["instance", "schema"],
        },
    },
}

HTML_TO_MARKDOWN_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "html_to_markdown",
        "description": "Convert HTML into markdown-like readable text.",
        "parameters": {
            "type": "object",
            "properties": {
                "html": {"type": "string"},
                "max_chars": {"type": "integer", "default": 12000},
            },
            "required": ["html"],
        },
    },
}

URL_METADATA_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "url_metadata",
        "description": "Fetch lightweight metadata for a URL (status, content-type, etag, last-modified).",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
}



JSON_PRETTY_PRINT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "json_pretty_print",
        "description": "Render JSON-compatible input as pretty printed text.",
        "parameters": {"type": "object", "properties": {"value": {}, "indent": {"type": "integer", "default": 2}, "sort_keys": {"type": "boolean", "default": True}}},
    },
}

CSV_TO_JSON_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "csv_to_json",
        "description": "Parse CSV text into JSON rows.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}, "delimiter": {"type": "string", "default": ","}, "max_rows": {"type": "integer", "default": 500}}, "required": ["text"]},
    },
}

JSON_PATH_EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "json_path_extract",
        "description": "Extract a nested value using dot/index path syntax like 'a.b.0.id'.",
        "parameters": {"type": "object", "properties": {"value": {}, "path": {"type": "string"}}, "required": ["value", "path"]},
    },
}

REGEX_FIND_ALL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "regex_find_all",
        "description": "Return all regex full matches from text.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}, "pattern": {"type": "string"}, "ignore_case": {"type": "boolean", "default": False}, "multiline": {"type": "boolean", "default": False}, "max_matches": {"type": "integer", "default": 200}}, "required": ["text", "pattern"]},
    },
}

TEXT_DIFF_UNIFIED_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "text_diff_unified",
        "description": "Alias of diff_text for unified diff output.",
        "parameters": {"type": "object", "properties": {"old": {"type": "string"}, "new": {"type": "string"}, "old_label": {"type": "string"}, "new_label": {"type": "string"}}, "required": ["old", "new"]},
    },
}

REPO_TREE_SNAPSHOT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "repo_tree_snapshot",
        "description": "List workspace tree entries from a directory root.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "default": "."}, "max_entries": {"type": "integer", "default": 500}}},
    },
}

FILE_STATS_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "file_stats_summary",
        "description": "Return file size, mtime, line count, and sha1 summary.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
}

FILESYSTEM_COPY_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "filesystem_copy",
        "description": "Copy one workspace file to another workspace path.",
        "parameters": {"type": "object", "properties": {"src": {"type": "string"}, "dst": {"type": "string"}}, "required": ["src", "dst"]},
    },
}

FILESYSTEM_MOVE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "filesystem_move",
        "description": "Move or rename one workspace file.",
        "parameters": {"type": "object", "properties": {"src": {"type": "string"}, "dst": {"type": "string"}}, "required": ["src", "dst"]},
    },
}

FILESYSTEM_DELETE_SAFE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "filesystem_delete_safe",
        "description": "Delete a workspace file with hidden-path safety guards.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
}

BATCH_FILE_REPLACE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "batch_file_replace",
        "description": "Replace all plain-text occurrences of a pattern in a workspace file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "pattern": {"type": "string"}, "replacement": {"type": "string"}}, "required": ["path", "pattern", "replacement"]},
    },
}


LOCAL_TOOLS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "web_search": web_search,
    "fetch_url": fetch_url,
    "wikipedia": wikipedia,
    "http_request": http_request,
    "now": now,
    "summarize": summarize,
    "extract": extract,
    "diff_text": diff_text,
    "regex_extract": regex_extract,
    "calculator": calculator,
    "markdown_table": markdown_table,
    "share_drive_file": share_drive_file,
    "filesystem_read": filesystem_read,
    "filesystem_write": filesystem_write,
    "shell_exec_safe": shell_exec_safe,
    "json_schema_validate": json_schema_validate,
    "html_to_markdown": html_to_markdown,
    "url_metadata": url_metadata,
    "json_pretty_print": json_pretty_print,
    "csv_to_json": csv_to_json,
    "json_path_extract": json_path_extract,
    "regex_find_all": regex_find_all,
    "text_diff_unified": text_diff_unified,
    "repo_tree_snapshot": repo_tree_snapshot,
    "file_stats_summary": file_stats_summary,
    "filesystem_copy": filesystem_copy,
    "filesystem_move": filesystem_move,
    "filesystem_delete_safe": filesystem_delete_safe,
    "batch_file_replace": batch_file_replace,
}

LOCAL_SCHEMAS: list[dict[str, Any]] = [
    WEB_SEARCH_SCHEMA,
    FETCH_URL_SCHEMA,
    WIKIPEDIA_SCHEMA,
    HTTP_REQUEST_SCHEMA,
    NOW_SCHEMA,
    SUMMARIZE_SCHEMA,
    EXTRACT_SCHEMA,
    DIFF_TEXT_SCHEMA,
    REGEX_EXTRACT_SCHEMA,
    CALCULATOR_SCHEMA,
    MARKDOWN_TABLE_SCHEMA,
    SHARE_DRIVE_FILE_SCHEMA,
    FILESYSTEM_READ_SCHEMA,
    FILESYSTEM_WRITE_SCHEMA,
    SHELL_EXEC_SAFE_SCHEMA,
    JSON_SCHEMA_VALIDATE_SCHEMA,
    HTML_TO_MARKDOWN_SCHEMA,
    URL_METADATA_SCHEMA,
    JSON_PRETTY_PRINT_SCHEMA,
    CSV_TO_JSON_SCHEMA,
    JSON_PATH_EXTRACT_SCHEMA,
    REGEX_FIND_ALL_SCHEMA,
    TEXT_DIFF_UNIFIED_SCHEMA,
    REPO_TREE_SNAPSHOT_SCHEMA,
    FILE_STATS_SUMMARY_SCHEMA,
    FILESYSTEM_COPY_SCHEMA,
    FILESYSTEM_MOVE_SCHEMA,
    FILESYSTEM_DELETE_SAFE_SCHEMA,
    BATCH_FILE_REPLACE_SCHEMA,
]
