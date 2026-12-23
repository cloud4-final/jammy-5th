# PostgreSQL 복제·백업 설정

> 장애가 났으면 [`DR-RUNBOOK.md`](DR-RUNBOOK.md)부터 보세요. 장애별 목표 복구 시간·허용 손실과 순서가 있습니다.

온프레미스 PostgreSQL 17 서버 5대의 실제 설정 파일입니다. 2026-12-02에 처음 가져왔고, 2026-12-11에 서버와 다시 맞췄습니다.
비밀번호와 S3 키는 서버 안에서 `<비밀값>`으로 바꾼 뒤 가져왔습니다. 실제 값은 이 저장소에 없습니다.

## 서버 구성

| 서버 | 주소 | 역할 | 복제 | pgBackRest |
|---|---|---|---|---|
| db-main | 10.11.11.1 | 주 DB | - | WAL 보관 + 전체·차등 백업 |
| db-a1 | 10.11.21.1 | 대기 DB (동기 후보) | db-main에서 스트리밍, slot `db_a1` | 주 DB일 때만 백업 |
| db-a2 | 10.11.31.1 | 대기 DB (동기 후보) | db-main에서 스트리밍, slot `db_a2` | 주 DB일 때만 백업 |
| db-b2 | 10.21.22.1 | 거점 B 사본 (A 전체 장애 때 승격) | db-main에서 스트리밍 (SSL 필수), slot `db_b2` | 주 DB일 때만 백업, AWS(repo3)만 |
| db-b1 | 거점 B1 | B1 정산 DB (따로 운영) | - | stanza `jammy-b1`, 매일 03:30 전체 백업 |

- 동기 복제: `synchronous_standby_names = 'ANY 1 (db_a1, db_a2)'` (db-main `95-sync.conf`)
- WAL 보존: `wal_keep_size = 1GB`, `max_slot_wal_keep_size = 10GB`

## 백업 (pgBackRest)

2026-12-10 서버 설정 기준. 시점 복원 절차는 `PITR.md`에 있습니다.

| repo | 위치 | 보관 | 암호화 |
|---|---|---|---|
| repo2 | Garage S3 (`10.11.11.5`, 버킷 `pgbackrest`, 경로 `/jammy_enc`) | 전체 백업 14일 | aes-256-cbc |
| repo3 | AWS S3 (`jammy-hybrid-backup-2026`, 경로 `/pgbackrest/jammy`) | 전체 백업 14일 | aes-256-cbc |

- stanza `jammy`. 옛 평문 저장소 repo1(`/jammy`)은 12/10 설정에서 뺐습니다.
- 암호화 비밀번호는 AWS SSM `/jammy/pgbackrest/cipher-pass`에 보관합니다 (역할 `jammy-pgbackrest-cipher`).
- WAL: db-main이 `archive_command`로 repo2와 repo3에 함께 보냄 (`archive_timeout = 300`, `archive-async=y`)
- 전체·차등 백업: `pgbr-backup-if-primary.sh`가 **주 DB에서만** 실행합니다. 대기 DB에서는 건너뜁니다. repo2, repo3 순서로 백업하고 각각 `verify`합니다. 한쪽이 실패해도 다른 쪽은 진행하고, 실패가 있으면 종료 코드 1로 끝나 경보가 울립니다.
- 저장소마다 실패하면 2분 쉬고 최대 3번 시도합니다 (매일 03:00 무렵 약 80초 인터넷 끊김 대비, #116).
- 찍을 저장소는 `PGBR_REPOS`로 고릅니다. 기본값 `2 3`. db-b2는 drop-in(`db-b2/systemd/.../10-repo3-only.conf`)으로 `3`만 씁니다. A가 죽어 승격되면 A 현장 Garage(repo2)도 같이 죽어 있기 때문입니다 (#119).
- 그래서 timer는 db-main·db-a1·db-a2·db-b2 모두 켜 두고, 전환 후 새 주 DB가 자동으로 백업을 이어받습니다.

| timer | 일정 (KST) | db-main | db-a1 | db-a2 | db-b2 |
|---|---|---|---|---|---|
| `pgbackrest-full.timer` | 매주 일 03:15 | 켜짐 | 켜짐 | 켜짐 | 켜짐 (repo3만) |
| `pgbackrest-diff.timer` | 월~토 03:15 | 켜짐 | 켜짐 | 켜짐 | 켜짐 (repo3만) |
| `pgbackrest-restore-test.timer` | 매월 1일 04:00 | 없음 | 꺼짐 | 꺼짐 | 없음 |
| `jammy-pgbackrest-metrics.timer` | 5분마다 | 켜짐 | 켜짐 | 켜짐 | 켜짐 (12/11) |

- db-b1은 별도 stanza `jammy-b1`로 매일 03:30 전체 백업합니다. 파일은 `db-b1/`, 본체 쪽 중계 스크립트는 `../hosts/jammy-b1/b1-pgbackrest-relay.sh`입니다.

- 복원 시험(`common/pgbr-restore-test.sh`)은 별도 폴더에 복원해 5433 포트로 띄워 확인한 뒤 지웁니다. 운영 DB와 S3의 WAL은 건드리지 않습니다. timer는 아직 켜지 않았습니다.

### 백업 지표

- `common/metrics/jammy-pgbackrest-metrics.py` → 서버의 `/usr/local/bin/`. `jammy-pgbackrest-metrics.timer`가 5분마다 실행합니다.
- 지표 스크립트는 `--stanza`를 붙여 부릅니다(기본 `jammy`, db-b1은 drop-in으로 `jammy-b1`). stanza 없이 부르면 `[global]`의 저장소만 보여서 repo3(AWS)가 빠졌습니다(12/11 수정). 저장소별 `jammy_pgbackrest_repo_ok`, `jammy_pgbackrest_repo_last_success_timestamp_seconds`도 냅니다.
- 결과는 `/var/lib/prometheus/node-exporter/pgbackrest.prom`에 쓰고, node-exporter가 내보냅니다.
- jammy-obs 경보: `PgBackRestBackupStale`(26시간 성공 없음), `PgBackRestBackupFailed`(info 실패 또는 백업 unit 실패)
- 알려진 한계: 지표에 repo 구분이 없어, 한 저장소만 오래되면 Stale 경보가 울리지 않습니다. 이 경우는 백업 unit 실패(종료 코드 1)로 Failed 경보가 잡습니다.

### node-exporter 방화벽 (9100)

- 대상: A 7대(db-main, db-a1, db-a2, js-main, js-a1, js-a2, s3-main), B 2대(db-b2, js-b1)
- `common/systemd/jammy-node-exporter-fw.service` → 서버 `/etc/systemd/system/`. iptables 체인 `JAMMY_NODE_EXPORTER`로 9100을 허용 목록만 받고 나머지는 DROP
- 허용 목록은 `common/default/jammy-node-exporter-fw.site-a`·`.site-b` → 서버 `/etc/default/jammy-node-exporter-fw`. 목록이 비면 서비스가 아무것도 바꾸지 않고 실패
  - A: 127.0.0.1, app-a1·app-a2(10.11.20.2·30.2), infra-a1·infra-a2(10.11.20.6·30.6)
  - B: 127.0.0.1, app-b1·app-b2(10.21.10.2·20.2), infra-b1(10.21.10.6)
- 바꾼 뒤: `systemctl daemon-reload && systemctl restart jammy-node-exporter-fw`
- 12/21 vmagent infra VM 이전으로 infra 주소 추가, 허용 목록을 파일로 분리(B 2대가 저장소와 달랐던 것 정리)

## 파일 구성

    common/
      systemd/                    백업·복원 시험·백업 지표 service와 timer, node-exporter 방화벽 (DB·JS·S3 VM 공통)
      default/                    node-exporter 방화벽 허용 목록 (site-a·site-b)
      pgbr-backup-if-primary.sh   /usr/local/sbin/ 에 둠
      pgbr-restore-test.sh        /usr/local/sbin/ 에 둠
      metrics/                    백업 지표 스크립트 (/usr/local/bin/)
    PITR.md                       시점 복원 절차
    db-main/  conf.d/ pg_hba.conf pgbackrest.conf
    db-a1/    conf.d/ pg_hba.conf pgbackrest.conf postgresql.auto.conf
    db-a2/    conf.d/ pg_hba.conf pgbackrest.conf postgresql.auto.conf
    db-b2/    conf.d/ pgbackrest.conf postgresql.auto.conf systemd/pgbackrest-backup@.service.d/
    db-b1/    conf.d/ pgbackrest.conf systemd/

서버 안 위치:

| 저장소 파일 | 서버 위치 |
|---|---|
| `conf.d/*.conf`, `pg_hba.conf` | `/etc/postgresql/17/main/` |
| `postgresql.auto.conf` | `/var/lib/postgresql/17/main/` |
| `pgbackrest.conf` | `/etc/pgbackrest/` |
| `common/systemd/*`, `db-*/systemd/*` | `/etc/systemd/system/` |

올리지 않은 파일:

- `postgresql.conf`: 4대 모두 Ubuntu 기본값입니다. 바꾼 값은 모두 `conf.d/`에 있습니다.
- `/etc/pgbackrest/s3-ca.crt`: Garage 인증서입니다. 서버에만 둡니다.
- db-b2 `pg_hba.conf`(기본값), db-main `postgresql.auto.conf`(비어 있음)

## 비밀값

`<비밀값>` 자리의 실제 값은 서버에만 있습니다. 이 저장소, 문서, 채팅에 쓰지 않습니다.

- `postgresql.auto.conf`의 `primary_conninfo` 비밀번호 (복제 계정 `replicator`)
- `pgbackrest.conf`의 S3 키와 암호화 비밀번호 (repo2, repo3)

## 알려진 문제 (이 PR에서는 고치지 않음)

- db-main `listen_addresses`가 두 파일에 있습니다. `90-jammy.conf`는 `'localhost,10.11.11.1'`, `90-replication.conf`는 `'*'`입니다. 뒤 파일이 이겨서 실제 값은 `'*'`입니다. 접속 제한은 `pg_hba.conf`가 합니다.
- 복제 접속 SSL이 서버마다 다릅니다. db-b2는 `sslmode=require` + `hostssl`, db-a1·db-a2는 `sslmode=prefer` + `host`입니다.
- db-main `pg_hba.conf`에 시험용 `jammy_exp` 접속이 남아 있습니다. 정리 여부는 아직 정하지 않았습니다.
- db-main·a1·a2 `pg_hba.conf` 맨 위의 `jammy_monitor` 6줄(task15)은 감시 계정 접속입니다. 12/11에 서버에서 가져왔습니다.
- 복원 시험 timer가 꺼져 있어 자동 복원 시험은 아직 돌지 않습니다.

## B 인수 (db-b2 승격, 재해복구 2탭)

A 거점이 통째로 죽었을 때 `scripts/b2-promote.sh`로 db-b2를 주 DB로 올립니다. WSL에서 실행합니다. db-b2·cp-b2는 `jammy-b2`를 거쳐 접속하므로 A가 죽어도 들어갈 수 있습니다.

- 미리보기: `scripts/b2-promote.sh --dry-run` (검사만 하고 아무것도 안 바꿈. 평소 연습용)
- 사람 승인 1번: `B로 승격`을 입력하면 끝까지 이어서 진행합니다. 단계가 실패하면 그 자리에서 멈춥니다.
- 순서: 검사(lease 포함) → 승인 → lease 인수(A→B, epoch +1) → db-b2 승격·쓰기 확인 → AWS(repo3) WAL 검사·새 전체 백업 → dispatcher 켜기, ingest-b·지시 API 다시 시작 → 지시 API 응답 확인
- lease 인수: `infra/aws/scripts/lease_ctl.py takeover`를 operator 역할(`jammy-operator` 프로필, MFA)로 실행합니다. MFA는 시작할 때 한 번만 묻습니다. 경로가 다르면 `LEASE_CTL`로 지정합니다.
- lease 만료 후 180초(`MIN_EXPIRED`)가 지나야 인수합니다. A ingest가 만료 후 150초에 수신을 막으므로 그 뒤에 넘깁니다. lease가 이미 B면 인수를 건너뜁니다 (중간에 멈춘 뒤 다시 실행할 때).
- 안전장치: db-b2에서 db-main 또는 db-a1의 5432에 닿으면 멈춥니다 (주 DB 두 개 방지). B에서 a2로 가는 길은 없어서 a2는 판단에서 뺍니다 (12/12 확인).
- B 앱은 원래 db-b2(`10.21.22.1`)를 보므로 주소를 바꿀 필요가 없습니다. 평소 꺼 둔 앱은 dispatcher 하나입니다.
- 기록: `~/dr-evidence/b2-promote/run-날짜.txt`에 단계별 시각, 걸린 시간, B에 없는 데이터 범위(마지막 반영 시각 이후)가 남습니다.
- lease를 먼저 넘기고 db-b2를 승격합니다. 그 사이 들어온 지시는 SQS에 보관되어 사라지지 않습니다 (#136).
- A가 돌아오면: A 앱을 켜기 전에 db-main을 db-b2의 복제본으로 다시 만듭니다. 그냥 켜면 db-main이 자기가 주 DB인 줄 알고 쓰기를 받아 주 DB가 두 개가 됩니다.

## A 복귀 (B가 주 DB일 때 A로 되돌리기, 재해복구 2탭 뒤)

`scripts/a-failback.sh`를 WSL에서 실행합니다. 두 단계를 따로 실행합니다.

- `a-failback.sh rejoin [--dry-run]`: A 앱을 0으로 줄이고 db-main·a1·a2를 멈춘 뒤, AWS(repo3)에서 바뀐 부분만 다시 받아(`--delta`) 복제본으로 붙입니다. db-main은 db-b2를, a1·a2는 db-main을 따라갑니다. 이 동안 B는 계속 운영합니다.
- `a-failback.sh switchover [--dry-run]`: 점검 시간에 실행합니다. B 앱을 0으로 줄이고 db-b2를 정상 종료한 뒤, db-main이 마지막 기록까지 받은 것을 확인하고 승격합니다. db-b2는 다시 db-main의 복제본이 됩니다. 저장이 몇 분 멈춥니다.
- 사람 승인 3번: `A 붙이기`(rejoin 전), `A로 복귀`(switchover 전), `lease A`(lease 되돌리기 전).
- 안전장치: rejoin은 db-b2가 주 DB일 때만, switchover는 db-b2가 주 DB이고 db-main이 복제본일 때만 진행합니다.
- 되돌릴 길: rejoin은 db-main의 옛 데이터 폴더를 `/var/lib/postgresql/main.before-failback-날짜`로 복사해 둡니다. A에만 있던 데이터 범위는 기록에 남습니다.
- 비밀번호: 화면에 나오지 않습니다. db-a1의 접속 설정 줄을 서버끼리 그대로 옮겨 씁니다.
- 준비물: db-b2 `pg_hba.conf`에 db-main(10.11.11.1)과 db-a1(10.11.21.1)의 복제 접속 허용 (12/13 추가, 원본 `pg_hba.conf.bak-1213`).
- 기록: `~/dr-evidence/a-failback/`에 단계별 시각과 걸린 시간이 남습니다.
- 실제 실행은 재해복구 2탭 시험 때 처음 합니다 (12/13은 미리보기만 확인).

## A 안에서 db-a1 승격 (db-main 장애, 재해복구 5탭 2차)

`scripts/a1-promote.sh`를 WSL에서 실행합니다. 같은 A 거점의 db-a1을 주 DB로 올립니다.

- 사람 승인: `a1로 승격`. db-a2가 db-a1보다 앞서 있으면 `a1 그대로`를 한 번 더 받습니다. db-main에 접속이 안 되면 `막음 확인`을 받습니다.
- 안전장치: db-main 5432가 살아 있으면 멈춥니다. db-main에 접속되면 PostgreSQL을 멈추고 자동 시작을 끕니다.
- 앱 설정은 바꾸지 않습니다. 앱 DB 주소가 main·a1·a2 3곳과 `target_session_attrs=read-write`라서 쓰기 되는 db-a1로 스스로 붙습니다 (12/13 확인).
- db-a2·db-b2는 접속 설정 줄의 host만 db-a1(10.11.21.1)로 바꾸고 다시 읽습니다. 비밀번호는 화면에 나오지 않습니다.
- 승격 뒤 동기 복제는 꺼진 상태(비동기)로 둡니다. db-a2 하나만 동기로 두면 db-a2가 멈출 때 모든 쓰기가 멈추기 때문입니다.
- 기록: `~/dr-evidence/a1-promote/`

## db-main 복귀 (db-a1이 주 DB일 때 되돌리기)

`scripts/main-return.sh`를 WSL에서 실행합니다. 두 단계를 따로 실행합니다.

- `main-return.sh rejoin [--dry-run]`: db-main 폴더를 옆에 복사해 둔 뒤, Garage(repo2)에서 바뀐 부분만 다시 받아(`--delta`) db-a1의 복제본으로 붙입니다. 운영은 계속됩니다.
- `main-return.sh switchover [--dry-run]`: db-a1을 정상 종료하고 db-main이 마지막 기록까지 받은 것을 확인한 뒤 승격합니다. db-a2·db-b2·db-a1이 db-main을 따라가고 동기 복제 `ANY 1 (db_a1, db_a2)`가 돌아옵니다. 쓰기가 30초 안팎 멈춥니다.
- 사람 승인: `main 붙이기`(rejoin 전), `main으로 복귀`(switchover 전).
- 앱은 끄지 않습니다. 바뀐 주 DB로 스스로 붙습니다.
- 기록: `~/dr-evidence/main-return/`
- 실제 실행은 재해복구 5탭 2차 시험 때 처음 합니다 (12/14은 미리보기만 확인).

B에 AWS 단독 portal-publisher Deployment가 있으면 승격 시 기동하고 A 복귀 시 0으로 줄인다. AWS 선행 조건은 [인수 runbook](../../../docs/aws-ready.md)을 따른다.
