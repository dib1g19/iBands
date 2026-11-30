(function () {
  function formatDualCurrency(val) {
    var eur = parseFloat(val);
    if (isNaN(eur)) { return val; }
    var fmt = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
    return eur.toLocaleString('bg-BG', fmt) + ' €';
  }

  function recompute(cfg) {
    var saleEl = document.querySelector('.price-sale');
    var regEls = document.querySelectorAll('.price-regular');
    var stockEl = document.querySelector('.stock-indicator');
    var selSize = document.querySelector('input[name="size"]:checked');
    var selModel = document.querySelector('input[name="model"]:checked');
    var sizeVal = selSize ? selSize.value : null;
    var modelVal = selModel ? selModel.value : null;
    var incomplete = (cfg.requiresSize && !sizeVal) || (cfg.requiresModel && !modelVal);
    var selected = cfg.skuData.find(function (row) {
      return row.size === sizeVal && row.model === modelVal;
    });
    var delta = selected ? selected.delta : 0;
    var qty = cfg.hasSkus ? (selected ? selected.qty : 0) : cfg.fallbackMaxQty;
    var price = (cfg.hasSale ? cfg.baseSale : cfg.baseRegular) + delta;
    if (price < 0) qty = 0;

    var newRegular = cfg.baseRegular + delta;
    if (cfg.hasSale) {
      var newSale = (cfg.baseSale || 0) + delta;
      if (saleEl) saleEl.textContent = formatDualCurrency(newSale);
      regEls.forEach(function (el) { el.textContent = formatDualCurrency(newRegular); });
    } else {
      regEls.forEach(function (el) { el.textContent = formatDualCurrency(newRegular); });
    }

    if (stockEl) {
      stockEl.textContent = incomplete ? 'Изберете вариант' : (qty > 0 ? 'В наличност' : 'Няма наличност');
      stockEl.classList.toggle('bg-success', !incomplete && qty > 0);
      stockEl.classList.toggle('bg-danger', !incomplete && qty <= 0);
      stockEl.classList.toggle('bg-secondary', incomplete);
    }

    var maxForSelection = incomplete ? 0 : qty;
    var qtySelect = document.querySelector('select.quantity');
    if (qtySelect) {
      var prev = parseInt(qtySelect.value, 10) || 1;
      var limit = Math.max(0, maxForSelection);
      // Rebuild options 1..limit (or 1 if 0 available)
      var newHtml = '';
      var upper = limit > 0 ? limit : 1;
      for (var i = 1; i <= upper; i++) {
        newHtml += '<option value="' + i + '">' + i + '</option>';
      }
      qtySelect.innerHTML = newHtml;
      // Restore previous selection if still valid, else set 1
      if (limit > 0 && prev >= 1 && prev <= limit) {
        qtySelect.value = String(prev);
        qtySelect.disabled = false;
      } else if (limit > 0) {
        qtySelect.value = String(limit);
        qtySelect.disabled = false;
      } else {
        qtySelect.value = '1';
        qtySelect.disabled = true;
      }
      // Also disable add_to_cart when none available
      var addBtn = document.querySelector('.add_to_cart');
      if (addBtn) {
        if (limit > 0) { addBtn.removeAttribute('disabled'); }
        else { addBtn.setAttribute('disabled', 'disabled'); }
      }
    }
  }

  function init() {
    var cfg = (window.SkuPriceConfig || {});
    if (!cfg || !Array.isArray(cfg.skuData)) return;
    var handler = function () { recompute(cfg); };
    document.addEventListener('change', function (ev) {
      if (ev.target && (ev.target.name === 'size' || ev.target.name === 'model')) {
        handler();
      }
    });
    // Initial run
    handler();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();


