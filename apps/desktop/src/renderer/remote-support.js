// 원격 지원(포터블) 화면 — 메인(src/main/remote/support.ts)이 전송하는 상태에 따라 한 구역만 표시한다.
const $ = (id) => document.getElementById(id);
const VIEWS = ['server', 'code', 'expired', 'pending', 'connecting', 'active', 'ended', 'error'];
let timer = null;

const pad = (n) => String(n).padStart(2, '0');
const clock = (s) => {
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
};
/** "482913057" → "482 913 057"(시안 표기) */
const spaced = (c) => (c ? c.replace(/\D/g, '').replace(/(\d{3})(?=\d)/g, '$1 ') : '— — —');
const setOpt = (id, text) => { $(id).textContent = text || ''; $(id).hidden = !text; };
const initial = (name) => Array.from((name || '?').trim())[0] || '?';

function every(fn) {
  timer = setInterval(fn, 1000);
  fn();
}

/** 관리자 권한 관련 부가 표시 — 모든 화면 공통(SupportExtra) */
function extra(v) {
  $('elevated-badge').hidden = !v.elevated;
  const canElevate = !v.elevated && navigator.userAgent.includes('Windows');
  $('act-view-only').hidden = !v.viewOnly;
  $('act-note').hidden = !!v.viewOnly;
  $('code-elev').hidden = !canElevate;
  $('act-secure').hidden = !(v.phase === 'active' && v.hostState === 'secure_desktop');
  $('act-blocked').hidden = !(v.phase === 'active' && v.hostState === 'elevated_window' && canElevate);
  for (const b of document.querySelectorAll('[data-elevate]')) {
    b.disabled = !!v.elevating;
    b.textContent = v.elevating ? 'UAC 승인 대기 중' : '관리자 권한으로 다시 시작';
  }
  for (const e of document.querySelectorAll('[data-elevate-err]')) {
    e.textContent = v.elevateError || '';
    e.hidden = !v.elevateError;
  }
}

let lastPhase = '';
function show(v) {
  extra(v);
  // 부가 정보만 변경된 경우(조작 상태·권한 재시작)에는 타이머·포커스·남은 시간을 다시 잡지 않는다
  const extraOnly = v.extraOnly && v.phase === lastPhase;
  lastPhase = v.phase;
  if (extraOnly) return;
  for (const id of ['exp-new', 'error-retry', 'error-server', 'server-ok']) $(id).disabled = false;
  for (const k of VIEWS) $(`v-${k}`).hidden = k !== v.phase;
  // 연결 중에는 닫기 버튼을 숨긴다 — 연결 종료는 [세션 끊기] 하나로 한정한다(창을 닫아도 연결은 종료된다)
  $('close').hidden = v.phase === 'active' || v.phase === 'connecting';
  clearInterval(timer);
  if (v.phase === 'server') {
    $('server').value = v.server || '';
    $('server-err').textContent = v.error || '';
    $('server').focus();
  } else if (v.phase === 'code') {
    $('code').textContent = spaced(v.code);
    $('code-copy').dataset.code = (v.code || '').replace(/\D/g, '');
    $('code-copy-txt').textContent = '코드 복사';
    const until = v.expiresAt ? new Date(v.expiresAt).getTime() : 0;
    if (until) every(() => {
      const left = Math.ceil((until - Date.now()) / 1000);
      if (left <= 0) show({ ...v, phase: 'expired' }); // 서버 응답이 늦어도 재발급할 수 있다.
      else $('code-left').textContent = clock(left);
    });
  } else if (v.phase === 'expired') {
    $('exp-code').textContent = spaced(v.code);
  } else if (v.phase === 'pending') {
    setOpt('pend-name', v.requester || '알 수 없는 요청자');
    setOpt('pend-email', v.email);
    setOpt('pend-org', [v.org, v.domain].filter(Boolean).join(' · '));
    $('pend-code').textContent = spaced(v.code);
    const until = Date.now() + (v.timeoutS || 30) * 1000;
    $('pend-deny').focus(); // 기본 포커스는 거부 — Enter 연타로 허용되지 않게
    every(() => { $('pend-badge').textContent = `응답 대기 ${clock(Math.ceil((until - Date.now()) / 1000))}`; });
  } else if (v.phase === 'active') {
    $('act-name').textContent = v.requester || '알 수 없는 요청자';
    $('act-avatar').textContent = initial(v.requester);
    setOpt('act-email', v.email);
    const started = v.startedAt || Date.now();
    every(() => { $('act-time').textContent = clock((Date.now() - started) / 1000); });
  } else if (v.phase === 'ended') {
    const denied = v.reason === 'denied';
    const failed = ['failed', 'cancelled', 'runner_failed', 'runner_crashed'].includes(v.reason);
    $('end-title').textContent = denied ? '접속을 거부했습니다' : failed ? '연결하지 못했습니다' : '원격 지원이 종료되었습니다';
    $('end-icon').style.color = denied ? 'hsl(var(--muted-foreground))' : '';
    const parts = [v.requester, !denied && v.durationS != null ? `세션 시간 ${clock(v.durationS)}` : ''].filter(Boolean);
    $('end-meta').textContent = parts.join(' · ');
    $('end-meta').hidden = !parts.length;
    $('end-close').focus();
  } else if (v.phase === 'error') {
    $('error-server').hidden = !v.canChangeServer;
    $('error-txt').textContent = v.message;
  }
}

$('server-ok').addEventListener('click', () => {
  $('server-ok').disabled = true;
  window.rd.support.setServer($('server').value);
});
$('server').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('server-ok').click(); });
$('code-copy').addEventListener('click', async () => {
  const c = $('code-copy').dataset.code;
  if (!c) return;
  const ok = await window.rd.support.copy(c).catch(() => false);
  if ($('code-copy').dataset.code === c) $('code-copy-txt').textContent = ok ? '복사했습니다' : '복사하지 못했습니다';
});
// 코드를 드래그 선택해 Ctrl+C·오른쪽 클릭으로 복사해도 숫자만 복사된다(화면 표기 "482 913 057" 의 공백 제외) —
// 메신저·웹 입력칸 어디에 붙여 넣어도 그대로 일치한다.
document.addEventListener('copy', (e) => {
  const sel = window.getSelection();
  const text = sel ? sel.toString() : '';
  const inCode = sel && sel.anchorNode && ['code', 'exp-code', 'pend-code'].some((id) => $(id).contains(sel.anchorNode));
  if (!inCode) return;
  const digits = text.replace(/\D/g, '');
  if (!digits) return;
  e.preventDefault();
  e.clipboardData.setData('text/plain', digits);
});
// 코드 글자를 누르면 전체 복사(버튼과 동일)
$('code').addEventListener('click', () => $('code-copy').click());

for (const id of ['exp-new', 'error-retry']) $(id).addEventListener('click', () => {
  $(id).disabled = true;
  $('error-server').disabled = true;
  window.rd.support.newCode();
});
$('error-server').addEventListener('click', () => {
  $('error-retry').disabled = true;
  window.rd.support.changeServer();
});
$('pend-allow').addEventListener('click', () => window.rd.support.answer(true));
$('pend-deny').addEventListener('click', () => window.rd.support.answer(false));
$('connecting-stop').addEventListener('click', () => window.rd.support.stop());
$('active-stop').addEventListener('click', () => window.rd.support.stop());
$('close').addEventListener('click', () => window.rd.support.close());
for (const b of document.querySelectorAll('[data-elevate]')) b.addEventListener('click', () => window.rd.support.elevate());
$('end-close').addEventListener('click', () => window.rd.support.close());
window.rd.support.onView(show);
window.rd.support.view().then((v) => { if (v) show(v); });
