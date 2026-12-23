/* Small helpers shared by all pages. External, because the quiz and recorder
   pages forbid inline scripts. Everything here is optional comfort: the pages
   work without it. */
(function () {
    'use strict';

    // <button data-copy="#id">: copy that element's text.
    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-copy]');
        if (!button) { return; }
        var source = document.querySelector(button.dataset.copy);
        var label = button.dataset.label || (button.dataset.label = button.textContent);
        function done(text) {
            button.textContent = text;
            setTimeout(function () { button.textContent = label; }, 2000);
        }
        function select() {
            var range = document.createRange();
            range.selectNodeContents(source);
            getSelection().removeAllRanges();
            getSelection().addRange(range);
            done('Selected: press Ctrl+C');
        }
        if (navigator.clipboard) {
            navigator.clipboard.writeText(source.textContent.trim()).then(
                function () { done('Copied'); }, select);
        } else { select(); }
    });

    // <button data-busy="Saving…">: say that a slow request is under way, and
    // stop a second click from sending it twice.
    document.addEventListener('submit', function (event) {
        var button = event.submitter || event.target.querySelector('[data-busy]');
        if (event.defaultPrevented || !button || !button.dataset.busy) { return; }
        button.dataset.label = button.textContent;
        // After the form data is collected: a disabled button is not sent.
        setTimeout(function () { button.disabled = true; button.textContent = button.dataset.busy; });
    });
    window.addEventListener('pageshow', function (event) {
        if (!event.persisted) { return; }
        document.querySelectorAll('[data-busy]').forEach(function (button) {
            button.disabled = false;
            if (button.dataset.label) { button.textContent = button.dataset.label; }
        });
    });

    // <input data-filter="#table">: show only the rows containing the text.
    function filter(input) {
        var words = input.value.trim().toLowerCase(), shown = 0;
        var table = document.querySelector(input.dataset.filter);
        table.querySelectorAll('tbody tr').forEach(function (row) {
            var match = row.textContent.toLowerCase().indexOf(words) !== -1;
            row.hidden = !match;
            shown += match;
        });
        var note = document.getElementById(input.id + '-none');
        if (note) { note.hidden = shown > 0; }
    }
    document.querySelectorAll('[data-filter]').forEach(function (input) {
        input.closest('.table-filter').hidden = false;
        input.addEventListener('input', function () { filter(input); });
        document.addEventListener('rows-changed', function () { filter(input); });
        if (input.value) { filter(input); }
    });

    // <button data-fill="#field" data-from="url">: fill in a suggestion {"name": …}.
    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-fill]');
        if (!button) { return; }
        button.disabled = true;
        fetch(button.dataset.from)
            .then(function (reply) { return reply.json(); })
            .then(function (data) { document.querySelector(button.dataset.fill).value = data.name; })
            .catch(function () { button.textContent = 'No suggestion available'; })
            .finally(function () { button.disabled = false; });
    });

    // <input type=checkbox data-shows="#fields">: settings that apply only when on.
    document.querySelectorAll('[data-shows]').forEach(function (box) {
        var fields = document.querySelector(box.dataset.shows);
        function update() { fields.hidden = !box.checked; }
        box.addEventListener('change', update);
        update();
    });

    // Phones show each table row as a small card, so every cell needs its column's name.
    function label() {
        document.querySelectorAll('.table-responsive > .table').forEach(function (table) {
            var names = [].map.call(table.querySelectorAll('thead th'), function (th) { return th.textContent.trim(); });
            if (!names.length) { return; }
            table.classList.add('is-labelled');
            table.querySelectorAll('tbody tr').forEach(function (row) {
                [].forEach.call(row.cells, function (cell, i) {
                    cell.dataset.label = names[i] || '';
                    cell.classList.toggle('is-blank', !cell.textContent.trim() && !cell.querySelector('input, img, video'));
                });
            });
        });
    }
    label();
    document.addEventListener('rows-changed', label);

    // The sidebar folds away on small screens.
    var toggle = document.querySelector('.menu-toggle');
    if (toggle) {
        toggle.addEventListener('click', function () {
            var open = document.getElementById('side-nav').classList.toggle('is-open');
            toggle.setAttribute('aria-expanded', open);
        });
    }
    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-dismiss]');
        if (button) { button.closest('.alert').remove(); }
    });

    // Put the cursor in the first field that has an error.
    var wrong = document.querySelector('.has-error .form-control');
    if (wrong) { wrong.focus(); }
})();
