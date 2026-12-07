(() => {
    const cfg = window.SkuPriceConfig;
    const purchase = document.getElementById("purchase");
    const scope = purchase || document;
    const button = scope.querySelector(".add_to_cart");
    if (!cfg || !button) return;
    const quantity = scope.querySelector(".quantity");
    const stock = scope.querySelector(".stock-indicator");
    const currency = new Intl.NumberFormat("bg-BG", {minimumFractionDigits: 2, maximumFractionDigits: 2});
    const format = (price) => currency.format(price) + " €";
    const base = cfg.hasSale ? cfg.baseSale : cfg.baseRegular;
    const choices = cfg.skuData;

    const steps = scope.querySelectorAll("[data-quantity-step]");
    function updateSteps() {
        for (const step of steps) {
            const atLimit = step.dataset.quantityStep === "1"
                ? quantity.valueAsNumber >= Number(quantity.max)
                : !(quantity.valueAsNumber > Number(quantity.min));
            step.disabled = quantity.disabled || atLimit;
        }
    }

    for (const step of steps) {
        step.hidden = false;
        step.addEventListener("click", () => {
            const previous = quantity.value;
            if (step.dataset.quantityStep === "1") quantity.stepUp();
            else quantity.stepDown();
            quantity.dispatchEvent(new Event("input", {bubbles: true}));
            if (previous && previous !== quantity.value) {
                window.rollStorefrontCount?.(quantity, previous, quantity.value);
            }
        });
    }
    quantity.addEventListener("input", updateSteps);

    function update() {
        const size = scope.querySelector('[name="size"]:checked')?.value || null;
        const model = scope.querySelector('[name="model"]:checked')?.value || null;
        const incomplete = (cfg.requiresSize && !size) || (cfg.requiresModel && !model);
        const row = choices.find(item => item.size === size && item.model === model);
        const available = choices.filter(item => item.qty > 0 && base + item.delta >= 0
            && (!size || item.size === size) && (!model || item.model === model));
        const minimum = available.length ? Math.min(...available.map(item => item.delta)) : 0;
        const delta = row?.delta ?? minimum;
        const validPrice = base != null && base + delta >= 0 && (row || (incomplete && available.length));
        const limit = validPrice && row ? row.qty : 0;

        const prices = purchase?.closest(".pdp-buy") || scope;
        const sale = prices.querySelector(".price-sale");
        if (sale) sale.textContent = validPrice ? format(base + delta) : "Няма цена";
        const badge = prices.querySelector(".pdp-current-price .discount-badge");
        if (badge) {
            const pricedChoice = row || available.find(item => item.delta === minimum);
            const percent = validPrice && pricedChoice?.discount_percent;
            badge.hidden = !percent;
            if (percent) badge.textContent = `-${percent}%`;
        }
        for (const regular of prices.querySelectorAll(".price-regular")) {
            regular.textContent = validPrice ? format(cfg.baseRegular + delta) : (sale ? "" : "Няма цена");
        }
        const from = prices.querySelector(".pdp-from");
        if (from) from.hidden = !incomplete || !available.some(item => item.delta !== minimum);
        const fit = scope.querySelector(".pdp-fit");
        if (fit) {
            fit.hidden = !row?.fit;
            fit.querySelector("strong").textContent = row?.fit || "";
        }
        const allInCart = row?.stock > 0 && !row.qty;
        let status = "Няма наличност";
        if (incomplete) status = "Изберете вариант";
        else if (limit) status = "В наличност";
        else if (allInCart) status = "Вече добавихте всички налични бройки.";
        stock.textContent = status;
        if (purchase) stock.dataset.state = incomplete ? "choose" : limit ? "available" : allInCart ? "in-cart" : "unavailable";
        else {
            stock.classList.toggle("bg-secondary", !!incomplete);
            stock.classList.toggle("bg-success", !incomplete && limit > 0);
            stock.classList.toggle("bg-danger", !incomplete && !limit);
        }
        const previous = Number(quantity.value) || 1;
        if (quantity.tagName === "SELECT") {
            quantity.replaceChildren();
            for (let i = 1; i <= Math.max(1, limit); i++) quantity.add(new Option(i, i));
        } else {
            quantity.max = Math.max(1, limit);
        }
        quantity.value = Math.max(1, Math.min(previous, limit));
        quantity.disabled = !limit;
        updateSteps();
        button.disabled = !limit || button.getAttribute("aria-busy") === "true";
        button.dataset.price = (base + delta).toFixed(2);
        if (!purchase) return;
        for (const link of document.querySelectorAll(".pdp-color:not([aria-current])")) {
            const url = new URL(link.href);
            url.search = "";
            if (size) url.searchParams.set("size", size);
            if (model) url.searchParams.set("model", model);
            link.href = url.href;
        }
    }

    scope.addEventListener("change", event => {
        if (["model", "size"].includes(event.target.name)) {
            if (purchase) {
                scope.querySelector(".pdp-feedback").textContent = "";
                scope.querySelector(".pdp-cart-link").hidden = true;
            }
            update();
        }
    });
    scope.addEventListener("product-cart-complete", ({detail}) => {
        if (detail) {
            const bought = choices.find(row => row.size === detail.size && row.model === detail.model);
            if (bought) {
                for (const row of choices.filter(row => row.pool === bought.pool)) row.qty = Math.max(0, row.qty - detail.qty);
            }
        }
        update();
    });
    update();
    window.addEventListener("pageshow", update);
})();
