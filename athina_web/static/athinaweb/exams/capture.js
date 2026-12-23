// Camera and screen: short clips around flagged moments, still pictures, and
// checks that the camera is really working. Everything else is dropped here.

const { MarkFinder, markOrder } = await import(`./mark-logic.js${new URL(import.meta.url).search}`);

const SEGMENT = 10000;
const VIRTUAL = /\b(obs|virtual|manycam|snap camera|xsplit|droidcam|splitcam|mmhmm|v4l2loopback|dummy)\b/i;

const TYPES = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm', 'video/mp4'];

// Records one stream in separate 10 s files. A file is only handed over when
// something was flagged during it (or just before or after it).
export class Clips {
  constructor(stream, kind, bitrate, deliver) {
    Object.assign(this, { stream, kind, bitrate, deliver, previous: null, wanted: null, next: null });
    this.type = window.MediaRecorder && TYPES.find((t) => MediaRecorder.isTypeSupported(t));
    this.running = Boolean(this.type);
    if (this.running) this.segment();
  }

  segment() {
    let recorder;
    try {
      recorder = new MediaRecorder(this.stream, { mimeType: this.type, videoBitsPerSecond: this.bitrate });
      const parts = [];
      recorder.ondataavailable = (e) => { if (e.data.size) parts.push(e.data); };
      recorder.onstop = () => this.finished(new Blob(parts, { type: this.type.split(';')[0] }));
      recorder.start();
    } catch { this.running = false; return; } // the stream has ended
    this.recorder = recorder;
    this.began = performance.now();
    this.wanted = this.next; this.next = null;
    this.timer = setTimeout(() => recorder.state !== 'inactive' && recorder.stop(), SEGMENT);
  }

  finished(blob) {
    clearTimeout(this.timer);
    if (this.wanted) this.deliver(this.kind, blob, this.wanted);
    this.previous = this.wanted ? null : blob;
    this.wanted = null;
    if (this.running && this.stream.active) this.segment();
    this.ended?.();
  }

  keep(uid) {
    if (!this.running) return;
    const age = performance.now() - this.began;
    if (age < 4000 && this.previous) { this.deliver(this.kind, this.previous, uid); this.previous = null; }
    this.wanted ??= uid;
    if (age > SEGMENT - 3000) this.next ??= uid;
  }

  // Resolves once the last file has been handed over.
  stop() {
    this.running = false;
    if (!this.recorder || this.recorder.state === 'inactive') return Promise.resolve();
    return new Promise((resolve) => { this.ended = resolve; this.recorder.stop(); });
  }
}

function picture(video, longest) {
  const scale = Math.min(1, longest / Math.max(video.videoWidth, video.videoHeight));
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(video.videoWidth * scale); canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.85));
}

async function play(video, stream) {
  video.srcObject = stream;
  await video.play();
  if (!video.videoWidth) await new Promise((r) => video.addEventListener('loadeddata', r, { once: true }));
}

// Windows, and Firefox there in particular, can refuse a camera that was let go
// a moment ago, or one that dislikes the wanted size. Try again, asking for less.
async function openCamera() {
  const wanted = { width: { ideal: 640 }, height: { ideal: 480 }, frameRate: { ideal: 15 }, facingMode: 'user' };
  for (const video of [wanted, wanted, true]) {
    try { return await navigator.mediaDevices.getUserMedia({ audio: false, video }); } catch (error) {
      if (video === true || !['NotReadableError', 'AbortError', 'OverconstrainedError'].includes(error.name)) throw error;
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

export class Camera {
  constructor(video) { this.video = video; this.live = false; }

  async start({ onStop, onIssue }) {
    this.stop(); // never hold a second copy
    this.stream = await openCamera();
    const track = this.stream.getVideoTracks()[0];
    this.label = track.label;
    await play(this.video, this.stream);
    this.live = true;
    track.addEventListener('ended', () => { this.live = false; clearInterval(this.health); onStop(); });
    if (VIRTUAL.test(track.label)) onIssue('virtual_camera', true, { reason: track.label.slice(0, 80) });
    this.watchPicture(onIssue);
  }

  // A real sensor always has noise, so an identical picture means a still image
  // or a frozen feed. Hidden pages may not get new frames, so they are skipped.
  watchPicture(onIssue) {
    const canvas = document.createElement('canvas'); canvas.width = 32; canvas.height = 24;
    const context = canvas.getContext('2d', { willReadFrequently: true });
    let before = null, same = 0, dark = 0;
    this.health = setInterval(() => {
      if (document.hidden || !this.live) { before = null; same = dark = 0; return; }
      context.drawImage(this.video, 0, 0, 32, 24);
      const now = context.getImageData(0, 0, 32, 24).data;
      let light = 0, equal = Boolean(before);
      for (let i = 0; i < now.length; i++) {
        if (i % 4 !== 3) light += now[i];
        if (equal && now[i] !== before[i]) equal = false;
      }
      light /= 32 * 24 * 3;
      const wasSame = same >= 5, wasDark = dark >= 3;
      same = equal ? same + 1 : 0; dark = light < 12 ? dark + 1 : 0; before = now;
      // A covered lens can also be perfectly still; report that once, as dark.
      if ((same >= 5 && !dark) !== wasSame) onIssue('camera_frozen', same >= 5 && !dark, {}, 10000);
      if ((dark >= 3) !== wasDark) onIssue('camera_covered', dark >= 3, {}, 6000);
    }, 2000);
  }

  snapshot() { return picture(this.video, 800); }

  stop() { clearInterval(this.health); this.live = false; this.stream?.getTracks().forEach((t) => t.stop()); }
}

export class Screen {
  constructor() { this.video = document.createElement('video'); this.video.muted = true; this.live = false; }

  static get supported() { return Boolean(navigator.mediaDevices?.getDisplayMedia); }

  // Returns 'monitor', or 'unknown' when the browser does not say what is shared.
  async start({ onStop }) {
    const stream = await navigator.mediaDevices.getDisplayMedia({ audio: false,
      video: { displaySurface: 'monitor', frameRate: 5 },
      monitorTypeSurfaces: 'include', surfaceSwitching: 'exclude', selfBrowserSurface: 'exclude' });
    const track = stream.getVideoTracks()[0];
    const surface = track.getSettings().displaySurface;
    if (surface && surface !== 'monitor') {
      track.stop();
      throw new Error('Choose “Entire screen”, not a window or a tab.');
    }
    this.stream = stream;
    await play(this.video, stream);
    this.live = true;
    track.addEventListener('ended', () => { this.live = false; onStop(); });
    return surface || 'unknown';
  }

  // Firefox does not say what is shared. A picture shaped unlike the screen is a single window.
  get partial() {
    const across = this.video.videoWidth / (screen.width * devicePixelRatio), down = this.video.videoHeight / (screen.height * devicePixelRatio);
    return Math.min(across, down) < 0.985 && Math.abs(across / down - 1) > 0.015;
  }

  // Is this page on the shared screen? The mark changes colour in a random order,
  // and some spot of the shared picture must do the same. Slower the second time,
  // for slow computers. null: cannot tell, because clear() stopped being true.
  async shows(mark, clear = () => true) {
    for (const pace of [450, 900]) {
      const finder = new MarkFinder(), scale = Math.min(1, 1280 / this.video.videoWidth);
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(this.video.videoWidth * scale); canvas.height = Math.round(this.video.videoHeight * scale);
      const context = canvas.getContext('2d', { willReadFrequently: true });
      try {
        for (const light of markOrder()) {
          mark.classList.toggle('light', light);
          await new Promise((resolve) => setTimeout(resolve, pace));
          if (!this.live || !clear()) return null;
          context.drawImage(this.video, 0, 0, canvas.width, canvas.height);
          finder.add(light, context.getImageData(0, 0, canvas.width, canvas.height).data);
        }
      } finally { mark.classList.remove('light'); }
      if (finder.found) return true;
    }
    return false;
  }

  snapshot() { return picture(this.video, 1600); }

  stop() { this.live = false; this.stream?.getTracks().forEach((t) => t.stop()); }
}
