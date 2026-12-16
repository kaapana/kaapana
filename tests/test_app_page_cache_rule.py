"""
The browser must ask for every web page the platform builds again on each visit
(Cache-Control: no-cache).

A page names its scripts by content hash. Sent without Cache-Control, a browser reuses
the page for days, asks for scripts that an updated image no longer has, and the page
stays empty until the user clears the browser cache.

nginx configurations are found by content, not from a list, so a page added later is
covered. The test follows nginx's own rules to the location that sends the page, because
an add_header in a location drops those of the blocks around it.
"""

import asyncio
import importlib.util
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Besides hidden folders; pytest's caches hold the configurations written in this file.
SKIPPED_FOLDERS = {"__pycache__", "node_modules", "build", "dist"}
PAGE_FALLBACK = re.compile(
    r"(?:^|[{;])\s*try_files\s[^;]*index\.html[^;]*;", re.MULTILINE
)
# Lines a start script switches on by removing the marker, e.g. "#_SSL_PORT_#listen".
SWITCHED_OFF = re.compile(r"^(\s*)#_[A-Z_]+_#?", re.MULTILINE)
# Blanks and comments match without the group; "${name}" and "\\;" belong to a word.
TOKEN = re.compile(
    r"""\s+|\#[^\n]*|("[^"]*"|'[^']*'|[{};]|(?:\\.|\$\{\w+\}|[^\s{};"'])+)"""
)
COLLABORA_APP = ROOT / "services/applications/collabora/docker/wopi/files/app"


def _files(suffix: str = ""):
    for folder, subfolders, names in os.walk(ROOT):
        subfolders[:] = [
            name
            for name in subfolders
            if not name.startswith(".") and name not in SKIPPED_FOLDERS
        ]
        for name in names:
            path = Path(folder, name)
            if not name.endswith(suffix) or not path.is_file():
                continue
            if path.stat().st_size < 1_000_000:
                yield path, path.read_text(errors="ignore")


def _parse(text: str) -> list:
    """Nested [words, children] entries; children is None for a directive."""
    root = []
    open_blocks, words = [root], []
    for token in TOKEN.findall(SWITCHED_OFF.sub(r"\1", text)):
        if token == "{":
            block = [words, []]
            open_blocks[-1].append(block)
            open_blocks.append(block[1])
            words = []
        elif token == "}":
            open_blocks.pop()
        elif token == ";":
            open_blocks[-1].append([words, None])
            words = []
        elif token:
            words.append(token.strip("\"'"))
    assert len(open_blocks) == 1 and not words, "not a readable nginx configuration"
    return root


def _servers(entries: list, outer: tuple = ()) -> list:
    """Every server block with the blocks around it, outermost first."""
    found = []
    for words, children in entries:
        if children is not None:
            if words == ["server"]:
                found.append((*outer, entries, children))
            else:
                found += _servers(children, (*outer, entries))
    return found


def _locations(server: list) -> list:
    return [(words[1:], block) for words, block in server if words[0] == "location"]


def _location_for(uri: str, locations: list):
    """nginx's choice: exact match, then the longest prefix if it is ^~, then the first
    regular expression, then the longest prefix."""
    prefixes = []
    for matcher, block in locations:
        if matcher[0] == "=" and matcher[1] == uri:
            return block
        if matcher[0] not in ("=", "~", "~*") and uri.startswith(matcher[-1]):
            prefixes.append((len(matcher[-1]), matcher[0] == "^~", block))
    longest = max(prefixes, key=lambda p: p[0], default=None)
    if longest and longest[1]:
        return longest[2]
    for matcher, block in locations:
        if matcher[0] in ("~", "~*"):
            if re.search(matcher[1], uri, re.IGNORECASE if matcher[0] == "~*" else 0):
                return block
    return longest[2] if longest else None


def _is_revalidated(blocks: tuple) -> bool:
    """blocks: outermost first. The innermost one with any add_header counts."""
    for block in reversed(blocks):
        headers = [words[1:] for words, _ in block if words[0] == "add_header"]
        if headers:
            return any(
                name.lower() == "cache-control" and "no-cache" in value
                for name, value, *_ in headers
            )
    return False


def pages_without_the_rule(text: str) -> list[str]:
    missing = []
    fallbacks = 0
    for blocks in _servers(_parse(text)):
        server = blocks[-1]
        locations = _locations(server)
        server_root = any(words[0] == "root" for words, _ in server)
        pages = set()
        for matcher, block in locations:
            for words, _ in block:
                if words[0] == "try_files" and "index.html" in words[-1]:
                    fallbacks += 1
                    pages.add(words[-1].split("?")[0])
                    # The location's own start page, where the fallback is another one.
                    if matcher[0] not in ("=", "~", "~*") and matcher[-1].endswith("/"):
                        pages.add(matcher[-1] + "index.html")
        for page in sorted(pages):
            location = _location_for(page, locations)
            if location is None and not server_root:
                continue  # nothing serves this address, nginx answers 404
            if not _is_revalidated((*blocks, location or [])):
                missing.append(page)
    assert fallbacks == len(PAGE_FALLBACK.findall(SWITCHED_OFF.sub(r"\1", text))), (
        "a try_files with index.html is written in a form this test does not follow "
        "(e.g. outside a location); extend the test"
    )
    return missing


NGINX_CONFIGS = {
    str(path.relative_to(ROOT)): text
    for path, text in _files()
    if path.suffix != ".py" and PAGE_FALLBACK.search(text)
}


def test_the_search_finds_the_configurations():
    """Some are not called nginx.conf; a search that misses them would pass silently."""
    found = " ".join(NGINX_CONFIGS)
    for part in ("base-landing-page", "slim-viewer", "base-desktop", "ohif-viewer"):
        assert part in found


@pytest.mark.parametrize("config", sorted(NGINX_CONFIGS))
def test_nginx_page_is_revalidated(config):
    missing = pages_without_the_rule(NGINX_CONFIGS[config])
    assert not missing, (
        f"{config} sends {', '.join(missing)} without Cache-Control: no-cache. "
        "See services/utils/base-landing-page/files/kaapana_app/nginx.conf."
    )


@pytest.mark.parametrize(
    "config",
    [
        "server { root /app; try_files $uri /index.html; }",
        "server { location / { try_files $uri $uri/index.html =404; } }",
        "location / { try_files $uri /index.html; }",
    ],
)
def test_a_form_the_test_cannot_follow_is_reported(config):
    assert PAGE_FALLBACK.search(config)
    with pytest.raises(AssertionError, match="extend the test"):
        pages_without_the_rule(config)


def test_python_services_do_not_serve_a_page_with_plain_static_files():
    """StaticFiles sends no Cache-Control; a page needs a subclass such as Collabora's
    UiFiles."""
    plain = [
        str(path.relative_to(ROOT))
        for path, text in _files(".py")
        if re.search(r"\bStaticFiles\([^)]*html\s*=\s*True", text)
    ]
    assert not plain


def test_collabora_page_is_revalidated_and_its_scripts_are_not(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "ui_files", COLLABORA_APP / "ui_files.py"
    )
    ui_files = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui_files)
    assert re.search(
        r'app\.mount\("/", UiFiles\([^)]*html=True',
        (COLLABORA_APP / "main.py").read_text(),
    )

    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "index-1a2b.js").write_text("")
    files = ui_files.UiFiles(directory=tmp_path, html=True)

    def get(path, headers=()):
        scope = {"type": "http", "method": "GET", "path": "/", "headers": list(headers)}
        return asyncio.run(files.get_response(path, scope))

    page = get(".")
    assert page.headers["cache-control"] == "no-cache"
    unchanged = get(".", [(b"if-none-match", page.headers["etag"].encode())])
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == "no-cache"
    assert "cache-control" not in get("index-1a2b.js").headers
