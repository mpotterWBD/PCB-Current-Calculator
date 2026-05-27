from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, DirectoryTree, Footer, Header, Input, Label, Select, Static, TabbedContent, TabPane, Tree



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


@dataclass
class Regulator:
    designator: str
    part_number: str
    conv_type: str          # "AC/DC" | "DC/DC"
    reg_type: str           # "Linear" | "Switching"
    vin: float
    vout: float
    iout_max_ma: float
    efficiency_pct: float   # 0.0 = auto-compute for Linear (= Vout/Vin × 100)
    theta_ja: float         # °C/W — used when thermal_method == "theta_ja"
    ambient_temp_c: float   # °C
    quiescent_ma: float     # mA self-consumption
    # Thermal method: "none" | "theta_ja" | "derating" | "tj_pd"
    thermal_method: str = "theta_ja"
    derating_mw_per_c: float = 0.0   # mW/°C above 25 °C  → θJA = 1000 / derating
    tj_max_c: float = 0.0            # max junction temp (°C) for tj_pd method
    pd_max_mw: float = 0.0           # max power diss at 25 °C (mW) for tj_pd method
    imin_ma: float = 0.0              # minimum required load current (0 = no minimum)
    assigned_designators: list[str] = field(default_factory=list)
    children: list[Regulator] = field(default_factory=list)

    def effective_efficiency_pct(self) -> float:
        if self.reg_type == "Linear":
            # Use magnitudes — works for negative supplies (e.g. -12 V → -5 V)
            return (abs(self.vout) / abs(self.vin) * 100) if self.vin != 0 else 100.0
        return self.efficiency_pct if self.efficiency_pct > 0 else 85.0

    def load_current_ma(self, comps: list[Component]) -> float:
        """Total current drawn from this regulator's output rail (excludes quiescent)."""
        # Match on both designator AND voltage so that dual-supply components
        # (same designator, different voltage entries) are only counted once per rail.
        direct = sum(
            c.total_current_ma for c in comps
            if c.designator in self.assigned_designators
            and abs(c.voltage - self.vout) < 0.05
        )
        child_input = sum(r.input_current_ma(comps) for r in self.children)
        return direct + child_input

    def input_current_ma(self, comps: list[Component]) -> float:
        """Current consumed from the upstream supply (includes quiescent drawn from input)."""
        load = self.load_current_ma(comps)
        if self.reg_type == "Linear":
            # For linear regs: Iin = Iout + Iq (quiescent flows input→GND, not through output)
            return load + self.quiescent_ma
        eff = self.effective_efficiency_pct() / 100
        # Use magnitudes: Pin = |Vout|·Iout / eff,  Iin = Pin / |Vin|
        # Handles inverting converters (e.g. +12 V → −5 V) without sign errors
        switching_input = (abs(self.vout) * load) / (abs(self.vin) * eff) if (self.vin != 0 and eff > 0) else load
        # Quiescent is drawn directly from Vin, outside the conversion path
        return switching_input + self.quiescent_ma

    def power_dissipation_mw(self, comps: list[Component]) -> float:
        load = self.load_current_ma(comps)
        if self.reg_type == "Linear":
            # Pd = |Vin − Vout| × Iout + |Vin| × Iq
            # Using magnitudes prevents sign inversion on negative supplies (e.g. −12 V → −5 V)
            return abs(self.vin - self.vout) * load + abs(self.vin) * self.quiescent_ma
        eff = self.effective_efficiency_pct() / 100
        pout = abs(self.vout) * load
        conversion_loss = pout * (1.0 - eff) / eff if eff > 0 else 0.0
        # Quiescent current is drawn from |Vin| and dissipated as heat in the controller
        quiescent_loss = abs(self.vin) * self.quiescent_ma
        return conversion_loss + quiescent_loss

    def _effective_theta_ja(self) -> float:
        """Return effective θJA (°C/W) based on the chosen thermal method. 0 = unknown."""
        m = self.thermal_method
        if m == "theta_ja":
            return self.theta_ja
        if m == "derating":
            # derating_mw_per_c is the slope of the power-vs-temp derating curve
            # θJA (°C/W) = 1 / (derating in W/°C) = 1000 / (derating in mW/°C)
            return (1000.0 / self.derating_mw_per_c) if self.derating_mw_per_c > 0 else 0.0
        if m == "tj_pd":
            # θJA = (Tj_max − 25 °C) / Pd_max_W
            if self.pd_max_mw > 0 and self.tj_max_c > 25.0:
                return (self.tj_max_c - 25.0) / (self.pd_max_mw / 1000.0)
        return 0.0

    def junction_temp_c(self, comps: list[Component]) -> float | None:
        theta = self._effective_theta_ja()
        if theta <= 0:
            return None
        return self.ambient_temp_c + (self.power_dissipation_mw(comps) / 1000.0) * theta

    def utilization_pct(self, comps: list[Component]) -> float:
        if self.iout_max_ma <= 0:
            return 0.0
        return self.load_current_ma(comps) / self.iout_max_ma * 100


def _regulator_to_dict(r: Regulator) -> dict:
    return {
        "designator": r.designator,
        "part_number": r.part_number,
        "conv_type": r.conv_type,
        "reg_type": r.reg_type,
        "vin": r.vin,
        "vout": r.vout,
        "iout_max_ma": r.iout_max_ma,
        "efficiency_pct": r.efficiency_pct,
        "thermal_method": r.thermal_method,
        "theta_ja": r.theta_ja,
        "derating_mw_per_c": r.derating_mw_per_c,
        "tj_max_c": r.tj_max_c,
        "pd_max_mw": r.pd_max_mw,
        "ambient_temp_c": r.ambient_temp_c,
        "quiescent_ma": r.quiescent_ma,
        "imin_ma": r.imin_ma,
        "assigned_designators": r.assigned_designators,
        "children": [_regulator_to_dict(c) for c in r.children],
    }


def _regulator_from_dict(d: dict) -> Regulator:
    theta_ja = d.get("theta_ja", 0.0)
    # Backward compat: files saved before thermal_method existed default to
    # "theta_ja" if a theta_ja value was stored, otherwise "none".
    default_method = "theta_ja" if theta_ja > 0 else "none"
    r = Regulator(
        designator=d["designator"],
        part_number=d["part_number"],
        conv_type=d.get("conv_type", "DC/DC"),
        reg_type=d.get("reg_type", "Switching"),
        vin=d["vin"],
        vout=d["vout"],
        iout_max_ma=d["iout_max_ma"],
        efficiency_pct=d.get("efficiency_pct", 0.0),
        theta_ja=theta_ja,
        ambient_temp_c=d.get("ambient_temp_c", 25.0),
        quiescent_ma=d.get("quiescent_ma", 0.0),
        imin_ma=d.get("imin_ma", 0.0),
        thermal_method=d.get("thermal_method", default_method),
        derating_mw_per_c=d.get("derating_mw_per_c", 0.0),
        tj_max_c=d.get("tj_max_c", 0.0),
        pd_max_mw=d.get("pd_max_mw", 0.0),
        assigned_designators=d.get("assigned_designators", []),
    )
    r.children = [_regulator_from_dict(c) for c in d.get("children", [])]
    return r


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


class AddRegulatorScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=True)]

    def __init__(self, existing: Regulator | None = None) -> None:
        super().__init__()
        self._existing = existing

    def compose(self) -> ComposeResult:
        ex = self._existing
        title = "Edit Regulator" if ex else "Add Regulator"
        btn_label = "Save" if ex else "Add"
        with VerticalScroll(id="reg_dialog"):
            yield Static(title, id="dialog_title")
            yield Label("Designator")
            yield Input(value=ex.designator if ex else "", placeholder="e.g. PS1, U10", id="inp_reg_desig")
            yield Label("Part Number")
            yield Input(value=ex.part_number if ex else "", placeholder="e.g. LM7805, LT8614", id="inp_reg_part")
            yield Label("Converter Type")
            yield Select(
                [("DC/DC", "DC/DC"), ("AC/DC", "AC/DC")],
                value=ex.conv_type if ex else "DC/DC",
                id="sel_conv_type",
            )
            yield Label("Regulator Type")
            yield Select(
                [("Switching", "Switching"), ("Linear", "Linear")],
                value=ex.reg_type if ex else "Switching",
                id="sel_reg_type",
            )
            yield Label("Input Voltage (V)")
            yield Input(value=str(ex.vin) if ex else "", placeholder="e.g. 12.0", id="inp_vin", type="number")
            yield Label("Output Voltage (V)")
            yield Input(value=str(ex.vout) if ex else "", placeholder="e.g. 5.0", id="inp_vout", type="number")
            yield Label("Max Output Current (mA)")
            yield Input(value=str(ex.iout_max_ma) if ex else "", placeholder="e.g. 2000", id="inp_iout_max", type="number")
            yield Label("Min Output Current (mA)  —  optional, flags underload in red")
            yield Input(
                value=str(ex.imin_ma) if ex and ex.imin_ma > 0 else "",
                placeholder="e.g. 100  (blank = no minimum)",
                id="inp_imin",
                type="number",
            )
            yield Label("Efficiency %  —  Switching / AC-DC only  (blank = auto for Linear)")
            yield Input(
                value=str(ex.efficiency_pct) if ex and ex.efficiency_pct > 0 else "",
                placeholder="e.g. 90",
                id="inp_efficiency",
                type="number",
            )
            yield Label("Thermal Method")
            yield Select(
                [
                    ("None  —  skip thermal calc", "none"),
                    ("θJA  —  Thermal Resistance (°C/W)", "theta_ja"),
                    ("Derating Factor (mW/°C above 25 °C)", "derating"),
                    ("Tj(max) + Pd(max) at 25 °C", "tj_pd"),
                ],
                value=ex.thermal_method if ex else "none",
                id="sel_thermal_method",
            )
            yield Label("θJA (°C/W)  —  for 'Thermal Resistance' method")
            yield Input(
                value=str(ex.theta_ja) if ex and ex.theta_ja > 0 else "",
                placeholder="e.g. 50",
                id="inp_theta_ja",
                type="number",
            )
            yield Label("Derating (mW/°C)  —  for 'Derating Factor' method")
            yield Input(
                value=str(ex.derating_mw_per_c) if ex and ex.derating_mw_per_c > 0 else "",
                placeholder="e.g. 8.3",
                id="inp_derating",
                type="number",
            )
            yield Label("Tj(max) (°C)  —  for 'Tj(max) + Pd(max)' method")
            yield Input(
                value=str(ex.tj_max_c) if ex and ex.tj_max_c > 0 else "",
                placeholder="e.g. 125",
                id="inp_tj_max",
                type="number",
            )
            yield Label("Pd(max) at 25 °C (mW)  —  for 'Tj(max) + Pd(max)' method")
            yield Input(
                value=str(ex.pd_max_mw) if ex and ex.pd_max_mw > 0 else "",
                placeholder="e.g. 500",
                id="inp_pd_max",
                type="number",
            )
            yield Label("Ambient Temperature (\u00b0C)")
            yield Input(value=str(ex.ambient_temp_c) if ex else "25", placeholder="e.g. 25", id="inp_ambient_temp", type="number")
            yield Label("Quiescent Current (mA)")
            yield Input(value=str(ex.quiescent_ma) if ex else "0", placeholder="e.g. 5", id="inp_quiescent", type="number")
            with Horizontal(id="dialog_buttons"):
                yield Button(btn_label, variant="primary", id="btn_add")
                yield Button("Cancel", variant="default", id="btn_cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        designator = self.query_one("#inp_reg_desig", Input).value.strip()
        part_number = self.query_one("#inp_reg_part", Input).value.strip()
        conv_type = self.query_one("#sel_conv_type", Select).value
        reg_type = self.query_one("#sel_reg_type", Select).value
        vin_str = self.query_one("#inp_vin", Input).value.strip()
        vout_str = self.query_one("#inp_vout", Input).value.strip()
        iout_str = self.query_one("#inp_iout_max", Input).value.strip()
        eff_str = self.query_one("#inp_efficiency", Input).value.strip()
        thermal_method = self.query_one("#sel_thermal_method", Select).value
        if thermal_method is Select.BLANK:
            thermal_method = "none"
        theta_str = self.query_one("#inp_theta_ja", Input).value.strip()
        derating_str = self.query_one("#inp_derating", Input).value.strip()
        tj_max_str = self.query_one("#inp_tj_max", Input).value.strip()
        pd_max_str = self.query_one("#inp_pd_max", Input).value.strip()
        amb_str = self.query_one("#inp_ambient_temp", Input).value.strip()
        quiesc_str = self.query_one("#inp_quiescent", Input).value.strip()

        if not designator or not part_number:
            self.app.notify("Designator and Part Number are required.", severity="error")
            return
        if conv_type is Select.BLANK or reg_type is Select.BLANK:
            self.app.notify("Converter type and Regulator type are required.", severity="error")
            return
        try:
            vin = float(vin_str)
            vout = float(vout_str)
            iout_max = float(iout_str)
            imin = float(self.query_one("#inp_imin", Input).value.strip() or "0")
            efficiency = float(eff_str) if eff_str else 0.0
            theta_ja = float(theta_str) if theta_str else 0.0
            derating_mw_per_c = float(derating_str) if derating_str else 0.0
            tj_max_c = float(tj_max_str) if tj_max_str else 0.0
            pd_max_mw = float(pd_max_str) if pd_max_str else 0.0
            ambient_temp = float(amb_str) if amb_str else 25.0
            quiescent = float(quiesc_str) if quiesc_str else 0.0
        except ValueError:
            self.app.notify("All numeric fields must be valid numbers.", severity="error")
            return

        prev_assigned = self._existing.assigned_designators if self._existing else []
        prev_children = self._existing.children if self._existing else []
        self.dismiss(Regulator(
            designator=designator,
            part_number=part_number,
            conv_type=str(conv_type),
            reg_type=str(reg_type),
            vin=vin,
            vout=vout,
            iout_max_ma=iout_max,
            imin_ma=imin,
            efficiency_pct=efficiency,
            theta_ja=theta_ja,
            ambient_temp_c=ambient_temp,
            quiescent_ma=quiescent,
            thermal_method=str(thermal_method),
            derating_mw_per_c=derating_mw_per_c,
            tj_max_c=tj_max_c,
            pd_max_mw=pd_max_mw,
            assigned_designators=list(prev_assigned),
            children=list(prev_children),
        ))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_cancel":
            self.dismiss(None)
        elif event.button.id == "btn_add":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()


class FilePickerScreen(ModalScreen):
    """Native Textual file picker — no Tkinter, no subprocess."""

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=True)]

    def __init__(self, mode: str, title: str, start_path: Path, initialfile: str = "components.json", suffix: str = ".json") -> None:
        super().__init__()
        self._mode = mode          # "open" | "save"
        self._fp_title = title
        self._start = start_path
        self._initialfile = initialfile
        self._suffix = suffix
        self._current_dir: Path = start_path

    def compose(self) -> ComposeResult:
        with Vertical(id="fp_dialog"):
            yield Static(self._fp_title, id="fp_title")
            yield Static(str(self._start), id="fp_path_label")
            yield DirectoryTree(str(self._start), id="fp_tree")
            if self._mode == "save":
                yield Label("Filename")
                yield Input(value=self._initialfile, placeholder="e.g. components.json", id="fp_name")
            with Horizontal(id="fp_buttons"):
                lbl = "Open" if self._mode == "open" else "Save"
                var = "primary" if self._mode == "open" else "success"
                yield Button(lbl, variant=var, id="fp_ok")
                yield Button("Cancel", variant="default", id="fp_cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "fp_cancel":
            self.dismiss(None)
        elif event.button.id == "fp_ok":
            self._submit()

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        path = Path(str(event.path))
        if self._mode == "open":
            self.dismiss(str(path))
        else:
            self._current_dir = path.parent
            self.query_one("#fp_path_label", Static).update(str(self._current_dir))
            self.query_one("#fp_name", Input).value = path.name

    def on_directory_tree_directory_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        self._current_dir = Path(str(event.path))
        self.query_one("#fp_path_label", Static).update(str(self._current_dir))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        if self._mode == "open":
            self.app.notify("Select a file by clicking it in the tree.", severity="warning")
            return
        name = self.query_one("#fp_name", Input).value.strip()
        if not name:
            self.app.notify("Enter a filename.", severity="error")
            return
        if not name.lower().endswith(self._suffix):
            name += self._suffix
        self.dismiss(str(self._current_dir / name))


class PowerTree(Tree):
    """Tree where the expand/collapse triangle requires a double-click to toggle."""

    _last_toggle: tuple[int, float] = (0, 0.0)
    _DOUBLE_CLICK_S: float = 0.4

    async def _on_click(self, event) -> None:
        async with self.lock:
            meta = event.style.meta
            if "line" in meta:
                cursor_line = meta["line"]
                if meta.get("toggle", False):
                    node = self.get_node_at_line(cursor_line)
                    if node is not None:
                        now = time.monotonic()
                        node_id = id(node)
                        prev_id, prev_time = self._last_toggle
                        self._last_toggle = (node_id, now)
                        if node_id == prev_id and (now - prev_time) < self._DOUBLE_CLICK_S:
                            self._toggle_node(node)
                        # single click on triangle: select only, no collapse
                        self.cursor_line = cursor_line
                else:
                    self.cursor_line = cursor_line
                    await self.run_action("select_cursor")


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
        self._regulators: list[Regulator] = []
        self._selected_reg: Regulator | None = None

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
                with TabbedContent(id="summary_tabs"):
                    with TabPane("Supply Summary", id="tab_supply"):
                        yield DataTable(id="summary_table", cursor_type="none")
                    with TabPane("Regulator Tree", id="tab_regulator"):
                        with Vertical(id="reg_outer"):
                            with Horizontal(id="reg_toolbar"):
                                yield Button("+ Root Regulator", id="btn_add_root_reg", variant="primary")
                                yield Button("+ Child", id="btn_add_child_reg", variant="default")
                                yield Button("Edit", id="btn_edit_reg", variant="warning")
                                yield Button("Delete", id="btn_delete_reg", variant="error")
                                yield Button("Export PDF", id="btn_export_pdf", variant="success")
                            with Horizontal(id="reg_split"):
                                with Vertical(id="reg_tree_panel"):
                                    yield PowerTree("Power Tree", id="reg_tree")
                                with Vertical(id="reg_detail_panel"):
                                    yield Static("No regulator selected", id="reg_detail_title")
                                    yield DataTable(id="reg_detail_table", cursor_type="none")
                                    yield Static("── Components for this rail ──", id="reg_comp_header")
                                    yield DataTable(id="reg_comp_table", cursor_type="row")
                                    yield Button("Toggle Assign / Unassign", id="btn_toggle_assign", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        ct.add_columns("Desig.", "Part Number", "Voltage (V)", "Current (mA)")

        st = self.query_one("#summary_table", DataTable)
        st.add_columns("Rail (V)", "Total (mA)", "Total (A)")

        dt = self.query_one("#reg_detail_table", DataTable)
        dt.add_columns("Property", "Value")

        ct2 = self.query_one("#reg_comp_table", DataTable)
        ct2.add_columns("", "Desig.", "Part Number", "Voltage (V)", "Current (mA)")

        self.query_one("#reg_tree", PowerTree).root.expand()
    def _refresh_tables(self) -> None:
        ct = self.query_one("#components_table", DataTable)
        ct.clear()
        self._row_map = []

        volt_map = self._get_voltage_assignment_map() if self._regulators else {}

        for comp_idx, comp in enumerate(self._components):
            has_subs = bool(comp.sub_elements)
            total = comp.total_current_ma
            current_cell = (
                Text(f"{total:.1f}  \u03a3", style="bold")
                if has_subs
                else Text(f"{total:.1f}")
            )
            unassigned = self._regulators and not any(
                abs(v - comp.voltage) < 0.05 for v in volt_map.get(comp.designator, set())
            )
            desig_cell = Text(
                f"\u26a0 {comp.designator}" if unassigned else comp.designator,
                style="yellow" if unassigned else "",
            )
            ct.add_row(desig_cell, comp.part_number, f"{comp.voltage:.2f}", current_cell)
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

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_new":
            self.action_new()
        elif event.button.id == "btn_open":
            self.action_open()
        elif event.button.id == "btn_save":
            self.action_save()
        elif event.button.id == "btn_save_as":
            self.action_save_as()
        elif event.button.id == "btn_add":
            self.action_add_component()
        elif event.button.id == "btn_add_sub":
            self.action_add_sub_element()
        elif event.button.id == "btn_edit":
            self.action_edit_row()
        elif event.button.id == "btn_delete":
            self.action_delete_row()
        elif event.button.id == "btn_add_root_reg":
            self._action_add_root_reg()
        elif event.button.id == "btn_add_child_reg":
            self._action_add_child_reg()
        elif event.button.id == "btn_edit_reg":
            self._action_edit_reg()
        elif event.button.id == "btn_delete_reg":
            self._action_delete_reg()
        elif event.button.id == "btn_toggle_assign":
            self._action_toggle_assign()
        elif event.button.id == "btn_export_pdf":
            self._action_export_pdf()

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
        else:
            comp = self._components[comp_idx]
            removed_sub = comp.sub_elements.pop(sub_idx)
            self._refresh_tables()
            self._mark_unsaved()

    def action_new(self) -> None:
        self._components = []
        self._regulators = []
        self._selected_reg = None
        self._current_file = None
        self._row_map = []
        self._refresh_tables()
        self._refresh_regulator_tree()
        self.sub_title = ""
        self.query_one("#save_status", Static).update("New file — unsaved")

    def action_open(self) -> None:
        start = self._current_file.parent if self._current_file else Path.cwd()

        def _handle(path: str | None) -> None:
            if path:
                self._current_file = Path(path)
                self._load()

        self.push_screen(FilePickerScreen("open", "Open Components File", start_path=start), _handle)

    def action_save(self) -> None:
        if self._current_file is None:
            self.action_save_as()
        else:
            self._do_save()

    def action_save_as(self) -> None:
        start = self._current_file.parent if self._current_file else Path.cwd()
        initial = self._current_file.name if self._current_file else "components.json"

        def _handle(path: str | None) -> None:
            if path:
                self._current_file = Path(path)
                self._do_save()

        self.push_screen(FilePickerScreen("save", "Save Components File", start_path=start, initialfile=initial), _handle)

    def _do_save(self) -> None:
        data = {
            "components": [asdict(c) for c in self._components],
            "regulators": [_regulator_to_dict(r) for r in self._regulators],
        }
        self._current_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self.sub_title = self._current_file.name
        self.query_one("#save_status", Static).update(f"Saved \u2192 {self._current_file.name}")
        self.notify(f"Saved {len(self._components)} component(s) to {self._current_file.name}")

    def _load(self) -> None:
        try:
            raw = json.loads(self._current_file.read_text(encoding="utf-8"))
            # Support both old list format and new dict format
            if isinstance(raw, list):
                comp_data, reg_data = raw, []
            else:
                comp_data = raw.get("components", [])
                reg_data = raw.get("regulators", [])
            self._components = [
                Component(
                    designator=item["designator"],
                    part_number=item["part_number"],
                    voltage=item["voltage"],
                    current_ma=item["current_ma"],
                    sub_elements=[SubElement(**s) for s in item.get("sub_elements", [])],
                )
                for item in comp_data
            ]
            self._regulators = [_regulator_from_dict(r) for r in reg_data]
            self._selected_reg = None
            self._refresh_tables()
            self._refresh_regulator_tree()
            self.sub_title = self._current_file.name
            self.query_one("#save_status", Static).update(f"Loaded \u2190 {self._current_file.name}")
        except Exception as exc:
            self.notify(f"Could not load file: {exc}", severity="error")

    def _mark_unsaved(self) -> None:
        file_hint = f"  [{self._current_file.name}]" if self._current_file else ""
        self.query_one("#save_status", Static).update(f"Unsaved changes{file_hint} \u2014 ctrl+s to save")

    # ── Regulator Tree ────────────────────────────────────────────────

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        node = event.node
        if isinstance(node.data, Regulator):
            self._selected_reg = node.data
            self._update_reg_detail(node.data)

    def _refresh_regulator_tree(self) -> None:
        tree = self.query_one("#reg_tree", PowerTree)
        tree.clear()
        tree.root.expand()
        for reg in self._regulators:
            self._add_reg_node(tree.root, reg)
        if self._selected_reg is not None:
            self._update_reg_detail(self._selected_reg)
        # Keep component warning badges in sync
        self._refresh_tables()

    def _add_reg_node(self, parent_node, reg: Regulator) -> None:
        load = reg.load_current_ma(self._components)
        util = reg.utilization_pct(self._components)
        underloaded = reg.imin_ma > 0 and load < reg.imin_ma
        if util >= 100 or underloaded:
            style = "bold red"
        elif util >= 70:
            style = "orange1"
        else:
            style = "green"
        underload_tag = f"  \u26a0 UNDERLOAD ({load:.0f}<{reg.imin_ma:.0f} mA)" if underloaded else ""
        label = Text(
            f"{reg.designator}  {reg.part_number}  │  "
            f"{reg.vin:.1f}V\u2192{reg.vout:.1f}V  │  "
            f"{load:.0f}/{reg.iout_max_ma:.0f} mA ({util:.0f}%){underload_tag}",
            style=style,
        )
        node = parent_node.add(label, data=reg, expand=True)
        for desig in reg.assigned_designators:
            comp = next((c for c in self._components if c.designator == desig), None)
            if comp:
                node.add_leaf(Text(
                    f"{comp.designator}  {comp.part_number}  {comp.total_current_ma:.1f} mA",
                    style="dim",
                ))
        for child in reg.children:
            self._add_reg_node(node, child)

    def _update_reg_detail(self, reg: Regulator) -> None:
        self.query_one("#reg_detail_title", Static).update(
            f"{reg.designator}  \u2014  {reg.part_number}"
        )
        dt = self.query_one("#reg_detail_table", DataTable)
        dt.clear()
        load = reg.load_current_ma(self._components)
        util = reg.utilization_pct(self._components)
        pdiss = reg.power_dissipation_mw(self._components)
        tj = reg.junction_temp_c(self._components)
        eff = reg.effective_efficiency_pct()
        headroom = reg.iout_max_ma - load
        iin = reg.input_current_ma(self._components)
        dt.add_row("Type", f"{reg.conv_type} / {reg.reg_type}")
        dt.add_row("Vin \u2192 Vout", f"{reg.vin:.2f} V \u2192 {reg.vout:.2f} V")
        dt.add_row("Max Output", f"{reg.iout_max_ma:.1f} mA")
        if reg.imin_ma > 0:
            below = load < reg.imin_ma
            min_text = Text(
                f"{reg.imin_ma:.1f} mA{'  \u26a0 BELOW MINIMUM' if below else ''}",
                style="bold red" if below else "",
            )
            dt.add_row("Min Output", min_text)
        dt.add_row("Load Current", f"{load:.1f} mA  ({util:.1f}%)")
        dt.add_row("Headroom", f"{headroom:.1f} mA")
        dt.add_row("Input Current", f"{iin:.1f} mA")
        dt.add_row(
            "Efficiency",
            f"{eff:.1f} %{'  (auto)' if reg.reg_type == 'Linear' and reg.efficiency_pct == 0 else ''}",
        )
        dt.add_row("Power Diss.", f"{pdiss:.1f} mW")
        theta = reg._effective_theta_ja()
        method_labels = {
            "theta_ja": "θJA",
            "derating": f"Derating ({reg.derating_mw_per_c:.1f} mW/°C)",
            "tj_pd": f"Tj/Pd ({reg.tj_max_c:.0f} °C / {reg.pd_max_mw:.0f} mW)",
            "none": "None",
        }
        method_label = method_labels.get(reg.thermal_method, reg.thermal_method)
        if theta > 0:
            dt.add_row("Thermal (θJA)", f"{theta:.1f} °C/W  [{method_label}]")
        else:
            dt.add_row("Thermal (θJA)", f"N/A  [{method_label}]")
        if tj is not None:
            dt.add_row("Junction Temp", f"{tj:.1f} \u00b0C")
        else:
            dt.add_row("Junction Temp", "N/A (no thermal data)")
        dt.add_row("Quiescent", f"{reg.quiescent_ma:.1f} mA")
        self._update_reg_comp_table(reg)

    def _clear_reg_detail(self) -> None:
        self.query_one("#reg_detail_title", Static).update("No regulator selected")
        self.query_one("#reg_detail_table", DataTable).clear()
        self.query_one("#reg_comp_table", DataTable).clear()

    def _update_reg_comp_table(self, reg: Regulator) -> None:
        ct = self.query_one("#reg_comp_table", DataTable)
        ct.clear()
        desig_reg_map = self._get_designator_reg_list()
        matching = [c for c in self._components if abs(c.voltage - reg.vout) < 0.05]
        for comp in matching:
            is_here = comp.designator in reg.assigned_designators
            # Conflict only if another regulator at the SAME voltage already claims this designator
            other_same_volt = [
                r for r in desig_reg_map.get(comp.designator, [])
                if r is not reg and abs(r.vout - reg.vout) < 0.05
            ]
            is_elsewhere = not is_here and bool(other_same_volt)
            if is_elsewhere:
                marker = Text("!", style="red")
            elif is_here:
                marker = Text("\u2713", style="bold green")
            else:
                marker = Text("\u25cb", style="dim")
            ct.add_row(
                marker,
                comp.designator,
                comp.part_number,
                f"{comp.voltage:.2f}",
                f"{comp.total_current_ma:.1f}",
            )

    def _get_all_assigned_designators(self, regs: list[Regulator] | None = None) -> set[str]:
        if regs is None:
            regs = self._regulators
        result: set[str] = set()
        for reg in regs:
            result.update(reg.assigned_designators)
            result.update(self._get_all_assigned_designators(reg.children))
        return result

    def _action_add_root_reg(self) -> None:
        def handle(reg: Regulator | None) -> None:
            if reg is not None:
                self._regulators.append(reg)
                self._refresh_regulator_tree()
                self._mark_unsaved()
        self.push_screen(AddRegulatorScreen(), handle)

    def _action_add_child_reg(self) -> None:
        if self._selected_reg is None:
            return
        parent = self._selected_reg
        def handle(reg: Regulator | None) -> None:
            if reg is not None:
                parent.children.append(reg)
                self._refresh_regulator_tree()
                self._mark_unsaved()
        self.push_screen(AddRegulatorScreen(), handle)

    def _action_edit_reg(self) -> None:
        if self._selected_reg is None:
            return
        reg = self._selected_reg
        def handle(updated: Regulator | None) -> None:
            if updated is not None:
                if self._replace_regulator(self._regulators, reg, updated):
                    self._selected_reg = updated
                    self._refresh_regulator_tree()
                    self._update_reg_detail(updated)
                    self._mark_unsaved()
        self.push_screen(AddRegulatorScreen(existing=reg), handle)

    def _action_delete_reg(self) -> None:
        if self._selected_reg is None:
            return
        reg = self._selected_reg
        if self._remove_regulator(self._regulators, reg):
            self._selected_reg = None
            self._refresh_regulator_tree()
            self._clear_reg_detail()
            self._mark_unsaved()

    def _action_toggle_assign(self) -> None:
        if self._selected_reg is None:
            return
        reg = self._selected_reg
        ct = self.query_one("#reg_comp_table", DataTable)
        if ct.row_count == 0:
            return
        idx = ct.cursor_row
        if idx < 0:
            return
        matching = [c for c in self._components if abs(c.voltage - reg.vout) < 0.05]
        if idx >= len(matching):
            return
        comp = matching[idx]
        if comp.designator in reg.assigned_designators:
            reg.assigned_designators.remove(comp.designator)
        else:
            desig_reg_map = self._get_designator_reg_list()
            other_regs = [r for r in desig_reg_map.get(comp.designator, []) if r is not reg]
            # Block if another regulator on the SAME voltage rail already claims this designator
            same_volt_owners = [r for r in other_regs if abs(r.vout - reg.vout) < 0.05]
            if same_volt_owners:
                owner = same_volt_owners[0]
                self.notify(
                    f"{comp.designator} is already assigned to {owner.designator} ({owner.vout:.2f} V).\n"
                    "Unassign it there first before reassigning.",
                    severity="error",
                    title="Assignment Conflict",
                )
                return
            # Allow dual-supply only when two component entries exist with the same designator
            # at different voltages (e.g. U1 at +5 V and U1 at -5 V)
            if other_regs:
                same_desig_comps = [c for c in self._components if c.designator == comp.designator]
                dual_valid = len(same_desig_comps) >= 2 and any(
                    abs(c.voltage - comp.voltage) > 0.05 for c in same_desig_comps
                )
                if not dual_valid:
                    owner = other_regs[0]
                    self.notify(
                        f"{comp.designator} is assigned to {owner.designator} ({owner.vout:.2f} V). "
                        f"To use a dual supply, add a second '{comp.designator}' component entry "
                        f"at {reg.vout:.2f} V in the Components list.",
                        severity="error",
                        title="Dual-Supply Not Configured",
                    )
                    return
            reg.assigned_designators.append(comp.designator)
        self._refresh_regulator_tree()
        self._update_reg_detail(reg)
        self._mark_unsaved()

    def _get_voltage_assignment_map(self, regs: list[Regulator] | None = None) -> dict[str, set[float]]:
        """Maps designator → set of regulator vout values it is currently assigned to."""
        if regs is None:
            regs = self._regulators
        result: dict[str, set[float]] = defaultdict(set)
        for reg in regs:
            for desig in reg.assigned_designators:
                result[desig].add(reg.vout)
            for desig, vouts in self._get_voltage_assignment_map(reg.children).items():
                result[desig].update(vouts)
        return dict(result)

    def _get_designator_reg_list(self, regs: list[Regulator] | None = None) -> dict[str, list[Regulator]]:
        """Maps designator → list of Regulator objects that have it assigned."""
        if regs is None:
            regs = self._regulators
        result: dict[str, list[Regulator]] = defaultdict(list)
        for reg in regs:
            for desig in reg.assigned_designators:
                result[desig].append(reg)
            for desig, reg_list in self._get_designator_reg_list(reg.children).items():
                result[desig].extend(reg_list)
        return dict(result)

    def _find_regulator_owning(self, lst: list[Regulator], designator: str) -> Regulator | None:
        for reg in lst:
            if designator in reg.assigned_designators:
                return reg
            found = self._find_regulator_owning(reg.children, designator)
            if found:
                return found
        return None

    def _replace_regulator(self, lst: list[Regulator], target: Regulator, replacement: Regulator) -> bool:
        for i, r in enumerate(lst):
            if r is target:
                lst[i] = replacement
                return True
            if self._replace_regulator(r.children, target, replacement):
                return True
        return False

    def _action_export_pdf(self) -> None:
        if not self._regulators:
            self.notify("No regulators to export.", severity="warning")
            return
        start = self._current_file.parent if self._current_file else Path.cwd()
        stem = self._current_file.stem if self._current_file else "power_tree"
        initial = f"{stem}_power_report.pdf"

        def _handle(path: str | None) -> None:
            if not path:
                return
            try:
                self._generate_pdf(Path(path))
                self.notify(f"PDF saved → {Path(path).name}", title="Export Complete")
            except ImportError:
                self.notify(
                    "reportlab is required for PDF export.\nRun: pip install reportlab",
                    severity="error",
                    title="Missing Dependency",
                )
            except Exception as exc:
                self.notify(f"PDF export failed: {exc}", severity="error")

        self.push_screen(
            FilePickerScreen("save", "Export Power Tree Report (PDF)", start_path=start,
                             initialfile=initial, suffix=".pdf"),
            _handle,
        )

    def _generate_pdf(self, path: Path) -> None:  # noqa: C901
        from datetime import datetime

        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            HRFlowable,
            KeepTogether,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )

        PAGE_W, _ = A4
        L_MAR = R_MAR = 20 * mm
        CONTENT_W = PAGE_W - L_MAR - R_MAR   # ~170 mm

        doc = SimpleDocTemplate(
            str(path), pagesize=A4,
            leftMargin=L_MAR, rightMargin=R_MAR,
            topMargin=20 * mm, bottomMargin=20 * mm,
        )

        base = getSampleStyleSheet()
        S = {
            "title":    ParagraphStyle("rpt_title",   parent=base["Title"],
                                       fontSize=20, spaceAfter=2 * mm),
            "subtitle": ParagraphStyle("rpt_sub",     parent=base["Normal"],
                                       fontSize=10, spaceAfter=5 * mm,
                                       textColor=colors.HexColor("#555555")),
            "section":  ParagraphStyle("rpt_section", parent=base["Heading1"],
                                       fontSize=13, spaceBefore=6 * mm, spaceAfter=2 * mm,
                                       textColor=colors.HexColor("#2c3e50")),
            "reg0":     ParagraphStyle("rpt_reg0",    parent=base["Heading2"],
                                       fontSize=11, spaceBefore=5 * mm, spaceAfter=1 * mm,
                                       leftIndent=0),
            "reg1":     ParagraphStyle("rpt_reg1",    parent=base["Heading2"],
                                       fontSize=10, spaceBefore=4 * mm, spaceAfter=1 * mm,
                                       leftIndent=8 * mm),
            "reg2":     ParagraphStyle("rpt_reg2",    parent=base["Heading2"],
                                       fontSize=9,  spaceBefore=3 * mm, spaceAfter=1 * mm,
                                       leftIndent=16 * mm),
            "normal":   base["Normal"],
            "small":    ParagraphStyle("rpt_small",   parent=base["Normal"], fontSize=8),
        }

        # Wrap a flowable in a left-indent spacer column
        def indented(flowable, indent_mm: float):
            if indent_mm <= 0:
                return flowable
            t = Table(
                [["", flowable]],
                colWidths=[indent_mm * mm, CONTENT_W - indent_mm * mm],
            )
            t.setStyle(TableStyle([
                ("VALIGN",       (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING",  (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING",   (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING",(0, 0), (-1, -1), 0),
            ]))
            return t

        def prop_table(rows: list[tuple[str, str]], indent_mm: float) -> Table:
            cw1 = 44 * mm
            cw2 = CONTENT_W - cw1 - indent_mm * mm
            t = Table([[k, v] for k, v in rows], colWidths=[cw1, cw2])
            t.setStyle(TableStyle([
                ("FONTSIZE",       (0, 0), (-1, -1), 8),
                ("FONTNAME",       (0, 0), (0, -1), "Helvetica-Bold"),
                ("GRID",           (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
                ("ROWBACKGROUNDS", (0, 0), (-1, -1),
                 [colors.white, colors.HexColor("#f5f7fa")]),
                ("LEFTPADDING",    (0, 0), (-1, -1), 5),
                ("RIGHTPADDING",   (0, 0), (-1, -1), 5),
                ("TOPPADDING",     (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING",  (0, 0), (-1, -1), 2),
            ]))
            return t

        def comp_table(comps: list[Component], indent_mm: float) -> Table:
            cw1 = 26 * mm
            cw3 = 22 * mm
            cw4 = 26 * mm
            cw2 = CONTENT_W - cw1 - cw3 - cw4 - indent_mm * mm
            data = [["Designator", "Part Number", "Voltage (V)", "Current (mA)"]]
            for c in comps:
                suffix = "  Σ" if c.sub_elements else ""
                data.append([c.designator, c.part_number,
                              f"{c.voltage:.2f}", f"{c.total_current_ma:.1f}{suffix}"])
            t = Table(data, colWidths=[cw1, cw2, cw3, cw4])
            t.setStyle(TableStyle([
                ("BACKGROUND",    (0, 0), (-1, 0), colors.HexColor("#34495e")),
                ("TEXTCOLOR",     (0, 0), (-1, 0), colors.white),
                ("FONTNAME",      (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE",      (0, 0), (-1, -1), 8),
                ("GRID",          (0, 0), (-1, -1), 0.25, colors.HexColor("#aaaaaa")),
                ("ROWBACKGROUNDS",(0, 1), (-1, -1),
                 [colors.white, colors.HexColor("#ecf0f1")]),
                ("ALIGN",         (2, 0), (-1, -1), "RIGHT"),
                ("LEFTPADDING",   (0, 0), (-1, -1), 4),
                ("RIGHTPADDING",  (0, 0), (-1, -1), 4),
                ("TOPPADDING",    (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            return t

        story = []

        # ── Title ──────────────────────────────────────────────────────────
        project = self._current_file.stem if self._current_file else "Untitled Project"
        story.append(Paragraph("PCB Power Tree Report", S["title"]))
        story.append(Paragraph(
            f"Project: <b>{project}</b> &nbsp;│&nbsp; "
            f"Generated: {datetime.now().strftime('%Y-%m-%d  %H:%M')}",
            S["subtitle"],
        ))
        story.append(HRFlowable(width="100%", thickness=1.5,
                                color=colors.HexColor("#2c3e50")))
        story.append(Spacer(1, 5 * mm))

        # ── Supply Summary ─────────────────────────────────────────────────
        story.append(Paragraph("Supply Summary", S["section"]))
        rail_totals: dict[float, float] = defaultdict(float)
        for comp in self._components:
            rail_totals[comp.voltage] += comp.total_current_ma

        if rail_totals:
            sdata = [["Rail", "Total Current (mA)", "Total Current (A)"]]
            for voltage in sorted(rail_totals):
                tma = rail_totals[voltage]
                sdata.append([f"{voltage:.2f} V", f"{tma:.1f}", f"{tma / 1000:.3f}"])
            st = Table(sdata, colWidths=[50 * mm, 60 * mm, 60 * mm])
            st.setStyle(TableStyle([
                ("BACKGROUND",    (0, 0), (-1, 0), colors.HexColor("#2c3e50")),
                ("TEXTCOLOR",     (0, 0), (-1, 0), colors.white),
                ("FONTNAME",      (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE",      (0, 0), (-1, -1), 9),
                ("GRID",          (0, 0), (-1, -1), 0.4, colors.HexColor("#aaaaaa")),
                ("ROWBACKGROUNDS",(0, 1), (-1, -1),
                 [colors.white, colors.HexColor("#f0f4f8")]),
                ("ALIGN",         (1, 0), (-1, -1), "RIGHT"),
                ("LEFTPADDING",   (0, 0), (-1, -1), 6),
                ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
                ("TOPPADDING",    (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(st)

        story.append(Spacer(1, 6 * mm))

        # ── Power Tree ─────────────────────────────────────────────────────
        story.append(Paragraph("Power Tree", S["section"]))
        story.append(HRFlowable(width="100%", thickness=0.5,
                                color=colors.HexColor("#aaaaaa")))
        story.append(Spacer(1, 3 * mm))

        def render_reg(reg: Regulator, depth: int) -> None:
            load        = reg.load_current_ma(self._components)
            util        = reg.utilization_pct(self._components)
            pdiss       = reg.power_dissipation_mw(self._components)
            tj          = reg.junction_temp_c(self._components)
            eff         = reg.effective_efficiency_pct()
            iin         = reg.input_current_ma(self._components)
            headroom    = reg.iout_max_ma - load
            underloaded = reg.imin_ma > 0 and load < reg.imin_ma
            overloaded  = util >= 100

            if overloaded:
                status_txt = " ⚠ OVERLOADED"
                hdr_color  = "#c0392b"
            elif underloaded:
                status_txt = f" ⚠ UNDERLOAD ({load:.0f} &lt; {reg.imin_ma:.0f} mA)"
                hdr_color  = "#c0392b"
            elif util >= 70:
                status_txt = ""
                hdr_color  = "#e67e22"
            else:
                status_txt = ""
                hdr_color  = "#27ae60"

            indent_mm = depth * 8
            hdr_style = S[f"reg{min(depth, 2)}"]
            hdr_html = (
                f'<font color="{hdr_color}"><b>{reg.designator} \u2014 {reg.part_number}</b>'
                f"  &nbsp;\u2502&nbsp;  {reg.vin:.1f} V \u2192 {reg.vout:.1f} V"
                f"  &nbsp;\u2502&nbsp;  {load:.0f} / {reg.iout_max_ma:.0f} mA ({util:.0f}%)"
                f"{status_txt}</font>"
            )
            hdr_para = Paragraph(hdr_html, hdr_style)

            # Properties
            props: list[tuple[str, str]] = [
                ("Type",         f"{reg.conv_type} / {reg.reg_type}"),
                ("Vin \u2192 Vout", f"{reg.vin:.2f} V \u2192 {reg.vout:.2f} V"),
                ("Max Output",   f"{reg.iout_max_ma:.1f} mA"),
            ]
            if reg.imin_ma > 0:
                below_s = "  \u26a0 BELOW MINIMUM" if underloaded else ""
                props.append(("Min Output", f"{reg.imin_ma:.1f} mA{below_s}"))
            auto_note = "  (auto)" if reg.reg_type == "Linear" and reg.efficiency_pct == 0 else ""
            props += [
                ("Load Current",  f"{load:.1f} mA  ({util:.1f}%)"),
                ("Headroom",      f"{headroom:.1f} mA"),
                ("Input Current", f"{iin:.1f} mA"),
                ("Efficiency",    f"{eff:.1f}%{auto_note}"),
                ("Power Diss.",   f"{pdiss:.1f} mW"),
            ]
            theta = reg._effective_theta_ja()
            method_labels = {
                "theta_ja": "\u03b8JA",
                "derating": f"Derating ({reg.derating_mw_per_c:.1f} mW/\u00b0C)",
                "tj_pd":    f"Tj/Pd ({reg.tj_max_c:.0f} \u00b0C / {reg.pd_max_mw:.0f} mW)",
                "none":     "None",
            }
            ml = method_labels.get(reg.thermal_method, reg.thermal_method)
            props.append(("Thermal",
                          f"{theta:.1f} \u00b0C/W  [{ml}]" if theta > 0 else f"N/A  [{ml}]"))
            if tj is not None:
                props.append(("Junction Temp", f"{tj:.1f} \u00b0C"))
            props.append(("Quiescent", f"{reg.quiescent_ma:.1f} mA"))

            ptbl = prop_table(props, indent_mm)

            # Assigned components for this rail
            assigned_comps = [
                c for c in self._components
                if c.designator in reg.assigned_designators
                and abs(c.voltage - reg.vout) < 0.05
            ]

            block: list = [hdr_para, indented(ptbl, indent_mm)]
            if assigned_comps:
                comp_hdr = Paragraph(
                    "<b>Assigned Components</b>",
                    ParagraphStyle("ch", parent=S["small"],
                                   spaceBefore=2 * mm, spaceAfter=1 * mm,
                                   leftIndent=indent_mm * mm),
                )
                block.append(comp_hdr)
                block.append(indented(comp_table(assigned_comps, indent_mm), indent_mm))
            block.append(Spacer(1, 3 * mm))

            story.append(KeepTogether(block))

            for child in reg.children:
                render_reg(child, depth + 1)

        for reg in self._regulators:
            render_reg(reg, 0)

        doc.build(story)

    def _remove_regulator(self, lst: list[Regulator], target: Regulator) -> bool:
        for i, r in enumerate(lst):
            if r is target:
                del lst[i]
                return True
            if self._remove_regulator(r.children, target):
                return True
        return False
