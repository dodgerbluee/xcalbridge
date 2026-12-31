// Runs before the page is drawn, so it never flashes the wrong colours.
(function () {
    var accents = ['indigo', 'blue', 'violet', 'plum', 'crimson', 'orange', 'amber', 'jade'];
    var dark = matchMedia('(prefers-color-scheme: dark)');
    function read(key) {
        try { return localStorage.getItem(key); } catch (e) { return null; }
    }
    function save(key, value) {
        try { localStorage.setItem(key, value); } catch (e) { /* this page only */ }
        apply();
    }
    function choice() {
        return read('xcb-theme') || 'system';
    }
    function accent() {
        var picked = read('xcb-accent');
        return accents.indexOf(picked) < 0 ? accents[0] : picked;
    }
    function apply() {
        var theme = choice();
        if (theme !== 'light' && theme !== 'dark') theme = dark.matches ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', theme);
        document.documentElement.setAttribute('data-accent', accent());
        document.documentElement.style.colorScheme = theme;
    }
    window.theme = {
        choice: choice,
        set: function (value) { save('xcb-theme', value); },
        accent: accent,
        setAccent: function (value) { save('xcb-accent', value); }
    };
    dark.addEventListener('change', apply);
    apply();
})();
