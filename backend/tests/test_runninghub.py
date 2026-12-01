import io
import json
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import GenerationRequest
from app.runninghub_client import (
    RunningHubClient,
    RunningHubError,
    SubmitRateLimitError,
    UnknownSubmissionError,
    UnsafeDownloadError,
    node_info_list,
    validate_download_url,
)
from app.settings_store import SettingsStore, SettingsUpdate


def generation_request(**changes) -> GenerationRequest:
    values = {
        "title": "测试歌",
        "style": "pop",
        "lyrics": "第一句",
        "duration_seconds": 90,
        "cot": "full",
        "steps": 40,
        "cfg": 5.0,
        "seed": 123,
        "abc": "",
        "lm_seed": 456,
    }
    values.update(changes)
    return GenerationRequest(**values)


class FakeResponse:
    def __init__(self, body: bytes, content_type: str = "audio/mpeg", status: int = 200, length=None):
        self.body = io.BytesIO(body)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(body) if length is None else length)

    def read(self, amount=-1):
        return self.body.read(amount)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def open(self, request, timeout):
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class NodeMappingTests(unittest.TestCase):
    def test_source_node_mapping_and_mp3(self):
        items = node_info_list(generation_request())
        mapped = {(item["nodeId"], item["fieldName"]): item["fieldValue"] for item in items}
        self.assertEqual(mapped[("56", "value")], "pop")
        self.assertEqual(mapped[("57", "value")], "第一句")
        self.assertEqual(mapped[("49", "value")], True)
        self.assertEqual(mapped[("47", "value")], "")
        self.assertEqual(mapped[("44", "mode")], "full")
        self.assertEqual(mapped[("48", "mode")], "full")
        self.assertEqual(mapped[("41", "format")], "mp3")
        self.assertEqual(mapped[("55", "seed")], 456)
        self.assertEqual(mapped[("58", "seed")], 123)
        self.assertEqual(mapped[("52", "steps")], 40)
        self.assertEqual(mapped[("52", "cfg")], 5.0)
        self.assertEqual(mapped[("48", "max_duration")], 90)
        without_lm_seed = node_info_list(generation_request(lm_seed=None))
        self.assertNotIn("55", {item["nodeId"] for item in without_lm_seed})

    def test_custom_abc_melody_and_off_fallback(self):
        melody = node_info_list(generation_request(cot="melody", abc="C D E"))
        mapped = {(item["nodeId"], item["fieldName"]): item["fieldValue"] for item in melody}
        self.assertEqual(mapped[("44", "mode")], "melody")
        self.assertEqual(mapped[("49", "value")], False)
        self.assertEqual(mapped[("47", "value")], "C D E")

        off = node_info_list(generation_request(cot="off", abc="ignored"))
        mapped = {(item["nodeId"], item["fieldName"]): item["fieldValue"] for item in off}
        self.assertEqual(mapped[("44", "mode")], "full")
        self.assertEqual(mapped[("48", "mode")], "full")
        self.assertEqual(mapped[("49", "value")], False)
        self.assertEqual(mapped[("47", "value")], "")


class RunningHubClientTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings = SettingsStore(Path(self.temporary_directory.name) / "settings.json")
        self.settings.update(
            SettingsUpdate(runninghub_api_key="secret", runninghub_workflow_id="workflow")
        )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_submit_query_and_rate_limit(self):
        responses = [
            FakeResponse(json.dumps({"taskId": "rh-1", "status": "RUNNING"}).encode()),
            FakeResponse(
                json.dumps(
                    {
                        "taskId": "rh-1",
                        "status": "SUCCESS",
                        "results": [{"nodeId": 41, "outputType": "audio", "url": "https://cdn.myqcloud.com/a.mp3"}],
                    }
                ).encode()
            ),
        ]

        def fake_urlopen(request, timeout):
            response = responses.pop(0)
            if request.full_url.endswith("/run/workflow/workflow"):
                payload = json.loads(request.data)
                self.assertEqual(payload["nodeInfoList"][6]["fieldValue"], "mp3")
                self.assertEqual(request.headers["Authorization"], "Bearer secret")
            return response

        client = RunningHubClient(self.settings, submit_per_minute=1)
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client.submit(generation_request())["task_id"], "rh-1")
            self.assertEqual(client.query("rh-1")["results"][0]["nodeId"], "41")
            with self.assertRaises(SubmitRateLimitError):
                client.submit(generation_request())

    def test_missing_workflow_error_is_actionable(self):
        response = FakeResponse(json.dumps({"errorMessage": "workflow not exists"}).encode())
        client = RunningHubClient(self.settings)
        with patch("app.runninghub_client.urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "Workflow ID"):
                client.submit(generation_request())

    def test_connection_refused_submit_fails_with_reason(self):
        client = RunningHubClient(self.settings)
        refused = urllib.error.URLError(
            ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接。")
        )
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=refused):
            with self.assertRaises(RunningHubError) as captured:
                client.submit(generation_request())
        self.assertNotIsInstance(captured.exception, UnknownSubmissionError)
        self.assertIn("无法连接 RunningHub", str(captured.exception))
        self.assertIn("任务未提交", str(captured.exception))

    def test_dns_failure_submit_is_reported_as_not_submitted(self):
        client = RunningHubClient(self.settings)
        dns_error = urllib.error.URLError(
            socket.gaierror(11001, "getaddrinfo failed")
        )
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=dns_error):
            with self.assertRaises(RunningHubError) as captured:
                client.submit(generation_request())
        self.assertNotIsInstance(captured.exception, UnknownSubmissionError)
        self.assertIn("任务未提交", str(captured.exception))

    def test_tls_certificate_failure_submit_is_reported_as_not_submitted(self):
        client = RunningHubClient(self.settings)
        tls_error = urllib.error.URLError(
            ssl.SSLCertVerificationError("certificate verify failed")
        )
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=tls_error):
            with self.assertRaises(RunningHubError) as captured:
                client.submit(generation_request())
        self.assertNotIsInstance(captured.exception, UnknownSubmissionError)
        self.assertIn("任务未提交", str(captured.exception))

    def test_gateway_error_on_submit_fails_without_unknown_state(self):
        client = RunningHubClient(self.settings)
        gateway = urllib.error.HTTPError(
            "https://www.runninghub.cn/openapi/v2/run/workflow/workflow",
            502,
            "bad gateway",
            Message(),
            io.BytesIO(b"upstream unavailable"),
        )
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=gateway):
            with self.assertRaises(RunningHubError) as captured:
                client.submit(generation_request())
        self.assertNotIsInstance(captured.exception, UnknownSubmissionError)
        self.assertIn("HTTP 502", str(captured.exception))

    def test_timeout_submit_stays_unknown(self):
        client = RunningHubClient(self.settings)
        timeout = urllib.error.URLError(TimeoutError("timed out"))
        with patch("app.runninghub_client.urllib.request.urlopen", side_effect=timeout):
            with self.assertRaises(UnknownSubmissionError):
                client.submit(generation_request())

    def test_cancel_rejection_reports_reason_without_exposing_key_in_url(self):
        client = RunningHubClient(self.settings)
        with patch.object(
            client, "_post_url", return_value={"code": 400, "msg": "节点不存在"}
        ):
            with self.assertRaisesRegex(RunningHubError, "节点不存在"):
                client.cancel("rh-1")

    def test_cancel_post_error_is_wrapped_with_reason(self):
        client = RunningHubClient(self.settings)
        with patch.object(client, "_post_url", side_effect=RunningHubError("网络异常")):
            with self.assertRaisesRegex(RunningHubError, "云端拒绝取消（网络异常）"):
                client.cancel("rh-1")

    def test_url_whitelist_and_credentials_in_url_are_rejected(self):
        validate_download_url("https://cdn.myqcloud.com/a.mp3")
        for url in (
            "https://example.com/a.mp3",
            "https://myqcloud.com.example.org/a.mp3",
            "file:///tmp/a.mp3",
            "https://user:pass@cdn.myqcloud.com/a.mp3",
        ):
            with self.subTest(url=url), self.assertRaises(UnsafeDownloadError):
                validate_download_url(url)

    def test_redirect_and_non_audio_are_not_saved(self):
        redirect = urllib.error.HTTPError("https://cdn.myqcloud.com/a", 302, "found", {}, None)
        client = RunningHubClient(self.settings, download_opener=FakeOpener([redirect]))
        with self.assertRaises(UnsafeDownloadError):
            client.download("https://cdn.myqcloud.com/a.mp3")

        opener = FakeOpener([FakeResponse(b"<html></html>", "text/html")])
        client = RunningHubClient(self.settings, download_opener=opener)
        with self.assertRaises(UnsafeDownloadError):
            client.download("https://cdn.myqcloud.com/a.mp3")

    def test_content_length_limit_and_finite_retry(self):
        opener = FakeOpener([FakeResponse(b"small", length=256 * 1024 * 1024 + 1)])
        client = RunningHubClient(self.settings, download_opener=opener)
        with self.assertRaises(UnsafeDownloadError):
            client.download("https://cdn.myqcloud.com/a.mp3")
        self.assertEqual(opener.calls, 1)

        errors = [urllib.error.URLError("temporary") for _ in range(4)]
        opener = FakeOpener(errors)
        client = RunningHubClient(self.settings, download_opener=opener, sleep=lambda _: None)
        with self.assertRaisesRegex(RuntimeError, "下载失败"):
            client.download("https://cdn.myqcloud.com/a.mp3")
        self.assertEqual(opener.calls, 4)


if __name__ == "__main__":
    unittest.main()
