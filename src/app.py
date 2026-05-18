from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static



@dataclass
class SubElement:
    label: str
    current_ma: float


@dataclass
class Component:
    designator: str
    part_number: str
    voltage: float
    current_ma: float
    sub_elements: list[SubElement] = field(default_factory=list)

    @property
    def total_current_ma(self) -> float:
        return self.current_ma + sum(s.current_ma for s in self.sub_elements)


class AddComponentScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=True)]

    def __init__(self, existing: Component | None = None) -> None:
        super().__init__()
        self._existing = existing

    def compose(self) -> ComposeResult:
        ex = self._existing
        title = "Edit Component" if ex else "Add Component"
        btn_label = "Save" if ex else "Add"
        with Vertical(id="dialog"):
            yield Static(title, id="dialog_title")
            yield Label("Designator")
            yield Input(value=ex.designator if ex else "", placeholder="e.g. U1", id="inp_designator")
            yield Label("Part Number")
            yield Input(value=ex.part_number if ex else "", placeholder="e.g. STM32G431KB", id="inp_part_number")
            yield Label("Supply Voltage (V)")
            yield Input(value=str(ex.voltage) if ex else "", placeholder="e.g. 3.3", id="inp_voltage", type="number")
            yield Label("Current Draw (mA)")
            yield Input(value=str(ex.current_ma) if ex else "", placeholder="e.g. 150", id="inp_current_ma", type="number")
            with Horizontal(id="dialog_buttons"):
                yield Button(btn_label, variant="primary", id="btn_add")
                yield Button("Cancel", variant="default", id="btn_cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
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

        subs = self._existing.sub_elements if self._existing else []
        self.dismiss(Component(designator, part_number, voltage, current_ma, subs))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_cancel":
            self.dismiss(None)
        elif event.button.id == "btn_add":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()


class AddSubElementScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=True)]

    def __init__(self, component_label: str, existing: SubElement | None = None) -> None:
        super().__init__()
        self._component_label = component_label
        self._existing = existing

    def compose(self) -> ComposeResult:
        ex = self._existing
        verb = "Edit" if ex else "Add"
        btn_label = "Save" if ex else "Add"
        with Vertical(id="dialog"):
            yield Static(f"{verb} Sub-Element  \u2192  {self._component_label}", id="dialog_title")
            yield Label("Label")
            yield Input(value=ex.label if ex else "", placeholder="e.g. Core, Oscillator, GPIO, ADC", id="inp_label")
            yield Label("Current Draw (mA)")
            yield Input(value=str(ex.current_ma) if ex else "", placeholder="e.g. 35", id="inp_current_ma", type="number")
            with Horizontal(id="dialog_buttons"):
                yield Button(btn_label, variant="primary", id="btn_add")
                yield Button("Cancel", variant="default", id="btn_cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        label = self.query_one("#inp_label", Input).value.strip()
        current_str = self.query_one("#inp_current_ma", Input).value.strip()

        if not label:
            self.app.notify("Label is required.", severity="error")
            return
        try:
            current_ma = float(current_str)
        except ValueError:
            self.app.notify("Current must be a valid number.", severity="error")
            return

        self.dismiss(SubElement(label, current_ma))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_cancel":
            self.dismiss(None)
        elif event.button.id == "btn_add":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()


class PCBCurrentCalculatorApp(App):

    CSS_PATH = "app.tcss"
    TITLE = "PCB Current Calculator"

    BINDINGS = [
        Binding("ctrl+n", "new", "New", show=True),
        Binding("ctrl+o", "open", "Open", show=True),
        Binding("ctrl+s", "save", "Save", show=True),
        Binding("a", "add_component", "Add Component", show=True),
        Binding("s", "add_sub_element", "Add Sub-Element", show=True),
        Binding("e", "edit_row", "Edit", show=True),
        Binding("delete", "delete_row", "Delete", show=True),
        Binding("q", "quit", "Quit", show=True, priority=True),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._components: list[Component] = []
        self._row_map: list[tuple[int, int | None]] = []
        self._current_file: Path | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="toolbar"):
            yield Button("New", variant="default", id="btn_new")
            yield Button("Open", variant="default", id="btn_open")
            yield Button("Save", variant="success", id="btn_save")
            yield Button("Save As", variant="success", id="btn_save_as")
            yield Static("│", id="toolbar_sep")
            yield Button("+ Component", variant="primary", id="btn_add")
            yield Button("+ Sub-Element", variant="default", id="btn_add_sub")
            yield Button("Edit", variant="warning", id="btn_edit")
            yield Button("Delete", variant="error", id="btn_delete")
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



    def _refresh_tables(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        ct.clear()
        self._row_map = []

        for comp_idx, comp in enumerate(self._components):
            has_subs = bool(comp.sub_elements)
            total = comp.total_current_ma
            current_cell = (
                Text(f"{total:.1f}  \u03a3", style="bold")
                if has_subs
                else Text(f"{total:.1f}")
            )
            ct.add_row(comp.designator, comp.part_number, f"{comp.voltage:.2f}", current_cell)
            self._row_map.append((comp_idx, None))

            for sub_idx, sub in enumerate(comp.sub_elements):
                last = sub_idx == len(comp.sub_elements) - 1
                prefix = "  \u2514\u2500 " if last else "  \u251c\u2500 "
                ct.add_row(
                    Text(prefix + sub.label, style="dim"),
                    Text("", style="dim"),
                    Text("", style="dim"),
                    Text(f"    {sub.current_ma:.1f}", style="dim"),
                )
                self._row_map.append((comp_idx, sub_idx))

        st = self.query_one("#summary_table", DataTable)
        st.clear()
        rail_totals: dict[float, float] = defaultdict(float)
        for comp in self._components:
            rail_totals[comp.voltage] += comp.total_current_ma
        for voltage in sorted(rail_totals):
            total_ma = rail_totals[voltage]
            st.add_row(
                f"{voltage:.2f} V",
                f"{total_ma:.1f}",
                f"{total_ma / 1000:.3f}",
            )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_new":
            self.action_new()
        elif event.button.id == "btn_open":
            await self.action_open()
        elif event.button.id == "btn_save":
            await self.action_save()
        elif event.button.id == "btn_save_as":
            await self.action_save_as()
        elif event.button.id == "btn_add":
            self.action_add_component()
        elif event.button.id == "btn_add_sub":
            self.action_add_sub_element()
        elif event.button.id == "btn_edit":
            self.action_edit_row()
        elif event.button.id == "btn_delete":
            self.action_delete_row()

    def action_add_component(self) -> None:
        def handle_result(component: Component | None) -> None:
            if component is not None:
                self._components.append(component)
                self._refresh_tables()
                self._mark_unsaved()

        self.push_screen(AddComponentScreen(), handle_result)

    def action_edit_row(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        if ct.row_count == 0:
            return
        idx = ct.cursor_row
        if idx < 0 or idx >= len(self._row_map):
            return
        comp_idx, sub_idx = self._row_map[idx]

        if sub_idx is None:
            comp = self._components[comp_idx]

            def handle_comp(updated: Component | None) -> None:
                if updated is not None:
                    self._components[comp_idx] = updated
                    self._refresh_tables()
                    self._mark_unsaved()

            self.push_screen(AddComponentScreen(existing=comp), handle_comp)
        else:
            comp = self._components[comp_idx]
            sub = comp.sub_elements[sub_idx]

            def handle_sub(updated: SubElement | None) -> None:
                if updated is not None:
                    comp.sub_elements[sub_idx] = updated
                    self._refresh_tables()
                    self._mark_unsaved()

            self.push_screen(
                AddSubElementScreen(f"{comp.designator}  {comp.part_number}", existing=sub),
                handle_sub,
            )

    def action_add_sub_element(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        if ct.row_count == 0:
            self.notify("Add a component first.", severity="warning")
            return
        idx = ct.cursor_row
        if idx < 0 or idx >= len(self._row_map):
            return
        comp_idx, _ = self._row_map[idx]
        comp = self._components[comp_idx]

        def handle_result(sub: SubElement | None) -> None:
            if sub is not None:
                comp.sub_elements.append(sub)
                self._refresh_tables()
                self._mark_unsaved()

        self.push_screen(
            AddSubElementScreen(f"{comp.designator}  {comp.part_number}"),
            handle_result,
        )

    def action_delete_row(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        if ct.row_count == 0:
            return
        idx = ct.cursor_row
        if idx < 0 or idx >= len(self._row_map):
            return
        comp_idx, sub_idx = self._row_map[idx]

        if sub_idx is None:
            removed = self._components.pop(comp_idx)
            self._refresh_tables()
            self._mark_unsaved()
            self.notify(f"Removed {removed.designator}  ({removed.part_number})")
        else:
            comp = self._components[comp_idx]
            removed_sub = comp.sub_elements.pop(sub_idx)
            self._refresh_tables()
            self._mark_unsaved()
            self.notify(f"Removed '{removed_sub.label}' from {comp.designator}")

    async def _pick_file(self, mode: str, title: str, initialfile: str = "components.json") -> str | None:
        import asyncio
        import tkinter as tk
        from tkinter import filedialog

        def _show() -> str:
            root = tk.Tk()
            root.withdraw()
            root.wm_attributes("-topmost", True)
            filetypes = [("JSON files", "*.json"), ("All files", "*.*")]
            if mode == "open":
                path = filedialog.askopenfilename(title=title, filetypes=filetypes)
            else:
                path = filedialog.asksaveasfilename(
                    title=title,
                    defaultextension=".json",
                    filetypes=filetypes,
                    initialfile=initialfile,
                )
            root.destroy()
            return path

        path = await asyncio.to_thread(_show)
        return path or None

    def action_new(self) -> None:
        self._components = []
        self._current_file = None
        self._row_map = []
        self._refresh_tables()
        self.sub_title = ""
        self.query_one("#save_status", Static).update("New file — unsaved")
        self.notify("New project started")

    async def action_open(self) -> None:
        path = await self._pick_file("open", "Open Components File")
        if path:
            self._current_file = Path(path)
            self._load()

    async def action_save(self) -> None:
        if self._current_file is None:
            await self.action_save_as()
        else:
            self._do_save()

    async def action_save_as(self) -> None:
        initial = self._current_file.name if self._current_file else "components.json"
        path = await self._pick_file("save", "Save Components File", initialfile=initial)
        if path:
            self._current_file = Path(path)
            self._do_save()

    def _do_save(self) -> None:
        data = [asdict(c) for c in self._components]
        self._current_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self.sub_title = self._current_file.name
        self.query_one("#save_status", Static).update(f"Saved \u2192 {self._current_file.name}")
        self.notify(f"Saved {len(self._components)} component(s) to {self._current_file.name}")

    def _load(self) -> None:
        try:
            data = json.loads(self._current_file.read_text(encoding="utf-8"))
            self._components = [
                Component(
                    designator=item["designator"],
                    part_number=item["part_number"],
                    voltage=item["voltage"],
                    current_ma=item["current_ma"],
                    sub_elements=[SubElement(**s) for s in item.get("sub_elements", [])],
                )
                for item in data
            ]
            self._refresh_tables()
            self.sub_title = self._current_file.name
            self.query_one("#save_status", Static).update(f"Loaded \u2190 {self._current_file.name}")
            self.notify(f"Loaded {len(self._components)} component(s) from {self._current_file.name}")
        except Exception as exc:
            self.notify(f"Could not load file: {exc}", severity="error")

    def _mark_unsaved(self) -> None:
        file_hint = f"  [{self._current_file.name}]" if self._current_file else ""
        self.query_one("#save_status", Static).update(f"Unsaved changes{file_hint} \u2014 ctrl+s to save")
