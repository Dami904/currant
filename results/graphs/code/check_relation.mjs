export default function run(input) {
  // Code check of the first answer, no stricter than Currant's own: quotes must be page text
  // (up to whitespace runs and markdown backslash escapes); a dated basis needs an ISO date in
  // each date quote. It also flags a page sentence that reads like a replacement of one of the
  // two values when the first answer found no order. Either way it only asks for a second look.
  const squash = (s) => String(s || '').replace(/\\(?=[^\w\s])/g, '').replace(/\s+/g, ' ').trim();
  const ctx = String(input.context || '');
  const page = (label) => {
    const m = ctx.split('<<<BEGIN PAGE ' + label + '>>>')[1];
    return m ? m.split('<<<END PAGE ' + label + '>>>')[0] : '';
  };
  const a = squash(page('A')), b = squash(page('B'));
  const iso = /\b\d{4}-\d{2}-\d{2}\b/;
  const issues = [];
  if (input.relation === 'supersedes') {
    if (input.basis === 'explicit_text') {
      const q = squash(input.ordering_quote);
      if (!q || (!a.includes(q) && !b.includes(q))) issues.push('ordering_quote is not copied exactly from page A or page B');
    } else if (input.basis === 'dated') {
      const qa = squash(input.date_quote_a), qb = squash(input.date_quote_b);
      if (!qa || !a.includes(qa)) issues.push('date_quote_a is not copied exactly from page A');
      if (!qb || !b.includes(qb)) issues.push('date_quote_b is not copied exactly from page B');
      if (qa && !iso.test(qa)) issues.push('date_quote_a has no YYYY-MM-DD date');
      if (qb && !iso.test(qb)) issues.push('date_quote_b has no YYYY-MM-DD date');
    } else {
      issues.push('supersedes needs basis explicit_text or dated');
    }
  } else {
    const values = [];
    for (const m of ctx.matchAll(/^\s*value: (.*)$/gm)) for (const n of m[1].matchAll(/\d+(?:\.\d+)?/g)) values.push(n[0]);
    const cue = /(replac|previous|previously|formerly|was changed|changed from|no longer|used to be|deprecated|superseded|instead of)/i;
    const sentences = (a + ' ' + b).split(/(?<=[.!?])\s+/);
    const hits = sentences.filter((s) => cue.test(s) && values.some((v) => new RegExp('(^|[^\\d.])' + v.replace('.', '\\.') + '([^\\d]|$)').test(s))).slice(0, 3);
    if (hits.length) issues.push('the pages contain sentences that may say one of the two values replaced the other: ' + hits.map((s) => JSON.stringify(s.slice(0, 300))).join(' '));
  }
  if (issues.length === 0) return { result: { reviewer_note: '' }, case: 'ok' };
  return { result: { reviewer_note: 'A code check of a first answer found: ' + issues.join('; ') + '. Decide again from the pages alone, by the rules; copy any quote exactly.' }, case: 'recheck' };
}
