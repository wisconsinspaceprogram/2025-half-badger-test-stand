import dearpygui.dearpygui as dpg
from pathlib import Path

# The P&ID is laid out in "image pixels" on a 700x700 image. Every overlay item is
# recorded here so rescale_pnid() can resize the image and move the overlays with it.
PNID_BASE_SIZE = 700
PNID_IMAGE_TAG = "pnid_image"
DATA_LINE_SPACING = 10

# (item tag, anchor x, anchor y, fixed dx, fixed dy)
# pos = origin + anchor * scale + fixed offset   (text / icons themselves don't scale)
_layout_items = []


def _reset_layout():
    _layout_items.clear()
    _instruments.clear()
    _instrument_lit.clear()
    _leaders.clear()
    _tips.clear()
    _right_aligned.clear()


def _add_pnid_image(texture_tag, origin):
    dpg.add_image(texture_tag, tag=PNID_IMAGE_TAG, pos=origin, width=PNID_BASE_SIZE, height=PNID_BASE_SIZE)


# Values left of their sensor end at the anchor instead of starting there. tag -> (anchor x, anchor y, dy)
_right_aligned = {}
_scale_origin = [1.0, (0, 0)]


def make_data_stack(location: str, start: tuple, offset: tuple, count: int, up: bool, right_align: bool = False):
    pnid_data_tags = []

    for i in range(count):
        tag = f"PNID_{location.lower()}_data_{i}"
        dy = DATA_LINE_SPACING * (-i if up else i)
        dpg.add_text(
            default_value="22.1c",
            tag=tag,
            pos=(offset[0] + start[0], offset[1] + start[1] + dy),
            show=True,
        )
        if right_align:
            _right_aligned[tag] = (start[0], start[1], dy)
        else:
            _layout_items.append((tag, start[0], start[1], 0, dy))
        pnid_data_tags.append(tag)

    return pnid_data_tags


# Sensor symbols: a small circle with PT / TC / LC in it, where the sensor is mounted, joined to the pipe by a
# short line. The circle lights up in the line's color when a sensor with that unit is mapped to its location.
INSTRUMENT_SIZE = 20
INSTRUMENT_UNITS = {"PT": ("psi",), "TC": ("C",), "LC": ("lbs",)}
INSTRUMENT_OFF = (110, 110, 110, 255)
LOX_COLOR = (80, 150, 255, 255)
IPA_COLOR = (245, 80, 80, 255)
GN2_COLOR = (40, 190, 40, 255)
ENGINE_COLOR = (215, 220, 228, 255)
LEADER_TAG = "pnid_leaders"
_instruments = []  # (tag, location in lower case, units, color, centre, is square)
_instrument_lit = {}
_leaders = []  # (line tag, pipe point, symbol centre, is square) in image pixels
_tips = []  # (dot tag, point) in image pixels
TIP_RADIUS = 2.8


def _symbol_size(scale: float) -> float:
    # The symbols shrink a bit on small screens so the ones around the chamber don't pile up
    return INSTRUMENT_SIZE * max(0.65, min(scale, 1.0))


def _leader_start(center: tuple, pipe: tuple, scale: float, half: float, square: bool) -> tuple:
    """Where the leader leaves the symbol: on its edge, pointing at the pipe point (screen pixels in the drawlist)"""
    cx, cy = center[0] * scale, center[1] * scale
    dx, dy = pipe[0] * scale - cx, pipe[1] * scale - cy
    length = (dx * dx + dy * dy) ** 0.5
    if length == 0:
        return cx, cy
    ux, uy = dx / length, dy / length
    reach = half / max(abs(ux), abs(uy)) if square else half
    return cx + ux * reach, cy + uy * reach


def make_instrument(kind: str, location: str, center: tuple, pipe: tuple, color: tuple, mount: str = None):
    """A PT / TC / LC symbol at center, with a line to the point it's mounted at.

    mount=None: circle, line to the pipe (the plain P&ID style).
    mount="probe": circle, black dot where the probe tip sits (inside the chamber).
    mount="skin": square, black dot where it's stuck to the outside of the wall.
    """
    tag = f"PNID_instrument_{location.lower()}_{kind}"
    square = mount == "skin"
    if not dpg.does_item_exist(LEADER_TAG):
        # A drawlist ignores pos, so it sits in a group that gets moved
        with dpg.group(pos=(0, 0), tag=LEADER_TAG + "_group"):
            dpg.add_drawlist(PNID_BASE_SIZE, PNID_BASE_SIZE, tag=LEADER_TAG)
    half = INSTRUMENT_SIZE / 2
    start = _leader_start(center, pipe, 1.0, half, square)
    dpg.draw_line(pipe, start, color=INSTRUMENT_OFF, thickness=1.5, parent=LEADER_TAG, tag=tag + "_leader")
    _leaders.append((tag + "_leader", pipe, center, square))
    if mount:
        dpg.draw_circle(pipe, TIP_RADIUS, color=INSTRUMENT_OFF, fill=(0, 0, 0, 255), thickness=1.5, parent=LEADER_TAG, tag=tag + "_tip")
        _tips.append((tag + "_tip", pipe))

    with dpg.group(pos=(center[0] - half, center[1] - half), tag=tag + "_group"):
        with dpg.drawlist(INSTRUMENT_SIZE, INSTRUMENT_SIZE, tag=tag + "_drawlist"):
            if square:
                dpg.draw_rectangle((1, 1), (INSTRUMENT_SIZE - 1, INSTRUMENT_SIZE - 1), color=INSTRUMENT_OFF, fill=(30, 30, 32, 255), thickness=1.5, tag=tag + "_circle")
            else:
                dpg.draw_circle((half, half), half - 1, color=INSTRUMENT_OFF, fill=(30, 30, 32, 255), thickness=1.5, tag=tag + "_circle")
            dpg.draw_text((half - 6.5, half - 6), kind, size=12, color=INSTRUMENT_OFF, tag=tag + "_text")
    _instruments.append((tag, location.lower(), INSTRUMENT_UNITS[kind], color, center, square))
    _instrument_lit[tag] = False


def update_instruments(shown):
    """shown: {data tag: its text} for the P&ID values on screen. Lights up the circles that have a sensor."""
    scale, origin = _scale_origin
    for tag, text in shown.items():
        if tag in _right_aligned:
            ax, ay, dy = _right_aligned[tag]
            width = (dpg.get_text_size(text) or (7 * len(text), 0))[0]
            dpg.configure_item(tag, pos=(int(origin[0] + ax * scale - width), int(origin[1] + ay * scale + dy)))

    for tag, location, units, color, _, _ in _instruments:
        lit = any(t[5:].rsplit("_data_", 1)[0] == location and text.endswith(units) for t, text in shown.items())
        if lit != _instrument_lit.get(tag):
            _instrument_lit[tag] = lit
            for part in ("_circle", "_text", "_leader", "_tip"):
                # The tip only recolors its ring; its fill stays black
                if dpg.does_item_exist(tag + part):
                    dpg.configure_item(tag + part, color=color if lit else INSTRUMENT_OFF)


def make_pnid_valve_icons(location: str, start: tuple, offset: tuple):
    pnid_valve_tags = []

    tag = f"PNID_{location.lower()}_valve"
    pnid_valve_tags.append(tag)
    with dpg.group(pos=(offset[0] + start[0], offset[1] + start[1]), tag=tag + "_group"):
        with dpg.drawlist(25, 25):
            dpg.draw_rectangle((0, 0), (25, 25), color=(0, 255, 0, 255), fill=(0, 255, 0, 200), tag=tag + "_desired")
            dpg.draw_circle((12.5, 12.5), radius=7, color=(255, 0, 0, 255), fill=(255, 0, 0, 200), tag=tag + "_actual")

    # Anchor on the icon's centre so it stays over the valve symbol when the image shrinks/grows
    _layout_items.append((tag + "_group", start[0] + 12.5, start[1] + 12.5, -12.5, -12.5))
    return pnid_valve_tags


def rescale_pnid(scale: float, origin: tuple = (0, 0)):
    """Resize the P&ID image and reposition every overlay to match."""
    _scale_origin[:] = [scale, origin]
    if dpg.does_item_exist(PNID_IMAGE_TAG):
        size = int(PNID_BASE_SIZE * scale)
        dpg.configure_item(PNID_IMAGE_TAG, width=size, height=size, pos=(int(origin[0]), int(origin[1])))

    if dpg.does_item_exist(LEADER_TAG):
        size = int(PNID_BASE_SIZE * scale)
        dpg.configure_item(LEADER_TAG, width=size, height=size)
        dpg.configure_item(LEADER_TAG + "_group", pos=(int(origin[0]), int(origin[1])))
        half = _symbol_size(scale) / 2
        for tag, pipe, center, square in _leaders:
            start = _leader_start(center, pipe, scale, half, square)
            dpg.configure_item(tag, p1=(pipe[0] * scale, pipe[1] * scale), p2=start)
        tip_radius = TIP_RADIUS * _symbol_size(scale) / INSTRUMENT_SIZE
        for tag, point in _tips:
            dpg.configure_item(tag, center=(point[0] * scale, point[1] * scale), radius=tip_radius)

    size = _symbol_size(scale)
    half = size / 2
    for tag, _, _, _, center, square in _instruments:
        dpg.configure_item(tag + "_group", pos=(int(origin[0] + center[0] * scale - half), int(origin[1] + center[1] * scale - half)))
        dpg.configure_item(tag + "_drawlist", width=int(size), height=int(size))
        if square:
            dpg.configure_item(tag + "_circle", pmin=(1, 1), pmax=(size - 1, size - 1))
        else:
            dpg.configure_item(tag + "_circle", center=(half, half), radius=half - 1)
        dpg.configure_item(tag + "_text", pos=(half - 6.5 * size / INSTRUMENT_SIZE, half - 6 * size / INSTRUMENT_SIZE), size=12 * size / INSTRUMENT_SIZE)

    for tag, ax, ay, dx, dy in _layout_items:
        if dpg.does_item_exist(tag):
            dpg.configure_item(tag, pos=(int(origin[0] + ax * scale + dx), int(origin[1] + ay * scale + dy)))


def build_full_setup():
    pnid_data_tags = []
    pnid_valve_tags = []

    width, height, channels, data = dpg.load_image(str(Path(__file__).parents[1] / "assets" / "images" / "BasicP&ID.png"))

    with dpg.texture_registry(show=False):
        dpg.add_static_texture(width=width, height=height, default_value=data, tag="P&ID Image")

    # Positions are relative to the container the P&ID is built in (the P&ID panel on the main tab)
    pnid_location = (0, 0)
    _reset_layout()
    _add_pnid_image("P&ID Image", pnid_location)
    pnid_data_tags.extend(make_data_stack("LOX Tank Top", (210, 110), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("LOX Tank Bottom", (265, 202), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("LOX Venturi", (545, 245), pnid_location, count=5, up=False))
    pnid_data_tags.extend(make_data_stack("LOX Manifold", (560, 380), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("IPA Manifold", (560, 485), pnid_location, count=5, up=False))
    pnid_data_tags.extend(make_data_stack("IPA Tank Bottom", (210, 615), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("IPA Tank Top", (150, 510), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("Combustion Chamber", (660, 425), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("Custom", (50, 150), pnid_location, count=15, up=False))

    pnid_valve_tags.extend(make_pnid_valve_icons("GN2 Main", (179, 394), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Tank Vent", (59, 499), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Fill Dump", (59, 594), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Purge", (367, 474), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Purge", (367, 341), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Main", (499, 538), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Main", (499, 329), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Venturi Vent", (500, 144), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Venturi Iso", (392, 184), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill", (305, 144), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill Vent", (388, 53), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Tank Vent", (130, 90), pnid_location))

    valve_locs = [
        "GN2 Main",
        "IPA Tank Vent",
        "IPA Fill Dump",
        "IPA Purge",
        "LOX Purge",
        "IPA Main",
        "LOX Main",
        "LOX Venturi Vent",
        "LOX Venturi Iso",
        "LOX Fill",
        "LOX Fill Vent",
        "LOX Tank Vent",
        "Honkus"
    ]
    sensor_locs = [ 
        "LOX Tank Top",
        "LOX Tank Bottom",
        "LOX Venturi",
        "LOX Manifold",
        "IPA Manifold",
        "IPA Tank Bottom",
        "IPA Tank Top",
        "Combustion Chamber",
        "Custom",
    ]

    return pnid_data_tags, pnid_valve_tags, valve_locs, sensor_locs


def build_nov_9_hotfire_setup():
    pnid_data_tags = []
    pnid_valve_tags = []

    width, height, channels, data = dpg.load_image(str(Path(__file__).parents[1] / "assets" / "images" / "hotfire_config_nov_9.png"))

    with dpg.texture_registry(show=False):
        dpg.add_static_texture(width=width, height=height, default_value=data, tag="P&ID Image")

    # Positions are relative to the container the P&ID is built in (the P&ID panel on the main tab)
    pnid_location = (0, 0)
    _reset_layout()
    _add_pnid_image("P&ID Image", pnid_location)
    pnid_data_tags.extend(make_data_stack("LOX Tank Top", (210, 110), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("LOX Tank Bottom", (265, 202), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("LOX Venturi", (545, 245), pnid_location, count=5, up=False))
    pnid_data_tags.extend(make_data_stack("LOX Manifold", (560, 380), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("IPA Manifold", (560, 485), pnid_location, count=5, up=False))
    pnid_data_tags.extend(make_data_stack("IPA Tank Bottom", (210, 615), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("IPA Tank Top", (150, 510), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("Combustion Chamber", (660, 425), pnid_location, count=5, up=True))
    pnid_data_tags.extend(make_data_stack("Custom", (50, 150), pnid_location, count=15, up=False))

    pnid_valve_tags.extend(make_pnid_valve_icons("GN2 Main", (179, 394), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Tank Vent", (59, 499), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Fill Dump", (59, 594), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Purge", (367, 474), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Purge", (367, 341), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Main", (499, 538), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Main", (499, 329), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill", (305, 144), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill Vent", (388, 53), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Tank Vent", (130, 90), pnid_location))

    valve_locs = [
        "GN2 Main",
        "IPA Tank Vent",
        "IPA Fill Dump",
        "IPA Purge",
        "LOX Purge",
        "IPA Main",
        "LOX Main",
        "LOX Fill",
        "LOX Fill Vent",
        "LOX Tank Vent",
        "Not Connected"
    ]
    sensor_locs = [
        "LOX Tank Top",
        "LOX Tank Bottom",
        "LOX Venturi",
        "LOX Manifold",
        "IPA Manifold",
        "IPA Tank Bottom",
        "IPA Tank Top",
        "Combustion Chamber",
        "Custom",
        "Not Connected"
    ]

    return pnid_data_tags, pnid_valve_tags, valve_locs, sensor_locs


def build_fall_2026_setup():
    pnid_data_tags = []
    pnid_valve_tags = []

    width, height, channels, data = dpg.load_image(str(Path(__file__).parents[1] / "assets" / "images" / "pnid_2026.png"))

    with dpg.texture_registry(show=False):
        dpg.add_static_texture(width=width, height=height, default_value=data, tag="P&ID Image")

    pnid_location = (0, 0)
    _reset_layout()
    _add_pnid_image("P&ID Image", pnid_location)
    # Sensors on the P&ID: symbol, location, circle centre, point on the pipe, color. The values go next to them.
    instruments = [
        ("PT", "GN2 Reg Outlet", (374, 72), (350, 72), GN2_COLOR),
        ("PT", "GN2 Bottle", (398, 130), (375, 130), GN2_COLOR),
        ("PT", "LOX Tank Top", (224, 140), (200, 140), LOX_COLOR),
        ("TC", "LOX Tank Top", (245, 140), (234, 140), LOX_COLOR),
        ("TC", "LOX Tank Bottom", (224, 314), (200, 314), LOX_COLOR),
        ("PT", "LOX Venturi Inlet", (176, 358), (200, 358), LOX_COLOR),
        ("PT", "LOX Venturi Throat", (174, 412), (195, 412), LOX_COLOR),
        ("PT", "LOX Manifold", (258, 560), (310, 560), LOX_COLOR),
        ("PT", "IPA Tank Bottom", (524, 314), (500, 314), IPA_COLOR),
        ("TC", "IPA Tank Bottom", (545, 314), (534, 314), IPA_COLOR),
        ("PT", "IPA Venturi Throat", (526, 412), (505, 412), IPA_COLOR),
        ("PT", "IPA Manifold", (442, 560), (390, 560), IPA_COLOR),
        ("LC", "Thrust", (350, 562), (350, 580), ENGINE_COLOR),
        # Chamber: one column each side. Each internal TC (circle, dot inside the chamber) shares its axial station
        # with the skin TC (square, dot on the outer wall) across from it: y = 606, 618 and 638 (converging).
        # The PT rows sit at y = 592, the lowest that lets the leader clear the injector plate's overhang.
        ("PT", "Chamber PT 1", (288, 592), (320, 597), ENGINE_COLOR, "probe"),
        ("TC", "Chamber TC 1", (288, 612), (330, 606), ENGINE_COLOR, "probe"),
        ("TC", "Chamber TC 2", (288, 632), (330, 618), ENGINE_COLOR, "probe"),
        ("TC", "Chamber Converging TC", (288, 652), (343, 638), ENGINE_COLOR, "probe"),
        ("PT", "Chamber PT 2", (412, 592), (380, 597), ENGINE_COLOR, "probe"),
        ("TC", "Chamber Ext Wall TC 1", (412, 612), (382, 606), ENGINE_COLOR, "skin"),
        ("TC", "Chamber Ext Wall TC 2", (412, 632), (382, 618), ENGINE_COLOR, "skin"),
        ("TC", "Chamber Ext Converging TC", (412, 652), (368, 638), ENGINE_COLOR, "skin"),
    ]
    for kind, location, center, pipe, color, *mount in instruments:
        make_instrument(kind, location, center, pipe, color, *mount)

    # Where the values go (top left of the text): location, position, how many lines
    stacks = [
        ("GN2 Reg Outlet", (388, 66), 1),
        ("GN2 Bottle", (412, 124), 2),
        ("LOX Tank Top", (259, 134), 3),
        ("LOX Tank Bottom", (238, 308), 2),
        ("LOX Venturi Inlet", (163, 352), 2),
        ("LOX Venturi Throat", (161, 406), 2),
        ("LOX Venturi Outlet", (186, 436), 2),
        ("LOX Manifold", (244, 554), 1),
        ("IPA Tank Top", (434, 127), 2),
        ("IPA Tank Bottom", (559, 303), 3),
        ("IPA Venturi Inlet", (540, 352), 2),
        ("IPA Venturi Throat", (540, 406), 2),
        ("IPA Venturi Outlet", (540, 436), 2),
        ("IPA Manifold", (456, 554), 1),
        ("Purge Bottle", (380, 330), 2),
        ("Thrust", (326, 530), 2),
        ("Chamber PT 1", (274, 586), 1),
        ("Chamber TC 1", (274, 606), 1),
        ("Chamber TC 2", (274, 626), 1),
        ("Chamber Converging TC", (274, 646), 1),
        ("Chamber PT 2", (426, 586), 1),
        ("Chamber Ext Wall TC 1", (426, 606), 1),
        ("Chamber Ext Wall TC 2", (426, 626), 1),
        ("Chamber Ext Converging TC", (426, 646), 1),
        ("Combustion Chamber", (480, 600), 2),
        ("TCA 1", (480, 624), 1),
        ("TCA 2", (480, 636), 1),
        ("TCA 3", (480, 648), 1),
    ]
    # Stacks left of the pipe they belong to end at their position, so the numbers sit next to the sensor
    left_side = {"LOX Venturi Inlet", "LOX Venturi Throat", "LOX Venturi Outlet", "LOX Manifold", "Chamber PT 1", "Chamber TC 1", "Chamber TC 2", "Chamber Converging TC"}
    for location, position, count in stacks:
        pnid_data_tags.extend(make_data_stack(location, position, pnid_location, count=count, up=False, right_align=location in left_side))
    pnid_data_tags.extend(make_data_stack("Custom", (12, 545), pnid_location, count=15, up=False))

    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Press", (262.5, 17.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Press", (412.5, 17.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Tank Vent", (97.5, 82.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Tank Vent", (577.5, 82.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill", (127.5, 295.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Fill Vent", (47.5, 277.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Main", (217.5, 477.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Main", (457.5, 477.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("LOX Purge", (227.5, 367.5), pnid_location))
    pnid_valve_tags.extend(make_pnid_valve_icons("IPA Purge", (447.5, 367.5), pnid_location))

    valve_locs = [
        "LOX Press",
        "IPA Press",
        "LOX Tank Vent",
        "IPA Tank Vent",
        "LOX Fill",
        "LOX Fill Vent",
        "LOX Main",
        "IPA Main",
        "LOX Purge",
        "IPA Purge",
        "Not Connected",
    ]
    sensor_locs = [location for location, _, _ in stacks] + ["Not Connected"]

    return pnid_data_tags, pnid_valve_tags, valve_locs, sensor_locs
