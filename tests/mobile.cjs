const {chromium,webkit}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
async function run(browser, name, width, height, pwa, index) {
  const page=await browser.newPage({viewport:{width,height}, isMobile:true,hasTouch:true,deviceScaleFactor:2});
  const errors=[];
  page.on('pageerror', e=>errors.push(e.message));
  page.setDefaultTimeout(7500);
  await page.addInitScript(v=>Object.defineProperty(navigator,'standalone',{value:v}),pwa);
  const el=selector=>page.locator(selector);
  const shot=async label=>{
    if(width===390 && pwa) await page.screenshot({path:'proof/'+name+'-'+label+'.png'});
  };
  if(index===0){
    await page.route('**/api/summary?*',async route=>{
      const response=await route.fetch();
      const data=await response.json();
      data.settings.tank_capacity_l='';
      data.fuel_estimate=null;
      await route.fulfill({response,json:data});
    },{times:1});
  }
  await page.goto('http://127.0.0.1:8971');
  if(index===0){
    await el('#capacityLink').click();
    await el('#setTankCapacity').waitFor();
    assert.equal(await el('#setTankCapacity').inputValue(),'');
    await el('#setTankCapacity').fill('50');
    await page.getByText('Instellingen opslaan',{exact:true}).click();
  }
  await page.waitForFunction(()=>document.querySelector('#tankEstimate').textContent.includes('L ('));
  await shot('dashboard');
  const tab=el('.bottom-nav [data-view="fuel"]');
  await tab.click();
  const close=()=>el('#fuelModal .close').click();
  await close();
  assert.equal(await tab.getAttribute('aria-current'),'page');
  const rows=el('#fuelHistory .event');
  const before=await rows.count();
  assert.equal(before,7+index);
  assert(await rows.first().isVisible());
  assert(!await el('.vehicle-dashboard').isVisible());
  const firstBox=await rows.first().boundingBox();
  assert(firstBox.y>=0 && firstBox.y+firstBox.height<height-60,JSON.stringify(firstBox));
  const open=()=>page.getByText('Nieuwe tankbeurt',{exact:true}).click();
  await open();
  const scan=async()=>{
    const chooser=page.waitForEvent('filechooser');
    await el('#scanFuel').click();
    await (await chooser).setFiles('data/receipts/fuel_1.jpg');
    await el('#fuelPrompt').waitFor();
  };
  assert.equal(await el('#fuelCamera').getAttribute('capture'),'environment');
  await el('#fuelStation').fill('Teststation');
  const cancelled=page.waitForEvent('filechooser');
  await el('#scanFuel').click();
  await (await cancelled).setFiles([]);
  assert(!await el('#fuelPrompt').isVisible());
  assert.equal(await el('#fuelStation').inputValue(),'Teststation');
  await scan();
  await shot('koppelen');
  await el('#fuelPrompt').getByText('Nee').click();
  assert.equal(await el('#fuelStation').inputValue(),'Teststation');
  assert.equal(await el('#scanStatus').innerText(),'');
  await scan();
  await el('#fuelPrompt').getByText('Ja').click();
  await page.getByText(/Bon klaar/).waitFor();
  await close();
  assert.equal(await rows.count(),before);
  await open();
  assert.equal(await el('#scanStatus').innerText(),'');
  await el('#fuelOdo').fill(String(3200+index*500));
  await el('#fuelLitersInput').fill('3000');
  await el('#fuelPriceInput').fill('2000');
  await el('#fuelDate').fill('2026-03-08T'+String(10+index)+':00');
  await scan();
  await el('#fuelPrompt').getByText('Ja').click();
  await page.getByText(/Bon klaar/).waitFor();
  if(index===0){
    await page.route('**/api/fuel',route=>route.fulfill({status:503,json:{error:'Testfout'}}),{times:1});
    await el('#fuelSaveButton').click();
    await page.getByText('Testfout',{exact:true}).waitFor();
    assert(await el('#fuelModal').isVisible());
    assert.equal(await rows.count(),before);
  }
  await el('#fuelSaveButton').evaluate(b=>{b.click();b.click()});
  await rows.nth(before).waitFor();
  await page.reload();
  await rows.nth(before).waitFor();
  assert.equal(await rows.count(),before+1);
  assert(await rows.first().isVisible());
  assert.equal(await tab.getAttribute('aria-current'),'page');
  const href=await rows.first().getByText('Bon bekijken').getAttribute('href');
  assert.notEqual(href,await rows.nth(1).getByText('Bon bekijken').getAttribute('href'));
  const receipt=await page.request.get(new URL(href,page.url()).href);
  assert.equal(receipt.headers()['content-type'],'image/jpeg');
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  await shot('tanken');
  assert.deepEqual(errors,[]);
  console.log('PASS',name,width,pwa);
  await page.close();
}
(async()=>{
  fs.mkdirSync('proof',{recursive:true});
  let index=0;
  for (const engine of [chromium,webkit]){
    const browser=await engine.launch();
    try {
      for (const [w,h] of [[390,844],[375,667],[820,1180]])
        for(const pwa of [false,true]) await run(browser,engine.name(),w,h,pwa,index++);
    } finally {await browser.close()}
  }
})().catch(e=>{console.error(e);process.exitCode=1});
