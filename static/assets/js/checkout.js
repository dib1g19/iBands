function checkoutReadJson(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
}
const checkoutConfig = checkoutReadJson('checkout-config');
const checkoutUrls = checkoutConfig.urls;
window.savedDestinations = checkoutReadJson('saved-destinations') || [];
window.orderDestination = checkoutReadJson('order-destination');
window.checkoutContact = checkoutReadJson('checkout-contact') || {};
window.savedForCarrier = function(carrier) {
    return window.savedDestinations.filter(function(dest) {
        return (dest.delivery_method || '').split('_')[0] === carrier;
    });
};
window.sameDestination = function(left, right) {
    if (!left || !right || left.delivery_method !== right.delivery_method) return false;
    var method = left.delivery_method || '';
    if (method.endsWith('_office') || method.endsWith('_locker')) {
        return String(left.office_code || '') === String(right.office_code || '');
    }
    return (left.city || '').trim().toLowerCase() === (right.city || '').trim().toLowerCase()
        && (left.address || '').trim().toLowerCase() === (right.address || '').trim().toLowerCase();
};
window.markSavedDestination = function(container, id) {
    if (!container) return;
    container.querySelectorAll('button').forEach(function(button) {
        var selected = String(button.dataset.id) === String(id);
        button.classList.toggle('btn-primary', selected);
        button.classList.toggle('btn-outline-secondary', !selected);
    });
};
window.renderSavedDestinations = function(container, rows, onPick) {
    if (!container) return;
    container.innerHTML = '';
    if (!rows.length) {
        container.style.display = 'none';
        return;
    }
    container.style.display = '';
    rows.forEach(function(dest) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-sm btn-outline-secondary rounded me-2 mb-2';
        button.dataset.id = dest.id;
        var place = dest.office_name || dest.address || '';
        button.textContent = [dest.city, place].filter(Boolean).join(', ');
        if (dest.is_main) button.textContent += ' · основен';
        button.addEventListener('click', function() {
            onPick(dest);
            window.markSavedDestination(container, dest.id);
        });
        container.appendChild(button);
    });
};
window.fillContactFields = function(prefix, dest, overwrite) {
    var contact = window.checkoutContact || {};
    var source = dest || {};
    var fields = {
        name: source.name || contact.name || '',
        phone: source.phone || contact.phone || '',
        email: source.email || contact.email || '',
        face: source.face || ''
    };
    Object.keys(fields).forEach(function(key) {
        var el = document.getElementById(prefix + key);
        if (!el) return;
        if (overwrite || !el.value) el.value = fields[key];
    });
};
window.initialDestination = function(carrier) {
    var orderDest = window.orderDestination;
    if (orderDest && (orderDest.delivery_method || '').split('_')[0] === carrier) return orderDest;
    var rows = window.savedForCarrier(carrier);
    for (var i = 0; i < rows.length; i++) {
        if (rows[i].is_main) return rows[i];
    }
    return null;
};

// Helper: toggle loading state on the visible "Завърши поръчка" button
function setContinueLoading(isLoading) {
    var continueBtn = document.getElementById('continue-payment');
    if (!continueBtn) return;
    document.querySelectorAll('input[name="shipping_method"], input[name="payment_method"]').forEach(function (radio) {
        radio.disabled = isLoading;
    });
    if (isLoading) {
        continueBtn.disabled = true;
        continueBtn.innerHTML = 'Завърши поръчка <i class="fas fa-spinner fa-spin ms-2"></i>';
    } else {
        continueBtn.disabled = false;
        continueBtn.innerHTML = 'Завърши поръчка';
    }
}

// Helper to get CSRF token from cookies
function getCookie(name) {
    let cookieValue = null
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';')
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim()
            if (cookie.startsWith(name + '=')) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1))
                break
            }
        }
    }
    return cookieValue
}
const csrftoken = getCookie('csrftoken')

// Persist selected payment method immediately so it survives refresh/failure
function persistPaymentMethod(method) {
    try {
        fetch(checkoutUrls.set_payment_method, {
            method: 'POST',
            headers: { 'X-CSRFToken': csrftoken, 'Content-Type': 'application/json' },
            body: JSON.stringify({ payment_method: method })
        }).then(function() { /* ignore result; UI updates independently */ }).catch(function(){});
    } catch (e) { /* no-op */ }
}

// --- SHIPPING & PAYMENT METHOD LOGIC ---
let selectedPayment = null;
let selectedShipping = null;
const shippingPrices = {
    econt: { shipping_price_cod: null },
    speedy: { shipping_price_cod: null },
    pigeon: { shipping_price_cod: null },
};

function formatDualCurrency(value) {
    const eur = parseFloat(value);
    if (isNaN(eur)) return '-';
    const fmt = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
    return eur.toLocaleString('bg-BG', fmt) + ' €';
}

function updateSummaryForPayment() {
    const shippingSummaryElem = document.getElementById('shipping-summary-value');
    const totalSummaryElem = document.getElementById('total-summary-value');
    const courierPrice = selectedPayment ? shippingPrices[selectedShipping]?.shipping_price_cod : null;
    const shipping = selectedShipping === 'pickup' ? 0 : (courierPrice ?? null);
    const officeSelected = !!document.getElementById(selectedShipping + '_office_name')?.value;

    const subtotal = Number(document.getElementById('backend-order-subtotal')?.dataset.value);
    const discount = Number(document.getElementById('backend-order-saved')?.dataset.value);
    const goods = Math.max(0, subtotal - discount);
    const shippingWidget = window.FreeShippingWidget;
    let freeDeliveryThreshold = 40;
    let prizeNow = false;
    try {
        if (shippingWidget) {
            shippingWidget.update();
            if (shippingWidget.officeThreshold) freeDeliveryThreshold = shippingWidget.officeThreshold();
            if (shippingWidget.prizeApplies) prizeNow = shippingWidget.prizeApplies();
        }
    } catch (e) {}
    const freeOffice = shipping !== null && officeSelected && (prizeNow || goods >= freeDeliveryThreshold);
    const total = goods + (freeOffice ? 0 : Number(shipping ?? 0));
    if (shippingSummaryElem) {
        shippingSummaryElem.textContent = freeOffice
            ? 'Безплатна доставка до офис или автомат'
            : formatDualCurrency(shipping);
    }
    if (totalSummaryElem) {
        totalSummaryElem.textContent = formatDualCurrency(total);
    }
}

document.addEventListener('DOMContentLoaded', function() {
    const paymentCardRadio = document.getElementById('payment-card');
    const paymentCodRadio = document.getElementById('payment-cod');
    const shippingRadios = document.querySelectorAll('input[name="shipping_method"]');
    const cashLabel = document.getElementById('payment-cash-label');
    const deliveryEstimate = document.getElementById('payment-card-alert');
    const freeShipBox = document.getElementById('free-ship-box');

    // Ensure no payment method is preselected
    if (paymentCardRadio) paymentCardRadio.checked = false;
    if (paymentCodRadio) paymentCodRadio.checked = false;

    function updateShippingSelection() {
        selectedShipping = document.querySelector('input[name="shipping_method"]:checked')?.value || null;
        const pickup = selectedShipping === 'pickup';
        cashLabel.textContent = pickup ? 'Плащане в брой при вземане' : 'Наложен платеж';
        deliveryEstimate.classList.toggle('d-none', pickup);
        freeShipBox.classList.toggle('d-none', pickup);
        updateSummaryForPayment();
    }

    if (paymentCardRadio && paymentCodRadio) {
        paymentCardRadio.addEventListener('change', function(){
            selectedPayment = 'card';
            persistPaymentMethod('card');
            updateSummaryForPayment();
            var activeForm = window.deliveryForms && window.deliveryForms[selectedShipping];
            activeForm?.quote?.();
        });
        paymentCodRadio.addEventListener('change', function(){
            selectedPayment = 'cash_on_delivery';
            persistPaymentMethod('cash_on_delivery');
            updateSummaryForPayment();
            var activeForm = window.deliveryForms && window.deliveryForms[selectedShipping];
            activeForm?.quote?.();
        });
    }
    shippingRadios.forEach(function (radio) { radio.addEventListener('change', updateShippingSelection); });
    updateShippingSelection();
});

document.addEventListener('DOMContentLoaded', function() {
    document.getElementById('continue-payment').addEventListener('click', function() {
        setContinueLoading(true);
        var errorBlock = document.getElementById('checkout-error-block');
        var paymentErrorBlock = document.getElementById('payment-error-block');
        var shippingErrorBlock = document.getElementById('shipping-error-block');
        if (errorBlock) errorBlock.innerHTML = '';
        if (paymentErrorBlock) paymentErrorBlock.innerHTML = '';
        if (shippingErrorBlock) shippingErrorBlock.innerHTML = '';
        // Determine which (if any) method is missing
        var missingPayment = !selectedPayment;
        var missingShipping = !selectedShipping;
        if (missingPayment || missingShipping) {
            if (missingPayment) {
                if (paymentErrorBlock) {
                    paymentErrorBlock.innerHTML = '<div class="alert alert-danger">Моля, изберете метод на плащане!</div>';
                    paymentErrorBlock.scrollIntoView({ behavior: "smooth", block: "center" });
                }
            } else if (missingShipping) {
                if (shippingErrorBlock) {
                    shippingErrorBlock.innerHTML = '<div class="alert alert-danger">Моля, изберете метод на доставка!</div>';
                    shippingErrorBlock.scrollIntoView({ behavior: "smooth", block: "center" });
                }
            }
            setContinueLoading(false);
            return;
        }
        if (window.deliveryForms?.[selectedShipping]) {
            payDelivery(selectedShipping, this, selectedPayment);
        } else {
            errorBlock.innerHTML = '<div class="alert alert-danger">Поръчката не може да бъде завършена. Обновете страницата и опитайте отново.</div>';
            setContinueLoading(false);
        }
    });
});

const cardUrl = checkoutUrls.stripe_payment;
const codUrl = checkoutUrls.cod_payment;
bindPickupForm({ saveUrl: checkoutUrls.save_pickup, cardUrl, codUrl });
bindDeliveryForm({
    carrier: 'econt',
    label: 'Еконт',
    door: 'econt',
    office: 'econt_office',
    cityKey: 'city_id',
    street: true,
    price: shippingPrices.econt,
    saveUrl: checkoutUrls.save_econt_address,
    cardUrl,
    codUrl,
    cityText: function (city) {
        return city.name + (city.postal_code ? ' ' + city.postal_code : '');
    },
    cityValue: function (city) { return city.name || ''; },
    officeText: function (office) {
        return (office.type === 'locker' ? 'Автомат' : 'Офис') + ': ' + (office.name || '');
    },
    cities: function (query) {
        if (!query || query.trim().length < 2) return Promise.resolve([]);
        return fetch(checkoutUrls.econt_find_cities + '?q=' + encodeURIComponent(query.trim()))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.cities) || []; });
    },
    offices: function (cityId) {
        if (!cityId) return Promise.resolve([]);
        return fetch(checkoutUrls.econt_find_offices + '?city_id=' + encodeURIComponent(cityId))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.offices) || []; });
    },
    streets: function (cityId, query) {
        return fetch(checkoutUrls.econt_find_streets + '?city_id=' + encodeURIComponent(cityId) + '&q=' + encodeURIComponent(query))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.streets) || []; });
    },
    quoteUrl: function (body) {
        var door = body.delivery_method === 'econt';
        if (door ? !body.city_id : !body.office_code) return '';
        var params = new URLSearchParams();
        if (body.city) params.set('city', body.city);
        if (body.post_code) params.set('post_code', body.post_code);
        if (body.address) params.set('address', body.address);
        if (body.office_code) params.set('office_id', body.office_code);
        if (body.phone) params.set('phone', body.phone);
        if (body.name) params.set('name', body.name);
        if (body.email) params.set('email', body.email);
        if (selectedPayment === 'cash_on_delivery') params.set('payment', 'cod');
        return checkoutUrls.econt_quote + '?' + params.toString();
    },
    ready: function (body) {
        if (!body.phone || !body.city_id) return false;
        if (body.delivery_method === 'econt') return !!(body.street_id && body.street_number);
        return !!body.office_code;
    }
});
bindDeliveryForm({
    carrier: 'speedy',
    label: 'Спиди',
    door: 'speedy',
    office: 'speedy_office',
    cityKey: 'site_id',
    street: false,
    price: shippingPrices.speedy,
    saveUrl: checkoutUrls.save_speedy_address,
    cardUrl,
    codUrl,
    cities: function (query) {
        if (!query || query.trim().length < 2) return Promise.resolve([]);
        return fetch(checkoutUrls.speedy_find_sites + '?q=' + encodeURIComponent(query.trim()))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.sites) || []; });
    },
    offices: function (cityId) {
        if (!cityId) return Promise.resolve([]);
        return fetch(checkoutUrls.speedy_find_offices + '?site_id=' + encodeURIComponent(cityId))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.offices) || []; });
    },
    quoteUrl: function (body) {
        var office = body.delivery_method === 'speedy_office';
        if (office ? !body.office_code : !body.address) return '';
        var params = new URLSearchParams();
        if (body.site_id) params.set('site_id', body.site_id);
        if (body.office_code) params.set('office_id', body.office_code);
        if (body.city) params.set('city', body.city);
        if (body.address) params.set('address', body.address);
        if (body.post_code) params.set('post_code', body.post_code);
        if (body.phone) params.set('phone', body.phone);
        if (body.name) params.set('name', body.name);
        if (body.email) params.set('email', body.email);
        if (selectedPayment === 'cash_on_delivery') params.set('payment', 'cod');
        return checkoutUrls.speedy_quote + '?' + params.toString();
    },
    ready: function (body) {
        if (!body.phone) return false;
        return body.delivery_method === 'speedy_office' ? !!body.office_code : !!body.address;
    }
});
bindDeliveryForm({
    carrier: 'pigeon',
    label: 'Pigeon Express',
    door: 'pigeon',
    office: 'pigeon_office',
    lockerMethod: 'pigeon_locker',
    cityKey: 'city_id',
    street: true,
    price: shippingPrices.pigeon,
    saveUrl: checkoutUrls.save_pigeon_address,
    cardUrl,
    codUrl,
    officeText: function (office) {
        return (office.type === 'locker' ? 'Автомат' : 'Офис') + ': ' + (office.name || '');
    },
    cities: function (query) {
        if (!query || query.trim().length < 2) return Promise.resolve([]);
        return fetch(checkoutUrls.pigeon_find_cities + '?q=' + encodeURIComponent(query.trim()))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.cities) || []; });
    },
    offices: function (cityId) {
        if (!cityId) return Promise.resolve([]);
        return fetch(checkoutUrls.pigeon_find_offices + '?city_id=' + encodeURIComponent(cityId))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.offices) || []; });
    },
    streets: function (cityId, query) {
        return fetch(checkoutUrls.pigeon_find_streets + '?city_id=' + encodeURIComponent(cityId) + '&q=' + encodeURIComponent(query))
            .then(function (response) { return response.json(); })
            .then(function (data) { return (data && data.streets) || []; });
    },
    quoteUrl: function (body) {
        var door = body.delivery_method === 'pigeon';
        if (door ? !body.city_id : !body.office_code) return '';
        var params = new URLSearchParams();
        params.set('delivery_type', body.delivery_method === 'pigeon_locker' ? 'locker' : (door ? 'address' : 'office'));
        if (body.city_id) params.set('city_id', body.city_id);
        if (body.street_id) params.set('street_id', body.street_id);
        if (body.street_number) params.set('street_number', body.street_number);
        if (body.office_code) params.set('office_id', body.office_code);
        if (body.post_code) params.set('postal_code', body.post_code);
        if (selectedPayment === 'cash_on_delivery') params.set('payment', 'cod');
        return checkoutUrls.pigeon_quote + '?' + params.toString();
    },
    ready: function (body) {
        if (!body.phone || !body.city_id) return false;
        if (body.delivery_method === 'pigeon') return !!(body.street_id && body.street_number);
        return !!body.office_code;
    }
});

document.querySelectorAll('.shipping-card-logo').forEach(function (logo) {
    function hide() { logo.hidden = true; }
    logo.addEventListener('error', hide);
    if (logo.complete && !logo.naturalWidth) hide();
});

if (typeof window.gtag === 'function') {
    window.gtag('event', 'begin_checkout', {
        items: checkoutConfig.items.map(item => ({ ...item, currency: 'EUR' })),
        value: checkoutConfig.value,
        currency: 'EUR'
    });
}
if (typeof window.fbq === 'function') {
    window.fbq('track', 'InitiateCheckout', {
        content_ids: checkoutConfig.items.map(item => item.id),
        contents: checkoutConfig.items.map(item => ({
            id: item.id, quantity: item.quantity, item_price: item.price
        })),
        value: checkoutConfig.value,
        currency: 'EUR'
    });
}
