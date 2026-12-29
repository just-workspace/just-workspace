/**
 * 긴 작업 완료 알림 판정 — 순수 함수.
 *
 * 서버는 오래 걸리는 작업(문서 묶음 만들기·파일 압축·예약 작업)이 종료되면 알림에 `job` 을 싣는다
 * (backend app/notifications/service.py clean_job — {kind, duration_s, ok, folder?}). 화면을 보며 기다린 짧은 작업까지
 * 알리면 소음이라 30초를 초과한 것만 [열기]·[폴더에서 보기] 가 있는 알림으로 표시한다. 설정 › 데스크톱 앱의 스위치로 비활성화한다.
 *
 * job 이 없는 알림은 여기서 다루지 않는다(평소 알림 토스트).
 */

import { isAppPathString } from './paths';

export const LONG_TASK_MIN_S = 30;

export interface JobMeta {
  kind?: string;
  duration_s?: number;
  ok?: boolean;
  folder?: string | null;
}

export interface JobToastSpec {
  title: string;
  body: string;
  failed: boolean;
  /** 열기 = 알림 링크, 폴더에서 보기 = 파일 화면의 그 폴더 */
  actions: Array<{ id: 'open' | 'folder'; label: string; path: string }>;
}

/** 134 → '2분 14초' · 45 → '45초' · 3780 → '1시간 3분' */
export function fmtDuration(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s}초`;
  const m = Math.floor(s / 60);
  if (m < 60) return s % 60 ? `${m}분 ${s % 60}초` : `${m}분`;
  const h = Math.floor(m / 60);
  return m % 60 ? `${h}시간 ${m % 60}분` : `${h}시간`;
}

/**
 * - job 없음 → null(평소대로)
 * - 비활성이거나 30초 미만 → 'skip'(이 알림은 표시하지 않는다 — 활동 수신함·뱃지는 그대로)
 * - 그 밖 → 표시할 내용
 */
export function jobNotice(
  n: { title: string; body: string | null; link?: string | null; job?: JobMeta | null },
  enabled: boolean,
): JobToastSpec | 'skip' | null {
  const job = n.job;
  if (!job || typeof job !== 'object') return null;
  const dur = Number(job.duration_s) || 0;
  if (!enabled || dur < LONG_TASK_MIN_S) return 'skip';
  const actions: JobToastSpec['actions'] = [];
  const link = isAppPathString(n.link) ? n.link : null;
  if (link) actions.push({ id: 'open', label: '열기', path: link });
  if (typeof job.folder === 'string' && job.folder && !job.folder.startsWith('/')) {
    actions.push({ id: 'folder', label: '폴더에서 보기', path: `/files?path=${encodeURIComponent(job.folder)}` });
  }
  const body = [n.body || '', fmtDuration(dur)].filter(Boolean).join(' · ');
  return { title: n.title, body, failed: job.ok === false, actions };
}
