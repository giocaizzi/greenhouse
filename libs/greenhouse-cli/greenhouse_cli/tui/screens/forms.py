"""A generic form dialog — every create / edit flow in the TUI is one of these."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast

from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static

from greenhouse_cli.tui.formatting import zone

if TYPE_CHECKING:
    from textual.app import ComposeResult
    from textual.binding import BindingType

DATETIME_FORMAT = "%Y-%m-%d %H:%M"


@dataclass
class Field:
    """One form input.

    ``kind`` is ``text`` / ``int`` / ``float`` / ``bool`` / ``select`` /
    ``json`` (object literal) / ``datetime`` (``YYYY-MM-DD HH:MM`` wall time in ``tz``
    — the server's ``timezone`` preference, as the web vacation pages; UTC when unset —
    → Unix seconds). Blank optional
    inputs come back as ``None`` — the client drops ``None`` from update
    bodies, so a blank field means "leave unchanged".
    """

    name: str
    label: str
    kind: str = "text"
    value: Any = None
    options: list[tuple[str, Any]] = field(default_factory=list)
    required: bool = False
    placeholder: str = ""
    tz: str | None = None


# What a parsed form field holds: the value lands in a JSON request body.
FormValue = bool | int | float | str | dict[str, Any] | None

# The input format named in the error when a typed field does not parse.
_PARSE_HINTS = {
    "datetime": "YYYY-MM-DD HH:MM",
    "json": "a JSON object",
    "int": "a whole number",
    "float": "a finite number",
}


def _parse_datetime(f: Field, text: str) -> int:
    """``YYYY-MM-DD HH:MM`` wall time in the field's zone → Unix seconds."""
    return int(datetime.strptime(text, DATETIME_FORMAT).replace(tzinfo=zone(f.tz)).timestamp())


def _parse_json_object(text: str) -> dict[str, Any]:
    """A JSON object literal; any other JSON value is a ``ValueError`` like malformed JSON."""
    parsed = json.loads(text)
    if isinstance(parsed, dict):
        return parsed
    raise ValueError


def _parse_text(f: Field, text: str) -> FormValue:
    """Convert non-blank text input by the field's kind (unknown kinds stay text)."""
    if f.kind == "int":
        return int(text)
    if f.kind == "float":
        value = float(text)
        if not math.isfinite(value):  # nan / inf cannot be sent as JSON
            raise ValueError
        return value
    if f.kind == "datetime":
        return _parse_datetime(f, text)
    if f.kind == "json":
        return _parse_json_object(text)
    return text


def parse_value(f: Field, raw: object) -> FormValue:
    """Convert a widget value to the field's type; raise ``ValueError`` on bad input."""
    if f.kind == "bool":
        return bool(raw)
    if f.kind == "select":
        return None if raw is Select.NULL else cast("FormValue", raw)
    text = cast("str", raw or "").strip()
    if not text:
        if f.required:
            msg = f"{f.label} is required"
            raise ValueError(msg)
        return None
    try:
        return _parse_text(f, text)
    except ValueError:
        hint = _PARSE_HINTS.get(f.kind, f"a {f.kind}")
        msg = f"{f.label}: expected {hint}"
        raise ValueError(msg) from None


def _display(f: Field) -> str:
    """The text a field's input starts with: blank for ``None``, datetimes in the field's zone, JSON dumped."""
    if f.value is None:
        return ""
    if f.kind == "datetime":
        return datetime.fromtimestamp(f.value, zone(f.tz)).strftime(DATETIME_FORMAT)
    if f.kind == "json":
        return json.dumps(f.value)
    return str(f.value)


def _form_row(f: Field) -> ComposeResult:
    """Yield one field's widgets inside its ``form-row`` container (call from ``compose``)."""
    with Horizontal(classes="form-row"):
        yield from _field_widgets(f)


def _field_widgets(f: Field) -> ComposeResult:
    """Yield one form row's widgets: a checkbox, or a label plus a select or a typed input."""
    if f.kind == "bool":
        yield Checkbox(f.label, value=bool(f.value), id=f"field-{f.name}")
        return
    yield Label(f.label + (" *" if f.required else ""), classes="form-label")
    if f.kind == "select":
        yield Select(
            f.options,
            value=f.value if f.value is not None else Select.NULL,
            allow_blank=not f.required,
            id=f"field-{f.name}",
        )
    else:
        yield Input(
            _display(f),
            placeholder=f.placeholder or ("YYYY-MM-DD HH:MM" if f.kind == "datetime" else ""),
            type="integer" if f.kind == "int" else "number" if f.kind == "float" else "text",
            id=f"field-{f.name}",
        )


class FormScreen(ModalScreen[dict[str, Any] | None]):
    """Render ``fields`` and dismiss with ``{name: parsed value}`` or ``None``."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(None)", "Cancel"), ("ctrl+s", "submit", "Save")]

    def __init__(self, title: str, fields: list[Field], submit_label: str = "Save", note: str | None = None) -> None:
        """Lay out ``fields`` under ``title``, with an optional explanatory ``note``."""
        super().__init__()
        self.form_title = title
        self.fields = fields
        self.submit_label = submit_label
        self.note = note

    def compose(self) -> ComposeResult:
        """Render one row per field: a checkbox, a select or a typed input, plus the error line."""
        with Vertical(classes="dialog form-dialog"):
            yield Static(f"[b]{self.form_title}[/b]", classes="dialog-message")
            if self.note:
                yield Static(self.note, classes="hint")
            with VerticalScroll(classes="form-body"):
                for f in self.fields:
                    yield from _form_row(f)
            yield Label("", id="form-error", classes="dialog-error")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self.submit_label, variant="primary", id="submit")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Submit on the primary button; any other button cancels."""
        if event.button.id == "submit":
            self.action_submit()
        else:
            self.dismiss(None)

    def on_input_submitted(self) -> None:
        """Enter in any input submits the whole form."""
        self.action_submit()

    def action_submit(self) -> None:
        """Parse every field; show the first error inline, otherwise dismiss with the values."""
        values: dict[str, Any] = {}
        try:
            for f in self.fields:
                # compose() builds every field as one of these three widgets.
                widget = cast("Input | Select[Any] | Checkbox", self.query_one(f"#field-{f.name}"))
                values[f.name] = parse_value(f, widget.value)
        except ValueError as e:
            self.query_one("#form-error", Label).update(str(e))
            return
        self.dismiss(values)
