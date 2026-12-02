const byId = (id) => document.getElementById(id);
const status = byId('desktop-status');
const error = byId('desktop-error');
const screen = byId('desktop-screen');
let rfb = null;
let generation = 0;
let connected = false;
let connectionTimer = null;
const pressedKeys = new Map();
let clipboardTimer = null;
let clipboardSequence = 0;
let automaticCopyUntil = 0;
let copyingLocally = false;
let resizeTimer = null;
let resizeRequest = null;
let resizePending = false;
let resizeAgain = false;
let resizeEnabled = true;
let lastResize = '';

function queueDesktopResize(force = false) {
  if (force) lastResize = '';
  clearTimeout(resizeTimer);
  if (connected && resizeEnabled) resizeTimer = setTimeout(resizeDesktop, 200);
}

async function resizeDesktop() {
  // A background viewer must not continually resize another active viewer's
  // shared desktop when it receives a framebuffer size change.
  if (!connected || !resizeEnabled || document.hidden || !document.hasFocus()) return;
  const width = Math.floor(screen.clientWidth);
  const height = Math.floor(screen.clientHeight);
  if (width < 160 || height < 120) return;
  const key = `${width}x${height}`;
  if (key === lastResize) return;
  if (resizePending) {
    resizeAgain = true;
    return;
  }
  const attempt = generation;
  resizePending = true;
  const controller = new AbortController();
  resizeRequest = controller;
  try {
    const response = await fetch(`/profiles/${encodeURIComponent(document.body.dataset.profileName)}/desktop/resize`, {
      method: 'POST', body: new URLSearchParams({width, height}),
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(7000)]),
    });
    if (attempt !== generation || !connected) return;
    if (!response.ok) {
      if (response.status === 429) {
        resizeAgain = true;
        return;
      }
      throw new Error('resize unavailable');
    }
    const size = await response.json();
    if (attempt !== generation || !connected) return;
    lastResize = key;
    byId('desktop-size-status').textContent = '自适应分辨率';
    byId('desktop-size-status').title = `${size.width} × ${size.height}`;
  } catch (failure) {
    if (attempt !== generation || !connected || controller.signal.aborted) return;
    resizeEnabled = false;
    byId('desktop-size-status').textContent = '自适应暂不可用，重新连接可重试（当前为等比显示）';
  } finally {
    if (resizeRequest === controller) resizeRequest = null;
    resizePending = false;
    if (resizeAgain) {
      resizeAgain = false;
      queueDesktopResize();
    }
  }
}

new ResizeObserver(() => queueDesktopResize()).observe(screen);
window.addEventListener('focus', () => queueDesktopResize(true));
screen.addEventListener('pointerdown', () => queueDesktopResize(true), true);

function showClipboard(message) {
  byId('desktop-copy-panel').hidden = false;
  byId('desktop-copy-toggle').setAttribute('aria-expanded', 'true');
  byId('desktop-copy-status').textContent = message;
}

function legacyCopy(text) {
  // The LAN HTTP viewer cannot rely on the secure Clipboard API. Keep the
  // user-initiated copy fallback synchronous and restore canvas/tool focus.
  const active = document.activeElement;
  const field = document.createElement('textarea');
  field.value = text;
  field.readOnly = true;
  field.style.position = 'fixed';
  field.style.left = '-10000px';
  document.body.appendChild(field);
  let copied = false;
  copyingLocally = true;
  try {
    field.focus({preventScroll: true});
    field.select();
    copied = document.execCommand('copy');
  } catch (failure) {
    copied = false;
  } finally {
    field.remove();
    active?.focus({preventScroll: true});
    copyingLocally = false;
  }
  return copied;
}

async function copyToLocal() {
  const text = byId('desktop-copy-text').value;
  if (!text) return;
  let copied = false;
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (failure) {
      // Browser permission denial still permits the user-initiated fallback.
    }
  }
  if (!copied) copied = legacyCopy(text);
  if (copied) {
    byId('desktop-copy-status').textContent = '已复制到本机，可在本机粘贴。';
    status.textContent = '文字已复制到本机 · 可继续操作浏览器';
  } else {
    showClipboard('文字已选中，请按 ⌘C / Ctrl+C 复制，再到本机粘贴。');
    byId('desktop-copy-text').focus();
    byId('desktop-copy-text').select();
  }
}

async function readRemoteClipboard(copy = false, reveal = false) {
  if (!connected || !rfb) return;
  const current = rfb;
  const sequence = ++clipboardSequence;
  if (reveal) showClipboard('正在获取远程剪贴板…');
  try {
    const response = await fetch(`/profiles/${encodeURIComponent(document.body.dataset.profileName)}/desktop/clipboard`, {
      cache: 'no-store', signal: AbortSignal.timeout(5000),
    });
    const data = await response.json();
    if (!connected || current !== rfb || sequence !== clipboardSequence) return;
    if (!response.ok) throw new Error(data.detail || '获取失败，请重新获取。');
    if (typeof data.text !== 'string') throw new Error('获取失败，请重新获取。');
    byId('desktop-copy-text').value = data.text;
    byId('desktop-copy-send').disabled = !data.text;
    byId('desktop-copy-status').textContent = data.text
      ? '已获取远程复制文字，可复制到本机。' : '远程剪贴板为空，请先在实例中复制文字。';
    if (copy && data.text) await copyToLocal();
  } catch (failure) {
    if (!connected || current !== rfb || sequence !== clipboardSequence) return;
    byId('desktop-copy-text').value = '';
    byId('desktop-copy-send').disabled = true;
    if (reveal || copy) showClipboard(failure.name === 'TimeoutError'
      ? '获取剪贴板超时，请重新获取。' : (failure.message || '获取失败，请重新获取。'));
  }
}

function queueClipboardRead() {
  clearTimeout(clipboardTimer);
  clipboardTimer = setTimeout(() => readRemoteClipboard(Date.now() < automaticCopyUntil), 150);
}

function remoteCopyShortcut(code) {
  releasePressedKeys();
  rfb.sendKey(0xffe3, 'ControlLeft', true);
  rfb.sendKey(code === 'KeyC' ? 0x0063 : 0x0078, code, true);
  rfb.sendKey(code === 'KeyC' ? 0x0063 : 0x0078, code, false);
  rfb.sendKey(0xffe3, 'ControlLeft', false);
}

function releasePressedKeys() {
  // noVNC listens for keyup on its canvas. Moving focus to our toolbar
  // otherwise leaves the remote keys down when they are released elsewhere.
  const pending = [...pressedKeys];
  pressedKeys.clear();
  for (const [code, canvas] of pending) {
    canvas.dispatchEvent(new KeyboardEvent('keyup', {code, bubbles: true, cancelable: true}));
  }
}

screen.addEventListener('keydown', (event) => {
  if (connected && event.target.tagName === 'CANVAS'
      && ['KeyC', 'KeyX'].includes(event.code) && !event.altKey && !event.shiftKey) {
    if (event.metaKey && !event.ctrlKey && /Mac|iPhone|iPad/i.test(navigator.platform)) {
      // noVNC maps macOS Command to remote Alt; copy/cut need Linux Ctrl.
      event.preventDefault();
      event.stopImmediatePropagation();
      remoteCopyShortcut(event.code);
      automaticCopyUntil = Date.now() + 5000;
      queueClipboardRead();
      return;
    }
    if (event.ctrlKey && !event.metaKey) {
      automaticCopyUntil = Date.now() + 5000;
      queueClipboardRead();
    }
  }
  if (connected && event.target.tagName === 'CANVAS' && event.code
      && event.code !== 'Unidentified' && !event.code.endsWith('Lock')) {
    pressedKeys.set(event.code, event.target);
  }
}, true);
screen.addEventListener('keyup', (event) => pressedKeys.delete(event.code), true);
screen.addEventListener('focusout', (event) => {
  if (event.target.tagName === 'CANVAS' && !copyingLocally) releasePressedKeys();
});
window.addEventListener('blur', releasePressedKeys);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) releasePressedKeys();
  else queueDesktopResize(true);
});

function showError(message) {
  status.textContent = '未连接';
  error.textContent = message;
  error.hidden = false;
  connected = false;
  byId('desktop-paste-send').disabled = true;
  byId('desktop-copy-toggle').disabled = true;
  byId('desktop-copy-refresh').disabled = true;
  byId('desktop-copy-send').disabled = true;
  clearTimeout(clipboardTimer);
  clearTimeout(resizeTimer);
  resizeRequest?.abort();
  ++clipboardSequence;
}

async function connect() {
  if (document.body.dataset.desktopReady !== 'true') {
    status.textContent = '无法打开浏览器';
    byId('desktop-reconnect').disabled = true;
    return;
  }
  releasePressedKeys();
  clearTimeout(resizeTimer);
  resizeRequest?.abort();
  resizeEnabled = true;
  lastResize = '';
  byId('desktop-size-status').textContent = '自适应分辨率';
  clearTimeout(clipboardTimer);
  ++clipboardSequence;
  automaticCopyUntil = 0;
  byId('desktop-copy-text').value = '';
  byId('desktop-copy-send').disabled = true;
  byId('desktop-copy-toggle').disabled = true;
  byId('desktop-copy-refresh').disabled = true;
  const attempt = ++generation;
  let failureMessage = '';
  clearTimeout(connectionTimer);
  if (rfb) rfb.disconnect();
  rfb = null;
  connected = false;
  byId('desktop-paste-send').disabled = true;
  error.hidden = true;
  status.textContent = '正在连接浏览器…';
  connectionTimer = setTimeout(() => {
    if (attempt !== generation || connected) return;
    failureMessage = '连接超时，请检查网络后重新连接。若仍失败，请检查服务器桌面服务。';
    showError(failureMessage);
    rfb?.disconnect();
  }, 15000);
  try {
    const { default: RFB } = await import('/desktop-assets/core/rfb.js');
    if (attempt !== generation) return;
    const url = new URL(`/profiles/${encodeURIComponent(document.body.dataset.profileName)}/desktop/socket`, location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    rfb = new RFB(screen, url.href);
    rfb.scaleViewport = true;
    // x11vnc does not offer SetDesktopSize; the resize endpoint updates the
    // private Xvfb output and noVNC receives the resulting framebuffer size.
    rfb.resizeSession = false;
    rfb.showDotCursor = true;
    rfb.addEventListener('connect', () => {
      if (attempt !== generation) return;
      clearTimeout(connectionTimer);
      connected = true;
      // A dropped older connection may have left modifiers held on the
      // shared X server. Release keysyms directly, without platform scancodes.
      // Lock keys are deliberately excluded to preserve CapsLock/NumLock.
      for (const keysym of [0xffe1, 0xffe2, 0xffe3, 0xffe4, 0xffe7, 0xffe8,
                           0xffe9, 0xffea, 0xffeb, 0xffec, 0xff7e, 0xfe03]) {
        rfb.sendKey(keysym, '', false);
      }
      status.textContent = '已连接 · 可直接操作浏览器';
      error.hidden = true;
      byId('desktop-paste-send').disabled = false;
      byId('desktop-copy-toggle').disabled = false;
      byId('desktop-copy-refresh').disabled = false;
      rfb.focus();
      queueDesktopResize(true);
    });
    rfb.addEventListener('clipboard', () => {
      if (attempt === generation && connected) queueClipboardRead();
    });
    rfb.addEventListener('disconnect', () => {
      if (attempt !== generation) return;
      clearTimeout(connectionTimer);
      showError(failureMessage || '远程连接已断开。浏览器会继续运行，点击“重新连接”即可重试。');
    });
    rfb.addEventListener('credentialsrequired', () => {
      if (attempt !== generation) return;
      failureMessage = '桌面服务的认证配置与管理页面不一致，请检查服务器桌面服务配置。';
      showError(failureMessage);
      rfb.disconnect();
    });
    rfb.addEventListener('securityfailure', () => {
      if (attempt !== generation) return;
      failureMessage = '无法连接桌面服务，请检查服务器桌面服务配置后重新连接。';
      showError(failureMessage);
    });
  } catch (failure) {
    if (attempt !== generation) return;
    clearTimeout(connectionTimer);
    showError('远程操作组件加载失败，请刷新页面后重试。');
  }
}

byId('desktop-reconnect').addEventListener('click', connect);
byId('desktop-copy-toggle').addEventListener('click', () => readRemoteClipboard(true, true));
byId('desktop-copy-refresh').addEventListener('click', () => readRemoteClipboard(false, true));
byId('desktop-copy-send').addEventListener('click', copyToLocal);
byId('desktop-copy-close').addEventListener('click', () => {
  byId('desktop-copy-panel').hidden = true;
  byId('desktop-copy-toggle').setAttribute('aria-expanded', 'false');
  rfb?.focus();
});
byId('desktop-fullscreen').addEventListener('click', async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await screen.requestFullscreen();
    rfb?.focus();
  } catch (failure) {
    error.textContent = '当前浏览器无法进入全屏，请直接使用页面中的远程桌面。';
    error.hidden = false;
  }
});
byId('desktop-paste-toggle').addEventListener('click', () => {
  const panel = byId('desktop-paste-panel');
  panel.hidden = !panel.hidden;
  byId('desktop-paste-toggle').setAttribute('aria-expanded', String(!panel.hidden));
  if (!panel.hidden) byId('desktop-paste-text').focus();
});
byId('desktop-paste-send').addEventListener('click', async () => {
  const text = byId('desktop-paste-text').value;
  if (!connected || !rfb || !text) return;
  const current = rfb;
  byId('desktop-paste-send').disabled = true;
  try {
    const response = await fetch(`/profiles/${encodeURIComponent(document.body.dataset.profileName)}/desktop/clipboard`, {
      method: 'POST', body: new URLSearchParams({text}), signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error('clipboard unavailable');
    if (!connected || rfb !== current) return;
    current.focus();
    current.sendKey(0xffe3, 'ControlLeft', true);
    current.sendKey(0x0076, 'KeyV', true);
    current.sendKey(0x0076, 'KeyV', false);
    current.sendKey(0xffe3, 'ControlLeft', false);
    error.hidden = true;
    status.textContent = '文字已发送 · 可继续操作';
    byId('desktop-paste-text').value = '';
  } catch (failure) {
    error.textContent = '文字发送失败。请确认实例仍在运行，重新点击浏览器输入位置后重试。';
    error.hidden = false;
  } finally {
    byId('desktop-paste-send').disabled = !connected;
  }
});
window.addEventListener('pagehide', () => {
  releasePressedKeys();
  connected = false;
  ++generation;
  clearTimeout(connectionTimer);
  clearTimeout(clipboardTimer);
  clearTimeout(resizeTimer);
  resizeRequest?.abort();
  ++clipboardSequence;
  rfb?.disconnect();
});
window.addEventListener('pageshow', (event) => {
  if (event.persisted) connect();
});
connect();
