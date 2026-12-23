"""The monitoring switches, what each depends on, and the events they produce.

This file is the single place that says what can be monitored. Nothing here can
prevent cheating; every flag is a reason for a person to look, never a verdict.
"""
from collections import OrderedDict, namedtuple

Switch = namedtuple('Switch', 'label help default needs advice student_text')

# needs: switches that must be on too. advice: reminder shown to the instructor,
# who decides alone (None = nothing to check).
CHECK_VIDEO = 'check that your university allows recording students'
CHECK_FACE = 'check that your university and local law allow face analysis of students'
CHECK_MATCH = 'check that your university and local law allow face recognition of students'

SWITCHES = OrderedDict([
    ('fullscreen', Switch(
        'Full screen', 'Ask for full screen and log when it is left.', True, (), None,
        'The exam opens in full screen. Leaving full screen is logged.')),
    ('log_focus', Switch(
        'Leaving the page', 'Log Alt-Tab, tab switches, lost focus, browser side panels and '
        'second displays.', True, (), None,
        'Switching to another tab, window or app is logged with the time and how long it lasted. '
        'Browser side panels and a second display are logged where the browser reports them. So is a browser that is '
        'controlled by software or built into another program.')),
    ('block_paste', Switch(
        'Block copy and paste', 'Block copy, paste, printing and the right-click menu; log '
        'attempts.', True, (), None,
        'Copy, paste, printing and the right-click menu are blocked, and attempts are logged.')),
    ('log_mouse', Switch(
        'Mouse movement', 'Record the pointer path. Flag it leaving the page, and answers clicked '
        'without the movement a hand makes, as AI tools do. Not caught: AI that answers with the '
        'keyboard only, or that imitates a hand. Keyboard and touch answers are counted for you.', False, (), None,
        'Your mouse or touch movement on the exam page is recorded, and answers that seem to be '
        'clicked by software are logged.')),
    ('camera', Switch(
        'Camera', 'Video only, never sound. Short clips are kept around flagged moments.',
        False, (), CHECK_VIDEO,
        'Your camera is on during the exam, without sound. Video stays on your computer except '
        'for short clips around flagged moments, which are sent to your instructor.')),
    ('screen_share', Switch(
        'Screen share', 'Require sharing the whole screen, and check that the exam is on it. A second screen is '
        'not seen. Keep short clips around flagged '
        'moments and occasional pictures.', False, (), CHECK_VIDEO,
        'You share your whole screen. A small square in the corner of the page changes colour '
        'so that the page can check it is on the shared screen. Short clips around flagged moments and occasional '
        'pictures of it are kept. Close anything private first.')),
    ('id_snapshots', Switch(
        'ID snapshots', 'Take a photo at the start and at random times, for a person to compare '
        'with the reference photo.', False, ('camera',), CHECK_VIDEO,
        'Photos are taken with your camera at the start and at random times, so that a person '
        'can check who is taking the exam.')),
    ('check_snapshots', Switch(
        'Check snapshots automatically', 'Flag snapshots that are dark or show no face or several '
        'faces. Identifies nobody.', False, ('id_snapshots',), CHECK_FACE,
        'Software checks whether those photos are dark or show no face or several faces.')),
    ('gaze', Switch(
        'Eye and head movement', 'Flag looking away from the screen, no face, or several faces. '
        'Analysed in the student\'s browser.', False, ('camera',), CHECK_FACE,
        'Software in your browser follows your eyes and head to notice looking away from the '
        'screen, an empty seat, or another person. The measurements stay on your computer; only '
        'the flags are sent.')),
    ('phone', Switch(
        'Phone in view', 'Flag a phone that the camera can see. Checked in the student\'s browser. '
        'Phones below the desk or behind the camera are not seen.', False, ('camera',), CHECK_VIDEO,
        'Software in your browser looks for a phone in the camera picture. Only the flag and a '
        'short clip are sent.')),
    ('liveness', Switch(
        'Liveness prompts', 'Ask at random times to turn the head or blink.', False, ('camera',),
        CHECK_FACE,
        'At random times you are asked to turn your head or blink. Software in your browser '
        'checks the movement.')),
    ('face_match', Switch(
        'Automatic face matching', 'Compare snapshots with the reference photo on this server.',
        False, ('id_snapshots',), CHECK_MATCH,
        'Software compares the photos with your reference photo. The comparison score is kept; '
        'the face measurements are not.')),
    ('seb', Switch(
        'Require Safe Exam Browser', 'Refuse every other browser. Needs the Config Key below.',
        False, (), None,
        'You can only take this exam in Safe Exam Browser.')),
])


def resolve(wanted):
    """Drop switches whose requirement is off."""
    result = {}
    for name, switch in SWITCHES.items():
        result[name] = bool(wanted.get(name)
                            and all(result.get(need) for need in switch.needs))
    return result


# --- events ----------------------------------------------------------------

INFO, LOW, MEDIUM, HIGH = 'info', 'low', 'medium', 'high'
SEVERITIES = (HIGH, MEDIUM, LOW, INFO)

Kind = namedtuple('Kind', 'label severity switch')

# Kinds the browser may report. switch=None: always accepted.
CLIENT_KINDS = {
    'focus_lost': Kind('Left the exam page', LOW, 'log_focus'),
    'second_display': Kind('A second display is connected', LOW, 'log_focus'),
    'side_panel': Kind('Page became narrower than the window (side panel or developer tools)',
                       MEDIUM, 'log_focus'),
    'page_modified': Kind('Something else added content to the exam page (browser extension)',
                          LOW, 'log_focus'),
    'automated_browser': Kind('The browser says it is controlled by software', HIGH, 'log_focus'),
    'embedded_browser': Kind('Exam opened inside another program, such as VS Code', MEDIUM,
                             'log_focus'),
    'fullscreen_exit': Kind('Left full screen', LOW, 'fullscreen'),
    'fullscreen_unavailable': Kind('This browser cannot do full screen', INFO, 'fullscreen'),
    'copy_blocked': Kind('Tried to copy', LOW, 'block_paste'),
    'paste_blocked': Kind('Tried to paste', MEDIUM, 'block_paste'),
    'shortcut_blocked': Kind('Used a blocked shortcut', LOW, 'block_paste'),
    'mouse_left': Kind('Pointer left the page', LOW, 'log_mouse'),
    'answer_not_by_hand': Kind('Answers clicked without the movement a hand makes', HIGH,
                               'log_mouse'),
    'answers_unjudged': Kind('Answers given with the keyboard or by touch, so hand movement could '
                             'not be checked', LOW, 'log_mouse'),
    'scripted_input': Kind('Input was made by software, not by a person', HIGH, None),
    'camera_stopped': Kind('Camera stopped', HIGH, 'camera'),
    'camera_covered': Kind('Camera is dark or covered', MEDIUM, 'camera'),
    'camera_frozen': Kind('Camera picture is not changing', HIGH, 'camera'),
    'virtual_camera': Kind('Camera looks like a software camera', MEDIUM, 'camera'),
    'screen_stopped': Kind('Screen sharing stopped', HIGH, 'screen_share'),
    'screen_elsewhere': Kind('The shared screen does not show the exam page', HIGH, 'screen_share'),
    'screen_partial': Kind('The shared picture is not a whole screen; perhaps one window', MEDIUM,
                           'screen_share'),
    'screen_unverified': Kind('Browser did not say whether the whole screen is shared', INFO,
                              'screen_share'),
    'face_missing': Kind('No face visible', MEDIUM, 'gaze'),
    'multiple_faces': Kind('More than one face visible', HIGH, 'gaze'),
    'phone_visible': Kind('Phone visible', HIGH, 'phone'),
    'looking_away': Kind('Looked away from the screen', MEDIUM, 'gaze'),
    'repeated_glances': Kind('Kept glancing in the same direction', MEDIUM, 'gaze'),
    'calibration_failed': Kind('Eyes did not follow the dot; eye tracking is less exact', MEDIUM, 'gaze'),
    'recalibrated': Kind('Eye tracking was calibrated', INFO, 'gaze'),
    'analysis_unavailable': Kind('Face analysis could not run in this browser', MEDIUM, None),
    'liveness_passed': Kind('Liveness prompt completed', INFO, 'liveness'),
    'liveness_failed': Kind('Liveness prompt not completed', MEDIUM, 'liveness'),
}

# Kinds only the server writes.
SERVER_KINDS = {
    'started': Kind('Started', INFO, None),
    'resumed': Kind('Opened the exam page again', INFO, None),
    'other_page': Kind('Exam opened in a second window or computer', MEDIUM, None),
    'answer': Kind('Changed an answer', INFO, None),
    'answer_after_absence': Kind('Answered right after coming back to the page', MEDIUM, None),
    'connection_gap': Kind('No contact with the exam page', MEDIUM, None),
    'late_answers': Kind('Answers arrived after time was up and were not counted', MEDIUM, None),
    'submitted': Kind('Submitted', INFO, None),
    'auto_submitted': Kind('Time was up; submitted automatically', INFO, None),
    'monitoring_reduced': Kind('Instructor turned off monitoring', INFO, None),
    'reopened': Kind('Reopened by the instructor', INFO, None),
    'snapshot_problem': Kind('Snapshot needs a look', MEDIUM, 'check_snapshots'),
    'face_mismatch': Kind('Snapshot does not look like the reference photo', MEDIUM,
                          'face_match'),
}
KINDS = {**CLIENT_KINDS, **SERVER_KINDS}

DIRECTIONS = ('left', 'right', 'up', 'down')


def severity_of(kind, duration_ms=None):
    """How much attention an event deserves. Longer absences matter more."""
    base = KINDS[kind].severity
    seconds = (duration_ms or 0) / 1000
    if kind == 'focus_lost':
        return HIGH if seconds >= 30 else MEDIUM if seconds >= 4 else LOW
    if kind in ('fullscreen_exit', 'mouse_left') and seconds >= 30:
        return MEDIUM
    if kind == 'looking_away' and seconds < 4:
        return LOW
    if kind in ('looking_away', 'face_missing') and seconds >= 20:
        return HIGH
    return base
