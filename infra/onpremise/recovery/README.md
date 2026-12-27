# B → A 계량 복구 계획과 실행기

`plan`은 검증한 B 원본과 Garage 원본을 비교한다. `check`에서 계획의 SHA-256과 A epoch를 확인한다. `apply --stage first --approve SHA --driver /absolute/path/to/driver`는 한 배치만 확인한다. 같은 SHA로 `apply --stage rest`를 실행하면 최대 120배치씩 처리하고 봉인과 B1 읽기를 확인한다. 각 단계는 운영 승인 뒤 실행한다.

## 실행 환경 연동 계약

실행기는 로컬 연동 프로그램에 JSON을 표준 입력으로 주고 JSON 응답을 받는다. 호출마다 실행 파일 해시를 확인하며 셸을 사용하지 않는다. 요청에는 고정 계획과 SHA-256, epoch, 연동 프로그램 해시가 포함된다. 운영 연동 프로그램은 `recovery_driver.py`다.

- `a_ready`: 현재 lease 보유자·epoch, ingest Ready, DB 쓰기 가능 상태.
- `b_archive`: 독립 검증을 끝낸 B 봉인 여부. 조회 오류를 미봉인으로 해석하지 않는다.
- `dedupe_ok`: 실제 processor 이름 및 선택한 모든 ID의 A DB 처리 시각.
- `storage`: KV 영수증과 Garage의 같은 배치 ID·원본 해시·이벤트 시각·본문 대조. 충돌·중복 수 및 해당 분 `summary_1m` count/sum 해시.
- `replay`: 승인한 이미지와 epoch 고정, backoffLimit 0, 최대 120초 Job. 실패·타임아웃 결과가 불확실하면 명시적으로 실패시킨다.
- `inspect_seal`, `seal`: 기존 봉인 해시를 보존하고 최초 또는 보충 봉인에만 조건부 쓰기. 검사에서는 태그, 원본 범위 및 최종 봉인 해시를 검증한다.
- `verify_b1`, `record_plan`, `record_receipt`: 같은 봉인과 입력 범위를 B1에서 대조하고 S3에 plan·receipt만 조건부로 보존한다.

진행 상태는 복구 ID별 파일 잠금과 원자적 교체를 사용한다. 중단 시 같은 승인으로 재개할 수 있다. 이전 요청이 모호하고 저장한 범위를 전부 검증하지 못하면 다시 보내지 않는다. S3 조건부 기록과 Job 환경 연결, 팀 환경의 전체 실행은 별도 운영 연동 검증이 필요하다.

## 운영 읽기 연동

`recovery_driver.py`는 A의 lease·ingest·DB 역할, B의 AWS 봉인과 Parquet, A processor 처리 기록을 읽는다. 승인 계획을 포함한 JSON을 표준 입력으로 받아 한 건의 JSON 응답을 반환한다. AWS는 합의된 런타임 자격 증명으로 접근하고, 읽기 오류가 나면 미봉인으로 처리하지 않는다.

- `a_ready`는 `JAMMY_RECOVERY_KUBECTL_A`에 지정한 승인된 Site A `kubectl` 명령 배열과 `JAMMY_RECOVERY_A_DSN`의 읽기 계정 연결 파일을 사용한다. 파일은 소유자만 읽을 수 있어야 한다. DynamoDB lease를 강한 일관성으로 앞뒤에서 확인한다.
- `b_archive`는 `{"plan": {...}}`을 표준 입력으로 받는다. Airflow 실행 환경에서는 기존 AWS 인증을 재사용한다. 봉인, 모든 Parquet 해시와 대상 시간, 고유 이벤트 ID 대조를 마친 뒤에만 `not_needed_b_sealed`를 반환한다.
- `dedupe_ok`는 승인 계획에 있는 배치만 사용해 A DB의 processor 처리 시각을 읽는다. `recovery_apply.py`가 처리 기록의 완전성과 22시간 한도를 검사한다.

## 쓰기 전후의 저장 대조와 Job 준비

- `storage`는 원본 manifest 파일의 SHA-256을 승인 계획과 대조한다. A Garage의 같은 시간 `raw`·`raw-late`에서 manifest와 Parquet을 읽고, B의 기존 전용 JetStream KV 영수증 및 A DB `summary_1m`과 비교한다. 다른 본문, 중복 ID, 영수증 없이 생긴 행, 변경된 조회 목록은 중단 사유다.
- 런타임에는 `JAMMY_RECOVERY_RAW_MANIFEST`, `JAMMY_RECOVERY_RAW_INVENTORY`, 승인된 `JAMMY_RECOVERY_A_DSN`의 소유자 전용 파일을 사용한다. 계정 값은 소스에 저장하지 않는다.
- `recovery_write.py`는 기존 선택 렌더러로 첫 1배치와 이후 최대 120배치의 Job을 준비한다. 렌더 결과의 대상·epoch·이미지·Secret 참조·선택 배치를 검증한다. Job은 한 번만 생성하며 응답이 모호하면 저장본을 대조할 때까지 다시 보내지 않는다. S3 계획과 영수증은 계획마다 고정 키를 사용하고 조건부로 저장한다.
- 운영 `apply`는 실제 실행 전 쓰기 연동과 현장 승인 조건을 확인한다.

## 운영 서버에서 쓰기 없이 확인

- `check --epoch EPOCH --driver /path/to/recovery_driver.py`는 저장한 계획의 AWS B 봉인 조회를 다시 실행한다. B에 이미 완전하게 봉인돼 있으면 A를 조회하거나 쓰지 않는다. B가 미봉인인 경우 A lease·수신 앱·읽기 전용 DB 연결을 확인하고 쓰기 연동 상태도 출력한다. `--driver` 없이 실행하면 저장한 계획과 epoch만 확인한다.
- `recovery_b1.py`는 B1 scheduler의 Garage 읽기 계정과 정산 입력 검증기를 사용한다. 검증한 B 원본 CSV와 기존 A 봉인·보충 봉인의 키별 해시를 받아 동일 시간의 Parquet 본문까지 비교한다. CSV 해시, 기존 봉인 해시, 설비별 정산 입력 승인, 이벤트 누락·중복 0을 확인하며 DB와 S3에는 쓰지 않는다.
- 기본 운영 드라이버의 `write_ready`가 미준비 상태이면 재주입 계획을 AWS에 남기거나 실제 전송 Job을 생성하지 않는다.

## 승인 회차의 운영 쓰기 연결

- 운영 실행기는 기존 B 전용 NATS Secret으로 전송 에이전트와 영수증 조회를 연결한다. AWS lease 조회와 기록은 B의 `jammy-replayer-b` 인증서를 Job 안에서 사용한다. /replayer-selected 이미지와 Helm 렌더러는 검증된 단계만 호출한다.
- A Garage 원본·지연본 조회와 봉인 작업은 A `jammy-meter-s3`와 `s3-main-ca`를 참조하는 제한된 Job으로 실행한다. 소스와 Parquet을 대조하고 실제 B1 정산 포맷으로 검증한 뒤 최초 또는 설비별 보충 봉인을 조건부로 게시한다. 기존 봉인은 유지하며 같은 키의 서로 다른 내용은 거부한다.
- 게시 전 lease가 같은 epoch인지 다시 조회하고, Job에서 해당 확인의 만료 전에만 새 마커를 쓴다. B1은 Job이 확인한 마커 해시로 원본 본문을 다시 대조한다. AWS 기록은 회차·계획별 고정 키의 조건부 생성과 본문 재조회 뒤에만 성공한다.
- `write_ready`는 운영 환경 변수·필수 Secret/ConfigMap·A 전용 DB 조회 권한·해당 Job의 서버 dry-run을 확인한다. 현재 환경의 누락 조건을 반환하고, 검증되지 않으면 실행기는 Job이나 S3 본문을 쓰기 전에 멈춘다. 계량 Job은 기존과 같이 첫 1배치와 나머지 각각의 승인 키를 사용한다.

- iMac 고정 실행 경로에서는 `check RECOVERY_ID EPOCH`로 확인하고, 승인된 경우 `apply RECOVERY_ID first|rest PLAN_SHA256`을 실행한다. 준비 파일은 버전 고정 실행기의 `deployment.json`, 같은 설치 폴더의 `a-reader.dsn`, 회차 폴더의 `raw-inventory.csv`와 `raw-manifest.jsonl`이다. 비밀이 담긴 파일은 소유자 전용으로 보관한다.
## A 계량 대조용 DB 연결

iMac 실행기는 로컬에 읽기 전용 연결 파일이 설정된 경우에만 `jammy-main`을 거쳐
`db-main`의 PostgreSQL에 접속한다. 실행마다 `127.0.0.1`의 빈 포트를 배정하므로
예측 입력 수집과 복구 조회를 동시에 실행할 수 있다. SSH 포트를 DB 클라이언트에
전달하고 명령 종료 시 통로를 닫는다.

- 설치 설정의 `a_db_known_hosts`에는 현서님이 확인한 `db-main` ED25519 공개 호스트 키 파일의 절대 경로를 둔다.
- `a-reader.dsn`은 파일 모드 `0600`으로 관리하고 인증은 기존 인계 경로를 사용한다. 쓰기 권한이 없는 `jammy_reader`와 `jammy` DB만 사용한다.
- 처음에는 과거 봉인이 있는 회차를 `check`로 조회한다. 대조가 필요한 회차는 DB 읽기 권한과 중복 검사 결과가 모두 확인되어야 진행할 수 있다.

## A 복귀 완료 후 읽기 점검

`a-failback.sh switchover`는 A DB와 앱 복구, lease 갱신과 fence 해제를 확인한다. 종료
직전에 lease가 여전히 같은 A epoch이고 만료 전이면 `a-recovered-<복귀 ID>.json`을
복귀 로그 디렉터리에 남기고 `after-failback.py`를 백그라운드에서 실행한다.

- 복귀 기기에 기존 승인된 `~/.local/share/jammy-recovery/current/check`가 있으면 곧바로
  읽기 검사를 시작한다. 다른 기기에 있는 경우 기본 SSH 경로 `hsys2@cp-b2`로 복귀 완료
  JSON만 보낸다. 운영자가 별도 승인 SSH 경로를 쓰면 `FAILBACK_EVENT_HOST`로 지정한다.
  `cp-b2`의 `/usr/local/lib/jammy-recovery/failback-relay.py`는 `/var/lib/jammy-failback/events`에
  회차별로 원본을 한 번 저장한다. 같은 파일의 재전송은 허용하고 다른 본문으로 덮어쓰기를 거부한다.
  같은 회차 원본을 보내는 계정만 디렉터리에 쓸 수 있도록 하고, 수신 계정에는 읽기·탐색만 허용한다.
- 기존 읽기 실행기가 있는 운영자 기기에서 `failback-relay.py receive <SSH 대상> --jump <기존 점프 호스트>
  --identity-file <기존 키 경로>`를 주기적으로 실행한다. `cp-b2`에서 받은 완료 기록은 기존
  `after-failback.py`에 넘긴다. 같은 회차의 완료된 검사는 다시 호출하지 않는다. 시작 기록과
  전송 오류는 복귀 실행기 디렉터리의 `recovery-check-<복귀 ID>.txt`에서 확인한다.
- B 마지막 봉인이 게시된 경우 해당 회차의 검증된 범위와 이벤트 해시에서 읽기 계획을
  만든다. 같은 범위의 AWS 마커 및 실제 Parquet 검증이 완성된 경우에만
  `not_needed_b_sealed`다.
- 미봉인 회차는 같은 ID·epoch로 작성한 `plan.json`을 사용한다. 계획이 없으면 승인된
  `record.json`, `raw-inventory.csv`, `garage-inventory.csv`, `raw-manifest.jsonl`로
  기존 대조 도구가 계획을 만든다. 입력이 준비되지 않았으면 `waiting_for_verified_inputs`를
  보존한다. 증거가 들어온 뒤 같은 이벤트로 다시 확인할 수 있다.
- ESS·데이터센터 혼합 회차는 JSONL 원본과 양쪽 CSV의 이벤트에 `profile`을 넣는다.
  기존 태양광 기록의 열은 생략할 수 있다. 대조기는 섞인 유형을 분리해 B AWS 봉인과
  A Garage 및 DB를 읽으며, B1 정산은 승인된 태양광 범위만 대조한다.
  송신 활성화 전 실제 복귀 실행기가 이 입력을 만들고, 새 유형의 보관 증거를 읽을 수 있는지 확인한다.
- 결과는 `~/jammy-recovery/<복귀 ID>/automatic-check.json`에 저장한다. 같은 회차의
  완료된 읽기 확인은 기록을 재사용한다. epoch·회차·B 범위가 다르면 보류한다.
  운영 쓰기는 기존 `apply first`와 `apply rest` 단계에서 각각 승인한다.

## A 전환 경계의 별도 검사

B 승격 전의 마지막 재생 위치와 A 재연결 전의 처리 영수증을 같은 B epoch로 보존한다. A 복귀 뒤 읽기 전용으로 `processed_batches`를 대조한다. B 봉인 검사가 성공해도 경계 확인은 별도로 표시한다.

- `boundary_no_change`는 캡처한 모든 배치가 복귀 A DB에서 확인됐다는 뜻이다.
- `boundary_archives_required`는 원본 채워 넣기 전 별도 검증이 필요한 배치 ID 목록이다. A 원본에 해당 배치의 전체 이벤트가 있음을 증명할 때까지 이 상태를 유지한다.
- 승인된 조회기가 같은 회차의 `a-boundary-verified-input.json`에 현재 누락 배치의 `boundary`, 검증된 A 사본의 `archived_events`, 실제 B DB에서 조회한 ID `b_batches_checked` 및 존재한 ID `b_batches_present`를 기록하면 계획을 대조한다. 증빙 파일은 권한 `0600`으로 보관한다.
- 조회기가 늦게 증빙을 저장해도 복귀 수신기는 기존 검사의 파일 해시와 비교해 기한 안에 바뀐 증빙을 다시 검사한다. A 경계가 이미 완료됐거나 캡처 기한이 지났으면 다시 실행하지 않는다.
- `boundary_source_digest_required`에서는 전환 전 처리기 해시를 확인할 수 없는 배치의 쓰기 승인을 만들지 않는다. 모든 누락 ID의 원본 해시·개수와 B 부재가 일치하면 `boundary_write_approval_required`로 계획 SHA-256과 이벤트 개수를 기록한다.
- `boundary_capture_unavailable`와 `boundary_read_blocked`는 캡처 또는 읽기 근거를 확인할 수 없는 상태다. 이 경우 B 봉인 성공을 A 경계 확인의 근거로 사용하지 않는다.
- 기존 B `apply first/rest`는 A 원본을 입력으로 받지 않는다. 경계 검사는 DB에 쓰지 않는다. A 원본에 대한 독립 사본, 원본 배치 전체 범위, 현재 운영 epoch, 쓰기 원복 조건을 확인한 뒤 승인 회차에서 별도 복구한다.
- 신규 processor가 DB 영수증에 남긴 원본 개수와 이벤트 해시가 있으면 A 재연결 전 캡처에 함께 보존한다. 원본 대조 계획에서는 이벤트 ID의 UTF-8 바이트 길이, ID, 본문 SHA-256, 줄바꿈을 붙인 기록을 바이트 순서로 정렬한 뒤 합쳐 SHA-256을 대조한다. 근거가 없는 기존 영수증은 읽기 후보 판정을 유지한다.

## 복구 관측기

운영자 Mac에서 `python3 dr_watch.py watch --ssh-config <설정 파일> --target <SSH 별칭> --state-dir <기록 디렉터리>`를 실행한다. 별칭은 이미 검증된 관측 허브와 SSH 호스트 키를 사용한다. 허브에서 VictoriaMetrics를 읽고, Mac의 `status.json`을 갱신한다. `events.jsonl`에는 상태나 사유가 바뀐 경우만 남는다.

최신 lease 지표와 DB 역할이 합의하는지 본다. 값의 신선도는 120초를 기준으로 한다. 한쪽 지표나 B 큐 관측이 없거나 주 DB가 둘이면 `needs_attention`을 남긴다. 이 상태는 직접 DynamoDB 읽기와 쓰기 차단 검증을 거치는 인수 승인 기준과 별개다. 관측기는 DB, 큐, Flux, Slack에 쓰지 않는다.

Mac에서 LaunchAgent를 쓰는 경우 주기를 30초 이상으로 설정한다. 중지할 때는 LaunchAgent를 내리고 필요하면 기록 파일을 보관한다.

### 실제 복구 단계 알림

`dr_progress_alerts.py`는 관측 허브에 SSH로 접속해 실제 진행 API의 최근 5분 이내 확인 단계만 기존 Alertmanager로 보낸다. Alertmanager의 기본 수신기가 기존 팀 Slack 채널로 전달하며, 별도 웹훅 파일은 필요하지 않다. 회차와 단계가 같은 이력은 한 번만 접수한다. 보존 리허설과 미확인 단계에는 알림을 만들지 않는다.

실행할 때 관측기와 같은 `--ssh-config`, `--target`, `--state-dir`을 사용한다. 복구 단계가 전환됐을 때의 알림과 Alertmanager의 기존 종료 통지는 각각 다른 상태다.
