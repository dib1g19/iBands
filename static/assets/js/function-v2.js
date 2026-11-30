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
                $(".total_cart_items").text(response.total_cart_items);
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
        $(".total_cart_items").text(response.total_cart_items);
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

    // Function to gather all current filter values
    function getFilters() {
        let filters = {
            categories: [],
            colors: [],
            prices: "",
            display: "",
            searchFilter: "",
        };
        $(".category-filter:checked").each(function () {
            filters.categories.push($(this).val());
        });
        $(".colors-filter:checked").each(function () {
            filters.colors.push($(this).val());
        });
        filters.display = $("input[name='items-display']:checked").val();
        filters.prices = $("input[name='price-filter']:checked").val();
        filters.searchFilter = $("input[name='search-filter']").val();
        return filters;
    }

    $(document).on(
        "change",
        ".search-filter, .category-filter, .colors-filter, input[name='price-filter'], input[name='items-display']",
        function () {
            let filters = getFilters();
            $.ajax({
                url: "/filter-products/",
                method: "GET",
                data: filters,
                success: function (response) {
                    // Replace product list with the filtered products
                    $("#products-list").html(response.html);
                    $(".product_count").html(response.product_count);
                    if (response.pagination_html !== undefined) {
                        $("#pagination-block").html(response.pagination_html);
                    }
                },
                error: function (error) {
                    console.log("Error fetching filtered products:", error);
                },
            });
        }
    );

    $(document).on("click", ".reset_shop_filter_btn", function () {
        let filters = {
            categories: [],
            colors: [],
            sizes: [],
            prices: "",
            display: "",
            searchFilter: "",
        };

        $(".category-filter:checked").each(function () {
            $(this).prop("checked", false);
        });
        $(".size-filter:checked").each(function () {
            $(this).prop("checked", false);
        });
        $(".colors-filter:checked").each(function () {
            $(this).prop("checked", false);
        });
        $("input[name='items-display']").each(function () {
            $(this).prop("checked", false);
        });
        $("input[name='price-filter']").each(function () {
            $(this).prop("checked", false);
        });
        $("input[name='search-filter']").val("");

        Toast.fire({ icon: "success", title: "Filter Reset Successfully" });

        $.ajax({
            url: "/filter-products/",
            method: "GET",
            data: filters,
            success: function (response) {
                // Replace product list with the filtered products
                $("#products-list").html(response.html);
                $(".product_count").html(response.product_count);
                if (response.pagination_html !== undefined) {
                    $("#pagination-block").html(response.pagination_html);
                }
            },
            error: function (error) {
                console.log("Error fetching filtered products:", error);
            },
        });
    });

    // Initialize color swatches background from data-hex to avoid template/css linters choking on inline interpolation
    $(".color-swatch").each(function(){
        const hex = $(this).attr("data-hex");
        if (hex) {
            $(this).css("background-color", hex);
        }
    });

    // Pagination click handler for AJAX (only on shop/filtered pages)
    $(document).on("click", ".shop-pagination .page-link", function (e) {
        e.preventDefault();
        var page = null;
        // If the link is disabled or active, do nothing
        if (
            $(this).closest("li").hasClass("disabled") ||
            $(this).closest("li").hasClass("active")
        ) {
            return;
        }
        // Try to extract page number from href or data attribute
        var href = $(this).attr("href");
        if (href) {
            var match = href.match(/page=(\d+)/);
            if (match) {
                page = match[1];
            }
        }
        if (!page) {
            // fallback: try data-page attribute
            page = $(this).data("page");
        }
        if (!page) {
            return;
        }
        var filters = getFilters();
        filters.page = page;
        $.ajax({
            url: "/filter-products/",
            method: "GET",
            data: filters,
            success: function (response) {
                $("#products-list").html(response.html);
                $(".product_count").html(response.product_count);
                if (response.pagination_html !== undefined) {
                    $("#pagination-block").html(response.pagination_html);
                }
            },
            error: function (error) {
                console.log("Error fetching paginated products:", error);
            },
        });
    });

    $(document).on("click", ".add_to_wishlist", function () {
        const button = $(this);
        const product_id = button.attr("data-product_id");
        const catalog = button.closest("#catalog-shell");
        if (catalog.attr("aria-busy") === "true" || catalog.attr("data-wishlist-pending")) return;
        catalog.attr("data-wishlist-pending", "true");
        button.prop("disabled", true);

        $.ajax({
            url: `/customer/toggle-wishlist/${product_id}/`,
            type: "POST",
            headers: {"X-CSRFToken": csrfToken},
            data: {action: button.find(".fas.fa-heart").length ? "remove" : "add"},
            complete: function () {
                catalog.removeAttr("data-wishlist-pending");
                button.prop("disabled", false);
                catalog[0]?.dispatchEvent(new Event("catalog:wishlist-finished", {bubbles: true}));
            },
            error: function () {
                Toast.fire({icon: "error", title: "Любимите не можаха да се обновят."});
            },
            success: function (response) {
                if (catalog.length) button.attr("aria-pressed", String(response.status === "added"));
                if (response.status === "added") {
                    button.html(
                        "<i class='fas fa-heart fs-4 text-danger'></i>"
                    );
                } else if (response.status === "removed") {
                    button.html("<i class='far fa-heart fs-5 text-dark'></i>");
                }
                Toast.fire({
                    icon:
                        response.status === "added"
                            ? "success"
                            : response.status === "removed"
                            ? "info"
                            : "warning",
                    title: response.message,
                });
                if (response.total_wishlist_items !== undefined) {
                    $(".total_wishlist_items").text(
                        response.total_wishlist_items
                    );
                }
            },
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
