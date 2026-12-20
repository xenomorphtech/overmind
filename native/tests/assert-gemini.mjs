import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';

const names = ['atlas', 'birch', 'cedar'];
const results = new Set();
for (const name of names) {
  const events = JSON.parse(readFileSync(name + '.json', 'utf8'));
  const data = events.flatMap(({args, out}) => {
    try { return [{args, value: JSON.parse(out)}]; } catch { return []; }
  });
  const values = (command, op) => data.filter(({args}) =>
    args[0] === command && (!op || args[1] === op)).map(row => row.value);
  assert.ok(values('whoami').some(x => x.actor === name), name+' checked identity');
  assert.ok(values('subscribe').some(x => x.subscribed === 'frontier:F001'), name+' subscribed');
  const submission = values('frontier','submit').find(x =>
    x.actor === name && x.values.value === '3' && x.evidence.sha256);
  assert.ok(submission, name+' submitted a candidate');
  results.add(submission.experiment);
  const inbox = values('wait')[0];
  assert.equal(new Set(inbox.filter(x => x.event.frontier === 'submit').map(x => x.event.actor)).size, 3);
  assert.ok(inbox.some(x => x.event.topic === 'direct' && x.event.to === name));
  const acked = new Set(values('ack').filter(x=>x.acknowledged).map(x=>x.id));
  assert.ok(inbox.every(x => acked.has(x.id)), name+' acknowledged all observed events');
  assert.equal(new Set(values('send').map(x=>x.to)).size, 2);
}
assert.equal(results.size, 3);
console.log('All three Gemini agents submitted, received updates, messaged both peers and acknowledged deliveries.');
