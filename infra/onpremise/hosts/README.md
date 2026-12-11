# 본체(KVM 호스트) 설정 사본

본체 5대에서 손으로 깔아 둔 스크립트·서비스·WireGuard 설정의 사본입니다. 2026-12-11에 서버에서 가져왔습니다.
아직 Ansible로 배포하지 않습니다. 장애 때 다시 깔거나, 서버와 다른지 비교할 때 씁니다.

키(PrivateKey, PresharedKey 등)는 가져올 때 `<비밀값>`으로 바꿨습니다. 실제 값은 서버에만 있습니다.

| 파일 | 서버 위치 | 있는 본체 | 하는 일 |
|---|---|---|---|
| `jammy-gw-failover.sh` / `.service` | `/usr/local/sbin/`, `/etc/systemd/system/` | main, a1, a2 | 공유기 1이 죽으면 기본 경로를 공유기 2로 (5초×3) |
| `jammy-wg2-failover.sh` / `.service` | 같음 | main, a1, b1, b2 | 거점 간 wg2 길 전환 |
| `jammy-router-probe.units` | `/etc/systemd/system/` | a1 | 공유기 응답 확인 service와 timer (한 파일에 둘 다) |
| `b1-pgbackrest-relay.sh` | `/usr/local/sbin/` 또는 `/usr/local/bin/` | b1 | db-b1 백업 중계 |
| `wireguard/*.conf` | `/etc/wireguard/` | 본체별 | wg2, wg-aws, wg-d1, wg-in-b2 |
| `wireguard/mss.nft` | `/etc/wireguard/mss-*.nft` | 본체별 | 옛 MSS 규칙. `host-fw`의 `jammy_host_mss`로 옮겨 가는 중 |

- 방화벽(`jammy_host_nat`, `jammy_host_mss`)은 `../ansible/host-fw/`가 관리합니다.
- 옛 nft 테이블 `jammy_mss`, `jammy_mss_d1`은 12/11에 정리했습니다. WireGuard 설정의 PostUp·PostDown 줄과 `mss-*.nft` 파일도 지웠습니다. 터널 MSS 1240 고정은 이제 host-fw의 `jammy_host_mss`만 합니다.
