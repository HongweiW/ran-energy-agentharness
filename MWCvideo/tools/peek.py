"""Screenshot pages for a look: python peek.py <out_dir> <url>... (1920x1080, Firefox headless)."""
import asyncio, sys
from playwright.async_api import async_playwright
async def main(out, urls):
    async with async_playwright() as pw:
        b = await pw.firefox.launch()
        p = await b.new_page(viewport={"width": 1920, "height": 1080})
        for i, u in enumerate(urls):
            await p.goto(u); await p.wait_for_timeout(2500)
            await p.screenshot(path=f"{out}/peek_{i:02d}.png")
            print(i, u)
        await b.close()
asyncio.run(main(sys.argv[1], sys.argv[2:]))
