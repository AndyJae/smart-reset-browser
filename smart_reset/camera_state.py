from typing import Optional


class CameraSession:
    """Holds all runtime state for a single camera connection.

    Lives as a singleton in app.state.camera. No UI references.
    """

    def __init__(self):
        self.ip: str = ""
        self.port: str = "80"
        self.connected: bool = False
        self.camera_id: Optional[str] = None
        # Current on-camera name/title (Panasonic OSJ:5C/QSJ:5C), queried on
        # connect and updated immediately after a successful set-title call.
        self.camera_title: Optional[str] = None

        self.connect_in_progress: bool = False
        self.reset_in_progress: bool = False
        self.preset_delete_in_progress: bool = False
        self.balance_in_progress: bool = False
        self.scan_in_progress: bool = False
        # Guards "Configure IP" (set static / reset to DHCP) requests. Like
        # scan_in_progress, this is independent of the connect session (it
        # targets a discovered-but-not-necessarily-connected camera), so it
        # is intentionally not cleared by reset_connection() below.
        self.network_config_in_progress: bool = False

        # Incremented on each successful connect; used to detect stale workers.
        self.session_id: int = 0

        # Incremented on disconnect/new balance start; used to cancel in-flight polls.
        self.balance_token: int = 0

        self.feature_states: dict[str, bool] = {
            "auto_focus": False,
            "auto_iris": False,
            "drs": False,
            "flare": False,
            "gamma": True,
            "knee": False,
            "matrix": False,
            "linear_matrix": False,
            "white_clip": False,
            "osd": False,
        }

        # Command maps populated after connect via _configure_advanced_controls.
        # Keys are dropdown labels, values are CGI command strings.
        self.c_temp_command_map: dict[str, str] = {}
        self.gamma_command_map: dict[str, str] = {}
        self.lmatrix_command_map: dict[str, str] = {}

        # Current dropdown selections (label strings).
        self.c_temp_selection: str = ""
        self.gamma_selection: str = ""
        self.lmatrix_selection: str = ""

        # Generic dropdown selections for plugin modules (key → selected label).
        self.dropdown_selections: dict[str, str] = {}

        # Current index into a UI_BUTTONS[key]["cycle"] list, for N-state cycle buttons.
        self.cycle_states: dict[str, int] = {}

        # Cameras found during last UDP scan.
        self.discovered_cameras: list[dict] = []

        # The discovered-camera dict currently selected in the "Discovered"
        # dropdown for Configure IP (Easy-IP-Setup), plus its index in
        # discovered_cameras (identity tracked by index, not MAC -- BirdDog/P2
        # entries have no "mac" key at all). Independent of the connect
        # session (see network_config_in_progress above) -- not cleared by
        # reset_connection().
        self.selected_discovery: Optional[dict] = None
        self.selected_discovery_index: Optional[int] = None

        # Panasonic update-notification listener (asyncio.Server) for the
        # current connection, or None. Not cleared by reset_connection() —
        # closing it is async, so the caller must call
        # _stop_notification_listener() explicitly first.
        self.notify_server = None
        self.notify_port: int = 0

    def reset_connection(self):
        """Clear all connection-specific state. Called on disconnect or failure."""
        self.connected = False
        self.camera_id = None
        self.camera_title = None
        self.connect_in_progress = False
        self.reset_in_progress = False
        self.preset_delete_in_progress = False
        self.balance_in_progress = False
        self.session_id = 0
        self.balance_token += 1
        self.c_temp_command_map = {}
        self.gamma_command_map = {}
        self.lmatrix_command_map = {}
        self.c_temp_selection = ""
        self.gamma_selection = ""
        self.lmatrix_selection = ""
        self.dropdown_selections = {}
        self.cycle_states = {}
