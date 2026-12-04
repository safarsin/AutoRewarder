"""App-wide global settings persistence."""

import json
import os

from ..config import APP_DIR, GLOBAL_SETTINGS_PATH

SCHEMA_VERSION = 3

MAX_MANUAL_SEARCH_DELAY = 1800.0  # 30 min

# Returned by _read_json when the file is there but couldn't be read. Distinct
# from `default`, which means "there is nothing to read": a file we failed to
# read still holds the user's settings, and must never be written over.
UNREADABLE = object()


def _read_json(path, default):
    """
    Read a JSON file.

    A file whose content is malformed is moved aside as .backup and `default` is
    returned — the file is beyond saving. A file that merely can't be opened
    right now (a Windows lock from Defender, the indexer, or a second instance
    mid-write) is retried and then reported as UNREADABLE, and left untouched:
    quarantining it there used to cost the user every setting they had.
    """
    import time as _time

    if not os.path.exists(path):
        return default

    for attempt in range(4):
        try:
            with open(path, "r", encoding="utf-8") as file:
                return json.load(file)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            backup_path = path + ".backup"
            if os.path.exists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    pass
            try:
                os.replace(path, backup_path)
            except OSError:
                pass
            return default
        except OSError:
            _time.sleep(0.15 * (attempt + 1))

    return UNREADABLE


def _write_json(path, data):
    """
    Atomically write JSON via a temp file rename, with a retry loop that
    tolerates transient Windows locks (Defender, indexer, another instance
    briefly holding the file). A stale `.tmp` from a previous crashed write
    is removed before the write so its file attributes don't block us.

    Args:
        path: target file path to write
        data: JSON-serializable data to write

    Raises:
        OSError: If the file cannot be written.
    """
    import time as _time

    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = path + ".tmp"

    if os.path.exists(temp_path):
        try:
            os.remove(temp_path)
        except OSError:
            pass

    last_err = None
    for attempt in range(4):
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=4)
            os.replace(temp_path, path)
            return
        except PermissionError as e:
            last_err = e
            _time.sleep(0.15 * (attempt + 1))
        except OSError as e:
            last_err = e
            _time.sleep(0.1)
    raise last_err if last_err else OSError(f"Could not write {path}")


class GlobalSettingsManager:
    """
    Manages app-wide (account-agnostic) settings.
    Keys: hide_browser, current_account_id, schema_version.
    """

    def __init__(self):
        self.path = GLOBAL_SETTINGS_PATH
        # Last settings read successfully, and whether the most recent read was
        # authoritative. A locked file must not turn into defaults, and must
        # not be written over by a setter working from those defaults.
        self._last_good = None
        self._read_ok = True

    def get_settings(self):
        """Return settings merged with defaults."""
        defaults = {
            "hide_browser": False,
            "current_account_id": None,
            "schema_version": SCHEMA_VERSION,
            # OS-level autostart master switch. When True, the app syncs
            # per-account daily scheduled tasks (Windows Task Scheduler /
            # systemd user timers); each account's schedule.run_time
            # decides when its own task fires.
            "autoStartUp": False,
            # When True, clicking the window X hides the app to the system
            # tray instead of quitting. Default True preserves the behavior
            # introduced in v3.3; users who prefer the standard X = quit
            # can flip it off in Settings. Read once at app startup.
            "close_to_tray": True,
            # "Run it anyway" overrides. status.json remembers what already
            # ran today so a second run of the day skips it; these let the
            # user re-run a task whose saved status they don't trust (e.g. a
            # Daily Set card that stayed uncredited, or a visual search that
            # failed after being marked as done).
            "force_daily_tasks": False,
            "force_visual_search": False,
            # Run the Daily Set before the PC phase's searches instead of after.
            "daily_first": False,
            # Default query counts.
            "queries_pc": 30,
            "queries_mobile": 20,
            # LLM-generated search terms (bring-your-own-key). When enabled and
            # a key is present, each phase asks the chosen provider for fresh
            # queries in the user's language; any failure falls back to the
            # static assets/queries.json. The key is stored in plain text here,
            # consistent with the rest of settings.json.
            "use_llm_queries": False,
            "llm_provider": "openai",  # openai | openai-compatible | anthropic | gemini
            "llm_model": "",  # blank = provider default
            "llm_api_key": "",
            "llm_base_url": "",
            # Language of generated queries. "auto" resolves from
            # detected_locale (navigator.language) or OS detection.
            "search_locale": "auto",
            "detected_locale": "",  # filled by the GUI from navigator.language
            # Delay range for normal manual searches
            "manual_search_delay_min": 4.0,
            "manual_search_delay_max": 10.0,
            # For github star toast
            # Prompt after 2 successful runs, and only once.
            "successful_runs": 0,
            # None -> not yet prompted,
            # "pending" -> prompt now,
            # "disabled" -> don't prompt
            "star_prompt_status": None,
            # Whether Daily Tasks and Visual Search are enabled at all
            "enable_daily_tasks": True,
            "enable_visual_search": True,
        }

        if APP_DIR and not os.path.exists(APP_DIR):
            try:
                os.makedirs(APP_DIR)
            except OSError:
                pass

        if not os.path.exists(self.path):
            # First-launch init. If we can't write (locked/denied), still
            # return defaults so reads don't blow up — the next successful
            # write (via save_settings from a user action) will create it.
            try:
                self.save_settings(defaults)
            except OSError:
                pass
            return defaults

        settings = _read_json(self.path, None)

        if settings is UNREADABLE:
            # The file is there and still holds the real values; hand back what
            # we last read (or defaults on a first read) and write nothing.
            self._read_ok = False
            return dict(self._last_good) if self._last_good else defaults

        if not isinstance(settings, dict):
            # Recovery path: recreate defaults. If the write fails (e.g.
            # transient Windows lock), don't crash the read — caller still
            # gets a valid default dict.
            try:
                self.save_settings(defaults)
            except OSError:
                pass
            return defaults

        # Fill missing defaults without clobbering existing keys.
        merged = {**defaults, **settings}
        self._last_good = dict(merged)
        self._read_ok = True
        return merged

    def save_settings(self, settings):
        """Persist settings to disk."""
        _write_json(self.path, settings)

    def settings_for_update(self):
        """
        Settings to modify then save back.

        Raises:
            OSError: When the file exists but couldn't be read, so the values in
                hand aren't the ones on disk. Saving them would wipe whatever it
                really holds; the caller reports the failure instead.
        """
        settings = self.get_settings()

        if not self._read_ok:
            raise OSError(
                f"{self.path} is locked; not overwriting it with stale values"
            )

        return settings

    def set_hide_browser(self, is_hide):
        """Update the hide_browser flag in settings."""
        settings = self.settings_for_update()
        settings["hide_browser"] = bool(is_hide)
        self.save_settings(settings)

    def set_close_to_tray(self, value):
        """Update the close_to_tray flag in settings."""
        settings = self.settings_for_update()
        settings["close_to_tray"] = bool(value)
        self.save_settings(settings)

    def get_current_account_id(self):
        """Return the current account id from settings."""
        return self.get_settings().get("current_account_id")

    def set_current_account_id(self, account_id):
        """Persist the current account id in settings."""
        settings = self.settings_for_update()
        settings["current_account_id"] = account_id
        self.save_settings(settings)

    def get_enable_daily_tasks(self):
        """Return whether Daily Tasks are enabled."""
        return bool(self.get_settings().get("enable_daily_tasks", True))

    def set_enable_daily_tasks(self, enabled):
        """Persist whether Daily Tasks are enabled."""
        settings = self.settings_for_update()
        settings["enable_daily_tasks"] = bool(enabled)
        self.save_settings(settings)

    def get_enable_visual_search(self):
        """Return whether Visual Search is enabled."""
        return bool(self.get_settings().get("enable_visual_search", True))

    def set_enable_visual_search(self, enabled):
        """Persist whether Visual Search is enabled."""
        settings = self.settings_for_update()
        settings["enable_visual_search"] = bool(enabled)
        self.save_settings(settings)

    def get_force_tasks(self):
        """Return the force flags for the daily tasks and the visual search."""
        settings = self.settings_for_update()
        return {
            "force_daily_tasks": bool(settings.get("force_daily_tasks", False)),
            "force_visual_search": bool(settings.get("force_visual_search", False)),
        }

    def set_force_tasks(self, force_daily_tasks, force_visual_search):
        """
        Persist the force flags.

        Args:
            force_daily_tasks (bool): Run the Daily Set even when today is
                already marked as done.
            force_visual_search (bool): Run the visual search even when today
                is already marked as done.
        """
        settings = self.settings_for_update()
        settings["force_daily_tasks"] = bool(force_daily_tasks)
        settings["force_visual_search"] = bool(force_visual_search)
        self.save_settings(settings)

    def get_daily_first(self):
        """Return whether the Daily Set runs before the search queries."""
        return bool(self.get_settings().get("daily_first", False))

    def set_daily_first(self, enabled):
        """Persist whether the Daily Set runs before the search queries."""
        settings = self.settings_for_update()
        settings["daily_first"] = bool(enabled)
        self.save_settings(settings)

    def get_queries_pc(self):
        """Return the saved PC queries count from settings."""
        return self.get_settings().get("queries_pc", 30)

    def set_queries_pc(self, count):
        """Persist the PC queries count in settings."""
        settings = self.settings_for_update()
        settings["queries_pc"] = max(0, min(130, int(count)))
        self.save_settings(settings)

    def get_queries_mobile(self):
        """Return the saved mobile queries count from settings."""
        return self.get_settings().get("queries_mobile", 20)

    def set_queries_mobile(self, count):
        """Persist the mobile queries count in settings."""
        settings = self.settings_for_update()
        settings["queries_mobile"] = max(0, min(99, int(count)))
        self.save_settings(settings)

    def get_manual_search_delay(self):
        """
        Return the saved delay range for normal manual searches.

        Returns:
            tuple[float, float]: minimum and maximum delay in seconds.
        """
        import math

        settings = self.get_settings()

        try:
            minimum = float(settings.get("manual_search_delay_min", 4.0))
            maximum = float(settings.get("manual_search_delay_max", 10.0))
        except (TypeError, ValueError):
            return 4.0, 10.0

        if (
            not math.isfinite(minimum)
            or not math.isfinite(maximum)
            or minimum < 0
            or maximum < 0
            or minimum > maximum
            or maximum > MAX_MANUAL_SEARCH_DELAY
        ):
            return 4.0, 10.0

        return minimum, maximum

    def set_manual_search_delay(self, minimum, maximum):
        """
        Persist the delay range for normal manual searches.

        Returns:
            bool: True when the values were accepted and saved.
        """
        import math

        try:
            minimum = float(minimum)
            maximum = float(maximum)
        except (TypeError, ValueError):
            return False

        if (
            not math.isfinite(minimum)
            or not math.isfinite(maximum)
            or minimum < 0
            or maximum < 0
            or minimum > maximum
            or maximum > MAX_MANUAL_SEARCH_DELAY
        ):
            return False

        settings = self.settings_for_update()
        settings["manual_search_delay_min"] = minimum
        settings["manual_search_delay_max"] = maximum
        self.save_settings(settings)

        return True

    def get_star_prompt_state(self):
        """
        Return the state of the GitHub star prompt.

        Returns:
            dict: { "successful_runs": int, "star_prompt_status": str or None }
        """
        settings = self.get_settings()
        return self._star_prompt_state_for_settings(settings)

    def _star_prompt_state_for_settings(self, settings):
        """Normalize the star prompt state from settings."""
        try:
            successful_runs = int(settings.get("successful_runs", 0))
        except (TypeError, ValueError):
            successful_runs = 0

        status = settings.get("star_prompt_status")

        if status not in (None, "pending", "disabled"):
            status = None

        return {
            "successful_runs": successful_runs,
            "star_prompt_status": status,
        }

    def register_successful_run(self):
        """
        Register a successful AutoRewarder run for the GitHub star prompt.

        Returns:
            dict: { "successful_runs": int, "star_prompt_status": str or None }
        """
        settings = self.settings_for_update()
        state = self._star_prompt_state_for_settings(settings)

        if state["star_prompt_status"] == "disabled":
            return state

        successful_runs = state["successful_runs"] + 1

        if successful_runs >= 2:
            successful_runs = 2
            status = "pending"
        else:
            status = state["star_prompt_status"]

        settings["successful_runs"] = successful_runs
        settings["star_prompt_status"] = status
        self.save_settings(settings)

        return {
            "successful_runs": successful_runs,
            "star_prompt_status": status,
        }

    def postpone_star_prompt(self):
        """
        Postpone the GitHub star prompt by resetting the successful runs count
        and clearing the prompt status.
        """
        settings = self.settings_for_update()
        settings["successful_runs"] = 0
        settings["star_prompt_status"] = None
        self.save_settings(settings)
        return True

    def disable_star_prompt(self):
        """
        Disable the GitHub star prompt.
        """
        settings = self.settings_for_update()
        settings["star_prompt_status"] = "disabled"
        self.save_settings(settings)
        return True

    # ------------------------------------------------------------------
    # LLM-generated search terms + locale
    # ------------------------------------------------------------------

    def get_llm_config(self):
        """Return the LLM query-generation config from settings."""
        s = self.get_settings()
        return {
            "use_llm_queries": bool(s.get("use_llm_queries", False)),
            "llm_provider": s.get("llm_provider", "openai"),
            "llm_model": s.get("llm_model", ""),
            "llm_api_key": s.get("llm_api_key", ""),
            "llm_base_url": s.get("llm_base_url", ""),
            "search_locale": s.get("search_locale", "auto"),
            "detected_locale": s.get("detected_locale", ""),
        }

    def set_llm_config(
        self,
        use_llm_queries,
        provider,
        model,
        api_key,
        search_locale="auto",
        base_url="",
    ):
        """
        Persist the LLM query-generation config.

        Unknown providers fall back to "openai"; an empty locale becomes
        "auto". The API key is stored as-is (plain text) alongside the other
        settings.
        """
        from ..search.llm import SUPPORTED_PROVIDERS

        provider = str(provider or "openai").strip().lower()
        if provider not in SUPPORTED_PROVIDERS:
            provider = "openai"

        locale = str(search_locale or "").strip() or "auto"

        settings = self.settings_for_update()
        settings["use_llm_queries"] = bool(use_llm_queries)
        settings["llm_provider"] = provider
        settings["llm_model"] = str(model or "").strip()
        settings["llm_api_key"] = str(api_key or "").strip()
        settings["llm_base_url"] = str(base_url or "").strip()
        settings["search_locale"] = locale
        self.save_settings(settings)

    def set_detected_locale(self, locale):
        """Persist the locale reported by the GUI (navigator.language)."""
        settings = self.settings_for_update()
        settings["detected_locale"] = str(locale or "").strip()
        self.save_settings(settings)

    def get_effective_locale(self):
        """Return the locale that query generation will actually use."""
        from ..search.locale import resolve_search_locale

        return resolve_search_locale(self.get_settings())
