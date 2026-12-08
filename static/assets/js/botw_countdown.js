(() => {
    const clock = document.querySelector("[data-week-end]");
    if (!clock) return;
    const end = Date.parse(clock.dataset.weekEnd);
    if (!Number.isFinite(end)) return;

    function tick() {
        const seconds = Math.max(0, Math.ceil((end - Date.now()) / 1000));
        if (!seconds) {
            clock.textContent = "Приключи";
            return;
        }
        const days = Math.floor(seconds / 86400);
        const time = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60];
        clock.textContent = (days ? days + (days === 1 ? " ден " : " дни ") : "") +
            time.map(value => String(value).padStart(2, "0")).join(":");
        setTimeout(tick, 1000);
    }
    tick();
    clock.hidden = false;
})();
