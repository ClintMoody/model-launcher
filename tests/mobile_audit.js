// Mobile audit of the services panel: overflow, touch targets, input zoom.
// pointer=coarse runs emulate touch input (iPad, phones) independent of width.
const { chromium } = require('playwright');
const CASES = [
  ['phone 390 fine=off coarse', 390, true],
  ['phone 360 coarse', 360, true],
  ['landscape phone 844 coarse', 844, true],
  ['iPad portrait 768 coarse', 768, true],
  ['desktop 1280 fine', 1280, false],
];
(async () => {
  const browser = await chromium.launch({ args: ['--blink-settings=primaryPointerType=coarse'] });
  let fails = [];
  for (const [name, w, touch] of CASES) {
    const ctx = await browser.newContext({ viewport: { width: w, height: 780 }, hasTouch: touch, isMobile: touch });
    const page = await ctx.newPage();
    await page.goto('http://127.0.0.1:8799/', { waitUntil: 'networkidle' });
    await page.waitForSelector('.svc-row', { timeout: 45000 });
    const r = await page.evaluate(() => {
      const out = { overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth, rows: 0, small: [], inputFs: null, openH: null, coarse: matchMedia('(pointer:coarse)').matches, sampNumFs: null, sampBtnH: null };
      out.inputFs = parseFloat(getComputedStyle(document.querySelector('#svcFilter')).fontSize);
      document.querySelectorAll('.svc-row').forEach(row => {
        out.rows++;
        const open = row.querySelector('.open');
        if (open) {
          const b = open.getBoundingClientRect();
          out.openH = Math.round(b.height);
          if (out.coarse && b.height < 40) out.small.push('open ' + Math.round(b.height) + 'px');
          if (b.right > document.documentElement.clientWidth + 1) out.small.push('open offscreen');
        }
      });
      const vw = document.documentElement.clientWidth;
      for (const el of document.querySelectorAll('.svc, .svc *, .panel')) {
        const b = el.getBoundingClientRect();
        if (b.right > vw + 2 && b.width > 30) { out.small.push(el.className + ' right=' + Math.round(b.right)); break; }
      }
      // sampling panel: number inputs must be 16px on touch (no iOS zoom), and the Apply/Reset
      // buttons + Advanced summary must be fat enough to tap on a phone.
      const sampNum = document.querySelector('.samp input[type=number]');
      if (sampNum) out.sampNumFs = parseFloat(getComputedStyle(sampNum).fontSize);
      const sampBtn = document.querySelector('#sApply');
      if (sampBtn) {
        const b = sampBtn.getBoundingClientRect();
        out.sampBtnH = Math.round(b.height);
        if (out.coarse && b.height < 40) out.small.push('sampling Apply ' + Math.round(b.height) + 'px');
        if (b.right > vw + 1) out.small.push('sampling Apply offscreen');
      }
      const advSum = document.querySelector('#sAdvD summary');
      if (advSum) { const b = advSum.getBoundingClientRect(); if (out.coarse && b.height < 40) out.small.push('sampling Advanced ' + Math.round(b.height) + 'px'); }
      return out;
    });
    console.log(`${name}: coarse=${r.coarse} overflow=${r.overflow}px rows=${r.rows} inputFs=${r.inputFs} sampNumFs=${r.sampNumFs} sampBtnH=${r.sampBtnH} ${r.small.length ? 'ISSUES: ' + r.small.join('; ') : 'clean'}`);
    if (r.overflow > 1) fails.push(name + ' horizontal overflow ' + r.overflow);
    if (r.coarse && r.inputFs < 16) fails.push(name + ' input font ' + r.inputFs + ' (iOS zoom)');
    if (r.coarse && r.sampNumFs != null && r.sampNumFs < 16) fails.push(name + ' sampling input font ' + r.sampNumFs + ' (iOS zoom)');
    if (r.small.length) fails.push(name + ' ' + r.small.join('; '));
    if (touch) await page.screenshot({ path: `/tmp/svc-${w}.png` });
    await ctx.close();
  }
  await browser.close();
  console.log(fails.length ? 'FAILS:\n' + fails.join('\n') : 'ALL MOBILE CHECKS PASS');
  process.exit(fails.length ? 1 : 0);
})();