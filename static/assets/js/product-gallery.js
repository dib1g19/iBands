(() => {
    const gallery = document.querySelector(".pdp-gallery");
    const stage = gallery?.querySelector("a.pdp-stage");
    if (!stage) return;

    const image = stage.querySelector("img");
    const description = image.alt;
    const thumbs = [...gallery.querySelectorAll(".pdp-thumbs a")];
    const dialog = gallery.querySelector(".pdp-lightbox");
    const viewport = dialog.querySelector(".pdp-viewer-photo");
    const enlarged = viewport.querySelector("img");
    const counter = dialog.querySelector(".pdp-photo-count");
    const zoom = dialog.querySelector(".pdp-viewer-zoom");
    let index = 0;
    let scale = 1;
    let offsetX = 0;
    let offsetY = 0;
    let queuedMove = null;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

    function syncTrack(track) {
        if (thumbs.length < 2) return;
        track.getAnimations().forEach(animation => animation.cancel());
        track.style.transform = "";
        const previous = thumbs[(index + thumbs.length - 1) % thumbs.length];
        const next = thumbs[(index + 1) % thumbs.length];
        track.style.setProperty("--previous-photo", `url(${JSON.stringify(previous.href)})`);
        track.style.setProperty("--next-photo", `url(${JSON.stringify(next.href)})`);
    }

    syncTrack(image.parentElement);

    function position(nextScale, x, y) {
        scale = nextScale;
        const fit = enlarged.naturalWidth && enlarged.naturalHeight
            ? Math.min(viewport.clientWidth / enlarged.naturalWidth, viewport.clientHeight / enlarged.naturalHeight) : 0;
        const maxX = Math.max(0, (enlarged.naturalWidth * fit * scale - viewport.clientWidth) / 2);
        const maxY = Math.max(0, (enlarged.naturalHeight * fit * scale - viewport.clientHeight) / 2);
        offsetX = Math.max(-maxX, Math.min(maxX, x));
        offsetY = Math.max(-maxY, Math.min(maxY, y));
        enlarged.style.transform = `translate(${offsetX}px, ${offsetY}px) scale(${scale})`;
        viewport.classList.toggle("is-zoomed", scale > 1);
        zoom.setAttribute("aria-label", scale > 1 ? "Отдалечи снимката" : "Приближи снимката");
        zoom.firstElementChild.className = scale > 1 ? "fas fa-search-minus" : "fas fa-search-plus";
    }

    // Keep the detail under the pointer (or the midpoint of two fingers) in place.
    function zoomAt(nextScale, fromX, fromY, toX = fromX, toY = fromY) {
        const rect = viewport.getBoundingClientRect();
        const x = fromX - rect.left - rect.width / 2;
        const y = fromY - rect.top - rect.height / 2;
        const ratio = nextScale / scale;
        position(nextScale, toX - fromX + x - (x - offsetX) * ratio,
            toY - fromY + y - (y - offsetY) * ratio);
    }

    function select(next) {
        if (!thumbs.length) return;
        queuedMove = null;
        thumbs[index].removeAttribute("aria-current");
        index = (next + thumbs.length) % thumbs.length;
        const thumb = thumbs[index];
        thumb.setAttribute("aria-current", "true");
        image.src = stage.href = thumb.href;
        syncTrack(image.parentElement);
        image.alt = description + " — " + thumb.getAttribute("aria-label");
        counter.textContent = `${index + 1} / ${thumbs.length}`;
        if (dialog.open) {
            enlarged.src = image.src;
            syncTrack(enlarged.parentElement);
            enlarged.alt = image.alt;
            position(1, 0, 0);
        }
    }

    function slideToRest(track, from, outgoing = {}) {
        if (!from || reducedMotion.matches) return;
        track.animate({transform: [`translateX(${from}px)`, "translateX(0)"], ...outgoing},
            {duration: 200, easing: "ease-out"});
    }

    function navigate(next, direction = Math.sign(next - index)) {
        const track = (dialog.open ? enlarged : image).parentElement;
        const running = track.getAnimations().find(animation => animation.playState === "running");
        if (running && !reducedMotion.matches) {
            // Finish the visible slide, then go straight to the latest requested photo.
            const move = {next, direction};
            queuedMove = move;
            running.onfinish = () => {
                if (queuedMove !== move) return;
                queuedMove = null;
                navigate(next, direction);
            };
            return;
        }
        if (next === index) return;
        const oldPhoto = `url(${JSON.stringify(thumbs[index].href)})`;
        select(next);
        const side = direction > 0 ? "--previous-photo" : "--next-photo";
        // A dot can jump several places. Slide the actual outgoing photo out.
        slideToRest(track, direction * track.clientWidth, {[side]: [oldPhoto, oldPhoto]});
    }

    function stepBy(step) {
        const next = ((queuedMove?.next ?? index) + step + thumbs.length) % thumbs.length;
        navigate(next, step);
    }

    function modified(event) {
        return event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    }

    thumbs.forEach((thumb, i) => thumb.addEventListener("click", event => {
        if (modified(event)) return;
        event.preventDefault();
        navigate(i);
    }));
    for (const arrow of gallery.querySelectorAll("[data-step]")) {
        arrow.hidden = false;
        arrow.addEventListener("click", () => stepBy(Number(arrow.dataset.step)));
    }
    gallery.addEventListener("keydown", event => {
        if (modified(event) || thumbs.length < 2) return;
        if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
            event.preventDefault();
            stepBy(event.key === "ArrowLeft" ? -1 : 1);
        }
    });

    stage.addEventListener("click", event => {
        if (!dialog.showModal || modified(event)) return;
        event.preventDefault();
        queuedMove = null;
        enlarged.src = image.src;
        syncTrack(enlarged.parentElement);
        enlarged.alt = image.alt;
        dialog.showModal();
        position(1, 0, 0);
    });
    dialog.addEventListener("click", event => {
        if (event.target === dialog) dialog.close();
    });
    dialog.addEventListener("close", () => {
        queuedMove = null;
        stage.focus({preventScroll: true});
    });
    zoom.addEventListener("click", () => position(scale > 1 ? 1 : 2, 0, 0));
    viewport.addEventListener("click", event => zoomAt(scale > 1 ? 1 : 2, event.clientX, event.clientY));
    window.addEventListener("resize", () => {
        if (dialog.open) position(scale, offsetX, offsetY);
    });

    function trackpadSwipeDetector() {
        const swipeDistance = 40;
        const pauseMs = 90;
        let distance = 0;
        let lastDelta = 0;
        let lastEventAt = -Infinity;
        let lastStepAt = -Infinity;
        let lastDirection = 0;

        return ({deltaX, timeStamp, momentum}) => {
            if (momentum || timeStamp - lastEventAt >= pauseMs) {
                lastDirection = 0;
                distance = 0;
            }
            lastEventAt = timeStamp;
            if (momentum) return 0;

            const direction = Math.sign(deltaX);
            const accelerating = Math.sign(lastDelta) === direction && Math.abs(deltaX) >= Math.abs(lastDelta) + 2;
            lastDelta = deltaX;
            if (direction * distance < 0) distance = 0;
            if (direction === lastDirection) {
                // In one continuous burst, require sustained acceleration to count a second swipe.
                // Capping each contribution keeps a lone momentum spike below the threshold.
                if (timeStamp - lastStepAt < pauseMs || !accelerating) distance = 0;
                else distance += direction * Math.min(Math.abs(deltaX), swipeDistance / 2);
            } else {
                distance += deltaX;
            }

            if (Math.abs(distance) < swipeDistance) return 0;
            lastDirection = direction;
            lastStepAt = timeStamp;
            distance = 0;
            return direction;
        };
    }

    function enableGestures(surface) {
        const inViewer = surface === viewport;
        const track = surface.querySelector(".pdp-slide-track");
        const pointers = new Map();
        let start;
        let dragged = false;
        let pinched = false;
        let slideOffset = null;
        let slideOrigin = 0;

        function settleSlide(step = 0) {
            if (slideOffset === null) return;
            // After selection the incoming photo is in the middle of the track.
            const from = slideOffset + step * surface.getBoundingClientRect().width;
            slideOffset = null;
            if (step) select(index + step);
            track.style.transform = "";
            slideToRest(track, from);
        }

        surface.addEventListener("pointerdown", event => {
            if (event.button !== 0 || modified(event)) return;
            if (!pointers.size) {
                queuedMove = null;
                start = event;
                dragged = false;
                pinched = false;
            }
            pointers.set(event.pointerId, event);
            if (pointers.size > 1) {
                pinched = true;
                slideOffset = null;
                track.getAnimations().forEach(animation => animation.cancel());
                track.style.transform = "";
            }
            surface.setPointerCapture(event.pointerId);
        });
        surface.addEventListener("pointermove", event => {
            const previous = pointers.get(event.pointerId);
            if (!previous) return;
            pointers.set(event.pointerId, event);
            if (inViewer && pointers.size === 2) {
                const other = [...pointers.values()].find(point => point.pointerId !== event.pointerId);
                const distance = point => Math.hypot(point.clientX - other.clientX, point.clientY - other.clientY);
                const before = distance(previous);
                if (before < 1) return;
                const nextScale = Math.max(1, Math.min(4, scale * distance(event) / before));
                zoomAt(nextScale, (previous.clientX + other.clientX) / 2, (previous.clientY + other.clientY) / 2,
                    (event.clientX + other.clientX) / 2, (event.clientY + other.clientY) / 2);
            } else {
                if (Math.hypot(event.clientX - start.clientX, event.clientY - start.clientY) > 6) dragged = true;
                if (inViewer && scale > 1 && dragged) {
                    position(scale, offsetX + event.clientX - previous.clientX, offsetY + event.clientY - previous.clientY);
                } else if (thumbs.length > 1 && !pinched && dragged) {
                    const dx = event.clientX - start.clientX;
                    if (slideOffset === null) {
                        if (Math.abs(dx) <= Math.abs(event.clientY - start.clientY)) return;
                        const transform = getComputedStyle(track).transform;
                        slideOrigin = transform === "none" ? 0 : new DOMMatrixReadOnly(transform).m41;
                        track.getAnimations().forEach(animation => animation.cancel());
                    }
                    const width = surface.getBoundingClientRect().width;
                    slideOffset = Math.max(-width, Math.min(width, slideOrigin + dx));
                    track.style.transform = `translateX(${slideOffset}px)`;
                }
            }
        });
        surface.addEventListener("pointerup", event => {
            if (!pointers.delete(event.pointerId) || pointers.size || pinched || (inViewer && scale > 1)) return;
            const dx = event.clientX - start.clientX;
            const dy = event.clientY - start.clientY;
            const advance = Math.abs(dx) >= 40 && Math.abs(dx) > Math.abs(dy) && dx * slideOffset > 0;
            settleSlide(advance ? -Math.sign(dx) : 0);
        });
        surface.addEventListener("lostpointercapture", event => {
            if (pointers.delete(event.pointerId)) settleSlide();
        });
        surface.addEventListener("click", event => {
            if (event.detail && (dragged || pinched)) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }, true);

        const readSwipe = trackpadSwipeDetector();
        surface.addEventListener("wheel", event => {
            if (modified(event) || thumbs.length < 2 || (inViewer && scale > 1) ||
                Math.abs(event.deltaX) <= Math.abs(event.deltaY)) return;
            event.preventDefault();
            const step = readSwipe(event);
            if (step) stepBy(step);
        }, {passive: false});
    }

    if (thumbs.length > 1) enableGestures(stage);
    enableGestures(viewport);
})();
