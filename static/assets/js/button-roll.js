(() => {
    const buttons = 'button, summary, a.btn, a.error-button, a.wishlist-action, a.page-link, '
        + '.catalog-pagination a, .nav-menu-social a, a.contact-details__directions';
    const arrows = ':scope > :is(.fa-arrow-right, .fa-arrow-left, .fa-arrow-up-right-from-square, '
        + '.fa-chevron-right, .fa-chevron-left, .fa-chevron-down, .carousel-control-prev-icon, .carousel-control-next-icon)';
    const arrowArtwork = `<svg class="button-arrow-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <path class="button-arrow-frame" d="M10 5H4v15h15v-6" />
        <g class="button-arrow-direction">
            <path class="button-arrow-shaft" pathLength="1" d="M13 19H9.5a5 5 0 0 1 0-10H20" />
            <path class="button-arrow-head" d="m15 4 5 5-5 5" />
        </g>
    </svg>`;

    function addButtonArrow(button) {
        const arrow = button.querySelector(arrows) ?? (button.matches('.page-link[aria-label], .catalog-pagination a[aria-label]')
            && button.querySelector(':scope > span[aria-hidden="true"]'));
        if (!arrow || arrow.classList.contains('button-arrow')) return;

        arrow.classList.add('button-arrow');
        arrow.innerHTML = arrowArtwork;
    }

    function rollButtonLabel(button) {
        button.classList.add('button-roll');
        addButtonArrow(button);

        for (const node of Array.from(button.childNodes)) {
            if (node.nodeType !== Node.TEXT_NODE) continue;
            const text = node.data.trim();
            if (!text) continue;

            const accessibleLabel = document.createElement('span');
            accessibleLabel.className = 'visually-hidden';
            accessibleLabel.textContent = text;

            const label = document.createElement('span');
            label.className = 'button-roll-label';
            label.setAttribute('aria-hidden', 'true');

            let index = 0;
            for (const word of text.split(/\s+/)) {
                if (index) {
                    label.append(' ');
                    index += 1;
                }

                const clip = document.createElement('span');
                clip.className = 'button-roll-word';
                for (const character of word) {
                    const letter = document.createElement('span');
                    letter.textContent = character;
                    letter.dataset.letter = character;
                    letter.style.setProperty('--letter-index', index++);
                    clip.append(letter);
                }
                label.append(clip);
            }

            const start = node.data.indexOf(text);
            node.replaceWith(node.data.slice(0, start), accessibleLabel, label, node.data.slice(start + text.length));
        }
    }

    const storefront = document.getElementById('main-wrapper');
    storefront.querySelectorAll(buttons).forEach(rollButtonLabel);

    new MutationObserver(changes => {
        for (const {target, addedNodes} of changes) {
            for (const node of addedNodes) {
                if (node.nodeType === Node.ELEMENT_NODE) {
                    if (node.matches(buttons)) rollButtonLabel(node);
                    node.querySelectorAll(buttons).forEach(rollButtonLabel);
                } else if (node.nodeType === Node.TEXT_NODE && node.data.trim() && target.matches(buttons)) {
                    rollButtonLabel(target);
                }
            }
        }
    }).observe(storefront, {childList: true, subtree: true});
})();
