import asyncio, sys
from playwright.async_api import async_playwright
async def main(out, w, h, dsf, url, wait):
    async with async_playwright() as pw:
        b = await pw.firefox.launch()
        p = await b.new_page(viewport={"width": int(w), "height": int(h)}, device_scale_factor=float(dsf))
        await p.add_init_script("localStorage.setItem('theme','light');localStorage.setItem('mapMode','geo');")
        await p.goto(url); await p.wait_for_timeout(int(wait))
        await p.screenshot(path=out); await b.close()
asyncio.run(main(*sys.argv[1:]))
