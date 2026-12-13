#!/usr/bin/env python

# LinuxVitals - System Monitoring and Control Application for Linux
# Copyright (c) 2024 Noel Ejemyr <noelejemyr@protonmail.com>
#
# LinuxVitals is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# LinuxVitals is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import os
import signal
import subprocess
import gi

# Disable GTK accessibility bus lookup (must be set before Gtk is imported)
os.environ.setdefault('GTK_A11Y', 'none')

from gi.repository import GLib

# GTK's X11 backend (seen with GTK 4.24) warns "gdk_frame_timings_submitted()
# called on submitted frame" whenever a popup such as a dropdown list opens,
# in any GTK app. It is harmless, so that one message is dropped; everything
# else goes to GLib's default writer. GLib allows setting the writer only
# once, before anything is logged, so this runs before Gtk is imported.
_IGNORED_GTK_MESSAGES = ("gdk_frame_timings_submitted() called on submitted frame",)

def _log_writer(log_level, fields, n_fields, user_data):
    if log_level & GLib.LogLevelFlags.LEVEL_WARNING:
        message = GLib.log_writer_format_fields(log_level, fields, False)
        if any(ignored in message for ignored in _IGNORED_GTK_MESSAGES):
            return GLib.LogWriterOutput.HANDLED
    return GLib.log_writer_default(log_level, fields, user_data)

GLib.log_set_writer_func(_log_writer, None)

gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, GLib, Gdk
from core.config_setup import ConfigManager
from core.log_setup import LogSetup
from core.shared import GlobalState, GuiComponents
from ui.create_widgets import WidgetFactory
from utils.cpu_file_search import CPUFileSearch
from core.privileged_actions import PrivilegedActions
from core.apply_settings import SettingsApplier
from ui.settings_window_setup import SettingsWindow
from system.cpu_management import CPUManager
from system.memory_management import MemoryManager
from system.gpu_management import GPUManager
from system.disk_management import DiskManager
from system.process_management import ProcessManager
from system.mounts_management import MountsManager
from system.services_management import ServicesManager
from core.scale_management import ScaleManager
from ui.css_setup import CssManager
from core.task_scheduler import TaskScheduler
from ui.monitor_tab_setup import MonitorTabManager
from system.hardware_detector import HardwareDetector
from ui.dialog_manager import DialogManager
from ui import theme

class LinuxVitalsApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.LinuxVitals")

        # Set WM class so window managers can match this to the .desktop file
        GLib.set_prgname("org.LinuxVitals")
        GLib.set_application_name("LinuxVitals")

        # Set up paths
        self.script_dir = os.path.dirname(os.path.abspath(__file__))
        self.icon_path = os.path.join(self.script_dir, "icon", "LinuxVitals-Icon.png")

        # Initialize core components
        self._init_core_components()
        
        # Initialize managers
        self._init_managers()
        
        # Initialize UI components
        self._init_ui_components()
        
        # Detect hardware capabilities
        self.hardware_detector.detect_all_capabilities()

        # Index of the tab on screen, and whether updates are paused because
        # the window is minimized or hidden
        self.current_page_num = 0
        self.updates_paused = False

    def _init_core_components(self):
        """Initialize core application components"""
        self.config_manager = ConfigManager()
        self.log_setup = LogSetup(self.config_manager)
        self.logger = self.log_setup.logger
        self.global_state = GlobalState(self.config_manager, self.logger)
        self.gui_components = GuiComponents(self.logger)
        self.widget_factory = WidgetFactory(self.logger, self.global_state)
        self.cpu_file_search = CPUFileSearch(self.logger)
        self.privileged_actions = PrivilegedActions(self.logger)

    def _init_managers(self):
        """Initialize all management components"""
        self.settings_applier = SettingsApplier(
            self.logger, self.global_state, self.gui_components, self.widget_factory,
            self.cpu_file_search, self.privileged_actions, self.config_manager)
        
        self.cpu_manager = CPUManager(
            self.config_manager, self.logger, self.global_state, self.gui_components,
            self.widget_factory, self.cpu_file_search, self.privileged_actions, self.settings_applier)
        
        self.memory_manager = MemoryManager(self.logger, self.config_manager)
        self.gpu_manager = GPUManager(self.logger, self.config_manager,
                                      self.privileged_actions, self.settings_applier)
        self.settings_applier.gpu_manager = self.gpu_manager
        self.settings_applier.cpu_manager = self.cpu_manager
        # Rewrite the Apply on Boot script in the same password prompt as a setting
        self.privileged_actions.boot_update_provider = self.settings_applier.boot_update_command
        self.disk_manager = DiskManager(self.logger, self.config_manager)
        self.process_manager = ProcessManager(self.logger, self.config_manager, self.privileged_actions, self.widget_factory)
        self.process_manager.initialize_cpu_tracking()  # Initialize CPU tracking for accurate percentages
        self.mounts_manager = MountsManager(self.logger, self.widget_factory, self.privileged_actions)
        self.services_manager = ServicesManager(self.logger, self.widget_factory, self.privileged_actions)
        
        self.scale_manager = ScaleManager(
            self.config_manager, self.logger, self.global_state, self.gui_components,
            self.widget_factory, self.cpu_file_search, self.cpu_manager)
        
        self.css_manager = CssManager(self.config_manager, self.logger, self.widget_factory)

    def _init_ui_components(self):
        """Initialize UI-related components"""
        self.settings_window = SettingsWindow(
            self.config_manager, self.logger, self.global_state, self.gui_components,
            self.widget_factory, self.settings_applier, self.cpu_manager, 
            self.scale_manager, self.process_manager, self)

        self.task_scheduler = TaskScheduler(self.logger)
        
        self.hardware_detector = HardwareDetector(self.logger, self.cpu_file_search, self.gpu_manager)
        
        self.dialog_manager = DialogManager(self.logger, self.widget_factory, self.icon_path)
        
        self.monitor_tab_manager = MonitorTabManager(
            self.logger, self.widget_factory, self.cpu_manager,
            self.memory_manager, self.disk_manager, self.gpu_manager)
        
        # Pass monitor tab manager to CPU manager for conditional label creation
        self.cpu_manager.set_monitor_tab_manager(self.monitor_tab_manager)

    def do_activate(self):
        """Application activation - create and show main window"""
        try:
            self.setup_main_window()
            self.create_main_interface()
            self.setup_initial_state()
            self.window.present()
            self.watch_window_visibility()
            
            # Start with monitor tab active
            self.on_tab_switch(None, None, 0)
            
        except Exception as e:
            self.logger.error(f"Error during application activation: {e}")

    def setup_main_window(self):
        """Set up the main application window"""
        try:
            self.window = self.widget_factory.create_application_window(application=self)
            self.window.set_title("LinuxVitals")
            
            # Make window reference available to widget factory for dialogs
            self.widget_factory.main_window = self.window
            
            # Apply saved window size if enabled
            self.apply_saved_window_size()
            
            # Set minimum window size to prevent widget clipping
            self.window.set_size_request(800, 500)
            
            # Set application icon at application level (GTK4 way)
            if os.path.exists(self.icon_path):
                try:
                    # GTK4 uses the application icon, not window icon
                    # We need to register our icon with the icon theme
                    from gi.repository import Gtk, Gio
                    icon_theme = Gtk.IconTheme.get_for_display(self.window.get_display())
                    icon_theme.add_search_path(os.path.join(self.script_dir, "icon"))
                    self.logger.info(f"Added icon search path: {os.path.join(self.script_dir, 'icon')}")

                    # Set the icon for the application
                    icon = Gio.FileIcon.new(Gio.File.new_for_path(self.icon_path))
                    self.set_icon(icon)
                    self.logger.info(f"Set application icon from: {self.icon_path}")

                    # Check if .desktop file is installed
                    desktop_file = os.path.expanduser("~/.local/share/applications/org.LinuxVitals.desktop")
                    if not os.path.exists(desktop_file):
                        self.logger.warning("LinuxVitals .desktop file not found. The icon may not appear in taskbar/panel.")
                        self.logger.info("Run './install.sh' to install the .desktop file for proper icon display.")
                except Exception as e:
                    self.logger.error(f"Error setting application icon: {e}")
                
            # Save the window size when the window closes (not on every
            # resize step, which would rewrite the config file each time)
            self.window.connect("close-request", self.on_window_size_changed)
                
        except Exception as e:
            self.logger.error(f"Error setting up main window: {e}")

    def create_main_interface(self):
        """Create the main application interface"""
        try:
            # Main container
            self.main_box = self.widget_factory.create_vertical_box()
            self.window.set_child(self.main_box)
            
            # Create content area
            self.content_box = self.widget_factory.create_vertical_box(hexpand=True, vexpand=True)
            self.main_box.append(self.content_box)
            
            # Create navigation and content
            self.create_navigation()
            self.create_content_area()
            self.create_menu_button()
            
        except Exception as e:
            self.logger.error(f"Error creating main interface: {e}")

    def create_navigation(self):
        """Create the navigation sidebar"""
        try:
            # Horizontal box for navigation and content
            nav_content_box = self.widget_factory.create_horizontal_box(hexpand=True, vexpand=True)
            self.content_box.append(nav_content_box)
            
            # Navigation sidebar
            nav_frame = self.widget_factory.create_frame()
            nav_frame.set_size_request(150, -1)
            nav_content_box.append(nav_frame)
            
            # Navigation list
            self.navigation_listbox = self.widget_factory.create_listbox()
            self.navigation_listbox.add_css_class('navigation-sidebar')
            nav_frame.set_child(self.navigation_listbox)
            
            # Tab information
            self.tabs_info = [
                ("Monitor", "computer-symbolic"),
                ("Processes", "system-run-symbolic"),
                ("Mounts", "drive-harddisk-symbolic"),
                ("Services", "preferences-system-symbolic")
            ]
            
            # Add control tab if hardware supports it
            if self.hardware_detector.show_control_tab:
                self.tabs_info.insert(1, ("Control", "preferences-other-symbolic"))
            
            # Create navigation items
            for tab_name, icon_name in self.tabs_info:
                row = self.widget_factory.create_listbox_row()
                content_box = self.widget_factory.create_horizontal_box(
                    spacing=8, margin_start=8, margin_end=8, margin_top=6, margin_bottom=6)
                
                # Add icon
                try:
                    icon = self.widget_factory.create_image(icon_name, icon_size=Gtk.IconSize.NORMAL)
                except:
                    icon = self.widget_factory.create_image("application-default-symbolic", icon_size=Gtk.IconSize.NORMAL)
                content_box.append(icon)
                
                # Add label
                label = self.widget_factory.create_label(content_box, text=tab_name)
                label.set_halign(Gtk.Align.START)
                
                row.set_child(content_box)
                self.navigation_listbox.append(row)
            
            # Set default selection
            self.navigation_listbox.select_row(self.navigation_listbox.get_row_at_index(0))
            self.navigation_listbox.connect("row-selected", self.on_navigation_selected)
            
        except Exception as e:
            self.logger.error(f"Error creating navigation: {e}")

    def create_content_area(self):
        """Create the main content area with stack for different tabs"""
        try:
            # Content stack
            self.content_stack = self.widget_factory.create_stack(hexpand=True, vexpand=True)
            
            # Create scrolled windows for each tab
            self.monitor_scrolled = self.widget_factory.create_scrolled_window(
                policy=(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC),
                hexpand=True, vexpand=True)
            
            # Create container boxes for processes and services tabs (button bar + scrolled content)
            self.processes_container = self.widget_factory.create_vertical_box(hexpand=True, vexpand=True)
            self.services_container = self.widget_factory.create_vertical_box(hexpand=True, vexpand=True)
            
            # Create scrolled windows that will go inside the containers
            self.processes_scrolled = self.widget_factory.create_scrolled_window(
                policy=(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC),
                hexpand=True, vexpand=True)
            
            self.mounts_scrolled = self.widget_factory.create_scrolled_window(
                policy=(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC),
                hexpand=True, vexpand=True)
            
            self.services_scrolled = self.widget_factory.create_scrolled_window(
                policy=(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC),
                hexpand=True, vexpand=True)
            
            # Create content boxes
            self.monitor_box = self.widget_factory.create_vertical_box(
                margin_start=5, margin_end=5, margin_top=5, margin_bottom=5)
            self.monitor_scrolled.set_child(self.monitor_box)
            
            # Create grid for mounts tab (processes and services grids created in their widget methods)
            self.mounts_grid = self.widget_factory.create_grid()
            self.mounts_scrolled.set_child(self.mounts_grid)
            
            # Add to stack
            self.content_stack.add_named(self.monitor_scrolled, "monitor")
            self.content_stack.add_named(self.processes_container, "processes")
            self.content_stack.add_named(self.mounts_scrolled, "mounts")
            self.content_stack.add_named(self.services_container, "services")
            
            # Add control tab if supported
            if self.hardware_detector.show_control_tab:
                self.control_scrolled = self.widget_factory.create_scrolled_window(
                    policy=(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC),
                    hexpand=True, vexpand=True)
                self.control_box = self.widget_factory.create_vertical_box(
                    margin_start=5, margin_end=5, margin_top=5, margin_bottom=5)
                self.control_scrolled.set_child(self.control_box)
                self.content_stack.add_named(self.control_scrolled, "control")
            
            # Add stack to main content
            nav_content_box = self.content_box.get_first_child()
            nav_content_box.append(self.content_stack)
            
        except Exception as e:
            self.logger.error(f"Error creating content area: {e}")

    def create_menu_button(self):
        """Create the menu button"""
        try:
            # Header for content area with menu button
            content_header = self.widget_factory.create_horizontal_box(
                margin_start=5, margin_end=5, margin_top=3, margin_bottom=3)
            
            # Spacer to push menu button to the right
            spacer = self.widget_factory.create_horizontal_box(hexpand=True)
            content_header.append(spacer)
            
            # Menu button
            self.more_button = self.widget_factory.create_button(
                content_header, "", self.show_more_options)
            self.more_button.set_icon_name("open-menu-symbolic")
            
            # Insert header at top of content area
            self.content_box.prepend(content_header)
            
        except Exception as e:
            self.logger.error(f"Error creating menu button: {e}")

    def setup_initial_state(self):
        """Set up the initial application state"""
        try:
            # Initialize theme preference from GNOME settings
            self.setup_theme_preference()
            
            # Create widgets for each tab
            self.create_tab_widgets()
            
            # Add widgets to GUI components
            self.add_widgets_to_gui_components()
            
            # Apply CSS styling
            self.css_manager.apply_custom_styles()
            
            # Initialize dark mode checkbutton state to match current theme
            self.settings_window.init_dark_mode_setting()

            # Apply on Boot: the settings window's checkbutton, systemd check
            # and saved settings (checked against this system once the window shows)
            self.settings_applier.setup_gui_components()
            self.settings_applier.load_applied_settings()
            GLib.idle_add(self.init_apply_on_boot)
            
        except Exception as e:
            self.logger.error(f"Error setting up initial state: {e}")
    
    def init_apply_on_boot(self):
        try:
            self.settings_applier.initialize_settings_file()
            self.settings_applier.check_saved_settings(self.cpu_file_search.system_changes, self.window)
        except Exception as e:
            self.logger.error(f"Error initializing Apply on Boot: {e}")
        return False

    def setup_theme_preference(self):
        """Setup theme preference based on GNOME settings"""
        try:
            self.logger.info("Setting up theme preference...")
            
            # Get the default GTK settings
            settings = Gtk.Settings.get_default()
            if not settings:
                self.logger.error("Failed to get GTK settings")
                return
                
            # Check if we have a user override in config  
            user_preference = self.config_manager.get_setting("UI", "prefer_dark_theme", None)
            
            if user_preference is not None:
                # User has explicitly set a preference, use that
                prefer_dark = user_preference.lower() == 'true'
                self.logger.info(f"Using user theme preference: dark={prefer_dark}")
            else:
                # Try to detect system preference first
                prefer_dark = self._detect_system_theme_preference()
                if prefer_dark is None:
                    # No system preference detected, default to dark theme since user prefers it
                    prefer_dark = True
                    self.logger.info("No system preference detected, defaulting to dark theme")
                else:
                    self.logger.info(f"Detected system theme preference: dark={prefer_dark}")
            
            # Apply the theme preference (gtk-interface-color-scheme, or the
            # older gtk-application-prefer-dark-theme as a fallback)
            theme.set_dark(settings, prefer_dark)
            theme.watch_theme_changes(settings)
            self.logger.info(f"Applied theme preference: dark={prefer_dark}, verified: {theme.is_dark(settings)}")
            
            # Force a style refresh (GTK4 handles this automatically)
            
        except Exception as e:
            self.logger.error(f"Error setting up theme preference: {e}")
            
    def _detect_system_theme_preference(self):
        """Detect system theme preference using multiple methods"""
        try:
            # Method 1: Try GTK_THEME environment variable
            gtk_theme = os.environ.get('GTK_THEME', '')
            if 'dark' in gtk_theme.lower():
                return True
            elif gtk_theme and 'light' in gtk_theme.lower():
                return False
                
            # Method 2: Try reading gsettings if available
            try:
                import subprocess
                result = subprocess.run(['gsettings', 'get', 'org.gnome.desktop.interface', 'color-scheme'], 
                                      capture_output=True, text=True, timeout=2)
                if result.returncode == 0:
                    color_scheme = result.stdout.strip().strip("'\"")
                    if 'dark' in color_scheme.lower():
                        return True
                    elif 'light' in color_scheme.lower():
                        return False
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
                
            # Method 3: Check for common dark theme indicators
            theme_indicators = [
                os.environ.get('DESKTOP_SESSION', ''),
                os.environ.get('XDG_CURRENT_DESKTOP', ''),
                os.environ.get('QT_STYLE_OVERRIDE', '')
            ]
            
            for indicator in theme_indicators:
                if indicator and 'dark' in indicator.lower():
                    return True
                    
        except Exception as e:
            self.logger.warning(f"Error detecting system theme: {e}")
            
        return None  # Could not detect

    DEFAULT_WINDOW_SIZE = (1000, 700)
    OLD_DEFAULT_WINDOW_SIZE = (850, 550)   # saved by older versions on every close

    def apply_saved_window_size(self):
        """Start at the saved size if the window was resized, else the default"""
        width, height = self.DEFAULT_WINDOW_SIZE
        try:
            remember_size = self.config_manager.get_setting("UI", "remember_window_size", "true").lower() == "true"
            if remember_size:
                saved = (int(self.config_manager.get_setting("UI", "window_width", str(width))),
                         int(self.config_manager.get_setting("UI", "window_height", str(height))))
                # Older versions saved their default size even when nobody
                # resized the window; that isn't a size the user chose
                if saved != self.OLD_DEFAULT_WINDOW_SIZE:
                    width, height = max(800, saved[0]), max(500, saved[1])
        except (ValueError, Exception) as e:
            self.logger.warning(f"Error reading saved window size, using defaults: {e}")
        self.window.set_default_size(width, height)
        self.logger.info(f"Window size: {width}x{height}")

    def on_window_size_changed(self, window, param=None):
        """Save the window size, if enabled (called when the window closes)"""
        try:
            remember_size = self.config_manager.get_setting("UI", "remember_window_size", "true").lower() == "true"
            
            if remember_size:
                width, height = window.get_default_size()
                if width > 0 and height > 0:
                    self.config_manager.set_setting("UI", "window_width", str(width))
                    self.config_manager.set_setting("UI", "window_height", str(height))
                    self.logger.info(f"Saved window size: {width}x{height}")
                    
        except Exception as e:
            self.logger.warning(f"Error saving window size: {e}")
        return False  # let the window close

    def create_tab_widgets(self):
        """Create widgets for all tabs"""
        try:
            # Monitor tab
            self.monitor_tab_manager.create_monitor_widgets(self.monitor_box)
            self.clock_labels = self.monitor_tab_manager.clock_labels
            self.usage_labels = self.monitor_tab_manager.usage_labels
            self.cpu_graphs = self.monitor_tab_manager.cpu_graphs
            self.avg_usage_graph = self.monitor_tab_manager.avg_usage_graph
            self.avg_clock_label = self.monitor_tab_manager.avg_clock_label
            self.avg_usage_label = self.monitor_tab_manager.avg_usage_label
            self.package_temp_label = self.monitor_tab_manager.package_temp_label
            self.current_governor_label = self.monitor_tab_manager.current_governor_label
            self.thermal_throttle_label = self.monitor_tab_manager.thermal_throttle_label
            
            # Processes tab
            self.create_processes_widgets()
            
            # Mounts tab
            self.create_mounts_widgets()
            
            # Services tab
            self.create_services_widgets()
            
            # Control tab (if supported)
            if self.hardware_detector.show_control_tab and hasattr(self, 'control_box'):
                self.create_control_widgets()
                
        except Exception as e:
            self.logger.error(f"Error creating tab widgets: {e}")

    def create_processes_widgets(self):
        """Create widgets for the processes tab"""
        try:
            # Process menu bar (at top of container, outside scrolled window)
            self.create_process_menu_bar()
            
            # Add scrolled window to container
            self.processes_container.append(self.processes_scrolled)
            
            # Create grid inside scrolled window for tree view
            self.processes_grid = self.widget_factory.create_grid()
            self.processes_scrolled.set_child(self.processes_grid)
            
            # Process tree view (inside scrolled window)
            process_tree = self.process_manager.create_process_tree_view()
            if process_tree:
                self.processes_grid.attach(process_tree, 0, 0, 1, 1)
                # Connect selection change handler
                self.process_manager.set_selection_changed_callback(self.on_process_selection_changed)
                
        except Exception as e:
            self.logger.error(f"Error creating processes widgets: {e}")

    def create_process_menu_bar(self):
        """Create the process management menu bar"""
        try:
            menu_bar = self.widget_factory.create_horizontal_box(spacing=5, margin_start=5, margin_top=5, margin_bottom=5)
            
            # Process action buttons
            self.end_button = self.widget_factory.create_button(menu_bar, "End", self.end_selected_process)
            self.kill_button = self.widget_factory.create_button(menu_bar, "Kill", self.kill_selected_process)
            self.stop_button = self.widget_factory.create_button(menu_bar, "Stop", self.stop_selected_process)
            self.properties_button = self.widget_factory.create_button(menu_bar, "Properties", self.show_selected_process_properties)
            
            # Initially hide all process buttons
            self.set_process_buttons_visible(False)
            
            # Add menu bar to container (outside scrolled window)
            self.processes_container.append(menu_bar)
            
        except Exception as e:
            self.logger.error(f"Error creating process menu bar: {e}")

    def create_mounts_widgets(self):
        """Create widgets for the mounts tab"""
        try:
            # Mounts tree view
            mounts_tree = self.mounts_manager.create_mounts_tree_view()
            if mounts_tree:
                self.mounts_grid.attach(mounts_tree, 0, 0, 1, 1)
                
        except Exception as e:
            self.logger.error(f"Error creating mounts widgets: {e}")

    def create_services_widgets(self):
        """Create widgets for the services tab"""
        try:
            # Services menu bar (at top of container, outside scrolled window)
            self.create_services_menu_bar()

            # Filter controls right under it, also outside the scrolled
            # window, so they stay in place while the list scrolls
            self.create_services_filter_controls()

            # Add scrolled window to container
            self.services_container.append(self.services_scrolled)
            
            # Create grid inside scrolled window for the tree view
            self.services_grid = self.widget_factory.create_grid()
            self.services_scrolled.set_child(self.services_grid)
            
            # Services tree view (inside scrolled window)
            services_tree = self.services_manager.create_services_tree_view()
            if services_tree:
                self.services_grid.attach(services_tree, 0, 0, 1, 1)
                # Connect selection change handler
                self.services_manager.set_selection_changed_callback(self.on_service_selection_changed)
                
        except Exception as e:
            self.logger.error(f"Error creating services widgets: {e}")

    def create_services_filter_controls(self):
        """Create filter controls for services"""
        try:
            filter_box = self.widget_factory.create_horizontal_box(spacing=10, margin_start=5, margin_bottom=5)
            
            # Filter checkboxes
            self.systemd_check = self.widget_factory.create_checkbutton(filter_box, "Systemd Services", True)
            self.autostart_check = self.widget_factory.create_checkbutton(filter_box, "Autostart Applications", True)
            self.running_only_check = self.widget_factory.create_checkbutton(filter_box, "Running Only", False)
            
            # Connect signals
            self.systemd_check.connect("toggled", self.on_filter_changed)
            self.autostart_check.connect("toggled", self.on_filter_changed)
            self.running_only_check.connect("toggled", self.on_filter_changed)
            
            self.services_container.append(filter_box)
            
        except Exception as e:
            self.logger.error(f"Error creating services filter controls: {e}")

    def create_services_menu_bar(self):
        """Create the services management menu bar"""
        try:
            menu_bar = self.widget_factory.create_horizontal_box(spacing=5, margin_start=5, margin_top=5, margin_bottom=5)
            
            # Service action buttons
            self.service_start_button = self.widget_factory.create_button(menu_bar, "Start", self.start_selected_service)
            self.service_stop_button = self.widget_factory.create_button(menu_bar, "Stop", self.stop_selected_service)
            self.service_restart_button = self.widget_factory.create_button(menu_bar, "Restart", self.restart_selected_service)
            self.service_enable_button = self.widget_factory.create_button(menu_bar, "Enable", self.enable_selected_service)
            self.service_disable_button = self.widget_factory.create_button(menu_bar, "Disable", self.disable_selected_service)
            self.service_properties_button = self.widget_factory.create_button(menu_bar, "Properties", self.show_selected_service_properties)
            
            # Initially hide all service buttons
            self.set_service_buttons_visible(False)
            
            # Add menu bar to container (outside scrolled window)
            self.services_container.append(menu_bar)
            
        except Exception as e:
            self.logger.error(f"Error creating services menu bar: {e}")

    def create_control_widgets(self):
        """Create widgets for the control tab"""
        try:
            # Create CPU frequency control section
            self.create_frequency_control_section()
            
            # Create CPU governor control section
            self.create_governor_control_section()
            
            # Create CPU boost control section (only if boost is supported)
            if self.cpu_manager.is_boost_supported():
                self.create_boost_control_section()
            
            # Create TDP control section (Intel/AMD)
            self.create_tdp_control_section()
            
            # Create PBO control section (AMD)
            self.create_pbo_control_section()
            
            # Create EPB control section (Intel)
            self.create_epb_control_section()

            # Create a clock control section for every GPU that has one
            for gpu in self.gpu_manager.controllable_gpus():
                self.create_gpu_clock_control_section(gpu)

            # Clock offsets are a separate option (e.g. NVIDIA with Coolbits)
            for gpu in self.gpu_manager.offset_gpus():
                self.create_gpu_offset_control_section(gpu)
            
        except Exception as e:
            self.logger.error(f"Error creating control widgets: {e}")

    def create_frequency_control_section(self):
        """Create CPU frequency control widgets using scale manager"""
        try:
            # Frequency control frame
            freq_frame = self.widget_factory.create_frame()
            freq_frame.set_label("CPU Frequency Control")
            self.control_box.append(freq_frame)
            
            freq_box = self.widget_factory.create_vertical_box(margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            freq_frame.set_child(freq_box)
            
            # Select all threads control
            select_all_box = self.widget_factory.create_horizontal_box(spacing=10)
            freq_box.append(select_all_box)
            
            self.select_all_threads_checkbutton = self.widget_factory.create_checkbutton(
                select_all_box, "Select All Threads", True, self.on_select_all_threads_toggled)
            
            # Sync scales checkbutton in the same row
            self.sync_scales_checkbutton = self.widget_factory.create_checkbutton(
                select_all_box, "Sync Scales", self.global_state.sync_scales, self.scale_manager.on_sync_scales_change)
            
            # Apply button in the same row
            self.apply_max_min_button = self.widget_factory.create_button(
                select_all_box, "Apply Frequency Limits", self.cpu_manager.apply_cpu_clock_speed_limits)
            self.apply_max_min_button.set_hexpand(False)
            
            # Create a flow box for thread controls (similar to monitor tab)
            threads_flow = self.widget_factory.create_flowbox(
                valign=Gtk.Align.START,
                max_children_per_line=6,  # More flexible layout
                min_children_per_line=2,
                row_spacing=10,
                column_spacing=10,
                homogeneous=True,
                selection_mode=Gtk.SelectionMode.NONE)
            freq_box.append(threads_flow)
            
            # Initialize storage
            self.cpu_max_min_checkbuttons = {}
            self.min_scales = {}
            self.max_scales = {}
            self.min_freq_labels = {}  # Store min frequency labels
            self.max_freq_labels = {}  # Store max frequency labels
            
            # Get cached frequency limits from scale manager
            min_freqs, max_freqs = self.scale_manager._cached_freqs or ([1000] * self.cpu_file_search.thread_count, [3000] * self.cpu_file_search.thread_count)
            
            # Create thread control boxes
            for i in range(self.cpu_file_search.thread_count):
                # Create frame for each thread
                thread_frame = self.widget_factory.create_frame()
                # Restore size constraints to prevent label corruption
                thread_frame.set_size_request(180, 160)
                threads_flow.append(thread_frame)
                
                thread_box = self.widget_factory.create_vertical_box(margin_start=8, margin_end=8, margin_top=5, margin_bottom=5, spacing=8)
                thread_frame.set_child(thread_box)
                
                # Thread header with enable checkbox
                header_box = self.widget_factory.create_horizontal_box()
                thread_box.append(header_box)
                
                self.cpu_max_min_checkbuttons[i] = self.widget_factory.create_checkbutton(
                    header_box, f"CPU {i}", True)
                self.cpu_max_min_checkbuttons[i].add_css_class('small-label')
                
                # Connect signal to sync with "Select All Threads" checkbox
                self.cpu_max_min_checkbuttons[i].connect("toggled", self.on_individual_thread_toggled)
                
                # Get frequency limits for this thread
                min_freq = min_freqs[i] if i < len(min_freqs) else 1000
                max_freq = max_freqs[i] if i < len(max_freqs) else 3000
                
                # Min frequency section
                min_section = self.widget_factory.create_vertical_box(spacing=2)
                thread_box.append(min_section)
                
                min_header = self.widget_factory.create_horizontal_box()
                min_section.append(min_header)
                
                min_title = self.widget_factory.create_label(min_header, "Minimum:")
                min_title.set_halign(Gtk.Align.START)
                min_title.add_css_class('small-label')
                
                # Spacer to push frequency label to the right
                min_spacer = self.widget_factory.create_horizontal_box(hexpand=True)
                min_header.append(min_spacer)
                
                # Create label with proper MHz/GHz display
                if self.global_state.display_ghz:
                    min_freq_label = self.widget_factory.create_label(min_header, f"{min_freq/1000:.2f} GHz")
                else:
                    min_freq_label = self.widget_factory.create_label(min_header, f"{min_freq:.0f} MHz")
                min_freq_label.set_halign(Gtk.Align.END)
                min_freq_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
                min_freq_label.set_size_request(80, -1)  # Minimum width for frequency display
                min_freq_label.add_css_class('small-label')
                min_freq_label.set_name(f"min_freq_label_{i}")  # Add name for later reference
                self.min_freq_labels[i] = min_freq_label  # Store reference
                
                # Min frequency scale - create without dynamic label
                adjustment = self.widget_factory.create_adjustment(lower=min_freq, upper=max_freq, step_increment=1)
                scale = self.widget_factory.create_scale_widget(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adjustment)
                scale.set_draw_value(False)
                scale.set_name(f"cpu_min_scale_{i}")
                scale.set_value(min_freq)
                scale.set_size_request(160, 30)  # Fixed size needed for stable label rendering
                scale.connect("value-changed", self.scale_manager.update_min_max_labels)
                min_section.append(scale)
                self.min_scales[i] = scale
                
                # Connect to update frequency label with MHz/GHz support
                def make_min_freq_updater(label, global_state):
                    def update_min_freq_label(scale):
                        value = scale.get_value()
                        if global_state.display_ghz:
                            label.set_text(f"{value/1000:.2f} GHz")
                        else:
                            label.set_text(f"{value:.0f} MHz")
                    return update_min_freq_label
                scale.connect("value-changed", make_min_freq_updater(min_freq_label, self.global_state))
                
                # Add some spacing between min and max sections
                spacer = self.widget_factory.create_vertical_box()
                spacer.set_size_request(-1, 5)  # 5px vertical space
                thread_box.append(spacer)
                
                # Max frequency section
                max_section = self.widget_factory.create_vertical_box(spacing=2)
                thread_box.append(max_section)
                
                max_header = self.widget_factory.create_horizontal_box()
                max_section.append(max_header)
                
                max_title = self.widget_factory.create_label(max_header, "Maximum:")
                max_title.set_halign(Gtk.Align.START)
                max_title.add_css_class('small-label')
                
                # Spacer to push frequency label to the right
                max_spacer = self.widget_factory.create_horizontal_box(hexpand=True)
                max_header.append(max_spacer)
                
                # Create label with proper MHz/GHz display
                if self.global_state.display_ghz:
                    max_freq_label = self.widget_factory.create_label(max_header, f"{max_freq/1000:.2f} GHz")
                else:
                    max_freq_label = self.widget_factory.create_label(max_header, f"{max_freq:.0f} MHz")
                max_freq_label.set_halign(Gtk.Align.END)
                max_freq_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
                max_freq_label.set_size_request(80, -1)  # Minimum width for frequency display
                max_freq_label.add_css_class('small-label')
                max_freq_label.set_name(f"max_freq_label_{i}")  # Add name for later reference
                self.max_freq_labels[i] = max_freq_label  # Store reference
                
                # Max frequency scale - create without dynamic label
                adjustment = self.widget_factory.create_adjustment(lower=min_freq, upper=max_freq, step_increment=1)
                scale = self.widget_factory.create_scale_widget(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adjustment)
                scale.set_draw_value(False)
                scale.set_name(f"cpu_max_scale_{i}")
                scale.set_value(max_freq)
                scale.set_size_request(160, 30)  # Fixed size needed for stable label rendering
                scale.connect("value-changed", self.scale_manager.update_min_max_labels)
                max_section.append(scale)
                self.max_scales[i] = scale
                
                # Connect to update frequency label with MHz/GHz support
                def make_max_freq_updater(label, global_state):
                    def update_max_freq_label(scale):
                        value = scale.get_value()
                        if global_state.display_ghz:
                            label.set_text(f"{value/1000:.2f} GHz")
                        else:
                            label.set_text(f"{value:.0f} MHz")
                    return update_max_freq_label
                scale.connect("value-changed", make_max_freq_updater(max_freq_label, self.global_state))
            
        except Exception as e:
            self.logger.error(f"Error creating frequency control section: {e}")

    def on_select_all_threads_toggled(self, checkbutton):
        """Handle select all threads checkbox toggle"""
        try:
            select_all = checkbutton.get_active()
            # Temporarily block individual thread signals to avoid infinite loop
            for i in range(self.cpu_file_search.thread_count):
                if i in self.cpu_max_min_checkbuttons:
                    self.cpu_max_min_checkbuttons[i].handler_block_by_func(self.on_individual_thread_toggled)
                    self.cpu_max_min_checkbuttons[i].set_active(select_all)
                    self.cpu_max_min_checkbuttons[i].handler_unblock_by_func(self.on_individual_thread_toggled)
        except Exception as e:
            self.logger.error(f"Error toggling select all threads: {e}")

    def on_individual_thread_toggled(self, checkbutton):
        """Handle individual thread checkbox toggle - sync with Select All checkbox"""
        try:
            # Check if all individual thread checkboxes are active
            all_active = True
            for i in range(self.cpu_file_search.thread_count):
                if i in self.cpu_max_min_checkbuttons:
                    if not self.cpu_max_min_checkbuttons[i].get_active():
                        all_active = False
                        break
            
            # Update "Select All Threads" checkbox to match
            # Block the signal to avoid infinite loop
            self.select_all_threads_checkbutton.handler_block_by_func(self.on_select_all_threads_toggled)
            self.select_all_threads_checkbutton.set_active(all_active)
            self.select_all_threads_checkbutton.handler_unblock_by_func(self.on_select_all_threads_toggled)
            
        except Exception as e:
            self.logger.error(f"Error syncing individual thread toggle: {e}")

    def create_governor_control_section(self):
        """Create CPU governor control widgets"""
        try:
            # Governor control frame
            gov_frame = self.widget_factory.create_frame()
            gov_frame.set_label("CPU Governor Control")
            self.control_box.append(gov_frame)
            
            gov_box = self.widget_factory.create_vertical_box(margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            gov_frame.set_child(gov_box)
            
            # Governor dropdown
            gov_label = self.widget_factory.create_label(gov_box, "Select CPU Governor:")
            
            # Create dropdown with placeholder
            governors_list = ["Select Governor"]
            self.governor_dropdown = self.widget_factory.create_dropdown(gov_box, governors_list, self.cpu_manager.set_cpu_governor)
            
            # Assign dropdown to CPU manager before updating
            self.cpu_manager.governor_dropdown = self.governor_dropdown
            
            # Update with available governors - schedule it to run after the UI is fully created
            GLib.idle_add(self.cpu_manager.update_governor_dropdown)
            
        except Exception as e:
            self.logger.error(f"Error creating governor control section: {e}")

    def create_gpu_clock_control_section(self, gpu):
        """Create clock control widgets for one GPU"""
        try:
            gpu_frame = self.widget_factory.create_frame()
            gpu_frame.set_label(f"GPU Clock Control: {gpu.name}")
            self.control_box.append(gpu_frame)

            gpu_box = self.widget_factory.create_vertical_box(
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            gpu_frame.set_child(gpu_box)

            gpu.current_clock_label = self.widget_factory.create_label(
                gpu_box, "Current GPU clock: N/A")
            self.widget_factory.create_label(gpu_box, f"Select {gpu.control.description.lower()}:")
            gpu.clock_dropdown = self.widget_factory.create_dropdown(
                gpu_box, self.gpu_manager.clock_dropdown_values(gpu),
                lambda dropdown, _param=None, g=gpu: self.gpu_manager.set_gpu_clock(g, dropdown))

            GLib.idle_add(self.gpu_manager.update_current_clock_labels)

        except Exception as e:
            self.logger.error(f"Error creating GPU clock control section: {e}")

    def create_gpu_offset_control_section(self, gpu):
        """Create core/memory clock offset widgets for one GPU"""
        try:
            frame = self.widget_factory.create_frame()
            frame.set_label(f"GPU Clock Offsets: {gpu.name}")
            self.control_box.append(frame)

            box = self.widget_factory.create_vertical_box(
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            frame.set_child(box)

            def offset_text(r, value):
                return f"{r.label}: {int(value):+d} MHz  (range {r.low:+d} to {r.high:+d} MHz)"

            gpu.offset_scales = {}
            for r in gpu.offsets.ranges.values():
                label = self.widget_factory.create_label(box, offset_text(r, r.value))
                label.set_halign(Gtk.Align.START)
                adjustment = self.widget_factory.create_adjustment(
                    lower=r.low, upper=r.high, step_increment=1)
                scale = self.widget_factory.create_scale_widget(adjustment=adjustment)
                scale.set_value(r.value)
                scale.set_round_digits(0)
                scale.connect("value-changed",
                              lambda s, r=r, l=label: l.set_text(offset_text(r, s.get_value())))
                box.append(scale)
                gpu.offset_scales[r.key] = scale

            buttons = self.widget_factory.create_horizontal_box(spacing=10)
            box.append(buttons)
            status = self.widget_factory.create_label(box, gpu.offsets.lasts)
            status.set_halign(Gtk.Align.START)
            status.set_wrap(True)

            def apply(values):
                for b in (apply_button, reset_button):
                    b.set_sensitive(False)
                status.set_text("Applying...")

                def done(error):
                    for b in (apply_button, reset_button):
                        b.set_sensitive(True)
                    for key, r in gpu.offsets.ranges.items():   # show what is set now
                        gpu.offset_scales[key].set_value(r.value)
                    status.set_text(f"Failed: {error}" if error
                                    else f"Applied. {gpu.offsets.lasts}")
                self.gpu_manager.apply_gpu_offsets(gpu, values, done)

            apply_button = self.widget_factory.create_button(
                buttons, "Apply Offsets",
                lambda _w: apply({k: int(round(s.get_value())) for k, s in gpu.offset_scales.items()}))
            reset_button = self.widget_factory.create_button(
                buttons, "Reset to 0",
                lambda _w: apply({k: 0 for k in gpu.offset_scales}))

        except Exception as e:
            self.logger.error(f"Error creating GPU offset control section: {e}")

    def create_boost_control_section(self):
        """Create CPU boost control widgets"""
        try:
            # Boost control frame
            boost_frame = self.widget_factory.create_frame()
            boost_frame.set_label("CPU Boost Control")
            self.control_box.append(boost_frame)
            
            boost_box = self.widget_factory.create_vertical_box(margin_start=10, margin_end=10, margin_top=10, margin_bottom=10)
            boost_frame.set_child(boost_box)
            
            # Boost checkbox
            self.boost_checkbutton = self.widget_factory.create_checkbutton(boost_box, "Enable CPU Boost", False)
            self.boost_checkbutton.connect("toggled", self.cpu_manager.toggle_boost)
            
        except Exception as e:
            self.logger.error(f"Error creating boost control section: {e}")

    def create_tdp_control_section(self):
        """Create TDP control widgets"""
        try:
            # Check if TDP control is available
            if self.cpu_file_search.cpu_type == "Intel":
                max_tdp = self.cpu_manager.get_allowed_tdp_values()
                if max_tdp:
                    self.create_intel_tdp_widgets(max_tdp)
            elif self.cpu_file_search.cpu_type == "Other":
                self.create_amd_power_section()
                
        except Exception as e:
            self.logger.error(f"Error creating TDP control section: {e}")

    def create_intel_tdp_widgets(self, max_tdp):
        """Create Intel TDP control widgets"""
        try:
            # Intel TDP control frame
            tdp_frame = self.widget_factory.create_frame()
            tdp_frame.set_label("Intel TDP Control")
            self.control_box.append(tdp_frame)
            
            tdp_box = self.widget_factory.create_vertical_box(margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            tdp_frame.set_child(tdp_box)
            
            # TDP scale
            tdp_label = self.widget_factory.create_label(tdp_box, f"TDP: {max_tdp:.1f} W")
            self.tdp_scale = self.widget_factory.create_scale(tdp_box, None, 5.0, max_tdp)
            
            # Update label on value change and set initial value
            if self.tdp_scale:
                self.tdp_scale.set_value(max_tdp)
                def update_tdp_label(scale):
                    tdp_label.set_text(f"TDP: {scale.get_value():.1f} W")
                self.tdp_scale.connect("value-changed", update_tdp_label)
            
            # Apply button
            self.apply_tdp_button = self.widget_factory.create_button(tdp_box, "Apply TDP", self.cpu_manager.set_intel_tdp)
            
        except Exception as e:
            self.logger.error(f"Error creating Intel TDP widgets: {e}")

    # ---- AMD SMU settings (ryzen_smu) ----

    def read_amd_values(self, button=None):
        """Read the AMD values that need root (one password prompt) and hand
        them to every section that registered for them"""
        if button:
            button.set_sensitive(False)

        def done(ok, result):
            if button:
                button.set_sensitive(True)
            for callback in getattr(self, '_amd_read_callbacks', []):
                callback(ok, result)
        self.cpu_manager.read_amd_values(done)

    def _amd_read_button(self, box, on_result):
        self._amd_read_callbacks = getattr(self, '_amd_read_callbacks', []) + [on_result]
        return self.widget_factory.create_button(box, "Read Current Values", self.read_amd_values)

    def create_amd_power_section(self):
        """AMD power limits, temperature limit and power mode, on the CPU
        families with confirmed commands (see utils/amd_power_limits.py)"""
        try:
            from utils import amd_power_limits, amd_smu
            _codename, family = amd_power_limits.detect()
            if family is None:
                return
            if not amd_smu.driver_loaded():
                self.logger.info(f"Power limits: {family.name} is supported, but the ryzen_smu driver is not loaded")
                return

            frame = self.widget_factory.create_frame()
            frame.set_label("AMD PPT and Temperature Limits" if family.kind == 'desktop' else "AMD Power Limits")
            self.control_box.append(frame)
            box = self.widget_factory.create_vertical_box(
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            frame.set_child(box)

            # Current values need root: the sliders start at the last applied
            # value (or a typical one) until "Read Current Values" is used
            self.settings_applier.load_applied_settings()
            saved = self.settings_applier.applied_settings.get("amd_power", {})
            w_low, w_high = self.global_state.TDP_SCALE_MIN, self.global_state.TDP_SCALE_MAX
            scales = {}
            for limit in family.limits:
                celsius = limit.unit == 'C'
                low, high = (50, 100) if celsius else (w_low, w_high)
                default = 95 if celsius else (65000 if family.kind == 'desktop' else 25000)
                start = saved.get(limit.key, default)
                start = start if celsius else start / 1000
                label = self.widget_factory.create_label(box, "")
                label.set_halign(Gtk.Align.START)
                scale = self.widget_factory.create_scale_widget(
                    adjustment=self.widget_factory.create_adjustment(lower=low, upper=high, step_increment=1))
                scale.set_round_digits(0)
                update = lambda s, l=label, lim=limit, c=celsius: l.set_text(
                    f"{lim.label}: {s.get_value():.0f} {'°C' if c else 'W'}")
                scale.connect("value-changed", update)
                scale.set_value(min(max(start, low), high))
                update(scale)
                box.append(scale)
                scales[limit.key] = (scale, celsius)

            mode_dropdown = None
            if family.modes:
                mode_box = self.widget_factory.create_horizontal_box(spacing=10)
                box.append(mode_box)
                self.widget_factory.create_label(mode_box, "Power mode:")
                mode_keys = [None] + sorted(family.modes)
                mode_dropdown = self.widget_factory.create_dropdown(
                    mode_box, ["Leave unchanged"] + [amd_power_limits.MODE_LABELS[m] for m in mode_keys[1:]],
                    lambda *_a: None)
                if saved.get('mode') in family.modes:
                    mode_dropdown.set_selected(mode_keys.index(saved['mode']))

            last = ", ".join(f"{k} {v}" if k == 'mode' else f"{k} {v} °C" if k == 'tctl' else f"{k} {v / 1000:g} W"
                             for k, v in saved.items())
            notes = [f"{family.name}.", f"Last applied: {last}." if last else "",
                     "Values last until reboot; use Apply on Boot to keep them.",
                     f"The power slider range ({w_low}-{w_high} W) is set by tdp_scale_minimum / "
                     "tdp_scale_maximum in config.ini."]
            if family.modes:
                notes.append("The firmware also switches the power mode by itself when AC power is "
                             "plugged in or out.")
            status = self.widget_factory.create_label(box, " ".join(n for n in notes if n))
            status.set_halign(Gtk.Align.START)
            status.set_wrap(True)

            buttons = self.widget_factory.create_horizontal_box(spacing=10)
            box.append(buttons)

            def apply(_button):
                apply_button.set_sensitive(False)
                status.set_text("Applying...")

                def done(ok, message):
                    apply_button.set_sensitive(True)
                    status.set_text(message if ok else f"Not applied: {message}")
                values = {k: int(round(s.get_value())) * (1 if c else 1000) for k, (s, c) in scales.items()}
                mode = mode_keys[mode_dropdown.get_selected()] if mode_dropdown else None
                self.cpu_manager.set_amd_power_limits(values, done, mode=mode)

            apply_button = self.widget_factory.create_button(buttons, "Apply", apply)

            def on_read(ok, result):
                power = (result or {}).get('power', {})
                if not ok or not power.get('ok'):
                    status.set_text(f"Reading failed: {power.get('message') or result or 'canceled'}")
                    return
                shown = []
                for key, (scale, celsius) in scales.items():
                    watts = power['values'].get(key)
                    if watts is None:
                        shown.append(f"{key}: can't be read")
                    else:
                        scale.set_value(watts)
                        shown.append(f"{key}: {watts:g} W")
                status.set_text("Current values (from the SMU's PM table): " + ", ".join(shown) + ".")
            self._amd_read_button(buttons, on_read)

        except Exception as e:
            self.logger.error(f"Error creating AMD power limit section: {e}")

    def _offset_row(self, box, title, low, high, saved, apply_fn):
        """A curve offset slider with Apply / Reset to 0; returns (scale, status label)"""
        text = lambda v: f"{title}: {int(v):+d}  (range {low:+d} to {high:+d}; negative lowers the voltage)"
        label = self.widget_factory.create_label(box, text(saved))
        label.set_halign(Gtk.Align.START)
        scale = self.widget_factory.create_scale_widget(
            adjustment=self.widget_factory.create_adjustment(lower=low, upper=high, step_increment=1))
        scale.set_round_digits(0)
        scale.set_value(saved)
        scale.connect("value-changed", lambda s: label.set_text(text(s.get_value())))
        box.append(scale)
        buttons = self.widget_factory.create_horizontal_box(spacing=10)
        box.append(buttons)
        status = self.widget_factory.create_label(box, f"Last applied: {saved:+d}." if saved else "")
        status.set_halign(Gtk.Align.START)
        status.set_wrap(True)

        def apply(value):
            for b in (apply_button, reset_button):
                b.set_sensitive(False)
            status.set_text("Applying...")

            def done(ok, message):
                for b in (apply_button, reset_button):
                    b.set_sensitive(True)
                status.set_text(message if ok else f"Not applied: {message}")
            apply_fn(value, done)

        apply_button = self.widget_factory.create_button(
            buttons, "Apply", lambda _w: apply(int(round(scale.get_value()))))
        reset_button = self.widget_factory.create_button(
            buttons, "Reset to 0", lambda _w: (scale.set_value(0), apply(0)))
        return scale, status, buttons

    def create_pbo_control_section(self):
        """AMD Curve Optimizer for all CPU cores and the iGPU, on the CPU
        families with confirmed commands (see utils/amd_curve_optimizer.py)"""
        try:
            from utils import amd_curve_optimizer
            family = amd_curve_optimizer.detect()
            igpu = amd_curve_optimizer.detect_igpu()
            if family is None and igpu is None:
                return
            name = (family or igpu).name
            if not amd_curve_optimizer.driver_loaded():
                self.logger.info(f"Curve Optimizer: {name} is supported, but the ryzen_smu driver is not loaded")
                return

            frame = self.widget_factory.create_frame()
            frame.set_label("AMD PBO Curve Optimizer" if family and family.kind == 'desktop'
                            else "AMD Curve Optimizer")
            self.control_box.append(frame)
            box = self.widget_factory.create_vertical_box(
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
            frame.set_child(box)

            self.settings_applier.load_applied_settings()
            applied = self.settings_applier.applied_settings
            rows = {}
            if family:
                rows['cpu'] = self._offset_row(box, "All CPU cores", family.low, family.high,
                                               applied.get("curve_optimizer", 0), self.cpu_manager.set_curve_optimizer)
                self.pbo_curve_scale = rows['cpu'][0]
            if igpu:
                rows['igpu'] = self._offset_row(box, "Integrated GPU", igpu.low, igpu.high,
                                                applied.get("igpu_curve_optimizer", 0),
                                                self.cpu_manager.set_igpu_curve_optimizer)

            note = self.widget_factory.create_label(
                box, f"{name}. Offsets last until reboot; use Apply on Boot to keep them.")
            note.set_halign(Gtk.Align.START)
            note.set_wrap(True)

            def on_read(ok, result):
                offsets = (result or {}).get('offsets', {})
                for key, (scale, status, _b) in rows.items():
                    value = offsets.get('values', {}).get(key) if ok else None
                    if value is None:
                        status.set_text("The current offset can't be read on this CPU." if ok
                                        else f"Reading failed: {result or 'canceled'}")
                    else:
                        scale.set_value(value)
                        status.set_text(f"Current offset (reported by the SMU): {value:+d}.")
            self._amd_read_button(next(iter(rows.values()))[2], on_read)

        except Exception as e:
            self.logger.error(f"Error creating Curve Optimizer control section: {e}")

    def create_epb_control_section(self):
        """Create Energy Performance Bias control widgets (Intel only)"""
        try:
            if self.cpu_file_search.cpu_type == "Intel":
                # EPB control frame
                epb_frame = self.widget_factory.create_frame()
                epb_frame.set_label("Intel Energy Performance Bias")
                self.control_box.append(epb_frame)
                
                epb_box = self.widget_factory.create_vertical_box(margin_start=10, margin_end=10, margin_top=10, margin_bottom=10, spacing=10)
                epb_frame.set_child(epb_box)
                
                # EPB dropdown
                epb_label = self.widget_factory.create_label(epb_box, "Select Energy Performance Bias:")
                
                epb_options = [
                    "Select Energy Performance Bias",
                    "0 - Maximum Performance",
                    "4 - Balanced Performance",
                    "6 - Normal",
                    "8 - Balanced Power Save",
                    "15 - Maximum Power Save"
                ]
                
                self.epb_dropdown = self.widget_factory.create_dropdown(epb_box, epb_options, self.cpu_manager.set_energy_perf_bias)
                
        except Exception as e:
            self.logger.error(f"Error creating EPB control section: {e}")

    # Event Handlers
    def on_navigation_selected(self, listbox, row):
        """Handle navigation selection change"""
        try:
            if row is None:
                return
            page_num = row.get_index()
            self.on_tab_switch(None, None, page_num)
        except Exception as e:
            self.logger.error(f"Error handling navigation selection: {e}")

    def stop_all_tasks(self):
        self.task_scheduler.stop_all_tasks()
        self.cpu_manager.stop_control_tasks()

    def watch_window_visibility(self):
        """Pause all updates while the window is minimized or hidden"""
        try:
            surface = self.window.get_surface()
            if surface is not None:
                surface.connect("notify::state", self.on_window_state_changed)
        except Exception as e:
            self.logger.warning(f"Cannot watch window state: {e}")

    def on_window_state_changed(self, surface, _param):
        hidden = Gdk.ToplevelState.MINIMIZED
        # SUSPENDED (GTK >= 4.12): the compositor says the window is not
        # visible, e.g. minimized on Wayland or on another workspace
        hidden |= getattr(Gdk.ToplevelState, 'SUSPENDED', 0)
        paused = bool(surface.get_state() & hidden)
        if paused == self.updates_paused:
            return
        self.updates_paused = paused
        if paused:
            self.logger.info("Window hidden: pausing updates")
            self.stop_all_tasks()
        else:
            self.logger.info("Window visible: resuming updates")
            self.on_tab_switch(None, None, self.current_page_num)

    def restart_current_tab_tasks(self):
        """Reschedule the current tab's tasks, e.g. after the interval changed"""
        if not self.updates_paused:
            self.on_tab_switch(None, None, self.current_page_num)

    def on_tab_switch(self, notebook, page, page_num):
        """Handle tab switching and start/stop appropriate tasks"""
        try:
            tab_name = self.tabs_info[page_num][0] if page_num < len(self.tabs_info) else None
            self.current_page_num = page_num
            
            # Stop all tasks first
            self.stop_all_tasks()
            if self.updates_paused:
                return
            
            # Start appropriate tasks based on selected tab
            if tab_name == "Monitor":
                if self.content_stack and hasattr(self.content_stack, 'set_visible_child_name'):
                    self.content_stack.set_visible_child_name("monitor")
                # Immediate update, then one combined task for the whole tab
                self.update_monitor_tab()
                self.task_scheduler.schedule_task(
                    "monitor", self.update_monitor_tab, self.cpu_manager.get_update_interval_ms())
            elif tab_name == "Control":
                if self.content_stack and hasattr(self.content_stack, 'set_visible_child_name'):
                    self.content_stack.set_visible_child_name("control")
                self.cpu_manager.schedule_control_tasks()
                self.gpu_manager.update_current_clock_labels()
            elif tab_name == "Processes":
                if self.content_stack and hasattr(self.content_stack, 'set_visible_child_name'):
                    self.content_stack.set_visible_child_name("processes")
                # Immediate update for processes
                self.process_manager.update_processes()
                self.schedule_process_tasks()
            elif tab_name == "Mounts":
                if self.content_stack and hasattr(self.content_stack, 'set_visible_child_name'):
                    self.content_stack.set_visible_child_name("mounts")
                # Immediate update for mounts
                self.mounts_manager.update_mounts()
                self.schedule_mounts_tasks()
            elif tab_name == "Services":
                if self.content_stack and hasattr(self.content_stack, 'set_visible_child_name'):
                    self.content_stack.set_visible_child_name("services")
                # Immediate update for services
                self.services_manager.update_services()
                self.schedule_services_tasks()
                
        except Exception as e:
            self.logger.error(f"Error switching tabs: {e}")

    # Task Scheduling Methods (using TaskScheduler)
    def update_monitor_tab(self):
        """One update of everything on the monitor tab.

        CPU, memory, disk and GPU are updated in the same main loop
        iteration, so GTK lays out and paints the window once per interval
        instead of once for each of them."""
        self.cpu_manager.update_monitor()
        for update in (self.memory_manager.update_memory_info,
                       self.memory_manager.update_memory_gui,
                       self.disk_manager.update_disk_stats,
                       self.disk_manager.update_disk_gui):
            try:
                update()
            except Exception as e:
                self.logger.error(f"Error updating monitor tab: {e}")
        if self.gpu_manager.gpus:
            try:
                self.gpu_manager.update_gpu_info()
                self.gpu_manager.update_gpu_gui()
            except Exception as e:
                self.logger.error(f"Error updating GPU info: {e}")

    def schedule_process_tasks(self):
        """Schedule process monitoring tasks"""
        def process_callback():
            self.process_manager.update_processes()
        self.task_scheduler.schedule_task("process", process_callback, 
                                         self.process_manager.get_update_interval_ms())

    def schedule_mounts_tasks(self):
        """Schedule mounts monitoring tasks"""
        def mounts_callback():
            self.mounts_manager.update_mounts()
        self.task_scheduler.schedule_task("mounts", mounts_callback, 10000)

    def schedule_services_tasks(self):
        """Schedule services monitoring tasks"""
        def services_callback():
            self.services_manager.update_services()
        self.task_scheduler.schedule_task("services", services_callback, 15000)

    # Process Management Event Handlers
    def end_selected_process(self, widget):
        """End the selected process with SIGTERM"""
        selected_pid = self.process_manager.get_selected_process_pid()
        self.process_manager.execute_process_action('end', selected_pid)

    def kill_selected_process(self, widget):
        """Kill the selected process with SIGKILL"""
        selected_pid = self.process_manager.get_selected_process_pid()
        self.process_manager.execute_process_action('kill', selected_pid)

    def stop_selected_process(self, widget):
        """Stop the selected process with SIGSTOP"""
        selected_pid = self.process_manager.get_selected_process_pid()
        self.process_manager.execute_process_action('stop', selected_pid)

    def show_selected_process_properties(self, widget):
        """Show properties of the selected process"""
        selected_pid = self.process_manager.get_selected_process_pid()
        self.process_manager.execute_process_action('properties', selected_pid)

    # Service Management Actions
    def start_selected_service(self, widget):
        """Start the selected service"""
        service_name, service_type, _ = self.services_manager.get_selected_service_info()
        if service_name and service_type == "systemd":
            self.services_manager.control_systemd_service(service_name, "start")

    def stop_selected_service(self, widget):
        """Stop the selected service"""
        service_name, service_type, _ = self.services_manager.get_selected_service_info()
        if service_name and service_type == "systemd":
            self.services_manager.control_systemd_service(service_name, "stop")

    def restart_selected_service(self, widget):
        """Restart the selected service"""
        service_name, service_type, _ = self.services_manager.get_selected_service_info()
        if service_name and service_type == "systemd":
            self.services_manager.control_systemd_service(service_name, "restart")

    def enable_selected_service(self, widget):
        """Enable the selected service"""
        service_name, service_type, service_status = self.services_manager.get_selected_service_info()
        if service_name:
            if service_type == "systemd":
                self.services_manager.control_systemd_service(service_name, "enable")
            elif service_type == "autostart" and service_status != "enabled":
                self.services_manager.toggle_autostart_app(service_name, True)

    def disable_selected_service(self, widget):
        """Disable the selected service"""
        service_name, service_type, service_status = self.services_manager.get_selected_service_info()
        if service_name:
            if service_type == "systemd":
                self.services_manager.control_systemd_service(service_name, "disable")
            elif service_type == "autostart" and service_status == "enabled":
                self.services_manager.toggle_autostart_app(service_name, False)

    def show_selected_service_properties(self, widget):
        """Show properties of the selected service"""
        service_name, service_type, _ = self.services_manager.get_selected_service_info()
        if service_name:
            self.services_manager.show_service_properties(service_name, service_type)

    # Filter and Menu Event Handlers
    def on_filter_changed(self, widget):
        """Handle services filter changes"""
        try:
            show_systemd = self.systemd_check.get_active()
            show_autostart = self.autostart_check.get_active()
            show_only_running = self.running_only_check.get_active()
            self.services_manager.set_filter_options(show_systemd, show_autostart, show_only_running)
        except Exception as e:
            self.logger.error(f"Error changing filter: {e}")

    def show_more_options(self, widget):
        """Show the more options popover"""
        self.dialog_manager.show_more_options_popover(
            self.more_button,
            self.settings_window.open_settings_window,
            lambda w: self.dialog_manager.show_about_dialog(self.window))

    # Button Visibility Control Methods
    def set_service_buttons_visible(self, visible):
        """Show or hide service action buttons"""
        try:
            buttons = [
                self.service_start_button,
                self.service_stop_button,
                self.service_restart_button,
                self.service_enable_button,
                self.service_disable_button,
                self.service_properties_button
            ]
            for button in buttons:
                if button:
                    button.set_visible(visible)
        except Exception as e:
            self.logger.error(f"Error setting service button visibility: {e}")

    def set_process_buttons_visible(self, visible):
        """Show or hide process action buttons"""
        try:
            buttons = [
                self.end_button,
                self.kill_button,
                self.stop_button,
                self.properties_button
            ]
            for button in buttons:
                if button:
                    button.set_visible(visible)
        except Exception as e:
            self.logger.error(f"Error setting process button visibility: {e}")

    def on_service_selection_changed(self, selection):
        """Handle service selection changes"""
        try:
            model, tree_iter = selection.get_selected()
            has_selection = tree_iter is not None
            self.set_service_buttons_visible(has_selection)
        except Exception as e:
            self.logger.error(f"Error handling service selection change: {e}")

    def on_process_selection_changed(self, selection):
        """Handle process selection changes"""
        try:
            model, tree_iter = selection.get_selected()
            # rows that aren't processes (zram devices) have PIDs below 0
            has_selection = tree_iter is not None and model.get_value(tree_iter, 0) > 0
            self.set_process_buttons_visible(has_selection)
        except Exception as e:
            self.logger.error(f"Error handling process selection change: {e}")

    # Utility Methods
    def add_widgets_to_gui_components(self):
        """Add created widgets to the shared GUI components dictionary"""
        try:
            # Add main components
            self.gui_components.add_widget("main_window", self.window)
            self.gui_components.add_widget("content_stack", self.content_stack)
            
            # Add manager references
            if hasattr(self, 'clock_labels'):
                self.gui_components.add_widget("clock_labels", self.clock_labels)
            if hasattr(self, 'usage_labels'):
                self.gui_components.add_widget("usage_labels", self.usage_labels)
            if hasattr(self, 'cpu_graphs'):
                self.gui_components.add_widget("cpu_graphs", self.cpu_graphs)
            if hasattr(self, 'avg_usage_graph'):
                self.gui_components.add_widget("avg_usage_graph", self.avg_usage_graph)
            if hasattr(self, 'avg_clock_label'):
                self.gui_components.add_widget("avg_clock_label", self.avg_clock_label)
            if hasattr(self, 'avg_usage_label'):
                self.gui_components.add_widget("avg_usage_label", self.avg_usage_label)
            if hasattr(self, 'package_temp_label'):
                self.gui_components.add_widget("package_temp_label", self.package_temp_label)
            if hasattr(self, 'current_governor_label'):
                self.gui_components.add_widget("current_governor_label", self.current_governor_label)
            if hasattr(self, 'thermal_throttle_label'):
                self.gui_components.add_widget("thermal_throttle_label", self.thermal_throttle_label)
            
            # Add control tab widgets if they exist
            if hasattr(self, 'cpu_max_min_checkbuttons'):
                self.gui_components.add_widget("cpu_max_min_checkbuttons", self.cpu_max_min_checkbuttons)
            if hasattr(self, 'min_scales'):
                self.gui_components.add_widget("cpu_min_scales", self.min_scales)
            if hasattr(self, 'max_scales'):
                self.gui_components.add_widget("cpu_max_scales", self.max_scales)
            if hasattr(self, 'apply_max_min_button'):
                self.gui_components.add_widget("apply_max_min_button", self.apply_max_min_button)
            if hasattr(self, 'sync_scales_checkbutton'):
                self.gui_components.add_widget("sync_scales_checkbutton", self.sync_scales_checkbutton)
            if hasattr(self, 'governor_dropdown'):
                self.gui_components.add_widget("governor_dropdown", self.governor_dropdown)
            if hasattr(self, 'boost_checkbutton'):
                self.gui_components.add_widget("boost_checkbutton", self.boost_checkbutton)
            if hasattr(self, 'tdp_scale'):
                self.gui_components.add_widget("tdp_scale", self.tdp_scale)
            if hasattr(self, 'apply_tdp_button'):
                self.gui_components.add_widget("apply_tdp_button", self.apply_tdp_button)
            if hasattr(self, 'pbo_curve_scale'):
                self.gui_components.add_widget("pbo_curve_scale", self.pbo_curve_scale)
            if hasattr(self, 'epb_dropdown'):
                self.gui_components.add_widget("epb_dropdown", self.epb_dropdown)
                
            # Set up CPU manager GUI components now that widgets are added
            self.cpu_manager.setup_gui_components()
            
            # Set up scale manager GUI components if control tab exists
            if hasattr(self, 'min_scales') and hasattr(self, 'max_scales'):
                self.scale_manager.setup_gui_components()
                
        except Exception as e:
            self.logger.error(f"Error adding widgets to GUI components: {e}")

    def update_frequency_display_units(self):
        """Update all frequency labels when MHz/GHz preference changes"""
        try:
            # Update min frequency labels
            for i, label in self.min_freq_labels.items():
                if i in self.min_scales:
                    value = self.min_scales[i].get_value()
                    if self.global_state.display_ghz:
                        label.set_text(f"{value/1000:.2f} GHz")
                    else:
                        label.set_text(f"{value:.0f} MHz")
            
            # Update max frequency labels
            for i, label in self.max_freq_labels.items():
                if i in self.max_scales:
                    value = self.max_scales[i].get_value()
                    if self.global_state.display_ghz:
                        label.set_text(f"{value/1000:.2f} GHz")
                    else:
                        label.set_text(f"{value:.0f} MHz")
                        
        except Exception as e:
            self.logger.error(f"Error updating frequency display units: {e}")

def main():
    """Main application entry point"""
    app = LinuxVitalsApp()
    return app.run()

if __name__ == "__main__":
    main()