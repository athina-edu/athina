/* Profile page: time zones, list of models, test email. */
(function () {
    'use strict';
    function byId(id) { return document.getElementById(id); }
    function value(id) { return byId(id).value.trim(); }
    function say(id, text, bad) {
        byId(id).textContent = text;
        byId(id).classList.toggle('field-error', !!bad);
    }

    // The browser knows all zones, so the server keeps no list of its own.
    var select = byId('timezone'), zones = [], own = '';
    try { own = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) { /* keep automatic */ }
    try { zones = Intl.supportedValuesOf('timeZone'); } catch (e) { /* older browser */ }
    if (own && zones.indexOf(own) === -1) { zones.unshift(own); }
    zones.forEach(function (zone) {
        if (zone !== select.value) { select.appendChild(new Option(zone, zone)); }
    });
    if (own) {
        byId('tz-detected').textContent = 'This browser uses ' + own + '.';
        document.cookie = 'tz=' + encodeURIComponent(own) + ';path=/;max-age=31536000;samesite=Lax';
        // The first page of a new browser was rendered in another zone: once is enough.
        if (select.value === 'auto' && select.dataset.used && select.dataset.used !== own &&
            sessionStorage.getItem('tz-reloaded-' + own) !== '1') {
            sessionStorage.setItem('tz-reloaded-' + own, '1');
            location.reload();
        }
    }

    byId('fetch-models').addEventListener('click', function () {
        var button = this, address = value('llm_endpoint_url'), key = value('llm_api_key');
        if (!address || !key) { say('model-status', 'Enter the service address and API key first.', true); return; }
        button.disabled = true;
        say('model-status', 'Asking the service…');
        fetch(button.dataset.url + '?endpoint_url=' + encodeURIComponent(address) + '&api_key=' + encodeURIComponent(key))
            .then(function (reply) { return reply.json(); })
            .then(function (data) {
                if (data.error) { say('model-status', data.error, true); return; }
                var list = byId('llm_model_list'), models = data.models || [];
                list.textContent = '';
                models.forEach(function (model) { list.appendChild(new Option('', model.id)); });
                say('model-status', models.length ? models.length + ' models found. Clear the field to see the list, or type part of a name.'
                    : 'The service lists no models. You can type a name.');
            })
            .catch(function () { say('model-status', 'The service did not answer. Check the address, or type a model name.', true); })
            .finally(function () { button.disabled = false; });
    });

    byId('test-email').addEventListener('click', function () {
        var button = this;
        if (!value('notification_api_key')) { say('email-status', 'Enter your Resend API key first.', true); return; }
        var data = new FormData();
        data.append('api_key', value('notification_api_key'));
        data.append('from_email', value('notification_from_email'));
        data.append('reply_to', value('notification_reply_to'));
        data.append('csrfmiddlewaretoken', document.querySelector('#settings [name=csrfmiddlewaretoken]').value);
        button.disabled = true;
        say('email-status', 'Sending…');
        fetch(button.dataset.url, {method: 'POST', body: data})
            .then(function (reply) { return reply.json(); })
            .then(function (result) {
                if (result.ok) { say('email-status', 'Sent to ' + result.to + '. Check your inbox.'); }
                else { say('email-status', result.error || 'The test email could not be sent.', true); }
            })
            .catch(function () { say('email-status', 'The test email could not be sent. Try again.', true); })
            .finally(function () { button.disabled = false; });
    });
})();
