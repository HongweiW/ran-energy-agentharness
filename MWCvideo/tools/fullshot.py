import asyncio, sys
from playwright.async_api import async_playwright
async def main(out, url, wait):
    async with async_playwright() as pw:
        b = await pw.firefox.launch(); p = await b.new_page(viewport={"width": 1920, "height": 1080})
        await p.add_init_script("localStorage.setItem('theme','light');localStorage.setItem('mapMode','geo');")
        await p.goto(url); await p.wait_for_timeout(int(wait))
        await p.screenshot(path=out, full_page=True); await b.close()
asyncio.run(main(*sys.argv[1:]))
