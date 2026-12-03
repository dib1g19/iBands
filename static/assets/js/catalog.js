(() => {
    const status = document.querySelector("#catalog-status");
    if (!status) return;
    const shell = () => document.querySelector("#catalog-shell");
    const region = () => document.querySelector("#catalog-region");
    const filters = () => document.querySelector("#catalog-filters");
    const suggestionPopup = () => document.querySelector("#catalog-suggestion-popup");
    const desktop = matchMedia("(min-width: 992px)");
    const progress = document.createElement("span");
    progress.className = "catalog-progress";
    progress.setAttribute("aria-hidden", "true");
    let timer;
    let request;
    let activeOption = -1;
    let listing;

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
        const popup = suggestionPopup();
        if (!popup) return;
        popup.hidden = true;
        popup.querySelector("ul").replaceChildren();
        const input = document.querySelector("#catalog-query");
        input?.setAttribute("aria-expanded", "false");
        input?.removeAttribute("aria-activedescendant");
    }

    function fitSuggestions() {
        const popup = suggestionPopup();
        if (!popup || popup.hidden) return;
        const viewport = window.visualViewport;
        const height = viewport?.height ?? window.innerHeight;
        const top = viewport?.offsetTop ?? 0;
        const input = document.querySelector("#catalog-query").getBoundingClientRect();
        const below = top + height - input.bottom;
        const above = input.top - top;
        const openAbove = below < 160 && above > below;
        const available = (openAbove ? above : below) - 8;
        popup.classList.toggle("catalog-suggestions-above", openAbove);
        popup.style.maxHeight = `${Math.max(0, Math.min(height * .65, available))}px`;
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
                const popup = suggestionPopup();
                const list = popup.querySelector("ul");
                data.suggestions.slice(0, desktop.matches ? 10 : 7).forEach((item, index) => {
                    const option = document.createElement("li");
                    option.id = `catalog-option-${index}`;
                    option.setAttribute("role", "option");
                    option.setAttribute("aria-selected", "false");
                    option.textContent = item.label;
                    option.dataset.query = item.query;
                    list.append(option);
                });
                popup.hidden = !list.children.length;
                input.setAttribute("aria-expanded", String(!popup.hidden));
                fitSuggestions();
            } catch {
                // The ordinary search form is still available.
            }
        }, 250);
    }

    function submitSearch(query) {
        const input = document.querySelector("#catalog-query");
        if (query !== undefined) input.value = query;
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
        const popup = suggestionPopup();
        if (popup?.contains(event.target) && ["Escape", "ArrowUp"].includes(event.key)) {
            event.preventDefault();
            document.querySelector("#catalog-query").focus();
            if (event.key === "Escape") closeSuggestions();
            return;
        }
        if (event.target.id !== "catalog-query" || event.isComposing) return;
        const list = document.querySelector("#catalog-suggestions");
        if (event.key === "Escape") {
            if (!popup.hidden) event.preventDefault();
            closeSuggestions();
        } else if (!popup.hidden && ["ArrowDown", "ArrowUp"].includes(event.key)) {
            event.preventDefault();
            const options = [...list.children];
            if (event.key === "ArrowDown" && activeOption === options.length - 1) {
                popup.querySelector("button").focus();
                return;
            }
            const previous = activeOption === -1 && event.key === "ArrowUp" ? 0 : activeOption;
            activeOption = (previous + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
            options.forEach((option, index) => option.setAttribute("aria-selected", String(index === activeOption)));
            event.target.setAttribute("aria-activedescendant", options[activeOption].id);
            options[activeOption].scrollIntoView({block: "nearest"});
        } else if (event.key === "Enter" && activeOption >= 0 && !popup.hidden) {
            event.preventDefault();
            submitSearch(list.children[activeOption].dataset.query);
        }
    });
    document.addEventListener("pointerdown", event => {
        if (event.target.closest("#catalog-suggestions [role=option], .catalog-all-results")) event.preventDefault();
        else if (!event.target.closest(".catalog-search")) closeSuggestions();
    });
    document.addEventListener("click", event => {
        const option = event.target.closest("#catalog-suggestions [role=option]");
        if (option || event.target.closest(".catalog-all-results")) submitSearch(option?.dataset.query);
        const panel = openMobileFilters();
        if (panel && !panel.contains(event.target)) panel.open = false;
    });
    document.addEventListener("focusout", event => {
        const search = event.target.closest(".catalog-search-input");
        if (search && !search.contains(event.relatedTarget)) closeSuggestions();
    });
    document.addEventListener("submit", event => {
        if (event.target.id === "catalog-form") closeSuggestions();
    }, true);

    document.addEventListener("catalog:wishlist-finished", () => {
        if (!listing || listing.ctx) return;
        const {source, submitter} = listing;
        if (!source.isConnected) {
            clearListing();
        } else if (source instanceof HTMLFormElement) {
            source.requestSubmit(submitter || undefined);
        } else {
            source.click();
        }
    });

    function clearListing() {
        status.textContent = "";
        if (!listing) return;
        clearTimeout(listing.timer);
        listing.control.classList.remove("catalog-pressed");
        progress.remove();
        shell()?.removeAttribute("aria-busy");
        listing = null;
    }

    function hideError() {
        const error = document.querySelector("#catalog-error");
        if (error && !error.hidden) {
            error.hidden = true;
            shell().prepend(error);
        }
    }

    function finish() {
        const current = listing;
        clearListing();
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
        if (document.activeElement !== heading) status.textContent = heading.textContent.trim();
    }

    function showError(ctx) {
        if (!listing || listing.ctx !== ctx) return;
        const {control} = listing;
        clearListing();
        const error = document.querySelector("#catalog-error");
        const anchor = control.closest(
            ".catalog-search-row, .catalog-apply, .catalog-chips, .catalog-empty, .catalog-pager"
        ) || control;
        anchor.after(error);
        error.querySelector("a").href = ctx.request.action;
        error.hidden = false;
        status.textContent = error.querySelector("span").textContent;
        const bounds = control.getBoundingClientRect();
        const header = document.querySelector(".header")?.getBoundingClientRect().bottom ?? 0;
        if (bounds.height && bounds.bottom > header && bounds.top < window.innerHeight) {
            error.scrollIntoView({block: "nearest"});
        }
    }

    document.addEventListener("htmx:before:request", event => {
        const source = event.target;
        if (!source.closest("#catalog-region")) return;
        const ctx = event.detail.ctx;
        const waitingForWishlist = Boolean(shell().dataset.wishlistPending);
        const submitter = ctx.request.submitter;
        const isForm = source instanceof HTMLFormElement;
        const control = isForm ? (submitter || source.querySelector('[data-catalog-action="search"]')) : source;
        if (!listing || listing.ctx || listing.control !== control || waitingForWishlist) {
            clearListing();
            hideError();
            listing = {source, submitter, control, action: control.dataset.catalogAction, region: region()};
            control.classList.add("catalog-pressed");
            const intent = listing;
            intent.timer = setTimeout(() => {
                if (listing !== intent) return;
                const isPage = intent.action === "page";
                const {loading, pageLoading} = shell().dataset;
                status.textContent = isPage ? pageLoading : loading;
                if (isPage) control.closest(".catalog-pager").querySelector(".catalog-page-feedback").append(progress);
                else control.append(progress);
            }, 450);
        }
        if (waitingForWishlist) {
            event.preventDefault();
            return;
        }
        if (!isForm) closeSuggestions();
        // HTMX 4 reads the response before swapping and can detach the request source.
        const onFinished = event => {
            if (event.detail.ctx !== ctx) return;
            source.removeEventListener("htmx:finally:request", onFinished);
            if (listing?.ctx === ctx) finish();
        };
        source.addEventListener("htmx:finally:request", onFinished);
        listing.ctx = ctx;
        listing.query = document.querySelector("#catalog-query").value;
        listing.hadFocus = source.contains(document.activeElement);
        shell().setAttribute("aria-busy", "true");
    });
    document.addEventListener("htmx:before:swap", event => {
        const ctx = event.detail.ctx;
        if (ctx.target?.id !== "catalog-region") return;
        if (listing?.ctx !== ctx) {
            event.preventDefault();
            return;
        }
        const input = document.querySelector("#catalog-query");
        if (document.activeElement === input && input.value !== listing.query) listing.draft = input.value;
    });
    document.addEventListener("htmx:response:error", event => showError(event.detail.ctx));
    document.addEventListener("htmx:error", event => showError(event.detail.ctx));
    document.addEventListener("htmx:after:swap", event => {
        const ctx = event.detail.ctx;
        if (ctx.target?.id === "catalog-shell") setup();
        if (listing?.ctx === ctx) finish();
    });
    function reset() {
        closeSuggestions();
        const current = listing;
        clearListing();
        hideError();
        if (current?.ctx) window.htmx.trigger(current.source, "htmx:abort");
    }
    window.addEventListener("popstate", reset);
    window.addEventListener("pagehide", reset);
    desktop.addEventListener("change", () => {
        const panel = filters();
        if (panel) panel.open = desktop.matches;
        closeSuggestions();
    });
    window.addEventListener("resize", fitSuggestions);
    window.addEventListener("scroll", fitSuggestions, {passive: true});
    window.visualViewport?.addEventListener("resize", fitSuggestions);
    window.visualViewport?.addEventListener("scroll", fitSuggestions);
    setup();
})();
