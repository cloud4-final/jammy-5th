# B에서 A로 복귀할 때 마지막 계량 구간 마감

## 확인된 상태

[A 복귀 스크립트](scripts/a-failback.sh)는 B 수신 Pod 종료와 `raw-b`의 processor 대기 해소를 확인한 뒤 lease를 A로 전환하고 B 보관기를 내린다. 마지막 시간분의 AWS 봉인은 별도 확인이 필요하다.

12/19 합동 시험 후 B 보관기 미ACK 704건을 모두 처리했다. 12/19 12시 KST의 순번 502–704, 812행은 AWS Parquet·manifest와 일치했고 `_SEALED`는 없었다. 마지막 B 계량 시각 12:16:51은 일반 봉인 기준인 13:10 초과보다 이르다. [시험 근거](https://teamjammyjammy.atlassian.net/browse/MWGL-32?focusedCommentId=10407)

## 다음 시험 체크리스트

1. **수신 종료 증거를 고정한다.** 복귀 회차·lease epoch, B 수신 Pod가 모두 사라진 시각과 `raw-b` 마지막 순번을 남긴다. 재조회에서 순번이 바뀌거나 B 수신이 다시 열리면 기존 증거를 다시 확인한다.
2. **B 사본을 원본과 대조한다.** 해당 producer와 시간의 순번·행 수·이벤트 ID 및 S3 Parquet·manifest 해시를 비교한다. 보관 consumer의 대기·미ACK 0과 ACK floor는 보조 근거로 사용한다. 누락·충돌 또는 확인되지 않은 순번이 있으면 해당 시간은 마감 대기로 남긴다. [JetStream consumer 상태](https://docs.nats.io/learn/monitoring/jetstream-health)
3. **명시적인 수신 종료 마감을 제안한다.** 실제 이벤트 watermark를 보존하고, 회차·거점·시간·최종 순번·검증된 파일을 묶은 종료 근거를 별도로 검증한다. 승인된 구현에서는 이 근거와 함께 `_SEALED`를 마지막에 `If-None-Match: *`로 게시한다. 이미 있으면 같은 본문인지 확인하고, 다른 본문이면 조사를 위해 멈춘다. [이벤트 시간과 유휴 입력](https://nightlies.apache.org/flink/flink-docs-stable/docs/dev/datastream/event-time/generating_watermarks/#dealing-with-idle-sources) · [S3 조건부 쓰기](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)
4. **B1에서 확정 입력을 확인한다.** 같은 시간에 A·B가 교대했다면 예상 봉인 키를 모두 명시하고 각 사본과 중복을 대조한다. 12/19 12시 사례의 합격 기준은 B 812행 일치, 봉인 재실행 추가 0개, 동일 정산 재실행 추가 0행이다. [B1 서버 및 격리 검증](https://teamjammyjammy.atlassian.net/browse/MWGL-32?focusedCommentId=10408)

## 운영 반영 조건

현재 B1은 시간 종료보다 이른 watermark의 일반 봉인을 거절한다. 종료 근거를 읽는 방식과 B1의 B 경로 읽기 권한이 검증될 때까지 이 시간의 확정 정산은 대기한다. A 복귀와 서비스 재개에 AWS 마감 완료 대기 조건을 새로 추가하는 것은 별도 결정이다.

### JetStream 운영 모드의 사전 대조

B가 JetStream 모드일 때는 계량 원문을 `db-b2.raw_events`에서 찾을 수 없다. 원본을 읽은 `raw-b` 순번·이벤트 ID 해시와 AWS manifest·Parquet 검증 결과를 각각 기록하고, 저장한 관측을 읽기 전용으로 비교한다.

```bash
python3 infra/onpremise/postgresql/scripts/check-jetstream-seal-proof.py b-last-hour-audit.json
```

12/19 12시 KST의 보존 관측은 순번 502–704와 고유 이벤트 812개가 일치했고, 봉인 마커는 0개였다. 이 명령은 저장한 증거의 대조 결과만 반환한다. 실시간 봉인 호출 전에 **같은 복귀 회차에서 B 입구가 닫혔는지, 해당 raw-b 마지막 순번이 고정됐는지, 보관기 대기·미ACK가 0인지**를 새로 확인한다. 승인된 종료 근거를 B1이 읽는지 확인한 뒤 봉인을 게시한다. 저장된 관측은 게시 조건을 대신하지 않는다. 아래 운영 검증기가 현재 회차의 원본을 새로 대조한다.

### JetStream 입력의 복귀 연동

`SEAL_PROOF_PROVIDER`를 지정하면 B 수신기 종료, archiver 대기/미ACK 0, 보관기 Pod 종료를 확인한 뒤 실행한다.
검증기는 순서대로 `failback_id lease_epoch ingest_gone_at owner profile retained_first stream_last` 인자를 받고,
이번 회차에 읽은 raw-b와 AWS Parquet/manifest의 비교 결과를 표준 출력에 JSON으로 반환한다.
`closeout`에는 전달한 값과 보관기 owner 일치 여부를 기록한다. `aws_archive.checked_at_utc`는 수신 종료 뒤 찍는다.
검증기 미설정, consumer 수치 누락, 수신 종료 전 확인, 다른 회차, 최종 순번 불일치, 비교 도중 스트림 범위 변경이면 봉인을 미완료로 남긴다. 게시 직전에 B 수신기·보관기 Deployment의 목표 개수가 모두 0이고 해당 Pod가 없는지 재확인한다. 조회에 실패하거나 다시 기동된 경우에도 게시하지 않는다.
실제 검증기 서비스 주소와 읽기 권한은 합동 시험에서 연결한다. 보존한 과거 증거는 조회 검산에 사용할 수 있다.

### 합동시험 안전 점검 연결

합동시험에서는 SAFETY_TOOL을 dr-safety-hook.sh의 절대 경로에 지정하고 SAFETY_TOOL_REQUIRED=1로 설정한다.
시험 전에 실제 실행기에서 해당 회차의 `SAFETY_TOOL`, `SEAL_PROOF_PROVIDER`, `DR_TEST_ID`, `DR_HOOK_OUTPUT`을 설정하고 `scripts/a-failback.sh preflight`를 실행한다.
이 명령은 실행 파일과 로그 경로, B 수신기·보관기 Deployment 조회, `raw-b` 순번과 두 consumer 카운터의 조회 가능 여부를 점검한다.
대기·미ACK 수는 현재 관측값이다. AWS 원본 대조와 최종 순번 확정은 복귀 중 B 수신 종료 뒤 수행한다.
운영자가 합동시험에서 사용할 실제 도구 위치를 확인하기 전에는 이 옵션을 배포 설정에 추가하지 않는다.
연결 스크립트는 같은 디렉터리의 takeover.py를 기본으로 사용한다. 따로 배포한 검토본은 DR_TAKEOVER_CHECKER로 지정할 수 있다.
DR_HOOK_OUTPUT은 해당 회차 전용 비공개 디렉터리, DR_TEST_ID는 합동시험 ID다.

B 인수 전에는 B context, 검토한 Helm 차트, 읽기용 PostgreSQL 서비스와 운영자가 확인한 A 쓰기·발송 차단 근거를 전달한다.
A 승격 전에는 현재 실행의 B 종료 체크포인트와 A 복제 상태·WAL, 만료된 A lease의 epoch를 표준 입력으로 전달한다.
체크포인트는 WAL 재생의 하한으로 사용한다. 검사기 통과 뒤 양쪽 앱, B DB 정지, lease를 다시 확인한다.

B 원본 봉인 근거가 없는 경우에는 봉인 미완료를 기록한다. A 승격 가능 여부는 DB·WAL·lease 점검에서 별도로 판정한다.

### A 복귀 후 B 봉인만 재시도

`switchover`가 B 입구를 닫고 processor 대기·미ACK 0을 확인하면, 당시 B lease epoch·수신 종료 시각·raw-b 범위를 같은 `LOG_DIR`의 `seal-retry-<복귀 ID>.json`에 남긴다. 봉인 검증기가 실패해도 그 기록은 보존한다. 복귀 ID는 `switchover` 로그 파일 이름에서 `.txt`를 뺀 값이다.

```sh
scripts/a-failback.sh seal-retry <복귀 ID> --dry-run
scripts/a-failback.sh seal-retry <복귀 ID>
```

재시도 전에 A lease가 해당 B epoch의 바로 다음 epoch이고 유효한지, B 보관기 목표가 0인지, 두 소비자의 대기·미ACK가 0인지 확인한다. raw-b 보존 범위는 수신 종료 직후와 같아야 한다. 검토한 B Flux 객체를 중지하고 진행 중인 적용이 모두 끝난 창에서 실행한다. `--dry-run`은 B 앱을 줄이지 않는다.

`B 봉인 재시도` 승인 뒤, 같은 실행기에서 B 수신기 원래 개수를 `seal-retry-ingest.restore`에 기록하고 일시적으로 0으로 줄인다. B 수신·보관 Pod 종료를 확인한 뒤 기존 검증기로 raw-b와 AWS를 다시 대조한다. 범위 또는 Flux가 바뀌면 게시를 보류한다. 실행 후 수신기 개수와 Ready를 원복한다. DB, lease, Flux 설정은 작업자가 별도 절차로 관리한다.

연결이 끊겨 봉인 Job 종료나 A lease를 확인할 수 없으면 원복 상태 파일을 남겨 다음 실행을 막는다. B 입구를 다시 열기 전에 현재 A lease, Job 종료, 다른 운영 작업 여부를 확인한다. 파일에 기록된 원래 개수로 원복하고 `rollout status`를 확인한 뒤, 처리한 원복 기록으로 보관한다. B Flux는 원복이 끝난 다음 기존 절차로 재개한다.

A 주 DB·앱 복귀 후 같은 A lease epoch가 확인되면 A 복귀 실행기는 작업 로그 폴더에
`a-recovered-<복귀 ID>.json`을 남긴다. 같은 기기의 승인된 재주입 실행기가 있으면
이 기록으로 읽기 점검을 자동 시작한다. 입력 또는 쓰기 경로 준비가 부족하면
`automatic-check.json`의 상태를 확인한다. 실제 재주입은 별도 승인 뒤 수행한다.
[읽기 점검과 실행기](../recovery/README.md#a-복귀-완료-후-읽기-점검)

### 다자원 계량 사전 검증

기존 태양광 절차에는 기본 `SEAL_PROFILE=solar`를 사용한다. 혼합 송신을 승인한 회차에서는
수신 종료 뒤 `SEAL_PROFILE=all`과 검토된 `collect-b-seal-proof.py`를 함께 연결한다.
수집기는 한 번 읽은 raw-b에서 같은 시간의 프로필별 순번·이벤트를 산출한다. ESS 결측으로
빠진 순번은 AWS manifest와 실제 Parquet의 데이터가 같은 경우에만 허용한다. 전체 프로필이
같은 수신 종료에 속해야 하며, 모든 Job의 결과가 확인된 경우에만 복귀 기록을 `published`로
보존한다. B1 정산에는 기존 태양광 범위가 사용된다.

운영 적용 전 현서님 실행기의 수집기 배치, B AWS 읽기, 모의 혼합 회차의 봉인·복구 증거와
원복을 확인한다. 앱에 새 프로필을 추가하는 배포와 실제 송신은 그 뒤에 진행한다.
