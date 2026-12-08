// One checkout form for every courier we host. A courier supplies its lookups, quote, and the fields its API needs.
(function () {
    function el(id) {
        return document.getElementById(id);
    }
    function text(node) {
        return (node && node.value ? node.value : '').trim();
    }
    function postalOf(item) {
        return (item && (item.postCode || item.postcode || item.postal_code)) || '';
    }
    function labelOf(item) {
        return ((item.type || '') + ' ' + (item.name || '')).trim();
    }
    function norm(value) {
        return (value || '').toString().trim().toLowerCase();
    }
    function findMatch(items, id, name) {
        var list = items || [];
        var byId = id && list.find(function (item) { return String(item.id) === String(id); });
        if (byId) return byId;
        var wanted = norm(name);
        if (!wanted) return null;
        return list.find(function (item) {
            return norm(labelOf(item)) === wanted || norm(item.name) === wanted;
        }) || null;
    }
    function clearBox(node) {
        if (!node) return;
        node.innerHTML = '';
        node.style.display = 'none';
    }
    function option(label, onPick) {
        var link = document.createElement('a');
        link.href = '#';
        link.className = 'list-group-item list-group-item-action';
        link.textContent = label;
        link.addEventListener('click', function (event) {
            event.preventDefault();
            onPick();
        });
        return link;
    }

    window.deliveryForms = {};
    var pendingAutosave = Promise.resolve();

    function deliveryError(block, message) {
        var alertBox = document.createElement('div');
        alertBox.className = 'alert alert-danger';
        alertBox.setAttribute('role', 'alert');
        alertBox.textContent = message;
        block.replaceChildren(alertBox);
        block.scrollIntoView({ behavior: 'smooth', block: 'center' });
        setContinueLoading(false);
    }

    async function submitDelivery(config, body, errorBlock, paymentType) {
        try {
            await pendingAutosave;
            if (body.outage_token) {
                var review = await fetch(checkoutUrls.request_delivery_review, {
                    method: 'POST',
                    headers: { 'X-CSRFToken': csrftoken, 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                });
                var result = await review.json();
                if (review.ok && result.returnUrl) window.location.assign(result.returnUrl);
                else {
                    if (result.quote_required) window.deliveryForms[config.carrier].quote();
                    deliveryError(errorBlock, result.message || 'Заявката не е изпратена. Опитайте отново.');
                }
                return;
            }
            var saved = await fetch(config.saveUrl, {
                method: 'POST',
                headers: { 'X-CSRFToken': csrftoken, 'Content-Type': 'application/json' },
                body: JSON.stringify(body)
            });
            var destination = await saved.json();
            if (!saved.ok || !destination.success) {
                if (destination.quote_required) window.deliveryForms[config.carrier]?.quote?.();
                deliveryError(errorBlock, destination.message || 'Възникна грешка при запазване на данните за доставка.');
                return;
            }
            var response = await fetch(paymentType === 'card' ? config.cardUrl : config.codUrl, {
                method: 'POST',
                headers: { 'X-CSRFToken': csrftoken },
                body: new URLSearchParams({ quote_token: body.quote_token ?? '' })
            });
            if (!response.ok) {
                var error = await response.json();
                if (error.quote_required) window.deliveryForms[config.carrier]?.quote?.();
                deliveryError(errorBlock, error.message || 'Поръчката не можа да бъде завършена.');
                return;
            }
            if (paymentType === 'card') {
                var session = await response.json();
                if (session.returnUrl) {
                    window.location.assign(session.returnUrl);
                    return;
                }
                var result = await Stripe(checkoutConfig.stripePublicKey).redirectToCheckout({ sessionId: session.sessionId });
                if (result && result.error) deliveryError(errorBlock, result.error.message);
            } else if (response.redirected) {
                window.location.assign(response.url);
            } else {
                throw new Error('Cash checkout did not redirect');
            }
        } catch (e) {
            deliveryError(errorBlock, 'Поръчката не можа да бъде завършена. Моля, проверете данните и опитайте отново.');
        }
    }

    window.bindPickupForm = function (config) {
        var name = el('pickup_name');
        var phone = el('pickup_phone');
        var email = el('pickup_email');
        var errorBlock = el('pickup-error-block');
        window.fillContactFields('pickup_', window.orderDestination, false);
        window.deliveryForms.pickup = {
            pay: function (paymentType) {
                errorBlock.replaceChildren();
                if (![name, phone, email].every(function (input) { return input.reportValidity(); })) {
                    setContinueLoading(false);
                    return;
                }
                submitDelivery(config, { name: text(name), phone: text(phone), email: text(email) }, errorBlock, paymentType);
            }
        };
    };

    window.bindDeliveryForm = function (config) {
        var carrier = config.carrier;
        var citySearch = el(carrier + '_city_search');
        var citySuggestions = el(carrier + '_city_suggestions');
        var cityIdInput = el(carrier + '_' + config.cityKey);
        var officeSearch = el(carrier + '_office_search');
        var officeSuggestions = el(carrier + '_office_suggestions');
        var officeCodeInput = el(carrier + '_office_code');
        var officeNameHidden = el(carrier + '_office_name');
        var officeTypeInput = config.lockerMethod ? el(carrier + '_office_type') : null;
        var addressInput = config.street ? null : el(carrier + '_address');
        var streetSearch = config.street ? el(carrier + '_street_search') : null;
        var streetSuggestions = config.street ? el(carrier + '_street_suggestions') : null;
        var streetIdInput = config.street ? el(carrier + '_street_id') : null;
        var streetNumber = config.street ? el(carrier + '_street_number') : null;
        var postCodeInput = el(carrier + '_post_code');
        var modeOffice = el(carrier + '_mode_office');
        var modeAddress = el(carrier + '_mode_address');
        var quoteTimer = null;
        var quoteRevision = 0;
        var quoteToken = null;
        var saveTimer = null;
        var cityTimer = null;
        var streetTimer = null;
        var lastKey = null;

        function selected() {
            var radio = el('shipping-' + carrier);
            return !!(radio && radio.checked);
        }
        function officeMode() {
            var mode = document.querySelector('input[name="' + carrier + '_delivery_mode"]:checked');
            return !!(mode && mode.value === 'office');
        }
        function method() {
            if (!officeMode()) return config.door;
            if (config.lockerMethod && officeTypeInput && officeTypeInput.value === 'locker') return config.lockerMethod;
            return config.office;
        }
        function addressLine() {
            if (!config.street) return text(addressInput);
            return (text(streetSearch) + ' ' + text(streetNumber)).trim();
        }
        function destination() {
            var office = officeMode();
            var body = {
                delivery_method: method(),
                city: text(citySearch),
                address: office ? '' : addressLine(),
                office_code: office ? text(officeCodeInput) : '',
                post_code: text(postCodeInput)
            };
            body[config.cityKey] = text(cityIdInput);
            if (config.street) {
                body.street_id = office ? '' : text(streetIdInput);
                body.street_number = office ? '' : text(streetNumber);
            }
            return body;
        }
        function payload() {
            return {
                ...destination(),
                name: text(el(carrier + '_name')),
                phone: text(el(carrier + '_phone')),
                email: text(el(carrier + '_email')),
                face: text(el(carrier + '_face')),
                office_name: officeMode() ? text(officeNameHidden) : '',
            };
        }
        function quote(retry = false) {
            clearTimeout(quoteTimer);
            var revision = ++quoteRevision;
            quoteToken = null;
            config.price.shipping_price_cod = null;
            if (config.price.error) el(carrier + '-error-block').replaceChildren();
            config.price.error = null;
            config.price.retryable = false;
            config.price.outageToken = null;
            config.price.retrying = retry === true;
            updateSummaryForPayment();
            if (!selected() || !selectedPayment) return;
            quoteTimer = setTimeout(async function () {
                var body = destination();
                if (!selected() || !config.ready(body)) return;
                body.payment_method = selectedPayment;
                var response;
                var data;
                try {
                    response = await fetch(config.quoteUrl, {
                        method: 'POST',
                        headers: { 'X-CSRFToken': csrftoken, 'Content-Type': 'application/json' },
                        body: JSON.stringify(body)
                    });
                    data = await response.json();
                } catch (e) {
                    // Use the default message when the server response cannot be read.
                }
                if (!selected() || revision !== quoteRevision) return;
                config.price.retrying = false;
                if (response?.ok && data?.quote_token && data.quote?.price != null) {
                    quoteToken = data.quote_token;
                    config.price.shipping_price_cod = parseFloat(data.quote.price).toFixed(2);
                } else {
                    config.price.outageToken = data?.outage_token;
                    config.price.retryable = Boolean(data?.retryable || !response || response.status >= 500);
                    config.price.error = data?.error || data?.message || 'Цената за доставка не е достъпна.';
                }
                updateSummaryForPayment();
            }, 300);
        }
        function save() {
            if (!selected()) return;
            clearTimeout(saveTimer);
            saveTimer = setTimeout(function () {
                pendingAutosave = pendingAutosave.then(async function () {
                    if (!selected() || el('continue-payment').disabled) return;
                    var key = JSON.stringify(payload());
                    if (key === lastKey) return;
                    var response = await fetch(config.saveUrl, {
                        method: 'POST',
                        headers: { 'X-CSRFToken': csrftoken, 'Content-Type': 'application/json' },
                        body: key
                    });
                    var data = await response.json();
                    if (data && data.success) lastKey = key;
                }).catch(function () {});
            }, 400);
        }
        function changed() {
            quote();
            save();
        }
        function clearOffice() {
            if (officeSearch) officeSearch.value = '';
            if (officeCodeInput) officeCodeInput.value = '';
            if (officeNameHidden) officeNameHidden.value = '';
            if (officeTypeInput) officeTypeInput.value = '';
            clearBox(officeSuggestions);
        }
        function clearStreet() {
            if (streetSearch) streetSearch.value = '';
            if (streetIdInput) streetIdInput.value = '';
            if (streetNumber) streetNumber.value = '';
            clearBox(streetSuggestions);
        }
        function renderChoices(container, items, label, onPick) {
            clearBox(container);
            (items || []).slice(0, 10).forEach(function (item) {
                container.appendChild(option(label(item), function () { onPick(item); }));
            });
            if (container.childElementCount) container.style.display = 'block';
        }
        function cityLabel(item) {
            return config.cityText ? config.cityText(item) : labelOf(item);
        }
        function pickCity(item) {
            citySearch.value = config.cityValue ? config.cityValue(item) : labelOf(item);
            cityIdInput.value = item.id || '';
            if (postCodeInput && postalOf(item)) postCodeInput.value = postalOf(item);
            clearOffice();
            clearStreet();
            clearBox(citySuggestions);
            config.offices(cityIdInput.value).then(function (offices) {
                officeSuggestions._all = offices || [];
                renderChoices(officeSuggestions, officeSuggestions._all, officeText, pickOffice);
            }).catch(function () {});
            changed();
        }
        function pickOffice(item) {
            officeSearch.value = item.name || '';
            officeCodeInput.value = item.id || '';
            officeNameHidden.value = item.name || '';
            if (officeTypeInput) officeTypeInput.value = item.type || 'office';
            if (postCodeInput && postalOf(item)) postCodeInput.value = postalOf(item);
            clearBox(officeSuggestions);
            changed();
        }
        function officeText(item) {
            if (config.officeText) return config.officeText(item);
            return item.name || ('Офис ' + item.id);
        }
        function pickStreet(item) {
            streetSearch.value = labelOf(item);
            streetIdInput.value = item.id || '';
            if (postCodeInput && postalOf(item)) postCodeInput.value = postalOf(item);
            clearBox(streetSuggestions);
            changed();
        }
        function setMode(mode, persist) {
            var office = mode === 'office';
            if (modeOffice) modeOffice.checked = office;
            if (modeAddress) modeAddress.checked = !office;
            document.querySelectorAll('.' + carrier + '-address-field').forEach(function (node) {
                node.style.display = office ? 'none' : 'block';
            });
            document.querySelectorAll('.' + carrier + '-office-field').forEach(function (node) {
                node.style.display = office ? 'block' : 'none';
            });
            if (office) {
                clearStreet();
                if (addressInput) addressInput.value = '';
            } else {
                clearOffice();
            }
            if (persist) changed();
        }
        function setPostalFrom(item) {
            if (postCodeInput && item && postalOf(item)) postCodeInput.value = postalOf(item);
        }
        async function apply(dest) {
            var office = dest.delivery_method !== config.door;
            setMode(office ? 'office' : 'address', false);
            window.fillContactFields(carrier + '_', dest, true);
            if (postCodeInput && dest.post_code) postCodeInput.value = dest.post_code;
            if (citySearch) citySearch.value = dest.city || '';
            var cityId = dest[config.cityKey] || '';
            if (cityIdInput) cityIdInput.value = cityId;
            var streetLabel = '';
            if (office) {
                if (officeSearch) officeSearch.value = dest.office_name || '';
                if (officeCodeInput) officeCodeInput.value = dest.office_code || '';
                if (officeNameHidden) officeNameHidden.value = dest.office_name || '';
                if (officeTypeInput) officeTypeInput.value = dest.delivery_method === config.lockerMethod ? 'locker' : 'office';
            } else if (config.street) {
                var number = dest.street_number || '';
                if (streetNumber) streetNumber.value = number;
                streetLabel = (dest.address || '').trim();
                if (number && streetLabel.toLowerCase().endsWith(number.toLowerCase())) {
                    streetLabel = streetLabel.slice(0, -number.length).trim();
                }
                if (streetSearch) streetSearch.value = streetLabel;
                if (streetIdInput) streetIdInput.value = dest.street_id || '';
            } else if (addressInput) {
                addressInput.value = dest.address || '';
            }
            if (!cityId && (dest.city || '').trim().length >= 2) {
                try {
                    var city = findMatch(await config.cities(dest.city), '', dest.city);
                    if (city) {
                        cityId = city.id || '';
                        if (cityIdInput) cityIdInput.value = cityId;
                        if (citySearch) citySearch.value = labelOf(city);
                        if (!dest.post_code) setPostalFrom(city);
                    }
                } catch (e) { /* keep the stored city text */ }
            }
            if (office && cityId) {
                try {
                    var offices = await config.offices(cityId);
                    officeSuggestions._all = offices || [];
                    var picked = findMatch(offices, dest.office_code, dest.office_name);
                    if (picked) {
                        officeSearch.value = picked.name || '';
                        officeCodeInput.value = picked.id || '';
                        officeNameHidden.value = picked.name || '';
                        if (officeTypeInput) officeTypeInput.value = picked.type || officeTypeInput.value;
                        setPostalFrom(picked);
                    }
                } catch (e) { /* keep the stored office text */ }
            } else if (!office && config.street && !dest.street_id && cityId && streetLabel.length >= 2) {
                try {
                    var street = findMatch(await config.streets(cityId, streetLabel), '', streetLabel);
                    if (street) {
                        if (streetSearch) streetSearch.value = labelOf(street);
                        if (streetIdInput) streetIdInput.value = street.id || '';
                        setPostalFrom(street);
                    }
                } catch (e) { /* keep the stored street text */ }
            }
            changed();
        }
        function pay(paymentType) {
            var body = payload();
            var errorBlock = el(carrier + '-error-block');
            errorBlock.replaceChildren();
            if (!config.ready(body) || !body.phone) {
                deliveryError(errorBlock, 'Моля, попълнете адреса за доставка за ' + config.label + '!');
                return;
            }
            if (config.price.outageToken) {
                for (const field of ['name', 'phone', 'email']) {
                    const input = el(carrier + '_' + field);
                    if (!text(input) || !input.validity.valid) {
                        deliveryError(errorBlock, 'Попълнете име, телефон и валиден имейл за връзка.');
                        input.focus();
                        return;
                    }
                }
                body.outage_token = config.price.outageToken;
                body.payment_method = paymentType;
                submitDelivery(config, body, errorBlock, paymentType);
                return;
            }
            if (!quoteToken) {
                deliveryError(errorBlock, config.price.error || 'Изчакайте да се изчисли цената за доставка и опитайте отново.');
                return;
            }
            body.quote_token = quoteToken;
            body.payment_method = paymentType;
            submitDelivery(config, body, errorBlock, paymentType);
        }

        if (citySearch) {
            citySearch.addEventListener('input', function () {
                clearTimeout(cityTimer);
                cityIdInput.value = '';
                clearOffice();
                if (streetIdInput) streetIdInput.value = '';
                var query = citySearch.value.trim();
                cityTimer = setTimeout(function () {
                    config.cities(query).then(function (cities) {
                        renderChoices(citySuggestions, cities, cityLabel, pickCity);
                    }).catch(function () {});
                }, 300);
                changed();
            });
        }
        if (officeSearch) {
            officeSearch.addEventListener('input', function () {
                officeCodeInput.value = '';
                officeNameHidden.value = '';
                if (officeTypeInput) officeTypeInput.value = '';
                var all = officeSuggestions._all || [];
                var query = officeSearch.value.toLowerCase();
                var filtered = query ? all.filter(function (item) {
                    return (item.name || '').toLowerCase().indexOf(query) !== -1;
                }) : all;
                renderChoices(officeSuggestions, filtered, officeText, pickOffice);
                changed();
            });
        }
        if (streetSearch) {
            streetSearch.addEventListener('input', function () {
                clearTimeout(streetTimer);
                streetIdInput.value = '';
                var query = streetSearch.value.trim();
                streetTimer = setTimeout(function () {
                    if (!cityIdInput.value || query.length < 2) {
                        clearBox(streetSuggestions);
                        return;
                    }
                    config.streets(cityIdInput.value, query).then(function (streets) {
                        renderChoices(streetSuggestions, streets, labelOf, pickStreet);
                    }).catch(function () {});
                }, 300);
                changed();
            });
        }
        [addressInput, streetNumber].forEach(function (input) {
            if (input) input.addEventListener('input', changed);
        });
        ['name', 'face', 'phone', 'email'].forEach(function (field) {
            var input = el(carrier + '_' + field);
            if (input) input.addEventListener('input', save);
        });
        document.addEventListener('click', function (event) {
            if (citySuggestions && !citySuggestions.contains(event.target) && event.target !== citySearch) clearBox(citySuggestions);
            if (streetSuggestions && !streetSuggestions.contains(event.target) && event.target !== streetSearch) clearBox(streetSuggestions);
            if (officeSuggestions && !officeSuggestions.contains(event.target) && event.target !== officeSearch) clearBox(officeSuggestions);
        });
        if (modeOffice && modeAddress) {
            setMode('office', false);
            modeAddress.addEventListener('change', function () { if (this.checked) setMode('address', true); });
            modeOffice.addEventListener('change', function () { if (this.checked) setMode('office', true); });
        }
        var radio = el('shipping-' + carrier);
        if (radio) {
            radio.addEventListener('change', function () {
                if (!radio.checked) return;
                changed();
            });
        }
        var rows = window.savedForCarrier(carrier);
        var saved = el(carrier + '-saved');
        window.renderSavedDestinations(saved, rows, apply);
        var initial = window.initialDestination(carrier);
        if (initial) {
            apply(initial);
            var match = rows.filter(function (dest) { return window.sameDestination(dest, initial); })[0];
            if (match) window.markSavedDestination(saved, match.id);
        } else {
            window.fillContactFields(carrier + '_', null, false);
        }

        window.deliveryForms[carrier] = { quote: quote, pay: pay };
    };

    window.payDelivery = function (carrier, _button, paymentType) {
        window.deliveryForms[carrier].pay(paymentType);
    };

    function setShippingBlock(block, open) {
        if (!block) return;
        block.inert = !open;
        var panel = block.querySelector('.shipping-panel');
        if (!panel) return;
        if (panel._anim) {
            var held = panel.getBoundingClientRect().height;
            panel._anim.onfinish = null;
            panel._anim.cancel();
            panel.style.height = held + 'px';
            panel._anim = null;
        }
        var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        var from = panel.getBoundingClientRect().height;
        if (open) {
            block.classList.add('open');
            block.classList.remove('settled');
            var to = panel.scrollHeight;
            var finish = function () {
                if (!block.classList.contains('open')) return;
                panel.style.height = 'auto';
                block.classList.add('settled');
            };
            if (reduce || Math.abs(to - from) < 1) {
                finish();
                return;
            }
            panel.style.height = from + 'px';
            panel._anim = panel.animate(
                [{ height: from + 'px' }, { height: to + 'px' }],
                { duration: 320, easing: 'cubic-bezier(0.4, 0, 0.2, 1)', fill: 'forwards' }
            );
            panel._anim.onfinish = function () {
                panel.style.height = 'auto';
                panel._anim.cancel();
                panel._anim = null;
                finish();
            };
            return;
        }
        if (!block.classList.contains('open') && from < 1) return;
        block.classList.remove('settled', 'open');
        if (reduce || from < 1) {
            panel.style.height = '0px';
            return;
        }
        panel.style.height = from + 'px';
        panel._anim = panel.animate(
            [{ height: from + 'px' }, { height: '0px' }],
            { duration: 320, easing: 'cubic-bezier(0.4, 0, 0.2, 1)', fill: 'forwards' }
        );
        panel._anim.onfinish = function () {
            panel.style.height = '0px';
            panel._anim.cancel();
            panel._anim = null;
        };
    }

    document.addEventListener('DOMContentLoaded', function () {
        var blocks = Array.from(document.querySelectorAll('input[name="shipping_method"]'), function (radio) {
            return { radio: radio, block: el(radio.value + '-shipping-block') };
        }).filter(function (item) { return item.radio && item.block; });
        function updateShippingBlock() {
            blocks.forEach(function (item) { setShippingBlock(item.block, item.radio.checked); });
        }
        if (!blocks.length) return;
        blocks.forEach(function (item) { item.radio.addEventListener('change', updateShippingBlock); });
        updateShippingBlock();
    });
})();
