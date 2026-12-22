// What the page itself can notice. A web page cannot lock a computer; it only
// sees some of the ways out.

export class PageWatch {
  // flag(kind, detail, began) returns a function that ends the event.
  constructor(switches, flag, onFullscreen) {
    Object.assign(this, { on: switches, flag, onFullscreen, open: {}, points: [], quiet: 0 });
    this.stopper = new AbortController();
    if (switches.log_focus) { this.focus(); this.layout(); this.additions(); }
    if (switches.block_paste) this.clipboard();
    if (switches.fullscreen) this.fullscreen();
    if (switches.log_mouse) this.pointer();
    for (const type of ['click', 'change', 'input']) {
      this.listen(document, type, (e) => {
        if (!e.isTrusted && e.target.closest?.('#questions')) this.once('scripted_input', 60000);
      }, true);
    }
  }

  listen(target, type, handler, capture = false) {
    target.addEventListener(type, handler, { capture, signal: this.stopper.signal });
  }

  begin(kind, detail, began) { this.open[kind] ??= this.flag(kind, detail, began); }
  end(kind) { this.open[kind]?.(); delete this.open[kind]; }
  once(kind, gap = 0, detail = {}) {
    const key = kind + JSON.stringify(detail), now = performance.now();
    this.seen ??= {};
    if (key in this.seen && (!gap || now - this.seen[key] < gap)) return;
    this.seen[key] = now;
    this.flag(kind, detail)();
  }

  // Dialogs the exam page opens itself (e.g. the screen picker) take the focus.
  async expected(action) {
    this.quiet++;
    try { return await action(); } finally { setTimeout(() => { this.quiet--; this.check(); }, 500); }
  }

  focus() {
    const left = () => {
      const began = performance.now();
      setTimeout(() => {
        if (!this.quiet && (document.hidden || !document.hasFocus())) this.begin('focus_lost', {}, began);
      }, 250);
    };
    this.check = () => { if (!document.hidden && document.hasFocus()) this.end('focus_lost'); else left(); };
    this.listen(window, 'blur', left);
    this.listen(window, 'focus', () => this.check());
    this.listen(document, 'visibilitychange', () => this.check());
  }
  check() {}

  layout() {
    // Compared with the start and corrected for zoom.
    const share = () => innerWidth * devicePixelRatio / outerWidth;
    let usual = share(), display = [screen.width, screen.height, devicePixelRatio].join(), timer;
    this.listen(window, 'resize', () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const now = [screen.width, screen.height, devicePixelRatio].join();
        if (now !== display) { display = now; usual = share(); return; } // moved or zoomed
        if (share() < usual * 0.88) this.begin('side_panel'); else this.end('side_panel');
      }, 1500);
    });
    const displays = () => { if (screen.isExtended) this.once('second_display'); };
    displays();
    screen.addEventListener?.('change', displays, { signal: this.stopper.signal });
  }

  additions() {
    const report = (nodes) => {
      for (const node of nodes) {
        if (node.nodeType === 1 && !(node.id && ['bar', 'live', 'capture', 'prompt', 'dot'].includes(node.id))
            && !['MAIN', 'HEAD', 'BODY', 'SCRIPT', 'STYLE', 'LINK'].includes(node.tagName)) {
          this.once('page_modified', 0, { reason: '<' + node.tagName.toLowerCase() + '>' });
        }
      }
    };
    report(document.documentElement.children); report(document.body.children);
    this.observer = new MutationObserver((changes) => changes.forEach((c) => report(c.addedNodes)));
    this.observer.observe(document.documentElement, { childList: true });
    this.observer.observe(document.body, { childList: true });
  }

  clipboard() {
    const block = (kind, reason) => (e) => { e.preventDefault(); this.once(kind, 2000, { reason }); };
    this.listen(document, 'copy', block('copy_blocked', 'copy'));
    this.listen(document, 'cut', block('copy_blocked', 'cut'));
    this.listen(document, 'paste', block('paste_blocked', 'paste'));
    this.listen(document, 'drop', block('paste_blocked', 'drop'));
    this.listen(document, 'dragstart', (e) => e.preventDefault());
    this.listen(document, 'contextmenu', (e) => e.preventDefault());
    this.listen(document, 'keydown', (e) => {
      const key = e.key.length === 1 ? e.key.toLowerCase() : e.key, control = e.ctrlKey || e.metaKey;
      if (key === 'F12' || (control && ['p', 's', 'u'].includes(key))
          || (control && (e.shiftKey || e.altKey) && ['i', 'j', 'c'].includes(key))) {
        e.preventDefault();
        this.once('shortcut_blocked', 2000, { key: (control ? 'Ctrl+' : '') + (e.shiftKey ? 'Shift+' : '') + key });
      }
    });
    this.listen(document, 'keyup', (e) => {
      if (e.key === 'PrintScreen') this.once('shortcut_blocked', 2000, { key: 'PrintScreen' });
    });
  }

  fullscreen() {
    if (!document.fullscreenEnabled) { this.once('fullscreen_unavailable'); return; }
    const update = () => {
      const left = !document.fullscreenElement;
      if (left) this.begin('fullscreen_exit'); else this.end('fullscreen_exit');
      this.onFullscreen(left);
    };
    this.listen(document, 'fullscreenchange', update);
    update();
  }

  pointer() {
    let last = 0, timer;
    const add = (e, click) => {
      const now = performance.now();
      if (!click && now - last < 250) return;
      last = now;
      this.points.push([Math.round(now / 100) / 10, Math.round(1000 * e.clientX / innerWidth) / 10,
        Math.round(1000 * e.clientY / innerHeight) / 10, click ? 1 : 0]);
    };
    this.listen(document, 'pointermove', (e) => { clearTimeout(timer); this.end('mouse_left'); add(e, false); });
    this.listen(document, 'pointerdown', (e) => add(e, true));
    this.listen(document.documentElement, 'mouseleave', () => {
      const began = performance.now();
      clearTimeout(timer);
      timer = setTimeout(() => { if (document.hasFocus()) this.begin('mouse_left', {}, began); }, 5000);
    });
  }

  takePoints() { return this.points.splice(0, 400); }

  stop() {
    Object.keys(this.open).forEach((kind) => this.end(kind));
    this.stopper.abort(); this.observer?.disconnect();
  }
}
