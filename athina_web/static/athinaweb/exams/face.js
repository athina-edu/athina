// Runs MediaPipe on the camera picture, inside this page. Nothing it measures
// is sent anywhere; only the decisions from face-logic.js become events.
const { measure } = await import(`./face-logic.js${new URL(import.meta.url).search}`);

const VENDOR = new URL('./vendor', import.meta.url).href;

export class Face {
  constructor(video) { this.video = video; this.listeners = new Set(); this.pace = 200; }

  async load() {
    const { FaceLandmarker, FilesetResolver } = await import(VENDOR + '/vision_bundle.js');
    const files = await FilesetResolver.forVisionTasks(VENDOR);
    this.landmarker = await FaceLandmarker.createFromOptions(files, {
      baseOptions: { modelAssetPath: VENDOR + '/face_landmarker.task', delegate: 'CPU' },
      runningMode: 'VIDEO', numFaces: 3, outputFaceBlendshapes: true,
      outputFacialTransformationMatrixes: true });
    this.loop();
  }

  loop() {
    if (this.stopped) return;
    const t = performance.now();
    if (!document.hidden && this.video.readyState >= 2 && this.video.srcObject?.active && t > (this.last || 0)) {
      this.last = t;
      try {
        const sample = measure(this.landmarker.detectForVideo(this.video, t));
        for (const listener of [...this.listeners]) listener(t, sample);
      } catch (error) { this.stopped = true; this.onError?.(error); return; }
    }
    setTimeout(() => this.loop(), Math.max(20, this.pace - (performance.now() - t)));
  }

  listen(listener) { this.listeners.add(listener); return () => this.listeners.delete(listener); }

  // Every sample during the next `ms` milliseconds.
  async collect(ms) {
    const samples = [];
    const off = this.listen((t, s) => samples.push(s));
    await new Promise((resolve) => setTimeout(resolve, ms));
    off();
    return samples;
  }

  stop() { this.stopped = true; }
}
