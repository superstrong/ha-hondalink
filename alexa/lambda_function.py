"""Personal Alexa skill that starts and stops a Honda through HondaLink.

Runs as one AWS Lambda function with no third-party packages, so this file can be
pasted straight into the Lambda console. The request flow and app constants mirror
api.py and const.py in the Home Assistant integration.

Run `python3 lambda_function.py --check` on a computer to test the login, list
the account's vehicles, and read the last status Honda holds. It never sends a command
to the car. `--start` asks first, then starts the real car.
"""

from __future__ import annotations

import getpass
import hmac
import http.client
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

CLIENT_ID = "HondaLinkAndroidApp0074"
CLIENT_SECRET = "rETFrZcLyUycsSblksCP"
DEVICE_DESCRIPTION = "Android"
APP_USER_AGENT = "HondaLink/5.0.51 (Android)"
IDENTITY_BASE = "https://identity.services.honda.com"
API_BASE = "https://wsc.hondaweb.com"
HONDALINK_BUSINESS_ID = "HONDALINK CONNECT"
HONDALINK_SYSTEM_ID = "com.honda.hondalink.cv_android"
HONDA_HEADER_VERSION = "1.0"

# Alexa gives a skill 8 seconds to answer, but the car can take a minute to respond.
# So the skill answers once Honda has accepted the request, and only reports the
# car's own result if it arrives in time.
ANSWER_WITHIN_SECONDS = 7.0
POLL_INTERVAL_SECONDS = 1.0

# Honda's gateway words its request limit this way.
LIMIT_MESSAGE = "Rejected by SLM Monitor"
LIMIT_WAIT_SECONDS = 65

FAILED_STATUSES = {
    "failure",
    "failed",
    "error",
    "service_not_available",
    "service_not_excecuted",  # Honda's spelling
    "service_missing_permission",
    "service_disabled",
    "service_version_update_required",
    "maximum_start_requests_exceeded",
    "too_many_requests",
}

_LOGGER = logging.getLogger(__name__)
_LOGGER.setLevel(logging.INFO)


class HondaError(Exception):
    """Honda refused the request or could not be reached. The car was not started."""


class HondaAuthError(HondaError):
    """Honda rejected the login or the access token."""


class HondaLimitError(HondaError):
    """Honda's gateway turned the request away because of a request limit."""


class HondaUnknownOutcome(HondaError):
    """A command was sent, but no answer came back, so it may or may not run."""


class HondaTimeout(HondaError):
    """No answer arrived in time."""


class HondaClient:
    def __init__(self, email: str, password: str, pin: str = "", vin: str = "") -> None:
        self.email = email
        self.password = password
        self.pin = pin
        self.vin = vin
        self.client_reg_key = ""
        self.access_token = ""
        self.expires_at = 0.0
        self.hidas_ident = ""
        self.country = "US"
        self.language = "en"
        self.device_id = str(uuid.uuid4())
        self.session_id = str(uuid.uuid4())

    def login(self, deadline: float) -> None:
        if not self.client_reg_key:
            data = self._identity(
                "/hidas/rs/client/register",
                {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
                deadline,
            )
            key = (data.get("clientregistrationkey") or {}).get("client_reg_key")
            if not key:
                raise HondaError("Honda did not register the app client")
            self.client_reg_key = key

        data = self._identity(
            "/hidas/rs/token/generate",
            {
                "username": self.email,
                "password": self.password,
                "description": DEVICE_DESCRIPTION,
                "client_reg_key": self.client_reg_key,
            },
            deadline,
        )
        token = data.get("token") or {}
        if data.get("request_status") != "success" or not token.get("access_token"):
            raise HondaAuthError("Honda rejected the login")

        user = data.get("user") or {}
        self.access_token = token["access_token"]
        self.expires_at = time.time() + max(int(token.get("expires_in") or 0) - 300, 60)
        self.country = user.get("country_code") or self.country
        self.language = user.get("language_code") or self.language
        self.hidas_ident = user.get("hidas_ident") or self.hidas_ident

    def vehicles(self, deadline: float) -> list[dict[str, Any]]:
        return self._api("GET", "/REST/NGT/MyVehicle/1.0", None, deadline).get("vehicleInfo") or []

    def latest_status(self, deadline: float) -> None:
        """Read the status Honda already holds. This does not contact the car."""
        body = {"fromDate": "", "toDate": ""}
        data = self._api("POST", f"/REST/NGT/CIG/dbd/latest/{self.vin}", body, deadline)
        if _status(data) != "success":
            raise HondaError(f"unexpected answer: {_outline(data)}")

    def engine(self, command: str, deadline: float) -> bool:
        """Send an engine command. True if the car confirmed it, False if it is still pending."""
        body = {"device": self.vin, "pin": self.pin, "extend": False}
        try:
            data = self._api("POST", f"/REST/NGT/CIG/eng/async/{command}", body, deadline)
        except HondaTimeout as err:
            raise HondaUnknownOutcome("Honda did not answer the command in time") from err

        response = data.get("responseBody") or {}
        request_id = response.get("cigServiceRequestId")
        if _status(data) in FAILED_STATUSES:
            raise HondaError(f"Honda refused the command: {_hide_private(str(response.get('errorMessage') or _status(data)))}")
        if not request_id and _status(data) != "success":
            raise HondaUnknownOutcome(f"Honda's answer to the command was unclear: {_outline(data)}")

        while request_id and time.monotonic() + POLL_INTERVAL_SECONDS < deadline:
            time.sleep(POLL_INTERVAL_SECONDS)
            try:
                result = self._api("GET", f"/REST/NGT/CIG/eng/results/{request_id}", None, deadline)
            except HondaError as err:
                # The command is already accepted, so a failed status check says nothing about the car.
                _LOGGER.warning("Status check failed: %s", err)
                return False
            status = _status(result)
            if status in ("success", "completed", "complete", "ok"):
                return True
            if status in FAILED_STATUSES:
                message = (result.get("responseBody") or {}).get("errorMessage") or status
                raise HondaError(f"The car did not carry out the command: {_hide_private(str(message))}")
        return False

    def _identity(self, path: str, form: dict[str, str], deadline: float) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": APP_USER_AGENT,
        }
        return _send("POST", IDENTITY_BASE + path, headers, urllib.parse.urlencode(form).encode(), deadline)

    def _api(self, method: str, path: str, body: dict[str, Any] | None, deadline: float) -> dict[str, Any]:
        if not self.access_token or self.expires_at <= time.time():
            try:
                self.login(deadline)
            except HondaTimeout as err:
                # Nothing has reached the car yet, so this must not look like an unanswered command.
                raise HondaError("Honda's sign-in did not answer in time") from err

        payload = json.dumps(body).encode() if body is not None else None
        try:
            data = _send(method, API_BASE + path, self._headers(), payload, deadline)
            expired = str((data.get("Header") or {}).get("ErrorCode") or "") == "401"
        except HondaAuthError:
            expired = True
        if not expired:
            return data

        # Honda turned the token away without acting on the request, so one resend is safe.
        self.access_token = ""
        try:
            self.login(deadline)
        except HondaTimeout as err:
            raise HondaError("Honda's sign-in did not answer in time") from err
        return _send(method, API_BASE + path, self._headers(), payload, deadline)

    def _headers(self) -> dict[str, str]:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": APP_USER_AGENT,
            "hondaHeaderType.version": HONDA_HEADER_VERSION,
            "hondaHeaderType.messageId": str(uuid.uuid4()),
            "hondaHeaderType.siteId": self.client_reg_key,
            "hondaHeaderType.businessId": HONDALINK_BUSINESS_ID,
            "hondaHeaderType.systemId": HONDALINK_SYSTEM_ID,
            "hondaHeaderType.collectedTimestamp": now,
            "hondaHeaderType.collectedTimeStamp": now,
            "hondaHeaderType.clientType": "Mobile",
            "hondaHeaderType.deviceID": self.device_id,
            "hondaHeaderType.sessionID": self.session_id,
            "hondaHeaderType.country_code": self.country,
            "hondaHeaderType.language_code": self.language,
        }
        if self.hidas_ident:
            headers["hondaHeaderType.userId"] = self.hidas_ident
            headers["hondaHeaderType.hidasId"] = self.hidas_ident
        return headers


def _status(data: dict[str, Any]) -> str:
    response = data.get("responseBody") or {}
    value = data.get("status") or response.get("status") or response.get("commandStatus")
    return str(value or "").strip().lower()


def _hide_private(text: str) -> str:
    """Remove emails, VINs, long IDs and tokens, and digit runs that could be a PIN or phone number."""
    text = re.sub(r"\S+@\S+", "[hidden]", text)
    text = re.sub(r"\b(?=\w*\d)[A-Za-z0-9]{17,}\b", "[hidden]", text)
    return re.sub(r"(?<![\w-])\d{4,}(?![\w-])", "[hidden]", text)


def _error_details(text: bytes) -> str:
    """Pull Honda's error code and message out of an error answer, and nothing else."""
    try:
        data = json.loads(text)
    except ValueError:
        return " (no JSON in the answer)" if text else " (empty answer)"

    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, (dict, list)):
                    walk(item)
                elif item and re.fullmatch(r"(error|fault|status)?_?(code|message|string|description)", key, re.I):
                    found.append(f"{key}={_hide_private(str(item))[:200]}")
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return f" ({'; '.join(found[:6])})" if found else " (no error code in the answer)"


def _outline(data: dict[str, Any]) -> str:
    """Describe an answer by its status and field names, never by its values."""

    def names(value: Any, depth: int) -> str:
        if isinstance(value, dict):
            if not value or depth == 0:
                return "{...}" if value else "{}"
            fields = (f"{_hide_private(str(key))}: {names(item, depth - 1)}" for key, item in list(value.items())[:15])
            return "{" + ", ".join(fields) + "}"
        if isinstance(value, list):
            return f"[{len(value)} items]"
        return "empty" if value in (None, "") else type(value).__name__

    if not data:
        return "nothing in the answer"
    return f"status={_hide_private(_status(data)) or 'missing'}, fields={names(data, 3)}"


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None, deadline: float) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0.1:
        raise HondaError("Ran out of time before contacting Honda")

    # http.client sends header names exactly as written, as the app does. urllib.request
    # rewrites them, which also merges the two timestamp headers into one.
    parts = urllib.parse.urlsplit(url)
    connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connect(parts.netloc, timeout=remaining)
    path = _hide_private(parts.path)
    try:
        try:
            connection.connect()
        except OSError as err:
            hint = ""
            if isinstance(err, ssl.SSLCertVerificationError):
                hint = " (Python cannot verify certificates on this computer)"
            raise HondaError(f"Could not reach Honda: {type(err).__name__}{hint}") from err
        try:
            connection.request(method, parts.path, body=body, headers=headers)
            response = connection.getresponse()
            text = response.read()
        except (OSError, http.client.HTTPException) as err:
            raise HondaTimeout(f"No answer from {path}") from err
    finally:
        connection.close()

    # A wrong password comes back as HTTP 400 with this error code.
    if response.status in (401, 403) or b"HIDAS20009" in text:
        raise HondaAuthError(f"HTTP {response.status} from {path}{_error_details(text)}")
    if LIMIT_MESSAGE.encode() in text:
        raise HondaLimitError(f"HTTP {response.status} from {path}{_error_details(text)}")
    if response.status >= 400:
        raise HondaError(f"HTTP {response.status} from {path}{_error_details(text)}")

    try:
        data = json.loads(text) if text else {}
    except ValueError as err:
        raise HondaError(f"Unreadable answer from {path}") from err
    return data if isinstance(data, dict) else {}


# Lambda keeps this between requests for a while, which saves signing in every time.
_client: HondaClient | None = None


def _get_client() -> HondaClient:
    global _client
    if _client is None:
        _client = HondaClient(
            os.environ["HONDA_EMAIL"],
            os.environ["HONDA_PASSWORD"],
            os.environ["HONDA_PIN"],
            os.environ["HONDA_VIN"].strip().upper(),
        )
    return _client


def _say(text: str, *, listen: bool = False, attributes: dict[str, Any] | None = None) -> dict[str, Any]:
    response: dict[str, Any] = {
        "outputSpeech": {"type": "PlainText", "text": text},
        "shouldEndSession": not listen,
    }
    if listen:
        response["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": text}}
    return {"version": "1.0", "sessionAttributes": attributes or {}, "response": response}


def _run_engine(command: str, deadline: float) -> dict[str, Any]:
    starting = command == "srt"
    try:
        confirmed = _get_client().engine(command, deadline)
    except KeyError as err:
        _LOGGER.error("Missing Lambda environment variable: %s", err)
        return _say("The skill isn't set up yet. A Lambda environment variable is missing.")
    except HondaUnknownOutcome as err:
        _LOGGER.warning("%s", err)
        return _say("I sent the request, but Honda didn't answer. Check the car or the HondaLink app before trying again.")
    except HondaAuthError as err:
        _LOGGER.error("%s", err)
        return _say("Honda didn't accept the login. Check that you can still sign in to the HondaLink app.")
    except HondaLimitError as err:
        _LOGGER.error("%s", err)
        return _say("Honda is limiting requests right now, so nothing was sent to the car. Try again in a minute.")
    except HondaError as err:
        _LOGGER.error("%s", err)
        return _say(f"Sorry, the car didn't {'start' if starting else 'stop'}. Honda couldn't complete the request.")

    if confirmed:
        return _say("Your Pilot is running." if starting else "Your Pilot is off.")
    return _say(
        f"Honda has the request to {'start' if starting else 'stop'} your Pilot. It can take up to a minute."
    )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    deadline = time.monotonic() + ANSWER_WITHIN_SECONDS
    request = event.get("request") or {}
    kind = request.get("type")
    intent = request.get("intent") or {}
    name = intent.get("name") if kind == "IntentRequest" else None
    voice_code = os.environ.get("VOICE_CODE", "").strip()

    # "Alexa, start my pilot" reaches the skill as a plain launch, so a launch starts the car.
    if kind == "LaunchRequest" or name == "StartEngineIntent":
        if voice_code:
            return _say("What's the code?", listen=True, attributes={"awaiting_code": True})
        return _run_engine("srt", deadline)

    if name == "CodeIntent":
        asked = ((event.get("session") or {}).get("attributes") or {}).get("awaiting_code")
        spoken = str(((intent.get("slots") or {}).get("code") or {}).get("value") or "")
        if not (asked and voice_code):
            return _say("Say, start the car, first.", listen=True)
        if not hmac.compare_digest(spoken.encode(), voice_code.encode()):
            return _say("That's not the right code.")
        return _run_engine("srt", deadline)

    if name == "StopEngineIntent":
        return _run_engine("sop", deadline)

    if name in ("AMAZON.HelpIntent", "AMAZON.FallbackIntent"):
        return _say("You can say, start the car, or, turn off the car. Which would you like?", listen=True)

    if name in ("AMAZON.StopIntent", "AMAZON.CancelIntent", "AMAZON.NavigateHomeIntent"):
        return _say("Okay.")

    # SessionEndedRequest and anything unrecognized must not touch the car.
    return {"version": "1.0", "response": {}}


def _after_limit(call: Any) -> Any:
    """Run a read-only call, waiting once if Honda reports its request limit."""
    try:
        return call(time.monotonic() + 30)
    except HondaLimitError:
        print(f"Honda reported a request limit. Trying once more in {LIMIT_WAIT_SECONDS} seconds...")
        time.sleep(LIMIT_WAIT_SECONDS)
        return call(time.monotonic() + 30)


def _sign_in() -> HondaClient | None:
    email = os.environ.get("HONDA_EMAIL") or input("HondaLink email: ").strip()
    password = os.environ.get("HONDA_PASSWORD") or getpass.getpass("HondaLink password: ")
    client = HondaClient(email, password)
    try:
        client.login(time.monotonic() + 30)
    except HondaError as err:
        print(f"Login failed: {err}")
        return None
    print("Login works.")
    return client


def _ask_vin() -> str:
    vin = os.environ.get("HONDA_VIN") or getpass.getpass("VIN, from the HondaLink app (hidden as you type): ")
    return vin.strip().upper()


def _check() -> int:
    client = _sign_in()
    if client is None:
        return 1

    vehicles = []
    try:
        vehicles = _after_limit(client.vehicles)
        print(f"Vehicle list works. Vehicles on this account: {len(vehicles)}")
    except HondaError as err:
        print(f"Vehicle list failed: {err}")

    # The skill needs only the VIN, not the list, so a failed list does not settle it.
    client.vin = str(vehicles[0].get("VIN") or "") if len(vehicles) == 1 else ""
    client.vin = client.vin or _ask_vin()
    try:
        _after_limit(client.latest_status)
    except HondaError as err:
        print(f"Reading the car's last known status failed: {err}")
        return 1
    print("Honda returned the car's last known status. This account and VIN work.")
    return 0


def _start() -> int:
    print("This starts the real car. Park it outdoors, never in a garage.")
    if input("Type START to go on: ").strip() != "START":
        print("Nothing sent.")
        return 1
    client = _sign_in()
    if client is None:
        return 1
    client.vin = _ask_vin()
    client.pin = os.environ.get("HONDA_PIN") or getpass.getpass("HondaLink remote PIN: ").strip()
    try:
        confirmed = client.engine("srt", time.monotonic() + 75)
    except HondaUnknownOutcome as err:
        print(f"Unclear, so check the car: {err}")
        return 1
    except HondaError as err:
        print(f"Start failed: {err}")
        return 1
    print("The car confirmed it started." if confirmed else "Honda accepted the request. Check the car.")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(_check())
    if sys.argv[1:] == ["--start"]:
        sys.exit(_start())
    sys.exit("Usage: python3 lambda_function.py --check | --start")
