import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright, Page


class TradovateBot:
    def __init__(self, profile_dir: str = "profile", headless: bool = False, base_url: str = "https://trader.tradovate.com/"):
        self.profile_dir = str(Path(profile_dir))
        self.headless = headless
        self.base_url = base_url
        self.playwright = None
        self.context = None
        self.page: Optional[Page] = None
        self._lock = asyncio.Lock()

    async def start(self):
        self.playwright = await async_playwright().__aenter__()
        # launch a persistent context so the user can log in once in the opened browser
        self.context = await self.playwright.chromium.launch_persistent_context(self.profile_dir, headless=self.headless)
        # ensure we have a page to operate on
        pages = self.context.pages
        if pages:
            self.page = pages[0]
        else:
            self.page = await self.context.new_page()
        await self.page.goto(self.base_url)

        # Try to dismiss or click any immediate modal like 'Access Simulation'
        try:
            clicked = await self._click_by_text("Access Simulation")
            if clicked:
                logging.info("Clicked 'Access Simulation' button on startup")
        except Exception as e:
            logging.debug("No 'Access Simulation' button found on startup: %s", e)

        # If environment credentials are present, try automated login
        user = os.environ.get("TRADOVATE_USER")
        pwd = os.environ.get("TRADOVATE_PASS")
        if user and pwd:
            logging.info("Found TRADOVATE_USER/TRADOVATE_PASS in environment; attempting automated login")
            try:
                await self.try_login(user, pwd)
            except Exception:
                logging.exception("Automated login attempt failed")

    async def try_login(self, username: str, password: str) -> bool:
        if not self.page:
            return False
        # navigate to base URL (login may be on same page)
        await self.page.goto(self.base_url)
        await asyncio.sleep(1)
        # Attempt to find common username/email input
        user_selectors = [
            "input[type=\'email\']",
            "input[name*='email']",
            "input[name*='username']",
            "input[placeholder*='Email']",
            "input[placeholder*='Username']",
            "input[type='text']",
        ]
        pass_selectors = [
            "input[type='password']",
            "input[name*='password']",
            "input[placeholder*='Password']",
        ]

        filled_user = False
        for s in user_selectors:
            try:
                count = await self.page.locator(s).count()
                if count:
                    await self.page.locator(s).first.fill(username, timeout=3000)
                    filled_user = True
                    break
            except Exception:
                continue

        filled_pass = False
        for s in pass_selectors:
            try:
                count = await self.page.locator(s).count()
                if count:
                    await self.page.locator(s).first.fill(password, timeout=3000)
                    filled_pass = True
                    break
            except Exception:
                continue

        if not (filled_user and filled_pass):
            logging.info("Could not find login fields automatically; skipping auto-login")
            return False

        # Try to click common submit buttons
        try:
            btn = self.page.get_by_role("button", name=re.compile("log ?in|sign ?in|submit", re.I))
            await btn.first.click(timeout=5000)
        except Exception:
            try:
                btn2 = self.page.locator("text=/log in|sign in|submit/i")
                await btn2.first.click(timeout=5000)
            except Exception:
                logging.info("Could not find login button to click")

        # Wait briefly for login to complete
        try:
            await self.page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

        logging.info("Automated login flow finished; verify browser session is logged in")
        # After login attempt, click Access Simulation if it appears
        try:
            clicked = await self._click_by_text("Access Simulation")
            if clicked:
                logging.info("Clicked 'Access Simulation' after login")
        except Exception:
            logging.debug("No 'Access Simulation' button found after login")

        return True

    async def _click_by_text(self, text: str) -> bool:
        async with self._lock:
            try:
                # Try role-based button lookup first (more robust)
                locator = self.page.get_by_role("button", name=re.compile(text, re.I))
                await locator.first.click(timeout=5000)
                return True
            except Exception:
                logging.debug("Role-based click failed, trying text locator")
            try:
                locator = self.page.locator(f"text=/{text}/i")
                await locator.first.click(timeout=5000)
                return True
            except Exception as e:
                logging.exception("Failed to click button '%s'", text)
                return False

    async def click_buy(self) -> bool:
        return await self._click_by_text("Buy")

    async def click_sell(self) -> bool:
        return await self._click_by_text("Sell")

    async def click_close_all(self) -> bool:
        # Try known labels for the close-all / exit buttons
        for label in ("Exit at Mkt", "Exit at MKT", "Close All", "Exit", "Close all"):
            ok = await self._click_by_text(label)
            if ok:
                return True
        return False

    async def get_bid_ask(self) -> tuple[Optional[float], Optional[float]]:
        """Extract bid and ask values from Tradovate UI text."""
        if not self.page:
            return None, None
        try:
            result = await self.page.evaluate("""
                () => {
                    const text = document.body.innerText;
                    const bidMatch = text.match(/BID\\s*([0-9]+\\.[0-9]+)/i);
                    const askMatch = text.match(/ASK\\s*([0-9]+\\.[0-9]+)/i);
                    return {
                        bid: bidMatch ? bidMatch[1] : null,
                        ask: askMatch ? askMatch[1] : null,
                    };
                }
            """)
            if result:
                bid = float(result.get("bid")) if result.get("bid") else None
                ask = float(result.get("ask")) if result.get("ask") else None
                return bid, ask
        except Exception as e:
            logging.debug("Bid/ask extraction failed: %s", e)
        return None, None

    async def get_current_price(self) -> Optional[float]:
        """Extract current price from Tradovate chart display, preferring bid/ask mid price."""
        if not self.page:
            return None
        try:
            bid, ask = await self.get_bid_ask()
            if bid is not None and ask is not None:
                mid = (bid + ask) / 2.0
                logging.info("Using bid/ask mid price: bid=%.5f ask=%.5f mid=%.5f", bid, ask, mid)
                return mid

            # Fallback to general page search for a numeric price
            try:
                price_text = await self.page.evaluate("""
                    () => {
                        const allText = document.body.innerText;
                        const matches = allText.match(/\\b[0-9]+\\.[0-9]{1,5}\\b/g);
                        if (matches && matches.length > 0) {
                            return matches[matches.length - 1];
                        }
                        return null;
                    }
                """)
                if price_text:
                    price = float(price_text)
                    logging.info("Extracted fallback price via JS: %.5f", price)
                    return price
            except Exception as e:
                logging.debug("JS fallback price extraction failed: %s", e)

            price_selectors = [
                "div[class*='chartValue']",
                "span[class*='lastPrice']",
                "div[class*='price'][class*='current']",
                "[data-testid*='currentPrice']",
                "div:has-text(/^[0-9]+\\.?[0-9]*$/)",
            ]

            for selector in price_selectors:
                try:
                    count = await self.page.locator(selector).count()
                    if count > 0:
                        text = await self.page.locator(selector).first.text_content()
                        if text:
                            price_str = re.sub(r'[^0-9.]', '', text)
                            if price_str and '.' in price_str:
                                price = float(price_str)
                                if 0 < price < 100000:
                                    logging.info("Extracted fallback price from selector '%s': %.5f", selector, price)
                                    return price
                except Exception:
                    continue

            logging.warning("Could not extract current price from page")
            return None
        except Exception as e:
            logging.exception("Error getting current price: %s", e)
            return None


    async def close(self):
        if self.context:
            await self.context.close()
        if self.playwright:
            await self.playwright.__aexit__(None, None, None)


async def main():
    bot = TradovateBot(profile_dir="profile", headless=False)
    await bot.start()
    print("Opened browser; please log into Tradovate in the opened window.")
    # keep running until interrupted
    try:
        while True:
            await asyncio.sleep(3600)
    except KeyboardInterrupt:
        await bot.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
