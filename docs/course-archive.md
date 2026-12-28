# End of term: archive, copy, delete

Code: `athina_web/assignments/archive.py`. Tests: `athina_web/assignments/test_archive.py`.

1. **Archive** (course settings, "End of term"). Grading stops and the roster becomes read-only.
   Results stay visible and scores can still be corrected. You set the date final grades were recorded
   and how many months later student data is deleted (6 by default). Both can be changed until then, and
   the course can be reopened.
2. **Copy for the next term** (on the archived course). Creates a new course with the same assignments,
   recorder settings, question banks, quizzes and exams, but no students. The copies keep the assignment names; the old
   assignments get their term added ("SQL 1 2026-12"). Exams are drafts, with dates moved to the new term.
   Assignments have no due date yet. The new course needs its own name, because the GitLab group is
   named after it: sharing one would hand old repositories to new students.
3. **Deletion** happens in the daily purge, which the daemon's poll starts. It removes the students,
   grades, reports, pulled submissions, logs, similarity report, recordings and exam attempts. The
   course and its assignments, quizzes and exams stay.

A student whose recording or exam is on hold, or has a later deletion date, is kept until that is over.
If the grading database cannot be reached, nothing is marked as done and the next day tries again.

Things to know:

- Old and new assignments use the same repository with the tests. Archived ones no longer pull from it,
  so updating the tests does not affect old results.
- Canvas assignments are copied inactive. Put the new Canvas ids in `athina.yaml` first. While the old
  and new ids are the same, the old course's data is not deleted, because the two cannot be told apart.
- Not deleted: repositories on GitLab, grades in Canvas, the daemon's own `logs/athina.log`, and
  **backups**, which must expire on their own schedule.

## How long to keep student data

This depends on the institution. For Western Washington University, as published in December 2026
(confirm with the University Records Officer):

| Record | Keep |
|---|---|
| Graded exams that students cannot get back (14-09-68630) | 3 months after the final grade is recorded and any grievance is resolved |
| Exams, papers and assignments students could get back but did not | Not a record; 6 months after the final grade is recommended |
| Proctored exam records: tests outside the classroom and/or not given by the instructor (93-01-51760) | 2 years after the academic year |

Sources: [WWU General Records Retention Schedule](https://recmgmt.wwu.edu/general-retention-schedule),
[state schedule for WWU, v3.3](https://www.sos.wa.gov/sites/default/files/2025-06/western-washington-university-records-retention-schedule.docx).
Quizzes and exams have their own retention setting, so the last row can be met without keeping
everything else as long.
