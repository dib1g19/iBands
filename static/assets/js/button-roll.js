(() => {
    const buttons = 'button, summary, a.btn, a.error-button, a.wishlist-action, a.page-link, '
        + '.catalog-pagination a, .nav-menu-social a, a.contact-details__directions';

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
