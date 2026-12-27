# D1 일일 Garage 마감

기존 D1 Garage 읽기 설정과 TLS CA를 사용한다. 이 작업은 D1의 시간별 Parquet, 일일 manifest와 학습 준비 영수증을 작성한다. Python 3.12 이상의 환경에 boto3와 pyarrow가 필요하다.

- 배포 위치는 D1의 사용자 작업 디렉터리 `~/jammy/d1-daily-archive`다. `run-d1-daily.sh`는 현행 cron이 부르는 `run-daily.sh` 이름으로 배치한다. `start-day`에는 UTC 형식의 첫 날짜가 들어간다.
- UTC를 쓰는 D1의 사용자 cron에 `15 0 * * * /bin/sh "$HOME/jammy/d1-daily-archive/run-early-close-and-iceberg.sh"`를 한 번 등록한다. 기존 10:20 KST 마감과 11:30 KST Iceberg 예약도 유지한다. 대상 일자의 새 영수증에 봉인 24시간과 발행 버전이 기록된 경우에만 조기 Iceberg를 실행한다. 다른 날짜의 실패가 있어도 이 조건을 통과한 날짜의 Iceberg는 실행하고, 마감기 실패 종료 코드는 유지한다. 조기 실행을 원복하려면 이 cron 줄만 제거한다.
- 조기 봉인에만 포함된 행은 `reviewed/YYYY-MM-DD.json`의 시간별 봉인 파일 이름, SHA-256, 행 수, 추가 이벤트 ID 해시와 모두 일치할 때 통과한다. `assets`와 `cadence_seconds`는 검증 계약에 기록한다.
- 아카이브는 시간별 원본을 보존한다. 학습은 `check_daily_input.py`의 `--version`, `--training-files`, 승인된 `--asset` 목록과 `--cadence-seconds`를 사용해 돌려받은 파일만 읽는다. 학습 시 제외한 시간은 같은 버전의 준비 영수증에서 확인한다.
- 새 날짜의 원본 Parquet 다운로드는 실행당 14,000개까지 허용한다. 이미 적재된 시간의 봉인과 로컬 파일 해시를 확인한 뒤 다운로드 없이 재사용한다. 한 번에 처리하지 못한 시간은 `waiting_for_download_budget`에 남고 다음 실행에서 처리한다. 24시간 검증 후에만 새 일일 manifest를 발행한다. 이미 발행한 날의 정정은 계속 한 번에 검증하고 원자적으로 적용한다.
- 전환 경계의 검토된 B 보충본은 `reviewed/YYYY-MM-DD-HH-b-recovery.json`에 원본 봉인 SHA-256과 정규화 행을 보관한다. 해당 날짜·시간의 `b_recovery` 계약에 봉인·보충본 해시, 승인 설비 목록, 제외할 시험 이벤트 ID 한 건을 고정한다. 시험 이벤트와 운영 이벤트가 같은 설비의 같은 5초 슬롯을 차지하고, A와 B를 합친 뒤 모든 승인 슬롯이 정확히 한 번 채워질 때만 발행한다. B 원본과 제외 기록은 보존한다.
- 실행 전 이전 코드와 실행 파일을 백업한다. 원복 시 해당 파일을 되돌리고 데이터에서 기존 버전의 manifest 경로를 지정한다.
- 단위 시험은 `python -m unittest -v test_daily_archive test_early_close`로 실행한다. 저장된 Garage 회차를 검증할 때에는 `D1_SAVED_HOUR_FIXTURE`에 보관 위치를 지정한다.

[MWGL-26](https://teamjammyjammy.atlassian.net/browse/MWGL-26)
