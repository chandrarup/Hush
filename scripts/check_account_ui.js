// Run with playwright-cli run-code --filename=scripts/check_account_ui.js
// Open the design preview first: python3 scripts/preview_account_ui.py
async page => {
  const origin = new URL(page.url()).origin;
  const context = await page.context().browser().newContext({viewport:{width:1280,height:900}});
  const tab = await context.newPage();
  const errors = [];
  tab.on('pageerror', error => errors.push(error.message));
  const entries = Array.from({length:30}, (_,i)=>({id:i+1,ts:new Date().toISOString(),raw:'sample words',clean:'Sample words.',level:'light',words:2}));
  const state = {status:'idle',hotkey:'ctrl_l',cleanup_level:'light',live_sessions:[],desktop_account:{connected:true,connecting:false,expires_at:Date.now()/1000+86400}};
  await tab.route('**/status',r=>r.fulfill({json:state}));
  await tab.route('**/history?*',r=>r.fulfill({json:entries}));
  await tab.route('**/stats',r=>r.fulfill({json:{total_words:60,avg_wpm:120,active_days:1}}));
  const checks=[];
  function check(condition, name) { if(!condition) throw new Error(name); checks.push(name); }
  try {
    await tab.goto(origin+'/');
    await tab.waitForFunction(()=>document.querySelector('#stat-words').textContent==='60');
    check(await tab.locator('.topbar #desktop-account-status').isVisible(),'Connection status is inside the header');
    check(await tab.locator('#account-indicator').evaluate(el=>getComputedStyle(el,'::before').backgroundColor)==='rgb(52, 199, 89)','Connected indicator is green');
    const scroll = await tab.evaluate(async()=>{
      const p=document.querySelector('#page-home');p.scrollTop=300;const before=p.scrollTop;
      handleServerEvent({type:'partial_transcript',session_id:'s1',text:'hello there'});
      handleServerEvent({type:'new_entry',entry:{id:900,ts:new Date().toISOString(),raw:'another sample',clean:'Another sample.',level:'light',words:2}});
      await new Promise(requestAnimationFrame); return {before,after:p.scrollTop};
    });
    check(scroll.before===300 && scroll.after===300,'Live text and new history preserve scroll position');
    state.status='processing';state.live_sessions=[{session_id:'s1',status:'processing',partial:'hello there',seconds:1}];
    await tab.evaluate(()=>handleServerEvent({type:'final_transcript',session_id:'s1',text:'Hello there.'}));
    await tab.waitForTimeout(150);
    await tab.evaluate(()=>handleServerEvent({type:'partial_transcript',session_id:'s1',text:'hello there'}));
    check(await tab.locator('#live-transcript').innerText()==='Hello there.','Final text survives a delayed status response and stale partial');
    await tab.setViewportSize({width:390,height:844});
    check(await tab.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Dashboard fits a narrow screen');
    await tab.route('**/account/session',r=>r.fulfill({json:{connected:false,dashboard:true}}));
    await tab.goto(origin+'/account');
    await tab.locator('#account-login').waitFor({state:'visible'});
    check(await tab.locator('#account-heading').innerText()==='Sign in to Hush','Account login has a clear heading');
    check(await tab.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Account card fits a narrow screen');
    await tab.unroute('**/account/session');
    await tab.route('**/account/session',r=>r.fulfill({json:{connected:true,dashboard:true}}));
    await tab.goto(origin+'/account?mode=connect#port=57403&state='+'s'.repeat(43)+'&challenge='+'c'.repeat(43));
    await tab.locator('#account-desktop').waitFor({state:'visible'});
    check(await tab.locator('#account-heading').innerText()==='Connect your Mac','Mac handoff has a clear heading');
    await tab.goto(origin+'/connection');
    check(await tab.locator('h1').innerText()==='Return to Hush','Callback explains the next step');
    check(errors.length===0,'No browser script errors');
    return {passed:checks.length,checks};
  } finally { await context.close(); }
}
