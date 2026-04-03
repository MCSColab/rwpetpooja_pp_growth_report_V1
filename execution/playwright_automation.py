"""
Petpooja Playwright Fallback Automation.

This module provides a headless browser fallback when the fast `requests`
pipeline fails (e.g., due to expired session cookies).

Architecture:
    1. Launches a headless Firefox instance using Playwright.
    2. Uses a persistent profile directory (`archive/.tmp/playwright_profile`) to retain
       session state across runs.
    3. Navigates to Petpooja. If not authenticated, performs a UI login sequence.
    4. Navigates to the report dashboard, selects the target date, and triggers
       the export.
    5. Extracts the updated session cookies and saves them back to `cookies.json`,
       repairing the fast `requests` pipeline for future runs.
    6. Returns the downloaded CSV file path.
"""

import os
import sys
import json
import asyncio
import datetime
from pathlib import Path
from typing import Optional, Dict, Any, Tuple

from playwright.async_api import async_playwright, Page, BrowserContext
from execution.logger_helper import LoggerHelper
from execution.file_downloader import download_file


class PlaywrightAutomation:
    """
    Playwright-based browser automation for Petpooja.
    """

    def __init__(self, settings_path: str = "settings.json", headless: bool = True):
        self.logger_helper = LoggerHelper()
        self.logger = self.logger_helper.logger

        self.headless = headless
        with open(settings_path, "r", encoding="utf-8") as f:
            self.settings = json.load(f)

        self.username = os.getenv("PETPOOJA_USERNAME")
        self.password = os.getenv("PETPOOJA_PASSWORD")

        self.download_dir = Path(self.settings.get("download_dir", ".tmp/downloads"))
        self.download_dir.mkdir(parents=True, exist_ok=True)

        self.profile_dir = Path(self.settings.get("playwright_profile_dir", ".tmp/playwright_profile"))
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        self.logs_dir = Path("logs")
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    async def run(self, target_date: Optional[datetime.date] = None) -> Optional[Path]:
        """
        Execute the full Playwright fallback pipeline.

        Args:
            target_date: Date to download the report for.

        Returns:
            Path to the downloaded CSV, or None if failed.
        """
        if target_date is None:
            target_date = datetime.date.today() - datetime.timedelta(days=1)

        self.logger.info(f"[FALLBACK] Starting Playwright automation for {target_date}")

        async with async_playwright() as p:
            # Launch persistent Firefox context
            # Firefox is much lighter on RAM (~350MB) compared to Chromium (~600MB+)
            try:
                context = await p.firefox.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=self.headless,
                    args=["--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage"],
                    viewport={"width": 1280, "height": 720},
                    accept_downloads=True
                )
            except Exception as e:
                self.logger.error(f"[FALLBACK] Failed to launch Playwright: {e}")
                return None

            try:
                page = context.pages[0] if context.pages else await context.new_page()

                # 1. Login Flow
                logged_in = await self._ensure_logged_in(page)
                if not logged_in:
                    self.logger.error("[FALLBACK] Failed to authenticate.")
                    await self._capture_error_state(page, target_date)
                    return None

                # 2. Sequential Outlet Loop
                raw_outlet_names = self.settings.get("petpooja_outlet_name", "All Outlets")
                outlet_targets = [o.strip() for o in raw_outlet_names.split(",") if o.strip()]
                
                downloaded_count = 0
                for outlet in outlet_targets:
                    self.logger.info(f"\n[OUTLET-LOOP] Processing Outlet: {outlet}")
                    
                    # Switch Outlet context
                    switched = await self._select_outlet(page, target_outlet=outlet)
                    if not switched:
                        self.logger.warning(f"[OUTLET-LOOP] Could not switch to {outlet}. Skipping.")
                        continue
                    
                    # Trigger and Download Report for this outlet
                    report_url = await self._trigger_and_get_download_link(page, target_date, outlet=outlet)
                    if report_url:
                        # Detect extension from report_url
                        ext = "csv"
                        if "." in report_url:
                            potential_ext = report_url.split(".")[-1].split("?")[0].lower()
                            if potential_ext in ["csv", "xlsx", "xls"]:
                                ext = potential_ext
                        
                        target_path = self.download_dir / f"{target_date}_{outlet.replace(' ', '_')}_report.{ext}"
                        self.logger.info(f"[FALLBACK] Downloading report to {target_path}")
                        success = download_file(report_url, str(target_path))

                        if success and target_path.exists() and target_path.stat().st_size > 0:
                            self.logger.info(f"[OUTLET-LOOP] Successfully triggered and downloaded report for {outlet}")
                            downloaded_count += 1
                            # 5. Clear Report on Petpooja
                            await self._clear_report_for_date(page, target_date)
                        else:
                            self.logger.error(f"[OUTLET-LOOP] File download failed for {outlet}")
                    else:
                        self.logger.error(f"[OUTLET-LOOP] Failed to extract download link for {outlet}")
                
                if downloaded_count > 0:
                    self.logger.info(f"\n[SUCCESS] Completed {downloaded_count}/{len(outlet_targets)} outlets.")
                    return Path(self.download_dir) # Return the directory containing all files
                else:
                    return None

            except Exception as outer_e:
                self.logger.error(f"[FALLBACK] Unhandled exception in Playwright execution: {outer_e}")
                # We attempt to capture the error state if page was instantiated
                if 'page' in locals() and page:
                    await self._capture_error_state(page, target_date)
                return None

            finally:
                await context.close()

    async def _clear_report_for_date(self, page: Page, target_date: datetime.date) -> None:
        """
        Locate the 'Clear' button for the target date in the reports table and click it.
        """
        date_str = target_date.strftime("%Y-%m-%d")
        date_range = f"{date_str} to {date_str}"
        
        self.logger.info(f"[FALLBACK] Attempting to click 'Clear' button for {date_range}")
        
        try:
            # JavaScript to find the row by date and click the clear button
            js_clear_script = f"""
            (() => {{
                const rows = document.querySelectorAll('#reports_data tr');
                for (const row of rows) {{
                    const dateCell = row.querySelector('td:first-child');
                    if (dateCell && dateCell.textContent.trim().includes("{date_range}")) {{
                        const clearBtn = row.querySelector('input.clear_report[value="Clear"]');
                        if (clearBtn) {{
                            clearBtn.click();
                            return true;
                        }}
                    }}
                }}
                return false;
            }})()
            """
            
            # We try for a few seconds as the row might take a moment to appear/update
            clicked = False
            for _ in range(5):
                clicked = await page.evaluate(js_clear_script)
                if clicked:
                    self.logger.info(f"[FALLBACK] Successfully clicked 'Clear' for {date_range}")
                    # Brief wait for any potential alert or UI change
                    await asyncio.sleep(2)
                    break
                await asyncio.sleep(1)
            
            if not clicked:
                self.logger.warning(f"[FALLBACK] Could not find 'Clear' button for {date_range} in the table.")
                
        except Exception as e:
            self.logger.error(f"[FALLBACK] Error while clicking 'Clear' button: {e}")

    async def _capture_error_state(self, page: Page, target_date: datetime.date) -> None:
        """
        Capture a screenshot and the HTML source of the current page for debugging.
        Saves files to the logs directory.
        """
        try:
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            base_name = f"error_{target_date}_{timestamp}"
            
            # 1. Take Screenshot
            screenshot_path = self.logs_dir / f"{base_name}.png"
            await page.screenshot(path=str(screenshot_path), full_page=True)
            self.logger.info(f"[FALLBACK] Error screenshot saved to {screenshot_path}")
            
            # 2. Save HTML Source
            html_content = await page.content()
            html_path = self.logs_dir / f"{base_name}.html"
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html_content)
            self.logger.info(f"[FALLBACK] Error HTML source saved to {html_path}")
        except Exception as e:
            self.logger.error(f"[FALLBACK] Failed to capture error state: {e}")

    async def _select_outlet(self, page: Page, target_outlet: Optional[str] = None) -> bool:
        """
        Interacts with the Petpooja outlet dropdown and selects a specific target outlet.
        If target_outlet is None, it defaults to the first one in the settings list.
        """
        raw_outlet_names = self.settings.get("petpooja_outlet_name", "All Outlets")
        outlet_targets = [o.strip() for o in raw_outlet_names.split(",") if o.strip()]
        
        # If no specific target requested, use the first preferred one
        if not target_outlet:
            target_outlet = outlet_targets[0] if outlet_targets else "All Outlets"
            
        self.logger.info(f"[OUTLET] Switching Target: {target_outlet}")
        
        try:
            current_outlet_sel = "#restaurant_dropdown_pad"
            await page.wait_for_selector(current_outlet_sel, timeout=15000)
            current_outlet_text = (await page.locator(current_outlet_sel).inner_text()).strip()
            
            # Check if current EXACTLY matches the requested target
            if target_outlet.lower().strip() == current_outlet_text.lower().strip():
                self.logger.info(f"[OUTLET] Already on correct outlet: {current_outlet_text}")
                return True
 
            # Open dropdown
            self.logger.info(f"[OUTLET] Opening dropdown to select: {target_outlet}")
            await page.locator(current_outlet_sel).click()
            
            # Wait for popup
            popup_sel = "#restro-select-pop-div"
            await page.wait_for_selector(popup_sel, state="visible", timeout=10000)
            
            # Find the specific outlet link
            # We use a case-insensitive regex match in JS to find the exact target
            outlet_link = page.locator("#restro-select-pop-div a .restro-title-name").filter(has_text=target_outlet).first
            
            if await outlet_link.count() == 0:
                self.logger.warning(f"[OUTLET] Could not find '{target_outlet}' in dropdown.")
                return False

            await outlet_link.click()
            
            self.logger.info("[OUTLET] Waiting for session reload...")
            await page.wait_for_load_state("load", timeout=45000)
            await asyncio.sleep(5)
            
            final_outlet_text = (await page.locator(current_outlet_sel).inner_text()).strip()
            self.logger.info(f"[OUTLET] Selection completed. Current: {final_outlet_text}")
            return True
            
        except Exception as e:
            self.logger.error(f"[OUTLET] Interaction failed: {e}")
            return False

    async def _ensure_logged_in(self, page: Page) -> bool:
        """
        Navigate to Petpooja, perform login if necessary, and ensure outlet is selected.
        """
        base_url = "https://billing.petpooja.com/"
        report_url = self.settings.get("petpooja_url", "https://billing.petpooja.com/custom_reports/view_report/7")
        reports_index_url = "https://billing.petpooja.com/custom_reports/reports/"
        
        self.logger.info(f"[FALLBACK] Verification: Navigating to {base_url}")
        try:
            await page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(5)
        except Exception as e:
            self.logger.warning(f"[FALLBACK] Base URL navigation timed out: {e}. Trying anyway.")

        # Detect login screen or dashboard
        login_input_exists = await page.locator("input#UserEmail, input[name='email']").count() > 0
        self.logger.info(f"[FALLBACK] Page State - URL: {page.url} | Login Visible: {login_input_exists}")
        
        if not login_input_exists and "login" not in page.url.lower():
            self.logger.info("[FALLBACK] Status: Session Active via Persistent Profile.")
        else:
            self.logger.info("[FALLBACK] Status: Login required.")
            if not self.username or not self.password:
                self.logger.error("[FALLBACK] Missing credentials in .env.")
                return False

            try:
                # Fill Username
                email_input = page.locator("input[name*='email'], #UserEmail").first
                await email_input.wait_for(state="visible", timeout=15000)
                await email_input.fill(self.username)
                
                await page.locator("button[type='submit'], button:has-text('Continue')").first.click()
                await asyncio.sleep(2)

                # Fill Password
                password_input = page.locator("input[type='password'], #UserPassword").first
                await password_input.wait_for(state="visible", timeout=10000)
                await password_input.fill(self.password)

                await page.locator("button[type='submit'], button:has-text('Sign In')").first.click()
                
                # Wait for dashboard/landing
                await page.wait_for_url("**/dashboard*", timeout=45000)
                self.logger.info("[FALLBACK] Login successful.")
            except Exception as e:
                self.logger.error(f"[FALLBACK] Login process failed: {e}")
                await self._capture_error_state(page, datetime.date.today())
                return False

        # ----------------------------------------------------
        # OUTLET SELECTION LOGIC
        # ----------------------------------------------------
        # We navigate to the reports index first. This page always has the outlet toggle.
        self.logger.info(f"[FALLBACK] Navigating to Reports Index to sync outlet context: {reports_index_url}")
        try:
            await page.goto(reports_index_url, wait_until="load", timeout=60000)
            await asyncio.sleep(3)
        except Exception as e:
            self.logger.warning(f"[FALLBACK] Reports index navigation timed out: {e}")
        
        # Select the correct outlet
        outlet_success = await self._select_outlet(page)
        if not outlet_success:
            self.logger.warning("[FALLBACK] Outlet selection was not perfect, continuing with current context.")

        # Final Navigation to Target Report
        self.logger.info(f"[FALLBACK] Final hop: Navigating to {report_url}")
        try:
            await page.goto(report_url, wait_until="load", timeout=60000)
            await asyncio.sleep(5)
        except Exception as e:
            self.logger.error(f"[FALLBACK] Final report navigation failed: {e}")
            return False
            
        # Verify arrival
        target_path = report_url.split('?')[0].rstrip('/')
        if target_path not in page.url:
             self.logger.warning(f"[FALLBACK] Did not reach exact target URL. Current: {page.url}")
        else:
             self.logger.info(f"[FALLBACK] Successfully landed on Report Page: {page.url}")

        return True



    async def _trigger_and_get_download_link(self, page: Page, target_date: datetime.date, outlet: str = "Unknown") -> Optional[str]:
        """
        Set date inputs, click export, and extract S3 URL from network or DOM.
        """
        date_str = target_date.strftime("%Y-%m-%d")
        report_url = self.settings.get("petpooja_url", "https://billing.petpooja.com/custom_reports/view_report/7")
        
        if report_url not in page.url:
            self.logger.info(f"[FALLBACK] Navigating to Report Page: {report_url}")
            await page.goto(report_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(3)

        try:
            download_url = None
            
            async def handle_response(response):
                nonlocal download_url
                if response.status != 200 or "billing.petpooja.com" not in response.url:
                    return

                try:
                    content_type = response.headers.get("content-type", "").lower()
                    if "json" in content_type:
                        data = await response.json()
                        if not isinstance(data, dict):
                            return
                        
                        self.logger.info(f"[DEBUG] JSON from {response.url}: {list(data.keys())}")
                        
                        date_range_v1 = f"{target_date.strftime('%Y-%m-%d')} to {target_date.strftime('%Y-%m-%d')}"
                        date_range_v2 = f"{target_date.strftime('%d-%m-%Y')} to {target_date.strftime('%d-%m-%Y')}"
                        
                        # Handle multiple Petpooja JSON structures
                        files = data.get("files", data.get("data", []))
                        if not isinstance(files, list) and isinstance(data.get("file_name"), list):
                            files = data.get("file_name")
                            directories = data.get("directory_path", "")
                        
                        if not isinstance(files, list):
                            return

                        self.logger.info(f"[FALLBACK] JSON Intercepted: {response.url} ({len(files)} items)")

                        for f in files:
                            f_date = str(f.get("date", ""))
                            if f_date == date_range_v1 or f_date == date_range_v2:
                                item_url = f.get("directory_path", f.get("file_name", f.get("name", "")))
                                
                                if isinstance(item_url, str) and ("http" in item_url or "s3" in item_url):
                                    download_url = item_url
                                elif "directories" in locals() and isinstance(directories, str) and isinstance(f.get("name"), str):
                                    prefix = directories.replace("\\/", "/")
                                    if not prefix.endswith("/"): prefix += "/"
                                    download_url = prefix + f["name"]
                                
                                if download_url:
                                    self.logger.info(f"[SUCCESS] Intercepted S3 URL: {download_url}")
                                    break
                except Exception:
                    pass
                        
            page.on("response", handle_response)

            # 1. Wait for inputs and inject dates
            try:
                await page.wait_for_selector(".start_fromdate, input[name='from_date']", timeout=15000)
            except Exception:
                pass

            date_str_iso = target_date.strftime('%Y-%m-%d')
            date_str_full = f"{date_str_iso} 00:00:00"
            
            async def force_fill_date(selector: str, value: str):
                try:
                    locator = page.locator(selector).first
                    if await locator.count() > 0:
                        # Direct JS injection is most robust against reactive readonly/hidden logic
                        await locator.evaluate(f'''(el, val) => {{
                            el.removeAttribute("readonly");
                            el.value = val;
                            el.dispatchEvent(new Event("input", {{bubbles: true}}));
                            el.dispatchEvent(new Event("change", {{bubbles: true}}));
                            el.dispatchEvent(new Event("blur", {{bubbles: true}}));
                        }}''', value)
                        self.logger.info(f"[FALLBACK] Injected date {value} into {selector}")
                except Exception as e:
                    self.logger.warning(f"[FALLBACK] Failed injecting date: {e}")

            await force_fill_date("#re_filter_filed_1_5_0_from, .start_fromdate, input[name='from_date']", date_str_full)
            await force_fill_date("#re_filter_filed_1_5_0_to, .end_todate, input[name='to_date']", date_str_full)
            
            # Explicitly update the hidden inputs found in the DOM
            await page.evaluate(f'''() => {{
                ["selected_from_date", "selected_end_date"].forEach(id => {{
                    const el = document.getElementById(id);
                    if (el) {{
                        el.value = "{date_str_iso}";
                        el.dispatchEvent(new Event("change", {{bubbles: true}}));
                    }}
                }});
            }}''')

            await asyncio.sleep(2)

            # 2. Trigger Search/Export
            search_btn = page.locator(".re_final_search, input[value='Search'], #order_search").first
            if await search_btn.count() > 0:
                await search_btn.click(force=True)
                self.logger.info("[FALLBACK] Clicked Search button.")
            else:
                self.logger.error("[FALLBACK] Search button not found.")
                return None

            # 3. Poll for result (Network or DOM)
            self.logger.info("[FALLBACK] Waiting for data/download (Max 90s)...")
            
            js_code = """
            () => {
                const target_v1 = '""" + target_date.strftime('%Y-%m-%d') + """';
                const target_v2 = '""" + target_date.strftime('%d-%m-%Y') + """';
                
                // Search every table row in the main content area
                const rows = Array.from(document.querySelectorAll('tr'));
                for (let row of rows) {
                    const text = row.innerText || '';
                    if (text.includes(target_v1) || text.includes(target_v2)) {
                        // Look for download-ish links
                        const link = row.querySelector('a[href*="s3"], a[href*="directory_path"], a[href*="export"], a[href*="download"]');
                        if (link && link.href && link.href.length > 10) return link.href;
                    }
                }
                return null;
            }
            """
            
            for i in range(45):
                if download_url:
                    return download_url
                
                dom_url = await page.evaluate(js_code)
                if dom_url:
                    self.logger.info(f"[FALLBACK] Found link in DOM: {dom_url}")
                    return dom_url
                
                # Check for DataTables "Excel" export button (client-side)
                if i >= 5:
                    excel_btn = page.locator(".buttons-excel, .buttons-csv, button:has-text('Excel')").first
                    if await excel_btn.count() > 0 and await excel_btn.is_visible():
                        self.logger.info("[FALLBACK] DataTable Excel button detected. Triggering download...")
                        try:
                            async with page.expect_download(timeout=30000) as download_info:
                                await excel_btn.click(force=True)
                            
                            download = await download_info.value
                            # Detect extension from suggested filename (Excel vs CSV)
                            suggested = download.suggested_filename
                            ext = suggested.split('.')[-1] if '.' in suggested else 'csv'
                            local_file = self.download_dir / f"{target_date}_{outlet.replace(' ', '_')}_report.{ext}"
                            
                            await download.save_as(str(local_file))
                            self.logger.info(f"[SUCCESS] Local DataTable export saved: {local_file}")
                            return str(local_file)
                        except Exception as dl_e:
                            self.logger.warning(f"[FALLBACK] Download trigger failed or timed out: {dl_e}")
                            # Continue polling if download failed
                
                await asyncio.sleep(2)
                
            return None
            
        except Exception as e:
            self.logger.error(f"[FALLBACK] Error during extraction: {e}")
            return None
        finally:
            try:
                page.remove_listener("response", handle_response)
            except Exception:
                pass


if __name__ == "__main__":
    # Test standalone execution
    async def main():
        bot = PlaywrightAutomation()
        res = await bot.run()
        if res:
            print(f"Success: {res}")
        else:
            print("Failed")
            sys.exit(1)
            
    asyncio.run(main())
