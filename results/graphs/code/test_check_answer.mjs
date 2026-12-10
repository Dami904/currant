import run from './check_answer.mjs';
const ctx = 'Question: What is the maximum ticker length?\n\n<<<NOTICE: CONTESTED>>>\nThese sources disagree and nothing in them shows which is current. Do not pick a winner; report both.\n- https://x.test/a: "Maximum 5 characters."\n- https://x.test/b: "Maximum 1,000 characters."\n<<<END NOTICE>>>\n\n<<<DOCUMENT 1: https://x.test/a>>>\nTicker symbol. Maximum 5 characters.\n<<<END DOCUMENT 1>>>\n\n<<<DOCUMENT 2: https://x.test/b>>>\nTicker \\_symbol. Maximum  1,000 characters.\n<<<END DOCUMENT 2>>>';
const noNotice = ctx.replace(/<<<NOTICE[\s\S]*?<<<END NOTICE>>>\n\n/, '');
const ans = (o) => ({ context: ctx, verdict: 'answer', value: null, unit: null, evidence: null, contested_values: [], ...o });
const cases = {
  good_answer: [ans({ value: 5, unit: 'characters', evidence: 'Maximum 5 characters.' }), 'ok'],
  comma_number: [ans({ value: 1000, evidence: 'Ticker _symbol. Maximum 1,000 characters.' }), 'ok'],
  escaped_and_spaces: [ans({ value: 1000, evidence: 'Ticker \\_symbol. Maximum 1,000 characters.' }), 'ok'],
  wrong_number: [ans({ value: 3, evidence: 'Maximum 5 characters.' }), 'recheck'],
  invented_evidence: [ans({ value: 5, evidence: 'The limit is 5 characters.' }), 'recheck'],
  null_value: [ans({ value: null, evidence: 'Maximum 5 characters.' }), 'recheck'],
  good_contested: [ans({ verdict: 'contested', contested_values: [{ value: 5, unit: null, source: null }, { value: 1000, unit: null, source: null }] }), 'ok'],
  contested_invented: [ans({ verdict: 'contested', contested_values: [{ value: 5, unit: null, source: null }, { value: 7, unit: null, source: null }] }), 'recheck'],
  contested_no_notice: [ans({ context: noNotice, verdict: 'contested', contested_values: [{ value: 5, unit: null, source: null }] }), 'recheck'],
  unknown_passes: [ans({ verdict: 'unknown' }), 'ok'],
};
let bad = 0;
for (const [k, [inp, want]] of Object.entries(cases)) {
  const r = run(inp);
  const ok = r.case === want;
  bad += !ok;
  console.log(ok ? 'PASS' : 'FAIL', k, r.case, r.result.reviewer_note.slice(0, 100));
}
process.exit(bad ? 1 : 0);
