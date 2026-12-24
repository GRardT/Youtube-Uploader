# =============================================================================
# windows_integration.py - Windows Integration
# =============================================================================
# Purpose: Handles Windows startup and process shutdown ordering.
#
# Key Features:
# - Windows startup folder integration (run on boot)
#   - Creates a startup shortcut that runs main.pyw with the project's
#     .venv pythonw.exe (or the .pyw file association if there is no .venv)
#   - Registers shortcut in StartupApproved registry for Task Manager visibility
#   - Removes Zone.Identifier security flag to prevent blocking
# - Process shutdown ordering (does not install a session-end handler)
# - Graceful degradation on non-Windows platforms
# =============================================================================

import sys
import os
import ctypes

import config


APPLICATION_FIRST_SHUTDOWN_LEVEL = 0x3FF

try:
    import winreg
except ImportError:
    winreg = None

# Windows-specific imports (graceful degradation on other platforms)
try:
    import winshell
    from win32com.client import Dispatch
    WINDOWS_STARTUP_AVAILABLE = True
except ImportError:
    WINDOWS_STARTUP_AVAILABLE = False


class WindowsIntegration:
    """
    Manages Windows-specific integrations.

    This class handles Windows startup folder integration and process shutdown
    ordering. It does not receive session-end events or invoke GUI cleanup.
    """

    def __init__(self, log_callback=None):
        """
        Initialize the Windows integration manager.

        Args:
            log_callback (callable, optional): Function to call for logging messages
        """
        self.log_callback = log_callback
        self.startup_available = WINDOWS_STARTUP_AVAILABLE

    def log(self, message):
        """
        Logs a message using the callback if provided.

        Args:
            message (str): Message to log
        """
        if self.log_callback:
            self.log_callback(message)

    def is_startup_available(self):
        """
        Check if Windows startup integration is available.

        Returns:
            bool: True if winshell and pywin32 are available, False otherwise
        """
        return self.startup_available

    def configure_shutdown_ordering(self):
        """
        Requests early application shutdown ordering from Windows.

        This controls relative notification order only. It does not register a
        shutdown handler or extend the operating system's shutdown timeout.

        Returns:
            bool: True when Windows accepted the ordering, otherwise False.
        """
        try:
            configured = ctypes.windll.kernel32.SetProcessShutdownParameters(
                APPLICATION_FIRST_SHUTDOWN_LEVEL,
                0,
            )
            if not configured:
                self.log("Warning: Could not configure Windows shutdown ordering")
                return False
            self.log("Windows shutdown ordering configured")
            return True
        except Exception as e:
            self.log(
                "Warning: Could not configure Windows shutdown ordering: "
                f"{str(e)}"
            )
            return False

    def add_to_startup(self):
        """
        Adds a shortcut to the Windows startup folder and registers it for auto-start.

        This method performs several steps to ensure the shortcut works at boot:
        1. Creates a shortcut in the Windows Startup folder that runs main.pyw
           with the project's `.venv/Scripts/pythonw.exe`, so startup uses the
           pinned, tested dependencies rather than whichever Python owns the
           .pyw file association. Without a .venv it targets main.pyw directly.
        2. Sets WindowStyle to Normal (not minimized/maximized)
        3. Removes Zone.Identifier security flag to prevent Windows from blocking it
        4. Registers the shortcut in StartupApproved registry for Task Manager visibility

        The shortcut will appear in Task Manager's Startup tab and will execute
        automatically when Windows boots.

        Raises:
            RuntimeError: If Windows startup integration is not available
        """
        if not self.startup_available:
            raise RuntimeError("Windows startup integration not available")

        # Get startup folder path
        startup_folder = winshell.startup()

        # Create shortcut path
        shortcut_path = os.path.join(startup_folder, config.WINDOWS_STARTUP_SHORTCUT_NAME)

        # Get path to main.pyw (in same directory as this file)
        script_dir = os.path.dirname(os.path.abspath(__file__))
        main_script = os.path.join(script_dir, 'main.pyw')

        venv_pythonw = os.path.join(script_dir, '.venv', 'Scripts', 'pythonw.exe')
        shell = Dispatch('WScript.Shell')
        shortcut = shell.CreateShortCut(shortcut_path)
        if os.path.isfile(venv_pythonw):
            shortcut.TargetPath = venv_pythonw
            shortcut.Arguments = f'"{main_script}"'
        else:
            # No project environment: rely on the .pyw file association.
            shortcut.TargetPath = main_script
            shortcut.Arguments = ''
        shortcut.WorkingDirectory = script_dir
        shortcut.WindowStyle = 1  # 1=Normal, 3=Maximized, 7=Minimized
        shortcut.Description = f"{config.APP_NAME} - Automatic YouTube Uploader"
        shortcut.save()

        # Remove Zone.Identifier to prevent Windows from blocking the shortcut
        # Programmatically created files may be marked as "from internet"
        try:
            zone_identifier = shortcut_path + ':Zone.Identifier'
            if os.path.exists(zone_identifier):
                os.remove(zone_identifier)
        except Exception as e:
            self.log(f"Warning: Could not remove Zone.Identifier: {str(e)}")

        # Register the shortcut in StartupApproved registry
        # This is required for the shortcut to appear in Task Manager and actually run at startup
        self._register_startup_approved(config.WINDOWS_STARTUP_SHORTCUT_NAME)

    def remove_from_startup(self):
        """
        Removes the shortcut from the Windows startup folder.

        Raises:
            RuntimeError: If Windows startup integration is not available
        """
        if not self.startup_available:
            raise RuntimeError("Windows startup integration not available")

        # Get startup folder path
        startup_folder = winshell.startup()

        # Create shortcut path
        shortcut_path = os.path.join(startup_folder, config.WINDOWS_STARTUP_SHORTCUT_NAME)

        # Remove shortcut if it exists
        if os.path.exists(shortcut_path):
            os.remove(shortcut_path)

        # Unregister from StartupApproved registry
        self._unregister_startup_approved(config.WINDOWS_STARTUP_SHORTCUT_NAME)

    def _register_startup_approved(self, shortcut_name):
        """
        Registers the shortcut in the StartupApproved registry key.

        This is required for the shortcut to appear in Task Manager's startup tab
        and to actually run at Windows startup. Without this registry entry, the
        shortcut exists but Windows won't execute it on boot.

        Args:
            shortcut_name (str): Name of the shortcut file (e.g., "YouTube Uploader.lnk")
        """
        if not winreg:
            self.log("Warning: winreg not available, cannot register StartupApproved")
            return

        try:
            # Open/create the StartupApproved\StartupFolder key
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path)

            # Set binary value: 02 00 00 00 00 00 00 00 00 00 00 00 (enabled)
            # First DWORD = 0x02 means enabled, remaining 8 bytes = 0 (no disable timestamp)
            enabled_value = bytes([0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
            winreg.SetValueEx(key, shortcut_name, 0, winreg.REG_BINARY, enabled_value)
            winreg.CloseKey(key)

            self.log(f"Registered '{shortcut_name}' in StartupApproved registry")
        except Exception as e:
            self.log(f"Warning: Could not register StartupApproved: {str(e)}")

    def _unregister_startup_approved(self, shortcut_name):
        """
        Removes the shortcut from the StartupApproved registry key.

        Args:
            shortcut_name (str): Name of the shortcut file (e.g., "YouTube Uploader.lnk")
        """
        if not winreg:
            return

        try:
            # Open the StartupApproved\StartupFolder key
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)

            # Delete the value
            winreg.DeleteValue(key, shortcut_name)
            winreg.CloseKey(key)

            self.log(f"Unregistered '{shortcut_name}' from StartupApproved registry")
        except FileNotFoundError:
            # Key or value doesn't exist, that's fine
            pass
        except Exception as e:
            self.log(f"Warning: Could not unregister StartupApproved: {str(e)}")
