"""Runtime coverage for the locked Plume, Kida, Patitas and Rosettes stack."""

import pytest
from plume import Page

from catalog.prose import render_prose
from catalog.sample import highlight_code


@pytest.mark.issue(546)
def test_plume_renders_typed_page_data() -> None:
    page = Page.from_string(
        """
@plume 1
title = "Field log"

@data
[altitude]
type = "int"
value = 3240

@layout
<main>
  <h1>{{ page.title }}</h1>
  <p>Elevation {{ altitude }} m</p>
</main>
""".lstrip()
    )

    html = page.render()
    assert "<h1>Field log</h1>" in html
    assert "<p>Elevation 3240 m</p>" in html


@pytest.mark.issue(546)
def test_host_markdown_preserves_safe_content_and_removes_active_html() -> None:
    html = render_prose(
        "# Guide\n\n[Read more](/docs) [Unsafe](javascript:alert(1))\n\n"
        "<script>alert(1)</script>"
    )

    assert html.startswith('<div class="prose">')
    assert '<h1 id="guide">Guide</h1>' in html
    assert '<a href="/docs">Read more</a>' in html
    assert "javascript:" not in html
    assert "<script" not in html


@pytest.mark.issue(546)
def test_host_examples_keep_semantic_code_highlighting() -> None:
    html = highlight_code("return 42", "python")

    assert 'class="sample" data-language="python"' in html
    assert '<span class="syntax-control">return</span>' in html
    assert '<span class="syntax-number">42</span>' in html
