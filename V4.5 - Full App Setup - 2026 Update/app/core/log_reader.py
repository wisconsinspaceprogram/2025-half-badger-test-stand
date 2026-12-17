"""Reads the CSV logs for the Data tab.

A test day can be several GB, so whole files are never all held in memory. The first time a DAQ file is
needed it is read once and reduced to a small min/max summary, which is saved in CACHE_DIR. Long time
spans are drawn from the summaries. Once the span is short enough, the real samples are read instead.
"""

import bisect
import csv
import hashlib
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

CACHE_DIR = Path.home() / ".half_badger_viewer_cache"  # not in the logs folder, so git and OneDrive ignore it
SUMMARY_ROWS = 1000  # min/max groups per file
MAX_RAW_ROWS = 400_000  # per DAQ, spans with more samples than this use the summaries
MAX_FILES_IN_MEMORY = 12
CHUNK_BYTES = 1_000_000  # parsed in small pieces so the rest of the app keeps running
SUMMARY_VERSION = 2  # change this when the summaries are made differently
GAP_SECONDS = 2.0  # lines are broken where a DAQ had no data for longer than this

FILE_NAME = re.compile(
    r"(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_(DAQ_T7_Pro|DAQ_T7|DAQ_U6|ECU_RX|ECU_TX)(?:_SEQUENCE_([A-Za-z0-9-]+))?(?:_2)*\.csv$"
)
DAQ_NAMES = {"DAQ_T7": "T7", "DAQ_T7_Pro": "T7 Pro", "DAQ_U6": "U6"}
EVENTS_FILE = "*_SEQ_EVENTS.csv"  # written by sequence_executer

# Readings outside of these can only be an unplugged or broken sensor. They are left out of the plots,
# otherwise one loose wire squashes everything else. The log files still have them.
POSSIBLE = {"psi": (-100.0, np.inf), "C": (-270.0, 1400.0)}

# The viewer sets this to a function that returns True while a sequence runs, reading waits until it's done
is_busy = lambda: False


class Cancelled(Exception):
    pass


class LogFile:
    def __init__(self, path: Path, match):
        self.path = path
        self.kind = match[2]
        self.sequence = match[3] or ""
        self.name_time = datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S")
        stat = path.stat()
        self.key = (str(path), stat.st_size, stat.st_mtime_ns)
        self.columns = []  # [(location, unit)]
        self.valve_names = []
        self.data_start = 0  # byte where the rows begin
        self.unix_start = 0.0
        self.start = self.end = 0.0  # unix time of the first and last row
        self.row_bytes = 100
        self.size = stat.st_size
        self.ok = self._read_ends()

    @property
    def rows(self):
        return (self.size - self.data_start) / self.row_bytes

    def _read_ends(self):
        """Headers plus the first and last row, without reading the rest"""
        with open(self.path, "rb") as f:
            head = f.read(16384)
            f.seek(max(0, self.size - 8192))
            tail = f.read()

        if self.kind in DAQ_NAMES:
            mark = head.find(b"\nTime (s)")
            if mark < 0:
                return False
            row = head.find(b"\n", mark + 1)
            start = re.search(rb"Start Time: ([\d.]+)", head)
            if row < 0 or start is None:
                return False
            self.unix_start = float(start[1])
            for title in head[mark + 1 : row].decode("utf-8", "replace").strip().split(",")[1:]:
                found = re.match(r"(.*) \[(.*)\]$", title)
                name, unit = (found[1].strip(), found[2]) if found else (title, "")
                # Two sensors can have the same location and unit, like two thermocouples on the chamber
                taken = [c[0] for c in self.columns if c[1] == unit]
                number = 2
                while name in taken:
                    name = f"{name.removesuffix(f' #{number - 1}')} #{number}"
                    number += 1
                self.columns.append((name, unit))
            self.data_start = row + 1
        else:
            mark = head.find(b"#======#")
            if mark < 0:
                return False
            row = head.find(b"\n", mark)
            if row < 0:
                return False
            self.valve_names = [l.split(",", 1)[1].strip() for l in head[:mark].decode("utf-8", "replace").splitlines() if "," in l]
            self.data_start = row + 1

        first = head[self.data_start :].split(b"\n")[0]
        # The very last line may be cut off if the app was closed while writing
        last_lines = [l for l in tail[: tail.rfind(b"\n")].split(b"\n") if b"," in l]
        if b"," not in first or not last_lines or self.size <= self.data_start:
            return False
        try:
            self.start = self.row_time(first)
            self.end = max(self.start, self.row_time(last_lines[-1]))
        except (ValueError, IndexError):
            return False
        self.row_bytes = max(1, len(last_lines[-1]) + 1)
        return True

    def row_time(self, row: bytes):
        stamp = row.split(b",", 1)[0]
        if self.kind in DAQ_NAMES:
            return self.unix_start + float(stamp)
        return self.clock_time(stamp.decode())

    def clock_time(self, stamp: str):
        """ECU rows only have the time of day, the date comes from the file name"""
        h, m, s = stamp.split(":")
        day = self.name_time.replace(hour=0, minute=0, second=0)
        t = day + timedelta(hours=int(h), minutes=int(m), seconds=float(s))
        if t < self.name_time - timedelta(hours=12):
            t += timedelta(days=1)  # ran past midnight
        return t.timestamp()


# ---------------------------------------------------------------- finding files and runs
_known_files = {}  # key -> LogFile, so a refresh only reads new or changed files


def scan_folder(folder):
    """Every log file, also in subfolders. Ones without any rows have ok = False, and start and end = 0."""
    files = []
    for path in sorted(Path(folder).rglob("*.csv")):
        match = FILE_NAME.search(path.name)
        if not match:
            continue
        try:
            stat = path.stat()
            key = (str(path), stat.st_size, stat.st_mtime_ns)
            if key not in _known_files:
                _known_files[key] = LogFile(path, match)
            files.append(_known_files[key])
        except OSError as e:
            print(f"[DATA] skipped {path.name}: {e}")
    return files


def find_runs(files):
    """Groups the _SEQUENCE_ files into runs: [(name, start, end)], newest first"""
    runs = []
    by_name = {}
    for f in files:
        if f.sequence:
            by_name.setdefault(f.sequence, []).append(f)

    for name, group in by_name.items():
        # Each run starts exactly one ECU_TX file, so they separate repeated runs of the same sequence,
        # even when the file is empty because no commands were sent
        run_starts = sorted(f.name_time.timestamp() for f in group if f.kind == "ECU_TX")
        current = None
        for f in sorted((f for f in group if f.ok), key=lambda f: f.start):
            part = bisect.bisect_right(run_starts, f.name_time.timestamp() + 0.5)
            if current is None or part != current[3] or f.start - current[2] > 60:
                current = [name, f.start, f.end, part]
                runs.append(current)
            current[2] = max(current[2], f.end)
    return sorted(((r[0], r[1], r[2]) for r in runs), key=lambda r: r[1], reverse=True)


def find_pyro_fires(files):
    """Times of hotfires that weren't logged as a sequence. Pyros within a minute of each other count as one."""
    times = []
    for f in files:
        if f.ok and f.kind == "ECU_TX" and not f.sequence:
            times += [t for t, _, what in _read_ecu(f)[0] if what == "fire"]
    fires = []
    for t in sorted(times):
        if not fires or t - fires[-1] > 60:
            fires.append(t)
    return fires[::-1]


def find_days(files):
    days = set()
    for f in files:
        if f.ok:
            days.add(datetime.fromtimestamp(f.start).strftime("%Y-%m-%d"))
            days.add(datetime.fromtimestamp(f.end).strftime("%Y-%m-%d"))
    return sorted(days, reverse=True)


def read_sequence_events(folder, t0, t1):
    """[(time, sequence name, event, detail)] from the files sequence_executer writes"""
    events = []
    for path in sorted(Path(folder).rglob(EVENTS_FILE)):
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.reader(f):
                    try:
                        if len(row) >= 4 and t0 <= float(row[0]) <= t1:
                            events.append((float(row[0]), row[1], row[2], row[3]))
                    except ValueError:
                        pass  # header
        except OSError as e:
            print(f"[DATA] skipped {path.name}: {e}")
    return sorted(events)


# ---------------------------------------------------------------- DAQ files
_raw = OrderedDict()  # key -> (times, values), the most recently used files
_summaries = {}  # key -> (times, values)


def _parse_chunk(lines, width):
    try:
        return np.loadtxt(lines, delimiter=",", ndmin=2)
    except ValueError:
        good = []  # a damaged row, keep the others
        for line in lines:
            try:
                row = [float(v) for v in line.split(b",")]
                if len(row) == width:
                    good.append(row)
            except ValueError:
                pass
        return np.array(good, dtype=float).reshape(-1, width)


def read_raw(f: LogFile, cancelled=lambda: False):
    if f.key in _raw:
        _raw.move_to_end(f.key)
        return _raw[f.key]

    width = len(f.columns) + 1
    parts = []
    with open(f.path, "rb") as file:
        file.seek(f.data_start)
        rest = b""
        while True:
            while is_busy():
                if cancelled():
                    raise Cancelled
                time.sleep(0.1)
            if cancelled():
                raise Cancelled
            data = file.read(CHUNK_BYTES)
            if not data:
                break
            data = rest + data
            end = data.rfind(b"\n") + 1
            rest = data[end:]
            lines = [l for l in data[:end].split(b"\n") if l.strip()]
            if lines:
                part = _parse_chunk(lines, width)
                if part.shape[1] == width:
                    parts.append(part)
            time.sleep(0.001)  # let the other threads run

    table = np.concatenate(parts) if parts else np.zeros((0, width))
    for i, (_, unit) in enumerate(f.columns):
        if unit in POSSIBLE:
            low, high = POSSIBLE[unit]
            column = table[:, i + 1]
            column[(column < low) | (column > high)] = np.nan
    result = (table[:, 0] + f.unix_start, table[:, 1:])
    _raw[f.key] = result
    while len(_raw) > MAX_FILES_IN_MEMORY:
        _raw.popitem(last=False)
    return result


def read_summary(f: LogFile, cancelled=lambda: False):
    """Same shape as read_raw, but only the min and max of each group of rows"""
    if f.key in _summaries:
        return _summaries[f.key]

    cache = CACHE_DIR / (hashlib.sha1(repr((f.key, SUMMARY_VERSION)).encode()).hexdigest() + ".npz")
    try:
        with np.load(cache) as saved:
            result = (saved["t"], saved["v"])
    except Exception:
        t, v = read_raw(f, cancelled)
        first = np.arange(0, len(t), max(1, int(np.ceil(len(t) / SUMMARY_ROWS))))
        result = _min_max(t, v, first) if len(t) else (t, v)
        try:
            CACHE_DIR.mkdir(exist_ok=True)
            np.savez(cache, t=result[0], v=result[1])
        except OSError as e:
            print(f"[DATA] couldn't save a summary: {e}")
    _summaries[f.key] = result
    return result


def _min_max(t, v, first):
    """Two rows per group: every channel's min and max, in the order that follows the trend"""
    last = np.append(first[1:], len(t)) - 1
    low, high = np.fmin.reduceat(v, first), np.fmax.reduceat(v, first)
    rising = v[first] <= v[last]
    out = np.empty((2 * len(first), v.shape[1]))
    out[0::2] = np.where(rising, low, high)
    out[1::2] = np.where(rising, high, low)
    return np.column_stack([t[first], t[last]]).ravel(), out


def thin(t, v, t0, t1, points):
    """Down to about `points` rows between t0 and t1, keeping the min and max so spikes still show"""
    if len(t) <= points or t1 <= t0:
        return t, v
    slot = np.floor((t - t0) / (2 * (t1 - t0) / points))
    return _min_max(t, v, np.flatnonzero(np.diff(slot, prepend=slot[0] - 1)))


def _find_gaps(t, in_pairs=False):
    """Times where the data stops for longer than GAP_SECONDS. Summary rows come in pairs (start and end of
    a group), so there only the step from one pair to the next counts."""
    after = np.flatnonzero(np.diff(t) > GAP_SECONDS) + 1
    if in_pairs:
        after = after[after % 2 == 0]
    return t[after - 1]


def _break_at(t, y, gaps):
    """A nan makes the plot leave a gap instead of drawing a line across missing data"""
    at = np.unique(np.searchsorted(t, gaps, side="right"))
    at = at[(at > 0) & (at < len(t))]
    if len(at) == 0:
        return t, y
    return np.insert(t, at, t[at - 1] + 1e-6), np.insert(y, at, np.nan)


def load_channels(files, t0, t1, points=3000, cancelled=lambda: False, progress=lambda done, total: None):
    """{(daq, location, unit): (times, values)} for t0 to t1, and True if these are the real samples.

    Everything that needs DAQ data should come through here, including values computed from several
    channels later on: channels of one DAQ share the same times when points is None (no thinning)."""
    daq_files = [f for f in files if f.kind in DAQ_NAMES and f.end >= t0 and f.start <= t1]
    rows = {}
    for f in daq_files:
        part = (min(t1, f.end) - max(t0, f.start)) / max(f.end - f.start, 1e-9)
        rows[f.kind] = rows.get(f.kind, 0) + f.rows * min(1.0, max(0.0, part))

    pieces = {}
    gaps, ends = {}, {}  # per DAQ
    all_raw = True
    for done, f in enumerate(daq_files):
        progress(done, len(daq_files))
        raw = points is None or rows[f.kind] <= MAX_RAW_ROWS
        all_raw = all_raw and raw
        t, v = read_raw(f, cancelled) if raw else read_summary(f, cancelled)
        # One extra row on each side so the line reaches the edge of the plot
        a = max(0, np.searchsorted(t, t0) - 1)
        b = np.searchsorted(t, t1, side="right") + 1
        if not raw:
            a, b = a - a % 2, b + b % 2  # keep the pairs whole
        t, v = t[a:b], v[a:b]
        if len(t) == 0:
            continue
        gaps.setdefault(f.kind, []).extend(_find_gaps(t, in_pairs=not raw))
        if f.kind in ends and t[0] - ends[f.kind] > GAP_SECONDS:
            gaps[f.kind].append(ends[f.kind])
        ends[f.kind] = t[-1]
        for i, (location, unit) in enumerate(f.columns):
            pieces.setdefault((DAQ_NAMES[f.kind], location, unit), []).append((t, v[:, i : i + 1]))

    out = {}
    for key, parts in pieces.items():
        t = np.concatenate([p[0] for p in parts])
        v = np.concatenate([p[1] for p in parts])
        if points is not None:
            if np.any(np.diff(t) < 0):  # files that overlap
                order = np.argsort(t, kind="stable")
                t, v = t[order], v[order]
            t, v = thin(t, v, t0, t1, points)
            kind = next(k for k, name in DAQ_NAMES.items() if name == key[0])
            out[key] = _break_at(t, v[:, 0], gaps[kind])
        else:
            out[key] = (t, v[:, 0])
    return out, all_raw


# ---------------------------------------------------------------- ECU files
_ecu = {}  # key -> parsed file

COMMAND = re.compile(r"\{(\d+),([123])\}$")
COMMAND_NAMES = {"1": "open", "2": "close", "3": "fire"}


def _read_ecu(f: LogFile):
    if f.key in _ecu:
        return _ecu[f.key]

    commands = []  # (time, index, "open" / "close" / "fire")
    battery = []  # (time, volts)
    commanded = [[] for _ in range(24)]  # per valve: (time, 0 or 1), only where it changes
    position = [[] for _ in range(24)]  # per valve: (time, percent open), only where it changes
    reported = [[] for _ in range(24)]  # per valve: (time, 0 or 1)
    last = {}

    with open(f.path, "r", encoding="utf-8", errors="replace") as file:
        file.seek(f.data_start)
        for n, line in enumerate(file):
            if n % 2000 == 0:
                while is_busy():
                    time.sleep(0.1)
            stamp, _, message = line.strip().partition(",")
            if f.kind == "ECU_TX":
                match = COMMAND.match(message)
                if match:
                    try:
                        commands.append((f.clock_time(stamp), int(match[1]), COMMAND_NAMES[match[2]]))
                    except ValueError:
                        pass
                continue

            kind = message[:3]
            if kind not in ("{1,", "{2,", "{3,", "{4,") or not message.endswith("}"):
                continue
            if last.get(kind) == message and kind != "{3,":
                continue  # nothing changed, which is nearly every line
            last[kind] = message
            try:
                t = f.clock_time(stamp)
                if kind == "{3,":
                    battery.append((t, float(message[3:-1])))
                    continue
                values = [int(v) for v in message[3:-1].split(",")]
                if len(values) != 24:
                    continue
                tracks = {"{1,": commanded, "{2,": reported, "{4,": position}[kind]
                for i, value in enumerate(values):
                    if not tracks[i] or tracks[i][-1][1] != value:
                        tracks[i].append((t, value))
            except ValueError:
                pass  # garbled line

    if not any(position):  # older ECU code has no position for every valve, only open or closed
        position = [[(t, 100 * value) for t, value in track] for track in reported]
    _ecu[f.key] = (commands, battery, commanded, position)
    return _ecu[f.key]


def _hold(track, t0, t1):
    """Turns [(time, value)] of changes into step line points from t0 to t1"""
    x, y = [], []
    for t, value in track:
        if t > t1:
            break
        if t <= t0:
            x, y = [t0], [value]
            continue
        if y:
            x.append(t)
            y.append(y[-1])
        x.append(t)
        y.append(value)
    if y:
        x.append(t1)
        y.append(y[-1])
    return np.array(x, dtype=float), np.array(y, dtype=float)


def load_ecu(files, t0, t1):
    """Valve commands, valve states and the ECU battery between t0 and t1"""
    events = []  # (time, valve name, "open" / "close" / "fire")
    battery = []
    commanded, position = {}, {}  # valve index -> [(time, value)]
    names = {}
    span = [f for f in files if f.kind in ("ECU_RX", "ECU_TX") and f.end >= t0 and f.start <= t1]
    for f in sorted(span, key=lambda f: f.start):
        commands, volts, com, pos = _read_ecu(f)
        for i, name in enumerate(f.valve_names):
            names[i] = name
        battery += volts
        for t, index, what in commands:
            if what == "fire":
                events.append((t, f"Pyro {index}", what))
            else:
                name = f.valve_names[index] if index < len(f.valve_names) else f"Valve {index}"
                events.append((t, name, what))
                # The time it was sent, which is more exact than the ECU's next status message
                commanded.setdefault(index, []).append((t, 1 if what == "open" else 0))
        for i in range(24):
            commanded.setdefault(i, []).extend(com[i])
            position.setdefault(i, []).extend(pos[i])

    valves = []
    for i in range(24):
        com = sorted(commanded.get(i, []))
        pos = [(t, p if p > -50 else np.nan) for t, p in sorted(position.get(i, []), key=lambda p: p[0])]  # -50 is no reply
        named = not re.match(r"(Valve_\d+|Not Connected|)$", names.get(i, ""))
        used = (named and any(np.isfinite(p) for _, p in pos)) or any(e[1] == names.get(i) for e in events)
        if used:
            valves.append({"index": i, "name": names.get(i, f"Valve {i}"), "commanded": _hold(com, t0, t1), "position": _hold(pos, t0, t1)})

    events = sorted(e for e in events if t0 <= e[0] <= t1)
    battery = sorted(b for b in battery if t0 <= b[0] <= t1)
    volts = None
    if battery:
        b = np.array(battery)
        t, v = thin(b[:, 0], b[:, 1:], t0, t1, 3000)
        volts = _break_at(t, v[:, 0], _find_gaps(b[:, 0]))
    return events, valves, volts
