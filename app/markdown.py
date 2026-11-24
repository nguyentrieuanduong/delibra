"""Safe server-side Markdown rendering."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Literal
from urllib.parse import unquote, urlencode, urlsplit

from markupsafe import Markup
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.token import Token

from app.image_view import IMAGE_SUFFIXES
from app.models import Project
from app.storage import ProjectFileSecurityError, project_path_parts
from app.urls import project_url


LinkTarget = Literal["reader", "focus"]
_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_LINE_SUFFIX = re.compile(r"(\.(?:md|markdown)):\d+$", re.IGNORECASE)
_LINK_TARGETS: dict[LinkTarget, tuple[str, str]] = {
    "reader": ("view", "#file-reader"),
    "focus": ("focus", "#focus-dialog-content"),
}


_MARKDOWN = MarkdownIt(
    "gfm-like",
    {
        "html": False,
        "linkify": True,
        "typographer": False,
    },
)


def _render_fence(self, tokens: list[Token], idx: int, options, env) -> str:
    """A ```mermaid fence becomes a marker app.js draws; others render as code."""

    token = tokens[idx]
    words = token.info.split(maxsplit=1)
    if not words or words[0].casefold() != "mermaid":
        return self.fence(tokens, idx, options, env)
    return (
        '<div class="mermaid-diagram" data-mermaid>'
        f'<pre class="mermaid-source">{escapeHtml(token.content)}</pre>'
        "</div>\n"
    )


_MARKDOWN.add_render_rule("fence", _render_fence)


def _project_markdown_path(
    href: str, project: Project, base_dir: str | None = None, *,
    suffixes: frozenset[str] = _MARKDOWN_SUFFIXES,
) -> tuple[str, str] | None:
    raw_path, separator, fragment = href.partition("#")
    raw_path = _LINE_SUFFIX.sub(r"\1", raw_path)
    parsed = urlsplit(raw_path)
    if parsed.scheme or parsed.netloc or parsed.query:
        return None
    decoded = _LINE_SUFFIX.sub(r"\1", unquote(parsed.path))
    candidate = PurePosixPath(decoded)
    if candidate.is_absolute():
        try:
            decoded = Path(decoded).relative_to(Path(project.path)).as_posix()
        except ValueError:
            return None
    elif base_dir is not None:
        # A viewed file's links are relative to its own folder, as in any
        # Markdown viewer; ".." may climb back to the project root, not past it.
        decoded = posixpath.normpath(posixpath.join(base_dir, decoded))
        if decoded == ".." or decoded.startswith("../"):
            return None
    try:
        parts = project_path_parts(decoded)
    except ProjectFileSecurityError:
        return None
    normalized = "/".join(parts)
    if (
        not normalized
        or PurePosixPath(normalized).suffix.casefold() not in suffixes
    ):
        return None
    return normalized, fragment if separator else ""


def _image_urls(project: Project, path: str) -> tuple[str, str]:
    def url(variant: str) -> str:
        return project_url(project.name, f"/files/image?{urlencode({'path': path, 'variant': variant})}")
    return url("preview"), url("full")


def _render_image(self, tokens: list[Token], idx: int, options, env) -> str:
    """A project image shows inline; any other image becomes text or a link, so a
    rendered reply never makes the browser fetch from elsewhere (design 2026-11-24)."""

    token = tokens[idx]
    alt = escapeHtml(self.renderInlineAsText(token.children or [], options, env))
    meta = token.meta or {}
    urls = meta.get("delibra_image")
    if urls is not None:
        preview, full = urls
        image = f'<img src="{escapeHtml(preview)}" alt="{alt}" loading="lazy">'
        if meta.get("delibra_in_link"):
            return image
        return (f'<a class="md-image" href="{escapeHtml(full)}" target="_blank" '
                f'rel="noopener">{image}</a>')
    src = token.attrGet("src") or ""
    label = alt or escapeHtml(src)
    if src.casefold().startswith(("http://", "https://")) and not meta.get("delibra_in_link"):
        return f'<a href="{escapeHtml(src)}" rel="noopener noreferrer">{label}</a>'
    return label


_MARKDOWN.add_render_rule("image", _render_image)


def _mark_images(tokens: list[Token], project: Project | None, base_dir: str | None) -> None:
    for block in tokens:
        depth = 0
        for token in block.children or []:
            if token.type == "link_open":
                depth += 1
            elif token.type == "link_close":
                depth -= 1
            elif token.type == "image":
                token.meta = {**(token.meta or {}), "delibra_in_link": depth > 0}
                src = token.attrGet("src")
                found = (
                    _project_markdown_path(src, project, base_dir, suffixes=IMAGE_SUFFIXES)
                    if project is not None and src else None
                )
                if found is not None:
                    token.meta["delibra_image"] = _image_urls(project, found[0])


def _tokens(tokens: list[Token]) -> Iterator[Token]:
    for token in tokens:
        yield token
        if token.children:
            yield from _tokens(token.children)


def _project_file_url(
    project: Project,
    path: str,
    fragment: str,
    link_target: LinkTarget | None,
) -> tuple[str, str | None]:
    endpoint, target = (
        _LINK_TARGETS[link_target]
        if link_target is not None
        else ("view", None)
    )
    url = project_url(
        project.name,
        f"/files/{endpoint}?{urlencode({'path': path})}",
    )
    if fragment:
        url = f"{url}#{fragment}"
    return url, target


def render_markdown(
    source: str | None,
    project: Project | None = None,
    link_target: LinkTarget | None = None,
    base_dir: str | None = None,
) -> Markup:
    """Render safe Markdown and route owned Markdown links to the file reader.

    ``base_dir`` is the project-relative folder of the file being shown;
    relative links resolve from it. None resolves from the project root.
    """

    if link_target is not None and link_target not in _LINK_TARGETS:
        raise ValueError("Markdown link target is invalid")
    tokens = _MARKDOWN.parse(source or "")
    _mark_images(tokens, project, base_dir)
    if project is not None:
        for token in _tokens(tokens):
            if token.type != "link_open":
                continue
            href = token.attrGet("href")
            linked = _project_markdown_path(href, project, base_dir) if href else None
            if linked is None:
                continue
            url, target = _project_file_url(
                project,
                linked[0],
                linked[1],
                link_target,
            )
            token.attrSet("href", url)
            if target is not None:
                token.attrSet("hx-get", url)
                token.attrSet("hx-target", target)
                token.attrSet("hx-swap", "innerHTML")
    return Markup(_MARKDOWN.renderer.render(tokens, _MARKDOWN.options, {}))
