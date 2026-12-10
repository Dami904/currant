export default function run(input) {
  // Code check of the first answer, no stricter than Currant's own: an answer's evidence must be
  // text of the documents (up to whitespace runs and markdown backslash escapes) and must contain
  // its value; contested values must be numbers written in the CONTESTED notice, which Currant's
  // code writes from verified quotes. A failed check only asks for a second look.
  // A backslash before any ASCII punctuation (Python's string.punctuation, `_` included) is a
  // markdown escape, as in Currant's own locate().
  const squash = (s) => String(s || '').replace(/\\(?=[!-\/:-@\[-`{-~])/g, '').replace(/\s+/g, ' ').trim();
  const ctx = String(input.context || '');
  const numbers = (s) => [...String(s || '').matchAll(/\d[\d,]*(?:\.\d+)?/g)].map((m) => Number(m[0].replace(/,/g, '')));
  const close = (a, b) => Math.abs(a - b) <= 1e-9 * Math.max(1, Math.abs(a), Math.abs(b));
  const issues = [];
  if (input.verdict === 'answer') {
    const ev = squash(input.evidence);
    if (!ev) issues.push('the answer gives no evidence sentence');
    else if (!squash(ctx).includes(ev)) issues.push('the evidence is not copied exactly from the documents');
    if (typeof input.value !== 'number' || !Number.isFinite(input.value)) issues.push('an answer needs a single finite number in value');
    else if (ev && !numbers(ev).some((n) => close(n, input.value))) issues.push('the value ' + input.value + ' is not written in the evidence sentence');
  } else if (input.verdict === 'contested') {
    const notice = (ctx.split('<<<NOTICE: CONTESTED>>>')[1] || '').split('<<<END NOTICE>>>')[0];
    if (!notice) issues.push('there is no CONTESTED notice in the documents');
    else {
      const quoted = numbers(notice);
      const missing = (input.contested_values || []).filter((v) => !quoted.some((n) => close(n, v.value)));
      if (!(input.contested_values || []).length) issues.push('contested lists no values');
      if (missing.length) issues.push('these contested values are not in the notice: ' + missing.map((v) => v.value).join(', '));
    }
  }
  if (issues.length === 0) return { result: { reviewer_note: '' }, case: 'ok' };
  return { result: { reviewer_note: 'A code check of a first answer found: ' + issues.join('; ') + '. Answer again from the documents alone, by the rules; copy the evidence sentence exactly.' }, case: 'recheck' };
}
