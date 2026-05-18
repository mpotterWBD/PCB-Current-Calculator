from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static

SAVE_FILE = Path("components.json")


@dataclass
class Component:
    designator: str
    part_number: str
    voltage: float
    current_ma: float


class AddComponentScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=True)]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("Add Component", id="dialog_title")
            yield Label("Designator")
            yield Input(placeholder="e.g. U1", id="inp_designator")
            yield Label("Part Number")
            yield Input(placeholder="e.g. STM32G431KB", id="inp_part_number")
            yield Label("Supply Voltage (V)")
            yield Input(placeholder="e.g. 3.3", id="inp_voltage", type="number")
            yield Label("Current Draw (mA)")
            yield Input(placeholder="e.g. 150", id="inp_current_ma", type="number")
            with Horizontal(id="dialog_buttons"):
                yield Button("Add", variant="primary", id="btn_add")
                yield Button("Cancel", variant="default", id="btn_cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_cancel":
            self.dismiss(None)
            return

        designator = self.query_one("#inp_designator", Input).value.strip()
        part_number = self.query_one("#inp_part_number", Input).value.strip()
        voltage_str = self.query_one("#inp_voltage", Input).value.strip()
        current_str = self.query_one("#inp_current_ma", Input).value.strip()

        if not designator or not part_number:
            self.app.notify("Designator and Part Number are required.", severity="error")
            return
        try:
            voltage = float(voltage_str)
            current_ma = float(current_str)
        except ValueError:
            self.app.notify("Voltage and Current must be valid numbers.", severity="error")
            return

        self.dismiss(Component(designator, part_number, voltage, current_ma))

    def on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            self.on_button_pressed(Button.Pressed(self.query_one("#btn_add", Button)))


class PCBCurrentCalculatorApp(App):

    CSS_PATH = "app.tcss"
    TITLE = "PCB Current Calculator"

    BINDINGS = [
        Binding("a", "add_component", "Add Component", show=True),
        Binding("delete", "delete_component", "Delete Row", show=True),
        Binding("ctrl+s", "save", "Save", show=True),
        Binding("q", "quit", "Quit", show=True, priority=True),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._components: list[Component] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="toolbar"):
            yield Button("+ Add  [a]", variant="primary", id="btn_add")
            yield Button("Delete  [del]", variant="error", id="btn_delete")
            yield Button("Save  [ctrl+s]", variant="success", id="btn_save")
            yield Static("", id="save_status")
        with Horizontal(id="main"):
            with Vertical(id="components_panel"):
                yield Static("Components", id="components_title")
                yield DataTable(id="components_table", cursor_type="row")
            with Vertical(id="summary_panel"):
                yield Static("Supply Summary", id="summary_title")
                yield DataTable(id="summary_table", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        ct.add_columns("Desig.", "Part Number", "Voltage (V)", "Current (mA)")

        st = self.query_one("#summary_table", DataTable)
        st.add_columns("Rail (V)", "Total (mA)", "Total (A)")

        if SAVE_FILE.exists():
            self._load()

    def _refresh_tables(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        ct.clear()
        for comp in self._components:
            ct.add_row(
                comp.designator,
                comp.part_number,
                f"{comp.voltage:.2f}",
                f"{comp.current_ma:.1f}",
            )

        st = self.query_one("#summary_table", DataTable)
        st.clear()
        rail_totals: dict[float, float] = defaultdict(float)
        for comp in self._components:
            rail_totals[comp.voltage] += comp.current_ma
        for voltage in sorted(rail_totals):
            total_ma = rail_totals[voltage]
            st.add_row(
                f"{voltage:.2f} V",
                f"{total_ma:.1f}",
                f"{total_ma / 1000:.3f}",
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_add":
            self.action_add_component()
        elif event.button.id == "btn_delete":
            self.action_delete_component()
        elif event.button.id == "btn_save":
            self.action_save()

    def action_add_component(self) -> None:
        def handle_result(component: Component | None) -> None:
            if component is not None:
                self._components.append(component)
                self._refresh_tables()
                self._mark_unsaved()

        self.push_screen(AddComponentScreen(), handle_result)

    def action_delete_component(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        if ct.row_count == 0:
            return
        idx = ct.cursor_row
        if 0 <= idx < len(self._components):
            removed = self._components.pop(idx)
            self._refresh_tables()
            self._mark_unsaved()
            self.notify(f"Removed {removed.designator}  ({removed.part_number})")

    def action_save(self) -> None:
        data = [asdict(c) for c in self._components]
        SAVE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self.query_one("#save_status", Static).update(f"Saved → {SAVE_FILE}")
        self.notify(f"Saved {len(self._components)} component(s) to {SAVE_FILE}")

    def _load(self) -> None:
        try:
            data = json.loads(SAVE_FILE.read_text(encoding="utf-8"))
            self._components = [Component(**item) for item in data]
            self._refresh_tables()
            self.query_one("#save_status", Static).update(f"Loaded ← {SAVE_FILE}")
            self.notify(f"Loaded {len(self._components)} component(s) from {SAVE_FILE}")
        except Exception as exc:
            self.notify(f"Could not load save file: {exc}", severity="error")

    def _mark_unsaved(self) -> None:
        self.query_one("#save_status", Static).update("Unsaved changes  —  ctrl+s to save")
