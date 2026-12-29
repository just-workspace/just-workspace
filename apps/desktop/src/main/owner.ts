/**
 * 이 설치본의 소유 워크스페이스 계정 — 같은 Windows 계정에서 워크스페이스 계정을 변경했는지 식별한다.
 *
 * 동기화 폴더 목록(sync.json)과 원격 기기 자격(remote-host.bin)은 OS 사용자 프로필(userData) 하나에 저장되고
 * 워크스페이스 사용자를 구분하지 않는다. 로그인한 사용자가 지난번과 다르면 그 둘을 이어 사용하지 않도록,
 * 마지막 사용자 id(OIDC sub)를 userData/owner.json 에 기록한다.
 *
 * 판정: 처음(기록 없음) → 지금 사용자를 소유 계정으로 기록한다(0.5.11 이하에서 올라온 설치본도 여기). 같음 → 그대로.
 * 다름 → 'switched'. 처리(보관) 뒤 setOwner 로 새 소유 계정을 기록한다.
 */
import { app } from 'electron';
import { promises as fs } from 'node:fs';
import path from 'node:path';

const FILE = () => path.join(app.getPath('userData'), 'owner.json');

export type OwnerCheck = 'first' | 'same' | 'switched';

export async function readOwner(): Promise<string | null> {
  try {
    const j = JSON.parse(await fs.readFile(FILE(), 'utf8'));
    return typeof j.userId === 'string' && j.userId ? j.userId : null;
  } catch {
    return null;
  }
}

export async function setOwner(userId: string): Promise<void> {
  await fs.writeFile(FILE(), JSON.stringify({ userId, at: new Date().toISOString() }), { mode: 0o600 });
}

/** 지금 로그인한 사용자와 기록된 소유 계정을 비교한다. 'first' 면 여기서 소유 계정으로 기록한다 */
export async function checkOwner(userId: string): Promise<OwnerCheck> {
  const prev = await readOwner();
  if (!prev) {
    await setOwner(userId).catch(() => {});
    return 'first';
  }
  return prev === userId ? 'same' : 'switched';
}
