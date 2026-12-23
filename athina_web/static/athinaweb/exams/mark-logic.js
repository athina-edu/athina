// Finds the spot of a picture that changed between dark and light in a given order.

const STEADY = 14, APART = 30, PIXELS = 6; // brightness 0 to 255

// Eight steps, four light and four dark, that change four to six times: never
// a steady blink, which a text cursor could match.
export function markOrder(random = Math.random) {
  for (;;) {
    const order = Array.from({ length: 8 }, () => random() < 0.5);
    const changes = order.filter((v, i) => i && v !== order[i - 1]).length;
    if (order.filter(Boolean).length === 4 && changes >= 4 && changes <= 6) return order;
  }
}

export class MarkFinder {
  // data: RGBA pixels, always of the same size.
  add(light, data) {
    const size = data.length / 4;
    this.range ??= [0, 1].map(() => ({ low: new Uint8Array(size).fill(255), high: new Uint8Array(size) }));
    const { low, high } = this.range[Number(light)];
    for (let i = 0, p = 0; i < size; i++, p += 4) {
      const value = (data[p] * 77 + data[p + 1] * 150 + data[p + 2] * 29) >> 8;
      if (value < low[i]) low[i] = value;
      if (value > high[i]) high[i] = value;
    }
  }

  get found() {
    const [dark, light] = this.range;
    let count = 0;
    for (let i = 0; i < dark.low.length; i++) {
      if (light.low[i] - dark.high[i] >= APART && light.high[i] - light.low[i] <= STEADY && dark.high[i] - dark.low[i] <= STEADY
          && ++count >= PIXELS) return true;
    }
    return false;
  }
}
