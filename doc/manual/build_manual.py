#!/usr/bin/env python3
"""Build the reference manual of ``pos_dashboard.py`` (by default ``doc/Pit_of_Saron_Dashboard_Manual.pdf``).

The manual is assembled from three sources so that it cannot silently drift away from the code:

* the *code itself* - every class, method, function and nested function is found by parsing
  ``pos_dashboard.py`` with ``ast``; names, line numbers, signatures, types and default values are
  taken from there, never typed by hand,
* the *hand-written descriptions* in ``reference/*.txt`` - title, description, meaning of every
  argument, return value and an example for each object; the build fails when an object or an
  argument is not described, or when a description refers to something that no longer exists,
* the *real data* - every example is executed against ``pos_data.csv`` while the manual is built
  and its actual output is printed in the manual.

The result is typeset with XeLaTeX (``manual.tex``) in the style of R reference manuals.

Usage (from the repository root)::

    uv run --group docs doc/manual/build_manual.py            # build doc/Pit_of_Saron_Dashboard_Manual.pdf
    uv run --group docs doc/manual/build_manual.py -o ~/manual.pdf   # another name or location
    uv run --group docs doc/manual/build_manual.py --images   # also retake screenshots and figures
    uv run --group docs doc/manual/build_manual.py --check    # validate and run the examples only
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import datetime
import importlib.metadata
import io
import json
import logging
import pprint
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pygments import highlight
from pygments.formatters import LatexFormatter
from pygments.lexers import PythonConsoleLexer, PythonLexer, TextLexer
from pygments.style import Style
from pygments.token import Comment, Generic, Keyword, Name, Number, Operator, String

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / "pos_dashboard.py"
BUILD = HERE / "build"
IMAGES = HERE / "img"
OUTPUT = ROOT / "doc" / "Pit_of_Saron_Dashboard_Manual.pdf"
MAX_OUTPUT_LINES = 26  # longer example output would bury the point of the example

sys.path.insert(0, str(ROOT))

# Namespace shared by all examples. The same text is printed in the manual, so the reader knows
# exactly which objects the examples start from.
PRELUDE = '''\
import pos_dashboard as app

data = app.load_run_data(app.DEFAULT_DATA_PATH)    # RunData: the cleaned pos_data.csv
everything = app.RunFilter.default(data.bounds)    # RunFilter matching every run
selection = app.select_runs(data, everything)      # Selection with all runs
scheme = app.SCHEMES["light"]                      # ColorScheme used in the examples
store = everything.to_store()                      # content of the filter store of the page
dash_app = app.create_app(data)                    # the Dash application

# raw values of the seven filter controls in their initial state
controls = dict(start=None, end=None, key_range=[data.bounds.key_min, data.bounds.key_max],
                factions=list(data.bounds.factions), classes=[], min_ilvl=None, player="")


def callback(name):
    """Return the plain Python function behind a Dash callback of dash_app."""
    for item in dash_app.callback_map.values():
        function = item["callback"].__wrapped__
        if function.__name__ == name:
            return function
    raise KeyError(name)
'''

# What each third-party package is used for (shown in the dependency table).
PACKAGE_PURPOSE = {
    "dash": "Web framework of the dashboard: layout components, callbacks and the development server.",
    "plotly": "All charts (graph objects, templates, colour scales).",
    "pandas": "Loading, cleaning, filtering and aggregating the CSV data.",
    "numpy": "Vectorised numerics: chord geometry, linear trend, hover data arrays.",
    "tzdata": "Time zone database for zoneinfo; needed on Windows only.",
    "flask": "Web application layer underneath Dash (installed with Dash).",
    "werkzeug": "WSGI server underneath Flask; its reloader check is used by main().",
    "pytest": "Automated tests in tests/test_pos_dashboard.py.",
    "pygments": "Syntax highlighting of the code in this manual.",
    "playwright": "Drives Google Chrome to take the screenshots in this manual.",
}
PACKAGE_GROUPS = (("flask", "installed with Dash"), ("werkzeug", "installed with Dash"))


class ManualStyle(Style):
    """Restrained colours for code: readable in print, prompts and output clearly distinguished."""

    styles = {
        Comment: "italic #5b7a5b",
        Keyword: "bold #1f4e9c",
        Operator.Word: "bold #1f4e9c",
        String: "#9c2f1f",
        Number: "#6b3fa0",
        Name.Decorator: "#7a5c00",
        Name.Builtin.Pseudo: "#1f4e9c",
        Generic.Prompt: "#8a8a8a",
        Generic.Output: "#3a3a3a",
        Generic.Traceback: "#b3261e",
    }


FORMATTER = LatexFormatter(style=ManualStyle, commandprefix="PY")
SECTION_RE = re.compile(r"^# (\d+)\. (.+)$")
ITEM_RE = re.compile(r"^(title|desc|arg|field|value|details|raises|see|example|figure)\b([^:]*):\s?(.*)$")
INLINE_RE = re.compile(r"(\[\[[^\]]+\]\]|``[^`]+``|`[^`]+`|\*\*[^*]+\*\*|\*[^*\s][^*]*\*)")


# ----------------------------------------------------------------------------- inventory of the code


@dataclass
class Param:
    """One argument of a function or one field of a dataclass, as written in the source."""

    name: str
    type: str | None
    default: str | None
    note: str = ""


@dataclass
class Entity:
    """A documented object found in the source file."""

    qualname: str
    name: str
    kind: str  # "class", "method", "function" or "nested"
    lineno: int
    end_lineno: int
    section: int
    parent: str | None
    decorators: list[str]
    params: list[Param]
    returns: str | None
    fields: list[Param]
    usage: str
    bases: list[str] = field(default_factory=list)

    @property
    def is_callback(self) -> bool:
        return any(decorator.startswith("app.callback") for decorator in self.decorators)


def collect_entities(source: str) -> tuple[list[Entity], list[tuple[int, str, int]]]:
    """Return every class and function of the module in source order, plus the section banners."""
    tree = ast.parse(source)
    lines = source.splitlines()
    sections = [
        (int(match[1]), match[2], number)
        for number, line in enumerate(lines, 1)
        if (match := SECTION_RE.match(line)) and lines[number - 2].startswith("# ====")
    ]

    def segment(node: ast.AST | None) -> str | None:
        return None if node is None else " ".join((ast.get_source_segment(source, node) or "").split())

    def section_of(lineno: int) -> int:
        return max((number for number, _, start in sections if start <= lineno), default=0)

    def header(node: ast.ClassDef | ast.FunctionDef) -> list[str]:
        """Source lines from the first decorator to the colon that ends the ``def``/``class`` header."""
        start = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
        if isinstance(node, ast.ClassDef):
            end = max([node.lineno] + [base.end_lineno or node.lineno for base in node.bases])
        else:
            arguments = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            arguments += [arg for arg in (node.args.vararg, node.args.kwarg) if arg]
            end = node.returns.end_lineno if node.returns else max([node.lineno] + [a.end_lineno for a in arguments])
        while not lines[end - 1].rstrip().endswith(":"):
            end += 1
        return lines[start - 1 : end]

    def parameters(node: ast.FunctionDef, skip_first: bool) -> list[Param]:
        spec = node.args
        positional = spec.posonlyargs + spec.args
        defaults = [None] * (len(positional) - len(spec.defaults)) + list(spec.defaults)
        pairs = zip(positional, defaults, strict=True)
        result = [Param(arg.arg, segment(arg.annotation), segment(default)) for arg, default in pairs]
        if skip_first and result and result[0].name in ("self", "cls"):
            result = result[1:]
        if spec.vararg:
            result.append(Param("*" + spec.vararg.arg, segment(spec.vararg.annotation), None, "variadic"))
        result += [
            Param(arg.arg, segment(arg.annotation), segment(default), "keyword-only")
            for arg, default in zip(spec.kwonlyargs, spec.kw_defaults, strict=True)
        ]
        if spec.kwarg:
            result.append(Param("**" + spec.kwarg.arg, segment(spec.kwarg.annotation), None, "variadic"))
        return result

    entities: list[Entity] = []

    def visit(node: ast.AST, qualname: str, in_class: bool, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                body_fields = [stmt for stmt in child.body if isinstance(stmt, ast.AnnAssign)]
                usage = textwrap.dedent("\n".join(header(child))).splitlines()
                usage += [
                    textwrap.indent(textwrap.dedent("\n".join(lines[s.lineno - 1 : s.end_lineno])), "    ") for s in body_fields
                ]
                if not body_fields:
                    usage.append("    ...")
                name = qualname + child.name
                entities.append(
                    Entity(
                        qualname=name,
                        name=name,
                        kind="class",
                        lineno=child.lineno,
                        end_lineno=child.end_lineno or 0,
                        section=section_of(child.lineno),
                        parent=None,
                        decorators=[segment(d) or "" for d in child.decorator_list],
                        params=[],
                        returns=None,
                        fields=[Param(s.target.id, segment(s.annotation), segment(s.value)) for s in body_fields],  # type: ignore[union-attr]
                        usage="\n".join(usage),
                        bases=[segment(base) or "" for base in child.bases],
                    )
                )
                visit(child, name + ".", True, in_function)
            elif isinstance(child, ast.FunctionDef):
                kind = "nested" if in_function else ("method" if in_class else "function")
                name = qualname + child.name
                entities.append(
                    Entity(
                        qualname=name,
                        name=name if kind == "method" else child.name,
                        kind=kind,
                        lineno=child.lineno,
                        end_lineno=child.end_lineno or 0,
                        section=section_of(child.lineno),
                        parent=qualname.rstrip(".") or None,
                        decorators=[segment(d) or "" for d in child.decorator_list],
                        params=parameters(child, skip_first=kind == "method"),
                        returns=segment(child.returns),
                        fields=[],
                        usage=textwrap.dedent("\n".join(header(child))),
                    )
                )
                visit(child, name + ".", False, True)
            else:
                visit(child, qualname, in_class, in_function)

    visit(tree, "", False, False)
    entities.sort(key=lambda entity: entity.lineno)
    return entities, sections


# ----------------------------------------------------------------------------- hand-written descriptions


@dataclass
class EntryDoc:
    """Description of one object as written in ``reference/*.txt``."""

    title: str = ""
    desc: str = ""
    args: dict[str, tuple[str | None, str]] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    value: str = ""
    details: str = ""
    raises: str = ""
    see: list[str] = field(default_factory=list)
    example: str = ""
    figure: tuple[str, str] | None = None


def parse_reference(path: Path) -> tuple[str, dict[str, EntryDoc]]:
    """Parse one description file; return the introduction of the section and its entries.

    Format: ``== qualified.name`` starts an entry; ``key: text`` lines (``title``, ``desc``,
    ``arg NAME [TYPE]``, ``field NAME``, ``value``, ``details``, ``raises``, ``see``, ``example``,
    ``figure VARIABLE``) start its parts and lines indented by two spaces continue them.
    """
    intro: list[str] = []
    entries: dict[str, EntryDoc] = {}
    current: EntryDoc | None = None
    items: list[tuple[str, str, list[str]]] = []

    def flush() -> None:
        if current is None:
            return
        for key, head, body in items:
            text = "\n".join(body).strip("\n")
            if key in ("arg", "field"):
                match = re.fullmatch(r"\s*(\S+)(?:\s+\[(.+)\])?\s*", head)
                if not match:
                    raise SystemExit(f"{path.name}: malformed '{key}{head}'")
                if key == "arg":
                    current.args[match[1]] = (match[2], text)
                else:
                    current.fields[match[1]] = text
            elif key == "see":
                current.see = [name.strip() for name in text.replace("\n", " ").split(",") if name.strip()]
            elif key == "figure":
                current.figure = (head.strip(), " ".join(text.split()))
            else:
                setattr(current, key, text)
        items.clear()

    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("== "):
            flush()
            current = entries.setdefault(line[3:].strip(), EntryDoc())
        elif current is None:
            intro.append(line)
        elif match := ITEM_RE.match(line):
            items.append((match[1], match[2], [match[3]]))
        elif line.startswith("  ") or not line.strip():
            if items:
                items[-1][2].append(line[2:])
        else:
            raise SystemExit(f"{path.name}: cannot parse line: {line!r}")
    flush()
    return "\n".join(intro).strip(), entries


def parse_constants(path: Path) -> list[tuple[str, list[tuple[str, str]]]]:
    """Parse ``constants.txt``: ``# Group`` headings followed by ``NAME: description`` lines."""
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            groups.append((line[2:].strip(), []))
        elif line.strip():
            name, _, description = line.partition(":")
            groups[-1][1].append((name.strip(), description.strip()))
    return groups


# ----------------------------------------------------------------------------- LaTeX helpers

TEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "%": r"\%",
    "_": r"\_",
    "^": r"\textasciicircum{}",
    "~": r"\textasciitilde{}",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
}


def tex(text: str) -> str:
    """Escape plain text for LaTeX."""
    return "".join(TEX_SPECIAL.get(char, char) for char in text)


def tt(text: str) -> str:
    """Escape text for a monospaced context and allow line breaks inside long identifiers and types."""
    out = []
    for index, char in enumerate(text):
        out.append(TEX_SPECIAL.get(char, char))
        following = text[index + 1 : index + 2]
        if (char in "_.[(/|" and following.isalnum()) or (char == "," and following == " "):
            out.append(r"\allowbreak{}")
    return "".join(out)


def label(qualname: str) -> str:
    return "ent:" + qualname.replace("_", "-")


class Renderer:
    """Turns descriptions into LaTeX; knows the documented objects so that it can link to them."""

    def __init__(self, entities: list[Entity]) -> None:
        self.by_name: dict[str, Entity] = {}
        for entity in entities:
            self.by_name[entity.qualname] = entity
            self.by_name.setdefault(entity.name, entity)
        self.errors: list[str] = []

    def link(self, name: str, context: str) -> str:
        entity = self.by_name.get(name)
        if entity is None:
            self.errors.append(f"{context}: reference to unknown object '{name}'")
            return rf"\code{{{tt(name)}}}"
        return rf"\hyperref[{label(entity.qualname)}]{{\code{{{tt(entity.name)}}}}}"

    def inline(self, text: str, context: str = "") -> str:
        """Inline markup: `code`, *emphasis*, **strong** and [[object]] links."""
        out = []
        for part in INLINE_RE.split(text):
            if part.startswith("[["):
                out.append(self.link(part[2:-2], context))
            elif part.startswith("``"):
                out.append(rf"\code{{{tt(part[2:-2])}}}")
            elif part.startswith("`"):
                out.append(rf"\code{{{tt(part[1:-1])}}}")
            elif part.startswith("**"):
                out.append(rf"\textbf{{{tex(part[2:-2])}}}")
            elif part.startswith("*") and len(part) > 2:
                out.append(rf"\emph{{{tex(part[1:-1])}}}")
            else:
                out.append(tex(re.sub(r'"([^"]*)"', "“\\1”", part)))  # typographic quotes in running text
        return "".join(out)

    def blocks(self, text: str, context: str = "") -> str:
        """Paragraphs separated by blank lines; lines starting with ``- `` form a bullet list."""
        out = []
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = block.splitlines()
            if lines and lines[0].startswith("- "):
                items: list[str] = []
                for line in lines:
                    if line.startswith("- "):
                        items.append(line[2:])
                    else:
                        items[-1] += " " + line.strip()
                out.append(
                    "\\begin{itemize}\n"
                    + "\n".join(rf"\item {self.inline(item, context)}" for item in items)
                    + "\n\\end{itemize}"
                )
            else:
                out.append(self.inline(" ".join(line.strip() for line in lines), context))
        return "\n\n".join(out)

    def body(self, text: str, context: str = "") -> str:
        return "\\begin{tbody}\n" + self.blocks(text, context) + "\n\\end{tbody}"


def code_block(code: str, lexer: object) -> str:
    """Highlighted code as a fancyvrb ``Verbatim`` environment."""
    return highlight(code.rstrip("\n") + "\n", lexer, FORMATTER)


# ----------------------------------------------------------------------------- running the examples


def display(value: object) -> str:
    """Text shown for the value of an expression, like the interactive interpreter but wrapped."""
    import pandas as pd

    if isinstance(value, pd.DataFrame | pd.Series):
        return repr(value)
    # Non-breaking spaces of the formatted Czech texts are printed as ordinary spaces to keep the output readable.
    return pprint.pformat(value, width=88, compact=True, sort_dicts=False).replace("\\xa0", " ")


def run_example(code: str, namespace: dict[str, object], context: str) -> str:
    """Execute an example statement by statement and return it as an interpreter transcript."""
    lines = code.splitlines()
    transcript: list[str] = []
    position = 0
    for node in ast.parse(code).body:
        for line in lines[position : node.lineno - 1]:
            if line.strip():
                transcript.append(">>> " + line)
        statement = lines[node.lineno - 1 : node.end_lineno]
        transcript += [(">>> " if index == 0 else "... ") + line for index, line in enumerate(statement)]
        position = node.end_lineno or node.lineno
        stream = io.StringIO()
        try:
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                if isinstance(node, ast.Expr):
                    value = eval(compile(ast.Expression(node.value), "<example>", "eval"), namespace)
                    if value is not None:
                        print(display(value))
                else:
                    exec(compile(ast.Module([node], []), "<example>", "exec"), namespace)
        except Exception as exc:
            raise SystemExit(f"{context}: example failed at line {node.lineno}: {type(exc).__name__}: {exc}") from exc
        output = stream.getvalue().rstrip("\n")
        if output:
            transcript += output.splitlines()
    produced = sum(1 for line in transcript if not line.startswith((">>> ", "... ")))
    if produced > MAX_OUTPUT_LINES:
        raise SystemExit(f"{context}: example prints {produced} lines (limit {MAX_OUTPUT_LINES}); shorten it")
    return "\n".join(transcript)


def make_namespace() -> dict[str, object]:
    """Execute the prelude once; every example then gets its own copy of the resulting namespace."""
    import pandas as pd

    pd.set_option("display.width", 92, "display.max_columns", 8, "display.max_rows", 8, "display.max_colwidth", 30)
    pd.set_option("display.unicode.east_asian_width", False)
    # Errors that the examples provoke on purpose are logged by the application; keep them out of the build output.
    quiet = logging.getLogger("pos_dashboard")
    quiet.addHandler(logging.NullHandler())
    quiet.propagate = False
    namespace: dict[str, object] = {"__name__": "__example__"}
    exec(compile(PRELUDE, "<prelude>", "exec"), namespace)
    return namespace


# ----------------------------------------------------------------------------- rendering of the reference


def location_text(entity: Entity, sections: dict[int, str]) -> str:
    """Sentence telling where the object lives in the source file and what kind of object it is."""
    span = f"line {entity.lineno}" if entity.lineno == entity.end_lineno else f"lines {entity.lineno}–{entity.end_lineno}"
    where = f"`pos_dashboard.py`, {span}; section {entity.section} *{sections[entity.section]}*."
    decorators = " ".join(entity.decorators)
    if entity.kind == "class":
        if "dataclass" in decorators:
            what = "Dataclass" + (" (frozen, i.e. immutable)" if "frozen=True" in decorators else "") + "."
        else:
            what = "Class derived from " + ", ".join(f"`{base}`" for base in entity.bases) + "."
    elif entity.kind == "method":
        owner = f"[[{entity.parent}]]"
        if "cached_property" in decorators:
            what = f"Cached read-only property of {owner}."
        elif "property" in decorators:
            what = f"Read-only property of {owner}."
        elif "classmethod" in decorators:
            what = f"Class method of {owner}."
        else:
            what = f"Method of {owner}."
    elif entity.kind == "nested":
        if entity.is_callback:
            what = (
                f"Dash callback defined inside [[{entity.parent}]]. It exists only after the application has been "
                "created and cannot be imported from the module."
            )
        else:
            what = f"Helper function defined inside [[{entity.parent}]]; it cannot be imported from the module."
    else:
        what = "Module-level function" + (
            " (internal helper, by the leading underscore)." if entity.name.startswith("_") else "."
        )
    return f"{where} {what}"


def wiring_table(entity: Entity, namespace: dict[str, object]) -> str:
    """Outputs, inputs and state of a Dash callback, read from the running application."""
    callback_map = namespace["dash_app"].callback_map  # type: ignore[attr-defined]
    found = [(key, item) for key, item in callback_map.items() if item["callback"].__wrapped__.__name__ == entity.name]
    if not found:
        raise SystemExit(f"{entity.qualname}: callback not found in the Dash application")
    key, item = found[0]
    outputs = key.strip(".").split("...")
    rows = [
        ("Outputs", outputs),
        ("Inputs", [f"{i['id']}.{i['property']}" for i in item["inputs"]]),
        ("State", [f"{s['id']}.{s['property']}" for s in item["state"]]),
    ]
    initial = "no – only after a user action" if item.get("prevent_initial_call") else "yes"
    body = [rf"{name} & " + ", ".join(rf"\code{{{tt(value)}}}" for value in values) + r"\\" for name, values in rows if values]
    body.append(rf"Runs at page load & {tex(initial)}\\")
    return (
        "\\begingroup\\small\\setlength{\\LTleft}{\\bodyindent}\\setlength{\\LTpre}{0.3em}\\setlength{\\LTpost}{0.2em}\n"
        "\\begin{longtable}{@{}>{\\itshape}p{2.75cm}>{\\raggedright\\arraybackslash}"
        "p{\\dimexpr\\textwidth-\\bodyindent-2.75cm-2\\tabcolsep\\relax}@{}}\n" + "\n".join(body) + "\n\\end{longtable}\\endgroup"
    )


def param_rows(params: list[Param], texts: dict[str, tuple[str | None, str]], render: Renderer, context: str) -> str:
    rows = []
    for param in params:
        given_type, description = texts[param.name.lstrip("*")]
        suffix = ""
        if param.default is not None:
            suffix += rf" Default: \code{{{tt(param.default)}}}."
        if param.note == "keyword-only":
            suffix += " Keyword-only."
        type_text = param.type or given_type or ""
        rows.append(rf"{tt(param.name)} & {tt(type_text)} & {render.inline(description, context)}{suffix}\\")
    return "\n".join(rows)


def render_entity(
    entity: Entity,
    doc: EntryDoc,
    render: Renderer,
    sections: dict[int, str],
    namespace: dict[str, object],
    figures: dict[str, object],
) -> str:
    context = entity.qualname
    out = [rf"\topic{{{label(entity.qualname)}}}{{{tex(entity.name)}}}{{{render.inline(doc.title, context)}}}"]
    out += [r"\tsec{Description}", render.body(doc.desc, context)]
    out += [r"\tsec{Location}", render.body(location_text(entity, sections), context)]
    out += [r"\tsec{Usage}", code_block(entity.usage, PythonLexer())]
    if entity.is_callback:
        out += [r"\tsec{Callback wiring}", wiring_table(entity, namespace)]
    if entity.kind == "class":
        if entity.fields:
            rows = param_rows(entity.fields, {name: (None, text) for name, text in doc.fields.items()}, render, context)
            out += [r"\tsec{Fields}", "\\begin{argtable}{Field}\n" + rows + "\n\\end{argtable}"]
    elif entity.params:
        rows = param_rows(entity.params, doc.args, render, context)
        out += [r"\tsec{Arguments}", "\\begin{argtable}{Argument}\n" + rows + "\n\\end{argtable}"]
    else:
        out += [r"\tsec{Arguments}", render.body("None.", context)]
    if doc.details:
        out += [r"\tsec{Details}", render.body(doc.details, context)]
    if doc.value:
        returned = f"`{entity.returns}` – " if entity.returns else ""
        out += [r"\tsec{Value}", render.body(returned + doc.value, context)]
    if doc.raises:
        out += [r"\tsec{Raises}", render.body(doc.raises, context)]
    if doc.see:
        out += [
            r"\tsec{See also}",
            "\\begin{tbody}\n" + ", ".join(render.link(name, context) for name in doc.see) + "\n\\end{tbody}",
        ]
    scope = dict(namespace)
    out += [r"\tsec{Examples}", code_block(run_example(doc.example, scope, context), PythonConsoleLexer())]
    if doc.figure:
        variable, caption = doc.figure
        result = scope.get(variable)
        figure = result.figure if hasattr(result, "notes") else result  # a ChartResult or a plain figure
        if figure is None:
            raise SystemExit(f"{context}: example defines no variable '{variable}' for its figure")
        name = "ex_" + entity.qualname.replace(".", "_")
        figures[name] = figure
        out.append(
            "\\begin{center}\n"
            rf"\includegraphics[width=0.94\linewidth]{{{name}}}\par\smallskip"
            "\n"
            rf"\captionof{{figure}}{{{render.inline(caption, context)}}}"
            "\n\\end{center}"
        )
    return "\n".join(out)


def validate(entities: list[Entity], docs: dict[str, EntryDoc], partial: bool) -> list[str]:
    """Compare the descriptions with the code; return a list of problems."""
    errors = []
    known = {entity.qualname for entity in entities}
    errors += [f"description of '{name}' has no counterpart in the code" for name in docs if name not in known]
    for entity in entities:
        doc = docs.get(entity.qualname)
        if doc is None:
            if not partial:
                errors.append(f"{entity.qualname} (line {entity.lineno}) is not documented")
            continue
        for key in ("title", "desc", "example"):
            if not getattr(doc, key).strip():
                errors.append(f"{entity.qualname}: missing '{key}'")
        if entity.kind == "class":
            expected, given, what = [f.name for f in entity.fields], doc.fields, "field"
        else:
            expected, given, what = [p.name.lstrip("*") for p in entity.params], doc.args, "arg"
            if not doc.value.strip():
                errors.append(f"{entity.qualname}: missing 'value'")
            for param in entity.params:
                documented = doc.args.get(param.name.lstrip("*"))
                if documented and not (param.type or documented[0]):
                    errors.append(f"{entity.qualname}: argument '{param.name}' has no annotation; give its type as [type]")
        errors += [f"{entity.qualname}: {what} '{name}' is not described" for name in expected if name not in given]
        errors += [f"{entity.qualname}: described {what} '{name}' does not exist" for name in given if name not in expected]
    return errors


def constant_value(value: object) -> str:
    """Short description of a constant's value for the table of constants."""
    if isinstance(value, Path):
        return f"<application folder>/{value.name}"
    if isinstance(value, str):
        return repr(value) if len(value) <= 34 else f"str, {len(value):,} characters"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, tuple | list | dict):
        text = repr(value)
        return text if len(text) <= 34 else f"{type(value).__name__}, {len(value)} items"
    return type(value).__name__


def render_constants(groups: list[tuple[str, list[tuple[str, str]]]], module: object, render: Renderer) -> str:
    rows = []
    for title, constants in groups:
        rows.append(rf"\multicolumn{{3}}{{@{{}}l}}{{\itshape {tex(title)}}}\\")
        for name, description in constants:
            value = tt(constant_value(getattr(module, name)))
            rows.append(rf"\quad {tt(name)} & {value} & {render.inline(description, 'constants')}\\")
        rows.append(r"\addlinespace")
    return (
        "\\begingroup\\small\\setlength{\\LTleft}{0pt}\\setlength{\\LTright}{0pt}\n"
        "\\begin{longtable}{@{}>{\\ttfamily\\raggedright\\arraybackslash}p{4.2cm}"
        ">{\\ttfamily\\footnotesize\\raggedright\\arraybackslash}p{4.1cm}"
        ">{\\raggedright\\arraybackslash}p{\\dimexpr\\textwidth-8.3cm-4\\tabcolsep\\relax}@{}}\n"
        "\\toprule\\normalfont\\bfseries Constant & \\normalfont\\small\\bfseries Value & \\bfseries Meaning\\\\ "
        "\\midrule\\endhead\n"
        "\\bottomrule\\endlastfoot\n" + "\n".join(rows) + "\n\\end{longtable}\\endgroup"
    )


def render_reference(
    entities: list[Entity],
    sections: list[tuple[int, str, int]],
    docs: dict[str, EntryDoc],
    intros: dict[int, str],
    constants: list[tuple[str, list[tuple[str, str]]]],
    render: Renderer,
    namespace: dict[str, object],
    figures: dict[str, object],
) -> str:
    titles = {number: title for number, title, _ in sections}
    module = namespace["app"]
    out = [r"\chapter{Reference: functions and classes}\label{ch:reference}", r"\input{chapters/reference_intro}"]
    for number, title, _ in sections:
        members = [entity for entity in entities if entity.section == number and entity.qualname in docs]
        out.append(rf"\section{{{tex(title)}}}\label{{sec:layer{number}}}")
        if intros.get(number):
            out.append(render.blocks(intros[number], f"section {number}"))
        rows = [
            rf"\hyperref[{label(e.qualname)}]{{{tt(e.name)}}} & {render.inline(docs[e.qualname].title, e.qualname)} & "
            rf"\pageref{{{label(e.qualname)}}}\\"
            for e in members
        ]
        out.append(
            "\\begingroup\\small\\setlength{\\LTleft}{0pt}\\setlength{\\LTright}{0pt}\n"
            "\\begin{longtable}{@{}>{\\ttfamily\\raggedright\\arraybackslash}p{5.3cm}"
            ">{\\raggedright\\arraybackslash}p{\\dimexpr\\textwidth-6.5cm-4\\tabcolsep\\relax}>{\\raggedleft\\arraybackslash}p{1.2cm}@{}}\n"
            "\\toprule\\normalfont\\bfseries Object & \\bfseries Purpose & \\bfseries Page\\\\ \\midrule\\endhead\n"
            "\\bottomrule\\endlastfoot\n" + "\n".join(rows) + "\n\\end{longtable}\\endgroup"
        )
        if number == 1:
            out.append(
                r"\subsection*{Module constants}\addcontentsline{toc}{subsection}{Module constants}\markright{Module constants}"
            )
            out.append(render_constants(constants, module, render))
        out += [render_entity(entity, docs[entity.qualname], render, titles, namespace, figures) for entity in members]
    return "\n\n".join(out) + "\n"


def render_index(entities: list[Entity], docs: dict[str, EntryDoc]) -> str:
    rows = [
        rf"\noindent\hyperref[{label(e.qualname)}]{{\code{{{tt(e.name)}}}}}\,\dotfill\,\pageref{{{label(e.qualname)}}}\par"
        for e in sorted(entities, key=lambda entity: entity.name.lstrip("_").lower())
        if e.qualname in docs
    ]
    return (
        "\\chapter*{Index}\\addcontentsline{toc}{chapter}{Index}\\markboth{Index}{Index}\\markright{Index}\n"
        "All documented objects in alphabetical order (a leading underscore is ignored).\n\n"
        "\\begin{multicols}{2}\\small\n" + "\n".join(rows) + "\n\\end{multicols}\n"
    )


# ----------------------------------------------------------------------------- generated facts


def locked_versions() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {package["name"]: package.get("version", "") for package in lock["package"]}


def render_dependencies(project: dict) -> str:
    """Rows of the dependency table: requirement, locked version and purpose of every package."""
    locked = locked_versions()
    groups = [("runtime", project["project"]["dependencies"])]
    groups += [(note, [name]) for name, note in PACKAGE_GROUPS]
    groups += [(f"group `{name}`", items) for name, items in project.get("dependency-groups", {}).items()]
    rows = []
    for group, requirements in groups:
        for requirement in requirements:
            specifier, _, marker = requirement.partition(";")
            name = re.match(r"[A-Za-z0-9_.-]+", specifier)[0]  # type: ignore[index]
            specifier = specifier[len(name) :].strip() or "–"
            version = locked.get(name.lower(), "–")
            with contextlib.suppress(importlib.metadata.PackageNotFoundError):
                installed = importlib.metadata.version(name)
                if installed != version:
                    raise SystemExit(f"{name}: installed version {installed} differs from uv.lock ({version}); run 'uv sync'")
            note = group.replace("`", "") + (", Windows only" if "win32" in marker else "")
            rows.append(
                rf"\code{{{tt(name)}}} & \code{{{tt(specifier)}}} & {tex(version)} & {tex(note)} & "
                rf"{tex(PACKAGE_PURPOSE[name.lower()])}\\"
            )
    return "\n".join(rows) + "\n"


def render_layers(entities: list[Entity], sections: list[tuple[int, str, int]], total_lines: int) -> str:
    """Rows of the table of module sections: line range, number of documented objects and page."""
    rows = []
    for index, (number, title, start) in enumerate(sections):
        end = sections[index + 1][2] - 3 if index + 1 < len(sections) else total_lines
        count = sum(1 for entity in entities if entity.section == number)
        rows.append(rf"{number} & {tex(title)} & {start - 1}–{end} & {count} & \pageref{{sec:layer{number}}}\\")
    return "\n".join(rows) + "\n"


def render_overview(render: Renderer) -> str:
    """The annotated overview screenshot; callout positions come from ``img/overview.json``."""
    boxes = json.loads((IMAGES / "overview.json").read_text(encoding="utf-8"))
    nodes = [rf"\node[callout] at ({box['x']:.4f},{1 - box['y']:.4f}) {{{number}}};" for number, box in enumerate(boxes, 1)]
    legend = "; ".join(rf"\textbf{{{number}}}~{render.inline(box['label'], 'overview')}" for number, box in enumerate(boxes, 1))
    return (
        "\\begin{tikzpicture}\n"
        "\\node[anchor=south west,inner sep=0] (shot) {\\includegraphics[width=\\OverviewWidth]{overview}};\n"
        "\\begin{scope}[x={(shot.south east)},y={(shot.north west)}]\n" + "\n".join(nodes) + "\n\\end{scope}\n"
        "\\end{tikzpicture}\n"
        rf"\newcommand{{\OverviewLegend}}{{{legend}}}"
        "\n"
    )


def render_meta(entities: list[Entity], namespace: dict[str, object], project: dict) -> str:
    module, data = namespace["app"], namespace["data"]
    bounds = data.bounds  # type: ignore[attr-defined]
    runs = data.runs  # type: ignore[attr-defined]
    kinds = {kind: sum(1 for entity in entities if entity.kind == kind) for kind in ("class", "method", "function", "nested")}

    def day(value: object) -> str:
        return f"{value.day} {value.strftime('%B %Y')}"  # type: ignore[attr-defined]

    versions = {name: importlib.metadata.version(name) for name in ("dash", "plotly", "pandas", "numpy")}
    built = f"Python {sys.version.split()[0]}, " + ", ".join(f"{name} {version}" for name, version in versions.items())
    imports = [item.replace(">=", " (≥ ") + ")" for item in project["project"]["dependencies"] if ";" not in item]
    today = datetime.date.today()
    timer = module.fmt_duration(runs["timer_min"].max())  # type: ignore[attr-defined]
    late = int((runs["remaining_min"] < 0).sum())
    timed = (
        f"All of them were finished within the time limit of the dungeon ({timer})."
        if late == 0
        else f"{late:,} of them exceeded the time limit of the dungeon ({timer})."
    )
    facts = {
        "ManualVersion": module.__version__,  # type: ignore[attr-defined]
        "ManualDate": day(today),
        "ManualPythonRequires": project["project"]["requires-python"].replace(">=", "≥ "),
        "ManualImports": ", ".join(imports),
        "ManualSourceLines": f"{len(SOURCE.read_text(encoding='utf-8').splitlines()):,}",
        "ManualRuns": f"{len(runs):,}",
        "ManualMembers": f"{len(data.members):,}",  # type: ignore[attr-defined]
        "ManualDateFirst": day(bounds.dates[0]),
        "ManualDateLast": day(bounds.dates[-1]),
        "ManualDays": str(len(bounds.dates)),
        "ManualKeyMin": str(bounds.key_min),
        "ManualKeyMax": str(bounds.key_max),
        "ManualClasses": str(len(bounds.classes)),
        "ManualMissingIlvl": str(data.missing_ilvl),  # type: ignore[attr-defined]
        "ManualTimer": timer,
        "ManualTimedNote": timed,
        "ManualEntityCount": str(len(entities)),
        "ManualClassCount": str(kinds["class"]),
        "ManualMethodCount": str(kinds["method"]),
        "ManualFunctionCount": str(kinds["function"]),
        "ManualNestedCount": str(kinds["nested"]),
        "ManualCallbackCount": str(sum(1 for entity in entities if entity.is_callback)),
        "ManualBuiltWith": built + "; typeset with XeLaTeX",
    }
    return "".join(rf"\newcommand{{\{name}}}{{{tex(value)}}}" + "\n" for name, value in facts.items())


def cli_help() -> str:
    result = subprocess.run([sys.executable, str(SOURCE), "--help"], capture_output=True, text=True, check=True)
    return result.stdout


# ----------------------------------------------------------------------------- LaTeX run


def run_latex(strict: bool) -> None:
    """Run XeLaTeX until the cross-references settle, then check the log for defects."""
    command = ["xelatex", "-interaction=nonstopmode", "-halt-on-error", "-output-directory", "build", "manual.tex"]
    log_path = BUILD / "manual.log"
    for attempt in range(1, 6):
        result = subprocess.run(command, cwd=HERE, capture_output=True, text=True, errors="replace")
        log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else result.stdout
        if result.returncode != 0:
            tail = "\n".join(line for line in log.splitlines() if line.startswith("!") or line.startswith("l."))
            raise SystemExit(f"XeLaTeX failed (run {attempt}); see {log_path}\n{tail[-2000:]}")
        if not re.search(r"Rerun (to get|LaTeX)|Label\(s\) may have changed", log) and attempt >= 2:
            break
    problems = [
        line for line in log.splitlines() if "Missing character" in line or "undefined" in line.lower() and "Warning" in line
    ]
    overfull = [
        line for line in log.splitlines() if line.startswith("Overfull \\hbox") and float(re.search(r"\(([\d.]+)pt", line)[1]) > 3
    ]  # type: ignore[index]
    if problems or overfull:
        report = "LaTeX log reports defects:\n" + "\n".join(sorted(set(problems))[:20] + overfull[:20])
        if strict:
            raise SystemExit(report)
        print(report)
    print(f"XeLaTeX: {attempt} runs, log clean")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the reference manual of pos_dashboard.py as a PDF file.")
    parser.add_argument(
        "-o", "--output", type=Path, default=OUTPUT, metavar="PATH",
        help="PDF file to write; a relative path is taken from the current directory and an existing directory "
        f"gets the default file name (default: {OUTPUT.relative_to(ROOT)} in the project)",
    )
    parser.add_argument(
        "--images", action="store_true", help="retake the dashboard screenshots and example figures (needs Google Chrome)"
    )
    parser.add_argument("--check", action="store_true", help="validate the descriptions and run the examples, do not typeset")
    parser.add_argument(
        "--partial", action="store_true", help="tolerate objects without a description (while writing the manual)"
    )
    args = parser.parse_args()
    output = args.output.expanduser().resolve()
    if output.is_dir():
        output /= OUTPUT.name

    source = SOURCE.read_text(encoding="utf-8")
    entities, sections = collect_entities(source)
    names = [entity.name for entity in entities]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise SystemExit(f"object names are not unique: {duplicates}")

    docs: dict[str, EntryDoc] = {}
    intros: dict[int, str] = {}
    for path in sorted((HERE / "reference").glob("[0-9]_*.txt")):
        intro, entries = parse_reference(path)
        intros[int(path.name[0])] = intro
        docs.update(entries)
    constants = parse_constants(HERE / "reference" / "constants.txt")

    render = Renderer(entities)
    errors = validate(entities, docs, args.partial)
    namespace = make_namespace()
    module = namespace["app"]
    listed = {name for _, group in constants for name, _ in group}
    defined = {name for name in vars(module) if name.isupper() or name in ("__version__", "logger")}
    errors += [f"constant '{name}' is not listed in constants.txt" for name in sorted(defined - listed)]
    errors += [f"constants.txt lists unknown constant '{name}'" for name in sorted(listed - defined)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    BUILD.mkdir(exist_ok=True)
    figures: dict[str, object] = {}
    reference = render_reference(entities, sections, docs, intros, constants, render, namespace, figures)
    if render.errors:
        print("\n".join(render.errors), file=sys.stderr)
        return 1
    documented = sum(1 for entity in entities if entity.qualname in docs)
    print(f"{documented} of {len(entities)} objects documented, all examples ran, {len(figures)} example figures")
    if args.check:
        return 0

    missing = [name for name in figures if not (IMAGES / f"{name}.png").exists()]
    if args.images or missing or not (IMAGES / "overview.json").exists():
        sys.path.insert(0, str(HERE))
        import make_images

        make_images.render_figures(
            figures if args.images else {name: figures[name] for name in missing}, IMAGES, module.GRAPH_CONFIG
        )
        if args.images or not (IMAGES / "overview.json").exists():
            make_images.capture_dashboard(namespace["data"], IMAGES)

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (BUILD / "reference.tex").write_text(reference, encoding="utf-8")
    (BUILD / "index.tex").write_text(render_index(entities, docs), encoding="utf-8")
    # Table rows are passed as macros: \\input cannot be used between the rows and the closing rule of a table.
    rows = {
        "DependencyRows": render_dependencies(project),
        "LayerRows": render_layers(entities, sections, len(source.splitlines())),
    }
    macros = "".join(rf"\newcommand{{\{name}}}{{%" + "\n" + body + "}\n" for name, body in rows.items())
    (BUILD / "meta.tex").write_text(render_meta(entities, namespace, project) + macros, encoding="utf-8")
    (BUILD / "pygments.tex").write_text(FORMATTER.get_style_defs(), encoding="utf-8")
    (BUILD / "overview.tex").write_text(render_overview(render), encoding="utf-8")
    (BUILD / "prelude.tex").write_text(code_block(PRELUDE, PythonLexer()), encoding="utf-8")
    (BUILD / "help.tex").write_text(code_block(cli_help(), TextLexer()), encoding="utf-8")
    run_latex(strict=not args.partial)
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(BUILD / "manual.pdf", output)
    shown = output.relative_to(ROOT) if output.is_relative_to(ROOT) else output
    print(f"written {shown} ({output.stat().st_size / 1024:.0f} kB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
