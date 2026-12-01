"""Exercise the submission tools against a local Blackboard student-form fixture."""

import json
import ssl
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastmcp import Client
from fastmcp.server.auth import StaticTokenVerifier
from playwright.async_api import async_playwright

from blackboard_mcp.client import Response
from blackboard_mcp.config import API_PREFIX, Settings, load_settings
from blackboard_mcp.server import create_server
from blackboard_mcp.submission import UPLOAD_PATH

COURSE = "_1234_1"
ASSIGNMENT = "_9876_1"
PARENT = "_9875_1"
FILE_BYTES = b"%PDF-1.4\nSynthetic submission test\n%%EOF\n"


class BlackboardFixture:
    def __init__(self):
        self.uploads = []
        self.show_receipt = True
        self.redirect = False
        self.redirected_posts = 0
        self.draft = False
        self.content_id = ASSIGNMENT

    def page(self):
        if self.uploads and self.show_receipt:
            file_name, _, _, _ = self.uploads[-1]
            return f"""
                <meta charset="utf-8"><title>Review Submission History: Fixture homework</title>
                <div id="currentAttempt"><ul id="currentAttempt_submissionList">
                    <li><a class="attachment" href="#">{escape(file_name)}</a></li>
                </ul></div>
            """
        attempt = "_9999_1" if self.draft else ""
        return f"""
            <meta charset="utf-8"><title>Upload Assignment: Fixture homework</title>
            <form id="uploadAssignmentFormId" method="post" enctype="multipart/form-data"
                  action="{UPLOAD_PATH}?mode=view">
                <input type="hidden" name="course_id" value="{COURSE}">
                <input type="hidden" name="content_id" value="{self.content_id}">
                <input type="hidden" id="attempt_id" name="attempt_id" value="{attempt}">
                <input type="file" id="newFile_chooseLocalFile" name="uploadedPDF">
                <table><tbody id="newFile_table_body"></tbody></table>
                <input type="submit" value="Submit">
            </form>
            <script>
                document.querySelector("input[type=file]").onchange = event => {{
                    const cell = document.querySelector("#newFile_table_body")
                                         .insertRow().insertCell();
                    cell.textContent = event.target.files[0].name;
                }};
            </script>
        """

    def get(self, url):
        path = urlsplit(url).path
        if path == UPLOAD_PATH:
            return Response(200, {"content-type": "text/html; charset=utf-8"}, self.page().encode())
        if path == "/webapps/blackboard/content/listContent.jsp":
            href = f"{UPLOAD_PATH}?content_id={ASSIGNMENT}&course_id={COURSE}&group_id=&mode=view"
            html = (
                f'<li id="contentListItem:{ASSIGNMENT}"><h3>'
                f'<a href="{escape(href)}">Homework</a></h3></li>'
            )
            return Response(200, {"content-type": "text/html"}, html.encode())
        if path == API_PREFIX + "/users/me/courses":
            data = {"results": [{"courseId": COURSE, "userId": "_55_1"}]}
        elif path == API_PREFIX + f"/courses/{COURSE}":
            data = {"id": COURSE, "name": "Fixture course", "termId": "_90_1"}
        elif path == API_PREFIX + f"/courses/{COURSE}/contents":
            data = {
                "results": [
                    {
                        "id": ASSIGNMENT,
                        "parentId": PARENT,
                        "title": "Fixture homework",
                        "contentHandler": {"id": "resource/x-bb-assignment"},
                    }
                ]
            }
        else:
            return Response(404, {"content-type": "text/html"}, b"")
        return Response(200, {"content-type": "application/json"}, json.dumps(data).encode())

    def post(self, path, content_type, body):
        if path != UPLOAD_PATH:
            self.redirected_posts += 1
            return Response(404, {"content-type": "text/html"}, b"")
        mime = b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
        message = BytesParser(policy=policy.default).parsebytes(mime)
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in message.iter_parts()
        }
        file_part = parts["uploadedPDF"]
        self.uploads.append(
            (
                file_part.get_filename(),
                file_part.get_payload(decode=True),
                parts["course_id"].get_content(),
                parts["content_id"].get_content(),
            )
        )
        if self.redirect:
            return Response(307, {"location": "/unexpected-upload"}, b"")
        return Response(200, {"content-type": "text/html; charset=utf-8"}, self.page().encode())

    def start(self, directory: Path):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def respond(self, response):
                self.send_response(response.status)
                for key, value in response.headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(response.body)))
                self.end_headers()
                self.wfile.write(response.body)

            def do_GET(self):
                self.respond(fixture.get(self.path))

            def do_POST(self):
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                self.respond(
                    fixture.post(urlsplit(self.path).path, self.headers["Content-Type"], payload)
                )

            def log_message(self, *args):
                pass

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        cert_path, key_path = directory / "fixture.pem", directory / "fixture-key.pem"
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert_path, key_path)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread


class SubmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory(prefix="blackboard-submit-test-")
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "测试 HW6.pdf"
        self.file.write_bytes(FILE_BYTES)
        self.fixture = BlackboardFixture()
        server, thread = self.fixture.start(Path(directory.name))
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.settings = Settings(
            base_url=f"https://127.0.0.1:{server.server_port}",
            enable_submissions=True,
            min_interval_seconds=0,
            timeout_seconds=4,
        )
        driver = await async_playwright().start()
        self.addAsyncCleanup(driver.stop)
        browser = await driver.chromium.launch()
        self.addAsyncCleanup(browser.close)

        @asynccontextmanager
        async def fixture_session(settings, *, block_service_workers=False):
            self.assertTrue(block_service_workers)
            context = await browser.new_context(ignore_https_errors=True, service_workers="block")
            try:
                yield context
            finally:
                await context.close()

        browser_patch = patch("blackboard_mcp.submission.browser_session", fixture_session)
        browser_patch.start()
        self.addCleanup(browser_patch.stop)

    async def preview(self, client):
        result = await client.call_tool(
            "prepare_assignment_submission",
            {"course_id": COURSE, "content_id": ASSIGNMENT, "file_path": str(self.file)},
        )
        return result.structured_content

    async def confirm(self, client, token):
        result = await client.call_tool(
            "submit_assignment", {"confirmation_token": token, "confirmed": True}
        )
        return result.structured_content

    async def test_preview_and_one_confirmed_post(self):
        async with Client(create_server(self.settings)) as client:
            prepared = await self.preview(client)
            self.assertEqual(prepared["state"], "ok", prepared)
            self.assertEqual(prepared["data"]["file_name"], self.file.name)
            token = prepared["data"]["confirmation_token"]
            self.assertEqual(self.fixture.uploads, [])
            refused = await client.call_tool(
                "submit_assignment",
                {
                    "confirmation_token": token,
                    "confirmed": False,
                },
                raise_on_error=False,
            )
            self.assertTrue(refused.is_error)
            self.assertEqual(self.fixture.uploads, [])
            result = await self.confirm(client, token)
            self.assertEqual(result["state"], "ok", result)
            self.assertEqual(result["data"]["status"], "submitted")
            self.assertEqual(
                self.fixture.uploads, [(self.file.name, FILE_BYTES, COURSE, ASSIGNMENT)]
            )
            self.assertEqual((await self.confirm(client, token))["state"], "invalid_confirmation")
            self.assertEqual((await self.preview(client))["state"], "already_submitted")

    async def test_changed_file_cannot_use_preview(self):
        async with Client(create_server(self.settings)) as client:
            token = (await self.preview(client))["data"]["confirmation_token"]
            self.file.write_bytes(FILE_BYTES + b"modified")
            self.assertEqual((await self.confirm(client, token))["state"], "file_changed")
            self.assertEqual(self.fixture.uploads, [])

    async def test_missing_history_reports_uncertain_upload(self):
        self.fixture.show_receipt = False
        async with Client(create_server(self.settings)) as client:
            token = (await self.preview(client))["data"]["confirmation_token"]
            self.assertEqual((await self.confirm(client, token))["state"], "submission_unconfirmed")
            self.assertEqual((await self.confirm(client, token))["state"], "invalid_confirmation")
            self.assertEqual(len(self.fixture.uploads), 1)

    async def test_upload_redirect_does_not_replay_the_pdf(self):
        self.fixture.redirect = True
        self.fixture.show_receipt = False
        async with Client(create_server(self.settings)) as client:
            token = (await self.preview(client))["data"]["confirmation_token"]
            self.assertEqual((await self.confirm(client, token))["state"], "submission_unconfirmed")
        self.assertEqual(len(self.fixture.uploads), 1)
        self.assertEqual(self.fixture.redirected_posts, 0)

    async def test_draft_and_target_mismatch_cannot_submit(self):
        self.fixture.draft = True
        async with Client(create_server(self.settings)) as client:
            self.assertEqual((await self.preview(client))["state"], "existing_attempt")
            self.fixture.draft = False
            self.fixture.content_id = "_5555_1"
            self.assertEqual((await self.preview(client))["state"], "target_mismatch")
        self.assertEqual(self.fixture.uploads, [])


class SubmissionConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_available_only_when_opted_into_stdio(self):
        example = Path(__file__).resolve().parents[1] / "config.example.toml"
        settings = load_settings(example)
        self.assertFalse(settings.enable_submissions)
        enabled = replace(settings, enable_submissions=True)
        cases = [
            (settings, None, 14),
            (enabled, None, 16),
            (enabled, StaticTokenVerifier(tokens={"fixture": {"client_id": "test"}}), 14),
        ]
        for config, auth, expected in cases:
            async with Client(create_server(config, auth=auth)) as client:
                self.assertEqual(len(await client.list_tools()), expected)
