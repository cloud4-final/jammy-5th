# D1 Iceberg 운영 집계 점검

부천 `jammy-d1`의 `d1-iceberg-catalog-audit`는 운영 카탈로그 `jammy.d1_hourly_asset`의 현재 스냅샷 한 개를 고정해 읽습니다. 시간대·설비 키 중복, 그룹 건수와 합계 범위를 검증하고 스냅샷 ID와 결과 해시를 남깁니다. 기존 Spark 작업이 사용하는 카탈로그와 Parquet에 대한 쓰기는 없습니다.

## 운영 등록과 실행

- 승인된 커밋의 `schedule.py`와 `catalog_audit.py`를 `~/jammy/d1-catalog-audit/releases/<commit>/`에 같이 설치합니다. 파일 해시를 확인한 뒤 `current` 링크를 해당 경로로 바꿉니다.
- service와 timer는 `~/.config/systemd/user`에 설치합니다. `systemd-analyze --user verify` 및 `systemctl --user daemon-reload` 후 `systemctl --user enable --now jammy-d1-catalog-audit.timer`로 등록합니다.
- 기본 실행은 매일 12:05 KST이며 마감은 14:00 KST입니다. 인증된 운영자가 SSH 세션에서 `schedule.py defer RUN 기존시각 변경시각 승인ID`를 실행하면 해당 회차만 미룹니다. 대상은 아직 실행하지 않은 작업이며, 시각은 시간대가 있는 ISO 8601 형식의 분 경계입니다. 다른 입력에 같은 승인 ID를 쓰면 거절합니다.
- `schedule.py status RUN`의 최초 예약, 변경 시각, 실제 시작·종료, 결과 해시를 대조합니다. 일일 회차의 ID는 `daily-YYYY-MM-DD`입니다. 이 명령은 기존 승인된 서버 계정의 인터페이스입니다. 운영 지시 API는 연결되지 않습니다.
- 원복 시 `systemctl --user disable --now jammy-d1-catalog-audit.timer`를 실행합니다. 직전 버전을 쓸 경우 `current`를 되돌립니다. `~/.local/state/jammy-d1-catalog-audit`의 실행·변경 기록을 보존합니다.

기존 09:15·10:20 원본 마감, 11:30 Spark 발행과 B1 정산·예측은 각각의 현재 일정을 유지합니다. 이 작업의 재배치는 D1의 실제 컴퓨팅 업무 예약을 검증하며 계통 전력 감축이나 ESS 이행은 별도 실계량으로 확인합니다.
