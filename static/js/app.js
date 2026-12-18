// ============ ТЕМА ============
(function () {
    const html = document.documentElement;
    const icon = document.getElementById('themeToggleIcon');
    updateThemeIcon(html.getAttribute('data-bs-theme'));

    document.getElementById('themeToggle').addEventListener('click', () => {
        const next = html.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
        html.setAttribute('data-bs-theme', next);
        localStorage.setItem('theme', next);
        updateThemeIcon(next);
    });

    function updateThemeIcon(theme) {
        icon.className = theme === 'dark' ? 'ti ti-sun' : 'ti ti-moon';
    }
})();

// ============ САЙДБАР ============
(function () {
    const body = document.body;
    const btn = document.getElementById('sidebarToggle');
    const icon = document.getElementById('sidebarToggleIcon');
    if (!btn || !icon) return;

    const isMobile = () => window.matchMedia('(max-width: 991px)').matches;

    // На десктопе восстанавливаем свёрнутое состояние
    if (!isMobile() && localStorage.getItem('sidebarCollapsed') === '1') {
        body.classList.add('sidebar-collapsed');
        icon.className = 'ti ti-layout-sidebar-left-expand';
    }

    btn.addEventListener('click', () => {
        if (isMobile()) {
            body.classList.toggle('sidebar-open');
        } else {
            const collapsed = !body.classList.contains('sidebar-collapsed');
            body.classList.toggle('sidebar-collapsed', collapsed);
            icon.className = collapsed
                ? 'ti ti-layout-sidebar-left-expand'
                : 'ti ti-layout-sidebar-left-collapse';
            localStorage.setItem('sidebarCollapsed', collapsed ? '1' : '0');
        }
    });

    // Закрыть мобильный сайдбар по клику на затемнение
    document.addEventListener('click', (e) => {
        if (isMobile() && body.classList.contains('sidebar-open')) {
            if (!e.target.closest('.sidebar') && !e.target.closest('#sidebarToggle')) {
                body.classList.remove('sidebar-open');
            }
        }
    });
})();

// ============ ПОИСК ПО "/" ============
document.addEventListener('keydown', (e) => {
    const search = document.getElementById('globalSearch');
    if (search && e.key === '/' && !['INPUT', 'TEXTAREA'].includes(e.target.tagName)) {
        e.preventDefault();
        search.focus();
    }
});

// ============ АВТОСКРЫТИЕ СООБЩЕНИЙ ============
document.addEventListener('DOMContentLoaded', () => {
    setTimeout(() => {
        document.querySelectorAll('.messages-container .alert').forEach(el => {
            el.classList.remove('show');
            setTimeout(() => el.remove(), 200);
        });
    }, 5000);
});
