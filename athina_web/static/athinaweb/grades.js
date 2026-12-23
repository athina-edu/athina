/* Grades page: show AI feedback, and bring in new results without reloading the
   page, so the reading position, filter and focus stay where they are. */
(function () {
    'use strict';
    var REFRESH_MS = 15000;
    var table = document.getElementById('grades');
    if (!table) { return; }

    var sheet = document.getElementById('guidanceModal');
    // A click on the dark area around the sheet closes it, like Escape does.
    sheet.addEventListener('click', function (event) { if (event.target === sheet) { sheet.close(); } });
    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-guidance]');
        if (!button) { return; }
        var content = document.getElementById('guidanceContent');
        document.getElementById('guidanceModalLabel').textContent = 'AI feedback for ' + button.dataset.student;
        content.textContent = 'Loading…';
        sheet.showModal();
        fetch(button.dataset.guidance)
            .then(function (reply) { if (!reply.ok) { throw new Error(); } return reply.json(); })
            .then(function (data) { content.textContent = data.guidance || data.error || 'No feedback for this student.'; })
            .catch(function () { content.textContent = 'The feedback could not be loaded. Close this and try again.'; });
    });

    var note = document.getElementById('refresh-note');
    note.hidden = false;
    // Form tokens differ in every copy of the page; they are not news.
    function meaning(body) {
        var copy = body.cloneNode(true);
        copy.querySelectorAll('input[name=csrfmiddlewaretoken]').forEach(function (input) { input.remove(); });
        copy.querySelectorAll('th, td').forEach(function (cell) {
            cell.removeAttribute('data-label');
            cell.classList.remove('is-blank');
            if (!cell.className) { cell.removeAttribute('class'); }
        });
        copy.querySelectorAll('tr').forEach(function (row) { row.removeAttribute('hidden'); });
        return copy.innerHTML;
    }
    function busy() {
        return document.hidden || sheet.open ||
            table.contains(document.activeElement) || !getSelection().isCollapsed;
    }
    setInterval(function () {
        if (busy()) { return; }
        fetch(location.href, {cache: 'no-store'})
            .then(function (reply) {
                if (!reply.ok || reply.redirected) { throw new Error(); }
                return reply.text();
            })
            .then(function (html) {
                var page = new DOMParser().parseFromString(html, 'text/html');
                var fresh = page.querySelector('#grades tbody');
                if (!fresh) { throw new Error(); }
                note.textContent = 'New results appear here by themselves. Last checked ' +
                    new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) + '.';
                if (busy() || meaning(fresh) === meaning(table.tBodies[0])) { return; }
                table.replaceChild(document.adoptNode(fresh), table.tBodies[0]);
                document.getElementById('grade-facts').replaceWith(document.adoptNode(page.getElementById('grade-facts')));
                document.dispatchEvent(new Event('rows-changed'));
            })
            .catch(function () {
                note.textContent = 'New results could not be loaded. Reload the page to see them.';
            });
    }, REFRESH_MS);
})();
