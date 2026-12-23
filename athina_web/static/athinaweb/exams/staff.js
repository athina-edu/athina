// Pointer replay. No inline scripts are allowed on these pages.
const source = document.getElementById('trace');
if (source) {
  // Each page load starts its clock at zero, so time going backwards means a new one.
  const points = JSON.parse(source.textContent), canvas = document.getElementById('pointer');
  const slider = document.getElementById('pointer-time'), pen = canvas.getContext('2d');
  let offset = 0;
  points.forEach((p, i) => { if (i && p[0] + offset < points[i - 1][0]) offset = points[i - 1][0] - p[0] + 5; p[0] += offset; });
  const start = points[0][0], length = Math.max(1, points[points.length - 1][0] - start);
  const draw = () => {
    const until = start + length * slider.value / 1000, w = canvas.width / 100, h = canvas.height / 100;
    const shown = points.filter((p) => p[0] <= until);
    pen.clearRect(0, 0, canvas.width, canvas.height);
    pen.strokeStyle = '#0b5394'; pen.beginPath();
    shown.forEach((p, i) => { if (i && p[0] - shown[i - 1][0] < 2) pen.lineTo(p[1] * w, p[2] * h); else pen.moveTo(p[1] * w, p[2] * h); });
    pen.stroke();
    pen.strokeStyle = '#a71d2a';
    shown.filter((p) => p[3]).forEach((p) => { pen.beginPath(); pen.arc(p[1] * w, p[2] * h, 6, 0, 7); pen.stroke(); });
    const s = Math.round(until - start);
    document.getElementById('pointer-clock').textContent = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  };
  slider.addEventListener('input', draw); draw();
}
