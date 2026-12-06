(() => {
    const stage = document.querySelector("a.pdp-stage");
    if (!stage) return;
    const image = stage.querySelector("img");
    const dialog = document.querySelector(".pdp-lightbox");
    const thumbs = document.querySelector(".pdp-thumbs");
    thumbs?.addEventListener("click", event => {
        const link = event.target.closest("a");
        if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        thumbs.querySelector("[aria-current]")?.removeAttribute("aria-current");
        link.setAttribute("aria-current", "true");
        image.src = stage.href = link.href;
        image.alt = dialog.querySelector("img").alt + " — " + link.getAttribute("aria-label");
    });
    stage.addEventListener("click", event => {
        if (!dialog.showModal || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        dialog.querySelector("img").src = image.src;
        dialog.showModal();
    });
    dialog.addEventListener("click", event => {
        if (event.target === dialog) dialog.close();
    });
})();
