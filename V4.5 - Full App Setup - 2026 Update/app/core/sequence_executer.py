"""Runs sequences from the PC, one step at a time.

The V4.5 ECU firmware only understands single commands (open / close / fire / poll), so the
sequence is stepped through here and each step is sent as a normal command, exactly like the
manual buttons on the main tab. Wait steps are timed against the sequence start time, so small
delays from sending commands don't add up over a long sequence.
"""
import csv
import re
import threading
import time
from pathlib import Path

from core import ECU_Poller, T7_poller, T7_Pro_poller, U6_Pro_poller

sequence_names = []
sequences = []

_lock = threading.Lock()
_pending = None            # (index, resolved steps) waiting for the runner thread
_cancel = threading.Event()

active_sequence_index = -1
active_sequence_step = -1
active_sequence_length = 0
active_steps = []          # resolved steps of the running sequence
next_step_time = 0.0
abort_message = ""         # shown in red on the Home tab until the next start or a click


def update_sequence_steps(new_sequnces):
    global sequences
    sequences = new_sequnces


def update_sequence_names(new_names):
    global sequence_names
    sequence_names = new_names


def get_sequences():
    return sequences


def get_names():
    return sequence_names


def is_running():
    return active_sequence_index != -1 or _pending is not None


# ---------------------------------------------------------------- DAQ poll rate steps
# The T7 pollers see scan_rate change and restart their stream in their own thread, so these
# return right away. They need whole numbers, and below 2 Hz the stream can't start.
def set_T7_rate(rate_hz: float):
    T7_poller.scan_rate = max(2, int(rate_hz))


def set_T7_Pro_rate(rate_hz: float):
    T7_Pro_poller.scan_rate = max(2, int(rate_hz))


def set_U6_Pro_rate(rate_hz: float):
    U6_Pro_poller.scan_rate = rate_hz  # used from the next poll on, no restart


# Step name in the dropdown -> function called with the rate in Hz
DAQ_RATE_ACTIONS = {
    "T7 Rate": set_T7_rate,
    "T7 Pro Rate": set_T7_Pro_rate,
    "U6 Pro Rate": set_U6_Pro_rate,
}


# ---------------------------------------------------------------- DAQ connection check steps
# Instant check: returns what's wrong with the DAQ right now, or "" if it's fine. After a rate
# step, put a Wait before the check that is long enough for the T7 to restart.
def _daq_problem(poller, connected):
    if not connected:
        return "Not connected"
    if poller is not U6_Pro_poller and poller.cur_stream_scan_rate != poller.scan_rate:
        return "Not at the new rate yet"
    if time.time() - poller.lastDataTime > 2:
        return "Connected, but no data"
    return ""


# Step name in the dropdown -> function that does the check
DAQ_CHECK_ACTIONS = {
    "Check T7": lambda: _daq_problem(T7_poller, T7_poller.T7_connected),
    "Check T7 Pro": lambda: _daq_problem(T7_Pro_poller, T7_Pro_poller.T7_connected),
    "Check U6 Pro": lambda: _daq_problem(U6_Pro_poller, U6_Pro_poller.U6_connected),
}


# ---------------------------------------------------------------- new log files step
# The first New Logs step in a sequence starts files named ..._SEQUENCE_<sequence name>.csv and the
# next one goes back to normal names. If there is no second one, that happens when the sequence ends.
def start_new_logs(sequence_name: str = ""):
    suffix = ""
    if sequence_name:
        suffix = "_SEQUENCE_" + re.sub(r"[^A-Za-z0-9]+", "-", sequence_name).strip("-")[:40]
    for poller in (T7_poller, T7_Pro_poller, U6_Pro_poller, ECU_Poller):
        poller.start_new_log(suffix)


# ---------------------------------------------------------------- event log for the Data tab
# One file per day: unix time, sequence name, event, detail. Written after the sequence is over so
# that the disk can't slow down a step.
def _save_events(name, events):
    try:
        day = time.strftime("%Y-%m-%d", time.localtime(events[0][0]))
        path = Path(__file__).parent.parent / "logs" / f"{day}_SEQ_EVENTS.csv"
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([t, name, event, detail] for t, event, detail in events)
    except Exception as e:
        print(f"[SEQUENCE] couldn't save the event log: {e}")


# ---------------------------------------------------------------- building the step list
def _resolve_steps(sequence_steps):
    """Turn the saved steps into (action, target, seconds) tuples, checking every valve
    name against the current valve map BEFORE anything is sent."""
    out = []
    for i, step in enumerate(sequence_steps):
        action, valve_location, custom_location, pyro_channel, delay_seconds = step[:5]

        if action in ("Open", "Close"):
            location = custom_location if valve_location == "Custom" and custom_location else valve_location
            index = ECU_Poller.get_valve_index(location)
            if index < 0 or location in ("", "Not Connected"):
                raise ValueError(f"step {i + 1}: '{location}' is not in the valve map "
                                 f"(Valve Config tab). Fix the sequence or the valve map.")
            out.append((action, index, location))

        elif action == "Wait":
            seconds = max(0.0, float(delay_seconds or 0))
            out.append(("Wait", seconds, ""))

        elif action == "Fire":
            pyro_index = 0
            if isinstance(pyro_channel, str) and pyro_channel.startswith("Pyro "):
                pyro_index = int(pyro_channel.split(" ")[1])
            out.append(("Fire", pyro_index, ""))

        elif action == "Poll":
            out.append(("Poll", 0, ""))

        elif action == "New Logs":
            out.append(("New Logs", "all DAQs + ECU", ""))

        elif action in DAQ_RATE_ACTIONS:
            rate_hz = float(delay_seconds or 0)
            if rate_hz <= 0:
                raise ValueError(f"step {i + 1}: '{action}' needs a rate above 0 Hz")
            out.append((action, rate_hz, f"{rate_hz:g} Hz"))

        elif action in DAQ_CHECK_ACTIONS:
            out.append((action, "passed", ""))  # "passed" is only for the console line

        else:
            raise ValueError(f"step {i + 1}: unsupported action '{action}'")
    return out


# ---------------------------------------------------------------- called from the GUI
def run_sequence(sequence_index: int):
    """Start the sequence now. Returns False (and prints why) if it can't start."""
    global _pending, abort_message
    if is_running():
        print("[SEQUENCE] A sequence is already running. Cancel it first.")
        return False
    if not (0 <= sequence_index < len(sequences)):
        print(f"[SEQUENCE] Invalid sequence index: {sequence_index}")
        return False
    if not ECU_Poller.ecu_connected:
        print("[SEQUENCE] ECU is not connected - sequence not started.")
        return False
    try:
        steps = _resolve_steps(sequences[sequence_index])
    except ValueError as e:
        print(f"[SEQUENCE] '{sequence_names[sequence_index]}' not started: {e}")
        return False
    if not steps:
        print("[SEQUENCE] Sequence is empty.")
        return False

    abort_message = ""
    _cancel.clear()
    with _lock:
        _pending = (sequence_index, steps)
    return True


def cancel_sequence(*_):
    if is_running():
        print("[SEQUENCE] Cancel requested.")
    _cancel.set()


def clear_abort_message(*_):
    global abort_message
    abort_message = ""


def get_sequence_step():
    return max(active_sequence_step, 0)


def get_sequence_length():
    return active_sequence_length


def get_time_till_next_step():
    if active_sequence_index != -1:
        return max(0.0, next_step_time - time.time())
    return 0


def get_upcoming_steps(selected_index):
    """Text for the Home tab: the current step and all the ones after it, with the time until each starts.
    When nothing is running, previews the selected sequence from its first step."""
    steps = active_steps
    running = len(steps) > 0
    first = max(active_sequence_step - 1, 0) if running else 0
    if not running:
        if not (0 <= selected_index < len(sequences)):
            return ""
        try:
            steps = _resolve_steps(sequences[selected_index])
        except ValueError as e:
            return f"Won't start: {e}"

    lines = []
    seconds = 0.0
    for i, (action, target, label) in enumerate(steps[first:]):
        if action == "Wait":
            text = f"Wait {target:g} s"
        elif action == "Fire":
            text = f"Fire Pyro {target}"
        else:
            text = f"{action} {label}"

        when = "now" if running and i == 0 else f"{seconds:.1f}s"
        lines.append(f"{when:>7}  {first + i + 1}. {text}")

        if action == "Wait":
            seconds += get_time_till_next_step() if running and i == 0 else target
    return "\n".join(lines)


# ---------------------------------------------------------------- runner thread
def _wait_until(deadline):
    """Sleep until `deadline` (time.time()), waking early on cancel. Returns False if cancelled."""
    while True:
        if _cancel.is_set():
            return False
        left = deadline - time.time()
        if left <= 0:
            return True
        time.sleep(min(0.01, left))


def _run(index, steps):
    global active_sequence_index, active_sequence_step, active_sequence_length, active_steps, next_step_time, abort_message

    name = sequence_names[index] if index < len(sequence_names) else str(index)
    active_sequence_index = index
    active_sequence_length = len(steps)
    active_steps = steps
    ECU_Poller.set_poll_rs485(False)      # the sequence's own Poll steps decide when to poll
    print(f"[SEQUENCE] Started '{name}' ({len(steps)} steps)")

    t_step = time.time()
    sequence_logs = False  # True while the log files are named after this sequence
    events = [(t_step, "START", "")]
    result = ("CANCELLED", "")
    try:
        for i, (action, target, label) in enumerate(steps):
            if _cancel.is_set():
                print(f"[SEQUENCE] '{name}' cancelled before step {i + 1}")
                return
            active_sequence_step = i + 1

            if action == "Wait":
                t_step += target
                next_step_time = t_step
                if not _wait_until(t_step):
                    print(f"[SEQUENCE] '{name}' cancelled during step {i + 1}")
                    return
                continue

            next_step_time = time.time()
            if action == "Open":
                ECU_Poller.open_valve(target)
            elif action == "Close":
                ECU_Poller.close_valve(target)
            elif action == "Fire":
                ECU_Poller.fire_pyro(target)
            elif action == "Poll":
                ECU_Poller.poll_rs485()
            elif action == "New Logs":
                sequence_logs = not sequence_logs
                start_new_logs(name if sequence_logs else "")
            elif action in DAQ_RATE_ACTIONS:
                DAQ_RATE_ACTIONS[action](target)
            elif action in DAQ_CHECK_ACTIONS:
                problem = DAQ_CHECK_ACTIONS[action]()
                if problem:
                    abort_message = f"ABORTED at step {i + 1}/{len(steps)}: {action}\n{problem}"
                    print(f"[SEQUENCE] '{name}' {abort_message}")
                    result = ("ABORTED", abort_message.replace("\n", ", "))
                    return
            events.append((time.time(), "STEP", f"{i + 1}. {action} {label or target}"))
            print(f"[SEQUENCE] step {i + 1}/{len(steps)}: {action} {label or target}")

        result = ("FINISHED", "")
        print(f"[SEQUENCE] '{name}' finished")
    except Exception as e:
        abort_message = f"ABORTED at step {active_sequence_step}/{len(steps)}\nError, see console"
        print(f"[SEQUENCE] '{name}' stopped by an error: {e}")
        result = ("ABORTED", f"step {active_sequence_step}, error: {e}")
    finally:
        events.append((time.time(), *result))
        active_steps = []
        active_sequence_index = -1
        active_sequence_step = -1
        active_sequence_length = 0
        ECU_Poller.set_poll_rs485(True)
        if sequence_logs:
            try:
                start_new_logs()
            except Exception as e:
                print(f"[SEQUENCE] couldn't start new log files: {e}")
        _save_events(name, events)


def start_sequence_runner():
    global _pending
    main_thread = threading.main_thread()

    while main_thread.is_alive():
        with _lock:
            job, _pending = _pending, None
            if job is not None:
                globals()["active_sequence_index"] = job[0]   # no gap where is_running() is False
        if job is None:
            time.sleep(0.01)
            continue
        _run(*job)