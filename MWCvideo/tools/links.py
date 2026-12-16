import asyncio, sys
from playwright.async_api import async_playwright
async def main(url):
    async with async_playwright() as pw:
        b = await pw.firefox.launch(); p = await b.new_page()
        for v in ["VIAVI mock", "oCUDU live", "Geo twin"]:
            await p.goto(url); await p.wait_for_timeout(1500)
            await p.get_by_text(v, exact=True).first.click(); await p.wait_for_timeout(1000)
            hs = await p.eval_on_selector_all("a", "els=>els.map(e=>e.getAttribute('href')).filter(h=>h&&h.includes('/t/'))")
            print(v, sorted(set(hs)))
        await b.close()
asyncio.run(main(sys.argv[1]))
