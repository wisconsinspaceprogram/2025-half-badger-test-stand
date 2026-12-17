"""Runs sequences from the PC, one step at a time.

The V4.5 ECU firmware only understands single commands (open / close / fire / poll), so the
sequence is stepped through here and each step is sent as a normal command, exactly like the
manual buttons on the main tab. Wait steps are timed against the sequence start time, so small
delays from sending commands don't add up over a long sequence.
"""
import threading
import time

from core import ECU_Poller, T7_poller, T7_Pro_poller, U6_Pro_poller

sequence_names = []
sequences = []

HARDCODED_SEQUENCE_SENTINEL = -2

_lock = threading.Lock()
_pending = None            # (index, resolved steps) waiting for the runner thread
_cancel = threading.Event()

active_sequence_index = -1
active_sequence_step = -1
active_sequence_length = 0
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
# A T7 only counts as connected once its stream is running at the latest requested rate
def _T7_ready(poller):
    return poller.T7_connected and poller.cur_stream_scan_rate == poller.scan_rate


# Step name in the dropdown -> (poller, function that returns True when it's connected)
DAQ_CHECK_ACTIONS = {
    "Check T7": (T7_poller, lambda: _T7_ready(T7_poller)),
    "Check T7 Pro": (T7_Pro_poller, lambda: _T7_ready(T7_Pro_poller)),
    "Check U6 Pro": (U6_Pro_poller, lambda: U6_Pro_poller.U6_connected),
}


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

        elif action in DAQ_RATE_ACTIONS:
            rate_hz = float(delay_seconds or 0)
            if rate_hz <= 0:
                raise ValueError(f"step {i + 1}: '{action}' needs a rate above 0 Hz")
            out.append((action, rate_hz, f"{rate_hz:g} Hz"))

        elif action in DAQ_CHECK_ACTIONS:
            timeout = float(delay_seconds or 0)
            if timeout < 1:
                raise ValueError(f"step {i + 1}: '{action}' needs at least 1 second to check for new data")
            out.append((action, timeout, "passed"))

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


def start_hardcoded_launch_sequence():
    # The V4 ECU had a launch sequence built into its firmware (command 33). The V4.5 ECU
    # firmware doesn't, so there is nothing to start.
    print("[SEQUENCE] The V4.5 ECU firmware has no built-in launch sequence. "
          "Make it a sequence on the Sequences tab and run it with Start instead.")
    return False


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


def _wait_for_daq(action, deadline):
    """Wait until the DAQ is connected AND new data has come in since. Returns False on timeout or cancel."""
    poller, is_connected = DAQ_CHECK_ACTIONS[action]
    connected_since = None
    while time.time() < deadline and not _cancel.is_set():
        if not is_connected():
            connected_since = None
        elif connected_since is None:
            connected_since = time.time()
        elif poller.lastDataTime > connected_since:
            return True
        time.sleep(0.01)
    return False


def _run(index, steps):
    global active_sequence_index, active_sequence_step, active_sequence_length, next_step_time, abort_message

    name = sequence_names[index] if index < len(sequence_names) else str(index)
    active_sequence_index = index
    active_sequence_length = len(steps)
    ECU_Poller.set_poll_rs485(False)      # the sequence's own Poll steps decide when to poll
    print(f"[SEQUENCE] Started '{name}' ({len(steps)} steps)")

    t_step = time.time()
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
            elif action in DAQ_RATE_ACTIONS:
                DAQ_RATE_ACTIONS[action](target)
            elif action in DAQ_CHECK_ACTIONS:
                check_start = time.time()
                next_step_time = check_start + target
                if not _wait_for_daq(action, next_step_time):
                    if _cancel.is_set():
                        print(f"[SEQUENCE] '{name}' cancelled during step {i + 1}")
                    else:
                        abort_message = f"ABORTED at step {i + 1}/{len(steps)}: {action}\nNo data within {target:g} s"
                        print(f"[SEQUENCE] '{name}' {abort_message}")
                    return
                t_step += time.time() - check_start  # so a Wait after this still lasts its full time
            print(f"[SEQUENCE] step {i + 1}/{len(steps)}: {action} {label or target}")

        print(f"[SEQUENCE] '{name}' finished")
    except Exception as e:
        abort_message = f"ABORTED at step {active_sequence_step}/{len(steps)}\nError, see console"
        print(f"[SEQUENCE] '{name}' stopped by an error: {e}")
    finally:
        active_sequence_index = -1
        active_sequence_step = -1
        active_sequence_length = 0
        ECU_Poller.set_poll_rs485(True)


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