# Coding-process recorder (beta)

An optional, per-assignment recorder. A VS Code extension logs how code is written in the assignment
folder and sends it to Athina; instructors and TAs see flags, a timeline and a replay under
**Assignment → Coding process**. It is off until switched on for an assignment and never sends anything
to the LLM. What is recorded never changes a grade, but an assignment can require that there is a
recording (see below).

## Parts

| Where | What |
|---|---|
| `vscode-recorder/` | The extension (plain JavaScript, no dependencies, no build step) |
| `athina_web/recorder/api.py`, `protocol.py` | Upload endpoints and strict event validation |
| `athina_web/recorder/signin.py` | GitLab sign-in, matched against the course roster |
| `athina_web/recorder/appsignin.py`, `app_api.py`, `work.py` | The side bar's sign-in, repositories, status and feedback |
| `athina_web/recorder/analysis.py` | Flags. **All thresholds are at the top of this file** |
| `athina_web/recorder/services.py` | Storage, retention, comparison with submitted files |
| `athina_web/recorder/views.py` | Panel, student page, export, holds, settings |

## The side bar: assignments, sending work, feedback

The same extension has an Athina side bar. It works for every assignment with a GitLab repository,
whether or not the recorder is on. Students get it at `/recorder/connect/`.

**Set up, once per instructor:** in GitLab, tick `write_repository` for the sign-in application, next to
`read_user`. Then tick **Students can clone and push from VS Code** in Athina (profile, or any recorder
settings page) and save. In the other order GitLab refuses the sign-in. Without this, the side bar still
shows status and feedback, and Git asks students for their own credentials.

- Students download the extension from `/recorder/connect/athina.vsix`. Athina adds its own address to the
  file (`extension/athina.json`), so the extension does not ask for it.
- One sign-in covers all courses whose instructor uses that GitLab server.
- GitLab's keys for cloning and pushing go to VS Code's secret storage. Athina passes them on, encrypted
  for the few minutes in between, and renews them on request because that takes the application's secret.
  GitLab cannot limit `write_repository` to a course; the sign-in page says so.
- Results come from Athina's grading database: grade, each check, AI feedback and the full test output of
  the latest run. GitLab is not involved, so students need the VPN only to sign in, clone and push. Athina
  still posts results to GitLab issues or Canvas; comments written there are not shown in VS Code.
- Scores and notes an instructor changes appear once they are posted. The next test run replaces them.
- With Canvas output and `grade_publish: false`, VS Code shows no results either.
- VS Code asks every 4 seconds while work is being tested, every 15 while the side bar is in view, and
  otherwise every 1 to 5 minutes.
- **Disconnect** on a student's Coding process page also ends their side bar access.

## Requiring a recording for a grade

With **Require a recording for a grade** ticked, a push is not graded until Athina has recorded that
student editing at least one file for the assignment. One recording is enough from then on; whether it
covers the submitted work is for the flags and the instructor. In a group, one member's is enough.

- `athina_web/recorder/gate.py` publishes who has recorded into the grading database
  (`assignmentdata`, variable `recorder_required`), after each change and on every daemon poll.
- `athina/recorder_gate.py` holds the grade: it waits 45 seconds for a late upload, then opens a GitLab
  issue that mentions the student (or adds a Canvas comment). Each later push adds a comment.
- When the first recording arrives, or the student is exempted, the daemon grades the waiting commit,
  with its own commit date, and closes the issue.
- The repository email, README, setup page and recorder notice all say that it is required.
- The rule ends after the final-grades date, because recording stops then too.
- Update **both** images: an older daemon ignores the rule and grades everyone.

## Try it locally, with the real GitLab

1. `python manage.py migrate && python manage.py runserver 127.0.0.1:8000`
2. Set the GitLab address in your Athina profile. Create a course, an assignment, and a student whose
   GitLab username (or confirmed GitLab email) is yours.
3. Assignment → **Coding process** → **Recorder settings**. Follow the GitLab instructions on that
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
- Command Prompt on Windows reports no commands. An edit made by an AI suggestion is only inferred,
  from how the code appeared. The recorder does not look at which extensions a student has.
- The roster must be in Athina. A course that takes its students only from Canvas has none to match.

## Tests

```bash
ATHINA_USE_SQLITE_FOR_TESTS=1 python manage.py test athina_web.recorder
cd vscode-recorder && npm test
npm run package     # rebuilds the .vsix that students download; do this after every change
```

`vscode-recorder/test/e2e-sidebar.js` does the same for the side bar; the comment at its top says what it needs.

`vscode-recorder/test/e2e.js` drives a real VS Code (`code --extensionDevelopmentPath=...
--extensionTestsPath=...`) against a running Athina whose GitLab calls are stubbed. It expects a folder
holding `.athina/recorder.json` and empty `q1.sql` to `q6.sql`, and writes its results to
`$ATHINA_E2E_OUT`.
