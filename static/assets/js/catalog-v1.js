(() => {
    const shell = () => document.querySelector("#catalog-shell");
    const region = () => document.querySelector("#catalog-region");
    const filters = () => document.querySelector("#catalog-filters");
    const desktop = matchMedia("(min-width: 992px)");
    let timer;
    let request;
    let activeOption = -1;
    let listing;
    let pendingIntent;
    let submitter;

    function openMobileFilters() {
        const panel = filters();
        return !desktop.matches && panel?.open ? panel : null;
    }

    function setup() {
        const panel = filters();
        if (panel && desktop.matches) panel.open = true;
        const input = document.querySelector("#catalog-query");
        if (!input || !region().dataset.suggestUrl) return;
        input.setAttribute("role", "combobox");
        input.setAttribute("aria-autocomplete", "list");
        input.setAttribute("aria-controls", "catalog-suggestions");
        input.setAttribute("aria-expanded", "false");
        const list = document.querySelector("#catalog-suggestions");
        list.setAttribute("role", "listbox");
        list.setAttribute("aria-label", shell().dataset.suggestions);
    }

    function closeSuggestions() {
        clearTimeout(timer);
        request?.abort();
        activeOption = -1;
        const list = document.querySelector("#catalog-suggestions");
        if (!list) return;
        list.hidden = true;
        list.replaceChildren();
        const input = document.querySelector("#catalog-query");
        input?.setAttribute("aria-expanded", "false");
        input?.removeAttribute("aria-activedescendant");
    }

    function schedule(input) {
        closeSuggestions();
        const currentRegion = region();
        const value = input.value.trim();
        if (!currentRegion.dataset.suggestUrl || value.length < 2) return;
        timer = setTimeout(async () => {
            const controller = new AbortController();
            request = controller;
            const url = new URL(currentRegion.dataset.suggestUrl, location.origin);
            url.search = currentRegion.dataset.suggestParams;
            url.searchParams.set("scope", currentRegion.dataset.scope);
            url.searchParams.set("q", value);
            try {
                const response = await fetch(url, {signal: controller.signal});
                if (!response.ok) return;
                const data = await response.json();
                if (controller.signal.aborted || input !== document.activeElement || region() !== currentRegion) return;
                const list = document.querySelector("#catalog-suggestions");
                data.suggestions.forEach((item, index) => {
                    const option = document.createElement("li");
                    option.id = `catalog-option-${index}`;
                    option.setAttribute("role", "option");
                    option.setAttribute("aria-selected", "false");
                    option.textContent = item.label;
                    option.dataset.query = item.query;
                    list.append(option);
                });
                list.hidden = !list.children.length;
                input.setAttribute("aria-expanded", String(!list.hidden));
            } catch {
                // The ordinary search form is still available.
            }
        }, 250);
    }

    function choose(option) {
        const input = document.querySelector("#catalog-query");
        input.value = option.dataset.query;
        closeSuggestions();
        input.form.requestSubmit(input.form.querySelector('[data-catalog-action="search"]'));
    }

    document.addEventListener("input", event => {
        if (event.target.id === "catalog-query") {
            if (event.isComposing) closeSuggestions();
            else schedule(event.target);
        }
    });
    document.addEventListener("compositionend", event => {
        if (event.target.id === "catalog-query") schedule(event.target);
    });
    document.addEventListener("keydown", event => {
        const panel = openMobileFilters();
        if (event.key === "Escape" && panel?.contains(event.target)) {
            event.preventDefault();
            panel.open = false;
            panel.querySelector("summary").focus();
            return;
        }
        if (event.target.id !== "catalog-query" || event.isComposing) return;
        const list = document.querySelector("#catalog-suggestions");
        if (event.key === "Escape") {
            if (!list.hidden) event.preventDefault();
            closeSuggestions();
        } else if (!list.hidden && ["ArrowDown", "ArrowUp"].includes(event.key)) {
            event.preventDefault();
            const options = [...list.children];
            const previous = activeOption === -1 && event.key === "ArrowUp" ? 0 : activeOption;
            activeOption = (previous + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
            options.forEach((option, index) => option.setAttribute("aria-selected", String(index === activeOption)));
            event.target.setAttribute("aria-activedescendant", options[activeOption].id);
            options[activeOption].scrollIntoView({block: "nearest"});
        } else if (event.key === "Enter" && activeOption >= 0 && !list.hidden) {
            event.preventDefault();
            choose(list.children[activeOption]);
        }
    });
    document.addEventListener("pointerdown", event => {
        if (event.target.closest("#catalog-suggestions [role=option]")) event.preventDefault();
        else if (!event.target.closest(".catalog-search")) closeSuggestions();
    });
    document.addEventListener("click", event => {
        const option = event.target.closest("#catalog-suggestions [role=option]");
        if (option) choose(option);
        const panel = openMobileFilters();
        if (panel && !panel.contains(event.target)) panel.open = false;
    });
    document.addEventListener("focusout", event => {
        if (event.target.id === "catalog-query") closeSuggestions();
    });
    document.addEventListener("submit", event => {
        if (event.target.id === "catalog-form") {
            submitter = event.submitter;
            closeSuggestions();
        }
    }, true);

    document.addEventListener("catalog:wishlist-finished", () => {
        const intent = pendingIntent;
        pendingIntent = null;
        if (!intent?.source.isConnected) return;
        if (intent.source instanceof HTMLFormElement) {
            intent.source.requestSubmit(intent.submitter || undefined);
        } else {
            intent.source.click();
        }
    });

    function finish() {
        shell()?.removeAttribute("aria-busy");
        if (!listing) return;
        const current = listing;
        listing = null;
        if (region() === current.region) return;
        setup();
        const input = document.querySelector("#catalog-query");
        const heading = document.querySelector("#catalog-results-heading");
        if (current.draft !== undefined) input.value = current.draft;
        if (current.action === "page" || (current.action === "apply" && !desktop.matches)) {
            heading.focus();
        } else if (current.action === "search") {
            input.focus({preventScroll: true});
        } else if (current.action === "sort") {
            document.querySelector(".catalog-sort > summary").focus({preventScroll: true});
        } else if (current.action === "apply") {
            document.querySelector('[data-catalog-action="apply"]').focus({preventScroll: true});
        } else if (current.hadFocus) {
            heading.focus({preventScroll: true});
        }
        document.querySelector("#catalog-status").textContent = heading.textContent.trim();
    }

    function showError(ctx) {
        if (!listing || listing.ctx !== ctx) return;
        const error = document.querySelector("#catalog-error");
        error.querySelector("a").href = ctx.request.action;
        error.hidden = false;
        document.querySelector("#catalog-status").textContent = shell().dataset.error;
        finish();
    }

    document.addEventListener("htmx:before:request", event => {
        if (!event.target.closest("#catalog-region")) return;
        if (shell().dataset.wishlistPending) {
            event.preventDefault();
            pendingIntent = {source: event.target, submitter};
            document.querySelector("#catalog-status").textContent = shell().dataset.loading;
            return;
        }
        closeSuggestions();
        const ctx = event.detail.ctx;
        listing = {
            ctx, source: event.target, region: region(),
            query: document.querySelector("#catalog-query").value,
            action: event.target.dataset.catalogAction
                || (event.target instanceof HTMLFormElement ? (submitter?.dataset.catalogAction || "search") : ""),
            hadFocus: event.target.contains(document.activeElement),
        };
        document.querySelector("#catalog-error").hidden = true;
        document.querySelector("#catalog-status").textContent = shell().dataset.loading;
        shell().setAttribute("aria-busy", "true");
    });
    document.addEventListener("htmx:before:swap", event => {
        if (listing?.ctx !== event.detail.ctx) return;
        const input = document.querySelector("#catalog-query");
        if (document.activeElement === input && input.value !== listing.query) listing.draft = input.value;
    });
    document.addEventListener("htmx:after:request", event => {
        const ctx = event.detail.ctx;
        if (listing?.ctx === ctx) setTimeout(() => {
            if (listing?.ctx === ctx) finish();
        }, 0);
    });
    document.addEventListener("htmx:response:error", event => showError(event.detail.ctx));
    document.addEventListener("htmx:error", event => showError(event.detail.ctx));
    document.addEventListener("htmx:after:swap", event => {
        const ctx = event.detail.ctx;
        if (ctx.target?.id === "catalog-shell") setup();
        if (listing?.ctx === ctx) finish();
    });
    window.addEventListener("popstate", () => {
        pendingIntent = null;
        closeSuggestions();
        if (listing) {
            window.htmx.trigger(listing.source, "htmx:abort");
            finish();
        }
    });
    desktop.addEventListener("change", () => {
        const panel = filters();
        if (panel) panel.open = desktop.matches;
    });
    setup();
})();
