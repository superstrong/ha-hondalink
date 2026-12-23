"""Tests for the Alexa skill, run against a local stand-in for Honda's servers.

Run with: python3 -m unittest discover -s alexa/tests
"""

import contextlib
import importlib.util
import io
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

ALEXA_DIR = Path(__file__).resolve().parents[1]
START = "/REST/NGT/CIG/eng/async/srt"
STOP = "/REST/NGT/CIG/eng/async/sop"
RESULT = "/REST/NGT/CIG/eng/results/req-1"
LOGIN = "/hidas/rs/token/generate"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


skill = _load("alexa_lambda_function", ALEXA_DIR / "lambda_function.py")
const = _load("hondalink_const", ALEXA_DIR.parent / "const.py")


class FakeHonda(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode()
        self.server.calls.append((self.path, body, dict(self.headers.items())))
        queue = self.server.replies[self.path]
        status, payload, delay = queue.pop(0) if len(queue) > 1 else queue[0]
        time.sleep(delay)
        data = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = do_POST = _handle

    def log_message(self, *args):
        pass


def reply(payload, status=200, delay=0):
    return (status, payload, delay)


def intent(name, slots=None, attributes=None):
    return {
        "session": {"attributes": attributes or {}},
        "request": {"type": "IntentRequest", "intent": {"name": name, "slots": slots or {}}},
    }


LAUNCH = {"request": {"type": "LaunchRequest"}}
ACCEPTED = {"status": "SUCCESS", "responseBody": {"cigServiceRequestId": "req-1"}}


class SkillTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHonda)
        self.server.calls = []
        self.server.replies = {
            "/hidas/rs/client/register": [reply({"clientregistrationkey": {"client_reg_key": "reg"}})],
            LOGIN: [
                reply(
                    {
                        "request_status": "success",
                        "token": {"access_token": "token-1", "expires_in": 3600},
                        "user": {"hidas_ident": "ident"},
                    }
                )
            ],
            START: [reply(ACCEPTED)],
            STOP: [reply(ACCEPTED)],
            RESULT: [reply({"status": "SUCCESS"})],
        }
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        base = f"http://127.0.0.1:{self.server.server_port}"
        env = {
            "HONDA_EMAIL": "a+b@example.com",
            "HONDA_PASSWORD": "p&ss",
            "HONDA_PIN": "1234",
            "HONDA_VIN": "testvin",
            "no_proxy": "127.0.0.1",
        }
        for patch in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.multiple(
                skill,
                IDENTITY_BASE=base,
                API_BASE=base,
                POLL_INTERVAL_SECONDS=0.05,
                ANSWER_WITHIN_SECONDS=1.0,
                _client=None,
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, event):
        with self.assertLogs(skill._LOGGER, "INFO") as logs:
            skill._LOGGER.info("start")
            answer = skill.lambda_handler(event, None)
        for secret in ("p&ss", "1234", "token-1"):
            self.assertNotIn(secret, "\n".join(logs.output))
        return answer

    def text(self, answer):
        return answer["response"]["outputSpeech"]["text"]

    def paths(self):
        return [call[0] for call in self.server.calls]

    def test_start_sends_one_command_with_pin_and_vin(self):
        self.assertEqual(self.text(self.ask(intent("StartEngineIntent"))), "Your Pilot is running.")
        self.assertEqual(self.paths().count(START), 1)
        calls = {path: (body, headers) for path, body, headers in self.server.calls}
        self.assertEqual(json.loads(calls[START][0]), {"device": "TESTVIN", "pin": "1234", "extend": False})
        self.assertEqual(calls[START][1]["Authorization"], "Bearer token-1")
        self.assertEqual(parse_qs(calls[LOGIN][0])["username"], ["a+b@example.com"])
        self.assertEqual(parse_qs(calls[LOGIN][0])["password"], ["p&ss"])

    def test_header_names_reach_honda_as_the_app_writes_them(self):
        self.ask(LAUNCH)
        headers = next(headers for path, _, headers in self.server.calls if path == START)
        expected = {
            "hondaHeaderType." + name
            for name in (
                "version", "messageId", "siteId", "businessId", "systemId", "collectedTimestamp",
                "collectedTimeStamp", "clientType", "deviceID", "sessionID", "country_code",
                "language_code", "userId", "hidasId",
            )
        }
        self.assertEqual({name for name in headers if name.lower().startswith("honda")}, expected)

    def check(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = skill._check()
        self.assertFalse([path for path in self.paths() if "/eng/" in path])
        return code, output.getvalue()

    def test_check_reports_a_failed_list_and_still_tries_the_car(self):
        os.environ["HONDA_VIN"] = "1HGCM82633A004352"
        self.server.replies["/REST/NGT/MyVehicle/1.0"] = [
            reply(
                {
                    "Header": {"ErrorCode": "0000-00-1001", "ErrorMessage": "bad 1HGCM82633A004352 a@b.com 1234"},
                    "access_token": "token-1",
                },
                status=500,
            )
        ]
        latest = "/REST/NGT/CIG/dbd/latest/1HGCM82633A004352"
        self.server.replies[latest] = [reply({"status": "SUCCESS"})]
        code, output = self.check()
        self.assertEqual(code, 0)
        self.assertIn("ErrorCode=0000-00-1001; ErrorMessage=bad [hidden] [hidden] [hidden]", output)

        self.server.replies[latest] = [
            reply({"status": "Pending 1234", "responseBody": {"1HGCM82633A004352": "a@b.com", "note": "p&ss"}})
        ]
        code, more = self.check()
        self.assertEqual(code, 1)
        self.assertIn("fields={status: str, responseBody: {[hidden]: str, note: str}}", more)
        for private in ("1HGCM82633A004352", "a@b.com", "1234", "token-1", "p&ss"):
            self.assertNotIn(private, output + more)

    def limited(self):
        return reply({"Fault": {"Code": "Sender", "ErrorDescription": skill.LIMIT_MESSAGE}}, status=500)

    def test_request_limit(self):
        self.server.replies[START] = [self.limited()]
        self.assertIn("limiting requests", self.text(self.ask(LAUNCH)))
        self.assertEqual(self.paths().count(START), 1)

        self.server.calls.clear()
        self.server.replies["/REST/NGT/MyVehicle/1.0"] = [self.limited(), reply({"vehicleInfo": [{"VIN": "TESTVIN"}]})]
        self.server.replies["/REST/NGT/CIG/dbd/latest/TESTVIN"] = [reply({"status": "Success"})]
        with mock.patch.object(skill, "LIMIT_WAIT_SECONDS", 0):
            code, output = self.check()
        self.assertEqual(code, 0)
        self.assertIn("Vehicle list works", output)
        self.assertNotIn("TESTVIN", output)

    def test_unclear_answer_is_not_called_accepted(self):
        self.server.replies[START] = [reply({})]
        self.assertIn("Check the car", self.text(self.ask(LAUNCH)))

    def test_start_from_the_computer_needs_confirmation(self):
        for typed, sent in (("no", 0), ("START", 1)):
            with mock.patch("builtins.input", return_value=typed), contextlib.redirect_stdout(io.StringIO()) as output:
                skill._start()
            self.assertEqual(self.paths().count(START), sent)
        self.assertIn("The car confirmed it started.", output.getvalue())

    def test_launch_starts_the_car(self):
        self.assertEqual(self.text(self.ask(LAUNCH)), "Your Pilot is running.")

    def test_stop(self):
        self.assertEqual(self.text(self.ask(intent("StopEngineIntent"))), "Your Pilot is off.")
        self.assertNotIn(START, self.paths())

    def test_second_request_reuses_login(self):
        self.ask(LAUNCH)
        self.ask(LAUNCH)
        self.assertEqual(self.paths().count(LOGIN), 1)

    def test_slow_car_answers_before_alexa_gives_up(self):
        self.server.replies[RESULT] = [reply({"status": "IN_PROGRESS"})]
        began = time.monotonic()
        answer = self.ask(LAUNCH)
        self.assertLess(time.monotonic() - began, 1.2)
        self.assertIn("can take up to a minute", self.text(answer))
        self.assertEqual(self.paths().count(START), 1)

    def test_unanswered_command_is_not_resent_or_called_a_failure(self):
        self.server.replies[START] = [reply(ACCEPTED, delay=1.5)]
        self.assertIn("Check the car", self.text(self.ask(LAUNCH)))
        self.assertEqual(self.paths().count(START), 1)

    def test_slow_login_never_reaches_the_car(self):
        self.server.replies[LOGIN] = [reply({}, delay=1.5)]
        self.assertIn("didn't start", self.text(self.ask(LAUNCH)))
        self.assertNotIn(START, self.paths())

    def test_expired_token_logs_in_again_once(self):
        for expired in (reply({}, status=401), reply({"Header": {"ErrorCode": "401"}})):
            with self.subTest(expired=expired):
                skill._client = None
                self.server.calls.clear()
                self.server.replies[START] = [expired, reply(ACCEPTED)]
                self.assertEqual(self.text(self.ask(LAUNCH)), "Your Pilot is running.")
                self.assertEqual(self.paths().count(LOGIN), 2)

    def test_rejected_login(self):
        for refusal in (reply({"request_status": "failure"}), reply({"error_code": "HIDAS20009"}, status=400)):
            with self.subTest(refusal=refusal):
                self.server.calls.clear()
                self.server.replies[LOGIN] = [refusal]
                self.assertIn("didn't accept the login", self.text(self.ask(LAUNCH)))
                self.assertEqual(self.paths().count(LOGIN), 1)

    def test_refused_and_failed_commands(self):
        failure = {"status": "FAILURE", "responseBody": {"errorMessage": "no"}}
        self.server.replies[START] = [reply(failure)]
        self.assertIn("didn't start", self.text(self.ask(LAUNCH)))
        self.server.replies[START] = [reply(ACCEPTED)]
        self.server.replies[RESULT] = [reply(failure)]
        self.assertIn("didn't start", self.text(self.ask(LAUNCH)))

    def test_voice_code(self):
        os.environ["VOICE_CODE"] = "4321"
        for opening in (LAUNCH, intent("StartEngineIntent")):
            asked = self.ask(opening)
            self.assertFalse(asked["response"]["shouldEndSession"])
        self.assertEqual(self.paths(), [])

        attributes = asked["sessionAttributes"]
        wrong = self.ask(intent("CodeIntent", {"code": {"value": "1111"}}, attributes))
        self.assertIn("not the right code", self.text(wrong))
        missing = self.ask(intent("CodeIntent", {"code": {}}, attributes))
        self.assertIn("not the right code", self.text(missing))
        self.ask(intent("CodeIntent", {"code": {"value": "4321"}}))
        self.assertEqual(self.paths(), [])

        right = self.ask(intent("CodeIntent", {"code": {"value": "4321"}}, attributes))
        self.assertEqual(self.text(right), "Your Pilot is running.")

    def test_missing_settings(self):
        del os.environ["HONDA_PIN"]
        self.assertIn("isn't set up", self.text(self.ask(LAUNCH)))

    def test_other_requests_never_contact_honda(self):
        model = json.loads((ALEXA_DIR / "interaction_model.json").read_text())
        names = [item["name"] for item in model["interactionModel"]["languageModel"]["intents"]]
        for name in names:
            if name not in ("StartEngineIntent", "StopEngineIntent"):
                self.assertIn("outputSpeech", self.ask(intent(name))["response"], name)
        self.ask({"request": {"type": "SessionEndedRequest"}})
        self.ask({"request": {"type": "Unknown"}})
        self.assertEqual(self.paths(), [])

    def test_app_constants_match_the_integration(self):
        for name in (
            "CLIENT_ID",
            "CLIENT_SECRET",
            "DEVICE_DESCRIPTION",
            "APP_USER_AGENT",
            "HONDALINK_BUSINESS_ID",
            "HONDALINK_SYSTEM_ID",
            "HONDA_HEADER_VERSION",
        ):
            self.assertEqual(getattr(skill, name), getattr(const, name), name)
        source = (ALEXA_DIR / "lambda_function.py").read_text()
        for base in (const.IDENTITY_BASE, const.API_BASE):
            self.assertIn(f'"{base}"', source)


if __name__ == "__main__":
    unittest.main()
