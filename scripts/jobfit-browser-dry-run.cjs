// Offline Playwright flow. Only the single bundled fixture URL is fulfilled.
const { chromium } = require(process.env.JOBFIT_PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs/promises');
const path = require('node:path');

const fixtureUrl = 'http://jobfit.invalid/offline-application';
const [attempt, outDir] = process.argv.slice(2);
if (!/^[a-f0-9]{32}$/.test(attempt || '') || !outDir) throw Error('Invalid offline demo arguments');
const expected = 'SIM-' + attempt;
const fixture = '<!doctype html><meta charset=utf-8><title>JobFit offline application fixture</title>' +
  '<style>body{font:17px system-ui;max-width:680px;margin:44px auto} label{display:block;margin:12px 0}' +
  'input,select,button{font:inherit} output{display:block;margin-top:20px}</style>' +
  '<h1>JobFit browser sandbox</h1><p>Local fixture. This page has no employer connection.</p>' +
  '<form><fieldset id="step-one"><legend>Step 1 · Contact and work preferences</legend><label>Full name <input name="name" required></label>' +
  '<label>Email <input name="email" type="email" required></label>' +
  '<label>Remote work <select name="remote" required><option value="">Choose</option>' +
  '<option value="yes">Yes</option><option value="no">No</option></select></label>' +
  '<label id="zone-label" hidden>Time zone <input name="zone" disabled></label>' +
  '<fieldset><legend>Work arrangement</legend><label><input type="radio" name="arrangement" value="hybrid" required> Hybrid</label>' +
  '<label><input type="radio" name="arrangement" value="remote" required> Fully remote</label></fieldset>' +
  '<button type="button" id="next">Next</button></fieldset>' +
  '<fieldset id="step-two" hidden disabled><legend>Step 2 · Attachment and consent</legend><label>Resume <input name="resume" type="file" accept=".pdf" required></label>' +
  '<label><input name="consent" type="checkbox" required> Agree to this local fixture</label>' +
  '<button type="submit">Simulate application</button></fieldset></form><output role="status"></output>' +
  '<script>const f=document.querySelector("form");f.remote.onchange=()=>{' +
  'const active=f.remote.value==="yes";document.querySelector("#zone-label").hidden=!active;' +
  'f.zone.disabled=!active;f.zone.required=active};' +
  'document.querySelector("#next").onclick=()=>{if(!f.reportValidity())return;' +
  'document.querySelector("#step-one").hidden=true;const second=document.querySelector("#step-two");' +
  'second.hidden=false;second.disabled=false};' +
  'f.onsubmit=event=>{event.preventDefault();document.querySelector("output").textContent=' +
  JSON.stringify(expected) + '};</script>';

async function main() {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.JOBFIT_BROWSER_EXECUTABLE || undefined,
    args: ['--disable-background-networking', '--disable-component-update'],
  });
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' });
    let externalRequests = 0;
    await context.route('**/*', route => {
      if (route.request().url() === fixtureUrl && route.request().method() === 'GET') {
        return route.fulfill({ contentType: 'text/html', body: fixture, headers: {
          'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'none'; form-action 'none'; base-uri 'none'",
        }});
      }
      externalRequests++;
      return route.abort();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(fixtureUrl);
    const form = page.locator('form');
    const invalidBefore = await form.evaluate(element => !element.checkValidity());
    await page.getByLabel('Full name').fill('Synthetic Candidate');
    await page.getByLabel('Email').fill('candidate@example.invalid');
    await page.getByLabel('Remote work').selectOption('yes');
    const timezone = page.getByLabel('Time zone');
    await timezone.fill('Eastern');
    await page.getByLabel('Fully remote').check();
    await page.getByRole('button', {name:'Next'}).click();
    const file = page.getByLabel('Resume');
    const secondStep = await file.isVisible();
    await file.setInputFiles({
      name: 'synthetic-resume.pdf', mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.4\n% Synthetic local fixture attachment\n%%EOF\n'),
    });
    await page.getByLabel('Agree to this local fixture').check();
    const attachmentCount = await file.evaluate(element => element.files.length);
    const verified = await form.evaluate(element => element.checkValidity() &&
      element.name.value === 'Synthetic Candidate' &&
      element.email.value === 'candidate@example.invalid' &&
      element.zone.value === 'Eastern' && element.arrangement.value === 'remote' && element.consent.checked);
    if (!invalidBefore || !verified || !secondStep || attachmentCount !== 1) throw Error('Fixture verification failed');
    await page.getByRole('button', { name: 'Simulate application' }).click();
    const confirmation = await page.getByRole('status').innerText();
    if (confirmation !== expected) throw Error('Unexpected fixture confirmation');
    await fs.mkdir(outDir, { recursive: true });
    await page.screenshot({ path: path.join(outDir, 'redacted-browser.png'),
      mask: [page.locator('input'), page.locator('select')], maskColor: '#202936' });
    const receipt = { mode: 'simulation', confirmation, external_contact: false,
      blocked_external_requests: externalRequests, invalid_before: invalidBefore, verified,
      dynamic_field_verified: true, radio_verified: true, multi_step_verified: secondStep, attachment_count: attachmentCount };
    const receiptFile = path.join(outDir, 'receipt.json');
    await fs.writeFile(receiptFile + '.tmp', JSON.stringify(receipt));
    await fs.rename(receiptFile + '.tmp', receiptFile);
    process.stdout.write(JSON.stringify(receipt));
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  process.stderr.write('Offline browser verification failed: ' + error.name + '\n');
  process.exitCode = 1;
});
