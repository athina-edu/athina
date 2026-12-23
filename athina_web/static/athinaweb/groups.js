/* Group board: move students by dragging or with the "Move to" menu that this
   script puts under every name, for keyboards and touch screens. */
(function () {
    'use strict';
    var board = document.getElementById('group-board');
    if (!board || !board.dataset.moveUrl) { return; }
    var status = document.getElementById('board-status');
    var addButton = document.getElementById('quick-add-group');
    var dragged = null;

    function say(text) { status.textContent = text; }
    function columns() { return Array.from(board.querySelectorAll('.group-column')); }
    function nameOf(column) { return column.querySelector('.group-name span').textContent; }

    function post(url, values) {
        var data = new FormData();
        data.append('csrfmiddlewaretoken', document.querySelector('input[name=csrfmiddlewaretoken]').value);
        Object.keys(values).forEach(function (key) { data.append(key, values[key]); });
        return fetch(url, {method: 'POST', body: data}).then(function (reply) {
            if (!reply.ok) { throw new Error('HTTP ' + reply.status); }
            return reply.json();
        });
    }

    // Counts and menus follow from where the names are; rebuild after any change.
    function refresh() {
        var all = columns();
        all.forEach(function (column) {
            var list = column.querySelector('.group-members');
            if (!list.children.length) { list.textContent = ''; }  // so :empty matches
            column.querySelector('.count').textContent = list.children.length;
            Array.from(list.children).forEach(function (chip) {
                var menu = chip.querySelector('select');
                if (!menu) {
                    menu = document.createElement('select');
                    menu.setAttribute('aria-label', 'Move ' + chip.dataset.name + ' to');
                    chip.appendChild(menu);
                }
                menu.textContent = '';
                menu.appendChild(new Option('Move to…', '-', true, true));
                all.forEach(function (target) {
                    if (target !== column) { menu.appendChild(new Option(nameOf(target), target.dataset.groupId)); }
                });
            });
        });
    }

    function move(chip, target) {
        if (chip.closest('.group-column') === target) { return; }
        target.querySelector('.group-members').appendChild(chip);
        refresh();
        say('Saving…');
        post(board.dataset.moveUrl, {student: chip.dataset.studentId, group: target.dataset.groupId})
            .then(function () { say(chip.dataset.name + ' moved to ' + nameOf(target) + '.'); })
            .catch(function () {
                // The board must never disagree with the server.
                say('The move could not be saved. Reloading the groups…');
                setTimeout(function () { location.reload(); }, 2000);
            });
    }

    board.addEventListener('change', function (event) {
        var chip = event.target.closest('.student-chip');
        if (!chip || event.target.value === '-') { return; }
        move(chip, columns().find(function (column) { return column.dataset.groupId === event.target.value; }));
        chip.querySelector('select').focus();
    });

    function clearTargets() { columns().forEach(function (column) { column.classList.remove('is-drop-target'); }); }
    board.addEventListener('dragstart', function (event) {
        dragged = event.target.closest('.student-chip');
        if (!dragged) { return; }
        dragged.classList.add('is-dragging');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', dragged.dataset.studentId);  // Firefox needs data
    });
    board.addEventListener('dragend', function () {
        if (dragged) { dragged.classList.remove('is-dragging'); }
        clearTargets();
        dragged = null;
    });
    board.addEventListener('dragover', function (event) {
        var column = event.target.closest('.group-column');
        if (!dragged) { return; }
        clearTargets();
        if (column) { event.preventDefault(); column.classList.add('is-drop-target'); }
    });
    board.addEventListener('drop', function (event) {
        var column = event.target.closest('.group-column');
        if (!column || !dragged) { return; }
        event.preventDefault();
        move(dragged, column);
    });

    function element(tag, className, text) {
        var node = document.createElement(tag);
        if (className) { node.className = className; }
        if (text) { node.textContent = text; }
        return node;
    }
    addButton.addEventListener('click', function () {
        addButton.disabled = true;
        say('Adding a group…');
        post(board.dataset.addUrl, {}).then(function (group) {
            var column = element('section', 'group-column');
            column.dataset.groupId = group.id;
            column.setAttribute('aria-label', group.name);
            var heading = element('h2', 'group-name');
            heading.appendChild(element('span', '', group.name));
            heading.appendChild(element('span', 'count', '0'));
            var list = element('ul', 'group-members');
            list.dataset.empty = 'No members yet.';
            var actions = element('div', 'row-actions group-actions');
            var edit = element('a', '', 'Edit'), remove = element('a', 'danger', 'Delete…');
            edit.href = group.edit_url;
            remove.href = group.delete_url;
            edit.setAttribute('aria-label', 'Edit ' + group.name);
            remove.setAttribute('aria-label', 'Delete ' + group.name + '…');
            actions.append(edit, remove);
            column.append(heading, element('p', 'group-repo', group.repo_name + ', not created yet'), list, actions);
            board.insertBefore(column, addButton);
            var note = document.getElementById('individual-alert');
            if (note) { note.remove(); }
            refresh();
            say('Added ' + group.name + '.');
        }).catch(function () {
            say('The group could not be added. Try again.');
        }).finally(function () { addButton.disabled = false; });
    });

    refresh();
})();
