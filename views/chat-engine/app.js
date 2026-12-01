(() => {
    const { $, ready, failure } = CE;
    const management = createManagement();
    const sessions = createSessionWorkspace(group => navigate('config', group));
    let connected = false;
    let view = 'sessions';

    function navigate(next, group, focus = true) {
        view = next;
        const isWorkspace = view === 'sessions';
        $('sessions').hidden = !isWorkspace;
        $('management').hidden = isWorkspace;
        for (const button of document.querySelectorAll('[data-view]')) {
            if (button.dataset.view === view) button.setAttribute('aria-current', 'page');
            else button.removeAttribute('aria-current');
        }
        if (connected) {
            if (isWorkspace) sessions.open();
            else management.open(view, group);
        }
        if (focus) {
            window.scrollTo(0, 0);
            const title = isWorkspace && $('finder-back').getClientRects().length
                ? $('session-header').querySelector('h2')
                : $(isWorkspace ? 'sessions-title' : 'management-title');
            title?.focus({ preventScroll: true });
        }
    }

    const nav = document.querySelector('.primary-nav');
    nav.addEventListener('click', event => {
        const button = event.target.closest('button[data-view]');
        if (button && connected) navigate(button.dataset.view);
    });
    async function connect() {
        try {
            await ready();
            connected = true;
            navigate(view, undefined, false);
        } catch (error) {
            $('session-list').innerHTML = failure(error, 'connect');
            $('session-list').querySelector('[data-action=connect]').addEventListener('click', connect, { once: true });
        }
    }
    void connect();
})();
