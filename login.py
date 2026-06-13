"""
One-time login. Opens a real (headful) browser using the SAME profile dir the
worker uses, so you can sign in manually — handling email/password, 2FA, and
any CAPTCHA yourself. After you've logged in and can see Studio, press Enter
here; the cookies persist in the profile dir and the headless worker reuses them.

    python login.py

Re-run it whenever the session expires.
"""

import asyncio
import os

from playwright.async_api import async_playwright

STUDIO_URL = os.environ.get("ES_STUDIO_URL", "https://www.epidemicsound.com/studio/")
PROFILE_DIR = os.environ.get("ES_PROFILE_DIR", os.path.abspath("./es_profile"))


async def main() -> None:
    os.makedirs(PROFILE_DIR, exist_ok=True)
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            PROFILE_DIR, headless=False, accept_downloads=True,
            viewport={"width": 1440, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(STUDIO_URL)
        print("\n>>> Sign in to Epidemic Sound in the browser window.")
        print(">>> When you can see the Studio page, come back here and press Enter.\n")
        # Block on a background thread so we don't freeze the event loop.
        await asyncio.get_event_loop().run_in_executor(None, input)
        await ctx.close()
        print(f"Saved session to: {PROFILE_DIR}")


if __name__ == "__main__":
    asyncio.run(main())
