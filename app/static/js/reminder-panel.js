// The shared payment reminder panel (templates/_reminder_panel.html). Self-contained so it also runs on the POS page.
// The server checks everything again; this only explains the schedule and catches mistakes early.
(function () {
  'use strict';
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const METHOD_WORDS = {internal: 'You will see it on the Dashboard and Debtors pages',
                        auto: 'The customer is emailed automatically', both: 'You will see it, and the customer is emailed automatically'};

  function iso(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
  function parse(s) { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s || ''); return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null; }
  function addDays(d, n) { const r = new Date(d); r.setDate(r.getDate() + n); return r; }
  function nice(d) { return d.getDate() + ' ' + MONTHS[d.getMonth()] + ' ' + d.getFullYear(); }
  function today() { const t = new Date(); return new Date(t.getFullYear(), t.getMonth(), t.getDate()); }
  // Automatic emails go Monday to Saturday only; a date that has passed is handled at the next sending day.
  function sendDay(due) { let d = due < today() ? today() : due; while (d.getDay() === 0) d = addDays(d, 1); return d; }

  function parts(el) {
    const get = k => el.querySelector('[data-rp="' + k + '"]');
    return {first: get('first'), firstDate: get('first_date'), nextDate: get('next_date'), repeat: get('repeat'),
            repeatDays: get('repeat_days'), method: get('method'), box: get('consent_box'), text: get('consent_text'),
            label: get('consent_label'), consent: get('consent'), email: get('consent_email'), preview: get('preview')};
  }
  function purchaseDate(el) {
    const input = el.dataset.purchase ? document.querySelector(el.dataset.purchase) : null;
    return parse(input && input.value) || today();
  }
  function repeatDays(el, p) {
    const kind = p.repeat.value;
    if (kind === 'once') return 0;
    if (kind === 'custom') return parseInt(p.repeatDays.value, 10);
    if (kind === '') return parseInt(el.dataset.currentRepeat || '0', 10);
    return parseInt(el.dataset.repeatDays, 10);
  }
  function dueDate(el, p) {
    if (el.dataset.mode === 'edit') return parse(p.nextDate.value);
    if (p.first.value === 'date') return parse(p.firstDate.value);
    return addDays(purchaseDate(el), parseInt(el.dataset.firstDays, 10));
  }

  function validate(el) {
    const p = parts(el);
    if (p.method.value === 'none') return '';
    const purchase = purchaseDate(el), due = dueDate(el, p);
    if (el.dataset.mode === 'new' && p.first.value === 'date') {
      if (!due) return 'Choose the first reminder date.';
      if (due < purchase) return 'The first reminder cannot be before the purchase date.';
    }
    if (el.dataset.mode === 'edit' && due && due < purchase) return 'The next reminder cannot be before the purchase date.';
    if (p.repeat.value === 'custom') {
      const n = Number(p.repeatDays.value);
      if (!Number.isInteger(n) || n < 1 || n > 365) return 'Enter how often to repeat as a whole number of days from 1 to 365.';
    }
    return '';
  }

  function preview(el) {
    const p = parts(el), out = p.preview;
    p.firstDate && (p.firstDate.hidden = p.first.value !== 'date', p.firstDate.min = iso(purchaseDate(el)));
    p.repeatDays.hidden = p.repeat.value !== 'custom';
    out.replaceChildren();
    const error = validate(el);
    if (error) { const b = document.createElement('div'); b.className = 'rp-error'; b.textContent = error; out.append(b); return; }
    const method = p.method.value;
    if (method === 'none') { out.textContent = 'No scheduled reminders. You can still send one yourself from the Debtors page.'; return; }
    const due = dueDate(el, p);
    if (!due) { out.textContent = 'No further reminders are scheduled.'; return; }
    const days = repeatDays(el, p);
    const lines = [];
    const after = Math.round((due - purchaseDate(el)) / 86400000);
    lines.push((el.dataset.mode === 'edit' ? 'Next reminder: ' : 'First reminder: ') + nice(due) +
               (el.dataset.mode === 'new' ? ' (' + after + ' day' + (after === 1 ? '' : 's') + ' after purchase)' : '') + '. ' +
               METHOD_WORDS[method] + '.');
    lines.push(days ? 'Then every ' + days + ' days after each successful reminder, while unpaid.' : 'Once only: no further scheduled reminders after it succeeds.');
    if (method !== 'internal') {
      const sd = sendDay(due), time = el.dataset.sendTime || '09:00';
      lines.push(iso(sd) === iso(due)
        ? 'The email may go out at ' + time + ' on ' + DAYS[sd.getDay()] + ' ' + nice(sd) + ', when automatic emails are on and the customer agreed.'
        : 'The scheduled date stays ' + nice(due) + '; the email may go out on the next sending day, ' + DAYS[sd.getDay()] + ' ' + nice(sd) + ' at ' + time + ' (Monday to Saturday only).');
    }
    lines.forEach(t => { const d = document.createElement('div'); d.textContent = t; out.append(d); });
  }

  let timer = null;
  async function consent(el) {
    const p = parts(el);
    if (!['auto', 'both'].includes(p.method.value)) { p.box.hidden = true; p.consent.checked = false; return; }
    const q = new URLSearchParams();
    const customer = el.dataset.customer ? document.querySelector(el.dataset.customer) : null;
    const email = el.dataset.email ? document.querySelector(el.dataset.email) : null;
    if (el.dataset.debtorId && !(email && email.value !== email.defaultValue)) q.set('debtor_id', el.dataset.debtorId);
    else if (customer && customer.value) q.set('customer_id', customer.value);
    else q.set('email', email ? email.value : '');
    let d;
    try {
      const r = await fetch('/debtors/reminder-consent?' + q.toString(), {credentials: 'same-origin'});
      d = await r.json();
    } catch (e) { p.box.hidden = false; p.label.hidden = true; p.text.textContent = 'Consent could not be checked. You can still save; automatic emails wait until consent is recorded.'; return; }
    el.dataset.sendTime = d.send_time || '09:00';
    const words = [];
    if (!d.valid_email) {
      words.push('No valid email address is saved, so this customer cannot be emailed automatically.' + (p.method.value === 'both' ? ' You will still be reminded.' : ''));
      p.label.hidden = true; p.consent.checked = false;
    } else if (d.consent.status === 'given') {
      words.push('Email: ' + d.email + '. ' + d.consent.text);
      p.label.hidden = true; p.consent.checked = false;
    } else {
      words.push('Email: ' + d.email + '. ' + d.consent.text + ' Automatic emails wait until the customer agrees.');
      p.email.textContent = d.email; p.label.hidden = false;
    }
    if (!d.delivery_ready) words.push('Automatic delivery is not available right now: ' + d.delivery_problem + ' Saving still works.');
    p.text.textContent = words.join(' ');
    p.box.hidden = false;
    preview(el);
  }
  function refresh(el) { preview(el); clearTimeout(timer); timer = setTimeout(() => consent(el), 250); }

  function init(el) {
    if (el.dataset.rpReady) return;
    el.dataset.rpReady = '1';
    el.addEventListener('change', () => refresh(el));
    el.addEventListener('input', () => preview(el));
    ['purchase', 'email', 'customer'].forEach(k => {
      const target = el.dataset[k] ? document.querySelector(el.dataset[k]) : null;
      if (target) { target.addEventListener('change', () => refresh(el)); target.addEventListener('input', () => refresh(el)); }
    });
    const form = el.closest('form');
    if (form) form.addEventListener('submit', e => {
      if (el.closest('[hidden]') || el.disabled) return;
      const error = validate(el);
      if (error) { e.preventDefault(); preview(el); el.scrollIntoView({block: 'center'}); }
    });
    refresh(el);
  }

  function value(el) {
    const p = parts(el), v = {rem_repeat: p.repeat.value, rem_repeat_days: p.repeatDays.value, rem_method: p.method.value,
                              rem_consent: p.consent.checked && !p.label.hidden && !p.box.hidden};
    if (p.first) { v.rem_first = p.first.value; v.rem_first_date = p.firstDate.value; }
    if (p.nextDate) v.rem_next_date = p.nextDate.value;
    return v;
  }

  // Back to the shop defaults (the POS reuses one panel for many sales). Consent is never kept ticked.
  function reset(el) {
    el.querySelectorAll('select').forEach(s => { [...s.options].forEach(o => { o.selected = o.defaultSelected; }); });
    el.querySelectorAll('input').forEach(i => { if (i.type === 'checkbox') i.checked = false; else i.value = i.defaultValue; });
    refresh(el);
  }

  window.ReminderPanel = {init, refresh, validate, value, reset,
                          initAll: () => document.querySelectorAll('[data-reminder-panel]').forEach(init)};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', window.ReminderPanel.initAll);
  else window.ReminderPanel.initAll();
})();
