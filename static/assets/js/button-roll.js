(() => {
    const storefront = document.getElementById('main-wrapper');
    const pagerArrows = ':is(a.page-link, .catalog-pagination a)[aria-label] > span[aria-hidden="true"]';
    const arrows = ':is(button, summary, a.btn, a.error-button) > :is(.fa-arrow-right, .fa-arrow-left, '
        + '.fa-chevron-right, .fa-chevron-left, .fa-chevron-down, .carousel-control-prev-icon, .carousel-control-next-icon)';
    const arrowArtwork = `<svg class="button-arrow-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <g class="button-arrow-direction">
            <path class="button-arrow-shaft" pathLength="1" d="M13 19H9.5a5 5 0 0 1 0-10H20" />
            <path class="button-arrow-head" d="m15 4 5 5-5 5" />
        </g>
    </svg>`;

    function addButtonArrow(arrow) {
        if (arrow.classList.contains('button-arrow')) return;

        arrow.classList.add('button-arrow');
        arrow.innerHTML = arrowArtwork;
    }

    function rollButtonLabel(button) {
        button.classList.add('button-roll');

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

    const rolling = matchMedia('(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)');
    function prepareRollLabels() {
        if (rolling.matches) {
            storefront.querySelectorAll('[data-button-roll]:not(.button-roll)').forEach(rollButtonLabel);
        }
    }
    prepareRollLabels();
    rolling.addEventListener('change', prepareRollLabels);

    storefront.querySelectorAll(`${arrows}, ${pagerArrows}`).forEach(addButtonArrow);

    new MutationObserver(changes => {
        for (const {addedNodes} of changes) {
            for (const node of addedNodes) {
                if (!(node instanceof HTMLElement)) continue;
                if (node.matches(pagerArrows)) addButtonArrow(node);
                node.querySelectorAll(pagerArrows).forEach(addButtonArrow);
            }
        }
    }).observe(storefront, {childList: true, subtree: true});
})();
