"""Dialogs opened from the main screen: copy, machines, options, choices."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Sequence

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    Label,
    ListItem,
    ListView,
    OptionList,
    RadioButton,
    RadioSet,
    Static,
)
from textual.widgets.option_list import Option

from claude_swap import envs
from claude_swap.envs import LOCAL_NAME, EnvError, Environment
from claude_swap.models import AccountSnapshot

_FORM_BINDINGS = [
    Binding("escape", "cancel", "Cancel", show=False),
    Binding("left", "app.focus_previous", show=False),
    Binding("right", "app.focus_next", show=False),
]

#: How many accounts a copy dialog lists before it summarizes the rest.
COPY_LIST_ROWS = 10


class ChoiceModal(ModalScreen["str | None"]):
    """A short list to pick one thing from. Dismisses with the choice's id."""

    BINDINGS = [Binding("escape,q", "cancel", "Cancel", show=False)]

    def __init__(self, title: str, choices: Sequence[tuple[str, str]], *, body: str = "") -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._choices = list(choices)  # (id, label)

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Label(self._title, classes="modal-title")
            if self._body:
                yield Static(self._body, classes="modal-body", markup=False)
            yield OptionList(
                *(Option(label, id=choice) for choice, label in self._choices),
                id="choices",
            )
            yield Static("↑ ↓ · enter  ·  esc cancel", classes="modal-hint")

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Copy logins to another machine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CopyForm:
    dest: str | None  # a machine's name; None is this machine
    force: bool


class CopyModal(ModalScreen["CopyForm | None"]):
    """Confirm a copy: which accounts, from where, to where, and whether
    accounts already there are replaced.

    ``dest_names`` are the machines the copy can go to; ``None`` means the
    accounts are on another machine and come to this one.
    """

    BINDINGS = [*_FORM_BINDINGS, Binding("y", "confirm", "Copy", show=False)]

    def __init__(
        self,
        accounts: Sequence[AccountSnapshot],
        source_name: str,
        dest_names: Sequence[str] | None,
    ) -> None:
        super().__init__()
        self._accounts = list(accounts)
        self._source = source_name
        self._dests = None if dest_names is None else list(dest_names)

    def compose(self) -> ComposeResult:
        count = len(self._accounts)
        with VerticalScroll(classes="modal-box"):
            yield Label(
                f"Copy {count} login{'' if count == 1 else 's'}", classes="modal-title"
            )
            rows = [
                f"{acc.number:>3}  {f'{acc.alias} ({acc.email})' if acc.alias else acc.email}"
                for acc in self._accounts[:COPY_LIST_ROWS]
            ]
            if count > COPY_LIST_ROWS:
                rows.append(f"     and {count - COPY_LIST_ROWS} more")
            yield Static("\n".join(rows), classes="modal-body", markup=False)
            if self._dests is None:
                route = f"From {self._source} to {LOCAL_NAME}."
            elif len(self._dests) == 1:
                route = f"From {self._source} to {self._dests[0]}."
            else:
                route = f"From {self._source} to:"
            yield Static(route, classes="modal-body", markup=False, id="copy-route")
            if self._dests is not None and len(self._dests) > 1:
                yield RadioSet(
                    *(RadioButton(name, value=i == 0) for i, name in enumerate(self._dests)),
                    id="copy-dest",
                )
            yield Checkbox("Replace the ones that are already there", id="copy-force")
            yield Static(
                "Left off, an account that is already there is skipped, unless "
                "its saved login there has stopped working.",
                classes="modal-note", markup=False,
            )
            with Horizontal(classes="modal-buttons"):
                yield Button("Copy", id="copy")
                yield Button("Cancel", id="cancel")
            yield Static("y copy  ·  tab next  ·  esc cancel", classes="modal-hint")

    def on_mount(self) -> None:
        self.query_one("#copy", Button).focus()

    def _form(self) -> CopyForm:
        dest: str | None = None
        if self._dests:
            dest = self._dests[0]
            if len(self._dests) > 1:
                index = self.query_one("#copy-dest", RadioSet).pressed_index
                dest = self._dests[max(0, index)]
        return CopyForm(dest, self.query_one("#copy-force", Checkbox).value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._form() if event.button.id == "copy" else None)

    def action_confirm(self) -> None:
        self.dismiss(self._form())

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Machines
# ---------------------------------------------------------------------------


class MachineItem(ListItem):
    """One machine and what the last test of it said."""

    def __init__(self, env: Environment) -> None:
        self.env = env
        self._label = Static(self._text("testing…", None), markup=False)
        super().__init__(self._label)

    def _text(self, status: str, ok: bool | None) -> Text:
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(self.env.name, style="bold")
        if self.env.host != self.env.name:
            text.append(f"  {self.env.host}", style="dim")
        mark = {True: "✓ ", False: "✗ ", None: ""}[ok]
        text.append(f"   {mark}{status}", style="dim" if ok is None else "")
        return text

    def set_status(self, status: str, ok: bool | None) -> None:
        self._label.update(self._text(status, ok))


class MachinesModal(ModalScreen[None]):
    """Add, remove and test the other machines cswap can reach over ssh."""

    BINDINGS = [
        *_FORM_BINDINGS,
        Binding("delete", "remove", "Remove", show=False),
    ]

    def __init__(self, backup_root: Path) -> None:
        super().__init__()
        self._backup_root = backup_root

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-box-wide"):
            yield Label("Machines", classes="modal-title")
            yield Static(
                "Other computers that run cswap, reached over ssh. Each one "
                "gets a tab on the main screen, where its accounts can be "
                "seen, switched and copied.",
                classes="modal-body", markup=False,
            )
            yield ListView(id="machine-list")
            yield Static("", id="machine-empty", classes="modal-note", markup=False)
            with Horizontal(id="machine-form"):
                yield Input(placeholder="ssh host to add, like teli or me@10.0.0.7", id="machine-host")
                yield Input(placeholder="its name (optional)", id="machine-name")
            yield Static("", id="form-error", classes="form-error", markup=False)
            with Horizontal(classes="modal-buttons"):
                yield Button("Add", id="add")
                yield Button("Remove", id="remove")
                yield Button("Test", id="test")
                yield Button("Close", id="close")
            yield Static(
                "enter add  ·  tab next field  ·  delete removes the highlighted one  ·  esc close",
                classes="modal-hint",
            )

    async def on_mount(self) -> None:
        await self._rebuild()
        self.query_one("#machine-host", Input).focus()

    async def _rebuild(self) -> None:
        machines = envs.load_environments(self._backup_root)
        listview = self.query_one("#machine-list", ListView)
        await listview.clear()
        await listview.extend(MachineItem(env) for env in machines)
        listview.display = bool(machines)
        if machines:
            listview.index = 0
        empty = self.query_one("#machine-empty", Static)
        empty.display = not machines
        empty.update("No machines yet. This machine needs to be able to ssh to the one you add.")
        for env in machines:
            self._test(env)

    def _test(self, env: Environment) -> None:
        self.run_worker(
            partial(self._test_blocking, env),
            thread=True,
            group="machine-test",
            exit_on_error=False,
        )

    def _test_blocking(self, env: Environment) -> None:
        try:
            status, ok = envs.check_environment(env), True
        except EnvError as exc:
            status, ok = str(exc), False
        try:
            self.app.call_from_thread(self._show_status, env, status, ok)
        except Exception:
            pass  # the dialog closed while the test ran

    def _show_status(self, env: Environment, status: str, ok: bool) -> None:
        if not self.is_attached:
            return
        for item in self.query(MachineItem):
            if item.env == env:
                item.set_status(status, ok)

    def _error(self, message: str) -> None:
        self.query_one("#form-error", Static).update(message)

    async def _add(self) -> None:
        host = self.query_one("#machine-host", Input)
        name = self.query_one("#machine-name", Input)
        if not host.value.strip():
            self._error("Type the ssh host first.")
            host.focus()
            return
        try:
            envs.add_environment(self._backup_root, host.value, name.value.strip() or None)
        except EnvError as exc:
            self._error(str(exc))
            return
        self._error("")
        host.value = name.value = ""
        await self._rebuild()
        host.focus()

    async def action_remove(self) -> None:
        item = self.query_one("#machine-list", ListView).highlighted_child
        if not isinstance(item, MachineItem):
            self._error("There is no machine to remove.")
            return
        try:
            envs.remove_environment(self._backup_root, item.env.name)
        except EnvError as exc:
            self._error(str(exc))
            return
        self._error("")
        await self._rebuild()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "add":
            await self._add()
        elif event.button.id == "remove":
            await self.action_remove()
        elif event.button.id == "test":
            for item in self.query(MachineItem):
                item.set_status("testing…", None)
                self._test(item.env)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        await self._add()

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------

#: ``autoswitch.model`` values, in the order the dialog lists them.
MODEL_CHOICES = (
    ("all", "Every model's weekly limit"),
    ("fable", "Only Fable's weekly limit"),
)
THEME_CHOICES = ("dark", "light", "auto")


@dataclass(frozen=True)
class OptionsForm:
    model: str  # "all" | "fable"
    threshold: float
    theme: str  # "dark" | "light" | "auto"


class OptionsModal(ModalScreen["OptionsForm | None"]):
    """The settings worth a dialog: which limits auto-switch watches, how
    full an account gets before it moves on, and the theme."""

    BINDINGS = _FORM_BINDINGS

    def __init__(
        self,
        model: str,
        threshold: float,
        theme: str,
        *,
        threshold_range: tuple[float, float] = (1.0, 100.0),
    ) -> None:
        super().__init__()
        self._model = model if model in dict(MODEL_CHOICES) else "all"
        self._threshold = threshold
        self._range = threshold_range
        self._theme = theme if theme in THEME_CHOICES else "auto"

    def compose(self) -> ComposeResult:
        low, high = self._range
        with VerticalScroll(classes="modal-box"):
            yield Label("Options", classes="modal-title")
            yield Static("Auto-switch watches", classes="modal-label")
            yield RadioSet(
                *(
                    RadioButton(label, value=value == self._model)
                    for value, label in MODEL_CHOICES
                ),
                id="opt-model",
            )
            yield Static(
                "The 7-day limit always counts. Pick Fable if that is the only "
                "model you use, so another model's full limit never moves you.",
                classes="modal-note", markup=False,
            )
            yield Static("It leaves an account that is this full", classes="modal-label")
            with Horizontal(id="opt-threshold-row"):
                yield Input(value=f"{self._threshold:.10g}", type="number", id="opt-threshold")
                yield Static(
                    f"% used, from {low:g} to {high:g}", classes="modal-note", markup=False
                )
            yield Static("Theme", classes="modal-label")
            yield RadioSet(
                *(RadioButton(name, value=name == self._theme) for name in THEME_CHOICES),
                id="opt-theme",
            )
            yield Static("", id="form-error", classes="form-error", markup=False)
            with Horizontal(classes="modal-buttons"):
                yield Button("Save", id="save")
                yield Button("Cancel", id="cancel")
            yield Static(
                "↑ ↓ space choose  ·  tab next  ·  esc cancel",
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        self.query_one("#opt-model", RadioSet).focus()

    def _submit(self) -> None:
        low, high = self._range
        try:
            threshold = float(self.query_one("#opt-threshold", Input).value)
        except ValueError:
            threshold = float("nan")
        if not low <= threshold <= high:
            self.query_one("#form-error", Static).update(
                f"The percentage must be a number from {low:g} to {high:g}."
            )
            return
        model = self.query_one("#opt-model", RadioSet).pressed_index
        theme = self.query_one("#opt-theme", RadioSet).pressed_index
        self.dismiss(
            OptionsForm(
                MODEL_CHOICES[max(0, model)][0], threshold, THEME_CHOICES[max(0, theme)]
            )
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self._submit()
        else:
            self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)
