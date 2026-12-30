const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');
const {resolve} = require('node:path');

const source = readFileSync(resolve(__dirname, '../../index.html'), 'utf8');
const functions = [
  source.slice(source.indexOf('function storyFrequencyMode()'), source.indexOf('function pickDelay()')),
  source.slice(source.indexOf('function supplementalFits('), source.indexOf('function endTrip()')),
].join('\n');

function scheduler(mode = 1) {
  const heard = [];
  const ctx = {
    P: {mode}, trialMode: false, restorationPending: false, active: null, preview: false,
    started: true, liveJourney: false, simTestRate: 1, quiet: 0, wait: 300, queue: [],
    marks: [], prepared: [], pace: 3, blocked: false, auto: true, seen: new Set(),
    mystery: () => false, fiction: () => false, on: name => ({auto: ctx.auto, blocked: ctx.blocked})[name],
    idx: () => ctx.pace, waitFor: message => message, timed: p => p,
    begin: p => heard.push(p.key), avgSpeed: () => 65, val: () => 100, $: () => ({value: 2}),
    cueLength: () => 0, radius: () => 100, ridge: () => 200, included: () => true,
    geography: () => ctx.marks, automaticStoryAllowed: () => true,
    skipStory: () => false, eligibleText: () => true,
  };
  vm.createContext(ctx);
  vm.runInContext(functions, ctx);
  return {ctx, heard};
}

test('frequency settings expose the requested quiet ranges', () => {
  const {ctx} = scheduler();
  const windows = Array.from({length: 5}, (_, i) => ctx.storyQuietWindow(i));
  assert.equal(JSON.stringify(windows), JSON.stringify([null, [480, 720], [480, 720], [240, 360], [120, 180]]));
});

test('supplemental narration waits, respects pause controls and never overtakes a marker', () => {
  const {ctx, heard} = scheduler();
  ctx.queue.push({key: 'territory', marker: false, line: 'Travelers share the spare bench.'});
  ctx.quiet = 299;
  ctx.schedule();
  ctx.quiet = 300;
  ctx.blocked = true;
  ctx.schedule();
  ctx.blocked = false;
  ctx.active = {};
  ctx.schedule();
  ctx.active = null;
  ctx.queue.push({key: 'physical', marker: true});
  ctx.schedule();
  assert.deepEqual(heard, ['physical']);
  ctx.queue.pop();
  ctx.schedule();
  assert.deepEqual(heard, ['physical', 'territory']);
});

test('imminent physical markers hold the gap, but non-collectible geography does not', () => {
  const {ctx, heard} = scheduler(0);
  ctx.queue.push({key: 'region', marker: false, line: 'Travelers share the spare bench.'});
  ctx.quiet = 301;
  ctx.marks.push({s: {key: 'crossing', pilotStories: [{regional: false}]}, i: 0, gap: 10, delta: 300});
  ctx.schedule();
  assert.deepEqual(heard, []);
  ctx.marks[0].s.pilotStories[0].regional = true;
  ctx.schedule();
  assert.deepEqual(heard, ['region']);
});

test('Mile Markers Only disables supplements without disabling physical markers', () => {
  const {ctx, heard} = scheduler();
  ctx.pace = 0;
  ctx.quiet = 1000;
  ctx.queue = [{key: 'territory', marker: false, line: 'A brief story.'}];
  ctx.schedule();
  ctx.queue.push({key: 'physical', marker: true});
  ctx.schedule();
  assert.deepEqual(heard, ['physical']);
});

test('Create still waits for its own markers', () => {
  const {ctx, heard} = scheduler(2);
  ctx.quiet = 1000;
  ctx.queue = [{key: 'territory', marker: false, line: 'A brief story.'}];
  ctx.schedule();
  assert.deepEqual(heard, []);
});
