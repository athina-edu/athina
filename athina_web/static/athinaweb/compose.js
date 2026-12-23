/* Keeps the preview in step with the message, and restores earlier texts.
   Mirrors the server: known {words} are filled in, anything else is left alone. */
(function () {
    'use strict';
    var data = document.getElementById('email-defaults');
    if (!data) { return; }
    data = JSON.parse(data.textContent);
    var subject = document.getElementById('subject'), body = document.getElementById('body');

    function fill(text) {
        return text.replace(/\{(\w+)\}/g, function (word, key) {
            return Object.prototype.hasOwnProperty.call(data.values, key) ? data.values[key] : word;
        });
    }
    function update() {
        document.getElementById('preview-subject').textContent = fill(subject.value).replace(/\s+/g, ' ');
        document.getElementById('preview-body').textContent = fill(body.value);
    }
    subject.addEventListener('input', update);
    body.addEventListener('input', update);
    document.querySelectorAll('[data-restore]').forEach(function (button) {
        button.addEventListener('click', function () {
            subject.value = data[button.dataset.restore + '_subject'] || subject.value;
            body.value = data[button.dataset.restore + '_body'];
            update();
        });
    });
})();
