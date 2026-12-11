// Rehearse the exact pilot's required controls with synthetic data. No employer URL is accepted.
const { chromium } = require(process.env.JOBFIT_PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const config = JSON.parse(fs.readFileSync(0, 'utf8'));
const address = 'http://jobfit.invalid/centralreach-pilot';
const html = '<!doctype html><meta charset=utf-8><title>CentralReach pilot rehearsal</title>' +
  '<h1>CentralReach pilot rehearsal</h1><p>Local synthetic fixture. No employer connection.</p>' +
  '<form></form><output role="status"></output>';

async function main() {
  const browser = await chromium.launch({headless:true,
    executablePath:process.env.JOBFIT_BROWSER_EXECUTABLE || undefined,
    args:['--disable-background-networking','--disable-component-update']});
  try {
    const context = await browser.newContext({serviceWorkers:'block',acceptDownloads:false});
    await context.routeWebSocket('**/*', socket => socket.close());
    await context.route('**/*', route => route.request().url() === address && route.request().method() === 'GET'
      ? route.fulfill({body:html,contentType:'text/html',headers:{
        'Content-Security-Policy':"default-src 'none'; connect-src 'none'; form-action 'none'"
      }}) : route.abort());
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(address);
    await page.evaluate(({fields, version, fixture_name}) => {
      if (fixture_name) {
        document.title = fixture_name;
        document.querySelector("h1").textContent = fixture_name;
      }
      const form = document.querySelector('form');
      for (const field of fields) {
        const label = document.createElement('label');
        const input = document.createElement(field.kind === 'choice' || field.id === 'location' ? 'select' : 'input');
        label.textContent = field.label + ' ';
        label.style.display = 'block';
        input.name = field.id;
        input.required = field.required;
        if (field.id === 'location') {
          input.add(new Option('Select an exact synthetic city', ''));
        } else if (field.kind === 'choice') {
          input.add(new Option('Select', ''));
          for (const choice of field.choices) input.add(new Option(choice.label, choice.value));
        } else if (field.kind === 'file') {
          input.type = 'file';
          input.accept = '.docx';
        } else if (field.kind === 'checkbox') input.type = 'checkbox';
        else if (field.id === 'email') input.type = 'email';
        label.appendChild(input);
        form.appendChild(label);
      }
      const country = form.elements.namedItem('pilot-country');
      const city = form.elements.namedItem('location');
      city.disabled = true;
      country.addEventListener('change', () => {
        city.replaceChildren(new Option('Select an exact synthetic city', ''));
        city.disabled = !country.value;
        if (country.value) {
          city.add(new Option('Test City, Region A', 'test-city-a'));
          city.add(new Option('Test City, Region B', 'test-city-b'));
        }
      });
      const button = document.createElement('button');
      button.textContent = 'Simulate locally';
      form.appendChild(button);
      form.addEventListener('submit', event => {
        event.preventDefault();
        document.querySelector('output').textContent = 'PILOT-SIM-' + version;
      });
    }, config);
    const form = page.locator('form');
    const emptyRejected = await form.evaluate(el=>!el.checkValidity());
    const cityInitiallyDisabled = await form.locator('[name=location]').isDisabled();
    for (const field of config.fields) {
      const control = form.locator('[name=' + JSON.stringify(field.id) + ']');
      if (field.id === 'location') await control.selectOption({label:'Test City, Region B'});
      else if (field.kind === 'choice') await control.selectOption(field.choices[0].value);
      else if (field.kind === 'file') await control.setInputFiles({
        name:'synthetic-pilot.docx', mimeType:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        buffer:Buffer.from(config.synthetic_docx,'base64'),
      });
      else if (field.kind === 'checkbox') await control.check();
      else await control.fill(field.id === 'email' ? 'candidate@example.invalid' :
          field.id === 'question_7600123009' ? 'https://example.invalid/profile' : 'Synthetic local answer');
    }
    const valid = await form.evaluate(el=>el.checkValidity() && el.elements.namedItem('location').value === 'test-city-b' && el.elements.namedItem('resume').files.length === 1);
    if (!valid || !emptyRejected || !cityInitiallyDisabled) throw Error('Fixture validation failed');
    await page.getByRole('button',{name:'Simulate locally'}).click();
    const confirmation = await page.getByRole('status').innerText();
    if (confirmation !== ('PILOT-SIM-' + config.version)) throw Error('Fixture receipt failed');
    process.stdout.write(JSON.stringify({mode:'simulation', confirmation, application_version:config.version, attempt:config.attempt,
      fields_tested:config.fields.length, required_validation:true, conditional_location:true, exact_city_selection:true,
      synthetic_attachment:true, external_contact:false}));
  } finally { await browser.close(); }
}
main().catch(error=>{process.stderr.write('Pilot fixture failed: '+error.name+'\n');process.exitCode=1;});
