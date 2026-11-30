FROM python:3.14-slim

# pysaml2 는 pip 의존성 외에 xmlsec1 **시스템 바이너리**를 런타임에 호출한다.
# 없으면 서명/검증이 오류 표시 없이 실패한다.
RUN apt-get update && apt-get install -y --no-install-recommends \
        xmlsec1 libxmlsec1-openssl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# 베이스 이미지의 pip 에는 설치 시점 취약점(경로 순회 계열)이 있으므로 먼저 최신 버전으로 갱신한다.
RUN pip install --no-cache-dir -U pip
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

# 라이선스 고지 — 이미지 배포 시 고지를 함께 포함해야 한다. 세 파일은 빌드 문맥 밖(리포 루트)에 있으므로
# 명명된 문맥 `licenses` 로 전달받는다: compose 의 build.additional_contexts, 직접 빌드 시에는
# `docker build --build-context licenses=<리포 루트> …`.
# 디렉터리(/licenses)를 0755 로 먼저 생성한다 — `--chmod=0644` 는 신규 생성되는 상위 디렉터리에도 적용되어
# 실행 비트가 없는 디렉터리가 되고, 비루트 사용자가 고지 파일을 읽지 못한다. 파일은 다음 줄에서 0644 로 덮어쓴다.
COPY --from=licenses --chmod=0755 LICENSE /licenses/
COPY --from=licenses --chmod=0644 LICENSE NOTICE THIRD_PARTY_LICENSES.md /licenses/

# 비루트 실행. /data 는 SAML 서명 키 보관 위치(명명 볼륨 sso-data)이다. 빈 명명 볼륨은 최초 마운트 시
# 이미지의 소유자·권한을 복사하므로, 여기서 생성해 두어야 uid 10001 이 키를 기록할 수 있다.
RUN useradd -u 10001 -m sso && chown -R sso:sso /app \
    && mkdir -p /data && chown sso:sso /data && chmod 700 /data
USER sso

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
