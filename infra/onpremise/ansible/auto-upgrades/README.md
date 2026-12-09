# 자동 업데이트 중지 (auto-upgrades)

프로젝트 기간 동안 거점 호스트와 VM이 새벽에 스스로 업데이트하고 서비스를 재시작하지 않게 한다.

## 왜
- 12/04 main: 라이브러리 자동 업데이트 뒤 needrestart가 systemd-networkd를 재시작 → bond 재구성, 짧은 끊김
- 12/09 06:46 a1: 자동 업데이트로 서비스 재시작, 06:47 경보

## 무엇을 바꾸나
| 파일 | 내용 |
| --- | --- |
| `/etc/apt/apt.conf.d/20auto-upgrades` | `Unattended-Upgrade "0"` (자동 설치 중지), `Update-Package-Lists "1"` (목록 갱신은 유지) |
| `/etc/needrestart/conf.d/90-jammy.conf` | `$nrconf{restart} = 'l'` (수동 업데이트 때도 서비스 자동 재시작 안 함, 목록만) |

원본 `20auto-upgrades`는 `/root/20auto-upgrades.bak.<시각>`으로 백업한다. 서비스 재시작은 없다.

## 적용 현황
- 12/09 14:23 호스트 5대 (b2 → b1 → a2 → a1 → main)
- 12/09 14:27 VM 19대
- 남음: js-b2 (켤 때), obs·D1·jammy-load (범위 확인 중)

## 실행
`stop-auto-upgrades.yml` 맨 위 주석 참고. 항상 `--check --diff`로 먼저 보고 `-e confirm_upd=true`로 적용한다.
VM 인벤토리는 `vms.example.ini`를 `~/jammy-vms.ini`로 복사해서 쓴다.

## 수동 업데이트 규칙
주 1회 공지 후 한 대씩 B2 → B1 → A2 → A1 → main. 끝나면 `needrestart -r l`로 재시작이 필요한 서비스를 보고 사람이 판단한다.

## 되돌리기
가장 이른 `/root/20auto-upgrades.bak.*`를 제자리로 복사하고 `/etc/needrestart/conf.d/90-jammy.conf`를 지운다.
