# host-fw

KVM 호스트 5대의 jammy 전용 방화벽 규칙. k3s·libvirt·Tailscale 규칙은 건드리지 않는다.

| 테이블 | 내용 | 호스트 |
|---|---|---|
| `ip jammy_host_nat` | VM·Pod → obs `100.81.193.75` tcp 8428·9428·4317(Tempo, #117), `tailscale0` MASQUERADE | A 3대 출발지 `10.11.0.0/16`, B 2대 `10.21.0.0/16` |
| `inet jammy_host_mss` | 터널 TCP MSS 1240 | `wg2`는 4대(a2 없음, 12/12 확인), `wg-aws`는 5대, 본체만 `wg-d1` 추가 |

- 부팅 때 `jammy-host-fw.service`가 `/etc/jammy/host-fw.nft`만 올린다 (`nftables.service` 사용 안 함).
- 반영 뒤 옛 수동 규칙 정리: iptables POSTROUTING MASQUERADE 1줄, nft `jammy_mss`·`jammy_mss_d1` 테이블. (nft 테이블은 12/11 정리 완료)

실행 (이 폴더에서):

    ansible-playbook -i ../first-vm/inventory.ini apply-host-fw.yml -K -l jammy-a1 --check --diff
    ansible-playbook -i ../first-vm/inventory.ini apply-host-fw.yml -K -l jammy-a1 -e confirm_host_fw=true
