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
    const qty = amount(item.quantity), cost = amount(item.unit_cost), net = netOf(item);
    if (qty === null || cost === null || amount(item.line_total) === null || amount(item.vat) === null) issues.push('Missing quantity, unit cost, line total or line VAT.');
    if (!item.product_description) issues.push('Missing description.');
    if (qty !== null && qty <= 0) issues.push('Quantity must be more than zero.');
    if (cost !== null && cost < 0) issues.push('Unit cost cannot be negative.');
    if (state.draft.line_totals_include_vat === null || state.draft.line_totals_include_vat === undefined) {
      if (qty !== null && cost !== null && amount(item.line_total) !== null) issues.push('Choose whether line totals include VAT.');
    } else if (qty !== null && cost !== null && net !== null && !near(qty * cost, net)) {
      issues.push(`Qty × unit cost is ${fmt(qty * cost)}, but the line total${includeVat() ? ' excluding VAT' : ''} is ${fmt(net)}.`);
    }
    return issues;
  }

  const resolved = (item, index) => item.match_type === 'new' || item.match_type === 'service' ||
    (item.match_type === 'existing' && !!(state.previews[index] || {}).selected_product);
  const decimalOrZero = value => amount(value) || 0;

  function projected() {
    const grouped = new Map();
    state.draft.items.forEach(item => {
      if (item.match_type === 'existing') grouped.set(item.matched_product_id, (grouped.get(item.matched_product_id) || 0) + (amount(item.quantity) || 0));
    });
    return grouped;
  }

  function renderLine(index, grouped) {
    const item = state.draft.items[index], meta = state.previews[index] || {};
    const {row, detail} = lines[index];
    row.querySelector('.ir-desc').textContent = item.product_description || 'No description';
    const sub = row.querySelector('.ir-sub'); sub.replaceChildren();
    const parts = [item.brand, item.tyre_size, item.pattern_model].filter(Boolean).join(' · ');
    if (parts) sub.append(node('span', '', parts));
    if (item.product_code) sub.append(node('span', 'ir-code', item.product_code));
    if (meta.uncertain) sub.append(node('span', 'ir-tag-warn', 'Check AI reading'));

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

  function renderTotals() {
    const list = $('reconciliation'); list.replaceChildren();
    const add = (ok, text) => {const li = node('li', ok === null ? 'is-missing' : ok ? 'is-ok' : 'is-bad'); li.append(node('i', 'bi ' + (ok === null ? 'bi-dash-circle' : ok ? 'bi-check-circle' : 'bi-exclamation-triangle'))); li.append(document.createTextNode(' ' + text)); list.append(li);};
    const nets = state.draft.items.map(netOf), vats = state.draft.items.map(item => amount(item.vat));
    const subtotal = amount(state.draft.subtotal), vat = amount(state.draft.vat), total = amount(state.draft.invoice_total);
    const discount = amount(state.draft.discount), discountVat = amount(state.draft.discount_vat);
    const less = (value, label) => value ? ` less ${label} ${fmt(value)}` : '';
    if (state.draft.line_totals_include_vat === null || state.draft.line_totals_include_vat === undefined) add(null, 'Choose whether line totals include VAT.');
    if (discount === null && discountVat !== null) add(false, 'Enter the discount excluding VAT, or clear the VAT on discount.');
    if (discount !== null && discount > 0 && discountVat === null) add(false, 'Enter the VAT on the discount (0 if it has none).');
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
    if (subtotal === null || vat === null || total === null) add(null, 'Subtotal, VAT and total: some values are missing.');
    else add(near(subtotal + vat, total), near(subtotal + vat, total) ? `Subtotal plus VAT equals the invoice total (${fmt(total)}).` : `Subtotal plus VAT is ${fmt(subtotal + vat)}, but the invoice total is ${fmt(total)}.`);
  }

  function renderEstimate() {
    let estimate = 0, complete = true, netAll = 0;
    state.draft.items.forEach(item => {
      const net = netOf(item); if (net !== null) netAll += net;
      if (item.match_type === 'service') return;  // non-stock lines never become stock cost
      const qty = amount(item.quantity), cost = amount(item.unit_cost);
      if (qty === null || cost === null) complete = false; else estimate += qty * cost;
    });
    const discount = decimalOrZero(state.draft.discount);
    if (discount && netAll > 0) estimate *= (netAll - discount) / netAll;
    $('purchase-estimate').textContent = 'Stock cost ' + (state.currency ? state.currency + ' ' : '') + fmt(estimate);
    $('estimate-note').textContent = (complete ? 'Preview only' : 'Partial: some costs missing') + (discount ? ' · after discount' : '');
  }

  function renderWarnings() {
    const list = $('review-warnings'); list.replaceChildren();
    (state.warnings.length ? state.warnings : ['No additional warnings. Check the original before confirming.']).forEach(text => list.append(node('li', '', text)));
    $('checks-count').textContent = state.warnings.length;
    $('checks-count').className = 'badge ' + (state.warnings.length ? 'text-bg-warning' : 'text-bg-secondary');
  }

  function render() {
    const grouped = projected();
    state.draft.items.forEach((_, index) => renderLine(index, grouped));
    renderStatus(); renderTotals(); renderEstimate();
  }

  function showResults(index, products, isSearch) {
    const {detail} = lines[index];
    const list = detail.querySelector('.match-results'); list.replaceChildren();
    detail.querySelector('.match-caption').textContent = isSearch ? 'Search results: choose one to select it' : 'Suggested matches: not selected until you choose one';
    if (!products.length) {list.append(node('li', 'ir-empty', 'No matching products. Refine the search or add a new product.')); return;}
    products.slice(0, 8).forEach(product => {
      const li = node('li'); const button = node('button', 'match-candidate'); button.type = 'button';
      button.append(node('span', 'ir-cand-code', product.code), node('span', 'ir-cand-name', product.name),
                    node('span', 'ir-cand-meta', `Stock ${product.current_stock}${product.reasons && product.reasons.length ? ' · ' + product.reasons.join(', ') : ''}`));
      button.addEventListener('click', () => choose(index, product));
      button.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown') {event.preventDefault(); (li.nextElementSibling?.querySelector('button'))?.focus();}
        if (event.key === 'ArrowUp') {event.preventDefault(); (li.previousElementSibling?.querySelector('button') || detail.querySelector('.product-search')).focus();}
      });
      li.append(button); list.append(li);
    });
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
        changed(); render();
        if (['product_code', 'brand', 'tyre_size', 'pattern_model'].includes(key)) {clearTimeout(timer); timer = setTimeout(search, 350);}
      });
    }));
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

  ['supplier_name', 'invoice_number', 'invoice_date', 'discount', 'discount_vat', 'subtotal', 'vat', 'invoice_total'].forEach(key => $(key).addEventListener('input', event => {state.draft[key] = event.target.value || null; changed(); render();}));
  $('line_totals_include_vat').addEventListener('change', event => {state.draft.line_totals_include_vat = event.target.value === '' ? null : event.target.value === 'true'; changed(); render();});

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
    button.disabled = true; fields.disabled = true; message.textContent = 'Saving draft…'; message.className = '';
    try {
      const response = await fetch(window.invoiceReviewUrls.save, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.elements.csrf_token.value}, body: JSON.stringify(state.draft), cache: 'no-store'});
      const result = await response.json();
      if (!response.ok) {if (response.status === 409) $('reload-draft').hidden = false; throw new Error(result.error || 'Draft could not be saved. Your edits are still on this page.');}
      // Keep line objects stable: input listeners refer to these same objects after saving.
      result.draft.items.forEach((item, index) => Object.assign(state.draft.items[index], item));
      const draft = state.draft; Object.assign(draft, {...result.draft, items: draft.items}); state = {...result, draft};
      lines.forEach(({row, detail}, index) => [row, detail].forEach(scope => scope.querySelectorAll('[data-field]').forEach(input => {input.value = state.draft.items[index][input.dataset.field] ?? '';})));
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
