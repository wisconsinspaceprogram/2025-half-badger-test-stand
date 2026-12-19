import math
import re
import threading
import dearpygui.dearpygui as dpg
import time
from core import T7_poller, T7_Pro_poller, U6_Pro_poller, ECU_Poller, sequence_executer, utils
from gui import main_tab, pnid_setups

_valve_row_shown = {}  # valve index -> whether its row in the valve list is showing

startTime = time.time()
closing = False  # set by main.py, this has to stop before Dear PyGui does or the app crashes while closing


def sigfig_round(x, sig):
    try:
        return round(x, sig - int(math.floor(math.log10(abs(float(x))))) - 1)
    except:
        return -1


def update_daq_status(tag, poller, connected, rate):
    if not connected:
        text, color = "Not connected", (255, 80, 80)
    elif time.time() - poller.lastDataTime > 3:
        text, color = "No data", (255, 200, 0)
    else:
        text, color = f"{rate:g} Hz", (0, 255, 0)
    dpg.set_value(tag, text)
    dpg.configure_item(tag, color=color)


def measured_rate(poller):
    samples = poller.processed_buffer[-20:]
    if len(samples) < 2 or samples[-1][1] <= samples[0][1]:
        return 0
    return round((len(samples) - 1) / (samples[-1][1] - samples[0][1]), 1)


# LiPo colors, in volts per cell (4.2 is full)
CELL_OK = 3.7
CELL_LOW = 3.5


def update_battery(tag, voltage, cells):
    if voltage is None:
        text, color = "NA", (150, 150, 150)
    else:
        text = f"{voltage:.2f} V"
        if voltage / cells >= CELL_OK:
            color = (0, 255, 0)
        elif voltage / cells >= CELL_LOW:
            color = (255, 200, 0)
        else:
            color = (255, 80, 80)
    dpg.set_value(tag, text)
    dpg.configure_item(tag, color=color)


def get_valve_battery_voltage():
    """Finds the "Valve Battery" voltage channel on whichever DAQ it's on. None if there isn't one with live data."""
    for poller, connected in (
        (T7_poller, T7_poller.T7_connected),
        (T7_Pro_poller, T7_Pro_poller.T7_connected),
        (U6_Pro_poller, U6_Pro_poller.U6_connected),
    ):
        if not connected or time.time() - poller.lastDataTime > 3:
            continue
        for channel, location in zip(poller.get_active_channels(), poller.get_sensor_locations()):
            if "valve batt" in location.lower() and poller.get_unit(channel) == "V":
                values = poller.get_data(1, channel)[1]  # averaged over 1 s so it doesn't jump around
                if len(values) > 0:
                    return 2 * sum(values) / len(values)  # read through a 50% voltage divider
    return None


def update_thread():

    last_main_plot_update = startTime
    last_main_ecu_update = startTime
    last_sensor_config_update = startTime

    main_thread = threading.main_thread()
    while main_thread.is_alive() and not closing:

        cur_time = time.time()
        if dpg.get_value("main_tab"):
            # Update timestamp every loop, show milliseconds
            dpg.set_value("main_tab_timestamp", time.strftime("%Y-%m-%d %H:%M:%S.") + f"{int((cur_time % 1) * 1000):03d}")
            # Update main plot every 0.1 seconds
            if cur_time - last_main_plot_update > 0.1:
                last_main_plot_update = cur_time

                update_daq_status("daq_status_T7", T7_poller, T7_poller.T7_connected, T7_poller.cur_stream_scan_rate)
                update_daq_status("daq_status_T7p", T7_Pro_poller, T7_Pro_poller.T7_connected, T7_Pro_poller.cur_stream_scan_rate)
                # The U6 is polled in a loop that runs a bit slower than its setting, so show the real rate
                update_daq_status("daq_status_U6p", U6_Pro_poller, U6_Pro_poller.U6_connected, measured_rate(U6_Pro_poller))
                update_battery("ecu_battery", ECU_Poller.get_battery_voltage(), 2)
                update_battery("valve_battery", get_valve_battery_voltage(), 3)

                # T7 Updater
                active_channels = T7_poller.get_active_channels()
                acctive_channel_locations = T7_poller.get_sensor_locations()

                pnid_data_tags = main_tab.get_pnid_data_tags()
                used_pnid_data_tags = []

                # Smoothing Fun
                smoothed_boolean = dpg.get_value("smoothed_checkbox")
                smooth_length = abs(dpg.get_value("smooth_samples_input"))
                if smooth_length == 0:
                    smooth_length = 1

                for i in range(len(active_channels)):
                    channel = active_channels[i]

                    channel_unit = T7_poller.get_unit(channel)
                    correct_axis = f"y_axis_{str.lower(channel_unit)}"
                    series_tag = f"T7_CH{channel}_main_plot"

                    # Seeing if item is already plotted
                    if dpg.does_item_exist(series_tag):
                        # If exists, let's check it's parent axis
                        if correct_axis != dpg.get_item_alias(dpg.get_item_parent(series_tag)):
                            dpg.delete_item(series_tag)
                            dpg.add_line_series(
                                [],
                                [],
                                label=f"T7_CH{channel}",
                                parent=correct_axis,
                                tag=series_tag,
                                show=True,
                            )
                    else:
                        dpg.add_line_series(
                            [],
                            [],
                            label=f"T7_CH{channel}",
                            parent=correct_axis,
                            tag=series_tag,
                            show=True,
                        )

                    raw_data = T7_poller.get_data(max(dpg.get_value("main_tab_seconds_lookback"), 1), channel)

                    # here for smooth
                    smooth_y = []
                    if smoothed_boolean:
                        smooth_y = utils.smooth_list(raw_data[1], smooth_length)
                    else:
                        smooth_y = raw_data[1]

                    data = (raw_data[0], smooth_y)

                    dpg.set_value(series_tag, data)
                    dpg.configure_item(series_tag, label=acctive_channel_locations[i])

                    # Setting the data displays on the PNID
                    if len(data[1]) > 0:
                        found = False
                        for tag in pnid_data_tags:
                            # removing the PNID_ prefix on the data label tag
                            trimmed = tag[5:]

                            # if the location prefix matches the data location, and has not been used, data tags have _x suffix
                            if trimmed.rsplit("_data_", 1)[0] == acctive_channel_locations[i].lower() and not tag in used_pnid_data_tags:
                                used_pnid_data_tags.append(tag)
                                dpg.set_value(tag, str(sigfig_round(data[1][0], 3)) + channel_unit)
                                found = True
                                break

                        if not found:
                            for tag in pnid_data_tags:
                                trimmed = tag[5:]
                                # if the location is custom, we'll just find the first custom location tag to put in it in
                                # and label the respective location with text
                                if trimmed.startswith("custom") and not tag in used_pnid_data_tags:
                                    used_pnid_data_tags.append(tag)
                                    dpg.set_value(
                                        tag,
                                        acctive_channel_locations[i] + ": " + str(sigfig_round(data[1][0], 3)) + channel_unit,
                                    )
                                    found = True
                                    break

                # Deleting any disabled channels from the plots
                for i in range(24):
                    if not ((i + 1) in active_channels) and dpg.does_item_exist(f"T7_CH{i+1}_main_plot"):
                        dpg.delete_item(f"T7_CH{i+1}_main_plot")

                # T7 Pro Updater
                active_channels = T7_Pro_poller.get_active_channels()
                acctive_channel_locations = T7_Pro_poller.get_sensor_locations()

                # pnid_data_tags = main_tab.get_pnid_data_tags()
                # used_pnid_data_tags = []
                for i in range(len(active_channels)):
                    channel = active_channels[i]

                    channel_unit = T7_Pro_poller.get_unit(channel)
                    correct_axis = f"y_axis_{str.lower(channel_unit)}"
                    series_tag = f"T7p_CH{channel}_main_plot"

                    # Seeing if item is already plotted
                    if dpg.does_item_exist(series_tag):
                        # If exists, let's check it's parent axis
                        if correct_axis != dpg.get_item_alias(dpg.get_item_parent(series_tag)):
                            dpg.delete_item(series_tag)
                            dpg.add_line_series(
                                [],
                                [],
                                label=f"T7p_CH{channel}",
                                parent=correct_axis,
                                tag=series_tag,
                                show=True,
                            )
                    else:
                        dpg.add_line_series(
                            [],
                            [],
                            label=f"T7p_CH{channel}",
                            parent=correct_axis,
                            tag=series_tag,
                            show=True,
                        )

                    raw_data = T7_Pro_poller.get_data(max(dpg.get_value("main_tab_seconds_lookback"), 1), channel)

                    # here for smooth
                    smooth_y = []
                    if smoothed_boolean:
                        smooth_y = utils.smooth_list(raw_data[1], smooth_length)
                    else:
                        smooth_y = raw_data[1]

                    data = (raw_data[0], smooth_y)

                    dpg.set_value(series_tag, data)
                    dpg.configure_item(series_tag, label=acctive_channel_locations[i])

                    # Setting the data displays on the PNID
                    if len(data[1]) > 0:
                        found = False
                        for tag in pnid_data_tags:
                            # removing the PNID_ prefix on the data label tag
                            trimmed = tag[5:]

                            # if the location prefix matches the data location, and has not been used, data tags have _x suffix
                            if trimmed.rsplit("_data_", 1)[0] == acctive_channel_locations[i].lower() and not tag in used_pnid_data_tags:
                                used_pnid_data_tags.append(tag)
                                dpg.set_value(tag, str(sigfig_round(data[1][0], 3)) + channel_unit)
                                found = True
                                break

                        if not found:
                            for tag in pnid_data_tags:
                                trimmed = tag[5:]
                                # if the location is custom, we'll just find the first custom location tag to put in it in
                                # and label the respective location with text
                                if trimmed.startswith("custom") and not tag in used_pnid_data_tags:
                                    used_pnid_data_tags.append(tag)
                                    dpg.set_value(
                                        tag,
                                        acctive_channel_locations[i] + ": " + str(sigfig_round(data[1][0], 3)) + channel_unit,
                                    )
                                    found = True
                                    break


                # Deleting any disabled channels from the plots
                for i in range(24):
                    if not ((i + 1) in active_channels) and dpg.does_item_exist(f"T7p_CH{i+1}_main_plot"):
                        dpg.delete_item(f"T7p_CH{i+1}_main_plot")

                # U6 Pro Updater
                active_channels = U6_Pro_poller.get_active_channels()
                acctive_channel_locations = U6_Pro_poller.get_sensor_locations()

                # pnid_data_tags = main_tab.get_pnid_data_tags()
                # used_pnid_data_tags = []
                for i in range(len(active_channels)):
                    channel = active_channels[i]

                    channel_unit = U6_Pro_poller.get_unit(channel)
                    correct_axis = f"y_axis_{str.lower(channel_unit)}"
                    series_tag = f"U6p_CH{channel}_main_plot"

                    # Seeing if item is already plotted
                    if dpg.does_item_exist(series_tag):
                        # If exists, let's check it's parent axis
                        if correct_axis != dpg.get_item_alias(dpg.get_item_parent(series_tag)):
                            dpg.delete_item(series_tag)
                            dpg.add_line_series(
                                [],
                                [],
                                label=f"U6p_CH{channel}",
                                parent=correct_axis,
                                tag=series_tag,
                                show=True,
                            )
                    else:
                        dpg.add_line_series(
                            [],
                            [],
                            label=f"U6p_CH{channel}",
                            parent=correct_axis,
                            tag=series_tag,
                            show=True,
                        )

                    raw_data = U6_Pro_poller.get_data(max(dpg.get_value("main_tab_seconds_lookback"), 1), channel)

                    # here for smooth
                    smooth_y = []
                    if smoothed_boolean:
                        smooth_y = utils.smooth_list(raw_data[1], smooth_length)
                    else:
                        smooth_y = raw_data[1]

                    data = (raw_data[0], smooth_y)

                    dpg.set_value(series_tag, data)
                    dpg.configure_item(series_tag, label=acctive_channel_locations[i])

                    # Setting the data displays on the PNID
                    if len(data[1]) > 0:
                        found = False
                        for tag in pnid_data_tags:
                            # removing the PNID_ prefix on the data label tag
                            trimmed = tag[5:]

                            # if the location prefix matches the data location, and has not been used, data tags have _x suffix
                            if trimmed.rsplit("_data_", 1)[0] == acctive_channel_locations[i].lower() and not tag in used_pnid_data_tags:
                                used_pnid_data_tags.append(tag)
                                dpg.set_value(tag, str(sigfig_round(data[1][0], 3)) + channel_unit)
                                found = True
                                break

                        if not found:
                            for tag in pnid_data_tags:
                                trimmed = tag[5:]
                                # if the location is custom, we'll just find the first custom location tag to put in it in
                                # and label the respective location with text
                                if trimmed.startswith("custom") and not tag in used_pnid_data_tags:
                                    used_pnid_data_tags.append(tag)
                                    dpg.set_value(
                                        tag,
                                        acctive_channel_locations[i] + ": " + str(sigfig_round(data[1][0], 3)) + channel_unit,
                                    )
                                    found = True
                                    break

                for tag in pnid_data_tags:
                    if tag in used_pnid_data_tags:
                        dpg.show_item(tag)
                    else:
                        dpg.hide_item(tag)
                pnid_setups.update_instruments({tag: dpg.get_value(tag) for tag in used_pnid_data_tags})

                # Deleting any disabled channels from the plots
                for i in range(24):
                    if not ((i + 1) in active_channels) and dpg.does_item_exist(f"U6p_CH{i+1}_main_plot"):
                        dpg.delete_item(f"U6p_CH{i+1}_main_plot")

            # Updating the ECU data every 0.05 seconds
            if cur_time - last_main_ecu_update > 0.05:
                last_main_ecu_update = cur_time

                desired_valve_states = ECU_Poller.get_desired_valve_states()
                actual_valve_states = ECU_Poller.get_actual_valve_states()
                valve_locations = ECU_Poller.get_valve_locations()
                pyro_states = ECU_Poller.get_pyro_channel_states()

                rs485_percentages = ECU_Poller.get_rs485_valve_percentages()  # gets values from ECU_Poller
                for i in range(24):
                    tag = f"rs485_valve_{i}"  # gives each value a unique tag
                    if dpg.does_item_exist(tag):
                        dpg.set_value(tag, f"{rs485_percentages[i]}%")  # sets the value of each tag to the corresponding percentage value

                valve_tags = main_tab.get_pnid_valve_tags()

                for i in range(0, 24):
                    dpg.set_value(f"valve_loc_{i}", valve_locations[i])

                    # Valves that aren't connected (no name, or the default Valve_XX) are left out of the list
                    connected = valve_locations[i].strip() not in ("", "Not Connected") and not re.fullmatch(r"Valve[_ ]?\d+", valve_locations[i].strip())
                    if connected != _valve_row_shown.get(i):
                        _valve_row_shown[i] = connected
                        dpg.configure_item(f"valve_row_{i}", show=connected)

                    # Getting the tags of the on PNID states
                    valve_tag = f"PNID_{valve_locations[i].lower()}_valve"
                    on_pnid = valve_tag in valve_tags  # dpg.does_item_exist(f"{valve_tag}_actual")

                    def set_red(tag):
                        dpg.configure_item(tag, color=(255, 0, 0, 150))
                        dpg.configure_item(tag, fill=(255, 0, 0, 150))

                    def set_green(tag):
                        dpg.configure_item(tag, color=(0, 255, 0, 150))
                        dpg.configure_item(tag, fill=(0, 255, 0, 150))

                    if desired_valve_states[i] == 0:
                        dpg.show_item(f"valve_open_button_{i}")
                        dpg.hide_item(f"valve_close_button_{i}")
                        set_red(f"valve_desired_icon_{i}")

                        if on_pnid:
                            set_red(valve_tag + "_desired")

                    else:
                        dpg.show_item(f"valve_close_button_{i}")
                        dpg.hide_item(f"valve_open_button_{i}")
                        set_green(f"valve_desired_icon_{i}")

                        if on_pnid:
                            set_green(valve_tag + "_desired")

                    if actual_valve_states[i] == 0:
                        set_red(f"valve_actual_icon_{i}")
                        if on_pnid:
                            set_red(valve_tag + "_actual")
                    else:
                        set_green(f"valve_actual_icon_{i}")
                        if on_pnid:
                            set_green(valve_tag + "_actual")

                for i in range(2):
                    if pyro_states[i] == 0:
                        set_red(f"pyro_status_icon_{i}")
                    else:
                        set_green(f"pyro_status_icon_{i}")

                # ECU COmmand updates
                sent_command_list = ECU_Poller.get_last_sent_commands(7)

                sent_command_string = ""
                if len(sent_command_list) > 0:
                    for sent in sent_command_list:
                        sent_command_string += sent[1] + " => " + sent[0] + "\n"

                dpg.set_value("main_tab_ecu_sent_commands", sent_command_string)

                recieved_command_list = ECU_Poller.get_last_recieved_commands(7)

                recieved_command_string = ""
                if len(recieved_command_list) > 0:
                    for read in recieved_command_list:
                        recieved_command_string += read[1] + " => " + read[0] + "\n"

                dpg.set_value("main_tab_ecu_recieved_commands", recieved_command_string)

                # ECU Run Sequences
                sequence_names = sequence_executer.get_names()
                dpg.configure_item("main_tab_sequence_select", items=sequence_names)

                selected_sequence = dpg.get_value("main_tab_sequence_select")
                # Start is available whenever a sequence is selected and none is running
                start_enabled = selected_sequence in sequence_names and not sequence_executer.is_running()

                dpg.configure_item("main_tab_sequence_start_button", enabled=start_enabled)
                dpg.set_value(
                    "main_tab_step_number",
                    f"{sequence_executer.get_sequence_step()}/{sequence_executer.get_sequence_length()}",
                )
                dpg.set_value(
                    "main_tab_step_time_left",
                    f"for {sequence_executer.get_time_till_next_step():0.1f}s",
                )
                abort_message = sequence_executer.abort_message
                dpg.configure_item("main_tab_abort_banner", label=abort_message, show=abort_message != "")

                selected_index = sequence_names.index(selected_sequence) if selected_sequence in sequence_names else -1
                dpg.set_value("main_tab_upcoming_steps", sequence_executer.get_upcoming_steps(selected_index))
                # White while running, gray when it's only a preview
                dpg.configure_item("main_tab_upcoming_steps", color=(255, 255, 255) if sequence_executer.active_steps else (150, 150, 150))

        if dpg.get_value("sensor_config_tab"):
            if cur_time - last_sensor_config_update > 0.1:
                active_channels = T7_poller.get_active_channels()
                for i in range(len(active_channels)):
                    channel = active_channels[i]
                    channel_unit = T7_poller.get_unit(channel)
                    value = T7_poller.get_last_value(channel)

                    dpg.set_value(f"reading_T7_CH{channel}", f"{value:.2f} {channel_unit}")

        time.sleep(0.01)
