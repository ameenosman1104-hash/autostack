(() => {
  'use strict';
  // Compact supplier invoice review. The server re-validates everything on save and again at confirmation;
  // this script only edits the draft, previews it and never selects a product on its own.
  let state = JSON.parse(document.getElementById('review-state').textContent);
  let dirty = false;
  const form = document.getElementById('review-form');
  const body = document.getElementById('review-lines');
  const lines = [];  // {row, detail, searchShown}
  const $ = id => document.getElementById(id);
  const fmt = value => Number(value).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const amount = value => value === null || value === undefined || value === '' ? null : Number(value);
  const near = (a, b) => Math.abs(a - b) <= 0.02;
  const node = (tag, className, text) => {const el = document.createElement(tag); if (className) el.className = className; if (text !== undefined) el.textContent = text; return el;};
  const changed = () => {dirty = true; $('draft-state').textContent = 'Unsaved changes'; $('draft-state').classList.add('ir-unsaved');};
  const includeVat = () => state.draft.line_totals_include_vat === true;

  function netOf(item) {
    const total = amount(item.line_total);
    if (total === null) return null;
    if (!includeVat()) return total;
    const vat = amount(item.vat);
    return vat === null ? null : total - vat;
  }

  function lineIssues(item) {
    const issues = [];
    const qty = amount(item.quantity), price = amount(item.unit_price), cost = amount(item.unit_cost), total = amount(item.line_total);
    if (qty === null || price === null || total === null || amount(item.vat) === null) issues.push('Missing quantity, unit price, line total or line VAT.');
    if (!item.product_description) issues.push('Missing description.');
    const vatIssue = vatProblem(item); if (vatIssue) issues.push(vatIssue);
    if (qty !== null && qty <= 0) issues.push('Quantity must be more than zero.');
    if ((price !== null && price < 0) || (cost !== null && cost < 0)) issues.push('Unit price cannot be negative.');
    if (!basisKnown()) {
      if (qty !== null && price !== null && total !== null) issues.push('Choose whether prices include VAT.');
    } else if (qty !== null && price !== null && total !== null && !near(qty * price, total)) {
      issues.push(`Qty × unit price is ${fmt(qty * price)}, but the line total is ${fmt(total)}.`);
    } else if (includeVat() && price !== null && amount(item.vat) !== null && total !== null && amount(item.vat) > total) {
      issues.push('The line VAT is more than the VAT-inclusive line total.');
    }
    return issues;
  }

  const resolved = (item, index) => item.match_type === 'new' || item.match_type === 'service' ||
    (item.match_type === 'existing' && !!(state.previews[index] || {}).selected_product);
  const decimalOrZero = value => amount(value) || 0;
  const cents = value => Math.round(value * 100 + 1e-7);  // epsilon: match the server's half-up rounding on exact halves

  // Mirrors allocate_discount on the server (which is authoritative): the discount is spread over eligible lines
  // in proportion to their value excluding VAT, in whole cents, with rounding cents on the largest line.
  function eligibleFor(item) {
    const scope = state.draft.discount_scope;
    if (scope === 'invoice') return true;
    if (scope === 'stock') return item.match_type !== 'service';
    if (scope === 'selected') return item.discount_applies === true;
    return false;
  }
  function split(total, weights) {
    const base = weights.reduce((a, b) => a + b, 0);
    if (!total || !base) return weights.map(() => 0);
    const shares = weights.map(w => cents(total * w / base));
    let largest = 0; weights.forEach((w, i) => {if (w > weights[largest]) largest = i;});
    shares[largest] += cents(total) - shares.reduce((a, b) => a + b, 0);
    return shares.map(c => c / 100);
  }
  function allocation() {
    const discount = decimalOrZero(state.draft.discount), discountVat = decimalOrZero(state.draft.discount_vat);
    const result = state.draft.items.map(() => ({eligible: false, share: 0, shareVat: 0}));
    const info = {discount, discountVat, eligible: [], base: null, vatBase: null, expectedVat: null, ready: false};
    if (!discount || !state.draft.discount_scope) return {lines: result, info};
    state.draft.items.forEach((item, index) => {if (eligibleFor(item)) info.eligible.push(index);});
    const nets = info.eligible.map(i => netOf(state.draft.items[i])), vats = info.eligible.map(i => amount(state.draft.items[i].vat));
    if (!info.eligible.length || nets.some(v => v === null) || vats.some(v => v === null)) return {lines: result, info};
    info.base = nets.reduce((a, b) => a + b, 0); info.vatBase = vats.reduce((a, b) => a + b, 0);
    if (discount > info.base + 0.005) return {lines: result, info};
    const shares = split(discount, nets), vatShares = split(discountVat, vats);
    let expected = 0;
    info.eligible.forEach((i, k) => {
      result[i] = {eligible: true, share: shares[k], shareVat: vatShares[k]};
      if (nets[k]) expected += shares[k] * vats[k] / nets[k];
    });
    info.expectedVat = Math.round(expected * 100 + 1e-7) / 100; info.ready = true;
    return {lines: result, info};
  }
  // Input VAT: when the business cannot claim the VAT back, stock costs include it (mirrors allocate_discount).
  const recoverable = () => state.draft.input_vat_recoverable ?? state.shop_input_vat_recoverable ?? null;
  const vatInCost = () => recoverable() === false;
  const vatMatters = () => state.draft.items.some(item => item.match_type !== 'service' && (amount(item.vat) || 0) > 0);
  // Stock cost of the whole line: excluding VAT, less its discount share; plus its VAT (less the VAT on its
  // discount share) when that VAT cannot be claimed back.
  function lineStockCost(item, mine) {
    const qty = amount(item.quantity), cost = amount(item.unit_cost);
    if (qty === null || cost === null) return null;
    let value = qty * cost - mine.share;
    if (vatInCost()) {const vat = amount(item.vat); if (vat === null) return null; value += vat - mine.shareVat;}
    return value;
  }
  function finalUnit(item, mine) {
    const qty = amount(item.quantity), total = lineStockCost(item, mine);
    if (qty === null || total === null || qty <= 0) return null;
    return Math.round(total / qty * 10000) / 10000;
  }
  const fmtCost = value => Number(value).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4});

  // ── VAT (mirrors app/services/supplier_invoice_vat.py; the server re-checks everything) ──
  const round2 = value => Math.round(value * 100 + 1e-7) / 100;
  const SOURCES = {invoice: 'From invoice', detected: 'Detected', calculated: 'Calculated', default: 'Default %', manual: 'Edited'};
  const zeroType = item => item.vat_treatment === 'zero_rated' || item.vat_treatment === 'exempt';
  const basisKnown = () => state.draft.line_totals_include_vat === true || state.draft.line_totals_include_vat === false;
  function vatFromRate(lineTotal, rate) {
    const total = amount(lineTotal), r = amount(rate);
    if (total === null || r === null || !basisKnown()) return null;
    return round2(includeVat() ? total * r / (100 + r) : total * r / 100);
  }
  // Recalculate a line's VAT from its rate. Edited amounts are never replaced; printed amounts only when the
  // rate itself is changed (force).
  function recalc(item, force) {
    if (item.vat_source === 'manual') return;
    if (!force && item.vat_source !== 'calculated') return;
    const value = vatFromRate(item.line_total, item.vat_rate);
    if (value === null) {
      // A calculated VAT whose VAT % was removed is no longer known; never keep it (that left a stray 1% behind
      // when "15" was deleted one digit at a time).
      if (item.vat_source === 'calculated' && amount(item.vat_rate) === null) {item.vat = null; item.vat_source = null;}
      return;
    }
    item.vat = value.toFixed(2); item.vat_source = 'calculated';
  }
  function vatProblem(item) {
    const rate = amount(item.vat_rate), vat = amount(item.vat);
    if (zeroType(item) && ((vat || 0) !== 0 || (rate || 0) !== 0)) return `${item.vat_treatment === 'exempt' ? 'Exempt' : 'Zero-rated'} items have no VAT; set the VAT % and VAT amount to 0.`;
    if (rate === null && vat !== null && item.vat_source === 'calculated') return 'This VAT was calculated from a VAT % that is no longer set. Enter the VAT % or the VAT amount.';
    if (rate === null || vat === null || item.vat_source === 'manual') return null;
    const expected = vatFromRate(item.line_total, rate);
    const tolerance = Math.max(0.02, (amount(item.quantity) || 0) * 0.005);
    if (expected !== null && Math.abs(expected - vat) > tolerance + 1e-9) return `Line VAT ${fmt(vat)} does not match ${rate}% of the line total (${fmt(expected)}).`;
    return null;
  }
  function sourceTag(el, source) {
    el.textContent = source ? SOURCES[source] || '' : '';
    el.className = el.className.replace(/\s*is-(auto|manual)/g, '') + (source ? (source === 'manual' ? ' is-manual' : ' is-auto') : '');
  }
  // Mirrors needs_vat_confirmation on the server, which decides whether confirmation may proceed.
  // Mirrors calculated_vat_established: calculated line VAT needs no check when the invoice prints the VAT %, the
  // price basis and the invoice VAT, and the calculated amounts add up to that printed VAT.
  function calculatedVatEstablished() {
    const draft = state.draft, vat = amount(draft.vat);
    if (draft.line_totals_include_vat_source !== 'invoice' || vat === null) return false;
    const printedDefault = draft.default_vat_rate_source === 'invoice';
    if (draft.items.some(item => item.vat_source === 'calculated' && !(item.vat_rate_source === 'invoice' || (item.vat_rate_source === 'default' && printedDefault)))) return false;
    const lineVat = draft.items.map(item => amount(item.vat));
    if (lineVat.includes(null)) return false;
    return near(lineVat.reduce((a, b) => a + b, 0) - decimalOrZero(draft.discount_vat), vat);
  }
  function vatReasons() {
    const draft = state.draft, reasons = [];
    if (draft.line_totals_include_vat_source === 'detected') {
      reasons.push(draft.supplier_charges_vat === false ? 'The invoice does not say that no VAT is charged; this was worked out from its totals.'
        : `Prices were worked out as ${includeVat() ? 'including' : 'excluding'} VAT from the invoice totals.`);
    }
    const calculated = draft.supplier_charges_vat === false || calculatedVatEstablished() ? [] : draft.items.map((item, i) => item.vat_source === 'calculated' ? String(i + 1) : null).filter(Boolean);
    if (calculated.length) reasons.push(`${calculated.length === 1 ? 'Line' : 'Lines'} ${calculated.join(', ')}: VAT was not printed and was calculated from the VAT %.`);
    draft.items.forEach((item, i) => {
      const rate = amount(item.vat_rate);
      if (item.vat_rate_source === 'detected' && rate !== null && Math.abs(rate * 2 - Math.round(rate * 2)) > 0.02) reasons.push(`Line ${i + 1}: the printed VAT works out to ${rate}%, which is unusual.`);
    });
    return reasons;
  }
  // Any change to VAT figures means the user has to look again.
  const vatTouched = () => {if (state.draft.vat_confirmed) state.draft.vat_confirmed = null;};
  function renderVatStatus(vatOk) {
    const box = $('vat-status'), reasons = vatReasons(), draft = state.draft;
    const list = box.querySelector('.ir-vat-reasons'); list.replaceChildren(...reasons.map(text => node('li', '', text)));
    const confirm = box.querySelector('.ir-vat-confirm');
    confirm.hidden = !reasons.length; $('vat_confirmed').checked = draft.vat_confirmed === true;
    const basis = draft.supplier_charges_vat === false ? 'No VAT charged' : !basisKnown() ? 'VAT basis not set' : includeVat() ? 'Prices include VAT' : 'Prices exclude VAT';
    const rate = amount(draft.default_vat_rate);
    const summary = basis + (draft.supplier_charges_vat !== false && rate !== null ? ` · ${rate}% default` : '');
    let status;
    if (!vatOk) status = ['is-bad', `${summary}. The VAT does not add up yet; see the checks below.`];
    else if (reasons.length && draft.vat_confirmed !== true) status = ['is-warn', `${summary}. Please check the VAT against the invoice:`];
    else status = ['is-ok', `${summary}. ${reasons.length ? 'VAT checked by you.' : 'VAT read from the invoice and it adds up.'}`];
    box.className = 'ir-vat-status ' + status[0];
    box.querySelector('.ir-vat-status-text').textContent = status[1];
  }
  // ── Prices. unit_price is the price as entered, on the basis chosen under "VAT" (VAT-inclusive when prices
  // include VAT). Switching the VAT option never changes it: unit_cost (excluding VAT, saved as the stock cost) is
  // always worked out from it, so VAT is never added or taken out twice.
  const round4 = value => Math.round(value * 10000 + 1e-7) / 10000;
  const priceText = value => {const r2 = round2(value); return String(Math.abs(value - r2) < 0.0005 ? r2 : round4(value));};
  const noVat = () => state.draft.supplier_charges_vat === false;
  const scannedUnit = state.draft.items.map(item => item.unit_cost);
  // Lines whose unit price was typed or saved. Others still hold the scanned unit price, which on a VAT-inclusive
  // invoice can be printed including VAT (qty × price = line total) or excluding it (qty × price = total less VAT).
  const fixedPrice = new Set();
  state.draft.items.forEach((item, index) => {if (amount(item.unit_price) !== null) fixedPrice.add(index);});
  function scannedPrice(index) {
    const item = state.draft.items[index], unit = amount(scannedUnit[index]);
    const qty = amount(item.quantity), total = amount(item.line_total), vat = amount(item.vat);
    if (unit !== null && includeVat() && qty !== null && total !== null && vat !== null && vat > 0 && total - vat > 0 &&
        near(qty * unit, total - vat) && !near(qty * unit, total)) return String(round4(unit * total / (total - vat)));
    return scannedUnit[index] ?? null;
  }
  function costFrom(item) {
    const price = amount(item.unit_price);
    if (price === null || !includeVat()) return price;
    const total = amount(item.line_total), vat = amount(item.vat);
    if (total === null || vat === null || total - vat < 0) return null;
    return total === 0 ? price : round4(price * (total - vat) / total);
  }
  function derivePrices() {
    state.draft.items.forEach((item, index) => {
      if (!fixedPrice.has(index)) item.unit_price = scannedPrice(index);
      const cost = costFrom(item);
      if (amount(item.unit_cost) !== cost) {item.unit_cost = cost === null ? null : String(cost); changed();}
    });
  }
  function renderPriceHeads() {
    const hint = !basisKnown() ? '' : noVat() ? 'no VAT' : includeVat() ? 'incl. VAT' : 'excl. VAT';
    $('unit-head').replaceChildren(document.createTextNode('Unit price '), node('span', 'ir-hint', hint));
    $('total-head').replaceChildren(document.createTextNode('Line total '), node('span', 'ir-hint', hint));
    // The scan read VAT, yet the invoice is marked as charging none: allowed only once the reviewer confirms the
    // original shows no VAT. Every figure must still reconcile with VAT at 0.
    const scanned = amount(state.scanned_vat), fix = $('scan-correction');
    fix.hidden = !(noVat() && scanned);
    fix.querySelector('span').textContent = `The original invoice shows no VAT: the scan misread VAT of ${fmt(scanned || 0)}. Correct the invoice VAT and total below to match the original.`;
    $('scan_vat_corrected').checked = state.draft.scan_vat_corrected === true;
    syncInput($('input_vat_recoverable'), recoverable() === null ? '' : String(recoverable()));
  }
  function renderUnit(index, alloc) {
    const item = state.draft.items[index], {row, detail} = lines[index];
    const input = row.querySelector('.unit-price'), alt = row.querySelector('.ir-unit-alt');
    const hint = !basisKnown() ? '' : noVat() ? ' (no VAT)' : includeVat() ? ' incl. VAT' : ' excl. VAT';
    row.querySelector('.ir-unit').dataset.label = 'Unit price' + hint;
    row.querySelector('[data-field="line_total"]').closest('td').dataset.label = 'Line total' + hint;
    input.setAttribute('aria-label', 'Unit price' + hint);
    syncInput(input, item.unit_price);
    const final = finalUnit(item, alloc.lines[index]);
    alt.textContent = item.match_type === 'service' || amount(item.unit_price) === null ? ''
      : final === null ? (includeVat() ? 'Stock cost: needs the line VAT' : '') : 'Stock cost ' + fmtCost(final);
    const total = amount(item.line_total), vat = amount(item.vat), net = netOf(item);
    detail.querySelector('.vat-breakdown').textContent = total === null || vat === null || net === null || !basisKnown() ? ''
      : `Excl. VAT ${fmt(net)} · VAT ${fmt(vat)} · Incl. VAT ${fmt(net + vat)}`;
  }
  function syncInput(input, value) {if (document.activeElement !== input) input.value = value ?? '';}

  function lineFieldChanged(item, key) {
    if (['vat', 'vat_rate', 'vat_treatment', 'line_total'].includes(key)) vatTouched();
    if (key === 'vat') item.vat_source = item.vat === null ? null : 'manual';
    if (key === 'vat_rate') {
      item.vat_rate_source = item.vat_rate === null ? null : 'manual';
      if (amount(item.vat_rate) > 0 && zeroType(item)) item.vat_treatment = 'standard';
      recalc(item, true);
    }
    if (key === 'vat_treatment' && zeroType(item)) {
      Object.assign(item, {vat_rate: '0', vat_rate_source: 'manual'});
      if (item.vat_source === 'manual') item.vat_source = 'calculated';
      recalc(item, true);
    }
    if (key === 'line_total') recalc(item, false);
  }

  function projected() {
    const grouped = new Map();
    state.draft.items.forEach(item => {
      if (item.match_type === 'existing') grouped.set(item.matched_product_id, (grouped.get(item.matched_product_id) || 0) + (amount(item.quantity) || 0));
    });
    return grouped;
  }

  function renderLine(index, grouped, alloc) {
    const item = state.draft.items[index], meta = state.previews[index] || {};
    const {row, detail} = lines[index];
    row.querySelector('.ir-desc').textContent = item.product_description || 'No description';
    const sub = row.querySelector('.ir-sub'); sub.replaceChildren();
    const parts = [item.brand, item.tyre_size, item.pattern_model].filter(Boolean).join(' · ');
    if (parts) sub.append(node('span', '', parts));
    if (item.product_code) sub.append(node('span', 'ir-code', item.product_code));
    if (meta.uncertain) sub.append(node('span', 'ir-tag-warn', 'Check AI reading'));
    // VAT tags appear only when a line differs from the invoice default, so normal rows stay compact.
    const rate = amount(item.vat_rate), def = amount(state.draft.default_vat_rate);
    let vatTag = null;
    if (item.vat_treatment === 'zero_rated') vatTag = ['Zero-rated', item.vat_rate_source === 'manual'];
    else if (item.vat_treatment === 'exempt') vatTag = ['Exempt', item.vat_rate_source === 'manual'];
    else if (item.vat_source === 'manual') vatTag = ['VAT edited', true];
    else if (rate !== null && def !== null && rate !== def) vatTag = [`VAT ${rate}%`, item.vat_rate_source === 'manual'];
    else if (item.vat_source === 'calculated') vatTag = ['VAT calculated', false];
    if (vatTag) sub.append(node('span', 'ir-tag-vat ' + (vatTag[1] ? 'is-manual' : 'is-auto'), vatTag[0]));

    const issues = lineIssues(item);
    row.querySelector('.line-check').textContent = issues.join(' ');
    row.classList.toggle('ir-has-issue', issues.length > 0);
    row.classList.toggle('ir-uncertain', !!meta.uncertain);

    const badge = row.querySelector('.match-toggle'), stock = row.querySelector('.ir-stock');
    badge.className = 'ir-badge match-toggle';
    const qty = amount(item.quantity);
    if (item.match_type === 'existing' && meta.selected_product) {
      badge.classList.add('is-matched'); badge.textContent = meta.selected_product.code;
      badge.title = meta.selected_product.name;
      const current = amount(meta.current_stock);
      stock.textContent = current === null ? meta.selected_product.name : `Stock ${current} → ${qty === null ? '?' : current + grouped.get(item.matched_product_id)} · ${meta.selected_product.name}`;
    } else if (item.match_type === 'existing') {
      badge.classList.add('is-unmatched'); badge.textContent = 'Product unavailable'; badge.title = '';
      stock.textContent = 'Choose another product';
    } else if (item.match_type === 'service') {
      badge.classList.add('is-service'); badge.textContent = 'Non-stock'; badge.title = 'Counted in the totals, never added to stock';
      stock.textContent = 'No stock change';
    } else if (item.match_type === 'new') {
      badge.classList.add('is-new'); badge.textContent = 'New: ' + (item.product_code || 'needs a code'); badge.title = '';
      stock.textContent = `New product · stock 0 → ${qty === null ? '?' : qty} · approve at confirmation`;
    } else {
      badge.classList.add('is-unmatched'); badge.title = '';
      const count = (meta.suggestions || []).length;
      badge.textContent = 'Choose match';
      stock.textContent = count ? `${count} suggestion${count === 1 ? '' : 's'} · not selected` : 'No suggestions · search or add new';
    }
    // Restored from the previous layout: the full stock preview and cost estimate for this line.
    const current = item.match_type === 'existing' && meta.selected_product ? amount(meta.current_stock) : item.match_type === 'new' ? 0 : null;
    const after = current === null || qty === null ? null : current + (item.match_type === 'existing' ? grouped.get(item.matched_product_id) : qty);
    const cost = amount(item.unit_cost), mine = alloc.lines[index];
    detail.querySelector('.stock-current').textContent = item.match_type === 'service' ? 'Non-stock' : current === null ? 'Choose a product' : current;
    detail.querySelector('.stock-add').textContent = item.match_type === 'service' ? 'Nothing' : qty === null ? 'Missing quantity' : qty;
    detail.querySelector('.stock-after').textContent = item.match_type === 'service' ? 'Unchanged' : after === null ? 'Not available' : after;
    const lineCost = lineStockCost(item, {share: 0, shareVat: 0});
    detail.querySelector('.line-estimate-label').textContent = vatInCost() ? 'Stock cost incl. VAT' : 'Stock cost excl. VAT';
    detail.querySelector('.line-estimate').textContent = lineCost === null ? 'Missing quantity, unit price or VAT' : fmt(lineCost);
    const discounted = alloc.info.discount > 0;
    detail.querySelector('.line-discount').textContent = !discounted ? 'No discount' : !state.draft.discount_scope ? 'Choose what it applies to'
      : !mine.eligible ? 'Not discounted' : '-' + fmt(mine.share);
    const final = finalUnit(item, mine);
    detail.querySelector('.line-final').textContent = final === null ? 'Not available' : fmtCost(final) + (item.match_type === 'service' ? ' (not a stock cost)' : '');
    const disc = row.querySelector('.ir-disc');
    disc.hidden = state.draft.discount_scope !== 'selected';
    disc.querySelector('input').checked = item.discount_applies === true;
    row.querySelector('.ir-disc-info').textContent = discounted && mine.eligible && final !== null ? `Discount -${fmt(mine.share)} · final unit cost ${fmtCost(final)}` : '';
    ['vat', 'vat_rate', 'vat_treatment'].forEach(key => syncInput(detail.querySelector(`[data-field="${key}"]`), item[key]));
    sourceTag(detail.querySelector('.vat-rate-source'), item.vat_rate_source);
    sourceTag(detail.querySelector('.vat-source'), item.vat_source);
    const expectedVat = vatFromRate(item.line_total, item.vat_rate), note = detail.querySelector('.vat-note');
    const edited = item.vat_source === 'manual' && expectedVat !== null && Math.abs(expectedVat - (amount(item.vat) || 0)) > 0.005;
    note.textContent = edited ? `Edited amount. At ${amount(item.vat_rate)}% it would be ${fmt(expectedVat)}.`
      : item.vat_source === 'calculated' ? `Calculated at ${amount(item.vat_rate)}% ${includeVat() ? 'from the VAT-inclusive total' : 'of the line total'}.`
      : item.vat_rate === null || item.vat_rate === undefined ? 'No VAT % set for this line.' : '';
    detail.querySelector('.use-calculated-vat').hidden = !edited;
    detail.querySelector('.ir-new-note').hidden = item.match_type !== 'new';
    detail.querySelector('.ir-service-note').hidden = item.match_type !== 'service';
    detail.querySelector('.line-source-warnings').textContent = (meta.source_warnings || []).join(' ');
  }

  function renderStatus() {
    const counts = {existing: 0, new: 0, service: 0, unresolved: 0};
    state.draft.items.forEach((item, index) => {counts[resolved(item, index) ? item.match_type : 'unresolved'] += 1;});
    const bar = $('line-status'); bar.replaceChildren();
    const chip = (cls, text) => bar.append(node('span', 'ir-chip ' + cls, text));
    chip('is-matched', `${counts.existing} matched`);
    if (counts.new) chip('is-new', `${counts.new} new product${counts.new === 1 ? '' : 's'}`);
    if (counts.service) chip('is-service', `${counts.service} non-stock`);
    if (counts.unresolved) {
      const next = node('button', 'ir-chip is-unmatched', `${counts.unresolved} need${counts.unresolved === 1 ? 's' : ''} a match · go to next`);
      next.type = 'button'; next.id = 'next-unmatched';
      next.addEventListener('click', () => {
        const index = state.draft.items.findIndex((item, i) => !resolved(item, i));
        if (index >= 0) openDetail(index, true);
      });
      bar.append(next);
    }
    bar.append(node('span', 'ir-chip-count', `${state.draft.items.length} line${state.draft.items.length === 1 ? '' : 's'}`));
  }

  function renderTotals(alloc) {
    const list = $('reconciliation'); list.replaceChildren();
    const add = (ok, text) => {const li = node('li', ok === null ? 'is-missing' : ok ? 'is-ok' : 'is-bad'); li.append(node('i', 'bi ' + (ok === null ? 'bi-dash-circle' : ok ? 'bi-check-circle' : 'bi-exclamation-triangle'))); li.append(document.createTextNode(' ' + text)); list.append(li);};
    const nets = state.draft.items.map(netOf), vats = state.draft.items.map(item => amount(item.vat));
    const subtotal = amount(state.draft.subtotal), vat = amount(state.draft.vat), total = amount(state.draft.invoice_total);
    const discount = amount(state.draft.discount), discountVat = amount(state.draft.discount_vat);
    const less = (value, label) => value ? ` less ${label} ${fmt(value)}` : '';
    if (!basisKnown()) add(null, 'Choose whether prices include VAT.');
    if (discount === null && discountVat !== null) add(false, 'Enter the discount excluding VAT, or clear the VAT on discount.');
    if (discount !== null && discount > 0 && discountVat === null) add(false, 'Enter the VAT on the discount (0 if it has none).');
    const scope = state.draft.discount_scope, info = alloc.info;
    if (discount > 0 && !scope) add(false, 'Choose what the discount applies to.');
    if (discount > 0 && scope === 'selected' && !info.eligible.length) add(false, 'Tick the items the discount applies to.');
    if (discount > 0 && scope === 'stock' && !info.eligible.length) add(false, 'There are no stock lines for the discount to apply to.');
    if (info.base !== null && discount > info.base + 0.005) add(false, `The discount (${fmt(discount)}) is larger than the items it applies to (${fmt(info.base)}).`);
    if (info.vatBase !== null && (discountVat || 0) > info.vatBase + 0.005) add(false, `The VAT on the discount is larger than the VAT of the items it applies to (${fmt(info.vatBase)}).`);
    if (info.ready) add(true, `Discount spread over ${info.eligible.length} item${info.eligible.length === 1 ? '' : 's'} worth ${fmt(info.base)} (${(discount / info.base * 100).toFixed(2)}%).`);
    if (nets.some(v => v === null) || subtotal === null) add(null, 'Lines and subtotal: some values are missing.');
    else {
      const sum = nets.reduce((a, b) => a + b, 0), after = sum - (discount || 0);
      add(near(after, subtotal), near(after, subtotal) ? `Lines${less(discount, 'discount')} equal the subtotal (${fmt(subtotal)}).`
        : `Lines add up to ${fmt(sum)}${less(discount, 'discount')} = ${fmt(after)}, but the subtotal is ${fmt(subtotal)}.`);
    }
    if (vats.some(v => v === null) || vat === null) add(null, 'Line VAT and invoice VAT: some values are missing.');
    else {
      const sum = vats.reduce((a, b) => a + b, 0), after = sum - (discountVat || 0);
      add(near(after, vat), near(after, vat) ? `Line VAT${less(discountVat, 'VAT on discount')} equals the invoice VAT (${fmt(vat)}).`
        : `Line VAT adds up to ${fmt(sum)}${less(discountVat, 'VAT on discount')} = ${fmt(after)}, but the invoice VAT is ${fmt(vat)}.`);
    }
    // Calculated figures beside the printed ones; the printed figures are what everything is checked against.
    const calc = (id, value, printed) => {
      const el = $(id);
      el.textContent = value === null ? '' : 'Calculated ' + fmt(value);
      el.className = 'ir-calc' + (value === null || printed === null ? '' : near(value, printed) ? ' is-ok' : ' is-bad');
    };
    const calcSub = nets.some(v => v === null) ? null : nets.reduce((a, b) => a + b, 0) - (discount || 0);
    const calcVat = vats.some(v => v === null) ? null : vats.reduce((a, b) => a + b, 0) - (discountVat || 0);
    calc('calc-subtotal', calcSub, subtotal); calc('calc-vat', calcVat, vat);
    calc('calc-total', calcSub === null || calcVat === null ? null : calcSub + calcVat, total);
    renderVatStatus(basisKnown() && calcVat !== null && vat !== null && near(calcVat, vat) && !state.draft.items.some(vatProblem));
    if (state.draft.supplier_charges_vat === false && (vat || vats.some(v => v) || discountVat)) add(false, 'No VAT is charged on this invoice, but some VAT amounts are not 0.');
    if (noVat() && amount(state.scanned_vat) && state.draft.scan_vat_corrected !== true) add(false, `The scan read VAT of ${fmt(amount(state.scanned_vat))}. Tick that the original invoice shows no VAT, or choose whether prices include or exclude VAT.`);
    if (vatMatters() && recoverable() === null) add(false, 'Choose whether your business claims back the VAT (Stock cost, above).');
    if (subtotal === null || vat === null || total === null) add(null, 'Subtotal, VAT and total: some values are missing.');
    else add(near(subtotal + vat, total), near(subtotal + vat, total) ? `Subtotal plus VAT equals the invoice total (${fmt(total)}).` : `Subtotal plus VAT is ${fmt(subtotal + vat)}, but the invoice total is ${fmt(total)}.`);
  }

  function renderEstimate() {
    let estimate = 0, complete = true;
    const alloc = allocation();
    state.draft.items.forEach((item, index) => {
      if (item.match_type === 'service') return;  // non-stock lines never become stock cost
      const cost = lineStockCost(item, alloc.lines[index]);
      if (cost === null) complete = false; else estimate += cost;
    });
    const discount = alloc.info.ready ? alloc.info.discount : 0;
    $('purchase-estimate').textContent = 'Stock cost ' + (state.currency ? state.currency + ' ' : '') + fmt(estimate);
    $('estimate-note').textContent = (complete ? 'Preview only' : 'Partial: some costs missing') + (discount ? ' · after discount' : '') +
      (!vatMatters() ? '' : vatInCost() ? ' · incl. VAT' : recoverable() === true ? ' · excl. VAT' : ' · choose if VAT is claimed back');
  }

  function renderWarnings() {
    const list = $('review-warnings'); list.replaceChildren();
    (state.warnings.length ? state.warnings : ['No additional warnings. Check the original before confirming.']).forEach(text => list.append(node('li', '', text)));
    $('checks-count').textContent = state.warnings.length;
    $('checks-count').className = 'badge ' + (state.warnings.length ? 'text-bg-warning' : 'text-bg-secondary');
  }

  function renderDiscountHints(alloc) {
    const info = alloc.info, scope = state.draft.discount_scope;
    const note = $('discount-scope-note');
    note.hidden = !(info.discount > 0 && scope === 'selected');
    note.textContent = `Tick "Discount applies" on each item it covers (${info.eligible.length} selected).`;
    const hint = $('discount-vat-hint');
    const show = info.ready && info.expectedVat !== null && Math.abs(info.expectedVat - info.discountVat) > 0.005;
    hint.hidden = !show;
    if (show) hint.querySelector('span').textContent = `At the VAT rates of these items, VAT on the discount would be ${fmt(info.expectedVat)}.`;
  }

  // VAT on the discount is calculated from the discounted lines' own VAT rates until the user edits it.
  function autoDiscountVat() {
    const discount = decimalOrZero(state.draft.discount);
    if (!discount || !state.draft.discount_scope || state.draft.discount_vat_source === 'manual') return;
    const {info} = allocation();
    if (!info.ready || info.expectedVat === null) return;
    const value = info.expectedVat.toFixed(2);
    if (state.draft.discount_vat !== value || state.draft.discount_vat_source !== 'calculated') {
      state.draft.discount_vat = value; state.draft.discount_vat_source = 'calculated'; changed();
    }
  }
  function renderVatHeader() {
    syncInput($('discount_vat'), state.draft.discount_vat);
    syncInput($('default_vat_rate'), state.draft.default_vat_rate);
    sourceTag($('discount-vat-source'), state.draft.discount_vat ? state.draft.discount_vat_source : null);
    sourceTag($('default-rate-source'), state.draft.default_vat_rate === null || state.draft.default_vat_rate === undefined ? null : state.draft.default_vat_rate_source);
    sourceTag($('basis-source'), state.draft.line_totals_include_vat_source);
  }

  function render() {
    autoDiscountVat();
    derivePrices();
    renderPriceHeads();
    renderVatHeader();
    const grouped = projected(), alloc = allocation();
    state.draft.items.forEach((_, index) => {renderLine(index, grouped, alloc); renderUnit(index, alloc);});
    renderStatus(); renderTotals(alloc); renderEstimate(); renderDiscountHints(alloc);
  }

  function showResults(index, products, isSearch) {
    const {detail} = lines[index];
    const list = detail.querySelector('.match-results'); list.replaceChildren();
    detail.querySelector('.match-caption').textContent = isSearch ? 'Search results: choose one to select it' : 'Suggested matches: not selected until you choose one';
    if (!products.length) {list.append(node('li', 'ir-empty', 'No matching products. Refine the search or add a new product.')); return;}
    products.slice(0, 20).forEach(product => {
      const li = node('li'); const button = node('button', 'match-candidate'); button.type = 'button';
      const cost = amount(product.last_cost_price);
      const specs = [product.brand, product.tyre_size, product.pattern].filter(Boolean).join(' · ');
      const facts = [`Stock ${product.current_stock}`, cost ? `Cost ${fmt(cost)}` : 'No cost yet',
                     product.reasons && product.reasons.length ? 'Matches ' + product.reasons.join(', ').toLowerCase() : ''].filter(Boolean).join(' · ');
      button.append(node('span', 'ir-cand-name', product.name), node('span', 'ir-cand-code', product.code));
      if (specs) button.append(node('span', 'ir-cand-specs', specs));
      button.append(node('span', 'ir-cand-meta', facts));
      button.addEventListener('click', () => choose(index, product));
      button.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown') {event.preventDefault(); (li.nextElementSibling?.querySelector('button'))?.focus();}
        if (event.key === 'ArrowUp') {event.preventDefault(); (li.previousElementSibling?.querySelector('button') || detail.querySelector('.product-search')).focus();}
      });
      li.append(button); list.append(li);
    });
    // Keep the results clear of the sticky Save Draft / Confirm bar (scroll-margin-bottom leaves room for it).
    if (!detail.hidden) (detail.querySelector('.ir-match-actions') || list).scrollIntoView({block: 'nearest'});
  }

  function choose(index, product) {
    const item = state.draft.items[index];
    item.match_type = 'existing'; item.matched_product_id = product.id;
    state.previews[index].selected_product = {id: product.id, code: product.code, name: product.name};
    state.previews[index].current_stock = product.current_stock;
    changed(); render(); closeDetail(index);
    lines[index].row.querySelector('.match-toggle').focus();
  }

  function openDetail(index, focusSearch) {
    const {row, detail} = lines[index];
    detail.hidden = false; row.classList.add('is-open');
    row.querySelector('.ir-expand').setAttribute('aria-expanded', 'true');
    if (!lines[index].searchShown) {showResults(index, state.previews[index].suggestions || [], false); lines[index].searchShown = true;}
    row.scrollIntoView({block: 'nearest'});
    if (focusSearch) detail.querySelector('.product-search').focus();
  }
  function closeDetail(index) {
    const {row, detail} = lines[index];
    detail.hidden = true; row.classList.remove('is-open');
    row.querySelector('.ir-expand').setAttribute('aria-expanded', 'false');
  }

  state.draft.items.forEach((item, index) => {
    const fragment = $('review-line-template').content.cloneNode(true);
    const row = fragment.querySelector('.ir-row'), detail = fragment.querySelector('.ir-detail');
    body.append(fragment); lines.push({row, detail, searchShown: false});
    row.querySelector('.line-number').textContent = index + 1;
    let timer, controller;
    async function search() {
      controller?.abort(); controller = new AbortController();
      const query = detail.querySelector('.product-search').value;
      const params = new URLSearchParams({q: query, code: item.product_code || '', tyre_size: item.tyre_size || '', brand: item.brand || '', pattern_model: item.pattern_model || ''});
      try {
        const response = await fetch(window.invoiceReviewUrls.products + '?' + params, {cache: 'no-store', signal: controller.signal});
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Search unavailable');
        showResults(index, result.products, !!query);
      } catch (error) {
        if (error.name !== 'AbortError') detail.querySelector('.match-caption').textContent = 'Search unavailable. Try again.';
      }
    }
    [row, detail].forEach(scope => scope.querySelectorAll('[data-field]').forEach(input => {
      const key = input.dataset.field;
      input.id = `line-${index}-${key}`;
      input.value = item[key] ?? '';
      input.addEventListener('input', () => {
        item[key] = input.value === '' ? null : input.value;
        lineFieldChanged(item, key);
        changed(); render();
        if (['product_code', 'brand', 'tyre_size', 'pattern_model'].includes(key)) {clearTimeout(timer); timer = setTimeout(search, 350);}
      });
    }));
    detail.querySelector('.use-calculated-vat').addEventListener('click', () => {item.vat_source = 'calculated'; recalc(item, true); changed(); render();});
    row.querySelector('.discount-applies').addEventListener('change', event => {item.discount_applies = event.target.checked ? true : null; changed(); render();});
    row.querySelector('.unit-price').addEventListener('input', event => {
      item.unit_price = event.target.value === '' ? null : event.target.value;
      fixedPrice.add(index);
      changed(); render();
    });
    const searchInput = detail.querySelector('.product-search');
    searchInput.id = `product-search-${index}`;
    searchInput.addEventListener('input', () => {clearTimeout(timer); timer = setTimeout(search, 300);});
    searchInput.addEventListener('keydown', event => {
      if (event.key === 'ArrowDown') {event.preventDefault(); detail.querySelector('.match-candidate')?.focus();}
      if (event.key === 'Escape') {closeDetail(index); row.querySelector('.match-toggle').focus();}
    });
    row.querySelector('.match-toggle').addEventListener('click', () => (detail.hidden ? openDetail(index, item.match_type !== 'new') : closeDetail(index)));
    row.querySelector('.ir-expand').addEventListener('click', () => (detail.hidden ? openDetail(index, false) : closeDetail(index)));
    detail.querySelector('.clear-match').addEventListener('click', () => {
      item.match_type = 'unresolved'; item.matched_product_id = null; state.previews[index].selected_product = null;
      changed(); render(); searchInput.focus();
    });
    detail.querySelector('.mark-service').addEventListener('click', () => {
      item.match_type = 'service'; item.matched_product_id = null; state.previews[index].selected_product = null;
      changed(); render(); closeDetail(index); row.querySelector('.match-toggle').focus();
    });
    detail.querySelector('.propose-product').addEventListener('click', () => {
      item.match_type = 'new'; item.matched_product_id = null; state.previews[index].selected_product = null;
      changed(); render();
      const code = detail.querySelector('[data-field="product_code"]');
      (item.product_code ? detail.querySelector('[data-field="product_description"]') : code).focus();
    });
  });

  ['supplier_name', 'invoice_number', 'discount', 'subtotal', 'vat', 'invoice_total'].forEach(key => $(key).addEventListener('input', event => {state.draft[key] = event.target.value || null; changed(); render();}));
  $('discount_scope').addEventListener('change', event => {state.draft.discount_scope = event.target.value || null; changed(); render();});
  $('use-expected-vat').addEventListener('click', () => {
    const {info} = allocation();
    if (info.expectedVat === null) return;
    $('discount_vat').value = info.expectedVat.toFixed(2); state.draft.discount_vat = info.expectedVat.toFixed(2);
    state.draft.discount_vat_source = 'calculated'; changed(); render();
  });
  $('discount_vat').addEventListener('input', event => {state.draft.discount_vat = event.target.value || null; state.draft.discount_vat_source = 'manual'; changed(); render();});
  // ── Invoice date: shown as "13 Dec 2026", always sent as YYYY-MM-DD (mirrors normalise_date on the server).
  const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
  const monthOf = word => {const w = word.toLowerCase(); const i = MONTHS.indexOf(w.slice(0, 3)); return i >= 0 && (w.length === 3 || 'january february march april may june july august september sept october november december'.split(' ').includes(w)) ? i + 1 : null;};
  const monthName = m => MONTHS[m - 1][0].toUpperCase() + MONTHS[m - 1].slice(1);
  function parseDate(raw) {
    const text = String(raw || '').trim().replace(/,/g, ' ').replace(/\s+/g, ' ').replace(/(\d)(st|nd|rd|th)\b/gi, '$1');
    if (!text) return {iso: null};
    let y, m, d, match;
    if ((match = text.match(/^(\d{4})[-/. ](\d{1,2})[-/. ](\d{1,2})$/))) [y, m, d] = match.slice(1).map(Number);
    else if ((match = text.match(/^(\d{1,2})[-/. ]([A-Za-z]{3,9})\.?[-/. ](\d{2}|\d{4})$/))) {d = Number(match[1]); m = monthOf(match[2]); y = Number(match[3]);}
    else if ((match = text.match(/^([A-Za-z]{3,9})\.? (\d{1,2}) (\d{2}|\d{4})$/))) {m = monthOf(match[1]); d = Number(match[2]); y = Number(match[3]);}
    else if ((match = text.match(/^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$/))) {
      const [a, b] = [Number(match[1]), Number(match[2])]; y = Number(match[3]);
      if ((a > 12 && b <= 12) || a === b) [d, m] = [a, b];
      else if (b > 12 && a <= 12) [d, m] = [b, a];
      else return {error: `${raw} could be ${a} ${monthName(b)} or ${b} ${monthName(a)}. Type it like 5 Jun 2026.`};
    }
    if (!m || !y) return {error: 'Date not recognised. Type it like 13 Dec 2026.'};
    if (y < 100) y += 2000;
    const check = new Date(Date.UTC(y, m - 1, d));
    if (check.getUTCFullYear() !== y || check.getUTCMonth() !== m - 1 || check.getUTCDate() !== d) return {error: `${raw} is not a real date.`};
    return {iso: `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`};
  }
  const friendlyDate = iso => {const [y, m, d] = iso.split('-').map(Number); return `${d} ${monthName(m)} ${y}`;};
  let dateError = null;
  function applyDate(raw, reformat) {
    const result = parseDate(raw), note = $('date-note'), input = $('invoice_date');
    dateError = result.error || null;
    note.hidden = !dateError; note.textContent = dateError || '';
    input.classList.toggle('is-invalid', !!dateError);
    if (dateError) return;
    if (state.draft.invoice_date !== result.iso) {state.draft.invoice_date = result.iso; changed();}
    if (reformat && result.iso) input.value = friendlyDate(result.iso);
  }
  $('invoice_date').addEventListener('input', event => applyDate(event.target.value, false));
  $('invoice_date').addEventListener('change', event => applyDate(event.target.value, true));
  $('invoice_date').addEventListener('blur', event => applyDate(event.target.value, true));
  {
    // Scans keep the printed date when they cannot reformat it safely; show it as read, normalised when possible.
    const loaded = state.draft.invoice_date;
    applyDate(loaded, true);
    if (dateError && loaded) $('invoice_date').value = loaded;
  }
  $('scan_vat_corrected').addEventListener('change', event => {state.draft.scan_vat_corrected = event.target.checked ? true : null; changed(); render();});
  $('input_vat_recoverable').addEventListener('change', event => {
    state.draft.input_vat_recoverable = event.target.value === '' ? null : event.target.value === 'true';
    changed(); render();
  });
  if (state.draft.input_vat_recoverable == null && state.shop_input_vat_recoverable != null) state.draft.input_vat_recoverable = state.shop_input_vat_recoverable;
  $('vat_confirmed').addEventListener('change', event => {state.draft.vat_confirmed = event.target.checked ? true : null; changed(); render();});
  const pick = (from, keys) => Object.fromEntries(keys.map(key => [key, from[key] ?? null]));
  const NO_VAT_DRAFT = ['default_vat_rate', 'default_vat_rate_source', 'discount_vat', 'discount_vat_source'];
  const NO_VAT_LINE = ['vat_rate', 'vat_rate_source', 'vat', 'vat_source', 'vat_treatment'];
  let beforeNoVat = null;
  $('line_totals_include_vat').addEventListener('change', event => {
    const value = event.target.value, draft = state.draft;
    vatTouched();
    draft.line_totals_include_vat_source = value === '' ? null : 'manual';
    if (value === 'none') {
      // Supplier charges no VAT: prices stay as entered and every VAT figure is 0. The previous VAT settings are
      // kept so choosing include or exclude VAT again restores them.
      if (!noVat()) beforeNoVat = JSON.parse(JSON.stringify({draft: pick(draft, NO_VAT_DRAFT), items: draft.items.map(item => pick(item, NO_VAT_LINE))}));
      Object.assign(draft, {line_totals_include_vat: false, supplier_charges_vat: false, default_vat_rate: '0', default_vat_rate_source: 'manual'});
      draft.items.forEach(item => Object.assign(item, {vat_rate: '0', vat_rate_source: 'default', vat: '0.00', vat_source: 'calculated'}));
      if (decimalOrZero(draft.discount)) Object.assign(draft, {discount_vat: '0.00', discount_vat_source: 'calculated'});
    } else {
      if (noVat()) {
        if (beforeNoVat) {
          Object.assign(draft, beforeNoVat.draft);
          draft.items.forEach((item, index) => Object.assign(item, beforeNoVat.items[index]));
        } else {
          // Saved as No VAT charged: the zeros were not read from the invoice, so they are cleared, not kept.
          Object.assign(draft, {default_vat_rate: null, default_vat_rate_source: null});
          draft.items.forEach(item => {
            if (item.vat_rate_source === 'default') Object.assign(item, {vat_rate: null, vat_rate_source: null});
            if (item.vat_source === 'calculated') Object.assign(item, {vat: null, vat_source: null});
          });
          if (draft.discount_vat_source === 'calculated') draft.discount_vat = null;
        }
        beforeNoVat = null;
        draft.supplier_charges_vat = null;
        draft.scan_vat_corrected = null;
      }
      draft.line_totals_include_vat = value === '' ? null : value === 'true';
      draft.items.forEach(item => recalc(item, false));
    }
    changed(); render();
  });
  $('default_vat_rate').addEventListener('input', event => {
    const draft = state.draft;
    draft.default_vat_rate = event.target.value === '' ? null : event.target.value; draft.default_vat_rate_source = 'manual'; vatTouched();
    // Lines following the default move with it; lines with their own printed, detected or edited rate do not.
    draft.items.forEach(item => {
      if ((item.vat_rate_source && item.vat_rate_source !== 'default') || zeroType(item)) return;
      item.vat_rate = draft.default_vat_rate; item.vat_rate_source = draft.default_vat_rate === null ? null : 'default';
      recalc(item, item.vat_source === null || item.vat_source === undefined || item.vat_source === 'calculated');
    });
    changed(); render();
  });
  $('apply-vat-all').addEventListener('click', () => {
    const draft = state.draft, rate = amount(draft.default_vat_rate), message = $('review-message');
    message.className = '';
    if (rate === null) {message.textContent = 'Enter the default VAT % first.'; $('default_vat_rate').focus(); return;}
    if (!basisKnown()) {message.textContent = 'Choose whether prices include VAT first.'; $('line_totals_include_vat').focus(); return;}
    const replaced = draft.items.filter(item => item.vat_source === 'manual' || zeroType(item) ||
      (amount(item.vat_rate) !== null && amount(item.vat_rate) !== rate)).length;
    vatTouched();
    if (replaced && !window.confirm(`Apply ${rate}% VAT to all ${draft.items.length} lines? This replaces ${replaced} line${replaced === 1 ? '' : 's'} with a different VAT % or an edited VAT amount.`)) return;
    draft.items.forEach(item => {
      Object.assign(item, {vat_rate: String(rate), vat_rate_source: 'default', vat_source: 'calculated', vat_treatment: rate > 0 ? 'standard' : null});
      recalc(item, true);
    });
    message.textContent = `Applied ${rate}% VAT to all ${draft.items.length} lines. Check the totals below.`;
    changed(); render();
  });

  // Original invoice: collapsed by default, loaded only when first opened, and remembered on this device.
  const panel = $('original-panel'), toggle = $('toggle-original');
  function setOriginal(open) {
    panel.hidden = !open; toggle.setAttribute('aria-expanded', String(open));
    toggle.querySelector('span').textContent = open ? 'Hide original invoice' : 'Show original invoice';
    document.querySelector('.ir-body').classList.toggle('with-original', open);
    const preview = panel.querySelector('.original-preview');
    if (open && !preview.getAttribute('src')) preview.setAttribute('src', preview.dataset.src);
    try {localStorage.setItem('invoiceReviewOriginal', open ? '1' : '0');} catch (error) { /* storage unavailable */ }
  }
  toggle.addEventListener('click', () => setOriginal(panel.hidden));
  try {if (localStorage.getItem('invoiceReviewOriginal') === '1') setOriginal(true);} catch (error) { /* storage unavailable */ }

  $('open-confirmation').addEventListener('click', event => {if (dirty) {event.preventDefault(); $('review-message').textContent = 'Save your edits before confirming.';}});
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = $('save-review'), fields = $('review-fields'), message = $('review-message');
    if (dateError) {message.textContent = 'Check the invoice date: ' + dateError; message.className = 'review-message-error'; $('invoice_date').focus(); return;}
    button.disabled = true; fields.disabled = true; message.textContent = 'Saving draft…'; message.className = '';
    try {
      const response = await fetch(window.invoiceReviewUrls.save, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.elements.csrf_token.value}, body: JSON.stringify(state.draft), cache: 'no-store'});
      const result = await response.json();
      if (!response.ok) {if (response.status === 409) $('reload-draft').hidden = false; throw new Error(result.error || 'Draft could not be saved. Your edits are still on this page.');}
      // Keep line objects stable: input listeners refer to these same objects after saving.
      result.draft.items.forEach((item, index) => Object.assign(state.draft.items[index], item));
      const draft = state.draft; Object.assign(draft, {...result.draft, items: draft.items}); state = {...result, draft};
      lines.forEach(({row, detail}, index) => [row, detail].forEach(scope => scope.querySelectorAll('[data-field]').forEach(input => {input.value = state.draft.items[index][input.dataset.field] ?? '';})));
      state.draft.items.forEach((_, index) => fixedPrice.add(index));  // saved prices are now as entered
      dirty = false; $('draft-state').textContent = 'Saved draft v' + state.draft.version; $('draft-state').classList.remove('ir-unsaved');
      $('reload-draft').hidden = true; message.textContent = 'Draft saved. Stock has not changed.';
      renderWarnings(); render();
    } catch (error) {message.textContent = error.message; message.className = 'review-message-error';}
    finally {button.disabled = false; fields.disabled = false;}
  });
  $('cancel-review').addEventListener('click', event => {if (dirty && !window.confirm('Discard unsaved review edits? Your last saved draft will remain.')) event.preventDefault(); else dirty = false;});
  window.addEventListener('beforeunload', event => {if (dirty) {event.preventDefault(); event.returnValue = '';}});
  renderWarnings(); render();
})();
