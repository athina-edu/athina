"""Optional face checks on snapshots, run on this server with OpenCV.

``inspect`` only counts faces. ``compare`` checks a snapshot against the
reference photo; the face measurements exist in memory only and are discarded.
"""
import functools
import os
import threading

from django.conf import settings

MODELS = os.path.join(os.path.dirname(__file__), 'face_models')
DETECTOR = os.path.join(MODELS, 'yunet.onnx')
RECOGNISER = os.path.join(MODELS, 'sface.onnx')
BROWSER_MODELS = os.path.join('athina_web', 'static', 'athinaweb', 'exams', 'vendor')

# OpenCV's published cosine threshold for this model. A lower score means the
# faces look different, which bad light or a changed appearance can also cause.
SAME_PERSON = 0.363
DARK = 35  # mean brightness, 0-255
_lock = threading.Lock()  # OpenCV network objects are not thread-safe


def available(matching=False):
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return os.path.exists(DETECTOR) and (not matching or os.path.exists(RECOGNISER))


def phone_available():
    return os.path.exists(os.path.join(settings.BASE_DIR, BROWSER_MODELS, 'phone_detector.tflite'))


def browser_available():
    return os.path.exists(os.path.join(settings.BASE_DIR, BROWSER_MODELS, 'face_landmarker.task'))


@functools.lru_cache(maxsize=1)
def _detector():
    import cv2
    return cv2.FaceDetectorYN.create(DETECTOR, '', (320, 320), 0.7)


@functools.lru_cache(maxsize=1)
def _recogniser():
    import cv2
    return cv2.FaceRecognizerSF.create(RECOGNISER, '')


def _decode(data):
    import cv2
    import numpy
    image = cv2.imdecode(numpy.frombuffer(data, numpy.uint8), cv2.IMREAD_COLOR)
    scale = 640 / max(image.shape[:2])
    return cv2.resize(image, None, fx=scale, fy=scale) if scale < 1 else image


def _faces(image):
    detector = _detector()
    detector.setInputSize((image.shape[1], image.shape[0]))
    found = detector.detect(image)[1]
    return [] if found is None else sorted(found, key=lambda f: -f[2] * f[3])


def inspect(data):
    """{'faces': n, 'problem': text or ''}"""
    with _lock:
        image = _decode(data)
        count, light = len(_faces(image)), float(image.mean())
    problem = ('too dark' if light < DARK else 'no face found' if count == 0
               else '%d faces found' % count if count > 1 else '')
    return {'faces': count, 'problem': problem}


def compare(reference, snapshot):
    """Similarity from -1 to 1, or None when either picture has no clear face."""
    with _lock:
        prints = []
        for data in (reference, snapshot):
            image = _decode(data)
            faces = _faces(image)
            if not faces:
                return None
            prints.append(_recogniser().feature(
                _recogniser().alignCrop(image, faces[0])).copy())
        import cv2
        return round(float(_recogniser().match(prints[0], prints[1],
                                               cv2.FaceRecognizerSF_FR_COSINE)), 3)
