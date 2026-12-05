$(function () {
    "use strict";

    // Recursive hover for all levels of nav-dropdown (desktop only)
    if ($(window).width() > 992) {
        var closeTimeout;
        var $navMenu = $("#main-nav .nav-menu");
        var $mainItems = $navMenu.children("li");

        // First level hover
        $mainItems.on("mouseenter", function () {
            clearTimeout(closeTimeout);
            $mainItems.removeClass("submenu-open").children(".nav-dropdown").hide();
            $(this).children(".nav-dropdown").show().parent().addClass("submenu-open");
        });

        // Second level hover
        $navMenu.find(".nav-dropdown > li").on("mouseenter", function () {
            $(this).siblings("li").children(".nav-dropdown").hide();
            $(this).children(".nav-dropdown").show();
        });

        // Third level hover (if you have sub-subcategories)
        $navMenu.find(".nav-dropdown .nav-dropdown > li").on("mouseenter", function () {
            $(this).siblings("li").children(".nav-dropdown").hide();
            $(this).children(".nav-dropdown").show();
        });

        // Hide all submenus when leaving the nav menu
        $navMenu.on("mouseleave", function () {
            closeTimeout = setTimeout(function () {
                $navMenu.find(".nav-dropdown").hide();
                $mainItems.removeClass("submenu-open");
            }, 400);
        });

        $navMenu.on("mouseenter", function () {
            if (closeTimeout) {
                clearTimeout(closeTimeout);
                closeTimeout = null;
            }
        });
    }

    // Product Preview
    $(".sp-wrap").smoothproducts();

    // Hamburger menu toggle logic (open/close mobile nav)
    $(document).on("click", ".nav-toggle", function (e) {
        var $wrapper = $(".nav-menu-wrapper");
        var $toggle = $(this);
        var isOpen = $wrapper.hasClass("nav-menu-wrapper-open");

        if (!isOpen) {
            // Opening: animate both at the same time
            $wrapper.addClass("nav-menu-wrapper-open");
            $("body").addClass("no-scroll");
            $toggle.attr("aria-expanded", "true").addClass("active");
        } else {
            // Closing: remove .active immediately so X animates back *with* menu
            $wrapper.removeClass("nav-menu-wrapper-open");
            $("body").removeClass("no-scroll");
            $toggle.attr("aria-expanded", "false").removeClass("active");
        }
    });

    // Click outside nav-menu-wrapper closes the menu (mobile/off-canvas only)
    $(document).on("mousedown touchstart", function (e) {
        var $wrapper = $(".nav-menu-wrapper");
        var $toggle = $(".nav-toggle");
        if (
            $wrapper.hasClass("nav-menu-wrapper-open") &&
            !$(e.target).closest(".nav-menu-wrapper, .nav-toggle").length
        ) {
            $wrapper.removeClass("nav-menu-wrapper-open");
            $("body").removeClass("no-scroll");
            $toggle.attr("aria-expanded", "false").removeClass("active");
        }
    });

    $(document).on('click', '.header-chevron-toggle', function (e) {
        if (window.innerWidth > 992) {
            return; // desktop: use hover and native links
        }
        e.preventDefault();
        var $button = $(this);
        var $chevron = $button.find('.submenu-indicator');
        var $submenu = $button.parent().children('.nav-dropdown');

        if ($submenu && $submenu.length) {
            var isOpen = $submenu.is(':visible');

            if (isOpen) {
                // Closing: also collapse descendants and clear indicators
                $submenu.find('.nav-dropdown').slideUp(300);
                $submenu.find('.submenu-indicator-chevron, .submenu-indicator').closest('button, a').removeClass('submenu-indicator-up');
            }

            // Toggle current submenu and rotate indicator
            $submenu.slideToggle(300);
            $chevron.closest('button, a').toggleClass('submenu-indicator-up');

            // Close visible siblings at this level and reset their indicators
            var $parentLi = $button.closest('li');
            $parentLi.siblings().children('.nav-dropdown:visible').slideUp(300);
            $parentLi.siblings().find('.submenu-indicator-chevron, .submenu-indicator').closest('button, a').removeClass('submenu-indicator-up');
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
