/* Follow a log: re-read this page and show its new lines. */
(function () {
    'use strict';
    var viewer = document.getElementById('fileViewer');
    var follow = document.getElementById('followToggle');
    var refresh = document.getElementById('refreshToggle');
    var status = document.getElementById('statusText');
    var NEAR = 40;  // px from the end that still count as "at the end"

    function toEnd() { viewer.scrollTop = viewer.scrollHeight; }
    function say(text) {
        status.textContent = text + ' ' + new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'});
    }
    function load() {
        if (!refresh.checked || document.hidden) { return; }
        fetch(location.href, {cache: 'no-store'})
            .then(function (reply) { if (!reply.ok) { throw new Error(); } return reply.text(); })
            .then(function (html) {
                var fresh = new DOMParser().parseFromString(html, 'text/html').getElementById('fileViewer');
                if (!fresh) { throw new Error(); }
                if (fresh.textContent !== viewer.textContent) {
                    var atEnd = viewer.scrollHeight - viewer.scrollTop - viewer.clientHeight <= NEAR;
                    viewer.textContent = fresh.textContent;
                    if (follow.checked && atEnd) { toEnd(); }
                }
                say('Checked at');
            })
            .catch(function () { say('New lines could not be loaded at'); });
    }
    toEnd();
    setInterval(load, 5000);
    follow.addEventListener('change', function () { if (follow.checked) { toEnd(); } });
})();
