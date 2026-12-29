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
  assert.equal(await el('#lastOilDate').getAttribute('datetime'),'2025-01-10');
  assert.match(await el('#lastOilDistance').innerText(),/km geleden/);
  assert(await el('.oil-last').evaluate(e=>e.scrollWidth<=e.clientWidth));
  await page.evaluate(()=>{
    const saved=DATA.oil_insight;
    DATA.oil_insight={...saved,warning_label:'Onder minimum',since_ok_km:null};
    renderVehicleDashboard();
  });
  assert.match(await el('#oilDashboardWarning').innerText(),/Onder minimum/);
  assert.equal(await el('#lastOilDistance').innerText(),'Afstand onbekend');
  await page.evaluate(()=>{DATA.oil_insight={};renderVehicleDashboard()});
  assert.equal(await el('#lastOilDistance').innerText(),'');
  await page.evaluate(()=>reloadData());
  await el('#lastOilDate[datetime]').waitFor();
  assert.match(await el('#rangeKm').innerText(),/± \d+/);
  assert(!await el('#heroConsumption,#sinceFull').count());
  assert(await el('.brand-mark img').evaluate(i=>i.complete&&i.naturalWidth===192));
  const odo=await el('#odometer').boundingBox(),range=await el('#rangeKm').boundingBox();
  assert(range.x>odo.x+odo.width && Math.abs(odo.y-range.y)<3);
  const buttons=el('.dashboard-actions .trip-primary');
  assert.equal(await buttons.count(),2);
  const second=await buttons.last().boundingBox(),nav=await el('.bottom-nav').boundingBox();
  assert(second.y+second.height<=nav.y+1,JSON.stringify({height,second,nav}));
  await buttons.first().click();
  await el('#pdfYear').fill('2026');
  await el('#pdfMonth').selectOption('2');
  const review=el('#reportResults');
  await review.locator('summary').filter({hasText:'0,0 km afstand (2)'}).waitFor();
  await review.getByRole('button',{name:/Stap voor stap|hervatten/}).click();
  await el('#reviewFocus').waitFor();
  await shot('controle');
  await el('#reviewFocus').getByRole('button',{name:'Volgende',exact:true}).click();
  await el('#reviewFocus').getByRole('button',{name:'Aanpassen',exact:true}).click();
  await el('#editType').selectOption('private');
  await el('#editPreview').waitFor();
  await el('#tripEditModal .close').click();
  if(index===0){
    for(const action of ['Opgelost','Heropenen']){
      if(action==='Heropenen'){
        await review.getByText('Afgehandeld 1').click();
        await review.locator('summary').first().click();
      }
      page.once('dialog',d=>d.accept('Test'));
      await review.getByRole('button',{name:action,exact:true}).click();
      await review.getByText(action==='Opgelost'?'Afgehandeld 1':'Afgehandeld 0').waitFor();
    }
    for(const format of ['pdf','csv']){
      const url='http://127.0.0.1:8971/api/business.'+format+'?period=month&year=2026&month=2';
      assert.equal((await page.request.get(url)).status(),409);
      const exported=await page.request.get(url+'&allow_warnings=true');
      assert.equal(exported.status(),200);
      assert((await exported.body()).length>100);
    }
  }
  await el('#pdfPeriodModal .close').click();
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
    await el('#fuelSaveButton').click();
    await el('#needReceipt').getByText('Camera openen').click();
    await (await chooser).setFiles('data/receipts/fuel_1.jpg');
    await el('#fuelPrompt').waitFor();
  };
  assert.equal(await el('#fuelCamera').getAttribute('capture'),'environment');
  await el('#fuelStation').fill('Teststation');
  const cancelled=page.waitForEvent('filechooser');
  await el('#fuelSaveButton').click();
    await el('#needReceipt').getByText('Camera openen').click();
  await (await cancelled).setFiles([]);
  assert(!await el('#fuelPrompt').isVisible());
  assert.equal(await el('#fuelStation').inputValue(),'Teststation');
  await scan();
  await shot('koppelen');
  await el('#fuelPrompt').getByRole('button',{name:'Nee',exact:true}).click();
  assert.equal(await el('#fuelStation').inputValue(),'Teststation');
  assert.equal(await el('#scanStatus').innerText(),'');
  assert.equal(await el('#scanFuel').count(),0);
  assert.equal(await el('#fuelSaveButton').innerText(),'OPSLAAN');
  assert.equal(await rows.count(),before);
  await el('#fuelOdo').fill(String(3200+index*500));
  await el('#fuelLitersInput').fill('3000');
  await el('#fuelPriceInput').fill('2000');
  await el('#fuelDate').fill('2026-03-08T'+String(8+index).padStart(2,'0')+':00');
  await el('#fuelSaveButton').click();
  await el('#needReceipt').waitFor();
  await shot('verplicht');
  await el('#needReceipt').getByText('Annuleren').click();
  assert.equal(await rows.count(),before);
  if(index===0)await page.route('**/api/fuel',route=>route.fulfill({status:503,json:{error:'Testfout'}}),{times:1});
  await scan();
  await el('#fuelPrompt').getByRole('button',{name:'Ja',exact:true}).click();
  if(index===0){
    await page.getByText('Testfout',{exact:true}).waitFor();
    assert(await el('#fuelModal').isVisible());
    assert.equal(await rows.count(),before);
    await el('#fuelSaveButton').evaluate(b=>{b.click();b.click()});
  }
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
  await page.evaluate(()=>openSettings());
  await el('#dailyToday').click();
  await page.waitForFunction(()=>document.querySelector('#dailyResult').textContent.includes('staan in Drive'));
  assert.match(await el('#dailyLast').innerText(),/om [0-9]{2}:[0-9]{2}/);
  assert.match(await el('#dailyNext').innerText(),/23.59/);
  assert.equal(await el('#dailyFolder').getAttribute('href'),'https://drive.google.com/drive/folders/demo');
  await el('#dailyCard').evaluate(e=>e.scrollIntoView({block:'center'}));
  await shot('drive');
  page.once('dialog', d=>d.accept());
  await el('#dailyMissing').click();
  await page.waitForFunction(()=>document.querySelector('#dailyResult').textContent.includes('Dagen aangevuld: 3'));
  assert(await el('#dailyCard').evaluate(e=>e.scrollWidth<=e.clientWidth));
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
      for (const [w,h] of [[390,844],[375,667],[430,932],[820,1180]])
        for(const pwa of [false,true]) await run(browser,engine.name(),w,h,pwa,index++);
    } finally {await browser.close()}
  }
})().catch(e=>{console.error(e);process.exitCode=1});
