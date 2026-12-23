# -*- coding: utf-8 -*-
"""
Originally Created on Fri Feb 15 14:33:30 2019

@author: kjerram and pjohnson

Center for Coastal and Ocean Mapping (CCOM)/ Joint Hydrographic Center (JHC), University of New Hampshire

Multibeam Echosounder Assessment Toolkit: Swath Coverage Plotter

GUI for analyzing swath coverage from Kongsberg EM-series files (KMALL/ALL)
and, optionally, GSF via mbtoolkit. Raw files can be converted to compressed
Swath PKL or Archive PKL for faster reload.

Plot tabs: Depth, Backscatter, Depth Mode, Pulse Form, Swath Mode, Frequency,
Speed, Data Rate, Timing (when Extract Timing is enabled), Parameters, and
About This Program.

Right-panel Plot controls are grouped by task: Plot title, Data layers, Point
style, Color scale, Axis limits, Overlays, and Data Rate / Timing. Filter
controls include lasso exclude plus angle, depth, width, backscatter, speed,
and runtime-limit filters. The Trend tab calculates, digitizes, edits, and
exports a coverage trend (Gap Filler).

Key features:
- Fast KMALL coverage reads (outermost valid soundings; dual-head combined envelope)
- Optional Save Index sidecars and Extract Timing
- Analysis group export/import (plots, settings, sources)
- Enter-to-commit numeric fields and session persistence
- Dark Fusion theme
"""
# Version tracking for the application
__version__ = "2026.31" 

# BSD-3-Clause License
#
# Copyright (c) 2019, Center for Coastal and Ocean Mapping (CCOM)/ Joint Hydrographic Center (JHC), University of New Hampshire
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# 3. Neither the name of the copyright holder nor the names of its
#    contributors may be used to endorse or promote products derived from
#    this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

# Standard library imports
from PyQt6 import QtWidgets, QtGui, QtCore
from PyQt6.QtGui import QDoubleValidator, QIntValidator
from PyQt6.QtCore import Qt, QSize

import sys
import time
import datetime
import os
import pickle
import gzip
import traceback

# Third-party imports for plotting and GUI
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.backends.backend_qt import NavigationToolbar2QT as NavigationToolbar
from matplotlib.figure import Figure
from matplotlib.widgets import LassoSelector
from libs.gui_widgets import *
try:
    from .libs.swath_coverage_lib import *
except ImportError:
    from libs.swath_coverage_lib import *

# Explicit import for static type checkers / IDEs
try:
    from .libs.swath_coverage_lib import replot_coverage_trend_from_arrays
except ImportError:
    from libs.swath_coverage_lib import replot_coverage_trend_from_arrays
import matplotlib.pyplot as plt


class ResizableFigureCanvas(FigureCanvas):
    """Figure canvas that sizes to its layout slot instead of figure inches * dpi."""

    def sizeHint(self):
        return QtCore.QSize(0, 0)

    def minimumSizeHint(self):
        return QtCore.QSize(0, 0)

    def _has_drawable_size(self, width=None, height=None):
        w = self.width() if width is None else width
        h = self.height() if height is None else height
        return w >= 2 and h >= 2

    def draw(self, *args, **kwargs):
        # Hidden QTabWidget pages are often 0x0. Matplotlib QtAgg can access-violate
        # if we draw (or resize) at that size, then show the tab.
        if not self._has_drawable_size():
            if not getattr(self, '_logged_skip_draw', False):
                print(f'skip canvas.draw() at {self.width()}x{self.height()}')
                self._logged_skip_draw = True
            return
        return super().draw(*args, **kwargs)

    def resizeEvent(self, event):
        size = event.size()
        if not self._has_drawable_size(size.width(), size.height()):
            if not getattr(self, '_logged_skip_resize', False):
                print(f'skip canvas.resizeEvent at {size.width()}x{size.height()}')
                self._logged_skip_resize = True
            QtWidgets.QWidget.resizeEvent(self, event)
            return
        try:
            return super().resizeEvent(event)
        except Exception as exc:
            print(f'canvas resizeEvent failed: {exc}')

    def paintEvent(self, event):
        if not self._has_drawable_size():
            return
        try:
            return super().paintEvent(event)
        except Exception as exc:
            print(f'canvas paintEvent failed: {exc}')


class MainWindow(QtWidgets.QMainWindow):
    # Auto-updated from loaded data; not pinned via commit/restore overlay during refresh.
    PLOT_LIMIT_TEXTBOX_NAMES = frozenset({
        'min_z_tb', 'max_z_tb', 'max_x_tb', 'max_dr_tb', 'max_pi_tb',
    })
    # System info fields keep their on-screen values during refresh_plot; they are not
    # temporarily swapped to last-committed values like filter parameters.
    SYSTEM_INFO_LINEEDIT_NAMES = frozenset({'ship_tb', 'cruise_tb'})
    # Preferred panel content size; scrollbars appear when the viewport is smaller.
    WINDOW_DEFAULT_HEIGHT = 1100
    # Side columns keep content height at the default window size; scroll vertically below that.
    PANEL_SIDE_MIN_HEIGHT = WINDOW_DEFAULT_HEIGHT - 40
    PANEL_MIN_LEFT = (350, PANEL_SIDE_MIN_HEIGHT)
    TAB_PANEL_WIDTH = 300
    PANEL_MIN_RIGHT = (TAB_PANEL_WIDTH, PANEL_SIDE_MIN_HEIGHT)
    CENTER_OPEN_WIDTH = 950
    CENTER_MIN_HEIGHT = 880
    # No minimum width: panel tracks the viewport so a vertical scrollbar cannot
    # steal width and force an unwanted horizontal scrollbar at default size.
    PANEL_MIN_CENTER = (0, CENTER_MIN_HEIGHT)
    PANEL_MIN_CENTER_VIEWPORT = 240
    LAYOUT_WIDTH_MARGIN = 40  # main layout spacing/margins between the three columns
    WINDOW_DEFAULT = (
        PANEL_MIN_LEFT[0] + PANEL_MIN_RIGHT[0] + CENTER_OPEN_WIDTH + LAYOUT_WIDTH_MARGIN,
        WINDOW_DEFAULT_HEIGHT,
    )
    WINDOW_MIN = (PANEL_MIN_LEFT[0] + PANEL_MIN_RIGHT[0] + PANEL_MIN_CENTER_VIEWPORT, 480)

    """
    Main application window for the Swath Coverage Plotter.
    
    This class handles the complete GUI interface including:
    - File loading and management
    - Data visualization and plotting
    - User interaction and event handling
    - Session configuration and persistence
    - Export and archiving functionality
    
    Attributes:
        media_path (str): Path to media resources (icons, etc.)
        start_time (float): Application start timestamp
        operation_start_time (float): Current operation start timestamp
        plot_save_dir (str): Directory for saving plot files
        archive_save_dir (str): Directory for saving archive files
        export_save_dir (str): Directory for exporting data
        param_save_dir (str): Directory for saving parameter logs
        det (dict): Detection data dictionary for new/current data
        det_archive (dict): Detection data dictionary for archive data
    """

    # Path to media resources (icons, etc.)
    media_path = os.path.join(os.path.dirname(__file__), "media")

    def __init__(self, parent=None):
        """
        Initialize the main application window.
        
        Sets up the GUI layout, initializes data structures,
        loads session configuration, and establishes event connections.
        """
        super(MainWindow, self).__init__()

        # Initialize logging and timing
        self.start_time = time.time()
        self.operation_start_time = None

        # Configure main window properties
        self.mainWidget = QtWidgets.QWidget(self)
        self.setCentralWidget(self.mainWidget)
        self.setMinimumWidth(self.WINDOW_MIN[0])
        self.setMinimumHeight(self.WINDOW_MIN[1])
        self.setWindowTitle('Swath Coverage Plotter v.%s' % __version__ + ' - kjerram@ccom.unh.edu & pjohnson@ccom.unh.edu')
        self.setWindowIcon(QtGui.QIcon(os.path.join(self.media_path, "mac.ico")))

        # Windows-specific taskbar icon configuration
        if os.name == 'nt':  # necessary to explicitly set taskbar icon
            import ctypes
            current_app_id = 'MAC.CoveragePlotter.' + __version__  # arbitrary string
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(current_app_id)

        # Initialize essential attributes that UI elements need
        self.sounding_fname_default = 'hover over sounding for filename'
        
        # Load last directories from configuration for different operations
        # This provides session persistence for user convenience
        try:
            config = load_session_config()
            self.last_plot_parent_dir = config.get("last_plot_parent_dir", os.getcwd())
            self.last_plot_directory_name = config.get("last_plot_directory_name", "swath_coverage_plots")
            self.plot_save_dir = config.get("last_plot_save_dir", self.last_plot_parent_dir)
            self.archive_save_dir = config.get("last_archive_save_dir", os.getcwd())
            self.export_save_dir = config.get("last_export_save_dir", os.getcwd())
            self.param_save_dir = config.get("last_param_save_dir", os.getcwd())
            self.index_dir = config.get("last_index_dir", "")
            self.use_custom_index_dir = bool(config.get("use_custom_index_dir", False))
        except ImportError:
            # Fallback to current working directory if config loading fails
            self.last_plot_parent_dir = os.getcwd()
            self.last_plot_directory_name = "swath_coverage_plots"
            self.plot_save_dir = os.getcwd()
            self.archive_save_dir = os.getcwd()
            self.export_save_dir = os.getcwd()
            self.param_save_dir = os.getcwd()
            self.index_dir = ""
            self.use_custom_index_dir = False
        
        # Initialize data model and reference lists
        self.model_list = ['EM 2040', 'EM 2042', 'EM 2045', 'EM 302', 'EM 304', 'EM 710', 'EM 712', 'EM 122', 'EM 124']
        self.depth_ref_list = ['Waterline', 'Origin', 'TX Array', 'Raw Data']
        self.top_data_list = []
        self.clim_list = ['All data', 'Filtered data', 'Fixed limits', 'Custom Plot']
        self.clim_last_user = {'depth': [0, 1000], 'backscatter': [-50, -10]}
        
        # Initialize default parameters
        self.rtp_angle_buffer_default = 0
        self.n_points_max_default = 50000
        self.n_points_max_export_default = 150000  # max points per data set in saved/exported plots
        self.export_point_limit = None  # export cap, set only while saving plots
        self.dec_fac_default = 1
        self.std_fig_width_inches = 12
        self.std_fig_height_inches = 12
        
        # Initialize data storage containers
        self.fnames_all = []  # Initialize for hover function
        self.fnames_sorted = []  # Initialize for hover function
        self.det = {}  # detection dict (new data)
        self.det_archive = {}  # detection dict (archive data)
        self.swath_filenames = []  # List of loaded swath PKL files (new data)
        
        # Store original file paths for path display toggle
        self.original_swath_pkl_paths = {}  # Store original paths for Swath PKL files
        self.swath_pkl_sources = {}  # Map loaded Swath PKL paths to the source filename stored with their soundings
        self.spec_source_paths = {}  # Map displayed spec names to full file paths
        
        # Initialize decimation cache for performance optimization
        self.decimation_cache = {}  # Cache for decimated data per file
        self.decimation_cache_valid = False  # Flag to track if cache is valid
        self.last_decimation_settings = {}  # Track last decimation settings
        self.last_filter_settings = {}  # Track last filter settings
        self.filter_update_timer = None  # Debounce timer for filter-driven updates
        self.archive_filenames = []  # List of loaded archive PKL files
        
        # Initialize UI state tracking attributes
        self.ship_name_updated = False
        self.model_updated = False
        self.cruise_name_updated = False
        self.sn_updated = False
        self.ship_name = 'R/V Unsinkable II'
        self.cruise_name = ''
        self.filenames = ['']  # initial file list
        self.input_dir = ''  # initial input dir
        self.verbose_logging = False
        self.print_updates = True
        
        # Performance mode flag - when True, disables enhanced logging for better performance
        self.performance_mode = False
        
        # Pause plotting flag - when True, prevents automatic plot updates
        
        # Initialize data analysis containers
        self.spec = {}  # dict of theoretical coverage specs
        self.spec_colors = {}  # dict to store assigned colors for each spec curve
        self.spec_color_palette = ['red', 'blue', 'green', 'orange', 'purple', 'brown', 'pink', 'gray', 'olive', 'cyan']
        self.skm_time = {}
        self.timing_data_extracted = False
        self.sounding_fname = ''
        self.y_all = []
        self.trend_bin_centers = []
        self.trend_bin_means = []
        self.trend_bin_counts = []
        self.trend_bin_centers_arc = []
        self.trend_bin_means_arc = []
        self.trend_bin_counts_arc = []
        self.lasso_excluded_indices = set()
        self._lasso_exclude_history = []
        self._lasso_plot_y = None
        self._lasso_plot_z = None
        self._lasso_active = False
        self._lasso_selector = None
        self.c_all_data_rate = []
        self.c_all_data_rate_arc = []
        
        # Initialize plot limits and parameters
        self.x_max = 0.0
        self.z_max = 0.0
        self.subplot_adjust_top = 0.9
        self.title_str = ''
        self.ping_int_min = 0.25
        self.ping_int_max = 60
        
        # Initialize plotting parameters
        self.n_points_max = 50000  # Initialize for add_plot_features
        self.n_points_max_default = 50000
        self.dec_fac = 1
        self.rtp_angle_buffer = 0
        self.last_cmode = 'depth'

        # Track whether a coverage trend has been computed this session (for new/archive)
        self.has_trend_new = False
        self.has_trend_arc = False
        
        # Initialize colorbar and legend objects
        self.cbar_ax1 = None
        self.cbar_ax2 = None
        self.cbar_ax3 = None
        self.cbar_ax4 = None
        self.legendbase = None
        self.cbar_font_size = 8
        self.cbar_title_font_size = 8
        self.cbar_loc = 1
        
        # Initialize color and plot settings
        self.clim = []
        self.clim_all_data = []
        self.cset = []
        self.n_wd_max = 8
        self.nominal_angle_line_interval = 15
        self.nominal_angle_line_max = 75
        self.swath_ax_margin = 1.1
        self.color = QtGui.QColor('lightGray')
        self.color_arc = QtGui.QColor('lightGray')
        
        # Initialize custom plot limits
        self.x_max_custom = 0.0
        self.z_min_custom = 0.0
        self.z_max_custom = 0.0
        self.dr_max_custom = 1000
        self.pi_max_custom = 10
        self.dr_max = 1000
        self.pi_max = 10

        # Set up the three main layout sections
        self.set_left_layout()    # File controls and data management
        self.set_center_layout()  # Main plotting area
        self.set_right_layout()   # Plot controls and parameters
        self.set_main_layout()    # Combine all layouts

        # Initialized before init_all_axes; populated when filter line-edit connections are wired.
        self._filter_line_edits = {}
        self._filter_text_committed = {}
        self._filter_line_edit_tooltips = {}

        # Initialize plotting axes and setup
        init_all_axes(self)
        setup(self)  # initialize remaining variables and plotter params after UI elements are created

        # Set up button controls for specific actions
        # File management buttons
        self.add_file_btn.clicked.connect(lambda: add_cov_files(self, raw_swath_file_dialog_filter()))
        self.get_indir_btn.clicked.connect(lambda: add_cov_files(self, raw_swath_extensions(), input_dir='',
                                                                 include_subdir=self.include_subdir_chk.isChecked()))
        self.rmv_file_btn.clicked.connect(lambda: remove_cov_files(self))
        self.clr_file_btn.clicked.connect(lambda: remove_cov_files(self, clear_all=True))

        
        # Data management buttons
        self.archive_data_btn.clicked.connect(lambda: archive_data(self))
        self.load_archive_btn.clicked.connect(lambda: load_archive(self))
        self.load_archive_dir_btn.clicked.connect(self.add_archive_files_from_directory)
        self.remove_archive_btn.clicked.connect(self.remove_selected_archive_files)
        self.clear_archive_btn.clicked.connect(lambda: self.clear_all_archive_files())
        self.remove_swath_pkl_btn.clicked.connect(self.remove_selected_swath_pkl_files)
        self.clear_swath_pkl_btn.clicked.connect(lambda: self.clear_all_swath_pkl_files())
        self.convert_swath_pkl_archive_btn.clicked.connect(lambda: convert_swath_pkl_to_archive(self))
        self.load_swath_pkl_btn.clicked.connect(lambda: load_swath_pkl(self))
        self.get_pkl_dir_btn.clicked.connect(self.add_pkl_files_from_directory)
        self.convert_pickle_btn.clicked.connect(lambda: convert_files_to_pickle(self))
        
        # Analysis and plotting buttons
        self.load_spec_btn.clicked.connect(lambda: load_spec(self))
        self.remove_spec_btn.clicked.connect(self.remove_selected_spec_curves)
        self.clear_spec_btn.clicked.connect(self.clear_all_spec_curves)
        self.calc_coverage_btn.clicked.connect(lambda: calc_coverage(self))
        self.index_dir_chk.toggled.connect(self._on_index_dir_toggled)
        self.index_dir_btn.clicked.connect(self._on_index_dir_btn_clicked)
        self.index_dir_tb.editingFinished.connect(self._on_index_dir_edited)
        self.save_all_plots_btn.clicked.connect(self.handle_save_all_plots)
        self.import_analysis_group_btn.clicked.connect(self.handle_import_analysis_group)
        self._connect_startup_guide_signals()

        # Color and appearance buttons
        self.new_data_color_btn.clicked.connect(lambda: update_solid_color(self, 'color'))
        self.archive_data_color_btn.clicked.connect(lambda: update_solid_color(self, 'color_arc'))
        
        # Export and parameter buttons
        self.export_gf_btn.clicked.connect(lambda: export_gap_filler_trend(self))
        self.param_search_btn.clicked.connect(lambda: update_param_search(self))
        self.save_param_log_btn.clicked.connect(lambda: save_param_log(self))
        self.scan_params_btn.clicked.connect(lambda: calc_coverage(self, params_only=True))

        # Set up event actions that call refresh_plot
        gb_map = [self.custom_info_gb,
                  self.plot_lim_gb,
                  self.rtp_angle_gb,
                  self.rtp_cov_gb,
                  self.angle_gb,
                  self.depth_gb,
                  self.width_gb,
                  self.bs_gb,
                  self.speed_gb,
                  self.angle_lines_gb,
                  self.n_wd_lines_gb,
                  self.pt_count_gb,
                  self.ping_int_gb,
                  self.swath_pkl_dec_gb]

        cbox_map = [self.model_cbox,
                    self.pt_size_cbox,
                    self.pt_alpha_cbox,
                    self.clim_cbox,
                    self.data_rate_cmap_cbox,
                    self.top_data_cbox,
                    self.ref_cbox]

        chk_map = [self.show_data_chk,
                   self.show_data_chk_arc,
                   self.grid_lines_toggle_chk,
                   self.colorbar_chk,
                   self.clim_filter_chk,
                   self.spec_chk,
                   self.show_ref_fil_chk,
                   self.show_spec_legend_chk,
                   self.show_hist_chk,
                   self.match_data_cmodes_chk,
                   self.show_model_chk,
                   self.show_ship_chk,
                   self.show_cruise_chk,
                   self.show_coverage_trend_chk,
                   self.keep_outer_soundings_chk]
        
        # add radio button connections for color mode changes
        radio_map = [self.new_data_color_by_type_radio,
                     self.new_data_single_color_radio,
                     self.archive_data_color_by_type_radio,
                     self.archive_data_single_color_radio]

        tb_map = [self.ship_tb,
                  self.cruise_tb,
                  self.min_z_tb, self.max_x_tb, self.max_z_tb,
                  self.min_angle_tb, self.max_angle_tb,
                  self.min_depth_arc_tb, self.max_depth_arc_tb,
                  self.min_depth_tb, self.max_depth_tb,
                  self.min_width_arc_tb, self.max_width_arc_tb,
                  self.min_width_tb, self.max_width_tb,
                  self.min_bs_tb, self.max_bs_tb,
                  self.min_speed_tb, self.max_speed_tb,
                  self.rtp_angle_buffer_tb,
                  self.rtp_cov_buffer_tb,
                  self.max_count_tb,
                  self.dec_fac_tb,
                  self.max_export_count_tb,
                  self.angle_lines_tb_max,
                  self.angle_lines_tb_int,
                  self.n_wd_lines_tb_max,
                  self.n_wd_lines_tb_int,
                  self.min_clim_tb,
                  self.max_clim_tb,
                  self.min_ping_int_tb,
                  self.max_ping_int_tb,
                  self.max_dr_tb,
                  self.max_pi_tb,
                  self.swath_pkl_max_tb,
                  self.swath_pkl_dec_tb]

        # Checkable groupboxes: keep fields editable when off; refresh when toggled on/off.
        self._checkable_parameter_gbs = gb_map + [self.param_search_gb]

        for gb in gb_map:
            gb.toggled.connect(lambda checked, gb=gb: self._on_checkable_groupbox_toggled(checked, gb))

        self.param_search_gb.toggled.connect(lambda _: self.update_filter_widget_styling())

        for cbox in cbox_map:
            # lambda needs _ for cbox
            cbox.activated.connect(lambda _, sender=cbox.objectName(): self._schedule_filter_update(sender=sender))

        for chk in chk_map:
            # lambda needs _ for chk
            chk.stateChanged.connect(lambda _, sender=chk.objectName(): self._schedule_filter_update(sender=sender))

        for radio in radio_map:
            # lambda needs _ for radio
            radio.toggled.connect(lambda _, sender=radio.objectName(): self._schedule_filter_update(sender=sender))
            
        # Connect radio buttons to enable/disable color buttons
        self.new_data_single_color_radio.toggled.connect(self.update_new_data_color_button)
        self.archive_data_single_color_radio.toggled.connect(self.update_archive_data_color_button)
        
        

        self._filter_line_edits = {tb.objectName(): tb for tb in tb_map}
        self._filter_text_committed = {name: tb.text() for name, tb in self._filter_line_edits.items()}
        self._filter_line_edit_tooltips = {tb.objectName(): tb.toolTip() for tb in tb_map}

        for tb in tb_map:
            tb.returnPressed.connect(lambda tb=tb: self._on_filter_line_edit_return(tb))
            tb.editingFinished.connect(lambda tb=tb: self._on_filter_line_edit_focus_out(tb))
            tb.textChanged.connect(lambda _text='', tb=tb: self._apply_line_edit_style(tb))

        # set up annotations on hovering
        self.swath_canvas.mpl_connect('motion_notify_event', self.hover)
        self.data_canvas.mpl_connect('motion_notify_event', self.hover_data)
        # self.swath_canvas.mpl_connect('motion_notify_event', self.hover)
        # plt.show()
        
        for gb in self._checkable_parameter_gbs:
            if hasattr(gb, '_keep_child_widgets_enabled'):
                gb._keep_child_widgets_enabled()

        self.clim_cbox.activated.connect(lambda _: self.update_filter_widget_styling())
        self.match_data_cmodes_chk.stateChanged.connect(lambda _: self._update_data_rate_colormap_enabled())
        self.update_filter_widget_styling()

    _GUIDE_BTN_STYLE = "QPushButton { color: #E67E00; font-weight: bold; }"

    def _startup_guide_buttons(self):
        """Buttons highlighted at startup to show the user where to begin."""
        return [btn for btn in (getattr(self, 'add_file_btn', None),
                                getattr(self, 'get_indir_btn', None),
                                getattr(self, 'import_analysis_group_btn', None))
                if btn is not None]

    def _clear_startup_guide_highlight(self, *_args):
        """Return the startup buttons to normal once any files or analysis are loaded."""
        if not getattr(self, '_startup_guide_active', False):
            return
        self._startup_guide_active = False
        for btn in self._startup_guide_buttons():
            btn.setStyleSheet("")

    def _connect_startup_guide_signals(self):
        """Clear the startup highlight when any source list gets its first file."""
        for name in ('file_list', 'swath_pkl_file_list', 'archive_file_list'):
            file_list = getattr(self, name, None)
            if file_list is not None:
                file_list.model().rowsInserted.connect(self._clear_startup_guide_highlight)

    _LINEEDIT_ACTIVE_STYLE = """
        QLineEdit {
            color: #e0e0e0;
            background-color: #2a2a2a;
            border: 1px solid #606060;
        }
        QLineEdit:focus {
            color: #e0e0e0;
            background-color: #2a2a2a;
            border: 1px solid #808080;
        }
    """
    _LINEEDIT_INACTIVE_STYLE = """
        QLineEdit {
            color: #787878;
            background-color: #1a1a1a;
            border: 1px dashed #404040;
        }
        QLineEdit:focus {
            color: #a0a0a0;
            background-color: #222222;
            border: 1px dashed #505050;
        }
    """
    _LINEEDIT_ACTIVE_DRAFT_STYLE = """
        QLineEdit {
            color: #e0e0e0;
            background-color: #2a2a2a;
            border: 2px solid #d08020;
        }
        QLineEdit:focus {
            color: #e0e0e0;
            background-color: #2a2a2a;
            border: 2px solid #e89830;
        }
    """
    _LINEEDIT_INACTIVE_DRAFT_STYLE = """
        QLineEdit {
            color: #a0a0a0;
            background-color: #1e1e1e;
            border: 2px dashed #b06818;
        }
        QLineEdit:focus {
            color: #c0c0c0;
            background-color: #242424;
            border: 2px dashed #d08020;
        }
    """
    _LINEEDIT_DRAFT_TOOLTIP = 'Press Enter or move to another field to apply (uncommitted change)'
    _COMBO_ACTIVE_STYLE = """
        QComboBox {
            color: #e0e0e0;
            background-color: #2a2a2a;
            border: 1px solid #606060;
        }
        QComboBox QAbstractItemView {
            color: #e0e0e0;
            background-color: #2a2a2a;
        }
    """
    _COMBO_INACTIVE_STYLE = """
        QComboBox {
            color: #787878;
            background-color: #1a1a1a;
            border: 1px dashed #404040;
        }
        QComboBox QAbstractItemView {
            color: #a0a0a0;
            background-color: #222222;
        }
    """
    _GROUPBOX_ACTIVE_STYLE = "QGroupBox { color: #e0e0e0; }"
    _GROUPBOX_INACTIVE_STYLE = "QGroupBox { color: #707070; }"

    def _is_line_edit_draft(self, tb):
        if not hasattr(self, '_filter_text_committed'):
            return False
        name = tb.objectName()
        if name not in self._filter_text_committed:
            return False
        return tb.text() != self._filter_text_committed.get(name)

    def _line_edit_parent_active(self, tb):
        name = tb.objectName()
        if name in ('min_clim_tb', 'max_clim_tb'):
            return hasattr(self, 'clim_cbox') and self.clim_cbox.currentText() == 'Fixed limits'
        if name in self.PLOT_LIMIT_TEXTBOX_NAMES:
            return bool(getattr(self, 'plot_lim_gb', None) and self.plot_lim_gb.isChecked())
        parent = tb.parent()
        while parent is not None:
            if isinstance(parent, GroupBox) and parent.isCheckable():
                return parent.isChecked()
            parent = parent.parent()
        return True

    def _apply_line_edit_style(self, tb):
        """Apply active/inactive and draft (uncommitted) styling to a parameter line edit."""
        if tb.property('filter_invalid'):
            return
        active = self._line_edit_parent_active(tb)
        draft = self._is_line_edit_draft(tb)
        if draft:
            tb.setStyleSheet(
                self._LINEEDIT_ACTIVE_DRAFT_STYLE if active else self._LINEEDIT_INACTIVE_DRAFT_STYLE
            )
            tb.setToolTip(self._LINEEDIT_DRAFT_TOOLTIP)
        else:
            tb.setStyleSheet(
                self._LINEEDIT_ACTIVE_STYLE if active else self._LINEEDIT_INACTIVE_STYLE
            )
            tooltips = getattr(self, '_filter_line_edit_tooltips', {})
            tb.setToolTip(tooltips.get(tb.objectName(), tb.toolTip()))
        tb.setEnabled(True)

    def _style_parameter_widget(self, widget, active):
        if isinstance(widget, QtWidgets.QLineEdit):
            self._apply_line_edit_style(widget)
        elif isinstance(widget, QtWidgets.QComboBox):
            widget.setStyleSheet(
                self._COMBO_ACTIVE_STYLE if active else self._COMBO_INACTIVE_STYLE
            )
            widget.setEnabled(True)

    def _style_checkable_groupbox_parameters(self, groupbox):
        """Apply active/inactive styling; inputs stay editable when the groupbox is unchecked."""
        active = groupbox.isChecked()
        groupbox.setStyleSheet(
            self._GROUPBOX_ACTIVE_STYLE if active else self._GROUPBOX_INACTIVE_STYLE
        )
        for child in groupbox.findChildren(QtWidgets.QWidget):
            if child is groupbox:
                continue
            if isinstance(child, QtWidgets.QLineEdit):
                self._apply_line_edit_style(child)
            elif isinstance(child, QtWidgets.QComboBox):
                self._style_parameter_widget(child, active)

    def update_filter_widget_styling(self):
        """Style parameter inputs by whether their parent feature/filter is active (checked)."""
        if hasattr(self, '_filter_line_edits'):
            for tb in self._filter_line_edits.values():
                if isinstance(tb, QtWidgets.QLineEdit):
                    self._apply_line_edit_style(tb)
            return
        if not hasattr(self, '_checkable_parameter_gbs'):
            return
        for gb in self._checkable_parameter_gbs:
            self._style_checkable_groupbox_parameters(gb)

        if hasattr(self, 'min_clim_tb') and hasattr(self, 'clim_cbox'):
            for tb in (self.min_clim_tb, self.max_clim_tb):
                self._apply_line_edit_style(tb)
        self._update_data_rate_colormap_enabled()

    def _update_data_rate_colormap_enabled(self):
        """Disable Data Rate colormap selection when data plots use solid colors only."""
        if not hasattr(self, 'data_rate_cmap_cbox'):
            return
        enabled = hasattr(self, 'match_data_cmodes_chk') and self.match_data_cmodes_chk.isChecked()
        self.data_rate_cmap_cbox.setEnabled(enabled)

    def _on_checkable_groupbox_toggled(self, checked, gb):
        """Refresh plot when a filter/limit groupbox is enabled or disabled."""
        self.update_filter_widget_styling()
        sender = gb.objectName() if gb.objectName() else 'GROUPBOX_CHK'
        self._schedule_filter_update(sender=sender)

    def _commit_line_edit_text(self, tb):
        """Record the current text of a line edit as the applied value (Enter to commit)."""
        if hasattr(self, '_filter_text_committed'):
            self._filter_text_committed[tb.objectName()] = tb.text()
        self._apply_line_edit_style(tb)

    def _sync_plot_limit_textbox_commits(self):
        """Keep committed values aligned with auto-updated custom plot limit fields."""
        for name in self.PLOT_LIMIT_TEXTBOX_NAMES:
            widget = getattr(self, name, None)
            if widget is not None:
                self._commit_line_edit_text(widget)

    def _set_plot_limit_text(self, widget_name, text):
        """Set a custom plot limit field programmatically and treat it as committed."""
        widget = getattr(self, widget_name, None)
        if widget is None:
            return
        widget.blockSignals(True)
        widget.setText('' if text is None else str(text))
        widget.blockSignals(False)
        self._commit_line_edit_text(widget)

    def _sync_drafts_with_committed_plot_limits(self, drafts):
        """Kept for refresh_plot compatibility.

        drafts holds only fields with uncommitted typing (see
        _apply_committed_filter_text), so they are always restored as typed; an
        auto-updated plot limit never overwrites a value the user is still entering.
        """
        return

    def _sync_committed_filter_text_from_widgets(self):
        """Align committed filter text with widget display (e.g. after import)."""
        if not hasattr(self, '_filter_line_edits'):
            return
        for name, widget in self._filter_line_edits.items():
            self._filter_text_committed[name] = widget.text()
        self.update_filter_widget_styling()

    def _apply_committed_filter_text(self):
        """Temporarily show committed values in line edits for plot/filter logic."""
        drafts = {}
        for name, widget in self._filter_line_edits.items():
            if name in self.SYSTEM_INFO_LINEEDIT_NAMES:
                continue
            committed = self._filter_text_committed.get(name, widget.text())
            if widget.text() != committed:  # only fields with uncommitted typing
                drafts[name] = widget.text()
                widget.blockSignals(True)
                widget.setText(committed)
                widget.blockSignals(False)
        return drafts

    def _restore_filter_text_drafts(self, drafts):
        """Restore in-progress edits after refresh_plot uses committed values."""
        for name, draft in drafts.items():
            if name in self.SYSTEM_INFO_LINEEDIT_NAMES:
                continue
            widget = self._filter_line_edits.get(name)
            if widget is not None and widget.text() != draft:
                widget.blockSignals(True)
                widget.setText(draft)
                widget.blockSignals(False)
                self._apply_line_edit_style(widget)

    def _on_filter_line_edit_return(self, tb):
        """Apply a line-edit value when the user presses Enter."""
        self._commit_line_edit_text(tb)
        if tb.objectName() in ('ship_tb', 'cruise_tb') and tb.text().strip():
            if hasattr(self, 'custom_info_gb') and not self.custom_info_gb.isChecked():
                self.custom_info_gb.blockSignals(True)
                self.custom_info_gb.setChecked(True)
                self.custom_info_gb.blockSignals(False)
                self.update_filter_widget_styling()
        if tb.objectName() == 'max_export_count_tb':
            return  # only used when saving plots; no display refresh needed
        refresh_plot(self, sender=tb.objectName())

    def _on_filter_line_edit_focus_out(self, tb):
        """Apply a changed line-edit value when focus moves to another field.

        editingFinished also fires on Enter; that case is left to returnPressed
        (the field still has focus) so the plot is not refreshed twice.
        """
        if tb.hasFocus() or not self._is_line_edit_draft(tb):
            return
        # Switching to another program keeps this field as the window's focus
        # widget; leave the draft alone so typing can continue on return.
        if QtWidgets.QApplication.focusWidget() is tb:
            return
        self._on_filter_line_edit_return(tb)

    def _update_speed_depth_visibility(self, _checked=None):
        """Show or hide the lower Speed plot right away; it is already drawn, so no plot refresh is needed."""
        update_speed_plot_layout(self)
        self.speed_canvas.draw_idle()

    def _schedule_filter_update(self, sender=None, delay_ms=5000):
        """Debounce plot refreshes for checkboxes, comboboxes, and radio buttons.

        Line-edit parameter fields always require Enter to commit; they are not scheduled here.
        """
        if getattr(self, '_defer_plot_refresh', False):
            return

        # Lazily create the timer the first time we need it
        if self.filter_update_timer is None:
            self.filter_update_timer = QtCore.QTimer(self)
            self.filter_update_timer.setSingleShot(True)
            self.filter_update_timer.timeout.connect(lambda: refresh_plot(self, sender=sender))
        else:
            # Disconnect previous timeout to avoid capturing an old sender
            try:
                self.filter_update_timer.timeout.disconnect()
            except TypeError:
                # No previous connections
                pass
            self.filter_update_timer.timeout.connect(lambda: refresh_plot(self, sender=sender))

        # Restart the timer with the requested delay
        self.filter_update_timer.start(delay_ms)

    def start_operation_log(self, operation_name):
        """Start timing an operation and log the start"""
        self.operation_start_time = time.time()
        # Skip detailed logging in performance mode
        if not self.performance_mode:
            self.update_log(f"=== STARTING: {operation_name} ===", 'blue')
        
    def end_operation_log(self, operation_name, additional_info=""):
        """End timing an operation and log the completion with duration"""
        if self.operation_start_time:
            duration = time.time() - self.operation_start_time
            # Skip detailed logging in performance mode
            if not self.performance_mode:
                status_msg = f"=== COMPLETED: {operation_name} in {duration:.2f} seconds ==="
                if additional_info:
                    status_msg += f" - {additional_info}"
                self.update_log(status_msg, 'green')
            self.operation_start_time = None

    def log_progress(self, current, total, operation="Processing"):
        """Log progress updates with percentage and timing"""
        # Skip progress logging in performance mode
        if self.performance_mode:
            return
            
        if total > 0:
            percentage = (current / total) * 100
            elapsed = time.time() - self.start_time
            if current > 0:
                estimated_total = (elapsed / current) * total
                remaining = estimated_total - elapsed
                self.update_log(f"{operation}: {current}/{total} ({percentage:.1f}%) - "
                              f"Elapsed: {elapsed:.1f}s, Est. remaining: {remaining:.1f}s")
            else:
                self.update_log(f"{operation}: {current}/{total} ({percentage:.1f}%) - "
                              f"Elapsed: {elapsed:.1f}s")

    def log_error(self, error_msg, exception=None):
        """Log errors with detailed information"""
        # Always log errors, even in performance mode
        error_entry = f"*** ERROR: {error_msg} ***"
        if exception:
            error_entry += f"\nException: {str(exception)}"
            if not self.performance_mode:
                error_entry += f"\nTraceback: {traceback.format_exc()}"
        self.update_log(error_entry, 'red')

    def log_warning(self, warning_msg):
        """Log warnings with orange color"""
        # Skip warnings in performance mode
        if not self.performance_mode:
            self.update_log(f"*** WARNING: {warning_msg} ***", 'orange')

    def log_success(self, success_msg):
        """Log success messages with green color"""
        # Skip success messages in performance mode
        if not self.performance_mode:
            self.update_log(f"✓ {success_msg}", 'green')

    def log_info(self, info_msg):
        """Log informational messages with blue color"""
        # Skip info messages in performance mode
        if not self.performance_mode:
            self.update_log(f"ℹ {info_msg}", 'blue')

    def update_log(self, entry, font_color='black'):
        """Enhanced logging function with color support and auto-scroll"""
        # Skip non-error logging in performance mode (except for performance mode toggle messages)
        if self.performance_mode and font_color != 'red' and 'Performance mode' not in entry:
            return
            
        try:
            # Get current timestamp
            timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            
            # Format the log entry
            log_entry = f"{timestamp} {entry}"
            
            # Set text color
            self.log.setTextColor(QtGui.QColor(font_color))
            
            # Append to log
            self.log.append(log_entry)
            
            # Auto-scroll to bottom to show the latest entry
            scrollbar = self.log.verticalScrollBar()
            if scrollbar:
                scrollbar.setValue(scrollbar.maximum())
            
            # Process events to keep UI responsive (skip in performance mode)
            if not self.performance_mode:
                QtWidgets.QApplication.processEvents()
            
        except Exception as e:
            # Fallback logging if the log widget fails
            print(f"Logging error: {e}")
            print(f"Original entry: {entry}")

    def update_new_data_color_button(self):
        """Enable/disable new data color button based on radio selection"""
        self.new_data_color_btn.setEnabled(self.new_data_single_color_radio.isChecked())

    def update_archive_data_color_button(self):
        """Enable/disable archive data color button based on radio selection"""
        self.archive_data_color_btn.setEnabled(self.archive_data_single_color_radio.isChecked())




    def hover_data(self, event):  # adapted from SO example
        # print('\n\nnew hover event!')
        if self.det and hasattr(self, 'data_rate_ax1') and hasattr(self, 'data_rate_ax2'):
            # print('det exists, making ax_dict')
            # Check if the required attributes exist before creating the dictionary
            if hasattr(self, 'h_data_rate_smoothed') and hasattr(self, 'h_ping_interval'):
                ax_dict = dict(zip([self.data_rate_ax1, self.data_rate_ax2],
                                   [self.h_data_rate_smoothed, self.h_ping_interval]))
            else:
                # If plotting hasn't happened yet, return early
                return
        else:
            # print('det does not exist, returning...')
            return

        for ax in ax_dict.keys():
            # print('working on ax = ', ax)
            # print('*event.inaxes = ', event.inaxes)

            if event.inaxes == ax:  # check if event is in this axis
                # print('***event is in a data rate ax')
                cont, ind = ax_dict[ax].contains(event)  # check if the scatter plot contains this event
                # print('cont, ind =', cont, ind)

                if cont:
                    # print('cont is true')
                    # self.update_annotation(ind)
                    # self.data_canvas.draw_idle()
                    text_all = [self.fnames_sorted[n] for n in ind["ind"]]  # fnames sorted per data plots
                    self.sounding_fname = text_all[0].replace('[\'','').replace('\']','')
                    # Display only the filename in the bottom-left cursor status
                    self.sounding_fname = os.path.basename(self.sounding_fname)

                    self.sounding_file_lbl.setText('Cursor: ' + self.sounding_fname)
                    return  # leave after updating
                else:
                    # print('cont is NOT true')
                    self.sounding_file_lbl.setText('Cursor: ' + self.sounding_fname_default)


    def hover(self, event):  # adapted from SO example
        if not self.det or not hasattr(self, 'swath_ax'):
            return

        # print('working on swath_ax=', self.swath_ax)
        # print('*event.inaxes = ', event.inaxes)
        # print('are these equal --> ', event.inaxes == self.swath_ax)

        if event.inaxes == self.swath_ax:
            # print('event.inaxes == self.swath_ax')
            # Check if h_swath exists before trying to use it
            if hasattr(self, 'h_swath') and self.h_swath is not None:
                cont, ind = self.h_swath.contains(event)
                # print('cont, ind =', cont, ind)
                if cont:
                    # print('cont is true')
                    text_all = [self.fnames_all[n] for n in ind["ind"]]  # fnames_all from plot_coverage step
                    # print('got text_all =', text_all)
                    self.sounding_fname = text_all[0].replace('[\'','').replace('\']','')
                    # Display only the filename in the bottom-left cursor status
                    self.sounding_fname = os.path.basename(self.sounding_fname)
                    # print('got sounding fname = ', self.sounding_fname)

                    # self.update_annotation(ind)
                    # swath plot has two soundings per fname, stbd then port
                    self.sounding_file_lbl.setText('Cursor: ' + self.sounding_fname)
                else:
                    # print('cont is NOT true')
                    self.sounding_file_lbl.setText('Cursor: ' + self.sounding_fname_default)


    def set_left_layout(self):
        """
        Set up the left panel layout containing file controls, activity log, and progress indicators.
        
        This layout includes:
        - Tabbed interface for different data sources (Raw Swath Files, Swath PKL, Archive Data, Specifications)
        - File management buttons (Add, Remove, Archive, Load)
        - PKL conversion and compression options
        - File list with selection capabilities
        - Activity log with color-coded messages
        - Progress tracking and status information
        - Directory path displays
        """
        # Button dimensions for consistent sizing
        btnh = 20  # height of file control button
        btnw = 130  # width of file control button
        
        # Create file management buttons with tooltips
        self.add_file_btn = PushButton('Add Files', btnw, btnh, 'add_file_btn', 'Add files')
        self.get_indir_btn = PushButton('Add Directory', btnw, btnh, 'get_indir_btn', 'Add a directory')
        self.include_subdir_chk = CheckBox('Include Subdirectories', True, 'include_subdir_chk',
                                           'Include subdirectories when adding a directory')

        # File removal and data management buttons
        self.rmv_file_btn = PushButton('Remove Selected', btnw, btnh, 'rmv_file_btn', 'Remove selected files')
        self.clr_file_btn = PushButton('Remove All Files', btnw, btnh, 'clr_file_btn', 'Remove all files')
        for raw_source_btn in (self.add_file_btn, self.get_indir_btn, self.rmv_file_btn, self.clr_file_btn):
            raw_source_btn.setMinimumWidth(0)
            raw_source_btn.setMaximumWidth(16777215)
            raw_source_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.archive_data_btn = PushButton('Convert to Archive PKL', btnw, btnh, 'archive_data_btn',
                                           'Archive current data from new files to a .pkl file')
        self.archive_data_btn.setEnabled(False)  # Enable only after coverage has been calculated
        self.load_archive_btn = PushButton('Add Archive PKL', btnw, btnh, 'load_archive_btn',
                                           'Add archive data from a .pkl file')
        self.archive_compression_chk = CheckBox('Enable compression', True, 'archive_compression_chk',
                                                'Enable gzip compression for PKL files (30-70% smaller)')
        
        # PKL file management buttons
        self.load_swath_pkl_btn = PushButton('Add PKL Files', btnw, btnh, 'load_swath_pkl_btn',
                                             'Load pickle files as swath data (faster than source files)')
        self.get_pkl_dir_btn = PushButton('Add Directory', btnw, btnh, 'get_pkl_dir_btn', 'Add a directory of PKL files')
        self.include_pkl_subdir_chk = CheckBox('Include Subdirectories', True, 'include_pkl_subdir_chk',
                                               'Include subdirectories when adding a directory of PKL files')
        self.convert_pickle_btn = PushButton('Convert to Swath PKL', btnw, btnh, 'convert_pickle_btn',
                                             'Convert source files to optimized pickle files for faster loading')
        for convert_pkl_btn in (self.convert_pickle_btn, self.archive_data_btn):
            convert_pkl_btn.setMinimumWidth(0)
            convert_pkl_btn.setMaximumWidth(16777215)
            convert_pkl_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.swath_pkl_compression_chk = self.archive_compression_chk
        
        # Analysis and plotting buttons
        self.load_spec_btn = PushButton('Load Spec. Curve', btnw, btnh, 'load_spec_btn',
                                        'IN DEVELOPMENT: Load theoretical performance file')
        self.remove_spec_btn = PushButton('Remove Selected', btnw, btnh, 'remove_spec_btn',
                                          'Remove selected specification curves from the list and plot')
        self.clear_spec_btn = PushButton('Remove All', btnw, btnh, 'clear_spec_btn',
                                         'Remove all specification curves from the list and plot')
        self.calc_coverage_btn = PushButton('Calculate Coverage', btnw, btnh, 'calc_coverage_btn',
                                            'Calculate coverage from loaded files')
        self.calc_coverage_btn.setEnabled(False)  # Disable on startup until files are loaded
        self.save_index_chk = CheckBox('Save Index', True, 'save_index_chk',
                                       'Keep .swathcov.idx files for faster KMALL re-indexing. '
                                       'Use Index Dir to store them outside the raw directory.')
        self.index_dir_chk = CheckBox('Index Dir', bool(getattr(self, 'use_custom_index_dir', False)),
                                      'index_dir_chk',
                                      'Save and read KMALL index files in a custom directory '
                                      'instead of next to the raw sources')
        self.index_dir_tb = LineEdit(getattr(self, 'index_dir', '') or '', 0, btnh, 'index_dir_tb',
                                     'Directory for KMALL .swathcov.idx files (keeps the raw directory unchanged)')
        self.index_dir_btn = PushButton('Select Dir', 90, btnh, 'index_dir_btn',
                                        'Choose the directory used to save and read KMALL index files')
        self._set_index_dir_controls_enabled(self.index_dir_chk.isChecked())
        self._update_index_dir_button()
        self.extract_timing_chk = CheckBox('Extract Timing', False, 'extract_timing_chk',
                                           'Parse SKM attitude datagrams and show the Timing plot tab')
        
        # Parameter scanning button (fast mode)
        self.scan_params_btn = PushButton('Scan Parameters Only', btnw, btnh, 'scan_params_btn',
                                            'Scan acquisition parameters ONLY for loaded files\n\n'
                                            'This can be orders of magnitude faster than parsing full coverage data\n\n'
                                            'See the Parameters tab for search options and parameter history\n\n'
                                            'WARNING: NO COVERAGE or TIMING data will be parsed or plotted!\n\n'
                                            'NOTE: Zeros will be used for coverage placeholders\n\n'
                                            'Runtime and installation parameter data will be assigned to the first '
                                            'ping time following any parameter changes')
        self.scan_params_btn.setEnabled(False)  # Disable on startup until files are loaded
        self.scan_params_btn.setMinimumWidth(0)
        self.scan_params_btn.setMaximumWidth(16777215)
        self.scan_params_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        
        # Export and save buttons
        self.save_all_plots_btn = PushButton('Export Analysis', btnw, btnh, 'save_all_plots_btn',
                                             'Export all plots, settings text, analysis JSON package, and acquisition_log.csv')
        self.import_analysis_group_btn = PushButton('Import Analysis Group', btnw, btnh, 'import_analysis_group_btn',
                                                    'Import analysis files and settings from an exported JSON package')
        # Allow these two buttons to expand equally across the available row width.
        self.save_all_plots_btn.setMinimumWidth(0)
        self.save_all_plots_btn.setMaximumWidth(16777215)
        self.save_all_plots_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.import_analysis_group_btn.setMinimumWidth(0)
        self.import_analysis_group_btn.setMaximumWidth(16777215)
        self.import_analysis_group_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

        # First-run guidance: highlight the ways to start until any data is added
        self._startup_guide_active = True
        for guide_btn in self._startup_guide_buttons():
            guide_btn.setStyleSheet(self._GUIDE_BTN_STYLE)

        # Swath PKL file management buttons
        self.remove_swath_pkl_btn = PushButton('Remove Selected', btnw, btnh, 'remove_swath_pkl_btn', 'Remove selected Swath PKL files')
        self.clear_swath_pkl_btn = PushButton('Remove All', btnw, btnh, 'clear_swath_pkl_btn', 'Remove all Swath PKL files')
        self.convert_swath_pkl_archive_btn = PushButton('Convert to Archive PKL', btnw, btnh, 'convert_swath_pkl_archive_btn',
                                                        'Convert loaded Swath PKL data into one Archive PKL file')
        
        # Archive file management buttons
        self.remove_archive_btn = PushButton('Remove Selected', btnw, btnh, 'remove_archive_btn', 'Remove selected archive files')
        self.clear_archive_btn = PushButton('Remove All', btnw, btnh, 'clear_archive_btn', 'Remove all archive files')
        
        # Create file list widgets
        self.file_list = FileList()  # add file list with extended selection and icon size = (0,0) to avoid indent
        self.file_list.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.Preferred)
        self.file_list.setMinimumHeight(90)
        self.file_list.setMaximumHeight(180)
        
        self.swath_pkl_file_list = FileList()  # add swath PKL file list with extended selection capabilities
        self.swath_pkl_file_list.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        
        self.archive_file_list = FileList()  # add archive file list with extended selection capabilities
        self.archive_file_list.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.original_archive_paths = {}
        
        self.spec_file_list = FileList()  # add specification curves file list with extended selection capabilities
        self.spec_file_list.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        
        # Connect file list model signals for button state management
        # Check if model exists before connecting signals
        if self.file_list.model():
            self.file_list.model().rowsInserted.connect(self.update_file_buttons)
            self.file_list.model().rowsRemoved.connect(self.update_file_buttons)
            self.file_list.model().rowsInserted.connect(self._reapply_raw_file_list_filter)
        
        # Create tabbed widget for the sources section
        self.sources_tab_widget = QtWidgets.QTabWidget()
        
        # TAB 1: Raw Swath Files
        raw_swath_widget = QtWidgets.QWidget()
        raw_swath_layout = QtWidgets.QVBoxLayout()
        
        # Process swath files buttons - group related buttons and checkboxes
        calc_coverage_row = QtWidgets.QHBoxLayout()
        calc_coverage_row.addWidget(self.calc_coverage_btn, 1)
        calc_coverage_row.addWidget(self.save_index_chk, 1)
        index_dir_row = QtWidgets.QHBoxLayout()
        index_dir_row.addWidget(self.index_dir_chk, 0)
        index_dir_row.addStretch(1)
        index_dir_row.addWidget(self.index_dir_btn, 0)
        index_dir_path_row = QtWidgets.QHBoxLayout()
        index_dir_path_row.addWidget(self.index_dir_tb, 1)
        extract_timing_row = QtWidgets.QHBoxLayout()
        extract_timing_row.addWidget(self.extract_timing_chk, 0)
        extract_timing_row.addStretch(1)
        convert_pkl_btn_row = QtWidgets.QHBoxLayout()
        convert_pkl_btn_row.addWidget(self.convert_pickle_btn, 1)
        convert_pkl_btn_row.addWidget(self.archive_data_btn, 1)
        convert_pkl_layout = BoxLayout([convert_pkl_btn_row, self.archive_compression_chk], 'v')
        process_btn_layout = BoxLayout(
            [calc_coverage_row, index_dir_row, index_dir_path_row, extract_timing_row], 'v'
        )
        process_btn_gb = GroupBox('Swath Coverage Calculation', process_btn_layout, False, False, 'process_btn_gb')
        convert_swath_pkl_gb = GroupBox('Convert to PKL', convert_pkl_layout, False, False, 'convert_swath_pkl_gb')
        
        # Show path checkbox and filter for raw swath sources
        self.show_path_chk = CheckBox('Show Path', False, 'show_path_chk',
                                      'Show full file path along with filename in the file list')
        self.file_list_filter = self._make_source_list_filter(
            'file_list_filter',
            'Select list items whose path or filename contains this text (case insensitive)'
        )
        
        # Swath sources file list with show path checkbox and file controls
        swath_sources_layout = QtWidgets.QVBoxLayout()
        swath_sources_layout.addWidget(self.file_list, 0)
        swath_sources_layout.addLayout(self._make_show_path_filter_row(self.show_path_chk, self.file_list_filter))
        raw_add_layout = QtWidgets.QHBoxLayout()
        raw_add_layout.addWidget(self.add_file_btn, 1)
        raw_add_layout.addWidget(self.get_indir_btn, 1)
        raw_remove_layout = QtWidgets.QHBoxLayout()
        raw_remove_layout.addWidget(self.rmv_file_btn, 1)
        raw_remove_layout.addWidget(self.clr_file_btn, 1)
        raw_include_subdir_layout = QtWidgets.QHBoxLayout()
        raw_include_subdir_layout.addStretch(1)
        raw_include_subdir_layout.addWidget(self.include_subdir_chk)
        raw_sources_controls_layout = BoxLayout([raw_add_layout, raw_include_subdir_layout, raw_remove_layout, self.scan_params_btn], 'v')
        swath_sources_layout.addLayout(raw_sources_controls_layout)
        swath_sources_title = ('Swath Sources (KMALL, ALL, GSF)' if gsf_support_available()
                               else 'Swath Sources (KMALL, ALL)')
        swath_sources_gb = GroupBox(swath_sources_title, swath_sources_layout, False, False, 'swath_sources_gb')
        self.swath_sources_gb = swath_sources_gb
        
        # Connect show path checkbox signal after it's created
        self.show_path_chk.toggled.connect(self.toggle_file_path_display)
        self.file_list_filter.textChanged.connect(
            lambda text: self._select_matching_source_files(self.file_list, text, 'raw')
        )
        
        # Combine raw swath components
        raw_swath_layout.addWidget(swath_sources_gb, 0)
        raw_swath_layout.addWidget(process_btn_gb, 0)  # Minimal space for buttons
        raw_swath_layout.addWidget(convert_swath_pkl_gb, 0)
        raw_swath_layout.addStretch()
        raw_swath_widget.setLayout(raw_swath_layout)
        self.sources_tab_widget.addTab(raw_swath_widget, "Raw")
        
        # TAB 2: Swath PKL
        swath_pkl_widget = QtWidgets.QWidget()
        swath_pkl_layout = QtWidgets.QVBoxLayout()
        
        # Swath PKL buttons - create horizontal layouts for Add/Remove button pairs
        add_remove_layout = BoxLayout([self.load_swath_pkl_btn, self.remove_swath_pkl_btn], 'h')
        dir_clear_layout = BoxLayout([self.get_pkl_dir_btn, self.clear_swath_pkl_btn], 'h')
        swath_pkl_btn_layout = BoxLayout([add_remove_layout, dir_clear_layout, self.convert_swath_pkl_archive_btn, self.include_pkl_subdir_chk], 'v')
        swath_pkl_btn_gb = GroupBox('Swath PKL Management', swath_pkl_btn_layout, False, False, 'swath_pkl_btn_gb')
        
        # Show path checkbox and filter for swath PKL sources
        self.show_swath_pkl_path_chk = CheckBox('Show Path', False, 'show_swath_pkl_path_chk',
                                                'Show full file path along with filename in the Swath PKL file list')
        self.swath_pkl_list_filter = self._make_source_list_filter(
            'swath_pkl_list_filter',
            'Select list items whose path or filename contains this text (case insensitive)'
        )
        
        # Swath PKL file list with show path checkbox
        swath_pkl_sources_layout = QtWidgets.QVBoxLayout()
        swath_pkl_sources_layout.addWidget(self.swath_pkl_file_list)
        swath_pkl_sources_layout.addLayout(
            self._make_show_path_filter_row(self.show_swath_pkl_path_chk, self.swath_pkl_list_filter)
        )
        swath_pkl_list_gb = GroupBox('Swath PKL Sources', swath_pkl_sources_layout, False, False, 'swath_pkl_list_gb')
        
        # Connect show path checkbox signal after it's created
        self.show_swath_pkl_path_chk.toggled.connect(self.toggle_swath_pkl_path_display)
        self.swath_pkl_list_filter.textChanged.connect(
            lambda text: self._select_matching_source_files(self.swath_pkl_file_list, text, 'swath_pkl')
        )
        
        # Connect to file list changes to store original paths
        self.swath_pkl_file_list.itemChanged.connect(self.store_swath_pkl_original_path)
        
        # Combine swath PKL components
        swath_pkl_layout.addWidget(swath_pkl_list_gb, 1)  # Give file list more space
        swath_pkl_layout.addWidget(swath_pkl_btn_gb, 0)  # Minimal space for buttons
        swath_pkl_layout.addStretch()
        swath_pkl_widget.setLayout(swath_pkl_layout)
        self.sources_tab_widget.addTab(swath_pkl_widget, "Swath PKL")
        
        # TAB 3: Archive Data
        archive_data_widget = QtWidgets.QWidget()
        archive_data_layout = QtWidgets.QVBoxLayout()
        
        # Archive data buttons: Add Archive, Remove Selected, Add Directory, Remove All, include subdirectories toggle
        self.load_archive_dir_btn = PushButton('Add Directory', btnw, btnh, 'load_archive_dir_btn',
                                               'Add all archive PKL files from a directory')
        self.include_archive_subdir_chk = CheckBox('Include Subdirectories', True, 'include_archive_subdir_chk',
                                                   'Include subdirectories when adding archive PKL files from a directory')
        
        archive_btn_row1 = BoxLayout([self.load_archive_btn, self.remove_archive_btn], 'h')
        archive_btn_row2 = BoxLayout([self.load_archive_dir_btn, self.clear_archive_btn], 'h')
        archive_btn_row3 = BoxLayout([self.include_archive_subdir_chk], 'h')
        archive_btn_layout = BoxLayout([archive_btn_row1, archive_btn_row2, archive_btn_row3], 'v')
        archive_btn_gb = GroupBox('Archive PKL Management', archive_btn_layout, False, False, 'archive_btn_gb')
        
        # Archive data file list
        self.show_archive_path_chk = CheckBox('Show Path', False, 'show_archive_path_chk',
                                              'Show full file path along with filename in the archive PKL file list')
        self.archive_list_filter = self._make_source_list_filter(
            'archive_list_filter',
            'Select list items whose path or filename contains this text (case insensitive)'
        )
        archive_sources_layout = QtWidgets.QVBoxLayout()
        archive_sources_layout.addWidget(self.archive_file_list)
        archive_sources_layout.addLayout(
            self._make_show_path_filter_row(self.show_archive_path_chk, self.archive_list_filter)
        )
        archive_data_list_gb = GroupBox('Archive PKL Sources', archive_sources_layout, False, False, 'archive_data_list_gb')
        
        # Connect archive show path checkbox after creation
        self.show_archive_path_chk.toggled.connect(self.toggle_archive_path_display)
        self.archive_list_filter.textChanged.connect(
            lambda text: self._select_matching_source_files(self.archive_file_list, text, 'archive')
        )
        
        # Combine archive data components
        archive_data_layout.addWidget(archive_data_list_gb, 1)  # Stretch factor 1 to fill available space
        archive_data_layout.addWidget(archive_btn_gb)
        archive_data_widget.setLayout(archive_data_layout)
        self.sources_tab_widget.addTab(archive_data_widget, "Archive PKL")
        
        # TAB 4: Specifications
        specifications_widget = QtWidgets.QWidget()
        specifications_layout = QtWidgets.QVBoxLayout()
        
        # Specification buttons
        spec_btn_layout = BoxLayout([self.load_spec_btn, self.remove_spec_btn, self.clear_spec_btn], 'v')
        spec_btn_gb = GroupBox('Specification Management', spec_btn_layout, False, False, 'spec_btn_gb')
        
        # Specification curves file list
        spec_curves_gb = GroupBox('Specification Curves', BoxLayout([self.spec_file_list], 'v'), False, False, 'spec_curves_gb')
        
        # Combine specification components
        specifications_layout.addWidget(spec_curves_gb)
        specifications_layout.addWidget(spec_btn_gb)
        specifications_layout.addStretch()
        specifications_widget.setLayout(specifications_layout)
        self.sources_tab_widget.addTab(specifications_widget, "Models")
        
        # Create sources group box containing the tabbed widget
        file_gb = GroupBox('Sources', BoxLayout([self.sources_tab_widget], 'v'), False, False, 'file_gb')
        
        # Create activity log widget for user feedback
        self.log = TextEdit("background-color: white", True, 'log')
        self.log.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.Expanding)
        self.log.setMinimumHeight(200)  # Set minimum height to force more space for activity log
        self.update_log('*** New swath coverage processing log ***', 'blue')
        log_gb = GroupBox('Activity Log', BoxLayout([self.log], 'v'), False, False, 'log_gb')

        # Create status display widgets
        self.sounding_file_lbl = Label('Cursor: ' + self.sounding_fname_default)
        self.prog_layout = BoxLayout([self.sounding_file_lbl], 'v')

        # Set the left panel layout with file controls on top, export trend, log, and progress on bottom
        # Sources area gets 75% of space, export trend and activity log get 25%
        self.left_layout = QtWidgets.QVBoxLayout()
        self.left_layout.addWidget(file_gb, 7)  # Sources area gets 70% of space (stretch factor 7)
        # Export Trend groupbox will be added here after it's created in set_right_layout()
        self.left_layout.addWidget(log_gb, 3)   # Activity log gets 30% of space (stretch factor 3)
        self.left_layout.addLayout(self.prog_layout, 0)  # Progress area gets minimal space

    def update_file_buttons(self):
        """
        Update the enabled state of file-dependent buttons based on whether files are loaded.
        
        This method is called whenever files are added or removed from the file list.
        """
        # Check for supported raw swath sources (.all / .kmall, and .gsf if mbtoolkit is present)
        has_source_files = False
        has_kong_files = False
        supported_exts = tuple(raw_swath_extensions())
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if not item:
                continue
            text = item.text().lower()
            if text.endswith(supported_exts):
                has_source_files = True
            if text.endswith(('.all', '.kmall')):
                has_kong_files = True
        
        self.calc_coverage_btn.setEnabled(has_source_files)
        self.scan_params_btn.setEnabled(has_kong_files)
        self.convert_pickle_btn.setEnabled(has_kong_files)
        
        update_parameters_tab_visibility(self)
        update_speed_tab_visibility(self)
        
        # Update Save All Plots button color based on data availability
        self.update_save_plots_button_color()

    def _make_source_list_filter(self, name, tool_tip):
        """Create an expandable filter field for a source file list tab."""
        filter_edit = LineEdit('', 0, 20, name, tool_tip)
        filter_edit.setPlaceholderText('Type to select matching files...')
        filter_edit.setMinimumWidth(150)
        filter_edit.setClearButtonEnabled(True)
        return filter_edit

    def _make_show_path_filter_row(self, show_path_chk, filter_edit):
        """Build a horizontal row with Show Path checkbox and filter field."""
        row = QtWidgets.QHBoxLayout()
        row.addWidget(show_path_chk)
        row.addWidget(QtWidgets.QLabel('Filter:'))
        row.addWidget(filter_edit, 1)
        return row

    def _get_source_list_item_path(self, index, item, list_type):
        """Return the full path associated with a source list item."""
        if list_type == 'raw':
            stored_path = item.data(1)
            return stored_path if stored_path else item.text()

        if list_type == 'swath_pkl':
            return self.original_swath_pkl_paths.get(index, item.text())

        if list_type == 'archive':
            if hasattr(self, 'archive_filenames') and index < len(self.archive_filenames):
                return self.archive_filenames[index]
            return self.original_archive_paths.get(index, item.text())

        return item.text()

    def _select_matching_source_files(self, list_widget, filter_text, list_type):
        """Select source list items whose path or filename contains the filter text."""
        list_widget.clearSelection()
        filter_text = filter_text.strip().lower()
        if not filter_text:
            return

        first_match = None
        for index in range(list_widget.count()):
            item = list_widget.item(index)
            if item is None:
                continue

            item_path = self._get_source_list_item_path(index, item, list_type)
            searchable = os.path.normpath(item_path).replace('\\', '/').lower()
            basename = os.path.basename(item_path).lower()
            if filter_text in searchable or filter_text in basename:
                item.setSelected(True)
                if first_match is None:
                    first_match = item

        if first_match is not None:
            list_widget.scrollToItem(first_match)

    def _reapply_raw_file_list_filter(self, *args):
        if hasattr(self, 'file_list_filter') and self.file_list_filter.text().strip():
            self._select_matching_source_files(self.file_list, self.file_list_filter.text(), 'raw')

    def toggle_file_path_display(self):
        """
        Toggle the display of file paths in the file list based on the show path checkbox.
        """
        show_path = self.show_path_chk.isChecked()
        
        # Update each item in the file list
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if item:
                current_text = item.text()
                
                if show_path:
                    # Show full path - if it's already a full path, keep it as is
                    if not os.path.isabs(current_text):
                        # If it's a relative path, try to make it absolute
                        # This assumes the file is in the current working directory or input directory
                        if hasattr(self, 'input_dir') and self.input_dir:
                            full_path = os.path.join(self.input_dir, current_text)
                            if os.path.exists(full_path):
                                item.setText(full_path)
                        else:
                            # Try current working directory
                            full_path = os.path.abspath(current_text)
                            if os.path.exists(full_path):
                                item.setText(full_path)
                else:
                    # Show only filename
                    filename = os.path.basename(current_text)
                    item.setText(filename)

        if self.file_list_filter.text().strip():
            self._select_matching_source_files(self.file_list, self.file_list_filter.text(), 'raw')

    def toggle_swath_pkl_path_display(self):
        """
        Toggle the display of file paths in the Swath PKL file list based on the show path checkbox.
        """
        show_path = self.show_swath_pkl_path_chk.isChecked()
        
        # Update each item in the Swath PKL file list
        for i in range(self.swath_pkl_file_list.count()):
            item = self.swath_pkl_file_list.item(i)
            if item:
                current_text = item.text()
                
                # Store the original path if not already stored
                if i not in self.original_swath_pkl_paths:
                    # If we don't have the original path stored, use the current text as original
                    self.original_swath_pkl_paths[i] = current_text
                
                if show_path:
                    # Show full path - use stored original path or current text
                    original_path = self.original_swath_pkl_paths.get(i, current_text)
                    if not os.path.isabs(original_path):
                        # If it's a relative path, try to make it absolute
                        if hasattr(self, 'input_dir') and self.input_dir:
                            full_path = os.path.join(self.input_dir, original_path)
                            if os.path.exists(full_path):
                                item.setText(full_path)
                            else:
                                item.setText(original_path)
                        else:
                            # Try current working directory
                            full_path = os.path.abspath(original_path)
                            if os.path.exists(full_path):
                                item.setText(full_path)
                            else:
                                item.setText(original_path)
                    else:
                        # Already an absolute path
                        item.setText(original_path)
                else:
                    # Show only filename
                    original_path = self.original_swath_pkl_paths.get(i, current_text)
                    filename = os.path.basename(original_path)
                    item.setText(filename)

        if self.swath_pkl_list_filter.text().strip():
            self._select_matching_source_files(
                self.swath_pkl_file_list, self.swath_pkl_list_filter.text(), 'swath_pkl'
            )

    def toggle_archive_path_display(self):
        """
        Toggle the display of file paths in the Archive PKL file list based on the show path checkbox.
        """
        show_path = self.show_archive_path_chk.isChecked()
        
        # Update each item in the archive file list
        for i in range(self.archive_file_list.count()):
            item = self.archive_file_list.item(i)
            if item:
                current_text = item.text()
                
                # Store the original path if not already stored
                if i not in self.original_archive_paths:
                    # If we don't have the original path stored, try to map from archive_filenames
                    if hasattr(self, 'archive_filenames') and i < len(self.archive_filenames):
                        self.original_archive_paths[i] = self.archive_filenames[i]
                    else:
                        self.original_archive_paths[i] = current_text
                
                if show_path:
                    original_path = self.original_archive_paths.get(i, current_text)
                    # Show full path
                    item.setText(original_path)
                else:
                    # Show only filename
                    original_path = self.original_archive_paths.get(i, current_text)
                    filename = os.path.basename(original_path)
                    item.setText(filename)

        if self.archive_list_filter.text().strip():
            self._select_matching_source_files(
                self.archive_file_list, self.archive_list_filter.text(), 'archive'
            )

    def store_swath_pkl_original_path(self, item):
        """
        Store the original path when a new item is added to the Swath PKL file list.
        """
        if item:
            # Find the index of the item
            for i in range(self.swath_pkl_file_list.count()):
                if self.swath_pkl_file_list.item(i) == item:
                    # Store the original path if not already stored
                    if i not in self.original_swath_pkl_paths:
                        self.original_swath_pkl_paths[i] = item.text()
                    break

    def update_save_plots_button_color(self):
        """
        Update the Export Analysis button style based on data availability.
        Bold orange text when data is available, default style when not.
        """
        has_data = False
        
        # Check if there's processed data (det dictionary has content)
        if hasattr(self, 'det') and self.det:
            has_data = True
        
        # Check if there's archive data
        if hasattr(self, 'det_archive') and self.det_archive:
            has_data = True
        
        # Check if there's data_new (from Swath PKL files)
        if hasattr(self, 'data_new') and self.data_new:
            has_data = True
        
        if has_data:
            self.save_all_plots_btn.setStyleSheet(self._GUIDE_BTN_STYLE)
        else:
            self.save_all_plots_btn.setStyleSheet("")

    def remove_selected_archive_files(self):
        """
        Remove selected archive files from the archive file list and data structures.
        """
        rows = sorted(self.archive_file_list.row(item) for item in self.archive_file_list.selectedItems())
        if not rows:
            return
        
        # Use full paths, not the displayed text, which depends on the Show Path checkbox
        paths = [self._get_source_list_item_path(i, self.archive_file_list.item(i), 'archive')
                 for i in range(self.archive_file_list.count())]
        removed_files = [os.path.basename(paths[row]) for row in rows]
        for row in reversed(rows):
            self.archive_file_list.takeItem(row)
            del paths[row]
        self.archive_filenames = paths
        self.original_archive_paths = dict(enumerate(paths))
        
        # det_archive is keyed by filename; keep it if a remaining archive has the same name
        remaining = {os.path.basename(path) for path in paths}
        for fname in removed_files:
            if fname not in remaining:
                self.det_archive.pop(fname, None)
        if not paths:
            self._uncheck_show_archive_data()
        
        self.update_log(f"Removed {len(removed_files)} archive file(s): {', '.join(removed_files)}")
        self._invalidate_decimation_cache()
        self.update_file_buttons()
        refresh_plot(self, call_source='remove_archive_files')

    def clear_all_archive_files(self, refresh=True):
        """
        Clear all archive files from the archive file list and data structures.
        """
        if self.archive_file_list.count() == 0:
            return
        
        self.archive_file_list.clear()
        self.det_archive = {}
        self.archive_filenames = []
        self.original_archive_paths = {}
        self._uncheck_show_archive_data()
        
        self.update_log("Cleared all archive files")
        self._invalidate_decimation_cache()
        self.update_file_buttons()
        if refresh:
            refresh_plot(self, call_source='clear_all_archive_files')

    def _uncheck_show_archive_data(self):
        """Uncheck Show archive data without scheduling a second, delayed refresh."""
        self.show_data_chk_arc.blockSignals(True)
        self.show_data_chk_arc.setChecked(False)
        self.show_data_chk_arc.blockSignals(False)

    def remove_selected_swath_pkl_files(self):
        """
        Remove selected Swath PKL files from the swath PKL file list and data structures.
        """
        rows = sorted(self.swath_pkl_file_list.row(item) for item in self.swath_pkl_file_list.selectedItems())
        if not rows:
            return
        
        # Use full paths, not the displayed text, which depends on the Show Path checkbox
        paths = [self._get_source_list_item_path(i, self.swath_pkl_file_list.item(i), 'swath_pkl')
                 for i in range(self.swath_pkl_file_list.count())]
        removed_paths = [paths[row] for row in rows]
        for row in reversed(rows):
            self.swath_pkl_file_list.takeItem(row)
            del paths[row]
        self.original_swath_pkl_paths = dict(enumerate(paths))
        self._drop_swath_pkl_data(removed_paths)
        
        removed_files = [os.path.basename(path) for path in removed_paths]
        self.update_log(f"Removed {len(removed_files)} Swath PKL file(s): {', '.join(removed_files)}")
        self.update_file_buttons()
        refresh_plot(self, call_source='remove_swath_pkl_files')

    def clear_all_swath_pkl_files(self, refresh=True):
        """
        Clear all Swath PKL files from the swath PKL file list and data structures.
        """
        n_files = self.swath_pkl_file_list.count()
        if n_files == 0:
            return
        
        self.swath_pkl_file_list.clear()
        self.original_swath_pkl_paths = {}
        self._drop_swath_pkl_data(list(self.swath_pkl_sources))
        
        self.update_log(f"Cleared {n_files} Swath PKL file(s)")
        self.update_file_buttons()
        if refresh:
            refresh_plot(self, call_source='clear_all_swath_pkl_files')

    def _drop_swath_pkl_data(self, pkl_paths):
        """Remove soundings loaded from these Swath PKL files from the plotted data.

        Soundings are stored under the source filename (e.g. .kmall), so they are kept
        when the same source is still loaded from another PKL or was parsed from raw.
        """
        removed = {self.swath_pkl_sources.pop(path) for path in pkl_paths if path in self.swath_pkl_sources}
        raw_names = {os.path.basename(str(self.file_list.item(i).data(1) or self.file_list.item(i).text()))
                     for i in range(self.file_list.count())}
        still_loaded = set(self.swath_pkl_sources.values()) | (raw_names & set(self.fnames_plotted_cov))
        kept = removed & still_loaded
        if kept:
            self.update_log(f"Soundings kept because the source is still loaded elsewhere: {', '.join(sorted(kept))}")
        drop = removed - still_loaded
        if not drop:
            return

        if isinstance(getattr(self, 'data_new', None), dict):
            left = [d for d in self.data_new.values() if swath_pkl_source_name(d) not in drop]
            self.data_new = dict(enumerate(left))

        fnames = (self.det or {}).get('fname') or []
        keep = [i for i, fname in enumerate(fnames) if fname not in drop]
        if len(keep) < len(fnames):
            clear_lasso_exclusions(self)  # exclusions are stored by sounding index
            if keep:
                n = len(fnames)
                for key, value in self.det.items():
                    if isinstance(value, list) and len(value) == n:
                        self.det[key] = [value[i] for i in keep]
            else:
                self.det = {}
        self._invalidate_decimation_cache()

    def remove_selected_spec_curves(self):
        """
        Remove selected specification curves from the spec file list and data structures.
        """
        selected_items = self.spec_file_list.selectedItems()
        if not selected_items:
            self.update_log("No specification curves selected for removal")
            return
        
        removed_files = []
        for item in selected_items:
            filename = item.text()
            removed_files.append(filename)
            # Remove from spec data structures
            if hasattr(self, 'spec') and filename in self.spec:
                del self.spec[filename]
            # Remove from spec colors
            if hasattr(self, 'spec_colors') and filename in self.spec_colors:
                del self.spec_colors[filename]
            # Remove full path mapping for settings export
            if hasattr(self, 'spec_source_paths') and filename in self.spec_source_paths:
                del self.spec_source_paths[filename]
            # Remove from file list widget
            self.spec_file_list.takeItem(self.spec_file_list.row(item))
        
        if removed_files:
            self.update_log(f"Removed {len(removed_files)} specification curve(s): {', '.join(removed_files)}")
            # Refresh plot to remove spec lines
            refresh_plot(self, call_source='remove_selected_spec_curves')

    def clear_all_spec_curves(self):
        """
        Remove all specification curves from the spec file list and data structures.
        """
        n_curves = self.spec_file_list.count()
        if n_curves == 0:
            self.update_log("No specification curves to remove")
            return

        self.spec_file_list.clear()
        self.spec = {}
        self.spec_colors = {}
        self.spec_source_paths = {}

        self.update_log(f"Removed all {n_curves} specification curve(s)")
        # Refresh plot to remove spec lines
        refresh_plot(self, call_source='clear_all_spec_curves')

    def _setup_param_search_controls(self):
        """Create parameter search controls shown on the Parameters plot tab."""
        row_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        def param_row(chk, *value_widgets):
            row = BoxLayout([chk, *value_widgets], 'h', False, row_align)
            row.setSpacing(4)
            row.setContentsMargins(0, 0, 0, 0)
            return row

        param_cond_lbl = Label('Show when', 55, 20, 'param_cond_lbl', row_align)
        param_cond_lbl.adjustSize()
        param_cond_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Fixed)
        self.param_cond_cbox = ComboBox(['ANY parameter matches', 'ALL parameters match'], 160, 20, 'param_cond_cbox',
                                        'Search for parameter changes that match ANY or ALL of the selections.\n\n'
                                        '"ANY parameter matches" will return every time a parameter change satisfies'
                                        'any of the checked search options.\n\n'
                                        '"ALL parameters match" will return only times where every checked search '
                                        'option is satisfied')
        param_cond_layout = BoxLayout([param_cond_lbl, self.param_cond_cbox], 'h', False, row_align)
        param_cond_layout.setSpacing(4)
        param_cond_layout.setContentsMargins(0, 0, 0, 0)

        self.p1_chk = CheckBox('Depth Mode:', False, 'ping_mode', 'Search by Depth Mode', 0, 20)
        self.p1_cbox = ComboBox(['All', 'Very Shallow', 'Shallow', 'Medium', 'Deep', 'Deeper', 'Very Deep',
                                 'Extra Deep', 'Extreme Deep'], 110, 20, 'param1_cbox',
                                'Depth Modes (not all modes apply for all models)')

        self.p2_chk = CheckBox('Swath Mode:', False, 'swath_mode', 'Search by Swath Mode', 0, 20)
        self.p2_cbox = ComboBox(['All', 'Single Swath', 'Dual Swath'], 110, 20, 'param2_cbox',
                                'Swath Modes (Dual Swath includes "Dynamic" and "Fixed" spacing)')

        self.p3_chk = CheckBox('Pulse Form:', False, 'pulse_form', 'Search by Pulse Form', 0, 20)
        self.p3_cbox = ComboBox(['All', 'CW', 'FM', 'Mixed'], 110, 20, 'param3_cbox', 'Pulse Form')

        self.p4_chk = CheckBox('Swath Angle:', False, 'swath_angle', 'Search by Swath Angle Limits', 0, 20)
        self.p4_cbox = ComboBox(['All', '<=', '>=', '=='], 40, 20, 'param4_cbox',
                                'Select swath angle limit search criterion')
        self.p4_tb = LineEdit('75', 50, 20, 'swath_angle_tb', 'Search by swath angle limit (0-75 deg, port/stbd)')
        self.p4_tb.setValidator(QDoubleValidator(0, 75.0, 1))

        self.p5_chk = CheckBox('Swath Coverage:', False, 'swath_cov', 'Search by Swath Coverage Limits', 0, 20)
        self.p5_cbox = ComboBox(['All', '<=', '>=', '=='], 40, 20, 'param5_cbox',
                                'Select swath coverage limit search criterion')
        self.p5_tb = LineEdit('20000', 60, 20, 'swath_cov_tb', 'Search by swath coverage limit (0-30000 m, port/stbd)')
        self.p5_tb.setValidator(QDoubleValidator(0, 30000.0, 1))

        self.p6_chk = CheckBox('Frequency:', False, 'frequency', 'Search by Frequency', 0, 20)
        self.p6_cbox = ComboBox(['All', '12 kHz', '30 kHz', '40-100 kHz', '70-100 kHz', '200 kHz', '300 kHz', '400 kHz'],
                                110, 20, 'param6_cbox', 'Frequency')

        self.p7_chk = CheckBox('Waterline', True, 'wl_z_m', 'Search by Waterline', 0, 20)
        self.p7_cbox = ComboBox(['All'], 90, 20, 'param7_cbox', 'Waterline (m, positive down from origin)')

        self.p8_chk = CheckBox('Array Offsets', True, 'array_xyz_m', 'Search by TX/RX Array Offsets (m)', 0, 20)
        self.p8_cbox = ComboBox(['All'], 90, 20, 'param8_cbox', 'TX/RX Array Offsets (m)')

        self.p9_chk = CheckBox('Pos. Offsets', True, 'pos_xyz_m', 'Search by Active Pos. Sys. offsets (m)', 0, 20)
        self.p9_cbox = ComboBox(['All'], 90, 20, 'param9_cbox', 'Active Position System Offsets (m)')

        self.param_search_btn = PushButton('Update Search', 100, 20, 'param_search_btn',
                                           'Search acquisition parameters for settings specified above.\n\n'
                                           'Results reflect the first ping time(s) when settings match the selected '
                                           'search options (i.e., the first ping and after any changes that match).\n\n'
                                           'ALL changes will be shown by default if no settings are specified.\n\n'
                                           'If individual settings are selected, the results can be further filtered by'
                                           'matching ANY or ALL selections:\n\n'
                                           '  a) ANY selected parameter matches (e.g., any time Depth Mode is changed '
                                           '  to Deep *and* any time Swath Mode is changed to Dual Swath), or\n\n'
                                           '  b) ALL selected parameters match (e.g., only times when a change has'
                                           '  been made so the Depth Mode is Deep *and* Swath Mode is Dual Swath\n\n'
                                           'Results are shown in the Runtime Parameter Log table below.')

        self.save_param_log_btn = PushButton('Save Search Log', 100, 20, 'param_log_save_btn',
                                             'Save the current parameter table to a CSV or text file')

        top_row = QtWidgets.QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.addLayout(param_cond_layout)
        top_row.addStretch(1)
        top_row.addWidget(self.param_search_btn)
        top_row.addWidget(self.save_param_log_btn)

        runtime_row1 = QtWidgets.QHBoxLayout()
        runtime_row1.setContentsMargins(0, 0, 0, 0)
        runtime_row1.addLayout(param_row(self.p1_chk, self.p1_cbox))
        runtime_row1.addSpacing(16)
        runtime_row1.addLayout(param_row(self.p3_chk, self.p3_cbox))
        runtime_row1.addSpacing(16)
        runtime_row1.addLayout(param_row(self.p2_chk, self.p2_cbox))
        runtime_row1.addStretch(1)

        runtime_row2 = QtWidgets.QHBoxLayout()
        runtime_row2.setContentsMargins(0, 0, 0, 0)
        runtime_row2.addLayout(param_row(self.p4_chk, self.p4_cbox, self.p4_tb))
        runtime_row2.addSpacing(16)
        runtime_row2.addLayout(param_row(self.p5_chk, self.p5_cbox, self.p5_tb))
        runtime_row2.addSpacing(16)
        runtime_row2.addLayout(param_row(self.p6_chk, self.p6_cbox))
        runtime_row2.addStretch(1)

        runtime_layout = QtWidgets.QVBoxLayout()
        runtime_layout.setContentsMargins(0, 0, 0, 0)
        runtime_layout.setSpacing(4)
        runtime_layout.addLayout(runtime_row1)
        runtime_layout.addLayout(runtime_row2)

        install_layout = QtWidgets.QHBoxLayout()
        install_layout.setContentsMargins(0, 0, 0, 0)
        install_layout.addLayout(param_row(self.p7_chk, self.p7_cbox))
        install_layout.addSpacing(16)
        install_layout.addLayout(param_row(self.p8_chk, self.p8_cbox))
        install_layout.addSpacing(16)
        install_layout.addLayout(param_row(self.p9_chk, self.p9_cbox))
        install_layout.addStretch(1)
        install_search_gb = GroupBox('Installation Parameters', install_layout, False, False, 'install_search_gb')

        param_search_layout = QtWidgets.QVBoxLayout()
        param_search_layout.setContentsMargins(4, 4, 4, 4)
        param_search_layout.setSpacing(6)
        param_search_layout.addLayout(top_row)
        param_search_layout.addLayout(runtime_layout)
        param_search_layout.addWidget(install_search_gb)

        self.param_search_gb = GroupBox('Search Parameters', param_search_layout,
                                        True, False, 'param_search_gb')
        self.param_search_gb.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                           QtWidgets.QSizePolicy.Policy.Fixed)

    def set_center_layout(self):
        """
        Set up the center panel layout containing all the plotting canvases and toolbars.
        
        This layout includes multiple matplotlib figures for different plot types:
        - Swath coverage plot (main plot)
        - Backscatter plot
        - Ping mode plot
        - Pulse form plot
        - Swath mode plot
        - Frequency plot
        - Data rate plot
        - Timing plot
        
        Each plot has its own canvas, figure, and navigation toolbar.
        """
        # Main swath coverage plot setup
        self.swath_canvas_height = 14
        self.swath_canvas_width = 12
        self.swath_figure = Figure(figsize=(self.swath_canvas_width, self.swath_canvas_height))  # figure instance
        self.swath_canvas = ResizableFigureCanvas(self.swath_figure)  # canvas widget that displays the figure
        self.swath_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                        QtWidgets.QSizePolicy.Policy.Expanding)
        self.swath_toolbar = NavigationToolbar(self.swath_canvas, self)  # swath plot toolbar
        self.swath_layout = BoxLayout([self.swath_toolbar, self.swath_canvas], 'v')

        # Backscatter plot setup
        self.backscatter_canvas_height = 14
        self.backscatter_canvas_width = 12
        self.backscatter_figure = Figure(figsize=(self.backscatter_canvas_width, self.backscatter_canvas_height))
        self.backscatter_canvas = ResizableFigureCanvas(self.backscatter_figure)
        self.backscatter_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                              QtWidgets.QSizePolicy.Policy.Expanding)
        self.backscatter_toolbar = NavigationToolbar(self.backscatter_canvas, self)
        self.backscatter_layout = BoxLayout([self.backscatter_toolbar, self.backscatter_canvas], 'v')

        # Ping mode plot setup
        self.pingmode_canvas_height = 14
        self.pingmode_canvas_width = 12
        self.pingmode_figure = Figure(figsize=(self.pingmode_canvas_width, self.pingmode_canvas_height))
        self.pingmode_canvas = ResizableFigureCanvas(self.pingmode_figure)
        self.pingmode_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                           QtWidgets.QSizePolicy.Policy.Expanding)
        self.pingmode_toolbar = NavigationToolbar(self.pingmode_canvas, self)
        self.pingmode_layout = BoxLayout([self.pingmode_toolbar, self.pingmode_canvas], 'v')

        # Pulse form plot setup
        self.pulseform_canvas_height = 14
        self.pulseform_canvas_width = 12
        self.pulseform_figure = Figure(figsize=(self.pulseform_canvas_width, self.pulseform_canvas_height))
        self.pulseform_canvas = ResizableFigureCanvas(self.pulseform_figure)
        self.pulseform_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                            QtWidgets.QSizePolicy.Policy.Expanding)
        self.pulseform_toolbar = NavigationToolbar(self.pulseform_canvas, self)
        self.pulseform_layout = BoxLayout([self.pulseform_toolbar, self.pulseform_canvas], 'v')

        # Swath mode plot setup
        self.swathmode_canvas_height = 14
        self.swathmode_canvas_width = 12
        self.swathmode_figure = Figure(figsize=(self.swathmode_canvas_width, self.swathmode_canvas_height))
        self.swathmode_canvas = ResizableFigureCanvas(self.swathmode_figure)
        self.swathmode_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                            QtWidgets.QSizePolicy.Policy.Expanding)
        self.swathmode_toolbar = NavigationToolbar(self.swathmode_canvas, self)
        self.swathmode_layout = BoxLayout([self.swathmode_toolbar, self.swathmode_canvas], 'v')

        # Frequency plot setup
        self.frequency_canvas_height = 14
        self.frequency_canvas_width = 12
        self.frequency_figure = Figure(figsize=(self.frequency_canvas_width, self.frequency_canvas_height))
        self.frequency_canvas = ResizableFigureCanvas(self.frequency_figure)
        self.frequency_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                            QtWidgets.QSizePolicy.Policy.Expanding)
        self.frequency_toolbar = NavigationToolbar(self.frequency_canvas, self)
        self.frequency_layout = BoxLayout([self.frequency_toolbar, self.frequency_canvas], 'v')

        # Speed plot setup
        self.speed_canvas_height = 14
        self.speed_canvas_width = 12
        self.speed_figure = Figure(figsize=(self.speed_canvas_width, self.speed_canvas_height))
        self.speed_canvas = ResizableFigureCanvas(self.speed_figure)
        self.speed_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                        QtWidgets.QSizePolicy.Policy.Expanding)
        self.speed_toolbar = NavigationToolbar(self.speed_canvas, self)
        self.speed_layout = BoxLayout([self.speed_toolbar, self.speed_canvas], 'v')

        # Data rate plot setup (smaller size for secondary plots)
        self.data_canvas_height = 10
        self.data_canvas_width = 10
        self.data_figure = Figure(figsize=(self.data_canvas_width, self.data_canvas_height))
        self.data_canvas = ResizableFigureCanvas(self.data_figure)
        self.data_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                       QtWidgets.QSizePolicy.Policy.Expanding)
        self.data_toolbar = NavigationToolbar(self.data_canvas, self)
        self.x_max_data = 0.0
        self.y_max_data = 0.0
        self.data_layout = BoxLayout([self.data_toolbar, self.data_canvas], 'v')

        # Data timing plot setup (smaller size for secondary plots)
        self.time_canvas_height = 10
        self.time_canvas_width = 10
        self.time_figure = Figure(figsize=(self.time_canvas_width, self.time_canvas_height))
        self.time_canvas = ResizableFigureCanvas(self.time_figure)
        self.time_canvas.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                       QtWidgets.QSizePolicy.Policy.Expanding)
        self.time_toolbar = NavigationToolbar(self.time_canvas, self)
        self.x_max_time = 0.0
        self.y_max_time = 0.0
        self.time_layout = BoxLayout([self.time_toolbar, self.time_canvas], 'v')

        # Parameter search controls and table for the Parameters tab
        self._setup_param_search_controls()

        self.param_table = QtWidgets.QTableWidget()
        self.param_table.setObjectName('param_table')
        self.param_table.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                       QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        configure_param_table(self)

        param_table_layout = QtWidgets.QVBoxLayout()
        param_table_layout.setContentsMargins(0, 0, 0, 0)
        param_table_layout.addWidget(self.param_table, 1)
        param_log_gb = GroupBox('Runtime Parameter Log', param_table_layout, False, False, 'param_log_gb')

        self.param_layout = QtWidgets.QVBoxLayout()
        self.param_layout.setContentsMargins(0, 0, 0, 0)
        self.param_layout.addWidget(self.param_search_gb)
        self.param_layout.addWidget(param_log_gb, 1)

        # set up tabs
        self.plot_tabs = QtWidgets.QTabWidget()
        self.plot_tabs.setStyleSheet("background-color: none")
        self.plot_tabs.setMinimumWidth(0)
        self.plot_tabs.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)

        # set up tab 1: swath coverage
        self.plot_tab1 = QtWidgets.QWidget()
        self.plot_tab1.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab1_layout = self.swath_layout
        self.plot_tab1.setLayout(self.plot_tab1_layout)

        # set up tab 2: backscatter
        self.plot_tab2 = QtWidgets.QWidget()
        self.plot_tab2.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab2_layout = self.backscatter_layout
        self.plot_tab2.setLayout(self.plot_tab2_layout)

        # set up tab 3: ping mode
        self.plot_tab3 = QtWidgets.QWidget()
        self.plot_tab3.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab3_layout = self.pingmode_layout
        self.plot_tab3.setLayout(self.plot_tab3_layout)

        # set up tab 4: pulse form
        self.plot_tab4 = QtWidgets.QWidget()
        self.plot_tab4.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab4_layout = self.pulseform_layout
        self.plot_tab4.setLayout(self.plot_tab4_layout)

        # set up tab 5: swath mode
        self.plot_tab5 = QtWidgets.QWidget()
        self.plot_tab5.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab5_layout = self.swathmode_layout
        self.plot_tab5.setLayout(self.plot_tab5_layout)

        # set up tab 6: frequency
        self.plot_tab6 = QtWidgets.QWidget()
        self.plot_tab6.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab6_layout = self.frequency_layout
        self.plot_tab6.setLayout(self.plot_tab6_layout)

        # set up tab 7: speed
        self.plot_tab_speed = QtWidgets.QWidget()
        self.plot_tab_speed.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                          QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab_speed_layout = self.speed_layout
        self.plot_tab_speed.setLayout(self.plot_tab_speed_layout)

        # set up tab 8: data rate
        self.plot_tab7 = QtWidgets.QWidget()
        self.plot_tab7.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab7_layout = self.data_layout
        self.plot_tab7.setLayout(self.plot_tab7_layout)

        # set up tab 9: timing
        self.plot_tab8 = QtWidgets.QWidget()
        self.plot_tab8.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                                    QtWidgets.QSizePolicy.Policy.MinimumExpanding)
        self.plot_tab8_layout = self.time_layout
        self.plot_tab8.setLayout(self.plot_tab8_layout)

        # set up tab 10: runtime parameters
        self.plot_tab9 = QtWidgets.QWidget()
        self.plot_tab9.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                     QtWidgets.QSizePolicy.Policy.Expanding)
        self.plot_tab9_layout = self.param_layout
        self.plot_tab9.setLayout(self.plot_tab9_layout)

        # add tabs to tab layout
        self.plot_tabs.addTab(self.plot_tab1, 'Depth')
        self.plot_tabs.addTab(self.plot_tab2, 'Backscatter')
        self.plot_tabs.addTab(self.plot_tab3, 'Depth Mode')
        self.plot_tabs.addTab(self.plot_tab4, 'Pulse Form')
        self.plot_tabs.addTab(self.plot_tab5, 'Swath Mode')
        self.plot_tabs.addTab(self.plot_tab6, 'Frequency')
        self.plot_tabs.addTab(self.plot_tab_speed, 'Speed')
        self.plot_tabs.addTab(self.plot_tab7, 'Data Rate')
        self.plot_tabs.addTab(self.plot_tab8, 'Timing')
        self.plot_tabs.addTab(self.plot_tab9, 'Parameters')
        self.speed_tab_index = self.plot_tabs.indexOf(self.plot_tab_speed)
        self.timing_tab_index = self.plot_tabs.indexOf(self.plot_tab8)
        self.parameters_tab_index = self.plot_tabs.indexOf(self.plot_tab9)

        # About This Program tab (always visible; last in the center column)
        self.plot_tab_about = self._build_about_program_tab()
        self.about_tab_index = self.plot_tabs.addTab(self.plot_tab_about, 'About This Program')
        self.extract_timing_chk.toggled.connect(lambda: update_timing_tab_visibility(self))
        update_timing_tab_visibility(self)
        update_parameters_tab_visibility(self)
        update_speed_tab_visibility(self)
        # Start on About; Depth is selected after coverage calc or analysis-group import
        self.plot_tabs.setCurrentIndex(self.about_tab_index)

        self.center_layout = BoxLayout([self.plot_tabs], 'v')
        # Matplotlib canvases default to large minimum sizes from figure inches * dpi.
        for canvas in (self.swath_canvas, self.backscatter_canvas, self.pingmode_canvas,
                       self.pulseform_canvas, self.swathmode_canvas, self.frequency_canvas,
                       self.speed_canvas, self.data_canvas, self.time_canvas):
            canvas.setMinimumSize(0, 0)
        for toolbar in (self.swath_toolbar, self.backscatter_toolbar, self.pingmode_toolbar,
                        self.pulseform_toolbar, self.swathmode_toolbar, self.frequency_toolbar,
                        self.speed_toolbar, self.data_toolbar, self.time_toolbar):
            toolbar.setMinimumWidth(0)
        # self.center_layout.addStretch()

    @staticmethod
    def _program_freeze_date_text():
        """Return freeze/build date for the About tab (exe mtime when frozen)."""
        if getattr(sys, 'frozen', False):
            try:
                ts = os.path.getmtime(sys.executable)
                return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d')
            except OSError:
                return 'Unknown'
        return 'Not frozen (running from source)'

    def _resolve_media_file(self, filename):
        """Resolve a media asset for source runs and PyInstaller bundles."""
        candidates = [
            os.path.join(self.media_path, filename),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media', filename),
        ]
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass:
            candidates.insert(0, os.path.join(meipass, 'media', filename))
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return candidates[0]

    def _build_about_program_tab(self):
        """Build the About This Program center-column tab."""
        tab = QtWidgets.QWidget()
        tab.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding,
                          QtWidgets.QSizePolicy.Policy.MinimumExpanding)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)

        content = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(content)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        # MAC logo
        logo_label = QtWidgets.QLabel()
        logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo_path = self._resolve_media_file('mac.png')
        pixmap = QtGui.QPixmap(logo_path)
        if not pixmap.isNull():
            max_w = 280
            if pixmap.width() > max_w:
                pixmap = pixmap.scaledToWidth(max_w, Qt.TransformationMode.SmoothTransformation)
            logo_label.setPixmap(pixmap)
        else:
            logo_label.setText('MAC')
            logo_label.setStyleSheet('font-size: 28px; font-weight: bold;')
        layout.addWidget(logo_label)

        title = QtWidgets.QLabel('Swath Coverage Plotter')
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet('font-size: 22px; font-weight: bold; margin-top: 8px;')
        layout.addWidget(title)

        version = QtWidgets.QLabel(f'Version {__version__}')
        version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        version.setStyleSheet('font-size: 14px;')
        layout.addWidget(version)

        freeze = QtWidgets.QLabel(f'Frozen: {self._program_freeze_date_text()}')
        freeze.setAlignment(Qt.AlignmentFlag.AlignCenter)
        freeze.setStyleSheet('font-size: 13px; color: #bbbbbb;')
        layout.addWidget(freeze)

        developers = QtWidgets.QLabel(
            'Developers: Kevin Jerram (kjerram@ccom.unh.edu) and '
            'Paul Johnson (pjohnson@ccom.unh.edu)'
        )
        developers.setAlignment(Qt.AlignmentFlag.AlignCenter)
        developers.setWordWrap(True)
        developers.setStyleSheet('font-size: 13px; margin-top: 4px;')
        layout.addWidget(developers)

        body = QtWidgets.QLabel()
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setOpenExternalLinks(True)
        body.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        body.setStyleSheet('font-size: 13px; line-height: 1.4; margin-top: 16px;')
        body.setText(
            '<p>A comprehensive toolkit for analyzing swath coverage data from Kongsberg multibeam systems.</p>'
            '<p>KMALL file reading is based on code from Val Schmidt, available at '
            '<a href="https://github.com/valschmidt/kmall">https://github.com/valschmidt/kmall</a>.</p>'
            '<p>GSF file reading is from the Community Multibeam Toolkit, available at '
            '<a href="https://github.com/oceanmapping/mbtoolkit">https://github.com/oceanmapping/mbtoolkit</a>.</p>'
            '<p>Developed at the Center for Coastal and Ocean Mapping (CCOM) / Joint Hydrographic Center (JHC), '
            'University of New Hampshire.</p>'
            '<p>This work was supported by the National Science Foundation under:</p>'
            '<ul>'
            '<li>Award #1933720 — <i>Collaborative Research: Optimization of the Multibeam Sonar Systems of the '
            'U.S. Academic Fleet through Coordinated System Testing, Tool Development, and Community Outreach</i></li>'
            '<li>Award #2614984 — <i>Advancing U.S. Leadership in Seafloor Mapping Technology for the '
            'Academic Research Fleet</i></li>'
            '</ul>'
        )
        layout.addWidget(body)
        layout.addStretch(1)

        scroll.setWidget(content)
        tab_layout = QtWidgets.QVBoxLayout(tab)
        tab_layout.setContentsMargins(0, 0, 0, 0)
        tab_layout.addWidget(scroll)
        return tab

    
    def set_right_layout(self):
        # set right layout with swath plot controls
        # add text boxes for system, ship, cruise
        
        # Export Gap Filler button (exports current trend from Trend tab)
        self.export_gf_btn = PushButton('Export Gap Filler', 100, 20, 'export_gf_btn',
                                             'Export text file of swath coverage trend for Gap Filler import')
        title_lbl_w = 80
        model_tb_lbl = Label('Model:', width=title_lbl_w,
                             alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        model_tb_lbl.setFixedWidth(title_lbl_w)
        self.model_cbox = ComboBox(self.model_list, 120, 20, 'model_cbox', 'Select the model')
        self.show_model_chk = CheckBox('', True, 'show_model_chk', 'Show model in plot title')

        ship_tb_lbl = Label('Ship name:', width=title_lbl_w,
                            alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        ship_tb_lbl.setFixedWidth(title_lbl_w)
        self.ship_tb = LineEdit('R/V Unsinkable II', 120, 20, 'ship_tb', 'Enter the ship name')
        self.show_ship_chk = CheckBox('', True, 'show_ship_chk', 'Show ship name in plot title')

        cruise_tb_lbl = Label('Description:', width=title_lbl_w,
                              alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        cruise_tb_lbl.setFixedWidth(title_lbl_w)
        self.cruise_tb = LineEdit('A 3-hour tour', 120, 20, 'cruise_tb', 'Enter the description')
        self.show_cruise_chk = CheckBox('', True, 'show_cruise_chk', 'Show cruise in plot title')

        title_grid = QtWidgets.QGridLayout()
        title_grid.setContentsMargins(4, 4, 4, 4)
        title_grid.setHorizontalSpacing(6)
        title_grid.setVerticalSpacing(4)
        show_hdr = Label('Show', 36, 20, 'title_show_hdr',
                         (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter))
        title_grid.addWidget(show_hdr, 0, 2)
        title_grid.addWidget(model_tb_lbl, 1, 0)
        title_grid.addWidget(self.model_cbox, 1, 1)
        title_grid.addWidget(self.show_model_chk, 1, 2, alignment=Qt.AlignmentFlag.AlignCenter)
        title_grid.addWidget(ship_tb_lbl, 2, 0)
        title_grid.addWidget(self.ship_tb, 2, 1)
        title_grid.addWidget(self.show_ship_chk, 2, 2, alignment=Qt.AlignmentFlag.AlignCenter)
        title_grid.addWidget(cruise_tb_lbl, 3, 0)
        title_grid.addWidget(self.cruise_tb, 3, 1)
        title_grid.addWidget(self.show_cruise_chk, 3, 2, alignment=Qt.AlignmentFlag.AlignCenter)
        title_grid.setColumnStretch(1, 1)

        self.custom_info_gb = GroupBox('Plot title', title_grid, True, False, 'custom_info_gb')
        self.custom_info_gb.setToolTip('Add system/cruise info for the plot title; parsed system info is used if available')

        # add depth reference options and groupbox
        self.ref_cbox = ComboBox(self.depth_ref_list, 100, 20, 'ref_cbox',
                                 'Select the reference for plotting depth and acrosstrack distance\n\n'
                                 'As parsed, .all depths are referenced to the TX array and .kmall depths are '
                                 'referenced to the mapping system origin in SIS\n\n'
                                 'Waterline reference is appropriate for normal surface vessel data; '
                                 'other options are available for special cases (e.g., underwater vehicles or '
                                 'troubleshooting installation offset discrepancies)\n\n'
                                 'Overview of adjustments:\n\nWaterline: change reference to the waterline '
                                 '(.all: shift Y and Z ref from TX array to origin, then Z ref to waterline; '
                                 '.kmall: shift Z ref from origin to waterline)\n\n'
                                 'Origin: change reference to the mapping system origin '
                                 '(.all: shift Y and Z ref from TX array to origin; .kmall: no change)\n\n'
                                 'TX Array: change reference to the TX array reference point '
                                 '(.all: no change; .kmall: shift Y and Z ref from origin to TX array)\n\n'
                                 'Raw: use the native depths and acrosstrack distances parsed from the file '
                                 '(.all: referenced to TX array; .kmall: referenced to mapping system origin)')

        depth_ref_lbl = Label('Reference data to:', 110, 20, 'depth_ref_lbl',
                              (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        depth_ref_lbl.setFixedWidth(110)
        depth_ref_layout = BoxLayout([depth_ref_lbl, self.ref_cbox], 'h')

        # add point color options for swath data (was new data)
        self.show_data_chk = CheckBox('Swath Data', True, 'show_data_chk', 'Show swath data')
        self.new_data_color_by_type_radio = RadioButton('Color by Data', True, 'new_data_color_by_type_radio', 
                                                       'Color swath data according to the tab type (depth, backscatter, depth mode, etc.)')
        self.new_data_single_color_radio = RadioButton('Single Color', False, 'new_data_single_color_radio',
                                                      'Use a single color for all swath data')
        self.new_data_color_btn = PushButton('Select Color', 80, 20, 'new_data_color_btn', 'Select solid color for swath data')
        self.new_data_color_btn.setEnabled(False)  # disable until 'Single color' is selected
        new_data_color_layout = BoxLayout([self.new_data_color_by_type_radio, self.new_data_single_color_radio, self.new_data_color_btn], 'v')
        cbox_layout_new = BoxLayout([self.show_data_chk, new_data_color_layout], 'v')

        # add point color options for archive data
        self.show_data_chk_arc = CheckBox('Archive data', False, 'show_data_chk_arc', 'Show archive data')
        self.archive_data_color_by_type_radio = RadioButton('Color by Data', False, 'archive_data_color_by_type_radio',
                                                           'Color archive data according to the tab type (depth, backscatter, depth mode, etc.)')
        self.archive_data_single_color_radio = RadioButton('Single Color', True, 'archive_data_single_color_radio',
                                                          'Use a single color for all archive data')
        self.archive_data_color_btn = PushButton('Select Color', 80, 20, 'archive_data_color_btn', 'Select solid color for archive data')
        self.archive_data_color_btn.setEnabled(True)  # enabled since single color is default
        # Set default archive color to light grey
        self.color_arc = QtGui.QColor('lightGray')
        archive_data_color_layout = BoxLayout([self.archive_data_color_by_type_radio, self.archive_data_single_color_radio, self.archive_data_color_btn], 'v')
        cbox_layout_arc = BoxLayout([self.show_data_chk_arc, archive_data_color_layout], 'v')
        swath_col = QtWidgets.QWidget()
        swath_col.setLayout(cbox_layout_new)
        arc_col = QtWidgets.QWidget()
        arc_col.setLayout(cbox_layout_arc)
        cmode_layout = BoxLayout([swath_col, arc_col], 'h')

        # add selection for data to plot last (on top)
        top_data_lbl = Label('Plot on top:', width=90,
                             alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        top_data_lbl.setFixedWidth(90)
        self.top_data_cbox = ComboBox(self.top_data_list, 110, 20, 'top_data_cbox',
                                      'Select the loaded dataset to plot last (on top)\n\n'
                                      'NOTE: the colorbar or legend, if shown, will correspond to the "top" dataset; '
                                      'the colorbar or legend may not clearly represent all data shown if '
                                      'a) the option to apply color modes to data plots is checked, and '
                                      'b) the new and archive color modes do not match.')
        top_data_layout = BoxLayout([top_data_lbl, self.top_data_cbox], 'h')

        data_layers_gb = GroupBox(
            'Data layers',
            BoxLayout([depth_ref_layout, cmode_layout, top_data_layout], 'v'),
            False, False, 'data_layers_gb')

        # add color limit options
        clim_cbox_lbl = Label('Scale colormap to:', width=110,
                              alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        clim_cbox_lbl.setFixedWidth(110)
        self.clim_cbox = ComboBox(self.clim_list, 120, 20, 'clim_cbox',
                                  'Scale the colormap limits to fit all unfiltered data, user-filtered '
                                  'data (e.g., masked for depth or backscatter), or fixed values.\n\n'
                                  'If the same color mode is used for new and archive data, then the colormap '
                                  'and its limits are scaled to all plotted data according to the selected '
                                  'colormap limit scheme.\n\n'
                                  'If different color modes are used, the colormap and its limits are scaled '
                                  'to the dataset plotted last (on top) according to the selected colormap '
                                  'limit scheme.\n\n'
                                  'Note: The order of plotting can be reversed by the user, e.g., to '
                                  'plot archive data on top.')
        clim_options_layout = BoxLayout([clim_cbox_lbl, self.clim_cbox], 'h')
        data_rate_cmap_lbl = Label('Colormap:', width=90,
                                   alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        data_rate_cmap_lbl.setFixedWidth(90)
        self.data_rate_cmap_cbox = ComboBox(
            ['Depth', 'Backscatter', 'Depth Mode', 'Pulse Form', 'Swath Mode', 'Frequency'],
            120, 20, 'data_rate_cmap_cbox',
            'Select the variable used to color points on the Data Rate and Ping Interval plots.'
        )
        data_rate_cmap_layout = BoxLayout([data_rate_cmap_lbl, self.data_rate_cmap_cbox], 'h')

        # add fixed color limit options
        min_clim_lbl = Label('Min:', width=40,
                             alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.min_clim_tb = LineEdit(str(self.clim_last_user['depth'][0]), 50, 20, 'min_clim_tb',
                                    'Set the minimum color limit (used when Scale colormap to is Fixed limits)')
        max_clim_lbl = Label('Max:', width=40,
                             alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.max_clim_tb = LineEdit(str(self.clim_last_user['depth'][1]), 50, 20, 'max_clim_tb',
                                    'Set the maximum color limit (used when Scale colormap to is Fixed limits)')
        self.min_clim_tb.setValidator(QDoubleValidator(-1*np.inf, np.inf, 2))
        self.max_clim_tb.setValidator(QDoubleValidator(-1*np.inf, np.inf, 2))
        clim_lim_layout = BoxLayout([min_clim_lbl, self.min_clim_tb, max_clim_lbl, self.max_clim_tb], 'h')
        color_scale_gb = GroupBox(
            'Color scale',
            BoxLayout([clim_options_layout, clim_lim_layout], 'v'),
            False, False, 'color_scale_gb')

        # add point size and opacity comboboxes
        self.pt_size_cbox = ComboBox([str(pt) for pt in range(1,11)], 45, 20, 'pt_size_cbox', 'Select point size')
        self.pt_size_cbox.setCurrentIndex(4)
        pt_size_lbl = Label('Point size:', width=64,
                            alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        pt_size_lbl.setFixedWidth(64)
        pt_size_layout = BoxLayout([pt_size_lbl, self.pt_size_cbox], 'h')

        pt_alpha_lbl = Label('Opacity (%):', width=72,
                             alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        pt_alpha_lbl.setFixedWidth(72)
        self.pt_alpha_cbox = ComboBox([str(10 * pt) for pt in range(1,11)], 45, 20, 'pt_alpha_cbox', 'Select opacity')
        self.pt_alpha_cbox.setCurrentIndex(self.pt_alpha_cbox.count() - 1)
        pt_alpha_layout = BoxLayout([pt_alpha_lbl, self.pt_alpha_cbox], 'h')
        pt_param_gb = GroupBox(
            'Point style',
            BoxLayout([pt_alpha_layout, pt_size_layout], 'h'),
            False, False, 'pt_param_gb')

        # add custom plot axis limits
        axis_lbl_w = 80
        min_z_lbl = Label('Depth min:', width=axis_lbl_w,
                          alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        min_z_lbl.setFixedWidth(axis_lbl_w)
        max_z_lbl = Label('Depth max:', width=axis_lbl_w,
                          alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        max_z_lbl.setFixedWidth(axis_lbl_w)
        max_x_lbl = Label('Swath width:', width=axis_lbl_w,
                          alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        max_x_lbl.setFixedWidth(axis_lbl_w)
        max_dr_lbl = Label('Data rate:', width=axis_lbl_w,
                           alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        max_dr_lbl.setFixedWidth(axis_lbl_w)
        max_pi_lbl = Label('Ping int.:', width=axis_lbl_w,
                           alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        max_pi_lbl.setFixedWidth(axis_lbl_w)

        self.min_z_tb = LineEdit('', 50, 20, 'min_z_tb', 'Set the minimum depth of the plot')
        self.min_z_tb.setValidator(QDoubleValidator(0, 15000, 2))
        self.max_z_tb = LineEdit('', 50, 20, 'max_z_tb', 'Set the maximum depth of the plot')
        self.max_z_tb.setValidator(QDoubleValidator(0, 15000, 2))

        def update_max_z_validator():
            if self.min_z_tb.text():
                try:
                    min_val = float(self.min_z_tb.text())
                    self.max_z_tb.setValidator(QDoubleValidator(min_val, 15000, 2))
                except ValueError:
                    pass

        def update_min_z_validator():
            if self.max_z_tb.text():
                try:
                    max_val = float(self.max_z_tb.text())
                    self.min_z_tb.setValidator(QDoubleValidator(0, max_val, 2))
                except ValueError:
                    pass

        self.min_z_tb.textChanged.connect(update_max_z_validator)
        self.max_z_tb.textChanged.connect(update_min_z_validator)

        self.max_x_tb = LineEdit('', 50, 20, 'max_x_tb', 'Set the maximum width of the plot')
        self.max_x_tb.setValidator(QDoubleValidator(0, 30000, 2))
        self.max_dr_tb = LineEdit('', 50, 20, 'max_dr_tb', 'Set the maximum data rate of the plot')
        self.max_dr_tb.setValidator(QDoubleValidator(0, np.inf, 2))
        self.max_pi_tb = LineEdit('', 50, 20, 'max_pi_tb', 'Set the maximum ping interval of the plot')
        self.max_pi_tb.setValidator(QDoubleValidator(0, np.inf, 2))

        axis_grid = QtWidgets.QGridLayout()
        axis_grid.setContentsMargins(4, 4, 4, 4)
        axis_grid.setHorizontalSpacing(6)
        axis_grid.setVerticalSpacing(4)
        axis_grid.addWidget(min_z_lbl, 0, 0)
        axis_grid.addWidget(self.min_z_tb, 0, 1)
        axis_grid.addWidget(max_z_lbl, 0, 2)
        axis_grid.addWidget(self.max_z_tb, 0, 3)
        axis_grid.addWidget(max_x_lbl, 1, 0)
        axis_grid.addWidget(self.max_x_tb, 1, 1)
        axis_grid.addWidget(max_dr_lbl, 2, 0)
        axis_grid.addWidget(self.max_dr_tb, 2, 1)
        axis_grid.addWidget(max_pi_lbl, 2, 2)
        axis_grid.addWidget(self.max_pi_tb, 2, 3)
        self.plot_lim_gb = GroupBox('Axis limits', axis_grid, True, False, 'plot_lim_gb')
        self.plot_lim_gb.setToolTip('Override automatic axis scaling for depth, swath width, data rate, and ping interval.')

        # add custom swath angle limits
        min_angle_lbl = Label('Min:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        max_angle_lbl = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_angle_tb = LineEdit('0', 40, 20, 'min_angle_tb', 'Set the minimum angle to plot (<= max angle)')
        self.max_angle_tb = LineEdit('75', 40, 20, 'max_angle_tb', 'Set the maximum angle to plot (>= min angle)')
        angle_layout = BoxLayout([min_angle_lbl, self.min_angle_tb, max_angle_lbl, self.max_angle_tb], 'h')
        self.angle_gb = GroupBox('Angle (deg)', angle_layout, True, False, 'angle_gb')
        self.angle_gb.setToolTip('Hide soundings based on nominal swath angles calculated from depths and '
                                 'acrosstrack distances; these swath angles may differ slightly from RX beam '
                                 'angles (w.r.t. RX array) due to installation, attitude, and refraction.')
        self.min_angle_tb.setValidator(QDoubleValidator(0, float(self.max_angle_tb.text()), 2))
        self.max_angle_tb.setValidator(QDoubleValidator(float(self.min_angle_tb.text()), np.inf, 2))

        # add custom depth limits
        min_depth_lbl = Label('Min Depth (m):', alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        max_depth_lbl = Label('Max Depth (m):', alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_depth_tb = LineEdit('0', 40, 20, 'min_depth_tb', 'Min depth of the swath data')
        self.min_depth_arc_tb = LineEdit('0', 40, 20, 'min_depth_arc_tb', 'Min depth of the archive data')
        self.max_depth_tb = LineEdit('10000', 40, 20, 'max_depth_tb', 'Max depth of the swath data')
        self.max_depth_arc_tb = LineEdit('10000', 40, 20, 'max_depth_arc_tb', 'Max depth of the archive data')
        self.min_depth_tb.setValidator(QDoubleValidator(0, float(self.max_depth_tb.text()), 2))
        self.max_depth_tb.setValidator(QDoubleValidator(float(self.min_depth_tb.text()), np.inf, 2))
        self.min_depth_arc_tb.setValidator(QDoubleValidator(0, float(self.max_depth_arc_tb.text()), 2))
        self.max_depth_arc_tb.setValidator(QDoubleValidator(float(self.min_depth_arc_tb.text()), np.inf, 2))
        depth_layout_left = BoxLayout([QtWidgets.QLabel(''), min_depth_lbl, max_depth_lbl], 'v')
        depth_layout_center = BoxLayout([QtWidgets.QLabel('Swath'), self.min_depth_tb, self.max_depth_tb], 'v')
        depth_layout_right = BoxLayout([QtWidgets.QLabel('Archive'), self.min_depth_arc_tb, self.max_depth_arc_tb], 'v')
        depth_layout = BoxLayout([depth_layout_left, depth_layout_center, depth_layout_right], 'h')
        self.depth_gb = GroupBox('Depth (swath/archive)', depth_layout, True, False, 'depth_gb')
        self.depth_gb.setToolTip('Hide data by depth (m, positive down).\n\nAcceptable min/max fall within [0 inf].')

        # add custom swath-width (absolute coverage) limits
        min_width_lbl = Label('Min Width (m):', alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        max_width_lbl = Label('Max Width (m):', alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_width_tb = LineEdit('0', 40, 20, 'min_width_tb', 'Min swath width (absolute coverage) of the swath data')
        self.min_width_arc_tb = LineEdit('0', 40, 20, 'min_width_arc_tb', 'Min swath width (absolute coverage) of the archive data')
        self.max_width_tb = LineEdit('30000', 40, 20, 'max_width_tb', 'Max swath width (absolute coverage) of the swath data')
        self.max_width_arc_tb = LineEdit('30000', 40, 20, 'max_width_arc_tb', 'Max swath width (absolute coverage) of the archive data')
        self.min_width_tb.setValidator(QDoubleValidator(0, float(self.max_width_tb.text()), 2))
        self.max_width_tb.setValidator(QDoubleValidator(float(self.min_width_tb.text()), np.inf, 2))
        self.min_width_arc_tb.setValidator(QDoubleValidator(0, float(self.max_width_arc_tb.text()), 2))
        self.max_width_arc_tb.setValidator(QDoubleValidator(float(self.min_width_arc_tb.text()), np.inf, 2))
        width_layout_left = BoxLayout([QtWidgets.QLabel(''), min_width_lbl, max_width_lbl], 'v')
        width_layout_center = BoxLayout([QtWidgets.QLabel('Swath'), self.min_width_tb, self.max_width_tb], 'v')
        width_layout_right = BoxLayout([QtWidgets.QLabel('Archive'), self.min_width_arc_tb, self.max_width_arc_tb], 'v')
        width_layout = BoxLayout([width_layout_left, width_layout_center, width_layout_right], 'h')
        # Checkable groupbox (off by default) to enable/disable width filtering
        self.width_gb = GroupBox('Width (Swath/Archive)', width_layout, True, False, 'width_gb')
        self.width_gb.setToolTip('Hide data by absolute swath coverage width (m).\n\n'
                                 'Points are filtered using abs(swath_coverage).\n\n'
                                 'Acceptable min/max fall within [0 inf].')

        # add custom reported backscatter limits
        min_bs_lbl = Label('Min:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_bs_tb = LineEdit('-50', 40, 20, 'min_bs_tb',
                                  'Set the minimum reported backscatter (e.g., -50 dB); '
                                  'while backscatter values in dB are inherently negative, the filter range may '
                                  'include positive values to accommodate anomalous reported backscatter data')
        max_bs_lbl = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.max_bs_tb = LineEdit('0', 40, 20, 'max_bs_tb',
                                  'Set the maximum reported backscatter of the data (e.g., 0 dB); '
                                  'while backscatter values in dB are inherently negative, the filter range may '
                                  'include positive values to accommodate anomalous reported backscatter data')
        self.min_bs_tb.setValidator(QDoubleValidator(-1*np.inf, float(self.max_bs_tb.text()), 2))
        self.max_bs_tb.setValidator(QDoubleValidator(float(self.min_bs_tb.text()), np.inf, 2))
        bs_layout = BoxLayout([min_bs_lbl, self.min_bs_tb, max_bs_lbl, self.max_bs_tb], 'h')
        self.bs_gb = GroupBox('Backscatter (dB)', bs_layout, True, False, 'bs_gb')
        self.bs_gb.setToolTip('Hide data by reported backscatter amplitude (dB).\n\n'
                              'Acceptable min/max fall within [-inf inf] to accommodate anomalous data >0.')

        # add custom vessel speed limits (knots; off by default)
        min_speed_lbl = Label('Min:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_speed_tb = LineEdit('0', 40, 20, 'min_speed_tb',
                                     'Set the minimum vessel speed (e.g., 0 knots)')
        max_speed_lbl = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.max_speed_tb = LineEdit('14', 40, 20, 'max_speed_tb',
                                     'Set the maximum vessel speed (e.g., 14 knots)')
        self.min_speed_tb.setValidator(QDoubleValidator(0, float(self.max_speed_tb.text()), 2))
        self.max_speed_tb.setValidator(QDoubleValidator(float(self.min_speed_tb.text()), np.inf, 2))
        speed_layout = BoxLayout([min_speed_lbl, self.min_speed_tb, max_speed_lbl, self.max_speed_tb], 'h')
        self.speed_gb = GroupBox('Speed (knots)', speed_layout, True, False, 'speed_gb')
        self.speed_gb.setToolTip('Hide data by vessel speed over ground (knots).\n\n'
                                 'Speed is taken from navigation SOG (#SPO in .kmall, Position SOG in .all).\n'
                                 'Points without a valid speed are excluded when this filter is enabled.\n\n'
                                 'Acceptable min/max fall within [0 inf].')

        # add custom ping interval limits
        min_ping_int_lbl = Label('Min:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.min_ping_int_tb = LineEdit('0.25', 40, 20, 'min_ping_int_tb',
                                        'Set the minimum ping interval (e.g., 0.25 sec)')
        max_ping_int_lbl = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.max_ping_int_tb = LineEdit('20', 40, 20, 'max_ping_int_tb',
                                  'Set the maximum ping interval (e.g., 15 sec)')
        self.min_ping_int_tb.setValidator(QDoubleValidator(-1 * np.inf, float(self.max_ping_int_tb.text()), 2))
        self.max_ping_int_tb.setValidator(QDoubleValidator(float(self.min_ping_int_tb.text()), np.inf, 2))
        ping_int_layout = BoxLayout([min_ping_int_lbl, self.min_ping_int_tb, max_ping_int_lbl, self.max_ping_int_tb], 'h')
        self.ping_int_gb = GroupBox('Ping Interval (sec)', ping_int_layout, True, False, 'ping_int_gb')
        self.ping_int_gb.setToolTip('Hide data by detected ping interval (sec).\n\n'
                                    'Filtering is applied to the time interval between swaths and affects only the '
                                    'ping interval plot.  The minimum filter value should be a small non-zero value'
                                    'to exclude the very short intervals between swaths in dual-swath operation and '
                                    'more clearly show the time intervals between the major ping cycles.')

        # add custom threshold/buffer for comparing RX beam angles to runtime parameters
        rtp_angle_buffer_lbl = Label('Angle buffer (+/-10 deg):', width=40, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.rtp_angle_buffer_tb = LineEdit(str(self.rtp_angle_buffer_default), 40, 20, 'rtp_angle_buffer_tb', '')
        self.rtp_angle_buffer_tb.setValidator(QDoubleValidator(-10, 10, 2))
        rtp_angle_layout = BoxLayout([rtp_angle_buffer_lbl, self.rtp_angle_buffer_tb], 'h')
        self.rtp_angle_gb = GroupBox('Hide angles near runtime limits', rtp_angle_layout, True, False, 'rtp_angle_gb')
        self.rtp_angle_gb.setToolTip('Hide soundings that may have been limited by user-defined RX angle '
                                     'constraints during collection.\n\n'
                                     'Note that soundings limited by the echosounder mode are preserved '
                                     '(e.g., soundings at 52 deg in Very Deep mode are shown) as long as they do not '
                                     'fall within the angle buffer of the swath angle limit set during acquisition.'
                                     '\n\nNote also RX beam angles (w.r.t. RX array) differ slightly from achieved '
                                     'swath angles (calculated from depth and acrosstrack distance) due to'
                                     'installation, attitude, and refraction.')
        self.rtp_angle_buffer_tb.setToolTip('RX angle buffer may be set between -10 and +10 deg to accommodate RX beam '
                                            'angle variability near the user-defined runtime limits, e.g., due to beam-'
                                            'steering for vessel attitude and refraction correction.\n\n'
                                            'A zero buffer value will mask soundings only if the associated RX beam '
                                            'angles (or nominal swath angles, if RX beam angles are not available) '
                                            'exceeds the user-defined runtime parameter; there is no accomodation of '
                                            'variability around this threshold.\n\n'
                                            'Decrease the buffer (down to -10 deg) for more aggressive masking '
                                            'of soundings approaching the runtime limits (e.g., narrower swath) and '
                                            'increase the buffer (positive up to +10 deg) for a wider allowance of '
                                            'soundings near the runtime limits.\n\n'
                                            'Fine tuning may help to visualize (and remove) outer soundings that were '
                                            'clearly limited by runtime parameters during acquisition.')

        # add custom threshold/buffer for comparing RX beam angles to runtime parameters
        rtp_cov_buffer_lbl = Label('Coverage buffer (-inf-0 m):', alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.rtp_cov_buffer_tb = LineEdit('-100', 40, 20, 'rtp_cov_buffer_tb', '')
        self.rtp_cov_buffer_tb.setValidator(QDoubleValidator(-1*np.inf, 0, 2))
        rtp_cov_layout = BoxLayout([rtp_cov_buffer_lbl, self.rtp_cov_buffer_tb], 'h')
        self.rtp_cov_gb = GroupBox('Hide coverage near runtime limits', rtp_cov_layout, True, False, 'rtp_cov_gb')
        self.rtp_cov_gb.setToolTip('Hide soundings that may have been limited by user-defined acrosstrack '
                                   'coverage constraints during data collection.\n\n'
                                   'Buffer must be negative.  Decrease the buffer (down to -inf m) for more aggressive'
                                   'masking of soundings approaching the runtime coverage.\n\n'
                                   'Soundings outside the runtime coverage limit (i.e., within a buffer > 0 m) should '
                                   'not available, as they are rejected during acquisition.\n\n'
                                   'Fine tuning may help to visualize (and remove) outer soundings that were '
                                   'clearly limited by runtime parameters during acquisition.')

        # add plotted point max count and decimation factor control in checkable groupbox
        max_count_lbl = Label('Max plotted pts (0-inf):', width=140, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.max_count_tb = LineEdit(str(self.n_points_max_default), 50, 20, 'max_count_tb',
                                     'Set the maximum number of plotted points for each data set')
        self.max_count_tb.setValidator(QDoubleValidator(0, np.inf, 2))
        max_count_layout = BoxLayout([max_count_lbl, self.max_count_tb], 'h')
        dec_fac_lbl = Label('Decimation factor (1-inf):', width=140, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.dec_fac_tb = LineEdit(str(self.dec_fac_default), 50, 20, 'dec_fac_tb', 'Set the custom decimation factor')
        self.dec_fac_tb.setValidator(QDoubleValidator(1, np.inf, 2))
        dec_fac_layout = BoxLayout([dec_fac_lbl, self.dec_fac_tb], 'h')
        max_export_count_lbl = Label('Max exported plotted pts (0-inf):', width=140,
                                     alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.max_export_count_tb = LineEdit(str(self.n_points_max_export_default), 50, 20, 'max_export_count_tb',
                                            'Set the maximum number of plotted points for each data set in '
                                            'saved/exported plots (the display uses Max plotted pts)')
        self.max_export_count_tb.setValidator(QDoubleValidator(0, np.inf, 2))
        max_export_count_layout = BoxLayout([max_export_count_lbl, self.max_export_count_tb], 'h')
        self.keep_outer_soundings_chk = CheckBox('Always keep outmost soundings', True, 'keep_outer_soundings_chk',
                                                 'When decimating, always keep the port-most and starboard-most '
                                                 'soundings in each depth bin so the coverage edge is preserved; '
                                                 'the remaining point budget is filled by even decimation.')
        pt_count_layout = BoxLayout([max_count_layout, dec_fac_layout, max_export_count_layout,
                                     self.keep_outer_soundings_chk], 'v')
        self.pt_count_gb = GroupBox('Limit plotted point count (plot faster)', pt_count_layout, True, True, 'pt_ct_gb')
        self.pt_count_gb.setToolTip('When checked, the display is limited to a total of '
                                   + str(self.n_points_max_default) + ' soundings by default (new and archive '
                                   'datasets separately).  Specify a custom maximum count and/or a custom '
                                   'decimation factor; the more aggressive of the two is used.\n\n'
                                   'Reduction is simple decimation after all user-defined filtering '
                                   '(depth, angle, backscatter, etc.); non-integer decimation factors are '
                                   'applied exactly.  Soundings are not altered, just downsampled.\n\n'
                                   'Saved/exported plots use Max exported plotted pts (default '
                                   + str(self.n_points_max_export_default) + ') in place of Max plotted pts.\n\n'
                                   'Always keep outmost soundings keeps the widest port/stbd soundings in each '
                                   'depth bin so decimation does not trim the coverage edge.\n\n'
                                   'Uncheck this option to plot every filtered sounding (no 50,000-point cap).  '
                                   'Large sounding counts may significantly slow the plotting process.')

        # add swath PKL decimation options for memory management
        swath_pkl_max_lbl = Label('Max points per file (0-inf):', width=140, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.swath_pkl_max_tb = LineEdit('1000000', 50, 20, 'swath_pkl_max_tb',
                                         'Set the maximum number of points to load from each Swath PKL file\n\n'
                                         'This helps reduce memory usage when loading large pickle files. '
                                         'Points are decimated evenly across the dataset to maintain coverage representation.')
        self.swath_pkl_max_tb.setValidator(QDoubleValidator(0, np.inf, 2))
        swath_pkl_dec_lbl = Label('Decimation factor (1-inf):', width=140, alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        self.swath_pkl_dec_tb = LineEdit('1', 50, 20, 'swath_pkl_dec_tb',
                                         'Set the decimation factor for Swath PKL files\n\n'
                                         'A factor of 1 means no decimation. Higher values reduce memory usage '
                                         'by loading every Nth point (e.g., 2 = every 2nd point, 5 = every 5th point).')
        self.swath_pkl_dec_tb.setValidator(QDoubleValidator(1, np.inf, 2))
        swath_pkl_layout = BoxLayout([swath_pkl_max_lbl, self.swath_pkl_max_tb], 'h')
        swath_pkl_dec_layout = BoxLayout([swath_pkl_dec_lbl, self.swath_pkl_dec_tb], 'h')
        swath_pkl_options_layout = BoxLayout([swath_pkl_layout, swath_pkl_dec_layout], 'v')
        self.swath_pkl_dec_gb = GroupBox('Swath PKL Memory Management', swath_pkl_options_layout, True, False, 'swath_pkl_dec_gb')
        self.swath_pkl_dec_gb.setToolTip('Control memory usage when loading large Swath PKL files.\n\n'
                                         'These options apply decimation at load time to reduce memory footprint. '
                                         'The more restrictive of max points or decimation factor will be applied.\n\n'
                                         'This is particularly useful for very large datasets that would otherwise '
                                         'consume excessive memory.')

        # add swath angle line controls in chackable groupbox
        angle_lines_lbl_max = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.angle_lines_tb_max = LineEdit('75', 40, 20, 'angle_lines_tb_max', 'Set the angle line maximum (0-90 deg)')
        self.angle_lines_tb_max.setValidator(QDoubleValidator(0, 90, 2))
        angle_lines_lbl_int = Label('Interval:', width=50, alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.angle_lines_tb_int = LineEdit('15', 40, 20, 'angle_lines_tb_int', 'Set the angle line interval (5-30 deg)')
        self.angle_lines_tb_int.setValidator(QDoubleValidator(5, 30, 2))
        angle_lines_layout = BoxLayout([angle_lines_lbl_max, self.angle_lines_tb_max,
                                        angle_lines_lbl_int, self.angle_lines_tb_int], 'h')
        self.angle_lines_gb = GroupBox('Angle lines', angle_lines_layout, True, False, 'angle_lines_gb')
        self.angle_lines_gb.setToolTip('Plot swath angle lines.\n\n'
                                       'Specify a custom maximum (0-90 deg) and interval (5-30 deg).\n\n'
                                       'These lines represent the achieved swath angles (calculated simply from depth '
                                       'and acrosstrack distance) and may differ from RX beam angles.')

        # add water depth multiple (N*WD) line controls in checkable groupbox
        n_wd_lines_lbl_max = Label('Max:', width=50, alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.n_wd_lines_tb_max = LineEdit('7', 40, 20, 'n_wd_lines_tb_max', 'Set the N*WD lines maximum (0-10 WD)')
        self.n_wd_lines_tb_max.setValidator(QDoubleValidator(0, 20, 2))
        n_wd_lines_lbl_int = Label('Interval:', width=50, alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        self.n_wd_lines_tb_int = LineEdit('1', 40, 20, 'n_wd_lines_tb_int', 'Set the N*WD lines interval (0.5-5 WD)')
        self.n_wd_lines_tb_int.setValidator(QDoubleValidator(0.5, 5, 2))
        n_wd_lines_layout = BoxLayout([n_wd_lines_lbl_max, self.n_wd_lines_tb_max,
                                       n_wd_lines_lbl_int, self.n_wd_lines_tb_int], 'h')
        self.n_wd_lines_gb = GroupBox('N×WD lines', n_wd_lines_layout, True, False, 'wd_lines_gb')
        self.n_wd_lines_gb.setToolTip('Plot water depth multiple (N*WD) lines.\n\n'
                                      'Specify a custom maximum (0-10 WD) and interval (0.5-5 WD).')

        # Overlay toggles (angle / N×WD lines stay as checkable groupboxes)
        self.show_ref_fil_chk = CheckBox('Reference / filter text', False, 'show_ref_fil_chk',
                                         'Show text box with sounding reference and filter information')
        self.show_spec_legend_chk = CheckBox('Spec. curve legend', False, 'show_spec_legend_chk',
                                             'Show legend with unique colors for each specification curve')
        self.grid_lines_toggle_chk = CheckBox('Grid lines', True, 'show_grid_chk', 'Show grid lines')
        self.colorbar_chk = CheckBox('Colorbar / legend', True, 'show_colorbar_chk',
                                     'Enable colorbar or legend to follow the selected color mode.\n\n'
                                     'By default, the colorbar/legend follows the color mode of the last '
                                     'dataset added to the plot.  Typically, new data are plotted last (on '
                                     'top of any archive) and the new data color mode sets the colorbar.'
                                     '\n\nThe colorbar can be set to follow the archive data, if loaded, by '
                                     'checking the option to reverse the plot order.')

        self.clim_filter_chk = CheckBox('Set color scale from data filters', False, 'clim_from_filter_chk',
                                        'Scale the colorbar to limits used for hiding data by depth or '
                                        'backscatter.\n\nIf the same color mode is used for new and archive '
                                        'data, then the color scale applies to both datasets and the min/max '
                                        'are taken from the limits that are actively applied to the data.\n\n'
                                        'If different color modes are used, the color scale follows the '
                                        'dataset plotted last (on top) and the min/max are taken from the '
                                        'limits entered by the user for that dataset.\n\n'
                                        'Note the order of plotting can be reversed by the user, e.g., to '
                                        'plot archive data on top.')

        self.spec_chk = CheckBox('Specification lines', False, 'show_spec_chk',
                                 'IN DEVELOPMENT: Load a text file with theoretical swath coverage performance')

        self.show_hist_chk = CheckBox('Histogram', False, 'show_hist_chk',
                                      'Show the distribution of soundings on the swath coverage plot.')
        self.match_data_cmodes_chk = CheckBox('Apply color modes', True, 'match_data_cmodes_chk',
                                              'Apply the chosen color modes for new / archive data to the data rate '
                                              'and ping interval plots.  Uncheck to use solid colors for data plots; '
                                              'the most recent solid colors will be used for new / archive data plots')

        self.show_coverage_trend_chk = CheckBox('Show Coverage Trend', False, 'show_cov_trend_chk',
                                                'When checked, display the coverage trend points on the depth plot.')

        self.show_speed_depth_chk = CheckBox('Depth vs. speed plot', True, 'show_speed_depth_chk',
                                             'Show the depth vs. speed plot (colored by depth mode) below the main '
                                             'plot on the Speed tab.\n\nWhen unchecked, the main speed plot fills '
                                             'the tab.')
        self.show_speed_depth_chk.toggled.connect(self._update_speed_depth_visibility)

        overlay_chk_layout = QtWidgets.QGridLayout()
        overlay_chk_layout.setHorizontalSpacing(4)
        for row, (left_chk, right_chk) in enumerate([(self.show_ref_fil_chk, self.grid_lines_toggle_chk),
                                                     (self.spec_chk, self.colorbar_chk),
                                                     (self.show_spec_legend_chk, self.show_hist_chk)]):
            overlay_chk_layout.addWidget(left_chk, row, 0)
            overlay_chk_layout.addWidget(right_chk, row, 1)
        overlays_gb = GroupBox(
            'Overlays',
            BoxLayout([overlay_chk_layout, self.angle_lines_gb, self.n_wd_lines_gb, self.show_speed_depth_chk], 'v'),
            False, False, 'overlays_gb')

        data_rate_gb = GroupBox(
            'Data Rate / Timing',
            BoxLayout([self.match_data_cmodes_chk, data_rate_cmap_layout], 'v'),
            False, False, 'data_rate_gb')

        self.lasso_remove_btn = PushButton(
            'Lasso Remove', 120, 20, 'lasso_remove_btn',
            'Draw a freehand region on the Depth plot to exclude swath soundings from plots, '
            'trend calculations, and exports.'
        )
        self.lasso_remove_btn.clicked.connect(self._handle_lasso_remove_clicked)
        self.lasso_clear_btn = PushButton(
            'Clear Lasso Exclusions', 160, 20, 'lasso_clear_btn',
            'Remove all lasso exclusions for the current session.'
        )
        self.lasso_clear_btn.clicked.connect(self._handle_lasso_clear_clicked)
        self.lasso_undo_btn = PushButton(
            'Undo Lasso', 100, 20, 'lasso_undo_btn',
            'Undo the most recent lasso exclusion.'
        )
        self.lasso_undo_btn.clicked.connect(self._handle_lasso_undo_clicked)
        self.lasso_clear_btn.setEnabled(False)
        self.lasso_undo_btn.setEnabled(False)

        for lasso_btn in (self.lasso_remove_btn, self.lasso_clear_btn, self.lasso_undo_btn):
            lasso_btn.setMinimumWidth(0)
            lasso_btn.setMaximumWidth(16777215)
            lasso_btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                     QtWidgets.QSizePolicy.Policy.Fixed)

        lasso_btn_layout = BoxLayout([self.lasso_remove_btn, self.lasso_clear_btn, self.lasso_undo_btn], 'v')
        self.lasso_gb = GroupBox('Lasso Remove', lasso_btn_layout, False, False, 'lasso_gb')

        # Plotting and analysis group
        analysis_btn_row = QtWidgets.QHBoxLayout()
        analysis_btn_row.addWidget(self.save_all_plots_btn, 1)
        analysis_btn_row.addWidget(self.import_analysis_group_btn, 1)
        analysis_btn_layout = QtWidgets.QVBoxLayout()
        analysis_btn_layout.addLayout(analysis_btn_row)
        plot_btn_gb = GroupBox('Analysis && Plot Management',
                               analysis_btn_layout,
                               False, False, 'plot_btn_gb')

        # Export functionality group (exports whatever trend is current in Trend tab)
        export_btn_gb = GroupBox('Export', BoxLayout([self.export_gf_btn], 'v'),
                                 False, False, 'export_btn_gb')
        # Show Export Trend groupbox only when coverage trend calculation is enabled
        self.export_trend_gb = export_btn_gb
        self.export_trend_gb.setVisible(self.show_coverage_trend_chk.isChecked())
        self.show_coverage_trend_chk.toggled.connect(self.export_trend_gb.setVisible)
        # Show Coverage Trend checkbox also manages calculation/clearing of plotted trend
        self.show_coverage_trend_chk.toggled.connect(self._handle_show_trend_toggled)
        
        # Add Plot Data groupbox to left layout above Activity Log
        self.left_layout.insertWidget(1, plot_btn_gb, 0)   # stretch factor 0 for minimal space

        # set up tabs
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setStyleSheet("background-color: none")

        # set up tab 1: plot options
        self.tab1 = QtWidgets.QWidget()
        self.tab1_layout = BoxLayout(
            [self.custom_info_gb, data_layers_gb, pt_param_gb, color_scale_gb,
             self.plot_lim_gb, overlays_gb, data_rate_gb],
            'v')
        self.tab1_layout.addStretch()
        self.tab1.setLayout(self.tab1_layout)

        # set up tab 2: filtering options
        self.tab2 = QtWidgets.QWidget()
        self.tab2_layout = BoxLayout([self.lasso_gb, self.angle_gb, self.depth_gb, self.width_gb, self.bs_gb, self.speed_gb, self.ping_int_gb, self.rtp_angle_gb,
                                      self.rtp_cov_gb, self.pt_count_gb, self.swath_pkl_dec_gb], 'v')
        self.tab2_layout.addStretch()
        self.tab2.setLayout(self.tab2_layout)

        # set up tab 3: coverage trend table (Depth/Width per bin)
        self.trend_tab = QtWidgets.QWidget()

        # Digitize trend button: lets user click port/stbd points on the plot
        self.digitize_trend_btn = PushButton(
            'Digitize Trend', 180, 20, 'digitize_trend_btn',
            'Click to start digitizing trend points from the depth plot. Click again to stop.'
        )
        self.digitize_trend_btn.clicked.connect(self._handle_digitize_trend_clicked)
        # Internal state for digitizing interaction
        self._trend_digitizing = False
        self._trend_digitize_points = []
        self._trend_digitize_cid = None
        self._trend_digitize_artists = []

        # Clear all trend points (table + arrays) for the selected source
        self.clear_trend_points_btn = PushButton(
            'Clear All Points', 180, 20, 'clear_trend_points_btn',
            'Clear all (depth,width) points from the Trend table'
        )
        self.clear_trend_points_btn.clicked.connect(self._handle_clear_all_trend_points)

        # GroupBox for calculation controls at top of Trend tab
        self.trend_source_cbox = ComboBox(['Swath', 'Archive'], 100, 20, 'trend_source_cbox',
                                          'Select the source dataset for coverage trend calculation')
        trend_source_lbl = Label('Source:', width=50,
                                 alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        trend_source_layout = BoxLayout([trend_source_lbl, self.trend_source_cbox], 'h')

        self.trend_steps_cbox = ComboBox(['5', '10', '15', '20', '25'], 100, 20, 'trend_steps_cbox',
                                         'Number of depth bands for coverage trend')
        self.trend_steps_cbox.setCurrentText('10')
        trend_steps_lbl = Label('# of Steps:', width=50,
                               alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        trend_steps_layout = BoxLayout([trend_steps_lbl, self.trend_steps_cbox], 'h')

        trend_min_points_lbl = Label('Min Points:', width=70,
                                       alignment=(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        trend_min_points_lbl.setFixedWidth(70)
        self.trend_min_points_tb = LineEdit('10', 60, 20, 'trend_min_points_tb',
                                            'Minimum number of soundings required per depth band for trend width (otherwise width=0)')
        self.trend_min_points_tb.setValidator(QIntValidator(1, 999999999))
        self.trend_min_points_tb.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        trend_min_points_layout = BoxLayout(
            [trend_min_points_lbl, self.trend_min_points_tb],
            'h',
            True,
            (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        )

        self.trend_method_cbox = ComboBox(['Mean', 'Mean+σ', 'Mean+2σ', 'Spline'], 160, 20, 'trend_method_cbox',
                                          'Method used to compute width per depth band from absolute coverage |y|')
        self.trend_method_cbox.setCurrentText('Mean')
        trend_method_lbl = Label('Method:', width=50,
                                 alignment=(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        trend_method_layout = BoxLayout([trend_method_lbl, self.trend_method_cbox], 'h')

        self.calc_trend_btn = PushButton('Calculate Coverage Trend', 140, 20, 'calc_trend_btn',
                                         'Calculate coverage trend from current filtered data')
        self.calc_trend_btn.clicked.connect(self._handle_calc_trend_clicked)
        calc_btn_layout = BoxLayout([self.calc_trend_btn], 'h')

        calc_group_layout = BoxLayout(
            [calc_btn_layout, trend_source_layout, trend_method_layout, trend_steps_layout, trend_min_points_layout],
            'v',
            False,
            (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        )
        calc_groupbox = GroupBox('Calculate', calc_group_layout, False, False, 'trend_calc_gb')

        self.edit_width_btn = PushButton('Edit Depth Band Width', 180, 20, 'edit_width_btn',
                                         'Drag trend dots on the plot to adjust width per depth band')
        self.edit_width_btn.clicked.connect(self._handle_edit_width_toggled)
        edit_width_layout = BoxLayout([self.edit_width_btn], 'h')
        edit_width_gb = GroupBox('Edit Width', edit_width_layout, False, False, 'edit_width_gb')

        # Columns: Depth, Width, # Points (informational, not editable)
        self.trend_table = QtWidgets.QTableWidget(0, 3, self.trend_tab)
        self.trend_table.setHorizontalHeaderLabels(['Depth (m)', 'Width (m)', '# Points'])
        # Make columns compact so all 3 fit in the Trend tab width
        header = self.trend_table.horizontalHeader()
        header.setStretchLastSection(False)
        try:
            header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Fixed)
        except Exception:
            pass
        # Depth/Width are the important columns; # Points is narrow info-only
        header.resizeSection(0, 70)
        header.resizeSection(1, 70)
        header.resizeSection(2, 60)
        self.trend_table.verticalHeader().setVisible(False)
        self.trend_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.AllEditTriggers)
        self.trend_table.setShowGrid(True)
        # Explicit grid color so lines are visible (medium gray)
        self.trend_table.setStyleSheet('QTableWidget { gridline-color: #888888; }')
        trend_tab_layout = QtWidgets.QVBoxLayout()
        trend_tab_layout.addWidget(self.show_coverage_trend_chk, 0)
        trend_tab_layout.addWidget(calc_groupbox, 0)
        trend_tab_layout.addWidget(self.digitize_trend_btn, 0)
        trend_tab_layout.addWidget(edit_width_gb, 0)
        trend_tab_layout.addWidget(self.trend_table, 1)
        # Clear button just above export
        trend_tab_layout.addWidget(self.clear_trend_points_btn, 0)
        # Attach Export Trend groupbox at the bottom of the Trend tab
        trend_tab_layout.addWidget(self.export_trend_gb, 0)
        self.trend_tab.setLayout(trend_tab_layout)
        # Editing the trend table updates the underlying trend arrays and plot
        self.trend_table.cellChanged.connect(lambda row, col: trend_table_cell_changed(self, row, col))
        # When # of Steps changes, refresh plot so trend is recalculated and redrawn
        self.trend_steps_cbox.currentTextChanged.connect(lambda: refresh_plot(self))
        # When Method changes, refresh plot so trend is recalculated and redrawn
        self.trend_method_cbox.currentTextChanged.connect(lambda: refresh_plot(self))
        # When Min Points changes, recalculate trend (Enter or leaving the field)
        self.trend_min_points_tb.editingFinished.connect(self._on_trend_min_points_changed)

        # add tabs to tab layout
        self.tabs.addTab(self.tab1, 'Plot')
        self.tabs.addTab(self.tab2, 'Filter')
        self.trend_tab_index = self.tabs.addTab(self.trend_tab, 'Trend')

        self.tabw = self.TAB_PANEL_WIDTH
        self.tabs.setFixedWidth(self.tabw)

        # Container for the tabs
        right_content_layout = QtWidgets.QVBoxLayout()
        right_content_layout.addWidget(self.tabs)
        
        self.right_layout = BoxLayout([right_content_layout], 'v')
        self.right_layout.addStretch()


    @staticmethod
    def _make_panel_scroll_area(layout, min_width=0, min_height=0, vertical_only=False,
                                reserve_vertical_scrollbar=False):
        """Wrap a layout in a scroll area that scrolls when the viewport is too small."""
        panel = QtWidgets.QWidget()
        panel.setLayout(layout)
        if min_width > 0:
            panel.setMinimumWidth(min_width)
        if min_height > 0:
            panel.setMinimumHeight(min_height)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        if vertical_only:
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            if min_width > 0:
                reserved_width = 0
                if reserve_vertical_scrollbar:
                    reserved_width = scroll.style().pixelMetric(
                        QtWidgets.QStyle.PixelMetric.PM_ScrollBarExtent,
                        None,
                        scroll,
                    )
                    reserved_width += 12  # clearance between scrollbar and right-panel content
                scroll.setFixedWidth(min_width + reserved_width)
                scroll._reserved_vertical_scrollbar_width = reserved_width
            if min_height > 0:
                panel.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed,
                                    QtWidgets.QSizePolicy.Policy.Minimum)
            scroll.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed,
                                 QtWidgets.QSizePolicy.Policy.Expanding)
        else:
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            if min_width > 0 or min_height > 0:
                panel.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred,
                                    QtWidgets.QSizePolicy.Policy.Minimum)
            scroll.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                 QtWidgets.QSizePolicy.Policy.Expanding)
        return scroll

    def set_main_layout(self):
        # set the main layout with file controls on left and swath figure on right
        left_min_w, left_min_h = self.PANEL_MIN_LEFT
        center_min_h = self.PANEL_MIN_CENTER[1]
        right_min_w, right_min_h = self.PANEL_MIN_RIGHT
        left_scroll = self._make_panel_scroll_area(
            self.left_layout, left_min_w, left_min_h, vertical_only=True)
        center_scroll = self._make_panel_scroll_area(
            self.center_layout, 0, center_min_h, vertical_only=False)
        right_scroll = self._make_panel_scroll_area(
            self.right_layout, right_min_w, right_min_h, vertical_only=True,
            reserve_vertical_scrollbar=True)
        main_layout = BoxLayout([left_scroll, center_scroll, right_scroll], 'h')
        main_layout.setStretch(0, 0)
        main_layout.setStretch(1, 1)
        main_layout.setStretch(2, 0)
        self.mainWidget.setLayout(main_layout)
        right_scrollbar_reserve = getattr(
            right_scroll, '_reserved_vertical_scrollbar_width', 0)
        self.setMinimumWidth(self.WINDOW_MIN[0] + right_scrollbar_reserve)
        self.resize(
            self.WINDOW_DEFAULT[0] + right_scrollbar_reserve,
            self.WINDOW_DEFAULT[1],
        )


    def _on_trend_min_points_changed(self):
        """Recalculate trend when Min Points is committed; skip quietly if no coverage is loaded."""
        is_archive = False
        if hasattr(self, 'trend_source_cbox'):
            is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
        z = getattr(self, 'z_all_arc' if is_archive else 'z_all', [])
        y = getattr(self, 'y_all_arc' if is_archive else 'y_all', [])
        if z is None or y is None or len(z) == 0 or len(y) == 0:
            return
        self._handle_calc_trend_clicked()

    def _handle_calc_trend_clicked(self):
        """Calculate coverage trend for current source (New/Archive) and update Trend tab / plot."""
        # Determine whether to use new or archive data based on Trend tab Source combo
        is_archive = False
        if hasattr(self, 'trend_source_cbox'):
            is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
        # Use stored y_all/z_all from last plotting pass
        z = getattr(self, 'z_all_arc' if is_archive else 'z_all', [])
        y = getattr(self, 'y_all_arc' if is_archive else 'y_all', [])
        if z is None or y is None or len(z) == 0 or len(y) == 0:
            if hasattr(self, 'update_log'):
                self.update_log('No coverage data available to calculate trend', 'red')
            return
        # Calculate trend; plotting is gated by Show Coverage Trend checkbox inside calc_coverage_trend
        calc_coverage_trend(self, z, y, is_archive)
        if is_archive:
            self.has_trend_arc = True
        else:
            self.has_trend_new = True


    def _handle_show_trend_toggled(self, checked):
        """Handle Show Coverage Trend checkbox; ensure trend exists and control visibility of trend points."""
        # If turning on and no trend exists yet for current source, calculate it
        is_archive = False
        if hasattr(self, 'trend_source_cbox'):
            is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'
        has_trend = self.has_trend_arc if is_archive else self.has_trend_new
        if checked and not has_trend:
            self._handle_calc_trend_clicked()
        # If turning off, remove any existing trend artists from the plot
        if not checked and hasattr(self, 'trend_artists'):
            for art in list(self.trend_artists):
                try:
                    art.remove()
                except Exception:
                    pass
            self.trend_artists = []
            if hasattr(self, 'swath_canvas'):
                self.swath_canvas.draw()

    def _handle_digitize_trend_clicked(self):
        """Toggle digitizing mode for Trend tab: click port/stbd points on plot to add (depth,width) rows."""
        if getattr(self, '_trend_digitizing', False):
            self._stop_digitize_trend()
        else:
            if getattr(self, '_lasso_active', False):
                self._stop_lasso_remove()
            self._start_digitize_trend()

    def _update_lasso_action_buttons(self):
        has_exclusions = bool(getattr(self, 'lasso_excluded_indices', None))
        has_history = bool(getattr(self, '_lasso_exclude_history', None))
        if hasattr(self, 'lasso_clear_btn'):
            self.lasso_clear_btn.setEnabled(has_exclusions)
        if hasattr(self, 'lasso_undo_btn'):
            self.lasso_undo_btn.setEnabled(has_history)

    def _set_swath_toolbar_pan_zoom_enabled(self, enabled):
        """Enable or disable pan/zoom on the Depth plot toolbar."""
        tb = getattr(self, 'swath_toolbar', None)
        if tb is None:
            return
        if not enabled:
            if getattr(tb, 'mode', ''):
                tb.mode = ''
            if getattr(tb, '_active', None) is not None:
                tb._active = None
            try:
                tb.canvas.widgetlock.release(tb)
            except Exception:
                pass
        for action in tb.actions():
            if action.text() in ('Pan', 'Zoom'):
                action.setEnabled(enabled)

    def _clear_lasso_line(self):
        """Remove the visible lasso path from the Depth plot."""
        selector = getattr(self, '_lasso_selector', None)
        if selector is None:
            return
        try:
            selector.clear()
        except Exception:
            pass
        if hasattr(self, 'swath_canvas'):
            self.swath_canvas.draw_idle()

    def _recreate_lasso_selector_if_active(self):
        if not getattr(self, '_lasso_active', False):
            return
        if not hasattr(self, 'swath_ax'):
            return
        selector = getattr(self, '_lasso_selector', None)
        if selector is not None:
            try:
                selector.clear()
                selector.disconnect_events()
            except Exception:
                pass
        self._lasso_selector = LassoSelector(
            self.swath_ax,
            onselect=self._on_lasso_select,
            useblit=True,
            props=dict(color='crimson', linewidth=1.5, alpha=0.35),
        )

    def _handle_lasso_remove_clicked(self):
        if getattr(self, '_lasso_active', False):
            self._stop_lasso_remove()
        else:
            self._start_lasso_remove()

    def _start_lasso_remove(self):
        if not hasattr(self, 'swath_ax') or not getattr(self, 'det', None):
            self.update_log('Load swath data before using Lasso Remove.', 'orange')
            return
        if getattr(self, '_trend_digitizing', False):
            self._stop_digitize_trend()
        self._lasso_active = True
        self.lasso_remove_btn.setText('Lasso active. Click here to stop.')
        self._set_swath_toolbar_pan_zoom_enabled(False)
        try:
            self._lasso_selector = LassoSelector(
                self.swath_ax,
                onselect=self._on_lasso_select,
                useblit=True,
                props=dict(color='crimson', linewidth=1.5, alpha=0.35),
            )
        except Exception as exc:
            self._lasso_active = False
            self.lasso_remove_btn.setText('Lasso Remove')
            self._set_swath_toolbar_pan_zoom_enabled(True)
            self.update_log(f'Failed to start lasso mode: {exc}', 'red')
        else:
            self.update_log('Lasso Remove active: draw on the Depth plot to exclude soundings.', 'blue')

    def _on_lasso_select(self, verts):
        if not getattr(self, '_lasso_active', False):
            return
        try:
            n_new = apply_lasso_exclusion_verts(self, verts)
        except Exception as exc:
            self.update_log(f'Lasso exclusion failed: {exc}', 'red')
            self._clear_lasso_line()
            return
        self._clear_lasso_line()
        if n_new:
            total = len(getattr(self, 'lasso_excluded_indices', set()))
            self.update_log(
                f'Lasso excluded {n_new} sounding(s) ({total} total this session).', 'green')
            self._invalidate_decimation_cache()
            refresh_plot(self, call_source='lasso_remove')
        else:
            self.update_log('No soundings found inside lasso region.', 'orange')
        self._update_lasso_action_buttons()

    def _stop_lasso_remove(self):
        self._lasso_active = False
        selector = getattr(self, '_lasso_selector', None)
        if selector is not None:
            try:
                selector.clear()
                selector.disconnect_events()
            except Exception:
                pass
        self._lasso_selector = None
        if hasattr(self, 'lasso_remove_btn'):
            self.lasso_remove_btn.setText('Lasso Remove')
        self._set_swath_toolbar_pan_zoom_enabled(True)

    def _handle_lasso_clear_clicked(self):
        if getattr(self, '_lasso_active', False):
            self._stop_lasso_remove()
        if not getattr(self, 'lasso_excluded_indices', None):
            return
        clear_lasso_exclusions(self)
        self._update_lasso_action_buttons()
        self._invalidate_decimation_cache()
        refresh_plot(self, call_source='lasso_clear')
        self.update_log('Cleared all lasso exclusions.', 'blue')

    def _handle_lasso_undo_clicked(self):
        if getattr(self, '_lasso_active', False):
            self._stop_lasso_remove()
        if not undo_lasso_exclusion(self):
            return
        self._update_lasso_action_buttons()
        self._invalidate_decimation_cache()
        refresh_plot(self, call_source='lasso_undo')
        total = len(getattr(self, 'lasso_excluded_indices', set()))
        self.update_log(f'Undid last lasso exclusion ({total} excluded remaining).', 'blue')

    def _handle_clear_all_trend_points(self):
        """Clear all (depth,width) points in the Trend table for the selected source."""
        # Stop any active interactions to avoid race conditions
        if getattr(self, '_trend_digitizing', False):
            try:
                self._stop_digitize_trend()
            except Exception:
                pass
        if getattr(self, '_trend_width_edit_mode', False):
            try:
                stop_trend_width_edit(self)
            except Exception:
                pass
            self._trend_width_edit_mode = False
            if hasattr(self, 'edit_width_btn'):
                self.edit_width_btn.setText('Edit Depth Band Width')

        is_archive = str(self.trend_source_cbox.currentText()) == 'Archive'

        # Clear arrays for the active source
        if is_archive:
            self.trend_bin_centers_arc = []
            self.trend_bin_means_arc = []
            self.trend_bin_counts_arc = []
            self.has_trend_arc = False
        else:
            self.trend_bin_centers = []
            self.trend_bin_means = []
            self.trend_bin_counts = []
            self.has_trend_new = False

        update_trend_table_from_arrays(self, is_archive)
        replot_coverage_trend_from_arrays(self, is_archive)

    def _start_digitize_trend(self):
        if not hasattr(self, 'swath_canvas') or not hasattr(self, 'swath_ax'):
            return
        # If width-edit mode is active, stop it to avoid event conflicts
        if getattr(self, '_trend_width_edit_mode', False):
            try:
                stop_trend_width_edit(self)
            except Exception:
                pass
            self._trend_width_edit_mode = False
            if hasattr(self, 'edit_width_btn'):
                self.edit_width_btn.setText('Edit Depth Band Width')

        self._trend_digitizing = True
        self._trend_digitize_points = []
        # Remove any temporary digitize markers
        if hasattr(self, '_trend_digitize_artists'):
            for art in list(self._trend_digitize_artists):
                try:
                    art.remove()
                except Exception:
                    pass
        self._trend_digitize_artists = []

        self.digitize_trend_btn.setText('Digitizing.  Click here to stop.')

        # Start listening for plot clicks
        try:
            self._trend_digitize_cid = self.swath_canvas.mpl_connect(
                'button_press_event', self._on_digitize_trend_click
            )
        except Exception:
            self._trend_digitize_cid = None

    def _on_digitize_trend_click(self, event):
        if not getattr(self, '_trend_digitizing', False):
            return
        if getattr(event, 'button', None) not in (1,):  # left mouse button only
            return
        if event.inaxes != self.swath_ax:
            return
        if event.xdata is None or event.ydata is None:
            return
        try:
            depth = float(event.ydata)
            width = abs(float(event.xdata))  # width is absolute swath coverage magnitude
        except Exception:
            return

        self._trend_digitize_points.append((depth, width))

        # Visual feedback: temporary marker at the clicked location
        try:
            art = self.swath_ax.scatter(
                [event.xdata], [event.ydata],
                c='yellow', s=35, marker='o', edgecolors='black', linewidths=0.5, zorder=6
            )
            self._trend_digitize_artists.append(art)
            if hasattr(self, 'swath_canvas'):
                self.swath_canvas.draw_idle()
        except Exception:
            pass

    def _stop_digitize_trend(self):
        if not getattr(self, '_trend_digitizing', False):
            return
        self._trend_digitizing = False

        # Disconnect click handler
        if getattr(self, '_trend_digitize_cid', None) is not None and hasattr(self, 'swath_canvas'):
            try:
                self.swath_canvas.mpl_disconnect(self._trend_digitize_cid)
            except Exception:
                pass
        self._trend_digitize_cid = None

        # Remove temporary digitize markers
        if hasattr(self, '_trend_digitize_artists'):
            for art in list(self._trend_digitize_artists):
                try:
                    art.remove()
                except Exception:
                    pass
        self._trend_digitize_artists = []

        # Merge digitized points with existing trend table rows for the selected source
        is_archive = str(self.trend_source_cbox.currentText()) == 'Archive' if hasattr(self, 'trend_source_cbox') else False
        digitized = list(getattr(self, '_trend_digitize_points', []))
        if not digitized:
            self.digitize_trend_btn.setText('Digitize Trend')
            return

        # Existing arrays for the active source
        if is_archive:
            z_existing = list(getattr(self, 'trend_bin_centers_arc', []))
            y_existing = list(getattr(self, 'trend_bin_means_arc', []))
            counts_existing = list(getattr(self, 'trend_bin_counts_arc', [0] * len(z_existing)))
        else:
            z_existing = list(getattr(self, 'trend_bin_centers', []))
            y_existing = list(getattr(self, 'trend_bin_means', []))
            counts_existing = list(getattr(self, 'trend_bin_counts', [0] * len(z_existing)))

        # Merge and sort by depth (ascending)
        z_merge = z_existing + [d for (d, _w) in digitized]
        y_merge = y_existing + [w for (_d, w) in digitized]
        counts_merge = counts_existing + [1] * len(digitized)  # each digitized click counts as 1 point
        merged_triples = sorted(zip(z_merge, y_merge, counts_merge), key=lambda p: p[0])
        z_sorted = [float(p[0]) for p in merged_triples]
        y_sorted = [float(p[1]) for p in merged_triples]
        counts_sorted = [int(p[2]) for p in merged_triples]

        if is_archive:
            self.trend_bin_centers_arc = z_sorted
            self.trend_bin_means_arc = y_sorted
            self.trend_bin_counts_arc = counts_sorted
        else:
            self.trend_bin_centers = z_sorted
            self.trend_bin_means = y_sorted
            self.trend_bin_counts = counts_sorted

        # Update table and plot
        update_trend_table_from_arrays(self, is_archive)
        # Replot trend points (clears old trend artists and redraws based on updated arrays)
        replot_coverage_trend_from_arrays(self, is_archive)

        self.digitize_trend_btn.setText('Digitize Trend')

    def _handle_edit_width_toggled(self):
        """Toggle drag-to-edit mode for trend width on the plot."""
        if getattr(self, '_trend_width_edit_mode', False):
            stop_trend_width_edit(self)
            self._trend_width_edit_mode = False
            self.edit_width_btn.setText('Edit Depth Band Width')
        else:
            if start_trend_width_edit(self):
                self._trend_width_edit_mode = True
                self.edit_width_btn.setText('Click Here to Stop Editing')
            # else nothing to edit (no trend on plot)


    def _index_dir_path(self):
        if hasattr(self, 'index_dir_tb'):
            return self.index_dir_tb.text().strip()
        return (getattr(self, 'index_dir', '') or '').strip()

    def _update_index_dir_button(self):
        if not hasattr(self, 'index_dir_btn'):
            return
        if self._index_dir_path():
            self.index_dir_btn.setText('Remove Dir')
            self.index_dir_btn.setToolTip('Clear the custom KMALL index directory')
        else:
            self.index_dir_btn.setText('Select Dir')
            self.index_dir_btn.setToolTip('Choose the directory used to save and read KMALL index files')

    def _set_index_dir_controls_enabled(self, enabled):
        if hasattr(self, 'index_dir_tb'):
            self.index_dir_tb.setEnabled(bool(enabled))
        if hasattr(self, 'index_dir_btn'):
            self.index_dir_btn.setEnabled(bool(enabled))
        self._update_index_dir_button()

    def _save_index_dir_prefs(self):
        self.index_dir = self._index_dir_path()
        use_custom = bool(getattr(self, 'index_dir_chk', None) and self.index_dir_chk.isChecked())
        self.use_custom_index_dir = use_custom
        config = load_session_config()
        config['use_custom_index_dir'] = use_custom
        config['last_index_dir'] = getattr(self, 'index_dir', '') or ''
        save_session_config(config)
        self._update_index_dir_button()

    def _on_index_dir_edited(self):
        self._save_index_dir_prefs()

    def _on_index_dir_toggled(self, checked):
        self._set_index_dir_controls_enabled(checked)
        if checked and not self._index_dir_path():
            if not self.select_index_dir():
                self.index_dir_chk.blockSignals(True)
                self.index_dir_chk.setChecked(False)
                self.index_dir_chk.blockSignals(False)
                self._set_index_dir_controls_enabled(False)
        self._save_index_dir_prefs()

    def _on_index_dir_btn_clicked(self):
        if self._index_dir_path():
            self._clear_index_dir()
        else:
            self.select_index_dir()

    def _clear_index_dir(self):
        self.index_dir = ''
        if hasattr(self, 'index_dir_tb'):
            self.index_dir_tb.setText('')
        self._save_index_dir_prefs()

    def select_index_dir(self):
        """Choose the directory used to save and read KMALL index files."""
        current = self._index_dir_path() or (getattr(self, 'index_dir', '') or '')
        start_dir = current if current and os.path.isdir(current) else os.getcwd()
        selected_dir = QtWidgets.QFileDialog.getExistingDirectory(
            self, 'Select KMALL index directory', start_dir
        )
        if not selected_dir:
            return False
        self.index_dir = selected_dir
        if hasattr(self, 'index_dir_tb'):
            self.index_dir_tb.setText(selected_dir)
        self._save_index_dir_prefs()
        return True

    def add_pkl_files_from_directory(self):
        """Add PKL files from a selected directory"""
        try:
            # Get the last used directory from session config
            config = load_session_config()
            last_dir = config.get("last_crossline_dir", os.getcwd())
            
            # Open directory dialog
            selected_dir = QtWidgets.QFileDialog.getExistingDirectory(self, 'Add PKL Directory', last_dir)
            if selected_dir:
                # Update session config with the selected directory
                update_last_directory("last_crossline_dir", selected_dir)
                
                # Get the include subfolders setting
                include_subdir = self.include_pkl_subdir_chk.isChecked()
                
                # Find all PKL files in the directory
                pkl_files = []
                if include_subdir:
                    # Walk through all subdirectories
                    for dirpath, dirnames, filenames in os.walk(selected_dir):
                        for filename in filenames:
                            if filename.lower().endswith('.pkl'):
                                pkl_files.append(os.path.join(dirpath, filename))
                else:
                    # Only look in the selected directory
                    for filename in os.listdir(selected_dir):
                        if filename.lower().endswith('.pkl'):
                            pkl_files.append(os.path.join(selected_dir, filename))
                
                if pkl_files:
                    # Loading adds each file to the list; files already loaded are skipped
                    self.load_new_pkl_files(pkl_files)
                    self.update_file_buttons()
                else:
                    self.update_log("No PKL files found in the selected directory")
                    
        except Exception as e:
            self.update_log(f"Error adding PKL files from directory: {str(e)}")

    def add_archive_files_from_directory(self):
        """Add archive PKL files from a selected directory"""
        try:
            # Get the last used archive directory from session config
            config = load_session_config()
            last_dir = config.get("last_archive_dir", os.getcwd())
            
            # Open directory dialog
            selected_dir = QtWidgets.QFileDialog.getExistingDirectory(self, 'Add Archive PKL Directory', last_dir)
            if selected_dir:
                update_last_directory("last_archive_dir", selected_dir)
                
                # Get the include subfolders setting
                include_subdir = self.include_archive_subdir_chk.isChecked()
                
                # Find all PKL files in the directory
                archive_files = []
                if include_subdir:
                    # Walk through all subdirectories
                    for dirpath, dirnames, filenames in os.walk(selected_dir):
                        for filename in filenames:
                            if filename.lower().endswith('.pkl'):
                                archive_files.append(os.path.join(dirpath, filename))
                else:
                    # Only look in the selected directory
                    for filename in os.listdir(selected_dir):
                        if filename.lower().endswith('.pkl'):
                            archive_files.append(os.path.join(selected_dir, filename))
                
                # Only load files not already in archive_filenames
                existing_archives = getattr(self, 'archive_filenames', [])
                new_archive_files = [f for f in archive_files if f not in existing_archives]
                
                if not new_archive_files:
                    self.update_log("No new archive files to load.")
                    return

                load_archive_files(self, new_archive_files)
        
        except Exception as e:
            self.update_log(f"Error adding archive PKL files from directory: {str(e)}")

    def load_new_pkl_files(self, pkl_files):
        """Load only the newly added PKL files"""
        try:
            if not pkl_files:
                self.update_log("No PKL files to load")
                return
            
            # Process only the newly added files
            self._process_pkl_files_directly(pkl_files)
                
        except Exception as e:
            self.update_log(f"*** ERROR: Failed to load new PKL files ***")
            self.update_log(f"Exception: {str(e)}")
            if hasattr(self, 'print_updates') and self.print_updates:
                import traceback
                self.update_log(f"Traceback: {traceback.format_exc()}")

    def load_swath_pkl_from_list(self):
        """Load PKL files that are already in the swath_pkl_file_list"""
        # Debug logging to see if this function is being called
        if hasattr(self, 'update_log'):
            self.update_log("DEBUG: load_swath_pkl_from_list called", 'blue')
            import traceback
            self.update_log(f"DEBUG: load_swath_pkl_from_list call stack: {traceback.format_stack()[-3:-1]}", 'blue')
        
        try:
            # Get all files from the list
            pkl_files = []
            for i in range(self.swath_pkl_file_list.count()):
                item = self.swath_pkl_file_list.item(i)
                if item:
                    pkl_files.append(item.text())
            
            if not pkl_files:
                self.update_log("No PKL files in the list to load")
                return
            
            # Use the existing load_swath_pkl function but bypass the file dialog
            # We'll temporarily set the filenames and call the function
            original_filenames = getattr(self, 'filenames', [])
            self.filenames = pkl_files
            
            # Call the existing function - it will process the files in self.filenames
            try:
                from .libs.swath_coverage_lib import load_swath_pkl
            except ImportError:
                from libs.swath_coverage_lib import load_swath_pkl
            
            # We need to modify the function to skip the dialog
            # Let's call the core processing logic directly
            self._process_pkl_files_directly(pkl_files)
            
            # Restore original filenames
            self.filenames = original_filenames
                
        except Exception as e:
            self.update_log(f"*** ERROR: Failed to load swath pickle files ***")
            self.update_log(f"Exception: {str(e)}")
            if hasattr(self, 'print_updates') and self.print_updates:
                import traceback
                self.update_log(f"Traceback: {traceback.format_exc()}")
    
    def _process_pkl_files_directly(self, pkl_files):
        """Process PKL files using the same logic as load_swath_pkl but without the dialog"""
        # Debug logging to see when this method is called
        if hasattr(self, 'update_log'):
            self.update_log(f"DEBUG: _process_pkl_files_directly called with {len(pkl_files)} files", 'blue')
            import traceback
            self.update_log(f"DEBUG: Call stack: {traceback.format_stack()[-3:-1]}", 'blue')
            self.update_log(f"DEBUG: About to start processing PKL files...", 'blue')
        
        try:
            # Start operation logging
            if hasattr(self, 'start_operation_log'):
                self.start_operation_log("Loading Swath Pickle Files")
            else:
                self.update_log("=== STARTING: Loading Swath Pickle Files ===")
            
            # Initialize required variables
            if not hasattr(self, 'data_new'):
                self.data_new = {}
            else:
                # Ensure data_new is always a dictionary
                if not isinstance(self.data_new, dict):
                    self.data_new = {}
            if not hasattr(self, 'filenames'):
                self.filenames = []
            if not hasattr(self, 'det'):
                self.det = {}
            
            # Invalidate decimation cache when loading new data
            # Only invalidate if we're actually loading new files, not just refreshing
            if pkl_files:  # Only invalidate if we have files to process
                self._invalidate_decimation_cache()

            # Only this batch is processed below; reprocessing data_new would count earlier files again
            pkl_files = [path.replace('\\', '/') for path in pkl_files]  # same form as file dialog paths
            batch = []
            batch_sources = {}
            loaded_sources = loaded_swath_sources(self)

            total_files = len(pkl_files)
            try:
                from .libs.swath_coverage_lib import (
                    open_processing_progress_dialog,
                    update_processing_progress,
                    close_processing_progress_dialog,
                )
            except ImportError:
                from libs.swath_coverage_lib import (
                    open_processing_progress_dialog,
                    update_processing_progress,
                    close_processing_progress_dialog,
                )

            if total_files > 0:
                open_processing_progress_dialog(
                    self,
                    "Loading Swath PKL",
                    "Loading Swath PKL files...",
                    total_files
                )
            
            # Process each PKL file using the same logic as load_swath_pkl
            for i, pickle_file in enumerate(pkl_files):
                filename = os.path.basename(pickle_file)
                if update_processing_progress(
                    self,
                    i,
                    f"Current file [{i + 1}/{total_files}]: {filename}"
                ):
                    self.update_log("Loading cancelled by user.")
                    break
                try:
                    from .libs.swath_coverage_lib import load_pickle_file
                except ImportError:
                    from libs.swath_coverage_lib import load_pickle_file
                
                data, status = load_pickle_file(self, pickle_file)
                # Normalize/recover per-ping byte deltas so PKL data-rate matches raw behavior.
                try:
                    from .libs.swath_coverage_lib import recover_ping_bytes_from_pickle_data
                except ImportError:
                    from libs.swath_coverage_lib import recover_ping_bytes_from_pickle_data
                data = recover_ping_bytes_from_pickle_data(data)
                
                if status and data:
                    # Apply decimation if enabled
                    if hasattr(self, 'swath_pkl_dec_gb') and self.swath_pkl_dec_gb.isChecked():
                        try:
                            from .libs.swath_coverage_lib import apply_swath_pkl_decimation
                        except ImportError:
                            from libs.swath_coverage_lib import apply_swath_pkl_decimation
                        data = apply_swath_pkl_decimation(self, data)
                    
                    source_name = swath_pkl_source_name(data, filename)
                    if source_name in loaded_sources:
                        self.update_log(f"Skipped {filename}: soundings from {source_name} are already loaded")
                        continue
                    if 'fname' not in data:
                        data['fname'] = filename
                    fill_missing_swath_pkl_fields(self, data, pickle_file)
                    batch.append(data)
                    batch_sources[pickle_file] = source_name
                    loaded_sources.add(source_name)
                    self.filenames.append(pickle_file)
                    list_swath_pkl_file(self, pickle_file)
                    
                    self.update_log(f"✓ Loaded swath pickle: {filename} ({status})")
            
            # Process the loaded data using the same logic as load_swath_pkl
            if batch:
                try:
                    from .libs.swath_coverage_lib import interpretMode, sortDetectionsCoverage, update_system_info, refresh_plot, _install_coverage_det
                except ImportError:
                    from libs.swath_coverage_lib import interpretMode, sortDetectionsCoverage, update_system_info, refresh_plot, _install_coverage_det
                
                # Interpret modes and sort detections
                batch = interpretMode(self, batch, print_updates=self.print_updates)
                det_new = sortDetectionsCoverage(self, batch, print_updates=self.print_updates, params_only=False)

                if det_new.get('fname'):
                    clear_lasso_exclusions(self)
                    created = _install_coverage_det(self, det_new)
                    if created:
                        self.update_log(f"Created new detection dictionary with {len(self.det)} keys")
                    else:
                        self.update_log("Appended new data to existing detection dictionary")
                
                self.data_new = dict(enumerate([*(self.data_new or {}).values(), *batch]))
                self.swath_pkl_sources.update(batch_sources)
                
                # Update system information
                update_system_info(self, self.det, force_update=True)
                
                # Show the new data (removing all sources unchecks this); refreshed just below
                if self.det and not self.show_data_chk.isChecked():
                    self.show_data_chk.blockSignals(True)
                    self.show_data_chk.setChecked(True)
                    self.show_data_chk.blockSignals(False)
                
                # Refresh plot
                refresh_plot(self, print_time=True, call_source='load_swath_pkl_from_list')
                
                # Mark decimation cache as valid after successful processing
                self.decimation_cache_valid = True
                
                self.update_log(f"✓ Loaded {len(batch)} PKL files successfully")
            else:
                self.update_log("No new data loaded from PKL files")
                
        except Exception as e:
            self.update_log(f"*** ERROR: Failed to load swath pickle files ***")
            self.update_log(f"Exception: {str(e)}")
            if hasattr(self, 'print_updates') and self.print_updates:
                import traceback
                self.update_log(f"Traceback: {traceback.format_exc()}")
        finally:
            try:
                from .libs.swath_coverage_lib import close_processing_progress_dialog
            except ImportError:
                from libs.swath_coverage_lib import close_processing_progress_dialog
            close_processing_progress_dialog(self)
            # End operation logging
            if hasattr(self, 'end_operation_log'):
                self.end_operation_log("Loading Swath Pickle Files")
            else:
                self.update_log("=== COMPLETED: Loading Swath Pickle Files ===")

    def handle_save_all_plots(self):
        description = self.cruise_tb.text().strip()
        if not description:
            QtWidgets.QMessageBox.warning(self, "Missing Description", "Please enter a description before exporting analysis.")
            return
        save_all_plots(self)

    def handle_import_analysis_group(self):
        import_analysis_group(self)
        # Source lists usually clear the startup highlight; also cover imports
        # that brought in data without adding list rows.
        if getattr(self, 'det', None) or getattr(self, 'det_archive', None) or getattr(self, 'data_new', None):
            self._clear_startup_guide_highlight()


    def _check_decimation_settings_changed(self):
        """Check if decimation settings have changed since last cache"""
        current_settings = {}
        
        # Get current decimation settings for plotting (not just PKL loading)
        if hasattr(self, 'pt_count_gb'):
            current_settings['pt_count_enabled'] = self.pt_count_gb.isChecked()
            if hasattr(self, 'max_count_tb'):
                current_settings['max_count'] = self.max_count_tb.text()
            if hasattr(self, 'dec_fac_tb'):
                current_settings['dec_fac'] = self.dec_fac_tb.text()
            if hasattr(self, 'n_points_max_default'):
                current_settings['n_points_max_default'] = self.n_points_max_default
            if hasattr(self, 'keep_outer_soundings_chk'):
                current_settings['keep_outer'] = self.keep_outer_soundings_chk.isChecked()
            current_settings['export_max_count'] = getattr(self, 'export_point_limit', None)
        
        # Also check PKL loading decimation settings
        if hasattr(self, 'swath_pkl_dec_gb') and self.swath_pkl_dec_gb.isChecked():
            current_settings['pkl_decimation_enabled'] = True
            if hasattr(self, 'swath_pkl_max_tb'):
                current_settings['pkl_max_points'] = self.swath_pkl_max_tb.text()
            if hasattr(self, 'swath_pkl_dec_tb'):
                current_settings['pkl_dec_factor'] = self.swath_pkl_dec_tb.text()
        else:
            current_settings['pkl_decimation_enabled'] = False
        
        # Check if settings have changed
        if current_settings != self.last_decimation_settings:
            self.last_decimation_settings = current_settings.copy()
            return True
        return False
    
    def _check_filter_settings_changed(self):
        """Check if filter settings have changed since last cache"""
        current_settings = {}
        
        # Get current filter settings - only data processing filters, not display options
        if hasattr(self, 'angle_gb'):
            current_settings['angle_enabled'] = self.angle_gb.isChecked()
            if hasattr(self, 'min_angle_tb'):
                current_settings['min_angle'] = self.min_angle_tb.text()
            if hasattr(self, 'max_angle_tb'):
                current_settings['max_angle'] = self.max_angle_tb.text()
        
        if hasattr(self, 'depth_gb'):
            current_settings['depth_enabled'] = self.depth_gb.isChecked()
            if hasattr(self, 'min_depth_tb'):
                current_settings['min_depth'] = self.min_depth_tb.text()
            if hasattr(self, 'max_depth_tb'):
                current_settings['max_depth'] = self.max_depth_tb.text()
            if hasattr(self, 'min_depth_arc_tb'):
                current_settings['min_depth_arc'] = self.min_depth_arc_tb.text()
            if hasattr(self, 'max_depth_arc_tb'):
                current_settings['max_depth_arc'] = self.max_depth_arc_tb.text()
        
        if hasattr(self, 'bs_gb'):
            current_settings['bs_enabled'] = self.bs_gb.isChecked()
            if hasattr(self, 'min_bs_tb'):
                current_settings['min_bs'] = self.min_bs_tb.text()
            if hasattr(self, 'max_bs_tb'):
                current_settings['max_bs'] = self.max_bs_tb.text()

        if hasattr(self, 'speed_gb'):
            current_settings['speed_enabled'] = self.speed_gb.isChecked()
            if hasattr(self, 'min_speed_tb'):
                current_settings['min_speed'] = self.min_speed_tb.text()
            if hasattr(self, 'max_speed_tb'):
                current_settings['max_speed'] = self.max_speed_tb.text()
        
        if hasattr(self, 'rtp_angle_gb'):
            current_settings['rtp_angle_enabled'] = self.rtp_angle_gb.isChecked()
            if hasattr(self, 'rtp_angle_buffer_tb'):
                current_settings['rtp_angle_buffer'] = self.rtp_angle_buffer_tb.text()
        
        if hasattr(self, 'rtp_cov_gb'):
            current_settings['rtp_cov_enabled'] = self.rtp_cov_gb.isChecked()
            if hasattr(self, 'rtp_cov_buffer_tb'):
                current_settings['rtp_cov_buffer'] = self.rtp_cov_buffer_tb.text()
        
        # Depth reference also affects data processing
        if hasattr(self, 'ref_cbox'):
            current_settings['depth_ref'] = self.ref_cbox.currentText()
        
        # Check if settings have changed
        if current_settings != self.last_filter_settings:
            self.last_filter_settings = current_settings.copy()
            return True
        return False
    
    def _invalidate_decimation_cache(self):
        """Invalidate the decimation cache when settings change"""
        self.decimation_cache = {}
        self.decimation_cache_valid = False
        if hasattr(self, 'update_log'):
            self.update_log("DEBUG: Decimation cache invalidated", 'blue')
    
    def _generate_plot_cache_key(self, is_archive=False):
        """Generate a cache key based on settings that affect data processing (not visual params)"""
        key_parts = []
        
        # Depth reference setting affects data processing
        if hasattr(self, 'ref_cbox'):
            key_parts.append(f"ref:{self.ref_cbox.currentText()}")
        
        # Filter settings that affect which data points are included
        if hasattr(self, 'angle_gb') and self.angle_gb.isChecked():
            key_parts.append(f"angle:{self.min_angle_tb.text()}-{self.max_angle_tb.text()}")
        
        if hasattr(self, 'depth_gb') and self.depth_gb.isChecked():
            if is_archive and hasattr(self, 'min_depth_arc_tb'):
                key_parts.append(f"depth_arc:{self.min_depth_arc_tb.text()}-{self.max_depth_arc_tb.text()}")
            else:
                key_parts.append(f"depth:{self.min_depth_tb.text()}-{self.max_depth_tb.text()}")
        
        if hasattr(self, 'bs_gb') and self.bs_gb.isChecked():
            key_parts.append(f"bs:{self.min_bs_tb.text()}-{self.max_bs_tb.text()}")

        if hasattr(self, 'speed_gb') and self.speed_gb.isChecked():
            key_parts.append(f"speed:{self.min_speed_tb.text()}-{self.max_speed_tb.text()}")
        
        if hasattr(self, 'rtp_angle_gb') and self.rtp_angle_gb.isChecked():
            if hasattr(self, 'rtp_angle_buffer_tb'):
                key_parts.append(f"rtp_angle:{self.rtp_angle_buffer_tb.text()}")
        
        if hasattr(self, 'rtp_cov_gb') and self.rtp_cov_gb.isChecked():
            if hasattr(self, 'rtp_cov_buffer_tb'):
                key_parts.append(f"rtp_cov:{self.rtp_cov_buffer_tb.text()}")
        
        # Decimation settings
        if hasattr(self, 'pt_count_gb') and self.pt_count_gb.isChecked():
            if hasattr(self, 'max_count_tb'):
                key_parts.append(f"max_count:{self.max_count_tb.text()}")
            if hasattr(self, 'dec_fac_tb'):
                key_parts.append(f"dec_fac:{self.dec_fac_tb.text()}")
            if hasattr(self, 'keep_outer_soundings_chk'):
                key_parts.append(f"keep_outer:{self.keep_outer_soundings_chk.isChecked()}")
            key_parts.append(f"export_max:{getattr(self, 'export_point_limit', None)}")
        else:
            key_parts.append("pt_limit:off")
        
        # Archive flag
        key_parts.append(f"archive:{is_archive}")
        
        return "|".join(key_parts)
    
    def _should_use_decimation_cache(self):
        """Determine if we can use cached decimated data"""
        # Cache is invalid if:
        # 1. No cache exists
        # 2. Decimation settings changed
        # 3. Data processing filter settings changed (not display options)
        # 4. New data was loaded
        
        if not self.decimation_cache_valid:
            return False
        
        # Only check decimation settings - these are the only ones that affect data processing
        if self._check_decimation_settings_changed():
            self._invalidate_decimation_cache()
            return False
        
        # Check data processing filters
        if self._check_filter_settings_changed():
            self._invalidate_decimation_cache()
            return False
        
        return True


class NewPopup(QtWidgets.QWidget): # new class for additional plots
    def __init__(self):
        QtWidgets.QWidget.__init__(self)


def _apply_dark_fusion_theme(app):
    """Apply Fusion style with a dark palette so the GUI is consistently dark."""
    app.setStyle("Fusion")
    from PyQt6.QtGui import QPalette, QColor
    palette = QPalette()
    # Window and general background
    palette.setColor(QPalette.ColorRole.Window, QColor(53, 53, 53))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(240, 240, 240))
    palette.setColor(QPalette.ColorRole.Base, QColor(42, 42, 42))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(66, 66, 66))
    # Text and buttons
    palette.setColor(QPalette.ColorRole.Text, QColor(240, 240, 240))
    palette.setColor(QPalette.ColorRole.Button, QColor(53, 53, 53))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(240, 240, 240))
    palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 255, 255))
    # Highlight (selection)
    palette.setColor(QPalette.ColorRole.Highlight, QColor(42, 130, 218))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    # Disabled
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor(127, 127, 127))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(127, 127, 127))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(127, 127, 127))
    # Tooltip
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(53, 53, 53))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(240, 240, 240))
    # Placeholder
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(127, 127, 127))
    app.setPalette(palette)


if __name__ == '__main__':
    # PyInstaller windowed builds set stdout/stderr to None; Python 3.13 then
    # raises RuntimeError on faulthandler.enable() and print().
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')
    try:
        import faulthandler
        faulthandler.enable()
    except Exception:
        pass
    app = QtWidgets.QApplication(sys.argv)
    _apply_dark_fusion_theme(app)

    window_icon = os.path.join(MainWindow.media_path, 'mac.ico')
    if os.path.isfile(window_icon):
        app.setWindowIcon(QtGui.QIcon(window_icon))

    main = MainWindow()
    main.show()

    sys.exit(app.exec())
