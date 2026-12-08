$(document).ready(function () {
    const Toast = window.Swal?.mixin({
        toast: true,
        position: "top",
        showConfirmButton: false,
        timer: 2000,
        timerProgressBar: true,
    }) ?? {
        fire({icon, title}) {
            if (icon === "error" && title) window.alert(title);
        },
    };
    function parseNumber(value) {
        if (value === null || value === undefined) return 0;
        const text = String(value).replace(/\s/g, "").replace(/,/g, "");
        const num = parseFloat(text);
        return isNaN(num) ? 0 : num;
    }
    function formatDualCurrency(value) {
        const eur = parseNumber(value);
        const fmt = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
        return eur.toLocaleString("bg-BG", fmt) + " €";
    }
    const csrfToken = document.querySelector('meta[name="csrf-token"]').content;

    const motionAllowed = window.matchMedia("(prefers-reduced-motion: no-preference)");

    function animateStorefront(element, keyframes, options) {
        if (!motionAllowed.matches || !element?.animate) return;
        const styles = getComputedStyle(document.documentElement);
        return element.animate(keyframes, {
            duration: parseFloat(styles.getPropertyValue("--motion-fast")) || 180,
            easing: styles.getPropertyValue("--motion-ease").trim() || "ease-out",
            ...options,
        });
    }

    function updateHeaderCounter(badge, count, replay = false) {
        if (!badge) return;
        const value = badge.querySelector(".nav-counter-value");
        if (!value) {
            badge.textContent = count;
            return;
        }
        const previous = value.textContent;
        if (!replay && previous === String(count)) return;

        value.textContent = count;
        value.style.setProperty("--nav-count-digits", String(count).length);
        rollStorefrontCount(value, previous, count);
    }

    function rollStorefrontCount(value, previous, count, previousText = previous) {
        const badge = value.parentElement;
        badge.querySelector(".counter-outgoing")?.remove();
        value.getAnimations?.().forEach(animation => animation.cancel());
        const direction = Number(count) >= Number(previous) ? 1 : -1;
        if (!animateStorefront(value, {transform: [`translateY(${direction * 100}%)`, "translateY(0)"]})) return;
        const outgoing = document.createElement("span");
        outgoing.className = "counter-outgoing";
        outgoing.textContent = previousText;
        outgoing.style.setProperty("--nav-count-digits", String(previous).length);
        outgoing.setAttribute("aria-hidden", "true");
        badge.append(outgoing);
        const slide = animateStorefront(outgoing, {transform: ["translateY(0)", `translateY(${-direction * 100}%)`]});
        const removeOutgoing = () => outgoing.remove();
        slide.finished.then(removeOutgoing, removeOutgoing);
    }

    window.rollStorefrontCount = rollStorefrontCount;

    function pulseHeaderIcon(selector, added) {
        const icon = document.querySelector(selector);
        icon?.getAnimations?.().forEach(animation => animation.cancel());
        if (added) {
            animateStorefront(icon, [
                {transform: "scale(.92)", easing: "ease-out"},
                {transform: "scale(1.15)", offset: .45, easing: "ease-out"},
                {transform: "scale(1)"},
            ], {duration: 250, easing: "linear"});
        }
    }

    function addToCart(button, form) {
        const button_el = $(button);
        if (button.disabled || button.getAttribute("aria-busy") === "true") return;
        const id = button.dataset.id;
        const qty = Number($(".quantity", form || document).val());
        const price = Number(button.dataset.price);
        const size = $("input[name='size']:checked", form || document).val() || null;
        const model = $("input[name='model']:checked", form || document).val() || null;
        const feedback = form?.querySelector(".pdp-feedback");
        const cartLink = form?.querySelector(".pdp-cart-link");
        const data = form ? $(form).serialize() : {id, qty, size, model};
        const fields = form ? $(form).find("input:enabled:not([type=hidden]), textarea:enabled, [data-quantity-step]:enabled") : $();
        fields.prop("disabled", true);
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
        form?.setAttribute("aria-busy", "true");
        if (feedback) feedback.textContent = "Добавяне в количката…";
        if (cartLink) cartLink.hidden = true;
        let added = null;
        $.ajax({
            url: form?.dataset.cartUrl || "/add-to-cart/",
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            dataType: "json",
            data,
            success: function (response) {
                added = {size, model, qty};
                updateHeaderCounter(document.querySelector(".total_cart_items"), response.total_cart_items, true);
                pulseHeaderIcon(".cart-nav-icon", true);
                if (feedback) {
                    feedback.textContent = response.message;
                    cartLink.hidden = false;
                } else {
                    Toast.fire({icon: "success", html: response.message +
                        '<br><a href="/cart/" class="btn btn-sm btn-primary mt-2 w-100">Виж количката</a>'});
                }
                if (typeof gtag === "function") {
                    const gtagData = {
                        "items": [{
                            "id": id,
                            "name": button_el.attr("data-name") || "",
                            "category": button_el.attr("data-category") || "",
                            "price": price,
                            "quantity": parseInt(qty),
                            "currency": "EUR"
                        }]
                    };
                    gtag('event', 'add_to_cart', gtagData);
                }
                if (typeof fbq === "function") {
                    const fbqData = {
                        content_ids: [id],
                        content_name: button_el.attr("data-name") || "",
                        content_category: button_el.attr("data-category") || "",
                        value: price,
                        currency: "EUR",
                        contents: [{
                            id: id,
                            quantity: parseInt(qty)
                        }]
                    };
                    fbq('track', 'AddToCart', fbqData);
                }
            },
            error: function (xhr) {
                const message = xhr.responseJSON?.error || "Количката не можа да се обнови. Опитайте отново.";
                if (feedback) feedback.textContent = message;
                else Toast.fire({icon: "error", title: message});
            },
            complete: function () {
                fields.prop("disabled", false);
                form?.removeAttribute("aria-busy");
                button.removeAttribute("aria-busy");
                button.disabled = false;
                (form || document).dispatchEvent(new CustomEvent("product-cart-complete", {detail: added}));
            },
        });
    }

    $(document).on("submit", "#purchase", function (event) {
        event.preventDefault();
        addToCart(this.querySelector(".add_to_cart"), this);
    });
    $(document).on("click", ".add_to_cart[type=button]", function () { addToCart(this); });

    function updateCartAmount(element, amount) {
        const previous = Number(element.dataset.value);
        const next = parseNumber(amount);
        if (previous === next) return;
        const previousText = element.textContent;
        element.dataset.value = String(next);
        element.textContent = formatDualCurrency(next);
        rollStorefrontCount(element, previous, next, previousText);
    }

    function updateCartTotals(response) {
        updateHeaderCounter(document.querySelector(".total_cart_items"), response.total_cart_items);
        updateCartAmount(document.getElementById("cart-order-subtotal"), response.cart_sub_total);
        for (const [id, line] of Object.entries(response.lines)) {
            const unit = document.getElementById("item-price-" + id);
            if (!unit) continue;
            const quantity = document.getElementById("cart-qty-" + id);
            const previous = quantity.value;
            quantity.value = line.qty;
            quantity.max = line.max_qty;
            const stepper = quantity.closest("[data-cart-item]");
            stepper.querySelector('[data-quantity-step="-1"]').disabled = line.qty <= 1;
            stepper.querySelector('[data-quantity-step="1"]').disabled = line.qty >= line.max_qty;
            if (previous !== quantity.value) rollStorefrontCount(quantity, previous, line.qty);
            updateCartAmount(document.querySelector(".item_sub_total_" + id), line.sub_total);
            unit.dataset.unitPrice = line.unit_price;
            unit.textContent = formatDualCurrency(line.free_units >= line.qty ? 0 : line.unit_price);
            const promo = document.getElementById("promo-free-" + id);
            promo.classList.toggle("d-none", !line.free_units);
            promo.textContent = line.free_units ? "+" + line.free_units + " бр. безплатно" : "";
        }
        $("#free-ship-box").replaceWith(response.shipping_html);
    }

    async function showCartRemoval(row, message) {
        row.inert = true;
        const height = row.getBoundingClientRect().height + "px";
        await animateStorefront(row, {opacity: [1, 0]})?.finished;

        const label = document.createElement("span");
        label.textContent = message;
        row.replaceChildren(label);
        row.className = "basket-removal";
        animateStorefront(row, {height: [height, row.offsetHeight + "px"], opacity: [0, 1]});

        await new Promise(resolve => setTimeout(resolve, 1800));
        await animateStorefront(row, {height: [row.offsetHeight + "px", "0px"], opacity: [1, 0]})?.finished;
        row.remove();
    }

    $(document).on("click", "[data-cart-item] [data-quantity-step], .delete_cart_item", function () {
        const controls = this.closest("#cart-controls");
        if (controls.disabled || this.disabled) return;
        const stepper = this.closest("[data-cart-item]");
        const itemId = stepper ? stepper.dataset.cartItem : this.dataset.item_id;
        const data = {item_id: itemId};
        if (stepper) data.qty = this.dataset.quantityStep;
        const focused = document.activeElement;
        const status = document.getElementById("cart-status");
        status.textContent = "";
        controls.disabled = true;
        $.ajax({
            url: stepper ? "/add-to-cart/" : "/delete-cart-item/",
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            dataType: "json",
            data,
            success: async response => {
                updateCartTotals(response);
                if (response.lines[itemId]) return;
                const row = this.closest(".basket-item");
                const list = row.parentElement;
                const removal = showCartRemoval(row, response.message);
                const empty = response.total_cart_items === 0;
                if (empty) {
                    controls.querySelector(".basket-summary").remove();
                    document.querySelector(".basket-heading a")?.remove();
                    document.querySelector(".basket-empty").hidden = false;
                }
                status.textContent = response.message;
                if (focused === this) {
                    const target = list.querySelector(".basket-item:not([inert]) .basket-description a") || document.querySelector(".basket-empty a");
                    target?.focus({preventScroll: true});
                }
                await removal;
                if (empty) controls.form.remove();
            },
            error: xhr => {
                if (xhr.responseJSON?.lines) updateCartTotals(xhr.responseJSON);
                Toast.fire({icon: "error", title: xhr.responseJSON?.error || "Количката не можа да се обнови. Опитайте отново."});
            },
            complete: () => {
                controls.disabled = false;
                if (focused === this && document.activeElement === document.body && stepper) {
                    const target = this.disabled ? stepper.querySelector(".quantity") : this;
                    target?.focus({preventScroll: true});
                }
            },
        });
    });

    const wishlistButton = ".add_to_wishlist[data-product_id]";
    const pendingWishlistProducts = new Set();
    const confirmedWishlistProducts = new Map();
    const wishlistSwaps = new WeakMap();
    let wishlistRevision = 0;
    let wishlistQueue = Promise.resolve();

    function confirmWishlistUpdate(response) {
        $("#wishlist-status").text(response.message);
        if (response.total_wishlist_items !== undefined) {
            updateHeaderCounter(document.querySelector(".total_wishlist_items"), response.total_wishlist_items);
        }
        pulseHeaderIcon(".wishlist-nav-icon", response.status === "added");
    }

    function updateWishlist(url, data, onSuccess, onComplete) {
        // Keep counts and the rendered favourites page in the same order as the writes.
        wishlistQueue = wishlistQueue.then(async () => {
            try {
                const response = await $.ajax({
                    url,
                    type: "POST",
                    headers: {"X-CSRFToken": csrfToken, Accept: "application/json"},
                    dataType: "json",
                    data,
                });
                await onSuccess(response);
            } catch {
                Toast.fire({icon: "error", title: "Любимите не можаха да се обновят."});
            } finally {
                onComplete();
            }
        });
    }

    function productWishlistButtons(productId) {
        return document.querySelectorAll(`.add_to_wishlist[data-product_id="${productId}"]`);
    }

    function syncWishlistPending(button) {
        if (pendingWishlistProducts.has(button.dataset.product_id)) button.setAttribute("aria-disabled", "true");
        else button.removeAttribute("aria-disabled");
    }

    function setWishlistHeart(button, saved) {
        button.setAttribute("aria-pressed", String(saved));
        button.classList.remove("wishlist-heart-added");
        // Older storefront templates can still load this shared script during a release.
        if (!button.classList.contains("wishlist-heart")) {
            button.innerHTML = saved
                ? "<i class='fas fa-heart fs-4 text-danger'></i>"
                : "<i class='far fa-heart fs-5 text-dark'></i>";
        }
    }

    function syncCatalogWishlistPending() {
        const catalog = document.getElementById("catalog-shell");
        if (pendingWishlistProducts.size) catalog?.setAttribute("data-wishlist-pending", "true");
        else catalog?.removeAttribute("data-wishlist-pending");
        return catalog;
    }

    document.addEventListener("htmx:before:request", ({detail: {ctx}}) => {
        if (ctx.target?.matches("#catalog-region, #catalog-shell")) {
            wishlistSwaps.set(ctx, {revision: wishlistRevision});
        }
    });

    document.addEventListener("htmx:before:swap", ({detail: {ctx}}) => {
        const swap = wishlistSwaps.get(ctx);
        const focused = document.activeElement;
        if (swap && focused?.matches(wishlistButton) && ctx.target?.contains(focused)) swap.focused = focused;
    });

    document.addEventListener("htmx:after:swap", ({detail: {ctx}}) => {
        const swap = wishlistSwaps.get(ctx);
        if (!swap) return;
        const catalog = syncCatalogWishlistPending();
        catalog?.querySelectorAll(wishlistButton).forEach(button => {
            syncWishlistPending(button);
            // A response started before the write can contain the previous heart state.
            const confirmed = confirmedWishlistProducts.get(button.dataset.product_id);
            if (confirmed?.revision > swap.revision) setWishlistHeart(button, confirmed.saved);
        });
        if (swap.focused && !swap.focused.isConnected && document.activeElement === document.body) {
            productWishlistButtons(swap.focused.dataset.product_id)[0]?.focus({preventScroll: true});
        }
    });

    $(document).on("click", wishlistButton, function (event) {
        event.preventDefault();
        const button = this;
        const productId = button.dataset.product_id;
        if (pendingWishlistProducts.has(productId) || button.closest('#catalog-shell[aria-busy="true"]')) return;
        const saved = button.hasAttribute("aria-pressed")
            ? button.getAttribute("aria-pressed") === "true"
            : Boolean(button.querySelector(".fas.fa-heart"));
        pendingWishlistProducts.add(productId);
        syncCatalogWishlistPending();
        productWishlistButtons(productId).forEach(syncWishlistPending);

        updateWishlist(`/customer/toggle-wishlist/${productId}/`, {action: saved ? "remove" : "add"}, response => {
            const added = response.status === "added";
            if (!added && response.status !== "removed") return;

            confirmedWishlistProducts.set(productId, {saved: added, revision: ++wishlistRevision});
            productWishlistButtons(productId).forEach(heart => setWishlistHeart(heart, added));
            if (button.isConnected) button.classList.toggle("wishlist-heart-added", added);
            confirmWishlistUpdate(response);
        }, () => {
            pendingWishlistProducts.delete(productId);
            productWishlistButtons(productId).forEach(syncWishlistPending);
            const catalog = syncCatalogWishlistPending();
            if (!pendingWishlistProducts.size) catalog?.dispatchEvent(new Event("catalog:wishlist-finished", {bubbles: true}));
        });
    });

    async function removeWishlistCard(list, card, response, hadFocus) {
        const updated = new DOMParser().parseFromString(response.html, "text/html");
        const grid = list.querySelector("[data-wishlist-grid]");
        const nextGrid = updated.querySelector("[data-wishlist-grid]");
        const heading = list.querySelector("[data-wishlist-heading]");
        const fade = card.isConnected && animateStorefront(card, {opacity: [1, 0]}, {fill: "forwards"});
        if (fade) {
            animateStorefront(card.querySelector("[data-wishlist-remove] .fa-trash"), [
                {transform: "rotate(0deg)"},
                {transform: "rotate(-15deg)", offset: .4},
                {transform: "rotate(0deg)"},
            ]);
            await fade.finished.catch(() => {});
        }

        const entries = Array.from(grid.querySelectorAll("[data-wishlist-entry]"));
        const previous = new Map(entries.map(entry => [entry.dataset.wishlistEntry, {
            entry,
            bounds: entry.getBoundingClientRect(),
        }]));
        const focused = document.activeElement;
        const focusNext = hadFocus && (focused === document.body || card.contains(focused));
        const nextEntries = Array.from(nextGrid.children, entry => previous.get(entry.dataset.wishlistEntry)?.entry ?? entry);

        entries.forEach(entry => entry.getAnimations?.().forEach(animation => animation.cancel()));
        grid.replaceChildren(...nextEntries);
        heading.textContent = updated.querySelector("[data-wishlist-heading]").textContent;
        list.querySelector("[data-wishlist-pagination]").replaceWith(updated.querySelector("[data-wishlist-pagination]"));

        for (const entry of nextEntries) {
            const from = previous.get(entry.dataset.wishlistEntry)?.bounds;
            if (!from) continue;
            const to = entry.getBoundingClientRect();
            const x = from.left - to.left;
            const y = from.top - to.top;
            if (x || y) animateStorefront(entry, {transform: [`translate(${x}px, ${y}px)`, "translate(0, 0)"]});
        }

        if (focusNext) {
            const index = Math.max(0, entries.indexOf(card));
            const controls = Array.from(grid.querySelectorAll("[data-wishlist-remove] button:not(:disabled)"));
            (controls[Math.min(index, controls.length - 1)] || heading).focus({preventScroll: true});
        } else if (grid.contains(focused) && document.activeElement !== focused) {
            focused.focus({preventScroll: true});
        }

        const url = new URL(location.href);
        if (url.searchParams.has("page") && Number(url.searchParams.get("page")) !== response.page) {
            if (response.page === 1) url.searchParams.delete("page");
            else url.searchParams.set("page", response.page);
            history.replaceState(history.state, "", url);
        }
    }

    $(document).on("submit", "[data-wishlist-remove]", function (event) {
        event.preventDefault();
        const form = this;
        const button = form.querySelector("button[type=submit]");
        if (button.disabled) return;
        const list = form.closest("#wishlist-list");
        const card = form.closest("[data-wishlist-entry]");
        const hadFocus = form.contains(document.activeElement);
        button.disabled = true;

        updateWishlist(form.action + location.search, $(form).serialize(), async response => {
            if (response.status !== "removed") return;
            confirmWishlistUpdate(response);
            if (list.isConnected) await removeWishlistCard(list, card, response, hadFocus);
        }, () => {
            button.disabled = false;
            if (hadFocus && button.isConnected && document.activeElement === document.body) {
                button.focus({preventScroll: true});
            }
        });
    });
    // AJAX coupon form submission for checkout
    $(document).on("submit", "#coupon-form", function (e) {
        e.preventDefault();
        var $form = $(this);
        var couponCode = $form.find('input[name="coupon_code"]').val();
        var actionUrl = $form.attr('action');
        var csrfToken = $form.find('input[name="csrfmiddlewaretoken"]').val();
        var $feedback = $("#coupon-feedback");

        $.ajax({
            url: actionUrl,
            type: "POST",
            data: {
                coupon_code: couponCode,
                csrfmiddlewaretoken: csrfToken
            },
            dataType: "json",
            success: function (data) {
                if (data.success) {
                    $feedback.html('<div class="alert alert-success">' + data.message + '</div>');
                    if (data.summary_html) {
                        $('#order-summary-block').replaceWith(data.summary_html);
                    }
                    if (data.items_html) {
                        $('#order-items-block').replaceWith(data.items_html);
                    }
                    if (typeof refreshCheckoutShipping === "function") {
                        refreshCheckoutShipping();
                    } else if (typeof updateSummaryForPayment === "function") {
                        updateSummaryForPayment();
                    }
                } else {
                    $feedback.html('<div class="alert alert-danger">' + data.message + '</div>');
                }
            },
            error: function () {
                $feedback.html('<div class="alert alert-danger">Възникна грешка при опита за прилагане на купон.</div>');
            }
        });
    });
    $(document).on("submit", "#coupon-remove-form", function (e) {
        e.preventDefault();
        var $form = $(this);
        var $feedback = $("#coupon-feedback");
        $.ajax({
            url: $form.attr("action"),
            type: "POST",
            data: { csrfmiddlewaretoken: $form.find('input[name="csrfmiddlewaretoken"]').val() },
            dataType: "json",
            success: function (data) {
                if (data.success) {
                    $feedback.html('<div class="alert alert-success">' + data.message + '</div>');
                    if (data.summary_html) {
                        $("#order-summary-block").replaceWith(data.summary_html);
                    }
                    if (data.items_html) {
                        $("#order-items-block").replaceWith(data.items_html);
                    }
                    $('#coupon-form input[name="coupon_code"]').val("");
                    if (typeof refreshCheckoutShipping === "function") {
                        refreshCheckoutShipping();
                    } else if (typeof updateSummaryForPayment === "function") {
                        updateSummaryForPayment();
                    }
                } else {
                    $feedback.html('<div class="alert alert-danger">' + data.message + '</div>');
                }
            },
            error: function () {
                $feedback.html('<div class="alert alert-danger">Възникна грешка при премахване на купона.</div>');
            }
        });
    });
});
