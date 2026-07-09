"""
Browser automation of Epidemic Sound *Studio* (the logged-in end-user tool).

This drives the real web UI with Playwright using a persisted login session,
uploads a video, waits for the soundtrack draft, and downloads the finished
video. There is NO official API here — read the caveats in the README about
Terms of Service and licensing before using this.

Design:
  * StudioSession - owns one persistent browser context (your logged-in
    profile) and exposes `soundtrack(video) -> downloaded file`.
  * StudioWorker  - an asyncio queue + single worker. One account means one
    session, so jobs are processed one at a time.

The CSS/role selectors for Studio's internal app are NOT public and change over
time. The ones below are best guesses marked `# TODO`. Capture the real ones in
five minutes with:

    playwright codegen https://www.epidemicsound.com/studio/

and paste them into the SELECTORS dict.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import shutil
from typing import Optional, Protocol

log = logging.getLogger("studio")

STUDIO_URL = os.environ.get(
    "ES_STUDIO_URL",
    "https://www.epidemicsound.com/studio/sample-starter?view=new-video",
)
PROFILE_DIR = os.environ.get("ES_PROFILE_DIR", os.path.abspath("./es_profile"))

SELECTORS = {
    "logged_out_marker": "/login",
    "upload_button": "Upload video",
    "create_soundtrack_button": "Create soundtrack",
    "project_url_pattern": re.compile(r"/studio/[0-9a-f-]{36}"),
    "export_button": "Export",
    "download_button": "Download",
}


class StudioError(RuntimeError):
    pass


class AbstractSession(Protocol):
    """Lets us swap a fake session in tests."""
    async def start(self) -> None: ...
    async def ensure_logged_in(self) -> None: ...
    async def soundtrack(self, video_path: str, out_path: str, timeout_ms: int,
                         description: Optional[str] = None) -> str: ...
    async def close(self) -> None: ...


class StudioSession:
    def __init__(self, headless: bool = True, profile_dir: str = PROFILE_DIR):
        self.headless = headless
        self.profile_dir = profile_dir
        self._pw = None
        self.ctx = None
        self.page = None

    async def start(self) -> None:
        from playwright.async_api import async_playwright
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw = await async_playwright().start()
        # Persistent context => cookies/login survive restarts. Reuse the same
        # profile_dir that login.py wrote to.
        self.ctx = await self._pw.chromium.launch_persistent_context(
            self.profile_dir,
            headless=self.headless,
            accept_downloads=True,
            viewport={"width": 1440, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        log.info("Studio browser context started (headless=%s)", self.headless)

    async def ensure_logged_in(self) -> None:
        from playwright.async_api import TimeoutError as PWTimeout
        try:
            await self.page.goto(STUDIO_URL, wait_until="networkidle", timeout=60000)
        except PWTimeout as e:
            raise StudioError(f"Couldn't open Studio: {e}")
        if SELECTORS["logged_out_marker"] in self.page.url:
            raise StudioError("Not logged in. Run `python login.py` once to sign in.")
        log.info("Studio session is logged in (url=%s)", self.page.url)

    async def soundtrack(self, video_path: str, out_path: str,
                         timeout_ms: int = 300_000,
                         description: Optional[str] = None) -> str:
        from playwright.async_api import TimeoutError as PWTimeout
        page = self.page

        await page.goto(STUDIO_URL, wait_until="networkidle", timeout=90000)
        if SELECTORS["logged_out_marker"] in page.url:
            raise StudioError("Session expired — re-run login.py.")

        # Debug: save a screenshot so we can inspect the rendered page if the
        # upload button is missing. Retrieve with:
        #   docker cp epidemicsound-bot-1:/tmp/studio_nav.png .
        try:
            await page.screenshot(path="/tmp/studio_nav.png", full_page=True)
        except Exception:
            pass

        # --- upload ---------------------------------------------------------
        # Try set_input_files directly first (most reliable in headless mode);
        # fall back to file-chooser via button click if no input is present.
        file_input = page.locator('input[type="file"]').first
        if await file_input.count() > 0:
            await file_input.set_input_files(video_path)
        else:
            upload_btn = page.get_by_role("button", name=SELECTORS["upload_button"], exact=True)
            try:
                await upload_btn.wait_for(state="visible", timeout=30000)
            except PWTimeout:
                raise StudioError(
                    "Upload button not found — the Studio UI may have changed. "
                    "Re-run `playwright codegen https://www.epidemicsound.com/studio/` "
                    "and update SELECTORS['upload_button']."
                )
            async with page.expect_file_chooser(timeout=30000) as fc:
                await upload_btn.click()
            await (await fc.value).set_files(video_path)
        log.info("Uploaded %s", os.path.basename(video_path))

        # --- optional description -------------------------------------------
        if description:
            desc_field = page.get_by_placeholder(re.compile(r"describe.*project", re.I))
            try:
                if await desc_field.count() > 0:
                    await desc_field.fill(description, timeout=5000)
                    log.info("Filled description (%d chars)", len(description))
            except Exception:
                log.warning("Could not fill description field — continuing.")

        # --- kick off generation --------------------------------------------
        await page.get_by_role("button", name=SELECTORS["create_soundtrack_button"]).click()

        # --- wait for project page (URL changes to /studio/<uuid>) ----------
        try:
            await page.wait_for_url(SELECTORS["project_url_pattern"], timeout=30000)
        except PWTimeout:
            raise StudioError("Studio did not navigate to a project page after upload.")

        # --- wait for Export button (signals processing is done) ------------
        export_btn = page.get_by_role("button", name=SELECTORS["export_button"])
        try:
            await export_btn.wait_for(state="visible", timeout=timeout_ms)
        except PWTimeout:
            raise StudioError("Timed out waiting for Studio to finish the draft.")
        log.info("Soundtrack ready, downloading…")

        # --- Export → modal → Download --------------------------------------
        await export_btn.click()
        download_btn = page.get_by_role("button", name=SELECTORS["download_button"], exact=True)
        try:
            await download_btn.wait_for(state="visible", timeout=10000)
        except PWTimeout:
            raise StudioError("Download modal did not appear after clicking Export.")

        async with page.expect_download(timeout=180_000) as dl_info:
            await download_btn.click()
        download = await dl_info.value
        await download.save_as(out_path)
        log.info("Saved soundtracked video -> %s", out_path)
        return out_path

    async def close(self) -> None:
        try:
            if self.ctx:
                await self.ctx.close()
            if self._pw:
                await self._pw.stop()
        except Exception:  # pragma: no cover
            pass


# --------------------------------------------------------------------------- #
# Queue worker
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Job:
    chat_id: int
    video_path: str
    out_path: str
    status_chat_id: Optional[int] = None
    status_message_id: Optional[int] = None
    description: Optional[str] = None


class StudioWorker:
    """Serializes jobs through a single browser session."""

    def __init__(self, bot, session: AbstractSession, job_timeout_ms: int = 300_000):
        self.bot = bot
        self.session = session
        self.queue: "asyncio.Queue[Job]" = asyncio.Queue()
        self.job_timeout_ms = job_timeout_ms
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        await self.session.start()
        await self.session.ensure_logged_in()
        self._task = asyncio.create_task(self._run(), name="studio-worker")

    async def submit(self, job: Job) -> int:
        await self.queue.put(job)
        return self.queue.qsize()

    async def _set_status(self, job: Job, text: str) -> None:
        if job.status_chat_id and job.status_message_id:
            try:
                await self.bot.edit_message_text(
                    chat_id=job.status_chat_id,
                    message_id=job.status_message_id, text=text)
            except Exception:  # message unchanged / deleted
                pass

    async def _run(self) -> None:
        while True:
            job = await self.queue.get()
            try:
                await self._set_status(job, "🎬 Soundtracking in Epidemic Studio… (up to a few minutes)")
                await self.session.soundtrack(
                    job.video_path, job.out_path,
                    timeout_ms=self.job_timeout_ms,
                    description=job.description,
                )
                with open(job.out_path, "rb") as fh:
                    await self.bot.send_video(
                        chat_id=job.chat_id, video=fh,
                        caption="✅ Soundtracked by Epidemic Studio",
                        supports_streaming=True)
                await self._set_status(job, "✅ Done.")
            except Exception as e:  # noqa: BLE001 - surface everything to the user
                log.exception("Studio job failed")
                await self.bot.send_message(chat_id=job.chat_id, text=f"❌ {e}")
                await self._set_status(job, "❌ Failed.")
            finally:
                shutil.rmtree(os.path.dirname(job.video_path), ignore_errors=True)
                self.queue.task_done()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self.session.close()
