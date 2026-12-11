// Read-only DOM inspection. This process receives a public URL and no candidate data.
const { chromium } = require(process.env.JOBFIT_PLAYWRIGHT_MODULE || 'playwright');

const allowed = new Set(['boards.greenhouse.io', 'job-boards.greenhouse.io',
  'jobs.lever.co', 'jobs.eu.lever.co', 'jobs.ashbyhq.com']);
const target = new URL(process.argv[2]);
if (target.protocol !== 'https:' || !allowed.has(target.hostname) || target.port ||
    target.username || target.password || target.search) throw Error('Unapproved public URL');

async function main() {
  const browser = await chromium.launch({headless:true,
    executablePath:process.env.JOBFIT_BROWSER_EXECUTABLE || undefined,
    args:['--disable-background-networking','--disable-component-update']});
  try {
    const context = await browser.newContext({serviceWorkers:'block', acceptDownloads:false});
    await context.routeWebSocket('**/*', socket => socket.close());
    await context.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() !== 'GET' || url.origin !== target.origin ||
          (request.isNavigationRequest() && url.pathname !== target.pathname) ||
          !['document','script','stylesheet','xhr','fetch'].includes(request.resourceType())) {
        await route.abort();
        return;
      }
      try {
        const response = await route.fetch({maxRedirects:0, timeout:8000});
        if (response.status() >= 300 && response.status() < 400) await route.abort();
        else await route.fulfill({response});
      } catch {
        await route.abort();
      }
    });
    const page = await context.newPage();
    const response = await page.goto(target.href,{waitUntil:'domcontentloaded',timeout:14000});
    if (!response || !response.ok()) {
      process.stdout.write(JSON.stringify({barrier:'Public page unavailable (HTTP ' + (response?.status() || 0) + ')'}));
      return;
    }
    const selector = 'form input, form textarea, form select, form [role="combobox"], form [contenteditable]';
    await page.locator(selector).first().waitFor({state:'attached',timeout:4500}).catch(()=>{});
    const result = await page.evaluate(selector => {
      const visible = element => Boolean(element.getClientRects().length) && getComputedStyle(element).visibility !== 'hidden';
      const controls = [...document.querySelectorAll(selector)];
      const challenge = document.querySelector('iframe[src*="captcha"], iframe[src*="challenges.cloudflare"], .g-recaptcha, .cf-turnstile');
      const visiblePassword = controls.some(element => element.type === 'password' && visible(element));
      const gate = document.body.innerText.slice(0,2000).match(/verify you are human|access denied|just a moment\.\.\./i);
      if (gate || (challenge && visible(challenge)) || visiblePassword)
        return {barrier:'Authentication, CAPTCHA, or access challenge requires manual review'};
      if (!controls.length) return {barrier:'Application controls were not rendered in the permitted page'};
      if (controls.length > 150) return {barrier:'Form exceeds the supported control count'};
      const fields = [];
      const radios = new Map();
      const cut = text => String(text || '').replace(/\s+/g,' ').trim().slice(0,250);
      for (const element of controls) {
        const role = element.getAttribute('role') || '';
        const type = element.tagName === 'SELECT' ? (element.multiple ? 'select-multiple' : 'select') :
          element.type || role || 'unsupported';
        if (type === 'hidden' || ['button','submit','reset','image'].includes(type)) continue;
        const id = cut(element.name || element.id) || 'unnamed-' + fields.length;
        const labels = [...(element.labels || [])].map(node=>node.innerText);
        const label = cut(element.getAttribute('aria-label') ||
          (element.getAttribute('aria-labelledby') || '').split(/\s+/)
            .map(id=>document.getElementById(id)?.innerText).filter(Boolean).join(' ') ||
          labels.join(' ') || id);
        const required = Boolean(element.required || element.getAttribute('aria-required') === 'true');
        const field = {id, label, type, required, visible:visible(element), disabled:Boolean(element.disabled)};
        field.domId = cut(element.id);
        field.name = cut(element.name);
        field.role = cut(role);
        field.autocomplete = cut(element.getAttribute('aria-autocomplete'));
        field.ariaHidden = cut(element.getAttribute('aria-hidden'));
        field.tabIndex = element.tabIndex;
        if (type === 'radio') {
          if (!radios.has(id)) {
            field.label = cut(element.closest('fieldset')?.querySelector('legend')?.innerText) || id;
            field.options = [];
            radios.set(id,field);
            fields.push(field);
          }
          const group = radios.get(id);
          group.required ||= required;
          group.options.push({value:cut(element.value),label});
        } else {
          if (type === 'select') field.options = [...element.options].filter(option=>option.value && !option.disabled)
            .map(option=>({value:cut(option.value),label:cut(option.label)}));
          if (type === 'file') field.accept = cut(element.accept);
          fields.push(field);
        }
      }
      const multiStep = [...document.querySelectorAll('form button, form input[type="button"]')]
        .some(el=>visible(el) && /^(next|continue|next step)$/i.test(cut(el.innerText || el.value)));
      const submitControls = [...document.querySelectorAll('form button, form input[type="submit"]')]
        .filter(el => visible(el) && el.type === 'submit')
        .map(el => ({label: cut(el.getAttribute('aria-label') || el.innerText || el.value),
                     disabled: Boolean(el.disabled)}));
      const privacyLinks = [...document.querySelectorAll('form a')]
        .filter(el => visible(el) && /privacy|consent|terms/i.test(cut(el.innerText)))
        .map(el => cut(el.innerText));
      return {fields, multiStep, submitControls, privacyLinks};
    }, selector);
    process.stdout.write(JSON.stringify(result));
  } finally { await browser.close(); }
}
main().catch(error => { process.stderr.write('Read-only browser inspection failed: '+error.name+'\n'); process.exitCode=1; });
