# PostgreSQL 복제·백업 설정

온프레미스 PostgreSQL 17 서버 4대의 실제 설정 파일입니다. 2026-12-02에 각 서버에서 가져왔습니다.
비밀번호와 S3 키는 서버 안에서 `<비밀값>`으로 바꾼 뒤 가져왔습니다. 실제 값은 이 저장소에 없습니다.

## 서버 구성

| 서버 | 주소 | 역할 | 복제 | pgBackRest |
|---|---|---|---|---|
| db-main | 10.11.11.1 | 주 DB | - | WAL 보관 (`archive-push`) |
| db-a1 | 10.11.21.1 | 대기 DB (동기 후보) | db-main에서 스트리밍, slot `db_a1` | 전체·차등 백업 실행 |
| db-a2 | 10.11.31.1 | 대기 DB (동기 후보) | db-main에서 스트리밍, slot `db_a2` | 설정만 있음 (timer 꺼짐) |
| db-b2 | 10.21.22.1 | 거점 B 사본 | db-main에서 스트리밍 (SSL 필수), slot `db_b2` | 없음 |

- 동기 복제: `synchronous_standby_names = 'ANY 1 (db_a1, db_a2)'` (db-main `95-sync.conf`)
- WAL 보존: `wal_keep_size = 1GB`, `max_slot_wal_keep_size = 10GB`

## 백업 (pgBackRest)

- 저장소: Garage S3 (`10.11.11.5`, 버킷 `pgbackrest`, 경로 `/jammy`), stanza `jammy`
- 보관: 전체 백업 14일 (`repo1-retention-full-type=time`)
- WAL: db-main이 `archive_command`로 계속 보냄 (`archive_timeout = 300`)
- 전체·차등 백업: db-a1이 대기 DB에서 실행 (`backup-standby=y`)

| timer | 일정 (KST) | db-a1 | db-a2 |
|---|---|---|---|
| `pgbackrest-full.timer` | 매주 일 03:00 | 켜짐 | 꺼짐 |
| `pgbackrest-diff.timer` | 월~토 03:00 | 켜짐 | 꺼짐 |
| `pgbackrest-restore-test.timer` | 매월 1일 04:00 | 꺼짐 | 꺼짐 |

- db-a2는 백업이 겹치지 않도록 timer를 꺼 둔 예비입니다.
- 복원 시험(`common/pgbr-restore-test.sh`)은 별도 폴더에 복원해 5433 포트로 띄워 확인한 뒤 지웁니다. 운영 DB와 S3의 WAL은 건드리지 않습니다. timer는 아직 켜지 않았습니다.

## 파일 구성

    common/
      systemd/                    백업·복원 시험 service와 timer (db-a1·db-a2 같은 파일)
      pgbr-restore-test.sh        /usr/local/sbin/ 에 둠
    db-main/  conf.d/ pg_hba.conf pgbackrest.conf
    db-a1/    conf.d/ pg_hba.conf pgbackrest.conf postgresql.auto.conf
    db-a2/    conf.d/ pg_hba.conf pgbackrest.conf postgresql.auto.conf
    db-b2/    postgresql.auto.conf

서버 안 위치:

| 저장소 파일 | 서버 위치 |
|---|---|
| `conf.d/*.conf`, `pg_hba.conf` | `/etc/postgresql/17/main/` |
| `postgresql.auto.conf` | `/var/lib/postgresql/17/main/` |
| `pgbackrest.conf` | `/etc/pgbackrest/` |
| `common/systemd/*` | `/etc/systemd/system/` |

올리지 않은 파일:

- `postgresql.conf`: 4대 모두 Ubuntu 기본값입니다. 바꾼 값은 모두 `conf.d/`에 있습니다.
- `/etc/pgbackrest/s3-ca.crt`: Garage 인증서입니다. 서버에만 둡니다.
- db-b2 `pg_hba.conf`(기본값), db-main `postgresql.auto.conf`(비어 있음)

## 비밀값

`<비밀값>` 자리의 실제 값은 서버에만 있습니다. 이 저장소, 문서, 채팅에 쓰지 않습니다.

- `postgresql.auto.conf`의 `primary_conninfo` 비밀번호 (복제 계정 `replicator`)
- `pgbackrest.conf`의 S3 키와 암호화 비밀번호

## 알려진 문제 (이 PR에서는 고치지 않음)

- db-main `listen_addresses`가 두 파일에 있습니다. `90-jammy.conf`는 `'localhost,10.11.11.1'`, `90-replication.conf`는 `'*'`입니다. 뒤 파일이 이겨서 실제 값은 `'*'`입니다. 접속 제한은 `pg_hba.conf`가 합니다.
- 복제 접속 SSL이 서버마다 다릅니다. db-b2는 `sslmode=require` + `hostssl`, db-a1·db-a2는 `sslmode=prefer` + `host`입니다.
- db-main `pg_hba.conf`에 시험용 `jammy_exp` 접속이 남아 있습니다. 정리 여부는 아직 정하지 않았습니다.
- 복원 시험 timer가 꺼져 있어 자동 복원 시험은 아직 돌지 않습니다.
