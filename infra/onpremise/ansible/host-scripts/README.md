# 본체 스크립트와 서비스 (host-scripts)

본체(KVM 호스트) 5대에 손으로 깔았던 스크립트와 서비스를 Ansible로 배포합니다. 2026-12-11에 서버에서 그대로 가져와 만들었습니다.

| 부분 | 본체 | 서버 파일 | 하는 일 |
|---|---|---|---|
| gw-failover | main, a1, a2 | `/usr/local/sbin/jammy-gw-failover.sh`, `jammy-gw-failover.service`, `/etc/default/jammy-gw-failover` | 공유기 1이 죽으면 기본 경로를 공유기 2로 (5초×3) |
| wg2-failover | main, a1, b1, b2 | `/usr/local/sbin/jammy-wg2-failover.sh`, `jammy-wg2-failover.service`, `/etc/default/jammy-wg2-failover` | 거점 간 wg2가 죽으면 Tailscale로 |
| router-probe | a1, b1, b2 | `/usr/local/libexec/jammy-router-probe`, `.service`, `.timer`, `/etc/default/jammy-router-probe` | 공유기 응답을 20초마다 지표로 |
| plant-failover | main, a1, a2 | `/usr/local/sbin/jammy-plant-route-failover.sh`, `jammy-plant-route-failover.service`, `/etc/default/jammy-plant-route-failover` | 발전소 VIP 10.99.0.30 경로: 공유기 1 쪽(metric 100)이 죽으면 공유기 2 쪽(metric 200)만 남김 (5초×3, 복귀는 60초 정상+120초 유지). 경로 2줄은 이 스크립트가 만듦. 12/18 서버에서 가져옴 |
| b1-relay | b1 | `/usr/local/sbin/b1-pgbackrest-relay.sh`, `.service`, `.timer` | db-b1 백업 지표를 본체 지표로 중계 |

- `files/common/`: 본체마다 같은 파일 (스크립트, 서비스)
- `files/<호스트>/`: 본체마다 다른 값 (`/etc/default/...`)
- 파일이 바뀐 부분의 서비스만 다시 시작합니다. 바뀐 게 없으면 아무것도 재시작하지 않습니다.
- WireGuard 설정은 키 때문에 관리하지 않습니다 (`../../hosts/` 사본). 방화벽은 `../host-fw/`.

## 실행 (host-scripts 폴더에서)

미리보기: 서버와 다른 곳만 보여 줍니다. 5대 모두 `changed=0`이면 저장소와 서버가 같습니다.

    ansible-playbook -i ~/jammy-inventory.ini apply-host-scripts.yml -K --check --diff

적용: 한 대씩 합니다.

    ansible-playbook -i ~/jammy-inventory.ini apply-host-scripts.yml -K -l jammy-a1 -e confirm_host_scripts=true

## 다시 깔 때 (본체를 새로 설치한 경우)

1. `../host-fw/`로 방화벽
2. WireGuard 설정과 키를 손으로 (`../../hosts/<호스트>/wireguard/`, 키는 따로 보관한 것)
3. 이 플레이북

## 지표 폴더 (TEXTFILE_DIR)

gw-failover, wg2-failover는 전환 상태를 지표 파일(`jammy_gw.prom`, `jammy_wg2.prom`)로 씁니다. 폴더는 `/etc/default`의 `TEXTFILE_DIR`에서 읽습니다. 12/11 전에는 없는 폴더를 가리켜서 전환 지표가 한 번도 나오지 않았습니다.

- main, a1, a2: `/var/lib/prometheus/node-exporter`
- b1: `/var/lib/node_exporter/textfile`
- b2: `/var/lib/node_exporter/textfile`. 12/11에 손으로 켜던 node-exporter를 서비스(`node_exporter.service`)로 바꾸며 폴더 설정을 추가했습니다.

## main 랜카드 링 버퍼 (nic-ring)

main의 `eno1` 받기·보내기 칸(링 버퍼)을 256에서 4096으로 늘리는 서비스(`jammy-eno1-ring.service`)입니다. 12/11 12:49 부하 시험 때 칸이 넘쳐 wg2가 Tailscale로 잘못 전환된 뒤 지원님이 추가했습니다. netplan `.link` 파일이 이미 있어서 서비스 방식으로 했습니다.

- 이 파일을 바꿔서 배포하면 서비스가 다시 실행되고, 그 순간 main 랜이 몇 초 끊깁니다. 시간을 정해서 배포하세요.
- 플레이북은 이 서비스를 켜 두기(enable)만 하고 실행하지 않습니다. 부팅 때만 실행됩니다. 그래서 서버에서 `inactive`로 보여도 정상입니다 (12/11 17:35 지원님이 손으로 4096 적용).
- 값을 바꾸려면 파일을 고쳐 배포한 뒤, 시간을 정해서 `systemctl start jammy-eno1-ring.service`를 따로 실행하세요.
