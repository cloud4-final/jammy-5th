# db-main 시점 복원(PITR) 절차

12/10 시험 기준. 저장소 구성은 아래 "저장소" 표 참고.

## 언제 쓰나

| 상황 | 할 일 |
|---|---|
| 데이터가 잘못 들어감(사람 실수, 버그) | 망가지기 직전 시각으로 **다른 폴더에 먼저 복원**해 확인한 뒤 교체 |
| db-main·Garage를 모두 잃음(장비 손실) | 새 VM에 AWS(repo3)에서 최신 시각으로 복원 |
| 정기 점검 | 이 문서의 "시험" 절차를 그대로 실행 (월 1회 권장) |

## 저장소

| repo | 위치 | 비고 |
|---|---|---|
| repo2 | 현장 Garage `pgbackrest/jammy_enc` | 암호화, 14일 |
| repo3 | AWS `jammy-hybrid-backup-2026/pgbackrest/jammy` | 암호화, 14일. 현장 전체 상실 시 이것만 남음 |

- 백업 비밀번호: AWS SSM `/jammy/pgbackrest/cipher-pass` (금고 역할로만 읽음). db-main·db-a1·db-a2 `/etc/pgbackrest/pgbackrest.conf`에도 있음.
- WAL은 5분마다 넘어감(`archive_timeout=5min`). **되살릴 시각은 지금보다 10분 이상 전**이어야 함.
- repo3는 12/9 17:47부터 있음. 그 전 시각은 repo2에서만 가능.

## 1. 시각 정하기

- 망가지기 **직전** 시각(KST)을 정한다. 예: `2026-12-10 10:00`
- 쓰기를 멈춰야 하는 실제 사고라면: 지시·계량 저장을 멈추고 **백업 타이머도 멈춘다** (14일 지난 백업이 지워지지 않게).

## 2. 정답지 (운영 DB, 읽기만)

시각 이전 행 수와 마지막 시각을 기록한다.

- 비교에 쓰는 값: `instructions`, `control_events`의 행 수·마지막 시각, `summary_1m` 마지막 분, 시각 이후 `control_events` 수
- **`processed_batches`는 비교에 쓰지 않는다.** 오래된 행이 계속 정리돼서 운영 쪽 숫자가 줄어든다 (12/10 시험: 운영 16,875 / 복원 17,355).
- `summary_1m`의 시각 정각 1분은 그 분이 끝난 뒤 기록돼서 복원본에 없을 수 있다 (12/10: 4행 차이, 정상).

## 3. 다른 폴더에 복원 (5433)

db-main에서, 운영 DB(5432)와 따로:

```sh
D=/var/lib/postgresql/restore-test
T="2026-12-10 10:00"              # KST
sudo -u postgres mkdir -m 700 $D
sudo -u postgres pgbackrest --stanza=jammy --repo=3 --pg1-path=$D \
  --type=time --target="$T:00+09" --target-action=promote --archive-mode=off restore
sudo -u postgres touch $D/postgresql.conf $D/pg_ident.conf
echo 'local all postgres peer' | sudo -u postgres tee $D/pg_hba.conf >/dev/null
sudo -u postgres /usr/lib/postgresql/17/bin/pg_ctl -D $D -l $D/restore.log -w -t 600 \
  start -o '-p 5433 -c listen_addresses=localhost -c hot_standby=off -c archive_mode=off'
sudo -u postgres psql -p 5433 -Atc 'select pg_is_in_recovery()'   # f 이면 완료
```

반드시 지킬 것:
- `--archive-mode=off`, `-c archive_mode=off`: 복원본이 WAL을 백업 저장소로 보내면 진짜 백업이 꼬인다.
- `listen_addresses=localhost`: 앱이 복원본에 붙지 않게.
- `--repo=3`: AWS에서 받는지 확인하려면 명시. 현장이 살아 있으면 `--repo=2`가 더 빠르다.
- Ubuntu는 설정 파일이 `/etc/postgresql`에 있어서 복원 폴더에 없다. 빈 `postgresql.conf`와 `pg_hba.conf`를 만들어 띄운다.

## 4. 비교

2번과 같은 조회를 `-p 5433`으로 실행. 행 수·마지막 시각이 같고, 시각 이후 기록이 0건이면 성공.

## 5. 정리 또는 교체

- 시험이면: 5433을 멈추고 폴더를 지운다.
  ```sh
  sudo -u postgres /usr/lib/postgresql/17/bin/pg_ctl -D /var/lib/postgresql/restore-test -m fast stop
  sudo rm -rf /var/lib/postgresql/restore-test
  ```
- 실제 사고면: 복원본 확인 후 운영 교체 절차(별도, DB 담당·lease 담당 승인)로 넘어간다. 교체 뒤 전체 백업을 한 번 뜨고, 복제본(db-a1·a2·b2)을 새로 붙인다.

## 시험 기록

| 날짜 | 저장소 | 시각 | 받기 | DB 열림까지 | 크기 | 결과 |
|---|---|---|---|---|---|---|
| 2026-12-10 | repo3 (AWS) | 10:00 KST | 41초 | 62초 | 78.2MB | 성공. 지시·이벤트 일치, 시각 뒤 0건 |

- 사용한 백업: `20261209-084647F_20261209-180025D` (12/10 03:00 차등) + WAL로 10:00까지 재생.
- 기존 스크립트 `common/pgbr-restore-test.sh`는 최신 시점·기본 저장소만 복원한다. 시각·저장소를 받도록 고치면 이 절차를 대신할 수 있다.
