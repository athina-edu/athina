/* Find a repository on the instructor's Git server and copy its address into
   the field above. Results are ordinary buttons, so the keyboard works. */
(function () {
    'use strict';
    var picker = document.getElementById('repo-picker');
    if (!picker) { return; }
    var target = document.querySelector(picker.dataset.target);
    var provider = document.getElementById('provider-select');
    var search = document.getElementById('repo-search');
    var results = document.getElementById('repo-results');
    var status = document.getElementById('repo-status');
    var repos = [], latest = 0;

    function load(refresh) {
        var request = ++latest;
        repos = [];
        results.textContent = '';
        status.textContent = 'Loading your repositories…';
        fetch(picker.dataset.url + '?provider=' + encodeURIComponent(provider.value) + (refresh ? '&refresh=1' : ''))
            .then(function (reply) { return reply.json(); })
            .then(function (data) {
                if (request !== latest) { return; }
                if (data.error) { throw new Error(data.error); }
                repos = data.repos || [];
                show();
            })
            .catch(function (error) {
                if (request !== latest) { return; }
                status.textContent = 'The list could not be loaded (' + error.message +
                    '). You can still paste the address above.';
            });
    }

    function show() {
        var words = search.value.trim().toLowerCase();
        results.textContent = '';
        if (!repos.length) { status.textContent = 'No repositories found on this server.'; return; }
        if (words.length < 2) {
            status.textContent = repos.length + ' repositories. Type at least two letters of the name.';
            return;
        }
        var matches = repos.filter(function (repo) {
            return (repo.full_path + ' ' + repo.name).toLowerCase().indexOf(words) !== -1;
        });
        status.textContent = !matches.length ? 'No repository matches.'
            : matches.length > 20 ? 'Showing 20 of ' + matches.length + '. Type more to narrow the list.'
            : matches.length + (matches.length === 1 ? ' match.' : ' matches.');
        matches.slice(0, 20).forEach(function (repo) {
            var item = document.createElement('li'), button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn-text';
            button.textContent = repo.full_path;
            button.addEventListener('click', function () {
                target.value = repo.http_url;
                results.textContent = '';
                status.textContent = 'Using ' + repo.full_path + '.';
                target.focus();
            });
            item.appendChild(button);
            results.appendChild(item);
        });
    }

    search.addEventListener('input', function () { if (repos.length) { show(); } });
    // Enter in the search box must not submit the assignment form.
    search.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); } });
    provider.addEventListener('change', function () { load(false); });
    document.getElementById('refresh-repos').addEventListener('click', function () { load(true); });
    load(false);
})();
