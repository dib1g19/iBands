$(function () {
    "use strict";

    $(".sp-wrap").smoothproducts();

    const drawer = document.querySelector("#main-nav .nav-menu-wrapper");
    const toggle = document.querySelector(".nav-toggle");
    const $menu = $(drawer).children(".nav-menu");
    const $categoryToggles = $menu.find("a.header-chevron-toggle");
    const desktop = window.matchMedia("(min-width: 992px)");
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let closeTimeout;

    $categoryToggles.each(function (index) {
        const submenu = this.nextElementSibling;
        submenu.id = `main-nav-category-${index + 1}`;
        this.setAttribute("aria-controls", submenu.id);
    });

    function setSubmenu($item, open, animate) {
        const $trigger = $item.children(".header-chevron-toggle");
        const $submenu = $trigger.next(".nav-dropdown");
        if (!$submenu.length || $item.hasClass("submenu-open") === open) return;

        $item.toggleClass("submenu-open", open);
        $trigger.attr("aria-expanded", String(open)).toggleClass("submenu-indicator-up", open && !desktop.matches);
        if (!open && $submenu[0].contains(document.activeElement)) $trigger[0].focus();
        $submenu[0].inert = !open;

        $submenu.stop(true, true);
        if (animate && !reducedMotion.matches) {
            if (open) $submenu.slideDown(300);
            else $submenu.slideUp(300);
        } else {
            $submenu.toggle(open);
        }
    }

    function closeBranches($items, animate = false) {
        $items.find(".submenu-open").addBack(".submenu-open").each(function () {
            setSubmenu($(this), false, animate);
        });
    }

    function openBranch($item, animate = false) {
        closeBranches($item.siblings(), animate);
        setSubmenu($item, true, animate);
    }

    function menuControls($container) {
        return $container.find("a:visible, button:visible").filter(function () {
            return !this.closest("[inert]");
        });
    }

    function setDrawer(open) {
        if (!open && !desktop.matches && drawer.contains(document.activeElement)) toggle.focus();
        drawer.classList.toggle("nav-menu-wrapper-open", open);
        drawer.inert = !desktop.matches && !open;
        toggle.classList.toggle("active", open);
        toggle.setAttribute("aria-expanded", String(open));
        document.body.classList.toggle("no-scroll", open);
        if (open) menuControls($menu)[0]?.focus();
    }

    function updateNavigationLayout() {
        clearTimeout(closeTimeout);
        const focused = document.activeElement;
        if (desktop.matches && (focused === toggle || focused.closest(".nav-dropdown"))) {
            const topItem = focused.closest(".nav-menu > li");
            (topItem?.firstElementChild || $menu.find("button.header-chevron-toggle")[0])?.focus();
        }
        setDrawer(false);
        closeBranches($menu.children());
        $menu.find(".nav-dropdown").stop(true, true).hide();
        $categoryToggles.attr("role", desktop.matches ? null : "button");
    }

    desktop.addEventListener("change", updateNavigationLayout);
    updateNavigationLayout();

    $menu.on("mouseenter", "li", function () {
        if (!desktop.matches) return;
        clearTimeout(closeTimeout);
        openBranch($(this));
    });
    $menu.on("mouseenter", () => clearTimeout(closeTimeout));
    $menu.on("mouseleave", function () {
        if (!desktop.matches) return;
        closeTimeout = setTimeout(() => {
            const focused = document.activeElement;
            if (!this.contains(focused) || !focused.matches(":focus-visible")) closeBranches($menu.children());
        }, 400);
    });
    $menu.on("focusout", function (event) {
        if (!desktop.matches) return;
        $(event.target).parentsUntil(this, ".submenu-open").each(function () {
            if (!this.contains(event.relatedTarget) && !this.matches(":hover")) closeBranches($(this));
        });
    });

    $(toggle).on("click", function () {
        if (!desktop.matches) setDrawer(drawer.inert);
    });
    $(document).on("mousedown touchstart", function (event) {
        if (toggle.getAttribute("aria-expanded") === "true" && !$(event.target).closest(".nav-menu-wrapper, .nav-toggle").length) {
            setDrawer(false);
        }
    });

    $menu.on("click", ".header-chevron-toggle", function (event) {
        if (desktop.matches && this.matches("a")) return;
        event.preventDefault();
        const $item = $(this).parent();
        if ($item.hasClass("submenu-open") && !(desktop.matches && event.originalEvent?.detail > 0)) {
            closeBranches($item, !desktop.matches);
        } else {
            openBranch($item, !desktop.matches);
        }
    });
    $menu.on("keydown", ".header-chevron-toggle", function (event) {
        const $item = $(this).parent();
        if (event.key === "ArrowDown" || (desktop.matches && event.key === "ArrowRight")) {
            event.preventDefault();
            openBranch($item, !desktop.matches);
            menuControls($item.children(".nav-dropdown"))[0]?.focus();
        } else if (event.key === " " && this.matches("a")) {
            event.preventDefault();
            if (event.originalEvent?.repeat) return;
            if (!desktop.matches) this.click();
            else if ($item.hasClass("submenu-open")) closeBranches($item);
            else openBranch($item);
        }
    });

    $(document).on("keydown", function (event) {
        if (event.isDefaultPrevented()) return;
        const drawerOpen = toggle.getAttribute("aria-expanded") === "true";
        if (event.key === "Escape") {
            const $branch = $(event.target).closest(".nav-menu li.submenu-open");
            if ($branch.length) closeBranches($branch, !desktop.matches);
            else if (drawerOpen) setDrawer(false);
            else if ($menu.find(".submenu-open").length) closeBranches($menu.children());
            else return;
            clearTimeout(closeTimeout);
            event.preventDefault();
        } else if (event.key === "Tab" && drawerOpen) {
            const controls = menuControls($menu);
            const first = controls[0] || toggle;
            const last = controls[controls.length - 1] || toggle;
            if (event.target === toggle) {
                event.preventDefault();
                (event.shiftKey ? last : first).focus();
            } else if (event.target === (event.shiftKey ? first : last)) {
                event.preventDefault();
                toggle.focus();
            }
        }
    });

    var header = document.querySelector(".header");
    if (header) {
        var onScroll = function () {
            header.classList.toggle("header-scrolled", window.scrollY > 8);
        };
        onScroll();
        window.addEventListener("scroll", onScroll, { passive: true });
    }
});
