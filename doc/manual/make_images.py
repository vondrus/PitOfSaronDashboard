"""Screenshots of the running dashboard and images of the example figures for the reference manual.

Both are produced with Google Chrome driven by Playwright (``channel="chrome"`` uses the installed
browser, nothing is downloaded). The module is imported by ``build_manual.py``; it is separate so that
the manual can be rebuilt from the stored images on a machine without a browser.
"""

from __future__ import annotations

import contextlib
import json
import socket
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from PIL import Image
from playwright.sync_api import Browser, Page, sync_playwright

VIEWPORT = {"width": 1600, "height": 960}  # wide enough for the two-column pages, below Full HD
NARROW_VIEWPORT = {"width": 1250, "height": 960}  # single-card pages: a narrower card prints with larger text
SCALE = 2  # device pixel ratio: screenshots stay sharp when printed
FIGURE_SIZE = (920, 470)
SQUARE_FIGURE_SIZE = (920, 640)  # for the chord diagram, whose axes are equally scaled

# Parts of the dashboard marked with numbered callouts in the overview screenshot: selector, description
# and the side of the element on which the callout is placed, so that it does not cover any text.
OVERVIEW_PARTS = (
    (".brand h1", "title and data source", "right"),
    (".scheme-picker", "colour scheme switch", "left"),
    (".filter-panel .panel-header h2", "global filters with the status line", "right"),
    (".info summary", "notes about the data and the controls", "inside-right"),
    ("#kpis", "key indicators (KPI)", "left"),
    (".pager", "page tabs and the Previous/Next buttons", "left"),
    ("#timeline-card .controls", "local controls of a chart", "left"),
    ("#timeline-card .graph-wrap", "the chart itself", "left"),
)
PAGE_CARDS = {
    1: ("timeline", "heatmap"),
    2: ("leaders", "share"),
    3: ("dist", "scatter"),
    4: ("comps",),
    5: ("chord",),
    6: ("runs",),
}


@contextlib.contextmanager
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            yield chrome
        finally:
            chrome.close()


def optimise(path: Path, max_width: int | None = None) -> None:
    """Shrink a screenshot: optional downscaling and a 256-colour palette (UI graphics lose nothing visible)."""
    image = Image.open(path).convert("RGB")
    if max_width and image.width > max_width:
        image = image.resize((max_width, round(image.height * max_width / image.width)), Image.Resampling.LANCZOS)
    image.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(path, optimize=True)


def render_figures(figures: Mapping[str, Any], out_dir: Path, config: Mapping[str, Any]) -> None:
    """Save every Plotly figure as ``<name>.png``, rendered by Plotly.js exactly as in the dashboard."""
    if not figures:
        return
    with tempfile.TemporaryDirectory() as tmp, browser() as chrome:
        page = chrome.new_page(viewport={"width": 1000, "height": 720}, device_scale_factor=SCALE)
        for name, figure in figures.items():
            width, height = SQUARE_FIGURE_SIZE if figure.layout.yaxis.scaleanchor else FIGURE_SIZE
            html = Path(tmp) / f"{name}.html"
            figure.write_html(
                html,
                include_plotlyjs="directory",
                config={**config, "displayModeBar": False},
                default_width=f"{width}px",
                default_height=f"{height}px",
            )
            page.goto(html.as_uri())
            page.wait_for_selector(".js-plotly-plot .main-svg")
            page.wait_for_timeout(500)
            target = out_dir / f"{name}.png"
            page.locator(".plotly-graph-div").screenshot(path=target)
            optimise(target)
            print(f"figure {target.name}")


def settle(page: Page, pause: int = 1200) -> None:
    """Wait until the callbacks triggered by the last action have finished and the charts are redrawn."""
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(pause)


def open_page(page: Page, number: int) -> None:
    page.locator(".page-tabs label").nth(number - 1).click()
    settle(page)


def choose(page: Page, component_id: str, label: str) -> None:
    """Select an option of a dropdown by its Czech label."""
    page.locator(f"#{component_id}").click()
    page.get_by_role("option", name=label, exact=True).click()
    settle(page)


def type_into(page: Page, component_id: str, text: str) -> None:
    page.fill(f"#{component_id}", text)
    page.keyboard.press("Enter")
    settle(page)


def point_position(page: Page, graph_id: str, script: str) -> dict[str, float]:
    """Viewport coordinates of a data point chosen by ``script`` (a JS function of the graph div returning x, y)."""
    return page.evaluate(
        """([graphId, body]) => {
            const gd = document.querySelector('#' + graphId + ' .js-plotly-plot');
            const point = new Function('gd', body)(gd);
            const layout = gd._fullLayout, box = gd.getBoundingClientRect();
            return {x: box.left + layout.xaxis._offset + layout.xaxis.l2p(point.x),
                    y: box.top + layout.yaxis._offset + layout.yaxis.l2p(point.y)};
        }""",
        [graph_id, script],
    )


def capture_dashboard(data: Any, out_dir: Path) -> None:
    """Start the dashboard on a free local port and take all screenshots used in the manual."""
    import pos_dashboard as app

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    dash_app = app.create_app(data, "light")  # the light scheme prints best
    threading.Thread(target=lambda: dash_app.run(host="127.0.0.1", port=port, debug=False), daemon=True).start()
    for _ in range(100):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
            break
        time.sleep(0.1)

    def shot(page: Page, selector: str | None, name: str, max_width: int | None = None) -> None:
        target = out_dir / f"{name}.png"
        if selector is None:
            page.screenshot(path=target)
        else:
            page.locator(selector).screenshot(path=target)
        optimise(target, max_width)
        print(f"screenshot {target.name}")

    with browser() as chrome:
        page = chrome.new_page(viewport=VIEWPORT, device_scale_factor=SCALE)
        page.goto(f"http://127.0.0.1:{port}/")
        page.wait_for_selector("#timeline-graph .js-plotly-plot .main-svg")
        settle(page, 2000)

        # Overview of the first page with the positions of its parts (for the numbered callouts).
        shot(page, None, "overview", 2400)
        parts = []
        for selector, text, side in OVERVIEW_PARTS:
            box = page.locator(selector).first.bounding_box()
            x = {"left": box["x"] - 10, "right": box["x"] + box["width"] + 14, "inside-right": box["x"] + box["width"] - 12}[side]
            y = box["y"] + box["height"] / 2
            parts.append({"label": text, "x": x / VIEWPORT["width"], "y": y / VIEWPORT["height"]})
        shot(page, "#kpis", "kpis")
        shot(page, ".pager", "pager")
        shot(page, ".filter-panel", "filters")

        def capture_cards(numbers: range) -> None:
            for number in numbers:
                open_page(page, number)
                for card in PAGE_CARDS[number]:
                    shot(page, f"#{card}-card", f"card_{card}")

        # Every card of the two-column pages in its default state.
        capture_cards(range(1, 4))

        # Hover details: one run of the scatter plot with its team.
        position = point_position(
            page,
            "scatter-graph",
            "const t = gd._fullData[1]; const xs = Array.from(t.x); const xr = gd._fullLayout.xaxis.range;"
            "const target = xr[0] + 0.3 * (xr[1] - xr[0]); let best = 0;"
            "xs.forEach((v, i) => { if (Math.abs(v - target) < Math.abs(xs[best] - target)) best = i; });"
            "return {x: xs[best], y: t.y[best]};",
        )
        page.mouse.move(position["x"], position["y"])
        page.wait_for_timeout(700)
        shot(page, "#scatter-card", "hover_scatter")
        page.mouse.move(5, 5)

        # The single-card pages, in a narrower window.
        page.set_viewport_size(NARROW_VIEWPORT)
        settle(page)
        capture_cards(range(4, 7))

        # A local control out of range: the value is clamped and the chart explains what happened.
        open_page(page, 4)
        type_into(page, "comps-min", "5000")
        shot(page, "#comps-card", "card_comps_warning")
        type_into(page, "comps-min", "10")

        # Click on a class segment of the chord diagram highlights its links.
        open_page(page, 5)
        position = point_position(
            page,
            "chord-graph",
            "const t = gd._fullData[gd._fullData.length - 1];"
            "const i = Array.from(t.customdata).findIndex(d => d[0] === 'Mage') + 2;"
            "return {x: t.x[i], y: t.y[i]};",
        )
        page.mouse.click(position["x"], position["y"])
        settle(page)
        page.mouse.move(position["x"], position["y"])
        page.wait_for_timeout(700)
        shot(page, "#chord-card", "card_chord_highlight")
        page.mouse.move(5, 5)
        choose(page, "chord-highlight", "Bez zvýraznění")

        # The three colour schemes on the same page.
        page.set_viewport_size(VIEWPORT)
        open_page(page, 2)
        for index, key in enumerate(app.SCHEMES):
            page.locator("#scheme label").nth(index).click()
            settle(page)
            shot(page, None, f"scheme_{key}", 1400)
        page.locator("#scheme label").nth(list(app.SCHEMES).index("light")).click()
        settle(page)

        # Error handling: a filter that matches nothing, then a value outside the data range.
        type_into(page, "f-player", "Arthas Menethil")
        shot(page, None, "error_no_data", 2400)
        page.locator("#f-reset").click()
        settle(page)
        type_into(page, "f-ilvl", "999")
        shot(page, ".filter-panel", "filters_warning")
        page.locator("#f-reset").click()
        settle(page)

    # Written last: its presence tells build_manual.py that the whole set of screenshots is complete.
    (out_dir / "overview.json").write_text(json.dumps(parts, indent=2) + "\n", encoding="utf-8")
