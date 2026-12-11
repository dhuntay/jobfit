// Live Greenhouse hosted-form session. It only sends the final request after the parent releases the durable attempt.
const { chromium } = require(process.env.JOBFIT_PLAYWRIGHT_MODULE || 'playwright');
const readline = require('node:readline');
const { createHash } = require('node:crypto');
const { checkBarrier, fillStep, stop } = require('./jobfit-greenhouse-fill.cjs');

const lines = readline.createInterface({input:process.stdin, crlfDelay:Infinity});
const messages = lines[Symbol.asyncIterator]();
const output = value => process.stdout.write(JSON.stringify(value) + '\n');

async function message() {
  const line = await messages.next();
  if (line.done) stop('CONTROL_PIPE_CLOSED');
  return JSON.parse(line.value);
}

async function main() {
  const config = await message();
  const url = new URL(config.url);
  if (url.origin !== 'https://job-boards.greenhouse.io' ||
      !/^\/[a-z0-9_-]+\/jobs\/[0-9]+$/.test(url.pathname) || url.search || url.hash) stop('UNSUPPORTED_POSTING');
  const expected = url.href + '/confirmation';
  const required = config.submitRoute;
  const destination = new URL(required);
  if (destination.protocol !== 'https:' || destination.username || destination.password ||
      destination.hash || destination.search) stop('INVALID_SUBMISSION_ROUTE');
  const origins = new Set([url.origin, ...config.readOrigins]);
  const browser = await chromium.launch({headless:true,
    executablePath:process.env.JOBFIT_BROWSER_EXECUTABLE || undefined, args:['--disable-background-networking']});
  try {
    const ctx = await browser.newContext({serviceWorkers:'block',acceptDownloads:false});
    let released = false;
    let submissions = 0;
    await ctx.routeWebSocket('**/*', socket => socket.close());
    await ctx.route('**/*', async route => {
      const request = route.request();
      const target = new URL(request.url());
      if (request.method() === 'POST' && released && target.href === required && submissions === 0) {
        submissions++;
        return route.continue();
      }
      if ((request.method() === 'GET' || request.method() === 'OPTIONS') &&
          (origins.has(target.origin) || (released && target.href === required)) &&
          (!request.isNavigationRequest() || target.href === url.href || (released && target.href === expected))) {
        return route.continue();
      }
      await route.abort();
    });
    const page = await ctx.newPage();
    page.setDefaultTimeout(7000);
    if (!(await page.goto(url.href,{waitUntil:'domcontentloaded',timeout:16000}))?.ok()) stop('PAGE_UNAVAILABLE');
    if (page.url() !== url.href) stop('UNEXPECTED_NAVIGATION');
    await checkBarrier(page);
    await fillStep(page, config.fields, true, []);
    await checkBarrier(page);
    const submit = page.locator('form').filter({has:page.locator('[id=' + JSON.stringify(config.fields[0].id) + ']')})
      .getByRole('button',{name:'Submit application',exact:true});
    if (await submit.count() !== 1 || !(await submit.isEnabled())) stop('SUBMIT_REQUIRES_HANDOFF');
    output({kind:'ready'});
    const command = await message();
    if (command.action !== 'submit' || !/^[0-9a-f]{32}$/.test(command.attempt)) stop('SUBMISSION_NOT_RELEASED');
    await checkBarrier(page);
    const acceptance = page.waitForResponse(response => response.url() === required &&
      response.request().method() === 'POST', {timeout:12000});
    released = true;
    const [response] = await Promise.all([acceptance,submit.click({timeout:7000})]);
    if (submissions !== 1 || response.status() !== 200) stop('ACCEPTANCE_UNVERIFIED');
    await page.waitForURL(expected, {timeout:12000});
    const text = 'Thank you for your application.';
    const confirmation = page.getByText(text,{exact:true});
    await confirmation.waitFor({state:'visible',timeout:7500});
    if ((await confirmation.innerText()).trim() !== text || page.url() !== expected) stop('ACCEPTANCE_UNVERIFIED');
    output({kind:'confirmed', confirmation_url:expected, confirmation_text:text, http_status:response.status(),
      evidence_reference:createHash('sha256').update(JSON.stringify([expected,text,response.status(),command.attempt])).digest('hex')});
  } finally { await browser.close(); }
}

main().catch(error => {
  output({kind:'blocked',reason:error.code || 'BROWSER_UNAVAILABLE'});
  process.exitCode=1;
}).finally(()=>lines.close());
