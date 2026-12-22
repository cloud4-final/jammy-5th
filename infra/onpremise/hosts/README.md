# 본체(KVM 호스트) WireGuard 설정 사본

본체 5대의 WireGuard 설정 사본입니다. 2026-12-11에 서버에서 가져왔습니다.
수신기 VM(app-a1·app-a2)의 wg-in 설정 사본은 2026-12-18에 추가했습니다.
키 때문에 Ansible로 배포하지 않습니다. 장애 때 다시 깔거나, 서버와 다른지 비교할 때 씁니다.

키(PrivateKey, PresharedKey 등)는 가져올 때 `<비밀값>`으로 바꿨습니다. 실제 값은 서버에만 있습니다.

| 파일 | 서버 위치 | 있는 본체 | 하는 일 |
|---|---|---|---|
| `wireguard/*.conf` | `/etc/wireguard/` | 본체별 | wg2, wg-aws, wg-d1, wg-in-b2 |
| `app-a1/wireguard/wg-in{1,2}.conf`, `app-a2/wireguard/wg-in{1,2}.conf` | `/etc/wireguard/` (VM 안) | app-a1, app-a2 | 다정 jammy-load → 계량 입구 (표는 `../ansible/vm-lan-nic/apply-wgin-fw.yml`) |

- 스크립트와 서비스(공유기 전환, wg2 전환, 공유기 확인, B1 백업 중계)는 `../ansible/host-scripts/`가 관리합니다.
- 방화벽(`jammy_host_nat`, `jammy_host_mss`)은 `../ansible/host-fw/`가 관리합니다.
- 옛 nft 테이블 `jammy_mss`, `jammy_mss_d1`은 12/11에 정리했습니다. 터널 MSS 1240 고정은 host-fw의 `jammy_host_mss`만 합니다.
