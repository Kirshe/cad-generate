// Optional browser smoke; run against an already-started local workbench.
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {existsSync} from 'node:fs';
import {mkdir, mkdtemp, rm} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {promisify} from 'node:util';

const require = createRequire(import.meta.url);
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const [url = 'http://127.0.0.1:8765/', flag, workspaceArg, ...rest] = process.argv.slice(2);
assert.ok(!rest.length && (flag === undefined || (flag === '--acceptance' && workspaceArg)),
  'Usage: node tests/ui_browser_smoke.mjs [URL [--acceptance WORKSPACE]]');
const base = new URL(url);
assert.equal(base.hostname, '127.0.0.1');
const browser = await chromium.launch({
  ...(process.env.CHROMIUM_EXECUTABLE ? {executablePath: process.env.CHROMIUM_EXECUTABLE} : {}),
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
try {
  const page = await browser.newPage({viewport: {width: 1280, height: 900}});
  const external = [];
  const jsErrors = [];
  await page.route('**/*', (route) => {
    if (new URL(route.request().url()).origin === base.origin) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  page.on('pageerror', (error) => jsErrors.push(error.toString()));
  await page.goto(base.href);
  if (flag) await acceptance(page, resolve(workspaceArg));
  else await sample(page);
  assert.deepEqual(external, []);
  assert.deepEqual(jsErrors, []);
} finally {
  await browser.close();
}

async function sample(page) {
  await page.getByRole('button', {name: 'Try sample'}).click();
  await page.getByLabel('Value (mm)', {exact: true}).fill('6');
  await page.getByRole('button', {name: 'Submit answer'}).click();
  const fingerprint = await page.locator('#review-fingerprint').textContent();
  assert.match(fingerprint, /^[a-f0-9]{64}$/);
  assert.equal(await page.locator('#cad-preview').count(), 0);
  await page.getByRole('button', {name: 'Approve & generate'}).click();
  await page.waitForFunction(() => document.querySelector('#cad-preview')?.loaded, null, {timeout: 60000});
  const viewer = page.locator('#cad-preview');
  const dimensions = await viewer.evaluate((mv) => mv.getDimensions());
  for (const [axis, expected] of Object.entries({x: 0.08, y: 0.006, z: 0.05})) {
    assert.ok(Math.abs(dimensions[axis] - expected) < 0.0001, `${axis}: ${dimensions[axis]}`);
  }
  await viewer.scrollIntoViewIfNeeded();
  // Model Viewer ignores pointer input until its intersection observer sees the viewport.
  await page.waitForFunction(() => document.querySelector('#cad-preview')?.modelIsVisible);
  const before = await viewer.evaluate((mv) => mv.getCameraOrbit().theta);
  const inputSurface = viewer.locator('.userInput');
  const start = {x: 180, y: 100};
  await inputSurface.hover({position: start});
  const rect = await inputSurface.boundingBox();
  const x = rect.x + start.x;
  const y = rect.y + start.y;
  await page.mouse.down();
  await page.mouse.move(x + 130, y, {steps: 10});
  await page.mouse.up();
  await page.waitForFunction((theta) => Math.abs(document.querySelector('#cad-preview').getCameraOrbit().theta - theta) > .07, before);
  const radius = await viewer.evaluate((mv) => mv.getCameraOrbit().radius);
  await page.mouse.wheel(0, -160);
  await page.waitForFunction((oldRadius) => document.querySelector('#cad-preview').getCameraOrbit().radius < oldRadius - .001, radius);
  const oldGlb = await page.locator('#downloads').getByRole('link', {name: 'GLB', exact: true}).getAttribute('href');
  const download = await page.request.get(new URL(oldGlb, base).href);
  assert.equal(download.status(), 200);
  assert.equal((await download.body()).subarray(0, 4).toString(), 'glTF');
  await page.locator('#revision-key').selectOption('length');
  await page.locator('#revision-value').fill('82');
  await page.getByRole('button', {name: 'Save correction'}).click();
  const updated = await page.locator('#review-fingerprint').textContent();
  assert.notEqual(updated, fingerprint);
  assert.equal(await viewer.count(), 0);
  assert.equal(await page.locator('#downloads a').count(), 0);
  assert.equal((await page.request.get(new URL(oldGlb, base).href)).status(), 404);
  await page.setViewportSize({width: 390, height: 844});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  console.log('Accepted GLB orbit, zoom and dimensions verified (metres):', dimensions);
  console.log('Correction revoked old downloads; mobile viewport fits.');
}

async function acceptance(page, workspace) {
  const repo = fileURLToPath(new URL('../', import.meta.url));
  const venv = join(repo, '.venv/bin/python');
  const python = process.env.CAD_PYTHON || (existsSync(venv) ? venv : 'python3');
  const helper = join(repo, 'tests/ui_browser_fixture.py');
  const exec = promisify(execFile);
  const invoke = (command, ...args) => exec(python, [helper, command, ...args], {cwd: repo, timeout: 45000});
  const staging = await mkdtemp(join(workspace, 'browser-acceptance-'));
  const source = (name) => page.getByRole('img', {name, exact: true});
  const noDownloads = async () => {
    assert.equal(await page.locator('#downloads a, a[href*="/artifacts/"][href$="/download"]').count(), 0);
    assert.equal(await page.locator('#cad-preview').count(), 0);
  };
  try {
    await invoke('make-pdfs', staging);
    for (const [kind, files] of [
      ['plate', [join(repo, 'src/cad_generate/ui_assets/demo/mounting_plate.png')]],
      ['block', ['block-top.pdf', 'block-side.pdf'].map((name) => join(staging, name))],
    ]) {
      if (kind === 'block') await page.getByRole('button', {name: 'New project'}).click();
      const method = page.getByLabel('Interpretation method', {exact: true});
      assert.equal(await method.inputValue(), 'external_agent');
      await page.locator('#drawing-files').setInputFiles(files);
      await page.getByLabel('CAD request', {exact: true}).fill(`Reconstruct the dimensioned ${kind}.`);
      await page.getByRole('button', {name: 'Save drawing project', exact: true}).click();
      await page.waitForURL(/#project-[a-f0-9]{32}$/);
      const projectId = new URL(page.url()).hash.slice('#project-'.length);
      await page.getByRole('heading', {name: 'Hand off to a connected MCP agent'}).waitFor();
      assert.equal(await page.locator('#handoff-project-id').textContent(), projectId);
      const outputs = page.locator('#actions p').filter({hasText: 'Required proposal outputs:'}).locator('code');
      assert.deepEqual((await outputs.textContent()).split(', ').sort(),
        ['cadquery_script', 'dxf', 'glb', 'model_spec', 'step', 'stl']);
      const sheet = page.getByLabel('Source sheet', {exact: true});
      if (kind === 'plate') {
        await source('mounting_plate.png').waitFor();
      } else {
        await source('block-top.pdf, page 1').waitFor();
        assert.match(await page.locator('#source-meta').textContent(), /sheet_1 .*Page 1 of 1/);
        await sheet.selectOption('sheet_2');
        await source('block-side.pdf, page 1').waitFor();
        assert.match(await page.locator('#source-meta').textContent(), /sheet_2 .*Page 1 of 1/);
      }
      const approval = page.getByRole('button', {name: 'Approve & generate', exact: true});
      await noDownloads();
      assert.equal(await approval.count(), 0);
      await invoke('handoff', workspace, staging, projectId, kind);
      await page.getByRole('button', {name: 'Refresh projects', exact: true}).click();
      if (kind === 'plate') {
        await page.getByLabel('Value (mm)', {exact: true}).fill('6');
        await page.getByRole('button', {name: 'Submit answer', exact: true}).click();
      } else {
        for (const [id, filename] of [['sheet_1', 'block-top.pdf'], ['sheet_2', 'block-side.pdf']]) {
          await page.getByRole('button', {name: `${id} · page 1`, exact: true}).first().click();
          await source(`${filename}, page 1`).waitFor();
          assert.equal(await sheet.inputValue(), id);
        }
      }
      await approval.waitFor();
      assert.match(await page.locator('#review-fingerprint').textContent(), /^[a-f0-9]{64}$/);
      await noDownloads();
      await approval.click();

      const destination = join(staging, kind);
      await mkdir(destination);
      for (const [name, extension] of [['GLB', 'glb'], ['STL', 'stl'], ['STEP', 'step'], ['DXF section', 'dxf']]) {
        const link = page.locator('#downloads').getByRole('link', {name, exact: true});
        await link.waitFor({timeout: 60000});
        const [download] = await Promise.all([page.waitForEvent('download'), link.click()]);
        assert.match(download.suggestedFilename(), new RegExp(`\\.${extension}$`, 'i'));
        await download.saveAs(join(destination, `model.${extension}`));
        assert.equal(await download.failure(), null);
      }
      await invoke('verify', destination, kind);
      console.log(`${kind}: ${page.url()} — browser upload, test-authored stdio MCP handoff, browser approval, and four parsed anchor downloads passed.`);
    }
  } finally {
    await rm(staging, {recursive: true, force: true});
  }
}
