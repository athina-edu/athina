import os
import shutil
import signal
import time
from datetime import timedelta, datetime
from secrets import randbelow

import psutil
from dateutil.tz import tzlocal

from athina.file_functions import *
from athina.tester.docker import *
from athina.users import *
from athina.users import Database, Users
from athina import recorder_gate
from athina.test_report import parse_records, derive_results

try:
    from athina.llm import generate_llm_feedback, read_student_code, parse_test_descriptions
    _HAS_LLM = True
except ImportError:
    _HAS_LLM = False

__all__ = ('Tester',)


# There is extensive forking that occurs for each student testing from the tester
# We set an async signal handling for terminating zombie processes
def _cleanup_zombie(signum, frame):
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        pass


# Set the signal for children to call the function
signal.signal(signal.SIGCHLD, _cleanup_zombie)


class Tester:
    user_data = None
    logger = None
    configuration = None
    e_learning = None
    repository = None

    def __init__(self, user_data, logger, configuration, e_learning, repository):
        self.user_data = user_data
        self.logger = logger
        self.configuration = configuration
        self.e_learning = e_learning
        self.repository = repository

    def _trim_test_output(self, out):
        if len(out) > self.configuration.max_file_size:
            # Adding the last three lines just in case (the score should be in one of these)
            lines = out.split(b"\n")[-3] + b"\n" + out.split(b"\n")[-2] + b"\n" + out.split(b"\n")[-1]
            out = out[0:self.configuration.max_file_size]  # keep only a limited amount
            out += b"\n...Rest of the text truncated as it reached max size limit...\n"
            out += lines
            return out
        else:
            return out

    def _update_user_db(self, user_object, commit_date_being_tested):
        user_object.plagiarism_to_grade = True
        user_object.last_graded = datetime.now(tzlocal()).replace(tzinfo=None).replace(microsecond=0)

        # Update commit date on record
        if self.configuration.no_repo is False:
            if commit_date_being_tested is not None:
                user_object.new_url = False
                user_object.commit_date = commit_date_being_tested
            else:
                user_object.new_url = False

        return user_object  # returning the user object

    def _save_grading_state(self, user_object, user_id):
        """Persist the fields that mark this submission as graded.

        These decide whether the next poll tests the student again, so they are
        saved on their own, before the (optional) report. If this fails there is
        nothing sensible left to do: re-raise so the failure is visible instead
        of silently regrading forever.
        """
        user_object.save()

    def _save_report(self, user_object, user_id, report, llm_guidance, max_report_size):
        """Store the report and LLM guidance, degrading gracefully on failure.

        Display data must never undo a completed grade. Reports are clipped to
        the same `max_file_size` budget the test output uses, and any write
        error is logged rather than propagated.
        """
        clipped = self._clip_report(report, max_report_size)
        try:
            user_object.last_report = clipped
            # Also when there is none: advice about an older version would mislead.
            user_object.llm_guidance = llm_guidance or ""
            user_object.save()
            return
        except Exception as e:
            self.logger.logger.error(
                "Could not store report for %s (%d chars); keeping grade only: %s"
                % (user_id, len(clipped or ""), e))

        # Retry with a short placeholder so the UI still shows something.
        try:
            user_object.last_report = (
                "Report too large to store (%d chars). The grade and per-test "
                "results are unaffected." % len(report or ""))
            user_object.save()
        except Exception as e:
            self.logger.logger.error(
                "Could not store report placeholder for %s: %s" % (user_id, e))

    @staticmethod
    def _clip_report(report, max_report_size):
        """Bound a report to `max_report_size` characters, keeping head and tail.

        `max_report_size` is the same budget used to trim test output, so a
        report can never be built that the column is not expected to hold.
        A str is returned (peewee encodes it for the blob column), which is what
        the in-memory model has always held after grading.
        """
        if not report:
            return ""
        if max_report_size and max_report_size > 0 and len(report) > max_report_size:
            half = max_report_size // 2
            omitted = len(report) - max_report_size
            report = ("%s\n... (%d chars omitted) ...\n%s"
                      % (report[:half], omitted, report[-half:]))
        return report

    def _tester_is_inactive(self, user_id):
        user_object = return_a_student(self.configuration.course_id, self.configuration.assignment_id, user_id)
        return user_object.tester_active is False or (
                user_object.tester_date + timedelta(hours=1) <= datetime.now(tzlocal()).replace(tzinfo=None))

    def _tester_lock_unlock(self, user_id, lock=True):
        user_object = return_a_student(self.configuration.course_id, self.configuration.assignment_id, user_id)
        if user_object.repository_url in {"", None}:
            Users.update(tester_active=lock,
                         tester_date=datetime.now(tzlocal()).replace(tzinfo=None)).where(
                Users.user_id == user_id,
                Users.course_id == user_object.course_id,
                Users.assignment_id == user_object.assignment_id
            ).execute()
        else:
            Users.update(tester_active=lock,
                         tester_date=datetime.now(tzlocal()).replace(tzinfo=None)).where(
                Users.repository_url == user_object.repository_url,
                Users.course_id == user_object.course_id,
                Users.assignment_id == user_object.assignment_id
            ).execute()
        return user_id

    @staticmethod
    def _get_group_user_list(user_object):
        # Check if the user that was just graded had a url (Participation assignments won't have this
        if user_object.repository_url is None:
            user_list = [(user_object.user_id, user_object)]
        else:
            # Get group members whose repository url is the same (for group assignments)
            user_list = [(current_user_object.user_id, current_user_object) for current_user_object
                         in return_all_students(user_object.course_id, user_object.assignment_id)
                         if current_user_object.repository_url == user_object.repository_url]
        return user_list

    def _check_commit_date_tested(self, user_object):
        commit_date_being_tested = self.repository.retrieve_last_commit_date(user_object.user_id)
        if commit_date_being_tested is not None:
            self.logger.logger.debug("Commit Due Date Comparison: %s < %s ?" % (
                commit_date_being_tested.strftime("%Y-%m-%d %H:%M:%S"),
                self.configuration.due_date.strftime("%Y-%m-%d %H:%M:%S")))
        else:
            self.logger.logger.debug("Commit Due Date Comparison: no commit date on repo")
            # If we cannot read a git log time then something is wrong with the repo or it is a nonrepo assignment
            commit_date_being_tested = datetime(1, 1, 1, 0, 0)
        return commit_date_being_tested

    def process_student_assignment(self, user_id, forced_testing=False):
        # Reconnect logger if missing (e.g., parallel run)
        if self.logger.logger is None:
            self.logger.create_logger()

        # Acquire DB connection if missing (e.g., parallel run)
        self.user_data = Database() if self.user_data is None else self.user_data
        user_object = return_a_student(self.configuration.course_id, self.configuration.assignment_id, user_id)

        # Wait until CPU is available (expand this to check RAM and disk IO availability)
        while psutil.cpu_percent() > 85 or psutil.virtual_memory()[2] > self.configuration.global_memory_limit:
            time.sleep(randbelow(5)/10+0.5)  # 0.5-1 sec

        self.logger.logger.info("> Checking %s - %d" % (user_object.user_fullname, user_id))
        commit_date_being_tested = self._check_commit_date_tested(user_object)
        self.logger.logger.debug("Verifying: changed_state - %r, url_date - %s" % (user_object.changed_state,
                                                                                   user_object.url_date))

        # Boolean arguments broken up into logical components to reduce the size of if statement below
        repo_mode_conditions = (user_object.changed_state and
                                user_object.url_date < self.configuration.due_date and
                                commit_date_being_tested < self.configuration.due_date and
                                user_object.same_url_flag is not True)
        no_repo_mode_conditions = (self.configuration.no_repo is True and user_object.last_graded +
                                   timedelta(hours=self.configuration.grade_update_frequency) <=
                                   datetime.now(tzlocal()).replace(tzinfo=None))

        wants_test = (user_object.force_test or repo_mode_conditions or forced_testing or
                      no_repo_mode_conditions)
        if wants_test and recorder_gate.hold(self.configuration, self.logger, self.e_learning, user_object,
                                             [member for _, member in self._get_group_user_list(user_object)],
                                             commit_date_being_tested):
            user_object_list = [user_object]
        elif wants_test:
            self.logger.logger.info(">> Testing")

            # Disable force testing just in case it was active
            # FIXME: this is also closed below. Ideally you need to close force testing for the whole user group here
            if user_object.force_test:
                user_object.force_test = False
                user_object.save()

            # Create initial "Test in progress" issue in student's GitLab repo
            initial_issue_iid = 0
            if self.configuration.output_method == "gitlab_issues" and hasattr(self.e_learning, 'create_initial_issue'):
                from athina.gitlab_issues import GitLabIssues
                if isinstance(self.e_learning, GitLabIssues):
                    student_repo_url = getattr(user_object, 'repository_url', '') or ''
                    project_path = self.e_learning._repo_url_to_project_path(student_repo_url)
                    if project_path:
                        initial_issue_iid = self.e_learning.create_initial_issue(
                            user_object.user_id, user_object, project_path)
                        if initial_issue_iid:
                            self.logger.logger.info(">>> Initial issue #%s created for %s" % (
                                initial_issue_iid, user_object.user_fullname))

            # Pre-build Docker image if a Dockerfile exists (required before docker_run)
            if os.path.isfile("%s/%s" % (self.configuration.config_dir, "Dockerfile")):
                docker_build(configuration=self.configuration, logger=self.logger)

            # Run tests
            test_grades = []
            test_reports = []
            test_results = []   # per-test rows for the override UI

            for x in range(0, len(self.configuration.test_scripts)):
                # Run individual test, add results in test_reports and test_grades.
                # The per-test collector is passed by keyword and consumed
                # defensively, so a _run_test that predates it (e.g. a test stub)
                # keeps working.
                try:
                    self._run_test(x, test_reports, test_grades, user_object,
                                   test_results=test_results)
                except TypeError:
                    self._run_test(x, test_reports, test_grades, user_object)

            # sum and scale grades from tests
            grade = round((sum(test_grades)) * self.configuration.total_points)
            test_reports.append(
                b"\nNote: Maximum possible grade is %d, the rest is graded manually by the instructor.\n" %
                self.configuration.total_points)

            user_list = self._get_group_user_list(user_object)

            user_object_list = []  # Return object for multiple user_objects (important for parallel - testing)

            # Submitting grades for as many students that share the repository url (depending on how many are permitted)
            submitted_once = False
            for current_user_id, current_user_object in user_list:
                # Generate LLM feedback first (so it can be included in the grade report/issue)
                llm_guidance = ""
                if _HAS_LLM and self.configuration.llm_enabled:
                    try:
                        student_code_dir = "%s/repodata%s/u%s" % (
                            self.configuration.config_dir, self.configuration.assignment_id,
                            current_user_id)
                        student_code = read_student_code(
                            student_code_dir,
                            max_file_bytes=getattr(
                                self.configuration, 'llm_max_student_file_bytes', None))
                        test_desc = parse_test_descriptions(self.configuration)
                        test_output = "\n".join([t.decode("utf-8", "backslashreplace") for t in test_reports])
                        guidance = generate_llm_feedback(
                            self.configuration, student_code, test_output, test_desc,
                            logger=self.logger, test_records=test_results)
                        if guidance:
                            llm_guidance = guidance
                            self.logger.logger.info(">>> LLM guidance generated for %s (%d chars)" % (
                                current_user_id, len(guidance)))
                    except Exception as e:
                        self.logger.logger.error("LLM feedback failed for %s: %s" % (current_user_id, str(e)))

                # Build this student's report from a copy of the raw test output.
                # Do NOT append to test_reports itself: several students can share one
                # repository (group assignments, or same_url_limit > 1), so mutating the
                # shared list would stack each student's feedback onto every later report.
                student_reports = list(test_reports)
                if llm_guidance:
                    student_reports.append(("\nLLM Feedback:\n%s\n\n"
                                            "Note: The LLM can make errors. Please review the feedback critically.\n"
                                            % llm_guidance).encode("utf-8"))

                # Submit grade: update existing issue or create new one (GitLab), or post to Canvas
                issue_iid = initial_issue_iid  # reuse initial issue if one was created
                if self.configuration.output_method == "gitlab_issues" and initial_issue_iid:
                    # Update the existing "Test in progress" issue with final results
                    from athina.gitlab_issues import GitLabIssues
                    if isinstance(self.e_learning, GitLabIssues):
                        student_repo_url = getattr(current_user_object, 'repository_url', '') or ''
                        project_path = self.e_learning._repo_url_to_project_path(student_repo_url)
                        student_name = getattr(current_user_object, 'user_fullname', '') or str(current_user_id)
                        title = "%s — %s" % (student_name, self.configuration.gitlab_issues_title_prefix)
                        full_report = "\n".join([t.decode("utf-8", "backslashreplace") if isinstance(t, bytes)
                                                 else str(t) for t in student_reports])
                        body = self.e_learning._build_issue_body(
                            user_id=current_user_id, student_name=student_name,
                            grade=grade, total_points=self.configuration.total_points,
                            report=full_report)
                        self.e_learning.update_issue(initial_issue_iid, title, body, project_path)
                elif self.configuration.grade_publish and\
                        ((self.configuration.group_assignment is True and submitted_once is False) or
                         self.configuration.group_assignment is False):
                    result = self.e_learning.submit_grade(user_id=current_user_id, user_values=current_user_object, grade=grade,
                                                          test_reports=student_reports)
                    if result:
                        issue_iid = result
                    submitted_once = True
                else:  # print instead
                    for text in student_reports:
                        self.logger.logger.info(text.decode("utf-8", "backslashreplace"))
                self.logger.logger.info(">>> Submitting new grade for %s: %s" % (current_user_id, grade))

                # Update the user db that grades have been submitted
                self._update_user_db(current_user_object, commit_date_being_tested)
                current_user_object.changed_state = False
                current_user_object.force_test = False
                current_user_object.last_grade = grade
                # Store raw test output only (LLM feedback is in llm_guidance, appended by web view)
                raw_reports = [t for t in student_reports if not (isinstance(t, (bytes, str)) and
                              (b'LLM Feedback:' in t if isinstance(t, bytes) else 'LLM Feedback:' in t))]
                if issue_iid:
                    current_user_object.gitlab_issue_iid = issue_iid

                # Persist in two steps, and never let the optional report take the
                # grading state down with it. `last_report`/`llm_guidance` are
                # display data; commit_date + changed_state are what stops this
                # student from being regraded on the next poll. Saving them
                # together meant a too-large report (1406) rolled back the whole
                # row and the student was re-graded every cycle, forever.
                self._save_grading_state(current_user_object, current_user_id)

                report = "\n".join([test.decode("utf-8", "backslashreplace") if isinstance(test, bytes)
                                    else str(test) for test in raw_reports])
                self._save_report(current_user_object, current_user_id, report,
                                  llm_guidance, self.configuration.max_file_size)

                # Store the per-test breakdown for the override UI. Done after the
                # grade is finalised, and outside the shared test_reports list, so
                # each student in a group keeps their own rows.
                try:
                    replace_test_results(self.configuration.course_id,
                                         self.configuration.assignment_id,
                                         current_user_id, test_results)
                except Exception as e:
                    self.logger.logger.error("Could not store per-test results for %s: %s"
                                             % (current_user_id, e))

                user_object_list.append(current_user_object)
        else:
            self.logger.logger.info(">> No changes or past due date")
            user_object.changed_state = False
            # NOTE: Do NOT clear force_test here — it should only be cleared
            # after the test actually runs (in the if branch above).
            # Clearing it here causes force_test to be consumed without testing.

            user_object.save()
            user_object_list = [user_object]  # return list of the current object

        self.logger.logger.info("Testing Completed for %d" % user_object.user_id)

        # Release the tester lock so the next cycle can detect new commits
        self._tester_lock_unlock(user_object.user_id, lock=False)

        return user_object_list  # return the list of all updated objects

    def _run_test(self, x, test_reports, test_grades, user_object, test_results=None):
        test_reports.append(("Test %d with weight %.2f" %
                             (x + 1, self.configuration.test_weights[x])).encode("utf-8"))
        test_script = self.configuration.test_scripts[x]

        # Create student and tmp dir
        time_field = "%s-%s" % (time.time(), os.getpid())
        self.configuration.athina_student_code_dir = "/tmp/athina%s" % time_field
        self.configuration.athina_test_tmp_dir = "/tmp/athina-test%s" % time_field

        # Copy student repo to tmp directory for testing (omit hidden files for security purposes, e.g., .git)
        rm_dir(self.configuration.athina_student_code_dir)
        if self.configuration.no_repo is False:
            copy_dir('%s/repodata%s/u%s' % (self.configuration.config_dir, self.configuration.assignment_id,
                                            user_object.user_id),
                     '%s' % self.configuration.athina_student_code_dir)
        else:
            # Docker tends to create mount points which result in root folders that then cannot be deleted
            # The code below solves this problem.
            # 0o755: owner rwx, group/others rx. Avoid world-writable (0o777)
            # which is flagged as a security issue (CWE-732).
            os.mkdir('%s' % self.configuration.athina_student_code_dir, mode=0o755)

        # Copy tests in tmp folder
        rm_dir(self.configuration.athina_test_tmp_dir)
        copy_dir('%s/tests' % self.configuration.config_dir, '%s' % self.configuration.athina_test_tmp_dir)

        if self.configuration.pass_extra_params is True:
            self.configuration.extra_params = [user_object.secondary_id,
                                               self.configuration.due_date.astimezone(tzlocal()).isoformat()]
        else:
            self.configuration.extra_params = [self.configuration.athina_student_code_dir,
                                               self.configuration.athina_test_tmp_dir]

        # Execute using Docker (the only supported sandboxing method)
        if os.path.isfile("%s/%s" % (self.configuration.config_dir, "Dockerfile")):
            out, err = docker_run(test_script, configuration=self.configuration, logger=self.logger)
        else:
            out, err = b"0", b"Missing Dockerfile (contact instructor)"

        # Clear temp directories
        rm_dir(self.configuration.athina_test_tmp_dir)
        rm_dir(self.configuration.athina_student_code_dir)

        # If we cannot find a number returned at the end of this list
        try:
            score = float(out.decode("utf-8", "backslashreplace").split("\n")[-2])
        except (IndexError, UnicodeDecodeError, ValueError):  # generated when errors exist in the test script
            score = None

        out = self._trim_test_output(out)
        test_reports.append(out)
        if self.repository.check_error(err) and score is None:
            test_grades.append(0.0)
            test_reports.append("Errors & Warnings:\n {0}".format(err.decode("utf-8", "backslashreplace")).
                                encode("utf-8"))
        elif score is None:
            test_grades.append(0.0)
            test_reports.append(
                """Test failed:
                This can happen if you have an infinite loop or non terminating loop,
                a missing library that the system doesn't have (contact the instructor)
                non-legible script grade due to some other unforeseen circumstance.""".encode("utf-8"))
        else:
            # scaling between 0 and 1
            test_grades.append(score / 100 * self.configuration.test_weights[x])

        if test_results is not None:
            # Per-test rows for the override UI. Two notations are supported (see
            # athina.test_report): the athina-test helper, which writes to stderr so
            # it never pollutes the compared output, and plain '#ATHINA# PASS|...'
            # markers, which a test can simply echo next to its existing output --
            # so both streams are scanned. Anything that reports nothing falls back
            # to one row for this script.
            script_name = test_script
            raw_err = err.decode("utf-8", "backslashreplace") if err else ""
            raw_out = out.decode("utf-8", "backslashreplace") if out else ""
            reported = parse_records(raw_err) + parse_records(raw_out)
            if reported:
                for item in reported:
                    item["script"] = script_name
                    # A '#ATHINA#' marker names a check in plain words, and the same
                    # name can appear in two scripts ("q1.sql" in both correctness
                    # and efficiency). Scope those keys by script so they stay
                    # unique -- the helper protocol supplies its own keys, which are
                    # already unique.
                    if item.get("scoped"):
                        item["key"] = ("%d:%s" % (x, item["key"]))[:255]
                test_results.extend(reported)
            else:
                test_results.extend(derive_results(x, script_name, score,
                                                   weight=self.configuration.test_weights[x],
                                                   detail=out.decode("utf-8", "backslashreplace")))

    def start_testing_db(self, user_ids=None):
        """Test every student that has new work, or only `user_ids` when given.

        `user_ids` is how a webhook-triggered run is scoped: only those students'
        repositories are pulled and tested, so a push never turns into a pass over
        the whole course. On a targeted run a student whose tester lock is still
        held by another process is skipped rather than overridden — the whole point
        is to never run two jobs for the same student.
        """
        targeted = user_ids is not None
        wanted = set(user_ids or ())
        if targeted:
            self.logger.logger.info("Pre-fetching repository for %d targeted student(s)" % len(wanted))
        else:
            self.logger.logger.info("Pre-fetching all user repositories")
        # Pre-fetching is important for group assignments where grade is submitted to multiple members and all
        # user dbs need to be updated later on
        reverse_repository_index = dict()

        for user in return_all_students(self.configuration.course_id, self.configuration.assignment_id):
            if targeted and user.user_id not in wanted:
                continue
            if self.configuration.no_repo is not True:
                if user.repository_url is not None:
                    # Always pull the student repo to detect new commits — even if tester is active.
                    # The tester lock only prevents re-running tests, not fetching updates.
                    if user.force_test:
                        # Force test overrides any active tester lock — terminate stale lock and proceed.
                        # A targeted (webhook) run never overrides: a live lock means a job is already
                        # grading this student, and a duplicate run is exactly what we must avoid.
                        if not self._tester_is_inactive(user.user_id):
                            if targeted:
                                self.logger.logger.info(
                                    "A test is already running for %s — skipping the triggered run." %
                                    user.user_fullname)
                                continue
                            self.logger.logger.info("Force test requested — overriding active tester lock for %s" %
                                                    user.user_fullname)
                            self._tester_lock_unlock(user.user_id, lock=False)
                    self.repository.check_repository_changes(user.user_id)

                    # Re-read the updated state after check_repository_changes
                    updated_user = return_a_student(self.configuration.course_id,
                                                    self.configuration.assignment_id, user.user_id)
                    has_new_commit = updated_user.changed_state is True

                    # Queue for processing if: force_test, tester inactive, OR new commit detected
                    if user.force_test or self._tester_is_inactive(user.user_id) or has_new_commit:
                        # Release stale tester lock if a new commit was detected
                        if has_new_commit and not self._tester_is_inactive(user.user_id):
                            if targeted:
                                self.logger.logger.info(
                                    "A test is already running for %s — skipping the triggered run." %
                                    user.user_fullname)
                                continue
                            # Full pass: a test for this student is already in flight.
                            # Do NOT override its lock and do NOT drop the newer
                            # commit -- leave the student out of this pass. The
                            # periodic pass (and the in-flight job) will pick the new
                            # commit up when that run finishes, because the stored
                            # commit_date only advances to what was actually tested.
                            self.logger.logger.info(
                                "A test is already running for %s — leaving this newer commit to the "
                                "next pass." % user.user_fullname)
                            continue
                        reverse_repository_index[user.repository_url] = user.user_id
                    else:
                        self.logger.logger.warning("Tester active for user %s - %s - %s" %
                                                   (user.user_id, user.user_fullname, user.tester_date))
                else:
                    self.logger.logger.debug("User %s has not repository url." % user.user_fullname)
            else:
                # When no repo is involved it is 1 to 1 testing (individual assignment)
                reverse_repository_index[user.user_id] = user.user_id

        processing_list = [[user.user_id, user] for user in
                           return_all_students(self.configuration.course_id, self.configuration.assignment_id)
                           if user.user_id in reverse_repository_index.values()]
        del reverse_repository_index

        # Pre-build the Docker container (always required for test sandboxing)
        # Build if something has changed (i.e., new commit)
        docker_build(configuration=self.configuration, logger=self.logger)

        user_ids = [key for key, value in processing_list]
        self._spawn_worker(user_ids)

    def _spawn_worker(self, user_ids):
        # Lock all userids. Mark all users that use the same repository (i.e., groups) as being actively tested
        self.logger.logger.debug("Processing the following users: %s" % user_ids)

        # Separate force_test users (always processed) from normal users (only if tester inactive)
        force_test_ids = set()
        for uid in user_ids:
            student = return_a_student(self.configuration.course_id, self.configuration.assignment_id, uid)
            if student.force_test:
                force_test_ids.add(uid)

        user_ids = [self._tester_lock_unlock(student_id, lock=True) for student_id in user_ids
                    if student_id in force_test_ids or self._tester_is_inactive(student_id)]
        self.logger.logger.debug("The following users do not have active testers: %s" % user_ids)

        # For parallel/threaded runs database objects have to be dropped. Same for logger
        del self.user_data
        self.logger.delete_logger()

        # fork(). Loop through each student in list and fork (main routine continues)
        child_pids = []
        for student_id in user_ids:
            new_pid = os.fork()
            if new_pid == 0:
                # Child becomes operational
                self.process_student_assignment(student_id)
                self._tester_lock_unlock(student_id, lock=False)  # Release the lock for user
                del self.user_data  # Delete in child process the db connection
                os._exit(0)  # Terminating the child (pytest compatible)
            else:
                child_pids.append(new_pid)

        # Reap all forked children so no orphaned processes remain holding the
        # database connection/lock. Without this, children left running after a
        # test finishes can deadlock subsequent tests (e.g., SQLite "database is
        # locked") or cause pytest-timeout failures.
        for pid in child_pids:
            try:
                os.waitpid(pid, 0)
            except (ChildProcessError, OSError):
                pass

        self.logger.create_logger()
        self.user_data = Database()
