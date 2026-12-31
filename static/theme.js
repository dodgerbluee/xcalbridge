// Runs before the page is drawn, so it never flashes the wrong colours.
(function () {
    var dark = matchMedia('(prefers-color-scheme: dark)');
    function choice() {
        try { return localStorage.getItem('xcb-theme') || 'system'; } catch (e) { return 'system'; }
    }
    function apply() {
        var theme = choice();
        if (theme !== 'light' && theme !== 'dark') theme = dark.matches ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', theme);
        document.documentElement.style.colorScheme = theme;
    }
    window.theme = {
        choice: choice,
        set: function (value) {
            try { localStorage.setItem('xcb-theme', value); } catch (e) { /* this page only */ }
            apply();
        }
    };
    dark.addEventListener('change', apply);
    apply();
})();
