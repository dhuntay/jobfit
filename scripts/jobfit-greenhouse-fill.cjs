// Greenhouse applicant-facing Playwright controls. Employer mode never clicks Submit.
const { chromium } = require(process.env.JOBFIT_PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const { createHash } = require('node:crypto');
const pilot = 'https://job-boards.greenhouse.io/cresta/jobs/5137153008';
const fixture = 'http://jobfit.invalid/greenhouse-pilot';

function stop(reason, id = '') {
  const error = new Error(reason);
  error.code = reason;
  error.field = id;
  throw error;
}
const exact = value => JSON.stringify(value);
const byId = (page, id) => page.locator('[id=' + exact(id) + ']');
const checkBarrier = async page => {
  if (await page.locator('input[type=password]:visible, iframe[src*="captcha"]:visible, iframe[src*="challenges.cloudflare"]:visible, .g-recaptcha:visible, .cf-turnstile:visible').count() ||
      /verify you are human|access denied|just a moment\.\.\./i.test((await page.locator('body').innerText()).slice(0, 1500))) {
    stop('ACCESS_BARRIER');
  }
};

async function locate(page, field) {
  const node = field.kind === 'radio'
    ? page.locator('input[type=radio][name=' + exact(field.id) + ']')
    : byId(page, field.id);
  if (!(await node.count())) stop('CONTROL_MISSING', field.id);
  if (field.kind !== 'radio' && await node.count() !== 1) stop('AMBIGUOUS_CONTROL', field.id);
  const actual = await node.first().evaluate(el => {
    const label = el.getAttribute('aria-label') || [...(el.labels || [])].map(n => n.textContent).join(' ');
    return { type: el.tagName === 'SELECT' ? (el.multiple ? 'unsupported' : 'choice') :
      el.getAttribute('role') === 'combobox' ? 'combo' :
      ['file', 'radio', 'checkbox'].includes(el.type) ? el.type :
      el.tagName === 'TEXTAREA' || ['text','tel','email','url','number'].includes(el.type) ? 'text' : 'unsupported',
      label: label.trim().replace(/\s+/g, ' ').replace(/[\s*:]+$/, '').toLowerCase() };
  });
  if (actual.type !== field.kind) stop('CONTROL_TYPE_CHANGED', field.id);
  if (field.liveLabel && actual.label !== field.liveLabel) stop('CONTROL_LABEL_CHANGED', field.id);
  return node;
}

async function fillControl(page, field) {
  const node = await locate(page, field);
  const value = field.value;
  if (field.kind === 'file') {
    const bytes = Buffer.from(value.content, 'base64');
    if (createHash('sha256').update(bytes).digest('hex') !== value.sha256) stop('ATTACHMENT_CHANGED', field.id);
    await node.setInputFiles({ name: value.name, mimeType: value.mime, buffer: bytes });
    if (!(await node.evaluate((el, name) => el.files.length === 1 && el.files[0].name === name, value.name))) {
      stop('ATTACHMENT_NOT_VERIFIED', field.id);
    }
  } else if (field.kind === 'radio') {
    const match = node.and(page.locator('[value=' + exact(value) + ']'));
    if (await match.count() !== 1) stop('OPTION_UNAVAILABLE', field.id);
    await match.check();
    if (!(await match.isChecked())) stop('VALUE_NOT_VERIFIED', field.id);
  } else if (field.kind === 'checkbox') {
    if (typeof value !== 'boolean') stop('ANSWER_UNVERIFIED', field.id);
    await node.setChecked(value);
    if ((await node.isChecked()) !== value) stop('VALUE_NOT_VERIFIED', field.id);
  } else if (field.kind === 'choice') {
    await node.selectOption({ value });
    if (await node.inputValue() !== value) stop('VALUE_NOT_VERIFIED', field.id);
  } else if (field.kind === 'combo') {
    await node.fill(value.query);
    const listId = await node.getAttribute('aria-controls');
    if (!listId) stop('PICKER_REQUIRES_HANDOFF', field.id);
    const list = byId(page, listId);
    const option = list.getByRole('option', {name: value.option, exact: true});
    await option.first().waitFor({state:'visible', timeout:3500});
    if (await option.count() !== 1) stop('AMBIGUOUS_OPTION', field.id);
    await option.click();
    const container = node.locator('..').locator('..');
    if (await node.inputValue() !== value.option &&
        await container.getByText(value.option, {exact:true}).filter({visible:true}).count() !== 1) {
      stop('SELECTION_REQUIRES_HANDOFF', field.id);
    }
  } else {
    await node.fill(value);
    if (await node.inputValue() !== value) stop('VALUE_NOT_VERIFIED', field.id);
  }
}

async function verifiedControl(page, field) {
  const node = await locate(page, field);
  if (field.kind === 'file') {
    return node.evaluate((el, name) => el.files.length === 1 && el.files[0].name === name, field.value.name);
  }
  if (field.kind === 'radio') {
    const matches = node.and(page.locator('[value=' + exact(field.value) + ']'));
    return await matches.count() === 1 && await matches.isChecked();
  }
  if (field.kind === 'checkbox') return await node.isChecked() === field.value;
  if (field.kind === 'combo') {
    return await node.inputValue() === field.value.option ||
      await node.locator('..').locator('..').getByText(field.value.option, {exact:true}).filter({visible:true}).count() === 1;
  }
  return await node.inputValue() === field.value;
}

async function validateStep(page, fields, live, handoff) {
  await checkBarrier(page);
  const forms = page.locator('form').filter({has:byId(page, fields[0].id)});
  if (await forms.count() !== 1) stop('AMBIGUOUS_FORM');
  const form = forms.first();
  const problems = await form.evaluate((el, omitted) => [...el.querySelectorAll('input,textarea,select')]
    .filter(n => n.getClientRects().length && !n.disabled && n.getAttribute('aria-hidden') !== 'true' && !omitted.includes(n.id))
    .filter(n => !n.validity.valid || n.getAttribute('aria-invalid') === 'true' ||
      (n.getAttribute('aria-required') === 'true' && n.getAttribute('role') !== 'combobox' && !n.value))
    .map(n => n.id || n.name || 'unidentified'), handoff);
  if (problems.length) stop('FIELD_VALIDATION_REQUIRES_REVIEW');
  if (live && await form.getByRole('button', {name:/^(next|continue|next step)$/i}).filter({visible:true}).count()) {
    stop('ADDITIONAL_STEP_REQUIRES_HANDOFF');
  }
}

// Check newly rendered required/consent controls before treating a step as complete.
async function checkCoverage(page, fields, handoff) {
  const known = new Set([...fields.map(field => field.id), ...handoff]);
  const active = await page.locator('form').filter({has:byId(page, fields[0].id)}).locator(
    'input,textarea,select,[role=combobox],[role=checkbox],[contenteditable]').evaluateAll(nodes =>
    nodes.filter(n => n.getClientRects().length && !n.disabled && n.getAttribute('aria-hidden') !== 'true')
      .filter(n => n.type !== 'hidden' && (n.required || n.getAttribute('aria-required') === 'true' ||
        /consent|privacy|acknowledg/i.test(n.getAttribute('aria-label') || [...(n.labels || [])].map(x=>x.textContent).join(' ') || n.id)))
      .map(n => n.type === 'radio' ? n.name : (n.id || n.name || 'unidentified')));
  if (active.some(id => !known.has(id))) stop('UNVERIFIED_REQUIRED_OR_CONSENT_CONTROL');
}

async function fillStep(page, fields, live, handoff) {
  if (!fields.length) stop('EMPTY_STEP');
  await checkBarrier(page);
  await checkCoverage(page, fields, handoff);
  if (live) {
    for (const field of fields) await locate(page, field);
    if (handoff.includes('candidate-location')) await locate(page, {id:'candidate-location', kind:'combo'});
  }
  const attachments = fields.filter(field => field.kind === 'file');
  const controls = fields.filter(field => field.kind !== 'file');
  for (const field of [...attachments, ...controls]) {
    try { await fillControl(page, field); }
    catch (error) {
      if (error.code) throw error;
      stop('INTERACTION_REQUIRES_HANDOFF', field.id);
    }
    await checkCoverage(page, fields, handoff);
  }
  if (attachments.length) {
    // Resume parsing may overwrite contact inputs. Re-read them after every control was filled.
    for (const field of controls)
      if (!(await verifiedControl(page, field))) await fillControl(page, field);
    for (const field of fields)
      if (!(await verifiedControl(page, field))) stop('PARSED_FIELD_CHANGED', field.id);
    const known = [...fields.map(field => field.id), ...handoff];
    const forms = page.locator('form').filter({has:byId(page, fields[0].id)});
    const unexpected = await forms.first().evaluate((form, ids) =>
      [...form.querySelectorAll('input,textarea,select')].some(node =>
        node.getClientRects().length && !node.disabled && node.getAttribute('aria-hidden') !== 'true' &&
        !['hidden','submit','button','file','reset'].includes(node.type) &&
        !ids.includes(node.type === 'radio' ? node.name : (node.id || node.name)) &&
        (['radio','checkbox'].includes(node.type) ? node.checked : Boolean(node.value.trim()))), known);
    if (unexpected) stop('UNVERIFIED_PARSED_FIELD');
    await checkCoverage(page, fields, handoff);
  }
  await validateStep(page, fields, live, handoff);
}

function fixturePage() {
  return '<!doctype html><html lang="en"><meta charset="utf-8"><title>Cresta control rehearsal</title>' +
    '<h1>Cresta Greenhouse control rehearsal</h1><form id="first"></form><form id="second" hidden></form>' +
    '<output role="status"></output></html>';
}

async function mountFixture(page, steps) {
  await page.evaluate(steps => {
    const forms = [...document.forms];
    const names = (form, labelText, el) => {
      const label = document.createElement('label');
      label.textContent = labelText;
      label.append(el);
      form.append(label, document.createElement('br'));
    };
    steps.forEach((step, index) => {
      const form = forms[index];
      for (const field of step) {
        const node = document.createElement(field.kind === 'choice' ? 'select' : 'input');
        node.id = field.id;
        node.required = field.kind !== 'checkbox';
        if (field.kind === 'file' || field.kind === 'checkbox') node.type = field.kind;
        if (field.kind === 'radio') {
          for (const value of ['yes','no']) {
            const option = document.createElement('input');
            option.type = 'radio';
            option.name = field.id;
            option.required = true;
            option.value = value;
            names(form, value, option);
          }
          continue;
        }
        if (field.kind === 'choice') node.append(new Option('Select', ''), new Option('Platform','platform'));
        if (field.kind === 'combo') {
          node.setAttribute('role','combobox');
          node.setAttribute('aria-autocomplete','list');
          const list = document.createElement('div');
          list.id = field.id + '-options';
          list.setAttribute('role','listbox');
          node.setAttribute('aria-controls', list.id);
          node.addEventListener('input', () => {
            list.replaceChildren();
            for (const value of field.options) {
              const option = document.createElement('div');
              option.setAttribute('role','option');
              option.textContent = value;
              option.onclick = () => { node.value = value; list.replaceChildren(); };
              list.append(option);
            }
          });
          names(form, field.label, node);
          form.append(list);
        } else names(form, field.label, node);
        if (field.conditional) {
          const label = node.parentElement;
          label.hidden = true;
          form.addEventListener('change', () => {
            label.hidden = !form.querySelector('select').value;
          });
        }
      }
      const button = document.createElement('button');
      button.textContent = index === 0 ? 'Next' : 'Simulate locally';
      form.append(button);
      form.onsubmit = event => {
        event.preventDefault();
        if (index === 0) { form.hidden = true; forms[1].hidden = false; }
        else document.querySelector('output').textContent = 'Local rehearsal verified';
      };
    });
  }, steps.map(step => step.map(({value,...publicField}) => publicField)));
}

async function main() {
  const config = JSON.parse(fs.readFileSync(0, 'utf8'));
  const local = config.stage === 'LOCAL_REHEARSAL';
  const handoff = local ? [] : config.handoff;
  if (!local && (config.stage !== 'AUTHORIZED_FILL' || config.url !== pilot)) stop('UNSUPPORTED_STAGE_OR_POSTING');
  if (!local && (!Array.isArray(handoff) || handoff.length !== 1 || handoff[0] !== 'candidate-location' ||
      config.steps.length !== 1)) stop('UNSUPPORTED_HANDOFF');
  const browser = await chromium.launch({headless:local,
    executablePath:process.env.JOBFIT_BROWSER_EXECUTABLE || undefined,
    args:['--disable-background-networking','--disable-component-update']});
  try {
    const context = await browser.newContext({serviceWorkers:'block',acceptDownloads:false});
    await context.routeWebSocket('**/*', socket => socket.close());
    await context.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (local && url.href === fixture && request.method() === 'GET') {
        return route.fulfill({body:fixturePage(), contentType:'text/html',
          headers:{'Content-Security-Policy':"default-src 'none'; connect-src 'none'; form-action 'none'"}});
      }
      if (!local && request.method() === 'GET' && url.origin === new URL(pilot).origin &&
          !url.search && (request.isNavigationRequest() ? url.href === pilot :
            ['script','stylesheet'].includes(request.resourceType()) &&
              (url.pathname.startsWith('/assets/') || url.pathname.startsWith('/_next/static/')))) {
        try {
          const response = await route.fetch({maxRedirects:0,timeout:8000});
          if (response.status() < 300 || response.status() >= 400) return route.fulfill({response});
        } catch { /* blocked network operation */ }
      }
      return route.abort();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5500);
    if (!(await page.goto(local ? fixture : pilot,{waitUntil:'domcontentloaded',timeout:14000}))?.ok()) {
      stop('PAGE_UNAVAILABLE');
    }
    if (local) {
      await mountFixture(page, config.steps);
      if (await page.locator('#first').evaluate(el=>el.checkValidity())) stop('EMPTY_VALIDATION_DID_NOT_FAIL');
    } else {
      await checkBarrier(page);
      // Block application submission both at the form and network layers.
      await page.evaluate(() => document.addEventListener('submit', event => event.preventDefault(), true));
      // A server-side city lookup can transmit candidate location. Its destination
      // and request contract must be verified before enabling the hosted picker.
      if (config.steps.some(step => step.some(field => field.id === 'candidate-location'))) {
        stop('CITY_LOOKUP_REQUIRES_PERMITTED_TRANSPORT', 'candidate-location');
      }
    }
    for (const [index, fields] of config.steps.entries()) {
      await fillStep(page, fields, !local, handoff);
      if (local && index === 0) await page.getByRole('button',{name:'Next',exact:true}).click();
    }
    if (local) {
      await page.getByRole('button',{name:'Simulate locally',exact:true}).click();
      if (await page.getByRole('status').innerText() !== 'Local rehearsal verified') stop('LOCAL_RECEIPT_MISSING');
    }
    if (!local) await page.waitForEvent('close', {timeout:20000}).catch(()=>{});
    process.stdout.write(JSON.stringify({stage: config.stage, validated: true,
      fields: config.steps.flat().map(field => field.id), localReceipt: local,
      readyToSubmit: false, humanHandoff: handoff}));
  } finally { await browser.close(); }
}

module.exports = { stop, checkBarrier, fillStep };
if (require.main === module) main().catch(error => {
  process.stdout.write(JSON.stringify({validated:false, reason:error.code || 'BROWSER_UNAVAILABLE', field:error.field || null}));
  process.exitCode = 1;
});
