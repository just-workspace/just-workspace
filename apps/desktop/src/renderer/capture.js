/*
 * 캡처할 곳 선택 — 화면 전체 / 창 / 영역. 선택한 값만 메인에 전송하고, 자르기는 메인이 원본(물리 픽셀)으로 한다.
 * 좌표는 이 창 기준 DIP(= 디스플레이 기준)다.
 */
'use strict';

const MIN = 8;
let mode = 'region';
let rect = null;
let drag = null;
let windowId = null;
let windowsLoaded = false;

const $ = (id) => document.getElementById(id);

function setMode(m) {
  mode = m;
  document.body.className = m + (m === 'region' && rect ? ' has-sel' : '');
  for (const b of document.querySelectorAll('.seg button')) b.setAttribute('aria-pressed', String(b.dataset.mode === m));
  if (m === 'window' && !windowsLoaded) void loadWindows();
  refreshOk();
}

function refreshOk() {
  const ready = mode === 'screen' || (mode === 'region' && !!rect) || (mode === 'window' && !!windowId);
  $('ok').disabled = !ready;
}

function drawRect() {
  const sel = $('sel');
  if (!rect) { document.body.classList.remove('has-sel'); refreshOk(); return; }
  sel.style.left = rect.x + 'px';
  sel.style.top = rect.y + 'px';
  sel.style.width = rect.width + 'px';
  sel.style.height = rect.height + 'px';
  // 표시는 실제 픽셀 수(배율 반영) — 첨부 칩과 같은 숫자
  const k = window.devicePixelRatio || 1;
  $('size').textContent = `${Math.round(rect.width * k)} × ${Math.round(rect.height * k)}`;
  $('size').style.top = rect.y < 30 ? '4px' : '-26px';
  document.body.classList.add('has-sel');
  refreshOk();
}

function fromDrag(a, b) {
  const W = window.innerWidth;
  const H = window.innerHeight;
  const c = (v, m) => Math.min(Math.max(v, 0), m);
  const x1 = c(Math.min(a.x, b.x), W);
  const y1 = c(Math.min(a.y, b.y), H);
  const x2 = c(Math.max(a.x, b.x), W);
  const y2 = c(Math.max(a.y, b.y), H);
  return { x: x1, y: y1, width: x2 - x1, height: y2 - y1 };
}

async function loadWindows() {
  windowsLoaded = true;
  const box = $('wins');
  box.replaceChildren();
  const list = await window.jw.capture.windows();
  if (!list.length) {
    const p = document.createElement('p');
    p.id = 'empty';
    p.textContent = '찍을 수 있는 창이 없습니다. 최소화한 창은 목록에 나오지 않습니다.';
    box.append(p);
    return;
  }
  for (const w of list) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'win';
    b.setAttribute('role', 'option');
    b.setAttribute('aria-pressed', 'false');
    const img = document.createElement('img');
    img.src = w.thumbnail;
    img.alt = '';
    const name = document.createElement('span');
    name.textContent = w.name;
    b.append(img, name);
    b.addEventListener('click', () => {
      windowId = w.id;
      for (const x of box.querySelectorAll('.win')) x.setAttribute('aria-pressed', String(x === b));
      refreshOk();
    });
    b.addEventListener('dblclick', () => { windowId = w.id; submit(); });
    box.append(b);
  }
}

function submit() {
  if ($('ok').disabled) return;
  if (mode === 'region') window.jw.capture.choose({ mode, rect });
  else if (mode === 'window') window.jw.capture.choose({ mode, windowId });
  else window.jw.capture.choose({ mode });
}

document.addEventListener('mousedown', (e) => {
  if (mode !== 'region' || e.button !== 0 || e.target.closest('#bar')) return;
  drag = { x: e.clientX, y: e.clientY };
  rect = null;
  drawRect();
});
document.addEventListener('mousemove', (e) => {
  if (!drag) return;
  const r = fromDrag(drag, { x: e.clientX, y: e.clientY });
  rect = r.width >= 2 && r.height >= 2 ? r : null;
  drawRect();
});
document.addEventListener('mouseup', () => {
  if (!drag) return;
  drag = null;
  if (rect && (rect.width < MIN || rect.height < MIN)) rect = null;
  drawRect();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { e.preventDefault(); window.jw.capture.cancel(); }
  else if (e.key === 'Enter') { e.preventDefault(); submit(); }
});
for (const b of document.querySelectorAll('.seg button')) b.addEventListener('click', () => setMode(b.dataset.mode));
$('cancel').addEventListener('click', () => window.jw.capture.cancel());
$('ok').addEventListener('click', submit);

window.jw.capture.load().then((d) => {
  if (!d) { window.jw.capture.cancel(); return; }
  $('shot').src = d.image;
  setMode(d.mode);
});
