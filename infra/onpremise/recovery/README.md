# B → A 계량 복구 계획과 실행기

`plan`은 검증한 B 원본과 Garage 원본을 비교한다. `check`에서 계획의 SHA-256과 A epoch를 확인한다. `apply --stage first --approve SHA --driver /absolute/path/to/driver`는 한 배치만 확인한다. 같은 SHA로 `apply --stage rest`를 실행하면 최대 120배치씩 처리하고 봉인과 B1 읽기를 확인한다. 각 단계는 운영 승인 뒤 실행한다.

## 실행 환경 연동 계약

실행기는 로컬 연동 프로그램에 JSON을 표준 입력으로 주고 JSON 응답을 받는다. 호출마다 실행 파일 해시를 확인하며 셸을 사용하지 않는다. 요청에는 고정 계획과 SHA-256, epoch, 연동 프로그램 해시가 포함된다. 실제 운영 연동 프로그램은 이 PR에 포함돼 있지 않다.

- `a_ready`: 현재 lease 보유자·epoch, ingest Ready, DB 쓰기 가능 상태.
- `b_archive`: 독립 검증을 끝낸 B 봉인 여부. 조회 오류를 미봉인으로 해석하지 않는다.
- `dedupe_ok`: 실제 processor 이름 및 선택한 모든 ID의 A DB 처리 시각.
- `storage`: KV 영수증과 Garage의 같은 배치 ID·원본 해시·이벤트 시각·본문 대조. 충돌·중복 수 및 해당 분 `summary_1m` count/sum 해시.
- `replay`: 승인한 이미지와 epoch 고정, backoffLimit 0, 최대 120초 Job. 실패·타임아웃 결과가 불확실하면 명시적으로 실패시킨다.
- `inspect_seal`, `seal`: 기존 봉인 해시를 보존하고 최초 또는 보충 봉인에만 조건부 쓰기. 검사에서는 태그, 원본 범위 및 최종 봉인 해시를 검증한다.
- `verify_b1`, `record_plan`, `record_receipt`: 같은 봉인과 입력 범위를 B1에서 대조하고 S3에 plan·receipt만 조건부로 보존한다.

진행 상태는 복구 ID별 파일 잠금과 원자적 교체를 사용한다. 중단 시 같은 승인으로 재개할 수 있다. 이전 요청이 모호하고 저장한 범위를 전부 검증하지 못하면 다시 보내지 않는다. S3 조건부 기록과 Job 환경 연결, 팀 환경의 전체 실행은 별도 운영 연동 검증이 필요하다.
