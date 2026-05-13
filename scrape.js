const { chromium } = require('playwright-extra');
const stealth = require('puppeteer-extra-plugin-stealth')();
const fs = require('fs');

chromium.use(stealth);

const allAddresses = JSON.parse(fs.readFileSync('./addresses.json', 'utf8'));
const outPath = './results.json';
let results = fs.existsSync(outPath) ? JSON.parse(fs.readFileSync(outPath)) : [];
const startIdx = results.length;

const rand = (a, b) => Math.floor(Math.random() * (b - a + 1)) + a;
const PHONE_RE = /\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}/g;

(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: ['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage', '--disable-gpu']
  });

  const ctx = await browser.newContext({
    userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    viewport: { width: 1280, height: 800 },
    locale: 'en-US',
    timezoneId: 'America/New_York',
  });

  const page = await ctx.newPage();

  // Warm up — get a fresh session cookie for this IP
  console.log('Warming up session on TruePeopleSearch...');
  try {
    await page.goto('https://www.truepeoplesearch.com', { waitUntil: 'domcontentloaded', timeout: 30000 });
    await page.waitForTimeout(rand(3000, 5000));
    const title = await page.evaluate(() => document.title);
    console.log(`Warmup: ${title}`);
  } catch(e) {
    console.log('Warmup error:', e.message);
  }

  console.log(`Starting from index ${startIdx}, ${allAddresses.length - startIdx} remaining`);

  for (let i = startIdx; i < allAddresses.length; i++) {
    const addr = allAddresses[i];
    try {
      await page.goto(addr.url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await page.waitForTimeout(rand(1500, 3000));

      const bodyText = await page.evaluate(() => document.body.innerText.substring(0, 200));
      if (bodyText.toLowerCase().includes('rate limit') || bodyText.toLowerCase().includes('ip has been')) {
        console.log(`[${i+1}] Rate limited — waiting 90s`);
        await page.waitForTimeout(90000);
        await page.goto('https://www.truepeoplesearch.com', { waitUntil: 'domcontentloaded', timeout: 20000 });
        await page.waitForTimeout(rand(5000, 8000));
        await page.goto(addr.url, { waitUntil: 'domcontentloaded', timeout: 30000 });
        await page.waitForTimeout(rand(2000, 3500));
      }

      // Find profile link on TPS results page
      const profileLink = await page.evaluate(() => {
        const links = Array.from(document.querySelectorAll('a[href*="/details?rid="]'));
        return links.length ? links[0].href : null;
      });

      if (!profileLink) {
        results.push({ ...addr, name: '', phone: '', allPhones: [], status: 'no_profile' });
        fs.writeFileSync(outPath, JSON.stringify(results));
        await page.waitForTimeout(rand(800, 1500));
        continue;
      }

      await page.goto(profileLink, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await page.waitForTimeout(rand(1500, 2500));

      const info = await page.evaluate(() => {
        const text = document.body.innerText;
        const phones = [...new Set((text.match(/\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}/g) || []))];
        const h1 = document.querySelector('h1')?.textContent?.trim() || '';
        const name = h1.replace(/\s+in\s+.*$/i, '').replace(/\s+aged?\s+\d+/i, '').trim();
        return { name, phone: phones[0] || '', allPhones: phones.slice(0, 3) };
      });

      results.push({ ...addr, name: info.name, phone: info.phone, allPhones: info.allPhones, status: info.phone ? 'found' : 'no_phone' });
      fs.writeFileSync(outPath, JSON.stringify(results));
      if (info.phone) {
        console.log(`LEAD [${i+1}]: ${info.name} | ${info.phone} | ${addr.street}`);
      }

      if ((i - startIdx + 1) % 20 === 0) {
        const found = results.filter(r => r.phone).length;
        console.log(`[${i+1}/${allAddresses.length}] ${found} phones found`);
        await page.goto('https://www.truepeoplesearch.com', { waitUntil: 'domcontentloaded', timeout: 20000 });
        await page.waitForTimeout(rand(4000, 7000));
      } else {
        await page.waitForTimeout(rand(1000, 2000));
      }

    } catch(e) {
      results.push({ ...addr, name: '', phone: '', allPhones: [], status: 'error' });
      fs.writeFileSync(outPath, JSON.stringify(results));
      console.log(`Error on ${addr.street}: ${e.message.substring(0, 80)}`);
    }
  }

  await browser.close();
  const found = results.filter(r => r.phone).length;
  console.log(`\nDONE: ${found}/${results.length} with phones`);
})();
