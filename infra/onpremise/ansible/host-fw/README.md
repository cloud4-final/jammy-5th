# host-fw

KVM 호스트 5대의 jammy 전용 방화벽 규칙. k3s·libvirt·Tailscale 규칙은 건드리지 않는다.

| 테이블 | 내용 | 호스트 |
|---|---|---|
| `ip jammy_host_nat` | VM·Pod → obs `100.81.193.75` tcp 8428·9428·4317(Tempo, #117), `tailscale0` MASQUERADE | A 3대 출발지 `10.11.0.0/16`, B 2대 `10.21.0.0/16` |
| `inet jammy_host_mss` | 터널 TCP MSS 1240 | 5대 `wg2`·`wg-aws`, 본체만 `wg-d1` 추가 |
| `inet jammy_fw` | 전달 흐름을 종류별로 세기만 함 (막는 줄 없음, 12/18). `nft list table inet jammy_fw`로 카운터 확인 | 5대 |
| `/etc/iptables/rules.v4` | iptables JAMMY-FWD·JAMMY-NAT·MASQUERADE (부팅 때 netfilter-persistent가 읽음). `files/<호스트>/rules.v4`를 서버 파일 그대로 옮긴 사본 (12/18) | 5대 (권한 A 640, B 644) |

- rules.v4는 파일만 배포한다. reload·`iptables-restore`를 하지 않으므로 실행 중 규칙은 바뀌지 않고, 다음 부팅부터 반영된다. 실행 중 규칙도 바꿔야 하면 사람이 시간을 정해 손으로 한다.
- A 3대 rules.v4에는 11/20 저장 때 들어간 Tailscale 규칙(ts-*, mark 0xff0000)이 같이 있다. 방화벽 nft 통합 때 뺄 예정.
- 부팅 때 `jammy-host-fw.service`가 `/etc/jammy/host-fw.nft`만 올린다 (`nftables.service` 사용 안 함).
- 반영 뒤 옛 수동 규칙 정리: iptables POSTROUTING MASQUERADE 1줄, nft `jammy_mss`·`jammy_mss_d1` 테이블. (nft 테이블은 12/11 정리 완료)

실행 (이 폴더에서):

    ansible-playbook -i ../first-vm/inventory.ini apply-host-fw.yml -K -l jammy-a1 --check --diff
    ansible-playbook -i ../first-vm/inventory.ini apply-host-fw.yml -K -l jammy-a1 -e confirm_host_fw=true
