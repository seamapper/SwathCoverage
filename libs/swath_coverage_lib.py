"""
Functions for swath coverage plotting in NOAA / MAC echosounder assessment tools

This module provides comprehensive functionality for analyzing and visualizing 
multibeam sonar data from Kongsberg systems (EM series). It includes:

Core Functionality:
- File loading and parsing for KMALL and ALL format files
- Data conversion to optimized PKL format with compression
- Multiple plot types (depth, backscatter, ping mode, pulse form, swath mode, frequency)
- Data rate and timing analysis
- Coverage trend calculations and export
- Parameter tracking and search capabilities
- Session configuration management

Key Features:
- Real-time data visualization with matplotlib integration
- Interactive plotting with hover information
- Configurable color schemes and plot parameters
- Data archiving and export functionality
- Gzip compression for PKL files
- Session persistence for user preferences
- Comprehensive logging and error handling

Data Processing:
- Automatic detection of valid soundings
- Depth reference adjustments (waterline, origin, TX array)
- Filtering and decimation for performance
- Coverage analysis and trend calculations
- Parameter change detection and tracking

Plot Types:
- Swath coverage (main plot with depth/backscatter coloring)
- Backscatter analysis
- Ping mode visualization
- Pulse form analysis
- Swath mode tracking
- Frequency analysis
- Data rate monitoring
- Timing analysis
"""

from PyQt6 import QtWidgets, QtGui, QtCore
from PyQt6.QtGui import QDoubleValidator, QColor
from PyQt6.QtCore import Qt, QSize, QThread, QTimer, pyqtSignal

from . import parseEM
from .file_fun import *
from .swath_fun import (readALLswath, readKMALLswath, readGSFswath, interpretMode,
                        adjust_depth_ref, remove_kmall_index_cache, gsf_support_available,
                        mbtoolkit_gsf_missing_message, kmall_sounding_valid_mask,
                        outermost_valid_indices)
from .parse_guard import reset_cancel, request_cancel, ParseGuardError, is_cancelled, begin_file_parse

import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
from matplotlib import colors
from matplotlib import colorbar
from matplotlib import patches
from matplotlib import transforms
from matplotlib.backends.backend_agg import RendererAgg

from scipy.interpolate import interp1d, UnivariateSpline
from time import process_time
import pickle
import re
import numpy as np
from copy import deepcopy
import os
import datetime
import json
import csv
import shutil

from matplotlib.colors import ListedColormap

# Kongsberg .all Position datagram SOG is cm/s; KMALL SPO is m/s.
_MS_TO_KNOTS = 1.9438444924406046
_ALL_SOG_TO_KNOTS = 0.01 * _MS_TO_KNOTS
_KMALL_UNAVAILABLE_SPEED_MPS = -1000.0


def _datetime_to_epoch_sec(dt):
    """Convert aware/naive datetime to comparable UTC epoch seconds."""
    if not isinstance(dt, datetime.datetime):
        return np.nan
    if dt.tzinfo is not None:
        return dt.timestamp()
    return dt.replace(tzinfo=datetime.timezone.utc).timestamp()


def _nearest_speed_kn(ping_dt, nav_epoch_sec, nav_speed_kn):
    """Return nearest-in-time navigation speed (knots), or NaN if unavailable."""
    if nav_epoch_sec is None or len(nav_epoch_sec) == 0:
        return np.nan
    ping_sec = _datetime_to_epoch_sec(ping_dt)
    if not np.isfinite(ping_sec):
        return np.nan
    idx = int(np.searchsorted(nav_epoch_sec, ping_sec))
    if idx <= 0:
        nearest = 0
    elif idx >= len(nav_epoch_sec):
        nearest = len(nav_epoch_sec) - 1
    else:
        before = nav_epoch_sec[idx - 1]
        after = nav_epoch_sec[idx]
        nearest = idx - 1 if abs(ping_sec - before) <= abs(after - ping_sec) else idx
    speed = float(nav_speed_kn[nearest])
    return speed if np.isfinite(speed) else np.nan


def _nav_speed_arrays_from_all_pos(pos_dict):
    """Build sorted epoch-sec / knots arrays from parsed .all POS datagrams."""
    if not pos_dict:
        return np.array([]), np.array([])
    times = []
    speeds = []
    for i in range(len(pos_dict)):
        pos = pos_dict[i]
        try:
            dt = datetime.datetime.strptime(str(pos['DATE']), '%Y%m%d') + \
                 datetime.timedelta(milliseconds=pos['TIME'])
            sog_cm_s = float(pos['SOG'])
            # Discard clearly invalid / unavailable SOG values.
            if sog_cm_s < 0 or sog_cm_s >= 65535:
                continue
            times.append(_datetime_to_epoch_sec(dt))
            speeds.append(sog_cm_s * _ALL_SOG_TO_KNOTS)
        except (KeyError, TypeError, ValueError):
            continue
    if not times:
        return np.array([]), np.array([])
    order = np.argsort(times)
    return np.asarray(times, dtype=float)[order], np.asarray(speeds, dtype=float)[order]


def _nav_speed_arrays_from_kmall_spo(spo_dict):
    """Build sorted epoch-sec / knots arrays from KMALL #SPO datagrams."""
    if not spo_dict or not isinstance(spo_dict, dict):
        return np.array([]), np.array([])
    sensor_list = spo_dict.get('sensorData') or []
    if not sensor_list:
        return np.array([]), np.array([])
    times = []
    speeds = []
    for sensor in sensor_list:
        if not isinstance(sensor, dict):
            continue
        try:
            sog_mps = float(sensor.get('speedOverGround_mPerSec', np.nan))
            if (not np.isfinite(sog_mps) or
                    sog_mps <= _KMALL_UNAVAILABLE_SPEED_MPS + 1.0 or
                    sog_mps < 0):
                continue
            dt = sensor.get('datetime')
            if not isinstance(dt, datetime.datetime):
                continue
            times.append(_datetime_to_epoch_sec(dt))
            speeds.append(sog_mps * _MS_TO_KNOTS)
        except (TypeError, ValueError):
            continue
    if not times:
        return np.array([]), np.array([])
    order = np.argsort(times)
    return np.asarray(times, dtype=float)[order], np.asarray(speeds, dtype=float)[order]


def _qt_widget_is_alive(widget):
    """Return False if a Qt wrapper no longer has a valid underlying C++ object."""
    if widget is None:
        return False
    try:
        from shiboken6 import isValid
        return isValid(widget)
    except ImportError:
        try:
            widget.objectName()
            return True
        except RuntimeError:
            return False


def _style_processing_progress_dialog(dialog):
    """Ensure progress dialog labels are readable on the dark theme."""
    dialog.setMinimumWidth(520)
    for label in dialog.findChildren(QtWidgets.QLabel):
        label.setWordWrap(True)
        label.setMinimumWidth(480)
        label.setStyleSheet(
            "color: #f0f0f0; background-color: transparent; padding: 4px 0;"
        )


def open_processing_progress_dialog(self, title, initial_text, maximum, show_cancel=True):
    """Show a modal progress dialog for long-running file processing."""
    close_processing_progress_dialog(self)
    maximum = max(1, int(maximum))
    cancel_label = "Cancel" if show_cancel else None
    dialog = QtWidgets.QProgressDialog(initial_text, cancel_label, 0, maximum, self)
    dialog.setWindowTitle(title)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setMinimumDuration(0)
    if not show_cancel:
        dialog.setCancelButton(None)
    dialog.setValue(0)
    _style_processing_progress_dialog(dialog)
    dialog.show()
    QtWidgets.QApplication.processEvents()
    self._processing_progress_dialog = dialog
    self._processing_progress_label = initial_text
    return dialog


def update_processing_progress(self, value, label_text=None):
    """Update the active processing progress dialog. Returns True if cancelled."""
    dialog = getattr(self, '_processing_progress_dialog', None)
    if not _qt_widget_is_alive(dialog):
        self._processing_progress_dialog = None
        return False
    try:
        dialog.setValue(value)
        if label_text:
            dialog.setLabelText(label_text)
            self._processing_progress_label = label_text
        QtWidgets.QApplication.processEvents()
        cancelled = dialog.wasCanceled()
    except RuntimeError:
        self._processing_progress_dialog = None
        return False
    if cancelled:
        request_cancel()
    return cancelled


def close_processing_progress_dialog(self):
    """Close and clear the active processing progress dialog."""
    dialog = getattr(self, '_processing_progress_dialog', None)
    self._processing_progress_dialog = None
    self._processing_progress_label = ''
    if not _qt_widget_is_alive(dialog):
        return
    try:
        dialog.hide()
        dialog.close()
    except RuntimeError:
        pass


def _disconnect_coverage_parse_worker(self, include_finished=True):
    """Stop worker signals from touching UI widgets after parsing completes."""
    worker = getattr(self, '_coverage_parse_worker', None)
    if worker is None:
        return
    signals = [worker.progress, worker.log_message]
    if include_finished:
        signals.extend([worker.finished, worker.finished_parse])
    for signal in signals:
        try:
            signal.disconnect()
        except (TypeError, RuntimeError):
            pass


def _discard_coverage_parse_worker(self):
    """Disconnect, wait, and drop the parse thread. Must not run inside its own slot."""
    worker = getattr(self, '_coverage_parse_worker', None)
    if worker is None:
        return
    _disconnect_coverage_parse_worker(self, include_finished=True)
    try:
        if worker.isRunning():
            worker.wait(2000)
    except RuntimeError:
        pass
    try:
        worker.deleteLater()
    except RuntimeError:
        pass
    if getattr(self, '_coverage_parse_worker', None) is worker:
        self._coverage_parse_worker = None


def _release_coverage_parse_worker(self):
    """Keep the finished parse thread; only drop log/progress signals.

    Destroying a QThread from its finished slot — even on a 0 ms timer —
    can abort the process on Windows with no traceback. The next
    Calculate Coverage call replaces it via _discard_coverage_parse_worker.
    """
    _disconnect_coverage_parse_worker(self, include_finished=False)
    worker = getattr(self, '_coverage_parse_worker', None)
    if worker is None:
        return
    try:
        worker.parse_result = None
    except RuntimeError:
        pass


def load_session_config():
    """
    Load session configuration including last used directories.
    
    This function manages user preferences and session persistence by loading
    previously used directories for different file operations. It provides
    a seamless user experience by remembering where files were last saved/loaded.
    
    Returns:
        dict: Configuration dictionary containing last used directories and settings
        
    Configuration keys:
        - last_crossline_dir: Directory for crossline data
        - last_output_dir: Directory for output files
        - last_plot_parent_dir: Parent directory for plot saves
        - last_plot_directory_name: Default plot directory name
        - last_archive_dir: Directory for archive files
        - last_spec_dir: Directory for specification files
        - last_pickle_dir: Directory for PKL files
        - use_pickle_files: Whether to use PKL files by default
        - last_xyz_dir: Directory for .xyz files
        - last_xyd_dir: Directory for .xyd files
        - last_index_dir: Directory for KMALL index files
        - use_custom_index_dir: Whether KMALL indexes use last_index_dir
    """
    config_file = os.path.join(os.path.expanduser("~"), ".swath_coverage_session.json")
    
    default_config = {
        "last_crossline_dir": os.getcwd(),
        "last_output_dir": os.getcwd(),
        "last_plot_parent_dir": os.getcwd(),
        "last_plot_directory_name": "swath_coverage_plots",
        "last_archive_dir": os.getcwd(),
        "last_spec_dir": os.getcwd(),
        "last_pickle_dir": os.getcwd(),
        "use_pickle_files": True,
        "last_xyz_dir": os.getcwd(),
        "last_xyd_dir": os.getcwd(),
        "last_index_dir": "",
        "use_custom_index_dir": False
    }
    
    try:
        if os.path.exists(config_file):
            with open(config_file, 'r') as f:
                config = json.load(f)
                # Update with any missing keys from default
                for key, value in default_config.items():
                    if key not in config:
                        config[key] = value
                return config
        else:
            return default_config
    except Exception as e:
        print(f"Warning: Could not load session config: {e}")
        return default_config


def save_session_config(config):
    """Save session configuration including last used directories"""
    config_file = os.path.join(os.path.expanduser("~"), ".swath_coverage_session.json")
    
    try:
        with open(config_file, 'w') as f:
            json.dump(config, f, indent=2)
    except Exception as e:
        print(f"Warning: Could not save session config: {e}")


def update_last_directory(config_key, directory):
    """Update the last used directory for a specific file type"""
    if directory:  # Remove the os.path.exists check to allow saving any directory path
        config = load_session_config()
        config[config_key] = directory
        save_session_config(config)


def remember_export_analysis_prefs(self, parent_dir=None, save_name=None):
    """Persist Export Analysis parent directory and save name (session file + main window)."""
    if not parent_dir and not save_name:
        return
    config = load_session_config()
    if parent_dir:
        self.last_plot_parent_dir = parent_dir
        self.plot_save_dir = parent_dir
        config["last_plot_parent_dir"] = parent_dir
        config["last_plot_save_dir"] = parent_dir
    if save_name:
        self.last_plot_directory_name = save_name
        config["last_plot_directory_name"] = save_name
    save_session_config(config)


def setup(self):
    # initialize other necessities
    # self.print_updates = True
    self.verbose_logging = False  # Control verbose output - set to True for debugging
    self.print_updates = True
    self.det = {}  # detection dict (new data)
    self.det_archive = {}  # detection dict (archive data)
    self.spec = {}  # dict of theoretical coverage specs
    self.filenames = ['']  # initial file list
    self.input_dir = ''  # initial input dir
    # Load last used directories from session config
    config = load_session_config()
    self.output_dir = config.get("last_pickle_dir", os.getcwd())  # Use last PKL directory as default
    self.clim_last_user = {'depth': [0, 1000], 'backscatter': [-50, -10]}
    self.last_cmode = 'depth'
    self.cbar_ax1 = None  # initial colorbar for swath plot
    self.cbar_ax2 = None  # initial colorbar for data rate plot
    self.cbar_ax3 = None  # initial colorbar for ping interval plot
    self.cbar_ax4 = None  # initial colorbar for parameter tracking plot
    self.legendbase = None  # initial legend
    self.cbar_font_size = 8  # colorbar/legend label size
    self.cbar_title_font_size = 8  # colorbar/legend title size
    self.cbar_loc = 1  # set upper right as default colorbar/legend location
    self.n_points_max_default = 50000  # default maximum number of points to plot in order to keep reasonable speed
    self.n_points_max = 50000
    self.n_points_max_export_default = 150000  # default max points per data set in saved/exported plots
    self.export_point_limit = None  # set to the export cap only while saving plots
    # self.n_points_plotted = 0
    # self.n_points_plotted_arc = 0
    self.dec_fac_default = 1  # default decimation factor for point count
    self.dec_fac = 1
    self.rtp_angle_buffer_default = 0  # default runtime angle buffer
    self.rtp_angle_buffer = 0  # +/- deg from runtime parameter swath angle limit to filter RX angles
    self.x_max = 0.0
    self.z_max = 0.0
    self.model_list = ['EM 2040', 'EM 2042', 'EM 2045', 'EM 302', 'EM 304', 'EM 710', 'EM 712', 'EM 122', 'EM 124']
    self.cmode_list = ['Depth', 'Backscatter', 'Depth Mode', 'Pulse Form', 'Swath Mode', 'Frequency', 'Solid Color']
    self.top_data_list = []
    self.clim_list = ['All data', 'Filtered data', 'Fixed limits', 'Custom Plot']
    self.sis4_tx_z_field = 'S1Z'  # .all IP datagram field name for TX array Z offset (meters +down from origin)
    self.sis4_waterline_field = 'WLZ'  # .all IP datagram field name for waterline Z offset (meters +down from origin
    self.depth_ref_list = ['Waterline', 'Origin', 'TX Array', 'Raw Data']
    self.subplot_adjust_top = 0.9  # scale of subplots with super title on figure
    self.title_str = ''
    self.std_fig_width_inches = 12
    self.std_fig_height_inches = 12
    self.c_all_data_rate = []
    self.c_all_data_rate_arc = []
    self.ship_name = 'R/V Unsinkable II'
    self.model_updated = False
    self.ship_name_updated = False
    self.cruise_name_updated = False
    self.sn_updated = False
    self.ping_int_min = 0.25  # default pint interval xmin (second swaths in dual-swath are present but won't appear)
    self.ping_int_max = 60  # default ping interval xmax (first pings after long gaps are present but won't appear)
    self.skm_time = {}
    self.sounding_fname = ''
    self.sounding_fname_default = 'hover over sounding for filename'
    self.y_all = []
    self.trend_bin_centers = []
    self.trend_bin_means = []
    self.trend_bin_counts = []
    self.trend_bin_centers_arc = []
    self.trend_bin_means_arc = []
    self.trend_bin_counts_arc = []

    # acquisition parameter tracking info
    self.param_list = ['datetime', 'ping_mode', 'pulse_form', 'swath_mode',
                       'max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m', 'frequency',
                       'wl_z_m',
                       'tx_x_m', 'tx_y_m', 'tx_z_m', 'tx_r_deg', 'tx_p_deg', 'tx_h_deg',
                       'rx_x_m', 'rx_y_m', 'rx_z_m', 'rx_r_deg', 'rx_p_deg', 'rx_h_deg',
                       'aps_num', 'aps_x_m', 'aps_y_m', 'aps_z_m']

    self.param_state = dict((k,[]) for k in self.param_list)
    self.param_changes = dict((k,[]) for k in self.param_list)
    self.param_changes['fname'] = []
    self.param_scanned = False
    self.fnames_scanned_params = []
    self.fnames_plotted_cov = []
    
    # Note: update_button_states will be called after UI setup is complete
    
    # Add startup message about point decimation being enabled by default
    if hasattr(self, 'update_log'):
        self.update_log("✓ Point decimation is enabled by default (max 50,000 points per dataset) to maintain plotting performance", 'blue')
        if gsf_support_available():
            self.update_log('✓ GSF support enabled (mbtoolkit GSF reader found)', 'blue')
        else:
            self.update_log(mbtoolkit_gsf_missing_message())

def update_button_states(self):
    """Update the enabled/disabled state of buttons based on whether files are loaded"""
    # Check if there are any files loaded (either in filenames or det)
    # filenames starts with [''] (empty string), so we need to check if there are actual files
    has_files = ((len(self.filenames) > 0 and self.filenames[0] != '') or  # actual files in filenames
                 len(self.det) > 0 or 
                 len(self.det_archive) > 0)
    
    # Check if there are new data files (.all, .kmall, .gsf) that haven't been processed yet
    # Only count files that need processing, not archive files (.pkl)
    has_new_data_files = False
    has_source_files = False
    kong_files = []
    if len(self.filenames) > 0 and self.filenames[0] != '':
        # Check if there are any .all / .kmall / .gsf files that need processing
        # Filter out empty strings and check for valid file extensions
        data_files = [f for f in self.filenames if f and f.strip() and
                      f.lower().endswith(tuple(raw_swath_extensions()))]
        has_source_files = len(data_files) > 0
        kong_files = [f for f in self.filenames if f and f.strip() and f.lower().endswith(('.all', '.kmall'))]
        
        # Highlight Calculate Coverage only for source files not yet coverage-processed.
        # Scan Parameters should not clear this; adding files should turn it back on.
        if data_files:
            processed = {_coverage_parse_basename(f) for f in self.fnames_plotted_cov} | swath_pkl_loaded_sources(self)
            has_new_data_files = any(_coverage_parse_basename(f) not in processed for f in data_files)
    
    # Coverage must be calculated (det populated with sounding arrays) before archiving is allowed.
    has_coverage_data = (
        isinstance(self.det, dict) and
        len(self.det.get('y_port', [])) > 0 and
        len(self.det.get('z_port', [])) > 0
    )
    
    # Enable/disable calc coverage and scan params buttons based on file availability
    if hasattr(self, 'calc_coverage_btn'):
        self.calc_coverage_btn.setEnabled(has_files)
        
        # Highlight button text when new data files need processing
        if has_new_data_files:
            self.calc_coverage_btn.setStyleSheet("QPushButton { color: #E67E00; font-weight: bold; }")
        else:
            # Reset to default style when no new data files or files already processed
            self.calc_coverage_btn.setStyleSheet("")
            
    if hasattr(self, 'scan_params_btn'):
        # Scan Parameters is Kongsberg runtime/install only (.gsf has no useful params)
        self.scan_params_btn.setEnabled(len(kong_files) > 0)
    
    if hasattr(self, 'archive_data_btn'):
        # Allow archive button when source files are loaded OR coverage already exists.
        # If coverage does not yet exist, archive_data() will auto-calculate it first.
        self.archive_data_btn.setEnabled(has_source_files or has_coverage_data)

    update_parameters_tab_visibility(self)
    update_speed_tab_visibility(self)

def _format_coord_3dec(ax_default_format_coord):
    """Return a formatter that shows x,y with 3 decimal places for the toolbar (avoids scientific notation)."""
    def formatter(x, y):
        try:
            return f'{float(x):.3f}, {float(y):.3f}'
        except (TypeError, ValueError):
            return ax_default_format_coord(x, y) if ax_default_format_coord else f'{x}, {y}'
    return formatter


def _set_axis_coord_format_3dec(ax):
    """Set axis to display coordinates with 3 decimal places in the navigation toolbar."""
    if ax is None:
        return
    default = getattr(ax, 'format_coord', None)
    ax.format_coord = _format_coord_3dec(default)


def init_all_axes(self):
    init_swath_ax(self)
    init_backscatter_ax(self)
    init_pingmode_ax(self)
    init_pulseform_ax(self)
    init_swathmode_ax(self)
    init_frequency_ax(self)
    init_speed_ax(self)
    init_data_ax(self)
    init_time_ax(self)
    # init_param_ax(self)
    # Set toolbar coordinate display to 3 decimal places (no scientific notation)
    for ax in [getattr(self, a, None) for a in [
            'swath_ax', 'hist_ax', 'backscatter_ax', 'pingmode_ax', 'pulseform_ax',
            'swathmode_ax', 'frequency_ax', 'speed_ax', 'speed_depth_ax', 'data_rate_ax1', 'data_rate_ax2', 'time_ax1']]:
        _set_axis_coord_format_3dec(ax)
    # self.cbar_dict = {'swath': {'cax': self.cbar_ax1, 'ax': self.swath_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
    # 				  'data_rate': {'cax': self.cbar_ax2, 'ax': self.data_rate_ax1, 'clim': self.clim, 'loc': 2, 'tickloc': 'right'},
    # 				  'ping_interval': {'cax': self.cbar_ax3, 'ax': self.data_rate_ax2, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'}}

    self.cbar_dict = {'swath': {'cax': None, 'ax': self.swath_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'backscatter': {'cax': None, 'ax': self.backscatter_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'ping_mode': {'cax': None, 'ax': self.pingmode_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'pulse_form': {'cax': None, 'ax': self.pulseform_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'swath_mode': {'cax': None, 'ax': self.swathmode_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'frequency': {'cax': None, 'ax': self.frequency_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'speed': {'cax': None, 'ax': self.speed_ax, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'},
                      'ping_interval': {'cax': None, 'ax': self.data_rate_ax2, 'clim': self.clim, 'loc': 1, 'tickloc': 'left'}}

    add_grid_lines(self)
    update_axes(self)


def init_swath_ax(self):  # set initial swath parameters
    self.pt_size = np.square(float(self.pt_size_cbox.currentText()))
    self.pt_alpha = np.divide(float(self.pt_alpha_cbox.currentText()), 100)

    self.swath_ax = self.swath_figure.add_subplot(121)
    self.hist_ax = self.swath_figure.add_subplot(212, sharey=self.swath_ax)  # sounding histogram, link y axis for zoom
    # self.swath_canvas.draw()

    self.x_max = 1
    self.z_max = 1
    self.dr_max = 1000
    self.pi_max = 10
    self.x_max_custom = self.x_max  # store future custom entries
    # Max depth custom limit is filled from loaded data in update_plot_limits()
    self.z_max_custom = 0.0
    if hasattr(self, 'max_z_tb'):
        self.max_z_tb.setText('')
    # Initialize custom min depth so refresh logic does not force fallback to 0.
    if hasattr(self, 'min_z_tb') and self.min_z_tb.text():
        try:
            self.z_min_custom = float(self.min_z_tb.text())
        except ValueError:
            self.z_min_custom = 0.0
            self.min_z_tb.setText('0')
    else:
        self.z_min_custom = 0.0
    self.dr_max_custom = self.dr_max
    self.pi_max_custom = self.pi_max
    # Swath width custom limit is filled from loaded data in update_plot_limits()
    if hasattr(self, 'max_x_tb'):
        self.max_x_tb.setText('')
    self.max_dr_tb.setText(str(self.dr_max))
    self.max_pi_tb.setText(str(self.pi_max))
    update_color_modes(self)
    self.clim = []
    self.clim_all_data = []
    self.cset = []
    self.cruise_name = ''
    self.n_wd_max = 8
    self.nominal_angle_line_interval = 15  # degrees between nominal angle lines
    self.nominal_angle_line_max = 75  # maximum desired nominal angle line
    self.swath_ax_margin = 1.1  # scale axes to multiple of max data in each direction
    # add_grid_lines(self)
    # update_axes(self)
    self.color = QtGui.QColor('lightGray')  # set default solid color to light gray for new data
    self.color_arc = QtGui.QColor('lightGray')  # set default solid color to light gray for archive data
    # Note: color_cbox_arc was replaced with radio buttons in the new UI


def init_backscatter_ax(self):  # set initial backscatter parameters
    # Use single subplot to fill entire canvas, matching depth plot when histogram is hidden
    self.backscatter_ax = self.backscatter_figure.add_subplot(111)


def init_pingmode_ax(self):  # set initial ping mode parameters
    # Use single subplot to fill entire canvas, matching depth plot when histogram is hidden
    self.pingmode_ax = self.pingmode_figure.add_subplot(111)


def init_pulseform_ax(self):  # set initial pulse form parameters
    # Use single subplot to fill entire canvas, matching depth plot when histogram is hidden
    self.pulseform_ax = self.pulseform_figure.add_subplot(111)


def init_swathmode_ax(self):  # set initial swath mode parameters
    # Use single subplot to fill entire canvas, matching depth plot when histogram is hidden
    self.swathmode_ax = self.swathmode_figure.add_subplot(111)





def init_frequency_ax(self):  # set initial frequency parameters
    # Use single subplot to fill entire canvas, matching depth plot when histogram is hidden
    self.frequency_ax = self.frequency_figure.add_subplot(111)


def init_speed_ax(self):  # set initial speed plot parameters
    # top: swath width vs. depth colored by speed; bottom: depth vs. speed colored by depth mode
    self.speed_ax = self.speed_figure.add_subplot(211)
    self.speed_depth_ax = self.speed_figure.add_subplot(212)
    self.speed_clim = [0.0, 12.0]
    # the depth mode legend has a fixed width in points, so the bottom plot is refit when the canvas is resized
    self.speed_figure.canvas.mpl_connect('resize_event', lambda event: update_speed_plot_layout(self))


def init_data_ax(self):  # set initial data rate plot parameters
    self.data_rate_ax1 = self.data_figure.add_subplot(121, label='1')
    self.data_rate_ax2 = self.data_figure.add_subplot(122, label='2', sharey=self.data_rate_ax1)

    # # set up annotations
    # self.annot = self.data_rate_ax1.annotate("", xy=(0, 0), xytext=(20, 20), textcoords="offset points",
    # 										 bbox=dict(boxstyle="round", fc="w"),
    # 										 arrowprops=dict(arrowstyle="->"))
    # self.annot.set_visible(False)

def init_time_ax(self):  # set initial timing plot parameters
    self.time_ax1 = self.time_figure.add_subplot(111, label='1')
    # self.time_ax2 = self.time_figure.add_subplot(212, label='2', sharey=self.time_ax1)

# def init_param_ax(self):  # set initial runtime parameter tracking plot
    # self.param_ax1 = self.param_figure.add_subplot(111, label='1')

def raw_swath_file_dialog_filter():
    """QFileDialog filter string for raw swath sources (includes GSF only if mbtoolkit is present)."""
    if gsf_support_available():
        return 'Kongsberg / GSF (*.all *.kmall *.gsf)'
    return 'Kongsberg (*.all *.kmall)'


def raw_swath_extensions():
    """Accepted raw swath extensions (includes .gsf only if mbtoolkit is present)."""
    if gsf_support_available():
        return ['.all', '.kmall', '.gsf']
    return ['.all', '.kmall']


def filter_unsupported_gsf_files(self, fnames):
    """Drop .gsf paths when mbtoolkit is unavailable; log why."""
    if not fnames:
        return fnames
    if gsf_support_available():
        return fnames
    kept = []
    skipped = []
    for fn in fnames:
        if isinstance(fn, str) and fn.lower().endswith('.gsf'):
            skipped.append(fn)
        else:
            kept.append(fn)
    if skipped:
        update_log(self, f'Skipping {len(skipped)} .gsf file(s): {mbtoolkit_gsf_missing_message()}')
    return kept


def add_cov_files(self, ftype_filter, input_dir='HOME', include_subdir=False, ):
    # add files with extensions in ftype_filter from input_dir and subdir if desired
    if hasattr(self, 'start_operation_log'):
        self.start_operation_log("File Addition")
    
    # Update session config with the directory where files were selected from
    if input_dir == [] or input_dir == '':  # If user selected a directory
        try:
            # Get the directory from the file dialog result
            config = load_session_config()
            last_dir = config.get("last_crossline_dir", os.getcwd())
            selected_dir = QtWidgets.QFileDialog.getExistingDirectory(self, 'Add directory', last_dir)
            if selected_dir:
                update_last_directory("last_crossline_dir", selected_dir)
                input_dir = selected_dir
        except Exception as e:
            print(f"Warning: Could not update session config: {e}")
    
    fnames = add_files(self, ftype_filter, input_dir, include_subdir)
    fnames = filter_unsupported_gsf_files(self, fnames)
    
    if fnames:
        if hasattr(self, 'log_success'):
            self.log_success(f"Found {len(fnames)} files to add")
        update_file_list(self, fnames)
        
        # Update button states after adding files
        update_button_states(self)
        
        if hasattr(self, 'end_operation_log'):
            self.end_operation_log("File Addition", f"Added {len(fnames)} files")
    else:
        if hasattr(self, 'log_warning'):
            self.log_warning("No files found matching the specified criteria")
        else:
            update_log(self, "No files found matching the specified criteria")

def remove_cov_files(self, clear_all=False):
    # remove selected files or clear all files, update det and spec dicts accordingly
    removed_files = remove_files(self, clear_all)
    get_current_file_list(self)

    if self.filenames == []:  # all files have been removed
        self.det = {}
        self.det_archive = {}
        self.spec = {}
        clear_lasso_exclusions(self)
        update_log(self, 'Cleared all files')
        self.cruise_name_updated = False
        self.model_updated = False
        self.ship_name_updated = False
        self.fnames_scanned_params = []
        self.fnames_plotted_cov = []
        self.param_scanned = False

    else:
        remove_data(self, removed_files)

        # remove these file names from tracking which have been scanned / plotted (in case they are reloaded)
        removed_file_list = [f.text().split('/')[-1] for f in removed_files]
        self.fnames_scanned_params = [f for f in self.fnames_scanned_params if f not in removed_file_list]
        self.fnames_plotted_cov = [f for f in self.fnames_plotted_cov if f not in removed_file_list]

    print('after removing files, fnames_scanned_params = ', self.fnames_scanned_params)
    print('after removing files, fnames_plotted_cov = ', self.fnames_plotted_cov)

    update_show_data_checks_coverage(self)
    
    # Update button states after removing files
    update_button_states(self)
    
    refresh_plot(self, call_source='remove_files')  # refresh with updated (reduced or cleared) detection data


def remove_data(self, removed_files):
    # remove data in specified filenames from detection and spec dicts
    clear_lasso_exclusions(self)
    for f in removed_files:
        try:  # removed_files is a file list object
            fname = f.text().split('/')[-1]

        except:  # removed_files is a list
            fname = f

        print('trying to remove file =', fname)

        try:  # try to remove detections associated with this file
            # get indices of soundings in det dict with matching raw filenames
            if self.det and any(fext in fname.lower() for fext in ['.all', '.kmall', '.gsf']):
                i = [j for j in range(len(self.det['fname'])) if self.det['fname'][j] == fname]
                for k in self.det.keys():  # loop through all keys and remove values at these indices
                    self.det[k] = np.delete(self.det[k], i).tolist()

            elif self.det_archive and '.pkl' in fname:  # remove archive data
                self.det_archive.pop(fname, None)
                # Remove from archive file list widget if it exists
                if hasattr(self, 'archive_file_list'):
                    # Find and remove the item from the archive file list
                    for i in range(self.archive_file_list.count()):
                        if self.archive_file_list.item(i).text() == fname:
                            self.archive_file_list.takeItem(i)
                            break

            elif self.spec and '.txt' in fname:  # remove spec data
                self.spec.pop(fname, None)

        except:  # will fail if det dict has not been created yet (e.g., if calc_coverage has not been run)
            update_log(self, 'Failed to remove soundings from ' + fname)


def update_show_data_checks(self):
    # update show data checkboxes and reset detection dictionaries if all files of a given type are removed
    get_current_file_list(self)
    fnames_all = [f for f in self.filenames if '.all' in f]
    fnames_kmall = [f for f in self.filenames if '.kmall' in f]
    fnames_gsf = [f for f in self.filenames if '.gsf' in f.lower()]
    fnames_pkl = [f for f in self.filenames if '.pkl' in f]
    fnames_txt = [f for f in self.filenames if '.txt' in f]

    if len(fnames_all + fnames_kmall + fnames_gsf) == 0:  # all new files have been removed
        self.det = {}
        clear_lasso_exclusions(self)
        self.show_data_chk.setChecked(False)

    if len(fnames_pkl) == 0:  # all archives have been removed
        self.det_archive = {}
        self.show_data_chk_arc.setChecked(False)
        # Clear archive file list widget if it exists
        if hasattr(self, 'archive_file_list'):
            self.archive_file_list.clear()

    if len(fnames_txt) == 0:  # all spec files have been removed
        self.spec = {}
        self.spec_chk.setChecked(False)


def _set_tab_visible_if_changed(tabs, index, visible):
    """Avoid QTabWidget relayout unless visibility actually changes."""
    visible = bool(visible)
    try:
        if tabs.isTabVisible(index) == visible:
            return False
    except Exception:
        pass
    tabs.setTabVisible(index, visible)
    return True


def update_timing_tab_visibility(self):
    """Show or hide the Timing plot tab based on Extract Timing checkbox state."""
    if not hasattr(self, 'plot_tabs') or not hasattr(self, 'timing_tab_index'):
        return
    show_timing = bool(getattr(self, 'extract_timing_chk', None) and self.extract_timing_chk.isChecked())
    _set_tab_visible_if_changed(self.plot_tabs, self.timing_tab_index, show_timing)
    if not show_timing and self.plot_tabs.currentIndex() == self.timing_tab_index:
        self.plot_tabs.setCurrentIndex(0)


def has_raw_swath_sources(self):
    """Return True when raw .all/.kmall files are listed in Raw Swath Sources."""
    if hasattr(self, 'file_list'):
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if not item:
                continue
            text = item.text().replace('\\', '/')
            basename = os.path.basename(text).lower()
            if basename.endswith(('.all', '.kmall')):
                return True

    return any(
        isinstance(fname, str) and fname.lower().endswith(('.all', '.kmall'))
        for fname in getattr(self, 'filenames', [])
        if fname and fname.strip()
    )


def has_gsf_swath_sources(self):
    """Return True when any .gsf file is listed in Raw Swath Sources."""
    if hasattr(self, 'file_list'):
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if not item:
                continue
            text = item.text().replace('\\', '/')
            basename = os.path.basename(text).lower()
            if basename.endswith('.gsf'):
                return True

    return any(
        isinstance(fname, str) and fname.lower().endswith('.gsf')
        for fname in getattr(self, 'filenames', [])
        if fname and fname.strip()
    )


def _det_includes_gsf(det):
    """True when a detection dict includes any GSF source filenames or GSF-only models."""
    if not isinstance(det, dict):
        return False
    fnames = det.get('fname') or []
    if any(_fname_is_gsf(f) for f in fnames):
        return True
    if fnames:
        return False
    models = det.get('model') or []
    return bool(models) and any(str(m) == 'GSF' for m in models)


def coverage_includes_gsf(self):
    """True if raw sources or currently plotted coverage include any GSF data."""
    if has_gsf_swath_sources(self):
        return True
    if _det_includes_gsf(getattr(self, 'det', None)):
        return True
    archive = getattr(self, 'det_archive', None)
    if isinstance(archive, dict):
        for det in archive.values():
            if _det_includes_gsf(det):
                return True
    return False


def should_show_speed_tab(self):
    """Speed tab is Kongsberg .all/.kmall only; hide for GSF-only or mixed GSF sessions."""
    return has_raw_swath_sources(self) and not coverage_includes_gsf(self)


def _fname_is_gsf(fname):
    return isinstance(fname, str) and fname.lower().endswith('.gsf')


def det_sources_are_gsf_only(det):
    """True when a detection dict has sounding filenames and all are .gsf."""
    if not isinstance(det, dict):
        return False
    fnames = det.get('fname') or []
    if not fnames:
        models = det.get('model') or []
        return bool(models) and all(str(m) == 'GSF' for m in models)
    return all(_fname_is_gsf(f) for f in fnames)


def plotted_coverage_is_gsf_only(self):
    """True when every currently-plotted coverage source is GSF (new and/or archive)."""
    fnames = []
    models = []

    show_new = getattr(self, 'show_data_chk', None) and self.show_data_chk.isChecked()
    show_arc = getattr(self, 'show_data_chk_arc', None) and self.show_data_chk_arc.isChecked()

    if show_new and isinstance(getattr(self, 'det', None), dict):
        fnames.extend(self.det.get('fname') or [])
        models.extend(self.det.get('model') or [])

    if show_arc and isinstance(getattr(self, 'det_archive', None), dict):
        for det in self.det_archive.values():
            if isinstance(det, dict):
                fnames.extend(det.get('fname') or [])
                models.extend(det.get('model') or [])

    if fnames:
        return all(_fname_is_gsf(f) for f in fnames)
    if models:
        return all(str(m) == 'GSF' for m in models)
    return False


_GSF_UNSUPPORTED_PLOT_MSG = 'This plot type is not supported with GSF files.'


def show_gsf_unsupported_mode_plots(self):
    """Blank Depth Mode / Pulse Form / Frequency axes with an unsupported message."""
    plot_axes = []
    if hasattr(self, 'pingmode_ax'):
        plot_axes.append((self.pingmode_ax, getattr(self, 'title_str_pingmode', 'Depth Mode')))
    if hasattr(self, 'pulseform_ax'):
        plot_axes.append((self.pulseform_ax, getattr(self, 'title_str_pulseform', 'Pulse Form')))
    if hasattr(self, 'frequency_ax'):
        plot_axes.append((self.frequency_ax, getattr(self, 'title_str_frequency', 'Frequency')))

    for ax, _title in plot_axes:
        _clear_cbar_for_axis(self, ax)
        ax.clear()
        ax.set_xticks([])
        ax.set_yticks([])
        for spine in ax.spines.values():
            spine.set_visible(True)
        ax.text(0.5, 0.5, _GSF_UNSUPPORTED_PLOT_MSG,
                transform=ax.transAxes, ha='center', va='center',
                fontsize=12)

    self._gsf_mode_plots_unsupported = True


def update_parameters_tab_visibility(self):
    """Show Parameters tab only when raw swath source files are loaded."""
    if not hasattr(self, 'plot_tabs') or not hasattr(self, 'parameters_tab_index'):
        return
    show_parameters = has_raw_swath_sources(self)
    _set_tab_visible_if_changed(self.plot_tabs, self.parameters_tab_index, show_parameters)
    if not show_parameters and self.plot_tabs.currentIndex() == self.parameters_tab_index:
        self.plot_tabs.setCurrentIndex(0)


def update_speed_tab_visibility(self):
    """Show Speed tab only for Kongsberg .all/.kmall sessions (no GSF, including mixed)."""
    if not hasattr(self, 'plot_tabs') or not hasattr(self, 'speed_tab_index'):
        return
    show_speed = should_show_speed_tab(self)
    speed_vis_changed = _set_tab_visible_if_changed(self.plot_tabs, self.speed_tab_index, show_speed)
    if not show_speed and self.plot_tabs.currentIndex() == self.speed_tab_index:
        self.plot_tabs.setCurrentIndex(0)
    if not show_speed and speed_vis_changed and hasattr(self, 'speed_ax'):
        _clear_cbar_for_axis(self, self.speed_ax)
        self.speed_ax.clear()
        if hasattr(self, 'speed_depth_ax'):
            self.speed_depth_ax.clear()
        if hasattr(self, 'speed_canvas'):
            self.speed_canvas.draw_idle()


def save_index_file_enabled(self):
    """Return whether KMALL index sidecars should be kept on disk after Calculate Coverage."""
    if hasattr(self, 'save_index_chk'):
        return self.save_index_chk.isChecked()
    return True


def kmall_index_dir(self):
    """Return the custom KMALL index directory, or None to use sidecars next to sources."""
    chk = getattr(self, 'index_dir_chk', None)
    if chk is not None and not chk.isChecked():
        return None
    if chk is None and not getattr(self, 'use_custom_index_dir', False):
        return None
    path = ''
    if hasattr(self, 'index_dir_tb'):
        path = self.index_dir_tb.text().strip()
    if not path:
        path = (getattr(self, 'index_dir', '') or '').strip()
    return path or None


def cleanup_kmall_index_if_disabled(self, kmall_path):
    """Remove KMALL index sidecar when Save Index File is unchecked."""
    if kmall_path and str(kmall_path).lower().endswith('.kmall') and not save_index_file_enabled(self):
        remove_kmall_index_cache(kmall_path, index_dir=kmall_index_dir(self))


def cleanup_kmall_indexes_if_disabled(self, kmall_paths):
    """Remove KMALL index sidecars for a list of source files when saving is disabled."""
    if save_index_file_enabled(self):
        return
    for kmall_path in kmall_paths:
        cleanup_kmall_index_if_disabled(self, kmall_path)


def refresh_plot(self, print_time=True, call_source=None, sender=None, validate_filters=True):
    # update swath plot with new data and options
    if getattr(self, '_defer_plot_refresh', False) and call_source != 'import_analysis_group':
        return

    # Log updates process Qt events, so a scheduled refresh or a click can land here while a refresh is running.
    # Running it now would draw every data set twice; run it once the current refresh is done instead.
    if getattr(self, '_plot_refresh_running', False):
        self._plot_refresh_pending = dict(print_time=print_time, call_source=call_source, sender=sender,
                                          validate_filters=validate_filters)
        return

    self._plot_refresh_running = True
    self._plot_refresh_pending = None
    try:
        _refresh_plot_with_committed_filters(self, print_time, call_source, sender, validate_filters)
    finally:
        self._plot_refresh_running = False
    pending, self._plot_refresh_pending = self._plot_refresh_pending, None
    if pending is not None:
        refresh_plot(self, **pending)


def _refresh_plot_with_committed_filters(self, print_time, call_source, sender, validate_filters):
    filter_text_drafts = None
    if hasattr(self, '_apply_committed_filter_text'):
        filter_text_drafts = self._apply_committed_filter_text()
    try:
        return _refresh_plot_impl(
            self, print_time=print_time, call_source=call_source,
            sender=sender, validate_filters=validate_filters,
        )
    finally:
        if filter_text_drafts is not None:
            if hasattr(self, '_sync_drafts_with_committed_plot_limits'):
                self._sync_drafts_with_committed_plot_limits(filter_text_drafts)
            if hasattr(self, '_restore_filter_text_drafts'):
                self._restore_filter_text_drafts(filter_text_drafts)


def _refresh_plot_impl(self, print_time=True, call_source=None, sender=None, validate_filters=True):
    n_plotted = 0
    n_plotted_arc = 0
    self.legend_handles = []
    self.legend_handles_data_rate = []
    self.legend_handles_solid = []
    tic = process_time()

    # Start operation logging if enhanced logging is available
    if hasattr(self, 'start_operation_log'):
        self.start_operation_log("Plot Refresh")

    # update_system_info(self)
    self.pt_size = np.square(float(self.pt_size_cbox.currentText()))
    self.pt_alpha = np.divide(float(self.pt_alpha_cbox.currentText()), 100)

    # Check if cache should be invalidated due to filter or decimation setting changes.
    # Only invalidate if settings actually changed (not just visual params like axis limits).
    # Treat custom plot-limit controls as "visual only" so they don't force a re-decimation.
    visual_only_senders = {
        'max_x_tb', 'min_z_tb', 'max_z_tb', 'max_dr_tb', 'max_pi_tb', 'plot_lim_gb'
    }
    if sender not in visual_only_senders:
        if hasattr(self, '_check_filter_settings_changed') and hasattr(self, '_check_decimation_settings_changed'):
            if self._check_filter_settings_changed() or self._check_decimation_settings_changed():
                if hasattr(self, '_invalidate_decimation_cache'):
                    self._invalidate_decimation_cache()

    if validate_filters:
        if not validate_filter_text(self):  # validate user input, do not refresh until all float(input) works for all input
            if hasattr(self, 'log_warning'):
                self.log_warning('Invalid/missing filter input (highlighted in yellow); valid input required to refresh plot')
            else:
                update_log(self, '***WARNING: Invalid/missing filter input (highlighted in yellow); '
                                 'valid input required to refresh plot')
            self.tabs.setCurrentIndex(1)  # show filters tab
            return

    # If primary data filters are enabled, auto-switch Depth colormap scaling to
    # "Filtered data" only when still at the default "All data".
    # This preserves explicit user selections like "Fixed limits" or "Custom Plot".
    try:
        primary_filters_active = bool(getattr(self, 'angle_gb', None) and self.angle_gb.isChecked()) or \
                                 bool(getattr(self, 'depth_gb', None) and self.depth_gb.isChecked()) or \
                                 bool(getattr(self, 'bs_gb', None) and self.bs_gb.isChecked()) or \
                                 bool(getattr(self, 'speed_gb', None) and self.speed_gb.isChecked())
        if primary_filters_active and hasattr(self, 'plot_tabs') and hasattr(self, 'clim_cbox') and self.plot_tabs.currentIndex() == 0:
            idx = self.clim_cbox.findText('Filtered data')
            all_data_idx = self.clim_cbox.findText('All data')
            if idx != -1 and all_data_idx != -1 and self.clim_cbox.currentIndex() == all_data_idx:
                self.clim_cbox.setCurrentIndex(idx)
    except Exception:
        # If UI elements are not available yet, skip this convenience behavior.
        pass

    if self.verbose_logging:
        print('************* REFRESH PLOT *****************')
        # sorting out how senders are handled when called with connect and lambda
        if self.sender():
            sender = self.sender().objectName()
            print('received a sending button =', sender)
        elif not sender:
            sender = 'NA'

        if sender:
            print('***REFRESH_PLOT activated by sender:', sender)
            if hasattr(self, 'log_info'):
                self.log_info(f"Plot refresh triggered by: {sender}")

        if call_source:
            print('***REFRESH_PLOT called by function:', call_source)
            if hasattr(self, 'log_info'):
                self.log_info(f"Plot refresh called by: {call_source}")
    else:
        # sorting out how senders are handled when called with connect and lambda
        if self.sender():
            sender = self.sender().objectName()
        elif not sender:
            sender = 'NA'

    clear_plot(self)
    self._gsf_mode_plots_unsupported = False

    # Clear trend scatter artists so we don't accumulate multiple trend plots per refresh
    if hasattr(self, 'trend_artists'):
        self.trend_artists = []

    # When primary filters (Angle/Depth/Backscatter) are on and custom limits off, ensure bounds
    # start at zero so plot_coverage builds them only from filtered data.
    try:
        primary_filters_on = (getattr(self, 'angle_gb', None) and self.angle_gb.isChecked()) or \
                             (getattr(self, 'depth_gb', None) and self.depth_gb.isChecked()) or \
                             (getattr(self, 'bs_gb', None) and self.bs_gb.isChecked()) or \
                             (getattr(self, 'speed_gb', None) and self.speed_gb.isChecked())
        if primary_filters_on and getattr(self, 'plot_lim_gb', None) and not self.plot_lim_gb.isChecked():
            self.x_max = 0.0
            self.z_max = 0.0
            if hasattr(self, 'x_max_custom'):
                self.x_max_custom = 0.0
            if hasattr(self, 'z_max_custom'):
                self.z_max_custom = 0.0
            if hasattr(self, 'dr_max_custom'):
                self.dr_max_custom = 0.0
            if hasattr(self, 'pi_max_custom'):
                self.pi_max_custom = 0.0
    except Exception:
        pass

    gsf_only = plotted_coverage_is_gsf_only(self)

    # Always sync top-data selection with current show-data toggles.
    # Restricting this to specific sender names can miss updates when sender metadata differs,
    # which leaves top_data_cbox empty and prevents archive plotting from running.
    last_top_data = self.top_data_cbox.currentText()
    self.top_data_cbox.clear()
    show_data_dict = {self.show_data_chk: 'New data', self.show_data_chk_arc: 'Archive data'}
    enabled_top_data = [v for k, v in show_data_dict.items() if k.isChecked()]
    self.top_data_cbox.addItems(enabled_top_data)
    if enabled_top_data:
        restore_idx = self.top_data_cbox.findText(last_top_data)
        self.top_data_cbox.setCurrentIndex(max([0, restore_idx]))

    # if sending button is returnPressed in min or max clim_tb, update dict of user clim for this mode
    update_clim_tb = sender in ['new_data_color_by_type_radio', 'new_data_single_color_radio', 
                                'archive_data_color_by_type_radio', 'archive_data_single_color_radio', 'top_data_cbox']
    update_color_modes(self, update_clim_tb)

    # Resolve top-data selection robustly; avoid relying on a potentially empty combobox state.
    top_data_selection = self.top_data_cbox.currentText().strip() if hasattr(self, 'top_data_cbox') else ''
    if not top_data_selection:
        if self.show_data_chk.isChecked():
            top_data_selection = 'New data'
        elif self.show_data_chk_arc.isChecked():
            top_data_selection = 'Archive data'

    # update clim_all_data with limits of self.det
    update_data_rate_color_style(self)
    if self.show_data_chk_arc.isChecked() and top_data_selection != 'Archive data':
        # Plot archive first as background unless archive is explicitly selected as top layer.
        # print('in refresh plot, calling show_archive first to allow new data on top')
        n_plotted_arc = show_archive(self)
        # print('n_plotted_arc = ', n_plotted_arc)

    if self.det:  # default: plot any available new data
        # print('\ncalling plot_coverage with new data')
        n_plotted = plot_coverage(self, self.det, is_archive=False)
        # print('n_plotted = ', n_plotted)
        
        # plot backscatter data
        try:
            plot_backscatter(self, self.det, is_archive=False)
        except Exception:
            import traceback
            traceback.print_exc()
            print('failed to plot backscatter')
        
        if not gsf_only:
            # plot ping mode data
            try:
                plot_pingmode(self, self.det, is_archive=False)
            except:
                # DEBUG: failed to plot ping mode
                pass
            # plot pulse form data
            try:
                plot_pulseform(self, self.det, is_archive=False)
            except:
                # DEBUG: failed to plot pulse form
                pass
        # plot swath mode data
        try:
            plot_swathmode(self, self.det, is_archive=False)
        except:
            # DEBUG: failed to plot swath mode
            pass

        if not gsf_only:
            # plot frequency data
            try:
                plot_frequency(self, self.det, is_archive=False)
            except:
                # DEBUG: failed to plot frequency
                pass

        # plot speed data (Kongsberg .all/.kmall with nav SOG only; hidden for GSF/mixed)
        if should_show_speed_tab(self):
            try:
                plot_speed(self, self.det, is_archive=False)
            except Exception:
                pass

        # print('calling plot_data_rate')
        try:
            plot_data_rate(self, self.det, is_archive=False)

        except Exception as e:
            print(f'failed to plot data rate: {e}')
            if hasattr(self, 'log_error'):
                self.log_error(f'Failed to plot data rate: {str(e)}')
            else:
                update_log(self, f'Error: Failed to plot data rate - {str(e)}')

        try:
            if getattr(self, 'timing_data_extracted', False):
                plot_time_diff(self)

        except:
            # DEBUG: failed to plot time diff
            pass

    if self.show_data_chk_arc.isChecked() and top_data_selection == 'Archive data':  # option: plot archive data last on top of any new data
        # DEBUG: calling show_archive
        n_plotted_arc = show_archive(self)
        # DEBUG: n_plotted_arc = n_plotted_arc
        
        # plot archive backscatter data
        try:
            plot_backscatter(self, self.det_archive, is_archive=True)
        except:
            # DEBUG: failed to plot archive backscatter
            pass
        
        if not gsf_only:
            # plot archive ping mode data
            try:
                plot_pingmode(self, self.det_archive, is_archive=True)
            except:
                # DEBUG: failed to plot archive ping mode
                pass
            # plot archive pulse form data
            try:
                plot_pulseform(self, self.det_archive, is_archive=True)
            except:
                # DEBUG: failed to plot archive pulse form
                pass
        # plot archive swath mode data
        try:
            plot_swathmode(self, self.det_archive, is_archive=True)
        except:
            # DEBUG: failed to plot archive swath mode
            pass

        if not gsf_only:
            # plot archive frequency data
            try:
                plot_frequency(self, self.det_archive, is_archive=True)
            except:
                # DEBUG: failed to plot archive frequency
                pass

    if should_show_speed_tab(self):
        try:
            plot_speed_vs_depth(self)  # one plot of all new and archive pings passed by plot_speed
        except Exception as e:
            update_log(self, f'Failed to plot depth vs. speed: {str(e)}')

    plot_hist(self)  # plot histogram of soundings versus depth
    update_axes(self)  # update axes to fit all loaded data
    add_grid_lines(self)  # add grid lines
    # REMOVED: add_WD_lines(self) - now handled by add_plot_features() for all plots
    # REMOVED: add_nominal_angle_lines(self) - now handled by add_plot_features() for all plots
    add_legend(self)  # add legend or colorbar
    add_spec_lines(self)  # add specification lines if loaded

    # GSF has no Depth Mode / Pulse Form / Frequency metadata — leave those plots blank
    if gsf_only or plotted_coverage_is_gsf_only(self):
        show_gsf_unsupported_mode_plots(self)
    update_speed_tab_visibility(self)
    if self.verbose_logging:
        print('calling self.swath_canvas.draw()')
    self.swath_canvas.draw()  # final update for the swath canvas
    if hasattr(self, '_recreate_lasso_selector_if_active'):
        try:
            self._recreate_lasso_selector_if_active()
        except Exception:
            pass
    if hasattr(self, '_update_lasso_action_buttons'):
        try:
            self._update_lasso_action_buttons()
        except Exception:
            pass
    if self.verbose_logging:
        print('calling self.backscatter_canvas.draw()')
    self.backscatter_canvas.draw()  # final update for the backscatter canvas
    if self.verbose_logging:
        print('calling self.pingmode_canvas.draw()')
    self.pingmode_canvas.draw()  # final update for the ping mode canvas
    if self.verbose_logging:
        print('calling self.pulseform_canvas.draw()')
    self.pulseform_canvas.draw()  # final update for the pulse form canvas
    if self.verbose_logging:
        print('calling self.swathmode_canvas.draw()')
    self.swathmode_canvas.draw()  # final update for the swath mode canvas

    if self.verbose_logging:
        print('calling self.frequency_canvas.draw()')
    self.frequency_canvas.draw()  # final update for the frequency canvas
    if hasattr(self, 'speed_canvas'):
        if self.verbose_logging:
            print('calling self.speed_canvas.draw()')
        self.speed_canvas.draw()
    add_data_rate_ping_interval_legend(self)
    if self.verbose_logging:
        print('calling self.data_canvas.draw()')
    self.data_canvas.draw()  # final update for the data rate canvas

    toc = process_time()
    refresh_time = toc - tic
    if print_time:
        # Debug print removed
        # Enhanced completion logging
        completion_msg = f"Updated plot ({n_plotted} new, {n_plotted_arc} archive soundings; {refresh_time:.2f} s)"
        if hasattr(self, 'log_success'):
            self.log_success(completion_msg)
        else:
            update_log(self, completion_msg)

    # End operation logging if enhanced logging is available
    if hasattr(self, 'end_operation_log'):
        self.end_operation_log("Plot Refresh", f"{n_plotted + n_plotted_arc} total soundings plotted")


def update_color_modes(self, update_clim_tb=False):
    # update color modes for the new data and archive data based on radio button selections
    # For new data: determine if using data type coloring or single color
    if self.new_data_color_by_type_radio.isChecked():
        self.cmode = 'color_by_type'  # will be overridden by tab-specific coloring
    else:
        self.cmode = 'solid_color'
    print('self.cmode is now', self.cmode)
    
    # For archive data: determine if using data type coloring or single color
    if self.archive_data_color_by_type_radio.isChecked():
        self.cmode_arc = 'color_by_type'  # will be overridden by tab-specific coloring
    else:
        self.cmode_arc = 'solid_color'
    print('self.cmode_arc is now', self.cmode_arc)

    # determine expected dominant color mode (i.e., data on top) based on show_data checks and top data selection
    # For the new system, we need to determine what the actual color mode should be based on the current tab
    # This will be handled in the individual plotting functions based on the tab context
    
    # For now, set a default that will be overridden by tab-specific logic
    self.cmode_final = 'depth'  # default, will be overridden by tab context
    
    if hasattr(self, 'update_filter_widget_styling'):
        self.update_filter_widget_styling()

    # Handle color limits for depth and backscatter data
    if update_clim_tb:  # update text boxes last values if refresh_plot was called by change in cmode
        # This will be handled by individual tab plotting functions
        pass

    # Store user-defined limits for future reference if data exists and is shown
    if (self.det and self.top_data_cbox.currentText() == 'New data' and self.show_data_chk.isChecked()) or \
            (self.det_archive and self.top_data_cbox.currentText() == 'Archive data' and
             self.show_data_chk_arc.isChecked()):
        # This will be handled by individual tab plotting functions
        pass

    # get initial clim_all_data from detection dict for reference (and update) in next plot loop
    self.clim_all_data = []  # reset clim_all_data, then update if appropriate for cmode and data availability
    if self.det:
        # This will be handled by individual tab plotting functions based on the tab context
        pass


def update_show_data_checks_coverage(self):
    # update show data checkboxes and reset detection dictionaries if all files of a given type are removed
    get_current_file_list(self)
    fnames_all = [f for f in self.filenames if '.all' in f]
    fnames_kmall = [f for f in self.filenames if '.kmall' in f]
    fnames_gsf = [f for f in self.filenames if '.gsf' in f.lower()]
    fnames_pkl = [f for f in self.filenames if '.pkl' in f]
    fnames_txt = [f for f in self.filenames if '.txt' in f]

    if len(fnames_all + fnames_kmall + fnames_gsf) == 0:  # all new files have been removed
        self.det = {}
        clear_lasso_exclusions(self)
        self.show_data_chk.setChecked(False)
        self.fnames_scanned_params = []
        self.fnames_plotted_cov = []
        self.param_scanned = False

    if len(fnames_pkl) == 0:  # all archives have been removed
        self.det_archive = {}
        self.show_data_chk_arc.setChecked(False)

    if len(fnames_txt) == 0:  # all spec files have been removed
        self.spec = {}
        self.spec_chk.setChecked(False)

def add_plot_features(self, ax, is_archive=False):
    """Add angle lines, water depth lines, reference text, and specification lines to any axis"""
    # Remove prior overlay artists added by this helper so repeated calls (e.g.,
    # multi-pass plotting/export flows) do not duplicate labels/lines.
    overlay_gids = {
        'overlay_wd_line', 'overlay_wd_label',
        'overlay_angle_line', 'overlay_angle_label',
        'overlay_ref_text'
    }
    for artist in list(ax.lines) + list(ax.texts):
        try:
            if artist.get_gid() in overlay_gids:
                artist.remove()
        except Exception:
            pass
    
    # Place overlay labels at 95% of the line/plot extent (clamped to stay on-plot).
    label_frac = 0.95

    # Add water depth multiple lines if checked
    if self.n_wd_lines_gb.isChecked():  # plot WD lines if checked
        n_wd_lines_max = float(self.n_wd_lines_tb_max.text())
        n_wd_lines_int = float(self.n_wd_lines_tb_int.text())
        
        for ps in [-1, 1]:  # port and starboard
            for n in range(1, int(np.floor(n_wd_lines_max / n_wd_lines_int) + 1)):
                # plot WD lines (corrected calculation from original add_WD_lines)
                wd_line = ax.plot([0, ps * n * n_wd_lines_int * self.swath_ax_margin * self.z_max / 2],
                                  [0, self.swath_ax_margin * self.z_max], 'k', linewidth=1, clip_on=True)[0]
                wd_line.set_gid('overlay_wd_line')
                
                # add WD line labels (corrected from original add_WD_lines)
                x_mag = label_frac * n * n_wd_lines_int * self.z_max / 2  # set magnitude of text locations to 95% of line end
                y_mag = label_frac * self.z_max

                # keep text locations on the plot
                if x_mag > label_frac * self.x_max:
                    x_mag = label_frac * self.x_max
                    y_mag = 2 * x_mag / (n * n_wd_lines_int)  # scale y location with limited x location

                wd_label = ax.text(x_mag * ps, y_mag, str(n * n_wd_lines_int) + 'X',
                                   verticalalignment='center',
                                   horizontalalignment='center',
                                   bbox=dict(facecolor='white', edgecolor='none',
                                            alpha=0.6, pad=0.0),
                                   clip_on=True)
                wd_label.set_gid('overlay_wd_label')
    
    # Add swath angle lines if checked
    # DEBUG: ANGLE LINES VERSION CHECK: This is the NEW version with enhanced labeling
    if self.angle_lines_gb.isChecked():  # plot swath angle lines if checked
        angle_lines_max = float(self.angle_lines_tb_max.text())
        angle_lines_int = float(self.angle_lines_tb_int.text())
        
        for ps in [-1, 1]:  # port and starboard
            for angle in np.arange(angle_lines_int, angle_lines_max + angle_lines_int, angle_lines_int):
                # calculate line endpoints
                x_line_mag = self.swath_ax_margin * self.x_max
                y_line_mag = x_line_mag / np.tan(np.radians(angle))
                
                # Always plot the angle line (remove the filtering condition)
                angle_line = ax.plot([0, ps * x_line_mag], [0, y_line_mag], 'k', linewidth=1, clip_on=True)[0]
                angle_line.set_gid('overlay_angle_line')
                
                # Add angle line labels (restored from add_nominal_angle_lines)
                x_label_mag = label_frac * x_line_mag  # set magnitude of text locations to 95% of line end
                y_label_mag = label_frac * y_line_mag

                # keep text locations on the plot - improved logic to handle all angles
                if x_label_mag > label_frac * self.x_max:
                    x_label_mag = label_frac * self.x_max
                    y_label_mag = x_label_mag / np.tan(np.radians(angle))
                
                # Additional check to ensure y_label_mag doesn't exceed plot bounds
                if y_label_mag > label_frac * self.z_max:
                    y_label_mag = label_frac * self.z_max
                    x_label_mag = y_label_mag * np.tan(np.radians(angle))

                angle_label = ax.text(x_label_mag * ps, y_label_mag,
                                      str(int(angle)) + '\xb0',
                                      verticalalignment='center', horizontalalignment='center',
                                      bbox=dict(facecolor='white', edgecolor='none', alpha=0.6, pad=0.0),
                                      clip_on=True)
                angle_label.set_gid('overlay_angle_label')
    
    # Add reference/filter text if checked
    if self.show_ref_fil_chk.isChecked():
        # Create reference text similar to add_ref_filter_text function
        ref_str = 'Reference: ' + self.ref_cbox.currentText()
        depth_fil = ['None', self.min_depth_tb.text() + ' to ' + self.max_depth_tb.text() + ' m']
        depth_arc_fil = ['None', self.min_depth_arc_tb.text() + ' to ' + self.max_depth_arc_tb.text() + ' m']
        angle_fil = ['None', self.min_angle_tb.text() + ' to ' + self.max_angle_tb.text() + '\u00b0']
        bs_fil = ['None', ('+' if float(self.min_bs_tb.text()) > 0 else '') + self.min_bs_tb.text() + ' to ' +
                  ('+' if float(self.max_bs_tb.text()) > 0 else '') + self.max_bs_tb.text() + ' dB']
        speed_fil = ['None', self.min_speed_tb.text() + ' to ' + self.max_speed_tb.text() + ' kn']
        rtp_angle_fil = ['None', ('+' if float(self.rtp_angle_buffer_tb.text()) > 0 else '') + \
                         self.rtp_angle_buffer_tb.text() + '\u00b0']
        rtp_cov_fil = ['None', ('-' if float(self.rtp_cov_buffer_tb.text()) > 0 else '') + \
                       self.rtp_cov_buffer_tb.text() + ' m']
        fil_dict = {'Angle filter: ': angle_fil[self.angle_gb.isChecked()],
                    'Depth filter (new): ': depth_fil[self.depth_gb.isChecked()],
                    'Depth filter (archive): ': depth_arc_fil[self.depth_gb.isChecked()],
                    'Backscatter filter: ': bs_fil[self.bs_gb.isChecked()],
                    'Speed filter: ': speed_fil[self.speed_gb.isChecked()],
                    'Runtime angle buffer: ': rtp_angle_fil[self.rtp_angle_gb.isChecked()],
                    'Runtime coverage buffer: ': rtp_cov_fil[self.rtp_cov_gb.isChecked()]}

        for fil in fil_dict.keys():
            ref_str += '\n' + fil + fil_dict[fil]

        ref_str += '\nMax. point count: ' + str(int(self.n_points_max))
        ref_str += '\nDecimation factor: ' + "%.1f" % self.dec_fac
        
        ref_text = ax.text(0.02, 0.98, ref_str,
                           transform=ax.transAxes, fontsize=8,
                           verticalalignment='top',
                           bbox=dict(boxstyle='round', facecolor='white', alpha=0.8))
        ref_text.set_gid('overlay_ref_text')
    
    # Add specification lines if checked
    if self.spec_chk.isChecked():  # plot spec lines if checked
        if hasattr(self, 'spec_data') and self.spec_data is not None:
            # This should call the proper add_spec_lines function instead of trying to plot here
            # The specification lines are handled by the add_spec_lines function
            pass


def clear_lasso_exclusions(self):
    """Clear session lasso exclusions (swath data only)."""
    self.lasso_excluded_indices = set()
    self._lasso_exclude_history = []
    self._lasso_plot_y = None
    self._lasso_plot_z = None


def cache_lasso_plot_coords(self, y_all, z_all):
    """Cache pre-filter plot coordinates for lasso selection on swath data."""
    self._lasso_plot_y = np.asarray(y_all, dtype=float)
    self._lasso_plot_z = np.asarray(z_all, dtype=float)


def build_plot_coords_from_det(self, det):
    """Build y_all, z_all in the current depth reference frame from a detection dict."""
    try:
        y_all = det['y_port'] + det['y_stbd']
    except Exception:
        y_all = det['x_port'] + det['x_stbd']
    z_all = det['z_port'] + det['z_stbd']
    _dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())
    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]
    return y_all, z_all


def get_lasso_keep_idx(self, n_points, is_archive):
    """Return boolean keep-mask (True = keep). Lasso exclusions apply to swath data only."""
    if is_archive:
        return np.ones(n_points, dtype=bool)
    excluded = getattr(self, 'lasso_excluded_indices', None)
    if not excluded:
        return np.ones(n_points, dtype=bool)
    return np.array([i not in excluded for i in range(n_points)], dtype=bool)


def _runtime_limit_array(values):
    """Per-ping runtime limits as floats; non-numeric entries (e.g. 'NA') become NaN."""
    out = np.full(len(values), np.nan, dtype=float)
    for i, v in enumerate(values):
        try:
            out[i] = float(v)
        except (TypeError, ValueError):
            pass
    return out


def _runtime_cov_limits(values):
    """Runtime coverage limits (m) for port then stbd soundings; a missing limit is inf, which keeps the sounding."""
    lims = _runtime_limit_array(list(values) * 2)
    lims[np.isnan(lims)] = np.inf
    return lims


# Color of pings whose mode is missing or not in the color set for the plot
NA_COLOR = 'gray'


def _base_mode(mode):
    """Mode name without qualifiers, e.g., 'Very Deep (Manual)' --> 'Very Deep'."""
    return ' '.join(str(mode).split('(')[0].split()[:2])


def _ping_mode_color_set(self, modes):
    """Color set and legend title for the depth modes; EM2040 .all files store frequency in the ping mode field."""
    model = str(getattr(self, 'model_name', ''))
    if ('EM 2040' in model or 'EM2040' in model) and any('kHz' in str(mode) for mode in set(modes)):
        return ({'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold', 'NA': NA_COLOR},
                'Freq. (EM 2040, SIS 4)')
    return ({'Very Shallow': 'red', 'Shallow': 'darkorange', 'Medium': 'gold',
             'Deep': 'limegreen', 'Deeper': 'darkturquoise', 'Very Deep': 'blue',
             'Extra Deep': 'indigo', 'Extreme Deep': 'black', 'NA': NA_COLOR}, 'Depth Mode')


def _mode_color_indices(modes, c_set):
    """Index of each mode in c_set; modes not in c_set get the 'NA' index rather than another mode's color."""
    mode_to_index = {mode: idx for idx, mode in enumerate(c_set)}
    return [mode_to_index.get(mode, mode_to_index.get('NA', 0)) for mode in modes]


def _shown_modes(self, key):
    """Unique values of det[key] among the new and archive data that are switched on."""
    dets = []
    if getattr(self, 'det', None) and self.show_data_chk.isChecked():
        dets.append(self.det)
    if getattr(self, 'det_archive', None) and self.show_data_chk_arc.isChecked():
        dets.extend(self.det_archive.values())
    return {mode for det in dets for mode in det.get(key, [])}


def _mode_legend_handles(self, key, c_set):
    """Legend patches for c_set, listing 'NA' only when some plotted pings have that color."""
    modes = _shown_modes(self, key)
    if key == 'ping_mode':
        modes = {_base_mode(mode) for mode in modes}
    has_na = any(mode == 'NA' or mode not in c_set for mode in modes)
    return [patches.Patch(color=c, label=l) for l, c in c_set.items() if l != 'NA' or has_na]


def get_rtp_angle_filter_idx(self, det, angle_all, is_archive=False, print_updates=False):
    """Boolean mask keeping soundings within the runtime swath angle limits (+ user buffer).

    angle_all is port soundings then stbd soundings, Kongsberg convention (port +, stbd -).
    max_port_deg / max_stbd_deg are positive per-ping limits; a missing limit keeps the sounding.
    """
    n = len(angle_all)
    keep = np.ones(n, dtype=bool)
    if 'max_port_deg' not in det or 'max_stbd_deg' not in det:
        update_log(self, 'Runtime parameters for swath angle limits not available in ' +
                   ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                   'angles against user-defined limits during acquisition')
        return keep
    try:
        self.rtp_angle_buffer = float(self.rtp_angle_buffer_tb.text())
    except (TypeError, ValueError):
        update_log(self, 'Invalid runtime angle buffer; no runtime angle filter applied')
        return keep

    port_lim = _runtime_limit_array(list(det['max_port_deg']) * 2)
    stbd_lim = _runtime_limit_array(list(det['max_stbd_deg']) * 2)
    if port_lim.size != n or stbd_lim.size != n:
        update_log(self, 'Runtime angle limits do not match the number of soundings; no runtime angle filter applied')
        return keep

    angles = np.asarray(angle_all, dtype=float)
    with np.errstate(invalid='ignore'):
        keep_port = np.isnan(port_lim) | (angles <= port_lim + self.rtp_angle_buffer)
        keep_stbd = np.isnan(stbd_lim) | (angles >= -stbd_lim - self.rtp_angle_buffer)
    keep = keep_port & keep_stbd

    if print_updates:
        print('set(max_port_deg)=', set(det['max_port_deg']))
        print('set(max_stbd_deg)=', set(det['max_stbd_deg']))
        print('sum of rtp_angle_idx=', int(keep.sum()))
    return keep


def get_speed_filter_idx(self, det, n_points):
    """Boolean mask for optional Speed (knots) filter; length n_points (port+stbd)."""
    idx = np.ones(n_points, dtype=bool)
    if not getattr(self, 'speed_gb', None) or not self.speed_gb.isChecked():
        return idx
    try:
        lims = [float(self.min_speed_tb.text()), float(self.max_speed_tb.text())]
    except (TypeError, ValueError, AttributeError):
        return idx

    speed_ping = det.get('speed_kn') if isinstance(det, dict) else None
    n_ping = len(det.get('fname', [])) if isinstance(det, dict) and det.get('fname') is not None else 0
    if not speed_ping or n_ping == 0:
        return np.zeros(n_points, dtype=bool)

    c = np.asarray(list(speed_ping) + list(speed_ping), dtype=float)
    if c.size != n_points:
        if c.size > n_points:
            c = c[:n_points]
        else:
            padded = np.full(n_points, np.nan, dtype=float)
            padded[:c.size] = c
            c = padded
    return np.isfinite(c) & (c >= lims[0]) & (c <= lims[1])


def apply_lasso_exclusion_verts(self, verts):
    """Add soundings inside a lasso polygon to the session exclusion set. Returns count newly excluded."""
    if not verts or len(verts) < 3:
        return 0

    y_arr = getattr(self, '_lasso_plot_y', None)
    z_arr = getattr(self, '_lasso_plot_z', None)
    if y_arr is None or z_arr is None:
        if not getattr(self, 'det', None):
            return 0
        y_all, z_all = build_plot_coords_from_det(self, self.det)
        y_arr = np.asarray(y_all, dtype=float)
        z_arr = np.asarray(z_all, dtype=float)

    from matplotlib.path import Path
    inside = Path(verts).contains_points(np.column_stack([y_arr, z_arr]))
    new_indices = set(np.where(inside)[0])
    if not new_indices:
        return 0

    if not hasattr(self, 'lasso_excluded_indices'):
        self.lasso_excluded_indices = set()
    if not hasattr(self, '_lasso_exclude_history'):
        self._lasso_exclude_history = []

    before = set(self.lasso_excluded_indices)
    self._lasso_exclude_history.append(before)
    self.lasso_excluded_indices = before | new_indices
    return len(self.lasso_excluded_indices - before)


def undo_lasso_exclusion(self):
    """Undo the most recent lasso exclusion. Returns True if an undo was applied."""
    history = getattr(self, '_lasso_exclude_history', None)
    if not history:
        return False
    self.lasso_excluded_indices = history.pop()
    return True


def decimation_indices(n, dec_fac):
    """Evenly spaced indices keeping floor(n / dec_fac) of n points; dec_fac need not be a whole number."""
    if n <= 0:
        return np.arange(0)
    if not dec_fac or dec_fac <= 1:
        return np.arange(n)
    if not np.isfinite(dec_fac):
        return np.arange(0)
    n_keep = int(np.floor(n / dec_fac + 1e-9))
    return np.floor(np.arange(n_keep) * dec_fac).astype(int)


_OUTER_SOUNDING_DEPTH_BINS = 200  # depth bins used to find the outermost port/stbd soundings


def outer_sounding_indices(y, z, n_bins=_OUTER_SOUNDING_DEPTH_BINS):
    """Indices of the port-most (min y) and stbd-most (max y) sounding in each depth (z) bin."""
    y = np.asarray(y, dtype=float)
    z = np.asarray(z, dtype=float)
    ok = np.flatnonzero(np.isfinite(y) & np.isfinite(z))
    if ok.size == 0 or n_bins < 1:
        return np.arange(0)
    z_ok = z[ok]
    z_min, z_max = float(z_ok.min()), float(z_ok.max())
    if z_max > z_min:
        bins = np.minimum(((z_ok - z_min) / (z_max - z_min) * n_bins).astype(int), n_bins - 1)
    else:
        bins = np.zeros(ok.size, dtype=int)
    order = np.lexsort((y[ok], bins))  # by bin, then by y within each bin
    b_sorted = bins[order]
    first = np.flatnonzero(np.r_[True, b_sorted[1:] != b_sorted[:-1]])  # min y per bin
    last = np.flatnonzero(np.r_[b_sorted[1:] != b_sorted[:-1], True])  # max y per bin
    return np.unique(ok[order[np.r_[first, last]]])


def plot_decimation_indices(self, y_all, z_all):
    """Indices to plot after decimation by self.dec_fac (set by apply_plot_point_limit_settings).

    With 'Always keep outmost soundings' checked, the widest port/stbd soundings in each depth bin are kept
    and the rest of the point budget is filled by even decimation of the remaining soundings.
    """
    n = len(y_all)
    if n == 0 or not self.dec_fac or self.dec_fac <= 1:
        return np.arange(n)
    if not np.isfinite(self.dec_fac):
        return np.arange(0)
    n_target = int(np.floor(n / self.dec_fac + 1e-9))
    keep_outer = bool(getattr(self, 'keep_outer_soundings_chk', None) and self.keep_outer_soundings_chk.isChecked())
    if not keep_outer or n_target < 2:
        return decimation_indices(n, self.dec_fac)
    # envelope uses at most half the budget, leaving the rest for an even sample of the interior
    n_bins = min(_OUTER_SOUNDING_DEPTH_BINS, max(n_target // 4, 1))
    outer = outer_sounding_indices(y_all, z_all, n_bins)
    n_rest = n_target - outer.size
    rest = np.setdiff1d(np.arange(n), outer, assume_unique=True)
    if n_rest <= 0 or rest.size == 0:
        return outer
    rest = rest[decimation_indices(rest.size, rest.size / n_rest)]
    return np.union1d(outer, rest)


def decimate_values(values, idx):
    """values at idx, keeping numpy arrays as arrays and everything else as a list."""
    if isinstance(values, np.ndarray):
        return values[idx]
    return [values[i] for i in idx]


def apply_plot_point_limit_settings(self, n_points, is_archive=False, log_decimation=True):
    """Set n_points_max and dec_fac from the Limit plotted point count controls.

    When the groupbox is unchecked, all filtered soundings are plotted (no 50,000-point cap).
    """
    self.n_points = n_points
    limit_on = bool(getattr(self, 'pt_count_gb', None) and self.pt_count_gb.isChecked())
    if not limit_on:
        self.n_points_max = n_points if n_points else self.n_points_max_default
        self.dec_fac_default = 1.0
        self.dec_fac_user = 1.0
        self.dec_fac = 1.0
        if log_decimation and n_points > self.n_points_max_default:
            update_log(self, 'Large filtered sounding count (' + str(n_points) + ') may slow down plotting')
        return

    export_limit = getattr(self, 'export_point_limit', None)
    if export_limit is not None:  # saving/exporting plots: use the export cap
        self.n_points_max = float(export_limit)
    elif getattr(self, 'max_count_tb', None) and self.max_count_tb.text():
        self.n_points_max = float(self.max_count_tb.text())
    else:
        self.n_points_max = self.n_points_max_default

    if self.n_points_max == 0:
        if log_decimation:
            update_log(self, 'Max plotting sounding count set equal to zero')
        self.dec_fac_default = np.inf
    else:
        self.dec_fac_default = float(self.n_points / self.n_points_max) if self.n_points_max else 1.0

    user_fac = 1.0
    if getattr(self, 'dec_fac_tb', None) and self.dec_fac_tb.text():
        try:
            user_fac = float(self.dec_fac_tb.text())
        except (TypeError, ValueError):
            user_fac = 1.0
    self.dec_fac_user = max(user_fac, 1)
    self.dec_fac = max(self.dec_fac_default, self.dec_fac_user)

    if not log_decimation:
        return
    if self.dec_fac_default > self.dec_fac_user:
        update_log(self, 'Decimating' + (' archive' if is_archive else '') +
                   ' data by factor of ' + "%.1f" % self.dec_fac +
                   ' to keep plotted point count under ' + "%.0f" % self.n_points_max)
    elif self.dec_fac_user > self.dec_fac_default and self.dec_fac_user > 1:
        update_log(self, 'Decimating' + (' archive' if is_archive else '') +
                   ' data by factor of ' + "%.1f" % self.dec_fac +
                   ' per user input')


def plot_coverage(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict; return the number of points plotted after filtering
    # tic = process_time()
    # Debug print removed
    # consolidate data from port and stbd sides for plotting
    try:
        y_all = det['y_port'] + det['y_stbd']  # acrosstrack distance from TX array (.all) or origin (.kmall)

    except:
        print('***EXCEPTION: y_port or y_stbd not found; treating this like an older archive format (x_port / x_stbd)')
        y_all = det['x_port'] + det['x_stbd']  # older archives stored acrosstrack distance as x, not y
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])
        # print('retrieved/set acrosstrack "y" values from archive detection dict "x" keys with old naming convention')

    z_all = det['z_port'] + det['z_stbd']  # depth from TX array (.all) or origin (.kmall)
    bs_all = det['bs_port'] + det['bs_stbd']  # reported backscatter amplitude
    fname_all = det['fname'] + det['fname']

    if self.verbose_logging:
        print('len z_all, bs_all, and fname_all at start of plot_coverage = ', len(z_all), len(bs_all), len(fname_all))

    # calculate simplified swath angle from raw Z, Y data to use for angle filtering and comparison to runtime limits
    # Kongsberg angle convention is right-hand-rule about +X axis (fwd), so port angles are + and stbd are -
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()  # multiply by -1 for Kongsberg convention

    # warn user if detection dict does not have all required offsets for depth reference adjustment (e.g., old archives)
    if (not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]) and
            self.ref_cbox.currentText().lower() != 'raw data'):
            update_log(self, 'Warning: ' + det_name + ' does not include all fields required for depth reference '
                                                      'adjustment (e.g., possibly an old archive format); no depth '
                                                      'reference adjustment will be made')

    # get file-specific, ping-wise adjustments to bring Z and Y into desired reference frame
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())

    # print('dz_ping has len', len(dz_ping))
    # print('got dy_ping=', dy_ping)
    # print('got dz_ping=', dz_ping)
    # print('first 20 of xline[z]=', z_all[0:20])
    # print('first 20 of dz =', dz_ping[0:20])
    # print('got dy_ping=', dy_ping)
    # print('got dz_ping=', dz_ping)
    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)

    if not is_archive:
        cache_lasso_plot_coords(self, y_all, z_all)

    if print_updates:
        for i in range(len(angle_all)):
            if any(np.isnan([angle_all[i], bs_all[i]])):
                print('NAN in (i,y,z,angle,BS):',
                      i, y_all[i], z_all[i], angle_all[i], bs_all[i])

    # after updating axis limits, simply return w/o plotting if toggle for this data type (current/archive) is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from plotter because the toggle for this data type is unchecked')
        return 0

    # set up indices for optional masking on angle, depth, bs; all idx true until fail optional filter settings
    # all soundings masked for nans (e.g., occasional nans in EX0908 data)
    idx_shape = np.shape(np.asarray(z_all))
    angle_idx = np.ones(idx_shape)
    depth_idx = np.ones(idx_shape)
    width_idx = np.ones(idx_shape)
    bs_idx = np.ones(idx_shape)
    rtp_angle_idx = np.ones(idx_shape)  # idx of angles that fall within the runtime params for RX beam angles
    rtp_cov_idx = np.ones(idx_shape)  # idx of soundings that fall within the runtime params for max coverage
    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))  # idx true for NON-NAN soundings

    if print_updates:
        print('number of nans found in y_all and z_all=', np.sum(np.logical_not(real_idx)))
        # print('len of xall before filtering:', len(y_all))

    if self.angle_gb.isChecked():  # get idx satisfying current swath angle filter based on depth/acrosstrack angle
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    if self.depth_gb.isChecked():  # get idx satisfying current depth filter
        lims = [float(self.min_depth_tb.text()), float(self.max_depth_tb.text())]
        if is_archive:
            lims = [float(self.min_depth_arc_tb.text()), float(self.max_depth_arc_tb.text())]

        depth_idx = np.logical_and(np.asarray(z_all) >= lims[0], np.asarray(z_all) <= lims[1])

    if hasattr(self, 'width_gb') and self.width_gb.isChecked():  # get idx satisfying current width filter
        lims = [float(self.min_width_tb.text()), float(self.max_width_tb.text())]
        if is_archive and hasattr(self, 'min_width_arc_tb'):
            lims = [float(self.min_width_arc_tb.text()), float(self.max_width_arc_tb.text())]
        width_idx = np.logical_and(np.abs(np.asarray(y_all)) >= lims[0], np.abs(np.asarray(y_all)) <= lims[1])

    if self.bs_gb.isChecked():  # get idx satisfying current backscatter filter; BS in 0.1 dB, multiply lims by 10
        # lims = [10 * float(self.min_bs_tb.text()), 10 * float(self.max_bs_tb.text())]
        lims = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]  # parsed BS is converted to dB
        bs_idx = np.logical_and(np.asarray(bs_all) >= lims[0], np.asarray(bs_all) <= lims[1])

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())

        try:  # try to compare coverage to runtime param limits (port neg., stbd pos. per Kongsberg convention)
            if 'max_port_m' in det and 'max_stbd_m' in det:  # compare coverage to runtime params if available
                # coverage buffer is negative; more negative, more aggressive filtering
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)

                if print_updates:
                    print('set(max_port_m)=', set(det['max_port_m']))
                    print('set(max_stbd_m)=', set(det['max_stbd_m']))
                    print('sum of rtp_cov_idx=', sum(rtp_cov_idx))

            else:
                update_log(self, 'Runtime parameters for swath coverage limits not available in ' +
                           ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                           'coverage against user-defined limits during acquisition')

        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, width_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # Update x and z max for axis resizing.
    # If Angle/Depth/Backscatter filters are enabled and custom plot limits are OFF,
    # scale to the filtered dataset bounds to avoid using unfiltered extremes.
    try:
        primary_filters_active = self.angle_gb.isChecked() or self.depth_gb.isChecked() or self.bs_gb.isChecked() or \
                                 (getattr(self, 'speed_gb', None) and self.speed_gb.isChecked())
    except Exception:
        primary_filters_active = False

    # Use filtered data bounds when any primary filter is on (custom limits can still override in update_plot_limits).
    if primary_filters_active:
        y_f = np.asarray(y_all)[filter_idx]
        z_f = np.asarray(z_all)[filter_idx]
        if y_f.size and z_f.size:
            self.x_max = max([self.x_max, np.nanmax(np.abs(y_f))])
            self.z_max = max([self.z_max, np.nanmax(z_f)])
        # else: leave self.x_max/self.z_max unchanged (e.g. keep 0 from clear_plot if no points pass)
    else:
        y_arr = np.asarray(y_all)
        z_arr = np.asarray(z_all)
        if y_arr.size and z_arr.size:
            self.x_max = max([self.x_max, np.nanmax(np.abs(y_arr))])
            self.z_max = max([self.z_max, np.nanmax(z_arr)])

    # get color mode and set up color maps and legend
    cmode = [self.cmode, self.cmode_arc][is_archive]  # get user selected color mode for local use
    # For the swath plot, 'color_by_type' means 'depth'
    if cmode == 'color_by_type':
        cmode = 'depth'

    print('cmode after first assignment is', cmode)

    # set the color map, initialize color limits and set for legend/colorbars (will apply to last det data plotted)
    self.cmap = 'rainbow'
    self.clim = []
    self.cset = []
    self.legend_label = ''
    self.last_cmode = cmode  # reset every plot call; last (top) plot updates for add_legend and update_color_limits

    # print('before getting c_all, len of z_all, y_all, bs_all =', len(z_all), len(y_all), len(bs_all))

    # set color maps based on combobox selection after filtering data
    if cmode == 'depth':
        c_all = z_all  # set color range to depth range
        print('cmode is depth, len c_all=', len(c_all))

        # Check if we should use filter range for color scaling
        print(f'DEBUG: Color scaling option: "{self.clim_cbox.currentText()}"')
        if self.clim_cbox.currentText() == 'Filtered data':
            print('DEBUG: Using Filtered data option for depth color scaling')
            # Use depth filter limits for color scaling
            z_lims_new = [float(self.min_depth_tb.text()), float(self.max_depth_tb.text())] * \
                         int(cmode == 'depth' and self.show_data_chk.isChecked())
            z_lims_arc = [float(self.min_depth_arc_tb.text()), float(self.max_depth_arc_tb.text())] * \
                         int(cmode == 'depth' and self.show_data_chk_arc.isChecked())
            z_lims_checked = z_lims_new + z_lims_arc
            print(f'DEBUG: Depth filter limits - new: {z_lims_new}, archive: {z_lims_arc}, combined: {z_lims_checked}')
            print(f'DEBUG: cmode={cmode}, show_data_chk={self.show_data_chk.isChecked()}, cmode_arc={self.cmode_arc}, show_data_chk_arc={self.show_data_chk_arc.isChecked()}')
            if z_lims_checked:  # only apply if we have valid filter limits
                self.clim = [min(z_lims_checked), max(z_lims_checked)]
                print(f'DEBUG: Using depth filter range for color scaling: {self.clim}')
            else:
                print('DEBUG: No valid filter limits, falling back to data range')
                # Fallback to data range if no valid filter limits
                if len(c_all) > 0:
                    self.clim = [min(c_all), max(c_all)]
                else:
                    self.clim = deepcopy(self.last_depth_clim)
        elif self.clim_cbox.currentText() == 'Custom Plot':
            print('DEBUG: Using Custom Plot option for depth color scaling')
            # Use min and max values from Depth groupbox in Use custom plot limits
            if hasattr(self, 'min_z_tb') and hasattr(self, 'max_z_tb'):
                try:
                    min_val = float(self.min_z_tb.text()) if self.min_z_tb.text() else 0.0
                    max_val = float(self.max_z_tb.text()) if self.max_z_tb.text() else _custom_plot_max_depth(self)
                    self.clim = [min_val, max_val]
                    print(f'DEBUG: Using Custom Plot range for color scaling: {self.clim}')
                except ValueError:
                    print('DEBUG: Invalid Custom Plot values, falling back to data range')
                    if len(c_all) > 0:
                        self.clim = [min(c_all), max(c_all)]
                    else:
                        self.clim = deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))
            else:
                print('DEBUG: Custom Plot text boxes not found, falling back to data range')
                if len(c_all) > 0:
                    self.clim = [min(c_all), max(c_all)]
                else:
                    self.clim = deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))
        else:
            print(f'DEBUG: Using {self.clim_cbox.currentText()} option for depth color scaling')
            # Use actual data range for color scaling
            if len(c_all) > 0:  # if there is at least one sounding, set clim and store for future reference
                self.clim = [min(c_all), max(c_all)]
                self.last_depth_clim = deepcopy(self.clim)
                print(f'DEBUG: Using data range for color scaling: {self.clim}')
            else:  # use last known depth clim to avoid errors in scatter
                self.clim = deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))
                print(f'DEBUG: Using last known depth clim for color scaling: {self.clim}')
            
        # --- Robust fallback: ensure self.clim is always valid ---
        if not self.clim or len(self.clim) < 2 or self.clim[0] == self.clim[1]:
            print('WARNING: self.clim was empty/invalid, setting fallback [0, 1000]')
            self.clim = [0, 1000]
   # --------------------------------------------------------

        self.cmap = self.cmap + '_r'  # reverse the color map so shallow is red, deep is blue
        self.legend_label = 'Depth (m)'

    elif cmode == 'backscatter':
        c_all = _bs_color_values(bs_all)
        print('cmode is backscatter, len c_all=', len(c_all))
        # print('c_all =', c_all)
        self.clim = [-50, -10]

        # use backscatter filter limits for color limits
        if self.bs_gb.isChecked() and self.clim_cbox.currentText() == 'Filtered data':
            self.clim = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]

        self.legend_label = 'Reported Backscatter (dB)'

    elif np.isin(cmode, ['ping_mode', 'pulse_form', 'swath_mode', 'frequency']):
        # modes are listed per ping; append ping-wise setting to correspond with y_all, z_all, angle_all, bs_all
        mode_all = det[cmode] + det[cmode]
        # mode_all = np.asarray(mode_all)[filter_idx].tolist()  # filter mode_all as applied for z, x, bs, angle, etc.
        print('heading into cmode selection with mode_all=', mode_all)

        if cmode == 'ping_mode':  # define dict of depth modes (based on EM dg format 01/2020) and colors

            print('cmode = ping mode and self.model_name is', self.model_name)

            c_set = {'Very Shallow': 'red', 'Shallow': 'darkorange', 'Medium': 'gold',
                     'Deep': 'limegreen', 'Deeper': 'darkturquoise', 'Very Deep': 'blue',
                     'Extra Deep': 'indigo', 'Extreme Deep': 'black'}
            self.legend_label = 'Depth Mode'

            # EM2040 .all files store frequency mode in the ping mode field; replace color set accordingly
            print('ahead of special EM2040 ping mode c_set:')
            print('self.model_name =', self.model_name)
            print('set(mode_all) =', [mode for mode in set(mode_all)])
            # Check for exact EM2040 model and frequency data in ping mode field
            if (('EM 2040' in self.model_name or 'EM2040' in self.model_name) and 
                any([mode.find('kHz') > -1 for mode in set(mode_all)])):
                print('***using frequency info for ping mode***')
                c_set = {'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold'}
                self.legend_label = 'Freq. (EM 2040, SIS 4)'
                update_log(self, 'Depth mode color scale set to frequency mode (EM 2040, SIS 4 format)')

        elif cmode == 'pulse_form':  # define dict of pulse forms and colors
            c_set = {'CW': 'red', 'Mixed': 'limegreen', 'FM': 'blue'}  # set of pulse forms
            self.legend_label = 'Pulse Form'

        elif cmode == 'swath_mode':  # define dict of swath modes and colors
            # Dual Swath is parsed as Fixed or Dynamic but generalized here
            # c_set = {'Single Swath': 'red', 'Dual Swath (Fixed)': 'limegreen', 'Dual Swath (Dynamic)': 'blue'}
            c_set = {
                "Single Swath": "red",  # red
                "Dual Swath": "#blue",    # blue
                "Dual Swath (Dynamic)": "#2ca02c",  # green (add this line!)
                # ... add any other variants you see in your data ...
            }
            #c_set = {'Single Swath': 'red', 'Dual Swath': 'blue'}
            self.legend_label = 'Swath Mode'

        elif cmode == 'frequency':  # define dict of frequencies
            c_set = {'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold',
                     '70-100 kHz': 'limegreen', '40-100 kHz': 'darkturquoise', '40-70 kHz': 'blue',
                     '30 kHz': 'indigo', '12 kHz': 'black', 'NA': NA_COLOR}
            self.legend_label = 'Frequency'

        # get integer corresponding to mode of each detection; as long as c_set is consistent, this should keep
        # color coding consistent for easier comparison of plots across datasets with different modes present
        # some modes incl. parentheses as parsed, e.g., 'Dual Swath (Dynamic)' and 'Dual Swath (Fixed)'; entries are
        # split/stripped in mode_all to the 'base' mode, e.g., 'Dual Swath' for comparison to simpler c_set dict
        mode_all_base = [m.split('(')[0].strip() for m in mode_all]

        print('c_set =', c_set)
        print('mode all base = ', mode_all_base)

        c_all = [c_set[mb] for mb in mode_all_base]
        # print('colr mode is ping, pulse, or swath --> len of new c_all is', len(c_all))
        # print('c_all= at time of assignment=', c_all)
        self.clim = [0, len(c_set.keys()) - 1]  # set up limits based on total number of modes for this cmode
        self.cset = c_set  # store c_set for use in legend labels

    else:  # cmode is a solid color
        c_all = np.ones_like(y_all)  # make a placeholder c_all for downsampling process

    # add clim from this dataset to clim_all_data for reference if color modes are same for new and archive data
    if cmode != 'solid_color':
        # print('** after filtering, just updated clim_all_data from', self.clim_all_data)
        if self.cmode == self.cmode_arc:
            self.clim_all_data += self.clim
            if self.clim_all_data:  # Check if list is not empty before calling min/max
                self.clim = [min(self.clim_all_data), max(self.clim_all_data)]
    # print('to', self.clim_all_data)
    # print('and updated min/max to self.clim=', self.clim)

    # store the unfiltered, undecimated, unsorted color data for use by plot_data_rate
    if is_archive:
        self.c_all_data_rate_arc = deepcopy(c_all)
    else:
        self.c_all_data_rate = deepcopy(c_all)

    # print('before applying filters, len of c_all is', len(c_all))

    # filter the data after storing the color data for plot_data_rate
    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    angle_all = np.asarray(angle_all)[filter_idx].tolist()
    bs_all = np.asarray(bs_all)[filter_idx].tolist()
    c_all = np.asarray(c_all)[filter_idx].tolist()  # FAILS WHEN FILTERING AND COLORING BY PING PULSE OR SWATH MODE

    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if print_updates:
        print('AFTER APPLYING IDX: len y_all, z_all, angle_all, bs_all, c_all=',
              len(y_all), len(z_all), len(angle_all), len(bs_all), len(c_all))

    # Store the filtered length and hash before decimation for cache validation
    n_points_filtered_before_decimation = len(y_all)
    data_hash_before_decimation = hash(tuple(y_all[:100]) if len(y_all) > 100 else tuple(y_all))
    
    # Check if we can use cached decimated data (only for visual parameter changes)
    cache_key = None
    use_cached_data = False
    if hasattr(self, '_generate_plot_cache_key') and hasattr(self, 'decimation_cache'):
        cache_key_base = self._generate_plot_cache_key(is_archive=is_archive)
        # Add cmode to cache key since different color modes produce different c_all arrays
        cache_key = f"{cache_key_base}|cmode:{cmode}"
        
        # Check if we have cached data for this key
        if cache_key in self.decimation_cache:
            cached = self.decimation_cache[cache_key]
            # Verify the cache is still valid (data hasn't changed)
            # Check if filtered data length matches (quick check)
            # n_points_filtered in cache is the length BEFORE decimation
            if cached.get('n_points_filtered') == n_points_filtered_before_decimation:
                # More thorough check: compare hash of first 100 points of filtered data
                if cached.get('data_hash') == data_hash_before_decimation:
                    use_cached_data = True
                    if print_updates:
                        print(f'Using cached decimated data (saved processing time)')
    
    if not use_cached_data:
        apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)

        # print('before decimation, c_all=', c_all)

        if self.dec_fac > 1:  # exact (non-integer) decimation factor
            idx_new = plot_decimation_indices(self, y_all, z_all)
            y_all = decimate_values(y_all, idx_new)
            z_all = decimate_values(z_all, idx_new)
            c_all = decimate_values(c_all, idx_new)
            if len(self.fnames_all) == self.n_points:  # keep hover filenames aligned with plotted points
                self.fnames_all = decimate_values(self.fnames_all, idx_new)

        self.n_points = len(y_all)
        
        # Cache the decimated data for future use (when only visual params change)
        if cache_key is not None and hasattr(self, 'decimation_cache'):
            # Use the hash we calculated before decimation
            self.decimation_cache[cache_key] = {
                'y_all': y_all.copy() if isinstance(y_all, list) else list(y_all),
                'z_all': z_all.copy() if isinstance(z_all, list) else list(z_all),
                'c_all': c_all.copy() if isinstance(c_all, list) else list(c_all),
                'fnames_all': self.fnames_all.copy() if isinstance(self.fnames_all, list) else list(self.fnames_all),
                'n_points': self.n_points,
                'n_points_filtered': n_points_filtered_before_decimation,  # Store the pre-decimation length
                'data_hash': data_hash_before_decimation,  # Use the hash calculated before decimation
                'dec_fac': self.dec_fac
            }
            if print_updates:
                print(f'Cached decimated data for cmode: {cmode}')
    else:
        # Use cached decimated data
        cached = self.decimation_cache[cache_key]
        y_all = cached['y_all'].copy() if hasattr(cached['y_all'], 'copy') else list(cached['y_all'])
        z_all = cached['z_all'].copy() if hasattr(cached['z_all'], 'copy') else list(cached['z_all'])
        c_all = cached['c_all'].copy() if hasattr(cached['c_all'], 'copy') else list(cached['c_all'])
        self.fnames_all = cached['fnames_all'].copy() if hasattr(cached['fnames_all'], 'copy') else list(cached['fnames_all'])
        self.n_points = cached['n_points']
        if print_updates:
            print(f'Using cached data: {self.n_points} points (saved processing time)')
        # So we'll need to recalculate c_all from the original filtered data
        # Actually, we can't easily do this without caching the pre-decimation c_all too
        # For now, let's just recalculate c_all - it's still much faster than recalculating everything
        if print_updates:
            print(f'Using cached xyz data: {self.n_points} points (saved decimation time)')
        
        # Recalculate c_all for the decimated points based on current cmode
        # This requires going back to the original filtered data, which we don't have cached
        # So we'll need to recalculate c_all from scratch, but at least we saved the decimation step
        # Actually, this is getting complex. Let's cache c_all separately per cmode instead.

    print('self n_points = ', self.n_points)

    # plot y_all vs z_all using colormap c_all
    if cmode == 'solid_color':  # plot solid color if selected
        # get new or archive solid color, convert c_all to array to avoid warning
        c_all = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
        c_all = np.tile(np.asarray(c_all), (len(y_all), 1))

        # print('cmode is solid color, lengths are', len(y_all), len(z_all), len(c_all))
        local_label = ('Archive data' if is_archive else 'New data')
        solid_handle = self.swath_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                            marker='o', alpha=self.pt_alpha, linewidths=0,
                                            label=local_label)
        self.swath_canvas.draw()
        self.legend_handles_solid.append(solid_handle)  # store solid color handle

    else:  # plot other color scheme, specify vmin and vmax from color range

        print('cmode is', cmode)

        if cmode in ['ping_mode', 'swath_mode', 'pulse_form', 'frequency']:  # generate patches for legend with modes
            self.legend_handles = [patches.Patch(color=c, label=l) for l, c in self.cset.items()]

        if self.clim_cbox.currentText() == 'Filtered data':  # update clim from filters applied in active color mode
            update_log(self, 'Updating color scale to cover applied filter limits')

            if self.bs_gb.isChecked() and cmode == 'backscatter':  # use enabled bs filter limits for color limits
                self.clim = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]

            self.clim_all_data += self.clim  # update clim_all_data in case same color mode is applied to both

        elif self.clim_cbox.currentText() == 'Fixed limits':  # update color limits from user entries
            self.clim = [float(self.min_clim_tb.text()), float(self.max_clim_tb.text())]
        elif self.clim_cbox.currentText() == 'Custom Plot':  # update color limits from Depth groupbox in custom plot limits
            if hasattr(self, 'min_z_tb') and hasattr(self, 'max_z_tb'):
                try:
                    min_val = float(self.min_z_tb.text()) if self.min_z_tb.text() else 0.0
                    max_val = float(self.max_z_tb.text()) if self.max_z_tb.text() else _custom_plot_max_depth(self)
                    self.clim = [min_val, max_val]
                except ValueError:
                    # Fallback to existing clim if values are invalid
                    pass

        # same color mode for new and archive: use clim_all_data
        elif self.cmode == self.cmode_arc and self.show_data_chk.isChecked() and self.show_data_chk_arc.isChecked():
            # new and archive data showing with same color mode; scale clim to all data (ignore filters for clim)
            update_log(self, 'Updating color scale to cover new and archive datasets with same color mode')
            if self.clim_all_data:  # Check if list is not empty before calling min/max
                self.clim = [min(self.clim_all_data), max(self.clim_all_data)]

        # after all filtering and color updates, finally plot the data
        print('now calling scatter with self.clim=', self.clim)
        # Check if clim has valid values, otherwise use defaults
        if len(self.clim) >= 2:
            vmin_val = self.clim[0]
            vmax_val = self.clim[1]
        else:
            # Use default values if clim is not properly set
            vmin_val = min(c_all) if c_all else 0
            vmax_val = max(c_all) if c_all else 1
            print(f'Using default clim values: vmin={vmin_val}, vmax={vmax_val}')

        self.h_swath = self.swath_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                             marker='o', alpha=self.pt_alpha, linewidths=0,
                                             vmin=vmin_val, vmax=vmax_val, cmap=self.cmap)

    # save filtered coverage data for processing to export trend for Gap Filler
    if is_archive:
        self.y_all_arc = y_all
        self.z_all_arc = z_all
    else:
        self.y_all = y_all
        self.z_all = z_all

    if hasattr(self, 'show_coverage_trend_chk') and self.show_coverage_trend_chk.isChecked():
        print('calling calc_coverage_trend from plot_coverage')
        calc_coverage_trend(self, z_all, y_all, is_archive)

    return len(z_all)


def validate_filter_text(self):
    # validate user inputs before trying to apply filters and refresh plot
    valid_filters = True
    filter_groups = [
        (getattr(self, 'angle_gb', None), [self.min_angle_tb, self.max_angle_tb]),
        (getattr(self, 'depth_gb', None), [self.min_depth_tb, self.max_depth_tb,
                                           self.min_depth_arc_tb, self.max_depth_arc_tb]),
        (getattr(self, 'width_gb', None), [self.min_width_tb, self.max_width_tb,
                                            self.min_width_arc_tb, self.max_width_arc_tb]),
        (getattr(self, 'bs_gb', None), [self.min_bs_tb, self.max_bs_tb]),
        (getattr(self, 'speed_gb', None), [self.min_speed_tb, self.max_speed_tb]),
        (getattr(self, 'rtp_angle_gb', None), [self.rtp_angle_buffer_tb]),
        (getattr(self, 'rtp_cov_gb', None), [self.rtp_cov_buffer_tb]),
    ]

    for gb, tb_list in filter_groups:
        if gb is not None and not gb.isChecked():
            continue
        for tb in tb_list:
            try:
                float(tb.text())
                tb.setProperty('filter_invalid', False)
            except (TypeError, ValueError):
                tb.setProperty('filter_invalid', True)
                tb.setStyleSheet('background-color: #4a4020; color: #e8d080; border: 1px solid #a08030;')
                valid_filters = False

    # Re-apply filter widget styling to ensure correct colors after validation
    if hasattr(self, 'update_filter_widget_styling'):
        self.update_filter_widget_styling()

    # print('\nvalid_filters=', valid_filters)

    return valid_filters


def add_ref_filter_text(self):
    # add text for depth ref and filters applied
    ref_str = 'Reference: ' + self.ref_cbox.currentText()
    depth_fil = ['None', self.min_depth_tb.text() + ' to ' + self.max_depth_tb.text() + ' m']
    depth_arc_fil = ['None', self.min_depth_arc_tb.text() + ' to ' + self.max_depth_arc_tb.text() + ' m']
    angle_fil = ['None', self.min_angle_tb.text() + ' to ' + self.max_angle_tb.text() + '\u00b0']
    bs_fil = ['None', ('+' if float(self.min_bs_tb.text()) > 0 else '') + self.min_bs_tb.text() + ' to ' +
              ('+' if float(self.max_bs_tb.text()) > 0 else '') + self.max_bs_tb.text() + ' dB']
    speed_fil = ['None', self.min_speed_tb.text() + ' to ' + self.max_speed_tb.text() + ' kn']
    rtp_angle_fil = ['None', ('+' if float(self.rtp_angle_buffer_tb.text()) > 0 else '') + \
                     self.rtp_angle_buffer_tb.text() + '\u00b0']  # user limit +/- buffer
    rtp_cov_fil = ['None', ('-' if float(self.rtp_cov_buffer_tb.text()) > 0 else '') + \
                   self.rtp_cov_buffer_tb.text() + ' m']  # user limit - buffer
    fil_dict = {'Angle filter: ': angle_fil[self.angle_gb.isChecked()],
                'Depth filter (new): ': depth_fil[self.depth_gb.isChecked()],
                'Depth filter (archive): ': depth_arc_fil[self.depth_gb.isChecked()],
                'Backscatter filter: ': bs_fil[self.bs_gb.isChecked()],
                'Speed filter: ': speed_fil[self.speed_gb.isChecked()],
                'Runtime angle buffer: ': rtp_angle_fil[self.rtp_angle_gb.isChecked()],
                'Runtime coverage buffer: ': rtp_cov_fil[self.rtp_cov_gb.isChecked()]}

    for fil in fil_dict.keys():
        ref_str += '\n' + fil + fil_dict[fil]

    ref_str += '\nMax. point count: ' + str(int(self.n_points_max))
    ref_str += '\nDecimation factor: ' + "%.1f" % self.dec_fac

    if self.show_ref_fil_chk.isChecked():
        self.swath_ax.text(0.02, 0.98, ref_str,
                           # 'Ref: ' + self.ref_cbox.currentText(),
                           ha='left', va='top', fontsize=8, transform=self.swath_ax.transAxes,
                           bbox=dict(facecolor='white', edgecolor=None, linewidth=0, alpha=1))


def _coverage_parse_basename(path):
    return os.path.basename(normalize_stored_path(path))


def _mark_loaded_sources_coverage_processed(self):
    """Treat currently loaded raw sources as coverage-processed until new files are added."""
    if not hasattr(self, 'fnames_plotted_cov') or self.fnames_plotted_cov is None:
        self.fnames_plotted_cov = []
    processed = {_coverage_parse_basename(f) for f in self.fnames_plotted_cov} | swath_pkl_loaded_sources(self)
    exts = tuple(raw_swath_extensions())
    for path in getattr(self, 'filenames', []) or []:
        if not path or not str(path).strip() or not str(path).lower().endswith(exts):
            continue
        name = _coverage_parse_basename(path)
        if name not in processed:
            self.fnames_plotted_cov.append(name)
            processed.add(name)


def _kmall_parsed_xyz_has_detection_method(data):
    """True if KMALL XYZ pings include detectionMethod aligned with detectionType."""
    for ping in (data or {}).get('XYZ') or []:
        types = ping.get('detectionType')
        methods = ping.get('detectionMethod')
        if _has_values(types) and methods is not None and len(methods) == len(types):
            return True
    return False


def _snapshot_coverage_parse_options(host):
    """Read GUI options on the main thread before background parsing."""
    use_pickle_chk = getattr(host, 'use_pickle_files_chk', None)
    extract_timing_chk = getattr(host, 'extract_timing_chk', None)
    return {
        'use_pickle': bool(use_pickle_chk and use_pickle_chk.isChecked()),
        'extract_timing': bool(extract_timing_chk and extract_timing_chk.isChecked()),
        'save_index_file': save_index_file_enabled(host),
        'index_dir': kmall_index_dir(host),
        'print_updates': bool(getattr(host, 'print_updates', False)),
    }


def _reconcile_processed_file_tracking(self):
    """Keep processed-file tracking consistent with actual detection data."""
    det_fnames = set()
    try:
        det_fnames = {_coverage_parse_basename(f) for f in self.det.get('fname', [])}
    except (TypeError, AttributeError):
        det_fnames = set()

    if not det_fnames:
        if self.fnames_plotted_cov or self.fnames_scanned_params:
            update_log(
                self,
                'Clearing stale processed-file tracking (no soundings in detection dictionary).'
            )
        self.fnames_plotted_cov = []
        self.fnames_scanned_params = []
        return

    def _still_in_det(name):
        return _coverage_parse_basename(name) in det_fnames

    plotted_before = len(self.fnames_plotted_cov)
    scanned_before = len(self.fnames_scanned_params)
    self.fnames_plotted_cov = [f for f in self.fnames_plotted_cov if _still_in_det(f)]
    self.fnames_scanned_params = [f for f in self.fnames_scanned_params if _still_in_det(f)]
    removed = (plotted_before - len(self.fnames_plotted_cov) +
               scanned_before - len(self.fnames_scanned_params))
    if removed:
        update_log(self, f'Removed {removed} stale processed-file tracking entries.')


class CoverageParseWorker(QThread):
    """Parse raw .all/.kmall files off the GUI thread."""
    progress = pyqtSignal(int, str)
    log_message = pyqtSignal(str)
    finished_parse = pyqtSignal(dict)

    def __init__(self, host, fnames_new, params_only, parse_options):
        super().__init__()
        self.host = host
        self.fnames_new = fnames_new
        self.params_only = params_only
        self.parse_options = parse_options
        self.parse_result = {
            'data_new': {},
            'skm_time': {},
            'i': 0,
            'f': -1,
            'kmall_paths_attempted': [],
            'cancelled': False,
            'scanned_fnames': [],
            'plotted_fnames': [],
            'parse_errors': [],
            'error': 'Parse worker did not finish',
        }

    def run(self):
        reset_cancel()
        try:
            result = _run_coverage_file_parse(
                self.host,
                self.fnames_new,
                self.params_only,
                self.parse_options,
                progress_callback=lambda value, text: self.progress.emit(
                    value, '' if text is None else text
                ),
                log_callback=lambda message: self.log_message.emit(message),
            )
        except Exception as exc:
            result = {
                'data_new': {},
                'skm_time': {},
                'i': 0,
                'f': -1,
                'kmall_paths_attempted': [],
                'cancelled': is_cancelled(),
                'scanned_fnames': [],
                'plotted_fnames': [],
                'parse_errors': [],
                'error': str(exc),
            }
        self.parse_result = result


def _coverage_parse_log(host, message):
    if hasattr(host, 'log_info'):
        host.log_info(message)
    else:
        update_log(host, message)


def _run_coverage_file_parse(host, fnames_new, params_only, parse_options,
                             progress_callback=None, log_callback=None):
    """Parse raw files and return parsed data without touching Qt widgets."""
    parse_options = parse_options or {}

    def emit_log(message):
        if log_callback:
            log_callback(message)

    def emit_progress(value, text=None):
        if progress_callback:
            progress_callback(value, text)
        return is_cancelled()

    num_new_files = len(fnames_new)
    data_new = {}
    skm_time = {}
    kmall_paths_attempted = []
    scanned_fnames = []
    plotted_fnames = []
    parse_errors = []
    i = 0
    f = -1
    wc_files_found = 0
    use_pickle = parse_options.get('use_pickle', False)
    extract_timing = parse_options.get('extract_timing', False)
    save_index_file = parse_options.get('save_index_file', True)
    index_dir = parse_options.get('index_dir')
    print_updates = parse_options.get('print_updates', False)
    if index_dir:
        emit_log(f"Using KMALL index directory: {index_dir}")

    for f in range(num_new_files):
        fname_str = _coverage_parse_basename(fnames_new[f])
        ftype = fname_str.rsplit('.', 1)[-1].lower()
        if emit_progress(f, f'Current file [{f + 1}/{num_new_files}]: {fname_str}'):
            emit_log('Processing cancelled by user.')
            break
        emit_log(f"Processing file {f + 1}/{num_new_files}: {fname_str}")

        try:
            pickle_file = None

            if use_pickle:
                source_dir = os.path.dirname(fnames_new[f])
                base_name = os.path.splitext(os.path.basename(fnames_new[f]))[0]
                ext = os.path.splitext(fnames_new[f])[1]
                pickle_file = os.path.join(source_dir, f"{base_name}{ext}.pkl")

                if os.path.exists(pickle_file):
                    source_mtime = os.path.getmtime(fnames_new[f])
                    pickle_mtime = os.path.getmtime(pickle_file)

                    if pickle_mtime > source_mtime:
                        try:
                            loaded, status = load_pickle_file(host, pickle_file)
                            if (ftype == 'kmall' and not params_only and
                                    not _kmall_parsed_xyz_has_detection_method(loaded)):
                                emit_log(f"Pickle missing detectionMethod; re-parsing source: {fname_str}")
                            else:
                                data_new[i] = loaded
                                emit_log(f"Loaded pickle file: {os.path.basename(pickle_file)} ({status})")
                                i += 1
                                scanned_fnames.append(fname_str)
                                if not params_only:
                                    plotted_fnames.append(fname_str)
                                emit_progress(f + 1)
                                continue
                        except Exception as exc:
                            emit_log(f"Failed to load pickle file, falling back to source: {exc}")

            begin_file_parse()
            if ftype == 'all':
                emit_log(f"Parsing .all file: {fname_str}")
                data_new[i] = readALLswath(host, fnames_new[f], print_updates=print_updates,
                                           parse_outermost_only=True, parse_params_only=params_only)

            elif ftype == 'kmall':
                emit_log(f"Parsing .kmall file: {fname_str}")
                kmall_paths_attempted.append(fnames_new[f])
                include_skm = (not params_only and extract_timing)

                kmall_start_time = process_time()
                data_new[i] = readKMALLswath(host, fnames_new[f], print_updates=print_updates,
                                             include_skm=include_skm, parse_params_only=params_only,
                                             read_mode='plot' if not params_only else 'param',
                                             save_index_file=save_index_file,
                                             index_dir=index_dir)
                kmall_processing_time = process_time() - kmall_start_time
                file_size_mb = os.path.getsize(fnames_new[f]) / (1024 * 1024)
                mode_str = 'plot' if not params_only else 'param'
                emit_log(
                    f"KMALL optimized ({mode_str} mode): {fname_str} "
                    f"({file_size_mb:.1f} MB) completed in {kmall_processing_time:.2f}s"
                )

                ping_bytes = [0] + np.diff(data_new[i]['start_byte']).tolist()
                for p in range(len(data_new[i]['XYZ'])):
                    data_new[i]['XYZ'][p]['bytes_from_last_ping'] = ping_bytes[p]

                try:
                    if not extract_timing:
                        raise KeyError('SKM extraction disabled')
                    num_SKM = len(data_new[i]['SKM']['header'])
                    SKM_header_datetime = [data_new[i]['SKM']['header'][j]['dgdatetime'] for j in range(num_SKM)]
                    SKM_sample_datetime = [data_new[i]['SKM']['sample'][j]['KMdefault']['datetime'][0]
                                           for j in range(num_SKM)]
                except Exception:
                    SKM_header_datetime = [datetime.datetime(1, 1, 1, 0, 0)]
                    SKM_sample_datetime = [datetime.datetime(1, 1, 1, 0, 0)]

                skm_time[i] = {'fname': fnames_new[f],
                               'SKM_header_datetime': SKM_header_datetime,
                               'SKM_sample_datetime': SKM_sample_datetime}
            elif ftype == 'gsf':
                if not gsf_support_available():
                    emit_log(f"Skipping .gsf file (mbtoolkit not available): {fname_str}")
                    emit_log(mbtoolkit_gsf_missing_message())
                    emit_progress(f + 1)
                    continue
                emit_log(f"Parsing .gsf file (coverage: depth/width/BS): {fname_str}")
                gsf_start_time = process_time()
                data_new[i] = readGSFswath(host, fnames_new[f], print_updates=print_updates,
                                           parse_params_only=params_only)
                gsf_processing_time = process_time() - gsf_start_time
                file_size_mb = os.path.getsize(fnames_new[f]) / (1024 * 1024)
                n_pings = len(data_new[i].get('XYZ', {}))
                emit_log(
                    f"GSF coverage parse: {fname_str} ({file_size_mb:.1f} MB, {n_pings} pings) "
                    f"completed in {gsf_processing_time:.2f}s"
                )
            else:
                emit_log(f"Warning: Skipping unrecognized file type for {fname_str}")
                emit_progress(f + 1)
                continue

            data_new[i]['fsize'] = os.path.getsize(fnames_new[f])
            fname_wcd = companion_watercolumn_path(fnames_new[f])
            if fname_wcd:
                data_new[i]['fsize_wc'] = os.path.getsize(fname_wcd)
                wc_files_found += 1
            else:
                data_new[i]['fsize_wc'] = np.nan

            size_mb = data_new[i]['fsize'] / (1024 * 1024)
            if fname_wcd:
                wc_mb = data_new[i]['fsize_wc'] / (1024 * 1024)
                emit_log(
                    f"Successfully parsed {fname_str} ({size_mb:.1f} MB; "
                    f"water column {os.path.basename(fname_wcd)} {wc_mb:.1f} MB)"
                )
            else:
                emit_log(f"Successfully parsed {fname_str} ({size_mb:.1f} MB)")
            i += 1
            scanned_fnames.append(fname_str)
            if not params_only:
                plotted_fnames.append(fname_str)

        except ParseGuardError as exc:
            if ftype == 'kmall':
                cleanup_kmall_index_if_disabled(host, fnames_new[f])
            msg = f"Aborted parsing {fname_str}: {exc}"
            parse_errors.append(msg)
            emit_log(msg)
        except Exception as exc:
            if ftype == 'kmall':
                cleanup_kmall_index_if_disabled(host, fnames_new[f])
            msg = f"Failed to parse {fname_str}: {exc}"
            parse_errors.append(msg)
            emit_log(msg)

        emit_progress(f + 1)

    if i > 0:
        emit_log(f"Linked water-column files for {wc_files_found}/{i} parsed swath file(s)")

    return {
        'data_new': data_new,
        'skm_time': skm_time,
        'i': i,
        'f': f,
        'kmall_paths_attempted': kmall_paths_attempted,
        'cancelled': is_cancelled(),
        'scanned_fnames': scanned_fnames,
        'plotted_fnames': plotted_fnames,
        'parse_errors': parse_errors,
    }


def _finish_calc_coverage(self, parse_result, params_only, operation_name, num_new_files, progress_prefix):
    """Complete coverage calculation on the GUI thread after background parsing."""
    _disconnect_coverage_parse_worker(self, include_finished=False)
    if num_new_files > 0:
        update_processing_progress(
            self,
            min(parse_result.get('f', -1) + 1, num_new_files),
            f'Finished {progress_prefix.lower()}'
        )
    close_processing_progress_dialog(self)

    try:
        if parse_result.get('error'):
            update_log(self, f"Coverage parsing failed: {parse_result['error']}")

        data_new = parse_result.get('data_new', {})
        i = parse_result.get('i', 0)
        kmall_paths_attempted = parse_result.get('kmall_paths_attempted', [])
        self.skm_time.update(parse_result.get('skm_time', {}))
        self.fnames_scanned_params.extend(parse_result.get('scanned_fnames', []))
        if not params_only:
            self.fnames_plotted_cov.extend(parse_result.get('plotted_fnames', []))
            if not parse_result.get('cancelled'):
                _mark_loaded_sources_coverage_processed(self)

        parse_errors = parse_result.get('parse_errors', [])
        if parse_errors:
            for err_msg in parse_errors[:5]:
                update_log(self, err_msg)
            if len(parse_errors) > 5:
                update_log(self, f'...and {len(parse_errors) - 5} more parse error(s).')

        if not data_new:
            if num_new_files > 0:
                summary = (f'No files parsed successfully ({i}/{num_new_files}). '
                           'Check the log for per-file errors.')
                update_log(self, summary)
                print(summary)
                if parse_errors:
                    print('First parse error:', parse_errors[0])
            det_new = {}
        else:
            update_log(self, f"Processing {len(data_new)} parsed files...")
            self.data_new = interpretMode(self, data_new, print_updates=self.print_updates)
            det_new = sortDetectionsCoverage(
                self, data_new, print_updates=self.print_updates, params_only=params_only)

        if det_new.get('fname'):
            clear_lasso_exclusions(self)
            created = _install_coverage_det(self, det_new)
            n_plot = len(self.det.get('fname', []))
            if created:
                update_log(self, f"Created new detection dictionary with {n_plot} soundings")
            else:
                update_log(self, "Appended new data to existing detection dictionary")
        elif num_new_files > 0:
            update_log(self, f"No sounding data parsed from {num_new_files} file(s); detection dictionary unchanged.")

        success_msg = f"Successfully processed {i} out of {num_new_files} files"
        if hasattr(self, 'log_success'):
            self.log_success(success_msg)
        else:
            update_log(self, 'Finished ' + ('scanning parameters' if params_only else 'calculating coverage') +
                       ' from ' + str(num_new_files) + ' new file(s)')

        update_log(self, "Updating system information from parsed data...")
        update_system_info(self, self.det, force_update=True, fname_str_replace='_trimmed')

        if not params_only:
            self.timing_data_extracted = bool(getattr(self, 'extract_timing_chk', None) and
                                              self.extract_timing_chk.isChecked())
            # Show/hide tabs and switch to Depth before drawing so canvases have a
            # real size. Changing tab visibility after canvas.draw() can AV on Windows.
            update_timing_tab_visibility(self)
            update_parameters_tab_visibility(self)
            update_speed_tab_visibility(self)
            self.plot_tabs.setCurrentIndex(0)

            if det_new.get('fname'):
                if not self.show_data_chk.isChecked():
                    self.show_data_chk.setChecked(True)
                else:
                    refresh_plot(self, print_time=True, call_source='calc_coverage')
        else:
            self.plot_tabs.setCurrentIndex(self.parameters_tab_index)

        cleanup_kmall_indexes_if_disabled(self, kmall_paths_attempted)
        if self.det.get('fname'):
            sort_det_time(self)

        if hasattr(self, 'end_operation_log'):
            self.end_operation_log(operation_name, f"Processed {i}/{num_new_files} files successfully")
        print('coverage finish: post-plot processing complete')
    except Exception as exc:
        import traceback
        traceback.print_exc()
        update_log(self, f'Coverage processing failed: {exc}')
        if hasattr(self, 'end_operation_log'):
            self.end_operation_log(operation_name, f'Failed: {exc}')
    finally:
        _release_coverage_parse_worker(self)

        def _after_coverage_finish():
            try:
                if hasattr(self, 'calc_coverage_btn'):
                    self.calc_coverage_btn.setEnabled(True)
                if hasattr(self, 'scan_params_btn'):
                    self.scan_params_btn.setEnabled(True)
                update_button_states(self)
                if hasattr(self, 'update_save_plots_button_color'):
                    self.update_save_plots_button_color()
            except Exception:
                import traceback
                traceback.print_exc()
            print('coverage finish: GUI wrap-up complete')

        QTimer.singleShot(0, _after_coverage_finish)


def calc_coverage(self, params_only=False):
    print('')
    # calculate swath coverage from new files and update the detection dictionary
    self.y_all = []
    self.z_all = []

    # Start operation logging
    operation_name = "Parameter Scanning" if params_only else "Coverage Calculation"
    if hasattr(self, 'start_operation_log'):
        self.start_operation_log(operation_name)
    else:
        update_log(self, f"=== STARTING: {operation_name} ===")

    try:
        fnames_det = list(set(self.det['fname']))  # unique filenames already in det dict

    except:
        fnames_det = []  # self.det has not been created yet
        self.det = {}

    _reconcile_processed_file_tracking(self)

    # fnames_new = get_new_file_list(self, ['.all', '.kmall'], fnames_det)  # list new .all files not in det dict

    # find files that were SCANNED (and have zeros) but were not PLOTTED (real data), then remove these from det dict
    if params_only:  # scanning only: Kongsberg runtime/install params (.gsf has none)
        fnames_new = get_new_file_list(self, ['.all', '.kmall'], self.fnames_scanned_params)
        # print('params_only is TRUE, fnames_new = ', fnames_new)

    else:  # plotting full coverage: find unplotted files (and/or delete zeros in det dict if only scanned previously)
        fnames_new = get_new_file_list(self, raw_swath_extensions(), self.fnames_plotted_cov)
        # print('params_only is FALSE, fnames_new = ', fnames_new)
        # soundings already loaded from a Swath PKL of the same file would be counted twice
        in_pkl = swath_pkl_loaded_sources(self)
        fnames_skip = [f for f in fnames_new if _coverage_parse_basename(f) in in_pkl]
        if fnames_skip:
            fnames_new = [f for f in fnames_new if f not in fnames_skip]
            update_log(self, f"Skipped {len(fnames_skip)} file(s) already loaded from Swath PKL "
                             f"(remove the PKL to use the raw file): "
                             f"{', '.join(_coverage_parse_basename(f) for f in fnames_skip)}")
        print('self.fnames_scanned_params =', self.fnames_scanned_params)
        fnames_del = [f.rsplit('/', 1)[-1] for f in fnames_new if f.rsplit('/', 1)[-1] in self.fnames_scanned_params]
        # print('got fnames_to_remove_from_det_dict =', fnames_del)
        if fnames_del:
            update_log(self, f"Removing {len(fnames_del)} previously scanned files from detection dictionary")
        remove_data(self, fnames_del)

    num_new_files = len(fnames_new)

    # if num_new_files == 0:
    if num_new_files == 0 and not self.param_scanned:
        exts = ', '.join(raw_swath_extensions())
        update_log(self, f'No new file(s) with extensions {exts} added.  Please add new file(s) and calculate coverage.')
        if hasattr(self, 'end_operation_log'):
            self.end_operation_log(operation_name, "No new files to process")

    else:
        self.param_scanned = params_only
        update_log(self, ('Scanning parameters' if params_only else 'Calculating coverage') +
                   ' from ' + str(num_new_files) + ' new file(s)')

        progress_title = "Parameter Scanning" if params_only else "Coverage Calculation"
        progress_prefix = 'Scanning parameters' if params_only else 'Calculating coverage'
        self.skm_time = {}

        if num_new_files > 0:
            worker = getattr(self, '_coverage_parse_worker', None)
            if worker is not None and worker.isRunning():
                update_log(self, 'Coverage calculation already in progress.')
                if hasattr(self, 'end_operation_log'):
                    self.end_operation_log(operation_name, "Already running")
                return
            if worker is not None:
                _discard_coverage_parse_worker(self)

            reset_cancel()
            open_processing_progress_dialog(
                self,
                progress_title,
                f'{progress_prefix}...',
                num_new_files
            )
            self._coverage_parse_worker = CoverageParseWorker(
                self, fnames_new, params_only, _snapshot_coverage_parse_options(self)
            )
            worker = self._coverage_parse_worker
            worker.log_message.connect(
                lambda msg: _coverage_parse_log(self, msg),
                Qt.ConnectionType.QueuedConnection,
            )
            worker.progress.connect(
                lambda value, text: update_processing_progress(
                    self, value, text or None
                ),
                Qt.ConnectionType.QueuedConnection,
            )
            worker.finished.connect(
                lambda w=worker: _finish_calc_coverage(
                    self,
                    getattr(w, 'parse_result', {'error': 'Parse worker lost its result'}),
                    params_only, operation_name, num_new_files, progress_prefix
                ),
                Qt.ConnectionType.QueuedConnection,
            )
            if hasattr(self, 'calc_coverage_btn'):
                self.calc_coverage_btn.setEnabled(False)
            if hasattr(self, 'scan_params_btn'):
                self.scan_params_btn.setEnabled(False)
            worker.start()
            return

        update_log(self, 'No unprocessed source files remain for this operation.')
        if hasattr(self, 'end_operation_log'):
            self.end_operation_log(operation_name, "No new files to process")
        update_button_states(self)
        if hasattr(self, 'update_save_plots_button_color'):
            self.update_save_plots_button_color()
        return

    update_button_states(self)
    if hasattr(self, 'update_save_plots_button_color'):
        self.update_save_plots_button_color()

def _ip_record_after(ip_text, token):
    """Return the comma-delimited field after token, or None if token is missing."""
    if not ip_text or token not in ip_text:
        return None
    return ip_text.split(token, 1)[1].split(',')[0].strip()


def _parse_trai_pose(record):
    """Parse X/Y/Z/R/P/H from a TRAI_* installation record."""
    pose = {'X': 0.0, 'Y': 0.0, 'Z': 0.0, 'R': 0.0, 'P': 0.0, 'H': 0.0}
    if not record:
        return pose
    text = record.lstrip(':')
    for key in pose:
        marker = key + '='
        if marker not in text:
            continue
        raw = text.split(marker, 1)[1].split(';')[0].strip()
        try:
            pose[key] = float(raw)
        except (TypeError, ValueError):
            pass
    return pose


def parse_kmall_install_arrays(ip_text):
    """Parse TX/RX pose, waterline, and serial number from KMALL IIP text.

    Split-head systems use TRAI_TX1 / TRAI_RX1. Combined heads (EM2040C/P, EM2045)
    use TRAI_HD1 for the single transducer.
    """
    tx_rec = None
    rx_rec = None
    for token in ('TRAI_TX1', 'TRAI_HD1', 'TRAI_TX2', 'TRAI_HD2'):
        tx_rec = _ip_record_after(ip_text, token)
        if tx_rec is not None:
            break
    for token in ('TRAI_RX1', 'TRAI_HD1', 'TRAI_RX2', 'TRAI_HD2'):
        rx_rec = _ip_record_after(ip_text, token)
        if rx_rec is not None:
            break
    tx = _parse_trai_pose(tx_rec)
    rx = _parse_trai_pose(rx_rec)
    wl_raw = _ip_record_after(ip_text, 'SWLZ=')
    try:
        wl_z = float(wl_raw) if wl_raw not in (None, '') else 0.0
    except (TypeError, ValueError):
        wl_z = 0.0
    sn = _ip_record_after(ip_text, 'SN=') or 'NA'
    return tx, rx, wl_z, sn


# def sortDetections(self, data, print_updates=False):
def _finite_float(value):
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(val):
        return None
    return val


def _sounding_bs_value(xyz_ping, idx, primary_key, fallback_key=None, scale=1.0):
    """Return scaled backscatter at idx, using fallback if the primary value is not finite."""
    keys = [primary_key]
    if fallback_key:
        keys.append(fallback_key)
    for key in keys:
        vals = xyz_ping.get(key) or []
        if idx >= len(vals):
            continue
        val = _finite_float(vals[idx])
        if val is not None:
            return val * scale
    return np.nan


def _bs_color_values(bs_all):
    """Round backscatter to 0.1 dB without crashing on NaN/inf/None."""
    arr = np.asarray(bs_all, dtype=float)
    rounded = np.round(arr, 1)
    rounded[~np.isfinite(rounded)] = np.nan
    return rounded


def _kmall_record_at_index(container, ping_idx):
    """One ping's fields from a list of dicts or a columnar dict of lists."""
    if container is None:
        return {}
    if isinstance(container, dict):
        sample = next(iter(container.values()), None)
        if isinstance(sample, (list, tuple, np.ndarray)):
            rec = {}
            for k, v in container.items():
                if isinstance(v, (list, tuple, np.ndarray)) and ping_idx < len(v):
                    rec[k] = v[ping_idx]
            return rec
        return dict(container) if ping_idx == 0 else {}
    try:
        rec = container[ping_idx]
    except (IndexError, KeyError, TypeError):
        return {}
    if isinstance(rec, dict):
        return rec
    try:
        return dict(rec)
    except (TypeError, ValueError):
        return {}


def _kmall_cmn_record(data_f, ping_idx):
    """Return KMALL cmnPart fields for one MRZ, or {} if unavailable."""
    rec = _kmall_record_at_index(data_f.get('cmnPart'), ping_idx)
    if rec.get('pingCnt') is not None:
        return rec
    rec2 = _kmall_record_at_index(data_f.get('RTP'), ping_idx)
    if rec2.get('pingCnt') is not None:
        return rec2
    return rec


def _kmall_mrz_swath_groups(data_f):
    """Group MRZ records that form one across-track swath.

    Same pingCnt and swathAlongPosition are one swath (both dual-head fans).
    Dual-swath along-track fans stay separate so EM712/EM124 plots are unchanged.
    Returns (groups, n_missing): n_missing counts MRZs with no pingCnt, which stay ungrouped.
    """
    n = len(data_f.get('XYZ') or [])
    recs = [_kmall_cmn_record(data_f, i) for i in range(n)]
    cnts = [r.get('pingCnt') for r in recs]
    n_missing = sum(c is None for c in cnts)
    groups = []
    p = 0
    while p < n:
        cnt = cnts[p]
        if cnt is None:
            groups.append([p])
            p += 1
            continue
        q = p + 1
        while q < n and cnts[q] == cnt:
            q += 1
        by_along = {}
        for i in range(p, q):
            by_along.setdefault(recs[i].get('swathAlongPosition', 0), []).append(i)
        for along in sorted(by_along, key=lambda a: (a is None, a)):
            groups.append(by_along[along])
        p = q
    return groups, n_missing


def _has_values(seq):
    """True if seq is a non-empty list/tuple/array (avoids numpy's ambiguous truth value)."""
    return seq is not None and len(seq) > 0


def _float_at(xyz, key, idx):
    """xyz[key][idx] as float, or NaN if missing."""
    try:
        return float(xyz[key][idx])
    except (KeyError, IndexError, TypeError, ValueError):
        return np.nan


def _vessel_across_angle_deg(y, z):
    """Angle from nadir to the sounding in the YZ plane (deg, + stbd); +Y stbd, +Z down.

    Unlike the beam angle re RX array, this includes roll and refraction and is comparable across heads.
    """
    try:
        y = float(y)
        z = float(z)
    except (TypeError, ValueError):
        return 0.0
    if not np.isfinite(y) or not np.isfinite(z) or z == 0.0:
        if np.isfinite(y) and y != 0.0:
            return 90.0 if y > 0.0 else -90.0
        return 0.0
    return float(np.degrees(np.arctan2(y, z)))


def _kmall_merged_outer_soundings(data_f, grp, across_key, depth_key, bs_key, bs_scale, angle_key):
    """Port/stbd outers among valid soundings in an MRZ group, by min/max across-track y."""
    records = []
    for p in grp:
        xyz = data_f['XYZ'][p]
        det_int = xyz.get('detectionType')
        if not _has_values(det_int):
            continue
        valid = kmall_sounding_valid_mask(det_int, xyz.get('detectionMethod'))
        y = np.asarray(xyz.get(across_key, []), dtype=float)
        z = np.asarray(xyz.get(depth_key, []), dtype=float)
        n = min(len(valid), y.size, z.size)
        if n == 0:
            continue
        keep = np.asarray(valid[:n], dtype=bool) & np.isfinite(y[:n]) & np.isfinite(z[:n])
        for li in np.flatnonzero(keep):
            records.append((p, int(li), float(y[li]), float(z[li])))
    if not records:
        return None
    ys = np.asarray([r[2] for r in records], dtype=float)
    i_port = int(np.argmin(ys))
    i_stbd = int(np.argmax(ys))
    p_port, i_p, y_port, z_port = records[i_port]
    p_stbd, i_s, y_stbd, z_stbd = records[i_stbd]
    xyz_port = data_f['XYZ'][p_port]
    xyz_stbd = data_f['XYZ'][p_stbd]
    return {
        'y_port': y_port,
        'y_stbd': y_stbd,
        'z_port': z_port,
        'z_stbd': z_stbd,
        'bs_port': _sounding_bs_value(xyz_port, i_p, bs_key, 'reflectivity2_dB', bs_scale),
        'bs_stbd': _sounding_bs_value(xyz_stbd, i_s, bs_key, 'reflectivity2_dB', bs_scale),
        'rx_angle_port': _float_at(xyz_port, angle_key, i_p),
        'rx_angle_stbd': _float_at(xyz_stbd, angle_key, i_s),
        'swath_angle_port': _vessel_across_angle_deg(y_port, z_port),
        'swath_angle_stbd': _vessel_across_angle_deg(y_stbd, z_stbd),
    }


def _install_coverage_det(self, det_new):
    """Put sorted coverage into self.det. Returns True if this created a new dict."""
    if not det_new or not det_new.get('fname'):
        return False
    if not getattr(self, 'det', None) or not self.det.get('fname'):
        self.det = det_new
        return True
    n_old = len(self.det.get('fname', []))
    n_new = len(det_new['fname'])
    for key, value in det_new.items():
        if key not in self.det:
            self.det[key] = [np.nan] * n_old
        if isinstance(value, list):
            self.det[key].extend(value)
        else:
            self.det[key] = value
    # keys only the existing dict has (e.g. older archives): pad so every column stays one entry per ping
    for key, value in self.det.items():
        if key not in det_new and isinstance(value, list) and len(value) == n_old:
            value.extend([np.nan] * n_new)
    return False


def sortDetectionsCoverage(self, data, print_updates=False, params_only=False):
    # sort through .all and .kmall data dict and pull out outermost valid soundings, BS, and modes for each ping
    # KMALL: group MRZs that share pingCnt+along-track swath and keep min/max y (combined dual-head envelope).
    det_key_list = ['fname', 'model', 'datetime', 'date', 'time', 'sn',
                    'y_port', 'y_stbd', 'z_port', 'z_stbd', 'bs_port', 'bs_stbd', 'rx_angle_port', 'rx_angle_stbd',
                    'swath_angle_port', 'swath_angle_stbd',
                    'ping_mode', 'pulse_form', 'swath_mode', 'frequency', 'speed_kn',
                    'max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m',
                    'tx_x_m', 'tx_y_m', 'tx_z_m',  'tx_r_deg', 'tx_p_deg', 'tx_h_deg',
                    'rx_x_m', 'rx_y_m', 'rx_z_m',  'rx_r_deg', 'rx_p_deg', 'rx_h_deg',
                    'aps_num', 'aps_x_m', 'aps_y_m', 'aps_z_m', 'wl_z_m',
                    'bytes', 'fsize', 'fsize_wc']  #, 'skm_hdr_datetime', 'skm_raw_datetime']
                    # yaw stabilization mode, syn

    det = {k: [] for k in det_key_list}

    # examine detection info across swath, find outermost valid soundings for each ping
    # here, each det entry corresponds to two outermost detections (port and stbd) from one ping, with parameters that
    # are applied for both soundings; detection sorting in the accuracy plotter extends the detection dict for all valid
    # detections in each ping, with parameters extended for each (admittedly inefficient, but easy for later sorting)
    for f in range(len(data)):  # loop through all data
        if print_updates:
            print('Finding outermost valid soundings in file', data[f]['fname'])

        # set up keys for dict fields of interest from parsers for each file type (.all, .kmall, .gsf)
        ftype = data[f]['fname'].rsplit('.', 1)[1].lower()
        # GSF coverage import uses ALL-style XYZ keys (depth/across/BS/flags)
        key_idx = int(ftype == 'kmall')  # keys in data dicts depend on parser used, get index to select keys below
        det_int_threshold = [127, 0][key_idx]  # threshold for valid sounding (.all/.gsf <128 and .kmall == 0)
        det_int_key = ['RX_DET_INFO', 'detectionType'][key_idx]  # key for detect info depends on ftype
        depth_key = ['RX_DEPTH', 'z_reRefPoint_m'][key_idx]  # key for depth
        across_key = ['RX_ACROSS', 'y_reRefPoint_m'][key_idx]  # key for acrosstrack distance
        bs_key = ['RX_BS', 'reflectivity1_dB'][key_idx]  # key for backscatter in dB
        # GSF amplitudes are already in dB; .all RX_BS is 0.1 dB units
        bs_scale = [1 if ftype == 'gsf' else 0.1, 1][key_idx]
        # bs_key = ['RS_BS', 'reflectivity2_dB'][key_idx]  # key for backscatter in dB TESTING KMALL REFLECTIVITY 2
        angle_key = ['RX_ANGLE', 'beamAngleReRx_deg'][key_idx]  # key for RX angle re RX array

        kmall_tx = {'X': 0.0, 'Y': 0.0, 'Z': 0.0, 'R': 0.0, 'P': 0.0, 'H': 0.0}
        kmall_rx = {'X': 0.0, 'Y': 0.0, 'Z': 0.0, 'R': 0.0, 'P': 0.0, 'H': 0.0}
        kmall_wl_z = 0.0
        kmall_sn = 'NA'
        if ftype == 'all':
            nav_epoch_sec, nav_speed_kn = _nav_speed_arrays_from_all_pos(data[f].get('POS', {}))
        elif ftype == 'kmall':
            nav_epoch_sec, nav_speed_kn = _nav_speed_arrays_from_kmall_spo(data[f].get('SPO', {}))
            ip_list = (data[f].get('IP') or {}).get('install_txt') or ['']
            ip_text = ip_list[0] if isinstance(ip_list, (list, tuple)) else ip_list
            if not isinstance(ip_text, str):
                ip_text = ''
            kmall_tx, kmall_rx, kmall_wl_z, kmall_sn = parse_kmall_install_arrays(ip_text)
        else:
            nav_epoch_sec, nav_speed_kn = np.array([]), np.array([])

        # Debug print removed

        n_xyz = len(data[f]['XYZ'])
        if ftype == 'kmall' and not params_only:
            ping_groups, n_no_ping_cnt = _kmall_mrz_swath_groups(data[f])
            if n_no_ping_cnt:
                update_log(self, f"Warning: {n_no_ping_cnt} of {n_xyz} MRZ records in {data[f]['fname']} have no "
                                 "ping counter (cmnPart); dual-head pings in this file cannot be merged and will "
                                 "plot as separate heads. Re-converting older .pkl files may fix this.")
        else:
            ping_groups = [[i] for i in range(n_xyz)]

        for grp in ping_groups:
            p = grp[0]
            # print('in sortDetectionsCoverage, working on ping', p)

            # det['fname'].append(data[f]['fname'].rsplit('/')[-1])  # store fname for each swath

            if params_only:  # store zeros as placeholders to no break rest of sorting steps
                det['fname'].append(data[f]['fname'].rsplit('/')[-1])  # store fname
                zeros = ['y_port', 'y_stbd', 'z_port', 'z_stbd', 'bs_port', 'bs_stbd', 'rx_angle_port', 'rx_angle_stbd',
                         'swath_angle_port', 'swath_angle_stbd']
                for k in zeros:
                    det[k].append(0)
                    # det[k].append(np.nan)  # NaN breaks plotting/colorscale steps later...

            else:  # sort port and stbd data
                # Outermost valid detections: .all/.gsf RX_DET_INFO < 128;
                # KMALL detectionType == 0 (normal) and detectionMethod > 0 (amp/phase).
                # KMALL outers are min/max y in the pingCnt+along-track group (combined dual-head).
                if ftype == 'kmall':
                    outer = _kmall_merged_outer_soundings(
                        data[f], grp, across_key, depth_key, bs_key, bs_scale, angle_key)
                    if outer is None:
                        continue
                    det['fname'].append(data[f]['fname'].rsplit('/')[-1])
                    det['y_port'].append(outer['y_port'])
                    det['y_stbd'].append(outer['y_stbd'])
                    det['z_port'].append(outer['z_port'])
                    det['z_stbd'].append(outer['z_stbd'])
                    det['bs_port'].append(outer['bs_port'])
                    det['bs_stbd'].append(outer['bs_stbd'])
                    det['rx_angle_port'].append(outer['rx_angle_port'])
                    det['rx_angle_stbd'].append(outer['rx_angle_stbd'])
                    det['swath_angle_port'].append(outer['swath_angle_port'])
                    det['swath_angle_stbd'].append(outer['swath_angle_stbd'])
                else:
                    xyz_ping = data[f]['XYZ'][p]
                    det_int = xyz_ping.get(det_int_key)
                    if not _has_values(det_int):
                        continue
                    valid = np.asarray(det_int) <= det_int_threshold
                    idx_port, idx_stbd = outermost_valid_indices(valid)
                    if idx_port is None:
                        continue

                    det['fname'].append(data[f]['fname'].rsplit('/')[-1])  # store fname for each swath
                    det['y_port'].append(data[f]['XYZ'][p][across_key][idx_port])
                    det['y_stbd'].append(data[f]['XYZ'][p][across_key][idx_stbd])
                    det['z_port'].append(data[f]['XYZ'][p][depth_key][idx_port])
                    det['z_stbd'].append(data[f]['XYZ'][p][depth_key][idx_stbd])
                    det['bs_port'].append(_sounding_bs_value(
                        xyz_ping, idx_port, bs_key, None, bs_scale))
                    det['bs_stbd'].append(_sounding_bs_value(
                        xyz_ping, idx_stbd, bs_key, None, bs_scale))
                    det['rx_angle_port'].append(data[f]['XYZ'][p][angle_key][idx_port])
                    det['rx_angle_stbd'].append(data[f]['XYZ'][p][angle_key][idx_stbd])
                    det['swath_angle_port'].append(_vessel_across_angle_deg(
                        det['y_port'][-1], det['z_port'][-1]))
                    det['swath_angle_stbd'].append(_vessel_across_angle_deg(
                        det['y_stbd'][-1], det['z_stbd'][-1]))

            # store remaining system, mode, and install/runtime parameter info
            try:
                det['ping_mode'].append(data[f]['XYZ'][p]['PING_MODE'])
            except (KeyError, IndexError):
                det['ping_mode'].append('NA')
            
            try:
                det['pulse_form'].append(data[f]['XYZ'][p]['PULSE_FORM'])
            except (KeyError, IndexError):
                det['pulse_form'].append('NA')
            det['fsize'].append(data[f]['fsize'])
            det['fsize_wc'].append(data[f]['fsize_wc'])
            # det['swath_mode'].append(data[f]['XYZ'][p]['SWATH_MODE'])

            if ftype == 'all':  # .all store date and time from ms from midnight
                det['model'].append(data[f]['XYZ'][p]['MODEL'])
                det['sn'].append(data[f]['XYZ'][p]['SYS_SN'])
                dt = datetime.datetime.strptime(str(data[f]['XYZ'][p]['DATE']), '%Y%m%d') + \
                     datetime.timedelta(milliseconds=data[f]['XYZ'][p]['TIME'])
                det['datetime'].append(dt)
                det['date'].append(dt.strftime('%Y-%m-%d'))
                det['time'].append(dt.strftime('%H:%M:%S.%f'))
                det['speed_kn'].append(_nearest_speed_kn(dt, nav_epoch_sec, nav_speed_kn))
                det['swath_mode'].append(data[f]['XYZ'][p]['SWATH_MODE'])
                try:
                    det['frequency'].append(data[f]['XYZ'][p]['FREQUENCY'])
                except (KeyError, IndexError):
                    det['frequency'].append('NA')  # Default value for KMALL files
                det['max_port_deg'].append(data[f]['XYZ'][p]['MAX_PORT_DEG'])
                det['max_stbd_deg'].append(data[f]['XYZ'][p]['MAX_STBD_DEG'])
                det['max_port_m'].append(data[f]['XYZ'][p]['MAX_PORT_M'])
                det['max_stbd_m'].append(data[f]['XYZ'][p]['MAX_STBD_M'])
                det['tx_x_m'].append(data[f]['XYZ'][p]['TX_X_M'])
                det['tx_y_m'].append(data[f]['XYZ'][p]['TX_Y_M'])
                det['tx_z_m'].append(data[f]['XYZ'][p]['TX_Z_M'])
                det['tx_r_deg'].append(data[f]['XYZ'][p]['TX_R_DEG'])
                det['tx_p_deg'].append(data[f]['XYZ'][p]['TX_P_DEG'])
                det['tx_h_deg'].append(data[f]['XYZ'][p]['TX_H_DEG'])
                det['rx_x_m'].append(data[f]['XYZ'][p]['RX_X_M'])
                det['rx_y_m'].append(data[f]['XYZ'][p]['RX_Y_M'])
                det['rx_z_m'].append(data[f]['XYZ'][p]['RX_Z_M'])
                det['rx_r_deg'].append(data[f]['XYZ'][p]['RX_R_DEG'])
                det['rx_p_deg'].append(data[f]['XYZ'][p]['RX_P_DEG'])
                det['rx_h_deg'].append(data[f]['XYZ'][p]['RX_H_DEG'])
                det['wl_z_m'].append(data[f]['XYZ'][p]['WL_Z_M'])
                det['aps_num'].append(data[f]['XYZ'][p]['APS_NUM'])
                det['aps_x_m'].append(data[f]['XYZ'][p]['APS_X_M'])
                det['aps_y_m'].append(data[f]['XYZ'][p]['APS_Y_M'])
                det['aps_z_m'].append(data[f]['XYZ'][p]['APS_Z_M'])
                det['bytes'].append(data[f]['XYZ'][p]['BYTES_FROM_LAST_PING'])

            elif ftype == 'gsf':  # coverage-only GSF: depth/width/BS; modes/params are NA
                ping = data[f]['XYZ'][p]
                det['model'].append(ping.get('MODEL', 'GSF'))
                det['sn'].append(ping.get('SYS_SN', 'NA'))
                dt = ping.get('datetime')
                if not isinstance(dt, datetime.datetime):
                    try:
                        dt = datetime.datetime.strptime(str(ping.get('DATE', 0)), '%Y%m%d') + \
                             datetime.timedelta(milliseconds=ping.get('TIME', 0))
                    except (TypeError, ValueError):
                        dt = datetime.datetime(1, 1, 1, 0, 0)
                det['datetime'].append(dt)
                det['date'].append(dt.strftime('%Y-%m-%d'))
                det['time'].append(dt.strftime('%H:%M:%S.%f'))
                det['speed_kn'].append(np.nan)
                det['swath_mode'].append('NA')
                det['frequency'].append('NA')
                for k in ('max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m'):
                    det[k].append('NA')
                for k in ('tx_x_m', 'tx_y_m', 'tx_z_m', 'tx_r_deg', 'tx_p_deg', 'tx_h_deg',
                          'rx_x_m', 'rx_y_m', 'rx_z_m', 'rx_r_deg', 'rx_p_deg', 'rx_h_deg',
                          'wl_z_m', 'aps_x_m', 'aps_y_m', 'aps_z_m'):
                    det[k].append(0.0)
                det['aps_num'].append(-1)
                det['bytes'].append(ping.get('BYTES_FROM_LAST_PING', 0))

            elif ftype == 'kmall':  # .kmall store date and time from datetime object
                                # Debug: Check what keys are available in RTP data for first ping
                # Debug prints removed
                det['model'].append(data[f]['HDR'][p]['echoSounderID'])
                det['datetime'].append(data[f]['HDR'][p]['dgdatetime'])
                det['date'].append(data[f]['HDR'][p]['dgdatetime'].strftime('%Y-%m-%d'))
                det['time'].append(data[f]['HDR'][p]['dgdatetime'].strftime('%H:%M:%S.%f'))
                det['speed_kn'].append(
                    _nearest_speed_kn(data[f]['HDR'][p]['dgdatetime'], nav_epoch_sec, nav_speed_kn)
                )
                det['aps_num'].append(-1)  # need to clarify APS number in KMALL; append -1 as placeholder
                det['aps_x_m'].append(0)  # not needed for KMALL; append 0 as placeholder
                det['aps_y_m'].append(0)  # not needed for KMALL; append 0 as placeholder
                det['aps_z_m'].append(0)  # not needed for KMALL; append 0 as placeholder

                # EM304 uses TRAI_TX1/TRAI_RX1; EM2040C/P and similar combined heads use TRAI_HD1.
                det['tx_x_m'].append(kmall_tx['X'])
                det['tx_y_m'].append(kmall_tx['Y'])
                det['tx_z_m'].append(kmall_tx['Z'])
                det['tx_r_deg'].append(kmall_tx['R'])
                det['tx_p_deg'].append(kmall_tx['P'])
                det['tx_h_deg'].append(kmall_tx['H'])
                det['rx_x_m'].append(kmall_rx['X'])
                det['rx_y_m'].append(kmall_rx['Y'])
                det['rx_z_m'].append(kmall_rx['Z'])
                det['rx_r_deg'].append(kmall_rx['R'])
                det['rx_p_deg'].append(kmall_rx['P'])
                det['rx_h_deg'].append(kmall_rx['H'])
                det['wl_z_m'].append(kmall_wl_z)
                det['sn'].append(kmall_sn)

                # det['bytes'].append(0)  # bytes since last ping not handled yet for KMALL
                # det['bytes'].append(data[f]['XYZ'][p]['BYTES_FROM_LAST_PING'])
                det['bytes'].append(data[f]['XYZ'][p]['bytes_from_last_ping'])
                # print('at byte logging step, data[f][XYZ][p] =', data[f]['XYZ'][p])

                # det['bytes'].append(data[f]['XYZ'][p]['start_byte'])

                # print('just appended KMALL bytes: ', det['bytes'][-1])

                # get index of latest runtime parameter timestamp prior to ping of interest; default to 0 for cases
                # where earliest pings in file might be timestamped earlier than first runtime parameter datagram
                # print('working on data f IOP dgdatetime:', data[f]['IOP']['dgdatetime'])
                # print('IOP is', data[f]['IOP'])
                # print('IOP keys are:', data[f]['IOP'].keys())
                # IOP_idx = max([i for i, t in enumerate(data[f]['IOP']['dgdatetime']) if
                # 			   t <= data[f]['HDR'][p]['dgdatetime']], default=0)
                # print('IOP dgdatetime =', data[f]['IOP']['header'][0]['dgdatetime'])
                # print('HDR dgdatetime =', data[f]['HDR'][p]['dgdatetime'])


                ### ORIGINAL METHOD
                # IOP_times = [data[f]['IOP']['header'][j]['dgdatetime'] for j in range(len(data[f]['IOP']['header']))]
                # IOP_idx = max([i for i, t in enumerate(IOP_times) if
                # 			   t <= data[f]['HDR'][p]['dgdatetime']], default=0)
                #
                # # if data[f]['IOP']['dgdatetime'][IOP_idx] > data[f]['HDR'][p]['dgdatetime']:
                # # 	print('*****ping', p, 'occurred before first runtime datagram; using first RTP dg in file')
                #
                # if data[f]['IOP']['header'][IOP_idx]['dgdatetime'] > data[f]['HDR'][p]['dgdatetime']:
                # 	print('*****ping', p, 'occurred before first runtime datagram; using first RTP dg in file')
                ########

                #### TEST FROM SWATH ACC SORTING
                IOP_headers = data[f]['IOP']['header']  # get list of IOP header dicts in new kmall module output
                IOP_datetimes = [IOP_headers[d]['dgdatetime'] for d in range(len(IOP_headers))]
                # print('got IOP datetimes =', IOP_datetimes)

                # print('working on ping header times')
                # print('data[f][HDR] =', data[f]['HDR'])
                # print('HDR ping dgdatetime is', data[f]['HDR'][p]['dgdatetime'])

                # MRZ_headers = data[f]['HDR']['header']
                MRZ_headers = data[f]['HDR']
                MRZ_datetimes = [MRZ_headers[d]['dgdatetime'] for d in range(len(MRZ_headers))]

                # find index of last IOP datagram before current ping, default to first if
                IOP_idx = max([i for i, t in enumerate(IOP_datetimes) if
                               t <= MRZ_datetimes[p]], default=0)

                # if IOP_datetimes[IOP_idx] > MRZ_datetimes[p]:
                    # print('*****ping', p, 'occurred before first runtime datagram; using first RTP dg in file')
                ##### END TEST FROM SWATH ACC SORTING


                # get runtime text from applicable IOP datagram, split and strip at keywords and append values
                # rt = data[f]['IOP']['RT'][IOP_idx]  # get runtime text for splitting
                try:
                    rt = data[f]['IOP']['runtime_txt'][IOP_idx]
                except (KeyError, IndexError, TypeError):
                    rt = None

                # print('rt = ', rt)

                # dict of keys for detection dict and substring to split runtime text at entry of interest
                rt_dict = {'max_port_deg': 'Max angle Port:', 'max_stbd_deg': 'Max angle Starboard:',
                           'max_port_m': 'Max coverage Port:', 'max_stbd_m': 'Max coverage Starboard:'}

                # iterate through rt_dict and append value from split/stripped runtime text
                # print('starting runtime parsing for kmall file')
                for k, v in rt_dict.items():  # parse only parameters that can be converted to floats
                    try:
                        if rt is not None:
                            det[k].append(float(rt.split(v)[-1].split('\n')[0].strip()))
                        else:
                            det[k].append('NA')
                    except:
                        det[k].append('NA')

                # parse swath mode using multiple methods for better reliability
                swath_mode = None
                
                # Method 1: Try to get swathsPerPing from cmnPart (most reliable)
                try:
                    if 'cmnPart' in data[f] and len(data[f]['cmnPart']) > p:
                        swaths_per_ping = data[f]['cmnPart'][p]['swathsPerPing']
                        if swaths_per_ping == 1:
                            swath_mode = 'Single Swath'
                        elif swaths_per_ping == 2:
                            swath_mode = 'Dual Swath (Dynamic)'
                        else:
                            swath_mode = f'Dual Swath ({swaths_per_ping} swaths)'
                        
                        if print_updates and self.verbose_logging:
                            print(f'Method 1: Using swathsPerPing={swaths_per_ping} for ping {p}')
                except (KeyError, IndexError, TypeError) as e:
                    if print_updates and self.verbose_logging:
                        print(f'Method 1 failed: swathsPerPing not available in cmnPart for ping {p}')
                
                # Method 2: Try to get from RTP if available
                if swath_mode is None:
                    try:
                        if 'RTP' in data[f] and len(data[f]['RTP']) > p:
                            swaths_per_ping = data[f]['RTP'][p]['swathsPerPing']
                            if swaths_per_ping == 1:
                                swath_mode = 'Single Swath'
                            elif swaths_per_ping == 2:
                                swath_mode = 'Dual Swath (Dynamic)'
                            else:
                                swath_mode = f'Dual Swath ({swaths_per_ping} swaths)'
                            
                            if print_updates and self.verbose_logging:
                                print(f'Method 2: Using RTP swathsPerPing={swaths_per_ping} for ping {p}')
                    except (KeyError, IndexError, TypeError) as e:
                        if print_updates and self.verbose_logging:
                            print(f'Method 2 failed: swathsPerPing not available in RTP for ping {p}')
                
                # Method 3: Parse from runtime parameter text
                if swath_mode is None:
                    swath_mode = _parse_swath_mode_improved(rt)
                    if print_updates and self.verbose_logging:
                        print(f'Method 3: Using runtime parameter parsing for ping {p}: {swath_mode}')
                
                # Not stored in any source: report NA rather than assuming a common configuration
                if swath_mode is None or swath_mode == 'NA':
                    swath_mode = 'NA'

                det['swath_mode'].append(swath_mode)

                # parse frequency from runtime parameter text, if available
                frequency_rt = None
                try:
                    if rt is not None and 'Frequency:' in rt:
                        # print('trying to split runtime text')
                        frequency_rt = rt.split('Frequency:')[-1].split('\n')[0].strip().replace('kHz', ' kHz')
                        # print('frequency string from runtime text =', frequency_rt)
                except:  # use default frequency stored from interpretMode
                    # print('using default frequency')
                    pass
                    # frequency = 'NA'

                # store parsed freq if not empty, otherwise store default
                try:
                    frequency = frequency_rt if frequency_rt else data[f]['XYZ'][p]['FREQUENCY']
                except (KeyError, IndexError):
                    frequency = frequency_rt if frequency_rt else 'NA'
                det['frequency'].append(frequency)

                if print_updates and self.verbose_logging:
                    # print('found IOP_idx=', IOP_idx, 'with IOP_datetime=', data[f]['IOP']['dgdatetime'][IOP_idx])
                    if IOP_datetimes:
                        print('found IOP_idx=', IOP_idx, 'with IOP_datetime=', IOP_datetimes[IOP_idx])
                    print('max_port_deg=', det['max_port_deg'][-1])
                    print('max_stbd_deg=', det['max_stbd_deg'][-1])
                    print('max_port_m=', det['max_port_m'][-1])
                    print('max_stbd_m=', det['max_stbd_m'][-1])
                    print('swath_mode=', det['swath_mode'][-1])

            else:
                print('UNSUPPORTED FTYPE --> NOT SORTING DETECTION!')

        # print('using bs_key =', bs_key, ' --> bs_port, bs_stbd:', det['bs_port'], det['bs_stbd'])

    if print_updates:
        print('\nDone sorting detections...')

    bs_arr = np.asarray(det.get('bs_port', []) + det.get('bs_stbd', []), dtype=float)
    if bs_arr.size:
        finite = bs_arr[np.isfinite(bs_arr)]
        if finite.size:
            print(f'Backscatter values: {finite.size}/{bs_arr.size} finite, '
                  f'range=[{float(np.min(finite)):.1f}, {float(np.max(finite)):.1f}] dB')
        else:
            print(f'Backscatter values: 0/{bs_arr.size} finite (none plottable)')

    return det

def _parse_swath_mode_improved(rt):
    """
    Improved swath mode parsing that handles various formats and edge cases.
    
    Args:
        rt (str): Runtime parameter text
        
    Returns:
        str: Parsed swath mode ('Single Swath', 'Dual Swath (Dynamic)', etc.)
    """
    
    # Handle None or non-string input
    if rt is None:
        return 'NA'
    
    if not isinstance(rt, str):
        try:
            rt = str(rt)
        except:
            return 'NA'
    
    # Try different variations of the dual swath text
    dual_swath_variations = [
        'Dual swath:',
        'Dual Swath:',
        'dual swath:',
        'DUAL SWATH:',
        'Dual Swath',
        'dual swath'
    ]
    
    dual_swath_mode = None
    
    for variation in dual_swath_variations:
        if variation in rt:
            try:
                # Split on the variation and get the part after it
                parts = rt.split(variation)
                if len(parts) > 1:
                    # Get the text after the variation
                    after_text = parts[1]
                    # Split on newline and get the first line
                    first_line = after_text.split('\n')[0].strip()
                    # Remove any trailing colons or extra punctuation
                    dual_swath_mode = first_line.rstrip(':').strip()
                    break
            except Exception as e:
                continue
    
    if dual_swath_mode is None:
        return 'NA'
    
    # Handle different values for single swath
    single_swath_values = ['Off', 'OFF', 'off', 'Single', 'SINGLE', 'single', '']
    
    if dual_swath_mode in single_swath_values:
        return 'Single Swath'
    else:
        return f'Dual Swath ({dual_swath_mode})'


def _usable_title_part(text):
    """Return stripped title text, or '' if the user did not provide a real value."""
    if text is None:
        return ''
    part = str(text).strip()
    if not part:
        return ''
    if part.lower() in ('n/a', 'na', 'model n/a', 'ship name n/a', 'cruise n/a', 'cruise name n/a'):
        return ''
    return part


def _plot_title_sys_info(self):
    """Build 'Model - Ship - Description' using only provided, non-empty fields."""
    custom = bool(getattr(self, 'custom_info_gb', None) and self.custom_info_gb.isChecked())
    if custom:
        model = _usable_title_part(self.model_cbox.currentText() if hasattr(self, 'model_cbox') else getattr(self, 'model_name', ''))
        ship = _usable_title_part(self.ship_tb.text() if hasattr(self, 'ship_tb') else getattr(self, 'ship_name', ''))
        cruise = _usable_title_part(self.cruise_tb.text() if hasattr(self, 'cruise_tb') else getattr(self, 'cruise_name', ''))
        include_model = bool(getattr(self, 'show_model_chk', None) and self.show_model_chk.isChecked())
        include_ship = bool(getattr(self, 'show_ship_chk', None) and self.show_ship_chk.isChecked())
        include_cruise = bool(getattr(self, 'show_cruise_chk', None) and self.show_cruise_chk.isChecked())
    else:
        model = _usable_title_part(getattr(self, 'model_name', ''))
        ship = _usable_title_part(getattr(self, 'ship_name', ''))
        cruise = _usable_title_part(getattr(self, 'cruise_name', ''))
        include_model = include_ship = include_cruise = True

    parts = []
    if include_model and model:
        parts.append(model)
    if include_ship and ship:
        parts.append(ship)
    if include_cruise and cruise:
        parts.append(cruise)
    return ' - '.join(parts)


def _format_plot_title(heading, sys_info_str):
    return heading if not sys_info_str else heading + '\n' + sys_info_str


def update_axes(self):
    # adjust x and y axes and plot title
    update_system_info(self, self.det, force_update=False, fname_str_replace='_trimmed')
    update_plot_limits(self)
    update_hist_axis(self)
    # Update other plot layouts to fill canvas like depth plot
    update_other_plot_layouts(self)
    # update_data_axis(self)

    # set y limits to match across all plots
    # Use custom min depth if plot limits are enabled and min_z_tb has a value, otherwise use 0
    if self.plot_lim_gb.isChecked() and hasattr(self, 'min_z_tb') and self.min_z_tb.text():
        z_min_limit = self.z_min_custom
    else:
        z_min_limit = 0
    self.swath_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set depth axis with custom or 0 min and 1.1 times max(z)
    self.backscatter_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set backscatter yaxis to same as swath_ax
    self.pingmode_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set ping mode yaxis to same as swath_ax
    
    self.pulseform_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set pulse form yaxis to same as swath_ax
    self.swathmode_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set swath mode yaxis to same as swath_ax
    self.frequency_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set frequency yaxis to same as swath_ax
    if hasattr(self, 'speed_ax'):
        self.speed_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)
    if hasattr(self, 'speed_depth_ax'):  # depth is on the x axis of this plot
        self.speed_depth_ax.set_xlim(z_min_limit, self.swath_ax_margin * self.z_max)
        self.speed_depth_ax.set_ylim(0, self.swath_ax_margin * _max_plotted_speed(self))
    self.data_rate_ax1.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set data rate yaxis to same as swath_ax
    self.data_rate_ax2.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set ping rate yaxis to same as swath_ax
    self.hist_ax.set_ylim(z_min_limit, self.swath_ax_margin * self.z_max)  # set hist axis to same as swath_ax

    # update x limits
    print('in update_axes, setting new xlims with dr_max and pi_max =', self.dr_max, self.pi_max)
    self.swath_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    self.backscatter_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    self.pingmode_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    
    self.pulseform_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    self.swathmode_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    self.frequency_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    if hasattr(self, 'speed_ax'):
        self.speed_ax.set_xlim(-1 * self.swath_ax_margin * self.x_max, self.swath_ax_margin * self.x_max)
    self.data_rate_ax1.set_xlim(0, self.swath_ax_margin * self.dr_max)
    self.data_rate_ax2.set_xlim(0, self.swath_ax_margin * self.pi_max)

    # update plot title with provided system info only (omit empty ship/description and extra ' - ')
    sys_info_str = _plot_title_sys_info(self)

    self.title_str = _format_plot_title('Swath Width vs. Depth', sys_info_str)
    self.title_str_data = _format_plot_title('Data Rate vs. Depth', sys_info_str)
    self.title_str_backscatter = _format_plot_title('Swath Width vs. Depth - Backscatter', sys_info_str)
    self.title_str_pingmode = _format_plot_title('Swath Width vs. Depth - Depth Mode', sys_info_str)
    self.title_str_pulseform = _format_plot_title('Swath Width vs. Depth - Pulse Form', sys_info_str)
    self.title_str_swathmode = _format_plot_title('Swath Width vs. Depth - Swath Mode', sys_info_str)
    self.title_str_frequency = _format_plot_title('Swath Width vs. Depth - Frequency', sys_info_str)
    self.title_str_speed = _format_plot_title('Swath Width vs. Depth - Speed', sys_info_str)
    self.title_str_timing = _format_plot_title('Attitude Datagram Time Comparison', sys_info_str)

    self.swath_figure.suptitle(self.title_str)
    self.backscatter_figure.suptitle(self.title_str_backscatter)
    self.pingmode_figure.suptitle(self.title_str_pingmode)
    
    self.pulseform_figure.suptitle(self.title_str_pulseform)
    self.swathmode_figure.suptitle(self.title_str_swathmode)
    self.frequency_figure.suptitle(self.title_str_frequency)
    if hasattr(self, 'speed_figure'):
        self.speed_figure.suptitle(self.title_str_speed)
    self.data_figure.suptitle(self.title_str_data)
    self.time_figure.suptitle(self.title_str_timing)

    self.swath_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    self.backscatter_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    self.pingmode_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    
    self.pulseform_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    self.swathmode_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    self.frequency_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    if hasattr(self, 'speed_ax'):
        self.speed_ax.set(xlabel='Swath Coverage (m)', ylabel='Depth (m)')
    if hasattr(self, 'speed_depth_ax'):
        self.speed_depth_ax.set(xlabel='Depth (m, mean of outermost port and stbd soundings)', ylabel='Speed (kn)')
        self.speed_depth_ax.set_title('Depth vs. Speed by Depth Mode', fontsize='medium')
    self.hist_ax.set(xlabel='Pings')  #ylabel='Depth (m)')
    self.data_rate_ax1.set(xlabel='Data rate (MB/hr, from ping-to-ping bytes/s)', ylabel='Depth (m)')
    self.data_rate_ax2.set(xlabel='Ping interval (s, first swath of ping cycle)', ylabel='Depth (m)')
    self.time_ax1.set(xlabel='SKM datagram header time',
                      ylabel='Time diff (ms, SKM dg hdr - KM binary sample 0)')

    # Display a clear notice when data rate is unavailable for PKL-only sessions.
    try:
        if hasattr(self, 'data_rate_notice_artist') and self.data_rate_notice_artist is not None:
            self.data_rate_notice_artist.remove()
            self.data_rate_notice_artist = None
    except Exception:
        self.data_rate_notice_artist = None

    # Display a clear notice when only PKL-based data are loaded (no raw .all/.kmall timing source).
    try:
        if hasattr(self, 'timing_notice_artist') and self.timing_notice_artist is not None:
            self.timing_notice_artist.remove()
            self.timing_notice_artist = None
    except Exception:
        self.timing_notice_artist = None

    raw_files_loaded = any(
        isinstance(fname, str) and fname.lower().endswith(('.all', '.kmall'))
        for fname in getattr(self, 'filenames', [])
    )
    swath_pkl_loaded = any(
        isinstance(fname, str) and fname.lower().endswith('.pkl')
        for fname in getattr(self, 'filenames', [])
    ) or (hasattr(self, 'swath_pkl_file_list') and self.swath_pkl_file_list.count() > 0)
    archive_pkl_loaded = len(getattr(self, 'archive_filenames', [])) > 0 or bool(getattr(self, 'det_archive', {}))

    if (not raw_files_loaded) and (swath_pkl_loaded or archive_pkl_loaded):
        self.data_rate_notice_artist = self.data_rate_ax1.text(
            0.5, 0.5,
            'DATA RATE NOT CURRENTLY\nCALCULATED FOR SWATH/\nARCHIVE PKL DATA',
            transform=self.data_rate_ax1.transAxes,
            ha='center',
            va='center',
            fontsize=12,
            fontweight='bold',
            color='red',
            bbox=dict(facecolor='white', edgecolor='red', alpha=0.9, boxstyle='round,pad=0.35')
        )
        self.timing_notice_artist = self.time_ax1.text(
            0.5, 0.5,
            'TIMING NOT PLOTTED FOR SWATH/ARCHIVE PKL DATA',
            transform=self.time_ax1.transAxes,
            ha='center',
            va='center',
            fontsize=13,
            fontweight='bold',
            color='red',
            bbox=dict(facecolor='white', edgecolor='red', alpha=0.9, boxstyle='round,pad=0.35')
        )

    self.swath_ax.invert_yaxis()  # invert the y axis (and shared histogram axis)
    add_plot_features(self, self.swath_ax, is_archive=False)
    self.backscatter_ax.invert_yaxis()  # invert the backscatter y axis
    add_plot_features(self, self.backscatter_ax, is_archive=False)
    self.pingmode_ax.invert_yaxis()  # invert the ping mode y axis
    add_plot_features(self, self.pingmode_ax, is_archive=False)
    
    self.pulseform_ax.invert_yaxis()  # invert the pulse form y axis
    add_plot_features(self, self.pulseform_ax, is_archive=False)
    self.swathmode_ax.invert_yaxis()  # invert the swath mode y axis
    add_plot_features(self, self.swathmode_ax, is_archive=False)
    self.frequency_ax.invert_yaxis()  # invert the frequency y axis
    add_plot_features(self, self.frequency_ax, is_archive=False)
    if hasattr(self, 'speed_ax'):
        self.speed_ax.invert_yaxis()
        add_plot_features(self, self.speed_ax, is_archive=False)
    self.data_rate_ax1.invert_yaxis()
    # self.data_rate_ax2.invert_yaxis()  # shared with data_rate_ax1

    add_ref_filter_text(self)


def _custom_plot_max_depth(self):
    """Max depth for Custom Plot color scaling when max_z_tb is empty."""
    margin = getattr(self, 'swath_ax_margin', 1.1)
    if getattr(self, 'z_max_custom', 0) > 0:
        return float(self.z_max_custom)
    if getattr(self, 'z_max', 0) > 0:
        return float(self.z_max) * margin
    return 1000.0


def update_plot_limits(self):
    # Keep custom min-depth cache in sync with user edits so it persists across refreshes
    # even when custom plot limits are temporarily unchecked.
    if hasattr(self, 'min_z_tb') and self.min_z_tb.text():
        try:
            self.z_min_custom = float(self.min_z_tb.text())
        except ValueError:
            pass

    # When scaling to filtered data, do not retain old full-data custom values.
    try:
        primary_filters_on = (getattr(self, 'angle_gb', None) and self.angle_gb.isChecked()) or \
                             (getattr(self, 'depth_gb', None) and self.depth_gb.isChecked()) or \
                             (getattr(self, 'bs_gb', None) and self.bs_gb.isChecked()) or \
                             (getattr(self, 'speed_gb', None) and self.speed_gb.isChecked())
        if primary_filters_on and getattr(self, 'plot_lim_gb', None) and not self.plot_lim_gb.isChecked():
            self.x_max_custom = 0.0
            self.z_max_custom = 0.0
            if hasattr(self, 'dr_max_custom'):
                self.dr_max_custom = 0.0
            if hasattr(self, 'pi_max_custom'):
                self.pi_max_custom = 0.0
    except Exception:
        pass
    # expand custom limits to accommodate new data
    self.x_max_custom = max([self.x_max, self.x_max_custom])
    self.z_max_custom = max([self.z_max, self.z_max_custom])
    self.dr_max_custom = max([self.dr_max, self.dr_max_custom])
    self.pi_max_custom = max([self.pi_max, self.pi_max_custom])

    # Account for water depth multiple lines when they are enabled
    if self.n_wd_lines_gb.isChecked():
        n_wd_lines_max = float(self.n_wd_lines_tb_max.text())
        n_wd_lines_int = float(self.n_wd_lines_tb_int.text())
        # Calculate the maximum extent of water depth lines
        max_wd_line_extent = n_wd_lines_max * n_wd_lines_int * self.swath_ax_margin * self.z_max / 2
        # Update x_max_custom to accommodate the water depth lines
        self.x_max_custom = max([self.x_max_custom, max_wd_line_extent])
        print(f'DEBUG: update_plot_limits - WD lines enabled, max extent={max_wd_line_extent:.1f}, x_max_custom updated to {self.x_max_custom:.1f}')

    # if self.x_max > self.x_max_custom or self.z_max > self.z_max_custom:
    # 	self.plot_lim_gb.setChecked(False)
    # 	self.x_max_custom = max([self.x_max, self.x_max_custom])
    # 	self.z_max_custom = max([self.z_max, self.z_max_custom])

    if self.x_max > self.x_max_custom or self.z_max > self.z_max_custom or \
            self.dr_max > self.dr_max_custom or self.pi_max > self.pi_max_custom:
        self.plot_lim_gb.setChecked(False)
        self.x_max_custom = max([self.x_max, self.x_max_custom])
        self.z_max_custom = max([self.z_max, self.z_max_custom])
        self.dr_max_custom = max([self.dr_max, self.dr_max_custom])
        self.pi_max_custom = max([self.pi_max, self.pi_max_custom])

    if self.plot_lim_gb.isChecked():  # use custom plot limits if checked
        self.x_max_custom = int(self.max_x_tb.text()) if self.max_x_tb.text() else 0
        self.z_min_custom = int(self.min_z_tb.text()) if self.min_z_tb.text() else 0
        self.z_max_custom = int(self.max_z_tb.text()) if self.max_z_tb.text() else 0
        self.dr_max_custom = int(self.max_dr_tb.text()) if self.max_dr_tb.text() else 0
        self.pi_max_custom = int(self.max_pi_tb.text()) if self.max_pi_tb.text() else 0
        self.x_max = self.x_max_custom / self.swath_ax_margin  # divide custom limit by axis margin (multiplied later)
        self.z_max = self.z_max_custom / self.swath_ax_margin
        self.dr_max = self.dr_max_custom / self.swath_ax_margin
        self.pi_max = self.pi_max_custom / self.swath_ax_margin

    else:  # revert to automatic limits from the data if unchecked, but keep the custom numbers in text boxes
        self.plot_lim_gb.setChecked(False)
        if self.x_max_custom > 0:
            if hasattr(self, '_set_plot_limit_text'):
                self._set_plot_limit_text('max_x_tb', str(int(self.x_max_custom)))
            else:
                self.max_x_tb.setText(str(int(self.x_max_custom)))
        elif hasattr(self, 'max_x_tb'):
            if hasattr(self, '_set_plot_limit_text'):
                self._set_plot_limit_text('max_x_tb', '')
            else:
                self.max_x_tb.setText('')
        if hasattr(self, 'min_z_tb'):
            min_z_text = str(int(self.z_min_custom)) if hasattr(self, 'z_min_custom') else '0'
            if hasattr(self, '_set_plot_limit_text'):
                self._set_plot_limit_text('min_z_tb', min_z_text)
            else:
                self.min_z_tb.setText(min_z_text)
        if self.z_max_custom > 0:
            if hasattr(self, '_set_plot_limit_text'):
                self._set_plot_limit_text('max_z_tb', str(int(self.z_max_custom)))
            else:
                self.max_z_tb.setText(str(int(self.z_max_custom)))
        elif hasattr(self, 'max_z_tb'):
            if hasattr(self, '_set_plot_limit_text'):
                self._set_plot_limit_text('max_z_tb', '')
            else:
                self.max_z_tb.setText('')
        if hasattr(self, '_set_plot_limit_text'):
            self._set_plot_limit_text('max_dr_tb', str(int(self.dr_max_custom)))
            self._set_plot_limit_text('max_pi_tb', str(int(self.pi_max_custom)))
        else:
            self.max_dr_tb.setText(str(int(self.dr_max_custom)))
            self.max_pi_tb.setText(str(int(self.pi_max_custom)))

    if hasattr(self, '_sync_plot_limit_textbox_commits'):
        self._sync_plot_limit_textbox_commits()

    print('leaving update_plot_limits with self.dr_max and pi_max =', self.dr_max, self.pi_max)


def update_hist_axis(self):
    # update the sounding distribution axis and scale the swath axis accordingly
    show_hist = self.show_hist_chk.isChecked()
    n_cols = np.power(10, int(self.show_hist_chk.isChecked()))  # 1 or 10 cols for gridspec, hist in last col if shown
    gs = gridspec.GridSpec(1, n_cols, figure=self.swath_figure, left=0.07, right=0.97, bottom=0.07, top=0.93, wspace=0.15)

    # print('n_cols =', n_cols)

    # update swath axis with gridspec (slightly different indexing if n_cols > 1)
    if self.show_hist_chk.isChecked():
        self.swath_ax.set_position(gs[0:n_cols-1].get_position(self.swath_figure))
        self.swath_ax.set_subplotspec(gs[0:n_cols-1])

    else:
        self.swath_ax.set_position(gs[0].get_position(self.swath_figure))
        self.swath_ax.set_subplotspec(gs[0])

    # update hist axis with gridspec and visibility (always last column)
    self.hist_ax.set_visible(show_hist)
    self.hist_ax.set_position(gs[n_cols - 1].get_position(self.swath_figure))
    self.hist_ax.set_subplotspec(gs[n_cols - 1])
    self.hist_ax.yaxis.tick_right()
    self.hist_ax.yaxis.set_label_position("right")
    plt.setp(self.hist_ax.get_yticklabels(), visible=False)  # hide histogram depth labels for space, tidiness

    # update x axis to include next order of magnitude
    (xmin, xmax) = self.hist_ax.get_xlim()
    xmax_log = np.power(10, np.ceil(np.log10(xmax)))
    self.hist_ax.set_xlim(xmin, xmax_log)


def update_other_plot_layouts(self):
    # Update layouts for backscatter, pingmode, pulseform, swathmode, and frequency plots
    # to match depth plot layout - main plot should fill full canvas like depth plot when hist is hidden
    # Use single-row gridspec to fill full width and height, matching depth plot when histogram is off
    gs_backscatter = gridspec.GridSpec(1, 1, figure=self.backscatter_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.backscatter_ax.set_position(gs_backscatter[0].get_position(self.backscatter_figure))
    self.backscatter_ax.set_subplotspec(gs_backscatter[0])
    
    gs_pingmode = gridspec.GridSpec(1, 1, figure=self.pingmode_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.pingmode_ax.set_position(gs_pingmode[0].get_position(self.pingmode_figure))
    self.pingmode_ax.set_subplotspec(gs_pingmode[0])
    
    gs_pulseform = gridspec.GridSpec(1, 1, figure=self.pulseform_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.pulseform_ax.set_position(gs_pulseform[0].get_position(self.pulseform_figure))
    self.pulseform_ax.set_subplotspec(gs_pulseform[0])
    
    gs_swathmode = gridspec.GridSpec(1, 1, figure=self.swathmode_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.swathmode_ax.set_position(gs_swathmode[0].get_position(self.swathmode_figure))
    self.swathmode_ax.set_subplotspec(gs_swathmode[0])
    
    gs_frequency = gridspec.GridSpec(1, 1, figure=self.frequency_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.frequency_ax.set_position(gs_frequency[0].get_position(self.frequency_figure))
    self.frequency_ax.set_subplotspec(gs_frequency[0])

    update_speed_plot_layout(self)

    # Update data-rate layout (two side-by-side plots) to match top spacing in GUI/export.
    gs_data = gridspec.GridSpec(1, 2, figure=self.data_figure, left=0.07, right=0.97, bottom=0.07, top=0.93, wspace=0.20)
    self.data_rate_ax1.set_position(gs_data[0].get_position(self.data_figure))
    self.data_rate_ax1.set_subplotspec(gs_data[0])
    self.data_rate_ax2.set_position(gs_data[1].get_position(self.data_figure))
    self.data_rate_ax2.set_subplotspec(gs_data[1])

    # Match timing-tab top spacing with other plots.
    gs_timing = gridspec.GridSpec(1, 1, figure=self.time_figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
    self.time_ax1.set_position(gs_timing[0].get_position(self.time_figure))
    self.time_ax1.set_subplotspec(gs_timing[0])


def update_solid_color(self, field):  # launch solid color dialog and assign to designated color attribute
    temp_color = QtWidgets.QColorDialog.getColor()
    setattr(self, field, temp_color)  # field is either 'color' (new data) or 'color_arc' (archive data)
    refresh_plot(self, call_source='update_solid_color')


def add_grid_lines(self):
    # adjust gridlines for swath, histogram, and data rate plots
    for ax in [self.swath_ax, self.backscatter_ax, self.pingmode_ax, self.pulseform_ax, self.swathmode_ax,
               self.frequency_ax, getattr(self, 'speed_ax', None), getattr(self, 'speed_depth_ax', None),
               self.hist_ax, self.data_rate_ax1,
               self.data_rate_ax2, self.time_ax1]:
        if ax is None:
            continue
        if self.grid_lines_toggle_chk.isChecked():  # turn on grid lines
            # Make major (annotation-interval) lines more prominent than minor lines.
            ax.grid(which='major', linestyle='-', linewidth=0.8, color='black', alpha=0.85)
            ax.grid(which='minor', linestyle='-', linewidth=0.35, color='black', alpha=0.55)
            ax.minorticks_on()

        else:
            ax.grid(False)  # turn off the grid lines
            ax.minorticks_off()


def add_WD_lines(self):
    # add water-depth-multiple lines
    if self.n_wd_lines_gb.isChecked():  # plot WD lines if checked
        n_wd_lines_max = float(self.n_wd_lines_tb_max.text())
        n_wd_lines_int = float(self.n_wd_lines_tb_int.text())

        try:  # loop through multiples of WD (-port, +stbd) and plot grid lines with text
            for n in range(1, int(np.floor(n_wd_lines_max / n_wd_lines_int) + 1)):
                # print('n=', n)
                for ps in [-1, 1]:  # port/stbd multiplier
                    self.swath_ax.plot([0, ps * n * n_wd_lines_int * self.swath_ax_margin * self.z_max / 2],
                                       [0, self.swath_ax_margin * self.z_max],
                                       'k', linewidth=1)

                    x_mag = 0.9 * n * n_wd_lines_int * self.z_max / 2  # set magnitude of text locations to 90% of line end
                    y_mag = 0.9 * self.z_max

                    # keep text locations on the plot
                    if x_mag > 0.9 * self.x_max:
                        x_mag = 0.9 * self.x_max
                        y_mag = 2 * x_mag / (n * n_wd_lines_int)  # scale y location with limited x location

                    self.swath_ax.text(x_mag * ps, y_mag, str(n * n_wd_lines_int) + 'X',
                                       verticalalignment='center',
                                       horizontalalignment='center',
                                       bbox=dict(facecolor='white', edgecolor='none',
                                                 alpha=0.6, pad=0.0))

        except:
            update_log(self, 'Failure plotting WD lines')


def add_nominal_angle_lines(self):
    # add lines approximately corresponding to nominal swath angles; these are based on plot
    # geometry only and are not RX angles (e.g., due to attitude and refraction)
    if self.angle_lines_gb.isChecked():  # plot swath angle lines if checked
        try:  # loop through beam lines (-port,+stbd) and plot grid lines with text
            angle_lines_max = float(self.angle_lines_tb_max.text())
            angle_lines_int = float(self.angle_lines_tb_int.text())
            for n in range(1, int(np.floor(angle_lines_max / angle_lines_int) + 1)):
                # repeat for desired number of beam angle lines, skip 0
                for ps in [-1, 1]:  # port/stbd multiplier
                    x_line_mag = self.swath_ax_margin * self.z_max * np.tan(n * angle_lines_int * np.pi / 180)
                    y_line_mag = self.swath_ax_margin * self.z_max
                    self.swath_ax.plot([0, ps * x_line_mag], [0, y_line_mag], 'k', linewidth=1)
                    x_label_mag = 0.9 * x_line_mag  # set magnitude of text locations to 90% of line end
                    y_label_mag = 0.9 * y_line_mag

                    # keep text locations on the plot
                    if x_label_mag > 0.9 * self.x_max:
                        x_label_mag = 0.9 * self.x_max
                        y_label_mag = x_label_mag / np.tan(n * angle_lines_int * np.pi / 180)

                    self.swath_ax.text(x_label_mag * ps, y_label_mag,
                                       str(int(n * angle_lines_int)) + '\xb0',
                                       verticalalignment='center', horizontalalignment='center',
                                       bbox=dict(facecolor='white', edgecolor='none', alpha=0.6, pad=0.0))

        except:
            update_log(self, 'Failure plotting the swath angle lines')


def _clear_cbar_for_axis(self, ax):
    """Detach any stored legend/colorbar for ax before the axis is cleared."""
    if ax is None or not hasattr(self, 'cbar_dict'):
        return
    for params in self.cbar_dict.values():
        if params.get('ax') is ax and params.get('cax'):
            _safe_remove_cbar_dict_artist(params['cax'])
            params['cax'] = None


def _safe_remove_cbar_dict_artist(cax):
    """Remove a stored legend/colorbar without failing if matplotlib already dropped it."""
    if cax is None:
        return
    # Remove padded background inset used behind continuous colorbars
    bg = getattr(cax, '_swath_bg_axes', None)
    if bg is not None:
        try:
            bg.remove()
        except (KeyError, ValueError, AttributeError, NotImplementedError):
            pass
        try:
            delattr(cax, '_swath_bg_axes')
        except Exception:
            pass
    bg_patch = getattr(cax, '_swath_bg_patch', None)
    if bg_patch is not None:
        try:
            bg_patch.remove()
        except (KeyError, ValueError, AttributeError, NotImplementedError):
            pass
        try:
            delattr(cax, '_swath_bg_patch')
        except Exception:
            pass
    cid = getattr(cax, '_swath_bg_cid', None)
    if cid is not None:
        try:
            fig = getattr(getattr(cax, 'ax', None), 'figure', None) or getattr(cax, 'figure', None)
            if fig is not None and fig.canvas is not None:
                fig.canvas.mpl_disconnect(cid)
        except Exception:
            pass
        try:
            delattr(cax, '_swath_bg_cid')
        except Exception:
            pass
    try:
        cax.remove()
    except (KeyError, ValueError, AttributeError):
        try:
            if hasattr(cax, 'ax'):
                cax.ax.remove()
        except (KeyError, ValueError, AttributeError):
            pass


def _cbar_inset_ax(ax, loc=1):
    """Upper-right colorbar inset matching the original loc=1, 0.20-inch strip.

    Uses axes-fraction coords instead of mpl_toolkits AnchoredSizeLocator, which
    can access-violate on Windows when a Qt canvas is first shown or resized.
    """
    bg = getattr(ax, '_swath_bg_axes', None)
    if bg is not None:
        try:
            bg.remove()
        except Exception:
            pass
        ax._swath_bg_axes = None

    # Original: inset_axes(..., width=0.20, height='30%', loc=1) with default
    # borderpad ~0.5 em (~0.07 in). Convert that to axes fractions so the strip
    # stays in the corner on screen and in exports.
    fig_w, fig_h = ax.figure.get_size_inches()
    pos = ax.get_position()
    ax_w_in = float(pos.width) * float(fig_w)
    ax_h_in = float(pos.height) * float(fig_h)
    width_in = 0.20
    pad_in = 0.07
    height_frac = 0.30
    if ax_w_in >= 0.5:
        width_frac = width_in / ax_w_in
        pad_x = pad_in / ax_w_in
    else:
        width_frac = 0.03
        pad_x = 0.02
    if ax_h_in >= 0.5:
        pad_y = pad_in / ax_h_in
    else:
        pad_y = 0.02

    loc_key = loc.lower() if isinstance(loc, str) else loc
    if loc_key in (2, 'upper left'):
        left, bottom = pad_x, 1.0 - height_frac - pad_y
    elif loc_key in (3, 'lower left'):
        left, bottom = pad_x, pad_y
    elif loc_key in (4, 'lower right'):
        left, bottom = 1.0 - width_frac - pad_x, pad_y
    else:  # loc=1 upper right
        left, bottom = 1.0 - width_frac - pad_x, 1.0 - height_frac - pad_y
    return ax.inset_axes([left, bottom, width_frac, height_frac])


def _style_legend_or_colorbar_background(artist, alpha=0.85, parent_ax=None):
    """Apply a semi-transparent white mask behind a legend or colorbar."""
    if artist is None:
        return
    try:
        from matplotlib.legend import Legend
        if isinstance(artist, Legend):
            frame = artist.get_frame()
            frame.set_facecolor('white')
            frame.set_edgecolor('none')
            frame.set_alpha(float(alpha))
            return
    except Exception:
        pass

    # Style the colorbar axes patch only. A second stacked inset_axes behind the
    # color strip was crashing Qt/Windows on the first paint after plotting.
    cax = getattr(artist, 'ax', artist)
    if parent_ax is not None:
        bg = getattr(parent_ax, '_swath_bg_axes', None)
        if bg is not None:
            try:
                bg.remove()
            except Exception:
                pass
            parent_ax._swath_bg_axes = None
    try:
        cax.patch.set_facecolor('white')
        cax.patch.set_alpha(float(alpha))
        cax.patch.set_visible(True)
        cax.patch.set_edgecolor('none')
        cax.set_facecolor((1.0, 1.0, 1.0, float(alpha)))
    except Exception:
        pass

    # Translucent white box behind the whole colorbar (strip, tick labels and
    # title), drawn on the parent axes just under the colorbar inset.
    if parent_ax is not None and cax is not artist:
        old = getattr(artist, '_swath_bg_patch', None)
        if old is not None:
            try:
                old.remove()
            except Exception:
                pass
        try:
            box = _ColorbarBackgroundBox(cax, alpha=alpha, parent_ax=parent_ax)
            parent_ax.add_artist(box)
            artist._swath_bg_patch = box
        except Exception:
            pass


class _ColorbarBackgroundBox(patches.FancyBboxPatch):
    """Rounded translucent box that tracks a colorbar's full extent at draw time.

    The bounds are recomputed from the colorbar axes' tight bbox on every draw,
    so the box follows resizes and export figure sizes without draw callbacks.
    """

    def __init__(self, cax, alpha=0.85, pad_pt=3.0, parent_ax=None):
        super().__init__((0, 0), 1, 1, boxstyle='round,pad=0,rounding_size=4',
                         facecolor='white', edgecolor='none', alpha=float(alpha),
                         transform=transforms.IdentityTransform(), clip_on=False,
                         zorder=max(cax.get_zorder() - 0.01, 0))
        self._cax = cax
        self._parent_ax = parent_ax
        self._pad_pt = float(pad_pt)

    def draw(self, renderer):
        cax = self._cax
        if cax is None or cax.figure is None or not cax.get_visible():
            return
        try:
            bb = cax.get_tightbbox(renderer)
        except Exception:
            return
        if bb is None or not np.all(np.isfinite([bb.x0, bb.y0, bb.width, bb.height])):
            return
        pad = renderer.points_to_pixels(self._pad_pt)
        x0, y0 = bb.x0 - pad, bb.y0 - pad
        x1, y1 = bb.x1 + pad, bb.y1 + pad
        # Stay inside the plot frame so the box never hides the axis lines
        if self._parent_ax is not None:
            inset = renderer.points_to_pixels(1.0)
            pb = self._parent_ax.bbox
            x0, y0 = max(x0, pb.x0 + inset), max(y0, pb.y0 + inset)
            x1, y1 = min(x1, pb.x1 - inset), min(y1, pb.y1 - inset)
            if x1 <= x0 or y1 <= y0:
                return
        self.set_bounds(x0, y0, x1 - x0, y1 - y0)
        self.set_mutation_scale(renderer.points_to_pixels(1.0))
        super().draw(renderer)


def add_legend(self):
    # make legend or colorbar corresponding to clim (depth, backscatter) or cset (depth, swath, pulse mode)
    # for simplicity in handling the legend handles/labels for all combos of [plot axis, data loaded, color mode, and
    # data plotted on top], first apply the same legend to all plots, then update legends for the data rate plot with
    # solid color handles if the user has opted to not match color modes across all plots

    # Debug prints removed

    skip_gsf_mode = plotted_coverage_is_gsf_only(self)
    skip_speed = not should_show_speed_tab(self)
    skip_axes = set()
    if skip_gsf_mode:
        skip_axes.update((
            getattr(self, 'pingmode_ax', None),
            getattr(self, 'pulseform_ax', None),
            getattr(self, 'frequency_ax', None),
        ))
    if skip_speed:
        skip_axes.add(getattr(self, 'speed_ax', None))
    skip_axes.discard(None)

    if self.colorbar_chk.isChecked():
        # Handle each plot type separately based on the axis
        for subplot, params in self.cbar_dict.items():
            if params['ax'] == self.data_rate_ax2:
                continue  # ping interval legend handled by add_data_rate_ping_interval_legend
            if params['ax'] in skip_axes:
                continue
            if params['cax']:
                _safe_remove_cbar_dict_artist(params['cax'])
                params['cax'] = None
            
            # Determine legend type based on the axis
            if params['ax'] == self.swath_ax:
                # Coverage plot - use the main color mode and legend settings
                if hasattr(self, 'cset') and self.cset and self.last_cmode in ['ping_mode', 'pulse_form', 'swath_mode', 'frequency']:
                    # Discrete color legend for mode-based coloring
                    cbar = params['ax'].legend(handles=self.legend_handles, title=self.legend_label,
                                               fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                                               loc=params['loc'], framealpha=0.85, facecolor='white', edgecolor='none')
                elif hasattr(self, 'clim') and self.clim:
                    # Colorbar for depth or backscatter
                    clim0, clim1 = self.clim[0], self.clim[1]
                    if clim0 == clim1:
                        print('add_legend fallback: clim[0] == clim[1], expanding range')
                        clim0 -= 0.5 if clim0 != 0 else -0.5
                        clim1 += 0.5 if clim1 != 0 else 0.5
                    tickvalues = np.linspace(clim0, clim1, 11).tolist()
                    ticklabels = [str(round(10 * float(tick)) / 10) for tick in tickvalues]
                    cbaxes = _cbar_inset_ax(params['ax'], loc=params['loc'])
                    cbar = colorbar.ColorbarBase(cbaxes, cmap=self.cmap, orientation='vertical',
                                                norm=colors.Normalize(clim0, clim1),
                                                ticks=tickvalues, ticklocation=params['tickloc'])
                    cbar.ax.tick_params(labelsize=self.cbar_font_size)
                    cbar.set_label(label=self.legend_label, size=self.cbar_title_font_size)
                    cbar.set_ticklabels(ticklabels)
                    # invert colorbar axis if last data plotted on top is colored by depth
                    if self.last_cmode == 'depth':
                        cbar.ax.invert_yaxis()
                else:
                    # Solid color legend
                    cbar = _solid_color_legend(self, params['ax'], params['loc'])
            
            elif params['ax'] == self.backscatter_ax:
                # Backscatter plot - always use backscatter colorbar
                # Set backscatter-specific color limits
                backscatter_clim = [-50, -10]
                if self.bs_gb.isChecked() and self.clim_cbox.currentText() == 'Filtered data':
                    backscatter_clim = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]
                
                if backscatter_clim[0] == backscatter_clim[1]:
                    print('add_legend fallback: backscatter_clim[0] == backscatter_clim[1], expanding range')
                    backscatter_clim[0] -= 0.5 if backscatter_clim[0] != 0 else -0.5
                    backscatter_clim[1] += 0.5 if backscatter_clim[1] != 0 else 0.5
                tickvalues = np.linspace(backscatter_clim[0], backscatter_clim[1], 11).tolist()
                ticklabels = [str(round(10 * float(tick)) / 10) for tick in tickvalues]
                cbaxes = _cbar_inset_ax(params['ax'], loc=params['loc'])
                cbar = colorbar.ColorbarBase(cbaxes, cmap='rainbow', orientation='vertical', norm=colors.Normalize(backscatter_clim[0], backscatter_clim[1]), ticks=tickvalues, ticklocation=params['tickloc'])
                
                cbar.ax.tick_params(labelsize=self.cbar_font_size)
                cbar.set_label(label='Reported Backscatter (dB)', size=self.cbar_title_font_size)
                cbar.set_ticklabels(ticklabels)
            
            elif params['ax'] == self.pingmode_ax:
                # Ping mode plot - always use discrete color legend for ping modes
                # Same color set as the plot, so EM2040 depth modes and SIS 4 frequencies are both labeled correctly
                pingmode_c_set, pingmode_legend_label = _ping_mode_color_set(
                    self, _shown_modes(self, 'ping_mode'))
                pingmode_legend_handles = _mode_legend_handles(self, 'ping_mode', pingmode_c_set)
                cbar = params['ax'].legend(handles=pingmode_legend_handles, title=pingmode_legend_label,
                                           fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                                           loc=params['loc'], framealpha=0.85, facecolor='white', edgecolor='none')
            
            elif params['ax'] == self.pulseform_ax:
                # Pulse form plot - always use discrete color legend for pulse forms
                pulseform_c_set = {'CW': 'red', 'Mixed': 'limegreen', 'FM': 'blue', 'NA': NA_COLOR}
                pulseform_legend_handles = _mode_legend_handles(self, 'pulse_form', pulseform_c_set)
                cbar = params['ax'].legend(handles=pulseform_legend_handles, title='Pulse Form',
                                           fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                                           loc=params['loc'], framealpha=0.85, facecolor='white', edgecolor='none')
            
            elif params['ax'] == self.swathmode_ax:
                # Swath mode plot - use actual color mapping if available, otherwise use default
                if getattr(self, 'actual_swathmode_c_set', None):
                    swathmode_c_set = self.actual_swathmode_c_set
                else:
                    swathmode_c_set = {'Single Swath': 'red', 'Dual Swath': 'blue'}
                swathmode_legend_handles = [patches.Patch(color=c, label=l) for l, c in swathmode_c_set.items()]
                cbar = params['ax'].legend(handles=swathmode_legend_handles, title='Swath Mode',
                                           fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                                           loc=params['loc'], framealpha=0.85, facecolor='white', edgecolor='none')
            
            elif params['ax'] == self.frequency_ax:
                # Frequency plot - always use discrete color legend for frequencies
                frequency_c_set = {'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold',
                                  '70-100 kHz': 'limegreen', '40-100 kHz': 'darkturquoise', '40-70 kHz': 'blue',
                                  '30 kHz': 'indigo', '12 kHz': 'black', 'NA': NA_COLOR}
                frequency_legend_handles = _mode_legend_handles(self, 'frequency', frequency_c_set)
                cbar = params['ax'].legend(handles=frequency_legend_handles, title='Frequency',
                                           fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                                           loc=params['loc'], framealpha=0.85, facecolor='white', edgecolor='none')

            elif hasattr(self, 'speed_ax') and params['ax'] == self.speed_ax:
                speed_clim = getattr(self, 'speed_clim', [0.0, 12.0])
                if speed_clim[0] == speed_clim[1]:
                    speed_clim = [speed_clim[0] - 0.5, speed_clim[1] + 0.5]
                tickvalues = np.linspace(speed_clim[0], speed_clim[1], 11).tolist()
                ticklabels = [str(round(10 * float(tick)) / 10) for tick in tickvalues]
                cbaxes = _cbar_inset_ax(params['ax'], loc=params['loc'])
                cbar = colorbar.ColorbarBase(
                    cbaxes, cmap=_SPEED_CMAP, orientation='vertical',
                    norm=colors.Normalize(speed_clim[0], speed_clim[1]),
                    ticks=tickvalues, ticklocation=params['tickloc']
                )
                cbar.ax.tick_params(labelsize=self.cbar_font_size)
                cbar.set_label(label='Speed (kn)', size=self.cbar_title_font_size)
                cbar.set_ticklabels(ticklabels)
            
            else:
                # Data rate plots - use solid color legend
                cbar = _solid_color_legend(self, params['ax'], params['loc'])
            
            _style_legend_or_colorbar_background(cbar, alpha=0.85, parent_ax=params['ax'])
            params['cax'] = cbar  # store this colorbar

    else:  # solid color for all plots when colorbar is disabled
        print('adding solid color legend to all axes')
        for subplot, params in self.cbar_dict.items():
            if params['ax'] == self.data_rate_ax2:
                continue  # ping interval legend handled by add_data_rate_ping_interval_legend
            if params['ax'] in skip_axes:
                continue
            if params['cax']:
                _safe_remove_cbar_dict_artist(params['cax'])
                params['cax'] = None

            # sort legend handles and add legend
            cbar = _solid_color_legend(self, params['ax'], params['loc'])

            _style_legend_or_colorbar_background(cbar, alpha=0.85)
            params['cax'] = cbar  # store this colorbar


def _solid_color_legend(self, ax, loc):
    """Legend of the plotted series on ax, or None when nothing labeled is plotted (e.g. all files cleared).

    Newer matplotlib raises on an empty handles/labels pair, so skip the legend instead.
    """
    h_dict = sort_legend_labels(self, ax)
    if not h_dict:
        old = ax.get_legend()
        if old is not None:
            old.remove()
        return None
    return ax.legend(handles=list(h_dict.values()), labels=list(h_dict.keys()),
                     fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size,
                     loc=loc, framealpha=0.85, facecolor='white', edgecolor='none')


def sort_legend_labels(self, ax):
    # get reverse sort indices of legend labels to order 'New' and 'Archive' labels/handles, if loaded
    handles, labels = ax.get_legend_handles_labels()
    sort_idx = sorted(range(len(labels)), key=lambda i: labels[i], reverse=True)
    handles = [handles[i] for i in sort_idx]
    labels = [labels[i] for i in sort_idx]
    h_dict = dict(zip(labels, handles))  # make dict of labels and handles to eliminate duplicates

    # future: remove entries that have empty patches / no plotted data
    # return handles, labels
    return h_dict


def _export_point_limit_value(self):
    """Export cap from 'Max exported plotted pts', or None when the point limit is off or the field is invalid."""
    if not (getattr(self, 'pt_count_gb', None) and self.pt_count_gb.isChecked()):
        return None
    tb = getattr(self, 'max_export_count_tb', None)
    try:
        return float(tb.text()) if tb is not None and tb.text() else float(self.n_points_max_export_default)
    except (TypeError, ValueError):
        return float(self.n_points_max_export_default)


def _export_point_limit_note(self):
    """Short note for export log lines, e.g. ' (up to 150000 plotted points per data set)'."""
    limit = _export_point_limit_value(self)
    if limit is None:
        return ' (all filtered soundings plotted; point limit off)'
    return ' (up to ' + "%.0f" % limit + ' plotted points per data set)'


def _begin_export_point_limit(self):
    """Replot with the export point cap before saving; returns True if a replot was done."""
    limit = _export_point_limit_value(self)
    if limit is None:
        return False
    self.export_point_limit = limit
    update_log(self, 'Replotting with up to ' + "%.0f" % limit + ' points per data set for export... please wait...')
    refresh_plot(self, print_time=False, call_source='export_point_limit')
    return True


def _end_export_point_limit(self):
    """Back to the display point cap (the caller's final refresh_plot redraws the GUI)."""
    self.export_point_limit = None


def save_plot(self):
    if getattr(self, '_plot_refresh_running', False):  # figures are only partly drawn
        update_log(self, 'Plots are still refreshing; please save again when the refresh is done.')
        return

    # save a .PNG of the coverage plot with a suggested figure name based on system info and plot settings
    fig_str_base = 'swath_width_vs_depth_' + self.model_name.replace('MODEL ', 'MODEL_').replace(" ", "") + "_" + \
                   "_".join([s.replace(" ", "_") for s in [self.ship_name, self.cruise_name]]) + \
                   '_ref_to_' + self.ref_cbox.currentText().lower().replace(" ", "_")

    # sort out the color mode based on which dataset is displayed on top
    # Get color modes from radio button states instead of old combo boxes
    color_modes = []
    if self.new_data_color_by_type_radio.isChecked():
        color_modes.append('Color by data type')
    else:
        color_modes.append('Single color')
    if self.archive_data_color_by_type_radio.isChecked():
        color_modes.append('Color by data type')
    else:
        color_modes.append('Single color')
    color_str = color_modes[int(self.top_data_cbox.currentText() == 'Archive data')].lower().replace(" ", "_")
    fig_str = fig_str_base + '_color_by_' + color_str

    # sort out whether archive is shown and where
    if self.show_data_chk_arc.isChecked() and self.det_archive:
        if not self.show_data_chk.isChecked():
            fig_str += '_archive_only'

        else:
            fig_str += '_with_archive'

            if self.top_data_cbox.currentText() == 'Archive data':
                fig_str += '_on_top'

    if self.show_hist_chk.isChecked():
        fig_str += '_with_hist'

    fig_name = "".join([c for c in fig_str if c.isalnum() or c in ['-', '_']]) + '.png'  # replace any lingering / \ etc
    # fig_name_data = fig_str_base + '_data_rate.png'  # fig name for data rate plots
    current_path = self.plot_save_dir.replace('\\', '/')
    plot_path = QtWidgets.QFileDialog.getSaveFileName(self, 'Save coverage figure', current_path + '/' + fig_name)
    fname_out = plot_path[0]
    fname_out_data = fname_out.replace('.png', '_data_rate.png')
    if fname_out:
        _begin_export_point_limit(self)

    # Always use standard figure size when saving
    orig_size_swath = self.swath_figure.get_size_inches()
    orig_size_data = self.data_figure.get_size_inches()
    update_log(self, 'Resizing image to save... please wait...')
    self.swath_figure.set_size_inches(12, 12)
    self.data_figure.set_size_inches(12, 12)

    # Apply tight layout to reduce margins before saving
    # Use rect parameter to preserve space for title at top
    self.swath_figure.tight_layout(pad=2.0, rect=[0, 0, 1, 0.97])
    self.data_figure.tight_layout(pad=2.0, rect=[0, 0, 1, 0.97])

    try:
        self.swath_figure.savefig(fname_out,
                                  dpi=600, facecolor='w', edgecolor='k',
                                  orientation='portrait', format=None,
                                  transparent=False, bbox_inches='tight', pad_inches=0.2,
                                  metadata=None)

        self.data_figure.savefig(fname_out_data,
                                  dpi=600, facecolor='w', edgecolor='k',
                                  orientation='portrait', format=None,
                                  transparent=False, bbox_inches='tight', pad_inches=0.2,
                                  metadata=None)
    finally:
        _end_export_point_limit(self)

    # Always restore original figure size after saving
    update_log(self, 'Resetting original image size... please wait...')
    self.swath_figure.set_size_inches(orig_size_swath[0], orig_size_swath[1], forward=True)  # forward resize to GUI
    self.data_figure.set_size_inches(orig_size_data[0], orig_size_data[1], forward=True)
    refresh_plot(self, call_source='save_plot')

    # Save the directory for next time
    if fname_out:
        import os
        save_dir = os.path.dirname(fname_out)
        if save_dir:
            self.plot_save_dir = save_dir
            config = load_session_config()
            config["last_plot_save_dir"] = save_dir
            save_session_config(config)
    
    update_log(self, 'Saved figure ' + fname_out.rsplit('/')[-1] + _export_point_limit_note(self))


def save_all_plots(self):
    if getattr(self, '_plot_refresh_running', False):  # figures are only partly drawn
        update_log(self, 'Plots are still refreshing; please save again when the refresh is done.')
        return

    # save all plots (Depth, Backscatter, Depth Mode, Pulse Form, Swath Mode, Frequency) with settings
    config = load_session_config()
    last_parent_dir = getattr(self, 'last_plot_parent_dir', None) or config.get(
        "last_plot_parent_dir", getattr(self, 'plot_save_dir', os.getcwd()))
    last_directory_name = getattr(self, 'last_plot_directory_name', None) or config.get(
        "last_plot_directory_name", "swath_coverage_plots")

    # First, ask for parent directory
    parent_dir = QtWidgets.QFileDialog.getExistingDirectory(self, 'Select parent directory for saving plots',
                                                            last_parent_dir)
    if not parent_dir:
        update_log(self, 'No parent directory selected for saving all plots.')
        return
    remember_export_analysis_prefs(self, parent_dir=parent_dir)

    # Then, ask for save name
    save_name, ok = QtWidgets.QInputDialog.getText(self, 'Save Name',
                                                   'Enter a name for the plot directory:',
                                                   text=last_directory_name)
    if not ok or not save_name.strip():
        update_log(self, 'No save name provided for saving all plots.')
        return
    remember_export_analysis_prefs(self, save_name=save_name.strip())
    
    # Create the directory
    save_dir = os.path.join(parent_dir, save_name.strip())
    try:
        os.makedirs(save_dir, exist_ok=True)
        update_log(self, f'Created directory: {save_dir}')
    except Exception as e:
        update_log(self, f'Error creating directory: {str(e)}')
        return
    
    # Define plot types and their corresponding figures
    skip_gsf_mode_plots = (getattr(self, '_gsf_mode_plots_unsupported', False) or
                           plotted_coverage_is_gsf_only(self))
    plot_types = [
        ('Depth', self.swath_figure),
        ('Backscatter', self.backscatter_figure),
    ]
    if not skip_gsf_mode_plots:
        plot_types.extend([
            ('Depth_Mode', self.pingmode_figure),
            ('Pulse_Form', self.pulseform_figure),
            ('Swath_Mode', self.swathmode_figure),
            ('Frequency', self.frequency_figure),
        ])
    if hasattr(self, 'speed_figure') and should_show_speed_tab(self):
        plot_types.append(('Speed', self.speed_figure))
    elif coverage_includes_gsf(self):
        update_log(self, 'Skipping Speed export (available only for Kongsberg .all/.kmall sessions without GSF).')
    if getattr(self, 'timing_data_extracted', False):
        plot_types.append(('Timing', self.time_figure))
    if skip_gsf_mode_plots:
        update_log(self, 'Skipping Depth Mode, Pulse Form, Swath Mode, and Frequency exports (not supported for GSF-only data).')
        data_rate_export_labels = ['Depth', 'Backscatter']
        update_log(self, 'Exporting Data Rate plots colored by Depth and Backscatter only (GSF-only).')
    else:
        data_rate_export_labels = list(DATA_RATE_COLORMAP_LABELS)
    selected_data_rate_colormap = get_data_rate_colormap_label(self)
    if skip_gsf_mode_plots and selected_data_rate_colormap not in data_rate_export_labels:
        selected_data_rate_colormap = 'Depth'

    if os.path.isdir(save_dir) and os.listdir(save_dir):
        update_log(self, f'Overwriting existing export files in: {save_dir}')

    # Save filter settings and source files info
    save_settings_info(self, save_dir, save_name.strip())
    save_analysis_group_json(self, save_dir, save_name.strip())
    save_acquisition_log_csv(self, save_dir)
    
    # Replot with the export point cap (Max exported plotted pts) before saving
    _begin_export_point_limit(self)

    # Update layouts for all other plots once before saving to ensure proper canvas filling
    update_other_plot_layouts(self)
    
    # Save each plot with same dimensions and layout as depth plot
    saved_count = 0
    
    # Always use standard size when saving - store original figure sizes
    original_sizes = {}
    update_log(self, 'Resizing images to save... please wait...')
    for plot_type, figure in plot_types:
        original_sizes[plot_type] = figure.get_size_inches()
        figure.set_size_inches(12, 12)
    original_sizes['Data_Rate'] = self.data_figure.get_size_inches()
    self.data_figure.set_size_inches(12, 12)
    
    for plot_type, figure in plot_types:
        try:
            # Build filename with simple prefix + plot type format
            filename = f"{save_name.strip()}_{plot_type}.png"
            filepath = os.path.join(save_dir, filename)
            
            # Get the axis for this plot type to enforce limits
            ax_map = {
                'Depth': self.swath_ax,
                'Backscatter': self.backscatter_ax,
                'Depth_Mode': self.pingmode_ax,
                'Pulse_Form': self.pulseform_ax,
                'Swath_Mode': self.swathmode_ax,
                'Frequency': self.frequency_ax,
                'Speed': getattr(self, 'speed_ax', None),
                'Timing': self.time_ax1
            }
            ax = ax_map.get(plot_type)
            
            # Store and re-apply axis limits to prevent expansion from angle/water depth lines
            if ax and plot_type in ['Backscatter', 'Depth_Mode', 'Pulse_Form', 'Swath_Mode', 'Frequency', 'Speed']:
                xlim = ax.get_xlim()
                ylim = ax.get_ylim()
                # Clip all plot elements to axis bounds to prevent bbox expansion
                ax.set_xlim(xlim)
                ax.set_ylim(ylim)
                ax.set_autoscale_on(False)
                # Enable clipping for all artists on this axis
                for artist in ax.get_children():
                    if hasattr(artist, 'set_clip_path'):
                        artist.set_clip_path(ax.patch)
                    elif hasattr(artist, 'set_clip_box'):
                        artist.set_clip_box(ax.bbox)
            
            # Apply tight layout to reduce margins before saving
            # Use rect parameter to preserve space for title at top
            figure.tight_layout(pad=2.0, rect=[0, 0, 1, 0.97])
            
            # Re-apply layouts and limits for other plots to match Depth plot behavior
            if plot_type in ['Backscatter', 'Depth_Mode', 'Pulse_Form', 'Swath_Mode', 'Frequency', 'Speed']:
                # Re-apply axis limits after tight_layout
                ax.set_xlim(xlim)
                ax.set_ylim(ylim)
                ax.set_autoscale_on(False)
                # Re-apply gridspec layout like Depth plot does
                if plot_type == 'Speed':  # two plots in this figure
                    update_speed_plot_layout(self)
                else:
                    gs = gridspec.GridSpec(1, 1, figure=figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
                    ax.set_position(gs[0].get_position(figure))
                    ax.set_subplotspec(gs[0])
            elif plot_type == 'Timing':
                # Keep export layout for Timing tab consistent with GUI spacing.
                gs_timing = gridspec.GridSpec(1, 1, figure=figure, left=0.07, right=0.97, bottom=0.07, top=0.93)
                self.time_ax1.set_position(gs_timing[0].get_position(figure))
                self.time_ax1.set_subplotspec(gs_timing[0])
            
            # Save with tight bounding box to remove extra whitespace
            figure.savefig(filepath,
                          dpi=600, facecolor='w', edgecolor='k',
                          orientation='portrait', format=None,
                          transparent=False, bbox_inches='tight', pad_inches=0.2,
                          metadata=None)
            
            update_log(self, f'Saved {plot_type} plot: {filename}')
            saved_count += 1
            
        except Exception as e:
            import traceback
            error_details = traceback.format_exc()
            update_log(self, f'Error saving {plot_type} plot: {str(e)}')
            update_log(self, f'Error details: {error_details}')

    for colormap_label in data_rate_export_labels:
        try:
            refresh_data_rate_plots(self, dr_colormap=colormap_label)
            self.data_figure.tight_layout(pad=2.0, rect=[0, 0, 1, 0.97])
            gs_data = gridspec.GridSpec(1, 2, figure=self.data_figure, left=0.07, right=0.97, bottom=0.07, top=0.93, wspace=0.20)
            self.data_rate_ax1.set_position(gs_data[0].get_position(self.data_figure))
            self.data_rate_ax1.set_subplotspec(gs_data[0])
            self.data_rate_ax2.set_position(gs_data[1].get_position(self.data_figure))
            self.data_rate_ax2.set_subplotspec(gs_data[1])
            suffix = DATA_RATE_COLORMAP_EXPORT_SUFFIX[colormap_label]
            filename = f"{save_name.strip()}_Data_Rate_{suffix}.png"
            filepath = os.path.join(save_dir, filename)
            self.data_figure.savefig(filepath,
                                     dpi=600, facecolor='w', edgecolor='k',
                                     orientation='portrait', format=None,
                                     transparent=False, bbox_inches='tight', pad_inches=0.2,
                                     metadata=None)
            update_log(self, f'Saved Data Rate plot ({colormap_label}): {filename}')
            saved_count += 1
        except Exception as e:
            import traceback
            error_details = traceback.format_exc()
            update_log(self, f'Error saving Data Rate plot ({colormap_label}): {str(e)}')
            update_log(self, f'Error details: {error_details}')

    refresh_data_rate_plots(self, dr_colormap=selected_data_rate_colormap)
    
    # Always restore original figure sizes after saving, then refresh once for the GUI
    _end_export_point_limit(self)
    update_log(self, 'Resetting original image sizes... please wait...')
    for plot_type, figure in plot_types:
        if plot_type in original_sizes:
            figure.set_size_inches(original_sizes[plot_type][0], original_sizes[plot_type][1], forward=True)
    if 'Data_Rate' in original_sizes:
        self.data_figure.set_size_inches(original_sizes['Data_Rate'][0], original_sizes['Data_Rate'][1], forward=True)

    refresh_plot(self, print_time=False, call_source='save_all_plots')

    remember_export_analysis_prefs(self, parent_dir=parent_dir, save_name=save_name.strip())

    update_log(self, f'Successfully exported analysis group with {saved_count} out of {len(plot_types) + len(data_rate_export_labels)} plots to: {save_dir}'
                     + _export_point_limit_note(self))


def _unique_spec_display_name(self, basename):
    """Return a list/spec dict key that is unique among loaded spec curves."""
    if not hasattr(self, 'spec_file_list'):
        return basename
    existing = {self.spec_file_list.item(i).text() for i in range(self.spec_file_list.count())}
    if basename not in existing:
        return basename
    stem, ext = os.path.splitext(basename)
    n = 2
    while True:
        candidate = f"{stem}_{n}{ext}"
        if candidate not in existing:
            return candidate
        n += 1


def _get_loaded_spec_curve_paths(self):
    """Return full paths for each spec curve in list order."""
    paths = []
    if not hasattr(self, 'spec_file_list'):
        return paths
    spec_source_paths = getattr(self, 'spec_source_paths', {})
    for i in range(self.spec_file_list.count()):
        item = self.spec_file_list.item(i)
        display_name = item.text()
        path = item.data(1)
        if path:
            path = os.path.normpath(str(path))
        if not path or not os.path.isfile(path):
            path = spec_source_paths.get(display_name)
            if path:
                path = os.path.normpath(str(path))
        if (not path or not os.path.isfile(path)) and os.path.isfile(display_name):
            path = os.path.normpath(display_name)
        if path and os.path.isfile(path):
            paths.append(path)
    return paths


def _collect_spec_curve_files_for_export(self, export_dir=None):
    """Collect spec curve paths for analysis export; optionally copy into export_dir/spec_curves."""
    source_paths = _get_loaded_spec_curve_paths(self)
    if not source_paths:
        return []

    if not export_dir:
        return source_paths

    export_subdir = os.path.join(export_dir, 'spec_curves')
    os.makedirs(export_subdir, exist_ok=True)
    exported_paths = []
    used_names = set()

    for source_path in source_paths:
        base = os.path.basename(source_path)
        dest_name = base
        stem, ext = os.path.splitext(base)
        n = 2
        while dest_name.lower() in used_names:
            dest_name = f"{stem}_{n}{ext}"
            n += 1
        used_names.add(dest_name.lower())
        dest_path = os.path.join(export_subdir, dest_name)
        try:
            shutil.copy2(source_path, dest_path)
            exported_paths.append(os.path.join('spec_curves', dest_name).replace('\\', '/'))
        except Exception as e:
            update_log(self, f'Error copying spec curve {base}: {str(e)}')
            exported_paths.append(source_path)

    if exported_paths:
        update_log(self, f'Exported {len(exported_paths)} spec curve file(s) to spec_curves/')
    return exported_paths


def _resolve_analysis_source_path(path, json_dir):
    """Resolve an exported source path, preferring paths relative to the analysis JSON directory."""
    if not path:
        return path
    path_str = str(path)
    if os.path.isfile(path_str):
        return normalize_stored_path(path_str)
    rel_path = path_str.replace('\\', '/')
    if json_dir:
        candidate = os.path.normpath(os.path.join(json_dir, rel_path.replace('/', os.sep)))
        if os.path.isfile(candidate):
            return normalize_stored_path(candidate)
    return path_str


def _collect_analysis_source_files(self, export_dir=None):
    def _list_from_widget(widget_attr, original_paths_attr=None, data_role=None):
        files = []
        if not hasattr(self, widget_attr):
            return files

        widget = getattr(self, widget_attr)
        original_paths = getattr(self, original_paths_attr, {}) if original_paths_attr else {}
        for i in range(widget.count()):
            item = widget.item(i)
            item_text = item.text()
            if data_role is not None:
                role_data = item.data(data_role)
                if role_data:
                    item_text = role_data
            if original_paths_attr and isinstance(original_paths, dict):
                item_text = original_paths.get(i, item_text)
            if item_text:
                files.append(item_text)
        return files

    raw_files = _list_from_widget('file_list', data_role=1)
    swath_pkl_files = _list_from_widget('swath_pkl_file_list', 'original_swath_pkl_paths')
    archive_pkl_files = list(getattr(self, 'archive_filenames', []))
    if not archive_pkl_files:
        archive_pkl_files = _list_from_widget('archive_file_list', 'original_archive_paths')

    spec_curve_files = _collect_spec_curve_files_for_export(self, export_dir)

    return {
        'raw_files': raw_files,
        'swath_pkl_files': swath_pkl_files,
        'archive_pkl_files': archive_pkl_files,
        'spec_curve_files': spec_curve_files
    }


def _collect_analysis_settings(self):
    return {
        'system_information': {
            'model': self.model_name,
            'ship': self.ship_name,
            'cruise': self.cruise_name,
            'depth_reference': self.ref_cbox.currentText(),
            'use_custom_system_information': self.custom_info_gb.isChecked() if hasattr(self, 'custom_info_gb') else False,
            'show_model_in_title': self.show_model_chk.isChecked() if hasattr(self, 'show_model_chk') else True,
            'show_ship_in_title': self.show_ship_chk.isChecked() if hasattr(self, 'show_ship_chk') else True,
            'show_cruise_in_title': self.show_cruise_chk.isChecked() if hasattr(self, 'show_cruise_chk') else True
        },
        'filter_settings': {
            'angle_filter_enabled': self.angle_gb.isChecked() if hasattr(self, 'angle_gb') else True,
            'angle_range_deg': {'min': self.min_angle_tb.text(), 'max': self.max_angle_tb.text()},
            'depth_filter_enabled': self.depth_gb.isChecked() if hasattr(self, 'depth_gb') else True,
            'depth_range_new_m': {'min': self.min_depth_tb.text(), 'max': self.max_depth_tb.text()},
            'depth_range_archive_m': {'min': self.min_depth_arc_tb.text(), 'max': self.max_depth_arc_tb.text()},
            'width_filter_enabled': self.width_gb.isChecked() if hasattr(self, 'width_gb') else True,
            'width_range_new_m': {'min': self.min_width_tb.text(), 'max': self.max_width_tb.text()},
            'width_range_archive_m': {'min': self.min_width_arc_tb.text(), 'max': self.max_width_arc_tb.text()},
            'backscatter_filter_enabled': self.bs_gb.isChecked() if hasattr(self, 'bs_gb') else True,
            'backscatter_range_db': {'min': self.min_bs_tb.text(), 'max': self.max_bs_tb.text()},
            'speed_filter_enabled': self.speed_gb.isChecked() if hasattr(self, 'speed_gb') else False,
            'speed_range_kn': {'min': self.min_speed_tb.text(), 'max': self.max_speed_tb.text()},
            'ping_interval_filter_enabled': self.ping_int_gb.isChecked() if hasattr(self, 'ping_int_gb') else True,
            'ping_interval_range_sec': {'min': self.min_ping_int_tb.text(), 'max': self.max_ping_int_tb.text()},
            'point_count_limit_enabled': self.pt_count_gb.isChecked() if hasattr(self, 'pt_count_gb') else True,
            'max_plotted_points': self.max_count_tb.text(),
            'decimation_factor': self.dec_fac_tb.text(),
            'max_exported_plotted_points': (self.max_export_count_tb.text()
                                            if hasattr(self, 'max_export_count_tb') else None),
            'keep_outer_soundings': (self.keep_outer_soundings_chk.isChecked()
                                     if hasattr(self, 'keep_outer_soundings_chk') else True),
            'rt_angle_filter_enabled': self.rtp_angle_gb.isChecked() if hasattr(self, 'rtp_angle_gb') else True,
            'rt_angle_buffer_deg': self.rtp_angle_buffer_tb.text(),
            'rt_coverage_filter_enabled': self.rtp_cov_gb.isChecked() if hasattr(self, 'rtp_cov_gb') else True,
            'rt_coverage_buffer_m': self.rtp_cov_buffer_tb.text()
        },
        'plot_settings': {
            'point_size': self.pt_size_cbox.currentText(),
            'point_opacity_percent': self.pt_alpha_cbox.currentText(),
            'show_swath_angle_lines': self.angle_lines_gb.isChecked() if hasattr(self, 'angle_lines_gb') else False,
            'swath_angle_lines_max_deg': self.angle_lines_tb_max.text() if hasattr(self, 'angle_lines_tb_max') else '',
            'swath_angle_lines_interval_deg': self.angle_lines_tb_int.text() if hasattr(self, 'angle_lines_tb_int') else '',
            'show_water_depth_multiple_lines': self.n_wd_lines_gb.isChecked() if hasattr(self, 'n_wd_lines_gb') else False,
            'water_depth_multiple_lines_max': self.n_wd_lines_tb_max.text() if hasattr(self, 'n_wd_lines_tb_max') else '',
            'water_depth_multiple_lines_interval': self.n_wd_lines_tb_int.text() if hasattr(self, 'n_wd_lines_tb_int') else '',
            'fixed_color_limits': {
                'min': self.min_clim_tb.text(),
                'max': self.max_clim_tb.text()
            },
            'set_color_scale_from_filters': self.clim_filter_chk.isChecked() if hasattr(self, 'clim_filter_chk') else False,
            'show_grid_lines': self.grid_lines_toggle_chk.isChecked(),
            'show_colorbar_legend': self.colorbar_chk.isChecked(),
            'show_histogram': self.show_hist_chk.isChecked(),
            'show_coverage_trend': self.show_coverage_trend_chk.isChecked(),
            'show_speed_depth_plot': self.show_speed_depth_chk.isChecked(),
            'show_reference_filter_text': self.show_ref_fil_chk.isChecked() if hasattr(self, 'show_ref_fil_chk') else False,
            'show_specification_lines': self.spec_chk.isChecked() if hasattr(self, 'spec_chk') else False,
            'show_spec_legend': self.show_spec_legend_chk.isChecked() if hasattr(self, 'show_spec_legend_chk') else False,
            'apply_color_modes_to_data_plots': self.match_data_cmodes_chk.isChecked() if hasattr(self, 'match_data_cmodes_chk') else True,
            'show_swath_data': self.show_data_chk.isChecked(),
            'show_archive_data': self.show_data_chk_arc.isChecked(),
            'top_data': self.top_data_cbox.currentText(),
            'color_scale': self.clim_cbox.currentText(),
            'data_rate_colormap': get_data_rate_colormap_label(self),
            'new_data_color_mode': 'by_type' if self.new_data_color_by_type_radio.isChecked() else 'single_color',
            'archive_data_color_mode': 'by_type' if self.archive_data_color_by_type_radio.isChecked() else 'single_color',
            'new_data_single_color': self.color.name() if hasattr(self, 'color') and hasattr(self.color, 'name') else None,
            'archive_data_single_color': self.color_arc.name() if hasattr(self, 'color_arc') and hasattr(self.color_arc, 'name') else None,
            'custom_plot_limits': {
                'enabled': self.plot_lim_gb.isChecked() if hasattr(self, 'plot_lim_gb') else False,
                'min_depth_m': self.min_z_tb.text() if hasattr(self, 'min_z_tb') else '',
                'max_depth_m': self.max_z_tb.text(),
                'max_width_m': self.max_x_tb.text(),
                'max_data_rate': self.max_dr_tb.text(),
                'max_ping_interval': self.max_pi_tb.text()
            }
        },
        'process_settings': {
            'save_index_file': save_index_file_enabled(self),
            'use_custom_index_dir': bool(getattr(self, 'index_dir_chk', None) and self.index_dir_chk.isChecked()),
            'index_dir': kmall_index_dir(self) or (getattr(self, 'index_dir', '') or ''),
            'extract_timing': bool(getattr(self, 'extract_timing_chk', None) and self.extract_timing_chk.isChecked())
        }
    }


def save_analysis_group_json(self, save_dir, save_name):
    analysis_file = os.path.join(save_dir, f"{save_name}_analysis_group.json")
    analysis_payload = {
        'analysis_group_version': '1.1',
        'exported_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'source_files': _collect_analysis_source_files(self, export_dir=save_dir)
    }
    analysis_payload.update(_collect_analysis_settings(self))

    try:
        with open(analysis_file, 'w', encoding='utf-8') as f:
            json.dump(analysis_payload, f, indent=2)
        update_log(self, f'Saved analysis group JSON: {os.path.basename(analysis_file)}')
    except Exception as e:
        update_log(self, f'Error saving analysis group JSON: {str(e)}')


def save_settings_info(self, save_dir, save_name):
    # Save filter settings and source files information
    settings_file = os.path.join(save_dir, f"{save_name}_settings.txt")
    
    try:
        def _write_file_section(file_obj, title, files):
            file_obj.write(f"{title}:\n")
            file_obj.write("-" * (len(title) + 1) + "\n")
            if files:
                for idx, file_path in enumerate(files, 1):
                    file_obj.write(f"{idx}. {file_path}\n")
            else:
                file_obj.write("None loaded\n")
            file_obj.write("\n")

        with open(settings_file, 'w') as f:
            f.write("SWATH COVERAGE PLOTTER - SETTINGS AND SOURCE FILES\n")
            f.write("=" * 60 + "\n\n")
            
            # System information
            f.write("SYSTEM INFORMATION:\n")
            f.write("-" * 20 + "\n")
            f.write(f"Model: {self.model_name}\n")
            f.write(f"Ship: {self.ship_name}\n")
            f.write(f"Cruise: {self.cruise_name}\n")
            f.write(f"Depth Reference: {self.ref_cbox.currentText()}\n\n")
            
            # Source files by type
            f.write("SOURCE FILES:\n")
            f.write("-" * 15 + "\n")
            source_files = _collect_analysis_source_files(self, export_dir=save_dir)
            raw_files = source_files.get('raw_files', [])
            swath_pkl_files = source_files.get('swath_pkl_files', [])
            archive_pkl_files = source_files.get('archive_pkl_files', [])
            spec_curve_files = source_files.get('spec_curve_files', [])

            _write_file_section(f, "Raw Files", raw_files)
            _write_file_section(f, "Swath PKL Files", swath_pkl_files)
            _write_file_section(f, "Archive PKL Files", archive_pkl_files)
            _write_file_section(f, "Spec Curve Files", spec_curve_files)
            
            # Filter settings
            f.write("FILTER SETTINGS:\n")
            f.write("-" * 18 + "\n")
            f.write(f"Angle Range: {self.min_angle_tb.text()} - {self.max_angle_tb.text()} degrees\n")
            f.write(f"Depth Range (New): {self.min_depth_tb.text()} - {self.max_depth_tb.text()} m\n")
            f.write(f"Depth Range (Archive): {self.min_depth_arc_tb.text()} - {self.max_depth_arc_tb.text()} m\n")
            f.write(f"Backscatter Range: {self.min_bs_tb.text()} - {self.max_bs_tb.text()} dB\n")
            f.write(f"Speed Range: {self.min_speed_tb.text()} - {self.max_speed_tb.text()} kn\n")
            f.write(f"Ping Interval Range: {self.min_ping_int_tb.text()} - {self.max_ping_int_tb.text()} sec\n")
            f.write(f"Max Plotted Points: {self.max_count_tb.text()}\n")
            f.write(f"Decimation Factor: {self.dec_fac_tb.text()}\n")
            if hasattr(self, 'max_export_count_tb'):
                f.write(f"Max Exported Plotted Points: {self.max_export_count_tb.text()}\n")
            if hasattr(self, 'keep_outer_soundings_chk'):
                f.write(f"Always Keep Outmost Soundings: {self.keep_outer_soundings_chk.isChecked()}\n")
            f.write(f"RT Angle Buffer: {self.rtp_angle_buffer_tb.text()} deg\n")
            f.write(f"RT Coverage Buffer: {self.rtp_cov_buffer_tb.text()} m\n\n")
            
            # Plot settings
            f.write("PLOT SETTINGS:\n")
            f.write("-" * 16 + "\n")
            f.write(f"Point Size: {self.pt_size_cbox.currentText()}\n")
            f.write(f"Point Opacity: {self.pt_alpha_cbox.currentText()}%\n")
            f.write(f"Show Grid Lines: {self.grid_lines_toggle_chk.isChecked()}\n")
            f.write(f"Show Colorbar/Legend: {self.colorbar_chk.isChecked()}\n")
            f.write(f"Show Histogram: {self.show_hist_chk.isChecked()}\n")
            f.write(f"Show Coverage Trend: {self.show_coverage_trend_chk.isChecked()}\n")
            f.write(f"Show Depth vs. Speed Plot: {self.show_speed_depth_chk.isChecked()}\n")
            f.write(f"Show Swath Data: {self.show_data_chk.isChecked()}\n")
            f.write(f"Show Archive Data: {self.show_data_chk_arc.isChecked()}\n")
            f.write(f"Top Data: {self.top_data_cbox.currentText()}\n")
            f.write(f"Color Scale: {self.clim_cbox.currentText()}\n")
            if hasattr(self, 'data_rate_cmap_cbox'):
                f.write(f"Data Rate Colormap: {get_data_rate_colormap_label(self)}\n")
            
            # Color modes
            f.write("\nCOLOR MODES:\n")
            f.write("-" * 13 + "\n")
            if self.new_data_color_by_type_radio.isChecked():
                f.write("New Data: Color by data type\n")
            else:
                f.write("New Data: Single color\n")
            if self.archive_data_color_by_type_radio.isChecked():
                f.write("Archive Data: Color by data type\n")
            else:
                f.write("Archive Data: Single color\n")
            
            # Custom plot limits
            f.write("\nCUSTOM PLOT LIMITS:\n")
            f.write("-" * 21 + "\n")
            f.write(f"Max Depth: {self.max_z_tb.text()} m\n")
            f.write(f"Max Width: {self.max_x_tb.text()} m\n")
            f.write(f"Max Data Rate: {self.max_dr_tb.text()}\n")
            f.write(f"Max Ping Interval: {self.max_pi_tb.text()}\n")

            f.write("\nPROCESS SETTINGS:\n")
            f.write("-" * 19 + "\n")
            f.write(f"Save Index: {save_index_file_enabled(self)}\n")
            index_dir = kmall_index_dir(self)
            if index_dir:
                f.write(f"Index Directory: {index_dir}\n")
            elif hasattr(self, 'index_dir_chk'):
                f.write("Index Directory: next to KMALL sources\n")
            if hasattr(self, 'extract_timing_chk'):
                f.write(f"Extract Timing: {self.extract_timing_chk.isChecked()}\n")
            
            # Save timestamp
            f.write(f"\nSaved on: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        
        update_log(self, f'Saved settings and source files info: {os.path.basename(settings_file)}')
        
    except Exception as e:
        update_log(self, f'Error saving settings info: {str(e)}')


def _set_combobox_text(combo_widget, value):
    if value is None:
        return
    text_value = str(value)
    idx = combo_widget.findText(text_value, Qt.MatchFlag.MatchFixedString)
    if idx >= 0:
        combo_widget.setCurrentIndex(idx)


def _apply_analysis_settings(self, payload):
    system_info = payload.get('system_information', {})
    filter_settings = payload.get('filter_settings', {})
    plot_settings = payload.get('plot_settings', {})
    process_settings = payload.get('process_settings', {})

    if hasattr(self, 'save_index_chk') and process_settings.get('save_index_file') is not None:
        self.save_index_chk.setChecked(bool(process_settings.get('save_index_file')))
    if process_settings.get('index_dir') is not None:
        self.index_dir = str(process_settings.get('index_dir') or '')
        if hasattr(self, 'index_dir_tb'):
            self.index_dir_tb.setText(self.index_dir)
    if hasattr(self, 'index_dir_chk') and process_settings.get('use_custom_index_dir') is not None:
        self.index_dir_chk.blockSignals(True)
        self.index_dir_chk.setChecked(bool(process_settings.get('use_custom_index_dir')))
        self.index_dir_chk.blockSignals(False)
        if hasattr(self, '_set_index_dir_controls_enabled'):
            self._set_index_dir_controls_enabled(self.index_dir_chk.isChecked())
        if hasattr(self, '_save_index_dir_prefs'):
            self._save_index_dir_prefs()
    if hasattr(self, 'extract_timing_chk') and process_settings.get('extract_timing') is not None:
        self.extract_timing_chk.setChecked(bool(process_settings.get('extract_timing')))
        update_timing_tab_visibility(self)

    # System information
    if hasattr(self, 'model_cbox'):
        _set_combobox_text(self.model_cbox, system_info.get('model'))
        self.model_name = self.model_cbox.currentText()
    if hasattr(self, 'custom_info_gb') and system_info.get('use_custom_system_information') is not None:
        self.custom_info_gb.setChecked(bool(system_info.get('use_custom_system_information')))
    if hasattr(self, 'show_model_chk') and system_info.get('show_model_in_title') is not None:
        self.show_model_chk.setChecked(bool(system_info.get('show_model_in_title')))
    if hasattr(self, 'show_ship_chk') and system_info.get('show_ship_in_title') is not None:
        self.show_ship_chk.setChecked(bool(system_info.get('show_ship_in_title')))
    if hasattr(self, 'show_cruise_chk') and system_info.get('show_cruise_in_title') is not None:
        self.show_cruise_chk.setChecked(bool(system_info.get('show_cruise_in_title')))
    if hasattr(self, 'ship_tb') and system_info.get('ship') is not None:
        self.ship_tb.setText(str(system_info.get('ship')))
        self.ship_name = self.ship_tb.text()
    if hasattr(self, 'cruise_tb') and system_info.get('cruise') is not None:
        self.cruise_tb.setText(str(system_info.get('cruise')))
        self.cruise_name = self.cruise_tb.text()
    if hasattr(self, 'ref_cbox'):
        _set_combobox_text(self.ref_cbox, system_info.get('depth_reference'))

    # Filter settings
    angle_range = filter_settings.get('angle_range_deg', {})
    depth_new = filter_settings.get('depth_range_new_m', {})
    depth_arc = filter_settings.get('depth_range_archive_m', {})
    width_new = filter_settings.get('width_range_new_m', {})
    width_arc = filter_settings.get('width_range_archive_m', {})
    bs_range = filter_settings.get('backscatter_range_db', {})
    speed_range = filter_settings.get('speed_range_kn', {})
    ping_range = filter_settings.get('ping_interval_range_sec', {})

    if hasattr(self, 'angle_gb') and filter_settings.get('angle_filter_enabled') is not None:
        self.angle_gb.setChecked(bool(filter_settings.get('angle_filter_enabled')))
    if hasattr(self, 'min_angle_tb') and angle_range.get('min') is not None:
        self.min_angle_tb.setText(str(angle_range.get('min')))
    if hasattr(self, 'max_angle_tb') and angle_range.get('max') is not None:
        self.max_angle_tb.setText(str(angle_range.get('max')))
    if hasattr(self, 'depth_gb') and filter_settings.get('depth_filter_enabled') is not None:
        self.depth_gb.setChecked(bool(filter_settings.get('depth_filter_enabled')))
    if hasattr(self, 'min_depth_tb') and depth_new.get('min') is not None:
        self.min_depth_tb.setText(str(depth_new.get('min')))
    if hasattr(self, 'max_depth_tb') and depth_new.get('max') is not None:
        self.max_depth_tb.setText(str(depth_new.get('max')))
    if hasattr(self, 'min_depth_arc_tb') and depth_arc.get('min') is not None:
        self.min_depth_arc_tb.setText(str(depth_arc.get('min')))
    if hasattr(self, 'max_depth_arc_tb') and depth_arc.get('max') is not None:
        self.max_depth_arc_tb.setText(str(depth_arc.get('max')))
    if hasattr(self, 'width_gb') and filter_settings.get('width_filter_enabled') is not None:
        self.width_gb.setChecked(bool(filter_settings.get('width_filter_enabled')))
    if hasattr(self, 'min_width_tb') and width_new.get('min') is not None:
        self.min_width_tb.setText(str(width_new.get('min')))
    if hasattr(self, 'max_width_tb') and width_new.get('max') is not None:
        self.max_width_tb.setText(str(width_new.get('max')))
    if hasattr(self, 'min_width_arc_tb') and width_arc.get('min') is not None:
        self.min_width_arc_tb.setText(str(width_arc.get('min')))
    if hasattr(self, 'max_width_arc_tb') and width_arc.get('max') is not None:
        self.max_width_arc_tb.setText(str(width_arc.get('max')))
    if hasattr(self, 'bs_gb') and filter_settings.get('backscatter_filter_enabled') is not None:
        self.bs_gb.setChecked(bool(filter_settings.get('backscatter_filter_enabled')))
    if hasattr(self, 'min_bs_tb') and bs_range.get('min') is not None:
        self.min_bs_tb.setText(str(bs_range.get('min')))
    if hasattr(self, 'max_bs_tb') and bs_range.get('max') is not None:
        self.max_bs_tb.setText(str(bs_range.get('max')))
    if hasattr(self, 'speed_gb') and filter_settings.get('speed_filter_enabled') is not None:
        self.speed_gb.setChecked(bool(filter_settings.get('speed_filter_enabled')))
    if hasattr(self, 'min_speed_tb') and speed_range.get('min') is not None:
        self.min_speed_tb.setText(str(speed_range.get('min')))
    if hasattr(self, 'max_speed_tb') and speed_range.get('max') is not None:
        self.max_speed_tb.setText(str(speed_range.get('max')))
    if hasattr(self, 'ping_int_gb') and filter_settings.get('ping_interval_filter_enabled') is not None:
        self.ping_int_gb.setChecked(bool(filter_settings.get('ping_interval_filter_enabled')))
    if hasattr(self, 'min_ping_int_tb') and ping_range.get('min') is not None:
        self.min_ping_int_tb.setText(str(ping_range.get('min')))
    if hasattr(self, 'max_ping_int_tb') and ping_range.get('max') is not None:
        self.max_ping_int_tb.setText(str(ping_range.get('max')))
    if hasattr(self, 'max_count_tb') and filter_settings.get('max_plotted_points') is not None:
        self.max_count_tb.setText(str(filter_settings.get('max_plotted_points')))
    if hasattr(self, 'pt_count_gb') and filter_settings.get('point_count_limit_enabled') is not None:
        self.pt_count_gb.setChecked(bool(filter_settings.get('point_count_limit_enabled')))
    if hasattr(self, 'dec_fac_tb') and filter_settings.get('decimation_factor') is not None:
        self.dec_fac_tb.setText(str(filter_settings.get('decimation_factor')))
    if hasattr(self, 'max_export_count_tb') and filter_settings.get('max_exported_plotted_points') is not None:
        self.max_export_count_tb.setText(str(filter_settings.get('max_exported_plotted_points')))
    if hasattr(self, 'keep_outer_soundings_chk') and filter_settings.get('keep_outer_soundings') is not None:
        self.keep_outer_soundings_chk.setChecked(bool(filter_settings.get('keep_outer_soundings')))
    if hasattr(self, 'rtp_angle_gb') and filter_settings.get('rt_angle_filter_enabled') is not None:
        self.rtp_angle_gb.setChecked(bool(filter_settings.get('rt_angle_filter_enabled')))
    if hasattr(self, 'rtp_angle_buffer_tb') and filter_settings.get('rt_angle_buffer_deg') is not None:
        self.rtp_angle_buffer_tb.setText(str(filter_settings.get('rt_angle_buffer_deg')))
    if hasattr(self, 'rtp_cov_gb') and filter_settings.get('rt_coverage_filter_enabled') is not None:
        self.rtp_cov_gb.setChecked(bool(filter_settings.get('rt_coverage_filter_enabled')))
    if hasattr(self, 'rtp_cov_buffer_tb') and filter_settings.get('rt_coverage_buffer_m') is not None:
        self.rtp_cov_buffer_tb.setText(str(filter_settings.get('rt_coverage_buffer_m')))

    # Plot settings
    if hasattr(self, 'pt_size_cbox'):
        _set_combobox_text(self.pt_size_cbox, plot_settings.get('point_size'))
    if hasattr(self, 'pt_alpha_cbox'):
        _set_combobox_text(self.pt_alpha_cbox, str(plot_settings.get('point_opacity_percent')))
    if hasattr(self, 'angle_lines_gb') and plot_settings.get('show_swath_angle_lines') is not None:
        self.angle_lines_gb.setChecked(bool(plot_settings.get('show_swath_angle_lines')))
    if hasattr(self, 'angle_lines_tb_max') and plot_settings.get('swath_angle_lines_max_deg') is not None:
        self.angle_lines_tb_max.setText(str(plot_settings.get('swath_angle_lines_max_deg')))
    if hasattr(self, 'angle_lines_tb_int') and plot_settings.get('swath_angle_lines_interval_deg') is not None:
        self.angle_lines_tb_int.setText(str(plot_settings.get('swath_angle_lines_interval_deg')))
    if hasattr(self, 'n_wd_lines_gb') and plot_settings.get('show_water_depth_multiple_lines') is not None:
        self.n_wd_lines_gb.setChecked(bool(plot_settings.get('show_water_depth_multiple_lines')))
    if hasattr(self, 'n_wd_lines_tb_max') and plot_settings.get('water_depth_multiple_lines_max') is not None:
        self.n_wd_lines_tb_max.setText(str(plot_settings.get('water_depth_multiple_lines_max')))
    if hasattr(self, 'n_wd_lines_tb_int') and plot_settings.get('water_depth_multiple_lines_interval') is not None:
        self.n_wd_lines_tb_int.setText(str(plot_settings.get('water_depth_multiple_lines_interval')))
    fixed_color_limits = plot_settings.get('fixed_color_limits', {})
    if hasattr(self, 'min_clim_tb') and fixed_color_limits.get('min') is not None:
        self.min_clim_tb.setText(str(fixed_color_limits.get('min')))
    if hasattr(self, 'max_clim_tb') and fixed_color_limits.get('max') is not None:
        self.max_clim_tb.setText(str(fixed_color_limits.get('max')))
    if hasattr(self, 'clim_last_user') and fixed_color_limits.get('min') is not None and fixed_color_limits.get('max') is not None:
        try:
            self.clim_last_user['depth'] = [float(fixed_color_limits.get('min')), float(fixed_color_limits.get('max'))]
        except (TypeError, ValueError):
            pass
    if hasattr(self, 'clim_filter_chk') and plot_settings.get('set_color_scale_from_filters') is not None:
        self.clim_filter_chk.setChecked(bool(plot_settings.get('set_color_scale_from_filters')))
    if hasattr(self, 'grid_lines_toggle_chk') and plot_settings.get('show_grid_lines') is not None:
        self.grid_lines_toggle_chk.setChecked(bool(plot_settings.get('show_grid_lines')))
    if hasattr(self, 'colorbar_chk') and plot_settings.get('show_colorbar_legend') is not None:
        self.colorbar_chk.setChecked(bool(plot_settings.get('show_colorbar_legend')))
    if hasattr(self, 'show_hist_chk') and plot_settings.get('show_histogram') is not None:
        self.show_hist_chk.setChecked(bool(plot_settings.get('show_histogram')))
    if hasattr(self, 'show_coverage_trend_chk') and plot_settings.get('show_coverage_trend') is not None:
        self.show_coverage_trend_chk.setChecked(bool(plot_settings.get('show_coverage_trend')))
    if hasattr(self, 'show_ref_fil_chk') and plot_settings.get('show_reference_filter_text') is not None:
        self.show_ref_fil_chk.setChecked(bool(plot_settings.get('show_reference_filter_text')))
    if hasattr(self, 'spec_chk') and plot_settings.get('show_specification_lines') is not None:
        self.spec_chk.setChecked(bool(plot_settings.get('show_specification_lines')))
    if plot_settings.get('show_speed_depth_plot') is not None:
        self.show_speed_depth_chk.setChecked(bool(plot_settings.get('show_speed_depth_plot')))
    if hasattr(self, 'show_spec_legend_chk') and plot_settings.get('show_spec_legend') is not None:
        self.show_spec_legend_chk.setChecked(bool(plot_settings.get('show_spec_legend')))
    if hasattr(self, 'match_data_cmodes_chk') and plot_settings.get('apply_color_modes_to_data_plots') is not None:
        self.match_data_cmodes_chk.setChecked(bool(plot_settings.get('apply_color_modes_to_data_plots')))
    if hasattr(self, 'show_data_chk') and plot_settings.get('show_swath_data') is not None:
        self.show_data_chk.setChecked(bool(plot_settings.get('show_swath_data')))
    if hasattr(self, 'show_data_chk_arc') and plot_settings.get('show_archive_data') is not None:
        self.show_data_chk_arc.setChecked(bool(plot_settings.get('show_archive_data')))
    if hasattr(self, 'top_data_cbox'):
        _set_combobox_text(self.top_data_cbox, plot_settings.get('top_data'))
    if hasattr(self, 'clim_cbox'):
        _set_combobox_text(self.clim_cbox, plot_settings.get('color_scale'))
    if hasattr(self, 'data_rate_cmap_cbox'):
        _set_combobox_text(self.data_rate_cmap_cbox, plot_settings.get('data_rate_colormap'))

    new_mode = plot_settings.get('new_data_color_mode')
    if new_mode == 'by_type' and hasattr(self, 'new_data_color_by_type_radio'):
        self.new_data_color_by_type_radio.setChecked(True)
    elif new_mode == 'single_color' and hasattr(self, 'new_data_single_color_radio'):
        self.new_data_single_color_radio.setChecked(True)

    archive_mode = plot_settings.get('archive_data_color_mode')
    if archive_mode == 'by_type' and hasattr(self, 'archive_data_color_by_type_radio'):
        self.archive_data_color_by_type_radio.setChecked(True)
    elif archive_mode == 'single_color' and hasattr(self, 'archive_data_single_color_radio'):
        self.archive_data_single_color_radio.setChecked(True)

    new_single_color = plot_settings.get('new_data_single_color')
    if new_single_color is not None and hasattr(self, 'color'):
        try:
            q_color = QtGui.QColor(str(new_single_color))
            if q_color.isValid():
                self.color = q_color
        except Exception:
            pass

    archive_single_color = plot_settings.get('archive_data_single_color')
    if archive_single_color is not None and hasattr(self, 'color_arc'):
        try:
            q_color = QtGui.QColor(str(archive_single_color))
            if q_color.isValid():
                self.color_arc = q_color
        except Exception:
            pass

    custom_limits = plot_settings.get('custom_plot_limits', {})
    if hasattr(self, 'plot_lim_gb') and custom_limits.get('enabled') is not None:
        self.plot_lim_gb.setChecked(bool(custom_limits.get('enabled')))
    if hasattr(self, 'min_z_tb') and custom_limits.get('min_depth_m') is not None:
        self.min_z_tb.setText(str(custom_limits.get('min_depth_m')))
    if hasattr(self, 'max_z_tb') and custom_limits.get('max_depth_m') is not None:
        self.max_z_tb.setText(str(custom_limits.get('max_depth_m')))
    if hasattr(self, 'max_x_tb') and custom_limits.get('max_width_m') is not None:
        self.max_x_tb.setText(str(custom_limits.get('max_width_m')))
    if hasattr(self, 'max_dr_tb') and custom_limits.get('max_data_rate') is not None:
        self.max_dr_tb.setText(str(custom_limits.get('max_data_rate')))
    if hasattr(self, 'max_pi_tb') and custom_limits.get('max_ping_interval') is not None:
        self.max_pi_tb.setText(str(custom_limits.get('max_ping_interval')))

    if hasattr(self, '_sync_committed_filter_text_from_widgets'):
        self._sync_committed_filter_text_from_widgets()
    if hasattr(self, 'update_filter_widget_styling'):
        self.update_filter_widget_styling()


def _has_loaded_sources(self):
    """True if any source files, spec curves or parsed data are currently loaded."""
    for list_name in ('file_list', 'swath_pkl_file_list', 'archive_file_list', 'spec_file_list'):
        file_list = getattr(self, list_name, None)
        if file_list is not None and file_list.count() > 0:
            return True
    for data_name in ('det', 'det_archive', 'data_new', 'spec'):
        if getattr(self, data_name, None):
            return True
    return False


def import_analysis_group(self):
    json_path, _ = QtWidgets.QFileDialog.getOpenFileName(
        self,
        'Import Analysis Group JSON',
        getattr(self, 'plot_save_dir', os.getcwd()),
        'JSON files (*.json)'
    )
    if not json_path:
        update_log(self, 'Analysis group import cancelled.')
        return

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            payload = json.load(f)
    except Exception as e:
        QtWidgets.QMessageBox.warning(self, 'Import Failed', f'Could not read JSON file:\n{str(e)}')
        return

    if not isinstance(payload, dict) or 'source_files' not in payload:
        QtWidgets.QMessageBox.warning(self, 'Invalid File', 'Selected JSON is not a valid analysis group export.')
        return

    # Only ask before replacing when something is actually loaded
    if _has_loaded_sources(self):
        reply = QtWidgets.QMessageBox.question(
            self,
            'Replace Current Analysis?',
            'Importing will clear currently loaded sources before loading the analysis group.\n\nContinue?',
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No
        )
        if reply != QtWidgets.QMessageBox.StandardButton.Yes:
            update_log(self, 'Analysis group import cancelled by user.')
            return

    # Clear existing loaded sources; remove_cov_files last, as its refresh covers all three
    if hasattr(self, 'clear_all_swath_pkl_files'):
        self.clear_all_swath_pkl_files(refresh=False)
    if hasattr(self, 'clear_all_archive_files'):
        self.clear_all_archive_files(refresh=False)
    remove_cov_files(self, clear_all=True)
    if hasattr(self, 'spec_file_list'):
        self.spec_file_list.clear()
    if hasattr(self, 'spec'):
        self.spec = {}
    if hasattr(self, 'spec_colors'):
        self.spec_colors = {}
    if hasattr(self, 'spec_source_paths'):
        self.spec_source_paths = {}
    self.param_scanned = False

    self._defer_plot_refresh = True
    if hasattr(self, 'filter_update_timer') and self.filter_update_timer is not None:
        self.filter_update_timer.stop()

    raw_files = []
    try:
        _apply_analysis_settings(self, payload)

        json_dir = os.path.dirname(os.path.abspath(json_path))

        def _existing_paths(paths, label):
            existing = []
            missing = []
            for p in paths:
                resolved = _resolve_analysis_source_path(p, json_dir)
                if resolved and os.path.exists(resolved):
                    existing.append(resolved)
                elif p:
                    missing.append(p)
            if missing:
                update_log(self, f'{label}: skipped {len(missing)} missing file(s)')
                for missing_path in missing:
                    update_log(self, f'  Missing: {missing_path}')
            return existing

        source_files = payload.get('source_files', {})

        raw_files = _existing_paths(source_files.get('raw_files', []), 'Raw files')
        swath_pkl_files = _existing_paths(source_files.get('swath_pkl_files', []), 'Swath PKL files')
        archive_pkl_files = _existing_paths(source_files.get('archive_pkl_files', []), 'Archive PKL files')
        spec_curve_files = _existing_paths(source_files.get('spec_curve_files', []), 'Spec curve files')

        if raw_files:
            update_file_list(self, raw_files, verbose=True)
        if swath_pkl_files and hasattr(self, '_process_pkl_files_directly'):
            self._process_pkl_files_directly(swath_pkl_files)
        if archive_pkl_files:
            load_archive_files(self, archive_pkl_files, refresh=False)
        if spec_curve_files:
            load_spec_files(self, spec_curve_files)

        # Match manual file-add behavior: refresh button enable/highlight states after import.
        update_button_states(self)
    finally:
        self._defer_plot_refresh = False

    if raw_files and not (getattr(self, 'det', None) or {}).get('fname'):
        update_log(self, 'Raw source files loaded; calculating coverage...')
        calc_coverage(self, params_only=False)
    else:
        refresh_plot(self, call_source='import_analysis_group')
        if hasattr(self, 'plot_tabs'):
            self.plot_tabs.setCurrentIndex(0)  # Depth tab
    update_log(self, f'Imported analysis group from {os.path.basename(json_path)}')


def clear_plot(self):
    # clear plot and reset bounds; the plot_* functions must not clear their axes, because they run once per
    # data set (new data and each archive) and would erase the data sets already drawn
    self.swath_ax.clear()
    self.hist_ax.clear()
    self.backscatter_ax.clear()
    self.pingmode_ax.clear()
    if hasattr(self, 'pulseform_ax'):
        self.pulseform_ax.clear()
    if hasattr(self, 'swathmode_ax'):
        self.swathmode_ax.clear()
    if hasattr(self, 'frequency_ax'):
        self.frequency_ax.clear()
    if hasattr(self, 'speed_ax'):
        self.speed_ax.clear()
    if hasattr(self, 'speed_depth_ax'):
        self.speed_depth_ax.clear()
    self._speed_scatters = []  # speed-colored scatters sharing one color scale
    self._speed_depth_points = []  # (depth modes, depths, speeds) for each data set
    self._spec_line_axes = set()  # axes that already have spec lines, see _add_spec_lines_once
    self.actual_swathmode_c_set = {}  # swath mode colors of all plotted data sets, for the legend
    self.data_rate_ax1.clear()
    self.data_rate_ax2.clear()
    self.x_max = 1
    self.z_max = 1
    self._gsf_mode_plots_unsupported = False
    # When scaling to filtered data, reset so limits are built only from filtered bounds
    try:
        primary_filters = (getattr(self, 'angle_gb', None) and self.angle_gb.isChecked()) or \
                          (getattr(self, 'depth_gb', None) and self.depth_gb.isChecked()) or \
                          (getattr(self, 'bs_gb', None) and self.bs_gb.isChecked()) or \
                          (getattr(self, 'speed_gb', None) and self.speed_gb.isChecked())
        if primary_filters and getattr(self, 'plot_lim_gb', None) and not self.plot_lim_gb.isChecked():
            self.x_max = 0.0
            self.z_max = 0.0
            if hasattr(self, 'x_max_custom'):
                self.x_max_custom = 0.0
            if hasattr(self, 'z_max_custom'):
                self.z_max_custom = 0.0
            if hasattr(self, 'dr_max_custom'):
                self.dr_max_custom = 0.0
            if hasattr(self, 'pi_max_custom'):
                self.pi_max_custom = 0.0
    except Exception:
        pass


def archive_data(self):
    # save (pickle) the detection dictionary for future import to compare performance over time
    def has_coverage_data():
        if not hasattr(self, 'det') or not isinstance(self.det, dict):
            return False
        y_port = self.det.get('y_port', [])
        z_port = self.det.get('z_port', [])
        return len(y_port) > 0 and len(z_port) > 0

    # If coverage has not been calculated yet, calculate it now from loaded source files.
    if not has_coverage_data():
        source_files = [f for f in getattr(self, 'filenames', [])
                        if f and isinstance(f, str) and f.endswith(('.all', '.kmall'))]

        if not source_files:
            update_log(self, 'No source files available for archiving.')
            QtWidgets.QMessageBox.warning(
                self,
                'No Source Files',
                'No .all or .kmall source files are loaded.\n\n'
                'Add source files, then run Convert to Archive PKL again.'
            )
            return

        update_log(self, 'Coverage not found; calculating coverage automatically before archiving...')
        try:
            calc_coverage(self, params_only=False)
        except Exception as e:
            update_log(self, f'Automatic coverage calculation failed: {str(e)}')
            QtWidgets.QMessageBox.critical(
                self,
                'Coverage Calculation Failed',
                f'Could not calculate coverage before archiving:\n{str(e)}'
            )
            return

        if not has_coverage_data():
            update_log(self, 'Coverage calculation completed but no sounding data was available to archive.')
            QtWidgets.QMessageBox.warning(
                self,
                'No Data to Archive',
                'Coverage calculation did not produce sounding data.\n\n'
                'Please verify the selected files contain valid swath data.'
            )
            return

    # Load last used archive directory
    config = load_session_config()
    last_archive_dir = config.get("last_archive_save_dir", self.archive_save_dir)
    
    archive_name = QtWidgets.QFileDialog.getSaveFileName(self, 'Save data...', last_archive_dir,
                                                         '.PKL files (*.pkl)')

    if not archive_name[0]:  # abandon if no output location selected
        update_log(self, 'No archive output file selected.')
        return

    else:  # archive data to selected file
        fname_out = archive_name[0]
        # Use a copy so metadata additions do not mutate the live plotting dict.
        det_archive = deepcopy(self.det)  # store dictionary that can be reloaded / expanded in future sessions
        det_archive['model_name'] = self.model_name
        det_archive['ship_name'] = self.ship_name
        det_archive['cruise_name'] = self.cruise_name
        
        # Check if compression is enabled
        use_compression = True  # Default to True
        if hasattr(self, 'archive_compression_chk'):
            use_compression = self.archive_compression_chk.isChecked()
        
        # Add metadata for archive files
        det_archive['_archive_metadata'] = {
            'archive_time': datetime.datetime.now().isoformat(),
            'version': '2.1',
            'compressed': use_compression
        }
        update_log(self, f'Archiving {len(det_archive.get("y_port", []))} pings to {os.path.basename(fname_out)}...')
        
        # Save as pickle file (compressed or uncompressed)
        if use_compression:
            import gzip
            with gzip.open(fname_out, 'wb', compresslevel=6) as f:
                pickle.dump(det_archive, f, protocol=pickle.HIGHEST_PROTOCOL)
            compressed_size = os.path.getsize(fname_out)
            update_log(self, f'Archived data to {fname_out.rsplit("/")[-1]} (compressed, {compressed_size / (1024 * 1024):.2f} MB)')
        else:
            with open(fname_out, 'wb') as f:
                pickle.dump(det_archive, f, protocol=pickle.HIGHEST_PROTOCOL)
            
            update_log(self, f'Archived data to {fname_out.rsplit("/")[-1]} (uncompressed)')
        
        # Save the directory for next session
        archive_dir = os.path.dirname(fname_out)
        if archive_dir:
            self.archive_save_dir = archive_dir
            config = load_session_config()
            config["last_archive_save_dir"] = archive_dir
            save_session_config(config)


def convert_swath_pkl_to_archive(self):
    """Convert currently loaded Swath PKL data into a single Archive PKL."""
    swath_pkl_count = self.swath_pkl_file_list.count() if hasattr(self, 'swath_pkl_file_list') else 0
    if swath_pkl_count == 0:
        update_log(self, 'No Swath PKL files loaded to convert.')
        QtWidgets.QMessageBox.warning(
            self,
            'No Swath PKL Data',
            'No Swath PKL files are currently loaded.\n\n'
            'Load Swath PKL files on the Swath PKL tab, then try again.'
        )
        return

    has_det = isinstance(getattr(self, 'det', None), dict)
    has_cov = has_det and len(self.det.get('y_port', [])) > 0 and len(self.det.get('z_port', [])) > 0
    if not has_cov:
        update_log(self, 'No processed Swath PKL coverage data available to archive.')
        QtWidgets.QMessageBox.warning(
            self,
            'No Coverage Data',
            'Swath PKL files are listed, but no processed coverage data is loaded.\n\n'
            'Reload the Swath PKL files and try again.'
        )
        return

    config = load_session_config()
    start_dir = config.get("last_archive_save_dir", getattr(self, 'archive_save_dir', os.getcwd()))

    parent_dir = QtWidgets.QFileDialog.getExistingDirectory(
        self,
        'Select parent directory for archive output',
        start_dir
    )
    if not parent_dir:
        update_log(self, 'Swath PKL to Archive conversion cancelled (no output directory selected).')
        return

    basename, ok = QtWidgets.QInputDialog.getText(
        self,
        'Archive Basename',
        'Enter archive PKL basename:'
    )
    if not ok:
        update_log(self, 'Swath PKL to Archive conversion cancelled (no basename provided).')
        return

    archive_basename = (basename or '').strip()
    if not archive_basename:
        QtWidgets.QMessageBox.warning(self, 'Invalid Basename', 'Archive basename cannot be empty.')
        return

    invalid_chars = '<>:"/\\|?*'
    if any(ch in archive_basename for ch in invalid_chars):
        QtWidgets.QMessageBox.warning(
            self,
            'Invalid Basename',
            f'Archive basename cannot contain these characters:\n{invalid_chars}'
        )
        return

    fname_out = os.path.join(parent_dir, f'{archive_basename}.pkl')
    if os.path.exists(fname_out):
        update_log(self, f'Overwriting existing archive file: {fname_out}')

    det_archive = deepcopy(self.det)
    det_archive['model_name'] = self.model_name
    det_archive['ship_name'] = self.ship_name
    det_archive['cruise_name'] = self.cruise_name

    use_compression = True
    if hasattr(self, 'archive_compression_chk'):
        use_compression = self.archive_compression_chk.isChecked()

    det_archive['_archive_metadata'] = {
        'archive_time': datetime.datetime.now().isoformat(),
        'version': '2.1',
        'compressed': use_compression,
        'source_type': 'swath_pkl',
        'source_file_count': swath_pkl_count
    }

    update_log(self, f'Converting loaded Swath PKL data ({swath_pkl_count} files) to archive...')
    if use_compression:
        import gzip
        with gzip.open(fname_out, 'wb', compresslevel=6) as f:
            pickle.dump(det_archive, f, protocol=pickle.HIGHEST_PROTOCOL)
        file_size_mb = os.path.getsize(fname_out) / (1024 * 1024)
        update_log(self, f'Archived Swath PKL data to {os.path.basename(fname_out)} (compressed, {file_size_mb:.2f} MB)')
    else:
        with open(fname_out, 'wb') as f:
            pickle.dump(det_archive, f, protocol=pickle.HIGHEST_PROTOCOL)
        update_log(self, f'Archived Swath PKL data to {os.path.basename(fname_out)} (uncompressed)')

    self.archive_save_dir = parent_dir
    config["last_archive_save_dir"] = parent_dir
    save_session_config(config)

def load_archive_files(self, archive_files, refresh=True):
    import os
    import pickle
    import gzip

    # Only load files not already in archive_filenames
    new_archive_files = [f for f in archive_files if f not in self.archive_filenames]

    if not new_archive_files:
        update_log(self, 'No new archive files to load.')
        return

    for archive_file in new_archive_files:
        fname_str = os.path.basename(archive_file)
        try:
            try:
                with gzip.open(archive_file, 'rb') as f_handle:
                    det_archive_new = pickle.load(f_handle)
                compression_info = " (compressed)"
            except (OSError, gzip.BadGzipFile):
                with open(archive_file, 'rb') as f_handle:
                    det_archive_new = pickle.load(f_handle)
                compression_info = " (uncompressed)"
            self.det_archive[fname_str] = det_archive_new
            update_log(self, f'Loaded archive {fname_str}{compression_info}')
            if archive_file not in self.archive_filenames:
                self.archive_filenames.append(archive_file)
                # Add to archive file list widget if it exists
                if hasattr(self, 'archive_file_list'):
                    if getattr(self, 'show_archive_path_chk', None) and self.show_archive_path_chk.isChecked():
                        display_text = archive_file
                    else:
                        display_text = fname_str
                    self.archive_file_list.addItem(display_text)
                    if hasattr(self, 'original_archive_paths'):
                        self.original_archive_paths[self.archive_file_list.count() - 1] = archive_file
        except Exception as e:
            update_log(self, f'Failed to load archive {fname_str}: {str(e)}')

    update_button_states(self)
    # Update Save All Plots button color
    if hasattr(self, 'update_save_plots_button_color'):
        self.update_save_plots_button_color()
    if not self.show_data_chk_arc.isChecked():
        self.show_data_chk_arc.blockSignals(True)
        try:
            self.show_data_chk_arc.setChecked(True)
        finally:
            self.show_data_chk_arc.blockSignals(False)
    if refresh:
        refresh_plot(self)


def load_archive(self):
    from PyQt6.QtWidgets import QFileDialog
    import os

    # Load last used archive directory from session config
    config = load_session_config()
    default_dir = config.get('last_archive_dir', os.getcwd())

    # Open file dialog for archive PKL files
    file_dialog = QFileDialog()
    file_dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
    file_dialog.setNameFilter("Pickle files (*.pkl)")
    file_dialog.setDirectory(default_dir)
    if file_dialog.exec() == QFileDialog.DialogCode.Accepted:
        archive_files = file_dialog.selectedFiles()
        # Save the directory for next session
        if archive_files:
            update_last_directory('last_archive_dir', os.path.dirname(archive_files[0]))
    else:
        archive_files = []
    load_archive_files(self, archive_files)


def show_archive(self):
    n_plotted = 0
    # print('made it to show_archive with self.det_archive=', self.det_archive)
    # plot archive data underneath 'current' swath coverage data


    try:  
        # loop through det_archive dict (each key is archive fname, each val is dict of detections)
        # print('in show_archive all keys are:', self.det_archive.keys())
        archive_key_count = 0
        for k in self.det_archive.keys():
            print('in show_archive with k=', k, ' and keys = ', self.det_archive[k].keys())
            n_points = plot_coverage(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive
            n_plotted += n_points
            print('n_plotted in show_archive =', n_plotted, ', calling plot_data_rate')

            try:
                plot_data_rate(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive data rate

            except Exception as e:
                print(f'failed to plot archive data rate: {e}')
                if hasattr(self, 'log_error'):
                    self.log_error(f'Failed to plot archive data rate: {str(e)}')
                else:
                    update_log(self, f'Error: Failed to plot archive data rate - {str(e)}')

            try:
                plot_backscatter(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive backscatter

            except:
                print('failed to plot archive backscatter')

            skip_mode_plots = det_sources_are_gsf_only(self.det_archive[k])
            if not skip_mode_plots:
                try:
                    plot_pingmode(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive ping mode

                except:
                    print('failed to plot archive ping mode')

                try:
                    plot_pulseform(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive pulse form

                except:
                    print('failed to plot archive pulse form')

            try:
                plot_swathmode(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive swath mode

            except:
                print('failed to plot archive swath mode')

            if not skip_mode_plots:
                try:
                    plot_frequency(self, self.det_archive[k], is_archive=True, det_name=k)  # plot det_archive frequency

                except:
                    print('failed to plot archive frequency')

            if should_show_speed_tab(self):
                try:
                    plot_speed(self, self.det_archive[k], is_archive=True, det_name=k)

                except Exception:
                    print('failed to plot archive speed')

            # print('in show_archive, back from plot_data_rate')
            # print('in show_archive, n_plotted is now', n_plotted)
            self.swath_canvas.draw()
            self.backscatter_canvas.draw()
            self.pingmode_canvas.draw()
            self.pulseform_canvas.draw()
            self.swathmode_canvas.draw()
            self.frequency_canvas.draw()
            if hasattr(self, 'speed_canvas'):
                self.speed_canvas.draw()
            self.data_canvas.draw()
            archive_key_count += 1
    except Exception as e:
        import traceback
        traceback.print_exc()
        update_log(self, f'Failed to plot archive data: {str(e)}')
        error_msg = QtWidgets.QMessageBox()
        error_msg.setText('No archive data loaded.  Please load archive data.')

    return n_plotted


def load_spec_files(self, fnames_new_spec):
    if not fnames_new_spec:
        return

    # Initialize spec dictionary if it doesn't exist
    if not hasattr(self, 'spec'):
        self.spec = {}
    if not hasattr(self, 'spec_source_paths'):
        self.spec_source_paths = {}
    
    # Initialize spec_colors dictionary if it doesn't exist
    if not hasattr(self, 'spec_colors'):
        self.spec_colors = {}
    
    had_spec = bool(self.spec)
    fnames_new_spec = sorted({os.path.normpath(str(p)) for p in fnames_new_spec})
    
    for file_path in fnames_new_spec:
        basename = os.path.basename(file_path)
        update_log(self, 'Parsing ' + basename)

        # Skip if this exact file is already loaded
        already_loaded = False
        if hasattr(self, 'spec_file_list'):
            for idx in range(self.spec_file_list.count()):
                existing_path = self.spec_file_list.item(idx).data(1)
                if existing_path and os.path.normpath(str(existing_path)) == file_path:
                    already_loaded = True
                    break
        if already_loaded:
            update_log(self, f'Specification curve already loaded: {basename}')
            continue

        try:
            with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
                data = f.readlines()
        except Exception:
            print('***WARNING: Error reading file', basename)
            continue

        if len(data) <= 0:
            print('***WARNING: No data read from file', basename)
            continue

        try:
            specarray = np.genfromtxt(file_path, skip_header=1, delimiter=',')
        except Exception as e:
            update_log(self, f'Failed to parse spec curve {basename}: {str(e)}')
            continue

        list_name = _unique_spec_display_name(self, basename)
        self.spec[list_name] = {
            'spec_name': data[0].replace('\n', ''),
            'z': specarray[:, 0],
            'x': specarray[:, 1],
        }

        if hasattr(self, 'spec_colors') and hasattr(self, 'spec_color_palette'):
            color_index = len(self.spec_colors) % len(self.spec_color_palette)
            self.spec_colors[list_name] = self.spec_color_palette[color_index]

        self.spec_source_paths[list_name] = file_path

        if hasattr(self, 'spec_file_list'):
            item = QtWidgets.QListWidgetItem(list_name)
            item.setData(1, file_path)
            self.spec_file_list.addItem(item)
            update_log(self, f'Added {list_name} to Specification Curves list')

    self.spec_chk.setChecked(True)
    # Turn the legend on with the first curve only, so switching it off sticks when more are added. An analysis
    # group import (_defer_plot_refresh) has already restored the saved legend setting.
    if self.spec and not had_spec and not getattr(self, '_defer_plot_refresh', False):
        self.show_spec_legend_chk.setChecked(True)
    refresh_plot(self, call_source='load_spec')


def load_spec(self):
    # load a text file with theoretical performance to be plotted as a line
    # Use custom file dialog for spec curves instead of main file list
    from PyQt6.QtWidgets import QFileDialog
    import os
    
    # Load last used spec directory
    config = load_session_config()
    default_dir = config.get('last_spec_dir', os.getcwd())
    
    # Open file dialog for spec curve files
    file_dialog = QFileDialog()
    file_dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
    file_dialog.setNameFilter("Specification curve files (*.txt)")
    file_dialog.setDirectory(default_dir)
    
    if file_dialog.exec() == QFileDialog.DialogCode.Accepted:
        fnames_new_spec = file_dialog.selectedFiles()
        # Update last used directory
        if fnames_new_spec:
            update_last_directory("last_spec_dir", os.path.dirname(fnames_new_spec[0]))
        # Debug: Log selected files
        if hasattr(self, 'update_log'):
            self.update_log(f"Selected {len(fnames_new_spec)} spec curve files")
    else:
        return  # User cancelled

    load_spec_files(self, fnames_new_spec)


def add_spec_lines(self):
    # add the specification lines to the plot, if loaded
    if self.spec_chk.isChecked():  # plot spec lines if checked
        add_spec_lines_to_plot(self, self.swath_ax)


def _add_spec_lines_once(self, ax):
    """Add spec lines with the first data set drawn on ax since clear_plot."""
    if ax not in self._spec_line_axes:
        self._spec_line_axes.add(ax)
        add_spec_lines_to_plot(self, ax)


def add_spec_lines_to_plot(self, ax):
    # add the specification lines to any plot axis
    if hasattr(self, 'spec') and self.spec:  # plot spec lines if loaded
        try:  # loop through beam lines (-port,+stbd) and plot spec lines with text
            legend_handles = []
            legend_labels = []
            
            # Debug: Check if checkbox exists and is checked
            show_legend = (hasattr(self, 'show_spec_legend_chk') and 
                          self.show_spec_legend_chk.isChecked())
            
            for k in self.spec.keys():
                # Get color for this spec curve
                if show_legend:
                    color = self.spec_colors.get(k, 'red')  # use assigned color or default to red
                else:
                    color = 'red'  # default red color when legend is off
                
                for ps in [-1, 1]:  # port/stbd multiplier
                    x_line_mag = self.spec[k]['x'] / 2
                    y_line_mag = self.spec[k]['z']
                    line, = ax.plot(ps * x_line_mag, y_line_mag, color=color, linewidth=2)
                    
                    # Only add to legend once per spec curve (not for both port and starboard)
                    if ps == 1:  # only add to legend for starboard side
                        legend_handles.append(line)
                        legend_labels.append(self.spec[k]['spec_name'])
            
            # Add legend if checkbox is checked
            if show_legend and legend_handles:
                spec_leg = ax.legend(legend_handles, legend_labels, loc='upper left', fontsize=8,
                                     framealpha=0.85, facecolor='white', edgecolor='none')
                _style_legend_or_colorbar_background(spec_leg, alpha=0.85)
                # Debug: Log that legend was added
                if hasattr(self, 'update_log'):
                    self.update_log(f"Added spec curve legend with {len(legend_handles)} curves")

        except Exception as e:
            update_log(self, f'Failure plotting the specification lines: {str(e)}')


DATA_RATE_COLORMAP_LABELS = [
    'Depth', 'Backscatter', 'Depth Mode', 'Pulse Form', 'Swath Mode', 'Frequency'
]

DATA_RATE_COLORMAP_EXPORT_SUFFIX = {
    'Depth': 'Depth',
    'Backscatter': 'Backscatter',
    'Depth Mode': 'Depth_Mode',
    'Pulse Form': 'Pulse_Form',
    'Swath Mode': 'Swath_Mode',
    'Frequency': 'Frequency',
}


def _data_rate_colormap_label_to_cmode(label):
    return {
        'Depth': 'depth',
        'Backscatter': 'backscatter',
        'Depth Mode': 'ping_mode',
        'Pulse Form': 'pulse_form',
        'Swath Mode': 'swath_mode',
        'Frequency': 'frequency',
    }.get(label, 'depth')


def get_data_rate_colormap_label(self):
    if hasattr(self, 'data_rate_cmap_cbox'):
        text = self.data_rate_cmap_cbox.currentText().strip()
        if text in DATA_RATE_COLORMAP_LABELS:
            return text
    return 'Depth'


def _data_rate_should_color_by_type(self, is_archive):
    if not getattr(self, 'match_data_cmodes_chk', None) or not self.match_data_cmodes_chk.isChecked():
        return False
    if is_archive:
        return self.archive_data_color_by_type_radio.isChecked()
    return self.new_data_color_by_type_radio.isChecked()


def _reference_det_for_data_rate_style(self):
    if getattr(self, 'det', None):
        return self.det
    archive = getattr(self, 'det_archive', {}) or {}
    if archive:
        return next(iter(archive.values()))
    return {}


def _build_data_rate_color_style(self, det, cmode):
    """Build cmap/clim/cset metadata matching the corresponding plot tab."""
    style = {
        'cmode': cmode,
        'categorical': False,
        'cmap': 'rainbow',
        'clim': [0, 1],
        'cset': {},
        'legend_label': '',
        'invert_cbar': False,
    }

    if cmode == 'depth':
        z_all = det.get('z_port', []) + det.get('z_stbd', [])
        style['cmap'] = 'rainbow_r'
        style['legend_label'] = 'Depth (m)'
        style['invert_cbar'] = True
        if hasattr(self, 'clim_cbox') and self.clim_cbox.currentText() == 'Filtered data':
            z_lims_new = [float(self.min_depth_tb.text()), float(self.max_depth_tb.text())] * \
                         int(getattr(self, 'show_data_chk', None) and self.show_data_chk.isChecked())
            z_lims_arc = [float(self.min_depth_arc_tb.text()), float(self.max_depth_arc_tb.text())] * \
                         int(getattr(self, 'show_data_chk_arc', None) and self.show_data_chk_arc.isChecked())
            z_lims_checked = z_lims_new + z_lims_arc
            if z_lims_checked:
                style['clim'] = [min(z_lims_checked), max(z_lims_checked)]
            elif z_all:
                style['clim'] = [min(z_all), max(z_all)]
            else:
                style['clim'] = deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))
        elif hasattr(self, 'clim_cbox') and self.clim_cbox.currentText() == 'Custom Plot':
            try:
                min_val = float(self.min_z_tb.text()) if self.min_z_tb.text() else 0.0
                max_val = float(self.max_z_tb.text()) if self.max_z_tb.text() else _custom_plot_max_depth(self)
                style['clim'] = [min_val, max_val]
            except ValueError:
                style['clim'] = [min(z_all), max(z_all)] if z_all else deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))
        elif hasattr(self, 'clim_cbox') and self.clim_cbox.currentText() == 'Fixed limits':
            style['clim'] = [float(self.min_clim_tb.text()), float(self.max_clim_tb.text())]
        elif z_all:
            style['clim'] = [min(z_all), max(z_all)]
        else:
            style['clim'] = deepcopy(getattr(self, 'last_depth_clim', [0, 1000]))

    elif cmode == 'backscatter':
        style['legend_label'] = 'Reported Backscatter (dB)'
        style['clim'] = [-50, -10]
        if self.bs_gb.isChecked() and hasattr(self, 'clim_cbox') and self.clim_cbox.currentText() == 'Filtered data':
            style['clim'] = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]

    elif cmode == 'ping_mode':
        style['categorical'] = True
        c_set, style['legend_label'] = _ping_mode_color_set(self, det.get('ping_mode', []))
        style['cset'] = c_set
        style['cmap'] = ListedColormap([c_set[k] for k in c_set.keys()])
        style['clim'] = [0, len(c_set) - 1]

    elif cmode == 'pulse_form':
        style['categorical'] = True
        c_set = {'CW': 'red', 'Mixed': 'limegreen', 'FM': 'blue', 'NA': NA_COLOR}
        style['cset'] = c_set
        style['legend_label'] = 'Pulse Form'
        style['cmap'] = ListedColormap([c_set[k] for k in c_set.keys()])
        style['clim'] = [0, len(c_set) - 1]

    elif cmode == 'swath_mode':
        style['categorical'] = True
        c_set = {
            'Single Swath': 'red',
            'Dual Swath (Fixed)': 'blue',
            'Dual Swath (Dynamic)': 'green',
            'Dual Swath': 'blue',
            'NA': 'gray',
        }
        unique_modes = list(set(det.get('swath_mode', [])))
        actual_c_set = {}
        available_colors = ['red', 'blue', 'green', 'orange', 'purple', 'brown', 'pink', 'gray']
        color_idx = 0
        for mode in unique_modes:
            if mode in c_set:
                actual_c_set[mode] = c_set[mode]
            else:
                actual_c_set[mode] = available_colors[color_idx % len(available_colors)]
                color_idx += 1
        if not actual_c_set:
            actual_c_set = {'Single Swath': 'red', 'Dual Swath': 'blue'}
        actual_c_set.setdefault('NA', NA_COLOR)
        style['cset'] = actual_c_set
        style['legend_label'] = 'Swath Mode'
        style['cmap'] = ListedColormap([actual_c_set[k] for k in actual_c_set.keys()])
        style['clim'] = [0, len(actual_c_set) - 1]

    elif cmode == 'frequency':
        style['categorical'] = True
        c_set = {'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold',
                 '70-100 kHz': 'limegreen', '40-100 kHz': 'darkturquoise', '40-70 kHz': 'blue',
                 '30 kHz': 'indigo', '12 kHz': 'black', 'NA': NA_COLOR}
        style['cset'] = c_set
        style['legend_label'] = 'Frequency'
        style['cmap'] = ListedColormap([c_set[k] for k in c_set.keys()])
        style['clim'] = [0, len(c_set) - 1]

    if not style['categorical'] and (not style['clim'] or len(style['clim']) < 2 or style['clim'][0] == style['clim'][1]):
        style['clim'] = [0, 1]
    return style


def _build_data_rate_ping_colors(self, det, cmode, style=None):
    """Return one color value per ping for the selected data-rate colormap."""
    if style is None:
        style = _build_data_rate_color_style(self, det, cmode)
    n = len(det.get('z_port', det.get('fname', [])))
    if n == 0:
        return np.array([])

    if cmode == 'depth':
        return np.mean([np.asarray(det.get('z_port', []), dtype=float),
                        np.asarray(det.get('z_stbd', []), dtype=float)], axis=0)

    if cmode == 'backscatter':
        return np.mean([np.asarray(det.get('bs_port', []), dtype=float),
                        np.asarray(det.get('bs_stbd', []), dtype=float)], axis=0)

    if cmode == 'ping_mode':
        modes = [_base_mode(m) for m in det.get('ping_mode', ['NA'] * n)]
        return np.asarray(_mode_color_indices(modes, style['cset']), dtype=float)

    if cmode in ('pulse_form', 'swath_mode', 'frequency'):
        return np.asarray(_mode_color_indices(det.get(cmode, ['NA'] * n), style['cset']), dtype=float)

    return np.zeros(n, dtype=float)


def _data_rate_solid_colors(self, is_archive, count):
    solid = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
    return np.tile(np.asarray(solid), (count, 1))


def _data_rate_scatter(self, ax, x, y, c_values, style=None, solid=False, **kwargs):
    scatter_kwargs = dict(s=self.pt_size, marker='o', alpha=self.pt_alpha, linewidths=0)
    scatter_kwargs.update(kwargs)
    if solid:
        return ax.scatter(x, y, c=c_values, **scatter_kwargs)
    if style and style.get('categorical'):
        return ax.scatter(x, y, c=c_values, cmap=style['cmap'],
                          vmin=style['clim'][0], vmax=style['clim'][1], **scatter_kwargs)
    return ax.scatter(x, y, c=c_values, cmap=style['cmap'],
                      vmin=style['clim'][0], vmax=style['clim'][1], **scatter_kwargs)


def update_data_rate_color_style(self, dr_colormap=None):
    """Cache the active data-rate colormap style for legends and plotting."""
    if not getattr(self, 'match_data_cmodes_chk', None) or not self.match_data_cmodes_chk.isChecked():
        self._data_rate_color_style = None
        return None
    label = dr_colormap or get_data_rate_colormap_label(self)
    cmode = _data_rate_colormap_label_to_cmode(label)
    ref_det = _reference_det_for_data_rate_style(self)
    self._data_rate_color_style = _build_data_rate_color_style(self, ref_det, cmode)
    return self._data_rate_color_style


def add_data_rate_ping_interval_legend(self):
    """Show the selected data-rate colormap legend on the ping interval axis."""
    params = self.cbar_dict.get('ping_interval') if hasattr(self, 'cbar_dict') else None
    if not params:
        return
    ax = params['ax']
    if params.get('cax'):
        _safe_remove_cbar_dict_artist(params['cax'])
        params['cax'] = None

    loc = params.get('loc', 1)
    font_size = getattr(self, 'cbar_font_size', 8)
    title_size = getattr(self, 'cbar_title_font_size', 9)

    if not getattr(self, 'colorbar_chk', None) or not self.colorbar_chk.isChecked():
        h_dict = sort_legend_labels(self, ax)
        if h_dict:
            params['cax'] = ax.legend(handles=h_dict.values(), labels=h_dict.keys(),
                                      fontsize=font_size, title_fontsize=title_size, loc=loc,
                                      framealpha=0.85, facecolor='white', edgecolor='none')
            _style_legend_or_colorbar_background(params['cax'], alpha=0.85)
        return

    style = getattr(self, '_data_rate_color_style', None)
    if (not style or not getattr(self, 'match_data_cmodes_chk', None)
            or not self.match_data_cmodes_chk.isChecked()):
        h_dict = sort_legend_labels(self, ax)
        if h_dict:
            params['cax'] = ax.legend(handles=h_dict.values(), labels=h_dict.keys(),
                                      fontsize=font_size, title_fontsize=title_size, loc=loc,
                                      framealpha=0.85, facecolor='white', edgecolor='none')
            _style_legend_or_colorbar_background(params['cax'], alpha=0.85)
        return

    if style.get('categorical'):
        handles = _mode_legend_handles(self, style['cmode'], style['cset'])
        params['cax'] = ax.legend(handles=handles, title=style['legend_label'],
                                  fontsize=font_size, title_fontsize=title_size, loc=loc,
                                  framealpha=0.85, facecolor='white', edgecolor='none')
        _style_legend_or_colorbar_background(params['cax'], alpha=0.85)
        return

    clim0, clim1 = style['clim'][0], style['clim'][1]
    if clim0 == clim1:
        clim0 -= 0.5 if clim0 != 0 else -0.5
        clim1 += 0.5 if clim1 != 0 else 0.5
    tickvalues = np.linspace(clim0, clim1, 11).tolist()
    ticklabels = [str(round(10 * float(tick)) / 10) for tick in tickvalues]
    cbaxes = _cbar_inset_ax(ax, loc=loc)
    cbar = colorbar.ColorbarBase(cbaxes, cmap=style['cmap'], orientation='vertical',
                                 norm=colors.Normalize(clim0, clim1),
                                 ticks=tickvalues, ticklocation=params.get('tickloc', 'left'))
    cbar.ax.tick_params(labelsize=font_size)
    cbar.set_label(label=style['legend_label'], size=title_size)
    cbar.set_ticklabels(ticklabels)
    if style.get('invert_cbar'):
        cbar.ax.invert_yaxis()
    _style_legend_or_colorbar_background(cbar, alpha=0.85, parent_ax=ax)
    params['cax'] = cbar


def _plot_all_data_rate_series(self, dr_colormap=None):
    """Plot all visible data-rate series using one colormap selection."""
    update_data_rate_color_style(self, dr_colormap)
    top_data_selection = self.top_data_cbox.currentText().strip() if hasattr(self, 'top_data_cbox') else ''
    if not top_data_selection:
        if self.show_data_chk.isChecked():
            top_data_selection = 'New data'
        elif self.show_data_chk_arc.isChecked():
            top_data_selection = 'Archive data'

    if self.show_data_chk_arc.isChecked() and top_data_selection != 'Archive data':
        for k in getattr(self, 'det_archive', {}).keys():
            plot_data_rate(self, self.det_archive[k], is_archive=True, det_name=k, dr_colormap=dr_colormap)

    if getattr(self, 'det', None) and self.show_data_chk.isChecked():
        plot_data_rate(self, self.det, is_archive=False, dr_colormap=dr_colormap)

    if self.show_data_chk_arc.isChecked() and top_data_selection == 'Archive data':
        for k in getattr(self, 'det_archive', {}).keys():
            plot_data_rate(self, self.det_archive[k], is_archive=True, det_name=k, dr_colormap=dr_colormap)


def refresh_data_rate_plots(self, dr_colormap=None):
    """Clear and replot the data-rate figure using the requested colormap."""
    self.data_rate_ax1.clear()
    self.data_rate_ax2.clear()
    update_axes(self)
    _plot_all_data_rate_series(self, dr_colormap=dr_colormap)
    add_data_rate_ping_interval_legend(self)
    add_grid_lines(self)
    update_other_plot_layouts(self)


def plot_data_rate(self, det, is_archive=False, det_name='detection dictionary', dr_colormap=None):
    # plot data rate and ping rate from loaded data (only new detections at present)
    # Debug print removed

    # return w/o plotting if toggle for this data type (current/archive) is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from data rate plotter because the toggle for this data type is unchecked')
        return

    # In PKL-only sessions, do not plot left data-rate points; show notice instead.
    skip_left_data_rate_plot = False
    try:
        raw_files_loaded = any(
            isinstance(fname, str) and fname.lower().endswith(('.all', '.kmall'))
            for fname in getattr(self, 'filenames', [])
        )
        swath_pkl_loaded = any(
            isinstance(fname, str) and fname.lower().endswith('.pkl')
            for fname in getattr(self, 'filenames', [])
        ) or (hasattr(self, 'swath_pkl_file_list') and self.swath_pkl_file_list.count() > 0)
        archive_pkl_loaded = len(getattr(self, 'archive_filenames', [])) > 0 or bool(getattr(self, 'det_archive', {}))
        if (not raw_files_loaded) and (swath_pkl_loaded or archive_pkl_loaded):
            skip_left_data_rate_plot = True
    except Exception:
        pass

    z_mean = np.mean([np.asarray(det['z_port']), np.asarray(det['z_stbd'])], axis=0)

    # Backward compatibility for older archives that may not include fsize/fsize_wc.
    # Normalize both series so downstream calculations do not fail on missing keys.
    sample_count = len(det.get('fname', det.get('date', [])))
    if sample_count == 0:
        sample_count = len(det.get('z_port', []))

    def _normalize_size_series(series_key, fallback_values=None):
        series = det.get(series_key, [])
        if isinstance(series, np.ndarray):
            series = series.tolist()
        elif not isinstance(series, list):
            series = []
        if len(series) != sample_count:
            series = []

        if not series and fallback_values is not None:
            series = list(fallback_values)

        if not series:
            # Use a safe non-zero default to avoid divide-by-zero downstream.
            series = [1.0] * sample_count
        return series

    bytes_values_for_fallback = det.get('bytes', [])
    if isinstance(bytes_values_for_fallback, np.ndarray):
        bytes_values_for_fallback = bytes_values_for_fallback.tolist()
    if not isinstance(bytes_values_for_fallback, list) or len(bytes_values_for_fallback) != sample_count:
        bytes_values_for_fallback = None

    det['fsize'] = _normalize_size_series('fsize', fallback_values=bytes_values_for_fallback)
    # Keep water-column size unknown unless explicitly present in the dataset.
    # Falling back to fsize here can artificially inflate "total" data-rate curves.
    fsize_wc_series = det.get('fsize_wc', [])
    if isinstance(fsize_wc_series, np.ndarray):
        fsize_wc_series = fsize_wc_series.tolist()
    if not isinstance(fsize_wc_series, list) or len(fsize_wc_series) != sample_count:
        fsize_wc_series = [np.nan] * sample_count
    det['fsize_wc'] = fsize_wc_series

    # Scale per-ping swath bytes by the companion water-column / swath file-size ratio.
    wcd_fac = np.divide(np.asarray(det['fsize_wc']), np.asarray(det['fsize']))  #[0:idx_split]
    try:
        wcd_fac_arr = np.asarray(wcd_fac, dtype=float)
        finite_mask = np.isfinite(wcd_fac_arr) & (wcd_fac_arr > 0)
        if np.any(finite_mask):
            finite_vals = wcd_fac_arr[finite_mask]
            median_ratio = float(np.nanmedian(finite_vals))
            wcd_fac = np.where(finite_mask, wcd_fac_arr, 0.0)
            update_log(
                self,
                f'WC scaling for {det_name}: median WC/swath file-size ratio={median_ratio:.2f} '
                f'({int(np.sum(finite_mask))} pings)'
            )
        else:
            wcd_fac = np.zeros_like(wcd_fac_arr, dtype=float)
            update_log(self, f'No water-column file sizes found for {det_name}; plotting swath-only data rate')
    except Exception:
        pass
    # print('got wcd_dr_scale with len =', len(wcd_fac), ' = ', wcd_fac)

    # get the datetime for each ping (different formats for older archives)
    try:
        # print('trying the newer format')
        time_str = [' '.join([det['date'][i], det['time'][i]]) for i in range(len(det['date']))]
        time_obj = [datetime.datetime.strptime(t, '%Y-%m-%d %H:%M:%S.%f') for t in time_str]
        print('parsed ping time_obj using recent format %Y-%m-%d %H:%M:%S.%f')

    except:
        # date and time might be in old format YYYYMMDD and milliseconds since midnight
        time_obj = [datetime.datetime.strptime(str(date), '%Y%m%d') + datetime.timedelta(milliseconds=ms)
                    for date, ms in zip(det['date'], det['time'])]
        # print('parsed ping time_obj using older format %Y%m%d + ms since midnight')
        # print('first ten times: ', [datetime.datetime.strftime(t, '%Y-%m-%d %H:%M:%S.%f') for t in time_obj[0:10]])

    if not time_obj:
        update_log(self, 'Warning: ' + det_name + ' time format is not recognized (e.g., possibly an old archive '
                                                  'format); data rate and ping interval will not be plotted')

    sort_idx = np.argsort(time_obj)  # sort indices of ping times (len = ping count)
    time_sorted = [time_obj[i] for i in sort_idx]
    z_mean_sorted = [z_mean[i] for i in sort_idx]
    fnames_sorted = [det['fname'][i] for i in sort_idx]  # sort filenames by ping sort
    wcd_fac_sorted = [wcd_fac[i] for i in sort_idx]

    dr_cmode = _data_rate_colormap_label_to_cmode(dr_colormap or get_data_rate_colormap_label(self))
    style = getattr(self, '_data_rate_color_style', None)
    if style is None or style.get('cmode') != dr_cmode:
        style = _build_data_rate_color_style(self, det, dr_cmode)
    use_colormap = _data_rate_should_color_by_type(self, is_archive)
    if use_colormap:
        c_mean = _build_data_rate_ping_colors(self, det, dr_cmode, style=style)
        c_mean_sorted = [c_mean[i] for i in sort_idx]
    else:
        c_mean_sorted = None

    # check whether detection dict has the byte field to calculate data rate (older archives may not)
    print('det.keys =', det.keys())
    print('*** VERSION CHECK: This is the NEW version with enhanced fallback logic ***')
    bytes_source = 'unknown'
    if 'bytes' in det.keys():
        bytes_values = [det['bytes'][i] for i in sort_idx]
        if all([b == 0 for b in bytes_values]):
            # interim .kmall format logging 0 for bytes field; try alternative fields
            if 'fsize_wc' in det.keys():
                fsize_wc_values = [det['fsize_wc'][i] for i in sort_idx]
                if len(set(fsize_wc_values)) > 1:
                    bytes_sorted = fsize_wc_values
                    bytes_source = 'fsize_wc'
                else:
                    if 'fsize' in det.keys():
                        fsize_values = [det['fsize'][i] for i in sort_idx]
                        if len(set(fsize_values)) > 1:
                            bytes_sorted = fsize_values
                            bytes_source = 'fsize'
                        else:
                            bytes_sorted = (np.nan * np.ones(len(sort_idx))).tolist()
                            bytes_source = 'unavailable'
                            update_log(self, f'Warning: {det_name} has zero byte deltas and constant file size; data rate is unavailable')
                    else:
                        bytes_sorted = (np.nan * np.ones(len(sort_idx))).tolist()
                        bytes_source = 'unavailable'
                        update_log(self, f'Warning: {det_name} has zero byte deltas and no size fallback; data rate is unavailable')
            elif 'fsize' in det.keys():
                fsize_values = [det['fsize'][i] for i in sort_idx]
                if len(set(fsize_values)) > 1:
                    bytes_sorted = fsize_values
                    bytes_source = 'fsize'
                else:
                    bytes_sorted = (np.nan * np.ones(len(sort_idx))).tolist()
                    bytes_source = 'unavailable'
                    update_log(self, f'Warning: {det_name} has constant file size; data rate is unavailable')
            else:
                bytes_sorted = (np.nan * np.ones(len(sort_idx))).tolist()
                bytes_source = 'unavailable'
                update_log(self, f'Warning: {det_name} has no byte-size information; data rate is unavailable')
        else:
            bytes_sorted = bytes_values
            bytes_source = 'bytes'

    else:  # bytes field not available; make a nan list for plotting
        # DEBUG: in plot_data_rate, did not find bytes field in det_name
        bytes_sorted = (np.nan*np.ones(len(det['fname']))).tolist()
        bytes_source = 'unavailable'
        update_log(self, 'Warning: ' + det_name + ' does not included bytes between ping datagrams (e.g., possibly an '
                                                  'old archive format); data rate will not be plotted')

    try:
        bs_arr = np.asarray(bytes_sorted, dtype=float)
        valid_count = int(np.sum(~np.isnan(bs_arr)))
        nonzero_count = int(np.sum((~np.isnan(bs_arr)) & (bs_arr != 0)))
        nan_count = int(np.sum(np.isnan(bs_arr)))
        sample_vals = [f"{v:.0f}" if not np.isnan(v) else 'nan' for v in bs_arr[:5]]
        update_log(
            self,
            f'Data-rate bytes source ({det_name}): {bytes_source}; valid={valid_count}/{len(bs_arr)}, '
            f'nonzero={nonzero_count}, nan={nan_count}, sample=[{", ".join(sample_vals)}]'
        )
    except Exception:
        pass

    # DEBUG: Print first 10 values
    # DEBUG: First 10 bytes_sorted: bytes_sorted[:10]
    
    # calculate final data rates (no value for first time difference, add a NaN to start to keep same lengths as others
    diff_seconds = [(time_sorted[i] - time_sorted[i-1]).total_seconds() for i in range(1, len(time_sorted))]
    dt_s_list = [np.nan] + diff_seconds
    dt_s = np.asarray(dt_s_list)
    dt_s_final = deepcopy(dt_s)

    # the data rate calculated from swath 1 to swath 2 in dual-swath mode is extremely high due to the short time
    # between time stamps; instead of allowing this to throw off the results, combine the total bytes and time so that
    # the data rate is calculated from first swath to first swath; this is fundamentally different from simply ignoring
    # swaths with short time intervals (e.g., less than 0.1 s) because in that case the data rate may be calculated
    # using only time intervals from the second swath to the first swath, which means the bytes in the first swath (and
    # the relatively short interval between swath 1 and swath 2) are not factored into the data rate calculation,
    # causing it to be lower than reality; the method of summing all bytes and time between first swaths should work
    # for single and dual swath modes

    # step 1: identify the second swaths, if present; if the time difference is less than 1/10th of the previous value,
    # assume it is a second swath in dual swath mode; this is a different approach than checking for a time interval
    # that is greater than 10X the previous value, which would identify swath 1 in dual swath mode but fail in single
    # Fix divide by zero error by handling zero and NaN values in dt_s_final
    dt_s_final_safe = np.array(dt_s_final, dtype=float)
    dt_s_final_safe[(dt_s_final_safe == 0) | (dt_s_final_safe < 0) | np.isnan(dt_s_final_safe)] = np.nan

    # Debug print
    # DEBUG: dt_s_final_safe[:10]= dt_s_final_safe[:10]
    
    # Check if we have too many NaN values and try to interpolate them
    nan_count = np.sum(np.isnan(dt_s_final_safe))
    total_count = len(dt_s_final_safe)
    if nan_count > total_count * 0.5:  # If more than 50% are NaN
        # DEBUG: {nan_count}/{total_count} time differences are NaN, attempting interpolation
        valid_time_mask = ~np.isnan(dt_s_final_safe)
        if np.any(valid_time_mask):
            # Interpolate NaN values in time differences
            valid_indices = np.where(valid_time_mask)[0]
            valid_times = dt_s_final_safe[valid_indices]
            
            # Create interpolation function
            from scipy.interpolate import interp1d
            try:
                f_interp = interp1d(valid_indices, valid_times, kind='linear', 
                                   bounds_error=False, fill_value=np.nan)
                all_indices = np.arange(len(dt_s_final_safe))
                dt_s_final_safe = f_interp(all_indices)
                # DEBUG: Interpolated {nan_count} NaN time differences
            except Exception as e:
                # DEBUG: Failed to interpolate time differences: {e}
                pass

    # Only perform division where both numerator and denominator are valid
    valid = (~np.isnan(dt_s_final_safe[1:])) & (~np.isnan(dt_s_final_safe[:-1])) & (dt_s_final_safe[0:-1] != 0)
    ratio = np.full_like(dt_s_final_safe[1:], np.nan, dtype=np.float64)
    ratio[valid] = dt_s_final_safe[1:][valid] / dt_s_final_safe[0:-1][valid]

    # DEBUG: ratio[:10]= ratio[:10]

    idx_swath_2 = np.append(False, np.less(ratio, 0.1)).astype(int)

    # PKL streams can duplicate the ping-cycle byte delta onto both swaths.
    # Do not use similar consecutive sizes on raw .all/.kmall lines; coverage
    # pings often have nearly identical sizes without being dual-swath pairs.
    sample_names = [n for n in fnames_sorted[:50] if n]
    apply_pair_dup = bool(sample_names) and all(str(n).lower().endswith('.pkl') for n in sample_names)
    if apply_pair_dup:
        try:
            bytes_for_swath_detect = np.asarray(bytes_sorted, dtype=float)
            dup_swath2 = np.zeros(len(bytes_for_swath_detect), dtype=int)
            for i in range(1, len(bytes_for_swath_detect)):
                b_prev = bytes_for_swath_detect[i - 1]
                b_curr = bytes_for_swath_detect[i]
                if np.isfinite(b_prev) and np.isfinite(b_curr) and b_prev > 0 and b_curr > 0:
                    if np.isclose(b_prev, b_curr, rtol=0.01, atol=1.0):
                        dup_swath2[i] = 1
            idx_swath_2 = np.maximum(idx_swath_2, dup_swath2)
        except Exception:
            pass

    idx_swath_1 = np.logical_not(idx_swath_2).astype(int)
    # print('idx_swath_1 =', idx_swath_1)
    # print('idx_swath_2 =', idx_swath_2)
    # print('bytes_sorted =', bytes_sorted)
    # print('dt_s_final =', dt_s_final)

    # step 2: add all bytes since last first swath (i.e., ping cycle data sum, regardless of single or dual swath)
    bytes_arr = np.asarray(bytes_sorted, dtype=float)

    # Some Swath PKL streams carry paired duplicate byte deltas (swath1 ~= swath2),
    # while raw processing effectively reflects ping-cycle deltas. Detect and suppress
    # duplicate swath-2 contribution to keep PKL and raw rates consistent.
    try:
        sw1_idx = np.where(idx_swath_1 == 1)[0]
        dup_matches = 0
        dup_total = 0
        for i in sw1_idx:
            j = i + 1
            if j < len(bytes_arr) and idx_swath_2[j] == 1:
                b1 = bytes_arr[i]
                b2 = bytes_arr[j]
                if np.isfinite(b1) and np.isfinite(b2) and b1 > 0 and b2 > 0:
                    dup_total += 1
                    if np.isclose(b1, b2, rtol=0.01, atol=1.0):
                        dup_matches += 1
        dup_ratio = (dup_matches / dup_total) if dup_total > 0 else 0.0
    except Exception:
        dup_ratio = 0.0

    suppress_swath2_bytes = apply_pair_dup and dup_ratio >= 0.5
    if suppress_swath2_bytes:
        update_log(self, f'Info: suppressing duplicate swath-2 byte deltas for {det_name} (pair-dup ratio={dup_ratio:.2f})')
        # For strongly duplicated pair streams, collapse to one sample per pair (0,2,4,...).
        keep_idx = np.arange(0, len(bytes_arr), 2, dtype=int)
        if len(keep_idx) >= 3:
            # Collapse duplicate swath pairs into one ping-cycle series for rate calculations.
            time_sorted = [time_sorted[i] for i in keep_idx]
            z_mean_sorted = [z_mean_sorted[i] for i in keep_idx]
            if c_mean_sorted is not None:
                c_mean_sorted = [c_mean_sorted[i] for i in keep_idx]
            fnames_sorted = [fnames_sorted[i] for i in keep_idx]
            wcd_fac_sorted = [wcd_fac_sorted[i] for i in keep_idx]
            bytes_arr = bytes_arr[keep_idx]

            dt_s = np.asarray([np.nan] + [(time_sorted[i] - time_sorted[i - 1]).total_seconds()
                                          for i in range(1, len(time_sorted))], dtype=float)
            dt_s_final = deepcopy(dt_s)
            ping_int_bytes = bytes_arr
            ping_int_time = dt_s_final
            ping_int_dr = np.divide(
                ping_int_bytes, ping_int_time,
                out=np.full_like(ping_int_bytes, np.nan, dtype=np.float64),
                where=ping_int_time != 0
            ) * 3600 / 1000000
        else:
            swath_2_bytes = np.zeros_like(bytes_arr)
            ping_int_bytes = np.add(np.multiply(np.asarray(bytes_sorted), idx_swath_1), np.append(swath_2_bytes[1:], 0))
            swath_2_time = np.multiply(dt_s_final, idx_swath_2)
            ping_int_time = np.add(np.multiply(dt_s_final, idx_swath_1), np.append(swath_2_time[1:], 0))
            ping_int_dr = np.divide(
                ping_int_bytes, ping_int_time,
                out=np.full_like(ping_int_bytes, np.nan, dtype=np.float64),
                where=ping_int_time != 0
            ) * 3600 / 1000000
    else:
        swath_2_bytes = np.multiply(bytes_arr, idx_swath_2)  # array of bytes from swath 2 only
        ping_int_bytes = np.add(np.multiply(np.asarray(bytes_sorted), idx_swath_1), np.append(swath_2_bytes[1:], 0))

        # step 3: add all time since last first swath (i.e., ping interval, regardless of single or dual swath)
        swath_2_time = np.multiply(dt_s_final, idx_swath_2)  # array of dt sec from swath 2 only
        ping_int_time = np.add(np.multiply(dt_s_final, idx_swath_1), np.append(swath_2_time[1:], 0))

        # step 4: get data rate between pings
        # Fix divide by zero error in data rate calculation
        ping_int_dr = np.divide(
            ping_int_bytes, ping_int_time,
            out=np.full_like(ping_int_bytes, np.nan, dtype=np.float64),
            where=ping_int_time != 0
        ) * 3600 / 1000000

    # DEBUG: Print first 10 values
    # DEBUG: First 10 ping_int_bytes: ping_int_bytes[:10]
    # DEBUG: First 10 ping_int_time: ping_int_time[:10]
    # DEBUG: First 10 ping_int_dr: ping_int_dr[:10]

    # print('ping_int_bytes has len = ', len(ping_int_bytes), ' and = ', ping_int_bytes)
    # print('ping_int_time has len = ', len(ping_int_time), ' and = ', ping_int_time)
    # print('ping_int_dr has len = ', len(ping_int_dr), ' and = ', ping_int_dr)

    # set time interval thresholds to ignore swaths occurring sooner or later (i.e., second swath in dual swath mode or
    # first ping at start of logging, or after missing several pings, or after gap in recording, etc.)
    # dt_min_threshold = 0.25
    # dt_max_threshold = 35.0
    dt_min_threshold = [self.ping_int_min, float(self.min_ping_int_tb.text())][int(self.ping_int_gb.isChecked())]
    dt_max_threshold = [self.ping_int_max, float(self.max_ping_int_tb.text())][int(self.ping_int_gb.isChecked())]

    outlier_idx = np.logical_or(np.less(dt_s, dt_min_threshold), np.greater(dt_s, dt_max_threshold))
    dt_s_final[outlier_idx] = np.nan  #
    ping_int_dr[outlier_idx] = np.nan  # exclude ping intervals outside desired range
    # print('ping interval outlier idx total nans = ', np.sum(outlier_idx))
    # print('len(ping_int_dr=', len(ping_int_dr))
    # print('len c_all_sorted before setting nans =', len(c_mean_sorted))

    # the data rate results may have two distinct sets of results for a given depth due to the order of datagrams logged
    # in the raw file; for instance, depending on ping rate, there may be one extra position datagram present between
    # some sets of pings and not others, resulting in two distinct trends in the data rate vs depth curve(s); as a test,
    # try a running average window through the data rate time series (so as to average across only pings near each other
    # in time, and not inadvertantly average across pings at the same depth that may have been collected under different
    # runtime parameters and, thus, real time data rates)
    dr = ping_int_dr

    window_len = min(100, len(dr))
    # Fix empty slice error by handling cases where all values in the window are NaN
    dr_smoothed = np.array([np.nanmean(dr[i:i+window_len]) if not np.all(np.isnan(dr[i:i+window_len])) else np.nan for i in range(len(dr))])
    # DEBUG: First 10 dr_smoothed: dr_smoothed[:10]
    dr_smoothed_wcd = np.multiply(dr_smoothed, wcd_fac_sorted)
    dr_smoothed_total = np.add(dr_smoothed, dr_smoothed_wcd)

    # print('dr_smoothed = ', dr_smoothed)
    # print('dr_smoothed_wcd =', dr_smoothed_wcd)
    # print('dr_smoothed_total =', dr_smoothed_total)

    # print('len(dr_smoothed) and len(dr_smoothed_wcd) =', len(dr_smoothed), len(dr_smoothed_wcd))
    # print('lens of dr_smoothed, dt_s_final, c_mean_sorted, z_mean_sorted, and fnames_sorted = ', len(dr_smoothed),
    # 	  len(dr_smoothed_wcd), len(dt_s_final), len(c_mean_sorted), len(z_mean_sorted), len(fnames_sorted))

    # add filename annotations
    self.fnames_sorted = fnames_sorted
    # print('first 30 values:', dr_smoothed[0:30], dt_s_final[0:30], self.fnames_sorted[0:30],
    # 	  c_mean_sorted[0:30], z_mean_sorted[0:30])

    local_label = ('Archive data' if is_archive else 'New data')

    # update x limits for axis resizing during each plot call
    # Fix All-NaN slice error by checking if dr_smoothed contains any valid values
    if not np.all(np.isnan(dr_smoothed)):
        self.dr_max = max([self.dr_max, np.nanmax(np.abs(np.asarray(dr_smoothed)))])
    else:
        # If all values are NaN, keep the existing dr_max
        pass
        
    # Check if we have any valid data to plot
    valid_data_mask = ~np.isnan(dr_smoothed) & ~np.isnan(z_mean_sorted)
    if not np.any(valid_data_mask):
        # DEBUG: No valid data rate data to plot - all values are NaN
        # DEBUG: Attempting to fix NaN values in time differences
        update_log(self, 'Warning: No valid data rate data available - attempting to fix NaN values')
        
        # Try to fix NaN values in time differences by interpolating
        valid_time_mask = ~np.isnan(dt_s_final)
        if np.any(valid_time_mask):
            # Interpolate NaN values in time differences
            valid_indices = np.where(valid_time_mask)[0]
            valid_times = dt_s_final[valid_indices]
            
            # Create interpolation function
            from scipy.interpolate import interp1d
            try:
                f_interp = interp1d(valid_indices, valid_times, kind='linear', 
                                   bounds_error=False, fill_value=np.nan)
                all_indices = np.arange(len(dt_s_final))
                dt_s_final_fixed = f_interp(all_indices)
                
                # Recalculate data rate with fixed time differences
                ratio = np.divide(bytes_sorted, dt_s_final_fixed, out=np.full_like(bytes_sorted, np.nan, dtype=np.float64), where=dt_s_final_fixed != 0)
                
                # Apply the same smoothing window as the original code
                window_len = min(100, len(ratio))
                dr_smoothed = np.array([np.nanmean(ratio[i:i+window_len]) if not np.all(np.isnan(ratio[i:i+window_len])) else np.nan for i in range(len(ratio))])
                dr_smoothed_wcd = np.multiply(dr_smoothed, wcd_fac_sorted)
                dr_smoothed_total = np.add(dr_smoothed, dr_smoothed_wcd)
                
                # Update valid data mask
                valid_data_mask = ~np.isnan(dr_smoothed) & ~np.isnan(z_mean_sorted)
                print(f'DEBUG: Fixed {np.sum(~valid_time_mask)} NaN time differences, now have {np.sum(valid_data_mask)} valid data points')
            except Exception as e:
                print(f'DEBUG: Failed to interpolate time differences: {e}')
                update_log(self, 'Error: Could not fix NaN values in time differences')
                return
        else:
            # DEBUG: No valid time differences found, cannot calculate data rate
            update_log(self, 'Error: No valid time differences available for data rate calculation')
            return
    self.pi_max = max([self.pi_max, np.nanmax(np.abs(np.asarray(dt_s_final)))])

    # Convert to numpy arrays and filter out NaN, infinite, and problematic values before plotting
    dr_smoothed_arr = np.asarray(dr_smoothed)
    z_mean_sorted_arr = np.asarray(z_mean_sorted)
    dr_smoothed_total_arr = np.asarray(dr_smoothed_total)
    dt_s_final_arr = np.asarray(dt_s_final)
    
    # Ensure c_mean_sorted is a numpy array for proper indexing when using colormap values
    if c_mean_sorted is not None:
        c_mean_sorted_arr = np.asarray(c_mean_sorted) if hasattr(c_mean_sorted, '__len__') else c_mean_sorted
    else:
        c_mean_sorted_arr = None
    
    valid_mask = ~(np.isnan(dr_smoothed_arr) | np.isnan(z_mean_sorted_arr) | np.isinf(dr_smoothed_arr) | np.isinf(z_mean_sorted_arr) | (dr_smoothed_arr < 0) | (z_mean_sorted_arr < -10000))
    dr_smoothed_valid = dr_smoothed_arr[valid_mask]
    z_mean_sorted_valid = z_mean_sorted_arr[valid_mask]
    if c_mean_sorted_arr is not None:
        c_mean_sorted_valid = c_mean_sorted_arr[valid_mask]
    else:
        c_mean_sorted_valid = _data_rate_solid_colors(self, is_archive, len(z_mean_sorted_valid))
    
    valid_mask_total = ~(np.isnan(dr_smoothed_total_arr) | np.isnan(z_mean_sorted_arr) | np.isinf(dr_smoothed_total_arr) | np.isinf(z_mean_sorted_arr) | (dr_smoothed_total_arr < 0) | (z_mean_sorted_arr < -10000))
    dr_smoothed_total_valid = dr_smoothed_total_arr[valid_mask_total]
    z_mean_sorted_total_valid = z_mean_sorted_arr[valid_mask_total]
    if c_mean_sorted_arr is not None:
        c_mean_sorted_total_valid = c_mean_sorted_arr[valid_mask_total]
    else:
        c_mean_sorted_total_valid = _data_rate_solid_colors(self, is_archive, len(z_mean_sorted_total_valid))
    
    valid_mask_dt = ~(np.isnan(dt_s_final_arr) | np.isnan(z_mean_sorted_arr) | np.isinf(dt_s_final_arr) | np.isinf(z_mean_sorted_arr) | (dt_s_final_arr < 0) | (z_mean_sorted_arr < -10000))
    dt_final_valid = dt_s_final_arr[valid_mask_dt]
    z_mean_sorted_dt_valid = z_mean_sorted_arr[valid_mask_dt]
    if c_mean_sorted_arr is not None:
        c_mean_sorted_dt_valid = c_mean_sorted_arr[valid_mask_dt]
    else:
        c_mean_sorted_dt_valid = _data_rate_solid_colors(self, is_archive, len(z_mean_sorted_dt_valid))
    
    # Additional validation: ensure we have valid data to plot
    if not skip_left_data_rate_plot and len(dr_smoothed_valid) == 0:
        # DEBUG: No valid data rate values after filtering
        update_log(self, 'Warning: No valid data rate values to plot')
        return
        
    if len(z_mean_sorted_valid) == 0:
        # DEBUG: No valid depth values after filtering
        update_log(self, 'Warning: No valid depth values to plot')
        return
        
    # DEBUG: Filtered data - dr_smoothed: {len(dr_smoothed_valid)}/{len(dr_smoothed)}, z_mean_sorted: {len(z_mean_sorted_valid)}/{len(z_mean_sorted)}
    # DEBUG: dr_smoothed_valid range: [{np.min(dr_smoothed_valid)}, {np.max(dr_smoothed_valid)}]
    # DEBUG: z_mean_sorted_valid range: [{np.min(z_mean_sorted_valid)}, {np.max(z_mean_sorted_valid)}]

    # DEBUG: Filtered data - dr_smoothed: {len(dr_smoothed_valid)}/{len(dr_smoothed)} valid points
    # DEBUG: Filtered data - dr_smoothed_total: {len(dr_smoothed_total_valid)}/{len(dr_smoothed_total)} valid points
    # DEBUG: Filtered data - dt_final: {len(dt_final_valid)}/{len(dt_s_final)} valid points

    try:
        use_colormap = _data_rate_should_color_by_type(self, is_archive)
        plot_solid = not use_colormap

        if not skip_left_data_rate_plot:
            self.h_data_rate_smoothed = _data_rate_scatter(
                self, self.data_rate_ax1, dr_smoothed_valid, z_mean_sorted_valid, c_mean_sorted_valid,
                style=style, solid=plot_solid, label=local_label, marker='o')
            self.h_data_rate_smoothed_total = _data_rate_scatter(
                self, self.data_rate_ax1, dr_smoothed_total_valid, z_mean_sorted_total_valid,
                c_mean_sorted_total_valid, style=style, solid=plot_solid, label=local_label, marker='+')

        self.h_ping_interval = _data_rate_scatter(
            self, self.data_rate_ax2, dt_final_valid, z_mean_sorted_dt_valid, c_mean_sorted_dt_valid,
            style=style, solid=plot_solid, label=local_label, marker='o')

        if plot_solid and not skip_left_data_rate_plot:
            self.legend_handles_data_rate.append(self.h_data_rate_smoothed)

    except Exception as e:
        # DEBUG: Failed to plot data rate: {e}
        # DEBUG: dr_smoothed shape: {np.shape(dr_smoothed)}, z_mean_sorted shape: {np.shape(z_mean_sorted)}
        # DEBUG: dr_smoothed dtype: {dr_smoothed.dtype}, z_mean_sorted dtype: {z_mean_sorted.dtype}
        # DEBUG: dr_smoothed has NaN: {np.any(np.isnan(dr_smoothed))}, z_mean_sorted has NaN: {np.any(np.isnan(z_mean_sorted))}
        # DEBUG: dr_smoothed range: [{np.nanmin(dr_smoothed)}, {np.nanmax(dr_smoothed)}]
        # DEBUG: z_mean_sorted range: [{np.nanmin(z_mean_sorted)}, {np.nanmax(z_mean_sorted)}]
        update_log(self, f'Error: Failed to plot data rate - {str(e)}')
        return

    try:
        # set data rate x max based on actual values
        # self.data_rate_ax1.set_xlim(0.0, np.ceil(np.nanmax(dr_smoothed))*1.1)
        try:
            # self.data_rate_ax1.set_xlim(0.0, np.ceil(np.nanmax(dr_smoothed_total))*1.1)  # try to accommodate wcd total
            self.data_rate_ax1.set_xlim(0.0, self.max_dr*self.swath_ax_margin)  # try to accommodate wcd total

        except:
            # Fix All-NaN slice error by checking if dr_smoothed contains any valid values
            if not np.all(np.isnan(dr_smoothed)):
                self.data_rate_ax1.set_xlim(0.0, np.ceil(np.nanmax(dr_smoothed))*1.1)  # if total with wcd is all nans
            else:
                # If all values are NaN, set a default limit
                self.data_rate_ax1.set_xlim(0.0, 1000.0)  # default limit when no valid data


        # self.data_rate_ax1.set_ylim(self.swath_ax.get_ylim()[1])  # match depth limit

        # set ping interval x max based on actual values or the filter values
        # ping_int_xlim = [np.nanmax(dt_s_final), float(self.max_ping_int_tb.text())][int(self.ping_int_gb.isChecked())]
        # self.data_rate_ax2.set_xlim(0.0, np.ceil(ping_int_xlim)*1.1)  # add 10% upper xlim margin
        # self.data_rate_ax2.set_ylim(self.swath_ax.get_ylim()[1])  # match depth limit

        self.data_canvas.draw()
        plt.show()
        # DEBUG: Successfully updated data rate plot display
        
    except Exception as e:
        # DEBUG: Failed to update data rate plot display: {e}
        update_log(self, f'Error: Failed to update data rate plot display - {str(e)}')

# def update_annot(self, ind):  # adapted from SO example
# 	print('madee it to UPDATE_ANNOT')
# 	pos = self.h_data_rate_smoothed.get_offsets()[ind["ind"][0]]
# 	self.annot.xy = pos
# 	text = "{}, {}".format(" ".join(list(map(str,ind["ind"]))),
# 						   " ".join([self.fnames_sorted[n] for n in ind["ind"]]))
# 	print('got text:', text)
# 	self.annot.set_text(text)
# 	self.annot.get_bbox_patch().set_facecolor(cmap(norm(c[ind["ind"][0]])))
# 	self.annot.get_bbox_patch().set_alpha(0.4)
# 	print('leaving update_annot')
#
#
# def hover(self, event):  # adapted from SO example
# 	print('made it to HOVER')
# 	vis = self.annot.get_visible()
# 	if event.inaxes == ax:
# 		cont, ind = self.h_data_rate_smoothed.contains(event)
# 		if cont:
# 			update_annot(ind)
# 			self.annot.set_visible(True)
# 			self.data_canvas.draw_idle()
# 		else:
# 			if vis:
# 				self.annot.set_visible(False)
# 				self.data_canvas.draw_idle()
#
# 	# plt.show()


def plot_time_diff(self):
    # print('\n\n\n****** in plot_time_diff')
    # print('self.skm_time has keys =', self.skm_time.keys())

    for f in self.skm_time.keys():

        # if self.print_updates:
        # 	print('plotting skm_time for f = ', f)
        # 	print('self.skm_time[f] =', self.skm_time[f])
        # 	print('self.skm_time[f][SKM_header_datetime] =', self.skm_time[f]['SKM_header_datetime'])

        hdr_dt = self.skm_time[f]['SKM_header_datetime']
        raw_dt = self.skm_time[f]['SKM_sample_datetime']
        skm_time_diff_ms = [1000*(hdr_dt[i] - raw_dt[i]).total_seconds() for i in range(len(hdr_dt))]

        # print('got skm_time_diff =', skm_time_diff)
        # skm_time_diff = [self.skm_time[f]['SKM_header_datetime'][i] - self.skm_time[f]['SKM_sample_datetime']
        # print('len(skm_time_diff_ms) =', len(skm_time_diff_ms))
        # print('got first ten skm_time_diff_ms =', skm_time_diff_ms[0:10])
        # print(' convert to seconds =', skm_time_diff.total_seconds())
        # print('convert to milliseconds =', 1000*skm_time_diff.total_seconds())

        self.time_ax1.plot(self.skm_time[f]['SKM_header_datetime'], skm_time_diff_ms)

def plot_hist(self):
    # plot histogram of soundings versus depth for new and archive data
    z_all_new = []
    z_all_arc = []
    hist_data = []  # list of hist arrays
    labels = []  # label list
    clist = []  # color list

    # add new data only if it exists and is displayed
    if all(k in self.det for k in ['z_port', 'z_stbd']) and self.show_data_chk.isChecked():
        z_all_new.extend(self.det['z_port'] + self.det['z_stbd'])
        labels.append('New')
        clist.append('black')
        hist_data.append(np.asarray(z_all_new))

    if self.show_data_chk_arc.isChecked():  # try to add archive data only if displayed
        for k in self.det_archive.keys():  # loop through all files in det_archive, if any, and add data
            # Handle both new format (z_port/z_stbd) and old format (x_port/x_stbd) archive files
            if 'z_port' in self.det_archive[k] and 'z_stbd' in self.det_archive[k]:
                z_all_arc.extend(self.det_archive[k]['z_port'] + self.det_archive[k]['z_stbd'])
            elif 'x_port' in self.det_archive[k] and 'x_stbd' in self.det_archive[k]:
                z_all_arc.extend(self.det_archive[k]['x_port'] + self.det_archive[k]['x_stbd'])
        if z_all_arc:  # Only add if we found data
            labels.append('Arc.')
            clist.append('darkgray')
            hist_data.append(np.asarray(z_all_arc))

    # print('heading to hist plot, hist_data=', hist_data, 'and clist=', clist)

    z_range = (0, self.swath_ax_margin * self.z_max)  # match z range of swath plot
    if hist_data and clist:
        self.hist_ax.hist(hist_data, range=z_range, bins=30, color=clist, histtype='bar',
                          orientation='horizontal', label=labels, log=True, rwidth=0.40*len(labels))

        if self.colorbar_chk.isChecked():  # add colorbar
            self.hist_legend = self.hist_ax.legend(
                fontsize=self.cbar_font_size, loc=self.cbar_loc, borderpad=0.03,
                framealpha=0.85, facecolor='white', edgecolor='none')
            _style_legend_or_colorbar_background(self.hist_legend, alpha=0.85)

            for patch in self.hist_legend.get_patches():  # reduce size of patches to fit on narrow subplot
                patch.set_width(5)
                patch.set_x(10)

def calc_coverage_trend(self, z_all, y_all, is_archive):
    print('attempting to process and export trend for Gap Filler')

    try:
        print('trying to calculate means and medians')
        n_steps = 10
        if hasattr(self, 'trend_steps_cbox'):
            try:
                n_steps = int(self.trend_steps_cbox.currentText())
            except (ValueError, TypeError):
                n_steps = 10
        # n_steps depth bands => n_steps+1 bin edges
        # Convert to numpy arrays and only use valid points for bin counts/means.
        # In your detection dictionaries, missing port/stbd soundings are often stored as depth=0.
        # Those placeholder points can incorrectly inflate shallowest-bin counts, so we exclude depth==0.
        z_arr = np.asarray(z_all, dtype=float)
        y_abs_arr = np.abs(np.asarray(y_all, dtype=float))
        valid_idx = np.isfinite(z_arr) & np.isfinite(y_abs_arr) & (z_arr > 0)

        z_valid = z_arr[valid_idx]
        y_valid = y_abs_arr[valid_idx]
        n_bins = max(1, int(n_steps))
        if z_valid.size == 0:
            # No valid points; return an all-zero trend
            z_min = float(np.nanmin(z_arr)) if np.any(np.isfinite(z_arr)) else 0.0
            z_max = float(np.nanmax(z_arr)) if np.any(np.isfinite(z_arr)) else 0.0
            if not np.isfinite(z_min):
                z_min = 0.0
            if not np.isfinite(z_max) or z_max <= z_min:
                z_max = z_min + 1.0
            bins = np.linspace(z_min, z_max, n_bins + 1)
            dz = float(bins[1] - bins[0])
            z_centers = bins[:-1] + dz / 2.0
            bin_ids = np.asarray([], dtype=int)
            y_valid = np.asarray([], dtype=float)
        else:
            z_min = float(np.nanmin(z_valid))
            z_max = float(np.nanmax(z_valid))
            if not np.isfinite(z_min):
                z_min = 0.0
            if not np.isfinite(z_max) or z_max <= z_min:
                z_max = z_min + 1.0
            bins = np.linspace(z_min, z_max, n_bins + 1)
            dz = float(bins[1] - bins[0])
            z_centers = bins[:-1] + dz / 2.0
            # Histogram-style edges: last bin includes z_max (np.digitize misses that edge)
            bin_ids = np.searchsorted(bins, z_valid, side='right') - 1
            bin_ids = np.clip(bin_ids, 0, n_bins - 1)

        # Selected method for per-band width
        method = 'Mean'
        if hasattr(self, 'trend_method_cbox'):
            try:
                method = str(self.trend_method_cbox.currentText())
            except Exception:
                method = 'Mean'

        # Minimum points per depth band for the trend calculation
        min_points = 10
        if hasattr(self, 'trend_min_points_tb'):
            try:
                txt = str(self.trend_min_points_tb.text()).strip()
                min_points = int(float(txt)) if txt else 10
            except Exception:
                min_points = 10
        min_points = max(1, int(min_points))

        # Compute mean/std only for bins meeting min_points; otherwise width stays 0
        bin_means = np.zeros(n_bins, dtype=float)
        bin_stds = np.zeros(n_bins, dtype=float)
        bin_counts = np.zeros(n_bins, dtype=int)

        for bi in range(n_bins):
            mask = (bin_ids == bi)
            c = int(np.count_nonzero(mask))
            bin_counts[bi] = c
            if c >= min_points:
                vals = y_valid[mask]
                m = float(np.mean(vals)) if vals.size else 0.0
                sd = float(np.std(vals)) if vals.size else 0.0
                bin_means[bi] = m if np.isfinite(m) else 0.0
                bin_stds[bi] = sd if np.isfinite(sd) else 0.0

        if method == 'Mean':
            trend_bin_means = bin_means.copy()
        elif method in ('Mean + StdDev', 'Mean+σ'):
            trend_bin_means = bin_means + bin_stds
        elif method in ('Mean + (2 * StdDev)', 'Mean+2σ'):
            trend_bin_means = bin_means + 2.0 * bin_stds
        elif method == 'Spline':
            # Fit spline only using bins with enough points; anchor at (0,0)
            keep = (bin_counts >= min_points) & np.isfinite(z_centers) & np.isfinite(bin_means) & (bin_means > 0)
            if np.sum(keep) >= 4:
                z_fit = np.concatenate(([0.0], z_centers[keep]))
                w_fit = np.concatenate(([0.0], bin_means[keep]))
                wts = np.concatenate(([50.0], np.ones(int(np.sum(keep)), dtype=float)))
                s_val = float(max(1e-6, len(w_fit) * np.nanvar(w_fit) * 0.25))
                spl = UnivariateSpline(z_fit, w_fit, w=wts, k=3, s=s_val)
                trend_bin_means = spl(z_centers).astype(float)
            else:
                trend_bin_means = bin_means.copy()
        else:
            trend_bin_means = bin_means.copy()

        # Enforce min_points after every method so spline/sigma cannot fill sparse bins
        trend_bin_means = np.asarray(trend_bin_means, dtype=float)
        trend_bin_means[bin_counts < min_points] = 0.0
        trend_bin_means = np.maximum(0.0, trend_bin_means)
        trend_bin_means = trend_bin_means.tolist()

        # bin centers used for plotting
        trend_bin_centers = z_centers.tolist()

        if self.show_coverage_trend_chk.isChecked():
            # Only draw trend for the source selected in Trend tab (so we get one set of 20 points, not one per dataset)
            draw_trend = False
            if hasattr(self, 'trend_source_cbox'):
                selected = str(self.trend_source_cbox.currentText())
                draw_trend = (is_archive and selected == 'Archive') or (not is_archive and selected == 'Swath')
            else:
                draw_trend = True
            if draw_trend:
                c_trend = ['black', 'gray'][is_archive]
                trend_bin_means_plot = trend_bin_means + ([-1*i for i in trend_bin_means])
                trend_bin_centers_plot = 2*trend_bin_centers
                # If calc_coverage_trend is triggered directly (e.g. button press),
                # we may not have cleared the axes; ensure we don't accumulate multiple
                # trend scatters/lines.
                if hasattr(self, 'trend_artists'):
                    for art in list(self.trend_artists):
                        try:
                            art.remove()
                        except Exception:
                            pass
                    self.trend_artists = []
                else:
                    self.trend_artists = []
                h = self.swath_ax.scatter(trend_bin_means_plot, trend_bin_centers_plot,
                                          marker='o', s=10, c=c_trend)
                self.h_trend = h
                self.trend_artists.append(h)
                # If using spline method, also draw a smooth curve through the trend
                try:
                    if hasattr(self, 'trend_method_cbox') and str(self.trend_method_cbox.currentText()) == 'Spline':
                        zc = np.asarray(trend_bin_centers, dtype=float)
                        wc = np.asarray(trend_bin_means, dtype=float)
                        keep = (bin_counts >= min_points) & np.isfinite(zc) & np.isfinite(wc) & (wc > 0)
                        if np.sum(keep) >= 4:
                            z_fit = np.concatenate(([0.0], zc[keep]))
                            w_fit = np.concatenate(([0.0], wc[keep]))
                            wts = np.concatenate(([50.0], np.ones(np.sum(keep), dtype=float)))
                            s_val = float(max(1e-6, len(w_fit) * np.nanvar(w_fit) * 0.25))
                            spl = UnivariateSpline(z_fit, w_fit, w=wts, k=3, s=s_val)
                            z_line = np.linspace(0.0, float(np.nanmax(zc[keep])), 200)
                            w_line = np.maximum(0.0, spl(z_line))
                            line_bin = np.clip(np.searchsorted(bins, z_line, side='right') - 1, 0, n_bins - 1)
                            w_line[bin_counts[line_bin] < min_points] = 0.0
                            line1, = self.swath_ax.plot(w_line, z_line, color=c_trend, linewidth=1.0)
                            line2, = self.swath_ax.plot(-w_line, z_line, color=c_trend, linewidth=1.0)
                            self.trend_artists.extend([line1, line2])
                except Exception:
                    pass
            # self.h_trend = self.swath_ax.scatter(trend_bin_means, trend_bin_centers,
            # 					  marker='o', s=10, c=c_trend)
            # self.swath_ax.scatter([-1*i for i in trend_bin_means], trend_bin_centers,
            # 					  marker='o', s=10, c=c_trend)

        if is_archive:
            self.trend_bin_centers_arc = trend_bin_centers
            self.trend_bin_means_arc = trend_bin_means
            self.trend_bin_counts_arc = [int(c) for c in bin_counts]

        else:
            self.trend_bin_centers = trend_bin_centers
            self.trend_bin_means = trend_bin_means
            self.trend_bin_counts = [int(c) for c in bin_counts]

        # Update Trend tab table, if present
        try:
            if hasattr(self, 'trend_table'):
                update_trend_table_from_arrays(self, is_archive)
        except Exception:
            pass

    except Exception as e:
        print('error calculating or plotting Gap Filler coverage:', e)
        import traceback
        traceback.print_exc()

def export_gap_filler_trend(self):
    # export coverage trend for Gap Filler
    print('attempting to process and export trend for Gap Filler')
    # Use the source currently selected in the Trend tab (Swath/Archive)
    is_archive = False
    if hasattr(self, 'trend_source_cbox'):
        is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
    print('is_archive =', is_archive)
    z = [self.trend_bin_centers, self.trend_bin_centers_arc][is_archive]
    y = [self.trend_bin_means, self.trend_bin_means_arc][is_archive]

    print('in export_gap_filler_trend, z = ', z, ' and y =', y)

    if z and y:
    # if self.trend_bin_means and self.trend_bin_centers:
    # 	nwd = 2 * np.asarray(self.trend_bin_means) / np.asarray(self.trend_bin_centers)  # calculate water depth multiple
        nwd = 2 * np.asarray(y) / np.asarray(z)  # calculate water depth multiple
        # print('bin centers = ', self.trend_bin_centers)
        # print('bin centers = ')
        # print('bin means = ', self.trend_bin_means)
        print('nwd = ', nwd)

        update_log(self, 'Calculated coverage trend from filtered data')

        trend_name = '_'.join([self.ship_name, self.model_name]) + '_' + [self.cruise_name, 'archive'][is_archive]
        trend_name = "".join([c for c in trend_name if c.isalnum() or c in ['-', '_']]) + '.txt'  # remove any / \ etc

        current_path = self.export_save_dir.replace('\\', '/')
        trend_path = QtWidgets.QFileDialog.getSaveFileName(self, 'Save trend file', current_path + '/' + trend_name)
        fname_out = trend_path[0]


def update_trend_table_from_arrays(self, is_archive=False):
    """Populate the Trend tab table from the current trend_bin_centers / trend_bin_means arrays."""
    if not hasattr(self, 'trend_table'):
        return
    z = [self.trend_bin_centers, self.trend_bin_centers_arc][is_archive]
    y = [self.trend_bin_means, self.trend_bin_means_arc][is_archive]
    # Optional informational count per depth band
    counts = None
    if is_archive:
        counts = getattr(self, 'trend_bin_counts_arc', None)
    else:
        counts = getattr(self, 'trend_bin_counts', None)
    if counts is None:
        counts = [0] * len(z)
    else:
        try:
            counts = [int(c) for c in counts]
        except (TypeError, ValueError):
            counts = [0] * len(z)
        if len(counts) != len(z):
            counts = [0] * len(z)
    table = self.trend_table
    table.blockSignals(True)
    table.setRowCount(len(z))
    for i, (depth, width) in enumerate(zip(z, y)):
        depth_item = QtWidgets.QTableWidgetItem(f"{depth:.2f}")
        width_item = QtWidgets.QTableWidgetItem(f"{width:.2f}")
        count_item = QtWidgets.QTableWidgetItem(str(int(counts[i])))
        depth_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        width_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        count_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        # Make # Points column non-editable
        count_flags = count_item.flags()
        count_item.setFlags(count_flags & ~QtCore.Qt.ItemFlag.ItemIsEditable)
        table.setItem(i, 0, depth_item)
        table.setItem(i, 1, width_item)
        table.setItem(i, 2, count_item)
    table.blockSignals(False)


def replot_coverage_trend_from_arrays(self, is_archive=False):
    """Redraw the coverage trend scatter (and spline curve, if selected) from current trend arrays."""
    # Remove any existing trend artists so we don't accumulate points
    if hasattr(self, 'trend_artists'):
        for art in list(self.trend_artists):
            try:
                art.remove()
            except Exception:
                pass
        self.trend_artists = []
    else:
        self.trend_artists = []

    # Only draw if the UI checkbox is enabled
    if not (hasattr(self, 'show_coverage_trend_chk') and self.show_coverage_trend_chk.isChecked()):
        if hasattr(self, 'swath_canvas'):
            self.swath_canvas.draw_idle()
        return

    z = [self.trend_bin_centers, self.trend_bin_centers_arc][is_archive]
    y = [self.trend_bin_means, self.trend_bin_means_arc][is_archive]
    if not z or not y or len(z) != len(y):
        if hasattr(self, 'swath_canvas'):
            self.swath_canvas.draw_idle()
        return

    c_trend = ['black', 'gray'][is_archive]
    trend_bin_means_plot = y + ([-1 * i for i in y])
    trend_bin_centers_plot = 2 * np.asarray(z, dtype=float)

    h = self.swath_ax.scatter(trend_bin_means_plot, trend_bin_centers_plot,
                              marker='o', s=10, c=c_trend)
    self.h_trend = h
    self.trend_artists.append(h)

    # If spline method is selected, draw a smooth curve as well
    try:
        method = str(self.trend_method_cbox.currentText()) if hasattr(self, 'trend_method_cbox') else 'Mean'
        if method == 'Spline':
            zc = np.asarray(z, dtype=float)
            wc = np.asarray(y, dtype=float)
            keep = np.isfinite(zc) & np.isfinite(wc) & (wc > 0)
            if np.sum(keep) >= 4:
                z_fit = np.concatenate(([0.0], zc[keep]))
                w_fit = np.concatenate(([0.0], wc[keep]))
                wts = np.concatenate(([50.0], np.ones(int(np.sum(keep)), dtype=float)))
                s_val = float(max(1e-6, len(w_fit) * np.nanvar(w_fit) * 0.25))
                spl = UnivariateSpline(z_fit, w_fit, w=wts, k=3, s=s_val)
                z_line = np.linspace(0.0, float(np.nanmax(zc[keep])), 200)
                w_line = np.maximum(0.0, spl(z_line))
                line1, = self.swath_ax.plot(w_line, z_line, color=c_trend, linewidth=1.0)
                line2, = self.swath_ax.plot(-w_line, z_line, color=c_trend, linewidth=1.0)
                self.trend_artists.extend([line1, line2])
    except Exception:
        pass

    if hasattr(self, 'swath_canvas'):
        self.swath_canvas.draw_idle()


def _trend_edit_get_source_arrays(self):
    """Return (is_archive, z_list, y_list) for current trend source; or (None, None, None) if not available."""
    is_archive = False
    if hasattr(self, 'trend_source_cbox'):
        is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
    z = [self.trend_bin_centers, self.trend_bin_centers_arc][is_archive]
    y = [self.trend_bin_means, self.trend_bin_means_arc][is_archive]
    if not z or not y:
        return None, None, None
    return is_archive, z, y


def _on_trend_pick(self, event):
    """Start drag: record which trend point (band/side) was picked; show original in blue."""
    if not getattr(self, '_trend_width_edit_mode', False):
        return
    if not hasattr(self, 'h_trend') or event.artist != self.h_trend:
        return
    if not event.ind:
        return
    self._trend_drag_ind = int(event.ind[0])
    self._trend_dragging = True
    # Store original position and default color; add blue marker at original position
    offsets = self.h_trend.get_offsets()
    self._trend_drag_original_xy = (float(offsets[self._trend_drag_ind, 0]), float(offsets[self._trend_drag_ind, 1]))
    is_archive = False
    if hasattr(self, 'trend_source_cbox'):
        is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
    self._trend_drag_default_color = ['black', 'gray'][is_archive]
    self._trend_drag_original_artist = self.swath_ax.scatter(
        [self._trend_drag_original_xy[0]], [self._trend_drag_original_xy[1]],
        marker='o', s=50, c='blue', zorder=5, edgecolors='darkblue', linewidths=1.5)
    if hasattr(self, 'swath_canvas'):
        self.swath_canvas.draw_idle()


def _on_trend_motion(self, event):
    """While dragging, update width from x position and keep port/starboard symmetric."""
    if not getattr(self, '_trend_dragging', False):
        return
    if event.inaxes != self.swath_ax or event.xdata is None:
        return
    if not hasattr(self, 'h_trend'):
        return
    is_archive, z, y = _trend_edit_get_source_arrays(self)
    if z is None:
        return
    n = len(y)
    ind = self._trend_drag_ind
    if ind < n:
        band = ind  # starboard point
    else:
        band = ind - n  # port point
    new_width = max(0.0, abs(float(event.xdata)))
    y[band] = new_width
    # Update scatter offsets: order is [starboard 0..n-1, port 0..n-1]
    offsets = self.h_trend.get_offsets()
    depth = float(z[band])
    offsets[band] = [new_width, depth]
    offsets[n + band] = [-new_width, depth]
    self.h_trend.set_offsets(offsets)
    # Color the dragged point red, others keep default
    n_pts = len(offsets)
    default = getattr(self, '_trend_drag_default_color', 'black')
    colors = [default] * n_pts
    colors[self._trend_drag_ind] = 'red'
    self.h_trend.set_facecolors(colors)
    update_trend_table_from_arrays(self, is_archive)
    if hasattr(self, 'swath_canvas'):
        self.swath_canvas.draw_idle()


def _on_trend_release(self, event):
    """End drag: remove blue original marker and restore trend point colors."""
    self._trend_dragging = False
    # Remove blue marker at original position
    if hasattr(self, '_trend_drag_original_artist') and self._trend_drag_original_artist:
        try:
            self._trend_drag_original_artist.remove()
        except Exception:
            pass
        self._trend_drag_original_artist = None
    # Restore uniform color on trend scatter
    if hasattr(self, 'h_trend') and self.h_trend and hasattr(self, '_trend_drag_default_color'):
        n_pts = len(self.h_trend.get_offsets())
        self.h_trend.set_facecolors([self._trend_drag_default_color] * n_pts)
    if hasattr(self, 'swath_canvas'):
        self.swath_canvas.draw_idle()


def start_trend_width_edit(self):
    """Enable drag-to-edit of trend dots on the swath plot. Returns True if enabled."""
    if not hasattr(self, 'h_trend') or self.h_trend is None:
        return False
    if not hasattr(self, 'swath_canvas'):
        return False
    self._trend_width_edit_mode = True
    self._trend_dragging = False
    self.h_trend.set_picker(True)
    self.h_trend.set_pickradius(8)
    cid_pick = self.swath_canvas.mpl_connect('pick_event', lambda e: _on_trend_pick(self, e))
    cid_motion = self.swath_canvas.mpl_connect('motion_notify_event', lambda e: _on_trend_motion(self, e))
    cid_release = self.swath_canvas.mpl_connect('button_release_event', lambda e: _on_trend_release(self, e))
    self._trend_edit_cids = [cid_pick, cid_motion, cid_release]
    return True


def stop_trend_width_edit(self):
    """Disable drag-to-edit and disconnect event handlers; redraw trend from stored arrays so no duplicate points."""
    self._trend_width_edit_mode = False
    self._trend_dragging = False
    # Remove blue original marker if still present
    if hasattr(self, '_trend_drag_original_artist') and self._trend_drag_original_artist:
        try:
            self._trend_drag_original_artist.remove()
        except Exception:
            pass
        self._trend_drag_original_artist = None
    if hasattr(self, '_trend_edit_cids') and hasattr(self, 'swath_canvas'):
        for cid in self._trend_edit_cids:
            try:
                self.swath_canvas.mpl_disconnect(cid)
            except Exception:
                pass
        self._trend_edit_cids = []
    # Remove existing trend scatter(s) and redraw a single trend from stored arrays (edited positions only)
    if hasattr(self, 'trend_artists'):
        for art in list(self.trend_artists):
            try:
                art.remove()
            except Exception:
                pass
        self.trend_artists = []
    if (hasattr(self, 'show_coverage_trend_chk') and self.show_coverage_trend_chk.isChecked() and
            hasattr(self, 'swath_ax')):
        is_archive, z, y = _trend_edit_get_source_arrays(self)
        if z is not None and y is not None:
            c_trend = ['black', 'gray'][is_archive]
            trend_bin_means_plot = y + ([-1 * i for i in y])
            trend_bin_centers_plot = 2 * z
            h = self.swath_ax.scatter(trend_bin_means_plot, trend_bin_centers_plot,
                                      marker='o', s=10, c=c_trend)
            self.h_trend = h
            self.trend_artists = [h]
    if hasattr(self, 'swath_canvas'):
        self.swath_canvas.draw_idle()


def trend_table_cell_changed(self, row, column):
    """Handle edits in the Trend tab table and update the trend plot and export data."""
    try:
        # Informational column only
        if column == 2:
            return
        # Use current trend source (Trend tab Source) for which data we're editing
        is_archive = False
        if hasattr(self, 'trend_source_cbox'):
            is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
        z = [self.trend_bin_centers, self.trend_bin_centers_arc][is_archive]
        y = [self.trend_bin_means, self.trend_bin_means_arc][is_archive]
        if row < 0 or row >= len(z):
            return
        item = self.trend_table.item(row, column)
        if item is None:
            return
        try:
            val = float(item.text())
        except ValueError:
            return
        if column == 0:
            z[row] = val
        elif column == 1:
            # Swath width must be non-negative
            if val < 0:
                val = 0.0
                self.trend_table.blockSignals(True)
                item.setText(f"{val:.2f}")
                self.trend_table.blockSignals(False)
            y[row] = val

        # Write back updated arrays
        if is_archive:
            self.trend_bin_centers_arc = z
            self.trend_bin_means_arc = y
        else:
            self.trend_bin_centers = z
            self.trend_bin_means = y

        # Replot coverage trend using updated arrays (for current source)
        if hasattr(self, 'show_coverage_trend_chk') and self.show_coverage_trend_chk.isChecked():
            c_trend = ['black', 'gray'][is_archive]
            trend_bin_means_plot = y + ([-1 * i for i in y])
            trend_bin_centers_plot = 2 * z
            # Remove all existing trend artists (both new and archive) before replotting
            if hasattr(self, 'trend_artists'):
                for art in list(self.trend_artists):
                    try:
                        art.remove()
                    except Exception:
                        pass
                self.trend_artists = []
            else:
                self.trend_artists = []

            h = self.swath_ax.scatter(trend_bin_means_plot, trend_bin_centers_plot,
                                      marker='o', s=10, c=c_trend)
            self.h_trend = h
            self.trend_artists.append(h)
            self.swath_canvas.draw()
    except Exception:
        # Fail silently if anything unexpected happens; table edits shouldn't crash the app
        pass

        print('trend fname_out = ', fname_out)
        
        # Check if user cancelled the file dialog
        if not fname_out:
            update_log(self, 'Export cancelled by user')
            return
        
        # trend_z = np.round([0] + self.trend_bin_centers + [10000]).tolist()
        trend_z = np.round([0] + z + [10000]).tolist()
        trend_y = np.round([5] + nwd.tolist() + [0], decimals=1).tolist()

        print('trend_z =', trend_z)
        print('trend_y =', trend_y)

        trend_fid = open(fname_out, 'w')
        trend_fid.writelines([str(z) + ' ' + str(y) + '\n' for z, y in zip(trend_z, trend_y)])
        trend_fid.close()
        
        # Save the directory for next time
        if fname_out:
            import os
            save_dir = os.path.dirname(fname_out)
            if save_dir:
                self.export_save_dir = save_dir
                config = load_session_config()
                config["last_export_save_dir"] = save_dir
                save_session_config(config)

    else:
        update_log(self, 'No coverage data available for trend export')

PARAM_TABLE_COLUMNS = [
    ('datetime', 'Date/Time'),
    ('fname', 'File Name'),
    ('ping_mode', 'Depth Mode'),
    ('pulse_form', 'Pulse Form'),
    ('swath_mode', 'Swath Mode'),
    ('max_port_deg', 'Port Limit (deg)'),
    ('max_stbd_deg', 'Stbd Limit (deg)'),
    ('max_port_m', 'Port Coverage (m)'),
    ('max_stbd_m', 'Stbd Coverage (m)'),
    ('frequency', 'Frequency'),
    ('wl_z_m', 'Waterline Z (m)'),
    ('tx_x_m', 'TX X (m)'),
    ('tx_y_m', 'TX Y (m)'),
    ('tx_z_m', 'TX Z (m)'),
    ('tx_r_deg', 'TX Roll (deg)'),
    ('tx_p_deg', 'TX Pitch (deg)'),
    ('tx_h_deg', 'TX Head (deg)'),
    ('rx_x_m', 'RX X (m)'),
    ('rx_y_m', 'RX Y (m)'),
    ('rx_z_m', 'RX Z (m)'),
    ('rx_r_deg', 'RX Roll (deg)'),
    ('rx_p_deg', 'RX Pitch (deg)'),
    ('rx_h_deg', 'RX Head (deg)'),
    ('aps_num', 'APS #'),
    ('aps_x_m', 'APS X (m)'),
    ('aps_y_m', 'APS Y (m)'),
    ('aps_z_m', 'APS Z (m)'),
]

PARAM_TABLE_CHANGED_BG = QColor(255, 243, 176)
PARAM_TABLE_CHANGED_FG = QColor(20, 20, 20)


def _param_values_equal(key, value_a, value_b):
    """Return True when two raw parameter values should be treated as unchanged."""
    if value_a is None and value_b is None:
        return True
    if value_a is None or value_b is None:
        return False
    if key in ('ping_mode', 'swath_mode', 'pulse_form'):
        return str(value_a).rsplit('(')[0].strip() == str(value_b).rsplit('(')[0].strip()
    if isinstance(value_a, (float, int)) or isinstance(value_b, (float, int)):
        try:
            return float(value_a) == float(value_b)
        except (TypeError, ValueError):
            return str(value_a) == str(value_b)
    return value_a == value_b


def configure_param_table(self):
    """Initialize the Parameters tab table widget."""
    if not hasattr(self, 'param_table'):
        return
    self.param_table.clear()
    self.param_table.setColumnCount(len(PARAM_TABLE_COLUMNS))
    self.param_table.setRowCount(0)
    self.param_table.setHorizontalHeaderLabels([label for _, label in PARAM_TABLE_COLUMNS])
    self.param_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    self.param_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    self.param_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
    self.param_table.setAlternatingRowColors(False)
    self.param_table.setSortingEnabled(False)
    self.param_table.verticalHeader().setVisible(False)
    header = self.param_table.horizontalHeader()
    header.setStretchLastSection(True)
    header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)


def format_param_table_value(self, key, value):
    """Format one parameter value for table display."""
    if value is None:
        return ''
    if key == 'datetime':
        try:
            return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        except Exception:
            return str(value)
    if key in ('ping_mode', 'pulse_form', 'swath_mode') and isinstance(value, str):
        return value.split('Swath')[0].strip().split('(')[0].strip()
    if isinstance(value, float):
        return f'{value:g}'
    return str(value)


def _param_rows_from_dict(param_dict, row_count):
    """Build row dicts from a parameter dictionary with parallel list values."""
    rows = []
    for row_idx in range(row_count):
        rows.append({key: param_dict.get(key, [''] * row_count)[row_idx] for key, _ in PARAM_TABLE_COLUMNS})
    return rows


def refresh_param_table(self, param_rows=None, clear=True):
    """Populate the Parameters tab table from structured parameter rows."""
    if not hasattr(self, 'param_table'):
        return
    if param_rows is None:
        param_rows = _param_rows_from_dict(self.param_changes, len(self.param_changes.get('datetime', [])))

    self.param_table.setSortingEnabled(False)
    if clear:
        self.param_table.setRowCount(0)
    start_row = 0 if clear else self.param_table.rowCount()
    self.param_table.setRowCount(start_row + len(param_rows))

    for offset, row_dict in enumerate(param_rows):
        row = start_row + offset
        prev_row_dict = param_rows[offset - 1] if offset > 0 else None
        for col, (key, _) in enumerate(PARAM_TABLE_COLUMNS):
            text = format_param_table_value(self, key, row_dict.get(key, ''))
            item = QtWidgets.QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if prev_row_dict is not None and key not in ('datetime', 'fname'):
                if not _param_values_equal(key, row_dict.get(key), prev_row_dict.get(key)):
                    item.setBackground(PARAM_TABLE_CHANGED_BG)
                    item.setForeground(PARAM_TABLE_CHANGED_FG)
            self.param_table.setItem(row, col, item)

    self.param_table.resizeColumnsToContents()


def write_param_table_csv(self, filepath):
    """Write the Parameters tab table to a CSV file."""
    with open(filepath, 'w', newline='', encoding='utf-8') as param_log_file:
        writer = csv.writer(param_log_file)
        writer.writerow([label for _, label in PARAM_TABLE_COLUMNS])
        if hasattr(self, 'param_table'):
            for row in range(self.param_table.rowCount()):
                writer.writerow([
                    self.param_table.item(row, col).text() if self.param_table.item(row, col) else ''
                    for col in range(self.param_table.columnCount())
                ])


def save_acquisition_log_csv(self, save_dir):
    """Save Parameters tab data as acquisition_log.csv in an export directory."""
    filepath = os.path.join(save_dir, 'acquisition_log.csv')
    try:
        write_param_table_csv(self, filepath)
        update_log(self, 'Saved acquisition log: acquisition_log.csv')
        return True
    except Exception as e:
        update_log(self, f'Error saving acquisition log CSV: {str(e)}')
        return False


def update_param_log_header(self, entry, font_color='black', clear_table=False):
    """Clear the parameter table when starting a new search (legacy no-op for header text)."""
    if clear_table and hasattr(self, 'param_table'):
        self.param_table.setRowCount(0)


def update_param_log(self, entry, font_color='black'):
    """Backward-compatible alias; header text is no longer shown in the UI."""
    update_param_log_header(self, entry, font_color=font_color, clear_table=False)


def build_param_table_rows(self, include_initial=False):
    """Build parameter rows for the table from current change results."""
    rows = []
    seen_datetimes = set()

    if include_initial and isinstance(getattr(self, 'det', None), dict) and self.det.get('datetime'):
        initial_row = {key: self.det.get(key, [None])[0] for key, _ in PARAM_TABLE_COLUMNS}
        dt_key = initial_row.get('datetime')
        rows.append(initial_row)
        if dt_key is not None:
            seen_datetimes.add(dt_key)

    change_count = len(self.param_changes.get('datetime', []))
    for i in range(change_count):
        row = {key: self.param_changes.get(key, [''] * change_count)[i] for key, _ in PARAM_TABLE_COLUMNS}
        dt_key = row.get('datetime')
        if dt_key in seen_datetimes:
            continue
        rows.append(row)
        if dt_key is not None:
            seen_datetimes.add(dt_key)

    return rows

def sort_det_time(self):  # sort detections by time (after new files are added)
    if not self.det.get('fname') or not self.det.get('datetime'):
        return

    datetime_orig = deepcopy(self.det['datetime'])
    n = len(datetime_orig)
    for k, v in self.det.items():
        if isinstance(v, list) and len(v) == n:
            self.det[k] = [x for _, x in sorted(zip(datetime_orig, v))]
        elif isinstance(v, list):
            print(f'WARNING: sort_det_time skipped det[{k!r}] (length {len(v)} != {n} pings)')

    print('done sorting detection times')

    get_param_changes(self, search_dict={}, update_log=True, include_initial=True,
                      header='\n***COVERAGE RECALCULATED*** Initial settings and all changes in scanned data:\n')

def get_param(self, i=0, nearest='next', update_log=False):  # get the parameters in effect at time dt (datetime)

    if isinstance(i, datetime.datetime):  # datetime format for search
        print('search criterion is datetime object --> will look for params at nearest time (nearest=', nearest, ')')

        if nearest == 'next':  # find first parameter time equal to or after requested time
            j = min([np.argmax(np.asarray(self.det['datetime']) >= i), len(self.det['datetime']) - 1])

        elif nearest == 'prior':  # find last parameter time prior to or equal to requested time
            j = max([0, np.argmax(np.asarray(self.det['datetime']) <= i)])

    elif isinstance(i, int):  # find parameter at given index
        print('search criterion is integer --> will get params at this index')

        if i < 0:
            print('requested index (', i, ') is less than 0; resetting to 0')
            j = 0

        elif i >= len(self.det['datetime']):
            print('requested index (', i, ') exceeds num of pings (', str(len(self.det['datetime'])), ')')
            j = len(self.det['datetime']) -1
            print('setting j to last ping index (', j, ')')

        else:
            j = i

    else:  # requested index not supported
        print('param search index i=', i, 'is not supported (datetime or integer only!)')

    print('found index j=', j)

    self.param_state = dict((k, [self.det[k][j]]) for k in self.param_list)
    print('made self.param_state at j=', j, ' --> ', self.param_state)

    if update_log:
        refresh_param_table(self, build_param_table_rows(self, include_initial=False), clear=True)

def format_param_str(self, param_dict=[], i=0):  # format fields of params dict for printing / updating log
    if not param_dict:  # default to current param state dict if not specified
        param_dict = deepcopy(self.param_state)
        i = 0

    time_str = param_dict['datetime'][i].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # time string truncated to ms
    param_list = [str(param_dict[k][i]).split('Swath')[0].strip() for k in ['ping_mode', 'pulse_form', 'swath_mode']]
    def _lim_pair(keys):
        parts = []
        for k in keys:
            v = param_dict[k][i]
            try:
                parts.append(str(float(v)))
            except (TypeError, ValueError):
                parts.append(str(v))
        return '/'.join(parts)
    lim_deg_str = _lim_pair(['max_port_deg', 'max_stbd_deg'])
    lim_m_str = _lim_pair(['max_port_m', 'max_stbd_m'])
    freq_str = str(param_dict['frequency'][i])
    wl_z_m_str = str(param_dict['wl_z_m'][i])
    tx_xyz_m_str = '[' + ','.join([str(param_dict[k][i]) for k in
                                   ['tx_x_m', 'tx_y_m', 'tx_z_m', 'tx_r_deg', 'tx_p_deg', 'tx_h_deg']]) + ']'
    rx_xyz_m_str = '[' + ','.join([str(param_dict[k][i]) for k in
                                   ['rx_x_m', 'rx_y_m', 'rx_z_m', 'rx_r_deg', 'rx_p_deg', 'rx_h_deg']]) + ']'
    pos_xyz_m_str = '[(' + str(param_dict['aps_num'][i]) + ')' +\
                    ','.join([str(param_dict[k][i]) for k in ['aps_x_m', 'aps_y_m', 'aps_z_m']]) + ']'

    # format all fields in desired order with delimiters/spacing
    param_list.extend([lim_deg_str, lim_m_str])
    param_log_str = time_str + ': ' + ', '.join([k for k in param_list])
    param_log_str = param_log_str + ', ' + ', '.join([freq_str, wl_z_m_str, tx_xyz_m_str, rx_xyz_m_str, pos_xyz_m_str])

    if self.print_updates:
        print(param_log_str)

    return param_log_str

def get_param_changes(self, search_dict={}, update_log=False, header='', include_initial=True):
    # step 1: find changes in params in detection dict (default: report ANY changes satisfying the user's options)
    # step 2: if necessary, confirm ALL user options are satisfied (e.g., find times of specific configurations)

    print('\n*** in get_param_changes, search_dict =', search_dict)

    if search_dict:  # get summary of search criteria to update header in log
        search_str_list = []
        self.param_cond_cbox.currentText().split()[0]
        header = '\n***NEW SEARCH*** ' + ('Initial settings and times' if include_initial else 'Times') +\
                 ' of changes that satisfy ' + self.param_cond_cbox.currentText().split()[0] +\
                 ' of the following parameters:\n'

        for p in search_dict.keys():
            search_str_list.append(' '.join([p, search_dict[p]['condition'], search_dict[p]['value']]))
            search_str = 'time: ' + ', '.join([s for s in search_str_list if s.find('datetime') < 0])

    else:  # default search for all params of interest if not specified
        search_dict = dict((k, {'value': 'All', 'condition': '=='}) for k in self.param_list)
        print('in get_param_changes, search_dict was not specified --> made search_dict = ', search_dict)

        search_str = 'time: ' + ', '.join([p for p in search_dict.keys() if p != 'datetime'])

    if header == '':  # assume new search header if no header is specified
        header = '\n***NEW SEARCH*** Initial settings and ALL CHANGES to acquisition parameters:\n'
                     # ', '.join([p for p in search_dict.keys() if p is not 'datetime'])

    header = header + search_str  # add search criteria to header

    # simplify the header a bit to match format of params
    header_format = {'swath angles (deg, port/stbd)': 'max_port_deg, max_stbd_deg',
                     'swath coverage (m, port/stbd)': 'max_port_m, max_stbd_m',
                     'TX [XYZRPH]': 'tx_x_m, tx_y_m, tx_z_m, tx_r_deg, tx_p_deg, tx_h_deg',
                     'RX [XYZRPH]': 'rx_x_m, rx_y_m, rx_z_m, rx_r_deg, rx_p_deg, rx_h_deg',
                     'POS. [(#)XYZ]': 'aps_num, aps_x_m, aps_y_m, aps_z_m'}

    for new_str, old_fields in header_format.items():
        header = header.replace(old_fields, new_str)

    # replace wordy install params
    header = re.sub(r'tx_x_m.*, tx_y_m.*, tx_z_m.*, tx_r_deg.*, tx_p_deg.*, tx_h_deg', 'TX [XYZRPH]', header)
    header = re.sub(r'rx_x_m.*, rx_y_m.*, rx_z_m.*, rx_r_deg.*, rx_p_deg.*, rx_h_deg', 'RX [XYZRPH]', header)
    header = re.sub(r'aps_num.*, aps_x_m.*, aps_y_m.*, aps_z_m', 'POS. [(#)XYZ]', header)

    update_param_log_header(self, header, clear_table=True)

    if not self.det.get('fname'):
        return

    idx_change = []
    for param, crit in search_dict.items():  # find CHANGES for each parameter of interest, then sort
        # print('****** SEARCHING DETECTION DICT FOR PARAMETER, CRIT = ', param, crit)
        if param == 'datetime':  # skip datetime, which changes for every entry
            # print('skipping datetime')
            continue

        if param not in self.det or not self.det[param]:
            continue

        p_last = self.det[param][0]
        # print('first setting = ', p_last)

        # find ALL changes to this parameter, then reduce to those that satisfy the user criteria (ANY or ALL match)
        if param in ['ping_mode', 'swath_mode', 'pulse_form']:  # simplify, e.g., 'Deep (Manual)' to 'Deep'
            idx_temp = [i for i in range(1, len(self.det[param])) if
                        self.det[param][i].rsplit('(')[0].strip() != self.det[param][i-1].rsplit('(')[0].strip()]

        else:  # otherwise, compare directly
            idx_temp = [i for i in range(1, len(self.det[param])) if self.det[param][i] != self.det[param][i-1]]

        # print('found idx_temp_param for ALL CHANGES =', idx_temp)

        if crit['value'] != 'All':  # find changes that satisfy user options for this setting (e.g., ping_mode == Deep)
            include_initial=False  # do not print initial state (default) unless it matches the search criteria (TBD)
            idx_temp.append(0)  # add index=0 to search initial state for user criteria (will be sorted later)

            # print('searching all changes for times when ', param, crit['condition'], crit['value'])

            # if param in ['ping_mode', 'swath_mode', 'pulse_form', 'frequency', 'wl_z_m']:  # find MATCHING settings
            if search_dict[param]['condition'] == '==':  # find MATCHING settings

                idx_temp = [i for i in idx_temp if self.det[param][i].rsplit("(")[0].strip() == crit['value']]
                print('updated idx_temp to ', idx_temp)

            # elif param in ['max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m']:  # evaluate setting COMPARISON
            else:  # evaluate setting COMPARISON (e.g., compare limit value against user text input)
                print('working on comparing swath limits...')

                if crit['condition'] == '==':
                    print('looking for swath limits that EQUAL the user value')
                    idx_temp = [i for i in idx_temp if _runtime_limit_array([self.det[param][i]])[0] == float(crit['value'])]
                    print('updated idx_temp = ', idx_temp)

                elif crit['condition'] == '<=':
                    print('looking for swath limits that are LESS THAN OR EQUAL TO the user value')
                    idx_temp = [i for i in idx_temp if _runtime_limit_array([self.det[param][i]])[0] <= float(crit['value'])]
                    print('updated idx_temp = ', idx_temp)

                elif crit['condition'] == '>=':
                    print('looking for swath limits that are GREATER THAN OR EQUAL RO the user value')
                    idx_temp = [i for i in idx_temp if _runtime_limit_array([self.det[param][i]])[0] >= float(crit['value'])]
                    print('updated idx_temp = ', idx_temp)

                else:
                    print('this condition was not found --> ', crit['condition'])

        #if self.print_updates:
            #print('param fits criteria at idx=', idx_temp, ':', ' --> '.join([str(self.det[param][j]) for j in idx_temp]))

        idx_change.extend(idx_temp)

    idx_change_set = sorted([i for i in set(idx_change)])  # sorted unique indices of ANY changes (default to report)

    idx_match_all = []  # if necessary, review times to see whether ALL search criteria are satisfied
    if self.param_cond_cbox.currentText().split()[0].lower() == 'all':  # user wants ALL search criteria satisfied
        print('looking for change indices that satisfy ALL search criteria')
        for i in idx_change_set:  # review the parameters of interest at each time and keep if ALL are satisfied
            all_match = True
            get_param(self, i)
            print('Comparing ALL params for index ', i, 'where param_state =', self.param_state)

            for param, crit in search_dict.items():  # verify all params match user options at this index
                print('searching param, crit =', param, crit)

                if crit['value'] != 'All':  # check specific parameter matches (all_match stays true if "All" allowed)
                    print('SPECIFIC crit[value] =', crit['value'])

                    # if param in ['ping_mode', 'swath_mode', 'pulse_form', 'frequency', 'wl_z_m']:  # compare selection
                    if search_dict[param]['condition'] == '==':  # find MATCHING settings
                        all_match = self.det[param][i].rsplit("(")[0].strip() == crit['value']

                    # elif param in ['max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m']:  # compare text value
                    else:  # evaluate setting COMPARISON (e.g., compare limit value against user text input)
                        if crit['condition'] == '==':
                            all_match = _runtime_limit_array([self.det[param][i]])[0] == float(crit['value'])

                        elif crit['condition'] == '<=':
                            all_match = _runtime_limit_array([self.det[param][i]])[0] <= float(crit['value'])

                        elif crit['condition'] == '>=':
                            all_match = _runtime_limit_array([self.det[param][i]])[0] >= float(crit['value'])

                print('    just finished comparison, all_match =', all_match)

                if not all_match:  # break the param search loop on this index if anything does not match
                    print('**** params do not all match at index', i)
                    break

            if all_match:
                idx_match_all.append(i)  # append this index only if everything matched (param search loop was not broken)
                print('all matched, updated idx_match_all to', idx_match_all)

        idx_change_set = sorted([i for i in set(idx_match_all)])  # sorted unique indices when ALL parameters match

    for p in self.param_list:  # update the param change dict
        self.param_changes[p] = [self.det[p][i] for i in idx_change_set]

    if isinstance(self.det.get('fname'), list):
        self.param_changes['fname'] = [self.det['fname'][i] for i in idx_change_set]
    else:
        self.param_changes['fname'] = [''] * len(idx_change_set)

    print('got idx_change = ', idx_change)
    print('got idx_change_set = ', idx_change_set)
    print('updated self.param_changes =', self.param_changes)

    if include_initial and len(self.det.get('datetime', [])) > 0:
        get_param(self, i=0, update_log=False)

    if update_log:
        refresh_param_table(self, build_param_table_rows(self, include_initial=include_initial), clear=True)
        if len(self.param_changes.get('datetime', [])) == 0 and not include_initial:
            update_log(self, 'Parameter search completed with no results.')
    print('end of routine calling get_param_changes')


def update_param_search(self, update_log=True):  # update runtime param search criteria selected by the user
    # define master list of search params: combo of user input (runtime params) and ALL install params by default
    self.param_dict = {'ping_mode': {'chk': self.p1_chk.isChecked(), 'value': self.p1_cbox.currentText(), 'condition': '=='},
                       'swath_mode': {'chk': self.p2_chk.isChecked(), 'value': self.p2_cbox.currentText(), 'condition': '=='},
                       'pulse_form': {'chk': self.p3_chk.isChecked(), 'value': self.p3_cbox.currentText(), 'condition': '=='},
                       'max_port_deg': {'chk': self.p4_chk.isChecked(), 'value': self.p4_tb.text(), 'condition': self.p4_cbox.currentText()},
                       'max_stbd_deg': {'chk': self.p4_chk.isChecked(), 'value': self.p4_tb.text(), 'condition': self.p4_cbox.currentText()},
                       'max_port_m': {'chk': self.p5_chk.isChecked(), 'value': self.p5_tb.text(), 'condition': self.p5_cbox.currentText()},
                       'max_stbd_m': {'chk': self.p5_chk.isChecked(), 'value': self.p5_tb.text(), 'condition': self.p5_cbox.currentText()},
                       'frequency': {'chk': self.p6_chk.isChecked(), 'value': self.p6_cbox.currentText(), 'condition': '=='},
                       'wl_z_m': {'chk': self.p7_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_x_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_y_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_z_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_r_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_p_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'tx_h_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_x_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_y_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_z_m': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_r_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_p_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'rx_h_deg': {'chk': self.p8_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'aps_num': {'chk': self.p9_chk.isChecked(), 'value': 'All', 'condition': '=='},  # act. pos. sys.
                       'aps_x_m': {'chk': self.p9_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'aps_y_m': {'chk': self.p9_chk.isChecked(), 'value': 'All', 'condition': '=='},
                       'aps_z_m': {'chk': self.p9_chk.isChecked(), 'value': 'All', 'condition': '=='}}

    print('made self.param_dict =', self.param_dict)

    if self.param_search_gb.isChecked():  # make a custom search dict to pass to get_param_changes
        search_dict = {}
        for param, crit in self.param_dict.items():
            if crit['chk']:
                search_dict[param] = crit
                # print('search_dict is now', search_dict)

    else:  # user has not specified parameters; search all parameters
        print('using the default param_list')
        search_dict = deepcopy(self.param_dict)

    get_param_changes(self, search_dict=search_dict, update_log=True)
    print('end update_param_search')

def save_param_log(self):
    # save the acquisition parameter search log to CSV (or plain text fallback)
    param_log_name = QtWidgets.QFileDialog.getSaveFileName(
        self,
        'Save parameter log...',
        self.param_save_dir + '/runtime_parameter_log.csv',
        'CSV files (*.csv);;Text files (*.txt)'
    )

    if not param_log_name[0]:  # abandon if no output location selected
        update_log(self, 'No parameter log output file selected.')
        return

    fname_out = param_log_name[0]

    try:
        if fname_out.lower().endswith('.txt'):
            with open(fname_out, 'w', encoding='utf-8') as param_log_file:
                headers = [label for _, label in PARAM_TABLE_COLUMNS]
                param_log_file.write(','.join(headers) + '\n')
                if hasattr(self, 'param_table'):
                    for row in range(self.param_table.rowCount()):
                        row_values = []
                        for col in range(self.param_table.columnCount()):
                            item = self.param_table.item(row, col)
                            value = item.text() if item else ''
                            if ',' in value or '"' in value:
                                value = '"' + value.replace('"', '""') + '"'
                            row_values.append(value)
                        param_log_file.write(','.join(row_values) + '\n')
        else:
            if not fname_out.lower().endswith('.csv'):
                fname_out += '.csv'
            write_param_table_csv(self, fname_out)
    except Exception as e:
        update_log(self, f'Failed to save parameter log: {str(e)}')
        return

    # Save the directory for next time
    if fname_out:
        save_dir = os.path.dirname(fname_out)
        if save_dir:
            self.param_save_dir = save_dir
            config = load_session_config()
            config["last_param_save_dir"] = save_dir
            save_session_config(config)

    update_log(self, 'Saved parameter log to ' + os.path.basename(fname_out))

def plot_backscatter(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict with backscatter coloring; return the number of points plotted after filtering
    # Debug print removed
    
    # consolidate data from port and stbd sides for plotting
    try:
        y_all = det['y_port'] + det['y_stbd']  # acrosstrack distance from TX array (.all) or origin (.kmall)
    except:
        print('***EXCEPTION: y_port or y_stbd not found; treating this like an older archive format (x_port / x_stbd)')
        y_all = det['x_port'] + det['x_stbd']  # older archives stored acrosstrack distance as x, not y
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])

    z_all = det['z_port'] + det['z_stbd']  # depth from TX array (.all) or origin (.kmall)
    bs_all = det['bs_port'] + det['bs_stbd']  # reported backscatter amplitude
    fname_all = det['fname'] + det['fname']

    print('len z_all, bs_all, and fname_all at start of plot_backscatter = ', len(z_all), len(bs_all), len(fname_all))

    # calculate simplified swath angle from raw Z, Y data to use for angle filtering and comparison to runtime limits
    # Kongsberg angle convention is right-hand-rule about +X axis (fwd), so port angles are + and stbd are -
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()  # multiply by -1 for Kongsberg convention

    # warn user if detection dict does not have all required offsets for depth reference adjustment (e.g., old archives)
    if (not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]) and
            self.ref_cbox.currentText().lower() != 'raw data'):
            update_log(self, 'Warning: ' + det_name + ' does not include all fields required for depth reference '
                                                      'adjustment (e.g., possibly an old archive format); no depth '
                                                      'reference adjustment will be made')

    # get file-specific, ping-wise adjustments to bring Z and Y into desired reference frame
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())

    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)

    if print_updates:
        for i in range(len(angle_all)):
            if any(np.isnan([angle_all[i], bs_all[i]])):
                print('NAN in (i,y,z,angle,BS):',
                      i, y_all[i], z_all[i], angle_all[i], bs_all[i])

    # update x and z max for axis resizing during each plot call
    self.x_max = max([self.x_max, np.nanmax(np.abs(np.asarray(y_all)))])
    self.z_max = max([self.z_max, np.nanmax(np.asarray(z_all))])

    # after updating axis limits, simply return w/o plotting if toggle for this data type (current/archive) is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from backscatter plotter because the toggle for this data type is unchecked')
        return

    # set up indices for optional masking on angle, depth, bs; all idx true until fail optional filter settings
    # all soundings masked for nans (e.g., occasional nans in EX0908 data)
    idx_shape = np.shape(np.asarray(z_all))
    angle_idx = np.ones(idx_shape)
    depth_idx = np.ones(idx_shape)
    bs_idx = np.ones(idx_shape)
    rtp_angle_idx = np.ones(idx_shape)  # idx of angles that fall within the runtime params for RX beam angles
    rtp_cov_idx = np.ones(idx_shape)  # idx of soundings that fall within the runtime params for max coverage
    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))

    # apply angle filter if enabled
    if self.angle_gb.isChecked():
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    # apply depth filter if enabled
    if self.depth_gb.isChecked():
        if is_archive:
            self.min_depth = float(self.min_depth_arc_tb.text())
            self.max_depth = float(self.max_depth_arc_tb.text())
        else:
            self.min_depth = float(self.min_depth_tb.text())
            self.max_depth = float(self.max_depth_tb.text())
        depth_idx = np.logical_and(np.greater_equal(np.asarray(z_all), self.min_depth),
                                   np.less_equal(np.asarray(z_all), self.max_depth))

    # apply backscatter filter if enabled
    if self.bs_gb.isChecked():
        self.min_bs = float(self.min_bs_tb.text())
        self.max_bs = float(self.max_bs_tb.text())
        bs_idx = np.logical_and(np.greater_equal(np.asarray(bs_all), self.min_bs),
                                np.less_equal(np.asarray(bs_all), self.max_bs))

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    # apply runtime parameter angle filter if enabled
    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    # apply runtime parameter coverage filter if enabled
    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())

        try:  # try to compare coverage to runtime param limits (port neg., stbd pos. per Kongsberg convention)
            if 'max_port_m' in det and 'max_stbd_m' in det:  # compare coverage to runtime params if available
                # coverage buffer is negative; more negative, more aggressive filtering
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)

                if print_updates:
                    print('set(max_port_m)=', set(det['max_port_m']))
                    print('set(max_stbd_m)=', set(det['max_stbd_m']))
                    print('sum of rtp_cov_idx=', sum(rtp_cov_idx))

            else:
                update_log(self, 'Runtime parameters for swath coverage limits not available in ' +
                           ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                           'coverage against user-defined limits during acquisition')

        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # Determine color mode based on radio button selection
    if is_archive:
        if self.archive_data_color_by_type_radio.isChecked():
            cmode = 'backscatter'  # Use backscatter coloring
        else:
            cmode = 'solid_color'  # Use single color
    else:
        if self.new_data_color_by_type_radio.isChecked():
            cmode = 'backscatter'  # Use backscatter coloring
        else:
            cmode = 'solid_color'  # Use single color
    
    print('cmode for backscatter plot is', cmode)

    # set the color map, initialize color limits and set for legend/colorbars (local to backscatter plot)
    backscatter_cmap = 'rainbow'
    backscatter_clim = []
    backscatter_cset = []
    backscatter_legend_label = ''

    # set color maps for backscatter
    if cmode == 'backscatter':
        c_all = _bs_color_values(bs_all)
        print('cmode is backscatter, len c_all=', len(c_all))
        backscatter_clim = [-50, -10]
    else:  # solid_color
        c_all = [1] * len(bs_all)  # Use single color value
        print('cmode is solid_color, len c_all=', len(c_all))
        backscatter_clim = [0, 1]

    # use backscatter filter limits for color limits
    if self.bs_gb.isChecked() and self.clim_cbox.currentText() == 'Filtered data':
        backscatter_clim = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]

    backscatter_legend_label = 'Reported Backscatter (dB)'

    # filter the data after storing the color data
    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    angle_all = np.asarray(angle_all)[filter_idx].tolist()
    bs_all = np.asarray(bs_all)[filter_idx].tolist()
    c_all = np.asarray(c_all)[filter_idx].tolist()

    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if print_updates:
        print('AFTER APPLYING IDX: len y_all, z_all, angle_all, bs_all, c_all=',
              len(y_all), len(z_all), len(angle_all), len(bs_all), len(c_all))

    apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)

    # decimate data if necessary
    if self.dec_fac > 1:  # exact (non-integer) decimation factor
        idx_dec = plot_decimation_indices(self, y_all, z_all)
        y_all = decimate_values(y_all, idx_dec)
        z_all = decimate_values(z_all, idx_dec)
        angle_all = decimate_values(angle_all, idx_dec)
        bs_all = decimate_values(bs_all, idx_dec)
        c_all = decimate_values(c_all, idx_dec)
        self.fnames_all = decimate_values(self.fnames_all, idx_dec)

    # plot the data on the backscatter canvas
    if len(z_all) > 0:
        # plot the backscatter data
        if cmode == 'backscatter':
            self.h_backscatter = self.backscatter_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                                             marker='o', alpha=self.pt_alpha, linewidths=0,
                                                             vmin=backscatter_clim[0], vmax=backscatter_clim[1], cmap=backscatter_cmap)
        else:  # solid_color
            # Use the selected solid color, convert QColor to matplotlib format
            solid_color = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
            solid_color_array = np.tile(np.asarray(solid_color), (len(y_all), 1))
            self.h_backscatter = self.backscatter_ax.scatter(y_all, z_all, s=self.pt_size, c=solid_color_array,
                                                             marker='o', alpha=self.pt_alpha, linewidths=0)

        # Add overlays and helpers like the depth plot
        add_plot_features(self, self.backscatter_ax, is_archive)
        _add_spec_lines_once(self, self.backscatter_ax)
        add_grid_lines(self)

    return len(z_all)

def plot_pingmode(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict with ping mode coloring; return the number of points plotted after filtering
        # Debug print removed
    
    # consolidate data from port and stbd sides for plotting
    try:
        y_all = det['y_port'] + det['y_stbd']  # acrosstrack distance from TX array (.all) or origin (.kmall)
    except:
        print('***EXCEPTION: y_port or y_stbd not found; treating this like an older archive format (x_port / x_stbd)')
        y_all = det['x_port'] + det['x_stbd']  # older archives stored acrosstrack distance as x, not y
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])

    z_all = det['z_port'] + det['z_stbd']  # depth from TX array (.all) or origin (.kmall)
    bs_all = det['bs_port'] + det['bs_stbd']  # reported backscatter amplitude
    fname_all = det['fname'] + det['fname']

    print('len z_all, bs_all, and fname_all at start of plot_pingmode = ', len(z_all), len(bs_all), len(fname_all))

    # calculate simplified swath angle from raw Z, Y data to use for angle filtering and comparison to runtime limits
    # Kongsberg angle convention is right-hand-rule about +X axis (fwd), so port angles are + and stbd are -
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()  # multiply by -1 for Kongsberg convention

    # warn user if detection dict does not have all required offsets for depth reference adjustment (e.g., old archives)
    if (not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]) and
            self.ref_cbox.currentText().lower() != 'raw data'):
            update_log(self, 'Warning: ' + det_name + ' does not include all fields required for depth reference '
                                                      'adjustment (e.g., possibly an old archive format); no depth '
                                                      'reference adjustment will be made')

    # get file-specific, ping-wise adjustments to bring Z and Y into desired reference frame
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())

    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)

    if print_updates:
        for i in range(len(angle_all)):
            if any(np.isnan([angle_all[i], bs_all[i]])):
                print('NAN in (i,y,z,angle,BS):',
                      i, y_all[i], z_all[i], angle_all[i], bs_all[i])

    # update x and z max for axis resizing during each plot call
    self.x_max = max([self.x_max, np.nanmax(np.abs(np.asarray(y_all)))])
    self.z_max = max([self.z_max, np.nanmax(np.asarray(z_all))])

    # after updating axis limits, simply return w/o plotting if toggle for this data type is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from ping mode plotter because the toggle for this data type is unchecked')
        return

    # set up indices for optional masking on angle, depth, bs; all idx true until fail optional filter settings
    # all soundings masked for nans (e.g., occasional nans in EX0908 data)
    idx_shape = np.shape(np.asarray(z_all))
    angle_idx = np.ones(idx_shape)
    depth_idx = np.ones(idx_shape)
    bs_idx = np.ones(idx_shape)
    rtp_angle_idx = np.ones(idx_shape)  # idx of angles that fall within the runtime params for RX beam angles
    rtp_cov_idx = np.ones(idx_shape)  # idx of soundings that fall within the runtime params for max coverage
    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))

    # apply angle filter if enabled
    if self.angle_gb.isChecked():
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    # apply depth filter if enabled
    if self.depth_gb.isChecked():
        if is_archive:
            self.min_depth = float(self.min_depth_arc_tb.text())
            self.max_depth = float(self.max_depth_arc_tb.text())
        else:
            self.min_depth = float(self.min_depth_tb.text())
            self.max_depth = float(self.max_depth_tb.text())
        depth_idx = np.logical_and(np.greater_equal(np.asarray(z_all), self.min_depth),
                                   np.less_equal(np.asarray(z_all), self.max_depth))

    # apply backscatter filter if enabled
    if self.bs_gb.isChecked():
        self.min_bs = float(self.min_bs_tb.text())
        self.max_bs = float(self.max_bs_tb.text())
        bs_idx = np.logical_and(np.greater_equal(np.asarray(bs_all), self.min_bs),
                                np.less_equal(np.asarray(bs_all), self.max_bs))

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    # apply runtime parameter angle filter if enabled
    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    # apply runtime parameter coverage filter if enabled
    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())

        try:  # try to compare coverage to runtime param limits (port neg., stbd pos. per Kongsberg convention)
            if 'max_port_m' in det and 'max_stbd_m' in det:  # compare coverage to runtime params if available
                # coverage buffer is negative; more negative, more aggressive filtering
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)

                if print_updates:
                    print('set(max_port_m)=', set(det['max_port_m']))
                    print('set(max_stbd_m)=', set(det['max_stbd_m']))
                    print('sum of rtp_cov_idx=', sum(rtp_cov_idx))

            else:
                update_log(self, 'Runtime parameters for swath coverage limits not available in ' +
                           ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                           'coverage against user-defined limits during acquisition')

        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # limit plotted point count (exact, non-integer decimation factor) like the other plots
    keep_idx = np.flatnonzero(filter_idx)
    apply_plot_point_limit_settings(self, len(keep_idx), is_archive=is_archive, log_decimation=False)
    if self.dec_fac > 1:
        filter_idx = keep_idx[plot_decimation_indices(
            self, np.asarray(y_all)[keep_idx], np.asarray(z_all)[keep_idx])]

    # Determine color mode based on radio button selection
    if is_archive:
        if self.archive_data_color_by_type_radio.isChecked():
            cmode = 'ping_mode'  # Use ping mode coloring
        else:
            cmode = 'solid_color'  # Use single color
    else:
        if self.new_data_color_by_type_radio.isChecked():
            cmode = 'ping_mode'  # Use ping mode coloring
        else:
            cmode = 'solid_color'  # Use single color
    
    print('cmode for ping mode plot is', cmode)

    # set color maps for ping mode
    if cmode == 'ping_mode':
        # ping mode is stored per ping, need to duplicate for port and stbd soundings
        c_all = det['ping_mode'] + det['ping_mode']  # duplicate ping mode for port and stbd

        # Normalize ping mode strings to base mode (strip anything in parentheses)
        c_set, _ = _ping_mode_color_set(self, c_all)
        c_all_numeric = _mode_color_indices([_base_mode(m) for m in c_all], c_set)

        # Create colormap from the color set
        from matplotlib.colors import ListedColormap
        pingmode_cmap = ListedColormap([c_set[mode] for mode in c_set.keys()])
        pingmode_clim = [0, len(c_set) - 1]  # set limits based on number of modes

        # filter the data after storing the color data
        y_all = np.asarray(y_all)[filter_idx].tolist()
        z_all = np.asarray(z_all)[filter_idx].tolist()
        angle_all = np.asarray(angle_all)[filter_idx].tolist()
        bs_all = np.asarray(bs_all)[filter_idx].tolist()
        c_all_numeric = np.asarray(c_all_numeric)[filter_idx].tolist()
        self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

        if len(z_all) > 0:
            self.h_pingmode = self.pingmode_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all_numeric,
                                                       marker='o', alpha=self.pt_alpha, linewidths=0,
                                                       cmap=pingmode_cmap, vmin=pingmode_clim[0], vmax=pingmode_clim[1])
    else:  # solid_color
        c_all = [1] * len(det['ping_mode'] * 2)  # Use single color value
        y_all = np.asarray(y_all)[filter_idx].tolist()
        z_all = np.asarray(z_all)[filter_idx].tolist()
        angle_all = np.asarray(angle_all)[filter_idx].tolist()
        bs_all = np.asarray(bs_all)[filter_idx].tolist()
        c_all = np.asarray(c_all)[filter_idx].tolist()
        self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()
        if len(z_all) > 0:
            solid_color = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
            solid_color_array = np.tile(np.asarray(solid_color), (len(y_all), 1))
            self.h_pingmode = self.pingmode_ax.scatter(y_all, z_all, s=self.pt_size, c=solid_color_array,
                                                       marker='o', alpha=self.pt_alpha, linewidths=0)

    # Add overlays and helpers like the depth plot
    add_plot_features(self, self.pingmode_ax, is_archive)
    _add_spec_lines_once(self, self.pingmode_ax)
    add_grid_lines(self)

    return len(z_all) 

def plot_pulseform(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict with pulse form coloring; return the number of points plotted after filtering
    # Debug print removed
    
    # consolidate data from port and stbd sides for plotting
    try:
        y_all = det['y_port'] + det['y_stbd']  # acrosstrack distance from TX array (.all) or origin (.kmall)
    except:
        print('***EXCEPTION: y_port or y_stbd not found; treating this like an older archive format (x_port / x_stbd)')
        y_all = det['x_port'] + det['x_stbd']  # older archives stored acrosstrack distance as x, not y
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])

    z_all = det['z_port'] + det['z_stbd']  # depth from TX array (.all) or origin (.kmall)
    bs_all = det['bs_port'] + det['bs_stbd']  # reported backscatter amplitude
    fname_all = det['fname'] + det['fname']

    print('len z_all, bs_all, and fname_all at start of plot_pulseform = ', len(z_all), len(bs_all), len(fname_all))

    # calculate simplified swath angle from raw Z, Y data to use for angle filtering and comparison to runtime limits
    # Kongsberg angle convention is right-hand-rule about +X axis (fwd), so port angles are + and stbd are -
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()  # multiply by -1 for Kongsberg convention

    # warn user if detection dict does not have all required offsets for depth reference adjustment (e.g., old archives)
    if (not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]) and
            self.ref_cbox.currentText().lower() != 'raw data'):
            update_log(self, 'Warning: ' + det_name + ' does not include all fields required for depth reference '
                                                      'adjustment (e.g., possibly an old archive format); no depth '
                                                      'reference adjustment will be made')

    # get file-specific, ping-wise adjustments to bring Z and Y into desired reference frame
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())

    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)

    if print_updates:
        for i in range(len(angle_all)):
            if any(np.isnan([angle_all[i], bs_all[i]])):
                print('NAN in (i,y,z,angle,BS):',
                      i, y_all[i], z_all[i], angle_all[i], bs_all[i])

    # update x and z max for axis resizing during each plot call
    self.x_max = max([self.x_max, np.nanmax(np.abs(np.asarray(y_all)))])
    self.z_max = max([self.z_max, np.nanmax(np.asarray(z_all))])

    # after updating axis limits, simply return w/o plotting if toggle for this data type (current/archive) is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from pulse form plotter because the toggle for this data type is unchecked')
        return

    # set up indices for optional masking on angle, depth, bs; all idx true until fail optional filter settings
    # all soundings masked for nans (e.g., occasional nans in EX0908 data)
    idx_shape = np.shape(np.asarray(z_all))
    angle_idx = np.ones(idx_shape)
    depth_idx = np.ones(idx_shape)
    bs_idx = np.ones(idx_shape)
    rtp_angle_idx = np.ones(idx_shape)  # idx of angles that fall within the runtime params for RX beam angles
    rtp_cov_idx = np.ones(idx_shape)  # idx of soundings that fall within the runtime params for max coverage
    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))

    # apply angle filter if enabled
    if self.angle_gb.isChecked():
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    # apply depth filter if enabled
    if self.depth_gb.isChecked():
        if is_archive:
            self.min_depth = float(self.min_depth_arc_tb.text())
            self.max_depth = float(self.max_depth_arc_tb.text())
        else:
            self.min_depth = float(self.min_depth_tb.text())
            self.max_depth = float(self.max_depth_tb.text())
        depth_idx = np.logical_and(np.greater_equal(np.asarray(z_all), self.min_depth),
                                   np.less_equal(np.asarray(z_all), self.max_depth))

    # apply backscatter filter if enabled
    if self.bs_gb.isChecked():
        self.min_bs = float(self.min_bs_tb.text())
        self.max_bs = float(self.max_bs_tb.text())
        bs_idx = np.logical_and(np.greater_equal(np.asarray(bs_all), self.min_bs),
                                np.less_equal(np.asarray(bs_all), self.max_bs))

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    # apply runtime parameter angle filter if enabled
    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    # apply runtime parameter coverage filter if enabled
    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())

        try:  # try to compare coverage to runtime param limits (port neg., stbd pos. per Kongsberg convention)
            if 'max_port_m' in det and 'max_stbd_m' in det:  # compare coverage to runtime params if available
                # coverage buffer is negative; more negative, more aggressive filtering
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)

                if print_updates:
                    print('set(max_port_m)=', set(det['max_port_m']))
                    print('set(max_stbd_m)=', set(det['max_stbd_m']))
                    print('sum of rtp_cov_idx=', sum(rtp_cov_idx))

            else:
                update_log(self, 'Runtime parameters for swath coverage limits not available in ' +
                           ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                           'coverage against user-defined limits during acquisition')

        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # Determine color mode based on radio button selection
    if is_archive:
        if self.archive_data_color_by_type_radio.isChecked():
            cmode = 'pulse_form'  # Use pulse form coloring
        else:
            cmode = 'solid_color'  # Use single color
    else:
        if self.new_data_color_by_type_radio.isChecked():
            cmode = 'pulse_form'  # Use pulse form coloring
        else:
            cmode = 'solid_color'  # Use single color
    
    print('cmode for pulse form plot is', cmode)

    # set color maps for pulse form
    if cmode == 'pulse_form':
        # pulse form is stored per ping, need to duplicate for port and stbd soundings
        c_all = det['pulse_form'] + det['pulse_form']  # duplicate pulse form for port and stbd
    else:  # solid_color
        c_all = [1] * len(det['pulse_form'] * 2)  # Use single color value
    print('cmode is pulse form, len c_all=', len(c_all))
    
    # Create color mapping for pulse forms (similar to plot_coverage)
    c_set = {'CW': 'red', 'Mixed': 'limegreen', 'FM': 'blue', 'NA': NA_COLOR}
    pulseform_legend_label = 'Pulse Form'

    # filter the data after storing the color data
    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    angle_all = np.asarray(angle_all)[filter_idx].tolist()
    bs_all = np.asarray(bs_all)[filter_idx].tolist()
    c_all = np.asarray(c_all)[filter_idx].tolist()

    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if print_updates:
        print('AFTER APPLYING IDX: len y_all, z_all, angle_all, bs_all, c_all=',
              len(y_all), len(z_all), len(angle_all), len(bs_all), len(c_all))

    apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)

    # decimate data if necessary
    if self.dec_fac > 1:  # exact (non-integer) decimation factor
        idx_dec = plot_decimation_indices(self, y_all, z_all)
        y_all = decimate_values(y_all, idx_dec)
        z_all = decimate_values(z_all, idx_dec)
        angle_all = decimate_values(angle_all, idx_dec)
        bs_all = decimate_values(bs_all, idx_dec)
        c_all = decimate_values(c_all, idx_dec)
        self.fnames_all = decimate_values(self.fnames_all, idx_dec)

    # plot the data on the pulse form canvas
    if len(z_all) > 0:
        # plot the pulse form data
        if cmode == 'pulse_form':
            # Convert string pulse forms to numeric indices for colormap
            c_all = _mode_color_indices(c_all, c_set)
            
            # Create colormap from the color set
            from matplotlib.colors import ListedColormap
            pulseform_cmap = ListedColormap([c_set[mode] for mode in c_set.keys()])
            pulseform_clim = [0, len(c_set) - 1]  # set limits based on number of modes
            
            self.h_pulseform = self.pulseform_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0,
                                                         cmap=pulseform_cmap, vmin=pulseform_clim[0], vmax=pulseform_clim[1])
        else:  # solid_color
            # Use the selected solid color, convert QColor to matplotlib format
            solid_color = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
            solid_color_array = np.tile(np.asarray(solid_color), (len(y_all), 1))
            self.h_pulseform = self.pulseform_ax.scatter(y_all, z_all, s=self.pt_size, c=solid_color_array,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0)

        # Add overlays and helpers like the depth plot
        add_plot_features(self, self.pulseform_ax, is_archive)
        _add_spec_lines_once(self, self.pulseform_ax)
        add_grid_lines(self)

    return len(z_all)

def plot_swathmode(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict with swath mode coloring; return the number of points plotted after filtering
    # Debug print removed
    
    # consolidate data from port and stbd sides for plotting
    try:
        y_all = det['y_port'] + det['y_stbd']  # acrosstrack distance from TX array (.all) or origin (.kmall)
    except:
        print('***EXCEPTION: y_port or y_stbd not found; treating this like an older archive format (x_port / x_stbd)')
        y_all = det['x_port'] + det['x_stbd']  # older archives stored acrosstrack distance as x, not y
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])

    z_all = det['z_port'] + det['z_stbd']  # depth from TX array (.all) or origin (.kmall)
    bs_all = det['bs_port'] + det['bs_stbd']  # reported backscatter amplitude
    fname_all = det['fname'] + det['fname']

    print('len z_all, bs_all, and fname_all at start of plot_swathmode = ', len(z_all), len(bs_all), len(fname_all))

    # calculate simplified swath angle from raw Z, Y data to use for angle filtering and comparison to runtime limits
    # Kongsberg angle convention is right-hand-rule about +X axis (fwd), so port angles are + and stbd are -
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()  # multiply by -1 for Kongsberg convention

    # warn user if detection dict does not have all required offsets for depth reference adjustment (e.g., old archives)
    if (not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]) and
            self.ref_cbox.currentText().lower() != 'raw data'):
            update_log(self, 'Warning: ' + det_name + ' does not include all fields required for depth reference '
                                                      'adjustment (e.g., possibly an old archive format); no depth '
                                                      'reference adjustment will be made')

    # get file-specific, ping-wise adjustments to bring Z and Y into desired reference frame
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())

    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)

    if print_updates:
        for i in range(len(angle_all)):
            if any(np.isnan([angle_all[i], bs_all[i]])):
                print('NAN in (i,y,z,angle,BS):',
                      i, y_all[i], z_all[i], angle_all[i], bs_all[i])

    # update x and z max for axis resizing during each plot call
    self.x_max = max([self.x_max, np.nanmax(np.abs(np.asarray(y_all)))])
    self.z_max = max([self.z_max, np.nanmax(np.asarray(z_all))])

    # after updating axis limits, simply return w/o plotting if toggle for this data type (current/archive) is off
    if ((is_archive and not self.show_data_chk_arc.isChecked())
            or (not is_archive and not self.show_data_chk.isChecked())):
        print('returning from swath mode plotter because the toggle for this data type is unchecked')
        return

    # set up indices for optional masking on angle, depth, bs; all idx true until fail optional filter settings
    # all soundings masked for nans (e.g., occasional nans in EX0908 data)
    idx_shape = np.shape(np.asarray(z_all))
    angle_idx = np.ones(idx_shape)
    depth_idx = np.ones(idx_shape)
    bs_idx = np.ones(idx_shape)
    rtp_angle_idx = np.ones(idx_shape)  # idx of angles that fall within the runtime params for RX beam angles
    rtp_cov_idx = np.ones(idx_shape)  # idx of soundings that fall within the runtime params for max coverage
    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))

    # apply angle filter if enabled
    if self.angle_gb.isChecked():
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    # apply depth filter if enabled
    if self.depth_gb.isChecked():
        if is_archive:
            self.min_depth = float(self.min_depth_arc_tb.text())
            self.max_depth = float(self.max_depth_arc_tb.text())
        else:
            self.min_depth = float(self.min_depth_tb.text())
            self.max_depth = float(self.max_depth_tb.text())
        depth_idx = np.logical_and(np.greater_equal(np.asarray(z_all), self.min_depth),
                                   np.less_equal(np.asarray(z_all), self.max_depth))

    # apply backscatter filter if enabled
    if self.bs_gb.isChecked():
        self.min_bs = float(self.min_bs_tb.text())
        self.max_bs = float(self.max_bs_tb.text())
        bs_idx = np.logical_and(np.greater_equal(np.asarray(bs_all), self.min_bs),
                                np.less_equal(np.asarray(bs_all), self.max_bs))

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    # apply runtime parameter angle filter if enabled
    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    # apply runtime parameter coverage filter if enabled
    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())

        try:  # try to compare coverage to runtime param limits (port neg., stbd pos. per Kongsberg convention)
            if 'max_port_m' in det and 'max_stbd_m' in det:  # compare coverage to runtime params if available
                # coverage buffer is negative; more negative, more aggressive filtering
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)

                if print_updates:
                    print('set(max_port_m)=', set(det['max_port_m']))
                    print('set(max_stbd_m)=', set(det['max_stbd_m']))
                    print('sum of rtp_cov_idx=', sum(rtp_cov_idx))

            else:
                update_log(self, 'Runtime parameters for swath coverage limits not available in ' +
                           ('archive' if is_archive else 'current') + ' data; no filtering applied for ' +
                           'coverage against user-defined limits during acquisition')

        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # Determine color mode based on radio button selection
    if is_archive:
        if self.archive_data_color_by_type_radio.isChecked():
            cmode = 'swath_mode'  # Use swath mode coloring
        else:
            cmode = 'solid_color'  # Use single color
    else:
        if self.new_data_color_by_type_radio.isChecked():
            cmode = 'swath_mode'  # Use swath mode coloring
        else:
            cmode = 'solid_color'  # Use single color
    
    print('cmode for swath mode plot is', cmode)

    # set color maps for swath mode
    if cmode == 'swath_mode':
        # swath mode is stored per ping, need to duplicate for port and stbd soundings
        c_all = det['swath_mode'] + det['swath_mode']  # duplicate swath mode for port and stbd
        
        # Create color mapping for swath modes (similar to plot_coverage)
        c_set = {
            "Single Swath": "red",  # red
            "Dual Swath (Fixed)": "blue",    # blue
            "Dual Swath (Dynamic)": "green",  # green
            "Dual Swath": "blue",    # fallback for any other dual swath variants
            "NA": "gray",  # gray for unknown/NA values
            # Add any other base modes that might appear in the data
        }
        swathmode_legend_label = 'Swath Mode'
        
        # Get unique modes actually present in the data
        unique_modes = list(set(c_all))
        print('Unique swath modes in data:', unique_modes)
        
        # If all modes are the same, log it but don't create artificial variation
        if len(unique_modes) == 1:
            print(f'Info: All swath modes are the same: {unique_modes[0]}')
            if unique_modes[0] == 'NA':
                print('Warning: Swath mode information not available in data')
        
        # Create a dynamic color mapping based on actual modes present
        # Use the predefined colors for known modes, default to gray for unknown modes
        actual_c_set = dict(self.actual_swathmode_c_set)  # start with the data sets already plotted
        available_colors = ["red", "blue", "green", "orange", "purple", "brown", "pink", "gray"]
        color_idx = sum(mode not in c_set for mode in actual_c_set)
        
        for mode in unique_modes:
            if mode in actual_c_set:
                continue
            if mode in c_set:
                actual_c_set[mode] = c_set[mode]
            else:
                # Assign a color from the available colors list
                actual_c_set[mode] = available_colors[color_idx % len(available_colors)]
                color_idx += 1
        
        print('Actual color mapping:', actual_c_set)
        
        # Store the actual color mapping for legend creation
        self.actual_swathmode_c_set = actual_c_set
        
        # Convert string swath modes to numeric indices for colormap
        mode_to_index = {mode: idx for idx, mode in enumerate(actual_c_set.keys())}
        c_all_numeric = [mode_to_index.get(mode, 0) for mode in c_all]  # default to 0 if mode not found
        c_all = c_all_numeric  # replace string list with numeric list
        
        # Create colormap from the actual color set
        from matplotlib.colors import ListedColormap
        swathmode_cmap = ListedColormap([actual_c_set[mode] for mode in actual_c_set.keys()])
        swathmode_clim = [0, len(actual_c_set) - 1]  # set limits based on number of actual modes
        
    else:  # solid_color
        c_all = [1] * len(det['swath_mode'] * 2)  # Use single color value
        swathmode_cmap = None
        swathmode_clim = [0, 1]  # dummy values
        
    print('cmode is swath mode, len c_all=', len(c_all))

    # filter the data after storing the color data
    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    angle_all = np.asarray(angle_all)[filter_idx].tolist()
    bs_all = np.asarray(bs_all)[filter_idx].tolist()
    c_all = np.asarray(c_all)[filter_idx].tolist()

    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if print_updates:
        print('AFTER APPLYING IDX: len y_all, z_all, angle_all, bs_all, c_all=',
              len(y_all), len(z_all), len(angle_all), len(bs_all), len(c_all))

    apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)

    # decimate data if necessary
    if self.dec_fac > 1:  # exact (non-integer) decimation factor
        idx_dec = plot_decimation_indices(self, y_all, z_all)
        y_all = decimate_values(y_all, idx_dec)
        z_all = decimate_values(z_all, idx_dec)
        angle_all = decimate_values(angle_all, idx_dec)
        bs_all = decimate_values(bs_all, idx_dec)
        c_all = decimate_values(c_all, idx_dec)
        self.fnames_all = decimate_values(self.fnames_all, idx_dec)

    # plot the data on the swath mode canvas
    if len(z_all) > 0:
        # plot the swath mode data
        if cmode == 'swath_mode':
            self.h_swathmode = self.swathmode_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0,
                                                         cmap=swathmode_cmap, vmin=swathmode_clim[0], vmax=swathmode_clim[1])
        else:  # solid_color
            # Use the selected solid color, convert QColor to matplotlib format
            solid_color = colors.hex2color([self.color.name(), self.color_arc.name()][int(is_archive)])
            solid_color_array = np.tile(np.asarray(solid_color), (len(y_all), 1))
            self.h_swathmode = self.swathmode_ax.scatter(y_all, z_all, s=self.pt_size, c=solid_color_array,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0)

        # Add overlays and helpers like the depth plot
        add_plot_features(self, self.swathmode_ax, is_archive)
        _add_spec_lines_once(self, self.swathmode_ax)
        add_grid_lines(self)

    return len(z_all)

def plot_frequency(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    # plot the parsed detections from new or archive data dict with frequency coloring; return the number of points plotted after filtering
        # Debug print removed
    
    # Check if data should be shown based on UI checkboxes
    if is_archive and not self.show_data_chk_arc.isChecked():
        print('Archive data not shown, skipping frequency plot')
        return 0
    elif not is_archive and not self.show_data_chk.isChecked():
        print('New data not shown, skipping frequency plot')
        return 0
    
    try:
        y_all = det['y_port'] + det['y_stbd']
    except:
        y_all = det['x_port'] + det['x_stbd']
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])
    z_all = det['z_port'] + det['z_stbd']
    bs_all = det['bs_port'] + det['bs_stbd']
    fname_all = det['fname'] + det['fname']
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()
    
    if print_updates:
        print('len z_all, bs_all, and fname_all at start of plot_frequency = ', len(z_all), len(bs_all), len(fname_all))
    
    # Use the same depth reference adjustment logic as plot_coverage
    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())
    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]  # add dz (per ping) to each z (per sounding)
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]  # add dy (per ping) to each y (per sounding)
    
    # Determine color mode based on radio button selections
    if is_archive:
        if self.archive_data_color_by_type_radio.isChecked():
            cmode = 'frequency'
        else:
            cmode = 'single_color'
    else:
        if self.new_data_color_by_type_radio.isChecked():
            cmode = 'frequency'
        else:
            cmode = 'single_color'
    
    print('cmode for frequency plot is', cmode)
    
    # Set up color data based on mode
    if cmode == 'frequency':
        # frequency is stored per ping, need to duplicate for port and stbd soundings
        c_all = det['frequency'] + det['frequency']  # duplicate frequency for port and stbd
        print('cmode is frequency, len c_all=', len(c_all))
        
        # Create color mapping for frequencies (must match the legend colors exactly)
        c_set = {'400 kHz': 'red', '300 kHz': 'darkorange', '200 kHz': 'gold',
                 '70-100 kHz': 'limegreen', '40-100 kHz': 'darkturquoise', '40-70 kHz': 'blue',
                 '30 kHz': 'indigo', '12 kHz': 'black', 'NA': NA_COLOR}
        
        # Convert string frequencies to numeric indices for colormap
        c_all = _mode_color_indices(c_all, c_set)
        
        # Create colormap from the color set
        from matplotlib.colors import ListedColormap
        frequency_cmap = ListedColormap([c_set[freq] for freq in c_set.keys()])
        frequency_clim = [0, len(c_set) - 1]  # set limits based on number of frequencies
        
    else:  # single color mode
        if is_archive:
            # Convert QColor to matplotlib color
            color = self.color_arc
            if hasattr(color, 'red'):  # QColor object
                c_all = [(color.red()/255, color.green()/255, color.blue()/255, color.alpha()/255)] * len(y_all)
            else:
                c_all = ['lightgray'] * len(y_all)
        else:
            # Convert QColor to matplotlib color
            color = self.color
            if hasattr(color, 'red'):  # QColor object
                c_all = [(color.red()/255, color.green()/255, color.blue()/255, color.alpha()/255)] * len(y_all)
            else:
                c_all = ['lightgray'] * len(y_all)
        # Set dummy values for single color mode to avoid linter errors
        frequency_cmap = None
        frequency_clim = [0, 1]  # dummy values

    # Apply filters (same logic as other plot functions)
    real_idx = np.ones(len(y_all), dtype=bool)
    angle_idx = np.ones(len(y_all), dtype=bool)
    depth_idx = np.ones(len(y_all), dtype=bool)
    bs_idx = np.ones(len(y_all), dtype=bool)
    rtp_angle_idx = np.ones(len(y_all), dtype=bool)
    rtp_cov_idx = np.ones(len(y_all), dtype=bool)

    if self.angle_gb.isChecked():  # get idx satisfying current angle filter
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    if self.depth_gb.isChecked():  # get idx satisfying current depth filter
        if is_archive:
            lims = [float(self.min_depth_arc_tb.text()), float(self.max_depth_arc_tb.text())]
        else:
            lims = [float(self.min_depth_tb.text()), float(self.max_depth_tb.text())]
        depth_idx = np.logical_and(np.asarray(z_all) >= lims[0], np.asarray(z_all) <= lims[1])

    if self.bs_gb.isChecked():  # get idx satisfying current backscatter filter
        lims = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]
        bs_idx = np.logical_and(np.asarray(bs_all) >= lims[0], np.asarray(bs_all) <= lims[1])

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    if self.rtp_cov_gb.isChecked():  # get idx of soundings with coverage near runtime param cov limits
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())
        try:
            if 'max_port_m' in det and 'max_stbd_m' in det:
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)
        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    # apply filter masks to x, z, angle, and bs fields
    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    # filter the data after storing the color data
    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    angle_all = np.asarray(angle_all)[filter_idx].tolist()
    bs_all = np.asarray(bs_all)[filter_idx].tolist()
    c_all = np.asarray(c_all)[filter_idx].tolist()

    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if print_updates:
        print('AFTER APPLYING IDX: len y_all, z_all, angle_all, bs_all, c_all=',
              len(y_all), len(z_all), len(angle_all), len(bs_all), len(c_all))

    # Update axis limits for proper scaling
    if len(y_all) > 0:
        self.x_max = max(self.x_max, max(abs(y) for y in y_all))
        self.z_max = max(self.z_max, max(z_all))

    apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)

    # decimate data if necessary
    if self.dec_fac > 1:  # exact (non-integer) decimation factor
        idx_dec = plot_decimation_indices(self, y_all, z_all)
        y_all = decimate_values(y_all, idx_dec)
        z_all = decimate_values(z_all, idx_dec)
        angle_all = decimate_values(angle_all, idx_dec)
        bs_all = decimate_values(bs_all, idx_dec)
        c_all = decimate_values(c_all, idx_dec)
        self.fnames_all = decimate_values(self.fnames_all, idx_dec)

    # plot the data on the frequency canvas
    if len(z_all) > 0:
        # plot the frequency data
        if cmode == 'frequency':
            self.h_frequency = self.frequency_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0,
                                                         cmap=frequency_cmap, vmin=frequency_clim[0], vmax=frequency_clim[1])
        else:  # single color mode
            self.h_frequency = self.frequency_ax.scatter(y_all, z_all, s=self.pt_size, c=c_all,
                                                         marker='o', alpha=self.pt_alpha, linewidths=0)

        # Add overlays and helpers like the depth plot
        add_plot_features(self, self.frequency_ax, is_archive)
        _add_spec_lines_once(self, self.frequency_ax)
        add_grid_lines(self)

    return len(z_all)


def plot_speed(self, det, is_archive=False, print_updates=False, det_name='detection dictionary'):
    """Plot swath width vs depth colored by vessel speed (knots)."""
    if is_archive and not self.show_data_chk_arc.isChecked():
        return 0
    if not is_archive and not self.show_data_chk.isChecked():
        return 0
    if not isinstance(det, dict) or not det.get('y_port') and not det.get('x_port'):
        return 0

    try:
        y_all = det['y_port'] + det['y_stbd']
    except Exception:
        y_all = det['x_port'] + det['x_stbd']
        det['y_port'] = deepcopy(det['x_port'])
        det['y_stbd'] = deepcopy(det['x_stbd'])
    z_all = det['z_port'] + det['z_stbd']
    bs_all = det['bs_port'] + det['bs_stbd']
    fname_all = det['fname'] + det['fname']
    angle_all = (-1 * np.rad2deg(np.arctan2(y_all, z_all))).tolist()

    speed_ping = det.get('speed_kn')
    if not speed_ping or len(speed_ping) != len(det.get('fname', [])):
        speed_ping = [np.nan] * len(det.get('fname', []))
    c_all = list(speed_ping) + list(speed_ping)

    dx_ping, dy_ping, dz_ping = adjust_depth_ref(det, depth_ref=self.ref_cbox.currentText().lower())
    z_all = [z + dz for z, dz in zip(z_all, dz_ping + dz_ping)]
    y_all = [y + dy for y, dy in zip(y_all, dy_ping + dy_ping)]

    if is_archive:
        use_speed_color = self.archive_data_color_by_type_radio.isChecked()
        solid_color = self.color_arc
    else:
        use_speed_color = self.new_data_color_by_type_radio.isChecked()
        solid_color = self.color

    real_idx = np.logical_not(np.logical_or(np.isnan(y_all), np.isnan(z_all)))
    angle_idx = np.ones(len(y_all), dtype=bool)
    depth_idx = np.ones(len(y_all), dtype=bool)
    bs_idx = np.ones(len(y_all), dtype=bool)
    rtp_angle_idx = np.ones(len(y_all), dtype=bool)
    rtp_cov_idx = np.ones(len(y_all), dtype=bool)

    if self.angle_gb.isChecked():
        lims = [float(self.min_angle_tb.text()), float(self.max_angle_tb.text())]
        angle_idx = np.logical_and(np.abs(np.asarray(angle_all)) >= lims[0],
                                   np.abs(np.asarray(angle_all)) <= lims[1])

    if self.depth_gb.isChecked():
        if is_archive:
            lims = [float(self.min_depth_arc_tb.text()), float(self.max_depth_arc_tb.text())]
        else:
            lims = [float(self.min_depth_tb.text()), float(self.max_depth_tb.text())]
        depth_idx = np.logical_and(np.asarray(z_all) >= lims[0], np.asarray(z_all) <= lims[1])

    if self.bs_gb.isChecked():
        lims = [float(self.min_bs_tb.text()), float(self.max_bs_tb.text())]
        bs_idx = np.logical_and(np.asarray(bs_all) >= lims[0], np.asarray(bs_all) <= lims[1])

    speed_idx = get_speed_filter_idx(self, det, len(y_all))

    if self.rtp_angle_gb.isChecked():  # keep soundings within runtime swath angle limits (+ buffer)
        rtp_angle_idx = get_rtp_angle_filter_idx(self, det, angle_all, is_archive=is_archive,
                                                 print_updates=print_updates)

    if self.rtp_cov_gb.isChecked():
        self.rx_cov_buffer = float(self.rtp_cov_buffer_tb.text())
        try:
            if 'max_port_m' in det and 'max_stbd_m' in det:
                rtp_cov_idx_port = np.greater_equal(np.asarray(y_all),
                                                    -1 * _runtime_cov_limits(det['max_port_m']) - self.rx_cov_buffer)
                rtp_cov_idx_stbd = np.less_equal(np.asarray(y_all),
                                                 _runtime_cov_limits(det['max_stbd_m']) + self.rx_cov_buffer)
                rtp_cov_idx = np.logical_and(rtp_cov_idx_port, rtp_cov_idx_stbd)
        except RuntimeError:
            update_log(self, 'Failure comparing coverage to runtime params; no coverage filter applied')

    lasso_keep_idx = get_lasso_keep_idx(self, len(y_all), is_archive)
    filter_idx = np.logical_and.reduce(
        (angle_idx, depth_idx, bs_idx, speed_idx, rtp_angle_idx, rtp_cov_idx, real_idx, lasso_keep_idx))

    _collect_speed_depth_points(self, det, z_all, speed_ping, filter_idx, is_archive)

    y_all = np.asarray(y_all)[filter_idx].tolist()
    z_all = np.asarray(z_all)[filter_idx].tolist()
    c_all = np.asarray(c_all, dtype=float)[filter_idx]
    self.fnames_all = np.asarray(fname_all)[filter_idx].tolist()

    if len(y_all) > 0:
        self.x_max = max(self.x_max, max(abs(y) for y in y_all))
        self.z_max = max(self.z_max, max(z_all))

    apply_plot_point_limit_settings(self, len(y_all), is_archive=is_archive)
    if self.dec_fac > 1:  # exact (non-integer) decimation factor
        idx_dec = plot_decimation_indices(self, y_all, z_all)
        y_all = decimate_values(y_all, idx_dec)
        z_all = decimate_values(z_all, idx_dec)
        c_all = decimate_values(c_all, idx_dec)
        self.fnames_all = decimate_values(self.fnames_all, idx_dec)

    if len(z_all) == 0:
        return 0

    if use_speed_color:
        valid = np.isfinite(c_all)
        if np.any(valid):
            c_valid = c_all[valid]
            clim = [float(np.nanmin(c_valid)), float(np.nanmax(c_valid))]
            for h in self._speed_scatters:  # one color scale for all plotted data sets
                clim = [min(clim[0], float(np.min(h.get_array()))), max(clim[1], float(np.max(h.get_array())))]
            if clim[0] == clim[1]:
                clim = [clim[0] - 0.5, clim[1] + 0.5]
            self.speed_clim = clim
            for h in self._speed_scatters:
                h.set_clim(*clim)
            self.h_speed = self.speed_ax.scatter(
                np.asarray(y_all)[valid], np.asarray(z_all)[valid],
                s=self.pt_size, c=c_valid, marker='o', alpha=self.pt_alpha, linewidths=0,
                cmap=_SPEED_CMAP, vmin=clim[0], vmax=clim[1]
            )
            self._speed_scatters.append(self.h_speed)
            if np.any(~valid):
                self.speed_ax.scatter(
                    np.asarray(y_all)[~valid], np.asarray(z_all)[~valid],
                    s=self.pt_size, c='lightgray', marker='o', alpha=self.pt_alpha, linewidths=0
                )
        else:
            self.h_speed = self.speed_ax.scatter(
                y_all, z_all, s=self.pt_size, c='lightgray', marker='o',
                alpha=self.pt_alpha, linewidths=0
            )
            update_log(self, f'No valid speed values available for {det_name}; Speed plot shown in gray.')
    else:
        if hasattr(solid_color, 'red'):
            c_solid = [(solid_color.red() / 255, solid_color.green() / 255,
                        solid_color.blue() / 255, solid_color.alpha() / 255)] * len(y_all)
        else:
            c_solid = ['lightgray'] * len(y_all)
        self.h_speed = self.speed_ax.scatter(
            y_all, z_all, s=self.pt_size, c=c_solid, marker='o',
            alpha=self.pt_alpha, linewidths=0
        )

    add_plot_features(self, self.speed_ax, is_archive)
    _add_spec_lines_once(self, self.speed_ax)
    add_grid_lines(self)
    return len(z_all)


_SPEED_CMAP = 'viridis'


def _collect_speed_depth_points(self, det, z_all, speed_ping, filter_idx, is_archive):
    """Store one (depth mode, depth, speed) point per ping for plot_speed_vs_depth.

    Depth is the mean of the ping's port and stbd outermost soundings that passed the filters. z_all and
    filter_idx hold all port soundings followed by all stbd soundings.
    """
    n_ping = len(det['fname'])
    keep = np.asarray(filter_idx, dtype=bool).reshape(2, n_ping)
    z = np.where(keep, np.asarray(z_all, dtype=float).reshape(2, n_ping), 0.0)
    n_kept = keep.sum(axis=0)
    speed = np.asarray(speed_ping, dtype=float)
    idx = np.flatnonzero((n_kept > 0) & np.isfinite(speed))
    if idx.size == 0:
        return
    apply_plot_point_limit_settings(self, idx.size, is_archive=is_archive, log_decimation=False)
    idx = idx[decimation_indices(idx.size, self.dec_fac)]
    modes = det.get('ping_mode') or []
    if len(modes) != n_ping:
        modes = ['NA'] * n_ping
    self._speed_depth_points.append((np.asarray([_base_mode(modes[i]) for i in idx], dtype=object),
                                     z.sum(axis=0)[idx] / n_kept[idx], speed[idx]))


def _speed_plot_dets(self):
    """Detection dicts currently shown (new and/or archive)."""
    dets = []
    if self.show_data_chk.isChecked() and getattr(self, 'det', None):
        dets.append(self.det)
    if self.show_data_chk_arc.isChecked():
        dets.extend((getattr(self, 'det_archive', None) or {}).values())
    return [d for d in dets if isinstance(d, dict) and d.get('fname')]


def _max_plotted_speed(self):
    speeds = [float(np.max(s)) for _, _, s in getattr(self, '_speed_depth_points', []) if len(s)]
    top = max(speeds, default=0.0)
    return top if top > 0 else 12.0


def plot_speed_vs_depth(self):
    """Plot speed vs depth, one point per ping, colored by depth mode (lower plot on the Speed tab)."""
    ax = self.speed_depth_ax
    points = [p for p in self._speed_depth_points if len(p[0])]
    if not points:
        dets = _speed_plot_dets(self)
        if dets and not any(np.any(np.isfinite(np.asarray(d.get('speed_kn') or [np.nan], dtype=float))) for d in dets):
            ax.text(0.5, 0.5, 'No speed data', transform=ax.transAxes, ha='center', va='center',
                    fontsize=12, fontweight='bold', color='gray')
        return

    modes, depth, speed = (np.concatenate(v) for v in zip(*points))
    c_set, legend_title = _ping_mode_color_set(self, _shown_modes(self, 'ping_mode'))  # same as Depth Mode tab
    c = np.asarray(_mode_color_indices(modes, c_set))
    order = np.random.default_rng(0).permutation(len(c))  # mix data sets so the last one does not cover the others
    ax.scatter(depth[order], speed[order], s=self.pt_size, c=c[order], marker='o', alpha=self.pt_alpha,
               linewidths=0, cmap=ListedColormap(list(c_set.values())), vmin=0, vmax=len(c_set) - 1)

    has_na = np.any(c == list(c_set).index('NA'))  # includes old archives with no depth mode stored
    handles = [patches.Patch(color=color, label=mode) for mode, color in c_set.items() if mode != 'NA' or has_na]
    ax.legend(handles=handles, title=legend_title,  # beside the plot
              fontsize=self.cbar_font_size, title_fontsize=self.cbar_title_font_size, loc='upper left',
              bbox_to_anchor=(1.0, 1.0), borderaxespad=0, frameon=False)


def update_speed_plot_layout(self):
    """Stack the two Speed plots (60/40) with room for the depth mode legend beside the lower one.

    With 'Depth vs. speed plot' unchecked, the lower plot is hidden and the upper one fills the figure.
    """
    if not hasattr(self, 'speed_depth_ax'):
        return
    fig = self.speed_figure
    chk = getattr(self, 'show_speed_depth_chk', None)
    show_depth_plot = chk is None or chk.isChecked()
    self.speed_depth_ax.set_visible(show_depth_plot)
    if not show_depth_plot:
        gs = gridspec.GridSpec(1, 1, figure=fig, left=0.07, right=0.97, bottom=0.07, top=0.93)
        self.speed_ax.set_position(gs[0].get_position(fig))
        self.speed_ax.set_subplotspec(gs[0])
        return

    gs = gridspec.GridSpec(2, 1, figure=fig, left=0.07, right=0.97, bottom=0.07, top=0.93,
                           height_ratios=[3, 2], hspace=0.22)
    for i, ax in enumerate((self.speed_ax, self.speed_depth_ax)):
        ax.set_position(gs[i].get_position(fig))
        ax.set_subplotspec(gs[i])

    legend = self.speed_depth_ax.get_legend()
    if legend is None:
        return
    # measure with a small stand-alone renderer; the Qt canvas may be hidden with zero size
    side_width = legend.get_window_extent(RendererAgg(16, 16, fig.dpi)).width / max(fig.bbox.width, 1)
    pos = self.speed_depth_ax.get_position()
    width = max(0.99 - side_width - pos.x0, 0.4)  # keep the plot usable on a very narrow canvas
    self.speed_depth_ax.set_position([pos.x0, pos.y0, min(width, pos.width), pos.height])


def convert_files_to_pickle(self):
    """Convert source files to optimized pickle files for faster loading"""
    from PyQt6.QtWidgets import QFileDialog, QMessageBox
    import pickle
    import os
    import datetime
    from time import process_time
    
    # Check if there are any files to convert
    if not self.filenames or self.filenames[0] == '':
        QMessageBox.warning(self, "No Files", "No source files loaded to convert.")
        return
    
    # Filter for .all and .kmall files only
    source_files = [f for f in self.filenames if f.endswith(('.all', '.kmall'))]
    if not source_files:
        QMessageBox.warning(self, "No Convertible Files", "No .all or .kmall files found to convert.")
        return
    
    # Prompt user for output directory
    output_dir = QFileDialog.getExistingDirectory(
        self, 
        "Select Directory for Pickle Files",
        self.output_dir,
        QFileDialog.Option.ShowDirsOnly
    )
    
    if not output_dir:
        return  # User cancelled
    
    # Update self.output_dir with the selected directory for future use
    self.output_dir = output_dir
    
    # Start operation logging
    if hasattr(self, 'start_operation_log'):
        self.start_operation_log("Pickle File Conversion")
    else:
        update_log(self, "=== STARTING: Pickle File Conversion ===")
    
    # Show progress dialog
    progress_dialog = QtWidgets.QProgressDialog("Converting files to pickle format...", "Cancel", 0, len(source_files), self)
    progress_dialog.setWindowTitle("Convert to Swath PKL")
    progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
    progress_dialog.setAutoClose(False)
    progress_dialog.setAutoReset(False)
    progress_dialog.setMinimumDuration(0)

    converted_count = 0
    skipped_count = 0
    failed_count = 0
    total_size_saved = 0
    
    try:
        for i, source_file in enumerate(source_files):
            progress_dialog.setValue(i)
            progress_dialog.setLabelText(f"Current file [{i + 1}/{len(source_files)}]: {os.path.basename(source_file)}")

            if progress_dialog.wasCanceled():
                break
            
            # Process events to keep UI responsive
            QtWidgets.QApplication.processEvents()
            
            # Determine pickle filename
            base_name = os.path.splitext(os.path.basename(source_file))[0]
            ext = os.path.splitext(source_file)[1]
            pickle_filename = os.path.join(output_dir, f"{base_name}{ext}.pkl")
            
            # Check if pickle file already exists and is newer
            if os.path.exists(pickle_filename):
                source_mtime = os.path.getmtime(source_file)
                pickle_mtime = os.path.getmtime(pickle_filename)
                reuse_pickle = pickle_mtime > source_mtime
                if reuse_pickle and source_file.lower().endswith('.kmall'):
                    try:
                        loaded, _status = load_pickle_file(self, pickle_filename)
                        reuse_pickle = _kmall_parsed_xyz_has_detection_method(loaded)
                    except Exception:
                        reuse_pickle = False
                if reuse_pickle:
                    skipped_count += 1
                    if hasattr(self, 'log_info'):
                        self.log_info(f"Skipped {os.path.basename(source_file)} (pickle file is newer)")
                    else:
                        update_log(self, f"ℹ Skipped {os.path.basename(source_file)} (pickle file is newer)")
                    continue
            
            try:
                # Parse the source file
                start_time = process_time()
                
                try:
                    if source_file.endswith('.all'):
                        data = readALLswath(self, source_file, print_updates=False, 
                                           parse_outermost_only=True, parse_params_only=False)
                    elif source_file.endswith('.kmall'):
                        # Time the KMALL processing with optimized reader
                        kmall_start_time = process_time()
                        data = readKMALLswath(self, source_file, print_updates=False, 
                                             include_skm=False, parse_params_only=False,
                                             read_mode='plot',
                                             save_index_file=False,
                                             index_dir=kmall_index_dir(self))
                        kmall_end_time = process_time()
                        kmall_processing_time = kmall_end_time - kmall_start_time
                        
                        # Log the timing information
                        file_size_mb = os.path.getsize(source_file) / (1024*1024)
                        if hasattr(self, 'log_info'):
                            self.log_info(f"KMALL optimized processing: {os.path.basename(source_file)} ({file_size_mb:.1f} MB) completed in {kmall_processing_time:.2f}s")
                        else:
                            update_log(self, f"⚡ KMALL optimized processing: {os.path.basename(source_file)} ({file_size_mb:.1f} MB) completed in {kmall_processing_time:.2f}s")
                    else:
                        continue
                except Exception as e:
                    if source_file.lower().endswith('.kmall'):
                        remove_kmall_index_cache(source_file)
                    failed_count += 1
                    if hasattr(self, 'log_error'):
                        self.log_error(f"Failed to parse {os.path.basename(source_file)}", e)
                    else:
                        update_log(self, f"*** ERROR: Failed to parse {os.path.basename(source_file)}: {str(e)} ***")
                    continue
                
                # Add file size information
                if 'fsize' not in data:
                    data['fsize'] = os.path.getsize(source_file)
                if 'fsize_wc' not in data:
                    # Match raw parsing behavior: if no explicit water-column size exists, keep NaN
                    # so "total" data-rate is not artificially inflated.
                    data['fsize_wc'] = np.nan
                
                # Recalculate bytes_from_last_ping field using start_byte if available
                if 'XYZ' in data and 'start_byte' in data:
                    ping_bytes = [0] + np.diff(data['start_byte']).tolist()
                    # Update both bytes_from_last_ping in XYZ and the bytes field for data rate plotting
                    bytes_list = []
                    for p in range(len(data['XYZ'])):
                        if p < len(ping_bytes):
                            data['XYZ'][p]['bytes_from_last_ping'] = ping_bytes[p]
                            bytes_list.append(ping_bytes[p])
                        else:
                            data['XYZ'][p]['bytes_from_last_ping'] = 0
                            bytes_list.append(0)
                    # Update the bytes field with the recalculated values
                    data['bytes'] = bytes_list
                elif 'XYZ' in data:
                    # Fallback: ensure bytes_from_last_ping field is present
                    bytes_list = []
                    for p in range(len(data['XYZ'])):
                        if 'bytes_from_last_ping' not in data['XYZ'][p]:
                            data['XYZ'][p]['bytes_from_last_ping'] = 0
                        bytes_list.append(data['XYZ'][p].get('bytes_from_last_ping', 0))
                    # If bytes field is missing or all zero, use per-ping bytes from XYZ.
                    if 'bytes' not in data or not isinstance(data.get('bytes'), list) or \
                            len(data.get('bytes', [])) != len(bytes_list) or \
                            all([b == 0 for b in data.get('bytes', [])]):
                        data['bytes'] = bytes_list
                
                # Ensure required plotting fields are present
                # The plotting functions expect y_port, y_stbd, z_port, z_stbd fields
                # These are normally created during sortDetectionsCoverage
                if 'y_port' not in data and 'x_port' in data:
                    # Convert old format (x_port/x_stbd) to new format (y_port/y_stbd)
                    data['y_port'] = data['x_port']
                    data['y_stbd'] = data['x_stbd']
                elif 'y_port' not in data:
                    # Create empty lists if neither format is present
                    data['y_port'] = []
                    data['y_stbd'] = []
                
                if 'z_port' not in data:
                    data['z_port'] = []
                if 'z_stbd' not in data:
                    data['z_stbd'] = []
                
                # Process the data through sortDetectionsCoverage to extract all necessary information
                # This ensures swath_mode, ping_mode, pulse_form, frequency, etc. are properly extracted
                try:
                    # sortDetectionsCoverage expects a list of file data, so wrap our single file in a list
                    file_data_list = [data]
                    processed_data = sortDetectionsCoverage(self, file_data_list, print_updates=False, params_only=False)
                    
                    # Update the data with processed information
                    for key in processed_data:
                        if key not in data:
                            data[key] = processed_data[key]
                        elif isinstance(processed_data[key], list) and len(processed_data[key]) > 0:
                            # Replace empty lists with processed data
                            if not data[key] or (isinstance(data[key], list) and len(data[key]) == 0):
                                data[key] = processed_data[key]
                    
                    if hasattr(self, 'log_info'):
                        self.log_info(f"Successfully processed {os.path.basename(source_file)} through sortDetectionsCoverage")
                    else:
                        update_log(self, f"ℹ Successfully processed {os.path.basename(source_file)} through sortDetectionsCoverage")
                        
                except Exception as e:
                    if hasattr(self, 'log_warning'):
                        self.log_warning(f"Failed to process {os.path.basename(source_file)} through sortDetectionsCoverage: {str(e)}")
                    else:
                        update_log(self, f"⚠ Warning: Failed to process {os.path.basename(source_file)} through sortDetectionsCoverage: {str(e)}")
                
                # Ensure other required fields are present
                required_fields = ['bs_port', 'bs_stbd', 'fname', 'ping_mode', 'pulse_form', 'swath_mode', 'frequency']
                for field in required_fields:
                    if field not in data:
                        data[field] = []
                
                # Create optimized data structure with only essential plotting fields
                optimized_data = {}
                
                # Copy essential fields for plotting
                essential_fields = [
                    'fname', 'model', 'datetime', 'date', 'time', 'sn',
                    'y_port', 'y_stbd', 'z_port', 'z_stbd', 
                    'bs_port', 'bs_stbd', 'rx_angle_port', 'rx_angle_stbd',
                    'swath_angle_port', 'swath_angle_stbd',
                    'ping_mode', 'pulse_form', 'swath_mode', 'frequency',
                    'max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m',
                    'tx_x_m', 'tx_y_m', 'tx_z_m', 'tx_r_deg', 'tx_p_deg', 'tx_h_deg',
                    'rx_x_m', 'rx_y_m', 'rx_z_m', 'rx_r_deg', 'rx_p_deg', 'rx_h_deg',
                    'aps_num', 'aps_x_m', 'aps_y_m', 'aps_z_m', 'wl_z_m',
                    'bytes', 'fsize', 'fsize_wc'
                ]
                
                for field in essential_fields:
                    if field in data:
                        optimized_data[field] = data[field]
                
                # Add minimal XYZ data with only essential fields
                if 'XYZ' in data:
                    optimized_data['XYZ'] = []
                    for xyz_entry in data['XYZ']:
                        minimal_xyz = {
                            'bytes_from_last_ping': xyz_entry.get('bytes_from_last_ping', 0),
                            'z_reRefPoint_m': xyz_entry.get('z_reRefPoint_m', []),
                            'y_reRefPoint_m': xyz_entry.get('y_reRefPoint_m', []),
                            'x_reRefPoint_m': xyz_entry.get('x_reRefPoint_m', []),
                            'deltaLatitude_deg': xyz_entry.get('deltaLatitude_deg', []),
                            'deltaLongitude_deg': xyz_entry.get('deltaLongitude_deg', []),
                            'detectionType': xyz_entry.get('detectionType', []),
                            'detectionMethod': xyz_entry.get('detectionMethod', []),
                            'reflectivity1_dB': xyz_entry.get('reflectivity1_dB', []),
                            'reflectivity2_dB': xyz_entry.get('reflectivity2_dB', []),
                            'beamAngleReRx_deg': xyz_entry.get('beamAngleReRx_deg', []),
                            'PING_MODE': xyz_entry.get('PING_MODE', 'NA'),
                            'PULSE_FORM': xyz_entry.get('PULSE_FORM', 'NA'),
                            'FREQUENCY': xyz_entry.get('FREQUENCY', 'NA')
                        }
                        optimized_data['XYZ'].append(minimal_xyz)
                
                # Add start_byte field needed for data rate calculation
                if 'start_byte' in data:
                    optimized_data['start_byte'] = data['start_byte']
                
                # Add minimal ping info
                if 'pingInfo' in data:
                    optimized_data['pingInfo'] = {
                        'latitude_deg': data['pingInfo'].get('latitude_deg', []),
                        'longitude_deg': data['pingInfo'].get('longitude_deg', []),
                        'z_waterLevelReRefPoint_m': data['pingInfo'].get('z_waterLevelReRefPoint_m', []),
                        'headingVessel_deg': data['pingInfo'].get('headingVessel_deg', []),
                        'pingRate_Hz': data['pingInfo'].get('pingRate_Hz', [])
                    }
                
                # Add essential RTP data required by interpretMode function
                if 'RTP' in data:
                    optimized_data['RTP'] = []
                    for rtp_entry in data['RTP']:
                        minimal_rtp = {
                            'depthMode': rtp_entry.get('depthMode'),
                            'pulseForm': rtp_entry.get('pulseForm')
                        }
                        optimized_data['RTP'].append(minimal_rtp)
                
                # Add IOP data required for swath mode extraction
                if 'IOP' in data:
                    optimized_data['IOP'] = {
                        'header': data['IOP'].get('header', []),
                        'runtime_txt': data['IOP'].get('runtime_txt', [])
                    }
                
                # Add cmnPart data for swathsPerPing extraction (KMALL files)
                if 'cmnPart' in data:
                    optimized_data['cmnPart'] = data['cmnPart']
                
                # Add RTP data for swathsPerPing extraction (alternative source)
                if 'RTP' in data:
                    optimized_data['RTP'] = data['RTP']
                
                # Add MRZ data which contains swathsPerPing in pingInfo
                if 'MRZ' in data:
                    optimized_data['MRZ'] = data['MRZ']
                
                # Add essential HDR data required by interpretMode function
                if 'HDR' in data:
                    optimized_data['HDR'] = []
                    for hdr_entry in data['HDR']:
                        minimal_hdr = {
                            'echoSounderID': hdr_entry.get('echoSounderID', 'NA'),
                            'dgdatetime': hdr_entry.get('dgdatetime', UNKNOWN_PING_TIME)
                        }
                        optimized_data['HDR'].append(minimal_hdr)
                
                # Add essential IP data required by sortDetectionsCoverage
                if 'IP' in data:
                    optimized_data['IP'] = {
                        'install_txt': data['IP'].get('install_txt', ['SN=0,SWLZ=0,TRAI_TX1X=0;Y=0;Z=0;R=0;P=0;H=0,TRAI_RX1X=0;Y=0;Z=0;R=0;P=0;H=0'])
                    }
                
                # Add essential IOP data required by sortDetectionsCoverage
                if 'IOP' in data:
                    optimized_data['IOP'] = {
                        'header': data['IOP'].get('header', []),
                        'runtime_txt': data['IOP'].get('runtime_txt', [])
                    }
                
                # Check if compression is enabled
                use_compression = True  # Default to True
                if hasattr(self, 'swath_pkl_compression_chk'):
                    use_compression = self.swath_pkl_compression_chk.isChecked()
                
                # Add metadata for validation
                optimized_data['_pickle_metadata'] = {
                    'source_file': source_file,
                    'source_mtime': os.path.getmtime(source_file),
                    'conversion_time': datetime.datetime.now().isoformat(),
                    'version': '2.1',
                    'optimized': True,
                    'compressed': use_compression
                }
                
                # Save optimized data as pickle file (compressed or uncompressed)
                if use_compression:
                    import gzip
                    with gzip.open(pickle_filename, 'wb', compresslevel=6) as f:
                        pickle.dump(optimized_data, f, protocol=pickle.HIGHEST_PROTOCOL)
                else:
                    with open(pickle_filename, 'wb') as f:
                        pickle.dump(optimized_data, f, protocol=pickle.HIGHEST_PROTOCOL)
                
                parse_time = process_time() - start_time
                
                # Calculate size savings
                source_size = os.path.getsize(source_file)
                pickle_size = os.path.getsize(pickle_filename)
                size_saved = source_size - pickle_size
                total_size_saved += size_saved
                
                converted_count += 1
                if source_file.lower().endswith('.kmall'):
                    remove_kmall_index_cache(source_file)
                
                if hasattr(self, 'log_success'):
                    self.log_success(f"Converted {os.path.basename(source_file)} in {parse_time:.2f}s "
                                   f"({source_size/(1024*1024):.1f}MB → {pickle_size/(1024*1024):.1f}MB)")
                else:
                    update_log(self, f"✓ Converted {os.path.basename(source_file)} in {parse_time:.2f}s "
                                   f"({source_size/(1024*1024):.1f}MB → {pickle_size/(1024*1024):.1f}MB)")
                
            except Exception as e:
                if source_file.lower().endswith('.kmall'):
                    remove_kmall_index_cache(source_file)
                failed_count += 1
                if hasattr(self, 'log_error'):
                    self.log_error(f"Failed to convert {os.path.basename(source_file)}", e)
                else:
                    update_log(self, f"*** ERROR: Failed to convert {os.path.basename(source_file)}: {str(e)} ***")
        
        progress_dialog.setValue(len(source_files))

        # Show completion summary
        summary = f"Conversion complete!\n\n"
        summary += f"Converted: {converted_count} files\n"
        summary += f"Skipped: {skipped_count} files (already up-to-date)\n"
        summary += f"Failed: {failed_count} files\n"
        
        if total_size_saved > 0:
            summary += f"\nTotal space saved: {total_size_saved/(1024*1024):.1f} MB"
        elif total_size_saved < 0:
            summary += f"\nTotal space used: {abs(total_size_saved)/(1024*1024):.1f} MB"
        
        summary += f"\n\nPickle files saved to: {output_dir}"
        
        QMessageBox.information(self, "Conversion Complete", summary)
        
        # End operation logging
        if hasattr(self, 'end_operation_log'):
            self.end_operation_log("Pickle File Conversion", 
                                  f"{converted_count} converted, {skipped_count} skipped, {failed_count} failed")
        else:
            update_log(self, f"=== COMPLETED: Pickle File Conversion - {converted_count} converted, {skipped_count} skipped, {failed_count} failed ===")
        
        # Update session config with last pickle directory
        update_last_directory("last_pickle_dir", output_dir)
        
        # Reset calc coverage button to normal state since source files are now converted to pickle
        if hasattr(self, 'calc_coverage_btn'):
            self.calc_coverage_btn.setStyleSheet("")  # Reset to default style
        
        # Automatically load and plot the newly created pickle files
        # Also try to load any existing pickle files in the output directory
        if converted_count > 0 or os.path.exists(output_dir):
            if hasattr(self, 'log_info'):
                self.log_info("Automatically loading pickle files...")
            else:
                update_log(self, "ℹ Automatically loading pickle files...")
            
            # Get list of newly created pickle files
            new_pickle_files = []
            for source_file in source_files:
                if source_file.endswith(('.all', '.kmall')):
                    pickle_filename = os.path.splitext(source_file)[0] + '.pkl'
                    if os.path.exists(pickle_filename):
                        new_pickle_files.append(pickle_filename)
            
            # Also get any existing pickle files in the output directory
            existing_pickle_files = []
            if os.path.exists(output_dir):
                for file in os.listdir(output_dir):
                    if file.endswith('.pkl'):
                        existing_pickle_files.append(os.path.join(output_dir, file))
            
            # Combine lists, avoiding duplicates
            all_pickle_files = list(set(new_pickle_files + existing_pickle_files))
            
            # Load the pickle files as swath data
            if all_pickle_files:
                try:
                    # Use the existing load_swath_pkl method by simulating the file dialog
                    # Store the pickle files for manual loading
                    if hasattr(self, 'log_info'):
                        self.log_info(f"ℹ Automatically loading {len(all_pickle_files)} pickle files...")
                    else:
                        update_log(self, f"ℹ Automatically loading {len(all_pickle_files)} pickle files...")
                    
                    # For now, just log that the files are ready for manual loading
                    # The user can use the "Load Swath PKL" button to load them
                    if hasattr(self, 'log_info'):
                        self.log_info(f"ℹ Pickle files created successfully. Use 'Load Swath PKL' button to load them.")
                    else:
                        update_log(self, f"ℹ Pickle files created successfully. Use 'Load Swath PKL' button to load them.")
                        
                except Exception as e:
                    if hasattr(self, 'log_error'):
                        self.log_error("Failed to auto-load pickle files", e)
                    else:
                        update_log(self, f"*** ERROR: Failed to auto-load pickle files: {str(e)} ***")
        
    except Exception as e:
        if hasattr(self, 'log_error'):
            self.log_error("Pickle conversion failed", e)
        else:
            update_log(self, f"*** ERROR: Pickle conversion failed: {str(e)} ***")
        
        # Even if conversion fails, try to load existing pickle files
        if os.path.exists(output_dir):
            if hasattr(self, 'log_info'):
                self.log_info("Conversion failed, but trying to load existing pickle files...")
            else:
                update_log(self, "ℹ Conversion failed, but trying to load existing pickle files...")
            
            try:
                # Get existing pickle files in the output directory
                existing_pickle_files = []
                for file in os.listdir(output_dir):
                    if file.endswith('.pkl'):
                        existing_pickle_files.append(os.path.join(output_dir, file))
                
                if existing_pickle_files:
                    # Log that existing pickle files are available
                    if hasattr(self, 'log_info'):
                        self.log_info(f"ℹ Found {len(existing_pickle_files)} existing pickle files. Use 'Load Swath PKL' button to load them.")
                    else:
                        update_log(self, f"ℹ Found {len(existing_pickle_files)} existing pickle files. Use 'Load Swath PKL' button to load them.")
            except Exception as load_error:
                if hasattr(self, 'log_error'):
                    self.log_error("Failed to load existing pickle files", load_error)
                else:
                    update_log(self, f"*** ERROR: Failed to load existing pickle files: {str(load_error)} ***")
        
        QMessageBox.critical(self, "Conversion Error", f"An error occurred during conversion:\n{str(e)}")
    
    finally:
        progress_dialog.close()


def _load_pickle_files_as_swath(self, pickle_files):
    """Helper method to load pickle files as swath data"""
    try:
        # Initialize detection dictionary if it doesn't exist
        if not hasattr(self, 'det') or not self.det:
            self.det = {}
        
        # Initialize data_new if it doesn't exist
        if not hasattr(self, 'data_new'):
            self.data_new = {}
        
        # Initialize filenames if it doesn't exist
        if not hasattr(self, 'filenames') or not self.filenames:
            self.filenames = []
        
        # Initialize other required variables
        if not hasattr(self, 'fnames_scanned_params'):
            self.fnames_scanned_params = []
        if not hasattr(self, 'fnames_plotted_cov'):
            self.fnames_plotted_cov = []
        if not hasattr(self, 'print_updates'):
            self.print_updates = True
        
        # Process each pickle file
        for pickle_file in pickle_files:
            filename = os.path.basename(pickle_file)
            
            try:
                # Load pickle file
                data, status = self.load_pickle_file(pickle_file)
                data = recover_ping_bytes_from_pickle_data(data)
                
                # Add fsize_wc field if missing (required by sortDetectionsCoverage)
                if 'fsize_wc' not in data:
                    data['fsize_wc'] = np.nan
                
                # Ensure bytes_from_last_ping field is present in XYZ data
                if 'XYZ' in data:
                    bytes_list = []
                    for p in range(len(data['XYZ'])):
                        if 'bytes_from_last_ping' not in data['XYZ'][p]:
                            # Add a default value (0) if not present
                            data['XYZ'][p]['bytes_from_last_ping'] = 0
                        bytes_list.append(data['XYZ'][p].get('bytes_from_last_ping', 0))
                    if 'bytes' not in data or not isinstance(data.get('bytes'), list) or \
                            len(data.get('bytes', [])) != len(bytes_list) or \
                            all([b == 0 for b in data.get('bytes', [])]):
                        data['bytes'] = bytes_list
                
                # Ensure required plotting fields are present
                # The plotting functions expect y_port, y_stbd, z_port, z_stbd fields
                # These are normally created during sortDetectionsCoverage
                if 'y_port' not in data and 'x_port' in data:
                    # Convert old format (x_port/x_stbd) to new format (y_port/y_stbd)
                    data['y_port'] = data['x_port']
                    data['y_stbd'] = data['x_stbd']
                elif 'y_port' not in data:
                    # Create empty lists if neither format is present
                    data['y_port'] = []
                    data['y_stbd'] = []
                
                if 'z_port' not in data:
                    data['z_port'] = []
                if 'z_stbd' not in data:
                    data['z_stbd'] = []
                
                # Ensure other required fields are present
                required_fields = ['bs_port', 'bs_stbd', 'fname', 'ping_mode', 'pulse_form', 'swath_mode', 'frequency']
                for field in required_fields:
                    if field not in data:
                        data[field] = []
                
                fill_missing_swath_pkl_fields(self, data, pickle_file)
                
                # Add to data_new and filenames
                self.data_new[filename] = data
                self.filenames.append(pickle_file)
                
                if hasattr(self, 'log_success'):
                    self.log_success(f"Loaded {filename}")
                else:
                    update_log(self, f"✓ Loaded {filename}")
                    
            except Exception as e:
                if hasattr(self, 'log_error'):
                    self.log_error(f"Failed to load {filename}", e)
                else:
                    update_log(self, f"*** ERROR: Failed to load {filename}: {str(e)} ***")
        
        # Process the loaded data and plot
        if self.data_new:
            # Sort detections and plot
            det_new = sortDetectionsCoverage(
                self, self.data_new, print_updates=self.print_updates, params_only=False)
            _install_coverage_det(self, det_new)
            
            # Update fnames_plotted_cov
            self.fnames_plotted_cov.extend([os.path.basename(f) for f in pickle_files])
            
            # Refresh the plot
            refresh_plot(self, call_source='auto_load_pickle')
            
            if hasattr(self, 'log_success'):
                self.log_success(f"Automatically plotted {len(pickle_files)} pickle files")
            else:
                update_log(self, f"✓ Automatically plotted {len(pickle_files)} pickle files")
        
    except Exception as e:
        if hasattr(self, 'log_error'):
            self.log_error("Failed to load pickle files", e)
        else:
            update_log(self, f"*** ERROR: Failed to load pickle files: {str(e)} ***")


def apply_swath_pkl_decimation(self, data):
    """Apply decimation to swath PKL data based on user settings"""
    import numpy as np
    
    # Get decimation settings from UI
    max_points = float(self.swath_pkl_max_tb.text()) if hasattr(self, 'swath_pkl_max_tb') else float('inf')
    dec_factor = float(self.swath_pkl_dec_tb.text()) if hasattr(self, 'swath_pkl_dec_tb') else 1.0
    
    # If no decimation is requested, return data as-is
    if max_points == float('inf') and dec_factor == 1.0:
        return data
    
    # Calculate total points in the dataset
    total_points = 0
    if 'XYZ' in data:
        for p in range(len(data['XYZ'])):
            if 'y_port' in data['XYZ'][p]:
                total_points += len(data['XYZ'][p]['y_port'])
            if 'y_stbd' in data['XYZ'][p]:
                total_points += len(data['XYZ'][p]['y_stbd'])
    
    # Determine the effective decimation factor
    effective_dec_factor = dec_factor
    
    # If max_points is set and would result in more aggressive decimation
    if max_points < float('inf') and total_points > max_points:
        required_dec_factor = total_points / max_points
        effective_dec_factor = max(effective_dec_factor, required_dec_factor)
    
    # If no decimation needed, return data as-is
    if effective_dec_factor <= 1.0:
        return data
    
    # Apply decimation to all data arrays
    if 'XYZ' in data:
        for p in range(len(data['XYZ'])):
            # Decimate port side data
            if 'y_port' in data['XYZ'][p] and len(data['XYZ'][p]['y_port']) > 0:
                indices = np.arange(0, len(data['XYZ'][p]['y_port']), effective_dec_factor, dtype=int)
                data['XYZ'][p]['y_port'] = [data['XYZ'][p]['y_port'][i] for i in indices]
                if 'z_port' in data['XYZ'][p]:
                    data['XYZ'][p]['z_port'] = [data['XYZ'][p]['z_port'][i] for i in indices]
                if 'bs_port' in data['XYZ'][p]:
                    data['XYZ'][p]['bs_port'] = [data['XYZ'][p]['bs_port'][i] for i in indices]
            
            # Decimate starboard side data
            if 'y_stbd' in data['XYZ'][p] and len(data['XYZ'][p]['y_stbd']) > 0:
                indices = np.arange(0, len(data['XYZ'][p]['y_stbd']), effective_dec_factor, dtype=int)
                data['XYZ'][p]['y_stbd'] = [data['XYZ'][p]['y_stbd'][i] for i in indices]
                if 'z_stbd' in data['XYZ'][p]:
                    data['XYZ'][p]['z_stbd'] = [data['XYZ'][p]['z_stbd'][i] for i in indices]
                if 'bs_stbd' in data['XYZ'][p]:
                    data['XYZ'][p]['bs_stbd'] = [data['XYZ'][p]['bs_stbd'][i] for i in indices]
    
    # Log the decimation applied
    if hasattr(self, 'log_info'):
        self.log_info(f"Applied decimation factor {effective_dec_factor:.2f} to reduce memory usage")
    elif hasattr(self, 'update_log'):
        self.update_log(f"Applied decimation factor {effective_dec_factor:.2f} to reduce memory usage", 'blue')
    
    return data


def load_pickle_file(self, pickle_file):
    """Load a pickle file and validate its contents"""
    import pickle
    import os
    import gzip
    
    try:
        # Try to load as compressed pickle file first
        try:
            with gzip.open(pickle_file, 'rb') as f:
                data = pickle.load(f)
            compression_info = " (compressed)"
        except (OSError, gzip.BadGzipFile):
            # If gzip fails, try as regular pickle file
            with open(pickle_file, 'rb') as f:
                data = pickle.load(f)
            compression_info = " (uncompressed)"
        
        # Validate pickle file
        if '_pickle_metadata' not in data:
            # Old format pickle file without metadata
            return data, f"Legacy pickle file{compression_info} (no metadata)"
        
        metadata = data['_pickle_metadata']
        source_file = metadata.get('source_file', 'Unknown')
        version = metadata.get('version', '1.0')
        is_compressed = metadata.get('compressed', False)
        
        # Check if source file still exists and is newer
        if os.path.exists(source_file):
            source_mtime = os.path.getmtime(source_file)
            pickle_mtime = metadata.get('source_mtime', 0)
            
            if source_mtime > pickle_mtime:
                return data, f"Warning: Source file is newer than pickle file{compression_info}"
        
        compression_status = "compressed" if is_compressed else "uncompressed"
        return data, f"Valid pickle file v{version} ({compression_status})"
        
    except Exception as e:
        raise Exception(f"Failed to load pickle file: {str(e)}")


def swath_pkl_source_name(data, default=''):
    """Source filename of Swath PKL data, as sortDetectionsCoverage stores it in det['fname']."""
    fname = data.get('fname') if isinstance(data, dict) else None
    return (fname if isinstance(fname, str) and fname else default).rsplit('/')[-1]


def loaded_swath_sources(self):
    """Source filenames whose soundings are in self.det (excluding parameter-only scans)."""
    scanned_only = set(getattr(self, 'fnames_scanned_params', None) or []) - \
        set(getattr(self, 'fnames_plotted_cov', None) or [])
    return set((getattr(self, 'det', None) or {}).get('fname') or []) - scanned_only


def swath_pkl_loaded_sources(self):
    """Source filenames whose plotted soundings came from a Swath PKL."""
    return set(getattr(self, 'swath_pkl_sources', {}).values()) & loaded_swath_sources(self)


def list_swath_pkl_file(self, pickle_file):
    """Add a Swath PKL to the source list unless that path is already listed."""
    if pickle_file in self.original_swath_pkl_paths.values():
        return
    show_path = self.show_swath_pkl_path_chk.isChecked()
    self.swath_pkl_file_list.addItem(pickle_file if show_path else os.path.basename(pickle_file))
    self.original_swath_pkl_paths[self.swath_pkl_file_list.count() - 1] = pickle_file


# Placeholder for pings with no stored time (also used for GSF)
UNKNOWN_PING_TIME = datetime.datetime(1, 1, 1)


def fill_missing_swath_pkl_fields(self, data, pickle_file):
    """Add the fields that sorting needs but an older KMALL Swath PKL lacks, without inventing values.

    Modes, frequency, and runtime limits come out as 'NA'; missing backscatter and beam angles come out as NaN.
    """
    if not str(data.get('fname', '')).lower().endswith('.kmall') or 'XYZ' not in data:
        return data
    pings = data['XYZ']
    data.setdefault('fsize', os.path.getsize(pickle_file))
    data.setdefault('fsize_wc', np.nan)
    missing = []

    for xyz in pings:
        xyz.setdefault('bytes_from_last_ping', 0)
        if 'detectionType' not in xyz:  # no flags stored; treat the soundings that were kept as valid
            xyz['detectionType'] = [0] * len(xyz.get('z_reRefPoint_m', []))

    rtp = data['RTP'] = list(data.get('RTP') or [])
    rtp.extend({} for _ in range(len(pings) - len(rtp)))
    if any(r.get('depthMode') is None and x.get('PING_MODE', 0) in (0, 'NA') for r, x in zip(rtp, pings)):
        missing.append('depth mode')
    if any(r.get('pulseForm') is None and x.get('PULSE_FORM', 0) in (0, 'NA') for r, x in zip(rtp, pings)):
        missing.append('pulse form')

    hdr = data['HDR'] = list(data.get('HDR') or [])
    hdr.extend({} for _ in range(len(pings) - len(hdr)))
    if any('echoSounderID' not in h for h in hdr):
        missing.append('model')
    iop = data['IOP'] = dict(data.get('IOP') or {})
    iop.setdefault('header', [])
    if not iop.setdefault('runtime_txt', []):
        missing.append('runtime parameters')

    unknown_time = UNKNOWN_PING_TIME
    if any('dgdatetime' not in h for h in hdr):
        missing.append('ping times')
        # stored times may be UTC-aware, and aware and naive times cannot be compared
        stored = [h['dgdatetime'] for h in [*hdr, *iop['header']] if 'dgdatetime' in h]
        unknown_time = UNKNOWN_PING_TIME.replace(tzinfo=stored[0].tzinfo if stored else None)
        if len(set(iop['runtime_txt'])) > 1:  # settings changed during the file; cannot tell which apply to each ping
            iop['runtime_txt'] = []
    for h in hdr:
        h.setdefault('echoSounderID', 'NA')
        h.setdefault('dgdatetime', unknown_time)

    if missing:
        update_log(self, f"Warning: {os.path.basename(pickle_file)} does not include {', '.join(missing)}; "
                         "settings that depend on these are shown as NA. Re-converting the source file may fix this.")
    return data


def recover_ping_bytes_from_pickle_data(data):
    """Recover per-ping byte deltas from PKL content when possible."""
    if not isinstance(data, dict) or 'XYZ' not in data or not isinstance(data['XYZ'], list):
        return data

    xyz_list = data['XYZ']
    if len(xyz_list) == 0:
        return data

    def _normalize_pair_duplicated_bytes(byte_series):
        # Some PKLs store ping-byte deltas duplicated per swath pair (a,a,b,b,...).
        # Convert to (a,0,b,0,...) so ping-cycle aggregation matches raw parsing.
        if not isinstance(byte_series, list) or len(byte_series) < 4 or len(byte_series) % 2 != 0:
            return byte_series
        try:
            b = [float(x) if x is not None else 0.0 for x in byte_series]
        except Exception:
            return byte_series

        pair_matches = 0
        pair_count = len(b) // 2
        for i in range(pair_count):
            if b[2 * i] == b[2 * i + 1]:
                pair_matches += 1

        # Apply only when duplication pattern is dominant.
        if pair_count > 0 and (pair_matches / pair_count) >= 0.8:
            corrected = []
            for i in range(pair_count):
                corrected.append(b[2 * i])  # keep first swath byte delta
                corrected.append(0.0)       # second swath represented as 0 for cycle aggregation
            return corrected
        return b

    # Preferred: reconstruct from start_byte offsets if available. This generally best
    # matches raw parsing behavior and avoids duplicated byte-series artifacts.
    start_byte = data.get('start_byte')
    if isinstance(start_byte, np.ndarray):
        start_byte = start_byte.tolist()
    if isinstance(start_byte, list) and len(start_byte) >= len(xyz_list):
        try:
            start_bytes = np.asarray(start_byte[:len(xyz_list)], dtype=float)
            ping_bytes = [0.0] + np.diff(start_bytes).tolist()
            ping_bytes = [max(0.0, b) for b in ping_bytes]
            if any(b > 0 for b in ping_bytes):
                ping_bytes = _normalize_pair_duplicated_bytes(ping_bytes)
                for i in range(len(xyz_list)):
                    xyz_list[i]['bytes_from_last_ping'] = ping_bytes[i]
                data['bytes'] = ping_bytes
                return data
        except Exception:
            pass

    # If start_byte is unavailable/unusable, use top-level bytes (if valid).
    top_bytes = data.get('bytes', [])
    if isinstance(top_bytes, np.ndarray):
        top_bytes = top_bytes.tolist()
    if isinstance(top_bytes, list) and len(top_bytes) == len(xyz_list):
        try:
            top_bytes_num = [float(b) if b is not None else 0.0 for b in top_bytes]
            if any(b > 0 for b in top_bytes_num):
                top_bytes_num = _normalize_pair_duplicated_bytes(top_bytes_num)
                for i in range(len(xyz_list)):
                    xyz_list[i]['bytes_from_last_ping'] = top_bytes_num[i]
                data['bytes'] = top_bytes_num
                return data
        except Exception:
            pass

    # Fallback: build bytes list from existing per-ping XYZ entries.
    xyz_bytes = [entry.get('bytes_from_last_ping', 0) for entry in xyz_list]
    xyz_bytes = _normalize_pair_duplicated_bytes(xyz_bytes)
    if 'bytes' not in data or not isinstance(data.get('bytes'), list) or len(data.get('bytes', [])) != len(xyz_bytes) or \
            all([b == 0 for b in data.get('bytes', [])]):
        data['bytes'] = xyz_bytes

    return data


def load_swath_pkl(self):
    """Load pickle files as swath data (not archive data)"""
    # Debug logging to see when this function is being called
    print("*** DEBUG: load_swath_pkl called from CORRECT library file ***")
    print("DEBUG: load_swath_pkl called from library")
    import traceback
    print("DEBUG: Full call stack:")
    for line in traceback.format_stack():
        print(f"  {line.strip()}")
    
    if hasattr(self, 'update_log'):
        self.update_log("*** DEBUG: load_swath_pkl called from CORRECT library file ***", 'red')
        self.update_log("DEBUG: load_swath_pkl called from library", 'blue')
        self.update_log(f"DEBUG: Full call stack:", 'blue')
        for line in traceback.format_stack():
            self.update_log(f"  {line.strip()}", 'blue')
    
    from PyQt6.QtWidgets import QFileDialog, QMessageBox
    import os
    import datetime
    
    # Load last used pickle directory
    config = load_session_config()
    default_dir = config.get('last_pickle_dir', os.getcwd())
    
    # Open file dialog for pickle files
    file_dialog = QFileDialog()
    file_dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
    file_dialog.setNameFilter("Pickle files (*.pkl)")
    file_dialog.setDirectory(default_dir)
    
    if file_dialog.exec() == QFileDialog.DialogCode.Accepted:
        pickle_files = file_dialog.selectedFiles()
        
        if not pickle_files:
            return
        
        # Update last used directory
        update_last_directory('last_pickle_dir', os.path.dirname(pickle_files[0]))
        
        # Start operation logging
        if hasattr(self, 'start_operation_log'):
            self.start_operation_log("Loading Swath Pickle Files")
        else:
            update_log(self, "=== STARTING: Loading Swath Pickle Files ===")
        
        try:
            # Initialize detection dictionary if it doesn't exist
            if not hasattr(self, 'det') or not self.det:
                self.det = {}
            
            # Initialize data_new if it doesn't exist
            if not hasattr(self, 'data_new'):
                self.data_new = {}
            
            # Initialize filenames if it doesn't exist
            if not hasattr(self, 'filenames') or not self.filenames:
                self.filenames = []
            
            # Initialize other required variables
            if not hasattr(self, 'fnames_scanned_params'):
                self.fnames_scanned_params = []
            if not hasattr(self, 'fnames_plotted_cov'):
                self.fnames_plotted_cov = []
            if not hasattr(self, 'print_updates'):
                self.print_updates = True
            
            # Only this batch is processed below; reprocessing data_new would count earlier files again
            batch = {}
            batch_sources = {}
            loaded_sources = loaded_swath_sources(self)

            # Process each pickle file
            successful_files = 0
            total_files = len(pickle_files)
            open_processing_progress_dialog(
                self,
                "Loading Swath PKL",
                "Loading Swath PKL files...",
                total_files
            )

            for i, pickle_file in enumerate(pickle_files):
                filename = os.path.basename(pickle_file)
                
                if update_processing_progress(
                    self,
                    i,
                    f"Current file [{i + 1}/{total_files}]: {filename}"
                ):
                    update_log(self, 'Loading cancelled by user.')
                    break

                if hasattr(self, 'log_progress'):
                    self.log_progress(i + 1, total_files, f"Loading pickle files")
                else:
                    update_log(self, f"Processing file {i+1}/{total_files}: {filename}")
                
                try:
                    # Load pickle file
                    data, status = load_pickle_file(self, pickle_file)
                    source_name = swath_pkl_source_name(data, filename)
                    if source_name in loaded_sources:
                        update_log(self, f"Skipped {filename}: soundings from {source_name} are already loaded")
                        continue
                    data = recover_ping_bytes_from_pickle_data(data)
                    
                    # Apply decimation if enabled
                    if hasattr(self, 'swath_pkl_dec_gb') and self.swath_pkl_dec_gb.isChecked():
                        data = apply_swath_pkl_decimation(self, data)
                    
                    # Add to file list
                    if not hasattr(self, 'filenames'):
                        self.filenames = []
                    
                    # Add pickle file to filenames list
                    self.filenames.append(pickle_file)
                    
                    # Add to swath PKL file list widget
                    list_swath_pkl_file(self, pickle_file)
                    
                    # Process the data as swath data (not archive)
                    if hasattr(self, 'data_new'):
                        batch[len(batch)] = data
                        batch_sources[pickle_file] = source_name
                        loaded_sources.add(source_name)
                        
                        # Add file size information
                        if 'fsize' not in data:
                            data['fsize'] = os.path.getsize(pickle_file)
                        
                        # Add fsize_wc field if missing (required by sortDetectionsCoverage)
                        if 'fsize_wc' not in data:
                            data['fsize_wc'] = np.nan
                        
                        # Ensure bytes_from_last_ping field is present in XYZ data
                        if 'XYZ' in data:
                            bytes_list = []
                            for p in range(len(data['XYZ'])):
                                if 'bytes_from_last_ping' not in data['XYZ'][p]:
                                    # Add a default value (0) if not present
                                    data['XYZ'][p]['bytes_from_last_ping'] = 0
                                bytes_list.append(data['XYZ'][p].get('bytes_from_last_ping', 0))
                            if 'bytes' not in data or not isinstance(data.get('bytes'), list) or \
                                    len(data.get('bytes', [])) != len(bytes_list) or \
                                    all([b == 0 for b in data.get('bytes', [])]):
                                data['bytes'] = bytes_list
                        
                        # Ensure required plotting fields are present
                        # The plotting functions expect y_port, y_stbd, z_port, z_stbd fields
                        if 'y_port' not in data and 'x_port' in data:
                            # Convert old format (x_port/x_stbd) to new format (y_port/y_stbd)
                            data['y_port'] = data['x_port']
                            data['y_stbd'] = data['x_stbd']
                        elif 'y_port' not in data:
                            # Create empty lists if neither format is present
                            data['y_port'] = []
                            data['y_stbd'] = []
                        
                        if 'z_port' not in data:
                            data['z_port'] = []
                        if 'z_stbd' not in data:
                            data['z_stbd'] = []
                        
                        # Ensure other required fields are present
                        required_fields = ['bs_port', 'bs_stbd', 'fname', 'ping_mode', 'pulse_form', 'swath_mode', 'frequency']
                        for field in required_fields:
                            if field not in data:
                                data[field] = []
                        
                        fill_missing_swath_pkl_fields(self, data, pickle_file)
                        
                        successful_files += 1
                        
                        if hasattr(self, 'log_success'):
                            self.log_success(f"Loaded swath pickle: {filename} ({status})")
                        else:
                            update_log(self, f"✓ Loaded swath pickle: {filename} ({status})")
                    
                except Exception as e:
                    if hasattr(self, 'log_error'):
                        self.log_error(f"Failed to load {filename}", e)
                    else:
                        update_log(self, f"*** ERROR: Failed to load {filename}: {str(e)} ***")
            
            update_processing_progress(self, total_files, "Finished loading Swath PKL files")

            # Process the loaded data
            if successful_files > 0:
                # Interpret modes and sort detections
                if batch:
                    update_log(self, f"Processing {len(batch)} loaded pickle files...")
                    
                    # Interpret modes
                    batch = interpretMode(self, batch, print_updates=self.print_updates)
                    
                    # Sort detections to extract swath mode and other required fields
                    update_log(self, "Extracting detection data and swath mode information...")
                    clear_lasso_exclusions(self)
                    
                    # Sort detections
                    det_new = sortDetectionsCoverage(
                        self, batch, print_updates=self.print_updates, params_only=False)
                    created = _install_coverage_det(self, det_new)
                    self.data_new = dict(enumerate([*(self.data_new or {}).values(), *batch.values()]))
                    self.swath_pkl_sources.update(batch_sources)
                    if created:
                        update_log(self, f"Created new detection dictionary with {len(self.det.get('fname', []))} soundings")
                    else:
                        update_log(self, "Appended new data to existing detection dictionary")
                    
                    # Update system information
                    update_log(self, "Updating system information from parsed data...")
                    update_system_info(self, self.det, force_update=True, fname_str_replace='_trimmed')
                    
                    # Enable swath data display
                    if hasattr(self, 'show_data_chk') and not self.show_data_chk.isChecked():
                        self.show_data_chk.setChecked(True)
                    
                    # Update button states
                    if hasattr(self, 'update_button_states'):
                        self.update_button_states()
                    
                    # Update Save All Plots button color
                    if hasattr(self, 'update_save_plots_button_color'):
                        self.update_save_plots_button_color()
                    
                    # Refresh plot
                    refresh_plot(self, print_time=True, call_source='load_swath_pkl')

            if successful_files > 0:
                success_msg = f"Successfully loaded {successful_files} pickle files as swath data"
                if hasattr(self, 'end_operation_log'):
                    self.end_operation_log("Loading Swath Pickle Files", f"{successful_files} files loaded")
                else:
                    update_log(self, f"=== COMPLETED: Loading Swath Pickle Files - {successful_files} files loaded ===")
            elif total_files > 0:
                update_log(self, "No pickle files were successfully loaded")
                
        except Exception as e:
            if hasattr(self, 'log_error'):
                self.log_error("Failed to load swath pickle files", e)
            else:
                update_log(self, f"*** ERROR: Failed to load swath pickle files: {str(e)} ***")
            
            if hasattr(self, 'end_operation_log'):
                self.end_operation_log("Loading Swath Pickle Files", "Failed")
        finally:
            close_processing_progress_dialog(self)
    
        if hasattr(self, 'swath_filenames') and pickle_file not in self.swath_filenames:
            self.swath_filenames.append(pickle_file)
            
