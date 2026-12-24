"""Check local Markdown links and heading anchors without external dependencies."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
IGNORED_DIRECTORIES = {
    '.git',
    '.venv',
    '.tmp',
    '.pytest_cache',
    '.review-basetemp',
    'pytest-review-tmp',
}
LINK_PATTERN = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')
HEADING_PATTERN = re.compile(r'^(#{1,6})\s+(.*)$', re.MULTILINE)
FENCE_PATTERN = re.compile(r'```.*?```', re.DOTALL)
INLINE_CODE_PATTERN = re.compile(r'`[^`\n]*`')


def _slug(text: str) -> str:
    """Return the GitHub-style anchor for a heading."""
    text = text.strip().lower()
    text = re.sub(r'[^\w\- ]', '', text)
    return text.replace(' ', '-')


def _headings(text: str) -> set[str]:
    headings: set[str] = set()
    duplicates: dict[str, int] = {}
    for match in HEADING_PATTERN.finditer(text):
        base = _slug(match.group(2))
        count = duplicates.get(base, 0)
        headings.add(base if count == 0 else f'{base}-{count}')
        duplicates[base] = count + 1
    return headings


def _markdown_files() -> list[Path]:
    files = []
    for path in ROOT.rglob('*.md'):
        if any(part in IGNORED_DIRECTORIES for part in path.relative_to(ROOT).parts):
            continue
        files.append(path)
    return sorted(files)


def _target_path(source: Path, target: str) -> Path | None:
    """Resolve a local target, or return None for an external/non-file link."""
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or target.startswith('mailto:'):
        return None
    path_part = unquote(parts.path)
    if not path_part:
        return source
    candidate = Path(path_part)
    if not candidate.is_absolute():
        candidate = source.parent / candidate
    return candidate.resolve()


def check() -> int:
    failures = 0
    files = _markdown_files()
    for source in files:
        raw = source.read_text(encoding='utf-8')
        text = FENCE_PATTERN.sub('', raw)
        text = INLINE_CODE_PATTERN.sub('', text)
        for match in LINK_PATTERN.finditer(text):
            target = match.group(1).strip()
            if target.startswith('<') and target.endswith('>'):
                target = target[1:-1]
            resolved = _target_path(source, target)
            if resolved is None:
                continue
            line = text[:match.start()].count('\n') + 1
            if not resolved.exists():
                print(f'{source.relative_to(ROOT)}:{line}: missing target {target}')
                failures += 1
                continue
            anchor = unquote(urlsplit(target).fragment)
            if anchor and resolved.suffix.lower() == '.md':
                anchors = _headings(resolved.read_text(encoding='utf-8'))
                if _slug(anchor) not in anchors:
                    print(f'{source.relative_to(ROOT)}:{line}: missing anchor {target}')
                    failures += 1
    if failures:
        print(f'{failures} documentation link error(s)')
        return 1
    print(f'Checked {len(files)} Markdown files; all local links and anchors resolve')
    return 0


if __name__ == '__main__':
    sys.exit(check())
