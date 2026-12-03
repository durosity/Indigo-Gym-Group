#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
The Gym Group plugin for Indigo.

Each "Gym Account" device holds its own login credentials and authenticates
independently, so two or more accounts can be tracked at the same time. An
"Additional Gym" device tracks any other gym, chosen from the public gym list,
using a linked account's session for the occupancy figure.

Based on gymgroup-api by joestanding:
https://github.com/joestanding/gymgroup-api
"""

import json
import time
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import indigo
import requests


# Defaults used when the matching plugin pref is missing or invalid.
DEFAULT_POLL_MINUTES = 5
MIN_POLL_MINUTES = 1

# Value used by the "Check Gym Status" menu to mean "the account's home gym".
HOME_GYM_SENTINEL = "_home"

# Text The Gym Group uses for a gym that isn't trading yet.
OPENING_SOON = "Opening Soon"


class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super(Plugin, self).__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)

        # One API instance per Gym Account device, so each has its own session.
        self.api_by_dev = {}
        # Keys of problems already logged, so a persistent fault is reported
        # once rather than every poll. Cleared when the problem goes away.
        self.logged_problems = set()
        # Public gym list, shared by every device (no login needed).
        self.directory = GymDirectory(self.logger)

        self._apply_debug_pref(pluginPrefs)

    # ------------------------------------------------------------------ #
    # Plugin lifecycle
    # ------------------------------------------------------------------ #

    def startup(self):
        self.logger.info("The Gym Group plugin started")

    def shutdown(self):
        self.logger.info("The Gym Group plugin stopped")

    def _apply_debug_pref(self, prefs):
        """Set log verbosity from the showDebugInfo preference."""
        self.debug = prefs.get("showDebugInfo", False)
        level = logging.DEBUG if self.debug else logging.INFO
        self.indigo_log_handler.setLevel(level)

    def _poll_seconds(self):
        """Return the poll interval in seconds, clamped to a sane minimum."""
        try:
            minutes = int(self.pluginPrefs.get("pollInterval", DEFAULT_POLL_MINUTES))
        except (TypeError, ValueError):
            minutes = DEFAULT_POLL_MINUTES
        return max(minutes, MIN_POLL_MINUTES) * 60

    def _log_once(self, key, level, message):
        """Log a problem the first time it's seen; debug-log repeats."""
        if key in self.logged_problems:
            self.logger.debug(message)
            return
        self.logged_problems.add(key)
        getattr(self.logger, level)(message)

    def _clear_problem(self, key, recovered_message=None):
        """Forget a logged problem, optionally announcing the recovery."""
        if key in self.logged_problems:
            self.logged_problems.discard(key)
            if recovered_message:
                self.logger.info(recovered_message)

    def _clear_device_problems(self, dev_id):
        prefix = f"{dev_id}:"
        self.logged_problems = {k for k in self.logged_problems if not k.startswith(prefix)}

    # ------------------------------------------------------------------ #
    # Plugin preferences UI
    # ------------------------------------------------------------------ #

    def validatePrefsConfigUi(self, valuesDict):
        errorDict = indigo.Dict()
        try:
            if int(valuesDict.get("pollInterval", "")) < MIN_POLL_MINUTES:
                errorDict["pollInterval"] = f"Interval must be at least {MIN_POLL_MINUTES} minute(s)"
        except (TypeError, ValueError):
            errorDict["pollInterval"] = "Interval must be a whole number of minutes"

        if len(errorDict) > 0:
            return (False, valuesDict, errorDict)
        return (True, valuesDict)

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if userCancelled:
            return
        self._apply_debug_pref(valuesDict)
        self.logger.info("Preferences saved")

    # ------------------------------------------------------------------ #
    # Device lifecycle
    # ------------------------------------------------------------------ #

    def deviceStartComm(self, dev):
        self.logger.info(f"Starting device: {dev.name}")
        # Picks up states added in newer versions for devices created earlier.
        dev.stateListOrDisplayStateIdChanged()
        # Only Gym Account devices own an API session; an Additional Gym
        # borrows its linked account's. Login happens lazily in the polling
        # thread, so startup never blocks on the network.
        if dev.deviceTypeId == "gymDevice":
            self._register_api(dev)

    def deviceStopComm(self, dev):
        self.logger.info(f"Stopping device: {dev.name}")
        self.api_by_dev.pop(dev.id, None)
        self._clear_device_problems(dev.id)

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errorDict = indigo.Dict()

        if typeId == "gymDevice":
            if not valuesDict.get("username", "").strip():
                errorDict["username"] = "Username is required"
            if not valuesDict.get("password", ""):
                errorDict["password"] = "Password is required"
        elif typeId == "additionalGym":
            if not valuesDict.get("accountDevId", "").strip():
                errorDict["accountDevId"] = "Please choose a Gym Account to link to"
            if not valuesDict.get("gymUUID", "").strip():
                errorDict["gymUUID"] = "Please choose a gym"

        if len(errorDict) > 0:
            return (False, valuesDict, errorDict)
        return (True, valuesDict)

    def closedDeviceConfigUi(self, valuesDict, userCancelled, typeId, devId):
        if userCancelled:
            return
        # Credentials or gym may have changed: drop the cached session so the
        # next poll logs in fresh, and forget any problems we'd logged.
        self.api_by_dev.pop(devId, None)
        self._clear_device_problems(devId)

    # ------------------------------------------------------------------ #
    # API instance management (one per account device)
    # ------------------------------------------------------------------ #

    def _register_api(self, dev):
        """Create (without logging in) and cache an API instance for a device."""
        username = dev.pluginProps.get("username", "").strip()
        password = dev.pluginProps.get("password", "")
        if not username or not password:
            self._log_once(f"{dev.id}:creds", "error", f"{dev.name}: username/password not configured")
            self.api_by_dev.pop(dev.id, None)
            return None
        api = GymGroupAPI(username, password, self.logger, dev.name)
        self.api_by_dev[dev.id] = api
        return api

    def _get_api(self, dev):
        """Return an authenticated API instance for an account device, or None."""
        api = self.api_by_dev.get(dev.id) or self._register_api(dev)
        if api is None:
            return None
        if not api.ensure_authenticated():
            return None
        return api

    # ------------------------------------------------------------------ #
    # Polling / state updates
    # ------------------------------------------------------------------ #

    def runConcurrentThread(self):
        """Poll every enabled device on the configured interval."""
        try:
            while True:
                # Gym list is cached for a day; this is a no-op most cycles.
                self.directory.refresh_if_stale()
                for dev in indigo.devices.iter("self"):
                    if not dev.enabled:
                        continue
                    try:
                        self.update_device(dev)
                    except Exception as exc:
                        self.logger.error(f"Error updating {dev.name}: {exc}")
                        self.logger.debug("Traceback:", exc_info=True)
                self.sleep(self._poll_seconds())
        except self.StopThread:
            pass

    def update_device(self, dev):
        """Dispatch a device update based on its type."""
        if not dev.pluginProps.get("enableUpdates", True):
            self.logger.debug(f"Updates disabled for {dev.name}, skipping")
            return
        if dev.deviceTypeId == "gymDevice":
            self._update_account(dev)
        elif dev.deviceTypeId == "additionalGym":
            self._update_additional(dev)

    def _update_account(self, dev):
        """Refresh a Gym Account device from its own home-gym occupancy."""
        api = self._get_api(dev)
        if not api:
            if dev.states.get("authenticated", True):
                dev.updateStateOnServer("authenticated", False)
            return

        gym_uuid = api.home_gym
        if not gym_uuid:
            # No home gym (e.g. account temporarily delisted).
            self._log_once(f"{dev.id}:nohome", "warning",
                           f"{dev.name}: no home gym on this account (it may be delisted). Treating as closed.")
            self._write_occupancy(dev, None, None)
            self._write_account_profile(dev, api)
            return
        self._clear_problem(f"{dev.id}:nohome")

        occupancy = self._fetch_occupancy(dev, api, gym_uuid)
        if occupancy is None:
            return
        self._write_occupancy(dev, gym_uuid, occupancy)
        self._write_account_profile(dev, api)

    def _update_additional(self, dev):
        """Refresh an Additional Gym using its linked account's session."""
        account_dev = self._linked_account(dev)
        if account_dev is None:
            self._log_once(f"{dev.id}:link", "error", f"{dev.name}: linked Gym Account not found - check its config")
            return
        self._clear_problem(f"{dev.id}:link")

        gym_uuid = dev.pluginProps.get("gymUUID", "").strip()
        if not gym_uuid:
            self._log_once(f"{dev.id}:nogym", "warning", f"{dev.name}: no gym chosen - open the device to pick one")
            return
        self._clear_problem(f"{dev.id}:nogym")

        api = self._get_api(account_dev)
        if not api:
            self.logger.debug(f"{dev.name}: linked account not logged in yet, will retry")
            return

        occupancy = self._fetch_occupancy(dev, api, gym_uuid)
        if occupancy is None:
            return
        self._write_occupancy(dev, gym_uuid, occupancy)

    def _linked_account(self, dev):
        """Return the Gym Account device an Additional Gym is linked to, or None."""
        try:
            account_dev = indigo.devices[int(dev.pluginProps.get("accountDevId", ""))]
        except (KeyError, ValueError, TypeError):
            return None
        if account_dev.deviceTypeId != "gymDevice":
            return None
        return account_dev

    def _fetch_occupancy(self, dev, api, gym_uuid):
        """Fetch occupancy for a gym; returns the parsed dict or None."""
        occupancy = api.get_gym_occupancy(gym_uuid)
        key = f"{dev.id}:occupancy"
        if occupancy is None:
            message = f"{dev.name}: couldn't get occupancy this cycle, will retry"
            if api.last_error_was_network or time.time() < api.blocked_until:
                # Already explained once by the API layer - keep the log quiet.
                self.logger.debug(message)
            else:
                self._log_once(key, "warning", message)
            return None
        self._clear_problem(key, f"{dev.name}: occupancy updates resumed")
        return occupancy

    def _write_occupancy(self, dev, gym_uuid, occupancy):
        """Push timestamp, occupancy and gym-info states (both device types).

        occupancy is None when there's no gym to read (delisted account);
        the gym is then reported as closed with nobody in it.
        """
        now = datetime.now()
        capacity = int(occupancy.get("currentCapacity") or 0) if occupancy else 0
        max_capacity = int(occupancy.get("maxCapacity") or 0) if occupancy else 0
        gym = self.directory.get(gym_uuid) if gym_uuid else None
        opening_status = (gym or {}).get("workingHoursFreeText") or ""

        states = [
            {"key": "LastUpdated", "value": now.strftime("%Y-%m-%d %H:%M:%S")},
            {"key": "LastUpdatedDate", "value": now.strftime("%Y-%m-%d")},
            {"key": "LastUpdatedTime", "value": now.strftime("%H:%M:%S")},
            {"key": "Occupancy", "value": capacity},
            {"key": "OccupancyStr", "value": str(capacity)},
            {"key": "MaxCapacity", "value": max_capacity},
            {"key": "GymOpen", "value": _is_open(occupancy, capacity, opening_status)},
            {"key": "OpeningStatus", "value": opening_status},
            {"key": "OffPeakNow", "value": _is_off_peak_now(gym)},
        ]
        if gym:
            states.append({"key": "GymName", "value": gym.get("name") or ""})
            states.append({"key": "Postcode", "value": (gym.get("address") or {}).get("postalCode") or ""})
        dev.updateStatesOnServer(states)

    def _write_account_profile(self, dev, api):
        """Push the account-only states (auth, club, membership, profile)."""
        states = [{"key": "authenticated", "value": True}]

        if api.login_response:
            club_name = api.login_response.get("homeClubName", "") or ""
            states.append({"key": "ClubName", "value": club_name})
            states.append({"key": "membershipType", "value": api.login_response.get("membershipType", "") or ""})
            # Fall back to the login's club name if the gym list is unavailable.
            if not self.directory.get(api.home_gym):
                states.append({"key": "GymName", "value": club_name})

        if api.profile_data:
            states.append({"key": "height", "value": _safe_float(api.profile_data.get("height"))})
            states.append({"key": "weight", "value": _safe_float(api.profile_data.get("weight"))})
            states.append({"key": "active", "value": bool(api.profile_data.get("active", False))})

        if api.membership_data:
            contract_date = api.membership_data.get("contractSignedDate", "") or ""
            states.append({"key": "dateJoined", "value": contract_date.split("T")[0]})

        dev.updateStatesOnServer(states)

    # ------------------------------------------------------------------ #
    # Device actions
    # ------------------------------------------------------------------ #

    def actionControlDevice(self, action, dev):
        """Handle the custom Send Status Request and built-in RequestStatus."""
        is_status_request = (
            getattr(action, "pluginTypeId", None) == "sendStatusRequest"
            or getattr(action, "deviceAction", None) == indigo.kDeviceAction.RequestStatus
        )
        if is_status_request:
            self.logger.info(f"Status request for {dev.name}")
            self.update_device(dev)

    # ------------------------------------------------------------------ #
    # List callbacks for ConfigUI menus
    # ------------------------------------------------------------------ #

    def getAccountDevices(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Populate account-picker menus with this plugin's Gym Account devices."""
        return [
            (str(dev.id), dev.name)
            for dev in indigo.devices.iter("self")
            if dev.deviceTypeId == "gymDevice"
        ]

    def getGymList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Populate gym-picker menus with every gym, sorted by name."""
        options = self.directory.menu_items()
        # Keep a device's existing choice visible even if that gym has left
        # the list (closed) or the list couldn't be fetched right now.
        current = (valuesDict or {}).get("gymUUID", "")
        if current and current != HOME_GYM_SENTINEL and not self.directory.get(current):
            options.insert(0, (current, f"Unlisted gym ({current})"))
        if not options:
            options = [("", "Gym list unavailable - try Refresh Gym List")]
        return options

    def getGymListWithHome(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Gym picker with the account's home gym as the first choice."""
        return [(HOME_GYM_SENTINEL, "Home gym")] + self.getGymList(filter, valuesDict, typeId, targetId)

    # ------------------------------------------------------------------ #
    # Menu items
    # ------------------------------------------------------------------ #

    def _api_for_account_id(self, raw_dev_id):
        """Resolve an account-picker selection to (authenticated API, device)."""
        try:
            dev = indigo.devices[int(raw_dev_id)]
        except (TypeError, ValueError):
            self.logger.error("Please choose an account first")
            return None, None
        except KeyError:
            self.logger.error("Selected account device no longer exists")
            return None, None
        if dev.deviceTypeId != "gymDevice":
            self.logger.error("Selected device is not a Gym Account")
            return None, None
        api = self._get_api(dev)
        if not api:
            self.logger.error(f"{dev.name}: couldn't log in - check the log above for why")
        return api, dev

    def menuRefreshGymList(self):
        if self.directory.refresh(force=True):
            self.logger.info(f"Gym list refreshed: {self.directory.count()} gyms")
        else:
            self.logger.error("Couldn't refresh the gym list - see the log above")

    def menuUpdateAllDevices(self):
        self.logger.info("Manually updating all gym devices")
        for dev in indigo.devices.iter("self"):
            if dev.enabled:
                self.update_device(dev)

    def menuCheckGymStatus(self, valuesDict):
        api, dev = self._api_for_account_id(valuesDict.get("accountDevId", ""))
        if not api:
            return

        gym_uuid = valuesDict.get("gymUUID", HOME_GYM_SENTINEL)
        if not gym_uuid or gym_uuid == HOME_GYM_SENTINEL:
            gym_uuid = api.home_gym
        if not gym_uuid:
            self.logger.error("This account has no home gym - choose a gym from the list instead")
            return

        gym = self.directory.get(gym_uuid) or {}
        occupancy = api.get_gym_occupancy(gym_uuid)

        self.logger.info("=" * 60)
        self.logger.info(f"GYM STATUS CHECK (RAW DATA) - via {dev.name}")
        self.logger.info("=" * 60)
        self.logger.info(f"Gym: {gym.get('name', 'Unknown')}")
        self.logger.info(f"UUID: {gym_uuid}")
        if gym:
            self.logger.info(f"Opening status: {gym.get('workingHoursFreeText') or 'not given'}")
            self.logger.info(f"Off-peak now: {'yes' if _is_off_peak_now(gym) else 'no'}")
        if not occupancy:
            self.logger.error("Failed to retrieve occupancy")
        else:
            self.logger.info("Raw occupancy response:")
            for key in sorted(occupancy.keys()):
                self.logger.info(f"  {key}: {occupancy[key]}")
        self.logger.info("=" * 60)

    def menuShowUserInfo(self, valuesDict):
        api, dev = self._api_for_account_id(valuesDict.get("accountDevId", ""))
        if not api:
            return

        self.logger.info("=" * 60)
        self.logger.info(f"GYM GROUP USER PROFILE - {dev.name}")
        self.logger.info("=" * 60)
        self.logger.info(f"User UUID: {api.user_id}")
        if api.home_gym:
            name = (api.login_response or {}).get("homeClubName", "Unknown")
            self.logger.info(f"Home gym: {name} ({api.home_gym})")
        else:
            self.logger.info("Home gym: none on this account")
        self._log_fields("Login response fields:", api.login_response)
        self._log_fields("Profile fields:", api.profile_data)
        self._log_fields("Membership fields:", api.membership_data)
        self.logger.info("=" * 60)

    def _log_fields(self, header, data):
        """Pretty-print a flat-ish dict, summarising nested values and skipping secrets."""
        if not data:
            return
        self.logger.info("")
        self.logger.info(header)
        for key in sorted(data.keys()):
            if any(secret in key.lower() for secret in ("password", "token", "secret")):
                continue
            value = data[key]
            if isinstance(value, dict):
                self.logger.info(f"  {key}: {list(value.keys())}")
            elif isinstance(value, list):
                self.logger.info(f"  {key}: [list with {len(value)} items]")
            else:
                value_str = str(value)
                if len(value_str) > 100:
                    value_str = value_str[:100] + "..."
                self.logger.info(f"  {key}: {value_str}")


# ---------------------------------------------------------------------- #
# Helpers
# ---------------------------------------------------------------------- #

def _safe_float(value, default=0.0):
    """Coerce a possibly-missing/None API value to float without raising."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_open(occupancy, capacity, opening_status):
    """Decide whether a gym is open.

    People inside always means open. The API's isOpen flag has been seen
    reporting closed with people inside, so it's only trusted when it says
    open. A published 24/7 pattern also counts; "Opening Soon" doesn't.
    """
    if occupancy is None:
        return False
    if capacity > 0:
        return True
    if opening_status == OPENING_SOON:
        return False
    return bool(occupancy.get("isOpen")) or "24 hours" in opening_status


def _is_off_peak_now(gym, now=None):
    """True if the gym's published off-peak schedule covers the current time.

    offPeakHours looks like {"Mon": "00:00-16:30,20:00-00:00", ...}, in the
    gym's own timezone; an end of 00:00 means midnight at the end of the day.
    """
    if not gym or not gym.get("offPeakHours"):
        return False
    try:
        tz = ZoneInfo(gym.get("timezone") or "Europe/London")
    except Exception:
        tz = ZoneInfo("Europe/London")
    now = (now or datetime.now(tz)).astimezone(tz)
    ranges = gym["offPeakHours"].get(now.strftime("%a"), "")
    minute_of_day = now.hour * 60 + now.minute

    for span in ranges.split(","):
        try:
            start_str, end_str = span.strip().split("-")
            start = _to_minutes(start_str)
            end = _to_minutes(end_str) or 24 * 60
        except ValueError:
            continue
        if start <= minute_of_day < end:
            return True
    return False


def _to_minutes(hhmm):
    hours, minutes = hhmm.strip().split(":")
    return int(hours) * 60 + int(minutes)


################################################################################
# The Gym Group API (Netpulse)
################################################################################

BASE_URL = "https://thegymgroup.netpulse.com/np/"
REQUEST_TIMEOUT = 15  # seconds

# The API refuses requests from app versions it considers deprecated (HTTP
# 423). Upstream gymgroup-api's "7.4" was already rejected by Nov 2026, but a
# deliberately high version has always been accepted, so we send that.
APP_VERSION = "9999"

REQ_HEADERS = {
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
    "Connection": "Keep-Alive",
    "User-Agent": "okhttp/3.12.3",
    "X-NP-API-Version": "1.5",
    "X-NP-App-Version": APP_VERSION,
    "X-NP-User-Agent": "clientType=MOBILE_DEVICE; "
                       "devicePlatform=ANDROID; "
                       "deviceUid=; "
                       "applicationName=The Gym Group; "
                       f"applicationVersion={APP_VERSION}; "
                       f"applicationVersionCode={APP_VERSION}",
}


class _ApiClient:
    """Shared HTTP plumbing: retries, rate limiting and once-only warnings.

    Returns a requests.Response for any reply that isn't a transport failure
    (callers check status codes), or None when nothing usable came back.
    """

    MAX_ATTEMPTS = 3
    RETRY_DELAY = 2              # seconds, multiplied by attempt number
    DEFAULT_RATE_LIMIT_WAIT = 300  # seconds, when no Retry-After is given

    def __init__(self, logger, label):
        self.logger = logger
        self.label = label
        self.session = requests.Session()
        self.session.headers.update(REQ_HEADERS)
        self.blocked_until = 0.0
        self.last_error_was_network = False
        self._warned = set()

    def _warn_once(self, key, message, level="warning"):
        if key in self._warned:
            self.logger.debug(message)
            return
        self._warned.add(key)
        getattr(self.logger, level)(message)

    def _clear(self, key):
        self._warned.discard(key)

    def _request(self, method, endpoint, data=None):
        if time.time() < self.blocked_until:
            self.logger.debug(f"{self.label}: rate limited, skipping {endpoint}")
            return None

        url = BASE_URL + endpoint
        self.last_error_was_network = False
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            if attempt > 1:
                time.sleep(self.RETRY_DELAY * (attempt - 1))
            try:
                if method == "POST":
                    response = self.session.post(url, data=data, timeout=REQUEST_TIMEOUT)
                else:
                    response = self.session.get(url, timeout=REQUEST_TIMEOUT)
            except requests.exceptions.Timeout:
                reason = "request timed out"
            except requests.exceptions.ConnectionError as exc:
                text = str(exc)
                if "NameResolutionError" in text or "Failed to resolve" in text:
                    reason = "DNS lookup failed"
                elif "Connection refused" in text:
                    reason = "connection refused"
                elif "Connection reset" in text:
                    reason = "connection reset"
                else:
                    reason = "network unreachable"
            except requests.exceptions.RequestException as exc:
                reason = f"request error ({exc})"
            else:
                if response.status_code in (502, 503, 504, 521) and attempt < self.MAX_ATTEMPTS:
                    self.logger.debug(f"{self.label}: server returned {response.status_code}, retrying")
                    continue
                self._clear("network")
                return self._check_status(response)

            self.logger.debug(f"{self.label}: {reason} (attempt {attempt}/{self.MAX_ATTEMPTS})")

        self.last_error_was_network = True
        self._warn_once("network", f"{self.label}: couldn't reach The Gym Group ({reason}). "
                                   "Usually a brief internet hiccup - will retry next update.")
        return None

    def _check_status(self, response):
        """Log the statuses that need explaining; pass the response on."""
        code = response.status_code
        if code == 423:
            self._warn_once("version", f"{self.label}: The Gym Group rejected the app version this plugin "
                                       f"reports ({APP_VERSION}). The plugin needs an update.", "error")
        elif code == 429:
            try:
                wait = int(response.headers.get("Retry-After", ""))
            except ValueError:
                wait = self.DEFAULT_RATE_LIMIT_WAIT
            self.blocked_until = time.time() + wait
            self._warn_once("ratelimit", f"{self.label}: rate limited by The Gym Group, pausing for {wait}s")
        else:
            self._clear("version")
            self._clear("ratelimit")
        if code >= 500:
            self._warn_once("server", f"{self.label}: The Gym Group server error {code}, will retry next update")
        elif code < 500:
            self._clear("server")
        return response


class GymDirectory(_ApiClient):
    """The public list of every gym. No login needed; cached for a day."""

    MAX_AGE = 24 * 3600      # refresh the list daily
    RETRY_AFTER_FAIL = 900   # don't retry a failed fetch more than every 15 min

    def __init__(self, logger):
        super().__init__(logger, "Gym list")
        self.gyms = {}
        self.fetched_at = 0.0
        self.last_attempt = 0.0
        self._lock = threading.Lock()

    def refresh(self, force=False):
        """Fetch the gym list. Returns True if we have a fresh list."""
        with self._lock:
            now = time.time()
            if not force and now - self.last_attempt < self.RETRY_AFTER_FAIL:
                return bool(self.gyms)
            self.last_attempt = now
            response = self._request("GET", "company/children?responseType=basic")
            if response is None or response.status_code != 200:
                if response is not None and response.status_code < 500:
                    self._warn_once("http", f"Gym list request failed (HTTP {response.status_code})")
                return False
            try:
                data = response.json()
                gyms = {g["uuid"]: g for g in data if g.get("uuid")}
            except (ValueError, TypeError, KeyError) as exc:
                self._warn_once("parse", f"Gym list response wasn't in the expected format: {exc}")
                return False
            if not gyms:
                self._warn_once("empty", "Gym list came back empty, keeping the previous one")
                return False
            self._clear("http")
            self._clear("parse")
            self._clear("empty")
            self.gyms = gyms
            self.fetched_at = now
            self.logger.debug(f"Gym list loaded: {len(gyms)} gyms")
            return True

    def refresh_if_stale(self):
        if not self.gyms or time.time() - self.fetched_at > self.MAX_AGE:
            self.refresh()

    def _ensure_loaded(self):
        if not self.gyms:
            self.refresh()

    def get(self, gym_uuid):
        if not gym_uuid:
            return None
        self._ensure_loaded()
        return self.gyms.get(gym_uuid)

    def count(self):
        return len(self.gyms)

    def menu_items(self):
        self._ensure_loaded()
        return sorted(((uuid, g.get("name") or uuid) for uuid, g in self.gyms.items()),
                      key=lambda item: item[1].lower())


class GymGroupAPI(_ApiClient):
    """One logged-in account. Login is lazy: the polling thread calls
    ensure_authenticated(), so no network work happens on Indigo's main thread.
    """

    SESSION_MAX_AGE = 3 * 3600   # log in afresh every 3 hours
    LOGIN_BACKOFF_BASE = 300     # first wait after a failed login (seconds)
    LOGIN_BACKOFF_MAX = 3600     # longest wait between login attempts

    def __init__(self, username, password, logger, label):
        super().__init__(logger, label)
        self.username = username
        self.password = password

        self.user_id = None
        self.home_gym = None
        self.login_response = None
        self.profile_data = None
        self.membership_data = None

        self.authenticated = False
        self.last_login_time = 0.0
        self.login_failures = 0
        self.next_login_at = 0.0

    # -- authentication ------------------------------------------------- #

    def ensure_authenticated(self):
        """Log in if needed. Returns True when there's a usable session."""
        now = time.time()
        if self.authenticated and now - self.last_login_time < self.SESSION_MAX_AGE:
            return True
        if now < self.next_login_at:
            wait = int(self.next_login_at - now)
            self.logger.debug(f"{self.label}: waiting {wait}s before trying to log in again")
            return False
        if self.authenticated:
            self.logger.debug(f"{self.label}: session over 3 hours old, logging in afresh")
        if not self.login():
            return False
        # Account-level data, refreshed once per login.
        self.profile_data = self._get_json(f"exerciser/{self.user_id}/profile", "profile")
        self.membership_data = self._get_json(f"exerciser/{self.user_id}/membership", "membership")
        return True

    def login(self):
        """Authenticate and capture the user id and home gym."""
        self.authenticated = False
        self.logger.debug(f"{self.label}: logging in as {self.username}")
        response = self._request("POST", "exerciser/login",
                                 {"username": self.username, "password": self.password})

        resp_json = None
        if response is not None and response.status_code == 200:
            try:
                resp_json = response.json()
            except ValueError:
                pass

        if not resp_json or not resp_json.get("uuid"):
            if response is not None and 400 <= response.status_code < 500 and response.status_code not in (423, 429):
                self._warn_once("login", f"{self.label}: login rejected (HTTP {response.status_code}) - "
                                         "check the username and password", "error")
            elif response is not None and response.status_code == 200:
                self._warn_once("login", f"{self.label}: login reply didn't include a user id", "error")
            self._login_failed()
            return False

        self.login_response = resp_json
        self.logger.debug(f"{self.label}: login response:\n{json.dumps(resp_json, indent=2)}")
        self.user_id = resp_json["uuid"]
        self.home_gym = resp_json.get("homeClubUuid")

        if self.login_failures or "login" in self._warned:
            self.logger.info(f"{self.label}: logged in again after earlier failures")
        else:
            self.logger.debug(f"{self.label}: logged in, home gym {resp_json.get('homeClubName', 'none')}")
        self._clear("login")
        self.login_failures = 0
        self.next_login_at = 0.0
        self.authenticated = True
        self.last_login_time = time.time()
        return True

    def _login_failed(self):
        """Back off exponentially so a bad password doesn't hammer the login."""
        self.login_failures += 1
        delay = min(self.LOGIN_BACKOFF_BASE * 2 ** (self.login_failures - 1), self.LOGIN_BACKOFF_MAX)
        self.next_login_at = time.time() + delay
        self.logger.debug(f"{self.label}: login failed ({self.login_failures} in a row), "
                          f"next attempt in {delay // 60} min")

    # -- data ----------------------------------------------------------- #

    def _get_json(self, endpoint, what, allow_relogin=True):
        """GET an endpoint and return parsed JSON, or None."""
        response = self._request("GET", endpoint)
        if response is None:
            return None
        if response.status_code == 403 and allow_relogin:
            # Session expired: log in once more and retry.
            self.logger.debug(f"{self.label}: session expired, logging in again")
            if not self.login():
                return None
            return self._get_json(endpoint, what, allow_relogin=False)
        if response.status_code != 200:
            if response.status_code not in (423, 429) and response.status_code < 500:
                self._warn_once(f"http:{what}", f"{self.label}: {what} request failed (HTTP {response.status_code})")
            return None
        try:
            data = response.json()
        except ValueError as exc:
            self._warn_once(f"json:{what}", f"{self.label}: {what} response wasn't valid JSON: {exc}")
            return None
        self._clear(f"http:{what}")
        self._clear(f"json:{what}")
        return data

    def get_gym_occupancy(self, gym_uuid):
        """Return the busyness dict (currentCapacity, maxCapacity, isOpen, ...) or None."""
        if not self.user_id or not gym_uuid:
            return None
        data = self._get_json(f"thegymgroup/v1.0/exerciser/{self.user_id}/gym-busyness"
                              f"?gymLocationId={gym_uuid}", "occupancy")
        if data is not None:
            self.logger.debug(f"{self.label}: occupancy for {gym_uuid}: {json.dumps(data)}")
        return data
