"""Проверки справки из обычной копии репозитория без сети и внешних инструментов."""
from pathlib import Path
import re
import shlex
from urllib.parse import unquote

from app.config import APP_VERSION
from scripts.streamdock_cli import build_parser


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "docs/CLI.md"


def test_project_links_and_wiki_sections():
    # Только публичные справочники. В downloads могут быть личные записи Markdown.
    files = [ROOT / name for name in ("README.md", "AGENTS.md", "CHANGELOG.md", "browser-extension/README.md")]
    files.extend((ROOT / "docs").rglob("*.md"))
    files.extend((ROOT / ".github").glob("*.md"))
    pages = {}
    headings = {}
    for file in files:
        text = re.sub(r"^```.*?^```[ \t]*$", "", file.read_text(encoding="utf-8"), flags=re.M | re.S)
        titles = re.findall(r"^#{1,6}\s+(.+)$", text, re.M)
        slugs = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in titles}
        headings[file] = set(titles) | slugs
        pages[file] = re.sub(r"`[^`\n]*`", "", text)

    links = {file: set() for file in files}
    for page, text in pages.items():
        relative = re.findall(r'\]\(([^)]+)\)|(?:href|src)="([^"]+)"', text)
        targets = [(page.parent, href or src) for href, src in relative]
        for target in re.findall(r"\[\[([^|\]\n]+)(?:\|[^\]\n]+)?\]\]", text):
            path, separator, section = target.partition("#")
            targets.append((ROOT, (path if path.endswith(".md") else path + ".md") + separator + section))
        for base, target in targets:
            if re.match(r"^(?:[a-z]+:|//)", target, re.I):
                continue
            path, _, section = unquote(target).partition("#")
            dest = (base / path).resolve() if path else page
            source = f"{page.relative_to(ROOT)} -> {target}"
            assert dest.is_relative_to(ROOT) and dest.exists(), source
            if section:
                assert section in headings[dest], source
            if dest in pages:
                links[page].add(dest)

    pending = [ROOT / "README.md"]
    seen = set()
    while pending:
        page = pending.pop()
        seen.add(page)
        pending.extend(links[page] - seen)
    assert not (pages.keys() - seen), "Из README недоступны " + str(pages.keys() - seen)


def test_cli_examples_parse_without_running_commands():
    parser = build_parser()
    commands = set()
    for example in re.findall(r"\.\\streamdock\.ps1 ([^`\n]+)", CLI.read_text(encoding="utf-8")):
        if "--help" in example:
            continue
        args = shlex.split(example.replace("ID_ЗАДАЧИ", "example-id").replace("ID_ЗАГРУЗКИ", "example-id"))
        commands.add(parser.parse_args(args).command)
    assert commands == {"serve", "status", "queue", "download", "wait", "resume", "transcribe", "clear", "cancel"}


def test_documented_version_matches_application():
    assert f"version-{APP_VERSION}_beta-" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"StreamDock {APP_VERSION}." in (ROOT / "constraints.txt").read_text(encoding="utf-8").splitlines()[0]
    change = re.search(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    assert change and change[1] == APP_VERSION
