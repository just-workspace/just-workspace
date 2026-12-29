/* 퀵런처 로컬 안내 — 다시 연결 · Esc 닫기 · 카드 높이 알리기. window.jwDesktop 은 퀵런처 창의 프리로드(preload/webview.ts) */
'use strict';

const d = window.jwDesktop;
const btn = document.getElementById('retry');
btn.addEventListener('click', () => {
  btn.disabled = true;
  btn.textContent = '연결하는 중…';
  d.retry();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') d.closeLauncher();
  else if (e.key === 'Enter') btn.click();
});
d.resizeLauncher(Math.ceil(document.getElementById('card').getBoundingClientRect().height) + 48);
btn.focus();
