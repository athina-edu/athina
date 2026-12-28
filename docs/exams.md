# Quizzes and exams

Timed quizzes and exams that students take in the browser, with optional monitoring. Course page →
**New Quiz or Exam**. Quiz and exam differ only in name. Everything about monitoring is a checkbox, and can be changed for one student.

Monitoring cannot prevent cheating. It leaves evidence for a person to review. It never changes a grade.

## Quick start

1. Fill one or more question banks (course page → **Question banks**), one question at a time or by pasting many.
   Create the exam, choose its banks on the **Questions** page, and press **Try it as a student**.
2. Set up **Student sign-in** once: the same GitLab application the coding recorder uses.
3. Tick **Open to students** and share the link on the exam's page.
4. Afterwards open an attempt to see flags, clips and answers. Correct points where needed, then tick
   **Students can see their score**.

Question types: one answer, several answers (optional partial credit), true / false; each with an
optional picture. Correcting an answer key rescores everyone.

## Question banks

A bank belongs to a course. A quiz or exam draws from any number of banks, with a number for each: 5 from "Joins"
and 3 from "Keys" gives every student 8 questions, picked at random for each attempt. Fixed questions, which
everybody gets, can be added as well. **Turn into a question bank** moves the fixed questions of an existing
quiz into a bank.

- Until the first student starts, changes to a bank reach every quiz and exam that uses it. At that moment the quiz
  takes its own copy of the questions, so later changes to the bank never alter its results. Previews do not count.
- To correct an answer key afterwards, edit the question on the Questions page of the quiz. That rescores this quiz only;
  correct the bank too if you want to use the question again.
- Give all questions in a bank the same points. Otherwise students get papers with different totals, and the
  page warns about it.
- A bank cannot be deleted while a quiz that nobody has started draws from it.
- **Copy for the next term** copies the banks too.

## Monitoring

| Checkbox | What is flagged |
|---|---|
| Full screen | Leaving it |
| Leaving the page | Alt-Tab, other tabs and windows, side panels, a second display (Chrome, Edge), a browser that says it is controlled by software or built into another program (VS Code), content added by extensions, and answers given right after coming back |
| Block copy and paste | Attempts to copy, paste, print or open developer tools |
| Mouse movement | Path for replay, long absences, answers not clicked by a hand (below), clicks made by scripts |
| Camera | Stopped, covered, frozen picture, software cameras |
| Screen share | Stopped, a single window, or a screen that does not show the exam (below) |
| ID snapshots | Shown next to the reference photo for a person to compare |
| Check snapshots * | Dark picture, no face, several faces |
| Eye and head movement * | Looking away 2 s or longer (also down, at a lap or desk), 4 glances the same way in 2 minutes, no face, several faces |
| Phone in view | A phone the camera can see. In a test with 55 public photos a single look found about 6 in 10, often tiny phones; 3 of 120 photos without a phone looked like one, so two hits or one very clear one are needed |
| Liveness prompts * | Head turn or blink not done within 12 s, twice |
| Automatic face matching * | Snapshot unlike the reference photo |
| Safe Exam Browser | Any other browser is refused |

\* Face analysis. Each instructor decides for their own exam; check that your university allows it. Eye movement, phones and liveness run in the student's browser and send only
the flags. Face matching and snapshot checks run on the Athina server. No outside service is used.

Eye tracking is set up with a dot that visits the four corners. If the eyes do not follow it, the student has to
repeat it. After three tries they may continue, less exact settings are used, and it is flagged: some eyes and
glasses cannot be tracked. Blinks are compared with the student's own open eyes.

**Answers not clicked by a hand.** AI tools usually put the pointer on an answer in one jump. For each answer the
page checks for a jump, a perfectly even straight line, or no click or key press on that answer at all. Two of
the last five answers must be odd before anything is flagged. Touch, pen and keyboard answers are not judged by
movement. Remote desktops, voice control, eye-controlled pointers and some screen readers also jump: use
**Adjust** to set Mouse movement to Off for a student who needs them. Limits: `static/athinaweb/exams/pointer-logic.js`.
Keyboard and touch answers are only counted, as a low flag: some students need the keyboard, but so may an AI.

**Is the right screen shared?** A small square in the top left corner changes colour in a random order for about
4 seconds, and the shared picture must show the same. This is checked at the start (two retries, then the student may continue
and it is flagged) and about once a minute while the student is on the page. It works in Firefox too, which
does not say what is shared. It does not reveal a second screen that is not shared.

**Real or practice.** Students see that the attempt is real and that AI tools are not allowed unless your
instructions allow them, before starting and above the questions. Some AI tools stop when they read this. Previews say
that nothing counts.

**What is saved.** Camera and screen are recorded in 10-second pieces in the browser and thrown away,
except the pieces around a flag: at most one per kind of flag every 45 s and 40 flags per attempt.
Thresholds: `static/athinaweb/exams/face-logic.js` (`LIMITS`) and `exams/switches.py` (`severity_of`).

## Installing

```bash
pip install ".[web,faces]"            # "faces" only for snapshot checks and face matching
python manage.py exams_fetch_models   # 65 MB, only for the * features and phones; checksums are verified
python manage.py migrate
```

`Dockerfile.web` does the first two. Before real students use it:

- **Threads**: run gunicorn with one worker and several threads, `--workers 1 --threads 16`. With its
  default of one thread, a single slow request holds up everybody's exam. Do not raise the number of
  workers: progress of imports and provisioning is kept in the memory of one process.
- **Cloudflare Access** (or similar) must let students reach `/exams/take/*`,
  `/recorder/connect/callback/` and `/static/athinaweb/exams/*`. These check access themselves.
- **HTTPS** is required: browsers refuse camera and screen sharing without it.
- **Encryption key**: photos and clips are encrypted with a key made from `SECRET_KEY`, or from the
  environment variable `ATHINA_EXAM_MEDIA_KEY`. Losing or changing it makes them unreadable.
- **Upload size**: the proxy must accept 12 MB (`client_max_body_size`).
- **Backups** must expire too, or deleted records live on in them.

## Privacy and records

- Students see what is on before anything is captured, and agree by pressing Continue. The exact text
  and time are stored. Any change asks again.
- Photos and clips: only the course's instructor and their teaching assistants. Other administrators
  see flags and grades only. Who opened what is logged.
- Files are in `athina_files/exam_media/`. The file browser cannot reach them.
- Records are deleted a set number of months after final grades; photos and clips can go earlier. The
  daemon's regular poll triggers this daily. A **hold** on an attempt blocks deletion.

## A student without a working camera

The exam does not start without a camera it requires. **Adjust** next to the student, set Camera to Off,
and ask them to reload. This also works during an attempt. Everything that needs the camera is then off:
phones, eye movement, other people, photos, liveness and face matching.

## Limits

- Phones below the desk or behind the camera, second computers, notes on the desk and people out of view
  are invisible unless the student looks at them. Quick glances under half a second are not counted. A web page cannot lock a computer.
- The student controls the browser. Someone skilled can fake a camera or silence flags, and a browser
  controlled by an AI agent that imitates a hand, or uses the keyboard, looks like a person. Long silence is flagged; false calm is not.
- Firefox does not report second displays or what kind of screen is shared. Phones and tablets mostly
  cannot share the screen. Eye tracking needs WebGL.
- Face analysis works less well for some people, in bad light, and with some glasses. The face models
  are Apache-2.0 (MediaPipe, SFace) and MIT (YuNet); SFace was trained on public web photo collections,
  so check that this is acceptable to you.
- Safe Exam Browser is recognised by its Config Key hash, which a determined person could copy.
  Its default settings block camera and screen sharing, so allow both in its configuration if used.

## Tests

```bash
ATHINA_USE_SQLITE_FOR_TESTS=1 python manage.py test athina_web.exams
node --test athina_web/exams/tests/js/*.mjs
```
