# Athina Recorder

Records how your code is written in **one assignment folder**, and sends it to the Athina server
your course uses. The status bar shows `Athina: recording` whenever it is on. Click it to pause.

It starts only after you connect: run **Athina: Connect to Athina**, read what is recorded, and sign
in with GitLab. It never records other folders, other applications, your screen or your browser.
Files that usually hold secrets (`.env`, keys, `credentials.*`) are skipped, and common password
formats are removed from terminal text.

If you are offline, the log waits on your computer and is sent later.
