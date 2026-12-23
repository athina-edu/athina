// Looks for a phone in the camera picture, inside this page. The pictures are
// not sent anywhere for this; only the decision becomes an event.
const VENDOR = new URL('./vendor', import.meta.url).href;
// Whole picture, then closer looks: a phone is often small. [x, y, width, height]
const VIEWS = [[0, 0, 1, 1], [0, 0.3, 0.6, 0.7], [0.4, 0.3, 0.6, 0.7]];

export class PhoneFinder {
  constructor(video, onLook) { this.video = video; this.onLook = onLook; this.turn = 0; }

  async load() {
    const { ObjectDetector, FilesetResolver } = await import(VENDOR + '/vision_bundle.js');
    this.detector = await ObjectDetector.createFromOptions(await FilesetResolver.forVisionTasks(VENDOR), {
      baseOptions: { modelAssetPath: VENDOR + '/phone_detector.tflite', delegate: 'CPU' },
      runningMode: 'IMAGE', scoreThreshold: 0.3, categoryAllowlist: ['cell phone'] });
    this.canvas = document.createElement('canvas');
    this.look(); // fails here, not during the exam, if it cannot work
    this.loop();
  }

  look() {
    const [x, y, w, h] = VIEWS[this.turn++ % VIEWS.length], { videoWidth: W, videoHeight: H } = this.video;
    this.canvas.width = W * w; this.canvas.height = H * h;
    this.canvas.getContext('2d').drawImage(this.video, -W * x, -H * y);
    return Math.max(0, ...this.detector.detect(this.canvas).detections.map((d) => d.categories[0].score));
  }

  loop() {
    if (this.stopped) return;
    if (!this.paused && !document.hidden && this.video.readyState >= 2 && this.video.srcObject?.active) {
      try { const t = performance.now(); this.onLook(t, this.look()); } catch (error) { this.stopped = true; this.onError?.(error); return; }
    }
    setTimeout(() => this.loop(), 700);
  }

  stop() { this.stopped = true; }
}
