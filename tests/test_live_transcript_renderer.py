from pathlib import Path
import shutil
import subprocess

import pytest


def test_stale_previews_and_pending_paints_cannot_replace_final_text():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is needed for renderer regression checks')
    module = Path(__file__).resolve().parents[1] / 'voiceflow/web/ui/live_transcript.js'
    script = r'''
const assert = require('node:assert/strict');
const Renderer = require(process.argv[1]);
const element = {textContent:'', classList:{remove(){}, toggle(){}}};
const renderer = new Renderer(element, 10000);
renderer.preview({session_id:'a', revision:2, text:'new preview'});
renderer.preview({session_id:'a', revision:1, text:'stale preview'});
renderer.flush();
assert.equal(element.textContent, 'new preview');
renderer.preview({session_id:'a', revision:3, text:'pending preview'});
renderer.finish({session_id:'a', text:'Final output.'});
renderer.flush();
renderer.preview({session_id:'a', revision:99, text:'late preview'});
renderer.flush();
assert.equal(element.textContent, 'Final output.');
assert.equal(renderer.timer, null);
'''
    subprocess.run([node, '-e', script, str(module)], check=True, capture_output=True, text=True)


def test_interruption_keeps_latest_session_preview_even_before_paint():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is needed for renderer regression checks')
    module = Path(__file__).resolve().parents[1] / 'voiceflow/web/ui/live_transcript.js'
    script = r'''
const assert = require('node:assert/strict');
const Renderer = require(process.argv[1]);
for (const revision of [undefined, 1]) {
  const element = {textContent:'', classList:{remove(){}, toggle(){}}};
  const renderer = new Renderer(element, 10000);
  renderer.preview({session_id:'a', revision, text:'long context'});
  renderer.finish({session_id:'a', message:'The recording ended before a final transcript was ready. Try recording again.'}, true);
  assert.equal(element.textContent, 'long context');
  renderer.preview({session_id:'b', text:'next recording'});
  renderer.finish({session_id:'a', message:'late error'}, true);
  assert.equal(element.textContent, 'next recording');
  renderer.finish({session_id:'b', message:'connection interrupted'}, true);
  assert.equal(element.textContent, 'next recording');
}
'''
    subprocess.run([node, '-e', script, str(module)], check=True, capture_output=True, text=True)
