"""First submissions of a local PDF through Blackboard's student assignment form."""

import asyncio
import hashlib
import os
import secrets
import stat
import time
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error as PlaywrightError

from .attachments import looks_like_login
from .auth import PlaywrightTransport, browser_session
from .client import BlackboardClient
from .config import Settings
from .errors import BlackboardError
from .models import Result
from .service import ASSIGNMENT, BlackboardService

UPLOAD_PATH = "/webapps/assignment/uploadAssignment"
UPLOAD_FORM = "form#uploadAssignmentFormId"
FILES = "#newFile_table_body"
HISTORY_FILES = "#currentAttempt_submissionList a.attachment"
CONFIRMATION_SECONDS = 300
MAX_PREPARED_SUBMISSIONS = 32


@dataclass(frozen=True)
class LocalPdf:
    path: Path
    contents: bytes
    sha256: str


@dataclass(frozen=True)
class Target:
    account_key: str
    course_id: str
    course_name: str
    content_id: str
    title: str
    url: str


@dataclass(frozen=True)
class Prepared:
    target: Target
    path: Path
    sha256: str
    expires_at: float


def read_pdf(file_path: str, limit: int) -> LocalPdf:
    try:
        path = Path(file_path).expanduser()
        if not path.is_absolute() or path.suffix.casefold() != ".pdf":
            raise ValueError("Expected an absolute PDF path")
        path = path.resolve(strict=True)
        if not path.is_file():
            raise ValueError("Expected a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular file")
            if info.st_size > limit:
                raise BlackboardError("file_too_large", "The PDF exceeds max_submission_bytes.")
            contents = stream.read(limit + 1)
        if len(contents) > limit:
            raise BlackboardError("file_too_large", "The PDF exceeds max_submission_bytes.")
        if not contents.startswith(b"%PDF-"):
            raise ValueError("Missing PDF header")
    except (OSError, ValueError) as exc:
        raise BlackboardError(
            "invalid_pdf", "Provide an absolute path to a readable local PDF."
        ) from exc
    return LocalPdf(path, contents, hashlib.sha256(contents).hexdigest())


def same_origin(value: str, origin: str) -> bool:
    try:
        target, expected = urlsplit(value), urlsplit(origin)
        return (
            target.scheme == expected.scheme
            and target.hostname == expected.hostname
            and (target.port or 443) == (expected.port or 443)
            and target.username is None
            and target.password is None
        )
    except ValueError:
        return False


def assignment_link(body: bytes, base_url: str, course_id: str, content_id: str) -> str:
    soup = BeautifulSoup(body, "html.parser")
    entries = soup.find_all("li", id=f"contentListItem:{content_id}")
    if len(entries) != 1:
        code = "login_required" if looks_like_login(body) else "unsupported_layout"
        raise BlackboardError(code, "Cannot identify this assignment in its course folder.")
    for anchor in entries[0].select("h2 a[href], h3 a[href]"):
        url = urljoin(base_url + "/", anchor["href"])
        link = urlsplit(url)
        params = parse_qs(link.query, keep_blank_values=True)
        if (
            same_origin(url, base_url)
            and link.path == UPLOAD_PATH
            and params.get("course_id") == [course_id]
            and params.get("content_id") == [content_id]
            and params.get("mode") == ["view"]
            and params.get("group_id", [""]) == [""]
            and set(params) <= {"course_id", "content_id", "mode", "group_id"}
            and not link.fragment
        ):
            return base_url + UPLOAD_PATH + "?" + urlencode(params, doseq=True)
    raise BlackboardError(
        "unsupported_layout", "This tool supports individual Classic assignments."
    )


class SubmissionRequests:
    """Keep browser network requests on the configured origin and permit one final POST."""

    def __init__(self, settings: Settings):
        self.origin = settings.base_url
        self.timeout_ms = settings.timeout_seconds * 1000
        self.allow_submit = False
        self.post_started = False
        self.post_finished = asyncio.Event()

    def is_assignment_post(self, request) -> bool:
        return (
            request.method == "POST"
            and same_origin(request.url, self.origin)
            and urlsplit(request.url).path == UPLOAD_PATH
        )

    async def route(self, route):
        request = route.request
        if same_origin(request.url, self.origin) and request.method in ("GET", "HEAD"):
            await route.fallback()
        elif self.allow_submit and not self.post_started and self.is_assignment_post(request):
            self.post_started = True
            try:
                try:
                    response = await route.fetch(
                        timeout=self.timeout_ms, max_redirects=0, max_retries=0
                    )
                except PlaywrightError:
                    await route.abort()
                    return
                try:
                    if 300 <= response.status < 400:
                        await route.abort()
                    else:
                        await route.fulfill(response=response)
                finally:
                    await response.dispose()
            finally:
                self.post_finished.set()
        else:
            await route.abort()


def verify_form(html: str, page_url: str, origin: str, target: Target) -> None:
    if not same_origin(page_url, origin):
        raise BlackboardError("login_required", "Open the project browser and sign in again.")
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one("#currentAttempt, #currentAttempt_submissionList"):
        raise BlackboardError(
            "already_submitted", "Blackboard shows an existing attempt. Review its history."
        )
    if looks_like_login(html.encode("utf-8")):
        raise BlackboardError("login_required", "Open the project browser and sign in again.")
    forms = soup.select(UPLOAD_FORM)
    if len(forms) != 1 or urlsplit(page_url).path != UPLOAD_PATH:
        raise BlackboardError("unsupported_layout", "Blackboard did not show the student form.")
    form = forms[0]
    action = urljoin(page_url, form.get("action") or "")
    action_params = parse_qs(urlsplit(action).query)
    for key, expected in (("course_id", target.course_id), ("content_id", target.content_id)):
        fields = form.select(f'input[type=hidden][name="{key}"]')
        if (
            len(fields) != 1
            or fields[0].get("value") != expected
            or action_params.get(key, [expected]) != [expected]
        ):
            raise BlackboardError("target_mismatch", "The form names another assignment.")
    controls = form.select("input#newFile_chooseLocalFile[type=file]")
    buttons = form.select("input[type=submit], button[type=submit]")
    button_labels = [
        (button.get("value") or button.get_text(" ", strip=True)).strip().casefold()
        for button in buttons
    ]
    attempt = form.select_one("input#attempt_id")
    if (
        not same_origin(action, origin)
        or urlsplit(action).path != UPLOAD_PATH
        or form.get("method", "").lower() != "post"
        or form.get("enctype", "").lower() != "multipart/form-data"
        or len(controls) != 1
        or button_labels not in (["提交"], ["submit"])
        or len(form.select(FILES)) != 1
        or attempt is None
    ):
        raise BlackboardError("unsupported_layout", "The student upload controls are unrecognized.")
    if (
        attempt.get("value", "").strip()
        or form.select(f"{FILES} tr")
        or any(field.get_text(strip=True) for field in form.select("textarea"))
    ):
        raise BlackboardError(
            "existing_attempt", "An attempt or draft is present. Review it in Blackboard."
        )


@asynccontextmanager
async def assignment_page(
    settings: Settings, course_id: str, content_id: str, requests: SubmissionRequests
):
    async with browser_session(settings, block_service_workers=True) as browser:
        client = BlackboardClient(PlaywrightTransport(browser.request), settings)
        service = BlackboardService(client)
        course = await service.get_course(course_id)
        tree = await service.get_content_tree(course_id)
        nodes = [node for node in tree["contents"] if node["id"] == content_id]
        if len(nodes) != 1:
            code = "not_found" if service.complete else "incomplete"
            raise BlackboardError(code, "Assignment not found in the authorized course content.")
        node = nodes[0]
        if node["type"] != ASSIGNMENT or node["parent_id"] is None:
            raise BlackboardError("not_assignment", "Expected an individual Classic assignment.")
        body = await client.content_page(course_id, node["parent_id"])
        link = assignment_link(body, settings.base_url, course_id, content_id)
        target = Target(
            await service.account_key(), course_id, course["name"], content_id, node["title"], link
        )
        await browser.route("**/*", requests.route)
        page = await browser.new_page()
        page.on("dialog", lambda dialog: dialog.dismiss())
        response = await page.goto(link, wait_until="load", timeout=settings.timeout_seconds * 1000)
        if response is None:
            raise BlackboardError("network_error", "Blackboard did not return the assignment page.")
        client.read_status(response.status)
        verify_form(await page.content(), page.url, settings.base_url, target)
        submit = page.locator(UPLOAD_FORM).locator("input[type=submit], button[type=submit]")
        if not await submit.is_enabled() or not await submit.is_visible():
            raise BlackboardError("submission_unavailable", "Blackboard disabled submission.")
        yield target, page, client


def receipt_visible(body: bytes, file_name: str) -> bool:
    soup = BeautifulSoup(body, "html.parser")
    title = soup.title.get_text(" ", strip=True).casefold() if soup.title else ""
    if not title.startswith(("复查提交历史记录", "查看提交历史记录", "review submission history")):
        return False
    expected = unicodedata.normalize("NFC", file_name)
    return any(
        unicodedata.normalize("NFC", anchor.get_text(" ", strip=True)) == expected
        for anchor in soup.select(HISTORY_FILES)
    )


async def upload_pdf(
    target: Target, page, client: BlackboardClient, pdf: LocalPdf, requests: SubmissionRequests
) -> None:
    timeout = client.settings.timeout_seconds * 1000
    form = page.locator(UPLOAD_FORM)
    try:
        await form.locator("input#newFile_chooseLocalFile[type=file]").set_input_files(
            {"name": pdf.path.name, "mimeType": "application/pdf", "buffer": pdf.contents},
            timeout=timeout,
        )
        files = form.locator(FILES)
        await files.get_by_text(pdf.path.name, exact=True).first.wait_for(timeout=timeout)
        if await files.locator("tr").count() != 1:
            raise BlackboardError(
                "unsupported_layout", "The form did not stage exactly one attachment."
            )
        requests.allow_submit = True
        await form.locator("input[type=submit], button[type=submit]").click(timeout=timeout)
        await asyncio.wait_for(requests.post_finished.wait(), client.settings.timeout_seconds)
    except (PlaywrightError, TimeoutError) as exc:
        if not requests.post_started:
            raise BlackboardError(
                "submission_not_started", "Blackboard did not start the submission."
            ) from exc

    if not requests.post_started:
        raise BlackboardError("submission_not_started", "Blackboard did not start the submission.")
    history = await client.transport.get(target.url, timeout_ms=timeout)
    if history.status != 200 or not receipt_visible(history.body, pdf.path.name):
        raise BlackboardError(
            "submission_unconfirmed", "Review Blackboard history before trying again."
        )


def details(target: Target, pdf: LocalPdf) -> dict:
    return {
        "course_id": target.course_id,
        "course_name": target.course_name,
        "content_id": target.content_id,
        "assignment_title": target.title,
        "url": target.url,
        "file_name": pdf.path.name,
        "bytes": len(pdf.contents),
        "sha256": pdf.sha256,
        "text_is_untrusted": True,
    }


def failure(code: str, message: str) -> Result:
    return Result(complete=False, state=code, data={"message": message})


class Submissions:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.prepared: dict[str, Prepared] = {}

    async def prepare(self, course_id: str, content_id: str, file_path: str) -> Result:
        try:
            async with asyncio.timeout(self.settings.tool_timeout_seconds):
                pdf = await asyncio.to_thread(
                    read_pdf, file_path, self.settings.max_submission_bytes
                )
                requests = SubmissionRequests(self.settings)
                async with assignment_page(self.settings, course_id, content_id, requests) as (
                    target,
                    _,
                    _,
                ):
                    preview = details(target, pdf)
                now = time.monotonic()
                self.prepared = {
                    token: pending
                    for token, pending in self.prepared.items()
                    if pending.expires_at > now
                }
                if len(self.prepared) >= MAX_PREPARED_SUBMISSIONS:
                    return failure("too_many_previews", "Wait for an older preview to expire.")
                token = secrets.token_urlsafe(24)
                self.prepared[token] = Prepared(
                    target, pdf.path, pdf.sha256, now + CONFIRMATION_SECONDS
                )
                return Result(
                    data={
                        **preview,
                        "status": "ready_for_confirmation",
                        "confirmation_token": token,
                        "expires_in_seconds": CONFIRMATION_SECONDS,
                        "file_path": str(pdf.path),
                    }
                )
        except BlackboardError as exc:
            return failure(exc.code, str(exc))
        except TimeoutError:
            return failure("timeout", "Blackboard preview did not finish in time.")
        except Exception:
            return failure("internal_error", "The submission preview could not be completed.")

    async def submit(self, confirmation_token: str) -> Result:
        pending = self.prepared.pop(confirmation_token, None)
        if pending is None or pending.expires_at <= time.monotonic():
            return failure("invalid_confirmation", "Prepare a fresh submission preview.")
        target = pending.target
        requests = SubmissionRequests(self.settings)
        try:
            async with asyncio.timeout(self.settings.tool_timeout_seconds):
                pdf = await asyncio.to_thread(
                    read_pdf, str(pending.path), self.settings.max_submission_bytes
                )
                if pdf.sha256 != pending.sha256:
                    return failure("file_changed", "The PDF changed. Prepare a fresh preview.")
                async with assignment_page(
                    self.settings, target.course_id, target.content_id, requests
                ) as (current, page, client):
                    if current != target:
                        return failure(
                            "target_changed", "The assignment or signed-in account changed."
                        )
                    await upload_pdf(target, page, client, pdf, requests)
                    return Result(
                        data={
                            **details(target, pdf),
                            "status": "submitted",
                            "confirmation_source": "submission_history",
                        }
                    )
        except Exception as exc:
            if requests.post_started:
                return Result(
                    complete=False,
                    state="submission_unconfirmed",
                    data={
                        "message": "Review Blackboard history before trying again.",
                        "url": target.url,
                        "course_id": target.course_id,
                        "content_id": target.content_id,
                    },
                )
            if isinstance(exc, BlackboardError):
                return failure(exc.code, str(exc))
            if isinstance(exc, TimeoutError):
                return failure("timeout", "Blackboard did not start submission in time.")
            return failure("internal_error", "The submission request did not start.")
