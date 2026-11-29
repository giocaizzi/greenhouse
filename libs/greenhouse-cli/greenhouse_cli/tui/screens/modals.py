"""Modal dialogs: confirmation, irrigation options, manual watering, login."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from textual.containers import Grid, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Static

from greenhouse_cli.tui.sprites import watering_can_sprite

if TYPE_CHECKING:
    from textual.app import ComposeResult
    from textual.binding import BindingType


class ConfirmScreen(ModalScreen[bool]):
    """Yes/no confirmation for checks, stops, deletes, purges, scheduler pause / resume and the plant-DB sync.

    Confirmed: check / check-all, stop / stop-all, every delete (plants and sensors are archived
    this way), the purge of an archived plant or sensor, scheduler pause and resume, and the
    plant-DB sync (P). Not every actuating key comes here: irrigate and water-now open their own
    dialogs, and the sensor sync, the health snapshot, alert ack / resolve / re-scan, restoring an
    archived plant or sensor (R) and logout run on the key press (see ``tests/golden/tui/actuation.json``).
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "dismiss(False)", "Cancel"),
        ("y", "dismiss(True)", "Yes"),
        ("n", "dismiss(False)", "No"),
    ]

    def __init__(self, message: str, confirm_label: str = "Confirm", *, danger: bool = True) -> None:
        """Ask ``message``; ``danger`` styles the confirm button as destructive."""
        super().__init__()
        self.message = message
        self.confirm_label = confirm_label
        self.danger = danger

    def compose(self) -> ComposeResult:
        """Render the question with confirm (red when dangerous) and cancel buttons."""
        with Vertical(classes="dialog"):
            yield Static(self.message, classes="dialog-message")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self.confirm_label, variant="error" if self.danger else "primary", id="confirm")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        """Focus Cancel so a stray Enter never confirms an actuation."""
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Dismiss with ``True`` only for the confirm button."""
        self.dismiss(event.button.id == "confirm")


class IrrigateScreen(ModalScreen[dict[str, Any] | None]):
    """Options for ``POST /clusters/{id}/irrigate`` — dry-run is the safe default."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(None)", "Cancel")]

    def __init__(self, cluster_name: str) -> None:
        """Collect the irrigation options for cluster ``cluster_name``."""
        super().__init__()
        self.cluster_name = cluster_name

    def compose(self) -> ComposeResult:
        """Render the pipeline options; dry-run starts checked."""
        with Vertical(classes="dialog"):
            with Horizontal(classes="dialog-head"):
                yield Static(watering_can_sprite(), classes="dialog-sprite")
                yield Static(
                    f"[b]Smart irrigation — {self.cluster_name}[/b]\n\n"
                    "Runs the full pipeline: sync → decide → actuate.\n"
                    "[dim]Cooldown, caps and leak holds still apply.[/dim]",
                    classes="dialog-message",
                )
            yield Checkbox("Dry run (decide only, no water)", value=True, id="dry-run")
            yield Checkbox("Skip sensor sync", id="no-sync")
            yield Checkbox("Force (bypass quiet hours)", id="force")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Run", variant="primary", id="run")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Dismiss with the chosen options on Run, ``None`` otherwise."""
        if event.button.id != "run":
            self.dismiss(None)
            return
        self.dismiss(
            {
                "dry_run": self.query_one("#dry-run", Checkbox).value,
                "no_sync": self.query_one("#no-sync", Checkbox).value,
                "force": self.query_one("#force", Checkbox).value,
            }
        )


class WaterNowScreen(ModalScreen[tuple[int, bool] | None]):
    """Ask how many minutes to run an irrigator manually (blank = device default) and whether to force it."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(None)", "Cancel")]

    def __init__(self, irrigator_name: str) -> None:
        """Ask for the run time of irrigator ``irrigator_name``."""
        super().__init__()
        self.irrigator_name = irrigator_name

    def compose(self) -> ComposeResult:
        """Render the minutes input (blank = configured default) and Start / Cancel."""
        with Vertical(classes="dialog"):
            with Horizontal(classes="dialog-head"):
                yield Static(watering_can_sprite(pouring=True), classes="dialog-sprite")
                yield Static(
                    f"[b]Start {self.irrigator_name} now[/b]\n\n"
                    "Manual start bypasses the decision engine.\n"
                    "[dim]Leave minutes blank for the configured default.[/dim]",
                    classes="dialog-message",
                )
            yield Input(placeholder="minutes", type="integer", id="minutes")
            yield Checkbox("Force (start despite a device-health alarm; logged)", id="force")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Start", variant="error", id="start")
                yield Button("Cancel", id="cancel")

    def on_input_submitted(self) -> None:
        """Enter in the minutes input starts the run."""
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Start on the Start button; any other button cancels."""
        if event.button.id == "start":
            self._submit()
        else:
            self.dismiss(None)

    def _submit(self) -> None:
        """Dismiss with ``(minutes, force)``; blank minutes send ``0`` (the caller asks for the default)."""
        raw = self.query_one("#minutes", Input).value.strip()
        self.dismiss((int(raw) if raw else 0, self.query_one("#force", Checkbox).value))


class LoginScreen(ModalScreen[tuple[str, str] | None]):
    """Collect credentials when the server answers 401."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(None)", "Cancel")]

    def __init__(self, server: str, error: str | None = None) -> None:
        """Prompt for credentials on ``server``, showing the previous ``error`` if any."""
        super().__init__()
        self.server = server
        self.error = error

    def compose(self) -> ComposeResult:
        """Render the credential form, with the previous error if a login failed."""
        with Vertical(classes="dialog"):
            yield Static(f"[b]Sign in[/b]  [dim]{self.server}[/dim]", classes="dialog-message")
            if self.error:
                yield Label(self.error, classes="dialog-error")
            with Grid(classes="login-grid"):
                yield Label("Username")
                yield Input(id="username")
                yield Label("Password")
                yield Input(password=True, id="password")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Sign in", variant="primary", id="login")
                yield Button("Cancel", id="cancel")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in the username moves to the password; in the password it signs in."""
        if event.input.id == "username":
            self.query_one("#password", Input).focus()
        else:
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Sign in on the login button; any other button cancels."""
        if event.button.id == "login":
            self._submit()
        else:
            self.dismiss(None)

    def _submit(self) -> None:
        """Dismiss with the credentials once both are filled; otherwise stay open."""
        username = self.query_one("#username", Input).value.strip()
        password = self.query_one("#password", Input).value
        if username and password:
            self.dismiss((username, password))
