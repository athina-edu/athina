/* Find a repository on the instructor's Git server and copy its address into the
   field above. Shows recent repositories at once; from three letters on, the Git
   server searches. Results are ordinary buttons, so the keyboard works. */
(function () {
    'use strict';
    var picker = document.getElementById('repo-picker');
    if (!picker) { return; }
    var MIN = 3, PAUSE = 250;
    var target = document.querySelector(picker.dataset.target);
    var provider = document.getElementById('provider-select');
    var search = document.getElementById('repo-search');
    var results = document.getElementById('repo-results');
    var status = document.getElementById('repo-status');
    var answers = {}, running = null, timer = 0;

    function words() { var text = search.value.trim().toLowerCase(); return text.length < MIN ? '' : text; }
    function key(text) { return provider.value + ' ' + text; }

    /* An answer we already have: the same search, or a complete answer to its beginning. */
    function known(text) {
        if (answers[key(text)]) { return answers[key(text)]; }
        for (var n = text.length - 1; n >= MIN; n--) {
            var earlier = answers[key(text.slice(0, n))];
            if (earlier && !earlier.more) {
                return {more: false, repos: earlier.repos.filter(function (repo) {
                    return repo.full_path.toLowerCase().indexOf(text) !== -1 || repo.name.toLowerCase().indexOf(text) !== -1;
                })};
            }
        }
        return null;
    }

    function update() {
        var text = words(), answer = known(text);
        clearTimeout(timer);
        if (running) { running.abort(); running = null; }
        picker.classList.toggle('is-loading', !answer);
        if (answer) { show(text, answer); return; }
        status.textContent = text ? 'Searching…' : 'Loading recent repositories…';
        timer = setTimeout(function () { ask(text); }, text ? PAUSE : 0);
    }

    function ask(text) {
        var request = running = new AbortController(), about = key(text);
        fetch(picker.dataset.url + '?provider=' + encodeURIComponent(provider.value) + (text ? '&q=' + encodeURIComponent(text) : ''),
            {signal: request.signal})
            .then(function (reply) { return reply.json(); })
            .then(function (data) {
                if (data.error) { throw new Error(data.error); }
                answers[about] = data;
                if (request === running) { running = null; picker.classList.remove('is-loading'); show(text, data); }
            })
            .catch(function (error) {
                if (request !== running) { return; }
                running = null;
                picker.classList.remove('is-loading');
                results.textContent = '';
                status.textContent = 'The search did not work: ' + error.message + '. You can still paste the address above.';
            });
    }

    function show(text, answer) {
        var count = answer.repos.length;
        results.textContent = '';
        status.textContent = !text ? (count ? 'Recently changed. Type three letters or more to search all of them.' : 'No repositories found on this server.')
            : !count ? 'No repository matches “' + search.value.trim() + '”.'
            : answer.more ? 'The first ' + count + ' matches. Type more to narrow them down.'
            : count + (count === 1 ? ' match.' : ' matches.');
        answer.repos.forEach(function (repo) {
            var item = document.createElement('li'), button = document.createElement('button');
            var name = document.createElement('strong'), path = document.createElement('span');
            button.type = 'button';
            name.textContent = repo.name;
            path.className = 'sub';
            path.textContent = repo.full_path;
            button.append(name, path);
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

    search.addEventListener('input', update);
    // Enter in the search box must not submit the assignment form.
    search.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); } });
    provider.addEventListener('change', update);
    update();
})();
