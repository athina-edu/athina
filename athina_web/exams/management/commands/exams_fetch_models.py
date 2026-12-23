"""Download the face-analysis files. Only needed for the optional face features."""
import hashlib
import io
import os
import re
import tarfile

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from athina_web.exams import faces

ZOO = ('https://media.githubusercontent.com/media/opencv/opencv_zoo/'
       '48b10fa505aeb51fbd127fc60a5c660040e823b7/models/')
# Pinned on purpose: version 1.5.0 sends usage logs to Google. The exam page's
# security policy blocks that, but this version does not even try.
MEDIAPIPE = ('https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-0.10.32.tgz',
             'b362a2b56aafcce7857047c25dc8fd69612fd8e75018e264717d24290e7815c1')
# Renamed to .js because many web servers do not serve .mjs as JavaScript.
WANTED = {'package/vision_bundle.mjs': 'vision_bundle.js',
          'package/wasm/vision_wasm_internal.js': 'vision_wasm_internal.js',
          'package/wasm/vision_wasm_internal.wasm': 'vision_wasm_internal.wasm'}


class Command(BaseCommand):
    help = 'Download the models for eye movement, phones, liveness, snapshot checks and face matching.'

    def fetch(self, url, sha256):
        self.stdout.write('Downloading %s' % url)
        reply = requests.get(url, timeout=120)
        reply.raise_for_status()
        if hashlib.sha256(reply.content).hexdigest() != sha256:
            raise CommandError('Checksum mismatch, nothing was installed: %s' % url)
        return reply.content

    def write(self, folder, name, data):
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), 'wb') as handle:
            handle.write(data)

    def handle(self, *args, **options):
        browser = os.path.join(settings.BASE_DIR, faces.BROWSER_MODELS)
        with tarfile.open(fileobj=io.BytesIO(self.fetch(*MEDIAPIPE)), mode='r:gz') as archive:
            for source, name in WANTED.items():
                data = archive.extractfile(source).read()
                if re.search(rb'https?://[\w.-]*googleapis', data):
                    raise CommandError('%s contacts Google; do not use this version.' % name)
                self.write(browser, name, data)
        self.write(faces.MODELS, 'yunet.onnx', self.fetch(
            ZOO + 'face_detection_yunet/face_detection_yunet_2023mar.onnx',
            '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'))
        self.write(faces.MODELS, 'sface.onnx', self.fetch(
            ZOO + 'face_recognition_sface/face_recognition_sface_2021dec.onnx',
            '0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79'))
        self.write(browser, 'phone_detector.tflite', self.fetch(
            'https://storage.googleapis.com/mediapipe-models/object_detector/efficientdet_lite0/'
            'int8/1/efficientdet_lite0.tflite',
            '0720bf247bd76e6594ea28fa9c6f7c5242be774818997dbbeffc4da460c723bb'))
        # Last, because its presence is what says the browser part is complete.
        self.write(browser, 'face_landmarker.task', self.fetch(
            'https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/'
            'float16/1/face_landmarker.task',
            '64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff'))
        self.stdout.write(self.style.SUCCESS('Done. Run collectstatic if this site uses it.'))
