from datetime import datetime
import math
import os
from pathlib import Path
import random
from labjack import ljm
from labjack.ljm import ljm as _ljm_internal
import ctypes
import time
import numpy as np
from statistics import mean
import threading
from thermocouples_reference import thermocouples
import traceback
from core import utils

tc_T = thermocouples["T"]
tc_K = thermocouples["K"]

SERIAL_NUMBER = 470022092

MAX_FILE_SIZE = 20_000_000  # Max size of log file in bytes

# Variables for the T7
daq_channel_numbers = [1, 2]
daq_sensor_types = ["Pressure Transducer", "Thermocouple Type K"]
daq_sensor_locations = ["Combustion Chamber", "IPA Tank Top"]
daq_mappings = [((0, 10), (0, 100)), ((0, 10), (0, 1000))]
scan_rate = 20

cur_stream_daq_sensor_types = daq_sensor_types
cur_stream_daq_sensor_numbers = daq_channel_numbers
cur_stream_daq_sensor_locations = daq_sensor_locations
cur_stream_daq_mappings = daq_mappings
cur_stream_scan_rate = scan_rate

T7_connected = False
T7 = None
unixStartTime = time.time()

processed_buffer = []

file_lock = threading.Lock()
save_file_name = ""
new_log_requested = False
log_suffix = ""  # added to the log file names, set while a sequence is logging

lastDataTime = time.time()


# Function to get the desired unit for the sensor type
def get_unit_from_type(type: str):
    unit = ""
    match type:
        case "Pressure Transducer":
            unit = "psi"
        case "Thermocouple Type T":
            unit = "C"
        case "Thermocouple Type K":
            unit = "C"
        case "Load Cell":
            unit = "lbs"
        case "Voltage" | _:
            unit = "V"
    return unit


def get_unit(channel: int):
    try:
        return get_unit_from_type(daq_sensor_types[daq_channel_numbers.index(channel)])
    except Exception as e:
        print("T7Poller, Get Unit   ", channel, daq_channel_numbers)
        return ""


def get_type(channel: int):
    return daq_sensor_types[daq_channel_numbers.index(channel)]


def get_active_channels():
    return daq_channel_numbers


def update_log_name():
    global save_file_name

    this_file_dir = Path(__file__).parent

    t = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    save_file_name = this_file_dir.parent / "logs" / f"{t}_DAQ_T7{log_suffix}.csv"
    while save_file_name.exists():  # already used this second
        save_file_name = save_file_name.with_stem(save_file_name.stem + "_2")


def start_new_log(suffix: str = ""):
    """Start a new log file after the batch being read now. Done by the polling thread so no data is cut off.
    The suffix stays on every file after that too, until the next call."""
    global new_log_requested, log_suffix
    log_suffix = suffix
    new_log_requested = True


def write_headers():
    with file_lock:
        with open(save_file_name, "a") as f:
            f.write("i,Channel #, Sensor Type, Sensor Location\n")
            for i in range(len(daq_channel_numbers)):
                f.write(f"{i},{daq_channel_numbers[i]},{daq_sensor_types[i]},{daq_sensor_locations[i]}\n")
            f.write("#======#\n")
            f.write(f"Start Time: {unixStartTime}\n")
            f.write("#======#\n")
            f.write("Time (s),")
            for i in range(len(daq_channel_numbers)):
                f.write(f"{daq_sensor_locations[i]} [{get_unit_from_type(daq_sensor_types[i])}]")
                if i != len(daq_channel_numbers) - 1:
                    f.write(",")
                else:
                    f.write("\n")


# Function to update the sensor types
def update_config(
    active_channel_numbers,
    active_sensor_types,
    mapping_data,
    active_sensor_locations,
    newScanRate,
):
    global daq_channel_numbers
    global daq_sensor_types
    global daq_sensor_locations
    global daq_mappings
    global processed_buffer
    global scan_rate

    # A scan rate change on its own keeps the plotted data
    if (daq_channel_numbers, daq_sensor_types, daq_sensor_locations, daq_mappings) != (
        active_channel_numbers,
        active_sensor_types,
        active_sensor_locations,
        mapping_data,
    ):
        processed_buffer = []

    daq_channel_numbers = active_channel_numbers
    daq_sensor_types = active_sensor_types
    daq_sensor_locations = active_sensor_locations
    daq_mappings = mapping_data
    scan_rate = newScanRate

    update_log_name()
    write_headers()


# --- Wiped-calibration workaround --------------------------------------------
# This T7's stored calibration constants were wiped (all zero), so LJM returns warning
# 203 LJME_USING_DEFAULT_CALIBRATION on eStreamStart/eStreamRead. The calls still work:
# in stream mode LJM converts the raw readings on the PC using LabJack's nominal T7
# calibration (verified: AIN0->VS read 5.02 V, AIN15 -2.6 mV). The Python library
# raises every warning as an error, so these wrappers accept that one warning only.
# Readings use nominal calibration (close, but not factory-accurate).
CAL_WARNING = ljm.errorcodes.USING_DEFAULT_CALIBRATION
_cal_warning_reported = False


def _report_cal_warning():
    global _cal_warning_reported
    if not _cal_warning_reported:
        print("[T7] WARNING: stored calibration invalid, using LabJack nominal calibration")
        _cal_warning_reported = True


def stream_start(handle, scans_per_read, num_addresses, scan_list, scan_rate):
    try:
        return ljm.eStreamStart(handle, scans_per_read, num_addresses, scan_list, scan_rate)
    except ljm.LJMError as e:
        if e.errorCode != CAL_WARNING:
            raise
        _report_cal_warning()
        return scan_rate  # stream is running; LJM just didn't hand back the actual rate


def stream_read(handle):
    """Same return value as ljm.eStreamRead, but accepts the default-calibration warning."""
    size = _ljm_internal._g_eStreamDataSize[handle]
    data = (ctypes.c_double * size)()
    dev_backlog = ctypes.c_int32(0)
    ljm_backlog = ctypes.c_int32(0)
    err = _ljm_internal._staticLib.LJM_eStreamRead(handle, ctypes.byref(data), ctypes.byref(dev_backlog), ctypes.byref(ljm_backlog))
    if err == CAL_WARNING:
        _report_cal_warning()
    elif err != 0:
        raise ljm.LJMError(err)
    return list(data), dev_backlog.value, ljm_backlog.value
# -----------------------------------------------------------------------------


# Function to try to make a connection to the T7 over USB, 100ms delay after
def connect_T7():
    global T7_connected
    global T7

    try:
        # Stopping the current stream if we are already connected
        if T7 is not None:
            ljm.eStreamStop(T7)
            ljm.close(T7)
    except:
        pass

    T7 = ljm.openS("T7", "USB", str(SERIAL_NUMBER))  # Any device, Any connection, Any identifier
    time.sleep(0.1)


def configure_T7():
    global cur_stream_daq_sensor_types
    global cur_stream_daq_sensor_numbers
    global cur_stream_daq_sensor_locations
    global cur_stream_daq_mappings
    global cur_stream_scan_rate

    info = ljm.getHandleInfo(T7)
    numAddresses = len(daq_channel_numbers) + 1

    ain_list = []
    for number in daq_channel_numbers:
        ain_list.append(f"AIN{number-1}")
    ain_list.append("AIN14")
    aScanList = ljm.namesToAddresses(numAddresses, ain_list)[0]
    scansPerRead = scan_rate / 2
    # Ensure triggered stream is disabled.
    ljm.eWriteName(T7, "STREAM_TRIGGER_INDEX", 0)
    # Enabling internally-clocked stream.
    ljm.eWriteName(T7, "STREAM_CLOCK_SOURCE", 0)

    aRangeNames = []
    for ain in ain_list:
        aRangeNames.append(f"{ain}_RANGE")
    aRangeNames.append("STREAM_RESOLUTION_INDEX")

    aRangeValues = []
    for sensor in daq_sensor_types:
        aRangeValues.append(0.1 if (sensor == "Thermocouple Type T" or sensor == "Thermocouple Type K") else 10.0)
    aRangeValues.append(10)  # CJC Ain14 range
    aRangeValues.append(4)  # Stream resolution index

    # aRangeValues = [1.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 1, 1, 10, 0]

    # Negative channel and settling configurations do not apply to the T8
    if info[0] == ljm.constants.dtT7:
        #     Negative Channel = 199 (Single-ended)
        #     Settling = 0 (auto)

        for ain in ain_list:
            aRangeNames.append(f"{ain}_NEGATIVE_CH")
            aRangeValues.append(199)
        aRangeNames.append("STREAM_SETTLING_US")
        aRangeValues.append(200)

    numFrames = len(aRangeNames)
    ljm.eWriteNames(T7, numFrames, aRangeNames, aRangeValues)
    actualScanRate = stream_start(T7, int(scansPerRead), int(numAddresses), aScanList, int(scan_rate))

    cur_stream_daq_sensor_types = daq_sensor_types
    cur_stream_daq_sensor_numbers = daq_channel_numbers
    cur_stream_daq_sensor_locations = daq_sensor_locations
    cur_stream_daq_mappings = daq_mappings
    cur_stream_scan_rate = scan_rate


# Retrive the locations of all the sensors
def get_sensor_locations():
    return daq_sensor_locations


# Start the repeated loop of watching for connection to the T7
def start_polling():
    global T7_connected
    global processed_buffer

    global cur_stream_daq_sensor_types
    global cur_stream_daq_sensor_numbers
    global cur_stream_daq_sensor_locations
    global cur_stream_daq_mappings
    global cur_stream_scan_rate

    main_thread = threading.main_thread()

    try:
        while main_thread.is_alive():
            print(T7_connected, "T7")
            if not T7_connected:
                try:
                    # Remove with real data
                    # cur_stream_daq_sensor_types = daq_sensor_types
                    # cur_stream_daq_sensor_numbers = daq_channel_numbers
                    # cur_stream_daq_sensor_locations = daq_sensor_locations
                    # cur_stream_daq_mappings = daq_mappings
                    # cur_stream_scan_rate = scan_rate

                    connect_T7()
                    configure_T7()
                    T7_connected = True

                except Exception as e:
                    print("T7 Poller, connection issue", e)
                    time.sleep(0.5)

            else:
                try:
                    if (
                        (cur_stream_daq_sensor_types != daq_sensor_types)
                        or (cur_stream_daq_sensor_numbers != daq_channel_numbers)
                        or (cur_stream_daq_sensor_locations != daq_sensor_locations)
                        or (cur_stream_daq_mappings != daq_mappings)
                        or (cur_stream_scan_rate != scan_rate)
                    ):

                        T7_connected = False  # This forces the device to re-connect and re-configure
                        # A scan rate change on its own keeps the plotted data
                        if (cur_stream_daq_sensor_types, cur_stream_daq_sensor_numbers, cur_stream_daq_sensor_locations, cur_stream_daq_mappings) != (
                            daq_sensor_types,
                            daq_channel_numbers,
                            daq_sensor_locations,
                            daq_mappings,
                        ):
                            processed_buffer = []

                    else:
                        ret = stream_read(T7)
                        aData = ret[0]

                        n = len(daq_channel_numbers) + 1
                        # print([aData[i::n] for i in range(n)])
                        process_data([aData[i::n] for i in range(n)])
                        #
                        # fake_process_data()
                        # time.sleep(0.5)

                except Exception as e:
                    print("T7 Poller Error in process_data", e)
                    # print(traceback.print_exception())
                    time.sleep(0.1)
                    T7_connected = False
    except Exception as e:
        print("T7 big loop:, ", e)
    finally:
        if T7 is not None:
            try:
                ljm.eStreamStop(T7)
            except Exception as e:
                print(f"Error stopping stream: {e}")

            try:
                ljm.close(T7)
            except Exception as e:
                print(f"Error closing device: {e}")


def process_data(read_data):
    global lastDataTime
    global new_log_requested
    global processed_buffer

    # Read data of form:
    #  [
    #     [chan0_sample0, chan0_sample1...]
    #     [chan1_sample0, chan1_sample1...]
    #     ....
    #     [chanN_sample0, chanN_sample1...]
    #  ]

    num_sensors = len(read_data) - 1  # the last one is the CJ temp channel
    if (cur_stream_daq_sensor_numbers, cur_stream_daq_sensor_types, cur_stream_daq_sensor_locations, cur_stream_daq_mappings) != (
        daq_channel_numbers,
        daq_sensor_types,
        daq_sensor_locations,
        daq_mappings,
    ) or num_sensors != len(daq_channel_numbers):
        return  # leftover batch from before the settings were changed, it would be logged with the wrong labels

    # Cold junction approx temp in C
    cold_junction = mean(read_data[-1]) * -92.6 + 467.6 - 273.15

    # Spreading the samples evenly over the time since the last batch to get each one's read time
    got_data_time = time.time()
    num_samples = len(read_data[-1])
    deltaTime = got_data_time - lastDataTime
    lastDataTime = got_data_time
    times = (got_data_time - unixStartTime) - np.arange(num_samples - 1, -1, -1) * deltaTime / num_samples

    # One row per sample, one column per sensor
    values = np.zeros((num_samples, num_sensors))
    for i_sensor in range(num_sensors):
        try:
            values[:, i_sensor] = utils.convert_channel(
                read_data[i_sensor], daq_sensor_types[i_sensor], daq_mappings[i_sensor], cold_junction
            )
        except Exception as e:
            print("T7 Poller, error in processing loop: ", e)

    # The plots get a thinned copy of the last few minutes, the log file gets every sample
    processed_buffer.extend(utils.thin_for_display(times, values, cur_stream_scan_rate))
    processed_buffer = utils.trim_buffer(processed_buffer)

    rows = np.column_stack([times, values]).tolist()
    with file_lock:
        with open(save_file_name, "a") as f:
            f.write("".join(",".join(map(repr, row)) + "\n" for row in rows))

    size_bytes = os.path.getsize(save_file_name)

    if size_bytes > MAX_FILE_SIZE or new_log_requested:
        new_log_requested = False
        update_log_name()
        write_headers()


def fake_process_data():
    processed_buffer.append(
        (
            [math.sin(time.time() - unixStartTime - 0.4 + _) for _ in range(len(daq_channel_numbers))],
            time.time() - unixStartTime - 0.4,
        )
    )
    processed_buffer.append(
        (
            [math.sin(time.time() - unixStartTime - 0.3 + _) for _ in range(len(daq_channel_numbers))],
            time.time() - unixStartTime - 0.3,
        )
    )
    processed_buffer.append(
        (
            [math.sin(time.time() - unixStartTime - 0.2 + _) for _ in range(len(daq_channel_numbers))],
            time.time() - unixStartTime - 0.2,
        )
    )
    processed_buffer.append(
        (
            [math.sin(time.time() - unixStartTime - 0.1 + _) for _ in range(len(daq_channel_numbers))],
            time.time() - unixStartTime - 0.1,
        )
    )
    processed_buffer.append(
        (
            [math.sin(time.time() - unixStartTime + _) for _ in range(len(daq_channel_numbers))],
            time.time() - unixStartTime,
        )
    )


# Get last x seconds of data
def get_data(seconds: float, channel: int):
    if channel not in daq_channel_numbers:
        return [], []
    return utils.get_plot_data(processed_buffer, seconds, daq_channel_numbers.index(channel))


def get_last_value(channel: int):
    if len(processed_buffer) > 0 and channel in daq_channel_numbers:
        return processed_buffer[-1][0][daq_channel_numbers.index(channel)]
    return 0