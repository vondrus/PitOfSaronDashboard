#!/usr/bin/env python3
r"""Pit of Saron Dashboard - interactive analysis of Mythic+ runs.

The application visualises Mythic+ runs of the *Pit of Saron* dungeon
(World of Warcraft) downloaded from the public Raider.IO API. Everything lives
in a single module, but the code is split into independent layers so that data
processing and Plotly figures do not depend on Dash at all:

1. configuration - constants, Czech UI labels and colour schemes,
2. formatting helpers - Czech number, date and duration formatting,
3. data layer - loading, cleaning, validation and filtering (pandas only),
4. figure builders - pure functions returning Plotly figures (no Dash),
5. Dash layout - composition of controls, figures and tables,
6. Dash callbacks - wiring user input to the data layer and figure builders,
7. command-line interface.

Quick start (TL;DR)
-------------------
The simplest way needs nothing but this file and the tool uv (https://docs.astral.sh/uv/), which
obtains a suitable Python and all packages by itself; the data file is downloaded automatically::

    uv run -p ">=3.11" -w "dash>=4.0" -w "plotly>=6.0" -w "pandas>=2.2" -w "numpy>=1.26" -w tzdata pos_dashboard.py

(``-p`` and ``-w`` are short for ``--python`` and ``--with``.) The requirements are Python 3.11 or
newer and the packages ``dash>=4.0``, ``plotly>=6.0``, ``pandas>=2.2`` and ``numpy>=1.26``
(``tzdata`` is needed on Windows only). Other ways to start the dashboard:

* pip and a virtual environment (Python 3.11 or newer must be installed)::

      python -m venv .venv
      source .venv/bin/activate       # Windows: .venv\Scripts\activate
      pip install "dash>=4.0" "plotly>=6.0" "pandas>=2.2" "numpy>=1.26" tzdata
      python pos_dashboard.py

* a clone of the repository https://github.com/vondrus/PitOfSaronDashboard, which also holds the
  data file, ``pyproject.toml`` (needed by ``uv run``), ``uv.lock`` (exact versions of all packages)
  and ``requirements.txt`` (for pip)::

      uv run pos_dashboard.py         # or: pip install -r requirements.txt && python pos_dashboard.py

Then open http://127.0.0.1:8050/ in a web browser; stop the server with ``Ctrl+C``.

The data file ``pos_data.csv`` is looked for next to this file and then in the working directory,
or only at the path given with ``--data``. When it is not found, it is downloaded from the
repository above (branch ``main``) and saved where it was expected, so later starts need no
internet connection; every step is logged. ``--no-download`` turns the download off, and
``python pos_dashboard.py --help`` lists all command-line options.

Libraries and why they are used
-------------------------------
* **Dash** (required by the assignment) - the whole reactive web UI is written in
  Python: controls and graphs are connected by callbacks, so no JavaScript framework
  or build step is needed (one short inline script only adds keyboard shortcuts).
* **Plotly** ``graph_objects`` (required by the assignment) - figures are assembled
  from explicit traces instead of ``plotly.express``, because every chart needs
  Czech hover texts carried in ``customdata``, per-item colours and scheme-aware
  styling. A chord diagram does not exist as a Plotly trace at all and is drawn
  from filled ``Scatter`` shapes.
* **pandas** - loading, cleaning and filtering of the CSV file and all aggregations.
  Charts receive already aggregated values, so only small figures travel to the
  browser even when the file holds tens of thousands of runs.
* **NumPy** - vectorised geometry of the chord diagram, the linear trend
  (``polyfit``) and the assembly of ``customdata`` arrays.
* **zoneinfo** (standard library) - validation of the ``--timezone`` argument
  without a third-party time zone package.
* **urllib** (standard library) - download of the data file from GitHub when it is
  not found locally, without a third-party HTTP package.
* **Werkzeug** - the web server underneath Dash/Flask, so it is installed anyway;
  only its reloader check is used.

Key design decisions
--------------------
* The module is a single file because the assignment asks for it; the layers listed
  above take the place of the packages a larger project would have.
* Figure builders are pure functions ``(Selection, ColorScheme, options) ->
  ChartResult`` that never touch Dash, so they can be tested without a server.
* Global filters are validated once and published in a ``dcc.Store``; every chart
  listens only to that store and to its own local controls.
* Values coming from the controls are validated on the server and every problem is
  explained to the user in Czech instead of breaking a chart.
* One ``ColorScheme`` object generates both the CSS variables of the page and the
  Plotly template, so the page and the charts cannot get out of sync.

Note: An AI tool, specifically Anthropic Claude, was used in a controlled manner
in the creation of the content of this file.
"""

from __future__ import annotations

import argparse
import contextlib
import html as html_lib  # aliased: the name ``html`` belongs to the Dash HTML components imported below
import http.client
import io
import logging
import math
import os
import socket
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio
from dash import Dash, Input, Output, State, ctx, dcc, html, no_update
from plotly.colors import sample_colorscale
from werkzeug.serving import is_running_from_reloader  # Werkzeug is installed as a dependency of Dash (Flask)

__version__ = "1.0.0"

logger = logging.getLogger("pos_dashboard")


# =============================================================================
# 1. Configuration
# =============================================================================
#
# Everything that can be tuned lives here: defaults, thresholds, Czech labels and colour schemes.
# The option dictionaries ``{value: Czech label}`` serve two purposes - they populate the dropdowns
# and radio buttons, and they are the whitelist against which callbacks check the values received
# from the browser (see ``choice``).

# Defaults of the command-line arguments (see ``parse_args``).
APP_TITLE = "Pit of Saron Dashboard"
DATA_FILE_NAME = "pos_data.csv"
DEFAULT_DATA_PATH = Path(__file__).resolve().parent / DATA_FILE_NAME  # next to the application, as the assignment asks
# Last resort when the data file is not found locally (see ``obtain_run_data``).
DATA_URL = "https://raw.githubusercontent.com/vondrus/PitOfSaronDashboard/main/pos_data.csv"
DOWNLOAD_TIMEOUT = 60  # seconds the download may wait for the server before it is abandoned
DEFAULT_HOST = "127.0.0.1"  # loopback only: the dashboard is not reachable from the network unless --host says so
DEFAULT_PORT = 8050
DEFAULT_TIMEZONE = "Europe/Prague"
DEFAULT_SCHEME = "frost"

# Team slots used in the CSV file and the role each slot represents.
SLOT_ROLES: dict[str, str] = {
    "tank": "tank",
    "healer": "healer",
    "dps_1": "dps",
    "dps_2": "dps",
    "dps_3": "dps",
}
DPS_SLOTS = tuple(slot for slot, role in SLOT_ROLES.items() if role == "dps")
SLOT_FIELDS = ("name", "race", "class", "spec", "ilvl")  # per-member columns, e.g. ``tank_name`` or ``dps_2_ilvl``
# Columns the application cannot work without; their presence is verified before any processing.
REQUIRED_COLUMNS = (
    "keystone_run_id",
    "completed_at",
    "mythic_level",
    "keystone_time_ms",
    "clear_time_ms",
    "faction",
    "modifier_1",
    *(f"{slot}_{name}" for slot in SLOT_ROLES for name in SLOT_FIELDS),
)

ALL = "all"  # value of an option that means "no restriction"
UNKNOWN = "Neuvedeno"  # replaces missing texts so that they form a regular category
OTHERS = "Ostatní"  # treemap tile that merges the smallest categories
NBSP = "\u00a0"  # non-breaking space: Czech thousands separator and the gap before "%"

# Czech labels of codes found in the data.
FACTION_LABELS = {"mixed": "Smíšená", "alliance": "Aliance", "horde": "Horda", "unknown": UNKNOWN}
SEASON_LABELS = {"season-mn-1": "Midnight – sezóna 1"}
WEEKDAYS = ("Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek", "Sobota", "Neděle")  # indexed by pandas day_of_week

# Official in-game class colours. Players recognise classes by them, so charts can optionally use
# them instead of the scheme palette.
CLASS_COLORS = {
    "Death Knight": "#C41E3A",
    "Demon Hunter": "#A330C9",
    "Druid": "#FF7C0A",
    "Evoker": "#33937F",
    "Hunter": "#AAD372",
    "Mage": "#3FC7EB",
    "Monk": "#00FF98",
    "Paladin": "#F48CBA",
    "Priest": "#FFFFFF",
    "Rogue": "#FFF468",
    "Shaman": "#0070DD",
    "Warlock": "#8788EE",
    "Warrior": "#C69B6D",
}

# Thresholds that guard against misleading statistics and slow rendering.
MIN_GROUP_RUNS = 5  # smallest sample for which medians/means are shown in rankings
MIN_CELL_RUNS = 3  # smallest sample for heatmap cells with medians/means
MAX_POINTS_ALL = 5000  # rendering every run as a point above this gets sluggish
MAX_PLAYER_QUERY = 40  # longest accepted player search text
MAX_TEAM_SIZE = 5  # a Mythic+ team: tank, healer and three DPS
SMALL_SELECTION = 30  # selections smaller than this get a "statistics may be unreliable" warning
SCATTER_SEED = 42  # fixed seed: the scatter plot shows the same sample after every re-render

# System font stack: no web font has to be downloaded.
FONT_FAMILY = '"Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif'


@dataclass(frozen=True)
class Metric:
    """Aggregated metric shown in charts.

    ``kind`` selects the number format (see ``format_metric``) and the axis configuration, so a chart
    can display any metric offered by its dropdown through the same code path.
    """

    label: str
    kind: str  # "count", "percent", "duration", "level" or "ilvl"

    @property
    def zero_based(self) -> bool:
        """Whether bar charts of this metric should start at zero.

        Counts and shares are compared by bar length, which is only honest from zero. Durations and
        levels differ by a few percent between items, so their axes are zoomed in (and say so in the
        axis title, see ``apply_value_axis``).
        """
        return self.kind in ("count", "percent")


# Registry of all metrics. Each key is also the name of a column produced by ``aggregate_runs``
# (``share`` and ``column_share`` are computed by the charts that offer them).
METRICS: dict[str, Metric] = {
    "count": Metric("Počet runů", "count"),
    "share": Metric("Podíl runů", "percent"),
    "column_share": Metric("Podíl ve sloupci", "percent"),
    "median_time": Metric("Medián času dokončení", "duration"),
    "best_time": Metric("Nejrychlejší čas", "duration"),
    "median_remaining": Metric("Medián rezervy času", "duration"),
    "mean_key": Metric("Průměrná úroveň klíče", "level"),
    "max_key": Metric("Nejvyšší klíč", "level"),
    "mean_ilvl": Metric("Průměrný item level", "ilvl"),
}


def metric_options(keys: Iterable[str]) -> dict[str, str]:
    """Return ``{metric key: Czech label}`` for the given metric keys."""
    return {key: METRICS[key].label for key in keys}


# --- Options of the local controls of each chart ------------------------------------------------
# Keys of TIMELINE_SPLITS, DISTRIBUTION_GROUPS and SCATTER_COLORS are column names of the runs
# table, so a validated control value can be used for grouping directly.

TIMELINE_METRICS = metric_options(("count", "median_time", "best_time", "mean_key", "max_key", "mean_ilvl"))
TIMELINE_GRANULARITY = {"day": "Den", "week": "Týden"}
TIMELINE_SPLITS = {
    "none": "Nerozdělovat",
    "key_label": "Úroveň klíče",
    "affix": "Affix týdne",
    "faction_label": "Frakce",
    "tank_label": "Tank specializace",
}

LEADER_DIMENSIONS = {"spec": "Specializace", "class": "Třída", "player": "Hráč", "race": "Rasa"}
# Column of the members table that identifies one item of each ranking dimension.
LEADER_COLUMNS = {"spec": "label", "class": "class", "player": "player", "race": "race"}
LEADER_ROLES = {ALL: "Všechny role", "tank": "Tank", "healer": "Healer", "dps": "DPS"}
LEADER_METRICS = metric_options(
    ("count", "share", "median_time", "best_time", "median_remaining", "mean_key", "max_key", "mean_ilvl")
)
SORT_ORDER = {"desc": "Sestupně", "asc": "Vzestupně"}

SHARE_DIMENSIONS = {
    "tank": "Tank specializace",
    "healer": "Healer specializace",
    "dps_class": "DPS třídy",
    "key": "Úroveň klíče",
    "affix": "Affix týdne",
    "faction": "Frakce",
    "race": "Rasy hráčů",
}
SHARE_LABELS = {"none": "Bez popisků", "percent": "Procenta", "label": "Název a procenta"}

HEATMAP_MODES = {
    "weekday_hour": "Den v týdnu × hodina",
    "tank_healer": "Tank × healer",
    "dps_key": "DPS třída × úroveň klíče",
}
HEATMAP_METRICS = metric_options(("count", "column_share", "median_time", "mean_key"))

DISTRIBUTION_GROUPS = {
    "key_label": "Úroveň klíče",
    "affix": "Affix týdne",
    "faction_label": "Frakce",
    "tank_label": "Tank specializace",
    "healer_label": "Healer specializace",
}
DISTRIBUTION_KINDS = {"box": "Krabicový", "violin": "Houslový"}
DISTRIBUTION_POINTS = {"none": "Bez bodů", "outliers": "Odlehlé", "all": "Všechny"}

SCATTER_COLORS = {
    "key_label": "Úroveň klíče",
    "affix": "Affix týdne",
    "faction_label": "Frakce",
    "tank_label": "Tank specializace",
}

COMPOSITION_LEVELS = {"spec": "Specializace", "class": "Třídy"}
COMPOSITION_METRICS = metric_options(("count", "median_time", "best_time", "mean_key", "max_key"))

CHORD_MODES = {"all": "Všechny dvojice tříd v týmu", "dps": "Dvojice DPS tříd", "tank_healer": "Tank → healer"}
# Default minimum share (% of runs) of a link; pair counts differ a lot between the modes.
CHORD_DEFAULT_SHARE = {"all": 5, "dps": 3, "tank_healer": 1}
CHORD_MAX_SHARE = 30  # upper end of the threshold slider (% of runs)
CHORD_NONE = "none"  # value of the "no highlighted class" option

# Sort keys of the run table: key -> (Czech label, column of the runs table).
RUN_SORTS = {
    "clear": ("Čas dokončení", "clear_time_ms"),
    "key": ("Úroveň klíče", "mythic_level"),
    "remaining": ("Rezerva času", "remaining_min"),
    "ilvl": ("Průměrný item level", "avg_ilvl"),
    "date": ("Datum dokončení", "completed_at"),
}

# Czech texts for the built-in UI strings of ``dcc.Dropdown`` (passed as its ``labels`` property).
DROPDOWN_LABELS = {
    "select_all": "Vybrat vše",
    "deselect_all": "Zrušit výběr",
    "selected_count": "Vybráno: {num_selected}",
    "search": "Hledat",
    "clear_search": "Vymazat hledání",
    "clear_selection": "Vymazat výběr",
    "no_options_found": "Nic nenalezeno",
}

# Czech translation of Plotly.js UI strings (mode bar, box statistics, dates). It is handed to every
# graph through GRAPH_CONFIG, so no separate locale script has to be loaded; its "format" part also
# makes date axes and hover labels print Czech day and month names.
PLOTLY_LOCALE_CS = {
    "dictionary": {
        "Autoscale": "Automatické měřítko",
        "Box Select": "Obdélníkový výběr",
        "Compare data on hover": "Porovnat hodnoty při najetí myší",
        "Double-click on legend to isolate one trace": "Dvojklikem na legendu zobrazíte jen jednu řadu",
        "Double-click to zoom back out": "Dvojklikem vrátíte původní zobrazení",
        "Download plot": "Stáhnout graf",
        "Download plot as a png": "Stáhnout graf jako PNG",
        "Download plot as a PNG": "Stáhnout graf jako PNG",
        "Lasso Select": "Výběr lasem",
        "Pan": "Posun",
        "Produced with Plotly.js": "Vytvořeno pomocí Plotly.js",
        "Reset": "Obnovit",
        "Reset axes": "Obnovit osy",
        "Show closest data on hover": "Zobrazit nejbližší hodnotu při najetí myší",
        "Snapshot succeeded": "Snímek byl vytvořen",
        "Sorry, there was a problem downloading your snapshot!": "Snímek se bohužel nepodařilo stáhnout.",
        "Taking snapshot - this may take a few seconds": "Vytvářím snímek – může to chvíli trvat",
        "Toggle Spike Lines": "Přepnout vodicí čáry",
        "Zoom": "Přiblížení",
        "Zoom in": "Přiblížit",
        "Zoom out": "Oddálit",
        "kde:": "hustota:",
        "lower fence:": "dolní mez:",
        "max:": "max.:",
        "mean ± σ:": "průměr ± σ:",
        "mean:": "průměr:",
        "median:": "medián:",
        "min:": "min.:",
        "q1:": "1. kvartil:",
        "q3:": "3. kvartil:",
        "trace": "řada",
        "upper fence:": "horní mez:",
    },
    "format": {
        "days": ["neděle", "pondělí", "úterý", "středa", "čtvrtek", "pátek", "sobota"],
        "shortDays": ["ne", "po", "út", "st", "čt", "pá", "so"],
        "months": [
            "leden", "únor", "březen", "duben", "květen", "červen",
            "červenec", "srpen", "září", "říjen", "listopad", "prosinec",
        ],
        "shortMonths": ["led", "úno", "bře", "dub", "kvě", "čvn", "čvc", "srp", "zář", "říj", "lis", "pro"],
        "date": "%d.%m.%Y",
        "decimal": ",",
        "thousands": NBSP,
    },
}

# Plotly.js configuration shared by all graphs (the ``config`` property of ``dcc.Graph``).
GRAPH_CONFIG = {
    "displaylogo": False,
    "locale": "cs",
    "locales": {"cs": PLOTLY_LOCALE_CS},
    # The selection tools are removed because no callback reacts to selected points.
    # "sendChartToCloud" would upload chart data to an external Plotly server.
    "modeBarButtonsToRemove": ["select2d", "lasso2d", "sendChartToCloud"],
    # Double pixel density keeps a downloaded PNG sharp in documents and presentations.
    "toImageButtonOptions": {"format": "png", "scale": 2, "filename": "pit-of-saron"},
}


@dataclass(frozen=True)
class ColorScheme:
    """Visual theme shared by the page (CSS variables) and Plotly figures.

    Plotly figures cannot read CSS, so a scheme is the single source of truth from which both the
    stylesheet (``css_variables``) and the Plotly template (``template``) are generated.
    ``colorway`` holds qualitative colours for unordered categories, ``sequential`` a colour scale
    for heatmaps and ordered categories (key levels).
    """

    key: str
    label: str
    description: str
    dark: bool
    background: str
    surface: str
    input_background: str
    text: str
    muted: str
    border: str
    border_strong: str
    accent: str
    info: str
    warning: str
    danger: str
    colorway: tuple[str, ...]
    sequential: tuple[str, ...]

    def color(self, index: int) -> str:
        """Return the qualitative colour for the given category index (wraps around the palette)."""
        return self.colorway[index % len(self.colorway)]

    def ordinal_colors(self, count: int) -> list[str]:
        """Return ``count`` colours of increasing intensity for ordered categories."""
        # Only a part of the scale is sampled: the end closest to the page background is skipped (the
        # dark start in dark schemes, the pale yellow end in the light one) so every colour stays visible.
        low, high = (0.5, 1.0) if self.dark else (0.0, 0.85)
        # A single category gets the middle of that range (``linspace`` would return only its first end).
        positions = [0.5 * (low + high)] if count == 1 else np.linspace(low, high, count).tolist()
        return sample_colorscale(list(self.sequential), positions)

    @cached_property
    def template(self) -> go.layout.Template:
        """Plotly template derived from the built-in light or dark template.

        Starting from a built-in template keeps sensible defaults for everything that is not
        overridden here. ``cached_property`` builds the template once per scheme; it works on a
        frozen dataclass because it stores the value in the instance ``__dict__`` directly.
        """
        template = go.layout.Template(pio.templates["plotly_dark" if self.dark else "plotly_white"])
        axis = {
            "gridcolor": self.border,
            "linecolor": self.border_strong,
            "zerolinecolor": self.border_strong,
            "title": {"font": {"color": self.muted}},
        }
        template.layout.update(
            paper_bgcolor=self.surface,
            plot_bgcolor=self.surface,
            font={"family": FONT_FAMILY, "color": self.text, "size": 12},
            colorway=list(self.colorway),
            colorscale={"sequential": list(self.sequential)},
            xaxis=axis,
            yaxis=axis,
            hoverlabel={
                "bgcolor": self.input_background,
                "bordercolor": self.border_strong,
                "font": {"family": FONT_FAMILY, "color": self.text},
            },
            legend={"bgcolor": "rgba(0,0,0,0)"},
        )
        return template

    def css_variables(self) -> dict[str, str]:
        """CSS custom properties for the page and Dash 4 core components.

        The lower-case variables are used by the stylesheet of this module (``BASE_CSS``). The
        ``--Dash-*`` variables are the ones the Dash 4 core components (dropdowns, sliders, inputs)
        take their colours from, so setting them recolours the components without overriding
        their internal CSS classes.
        """
        def tint(percent: int) -> str:
            # Translucent accent colour mixed by the browser: no extra colour constants per scheme.
            return f"color-mix(in srgb, {self.accent} {percent}%, transparent)"

        shade = "0, 0, 0" if self.dark else "15, 23, 42"
        return {
            "--bg": self.background,
            "--surface": self.surface,
            "--input-bg": self.input_background,
            "--text": self.text,
            "--muted": self.muted,
            "--border": self.border,
            "--border-strong": self.border_strong,
            "--accent": self.accent,
            "--accent-soft": tint(14),
            "--info": self.info,
            "--warning": self.warning,
            "--danger": self.danger,
            "--shadow": f"0 1px 3px rgba({shade}, {0.4 if self.dark else 0.08})",
            "--Dash-Fill-Inverse-Strong": self.input_background,
            "--Dash-Fill-Interactive-Strong": self.accent,
            "--Dash-Fill-Interactive-Weak": tint(10),
            "--Dash-Fill-Primary-Hover": tint(14),
            "--Dash-Fill-Primary-Active": tint(24),
            "--Dash-Fill-Disabled": self.border,
            "--Dash-Text-Strong": self.text,
            "--Dash-Text-Primary": self.text,
            "--Dash-Text-Weak": self.muted,
            "--Dash-Text-Disabled": self.muted,
            "--Dash-Stroke-Strong": self.border_strong,
            "--Dash-Stroke-Weak": self.border,
            "--Dash-Shading-Strong": f"rgba({shade}, 0.45)",
            "--Dash-Shading-Weak": f"rgba({shade}, 0.25)",
            "--Dash-Tooltip-Background-Color": self.input_background,
            "--Dash-Tooltip-Border-Color": self.border_strong,
        }


# The three colour schemes offered by the scheme switch (required by the assignment). The first two
# are dark themes inspired by the setting of the dungeon. The light one uses the Okabe-Ito qualitative
# palette and the viridis sequential scale, both designed to remain distinguishable for colour-blind
# readers.
SCHEMES: dict[str, ColorScheme] = {
    scheme.key: scheme
    for scheme in (
        ColorScheme(
            key="frost",
            label="Ledová koruna",
            description="Tmavé modré schéma inspirované ledovci Icecrownu.",
            dark=True,
            background="#0a1020",
            surface="#111a2e",
            input_background="#0d1526",
            text="#e3ecf7",
            muted="#8fa3bf",
            border="#1f2c45",
            border_strong="#36496b",
            accent="#5cc8f0",
            info="#5cc8f0",
            warning="#f2b84b",
            danger="#f26b6b",
            colorway=(
                "#5cc8f0", "#b39cff", "#7ee0c3", "#f2b84b", "#f28fb3",
                "#8fb3ff", "#e6edf5", "#f26b6b", "#9ad46a", "#c89b6d",
            ),
            sequential=("#0f1d38", "#173a6b", "#1f6aa8", "#3fa3d9", "#8fdcf5", "#e8fbff"),
        ),
        ColorScheme(
            key="saronite",
            label="Saronit",
            description="Tmavé zelenofialové schéma podle saronitové rudy.",
            dark=True,
            background="#0d0f0c",
            surface="#151a14",
            input_background="#10140f",
            text="#e6eedf",
            muted="#97a68f",
            border="#263023",
            border_strong="#3d4b37",
            accent="#9ad14b",
            info="#6cc4a8",
            warning="#e3b341",
            danger="#e0604a",
            colorway=(
                "#9ad14b", "#a776d9", "#4fc3a1", "#e3b341", "#e0604a",
                "#6fa8dc", "#d9d36f", "#c27ba0", "#a3b09c", "#3fb8af",
            ),
            sequential=("#141d12", "#24401e", "#3f6e2a", "#6ea53a", "#a8dc5c", "#effbd6"),
        ),
        ColorScheme(
            key="light",
            label="Denní světlo",
            description="Světlé schéma s paletou Okabe–Ito vhodnou pro barvoslepé.",
            dark=False,
            background="#f3f5f8",
            surface="#ffffff",
            input_background="#ffffff",
            text="#1d2533",
            muted="#5d6b7e",
            border="#e1e6ee",
            border_strong="#b9c2cf",
            accent="#0072b2",
            info="#0072b2",
            warning="#b26b00",
            danger="#c0392b",
            colorway=("#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442", "#000000"),
            sequential=("#440154", "#3b528b", "#21918c", "#5ec962", "#fde725"),
        ),
    )
}


# =============================================================================
# 2. Formatting helpers (Czech conventions)
# =============================================================================
#
# The UI shows numbers the Czech way: decimal comma, non-breaking space between thousands and
# durations as m:ss. Plotly's number formats cannot express all of that (a duration in minutes cannot
# be printed as m:ss), so values are formatted here and handed to the figures as ready-made text.


def is_missing(value: Any) -> bool:
    """Return True for ``None`` and NaN-like values."""
    return value is None or bool(pd.isna(value))


def fmt_int(value: float) -> str:
    """Format an integer with a non-breaking space as thousands separator."""
    return f"{int(round(value)):,}".replace(",", NBSP)


def fmt_float(value: float, digits: int = 1) -> str:
    """Format a float with a decimal comma and grouped thousands."""
    return f"{value:,.{digits}f}".replace(",", NBSP).replace(".", ",")


def fmt_pct(value: float, digits: int = 1) -> str:
    """Format a percentage value (0-100)."""
    return f"{fmt_float(value, digits)}{NBSP}%"


def fmt_duration(minutes: float | None) -> str:
    """Format minutes as ``m:ss`` (seconds truncated like in-game timers)."""
    if is_missing(minutes):
        return "—"
    # The epsilon absorbs floating-point error of the ms -> minutes -> seconds conversion, which could
    # otherwise turn a whole second into x.999999 and truncate it one second too low.
    seconds = math.floor(abs(minutes) * 60 + 1e-6)
    sign = "−" if minutes < 0 else ""
    return f"{sign}{seconds // 60}:{seconds % 60:02d}"


def fmt_date(value: pd.Timestamp) -> str:
    """Format a date as ``d. m. yyyy``."""
    return f"{value.day}. {value.month}. {value.year}"


def fmt_datetime(value: pd.Timestamp) -> str:
    """Format a timestamp as ``d. m. yyyy hh:mm``."""
    return f"{fmt_date(value)} {value.hour:02d}:{value.minute:02d}"


def format_metric(value: float | None, kind: str) -> str:
    """Format a metric value according to its kind."""
    if is_missing(value):
        return "—"
    if kind == "count":
        return fmt_int(value)
    if kind == "percent":
        return fmt_pct(value)
    if kind == "duration":
        return fmt_duration(value)
    if kind == "level":
        # Whole key levels print as "+18", averaged ones as "+18,4".
        return "+" + (fmt_int(value) if float(value).is_integer() else fmt_float(value, 1))
    return fmt_float(value, 1)


def runs_word(count: int) -> str:
    """Czech plural of the word *run* for the given count."""
    if count == 1:
        return "run"
    if 2 <= count <= 4:
        return "runy"
    return "runů"


def duration_ticks(low: float, high: float, target: int = 6) -> tuple[list[float], list[str]]:
    """Return tick values (minutes) and ``m:ss`` labels spanning ``low``-``high``.

    A numeric axis in minutes cannot be labelled as m:ss by Plotly itself, so explicit tick positions
    and labels are generated: the smallest "round" step that needs at most ``target`` intervals.
    """
    span = max(high - low, 1 / 60)
    step = next((s for s in (0.25, 0.5, 1, 2, 5, 10, 15, 30) if span / s <= target), 30)
    start = math.floor(low / step) * step
    values = np.arange(start, high + step * 1.001, step).tolist()
    return values, [fmt_duration(v) for v in values]


# =============================================================================
# 3. Data layer
# =============================================================================
#
# pandas only - nothing in this section uses Dash or Plotly, so loading, validation, filtering and
# aggregation can be unit-tested directly. Problems do not travel upwards as arbitrary exceptions:
# an unusable data file raises ``DataLoadError`` (reported by the command-line interface), anything
# the user can recover from is returned as a list of ``Alert`` objects for the UI to display.


class DataLoadError(RuntimeError):
    """Raised when the CSV file cannot be turned into a usable dataset."""


@dataclass(frozen=True)
class Alert:
    """User-facing message; ``level`` is ``info``, ``warning`` or ``error``."""

    level: str
    message: str


@dataclass(frozen=True)
class DataBounds:
    """Value ranges of the dataset used for control defaults and validation."""

    dates: tuple[pd.Timestamp, ...]
    key_min: int
    key_max: int
    ilvl_min: int
    ilvl_max: int
    factions: tuple[str, ...]
    classes: tuple[str, ...]


@dataclass(frozen=True, eq=False)
class RunData:
    """Cleaned dataset: one row per run plus one row per team member.

    ``eq=False`` keeps identity comparison: a generated ``__eq__`` would compare the DataFrames with
    ``==``, which does not produce a single boolean.
    """

    runs: pd.DataFrame
    members: pd.DataFrame
    bounds: DataBounds
    source: Path
    timezone: str
    season: str
    dropped_rows: int
    missing_ilvl: int


@dataclass(frozen=True)
class RunFilter:
    """Validated global filter; hashable so selections can be cached.

    All fields are plain JSON types (dates as ISO strings), so the filter round-trips through
    ``dcc.Store``; tuples are used instead of lists to keep it usable as an ``lru_cache`` key.
    """

    start: str
    end: str
    key_min: int
    key_max: int
    factions: tuple[str, ...]
    classes: tuple[str, ...]
    min_ilvl: float | None
    player: str

    @classmethod
    def default(cls, bounds: DataBounds) -> RunFilter:
        """Filter that matches the whole dataset."""
        return cls(
            start=bounds.dates[0].date().isoformat(),
            end=bounds.dates[-1].date().isoformat(),
            key_min=bounds.key_min,
            key_max=bounds.key_max,
            factions=bounds.factions,
            classes=(),
            min_ilvl=None,
            player="",
        )

    def to_store(self) -> dict[str, Any]:
        """JSON-serialisable representation for ``dcc.Store``."""
        return asdict(self)

    @classmethod
    def from_store(cls, data: Mapping[str, Any]) -> RunFilter:
        """Inverse of :meth:`to_store`."""
        values = dict(data)
        # JSON has no tuples: the lists are converted back so the filter stays hashable.
        values["factions"] = tuple(values["factions"])
        values["classes"] = tuple(values["classes"])
        return cls(**values)


@dataclass(frozen=True, eq=False)
class Selection:
    """Filtered subset of runs and their team members (the input of every figure builder)."""

    runs: pd.DataFrame
    members: pd.DataFrame
    total_runs: int  # size of the whole dataset, for "x of y runs" texts
    timezone: str

    @property
    def empty(self) -> bool:
        """True when no run matches the filter."""
        return self.runs.empty


def load_run_data(path: Path | str, timezone: str = DEFAULT_TIMEZONE, content: bytes | None = None) -> RunData:
    """Load, validate and prepare the CSV export of Raider.IO runs.

    ``content`` is the file already read into memory (a download that could not be saved); ``path``
    then only names the source and is not read.
    """
    path = Path(path)
    if content is None:
        if not path.exists():
            raise DataLoadError(f"Datový soubor „{path}“ neexistuje.")
        if not path.is_file():
            raise DataLoadError(f"Cesta „{path}“ neodkazuje na soubor.")
    try:
        # low_memory=False parses the file in one piece, so column types are inferred consistently.
        raw = pd.read_csv(path if content is None else io.BytesIO(content), low_memory=False)
    except pd.errors.EmptyDataError as exc:
        raise DataLoadError(f"Datový soubor „{path}“ je prázdný.") from exc
    except (OSError, UnicodeDecodeError, pd.errors.ParserError) as exc:
        raise DataLoadError(f"Soubor „{path}“ se nepodařilo načíst jako CSV: {exc}") from exc

    # Fail early with one message naming every missing column instead of a KeyError somewhere later.
    missing = [column for column in REQUIRED_COLUMNS if column not in raw.columns]
    if missing:
        raise DataLoadError("V datech chybí povinné sloupce: " + ", ".join(missing) + ".")

    runs, dropped = prepare_runs(raw, timezone)
    if runs.empty:
        raise DataLoadError(f"Soubor „{path}“ neobsahuje žádný platný run.")
    members = build_members(runs)
    # The season is optional and informational only: the most frequent code is shown in the info box.
    season = "–"
    if "season" in runs.columns and runs["season"].notna().any():
        code = str(runs["season"].mode().iat[0])
        season = SEASON_LABELS.get(code, code)
    return RunData(
        runs=runs,
        members=members,
        bounds=compute_bounds(runs, members),
        source=path,
        timezone=timezone,
        season=season,
        dropped_rows=dropped,
        missing_ilvl=int(members["ilvl"].isna().sum()),
    )


def download_data(url: str = DATA_URL, timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    """Download the data file and return its content (``urllib`` from the standard library)."""
    logger.info("Stahuji datový soubor z %s …", url)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            content = response.read()
    except (OSError, http.client.HTTPException) as exc:
        # HTTPError and URLError are subclasses of OSError; ``reason`` holds the readable part of their message.
        reason = f"HTTP {exc.code} {exc.reason}" if isinstance(exc, urllib.error.HTTPError) else getattr(exc, "reason", exc)
        raise DataLoadError(f"Datový soubor se nepodařilo stáhnout z {url} ({reason}).") from exc
    logger.info("Staženo %s MB z %s.", fmt_float(len(content) / 1_000_000), url)
    return content


def obtain_run_data(
    path: Path | str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    download: bool = True,
    url: str = DATA_URL,
) -> RunData:
    """Find the data file and load it; download it from GitHub as the last resort.

    Without ``path`` the file is looked for next to the application and then in the working
    directory; a given ``path`` is the only local candidate. When no candidate exists, the file is
    downloaded from ``url``, validated and saved to the first candidate, so the next start finds it.
    Every step of the fallback is logged.
    """
    # Without --data: next to the application, then the working directory (dict.fromkeys drops the
    # duplicate when the application is started from its own folder).
    candidates = [Path(path)] if path is not None else list(dict.fromkeys([DEFAULT_DATA_PATH, Path.cwd() / DATA_FILE_NAME]))
    for candidate in candidates:
        if candidate.exists():
            return load_run_data(candidate, timezone)

    searched = ", ".join(f"„{candidate}“" for candidate in candidates)
    if not download:
        raise DataLoadError(f"Datový soubor nebyl nalezen ({searched}) a stahování je vypnuto (--no-download).")
    logger.warning("Datový soubor nebyl nalezen (%s); jako poslední možnost se stáhne z GitHubu.", searched)
    content = download_data(url)
    target = candidates[0]
    # The download is validated before it is saved, so a broken file never blocks later starts.
    try:
        data = load_run_data(target, timezone, content=content)
    except DataLoadError as exc:
        raise DataLoadError(f"Data stažená z {url} nelze použít: {exc}") from exc
    # Written under a temporary name and renamed, so an interrupted write never leaves a truncated file.
    partial = target.with_name(target.name + ".part")
    try:
        partial.write_bytes(content)
        os.replace(partial, target)
    except OSError as exc:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        logger.warning(
            "Stažený datový soubor nelze uložit do „%s“ (%s); data se použijí jen z paměti.", target, exc.strerror or exc
        )
    else:
        logger.info("Stažený datový soubor byl uložen do „%s“; příští spuštění jej použije bez stahování.", target)
    return data


def _sorted_join(frame: pd.DataFrame, columns: Sequence[str]) -> pd.Series:
    """Join row values of ``columns`` in alphabetical order (order-free key).

    Used for the DPS trio: the slot order of the three DPS players is arbitrary, so e.g.
    (Mage, Rogue, Hunter) and (Hunter, Mage, Rogue) must produce the same composition key.
    """
    values = np.sort(frame[list(columns)].to_numpy(dtype=str), axis=1)
    return pd.Series([", ".join(row) for row in values], index=frame.index)


def prepare_runs(raw: pd.DataFrame, timezone: str) -> tuple[pd.DataFrame, int]:
    """Clean raw rows and add derived columns; return runs and dropped row count.

    All derived columns are computed once at start-up, so callbacks only filter and aggregate.
    """
    df = raw.copy()
    # Malformed dates and numbers become NaT/NaN ("coerce"), so bad rows are dropped below instead of
    # stopping the whole import.
    df["completed_at"] = pd.to_datetime(df["completed_at"], utc=True, errors="coerce", format="ISO8601")
    for column in ("mythic_level", "keystone_time_ms", "clear_time_ms"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    # A usable run has a valid timestamp, a Mythic+ level (keystones start at +2), positive times and
    # a run id that has not been seen before.
    valid = (
        df["completed_at"].notna()
        & df["mythic_level"].ge(2)
        & df["clear_time_ms"].gt(0)
        & df["keystone_time_ms"].gt(0)
        & ~df["keystone_run_id"].duplicated()
    )
    dropped = int((~valid).sum())
    df = df.loc[valid].sort_values("completed_at").reset_index(drop=True)
    # The chronological position doubles as a compact run id that links ``runs`` with ``members``.
    df["run"] = df.index
    df["mythic_level"] = df["mythic_level"].astype(int)

    for slot in SLOT_ROLES:
        # Missing or blank texts become "Neuvedeno", so they show up as a regular category.
        for name in ("name", "race", "class", "spec"):
            column = f"{slot}_{name}"
            df[column] = df[column].fillna(UNKNOWN).astype(str).str.strip().replace("", UNKNOWN)
        ilvl = pd.to_numeric(df[f"{slot}_ilvl"], errors="coerce")
        # Raider.IO reports 0 when the item level is unknown.
        df[f"{slot}_ilvl"] = ilvl.where(ilvl > 0)
        # "<spec> <class>", e.g. "Frost Mage": a spec name alone is ambiguous (Frost Mage / Frost Death Knight).
        df[f"{slot}_label"] = df[f"{slot}_spec"] + " " + df[f"{slot}_class"]

    # Calendar columns are derived from local time: the day, weekday and hour of play are only
    # meaningful in the viewer's time zone, not in UTC.
    local = df["completed_at"].dt.tz_convert(timezone)
    df["completed_local"] = local
    df["date"] = local.dt.tz_localize(None).dt.normalize()  # naive midnight, directly comparable with filter dates
    df["week_start"] = df["date"] - pd.to_timedelta(df["date"].dt.day_of_week, unit="D")  # Monday of the week
    df["weekday"] = local.dt.day_of_week
    df["hour"] = local.dt.hour

    # Measures in minutes; a non-negative ``remaining_min`` means the run beat the keystone timer.
    df["clear_min"] = df["clear_time_ms"] / 60_000
    df["timer_min"] = df["keystone_time_ms"] / 60_000
    df["remaining_min"] = df["timer_min"] - df["clear_min"]
    df["avg_ilvl"] = df[[f"{slot}_ilvl" for slot in SLOT_ROLES]].mean(axis=1)  # missing item levels are skipped
    df["key_label"] = "+" + df["mythic_level"].astype(str)
    df["faction"] = df["faction"].fillna("unknown").astype(str).str.lower()
    df["faction_label"] = df["faction"].map(lambda code: FACTION_LABELS.get(code, code))
    df["affix"] = df["modifier_1"].fillna(UNKNOWN).astype(str)
    df["dps_specs"] = _sorted_join(df, [f"{slot}_label" for slot in DPS_SLOTS])
    df["dps_classes"] = _sorted_join(df, [f"{slot}_class" for slot in DPS_SLOTS])

    # One case-folded string with all five names per run turns the player filter into a single
    # vectorised substring search. The names are separated by a newline, which a single-line search
    # box cannot produce, so a query never matches across two names.
    names = [df[f"{slot}_name"] for slot in SLOT_ROLES]
    search = names[0]
    for name in names[1:]:
        search = search + "\n" + name
    df["player_search"] = search.str.casefold()
    return df, dropped


def build_members(runs: pd.DataFrame) -> pd.DataFrame:
    """Reshape runs into one row per team member (long format).

    The runs table is wide (five slots per row). Rankings by spec, class, player or race need every
    member as a separate row, so that a plain ``groupby`` works regardless of the slot a member is in.
    """
    shared = ["run", "clear_min", "remaining_min", "mythic_level"]
    parts = []
    for slot, role in SLOT_ROLES.items():
        part = runs[shared].copy()
        part["role"] = role
        for name in ("name", "race", "class", "spec", "label", "ilvl"):
            part[name] = runs[f"{slot}_{name}"]
        parts.append(part)
    members = pd.concat(parts, ignore_index=True)
    # Ranking label of a player; the class tells apart different characters that share a name.
    members["player"] = members["name"] + " (" + members["class"] + ")"
    return members


def compute_bounds(runs: pd.DataFrame, members: pd.DataFrame) -> DataBounds:
    """Collect value ranges used by the filter controls."""
    ilvl = runs["avg_ilvl"].dropna()
    return DataBounds(
        dates=tuple(pd.DatetimeIndex(runs["date"].unique()).sort_values()),
        key_min=int(runs["mythic_level"].min()),
        key_max=int(runs["mythic_level"].max()),
        ilvl_min=math.floor(ilvl.min()) if not ilvl.empty else 0,
        ilvl_max=math.ceil(ilvl.max()) if not ilvl.empty else 0,
        factions=tuple(runs["faction"].value_counts().index),  # most frequent first
        classes=tuple(sorted(members["class"].unique())),
    )


def _parse_date(value: Any, fallback: pd.Timestamp, label: str, bounds: DataBounds, alerts: list[Alert]) -> pd.Timestamp:
    """Parse a date control value and clamp it into the dataset range.

    A date outside the data is clamped and reported rather than rejected, so the dashboard keeps
    showing data and the user learns which date was used instead.
    """
    if is_missing(value) or value == "":
        return fallback
    try:
        parsed = pd.Timestamp(value).normalize()
    except (TypeError, ValueError):
        alerts.append(Alert("warning", f"{label} „{value}“ není platné datum; použito {fmt_date(fallback)}."))
        return fallback
    if parsed.tzinfo is not None:
        parsed = parsed.tz_localize(None)
    first, last = bounds.dates[0], bounds.dates[-1]
    if parsed < first or parsed > last:
        clamped = min(max(parsed, first), last)
        alerts.append(
            Alert(
                "warning",
                f"{label} {fmt_date(parsed)} je mimo rozsah dat ({fmt_date(first)} – {fmt_date(last)}); "
                f"použito {fmt_date(clamped)}.",
            )
        )
        return clamped
    return parsed


def build_filter(
    bounds: DataBounds,
    *,
    start: Any,
    end: Any,
    key_range: Any,
    factions: Any,
    classes: Any,
    min_ilvl: Any,
    player: Any,
) -> tuple[RunFilter, list[Alert]]:
    """Validate raw control values and turn them into a :class:`RunFilter`.

    The values arrive from the browser, so none of them is trusted. Recoverable problems are fixed
    and reported as warnings (reversed dates, values out of range). Input that cannot match any run
    (no faction, more classes than team members) is reported as an error and deliberately yields an
    empty selection, which every chart then explains with its "no data" message.
    """
    alerts: list[Alert] = []

    # Period: missing values fall back to the data range, dates are clamped and a reversed interval is swapped.
    start_date = _parse_date(start, bounds.dates[0], "Počáteční datum", bounds, alerts)
    end_date = _parse_date(end, bounds.dates[-1], "Koncové datum", bounds, alerts)
    if start_date > end_date:
        alerts.append(
            Alert(
                "warning",
                f"Počáteční datum ({fmt_date(start_date)}) je pozdější než koncové ({fmt_date(end_date)}); "
                "data byla pro výpočet prohozena.",
            )
        )
        start_date, end_date = end_date, start_date

    # Key levels: the pair is accepted in any order and clamped into the range present in the data.
    try:
        key_low, key_high = sorted(int(value) for value in key_range)
    except (TypeError, ValueError):
        alerts.append(Alert("warning", "Rozsah úrovně klíče je neplatný; použit celý rozsah."))
        key_low, key_high = bounds.key_min, bounds.key_max
    if key_low < bounds.key_min or key_high > bounds.key_max:
        key_low = min(max(key_low, bounds.key_min), bounds.key_max)
        key_high = min(max(key_high, bounds.key_min), bounds.key_max)
        alerts.append(
            Alert(
                "warning",
                f"Úroveň klíče musí být v rozsahu +{bounds.key_min} až +{bounds.key_max}; rozsah byl upraven.",
            )
        )

    # Factions: unknown codes are dropped; an empty choice matches no run by design.
    selected_factions = tuple(f for f in (factions or ()) if f in bounds.factions)
    if not selected_factions:
        alerts.append(Alert("error", "Není vybrána žádná frakce – vyberte alespoň jednu."))

    # Classes: de-duplicated (``dict.fromkeys`` keeps the order) and limited to classes present in the data.
    requested = list(dict.fromkeys(classes or ()))
    selected_classes = tuple(c for c in requested if c in bounds.classes)
    if len(selected_classes) < len(requested):
        alerts.append(Alert("warning", "Některé vybrané třídy v datech neexistují a byly ignorovány."))
    if len(selected_classes) > MAX_TEAM_SIZE:
        alerts.append(
            Alert(
                "error",
                f"Tým má pouze {MAX_TEAM_SIZE} členů – nelze současně vyžadovat "
                f"{len(selected_classes)} různých tříd.",
            )
        )

    # Minimum item level is optional; an unusable value switches the filter off instead of emptying the selection.
    ilvl_limit: float | None = None
    if not is_missing(min_ilvl) and min_ilvl != "":
        try:
            ilvl_value = float(min_ilvl)
        except (TypeError, ValueError):
            ilvl_value = math.nan
        if not math.isfinite(ilvl_value):
            alerts.append(Alert("warning", "Minimální item level musí být číslo; filtr nebyl použit."))
        elif not bounds.ilvl_min <= ilvl_value <= bounds.ilvl_max:
            alerts.append(
                Alert(
                    "warning",
                    f"Minimální item level {format_metric(ilvl_value, 'ilvl').removesuffix(',0')} je mimo rozsah dat "
                    f"({bounds.ilvl_min}–{bounds.ilvl_max}); filtr nebyl použit.",
                )
            )
        else:
            ilvl_limit = ilvl_value

    # Player query: trimmed and limited in length.
    query = str(player or "").strip()
    if len(query) > MAX_PLAYER_QUERY:
        query = query[:MAX_PLAYER_QUERY]
        alerts.append(Alert("warning", f"Hledané jméno bylo zkráceno na {MAX_PLAYER_QUERY} znaků."))

    run_filter = RunFilter(
        start=start_date.date().isoformat(),
        end=end_date.date().isoformat(),
        key_min=key_low,
        key_max=key_high,
        factions=selected_factions,
        classes=selected_classes,
        min_ilvl=ilvl_limit,
        player=query,
    )
    return run_filter, alerts


def filter_runs(runs: pd.DataFrame, run_filter: RunFilter) -> pd.DataFrame:
    """Return runs matching the filter (classes are combined with AND)."""
    mask = runs["date"].between(pd.Timestamp(run_filter.start), pd.Timestamp(run_filter.end))
    mask &= runs["mythic_level"].between(run_filter.key_min, run_filter.key_max)
    mask &= runs["faction"].isin(run_filter.factions)
    if run_filter.classes:
        # Every requested class must be played by at least one of the five members (AND across classes).
        class_columns = runs[[f"{slot}_class" for slot in SLOT_ROLES]]
        for class_name in run_filter.classes:
            mask &= class_columns.eq(class_name).any(axis=1)
    if run_filter.min_ilvl is not None:
        mask &= runs["avg_ilvl"].ge(run_filter.min_ilvl)
    if run_filter.player:
        # regex=False: the user's text is searched literally and never interpreted as a regular expression.
        mask &= runs["player_search"].str.contains(run_filter.player.casefold(), regex=False)
    return runs.loc[mask]


def select_runs(data: RunData, run_filter: RunFilter) -> Selection:
    """Apply the filter to runs and members.

    Members are selected through the ids of the matching runs, so both tables always describe the
    same set of runs.
    """
    runs = filter_runs(data.runs, run_filter)
    members = data.members[data.members["run"].isin(runs["run"])]
    return Selection(runs=runs, members=members, total_runs=len(data.runs), timezone=data.timezone)


def describe_selection(selection: Selection, run_filter: RunFilter) -> list[Alert]:
    """Explain empty or very small selections to the user."""
    count = len(selection.runs)
    if count == 0:
        if run_filter.player:
            return [
                Alert(
                    "error",
                    f"Hráč, jehož jméno obsahuje „{run_filter.player}“, se při zvolených filtrech "
                    "v žádném runu nevyskytuje.",
                )
            ]
        return [Alert("error", "Zvoleným filtrům neodpovídá žádný run – upravte je nebo je zrušte.")]
    if count < SMALL_SELECTION:
        return [
            Alert(
                "warning",
                f"Výběr obsahuje jen {fmt_int(count)} {runs_word(count)} – statistiky mohou být nespolehlivé.",
            )
        ]
    return []


def coerce_int(value: Any, *, minimum: int, maximum: int, default: int, label: str) -> tuple[int, Alert | None]:
    """Validate an integer control value; return the value to use and an optional alert.

    Used for the numeric inputs and sliders of the charts: a wrong value never breaks a chart - the
    default or the nearest allowed value is used and the alert tells the user why.
    """
    if is_missing(value) or value == "":
        return default, Alert(
            "warning", f"{label}: zadejte celé číslo {minimum}–{maximum}. Použita výchozí hodnota {default}."
        )
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number) or not number.is_integer():
        return default, Alert(
            "warning", f"{label}: hodnota „{value}“ není celé číslo. Použita výchozí hodnota {default}."
        )
    if not minimum <= number <= maximum:
        clamped = int(min(max(number, minimum), maximum))
        return clamped, Alert(
            "warning",
            f"{label}: hodnota {int(number)} je mimo povolený rozsah {minimum}–{maximum}. Použita hodnota {clamped}.",
        )
    return int(number), None


def choice(value: Any, options: Mapping[str, Any], default: str) -> str:
    """Return ``value`` if it is a known option key, otherwise ``default``.

    Guards dropdown and radio values received from the browser before they are used as dictionary
    keys or column names.
    """
    return value if isinstance(value, str) and value in options else default


def aggregate_runs(frame: pd.DataFrame, by: str | list[str], *, ilvl_column: str) -> pd.DataFrame:
    """Compute all supported metrics for each group of ``frame``.

    All metrics are computed in one pass, so a chart can sort by one of them and still show the
    others in its hover text. ``ilvl_column`` differs between the runs table (``avg_ilvl``) and the
    members table (``ilvl``).
    """
    # observed=True, sort=False: only groups that really occur, unsorted (every caller orders them itself).
    grouped = frame.groupby(by, observed=True, sort=False)
    return pd.DataFrame(
        {
            "count": grouped.size(),
            "median_time": grouped["clear_min"].median(),
            "best_time": grouped["clear_min"].min(),
            "median_remaining": grouped["remaining_min"].median(),
            "mean_key": grouped["mythic_level"].mean(),
            "max_key": grouped["mythic_level"].max(),
            "mean_ilvl": grouped[ilvl_column].mean(),
        }
    )


def category_order(frame: pd.DataFrame, column: str) -> list[str]:
    """Natural order of categories: key levels ascending, others by frequency."""
    if column == "key_label":
        return [f"+{level}" for level in sorted(frame["mythic_level"].unique())]
    return frame[column].value_counts().index.tolist()


def class_pairs(selection: Selection, mode: str) -> pd.DataFrame:
    """Count runs per class pair (columns ``a``, ``b``, ``count``, ``median_time``), most frequent first.

    ``all`` and ``dps`` count every unordered pair of distinct classes once per run, ``tank_healer``
    counts the ordered (tank class, healer class) pair of each run.
    """
    if mode == "tank_healer":
        runs = selection.runs
        frame = pd.DataFrame({"a": runs["tank_class"], "b": runs["healer_class"], "clear_min": runs["clear_min"]})
    else:
        members = selection.members
        if mode == "dps":
            members = members[members["role"] == "dps"]
        # A class counts once per run even when two members play it.
        unique = members.drop_duplicates(["run", "class"])[["run", "class", "clear_min"]]
        # A self-join on the run id yields every ordered pair of classes of a run. Keeping only
        # ``a < b`` leaves each unordered pair exactly once and removes pairs of a class with itself.
        joined = unique.merge(unique[["run", "class"]], on="run", suffixes=("_a", "_b"))
        frame = joined[joined["class_a"] < joined["class_b"]].rename(columns={"class_a": "a", "class_b": "b"})
    grouped = frame.groupby(["a", "b"], observed=True)
    pairs = pd.DataFrame({"count": grouped.size(), "median_time": grouped["clear_min"].median()}).reset_index()
    return pairs.sort_values(["count", "a", "b"], ascending=[False, True, True], ignore_index=True)


def class_presence(selection: Selection, mode: str) -> pd.Series:
    """Number of runs in which each class takes part in the given chord mode.

    Shown in the hover text of a chord segment, whose size (sum of displayed links) is not a run count.
    """
    if mode == "tank_healer":
        runs = selection.runs
        roles = [runs[["run", f"{role}_class"]].set_axis(["run", "class"], axis=1) for role in ("tank", "healer")]
        return pd.concat(roles).drop_duplicates().groupby("class").size()
    members = selection.members
    if mode == "dps":
        members = members[members["role"] == "dps"]
    return members.drop_duplicates(["run", "class"]).groupby("class").size()


@dataclass(frozen=True)
class Kpi:
    """Headline indicator shown above the charts."""

    label: str
    value: str
    detail: str
    hint: str
    compact: bool = False  # long textual value rendered with a smaller font


def compute_kpis(selection: Selection) -> list[Kpi]:
    """Compute the headline indicators for the current selection."""
    hints = {
        "runs": "Počet runů odpovídajících aktuálním filtrům.",
        "median": "Prostřední čas dokončení; rezerva je čas zbývající do limitu klíče.",
        "fastest": "Nejkratší čas dokončení ve výběru.",
        "highest": "Nejvyšší dokončená úroveň klíče (při shodě rozhoduje čas).",
        "ilvl": "Průměr item levelů všech pěti členů týmu; chybějící údaje jsou vynechány.",
        "tank": "Nejčastější tank specializace a podíl runů, ve kterých byla zastoupena.",
        "healer": "Nejčastější healer specializace a podíl runů, ve kterých byla zastoupena.",
    }
    runs = selection.runs
    total = selection.total_runs
    if runs.empty:
        # The same seven tiles with placeholders keep the layout stable when nothing matches the filters.
        labels = {
            "runs": "Runů ve výběru", "median": "Medián času", "fastest": "Nejrychlejší run",
            "highest": "Nejvyšší klíč", "ilvl": "Ø item level týmu", "tank": "Nejhranější tank",
            "healer": "Nejhranější healer",
        }
        return [
            Kpi(labels["runs"], "0", f"z {fmt_int(total)} runů", hints["runs"]),
            *(Kpi(labels[key], "—", "žádná data", hints[key]) for key in list(labels)[1:]),
        ]

    count = len(runs)
    fastest = runs.loc[runs["clear_min"].idxmin()]
    # Highest key first; among runs of the same level the fastest one wins.
    highest = runs.sort_values(["mythic_level", "clear_min"], ascending=[False, True]).iloc[0]
    tanks = runs["tank_label"].value_counts()
    healers = runs["healer_label"].value_counts()
    ilvl = runs["avg_ilvl"].dropna()
    return [
        Kpi("Runů ve výběru", fmt_int(count), f"z {fmt_int(total)} ({fmt_pct(count / total * 100)})", hints["runs"]),
        Kpi(
            "Medián času",
            fmt_duration(runs["clear_min"].median()),
            f"Ø rezerva {fmt_duration(runs['remaining_min'].mean())}",
            hints["median"],
        ),
        Kpi(
            "Nejrychlejší run",
            fmt_duration(fastest["clear_min"]),
            f"{fastest['key_label']} · {fmt_date(fastest['completed_local'])}",
            hints["fastest"],
        ),
        Kpi(
            "Nejvyšší klíč",
            highest["key_label"],
            f"{fmt_duration(highest['clear_min'])} · {fmt_date(highest['completed_local'])}",
            hints["highest"],
        ),
        Kpi(
            "Ø item level týmu",
            format_metric(ilvl.mean(), "ilvl") if not ilvl.empty else "—",
            f"medián {format_metric(ilvl.median(), 'ilvl')}" if not ilvl.empty else "údaj chybí",
            hints["ilvl"],
        ),
        Kpi("Nejhranější tank", tanks.index[0], f"{fmt_pct(tanks.iloc[0] / count * 100)} runů", hints["tank"], True),
        Kpi(
            "Nejhranější healer", healers.index[0], f"{fmt_pct(healers.iloc[0] / count * 100)} runů", hints["healer"], True
        ),
    ]


@dataclass(frozen=True)
class RunRow:
    """Display-ready row of the run leaderboard table."""

    rank: int
    key: str
    time: str
    remaining: str
    ilvl: str
    affix: str
    faction: str
    completed: str
    team: tuple[tuple[str, str, str, str], ...]  # (role, player name, spec label, class)


def top_runs(runs: pd.DataFrame, *, sort: str = "clear", descending: bool = False, limit: int = 15) -> list[RunRow]:
    """Return the first ``limit`` runs ordered by ``sort`` (ties broken by clear time).

    Sorting and limiting happen here on the server, so the browser receives only the rows it shows.
    """
    column = RUN_SORTS[sort][1]
    by = [column] if column == "clear_time_ms" else [column, "clear_time_ms"]
    ascending = [not descending] + [True] * (len(by) - 1)
    # na_position="last": runs without a value (unknown item level) never lead the table.
    ordered = runs.sort_values(by, ascending=ascending, na_position="last").head(limit)
    rows = []
    for rank, record in enumerate(ordered.to_dict("records"), start=1):
        team = tuple(
            (SLOT_ROLES[slot], record[f"{slot}_name"], record[f"{slot}_label"], record[f"{slot}_class"])
            for slot in SLOT_ROLES
        )
        rows.append(
            RunRow(
                rank=rank,
                key=record["key_label"],
                time=fmt_duration(record["clear_min"]),
                remaining=fmt_duration(record["remaining_min"]),
                ilvl=format_metric(record["avg_ilvl"], "ilvl"),
                affix=record["affix"],
                faction=record["faction_label"],
                completed=fmt_datetime(record["completed_local"]),
                team=team,
            )
        )
    return rows


# =============================================================================
# 4. Figure builders (Plotly only)
# =============================================================================
#
# Every builder is a pure function ``(Selection, ColorScheme, **options) -> ChartResult``: it does its
# own aggregation with pandas, assembles a ``plotly.graph_objects`` figure and returns notes for the
# user instead of rendering them. Nothing here uses Dash, so the builders can be tested and reused
# on their own - this is the separation of Plotly from Dash that the assignment asks for.
#
# Conventions shared by all charts:
# * Hover texts are Czech. Values are pre-formatted in Python, attached to the trace as ``customdata``
#   and referenced from ``hovertemplate`` as ``%{customdata[i]}``; the trailing ``<extra></extra>``
#   hides the secondary hover box with the trace name.
# * Text that originates in the data (player names etc.) is HTML-escaped, because Plotly interprets
#   a subset of HTML in labels and hover texts.
# * An empty selection never produces empty axes: ``message_figure`` says what happened instead.
# * Options are assumed to be valid here; the callbacks whitelist them before calling a builder.

NO_DATA = "Pro zvolené filtry nejsou k dispozici žádná data."


@dataclass
class ChartResult:
    """Figure together with notes that should be shown next to it."""

    figure: go.Figure
    notes: list[Alert] = field(default_factory=list)


def base_figure(scheme: ColorScheme, **layout: Any) -> go.Figure:
    """Empty figure with the scheme template and shared layout defaults."""
    figure = go.Figure()
    figure.update_layout(
        template=scheme.template,
        separators="," + NBSP,  # decimal comma and non-breaking thousands separator
        margin={"l": 12, "r": 16, "t": 40, "b": 12},
        # A horizontal legend above the plot leaves the full width of the card to the chart.
        legend={"orientation": "h", "x": 0, "y": 1.02, "yanchor": "bottom", "title": {"text": ""}},
        hoverlabel={"namelength": -1},  # never truncate series names in hover labels
    )
    figure.update_layout(**layout)  # chart-specific settings override the shared defaults
    return figure


def message_figure(scheme: ColorScheme, message: str) -> go.Figure:
    """Placeholder figure that only displays a message (empty selection, nothing above a threshold, error)."""
    figure = base_figure(scheme)
    figure.update_xaxes(visible=False)
    figure.update_yaxes(visible=False)
    figure.add_annotation(
        text=message,
        x=0.5,
        y=0.5,
        xref="paper",
        yref="paper",
        showarrow=False,
        font={"size": 15, "color": scheme.muted},
    )
    return figure


def apply_duration_axis(figure: go.Figure, axis: str, values: Iterable[float]) -> None:
    """Label a numeric minute axis with ``m:ss`` ticks."""
    finite = pd.Series(list(values), dtype=float).dropna()
    if finite.empty:
        return
    tickvals, ticktext = duration_ticks(finite.min(), finite.max())
    update = figure.update_xaxes if axis == "x" else figure.update_yaxes
    update(tickvals=tickvals, ticktext=ticktext)


def apply_value_axis(figure: go.Figure, values: pd.Series, metric: Metric, axis: str = "x") -> None:
    """Configure the value axis of a bar chart for the given metric."""
    update = figure.update_xaxes if axis == "x" else figure.update_yaxes
    if metric.zero_based:
        # Extra headroom keeps the outside value labels inside the plot area.
        update(title={"text": metric.label}, range=[0, float(values.max()) * 1.18])
        if metric.kind == "percent":
            # Every tick carries the unit. Decimals are left to Plotly: shares of single players are far
            # below 1 %, so an integer format would label all ticks "0".
            update(ticksuffix=f"{NBSP}%")
        else:
            update(tickformat=",d")
        return
    # Durations, key levels and item levels differ only slightly between items, so the axis is zoomed
    # to the data range (padded for the value labels) and its title states that it does not start at zero.
    low, high = float(values.min()), float(values.max())
    pad = max((high - low) * 0.25, 0.5 if metric.kind == "duration" else 0.3)
    update(title={"text": f"{metric.label} (osa nezačíná nulou)"}, range=[low - pad, high + pad * 1.6])
    if metric.kind == "duration":
        apply_duration_axis(figure, axis, [low - pad, high + pad * 1.6])


def escape(series: pd.Series) -> pd.Series:
    """HTML-escape strings that are embedded into Plotly hover templates.

    Names come from an external API and Plotly renders a subset of HTML, so they are never inserted raw.
    """
    return series.astype(str).map(html_lib.escape)


def run_hover_text(runs: pd.DataFrame) -> pd.Series:
    """Detailed hover text (HTML) describing each run and its team.

    The complete text is prepared in Python because a hover template can neither format durations
    as m:ss nor list the five team members.
    """
    def member(slot: str) -> pd.Series:
        return escape(runs[f"{slot}_name"]) + " · " + escape(runs[f"{slot}_label"])

    return (
        "<b>" + runs["key_label"] + " · " + runs["clear_min"].map(fmt_duration) + "</b>"
        + " (rezerva " + runs["remaining_min"].map(fmt_duration) + ")<br>"
        + "Ø item level: " + runs["avg_ilvl"].map(lambda v: format_metric(v, "ilvl")) + "<br>"
        + "Dokončeno: " + runs["completed_local"].map(fmt_datetime) + "<br>"
        + "Affix týdne: " + escape(runs["affix"]) + " · frakce: " + runs["faction_label"] + "<br>"
        + "<br>Tank: " + member("tank")
        + "<br>Healer: " + member("healer")
        + "<br>DPS: " + member("dps_1")
        + "<br>DPS: " + member("dps_2")
        + "<br>DPS: " + member("dps_3")
    )


def build_timeline_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    metric: str = "count",
    granularity: str = "day",
    split: str = "none",
    cumulative: bool = False,
) -> ChartResult:
    """Line chart of a metric over days or weeks, optionally split by a category.

    A line chart is used because the x axis is continuous time and the development matters more than
    single values.
    """
    runs = selection.runs
    if runs.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    notes: list[Alert] = []
    info = METRICS[metric]
    # A running total of medians, means or maxima is meaningless, so the switch is honoured for counts
    # only and the user is told why it was ignored.
    if cumulative and metric != "count":
        notes.append(
            Alert("info", "Kumulativní součet má smysl jen pro metriku „Počet runů“ – pro zvolenou metriku je vypnut.")
        )
        cumulative = False

    weekly = granularity == "week"
    period = "week_start" if weekly else "date"
    # A continuous range of periods: days or weeks without runs must still appear on the axis.
    periods = pd.date_range(runs[period].min(), runs[period].max(), freq="7D" if weekly else "D")
    if weekly:
        # Weeks start on Monday; a selection that begins or ends mid-week has incomplete edge weeks.
        first, last = runs["date"].min(), runs["date"].max()
        if first.weekday() != 0 or last.weekday() != 6:
            notes.append(
                Alert(
                    "info",
                    f"Krajní týdny mohou být neúplné – výběr obsahuje dny {fmt_date(first)} až {fmt_date(last)}.",
                )
            )

    # One trace per category (or a single trace for all runs); categories can be toggled in the legend.
    if split == "none":
        groups = [("Všechny runy", runs)]
        colors = [scheme.accent]
    else:
        order = category_order(runs, split)
        groups = [(name, runs[runs[split] == name]) for name in order]
        colors = [scheme.color(i) for i in range(len(order))]

    # "x unified" shows a single hover box with all series of the hovered period, which makes them easy to compare.
    figure = base_figure(scheme, hovermode="x unified")
    all_values: list[float] = []
    for (name, frame), color in zip(groups, colors, strict=True):
        # Periods without runs get count 0; the other metrics stay missing there and interrupt the line
        # (connectgaps=False) instead of being interpolated across the gap.
        stats = aggregate_runs(frame, period, ilvl_column="avg_ilvl").reindex(periods)
        stats["count"] = stats["count"].fillna(0)
        values = stats[metric].cumsum() if cumulative else stats[metric]
        all_values.extend(values.dropna().tolist())
        # Hover shows the formatted metric together with the number of runs it is based on.
        customdata = np.column_stack(
            [stats["count"].map(fmt_int), values.map(lambda v: format_metric(v, info.kind))]
        )
        prefix = "" if split == "none" else f"<b>{html_lib.escape(str(name))}</b>: "
        figure.add_trace(
            go.Scatter(
                x=periods,
                y=values,
                name=str(name),
                mode="lines+markers",
                line={"width": 2.5, "color": color, "shape": "linear"},
                marker={"size": 6 if not weekly else 9, "color": color},
                connectgaps=False,
                customdata=customdata,
                hovertemplate=prefix + info.label + ": %{customdata[1]} (runů v období: %{customdata[0]})<extra></extra>",
            )
        )

    # d3 time formats: "%-d" and "%-m" print numbers without zero padding, "%A" is the weekday name
    # translated by the Czech locale from GRAPH_CONFIG.
    figure.update_xaxes(
        type="date",
        tickformat="%-d. %-m.",
        hoverformat="Týden od %-d. %-m. %Y" if weekly else "%A %-d. %-m. %Y",
        title={"text": "Týden (začátek v pondělí)" if weekly else "Den dokončení"},
    )
    y_title = info.label + (" – kumulativně" if cumulative else "")
    figure.update_yaxes(title={"text": y_title}, rangemode="tozero" if info.zero_based else "normal")
    if info.kind == "count":
        figure.update_yaxes(tickformat=",d")
    if info.kind == "duration":
        apply_duration_axis(figure, "y", all_values)
    figure.update_layout(showlegend=split != "none")  # a legend with a single series would only take space
    return ChartResult(figure, notes)


def build_leaderboard_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    dimension: str = "spec",
    role: str = ALL,
    metric: str = "count",
    top_n: int = 10,
    descending: bool = True,
    class_colors: bool = True,
) -> ChartResult:
    """Horizontal bar ranking of specs, classes, players or races.

    Bars are horizontal because the item labels (spec, class and player names) are long and a ranking
    reads naturally from top to bottom.
    """
    members = selection.members
    if role != ALL:
        members = members[members["role"] == role]
    if members.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    notes: list[Alert] = []
    info = METRICS[metric]
    column = LEADER_COLUMNS[dimension]
    # A run with two identical DPS specs must count only once for that spec.
    unique = members.drop_duplicates([column, "run"])
    stats = aggregate_runs(unique, column, ilvl_column="ilvl")
    stats["share"] = stats["count"] / len(selection.runs) * 100
    stats["class"] = unique.groupby(column, observed=True, sort=False)["class"].first()  # for colouring the bars

    # Medians and means of a handful of runs are noise, so small groups are hidden for such metrics;
    # counts and shares are exact for any group size and are always shown.
    if not info.zero_based:
        small = stats["count"] < MIN_GROUP_RUNS
        if small.any():
            notes.append(
                Alert(
                    "info",
                    f"Skryto {fmt_int(small.sum())} položek s méně než {MIN_GROUP_RUNS} runy (nespolehlivá statistika).",
                )
            )
            stats = stats[~small]
    stats = stats.dropna(subset=[metric])
    if stats.empty:
        return ChartResult(message_figure(scheme, f"Žádná položka nemá alespoň {MIN_GROUP_RUNS} runů."), notes)

    # Ties in the chosen metric are broken by the number of runs.
    stats = stats.sort_values([metric, "count"], ascending=[not descending, False]).head(top_n)
    # A race is played by several classes, so races always use the single accent colour.
    if class_colors and dimension != "race":
        colors: Any = [CLASS_COLORS.get(name, scheme.accent) for name in stats["class"]]
    else:
        colors = scheme.accent
    # The hover text lists all metrics, whichever of them is used for sorting.
    customdata = np.column_stack(
        [
            stats["count"].map(fmt_int),
            stats["share"].map(fmt_pct),
            stats["median_time"].map(fmt_duration),
            stats["best_time"].map(fmt_duration),
            stats["mean_key"].map(lambda v: format_metric(v, "level")),
            stats["max_key"].map(lambda v: format_metric(v, "level")),
            stats["mean_ilvl"].map(lambda v: format_metric(v, "ilvl")),
            stats["median_remaining"].map(fmt_duration),
        ]
    )
    figure = base_figure(scheme, showlegend=False, bargap=0.25)
    figure.add_trace(
        go.Bar(
            x=stats[metric],
            y=stats.index.astype(str),
            orientation="h",
            marker={"color": colors, "line": {"color": scheme.border_strong, "width": 1}},
            text=[format_metric(value, info.kind) for value in stats[metric]],
            textposition="outside",
            cliponaxis=False,  # value labels may reach beyond the plot area without being cut off
            customdata=customdata,
            hovertemplate=(
                "<b>%{y}</b><br>"
                "Počet runů: %{customdata[0]} (%{customdata[1]} výběru)<br>"
                "Medián času: %{customdata[2]} · nejrychlejší: %{customdata[3]}<br>"
                "Medián rezervy: %{customdata[7]}<br>"
                "Úroveň klíče: Ø %{customdata[4]} · max %{customdata[5]}<br>"
                "Ø item level: %{customdata[6]}<extra></extra>"
            ),
        )
    )
    # "reversed" puts the first item of the ranking on top; the "category" type stops Plotly from
    # interpreting labels as numbers or dates.
    figure.update_yaxes(autorange="reversed", automargin=True, title=None, type="category", ticksuffix="  ")
    apply_value_axis(figure, stats[metric], info)
    return ChartResult(figure, notes)


def _share_source(selection: Selection, dimension: str) -> tuple[pd.DataFrame, str, str | None, str]:
    """Frame, category column, class column and counted unit for the share chart.

    Run-level categories are counted per run, member-level ones (DPS classes, races) per player,
    which is why the counted unit differs.
    """
    runs, members = selection.runs, selection.members
    if dimension == "tank":
        return runs, "tank_label", "tank_class", "runů"
    if dimension == "healer":
        return runs, "healer_label", "healer_class", "runů"
    if dimension == "dps_class":
        return members[members["role"] == "dps"], "class", "class", "DPS hráčů"
    if dimension == "key":
        return runs, "key_label", None, "runů"
    if dimension == "affix":
        return runs, "affix", None, "runů"
    if dimension == "faction":
        return runs, "faction_label", None, "runů"
    return members, "race", None, "hráčů"


def build_share_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    dimension: str = "tank",
    max_slices: int = 8,
    labels: str = "label",
    class_colors: bool = True,
) -> ChartResult:
    """Treemap with the composition of the selection by a category.

    A treemap is used instead of a pie chart: areas of many categories are easier to compare than
    angles and the labels fit inside the tiles.
    """
    frame, column, class_column, unit = _share_source(selection, dimension)
    if frame.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    notes: list[Alert] = []
    grouped = frame.groupby(column, observed=True)
    stats = pd.DataFrame({"count": grouped.size(), "median_time": grouped["clear_min"].median()})
    # Key levels keep their natural order ("+16" < "+17" ...), other categories go from the most frequent.
    if dimension == "key":
        stats = stats.sort_index(key=lambda index: index.str[1:].astype(int))
    else:
        stats = stats.sort_values("count", ascending=False)

    # Too many tiles are unreadable: the tail is merged into one "Ostatní (n)" tile. Its median is
    # recomputed from the underlying rows, because a median of the group medians would be wrong.
    if len(stats) > max_slices:
        head, tail = stats.iloc[: max_slices - 1], stats.iloc[max_slices - 1 :]
        rest = frame[frame[column].isin(tail.index)]
        other = pd.DataFrame(
            {"count": [tail["count"].sum()], "median_time": [rest["clear_min"].median()]},
            index=[f"{OTHERS} ({len(tail)})"],
        )
        stats = pd.concat([head, other])

    # Colours: in-game class colours where a category belongs to a class, an ordered scale for key
    # levels (an ordinal variable) and the qualitative palette otherwise.
    if class_column and class_colors:
        class_of = dict(zip(frame[column], frame[class_column], strict=True))
        colors = [CLASS_COLORS.get(class_of.get(name, ""), scheme.muted) for name in stats.index]
    elif dimension == "key":
        colors = scheme.ordinal_colors(len(stats))
    else:
        colors = [scheme.color(i) for i in range(len(stats))]

    # Member-level categories count players, not runs - say so, otherwise the totals look wrong.
    if dimension == "dps_class":
        notes.append(Alert("info", "Každý run má tři DPS hráče – započítán je každý z nich."))
    elif dimension == "race":
        notes.append(Alert("info", "Započítán je každý z pěti členů týmu."))

    total = int(stats["count"].sum())
    figure = base_figure(
        scheme,
        uniformtext={"minsize": 10, "mode": "hide"},  # a label that would not fit at 10 px is hidden, not shrunk
        margin={"l": 12, "r": 12, "t": 36, "b": 12},
    )
    figure.add_trace(
        go.Treemap(
            labels=stats.index.astype(str),
            parents=[""] * len(stats),  # a single level: every tile is a top-level item
            values=stats["count"],
            sort=False,  # keep the order computed above
            textinfo={"none": "none", "percent": "percent entry", "label": "label+percent entry"}[labels],
            marker={"colors": colors, "line": {"color": scheme.surface, "width": 2}},
            customdata=np.column_stack([stats["count"].map(fmt_int), stats["median_time"].map(fmt_duration)]),
            hovertemplate=(
                "<b>%{label}</b><br>Počet " + unit + ": %{customdata[0]}"
                + "<br>Podíl: %{percentEntry:.1%}<br>Medián času: %{customdata[1]}<extra></extra>"
            ),
        )
    )
    # The total above the treemap gives the percentages an absolute meaning. It sits a fixed number of
    # pixels above the plot area (``yshift``), inside the top margin: an offset in paper coordinates
    # would grow with the height of the chart and push the text out of the figure.
    figure.add_annotation(
        text=f"Celkem: <b>{fmt_int(total)}</b> {runs_word(total) if unit == 'runů' else unit}",
        x=0,
        y=1,
        xref="paper",
        yref="paper",
        xanchor="left",
        yanchor="bottom",
        yshift=8,
        showarrow=False,
        font={"size": 13, "color": scheme.muted},
    )
    return ChartResult(figure, notes)


def build_heatmap_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    mode: str = "weekday_hour",
    metric: str = "count",
) -> ChartResult:
    """Heatmap of a metric across two categorical dimensions.

    Three views share one implementation: they differ only in the source frame, the two columns and
    the axis labels, which the first block below selects. A heatmap suits them because both
    dimensions are categorical and the interesting thing is the pattern across all combinations.
    """
    if selection.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    notes: list[Alert] = []
    # With key levels on the x axis every cell of a column has the same key level, so its mean says nothing.
    if mode == "dps_key" and metric == "mean_key":
        notes.append(
            Alert("info", "Průměrná úroveň klíče nedává smysl, když je úroveň klíče na ose; zobrazen je počet runů.")
        )
        metric = "count"
    info = METRICS[metric]

    runs = selection.runs
    # Each mode defines the source frame, the x/y columns, the order and labels of both axes and the
    # headline of the hover text.
    if mode == "weekday_hour":
        frame, x_column, y_column = runs, "hour", "weekday"
        x_order, y_order = list(range(24)), list(range(7))  # the full grid, including hours nobody played
        x_labels, y_labels = [str(hour) for hour in x_order], list(WEEKDAYS)
        x_title, y_title = f"Hodina dokončení ({selection.timezone})", ""
        cell = "<b>%{y}</b>, %{x}:00–%{x}:59"
    elif mode == "tank_healer":
        frame, x_column, y_column = runs, "healer_label", "tank_label"
        x_order = runs[x_column].value_counts().index.tolist()
        y_order = runs[y_column].value_counts().index.tolist()
        x_labels, y_labels = x_order, y_order
        x_title, y_title = "Healer", "Tank"
        cell = "<b>%{y}</b> + <b>%{x}</b>"
    else:
        # Member-level view: a DPS class counts once per run even when two DPS players share it.
        frame = selection.members[selection.members["role"] == "dps"].drop_duplicates(["run", "class"])
        x_column, y_column = "mythic_level", "class"
        x_order = sorted(frame["mythic_level"].unique())
        y_order = frame[y_column].value_counts().index.tolist()
        x_labels, y_labels = [f"+{level}" for level in x_order], y_order
        x_title, y_title = "Úroveň klíče", "DPS třída"
        cell = "<b>%{y}</b> · klíč %{x}"

    grouped = frame.groupby([y_column, x_column], observed=True)
    # Pivot to a matrix and reindex it to the full grid, so that combinations without runs are explicit zeros.
    counts = grouped.size().unstack(x_column).reindex(index=y_order, columns=x_order).fillna(0)
    if metric == "count":
        values = counts
    elif metric == "column_share":
        # Share within each column, e.g. which DPS classes are popular at a given key level.
        totals = counts.sum(axis=0)
        values = counts.div(totals.where(totals > 0), axis=1) * 100
    else:
        source = grouped["clear_min"].median() if metric == "median_time" else grouped["mythic_level"].mean()
        values = source.unstack(x_column).reindex(index=y_order, columns=x_order)
        # A median or mean of one or two runs would stand out as an extreme colour, so such cells are
        # blanked and the note says why.
        sparse = counts < MIN_CELL_RUNS
        if (sparse & values.notna()).to_numpy().any():
            notes.append(Alert("info", f"Buňky s méně než {MIN_CELL_RUNS} runy jsou kvůli spolehlivosti skryty."))
        values = values.mask(sparse)

    value_text = values.map(lambda v: format_metric(v, info.kind))
    # For a heatmap customdata has the shape (rows, columns, 2): formatted value and run count of every cell.
    customdata = np.dstack([value_text.to_numpy(dtype=object), counts.map(fmt_int).to_numpy(dtype=object)])
    colorbar: dict[str, Any] = {"title": {"text": info.label, "side": "right"}, "thickness": 12}
    # The colour bar of a duration metric gets the same m:ss tick labels as duration axes.
    if info.kind == "duration" and values.notna().to_numpy().any():
        tickvals, ticktext = duration_ticks(np.nanmin(values.to_numpy()), np.nanmax(values.to_numpy()), target=5)
        colorbar.update(tickvals=tickvals, ticktext=ticktext)
    # Numbers written into the cells are legible only in small grids (7 × 24 would be too dense).
    show_text = len(x_order) * len(y_order) <= 120

    figure = base_figure(scheme, margin={"l": 12, "r": 12, "t": 24, "b": 12})
    figure.add_trace(
        go.Heatmap(
            z=values.to_numpy(dtype=float),
            x=x_labels,
            y=y_labels,
            colorscale=list(scheme.sequential),
            xgap=2,  # thin gaps separate the cells
            ygap=2,
            hoverongaps=False,  # blank (missing) cells show no hover box
            colorbar=colorbar,
            customdata=customdata,
            text=value_text.to_numpy() if show_text else None,
            texttemplate="%{text}" if show_text else None,
            textfont={"size": 10},
            hovertemplate=cell + "<br>" + info.label + ": %{customdata[0]}<br>Počet runů: %{customdata[1]}<extra></extra>",
        )
    )
    # Categorical axes keep the order given above; the reversed y axis puts the first row (Monday or
    # the most frequent category) on top.
    figure.update_xaxes(type="category", title={"text": x_title}, showgrid=False)
    figure.update_yaxes(type="category", title={"text": y_title}, autorange="reversed", showgrid=False, automargin=True)
    return ChartResult(figure, notes)


def build_distribution_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    group: str = "key_label",
    kind: str = "box",
    points: str = "outliers",
) -> ChartResult:
    """Box or violin plots of clear times grouped by a category.

    The raw clear times are passed to Plotly, which computes quartiles, fences and densities itself.
    A box plot summarises each group; a violin additionally shows the shape of its distribution.
    """
    runs = selection.runs
    if runs.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    notes: list[Alert] = []
    # Thousands of individual SVG markers make the browser sluggish, so "all points" is refused for
    # large selections and replaced by outliers with an explanation.
    if points == "all" and len(runs) > MAX_POINTS_ALL:
        notes.append(
            Alert(
                "warning",
                f"Vykreslení všech {fmt_int(len(runs))} runů by bylo příliš pomalé (limit {fmt_int(MAX_POINTS_ALL)}); "
                "zobrazeny jsou jen odlehlé hodnoty. Zužte výběr filtry.",
            )
        )
        points = "outliers"
    point_mode: Any = {"none": False, "outliers": "outliers", "all": "all"}[points]

    # Key levels keep their natural order and get an ordered colour scale; other groups are sorted
    # from the fastest median so the chart reads as a ranking.
    if group == "key_label":
        order = category_order(runs, group)
        colors = scheme.ordinal_colors(len(order))
    else:
        order = runs.groupby(group)["clear_min"].median().sort_values().index.tolist()
        colors = [scheme.color(i) for i in range(len(order))]

    figure = base_figure(scheme, showlegend=False, hovermode="x")
    summary = []
    for name, color in zip(order, colors, strict=True):
        values = runs.loc[runs[group] == name, "clear_min"]
        common = {
            "y": values,
            "name": name,
            "marker": {"color": color, "size": 3, "opacity": 0.55},
            "line": {"color": color},
            # The built-in hover would print the statistics as decimal minutes; a formatted summary
            # is provided by the extra trace below instead.
            "hoverinfo": "skip",
        }
        if kind == "violin":
            # spanmode="hard" ends the density at the fastest and slowest run instead of extending it beyond the data.
            figure.add_trace(
                go.Violin(**common, points=point_mode, box={"visible": True}, meanline={"visible": True}, spanmode="hard")
            )
        else:
            # boxmean draws the mean next to the median; points are spread sideways only when all of them are shown.
            figure.add_trace(
                go.Box(**common, boxpoints=point_mode, boxmean=True, jitter=0.4 if points == "all" else 0, pointpos=0)
            )
        quartiles = values.quantile([0.0, 0.25, 0.5, 0.75, 1.0]).tolist()
        summary.append((name, len(values), quartiles, values.mean()))

    # Invisible markers carry a Czech hover summary for each group: one transparent marker sits at the
    # median of every group and, thanks to hovermode="x", responds anywhere in the column of that group.
    figure.add_trace(
        go.Scatter(
            x=[name for name, *_ in summary],
            y=[quartiles[2] for _, _, quartiles, _ in summary],
            mode="markers",
            marker={"size": 24, "opacity": 0},
            customdata=[
                [
                    f"{fmt_int(n)} {runs_word(n)}",
                    *(fmt_duration(q) for q in quartiles),
                    fmt_duration(mean),
                    html_lib.escape(str(name)),
                ]
                for name, n, quartiles, mean in summary
            ],
            hovertemplate=(
                "<b>%{customdata[7]}</b> · %{customdata[0]}<br>"
                "Medián: %{customdata[3]} · průměr: %{customdata[6]}<br>"
                "Kvartily (Q1–Q3): %{customdata[2]} – %{customdata[4]}<br>"
                "Nejrychlejší: %{customdata[1]} · nejpomalejší: %{customdata[5]}<extra></extra>"
            ),
        )
    )
    # Reference line at the keystone timer: it shows how much reserve the groups have.
    timer = float(runs["timer_min"].max())
    figure.add_hline(
        y=timer,
        line={"color": scheme.danger, "dash": "dash", "width": 1.5},
        annotation_text=f"Časový limit {fmt_duration(timer)}",
        annotation_position="top left",
        annotation_font_color=scheme.danger,
    )
    # The sample size under every label warns against over-interpreting a box based on a few runs.
    figure.update_xaxes(
        type="category",
        categoryorder="array",
        categoryarray=order,
        tickvals=order,
        ticktext=[f"{name}<br>n = {fmt_int(n)}" for name, n, _, _ in summary],
        title={"text": DISTRIBUTION_GROUPS[group]},
    )
    figure.update_yaxes(title={"text": "Čas dokončení"})
    apply_duration_axis(figure, "y", [runs["clear_min"].min(), timer])  # ticks from the fastest run up to the timer
    return ChartResult(figure, notes)


def build_scatter_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    color_by: str = "key_label",
    max_points: int = 3000,
    trend: bool = True,
) -> ChartResult:
    """Scatter plot of team item level against clear time with optional trend line.

    Every point is one run, so this chart exposes individual records: the hover text of a point
    describes the run and its complete team.
    """
    if selection.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    runs = selection.runs.dropna(subset=["avg_ilvl"])
    if runs.empty:
        return ChartResult(message_figure(scheme, "Vybrané runy nemají platný item level."))
    notes: list[Alert] = []
    # Fewer points keep the chart responsive. The seed is fixed, so the same runs are drawn after
    # every re-render and the points do not jump when another control changes.
    sample = runs
    if len(runs) > max_points:
        sample = runs.sample(n=max_points, random_state=SCATTER_SEED)
        notes.append(
            Alert(
                "info",
                f"Zobrazen náhodný vzorek {fmt_int(max_points)} z {fmt_int(len(runs))} runů; "
                "trend se počítá ze všech runů.",
            )
        )

    # One trace per category produces a legend whose items can be clicked to hide or isolate a category.
    order = category_order(sample, color_by)
    colors = [scheme.color(i) for i in range(len(order))]
    hover = run_hover_text(sample)
    figure = base_figure(scheme, hovermode="closest")
    for name, color in zip(order, colors, strict=True):
        part = sample[sample[color_by] == name]
        # SVG scatter instead of WebGL: works in browsers and VMs without GPU support.
        figure.add_trace(
            go.Scatter(
                x=part["avg_ilvl"],
                y=part["clear_min"],
                mode="markers",
                name=str(name),
                marker={"color": color, "size": 6, "opacity": 0.7},
                customdata=hover.loc[part.index],
                hovertemplate="%{customdata}<extra></extra>",
            )
        )

    # The default view starts at the 0.5th percentile of item level: a few badly geared outliers would
    # otherwise squeeze all other points to the right edge. They stay in the figure and a note says so.
    x_low = float(runs["avg_ilvl"].quantile(0.005)) - 0.5
    x_high = float(runs["avg_ilvl"].max()) + 0.5
    hidden = int((runs["avg_ilvl"] < x_low).sum())
    if hidden:
        notes.append(
            Alert(
                "info",
                f"{fmt_int(hidden)} {runs_word(hidden)} s velmi nízkým item levelem leží mimo výchozí zobrazení; "
                "zobrazíte je tlačítkem „Automatické měřítko“.",
            )
        )

    if trend:
        # Least-squares line fitted to all runs (not only the displayed sample). It needs a reasonable
        # number of runs and at least two distinct item levels.
        if len(runs) >= 10 and runs["avg_ilvl"].nunique() > 1:
            slope, intercept = np.polyfit(runs["avg_ilvl"], runs["clear_min"], 1)
            correlation = runs["avg_ilvl"].corr(runs["clear_min"])
            xs = np.array([x_low, x_high])
            figure.add_trace(
                go.Scatter(
                    x=xs,
                    y=slope * xs + intercept,
                    mode="lines",
                    name="Lineární trend",
                    line={"color": scheme.text, "dash": "dash", "width": 2},
                    hoverinfo="skip",
                )
            )
            seconds = slope * 60  # the slope is in minutes per item level; seconds are easier to read
            sign = "−" if seconds < 0 else "+"
            notes.append(
                Alert(
                    "info",
                    f"Trend: každý item level navíc znamená v průměru {sign}{fmt_float(abs(seconds), 1)} s "
                    f"času dokončení (korelace r = {fmt_float(correlation, 2)}).",
                )
            )
            # The key level is a confounding variable; the note explains it instead of letting the trend mislead.
            if runs["mythic_level"].nunique() > 1:
                notes.append(
                    Alert(
                        "info",
                        "Vyšší klíče hrají týmy s vyšším item levelem, ale trvají déle – trend je tím zkreslen. "
                        "Pro čistší srovnání zužte filtr úrovně klíče na jednu hodnotu.",
                    )
                )
        else:
            notes.append(Alert("info", "Pro výpočet trendu je ve výběru příliš málo runů."))

    figure.update_xaxes(title={"text": "Průměrný item level týmu"}, range=[x_low, x_high])
    figure.update_yaxes(title={"text": "Čas dokončení"})
    apply_duration_axis(figure, "y", runs["clear_min"])
    figure.update_layout(legend={"title": {"text": SCATTER_COLORS[color_by] + ": "}})
    return ChartResult(figure, notes)


def build_compositions_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    level: str = "spec",
    metric: str = "count",
    min_runs: int = 10,
    top_n: int = 10,
) -> ChartResult:
    """Ranking of team compositions (tank + healer + unordered trio of DPS).

    It answers which complete teams are played most often and which of them are the fastest.
    """
    runs = selection.runs
    if runs.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    info = METRICS[metric]
    # A composition is identified by the tank, the healer and the order-independent DPS trio (see ``prepare_runs``).
    keys = ["tank_label", "healer_label", "dps_specs"] if level == "spec" else ["tank_class", "healer_class", "dps_classes"]
    stats = aggregate_runs(runs, keys, ilvl_column="avg_ilvl").reset_index()
    total = len(stats)
    # Rare compositions are removed first, otherwise a single lucky run would top the "fastest" rankings.
    stats = stats[stats["count"] >= min_runs]
    if stats.empty:
        message = f"Žádné složení nemá alespoň {min_runs} {runs_word(min_runs)} – snižte minimální počet runů."
        return ChartResult(message_figure(scheme, message), [Alert("warning", message)])

    eligible = len(stats)
    ascending = info.kind == "duration"  # "best first": shortest times, but largest counts and key levels
    stats = stats.sort_values([metric, "count"], ascending=[ascending, False]).head(top_n)
    notes = [
        Alert(
            "info",
            f"Zobrazeno {len(stats)} z {fmt_int(eligible)} složení s alespoň {min_runs} {'runem' if min_runs == 1 else 'runy'} "
            f"(ve výběru je celkem {fmt_int(total)} různých složení).",
        )
    ]
    if info.kind == "duration" and runs["mythic_level"].nunique() > 1:
        notes.append(
            Alert("info", "Časy závisí na úrovni klíče – pro férové srovnání zužte filtr úrovně klíče na jednu hodnotu.")
        )

    # Two-line axis labels: tank and healer in bold, the DPS trio below them in a muted colour.
    labels = (
        "<b>" + escape(stats[keys[0]]) + " · " + escape(stats[keys[1]]) + "</b><br>"
        + f"<span style='color:{scheme.muted}'>" + escape(stats[keys[2]]) + "</span>"
    ).tolist()
    customdata = np.column_stack(
        [
            escape(stats[keys[0]]),
            escape(stats[keys[1]]),
            escape(stats[keys[2]]),
            stats["count"].map(fmt_int),
            stats["median_time"].map(fmt_duration),
            stats["best_time"].map(fmt_duration),
            stats["mean_key"].map(lambda v: format_metric(v, "level")),
            stats["max_key"].map(lambda v: format_metric(v, "level")),
        ]
    )
    figure = base_figure(scheme, showlegend=False, bargap=0.3)
    figure.add_trace(
        go.Bar(
            x=stats[metric],
            y=labels,
            orientation="h",
            marker={"color": scheme.accent, "line": {"color": scheme.border_strong, "width": 1}},
            text=[format_metric(value, info.kind) for value in stats[metric]],
            textposition="outside",
            cliponaxis=False,
            customdata=customdata,
            hovertemplate=(
                "<b>Tank:</b> %{customdata[0]}<br><b>Healer:</b> %{customdata[1]}<br>"
                "<b>DPS:</b> %{customdata[2]}<br><br>"
                "Počet runů: %{customdata[3]}<br>"
                "Medián času: %{customdata[4]} · nejrychlejší: %{customdata[5]}<br>"
                "Úroveň klíče: Ø %{customdata[6]} · max %{customdata[7]}<extra></extra>"
            ),
        )
    )
    figure.update_yaxes(autorange="reversed", automargin=True, type="category", title=None, ticksuffix="  ")
    apply_value_axis(figure, stats[metric], info)
    return ChartResult(figure, notes)


def class_color(scheme: ColorScheme, class_name: str, class_colors: bool) -> str:
    """In-game class colour or a stable colour from the scheme palette.

    Without in-game colours the position in the alphabetical list of classes selects the palette
    colour, so a class keeps its colour no matter which classes are currently displayed.
    """
    if class_colors:
        return CLASS_COLORS.get(class_name, scheme.muted)
    known = sorted(CLASS_COLORS)
    return scheme.color(known.index(class_name)) if class_name in known else scheme.muted


# --- Chord diagram -----------------------------------------------------------------------------
# Plotly has no chord trace, so the diagram is drawn by hand from ordinary ``Scatter`` traces in a
# Cartesian plane with hidden, equally scaled axes. It consists of
#   * ring segments - one filled polygon per class; its arc length is proportional to the class weight,
#   * ribbons       - one filled polygon per class pair, joining two segments through the centre,
#   * hover markers - invisible points along every segment that carry its hover text and, in
#                     ``customdata``, the class name used by the click-to-highlight callback,
#   * labels        - annotations outside the ring, moved apart where they would overlap.
# Angles are in radians, measured clockwise from 12 o'clock (see ``_polar``).
#
# Chord geometry in data units: ribbons end just inside the ring of class segments.
CHORD_RIBBON_RADIUS = 0.97
CHORD_RING = (1.0, 1.08)  # inner and outer radius of the ring
CHORD_LABEL_RADIUS = 1.14
CHORD_LABEL_SPACING = 0.12  # minimum vertical distance between labels on one side
CHORD_GAP = 0.025  # radians between segments


def _polar(angles: np.ndarray, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """Cartesian coordinates of angles measured clockwise from the top."""
    return radius * np.sin(angles), radius * np.cos(angles)


def _arc(start: float, end: float, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """Points of a circular arc; longer arcs get more points so that they stay smooth."""
    return _polar(np.linspace(start, end, max(4, int(abs(end - start) / 0.03))), radius)


def _to_centre(start: float, end: float, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """Quadratic Bézier between two points on the circle with the control point in the centre."""
    t = np.linspace(0, 1, 24)
    xs, ys = _polar(np.array([start, end]), radius)
    # B(t) = (1-t)^2 * P0 + 2(1-t)t * C + t^2 * P1; with the control point C in the origin the middle term vanishes.
    return (1 - t) ** 2 * xs[0] + t**2 * xs[1], (1 - t) ** 2 * ys[0] + t**2 * ys[1]


def _chord_label_positions(middles: Sequence[float]) -> list[tuple[float, float]]:
    """Label positions on the label circle, pushed down along it so that labels on one side do not overlap."""
    xs, ys = _polar(np.asarray(middles, dtype=float), CHORD_LABEL_RADIUS)
    positions = [(float(x), float(y)) for x, y in zip(xs, ys, strict=True)]
    # The right and the left half are handled separately, each from the top label downwards.
    for right_side in (True, False):
        side = sorted((i for i, (x, _) in enumerate(positions) if (x >= 0) == right_side), key=lambda i: -positions[i][1])
        previous = math.inf
        for i in side:
            # Keep the minimum distance below the previous label, then put the label back on the circle at that height.
            y = min(positions[i][1], previous - CHORD_LABEL_SPACING)
            x = math.sqrt(max(CHORD_LABEL_RADIUS**2 - y**2, 0.0)) * (1 if right_side else -1)
            positions[i] = (x, y)
            previous = y
    return positions


def build_chord_figure(
    selection: Selection,
    scheme: ColorScheme,
    *,
    mode: str = "all",
    min_share: float = CHORD_DEFAULT_SHARE["all"],
    highlight: str = CHORD_NONE,
    class_colors: bool = True,
) -> ChartResult:
    """Chord diagram of how often classes appear together in the same run.

    A chord diagram shows the "who plays with whom" relation among about a dozen classes in a single
    picture; the same numbers in a matrix would be much harder to read.
    """
    if selection.empty:
        return ChartResult(message_figure(scheme, NO_DATA))
    total_runs = len(selection.runs)
    pairs = class_pairs(selection, mode)
    pairs["share"] = pairs["count"] / total_runs * 100
    # Weak links are hidden: dozens of thin ribbons would turn the diagram into an unreadable tangle.
    links = pairs[pairs["share"] >= min_share].reset_index(drop=True)

    # How to read the diagram is not obvious, so the method is always explained in a note.
    methods = {
        "all": "Každý run započítá každou dvojici různých tříd svého týmu jednou; vazby třídy se sebou samou se "
        "nezobrazují.",
        "dps": "Každý run započítá každou dvojici různých tříd mezi svými třemi DPS jednou; vazby třídy se sebou "
        "samou se nezobrazují.",
        "tank_healer": "Každý run přispívá jednou dvojicí tank → healer; tank a healer stejné třídy tvoří smyčku "
        "u jednoho segmentu.",
    }
    notes = [
        Alert(
            "info",
            "Šířka pásu odpovídá počtu runů, v nichž se obě třídy potkaly; velikost segmentu je součet jeho "
            "zobrazených vazeb, nikoli počet runů. " + methods[mode] + " Četnost společného výskytu sama "
            "o sobě neprokazuje synergii.",
        )
    ]
    hidden = len(pairs) - len(links)
    if hidden:
        notes.append(Alert("info", f"Skryto {fmt_int(hidden)} slabších vazeb s podílem pod {fmt_int(min_share)} % runů."))
    if links.empty:
        message = f"Žádná vazba nedosahuje podílu {fmt_int(min_share)} % runů – snižte práh."
        return ChartResult(message_figure(scheme, message), notes)

    arrow = "→" if mode == "tank_healer" else "↔"
    top = links.head(5)
    strongest = (f"{row.a} {arrow} {row.b} ({fmt_pct(row.share)})" for row in top.itertuples(index=False))
    notes.append(Alert("info", "Nejčastější vazby: " + "; ".join(strongest) + "."))

    # Weight of a class = sum of its displayed links (a link counts for both of its classes). The
    # weight determines the size of the class segment; the heaviest class comes first.
    weights = pd.concat([links.groupby("a")["count"].sum(), links.groupby("b")["count"].sum()]).groupby(level=0).sum()
    weights = weights.sort_values(ascending=False, kind="stable")
    presence = class_presence(selection, mode)
    # Only a class that is actually drawn can be highlighted.
    active = highlight if highlight in weights.index else None
    if highlight not in (CHORD_NONE, None) and active is None:
        notes.append(Alert("info", f"Třída {highlight} nemá při zvoleném prahu žádnou vazbu, zvýraznění se nepoužije."))

    # Lay the segments out around the circle: arc length proportional to the weight, with small gaps
    # in between. The third value is a cursor marking how much of the segment ribbons have used so far.
    usable = 2 * math.pi - CHORD_GAP * len(weights)
    segments: dict[str, list[float]] = {}  # class -> [start, end, cursor]
    angle = 0.0
    for name, weight in weights.items():
        span = usable * weight / weights.sum()
        segments[name] = [angle, angle + span, angle]
        angle += span + CHORD_GAP

    figure = base_figure(
        scheme,
        showlegend=False,
        hovermode="closest",
        margin={"l": 8, "r": 8, "t": 8, "b": 8},
        # Hidden axes; the horizontal range is wider to leave room for the class labels.
        # scaleanchor ties the y scale to the x scale, so the circle stays round for any card size.
        # ``constrain="domain"`` makes Plotly keep both ranges and shrink the drawing area instead of
        # widening a range; a widened range would survive a resize of the window and leave the
        # diagram small until the next redraw.
        xaxis={"visible": False, "range": [-1.55, 1.55], "constrain": "domain"},
        yaxis={"visible": False, "range": [-1.3, 1.3], "scaleanchor": "x", "scaleratio": 1, "constrain": "domain"},
    )

    # Give every link a slice of both of its segments, proportional to the link's share of the class
    # weight. Links come sorted from the strongest, so the widest ribbons start each segment.
    ribbons = []
    for row in links.itertuples(index=False):
        ends = []
        for name in (row.a, row.b):
            start, end, cursor = segments[name]
            width = (end - start) * row.count / weights[name]
            ends.append((cursor, cursor + width))
            segments[name][2] = cursor + width
        ribbons.append((row, ends))

    # Thinner ribbons are drawn first so the strongest links stay on top.
    for row, ((a0, a1), (b0, b1)) in reversed(ribbons):
        # Closed outline of a ribbon: arc on segment A, curve through the centre to segment B, arc on
        # B and a curve back to the start.
        xs, ys = [], []
        for part in (
            _arc(a0, a1, CHORD_RIBBON_RADIUS),
            _to_centre(a1, b0, CHORD_RIBBON_RADIUS),
            _arc(b0, b1, CHORD_RIBBON_RADIUS),
            _to_centre(b1, a0, CHORD_RIBBON_RADIUS),
        ):
            xs.extend(part[0])
            ys.extend(part[1])
        # With a highlighted class its own ribbons become more opaque and all the others fade out.
        related = active is None or active in (row.a, row.b)
        # A ribbon takes the colour of its first class (the alphabetically first one, or the tank in the tank → healer mode).
        color = class_color(scheme, row.a, class_colors)
        title = f"Tank {row.a} → healer {row.b}" if mode == "tank_healer" else f"{row.a} ↔ {row.b}"
        figure.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="lines",
                fill="toself",
                fillcolor=color,
                line={"color": color, "width": 0.5},
                opacity=(0.5 if active is None else 0.85) if related else 0.06,
                hoveron="fills",  # the whole area of the ribbon responds to the mouse, not only its outline
                hoverinfo="text",
                text=(
                    f"<b>{html_lib.escape(title)}</b><br>{fmt_int(row.count)} {runs_word(int(row.count))} · "
                    f"{fmt_pct(row.share)} výběru<br>Medián času: {fmt_duration(row.median_time)}"
                ),
            )
        )

    marker_x, marker_y, marker_data = [], [], []
    for name, (start, end, _) in segments.items():
        color = class_color(scheme, name, class_colors)
        # Ring segment as a closed polygon: outer arc forwards, inner arc backwards.
        outer_x, outer_y = _arc(start, end, CHORD_RING[1])
        inner_x, inner_y = _arc(end, start, CHORD_RING[0])
        figure.add_trace(
            go.Scatter(
                x=np.concatenate([outer_x, inner_x, outer_x[:1]]),
                y=np.concatenate([outer_y, inner_y, outer_y[:1]]),
                mode="lines",
                fill="toself",
                fillcolor=color,
                line={"color": scheme.border_strong, "width": 0.5},
                opacity=1 if active in (None, name) else 0.35,
                hoverinfo="skip",
            )
        )
        # Invisible markers along the segment carry its hover text and click target.
        points = np.linspace(start, end, max(2, int((end - start) / 0.04)))
        px, py = _polar(points, sum(CHORD_RING) / 2)
        marker_x.extend(px)
        marker_y.extend(py)
        marker_data.extend([[name, fmt_int(weights[name]), fmt_int(presence.get(name, 0))]] * len(points))

    # Class labels. A label that had to be moved away from the middle of its segment gets a thin
    # leader line; ``None`` values separate the individual lines inside one trace.
    middles = [(start + end) / 2 for start, end, _ in segments.values()]
    leader_x: list[float | None] = []
    leader_y: list[float | None] = []
    for name, middle, (label_x, label_y) in zip(segments, middles, _chord_label_positions(middles), strict=True):
        ideal_x, ideal_y = _polar(np.array([middle]), CHORD_LABEL_RADIUS)
        if math.hypot(label_x - ideal_x[0], label_y - ideal_y[0]) > 0.02:
            ring_x, ring_y = _polar(np.array([middle]), CHORD_RING[1])
            leader_x += [float(ring_x[0]), label_x, None]
            leader_y += [float(ring_y[0]), label_y, None]
        figure.add_annotation(
            x=label_x,
            y=label_y,
            text=f"<b>{html_lib.escape(name)}</b>" if name == active else html_lib.escape(name),
            showarrow=False,
            xanchor="left" if label_x >= 0 else "right",
            yanchor="middle",
            font={"size": 12, "color": scheme.text if active in (None, name) else scheme.muted},
        )
    if leader_x:
        figure.add_trace(
            go.Scatter(x=leader_x, y=leader_y, mode="lines", line={"color": scheme.muted, "width": 0.8}, hoverinfo="skip")
        )

    # All hover markers form one trace that is added last, so it lies on top of the ring and receives
    # the hover and click events.
    role_text = {"all": "v týmu", "dps": "mezi DPS", "tank_healer": "jako tank nebo healer"}[mode]
    figure.add_trace(
        go.Scatter(
            x=marker_x,
            y=marker_y,
            mode="markers",
            marker={"size": 14, "opacity": 0},
            customdata=marker_data,
            hovertemplate=(
                "<b>%{customdata[0]}</b><br>Runů s touto třídou " + role_text + ": %{customdata[2]}<br>"
                "Součet zobrazených vazeb: %{customdata[1]}<br><i>Kliknutím zvýrazníte vazby třídy.</i><extra></extra>"
            ),
        )
    )
    return ChartResult(figure, notes)


# =============================================================================
# 5. Dash layout
# =============================================================================
#
# The layout only arranges components; it does no data processing. Component ids follow a convention
# the callbacks in section 6 rely on: ``f-*`` are the global filters, ``<chart>-graph`` and
# ``<chart>-notes`` hold the figure and the messages of a chart, ``<chart>-<option>`` are its local controls.

FILTER_STORE = "filter-store"  # id of the dcc.Store with the validated global filter

# Dashboard pages sized for one screen: (tab title, ids of the cards shown on the page). The pages are
# defined in this one place; the page sections, the tabs and the paging callbacks are generated from it.
PAGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Vývoj v čase", ("timeline", "heatmap")),
    ("Specializace a třídy", ("leaders", "share")),
    ("Časy a výkon", ("dist", "scatter")),
    ("Složení týmů", ("comps",)),
    ("Vazby mezi třídami", ("chord",)),
    ("Žebříček runů", ("runs",)),
)


def step_page(current: Any, step: int, count: int = len(PAGES)) -> int:
    """Return the page number reached from ``current`` by ``step``, kept within ``1..count``.

    ``current`` comes from the browser, so it is validated first; an unusable value means page 1.
    """
    page, _ = coerce_int(current, minimum=1, maximum=count, default=1, label="Strana")
    return min(max(page + step, 1), count)


def page_class(number: int, active: int) -> str:
    """CSS classes of a page section; inactive pages stay mounted but hidden.

    Hiding a page with CSS instead of removing it keeps every graph and control in the document:
    their state survives page switches and all callback inputs and outputs always exist.
    """
    layout = "double" if len(PAGES[number - 1][1]) > 1 else "single"
    return f"page {layout}" + ("" if number == active else " hidden")


# The stylesheet is embedded in the module (instead of an ``assets/`` folder) to honour the
# single-file requirement. All colours are CSS custom properties, so switching the colour scheme only
# swaps one class on the root element (see ``build_stylesheet``). The layout is a CSS grid filling
# the viewport: top bar, sidebar with the filters and a content column in which the active page takes
# the remaining height, so a page fits one screen without scrolling. The media queries at the end
# fall back to scrolling layouts on low or narrow screens.
# ``__FONT__`` is a placeholder filled by ``str.replace``: the braces of CSS rule out ``str.format``.
BASE_CSS = """
*, *::before, *::after { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body { font-family: __FONT__; }
.app { height: 100vh; display: grid; grid-template-rows: auto minmax(0, 1fr); overflow: hidden;
  background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.4;
  transition: background-color .2s ease, color .2s ease; }
.app a { color: var(--accent); }
.topbar { display: flex; flex-wrap: wrap; gap: 6px 28px; align-items: center; justify-content: space-between;
  padding: 10px 20px; background: var(--surface); border-bottom: 1px solid var(--border); }
.brand h1 { margin: 0; font-size: 20px; letter-spacing: .02em; }
.brand h1 span { color: var(--accent); }
.brand p { margin: 0; color: var(--muted); font-size: 12.5px; }
.scheme-picker { display: flex; align-items: center; gap: 12px; }
.workspace { display: grid; grid-template-columns: 310px minmax(0, 1fr); min-height: 0; }
.sidebar { min-height: 0; overflow-y: auto; padding: 14px 18px; background: var(--surface);
  border-right: 1px solid var(--border); display: flex; flex-direction: column; gap: 16px; }
.content { min-width: 0; min-height: 0; display: flex; flex-direction: column; gap: 12px; padding: 14px 18px;
  overflow: hidden; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 12px 16px;
  box-shadow: var(--shadow); min-width: 0; }
.card-header h2, .panel-header h2 { margin: 0; font-size: 16px; }
.subtitle { margin: 1px 0 0; color: var(--muted); font-size: 12.5px; }
.panel-header { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.filters { display: flex; flex-direction: column; gap: 12px; margin-top: 12px; }
.filters .pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.info summary { cursor: pointer; font-weight: 600; }
.info[open] summary { margin-bottom: 6px; }
.info ul { margin: 0; padding-left: 18px; color: var(--muted); font-size: 12.5px; }
.info li { margin: 3px 0; }
.info strong { color: var(--text); }
.control { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.control > label, .control-label { font-size: 11px; font-weight: 600; letter-spacing: .06em; text-transform: uppercase;
  color: var(--muted); }
.controls { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: flex-end; margin: 8px 0 6px; }
.controls .control { flex: 1 1 150px; }
.controls .control.slider { flex: 2 1 200px; }
.controls .control:has(> .options) { flex: 0 0 auto; }
.controls .options { flex-wrap: nowrap; white-space: nowrap; }
.text-input { width: 100%; height: 36px; padding: 6px 10px; border-radius: 8px; border: 1px solid var(--border-strong);
  background: var(--input-bg); color: var(--text); font: inherit; }
.text-input:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.text-input::placeholder { color: var(--muted); opacity: .8; }
.btn { height: 34px; padding: 0 14px; border-radius: 8px; border: 1px solid var(--accent); background: transparent;
  color: var(--accent); font: inherit; font-weight: 600; cursor: pointer; white-space: nowrap; }
.btn:hover:not(:disabled) { background: var(--accent-soft); }
.btn:disabled { opacity: .35; cursor: default; }
.btn-small { height: 30px; padding: 0 12px; font-size: 13px; }
.options { display: flex; flex-wrap: wrap; gap: 4px 14px; align-items: center; min-height: 34px; }
.options label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.options input { accent-color: var(--accent); margin: 0; }
.sidebar .options { column-gap: 12px; }
.filter-status { display: flex; flex-direction: column; gap: 8px; }
.status { margin: 0; color: var(--muted); }
.status strong { color: var(--text); font-size: 15px; }
.kpis { flex: none; display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 10px; }
.kpi { padding: 8px 12px; cursor: help; }
.kpi-label, .kpi-value, .kpi-detail { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.kpi-label { font-size: 10.5px; font-weight: 600; letter-spacing: .06em; text-transform: uppercase; color: var(--muted); }
.kpi-value { font-size: 20px; font-weight: 700; line-height: 1.3; }
.kpi-value.compact { font-size: 15px; padding: 3px 0 2px; }
.kpi-detail { font-size: 11.5px; color: var(--muted); }
.pager { flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px; }
.pager-nav { display: flex; align-items: center; gap: 8px; margin-left: auto; }
.page-tabs { flex: 1 1 auto; display: flex; flex-wrap: wrap; gap: 6px; }
.page-tabs label { display: inline-flex; align-items: center; height: 32px; padding: 0 13px; border-radius: 999px;
  border: 1px solid var(--border-strong); color: var(--muted); font-size: 13.5px; font-weight: 600; white-space: nowrap;
  cursor: pointer; user-select: none; }
.page-tabs label:hover { color: var(--text); border-color: var(--accent); }
.page-tabs label.selected, .page-tabs label:has(input:checked) { background: var(--accent); border-color: var(--accent);
  color: var(--surface); }
.page-tabs label.selected:hover, .page-tabs label:has(input:checked):hover { color: var(--surface); }
/* Dash 4 recolours a focused selected option with the accent colour, which would hide the active tab text. */
.page-tabs label.selected, .page-tabs label.selected * { color: var(--surface) !important; }
.page-tabs label:has(input:focus-visible) { outline: 2px solid var(--accent); outline-offset: 2px; }
.page-tabs .dash-options-list-option-wrapper, .page-tabs input { position: absolute; width: 1px; height: 1px;
  opacity: 0; overflow: hidden; }
.page-indicator { color: var(--muted); font-size: 13px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.page { flex: 1 1 auto; min-height: 0; display: grid; gap: 14px; }
.page.double { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.page.single { grid-template-columns: minmax(0, 1fr); }
.page.hidden { display: none; }
.chart-card { display: flex; flex-direction: column; min-height: 0; }
.graph-wrap { flex: 1 1 auto; position: relative; min-height: 200px; }
/* dcc.Loading puts an inline position on its wrapper, hence !important. */
.graph-loading { position: absolute !important; inset: 0; }
.graph { width: 100%; height: 100%; }
.table-area { flex: 1 1 auto; min-height: 0; overflow: auto; }
.alerts { display: flex; flex-direction: column; gap: 6px; }
.alerts:empty { display: none; }
.chart-card .alerts { margin-bottom: 6px; }
.alert { padding: 6px 12px; border-radius: 8px; border-left: 4px solid; font-size: 13px; }
.alert ul { margin: 4px 0 0; padding-left: 18px; }
.alert.collapsible summary { cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.alert.collapsible[open] .preview { display: none; }
.alert-info { border-color: var(--info); background: color-mix(in srgb, var(--info) 10%, transparent); }
.alert-warning { border-color: var(--warning); background: color-mix(in srgb, var(--warning) 13%, transparent); }
.alert-error { border-color: var(--danger); background: color-mix(in srgb, var(--danger) 14%, transparent); }
table.runs { width: 100%; border-collapse: collapse; font-size: 13px; }
table.runs th { position: sticky; top: 0; z-index: 1; background: var(--surface); text-align: left; font-size: 11px;
  letter-spacing: .05em; text-transform: uppercase; color: var(--muted); padding: 8px 10px;
  border-bottom: 1px solid var(--border-strong); white-space: nowrap; }
table.runs td { padding: 7px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
table.runs tbody tr:hover { background: var(--accent-soft); }
table.runs .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
table.runs .key { font-weight: 700; color: var(--accent); }
.member { display: flex; align-items: center; gap: 6px; white-space: nowrap; }
.member + .member { margin-top: 2px; }
.class-dot { width: 9px; height: 9px; border-radius: 50%; flex: none; box-shadow: 0 0 0 1px var(--border-strong); }
.spec { color: var(--muted); font-size: 12px; }
.empty { color: var(--muted); padding: 16px 4px; }
.footer { margin-top: auto; color: var(--muted); font-size: 11.5px; }
@media (max-width: 1499px) {
  .workspace { grid-template-columns: 270px minmax(0, 1fr); }
  .filters .pair { grid-template-columns: minmax(0, 1fr); gap: 12px; }
  .page-indicator { display: none; }
}
@media (max-height: 819px) { .brand p { display: none; } }
/* Wide but low screens: keep the sidebar, scroll the page content with fixed chart heights. */
@media (max-height: 719px) {
  .content { overflow-y: auto; }
  .pager { position: sticky; top: 0; z-index: 5; padding: 6px 0; background: var(--bg); }
  .page { flex: none; }
  .graph-wrap { flex: none; height: 400px; }
  .table-area { flex: none; max-height: 70vh; }
}
/* Narrow screens: fall back to a normally scrolling page. */
@media (max-width: 1199px) {
  .app { display: block; height: auto; min-height: 100vh; overflow: visible; }
  .workspace { display: block; }
  .sidebar { overflow: visible; border-right: 0; border-bottom: 1px solid var(--border); }
  .filters { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); align-items: start; }
  .filters .pair { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .content { overflow: visible; }
  .kpis { grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
  .page.double { grid-template-columns: minmax(0, 1fr); }
  .graph-wrap { flex: none; height: 440px; }
  .table-area { max-height: 75vh; }
}
""".replace("__FONT__", FONT_FAMILY)

# Arrow keys switch pages unless the user is interacting with a form control. The Dash core components
# offer no keyboard shortcuts, so a few lines of plain JavaScript translate the keys into clicks on the
# existing Previous/Next buttons - the paging logic itself stays in the Python callbacks.
PAGER_KEYS_SCRIPT = """<script>
document.addEventListener("keydown", function (event) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  var target = event.target;
  if (target && target.closest && target.closest(
    "input, textarea, select, [contenteditable], [role=slider], [role=combobox], [role=listbox], .dash-dropdown")) return;
  var button = document.getElementById(event.key === "ArrowLeft" ? "page-prev" : "page-next");
  if (button && !button.disabled) { button.click(); event.preventDefault(); }
});
</script>"""

# HTML shell of the application: it declares the document language as Czech and inlines the stylesheet
# and the script above. ``{%...%}`` are the insertion markers Dash requires; ``__STYLES__`` and
# ``__SCRIPTS__`` are filled in by ``create_app``.
INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="cs">
<head>
{%metas%}
<title>{%title%}</title>
{%favicon%}
{%css%}
<style>__STYLES__</style>
</head>
<body>
{%app_entry%}
<footer>
{%config%}
{%scripts%}
{%renderer%}
</footer>
__SCRIPTS__
</body>
</html>"""


def build_stylesheet() -> str:
    """Base CSS plus one class with CSS variables per colour scheme.

    All three schemes are shipped in the stylesheet, so switching between them needs no reload:
    the callback only changes the ``scheme-<key>`` class of the root element.
    """
    blocks = [BASE_CSS]
    for scheme in SCHEMES.values():
        declarations = "; ".join(f"{name}: {value}" for name, value in scheme.css_variables().items())
        # ``color-scheme`` makes the browser draw native widgets (scrollbars, number spinners) dark or light as well.
        blocks.append(f".scheme-{scheme.key} {{ {declarations}; color-scheme: {'dark' if scheme.dark else 'light'}; }}")
    return "\n".join(blocks)


# --- Small factories for controls ---------------------------------------------------------------
# They keep the look and behaviour of all controls uniform and the card definitions below short.


def options(mapping: Mapping[Any, str]) -> list[dict[str, Any]]:
    """Convert ``{value: label}`` into Dash options."""
    return [{"label": label, "value": value} for value, label in mapping.items()]


def control(label: str, component: Any, *, html_for: str | None = None, class_name: str = "") -> html.Div:
    """Labelled control wrapper."""
    return html.Div([html.Label(label, htmlFor=html_for), component], className=f"control {class_name}".strip())


def dropdown(component_id: str, mapping: Mapping[str, str], value: str) -> dcc.Dropdown:
    """Single-select dropdown that cannot be cleared.

    A chart option must always have a value, and the option lists are short enough not to need a search box.
    """
    return dcc.Dropdown(
        id=component_id,
        options=options(mapping),
        value=value,
        clearable=False,
        searchable=False,
        labels=DROPDOWN_LABELS,
    )


def radio(component_id: str, mapping: Mapping[str, str], value: str) -> dcc.RadioItems:
    """Inline radio buttons."""
    return dcc.RadioItems(id=component_id, options=options(mapping), value=value, inline=True, className="options")


def toggle(component_id: str, label: str, enabled: bool) -> dcc.Checklist:
    """Single checkbox returning ``["on"]`` when checked."""
    return dcc.Checklist(
        id=component_id,
        options=[{"label": label, "value": "on"}],
        value=["on"] if enabled else [],
        inline=True,
        className="options",
    )


def slider(
    component_id: str, minimum: int, maximum: int, value: int, step: int, marks: Iterable[int], suffix: str = ""
) -> dcc.Slider:
    """Integer slider with formatted marks."""
    return dcc.Slider(
        id=component_id,
        min=minimum,
        max=maximum,
        step=step,
        value=value,
        marks={mark: fmt_int(mark) + suffix for mark in marks},
        allow_direct_input=False,  # hide the numeric input box that Dash 4 adds next to a slider
        tooltip={"placement": "bottom", "always_visible": False},
    )


def chart_card(chart_id: str, title: str, subtitle: str, controls: list[Any]) -> html.Section:
    """Card with a title, local controls, notes and a graph filling the remaining height.

    All chart cards share this structure; the ids derived from ``chart_id`` (``-card``, ``-notes``,
    ``-graph``) are the ones the chart callbacks write to.
    """
    return html.Section(
        id=f"{chart_id}-card",
        className="card chart-card",
        children=[
            html.Header([html.H2(title), html.P(subtitle, className="subtitle")], className="card-header"),
            html.Div(controls, className="controls"),
            # Messages of the chart; ``aria-live`` lets screen readers announce a changed message.
            html.Div(id=f"{chart_id}-notes", className="alerts", **{"aria-live": "polite"}),
            html.Div(
                # The spinner appears only when an update takes longer than 300 ms, so quick updates do
                # not flicker. ``responsive=True`` makes the figure follow the size of its container.
                dcc.Loading(
                    dcc.Graph(id=f"{chart_id}-graph", config=GRAPH_CONFIG, responsive=True, className="graph"),
                    type="dot",
                    delay_show=300,
                    color="var(--accent)",
                    parent_className="graph-loading",
                ),
                className="graph-wrap",
            ),
        ],
    )


def render_alerts(alerts: Iterable[Alert | None]) -> list[html.Div]:
    """Render alerts as styled boxes, one box per severity level.

    Messages are grouped by severity and shown in a fixed order (errors, warnings, information), so
    the most important one is always on top. ``None`` items (no problem found) are skipped.
    """
    titles = {"error": "Chyba", "warning": "Upozornění", "info": "Informace"}
    grouped: dict[str, list[str]] = {}
    for alert in alerts:
        if alert is not None:
            grouped.setdefault(alert.level if alert.level in titles else "info", []).append(alert.message)
    boxes = []
    for level, title in titles.items():
        messages = grouped.get(level)
        if not messages:
            continue
        if level == "info":
            # Informational notes collapse to one line so that charts keep their height.
            boxes.append(
                html.Details(
                    [
                        html.Summary(
                            [
                                html.Strong(f"{title}" + (f" ({len(messages)})" if len(messages) > 1 else "") + ": "),
                                html.Span(messages[0], className="preview"),
                            ]
                        ),
                        html.Ul([html.Li(message) for message in messages]),
                    ],
                    className="alert alert-info collapsible",
                    role="status",
                )
            )
            continue
        body: Any = messages[0] if len(messages) == 1 else html.Ul([html.Li(message) for message in messages])
        boxes.append(
            html.Div(
                [html.Strong(f"{title}: "), body],
                className=f"alert alert-{level}",
                role="alert" if level == "error" else "status",  # errors are announced by screen readers immediately
            )
        )
    return boxes


def render_status(selection: Selection, alerts: list[Alert]) -> list[Any]:
    """Filter summary line followed by validation alerts."""
    count, total = len(selection.runs), selection.total_runs
    summary = html.P(
        [
            "Filtrům odpovídá ",
            html.Strong(fmt_int(count)),
            f" z {fmt_int(total)} runů ({fmt_pct(count / total * 100)}).",
        ],
        className="status",
    )
    return [summary, *render_alerts(alerts)]


def render_kpis(kpis: list[Kpi]) -> list[html.Div]:
    """Render KPI tiles; the hint is shown as a native tooltip."""
    return [
        html.Div(
            [
                html.Div(kpi.label, className="kpi-label"),
                html.Div(kpi.value, className="kpi-value compact" if kpi.compact else "kpi-value"),
                html.Div(kpi.detail, className="kpi-detail"),
            ],
            className="card kpi",
            title=kpi.hint,
        )
        for kpi in kpis
    ]


def render_runs_table(rows: list[RunRow]) -> Any:
    """Render the run leaderboard as an HTML table.

    A plain HTML table is sufficient here: the rows arrive already sorted and limited by the server,
    cells can hold composed content (class colour dot, name, spec) and the table follows the colour
    scheme through the CSS variables.
    """
    if not rows:
        return html.P("Filtrům neodpovídá žádný run.", className="empty")
    # (column title, CSS class); "num" right-aligns numeric columns.
    headers = [
        ("#", "num"), ("Klíč", ""), ("Čas", "num"), ("Rezerva", "num"), ("Ø ilvl", "num"),
        ("Tank", ""), ("Healer", ""), ("DPS", ""), ("Affix týdne", ""), ("Frakce", ""), ("Dokončeno", ""),
    ]

    def members(row: RunRow, role: str) -> html.Td:
        # One cell lists all members of the role (three lines for DPS), each with a dot in its class colour.
        return html.Td(
            [
                html.Div(
                    [
                        html.Span(className="class-dot", style={"background": CLASS_COLORS.get(class_name, "#888")}),
                        html.Span(name),
                        html.Span(label, className="spec"),
                    ],
                    className="member",
                    title=f"{name} – {label}",
                )
                for member_role, name, label, class_name in row.team
                if member_role == role
            ]
        )

    body = [
        html.Tr(
            [
                html.Td(str(row.rank), className="num"),
                html.Td(row.key, className="key"),
                html.Td(row.time, className="num"),
                html.Td(row.remaining, className="num"),
                html.Td(row.ilvl, className="num"),
                members(row, "tank"),
                members(row, "healer"),
                members(row, "dps"),
                html.Td(row.affix),
                html.Td(row.faction),
                html.Td(row.completed, className="num"),
            ]
        )
        for row in rows
    ]
    return html.Table(
        [html.Thead(html.Tr([html.Th(text, className=cls) for text, cls in headers])), html.Tbody(body)],
        className="runs",
    )


def _header(scheme_key: str) -> html.Header:
    """Top bar with the title, the link to the data source and the colour scheme switch."""
    return html.Header(
        className="topbar",
        children=[
            html.Div(
                [
                    html.H1(["Pit of Saron ", html.Span("Dashboard")]),
                    html.P(
                        [
                            "Analýza týmových Mythic+ runů dungeonu Pit of Saron (World of Warcraft) z ",
                            html.A(
                                "Raider.IO",
                                href="https://raider.io/api",
                                target="_blank",
                                rel="noopener noreferrer",
                            ),
                            " API",
                        ]
                    ),
                ],
                className="brand",
            ),
            html.Div(
                [
                    html.Label("Barevné schéma", htmlFor="scheme", className="control-label"),
                    # The scheme switch; each label is a component so that the description of the scheme
                    # appears as a tooltip.
                    dcc.RadioItems(
                        id="scheme",
                        options=[
                            {"label": html.Span(s.label, title=s.description), "value": s.key}
                            for s in SCHEMES.values()
                        ],
                        value=scheme_key,
                        inline=True,
                        className="options",
                    ),
                ],
                className="scheme-picker",
            ),
        ],
    )


def _data_info(data: RunData) -> html.Details:
    """Collapsible box describing the dataset and how to use the dashboard.

    The facts are computed from the loaded data, so they remain correct for any CSV file given by ``--data``.
    """
    bounds = data.bounds
    runs = data.runs
    facts = [
        html.Li(
            [
                html.Strong(f"{fmt_int(len(runs))} runů"),
                f" ze souboru {data.source.name}, období {fmt_date(bounds.dates[0])} – {fmt_date(bounds.dates[-1])}, "
                f"sezóna {data.season}, úrovně klíče +{bounds.key_min} až +{bounds.key_max}.",
            ]
        ),
        html.Li(
            "Zdroj: veřejné Raider.IO API (endpointy mythic-plus/runs a mythic-plus/run-details). "
            f"Data, dny a hodiny jsou uvedeny v časové zóně {data.timezone}."
        ),
    ]
    if (runs["remaining_min"] >= 0).all():
        facts.append(
            html.Li(f"Všechny runy byly dokončeny v časovém limitu klíče {fmt_duration(runs['timer_min'].max())}.")
        )
    if data.dropped_rows:
        facts.append(html.Li(f"{fmt_int(data.dropped_rows)} neplatných nebo duplicitních řádků bylo při načítání vynecháno."))
    if data.missing_ilvl:
        facts.append(
            html.Li(f"U {fmt_int(data.missing_ilvl)} hráčů chyběl item level (hodnota 0) – v průměrech je vynechán.")
        )
    facts.append(
        html.Li(
            "Globální filtry ovlivňují všechny stránky, grafy, ukazatele i tabulku; ovládací prvky u grafu mění jen daný graf. "
            "Po najetí myší grafy zobrazí podrobnosti, kliknutím na legendu lze řady skrýt (dvojklikem izolovat)."
        )
    )
    facts.append(
        html.Li("Mezi stránkami lze přepínat záložkami, tlačítky Předchozí/Další nebo šipkami ← a → na klávesnici.")
    )
    return html.Details([html.Summary("O datech a ovládání"), html.Ul(facts)], className="info")


def _filter_panel(data: RunData, default: RunFilter) -> html.Section:
    """Global filters in the sidebar (ids ``f-*``); they affect every chart, the KPIs and the run table.

    The ranges and options of the controls are taken from the data, so the controls offer only values
    that exist. The values are nevertheless validated again on the server by ``build_filter``.
    """
    bounds = data.bounds
    # Only days that occur in the data are offered (in Czech date format), so no invalid date can be picked.
    date_options = [{"label": fmt_date(day), "value": day.date().isoformat()} for day in bounds.dates]
    faction_counts = data.runs["faction"].value_counts()
    # The number of runs next to each faction shows how much data an option represents.
    faction_options = [
        {"label": f"{FACTION_LABELS.get(code, code)} ({fmt_int(faction_counts[code])})", "value": code}
        for code in bounds.factions
    ]
    return html.Section(
        className="filter-panel",
        children=[
            html.Header(
                [
                    html.H2("Filtry"),
                    html.Button("Zrušit filtry", id="f-reset", n_clicks=0, className="btn btn-small"),
                ],
                className="panel-header",
            ),
            # Summary of the selection and validation messages, filled by the ``update_filters`` callback.
            html.Div(id="f-status", className="filter-status", **{"aria-live": "polite"}),
            html.Div(
                className="filters",
                children=[
                    html.Div(
                        [
                            control(
                                "Období od",
                                dcc.Dropdown(
                                    id="f-date-start", options=date_options, value=default.start,
                                    clearable=False, labels=DROPDOWN_LABELS,
                                ),
                            ),
                            control(
                                "Období do",
                                dcc.Dropdown(
                                    id="f-date-end", options=date_options, value=default.end,
                                    clearable=False, labels=DROPDOWN_LABELS,
                                ),
                            ),
                        ],
                        className="pair",
                    ),
                    control(
                        "Úroveň klíče",
                        # A range slider selects both ends of the interval with one control.
                        dcc.RangeSlider(
                            id="f-keys",
                            min=bounds.key_min,
                            max=bounds.key_max,
                            step=1,
                            value=[default.key_min, default.key_max],
                            marks={level: f"+{level}" for level in range(bounds.key_min, bounds.key_max + 1)},
                            allow_direct_input=False,
                        ),
                    ),
                    control(
                        "Frakce",
                        dcc.Checklist(
                            id="f-factions", options=faction_options, value=list(default.factions),
                            inline=True, className="options",
                        ),
                    ),
                    control(
                        "Třídy v týmu (všechny vybrané)",
                        dcc.Dropdown(
                            id="f-classes",
                            options=list(bounds.classes),
                            value=[],
                            multi=True,
                            placeholder="Libovolné třídy",
                            labels=DROPDOWN_LABELS,
                        ),
                    ),
                    control(
                        f"Min. Ø item level týmu ({bounds.ilvl_min}–{bounds.ilvl_max})",
                        # debounce=True (here and below): the value is sent on Enter or when the field loses
                        # focus, not on every keystroke - each filter change re-renders all charts.
                        dcc.Input(
                            id="f-ilvl", type="number", step=0.5, debounce=True,
                            placeholder="bez omezení", className="text-input",
                        ),
                        html_for="f-ilvl",
                    ),
                    control(
                        "Hráč (část jména)",
                        dcc.Input(
                            id="f-player", type="text", debounce=True,
                            placeholder="např. Kombat", className="text-input",
                        ),
                        html_for="f-player",
                    ),
                ],
            ),
        ],
    )


def _cards(classes: Sequence[str]) -> dict[str, html.Section]:
    """All dashboard cards keyed by id; pages pick from them.

    Each chart card is given its id prefix, title, subtitle and local controls. The default values of
    the controls must match the defaults the callbacks in section 6 fall back to.
    """
    charts = [
        chart_card(
            "timeline",
            "Vývoj v čase",
            "Aktivita a výkonnost týmů po dnech nebo týdnech.",
            [
                control("Metrika", dropdown("timeline-metric", TIMELINE_METRICS, "count")),
                control("Rozdělit podle", dropdown("timeline-split", TIMELINE_SPLITS, "none")),
                control("Granularita", radio("timeline-granularity", TIMELINE_GRANULARITY, "day")),
                control("Zobrazení", toggle("timeline-cumulative", "Kumulativně", False)),
            ],
        ),
        chart_card(
            "leaders",
            "Žebříček",
            "Nejhranější, nejrychlejší a nejúspěšnější specializace, třídy, hráči a rasy.",
            [
                control("Položky", dropdown("leaders-dimension", LEADER_DIMENSIONS, "spec")),
                control("Role", dropdown("leaders-role", LEADER_ROLES, ALL)),
                control("Řadit podle", dropdown("leaders-metric", LEADER_METRICS, "count")),
                control("Pořadí", radio("leaders-order", SORT_ORDER, "desc")),
                control("Počet položek", slider("leaders-top", 3, 25, 12, 1, (3, 10, 15, 20, 25)), class_name="slider"),
                control("Barvy", toggle("leaders-colors", "Herní barvy tříd", True)),
            ],
        ),
        chart_card(
            "share",
            "Podíl kategorií",
            "Složení vybraných runů podle zvolené kategorie.",
            [
                control("Kategorie", dropdown("share-dimension", SHARE_DIMENSIONS, "tank")),
                control("Popisky", radio("share-labels", SHARE_LABELS, "label")),
                control("Max. dlaždic", slider("share-slices", 3, 12, 8, 1, (3, 6, 9, 12)), class_name="slider"),
                control("Barvy", toggle("share-colors", "Herní barvy tříd", True)),
            ],
        ),
        chart_card(
            "heatmap",
            "Teplotní mapa",
            "Kdy se hraje nejvíc a které kombinace fungují nejlépe.",
            [
                control("Osy", dropdown("heatmap-mode", HEATMAP_MODES, "weekday_hour")),
                control("Hodnota", dropdown("heatmap-metric", HEATMAP_METRICS, "count")),
            ],
        ),
        chart_card(
            "dist",
            "Rozložení časů dokončení",
            "Medián, kvartily a odlehlé hodnoty času podle skupin.",
            [
                control("Skupiny", dropdown("dist-group", DISTRIBUTION_GROUPS, "key_label")),
                control("Typ grafu", radio("dist-kind", DISTRIBUTION_KINDS, "box")),
                control("Body", radio("dist-points", DISTRIBUTION_POINTS, "outliers")),
            ],
        ),
        chart_card(
            "scatter",
            "Item level vs. čas dokončení",
            "Každý bod je jeden run – po najetí myší se zobrazí složení týmu.",
            [
                control("Barva podle", dropdown("scatter-color", SCATTER_COLORS, "key_label")),
                control(
                    "Max. počet bodů",
                    slider("scatter-points", 500, 8000, 3000, 500, (500, 2000, 4000, 6000, 8000)),
                    class_name="slider",
                ),
                control("Trend", toggle("scatter-trend", "Lineární trend", True)),
            ],
        ),
        chart_card(
            "comps",
            "Nejúspěšnější složení týmů",
            "Tank + healer + tři DPS (na pořadí DPS nezáleží).",
            [
                control("Úroveň detailu", radio("comps-level", COMPOSITION_LEVELS, "spec")),
                control("Řadit podle", dropdown("comps-metric", COMPOSITION_METRICS, "count")),
                control(
                    "Min. počet runů (1–1000)",
                    dcc.Input(id="comps-min", type="number", value=10, step=1, debounce=True, className="text-input"),
                    html_for="comps-min",
                ),
                control("Počet složení", slider("comps-top", 3, 20, 10, 1, (3, 10, 15, 20)), class_name="slider"),
            ],
        ),
        chart_card(
            "chord",
            "Vazby mezi třídami",
            "Tětivový diagram – jak často se třídy potkávají ve stejném runu.",
            [
                control("Zobrazení", dropdown("chord-mode", CHORD_MODES, "all")),
                control(
                    "Min. podíl runů",
                    slider("chord-min", 0, CHORD_MAX_SHARE, CHORD_DEFAULT_SHARE["all"], 1, (0, 10, 20, 30), suffix=f"{NBSP}%"),
                    class_name="slider",
                ),
                control(
                    "Zvýraznit třídu",
                    # The highlighted class can be chosen here or by clicking a segment of the diagram;
                    # the ``highlight_clicked_class`` callback writes the clicked class into this dropdown.
                    dcc.Dropdown(
                        id="chord-highlight",
                        options=options({CHORD_NONE: "Bez zvýraznění", **{name: name for name in classes}}),
                        value=CHORD_NONE,
                        clearable=False,
                        labels=DROPDOWN_LABELS,
                    ),
                ),
                control("Barvy", toggle("chord-colors", "Herní barvy tříd", True)),
            ],
        ),
    ]
    cards = {card.id.removesuffix("-card"): card for card in charts}
    cards["runs"] = _runs_card()
    return cards


def _runs_card() -> html.Section:
    """Card with the run leaderboard; built separately because it holds a table instead of a graph."""
    return html.Section(
        id="runs-card",
        className="card chart-card",
        children=[
            html.Header(
                [
                    html.H2("Žebříček runů"),
                    html.P("Nejlepší i nejhorší runy výběru včetně složení týmu.", className="subtitle"),
                ],
                className="card-header",
            ),
            html.Div(
                [
                    control("Řadit podle", dropdown("runs-sort", {k: v[0] for k, v in RUN_SORTS.items()}, "clear")),
                    control("Pořadí", radio("runs-order", SORT_ORDER, "asc")),
                    control(
                        "Počet řádků (1–100)",
                        dcc.Input(id="runs-limit", type="number", value=15, step=1, debounce=True, className="text-input"),
                        html_for="runs-limit",
                    ),
                ],
                className="controls",
            ),
            html.Div(id="runs-notes", className="alerts"),
            html.Div(
                dcc.Loading(html.Div(id="runs-table"), type="dot", delay_show=300, color="var(--accent)"),
                className="table-area",
            ),
        ],
    )


def _pager() -> html.Nav:
    """Page navigation: tabs, page indicator and Previous/Next buttons.

    The tabs are a ``dcc.RadioItems`` styled as pills (CSS class ``page-tabs``). Its ``value`` is the
    number of the active page, which the user sets by clicking a tab and the ``turn_page`` callback
    sets for the buttons - so there is a single source of truth for the current page.
    """
    count = len(PAGES)
    return html.Nav(
        className="pager",
        children=[
            dcc.RadioItems(
                id="page",
                options=[{"label": f"{number}. {title}", "value": number} for number, (title, _) in enumerate(PAGES, 1)],
                value=1,
                inline=True,
                className="page-tabs",
            ),
            html.Div(
                [
                    html.Span(f"Strana 1 z {count}", id="page-indicator", className="page-indicator"),
                    html.Button(
                        "‹ Předchozí", id="page-prev", n_clicks=0, disabled=True,
                        className="btn btn-small", title="Předchozí stránka (klávesa ←)",
                    ),
                    html.Button(
                        "Další ›", id="page-next", n_clicks=0, disabled=count < 2,
                        className="btn btn-small", title="Další stránka (klávesa →)",
                    ),
                ],
                className="pager-nav",
            ),
        ],
        **{"aria-label": "Stránky dashboardu"},
    )


def _pages(classes: Sequence[str]) -> list[html.Section]:
    """One section per page with its cards; all pages are rendered and only the first one starts visible."""
    cards = _cards(classes)
    return [
        html.Section(
            [cards[card_id] for card_id in card_ids],
            id=f"page-{number}",
            className=page_class(number, 1),
            **{"aria-label": title},
        )
        for number, (title, card_ids) in enumerate(PAGES, 1)
    ]


def build_layout(data: RunData, scheme_key: str) -> html.Div:
    """Compose the page: header, filter sidebar and paged content.

    The class of the root element selects the colour scheme (see ``build_stylesheet``).
    """
    default = RunFilter.default(data.bounds)
    return html.Div(
        id="app-root",
        className=f"app scheme-{scheme_key}",
        children=[
            # Validated global filter shared by all chart callbacks. It is a small JSON description;
            # the data itself never leaves the server.
            dcc.Store(id=FILTER_STORE, data=default.to_store()),
            _header(scheme_key),
            html.Div(
                className="workspace",
                children=[
                    html.Aside(
                        className="sidebar",
                        children=[
                            _filter_panel(data, default),
                            _data_info(data),
                            html.Footer(
                                "© 2026 Daniel Abraham, Ondřej Janeček, Petr Vondrus · licence MIT · data: Raider.IO · "
                                "World of Warcraft je ochranná známka společnosti Blizzard Entertainment.",
                                className="footer",
                            ),
                        ],
                    ),
                    html.Main(
                        className="content",
                        children=[
                            # KPI tiles stay visible on every page; they are filled by ``update_filters``.
                            html.Div(id="kpis", className="kpis", **{"aria-live": "polite"}),
                            _pager(),
                            *_pages(data.bounds.classes),
                        ],
                    ),
                ],
            ),
        ],
    )


# =============================================================================
# 6. Dash callbacks
# =============================================================================
#
# Data flow (one direction, no circular dependencies):
#
#   filter controls --> update_filters --> dcc.Store (validated filter) --> one callback per chart
#                             |                                                   ^
#                             +--> status line, KPI tiles           local controls, colour scheme
#
# * Global filters are validated in a single place. Charts never read the filter controls, only the
#   store: a local control therefore re-renders just its own chart, a filter change re-renders all.
# * The store holds the small description of the filter, not data. The dataset stays in server
#   memory and the filtered selection is cached, because one filter change triggers nine callbacks
#   (eight charts and the run table) that all need the same subset of runs.
# * Every chart has its own callback, which keeps the updates independent and a failure isolated.
# * Whatever arrives from the browser is checked again (``choice``, ``coerce_int``) before it is used.


def clicked_class(click_data: Any) -> str | None:
    """Class name of a clicked chord segment (its markers carry the name in ``customdata[0]``).

    Clicks on ribbons or malformed click data yield ``None`` instead of an exception.
    """
    try:
        name = click_data["points"][0]["customdata"][0]
    except (KeyError, IndexError, TypeError):
        return None
    return name if isinstance(name, str) else None


def register_callbacks(app: Dash, data: RunData) -> None:
    """Wire controls to the data layer and figure builders.

    The callbacks are closures over ``data`` rather than users of a module-level global, so an
    application can be created for any dataset (see ``create_app``).
    """
    bounds = data.bounds
    # Cache of filtered selections keyed by the hashable ``RunFilter``. After a filter change all
    # chart callbacks ask for the same selection and only the first one computes it; returning to
    # an earlier filter is instant as well. ``maxsize`` bounds the memory used.
    select = lru_cache(maxsize=64)(lambda run_filter: select_runs(data, run_filter))

    def scheme_of(key: Any) -> ColorScheme:
        """Scheme for a key received from the browser; an unknown key falls back to the default scheme."""
        return SCHEMES[choice(key, SCHEMES, DEFAULT_SCHEME)]

    def chart(
        builder: Callable[..., ChartResult],
        filters: Mapping[str, Any],
        scheme_key: Any,
        extra: Iterable[Alert | None] = (),
        **kwargs: Any,
    ) -> tuple[go.Figure, list[html.Div]]:
        """Common body of all chart callbacks.

        Resolves the scheme, fetches the (cached) selection for the stored filter, calls the builder
        and renders its notes. ``extra`` carries alerts produced while validating the local controls.
        """
        scheme = scheme_of(scheme_key)
        try:
            result = builder(select(RunFilter.from_store(filters)), scheme, **kwargs)
        except Exception:  # last-resort guard so one failing chart does not break the page
            logger.exception("Rendering of %s failed", builder.__name__)
            message = "Graf se nepodařilo vykreslit kvůli neočekávané chybě; podrobnosti jsou v logu aplikace."
            return message_figure(scheme, "Graf se nepodařilo vykreslit."), render_alerts([Alert("error", message)])
        return result.figure, render_alerts([*extra, *result.notes])

    # --- Colour scheme and paging ----------------------------------------------------------------

    @app.callback(Output("app-root", "className"), Input("scheme", "value"))
    def switch_scheme(scheme_key: Any) -> str:
        """Recolour the page by swapping the scheme class of the root element.

        The charts are redrawn by their own callbacks, which listen to the scheme too: the colours of
        a Plotly figure are part of the figure and cannot be changed through CSS.
        """
        return f"app scheme-{scheme_of(scheme_key).key}"

    @app.callback(
        Output("page", "value"),
        Input("page-prev", "n_clicks"),
        Input("page-next", "n_clicks"),
        State("page", "value"),
        prevent_initial_call=True,
    )
    def turn_page(_prev: int, _next: int, current: Any) -> int:
        """Previous/Next buttons (and the arrow keys that click them) only move the selected tab.

        ``ctx.triggered_id`` tells which of the two buttons fired; ``show_page`` then does the rest.
        """
        return step_page(current, -1 if ctx.triggered_id == "page-prev" else 1)

    @app.callback(
        *(Output(f"page-{number}", "className") for number in range(1, len(PAGES) + 1)),
        Output("page-prev", "disabled"),
        Output("page-next", "disabled"),
        Output("page-indicator", "children"),
        Input("page", "value"),
    )
    def show_page(value: Any) -> tuple[Any, ...]:
        """Show the active page, hide the others and update the buttons and the page indicator."""
        active = step_page(value, 0)  # validates the value without moving
        classes = [page_class(number, active) for number in range(1, len(PAGES) + 1)]
        return (*classes, active == 1, active == len(PAGES), f"Strana {active} z {len(PAGES)}")

    # --- Global filters --------------------------------------------------------------------------

    @app.callback(
        Output("f-date-start", "value"),
        Output("f-date-end", "value"),
        Output("f-keys", "value"),
        Output("f-factions", "value"),
        Output("f-classes", "value"),
        Output("f-ilvl", "value"),
        Output("f-player", "value"),
        Input("f-reset", "n_clicks"),
        prevent_initial_call=True,
    )
    def reset_filters(_: int) -> tuple[Any, ...]:
        """Put every filter control back to its default; that in turn triggers ``update_filters``."""
        default = RunFilter.default(bounds)
        return (
            default.start, default.end, [default.key_min, default.key_max],
            list(default.factions), [], None, "",
        )

    @app.callback(
        Output(FILTER_STORE, "data"),
        Output("f-status", "children"),
        Output("kpis", "children"),
        Input("f-date-start", "value"),
        Input("f-date-end", "value"),
        Input("f-keys", "value"),
        Input("f-factions", "value"),
        Input("f-classes", "value"),
        Input("f-ilvl", "value"),
        Input("f-player", "value"),
    )
    def update_filters(start, end, key_range, factions, classes, min_ilvl, player):
        """Validate the filter controls and publish the result.

        The validated filter goes to the store (which triggers all charts and the run table); the
        status line with the validation messages and the KPI tiles are refreshed right here.
        """
        run_filter, alerts = build_filter(
            bounds, start=start, end=end, key_range=key_range, factions=factions,
            classes=classes, min_ilvl=min_ilvl, player=player,
        )
        selection = select(run_filter)
        alerts.extend(describe_selection(selection, run_filter))
        return run_filter.to_store(), render_status(selection, alerts), render_kpis(compute_kpis(selection))

    # --- One callback per chart ------------------------------------------------------------------
    # Inputs: the filter store, the colour scheme and the chart's own controls. Outputs: the figure
    # and the notes displayed above it. Option values are whitelisted with ``choice`` (an unknown
    # value falls back to the default) and numbers are checked with ``coerce_int``, whose alert, if
    # any, is shown together with the notes of the builder.

    @app.callback(
        Output("timeline-graph", "figure"),
        Output("timeline-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("timeline-metric", "value"),
        Input("timeline-split", "value"),
        Input("timeline-granularity", "value"),
        Input("timeline-cumulative", "value"),
    )
    def update_timeline(filters, scheme_key, metric, split, granularity, cumulative):
        """Redraw the timeline for a new filter, scheme, metric, split, granularity or cumulative switch."""
        return chart(
            build_timeline_figure, filters, scheme_key,
            metric=choice(metric, TIMELINE_METRICS, "count"),
            split=choice(split, TIMELINE_SPLITS, "none"),
            granularity=choice(granularity, TIMELINE_GRANULARITY, "day"),
            cumulative=bool(cumulative),  # the checklist value is ["on"] or []
        )

    @app.callback(
        Output("leaders-graph", "figure"),
        Output("leaders-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("leaders-dimension", "value"),
        Input("leaders-role", "value"),
        Input("leaders-metric", "value"),
        Input("leaders-order", "value"),
        Input("leaders-top", "value"),
        Input("leaders-colors", "value"),
    )
    def update_leaders(filters, scheme_key, dimension, role, metric, order, top_n, colors):
        """Redraw the ranking; even the slider value is validated, like every number coming from the browser."""
        top_n, alert = coerce_int(top_n, minimum=3, maximum=25, default=12, label="Počet položek")
        return chart(
            build_leaderboard_figure, filters, scheme_key, [alert],
            dimension=choice(dimension, LEADER_DIMENSIONS, "spec"),
            role=choice(role, LEADER_ROLES, ALL),
            metric=choice(metric, LEADER_METRICS, "count"),
            descending=choice(order, SORT_ORDER, "desc") == "desc",
            top_n=top_n,
            class_colors=bool(colors),
        )

    @app.callback(
        Output("share-graph", "figure"),
        Output("share-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("share-dimension", "value"),
        Input("share-labels", "value"),
        Input("share-slices", "value"),
        Input("share-colors", "value"),
    )
    def update_share(filters, scheme_key, dimension, labels, slices, colors):
        """Redraw the treemap of category shares."""
        slices, alert = coerce_int(slices, minimum=3, maximum=12, default=8, label="Max. dlaždic")
        return chart(
            build_share_figure, filters, scheme_key, [alert],
            dimension=choice(dimension, SHARE_DIMENSIONS, "tank"),
            labels=choice(labels, SHARE_LABELS, "label"),
            max_slices=slices,
            class_colors=bool(colors),
        )

    @app.callback(
        Output("heatmap-graph", "figure"),
        Output("heatmap-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("heatmap-mode", "value"),
        Input("heatmap-metric", "value"),
    )
    def update_heatmap(filters, scheme_key, mode, metric):
        """Redraw the heatmap for the chosen pair of axes and the chosen value."""
        return chart(
            build_heatmap_figure, filters, scheme_key,
            mode=choice(mode, HEATMAP_MODES, "weekday_hour"),
            metric=choice(metric, HEATMAP_METRICS, "count"),
        )

    @app.callback(
        Output("dist-graph", "figure"),
        Output("dist-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("dist-group", "value"),
        Input("dist-kind", "value"),
        Input("dist-points", "value"),
    )
    def update_distribution(filters, scheme_key, group, kind, points):
        """Redraw the box or violin plots of clear times."""
        return chart(
            build_distribution_figure, filters, scheme_key,
            group=choice(group, DISTRIBUTION_GROUPS, "key_label"),
            kind=choice(kind, DISTRIBUTION_KINDS, "box"),
            points=choice(points, DISTRIBUTION_POINTS, "outliers"),
        )

    @app.callback(
        Output("scatter-graph", "figure"),
        Output("scatter-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("scatter-color", "value"),
        Input("scatter-points", "value"),
        Input("scatter-trend", "value"),
    )
    def update_scatter(filters, scheme_key, color_by, max_points, trend):
        """Redraw the scatter plot of item level against clear time."""
        max_points, alert = coerce_int(max_points, minimum=500, maximum=8000, default=3000, label="Max. počet bodů")
        return chart(
            build_scatter_figure, filters, scheme_key, [alert],
            color_by=choice(color_by, SCATTER_COLORS, "key_label"),
            max_points=max_points,
            trend=bool(trend),
        )

    @app.callback(
        Output("comps-graph", "figure"),
        Output("comps-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("comps-level", "value"),
        Input("comps-metric", "value"),
        Input("comps-min", "value"),
        Input("comps-top", "value"),
    )
    def update_compositions(filters, scheme_key, level, metric, min_runs, top_n):
        """Redraw the ranking of team compositions; each of the two numeric controls may add its own alert."""
        min_runs, min_alert = coerce_int(min_runs, minimum=1, maximum=1000, default=10, label="Min. počet runů")
        top_n, top_alert = coerce_int(top_n, minimum=3, maximum=20, default=10, label="Počet složení")
        return chart(
            build_compositions_figure, filters, scheme_key, [min_alert, top_alert],
            level=choice(level, COMPOSITION_LEVELS, "spec"),
            metric=choice(metric, COMPOSITION_METRICS, "count"),
            min_runs=min_runs,
            top_n=top_n,
        )

    # --- Chord diagram: three cooperating callbacks ----------------------------------------------
    # update_chord draws the figure, reset_chord_threshold adapts the threshold slider to the mode
    # and highlight_clicked_class turns a click on a class segment into a value of the dropdown.

    # Whitelist for the highlight value; only the keys matter here.
    highlight_options = {CHORD_NONE: "", **{name: name for name in bounds.classes}}

    @app.callback(
        Output("chord-graph", "figure"),
        Output("chord-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("scheme", "value"),
        Input("chord-mode", "value"),
        Input("chord-min", "value"),
        Input("chord-highlight", "value"),
        Input("chord-colors", "value"),
    )
    def update_chord(filters, scheme_key, mode, min_share, highlight, colors):
        """Redraw the chord diagram, also when the highlighted class changes (by the dropdown or by a click)."""
        # The default threshold depends on the mode, so the mode has to be resolved first.
        mode = choice(mode, CHORD_MODES, "all")
        min_share, alert = coerce_int(
            min_share, minimum=0, maximum=CHORD_MAX_SHARE, default=CHORD_DEFAULT_SHARE[mode], label="Min. podíl runů"
        )
        return chart(
            build_chord_figure, filters, scheme_key, [alert],
            mode=mode,
            min_share=min_share,
            highlight=choice(highlight, highlight_options, CHORD_NONE),
            class_colors=bool(colors),
        )

    @app.callback(Output("chord-min", "value"), Input("chord-mode", "value"), prevent_initial_call=True)
    def reset_chord_threshold(mode):
        """Changing the mode resets the threshold: pair frequencies differ a lot between the modes."""
        return CHORD_DEFAULT_SHARE[choice(mode, CHORD_MODES, "all")]

    @app.callback(
        Output("chord-highlight", "value"),
        Input("chord-graph", "clickData"),
        State("chord-highlight", "value"),
        prevent_initial_call=True,
    )
    def highlight_clicked_class(click_data, current):
        """Translate a click on a class segment into the value of the highlight dropdown.

        The callback does not redraw anything itself: changing the dropdown triggers ``update_chord``,
        so the dropdown and the diagram always agree. A click on the class that is already
        highlighted switches the highlight off.
        """
        name = clicked_class(click_data)
        if name not in highlight_options:
            return no_update  # the click hit a ribbon, not a class segment: keep the current value
        return CHORD_NONE if name == current else name

    # --- Run table -------------------------------------------------------------------------------
    # Unlike the charts it does not listen to the colour scheme: an HTML table is styled by CSS alone.

    @app.callback(
        Output("runs-table", "children"),
        Output("runs-notes", "children"),
        Input(FILTER_STORE, "data"),
        Input("runs-sort", "value"),
        Input("runs-order", "value"),
        Input("runs-limit", "value"),
    )
    def update_runs_table(filters, sort, order, limit):
        """Rebuild the run table for a new filter, sort key, order or number of rows."""
        limit, alert = coerce_int(limit, minimum=1, maximum=100, default=15, label="Počet řádků")
        try:
            rows = top_runs(
                select(RunFilter.from_store(filters)).runs,
                sort=choice(sort, RUN_SORTS, "clear"),
                descending=choice(order, SORT_ORDER, "asc") == "desc",
                limit=limit,
            )
        except Exception:  # last-resort guard, see chart()
            logger.exception("Rendering of the run table failed")
            error = Alert("error", "Tabulku se nepodařilo sestavit kvůli neočekávané chybě; podrobnosti jsou v logu.")
            return html.P("Tabulka není k dispozici.", className="empty"), render_alerts([error])
        return render_runs_table(rows), render_alerts([alert])


def create_app(data: RunData, scheme_key: str = DEFAULT_SCHEME) -> Dash:
    """Create the Dash application for an already loaded dataset.

    Loading the data is kept outside, so the application can be built for any dataset (tests, another file).
    """
    # update_title=None keeps the browser tab title unchanged while callbacks run (Dash would show "Updating...").
    app = Dash(__name__, title=APP_TITLE, update_title=None)
    # ``str.replace`` instead of ``str.format``: the template, the CSS and the JavaScript are full of braces.
    app.index_string = (
        INDEX_TEMPLATE.replace("__STYLES__", build_stylesheet()).replace("__SCRIPTS__", PAGER_KEYS_SCRIPT)
    )
    app.layout = build_layout(data, choice(scheme_key, SCHEMES, DEFAULT_SCHEME))
    register_callbacks(app, data)
    return app


# =============================================================================
# 7. Command-line interface
# =============================================================================
#
# Everything that may differ between installations (data file, address, port, default colour scheme,
# time zone) is a command-line argument with a default value. The custom ``type`` functions make
# argparse reject wrong values before anything is loaded, with a Czech explanation.


def port_number(value: str) -> int:
    """argparse type for a TCP port."""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"„{value}“ není celé číslo") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port {port} je mimo rozsah 1–65535")
    return port


def timezone_name(value: str) -> str:
    """argparse type for an IANA time zone name."""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise argparse.ArgumentTypeError(f"neznámá časová zóna „{value}“ (např. Europe/Prague nebo UTC)") from None
    return value


def check_port(host: str, port: int) -> str | None:
    """Return a Czech error message when the server cannot listen on ``host:port``.

    The address is probed by binding a throw-away socket before the server starts, so a busy port
    or a wrong address is reported as one clear sentence instead of a traceback from the web server.
    """
    try:
        family, socktype, proto, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
    except socket.gaierror as exc:
        return f"adresu „{host}“ nelze přeložit ({exc.strerror})"
    with socket.socket(family, socktype, proto) as probe:
        if os.name != "nt":  # mirrors Werkzeug; on Windows the option would allow port sharing
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(address)
        except OSError as exc:
            return f"port {port} na adrese {host} je obsazen nebo nedostupný ({exc.strerror})"
    return None


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="pos_dashboard",
        description="Interaktivní dashboard Mythic+ runů dungeonu Pit of Saron (Plotly + Dash).",
        add_help=False,  # the built-in -h/--help has an English description; it is re-added below in Czech
    )
    parser.add_argument("-h", "--help", action="help", help="zobrazí tuto nápovědu a skončí")
    parser.add_argument(
        "-d", "--data", type=Path, default=None,
        help="cesta k CSV souboru s runy (výchozí: pos_data.csv ve složce aplikace, jinak v pracovním adresáři); "
        "nenalezený soubor se stáhne z GitHubu",
    )
    parser.add_argument("--no-download", action="store_true", help="nenalezený datový soubor nestahovat z GitHubu")
    parser.add_argument("--host", default=DEFAULT_HOST, help="adresa, na které server naslouchá (výchozí: %(default)s)")
    parser.add_argument(
        "-p", "--port", type=port_number, default=DEFAULT_PORT, help="TCP port serveru 1–65535 (výchozí: %(default)s)"
    )
    parser.add_argument(
        "-s", "--scheme", choices=list(SCHEMES), default=DEFAULT_SCHEME,
        help="výchozí barevné schéma: frost = Ledová koruna, saronite = Saronit, light = Denní světlo "
        "(výchozí: %(default)s)",
    )
    parser.add_argument(
        "-t", "--timezone", type=timezone_name, default=DEFAULT_TIMEZONE,
        help="časová zóna (IANA) pro data, dny v týdnu a hodiny (výchozí: %(default)s)",
    )
    parser.add_argument("--debug", action="store_true", help="vývojový režim Dash – nepoužívat ve sdíleném prostředí")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}", help="zobrazí verzi a skončí")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: load data and start the web server.

    Returns the process exit code: 0 after a normal shutdown, 1 when the data cannot be used and 2
    when the server cannot be started.
    """
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # hide the per-request access log of the web server
    # The data is loaded and the port checked before the server starts, so every start-up problem is
    # reported as a short Czech message and not as a traceback.
    try:
        data = obtain_run_data(args.data, args.timezone, download=not args.no_download)
    except DataLoadError as exc:
        print(f"Chyba: {exc}", file=sys.stderr)
        print("Cestu k datovému souboru lze zadat parametrem --data (viz --help).", file=sys.stderr)
        return 1
    # In --debug mode the reloader child inherits the socket already bound by its parent.
    port_error = None if is_running_from_reloader() else check_port(args.host, args.port)
    if port_error:
        print(f"Chyba: server nelze spustit – {port_error}.", file=sys.stderr)
        print("Zkontrolujte parametry --host a --port.", file=sys.stderr)
        return 2
    # Data downloaded but not saved have no file behind them (``obtain_run_data`` has logged why).
    origin = f"ze souboru {data.source}" if data.source.is_file() else f"z dat stažených z {DATA_URL} (jen v paměti)"
    logger.info(
        "Načteno %s runů %s; dashboard poběží na http://%s:%s/",
        fmt_int(len(data.runs)), origin, args.host, args.port,
    )
    app = create_app(data, args.scheme)
    try:
        app.run(host=args.host, port=args.port, debug=args.debug)
    except OSError as exc:  # e.g. the port was taken between the check above and the start of the server
        print(f"Chyba: server nelze spustit na {args.host}:{args.port} ({exc}).", file=sys.stderr)
        print("Zkontrolujte parametry --host a --port.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
