"""Data tab: pick a sequence run or a time span and look through the logs.

The callbacks only leave requests, update_thread() does all the loading and drawing. Zooming works on the
plots themselves: after each zoom, the part on screen is loaded again with more detail.
"""

import threading
import time
from datetime import datetime
from pathlib import Path

import dearpygui.dearpygui as dpg
import numpy as np

from core import log_reader, sequence_executer

LEFT_WIDTH = 350
VIEW_SETTLE_S = 0.15  # wait for the zoom to stop before loading more detail
PYRO_PAD_BEFORE, PYRO_PAD_AFTER = 15, 45  # same, for hotfires without a sequence name
RUN_PAD_BEFORE, RUN_PAD_AFTER = 5, 30  # seconds shown around a sequence, so you see what happened after an abort
MAX_EVENT_LABELS = 15  # with more than this on screen, only the important ones get a label
MAX_EVENT_LINES = 40  # same for the lines
TICK_STEPS = (0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200)

# unit -> (title, relative height). Any other unit in the logs gets a plot of its own.
PLOTS = {
    "psi": ("Pressures (psi)", 3.0),
    "lbs": ("Thrust (lbs)", 1.8),
    "C": ("Temperatures (C)", 1.8),
    "V": ("Voltages (V)", 1.2),
}
VALVES = "valves"

# ---------------------------------------------------------------- calculated values
# Venturi sizes and fluids. Edit these, they are only read here. Diameters in inches, density in kg/m^3.
# !! The diameters are placeholders: put the real ones in before trusting the numbers !!
VENTURIS = {
    "LOX": {"inlet_in": 0.500, "throat_in": 0.200, "cd": 0.98, "density": 1141.0},
    "IPA": {"inlet_in": 0.500, "throat_in": 0.150, "cd": 0.98, "density": 786.0},
}
CALC = "Calc"  # "DAQ" name of the calculated channels
FLOW_UNIT, MR_UNIT = "lb/s", "O/F"
MR_MIN_FLOW_SHARE = 0.1  # MR only where the IPA flow is above this share of its highest value, else it blows up
CALC_POINTS = 2000  # when zoomed out, the pressures are averaged over this many steps before calculating
NONE = "(none)"
PLOTS[FLOW_UNIT] = ("Mass flow (lb/s)", 1.8)
PLOTS[MR_UNIT] = ("Mixture ratio (O/F)", 1.2)
_calc_pick = {}  # ("LOX", "inlet") -> location picked, kept between loads
_raw = {"base": False, "detail": False}
_recalc_wanted = False

LOX_COLORS = [(70, 160, 255), (0, 220, 230), (150, 130, 255), (120, 200, 255), (40, 110, 220), (0, 170, 170), (190, 170, 255)]
IPA_COLORS = [(255, 80, 80), (255, 150, 50), (255, 110, 170), (255, 190, 90), (210, 50, 50), (200, 110, 40), (255, 160, 160)]
OTHER_COLORS = [(250, 230, 60), (110, 230, 110), (235, 235, 235), (190, 220, 60), (60, 180, 110), (200, 180, 150), (170, 170, 170)]

EVENT_COLORS = {
    "open": (80, 220, 80),
    "close": (255, 70, 70),
    "fire": (255, 150, 0),
    "START": (255, 255, 255),
    "FINISHED": (255, 255, 255),
    "ABORTED": (255, 60, 255),
    "CANCELLED": (255, 60, 255),
}

_lock = threading.Lock()
_request = None  # ("scan",) or ("load", t0, t1, sequence start or None)
_redraw = False
_closing = False

_folder = Path(__file__).parents[1] / "logs"
_files = []
_choices = {}  # combo text -> ("load", ...) request

_range = None  # (t0, t1) that is loaded
_base = {}  # channel -> (times, values) over the whole range
_detail = {}  # same, only for the part on screen
_valves = []
_events = []  # (time, name, what)
_event_rows = []
_selected_event = -1
_shown = {}  # channel -> bool, remembered between loads
_colors = {}
_plot_on = {}  # unit -> bool

_zero = 0.0  # what time 0 is when not using clock time
_zero_name = ""
_sequence_start = None
_relative = False

_x_axes = []
_plot_tags = []
_layout = None  # what the plots were built for
_view = None
_labels_drawn_for = None  # view and y limits
_target = None  # (t0, t1) the axes are locked to until the plots have moved there
_locked_at = 0.0
_markers = [0.0, 0.0]


# ---------------------------------------------------------------- small helpers
def _ask(*request):
    global _request
    with _lock:
        _request = request


def _cancelled():
    return _request is not None or _closing


def _status(text, color=(200, 200, 200)):
    dpg.set_value("data_status", text)
    dpg.configure_item("data_status", color=color)


def _origin():
    """Dear PyGui rounds axis limits to about 7 digits, which is 128 s for a unix time. So the plots always
    use seconds from a nearby time, and clock time is only written on the axis labels."""
    if _relative:
        return _zero
    return _range[0] if _range else 0.0


def _to_x(t):
    return t - _origin()


def _to_time(x):
    return x + _origin()


def _format(t):
    if _relative:
        return f"T{t - _zero:+.3f}"
    return datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


def _length(seconds):
    if seconds < 1:
        return f"{seconds * 1000:.3g} ms"
    if seconds < 600:
        return f"{seconds:.4g} s"
    return f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} hr"


def _parse_time(text, day=None):
    """2026-12-16 21:51:49, with or without the seconds' decimals or the date"""
    text = text.strip()
    for form in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, form).timestamp()
        except ValueError:
            pass
    for form in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
        try:
            clock = datetime.strptime(text, form)
            day = day or datetime.now()
            return clock.replace(year=day.year, month=day.month, day=day.day).timestamp()
        except ValueError:
            pass
    raise ValueError(f"can't read the time '{text}', use 2026-12-16 21:51:49")


def _name(key):
    daq, location, unit = key
    twins = [k for k in _base if k[1] == location and k[2] == unit]
    return f"{location} ({daq})" if len(twins) > 1 else location


def _looks_disconnected(key):
    """Stuck on one value, or a pressure far below zero: there is probably no sensor on that channel"""
    if key[0] in ("ECU", CALC):
        return False
    y = _base[key][1]
    y = y[np.isfinite(y)]
    if len(y) < 0.5 * len(_base[key][1]):
        return True  # mostly impossible readings, which log_reader leaves out
    if len(y) < 20:
        return False
    low, mid, high = np.percentile(y, [5, 50, 95])
    return low == high or (key[2] == "psi" and mid < -50)


def _venturi_flow(fluid, inlet, throat):
    """Mass flow in lb/s from inlet and throat pressures in psi, for an incompressible fluid"""
    v = VENTURIS[fluid]
    beta = v["throat_in"] / v["inlet_in"]
    area = np.pi / 4 * (v["throat_in"] * 0.0254) ** 2
    dp = np.clip(inlet - throat, 0, None) * 6894.757
    with np.errstate(invalid="ignore"):
        kg_s = v["cd"] * area * np.sqrt(2 * v["density"] * dp / (1 - beta**4))
    return kg_s * 2.20462


def _averaged(t, y, t0, t1):
    """Thinned data keeps each step's min and max, so two channels can't be paired point by point. Averages
    over even steps instead. Empty steps become nan so the line has a gap."""
    edges = np.linspace(t0, t1, CALC_POINTS + 1)
    slot = np.clip(np.searchsorted(edges, t, side="right") - 1, 0, CALC_POINTS - 1)
    good = np.isfinite(y)
    count = np.bincount(slot[good], minlength=CALC_POINTS)
    total = np.bincount(slot[good], weights=y[good], minlength=CALC_POINTS)
    with np.errstate(invalid="ignore", divide="ignore"):
        return (edges[:-1] + edges[1:]) / 2, total / count


def _calc_key(fluid):
    return (CALC, f"{fluid} mass flow", FLOW_UNIT)


def _add_calculated(data, raw, t0, t1):
    """Adds mass flows and MR to data, from the pressures picked in the Calculated values section"""
    for key in [k for k in data if k[0] == CALC]:
        del data[key]
    by_name = {_name(k): k for k in data if k[2] == "psi"}
    flows = {}
    for fluid in VENTURIS:
        inlet, throat = (by_name.get(_calc_pick.get((fluid, part), NONE)) for part in ("inlet", "throat"))
        if inlet is None or throat is None:
            continue
        (ti, pi), (tt, pt) = data[inlet], data[throat]
        if raw:
            t = ti
            if inlet[0] == throat[0] and len(ti) == len(tt) and np.array_equal(ti, tt):
                p_throat = pt  # same DAQ: same samples
            else:
                p_throat = np.interp(ti, tt, pt, left=np.nan, right=np.nan)
            p_inlet = pi
        else:
            t, p_inlet = _averaged(ti, pi, t0, t1)
            p_throat = _averaged(tt, pt, t0, t1)[1]
        if len(t) == 0:
            continue
        flows[fluid] = (t, _venturi_flow(fluid, p_inlet, p_throat))
        data[_calc_key(fluid)] = flows[fluid]

    if "LOX" in flows and "IPA" in flows:
        t, lox = flows["LOX"]
        ti, ipa = flows["IPA"]
        ipa = np.interp(t, ti, ipa, left=np.nan, right=np.nan) if not np.array_equal(t, ti) else ipa
        highest = np.nanmax(ipa) if np.any(np.isfinite(ipa)) else 0
        with np.errstate(invalid="ignore", divide="ignore"):
            mr = np.where(ipa > MR_MIN_FLOW_SHARE * highest, lox / ipa, np.nan)
        data[(CALC, "MR", MR_UNIT)] = (t, mr)


def _recalculate():
    """After a different sensor was picked"""
    global _redraw
    if _range is None:
        return
    _add_calculated(_base, _raw["base"], *_range)
    if _detail and _view:
        _add_calculated(_detail, _raw["detail"], *_view)
    for key in _base:
        _shown.setdefault(key, True)
    _assign_colors()
    _fill_channel_list()
    _redraw = True


def _on_calc_pick(sender, app_data, which):
    global _recalc_wanted
    _calc_pick[which] = app_data
    _recalc_wanted = True  # done by update_thread, which owns the data


def _fill_calc_picks():
    """Fills the sensor dropdowns. Picks the venturi PTs by name the first time."""
    names = sorted(_name(k) for k in _base if k[2] == "psi" and k[0] != CALC)
    for fluid in VENTURIS:
        for part in ("inlet", "throat"):
            which = (fluid, part)
            if _calc_pick.get(which, NONE) not in names:
                guess = [n for n in names if n.lower().startswith(f"{fluid} venturi {part}".lower())]
                if guess or which not in _calc_pick:
                    _calc_pick[which] = guess[0] if guess else NONE
            dpg.configure_item(f"data_calc_{fluid}_{part}", items=[NONE] + names)
            dpg.set_value(f"data_calc_{fluid}_{part}", _calc_pick[which])


def _assign_colors():
    _colors.clear()
    used = {}
    for key in sorted(_base, key=lambda k: (k[2], k[1], k[0])):
        location = key[1].upper()
        family = "LOX" if location.startswith("LOX") else "IPA" if location.startswith("IPA") else "other"
        palette = {"LOX": LOX_COLORS, "IPA": IPA_COLORS, "other": OTHER_COLORS}[family]
        n = used.get((key[2], family), 0)
        used[(key[2], family)] = n + 1
        _colors[key] = palette[n % len(palette)]


def _line_theme(color, thickness=1.5):
    tag = f"data_line_theme_{color}_{thickness}"
    if not dpg.does_item_exist(tag):
        with dpg.theme(tag=tag):
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvPlotCol_Line, color, category=dpg.mvThemeCat_Plots)
                dpg.add_theme_style(dpg.mvPlotStyleVar_LineWeight, thickness, category=dpg.mvThemeCat_Plots)
    return tag


# ---------------------------------------------------------------- callbacks
def _on_pick(sender, app_data):
    if app_data in _choices:
        _ask(*_choices[app_data])


def _on_load(sender=None, app_data=None, user_data=None):
    try:
        t0 = _parse_time(dpg.get_value("data_from"))
        end = dpg.get_value("data_to").strip()
        t1 = _parse_time(end, datetime.fromtimestamp(t0)) if end else time.time()
        if t1 <= t0:
            raise ValueError("'To' has to be after 'From'")
    except (ValueError, OSError) as e:
        _status(str(e), (255, 80, 80))
        return
    dpg.set_value("data_pick", "")
    _ask("load", t0, t1, None)


def _on_folder(sender, app_data):
    global _folder
    _folder = Path(app_data["file_path_name"])
    dpg.set_value("data_folder", str(_folder))
    _ask("scan", True)


def _on_redraw(sender=None, app_data=None, user_data=None):
    global _redraw
    _redraw = True


def _on_time_mode(sender, app_data):
    _change_time_axis(app_data != "Clock time", _sequence_start, "sequence start")


def _change_time_axis(relative, zero, name):
    global _relative, _view
    _view = _visible_range()  # has to be read with the old axis, so the same data stays on screen
    _relative = relative
    _set_zero(zero, name)
    _on_redraw()


def _set_zero(t, name):
    global _zero, _zero_name
    if t is None:
        t, name = (_range[0], "start of this view") if _range else (0.0, "")
    _zero, _zero_name = t, name


def _on_zero_here(sender=None, app_data=None, user_data=None):
    if 0 <= _selected_event < len(_events):
        t, name, what = _events[_selected_event]
        dpg.set_value("data_time_mode", "Seconds from T-0")
        _change_time_axis(True, t, f"{name} {what}")


def _on_channel(sender, app_data, key):
    _shown[key] = app_data
    _on_redraw()


def _on_plot(sender, app_data, unit):
    _plot_on[unit] = app_data
    _on_redraw()


def _on_family(sender, app_data, family):
    """LOX / IPA / Other buttons: turns the group off if any of it is on"""
    group = [k for k in _base if (k[1].upper()[:3] if k[1].upper()[:3] in ("LOX", "IPA") else "Other") == family]
    turn_on = not any(_shown[k] for k in group)
    for key in group:
        _shown[key] = turn_on
        dpg.set_value(f"data_check_{key}", turn_on)
    _on_redraw()


def _on_event_pick(sender, app_data):
    if app_data in _event_rows:
        _go_to_event(_event_rows.index(app_data))


def _go_to_event(i):
    global _selected_event
    _selected_event = i
    dpg.set_value("data_events", _event_rows[i])
    view = _visible_range()
    width = min(view[1] - view[0], 20.0) if view else 20.0
    _set_view(_events[i][0] - width / 2, _events[i][0] + width / 2)


def _on_marker(sender, app_data, i):
    _markers[i] = _to_time(dpg.get_value(sender))
    for plot in _plot_tags:
        tag = f"{plot}_marker_{i}"
        if dpg.does_item_exist(tag) and dpg.get_alias_id(tag) != sender and tag != sender:
            dpg.set_value(tag, _to_x(_markers[i]))


def _on_markers_toggle(sender, app_data):
    view = _visible_range()
    if app_data and view:
        _markers[:] = [view[0] + (view[1] - view[0]) * f for f in (0.33, 0.67)]
    _on_redraw()


# ---------------------------------------------------------------- view
def _visible_range():
    if not _x_axes or not dpg.does_item_exist(_x_axes[0]):
        return _view or _range
    if _target:
        return _target
    low, high = dpg.get_axis_limits(_x_axes[0])
    if high <= low:  # not drawn yet
        return _view or _range
    return _to_time(low), _to_time(high)


def _set_view(t0, t1):
    """Limits stay locked until set_axis_limits_auto, so _release_view() undoes that once the plots have moved"""
    global _target, _locked_at
    for axis in _x_axes:
        dpg.set_axis_limits(axis, _to_x(t0), _to_x(t1))
    _target, _locked_at = (t0, t1), time.time()


def _release_view():
    global _target
    low, high = dpg.get_axis_limits(_x_axes[0]) if _x_axes else (0, 0)
    moved = abs(low - _to_x(_target[0])) + abs(high - _to_x(_target[1])) < 1e-3 * (_target[1] - _target[0])
    if moved or time.time() - _locked_at > 1:
        for axis in _x_axes:
            dpg.set_axis_limits_auto(axis)
        _target = None


def _clock_ticks(view):
    """About 8 round clock times across the view"""
    step = next((s for s in TICK_STEPS if (view[1] - view[0]) / s <= 10), TICK_STEPS[-1])
    midnight = datetime.fromtimestamp(view[0]).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    digits = 0 if step >= 1 else len(f"{step:g}".split(".")[-1]) if "e" not in f"{step:g}" else 5
    ticks = []
    for n in range(int(np.ceil((view[0] - midnight) / step)), int((view[1] - midnight) / step) + 1):
        seconds = round(n * step, 6)
        whole = int(seconds)
        text = f"{whole // 3600 % 24:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}"
        if digits:
            text += f"{seconds - whole:.{digits}f}"[1:]
        ticks.append((text, _to_x(midnight + seconds)))
    return tuple(ticks)


def _update_ticks(view):
    if _relative:
        return
    ticks = _clock_ticks(view)
    if ticks:
        for axis in _x_axes:
            dpg.set_axis_ticks(axis, ticks)


def _show_all(sender=None, app_data=None, user_data=None):
    if _range:
        _set_view(*_range)


# ---------------------------------------------------------------- drawing
def _units():
    units = [u for u in PLOTS if any(k[2] == u and _shown[k] for k in _base)]
    units += sorted({k[2] for k in _base if k[2] not in PLOTS and _shown[k]})
    if _valves:
        units.append(VALVES)
    return [u for u in units if _plot_on.get(u, True)]


def _build_plots(units):
    """One column of plots that share their time axis. Called when a plot is added or removed, or the time axis changes"""
    global _x_axes, _plot_tags, _layout
    _x_axes, _plot_tags = [], []
    _layout = (tuple(units), _relative, _zero)
    dpg.delete_item("data_plots", children_only=True)
    if not units:
        dpg.add_text("Nothing to show. Pick a sequence or a time span, and check that some channels are on.", parent="data_plots")
        return

    heights = [PLOTS.get(u, ("", 1.5))[1] if u != VALVES else max(1.0, 0.28 * len(_valves) + 0.5) for u in units]
    with dpg.subplots(len(units), 1, width=-1, height=-1, row_ratios=heights, link_all_x=True, no_title=True, parent="data_plots"):
        for n, unit in enumerate(units):
            plot = f"data_plot_{unit}"
            title = "Valves: bar = position, line = command" if unit == VALVES else PLOTS.get(unit, (unit or "No unit", 0))[0]
            with dpg.plot(tag=plot, crosshairs=True, no_title=True):
                label = ""
                if n == len(units) - 1:
                    label = f"Seconds from {_zero_name}" if _relative else f"Clock time, {datetime.fromtimestamp(_range[0]):%Y-%m-%d}"
                dpg.add_plot_axis(dpg.mvXAxis, label=label, tag=f"{plot}_x", no_initial_fit=True, no_tick_labels=n < len(units) - 1)
                _x_axes.append(f"{plot}_x")
                if unit == VALVES:
                    dpg.add_plot_axis(dpg.mvYAxis, label=title.split(":")[0], tag=f"{plot}_y")
                    dpg.set_axis_limits(f"{plot}_y", -0.2, len(_valves))
                    names = [v["name"] for v in reversed(_valves)]
                    dpg.set_axis_ticks(f"{plot}_y", tuple((name, i + 0.4) for i, name in enumerate(names)))
                else:
                    dpg.add_plot_axis(dpg.mvYAxis, label=title, tag=f"{plot}_y", auto_fit=True, range_fit=True)

                for what, color in EVENT_COLORS.items():
                    dpg.add_inf_line_series([], tag=f"{plot}_{what}", parent=f"{plot}_y")
                    dpg.bind_item_theme(f"{plot}_{what}", _line_theme(color, 1.0))
                if dpg.get_value("data_markers"):
                    for i, color in enumerate([(255, 255, 0), (0, 255, 255)]):
                        dpg.add_drag_line(
                            label="AB"[i], tag=f"{plot}_marker_{i}", color=color, thickness=1, no_fit=True,
                            default_value=_to_x(_markers[i]), callback=_on_marker, user_data=i,
                        )
            _plot_tags.append(plot)
    if _view or _range:
        _set_view(*(_view or _range))


def _draw():
    """Put the current data on the plots"""
    global _labels_drawn_for
    units = _units()
    rebuilt = _layout != (tuple(units), _relative, _zero) or dpg.get_value("data_markers") != dpg.does_item_exist(
        f"data_plot_{units[0]}_marker_0" if units else "data_markers"
    )
    if rebuilt:
        _build_plots(units)
        _update_ticks(_visible_range())

    for key in _base:
        series = f"data_series_{key}"
        axis = f"data_plot_{key[2]}_y"
        if not _shown[key] or key[2] not in units:
            if dpg.does_item_exist(series):
                dpg.delete_item(series)
            continue
        t, y = _plotted(key)
        if dpg.does_item_exist(series):
            dpg.set_value(series, [_to_x(t).tolist(), y.tolist()])
        else:
            dpg.add_line_series(_to_x(t).tolist(), y.tolist(), tag=series, parent=axis)
            dpg.bind_item_theme(series, _line_theme(_colors[key]))

    if VALVES in units and rebuilt:
        _draw_valves()

    events = _events_to_draw(MAX_EVENT_LINES)
    for plot in _plot_tags:
        for what in EVENT_COLORS:
            dpg.set_value(f"{plot}_{what}", [[_to_x(t) for t, _, w in events if w == what]])
    _labels_drawn_for = None


def _plotted(key):
    """The whole range, with the part on screen swapped for its detailed version"""
    t, y = _base[key]
    if key not in _detail or len(_detail[key][0]) == 0:
        return t, y
    fine_t, fine_y = _detail[key]
    a, b = np.searchsorted(t, fine_t[0]), np.searchsorted(t, fine_t[-1], side="right")
    return np.concatenate([t[:a], fine_t, t[b:]]), np.concatenate([y[:a], fine_y, y[b:]])


def _draw_valves():
    axis = f"data_plot_{VALVES}_y"
    for row, valve in enumerate(reversed(_valves)):
        t, percent = valve["position"]
        if np.any(np.isfinite(percent)):
            y = row + 0.8 * np.clip(percent, 0, 100) / 100
            dpg.add_shade_series(_to_x(t).tolist(), y.tolist(), y2=[float(row)] * len(t), parent=axis, tag=f"data_valve_pos_{row}")
            dpg.bind_item_theme(f"data_valve_pos_{row}", "data_valve_theme")
        t, state = valve["commanded"]
        if len(t):
            dpg.add_line_series(_to_x(t).tolist(), (row + 0.8 * state).tolist(), parent=axis, tag=f"data_valve_com_{row}")
            dpg.bind_item_theme(f"data_valve_com_{row}", _line_theme((235, 235, 235)))


def _is_important(event):
    _, name, what = event
    return what not in ("open", "close") or "main" in name.lower()


def _events_to_draw(limit):
    """The events on screen. Only pyros, main valves and sequence starts / ends when there are more than limit"""
    view = _visible_range()
    if not view or not dpg.get_value("data_valve_lines"):
        return []
    events = [e for e in _events if view[0] <= e[0] <= view[1]]
    if len(events) > limit:
        events = [e for e in events if _is_important(e)]
    if len(events) > limit:
        events = [e for e in events if e[2] not in ("open", "close")]
    return events


def _update_labels():
    """The y axis fits itself after the data is drawn, so the labels follow it"""
    global _labels_drawn_for
    if _plot_tags and not _target:
        now = (_visible_range(), tuple(dpg.get_axis_limits(f"{_plot_tags[0]}_y")))
        if now != _labels_drawn_for:
            _labels_drawn_for = now
            _draw_labels()


def _draw_labels():
    """Names next to the event lines, on the top plot, when there are few enough on screen to read"""
    for i in range(MAX_EVENT_LABELS):
        if dpg.does_item_exist(f"data_label_{i}"):
            dpg.delete_item(f"data_label_{i}")
    on_screen = _events_to_draw(MAX_EVENT_LABELS)
    if not _plot_tags or len(on_screen) > MAX_EVENT_LABELS:
        return
    low, high = dpg.get_axis_limits(f"{_plot_tags[0]}_y")
    for i, (t, name, what) in enumerate(on_screen):
        dpg.add_plot_annotation(
            parent=_plot_tags[0], tag=f"data_label_{i}", label=f"{name} {what}", default_value=(_to_x(t), high - (high - low) * (0.04 + 0.06 * i)),
            offset=(6, 0), clamped=False, color=tuple(int(c * 0.45) for c in EVENT_COLORS[what]) + (230,),
        )


def _fill_channel_list():
    dpg.delete_item("data_channels", children_only=True)
    units = [u for u in PLOTS if any(k[2] == u for k in _base)] + sorted({k[2] for k in _base if k[2] not in PLOTS})
    for unit in units:
        title = PLOTS.get(unit, (unit or "No unit", 0))[0]
        dpg.add_checkbox(label=title, parent="data_channels", default_value=_plot_on.get(unit, True), callback=_on_plot, user_data=unit)
        with dpg.table(parent="data_channels", header_row=False, policy=dpg.mvTable_SizingFixedFit, indent=16):
            dpg.add_table_column()
            dpg.add_table_column(width_stretch=True)
            dpg.add_table_column(init_width_or_weight=105, width_fixed=True)
            for key in sorted((k for k in _base if k[2] == unit), key=lambda k: (k[1], k[0])):
                with dpg.table_row():
                    dpg.add_checkbox(default_value=_shown[key], callback=_on_channel, user_data=key, tag=f"data_check_{key}")
                    text = _name(key) + (" (no sensor?)" if _looks_disconnected(key) else "")
                    dpg.add_text(text, color=_colors[key])
                    dpg.add_text("", tag=f"data_value_{key}")
    if _valves:
        dpg.add_checkbox(label="Valves", parent="data_channels", default_value=_plot_on.get(VALVES, True), callback=_on_plot, user_data=VALVES)


def _fill_event_list():
    global _event_rows
    words = {"START": "started", "FINISHED": "finished", "ABORTED": "ABORTED", "CANCELLED": "cancelled", "fire": "FIRE"}
    _event_rows = [f"{_format(t)}  {name} {words.get(what, what)}" + " " * (i % 7) for i, (t, name, what) in enumerate(_events)]
    dpg.configure_item("data_events", items=_event_rows)
    dpg.set_value("data_events", _event_rows[_selected_event] if 0 <= _selected_event < len(_event_rows) else "")


def _update_readout():
    """Values at the mouse, or at the markers when they are on"""
    if dpg.get_value("data_markers"):
        a, b = _markers
        dpg.set_value("data_readout", f"A {_format(a)}   B {_format(b)}\nB - A = {b - a:.4f} s, values show B - A")
        times = (a, b)
    else:
        hovered = [p for p in _plot_tags if dpg.does_item_exist(p) and dpg.is_item_hovered(p)]
        if not hovered:
            return
        times = (_to_time(dpg.get_plot_mouse_pos()[0]),)
        dpg.set_value("data_readout", f"At {_format(times[0])}\n")

    for key in _base:
        if not _shown[key] or not dpg.does_item_exist(f"data_value_{key}"):
            continue
        t, y = _plotted(key)
        values = []
        for when in times:
            i = int(np.searchsorted(t, when))
            near = [j for j in (i - 1, i) if 0 <= j < len(t) and np.isfinite(y[j])]
            values.append(float(y[min(near, key=lambda j: abs(t[j] - when))]) if near else None)
        if None in values:
            text = "-"
        else:
            text = f"{values[0]:.2f}" if len(values) == 1 else f"{values[1] - values[0]:+.2f}"
        dpg.set_value(f"data_value_{key}", text)


# ---------------------------------------------------------------- loading
def _scan(pick_newest):
    global _files, _choices
    _files = log_reader.scan_folder(_folder)
    runs = log_reader.find_runs(_files)
    day_events = log_reader.read_sequence_events(_folder, 0, 1e12) if runs else []
    found = []  # (time, text, request)
    for name, start, end in runs:
        began = _find_sequence_start(day_events, name, start)
        text = f"{name}   {datetime.fromtimestamp(began or start):%Y-%m-%d %H:%M:%S}   ({end - start:.0f} s)"
        found.append((start, text, ("load", min(began or start, start) - RUN_PAD_BEFORE, end + RUN_PAD_AFTER, began or start)))
    for t in log_reader.find_pyro_fires(_files):
        found.append((t, f"Pyro fired   {datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}", ("load", t - PYRO_PAD_BEFORE, t + PYRO_PAD_AFTER, t)))
    found.sort(key=lambda f: f[0], reverse=True)
    _choices = {text: request for _, text, request in found}
    days = log_reader.find_days(_files)
    for day in days:
        begin = datetime.strptime(day, "%Y-%m-%d").timestamp()
        # Only the part of the day that has logs
        inside = [f for f in _files if f.ok and f.end >= begin and f.start < begin + 86400]
        span = max(begin, min(f.start for f in inside)), min(begin + 86400, max(f.end for f in inside))
        _choices[f"Everything on {day}"] = ("load", span[0], span[1], None)
    dpg.configure_item("data_pick", items=list(_choices))
    with_data = sum(f.ok for f in _files)
    _status(f"{len(runs)} sequence runs, {with_data} log files" if with_data else "No logs with data in this folder")
    # Opens on the newest run, unless there are logs from a later day
    if pick_newest and found and f"{datetime.fromtimestamp(found[0][0]):%Y-%m-%d}" == days[0]:
        newest = found[0][1]
        dpg.set_value("data_pick", newest)
        _ask(*_choices[newest])


def _find_sequence_start(events, name, logs_start):
    """The run's own START event. The log files only start at the New Logs step, which is later."""
    began = None
    for t, sequence, what, _ in events:
        if t > logs_start + 2:
            break
        if what == "START":
            began = t if log_reader.re.sub(r"[^A-Za-z0-9]+", "-", sequence).strip("-")[:40] == name else None
        elif what in ("FINISHED", "ABORTED", "CANCELLED") and t < logs_start - 2:
            began = None
    return began


def _load(t0, t1, sequence_start):
    global _range, _base, _detail, _valves, _events, _selected_event, _sequence_start, _view, _redraw, _layout, _target
    if sequence_executer.is_running():
        _status("Waiting for the sequence to finish before reading logs...", (255, 200, 0))
    else:
        _status("Reading logs...")

    def progress(done, total):
        if total > 3:
            _status(f"Reading logs... {done}/{total}")

    files = log_reader.scan_folder(_folder)
    base, raw = log_reader.load_channels(files, t0, t1, cancelled=_cancelled, progress=progress)
    events, valves, battery = log_reader.load_ecu(files, t0, t1)
    for t, name, what, detail in log_reader.read_sequence_events(_folder, t0, t1):
        if what != "STEP":
            events.append((t, name, what))
    if battery is not None:
        base[("ECU", "ECU Battery", "V")] = battery

    _files[:] = files
    _range, _base, _detail = (t0, t1), base, {}
    _raw["base"] = raw
    _fill_calc_picks()
    _add_calculated(_base, raw, t0, t1)
    _valves, _events = valves, sorted(events)
    _selected_event, _sequence_start = -1, sequence_start
    _view = None
    for key in _base:
        _shown.setdefault(key, not _looks_disconnected(key))
    _assign_colors()

    _set_zero(sequence_start, "sequence start")
    _layout = None  # always rebuild
    for item, t in (("data_from", t0), ("data_to", t1)):
        dpg.set_value(item, datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S"))
    _fill_channel_list()
    _fill_event_list()
    _redraw = True
    _target = None
    if _base or _events:
        _status(f"{t1 - t0:.0f} s, {len(_base)} channels, {len(_events)} events")
    else:
        _status("No data in that time span", (255, 200, 0))


def _load_detail(view):
    global _detail, _redraw
    if view[1] - view[0] > 0.8 * (_range[1] - _range[0]):
        _detail = {}
        resolution = ""
    else:
        _status("Loading detail...")
        pad = max(0.01 * (view[1] - view[0]), 0.002)  # axis limits are not exact
        _detail, raw = log_reader.load_channels(_files, view[0] - pad, view[1] + pad, cancelled=_cancelled)
        _raw["detail"] = raw
        _add_calculated(_detail, raw, view[0] - pad, view[1] + pad)
        resolution = ", every sample loaded" if raw else ", zoom in more for every sample"
    _status(f"Showing {_length(view[1] - view[0])} of {_length(_range[1] - _range[0])}{resolution}")
    _redraw = True


def close():
    """Ends update_thread. It has to be done before Dear PyGui is, or the app crashes while closing."""
    global _closing
    _closing = True


def update_thread():
    global _request, _redraw, _view, _recalc_wanted
    main_thread = threading.main_thread()
    log_reader.is_busy = sequence_executer.is_running
    was_open = False
    moving = None  # (view, since when)

    while main_thread.is_alive() and not _closing:
        time.sleep(0.03)
        try:
            is_open = dpg.get_value("data_tab")
            if is_open and not was_open:
                _ask("scan", _range is None)  # pick up runs made since the tab was last open
            was_open = is_open
            if not is_open:
                continue

            with _lock:
                request, _request = _request, None
            if request is not None:
                if request[0] == "scan":
                    _scan(request[1])
                else:
                    _load(*request[1:])

            if _recalc_wanted:
                _recalc_wanted = False
                _recalculate()

            if _target and time.time() - _locked_at > 0.1:
                _release_view()

            if _redraw:
                _redraw = False
                _fill_event_list()
                _draw()

            if _range is None:
                continue
            view = _visible_range()
            if view and not _target and (_base or _events):
                if moving is None or moving[0] != view:
                    moving = (view, time.time())
                    _update_ticks(view)
                elif view != _view and time.time() - moving[1] > VIEW_SETTLE_S:
                    _view = view
                    _load_detail(view)
                elif view == _view:
                    _update_labels()
            _update_readout()

        except log_reader.Cancelled:
            pass  # something else was picked
        except Exception as e:
            print(f"[DATA] {type(e).__name__}: {e}")
            if main_thread.is_alive():
                time.sleep(0.5)


# ---------------------------------------------------------------- layout
def build():
    with dpg.theme(tag="data_valve_theme"):
        with dpg.theme_component(dpg.mvAll):
            dpg.add_theme_color(dpg.mvPlotCol_Fill, (80, 220, 80, 110), category=dpg.mvThemeCat_Plots)
            dpg.add_theme_color(dpg.mvPlotCol_Line, (80, 220, 80, 110), category=dpg.mvThemeCat_Plots)

    dpg.add_file_dialog(
        directory_selector=True, show=False, modal=True, callback=_on_folder, cancel_callback=lambda *_: None,
        tag="data_folder_dialog", width=700, height=400, default_path=str(_folder),
    )

    with dpg.tab(label="Data", tag="data_tab"):
        with dpg.group(horizontal=True):
            dpg.add_text("Show")
            dpg.add_combo([], tag="data_pick", width=400, callback=_on_pick)
            dpg.add_text("or from")
            dpg.add_input_text(tag="data_from", width=150, hint="2026-12-16 21:51:49", on_enter=True, callback=_on_load)
            dpg.add_text("to")
            dpg.add_input_text(tag="data_to", width=150, hint="empty = now", on_enter=True, callback=_on_load)
            dpg.add_button(label="Load", callback=_on_load)
            dpg.add_button(label="Log folder...", callback=lambda: dpg.show_item("data_folder_dialog"))
            dpg.add_text(str(_folder), tag="data_folder", color=(130, 130, 130))
        with dpg.group(horizontal=True):
            dpg.add_radio_button(["Clock time", "Seconds from T-0"], tag="data_time_mode", default_value="Clock time", horizontal=True, callback=_on_time_mode)
            dpg.add_checkbox(label="Valve lines", tag="data_valve_lines", default_value=True, callback=_on_redraw)
            dpg.add_checkbox(label="A/B markers", tag="data_markers", callback=_on_markers_toggle)
            dpg.add_button(label="Zoom out", callback=_show_all)
            dpg.add_text("", tag="data_status")

        with dpg.group(horizontal=True):
            with dpg.child_window(width=LEFT_WIDTH, height=-1, border=False):
                with dpg.group(horizontal=True):
                    for family in ("LOX", "IPA", "Other"):
                        dpg.add_button(label=family, width=70, callback=_on_family, user_data=family)
                dpg.add_text("Hover over a plot for values\n", tag="data_readout")
                with dpg.collapsing_header(label="Calculated values (mass flow, MR)", default_open=False):
                    with dpg.table(header_row=True, policy=dpg.mvTable_SizingFixedFit):
                        dpg.add_table_column(label="")
                        dpg.add_table_column(label="Inlet PT", width_stretch=True)
                        dpg.add_table_column(label="Throat PT", width_stretch=True)
                        for fluid in VENTURIS:
                            with dpg.table_row():
                                dpg.add_text(fluid)
                                for part in ("inlet", "throat"):
                                    dpg.add_combo([NONE], default_value=NONE, tag=f"data_calc_{fluid}_{part}", width=-1, callback=_on_calc_pick, user_data=(fluid, part))
                    sizes = "\n".join(
                        f"{f}: {v['inlet_in']:.3f} in inlet, {v['throat_in']:.3f} in throat, Cd {v['cd']}, {v['density']:.0f} kg/m^3"
                        for f, v in VENTURIS.items()
                    )
                    dpg.add_text(sizes + "\n(set in VENTURIS at the top of data_tab.py)", color=(140, 140, 140))
                with dpg.child_window(tag="data_channels", height=-255, border=False):
                    pass
                dpg.add_text("Events (click to go there)", color=(160, 160, 160))
                dpg.add_listbox([], tag="data_events", width=-1, num_items=10, callback=_on_event_pick)
                dpg.add_button(label="Make the selected event T-0", width=-1, callback=_on_zero_here)
            with dpg.child_window(tag="data_plots", width=-1, height=-1, border=False, no_scrollbar=True):
                dpg.add_text("Pick a sequence or a time span above.")
