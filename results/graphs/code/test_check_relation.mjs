import run from './check_relation.mjs';
const ctx='Claim A (page A, https://x.test/a):\n  sentence: Ticker symbol of the primary token. Maximum 5 characters.\n  about: Ticker / max length\n  value: 5 characters\n\nClaim B (page B, https://x.test/b):\n  sentence: Maximum 50 characters.\n  about: Ticker / max length\n  value: 50 characters\n\n<<<BEGIN PAGE A>>>\nTicker symbol of the primary token. Maximum 5 characters.\n<<<END PAGE A>>>\n\n<<<BEGIN PAGE B>>>\n## Ticker\nMaximum 50 characters. This replaces the previous value of 5 in earlier documentation.\n<<<END PAGE B>>>';
const base={context:ctx,basis:'none',ordering_quote:null,date_quote_a:null,date_quote_b:null,explanation:'x'};
const cases={
 missed_replacement:[{...base,relation:'unrelated'},'recheck'],
 good_explicit:[{...base,relation:'supersedes',basis:'explicit_text',ordering_quote:'This replaces the previous value of 5 in earlier documentation.'},'ok'],
 escaped_quote_ok:[{...base,relation:'supersedes',basis:'explicit_text',ordering_quote:'This  replaces the previous value of 5 in\nearlier documentation.'},'ok'],
 invented_quote:[{...base,relation:'supersedes',basis:'explicit_text',ordering_quote:'This replaced the old value.'},'recheck'],
 no_cue:[{...base,context:ctx.replace(' This replaces the previous value of 5 in earlier documentation.',''),relation:'unrelated'},'ok'],
 dated_no_iso:[{...base,relation:'supersedes',basis:'dated',date_quote_a:'Ticker symbol of the primary token.',date_quote_b:'Maximum 50 characters.'},'recheck'],
 cue_other_number:[{...base,context:ctx.replace('previous value of 5','previous value of 7'),relation:'contradicts'},'ok'],
 value_15_not_5:[{...base,context:ctx.replace('previous value of 5','previous value of 15'),relation:'contradicts'},'ok'],
};
let bad=0;
for (const [k,[inp,want]] of Object.entries(cases)){ const r=run(inp); const ok=r.case===want; bad+=!ok; console.log(ok?'PASS':'FAIL',k,r.case,r.result.reviewer_note.slice(0,110)); }
process.exit(bad?1:0);
