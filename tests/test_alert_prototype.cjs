const { test } = require('node:test');
const assert = require('node:assert/strict');
const { capturePreferences, eligibleEvents } = require('../web/alert-prototype.js');

test('only new matching verified fixture changes can be previewed, and stopping prevents later previews', () => {
  const selectedTypes = ['report'];
  const captured = capturePreferences('Southwark', selectedTypes);
  selectedTypes.push('correction');
  assert.deepEqual(captured, { borough: 'Southwark', types: ['report'] });
  const pref = { ...captured, following: true, paused: false };
  const seen = new Set();
  const event = { id: 'one', borough: 'Southwark', type: 'report', material: true, date: '2027-01-01', sourceUrl: 'https://example.org/evidence' };
  const cases = [event, {...event}, {...event, id:'unchanged', material:false}, {...event, id:'failed', failed:true}, {...event, id:'other', borough:'Wandsworth'}, {...event, id:'no-source', sourceUrl:''}];
  assert.deepEqual(eligibleEvents(cases, pref, seen).map(e => e.id), ['one']);
  assert.deepEqual(eligibleEvents(cases, pref, seen), []);
  const next = {...event, id:'two'};
  assert.deepEqual(eligibleEvents([next], {...pref, paused:true}, seen), []);
  assert.deepEqual(eligibleEvents([next], {...pref, following:false}, seen), []);
  assert.deepEqual(eligibleEvents([next], pref, seen).map(e => e.id), ['two']);
});
