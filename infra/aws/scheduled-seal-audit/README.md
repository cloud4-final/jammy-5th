# AWS 예약형 B 봉인 검증

EventBridge Scheduler가 AWS Lambda에서 하나의 B 폐쇄 시간대를 검증한다. 기존 보관 경로의 태양광·ESS·데이터센터 봉인, 각 manifest, 실제 Parquet 본문 해시를 대조하고 신규 감사 키에 결과만 쓴다. 한 회차의 조건부 S3 claim으로 중복 작업 시작을 막으며 종료 영수증은 덮어쓰지 않는다.

1. `handler.py`를 ZIP에 넣고 `jammy-audit/code/<sha256>.zip`에 올린 뒤 S3 버전을 확인한다.
2. `stack.yaml`의 코드 키·버전, UTC 시간대와 기존 `FailbackId`를 지정한다. 배포가 끝난 뒤인 미래 UTC 시작 시각을 지정하고 프로젝트 AWS 계정에서 CloudFormation으로 적용한다. 원본 조회 역할은 한 시간의 세 접두사, 쓰기는 해당 회차의 claim과 result에 제한한다.
3. 지정 시각 이후 Output의 `result.json`으로 끝난 시각, 파일 수, 행 수, 확인한 SHA-256을 비교한다. 같은 `run_id`를 다시 호출하면 `duplicate`이고 기존 결과 버전은 동일해야 한다.

Lambda 상한은 120초, 256MiB, 파일 200개이며, 예약은 한 번만 발행된다. 실패하면 기존 결과와 claim을 보존하고 원인을 확인한 뒤 새 회차 ID를 발급한다. 스택 제거 시 감사 S3 객체는 유지한다.
