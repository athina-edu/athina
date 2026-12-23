/* Follow a job that runs on the server: importing students, creating repositories. */
(function () {
    'use strict';
    var job = document.getElementById('job');
    if (!job) { return; }
    function part(id) { return document.getElementById(id); }
    var bar = part('progress-bar'), text = part('progress-text'), failures = 0;

    function count(number, one, many) { return number + ' ' + (number === 1 ? one : many); }

    function finish(data) {
        bar.parentNode.hidden = true;
        text.hidden = true;
        part('progress-hint').hidden = true;
        var title = part('progress-title'), result = part('progress-result');
        if (data.status === 'done') {
            title.textContent = data.errors && data.errors.length ? 'Finished with problems' : 'Repositories are ready';
            result.textContent = count(data.created, 'repository', 'repositories') + ' created' +
                (data.adopted ? ', ' + data.adopted + ' existing linked' : '') +
                (data.notified ? ', ' + count(data.notified, 'student', 'students') + ' emailed' : '') + '.';
        } else if (data.status === 'stalled') {
            title.textContent = 'No progress for a while';
            result.textContent = 'The work may have stopped. Go back and create the missing repositories again; existing ones are kept.';
        } else if (data.status === 'error') {
            title.textContent = 'Creating repositories stopped';
            result.textContent = (data.error ? 'Reason: ' + data.error + '. ' : '') +
                'Go back and try again; existing repositories are kept.';
        } else {
            title.textContent = 'Nothing is running';
            result.textContent = 'The repositories page shows who has a repository.';
        }
        part('done-button').className = 'btn btn-primary';
    }

    function show(data) {
        var percent = data.total ? Math.min(100, Math.round(data.current / data.total * 100)) : 0;
        bar.style.width = percent + '%';
        bar.setAttribute('aria-valuenow', percent);
        var now = data.current_item || data.current_student;
        text.textContent = data.total
            ? data.current + ' of ' + data.total + ' ' + job.dataset.what + ' done' + (now ? '. Now: ' + now : '')
            : 'Preparing…';
        var list = part('progress-error-list');
        if (list && data.errors && data.errors.length !== list.children.length) {
            list.textContent = '';
            data.errors.forEach(function (message) {
                var item = document.createElement('li');
                item.textContent = message;  // holds student and GitLab text: never markup
                list.appendChild(item);
            });
            part('progress-errors').hidden = !data.errors.length;
        }
    }

    function poll() {
        fetch(job.dataset.status, {cache: 'no-store'})
            .then(function (reply) { if (!reply.ok) { throw new Error(); } return reply.json(); })
            .then(function (data) {
                failures = 0;
                if (data.status === 'running') { show(data); setTimeout(poll, 1000); return; }
                // The import's result page is rendered by the server at this address.
                if (job.dataset.then === 'reload') { location.reload(); return; }
                show(data);
                finish(data);
            })
            .catch(function () {
                failures += 1;
                if (failures > 4) { text.textContent = 'The connection to Athina was lost. Still trying…'; }
                setTimeout(poll, 3000);
            });
    }
    poll();
})();
