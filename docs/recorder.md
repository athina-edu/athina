# Coding-process recorder (beta)

An optional, per-assignment recorder. A VS Code extension logs how code is written in the assignment
folder and sends it to Athina; instructors and TAs see flags, a timeline and a replay under
**Assignment → Process (beta)**. It is off until switched on for an assignment, never affects grading
and never sends anything to the LLM.

## Parts

| Where | What |
|---|---|
| `vscode-recorder/` | The extension (plain JavaScript, no dependencies, no build step) |
| `athina_web/recorder/api.py`, `protocol.py` | Upload endpoints and strict event validation |
| `athina_web/recorder/signin.py` | GitLab sign-in, matched against the course roster |
| `athina_web/recorder/analysis.py` | Flags. **All thresholds are at the top of this file** |
| `athina_web/recorder/services.py` | Storage, retention, comparison with submitted files |
| `athina_web/recorder/views.py` | Panel, student page, export, holds, settings |

## Try it locally, with the real GitLab

1. `python manage.py migrate && python manage.py runserver 127.0.0.1:8000`
2. Set the GitLab address in your Athina profile. Create a course, an assignment, and a student whose
   GitLab username (or confirmed GitLab email) is yours.
3. Assignment → **Process (beta)** → **Recorder settings**. Follow the GitLab instructions on that
   page. The redirect address is `http://127.0.0.1:8000/recorder/connect/callback/`.
4. Switch the recorder on, open the student link it shows, and follow it as a student would.

## Before real students use it

- **Migrate**: `docker compose run --rm athina-web python manage.py migrate`, then recreate the containers.
- **Cloudflare Access** must bypass these paths, as it already does for the webhook. They do their own
  authentication: `/recorder/api/*`, `/recorder/connect/*`, `/recorder/setup/*`, and
  `/static/athinaweb/athina-recorder.vsix`. Leave the rest of `/recorder/` protected.
- **Cloudflare to origin must be encrypted**. `nginx.conf` notes that it is plain HTTP today; upload
  keys and student work would cross that hop unencrypted.
- **Rate limits**: each key is limited in the application. To also slow down strangers, add this to
  nginx (behind Cloudflare, use its `CF-Connecting-IP` header rather than the peer address):

  ```nginx
  limit_req_zone $http_cf_connecting_ip zone=recorder:10m rate=5r/s;   # in http { }
  location /recorder/ {                                                # in server { }
    limit_req zone=recorder burst=40 nodelay;
    client_max_body_size 1m;
    # ... plus the same proxy_* lines as "location /"
  }
  ```
- Have the student notice (`templates/recorder/notice.html`) and the retention period checked by the
  university. Database **backups** must expire too, or deleted logs live on in them.
- Act out each attack yourself and adjust the thresholds.

## Retention

Logs are deleted a set number of months (6 by default) after the final-grades date. The daemon's
regular poll triggers this once a day; `python manage.py recorder_purge` runs it by hand. A **hold**
blocks every kind of deletion. Deleting a course, assignment or student that still has recordings asks
for confirmation first, and is refused while there is a hold.

## Known limits

- A student controls their own computer and can forge a log. The hash chain only prevents changing what
  was already uploaded. Retyping from another screen looks almost like honest typing.
- Sign-in proves whose GitLab account was used, not who was at the keyboard.
- Command Prompt on Windows reports no commands. An edit made by an AI suggestion is only inferred.
- The roster must be in Athina. A course that takes its students only from Canvas has none to match.

## Tests

```bash
ATHINA_USE_SQLITE_FOR_TESTS=1 python manage.py test athina_web.recorder
cd vscode-recorder && npm test
npm run package     # rebuilds the .vsix that students download; do this after every change
```

`vscode-recorder/test/e2e.js` drives a real VS Code (`code --extensionDevelopmentPath=...
--extensionTestsPath=...`) against a running Athina whose GitLab calls are stubbed. It expects a folder
holding `.athina/recorder.json` and empty `q1.sql` to `q6.sql`, and writes its results to
`$ATHINA_E2E_OUT`.
