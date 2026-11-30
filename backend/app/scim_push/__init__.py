"""SCIM 2.0 내보내기 프로비저닝 — 워크스페이스가 SCIM 클라이언트로서 외부 서비스 제공자에 사용자·그룹을 밀어 넣는다.

구성:
  * models  — 대상(scim_targets)·사용자 대응표(scim_user_maps)·그룹 대응표(scim_group_maps)
  * guard   — 기본 주소 검사(https 한정, SSRF 방지, 주소 고정)
  * client  — SCIM 와이어 형식(RFC 7643/7644) HTTP 클라이언트
  * engine  — 대조(reconciliation) 동기화와 주기 루프
  * hooks   — 사용자·그룹 변경 시 즉시 동기화 요청 표시
  * router  — 관리 API(/api/admin/scim)
"""
