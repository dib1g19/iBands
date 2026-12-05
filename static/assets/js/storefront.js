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

    function updateCartCount(count) {
        $(".total_cart_items").text(count).toggleClass("is-filled", count > 0);
    }

    $(document).on("click", ".add_to_cart", function () {
        const button_el = $(this);
        const id = button_el.attr("data-id");
        const qty = $(".quantity").val();
        const size = $("input[name='size']:checked").val();
        const model = $("input[name='model']:checked").val();
        // Mystery box extras (if present on page)
        const note = $("#mystery-note").length ? $("#mystery-note").val() : undefined;
        const selectedDevices = $("input[name='mystery_devices[]']:checked, input[name='mystery_devices']:checked").map(function () { return $(this).val(); }).get();

        const payload = {
            id: id,
            qty: qty,
            size: size,
            model: model,
        };
        if (note) payload.note = note;
        if (selectedDevices && selectedDevices.length) payload.mystery_devices = selectedDevices;

        $.ajax({
            url: "/add-to-cart/",
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            data: payload,
            success: function (response) {
                console.log(response);
                Toast.fire({
                    icon: "success",
                    html:
                        response.message +
                        '<br><a href="/cart/" class="btn btn-sm btn-primary mt-2 w-100">Виж количката</a>',
                });
                if (typeof gtag === "function") {
                    const gtagData = {
                        "items": [{
                            "id": id,
                            "name": button_el.attr("data-name") || "",
                            "category": button_el.attr("data-category") || "",
                            "price": parseFloat(button_el.attr("data-price")),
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
                        value: parseFloat(button_el.attr("data-price")),
                        currency: "EUR",
                        contents: [{
                            id: id,
                            quantity: parseInt(qty)
                        }]
                    };
                    fbq('track', 'AddToCart', fbqData);
                }
                updateCartCount(response.total_cart_items);
            },
            error: function (xhr, status, error) {
                console.log("Error Status: " + xhr.status); // Logs the status code, e.g., 400
                console.log("Response Text: " + xhr.responseText); // Logs the actual response text (JSON string)
                try {
                    let errorResponse = JSON.parse(xhr.responseText);
                    console.log("Error Message: " + errorResponse.error);
                    Toast.fire({
                        icon: "error",
                        title: errorResponse.error,
                    });
                } catch (e) {
                    console.log("Could not parse JSON response");
                }
                console.log("Error: " + xhr.status + " - " + error);
            },
        });
    });

    function updateCartTotals(response) {
        updateCartCount(response.total_cart_items);
        $(".cart_sub_total").text(formatDualCurrency(response.cart_sub_total));
        const subtotal = document.getElementById("cart-order-subtotal");
        if (subtotal) subtotal.dataset.value = String(response.cart_sub_total).replace(/[,\s]/g, "");
        for (const [id, line] of Object.entries(response.lines)) {
            const unit = document.getElementById("item-price-" + id);
            if (!unit) continue;
            $(".item-qty-" + id).val(line.qty);
            $(".item_sub_total_" + id).text(formatDualCurrency(line.sub_total));
            unit.dataset.unitPrice = line.unit_price;
            unit.textContent = formatDualCurrency(line.free_units >= line.qty ? 0 : line.unit_price);
            const promo = document.getElementById("promo-free-" + id);
            promo.classList.toggle("d-none", !line.free_units);
            promo.textContent = line.free_units ? "+" + line.free_units + " бр. безплатно" : "";
        }
        window.FreeShippingWidget?.update?.();
    }

    $(document).on("click", ".update_cart_qty", function () {
        const button_el = $(this);
        const update_type = button_el.attr("data-update_type");
        const item_id = button_el.attr("data-item_id");
        var current_qty = parseInt($(".item-qty-" + item_id).val());

        // Default to increment/decrement by 1
        var change_by = update_type === "increase" ? 1 : -1;

        // Prevent decreasing below 1
        if (update_type === "decrease" && current_qty <= 1) {
            return;
        }

        // Optimistically update the input field for UX
        $(".item-qty-" + item_id).val(current_qty + change_by);

        $.ajax({
            url: "/add-to-cart/",
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            data: {
                item_id: item_id,
                qty: change_by,
            },
            success: function (response) {
                Toast.fire({
                    icon: "success",
                    title: response.message,
                });
                if (update_type === "increase") {
                    button_el.html('<i class="fas fa-plus fa-xs"></i>');
                } else {
                    button_el.html('<i class="fas fa-minus fa-xs"></i>');
                }
                updateCartTotals(response);
                if (!response.current_qty) $(".item_div_" + item_id).addClass("d-none");
            },
            error: function (xhr, status, error) {
                // Rollback change if there is an error
                $(".item-qty-" + item_id).val(current_qty);
                try {
                    let errorResponse = JSON.parse(xhr.responseText);
                    console.log("Error Message: " + errorResponse.error);
                    alert(errorResponse.error);
                } catch (e) {
                    console.log("Could not parse JSON response");
                }
                console.log("Error: " + xhr.status + " - " + error);
            },
        });
    });

    $(document).on("click", ".delete_cart_item", function () {
        const button_el = $(this);
        const item_id = button_el.attr("data-item_id");

        $.ajax({
            url: "/delete-cart-item/",
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            data: {
                item_id: item_id,
            },
            beforeSend: function () {
                button_el.html('<i class="fas fa-spinner fa-spin"></i>');
            },
            success: function (response) {
                Toast.fire({
                    icon: "success",
                    title: response.message,
                });
                updateCartTotals(response);
                $(".item_div_" + item_id).addClass("d-none");
            },
            error: function (xhr, status, error) {
                console.log("Error Status: " + xhr.status);
                console.log("Response Text: " + xhr.responseText);
                try {
                    let errorResponse = JSON.parse(xhr.responseText);
                    console.log("Error Message: " + errorResponse.error);
                    alert(errorResponse.error);
                } catch (e) {
                    console.log("Could not parse JSON response");
                }
                console.log("Error: " + xhr.status + " - " + error);
            },
        });
    });

    const wishlistMotion = window.matchMedia("(prefers-reduced-motion: no-preference)");
    const wishlistButton = ".add_to_wishlist[data-product_id]";
    const pendingWishlistProducts = new Set();
    const confirmedWishlistProducts = new Map();
    const wishlistSwaps = new WeakMap();
    let wishlistRevision = 0;
    let wishlistQueue = Promise.resolve();
    let wishlistPulse;

    function animateWishlist(element, keyframes, options) {
        if (!wishlistMotion.matches || !element?.animate) return;
        const styles = getComputedStyle(document.documentElement);
        return element.animate(keyframes, {
            duration: parseFloat(styles.getPropertyValue("--motion-fast")) || 180,
            easing: styles.getPropertyValue("--motion-ease").trim() || "ease-out",
            ...options,
        });
    }

    function updateWishlistCounter(badge, count) {
        badge.classList.toggle("is-filled", count > 0);
        const value = badge.querySelector(".wishlist-counter-value");
        if (!value) {
            badge.textContent = count;
            return;
        }
        const previous = value.textContent;
        if (previous === String(count)) return;

        badge.querySelector(".wishlist-counter-outgoing")?.remove();
        value.getAnimations?.().forEach(animation => animation.cancel());
        const outgoing = value.cloneNode(true);
        value.textContent = count;
        value.style.setProperty("--wishlist-count-digits", String(count).length);
        const direction = count > Number(previous) ? 1 : -1;

        if (!animateWishlist(value, {transform: [`translateY(${direction * 100}%)`, "translateY(0)"]})) return;
        outgoing.classList.add("wishlist-counter-outgoing");
        outgoing.setAttribute("aria-hidden", "true");
        badge.append(outgoing);
        const slide = animateWishlist(outgoing, {transform: ["translateY(0)", `translateY(${-direction * 100}%)`]});
        const removeOutgoing = () => outgoing.remove();
        slide.finished.then(removeOutgoing, removeOutgoing);
    }

    function confirmWishlistUpdate(response) {
        $("#wishlist-status").text(response.message);
        if (response.total_wishlist_items !== undefined) {
            document.querySelectorAll(".total_wishlist_items").forEach(badge => {
                updateWishlistCounter(badge, response.total_wishlist_items);
            });
        }
        wishlistPulse?.cancel();
        if (response.status === "added") {
            wishlistPulse = animateWishlist(document.querySelector(".wishlist-nav-icon"), [
                {transform: "scale(.92)", easing: "ease-out"},
                {transform: "scale(1.15)", offset: .45, easing: "ease-out"},
                {transform: "scale(1)"},
            ], {duration: 250, easing: "linear"});
        }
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
                ? "<i class='fas fa-heart fs-4 wishlist-heart-filled'></i>"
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

    $(document).on("click", wishlistButton, function () {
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
        const fade = card.isConnected && animateWishlist(card, {opacity: [1, 0]}, {fill: "forwards"});
        if (fade) {
            animateWishlist(card.querySelector("[data-wishlist-remove] .fa-trash"), [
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
            if (x || y) animateWishlist(entry, {transform: [`translate(${x}px, ${y}px)`, "translate(0, 0)"]});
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
